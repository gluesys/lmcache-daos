# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""The MP L2 adapter's storage calls, over the rank guard instead of DFS.

DaosL2Adapter talks to its backend through a handful of DFS-shaped calls
(``stat_size``, ``open_*``, ``write_obj_from``, ``read_obj_into``,
``remove``). This class answers the same calls from an
:class:`~lmcache_daos.rank_guard.S1BucketStore`, so with ``"rank_guard": true``
the adapter gets the deadline, zombie pool and per-rank breaker of the
in-process connector (``DAOS_RANK_GUARD=1``) without its own code changing.

Layout: one key is one dkey (sha256 of the adapter's object name) with two
akeys -- the payload (array) and its length as 8 bytes (single-value) written
together in one atomic ``daos_obj_update`` call. The length gates reads, so an
object without it reads as absent, and submitting both akeys in one call ensures
a single relocation budget decision and no orphaned payload when the budget is
reached.

Both directions go through a private buffer. In MP mode the MemoryObj is
L1's, and L1 reuses it as soon as the task reports back. A request past its
deadline stays alive in DAOS until the rank returns, and then it still
writes the fetch buffer and still reads the put buffer (check 2a). If those
were L1's buffers, DAOS would overwrite another key's KV in L1, or store
another key's bytes under this one. The private copy belongs to the zombie
instead; the cost is one memcpy per key.

The private buffers come from :class:`_BouncePool`, not ``(c_char * n)()``.
That constructor zero-fills under the GIL: 95 ms for a 203 MiB chunk, so a
40-key load spent 3.8 s allocating one buffer after another whatever the
worker count, and the starved poller turned in-time completions into
deadline misses (cxl2 4 ranks, 2026-11-14: 2.6 GB/s and 37/40 hits at 16
workers, against 10.8 GB/s for DFS). A buffer goes back to the pool only
after its op completed; one a timed-out op may still be using is left to
the zombie that holds it.
"""
from __future__ import annotations

import ctypes
import inspect
import mmap
import threading
from typing import Dict, List, Optional, Sequence, Tuple, Union

from .. import serde_v3
from ..rank_guard import CLOSED, NOT_READY, SKIPPED, Dropped, GuardedObj, S1BucketStore

AKEY_DATA = b"d"
AKEY_LEN = b"n"


class _BouncePool:
    """Reusable private buffers, keyed by length.

    Buffers are anonymous mmaps: allocating one does not touch its pages and
    holds no GIL, and a reused one is already faulted in. At most
    ``max_bytes`` of idle buffers are kept; past that a returned buffer is
    simply dropped (unmapped when its last reference goes).
    """

    def __init__(self, max_bytes: int = 4 << 30):
        self.max_bytes = max_bytes
        self._idle: Dict[int, List[ctypes.Array]] = {}
        self._idle_bytes = 0
        self._lock = threading.Lock()

    def get(self, n: int) -> ctypes.Array:
        with self._lock:
            free = self._idle.get(n)
            if free:
                self._idle_bytes -= n
                return free.pop()
        # The array keeps the mmap alive through its _objects reference.
        return (ctypes.c_char * n).from_buffer(mmap.mmap(-1, n))

    def put(self, buf: ctypes.Array) -> None:
        n = len(buf)
        with self._lock:
            if self._idle_bytes + n > self.max_bytes:
                return
            self._idle.setdefault(n, []).append(buf)
            self._idle_bytes += n

    def idle_bytes(self) -> int:
        with self._lock:
            return self._idle_bytes


class GuardedKV:
    def __init__(self, store: S1BucketStore, bounce_max_bytes: int = 4 << 30):
        self._obj = GuardedObj(store)
        self.store = store
        self._bounce = _BouncePool(bounce_max_bytes)

    @staticmethod
    def _dkey(path: Union[str, bytes]) -> bytes:
        if isinstance(path, (bytes, bytearray)):
            return bytes(path)
        return serde_v3.dkey_for_str(path)

    # -- the DFS-shaped surface DaosL2Adapter uses ---------------------------
    def mkdir_p(self, path: str) -> None:
        return None                      # no directories in a dkey namespace

    def stat_size(self, path: Union[str, bytes]) -> Optional[int]:
        """Committed length, or None: absent, uncommitted, or not reachable
        now (a skipped or timed-out rank is a miss, not an error)."""
        buf = ctypes.create_string_buffer(8)
        (got,) = self._obj.fetch(self._dkey(path), [(AKEY_LEN, buf, 8)], single=True)
        if got != 8:
            return None
        return int.from_bytes(buf.raw, "little")

    def open_rdwr_create(self, path: str, oclass: int = 0) -> str:
        return path

    def open_rdonly(self, path: str) -> str:
        return path                      # absence shows up as a short read

    def close_obj(self, h) -> None:
        return None

    def _commit_copy(
        self, dkey: bytes, copy: Optional[ctypes.Array], total: int
    ) -> bool:
        """Atomically publish payload (if ``total > 0``) and 8-byte length in one update."""
        size = (ctypes.c_char * 8).from_buffer_copy(total.to_bytes(8, "little"))
        if total > 0:
            assert copy is not None
            items = [(AKEY_DATA, copy, total), (AKEY_LEN, size, 8)]
            single = (False, True)
        else:
            items = [(AKEY_LEN, size, 8)]
            single = True
        try:
            self._obj.update(dkey, items, single=single)
        except Dropped:
            return False                 # copy may still be read by a zombie
        if copy is not None:
            self._bounce.put(copy)
        return True

    def write_obj_from(self, h: str, offset: int, length: int, src) -> int:
        """Store ``length`` bytes. Returns ``length``, or 0 when the put was
        dropped (the adapter then counts the key as failed)."""
        if offset != 0:
            raise ValueError("GuardedKV stores whole objects only")
        if length < 0:
            raise ValueError(f"negative length: {length}")
        dkey = self._dkey(h)
        copy = None
        if length > 0:
            copy = self._bounce.get(length)
            ctypes.memmove(copy, src, length)
        return length if self._commit_copy(dkey, copy, length) else 0

    def read_obj_into(self, h: str, offset: int, length: int, dest) -> int:
        """Read the committed object into ``dest``. Returns ``length`` or 0."""
        if offset != 0:
            raise ValueError("GuardedKV loads whole objects only")
        have = self.stat_size(h)
        if have != length:
            return 0                     # absent, uncommitted, or another size
        # A fetch past its deadline keeps this buffer in its zombie's hold and
        # reports 0 bytes; dest (L1's) is never handed to DAOS.
        bounce = self._bounce.get(length)
        (got,) = self._obj.fetch(self._dkey(h), [(AKEY_DATA, bounce, length)])
        if got != length:
            return 0                     # bounce may still be written by a zombie
        ctypes.memmove(dest, bounce, length)
        self._bounce.put(bounce)
        return length

    def write_segments(
        self, path: Union[str, bytes], segments: Sequence[Tuple[int, int]]
    ) -> bool:
        """Gather ``(ptr, nbytes)`` segments into a private bounce buffer and
        commit payload and length atomically in one DAOS update.

        Returns ``True`` on commit, ``False`` if the put was dropped. Caller
        memory is never handed directly to DAOS.
        """
        total = 0
        for ptr, n in segments:
            if n < 0:
                raise ValueError(f"negative segment length: {n}")
            if n > 0 and ptr == 0:
                raise ValueError("null segment pointer")
            total += n
        dkey = self._dkey(path)
        copy = None
        if total > 0:
            copy = self._bounce.get(total)
            base_addr = ctypes.addressof(copy)
            off = 0
            for ptr, n in segments:
                if n == 0:
                    continue
                ctypes.memmove(base_addr + off, ptr, n)
                off += n
        return self._commit_copy(dkey, copy, total)

    def read_segments(
        self, path: Union[str, bytes], segments: Sequence[Tuple[int, int]]
    ) -> bool:
        """Fetch a committed object via a private bounce buffer and scatter
        into ``(ptr, nbytes)`` destination segments.

        Returns ``True`` on an exact-size hit, ``False`` on miss, size
        mismatch, or deadline (leaving destination segments untouched).
        """
        total = 0
        for ptr, n in segments:
            if n < 0:
                raise ValueError(f"negative segment length: {n}")
            if n > 0 and ptr == 0:
                raise ValueError("null segment pointer")
            total += n
        have = self.stat_size(path)
        if have != total:
            return False
        if total == 0:
            return True
        bounce = self._bounce.get(total)
        (got,) = self._obj.fetch(self._dkey(path), [(AKEY_DATA, bounce, total)])
        if got != total:
            return False                 # bounce may still be written by a zombie
        base_addr = ctypes.addressof(bounce)
        off = 0
        for ptr, n in segments:
            if n == 0:
                continue
            ctypes.memmove(ptr, base_addr + off, n)
            off += n
        self._bounce.put(bounce)
        return True

    def _store_fetch_home(
        self,
        dkey: bytes,
        items: Sequence[Tuple[bytes, object, int]],
        single: Union[bool, Sequence[bool]] = False,
        bucket: Optional[int] = None,
    ):
        if bucket is not None:
            fn = getattr(self.store, "fetch_bucket", None)
            if callable(fn):
                return fn(bucket, dkey, items, single=single)
        else:
            fn = getattr(self.store, "fetch_home", None)
            if callable(fn):
                return fn(dkey, items, single=single)
        ready = getattr(self.store, "ready", None)
        if ready is not None and not ready.is_set():
            return NOT_READY, None
        placement = getattr(self.store, "placement", None)
        breaker = getattr(self.store, "breaker", None)
        if placement is not None and breaker is not None:
            b = placement.bucket(dkey) if bucket is None else bucket
            if breaker.state(placement.rank(b)) != CLOSED:
                return SKIPPED, None
        return self.store.fetch(dkey, items, single=single)

    @staticmethod
    def _accepts_kwarg(fn, name: str) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _store_update_home(
        self,
        dkey: bytes,
        items: Sequence[Tuple[bytes, object, int]],
        single: Union[bool, Sequence[bool]] = False,
        bucket: Optional[int] = None,
        on_reap=None,
    ):
        if bucket is not None:
            fn = getattr(self.store, "update_bucket", None)
            if callable(fn):
                if on_reap is not None and self._accepts_kwarg(fn, "on_reap"):
                    return fn(bucket, dkey, items, single=single, on_reap=on_reap)
                return fn(bucket, dkey, items, single=single)
        else:
            fn = getattr(self.store, "update_home", None)
            if callable(fn):
                if on_reap is not None and self._accepts_kwarg(fn, "on_reap"):
                    return fn(dkey, items, single=single, on_reap=on_reap)
                return fn(dkey, items, single=single)
        ready = getattr(self.store, "ready", None)
        if ready is not None and not ready.is_set():
            return NOT_READY
        placement = getattr(self.store, "placement", None)
        breaker = getattr(self.store, "breaker", None)
        if placement is not None and breaker is not None:
            b = placement.bucket(dkey) if bucket is None else bucket
            if breaker.state(placement.rank(b)) != CLOSED:
                return SKIPPED
        return self.store.update(dkey, items, single=single)

    def put_bytes_rc(
        self,
        path: Union[str, bytes],
        data: bytes,
        *,
        bucket: Optional[int] = None,
        on_reap=None,
    ):
        """Atomically store a small byte blob directly on its home (or given)
        bucket without relocation, returning the raw store result code."""
        self._obj._check()
        n = len(data)
        dkey = self._dkey(path)
        size = (ctypes.c_char * 8).from_buffer_copy(n.to_bytes(8, "little"))
        copy = None
        if n > 0:
            copy = self._bounce.get(n)
            ctypes.memmove(copy, data, n)
            items = [(AKEY_DATA, copy, n), (AKEY_LEN, size, 8)]
            single: Union[bool, Sequence[bool]] = (False, True)
        else:
            items = [(AKEY_LEN, size, 8)]
            single = True
        rc = self._store_update_home(
            dkey, items, single=single, bucket=bucket, on_reap=on_reap
        )
        if rc != 0:
            return rc                    # copy may still be read by a zombie
        if copy is not None:
            self._bounce.put(copy)
        return 0

    def put_bytes(
        self,
        path: Union[str, bytes],
        data: bytes,
        *,
        bucket: Optional[int] = None,
    ) -> bool:
        """Atomically store a small byte blob directly on its home (or given)
        bucket without relocation, via a private bounce buffer."""
        return self.put_bytes_rc(path, data, bucket=bucket) == 0

    def get_bytes(
        self,
        path: Union[str, bytes],
        expected_bytes: int,
        *,
        bucket: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ) -> Tuple[bool, Optional[bytes]]:
        """Fetch a small committed blob directly from its home (or given)
        bucket without relocation in one atomic mixed fetch.

        When ``max_bytes`` is None, requires an exact length match against
        ``expected_bytes``; otherwise accepts any length in
        ``[expected_bytes, max_bytes]``.

        Returns ``(True, data)`` on a consistent hit, ``(True, None)`` when the
        bucket answered and the key is absent, and ``(False, None)`` when the
        store is not ready, timed out, skipped, or returned an inconsistent or
        out-of-range record.
        """
        if expected_bytes <= 0:
            raise ValueError(f"expected_bytes must be > 0, got {expected_bytes}")
        hi = expected_bytes if max_bytes is None else max_bytes
        if hi < expected_bytes:
            raise ValueError(
                f"max_bytes ({hi}) must be >= expected_bytes ({expected_bytes})"
            )
        self._obj._check()
        dkey = self._dkey(path)
        bounce = self._bounce.get(hi)
        len_buf = ctypes.create_string_buffer(8)
        rc, got = self._store_fetch_home(
            dkey,
            [(AKEY_DATA, bounce, hi), (AKEY_LEN, len_buf, 8)],
            single=(False, True),
            bucket=bucket,
        )
        if rc != 0:
            return False, None           # bounce may still be written by a zombie
        if not got or len(got) != 2:
            self._bounce.put(bounce)
            return False, None
        got_data, got_len = got[0], got[1]
        if got_len == 0:
            self._bounce.put(bounce)
            return True, None
        if got_len != 8:
            self._bounce.put(bounce)
            return False, None
        size = int.from_bytes(len_buf.raw, "little")
        if size < expected_bytes or size > hi or got_data < size:
            self._bounce.put(bounce)
            return False, None
        out = ctypes.string_at(ctypes.addressof(bounce), size)
        self._bounce.put(bounce)
        return True, out

    def remove(self, path: Union[str, bytes]) -> bool:
        try:
            self._obj.punch(self._dkey(path))
        except Dropped:
            return False
        return True

    def close(self) -> None:
        self._obj.close()


__all__ = ["GuardedKV", "AKEY_DATA", "AKEY_LEN"]
