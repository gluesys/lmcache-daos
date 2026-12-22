# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""DAOS L2 adapter for LMCache multiprocess (MP) mode.

MP mode runs the cache engine in a separate ZMQ server process that owns L1
(pinned CPU memory) and a list of L2 adapters. L2 is *not* the
``RemoteConnector`` interface used by the in-process ``LMCacheConnectorV1``;
it is ``lmcache.v1.distributed.l2_adapters.base.L2AdapterInterface`` -- a
non-blocking, batch-oriented contract:

    submit_*_task(...) -> task_id          (store / lookup_and_lock / load)
    eventfd is signalled when a task completes
    pop_completed_store_tasks() / query_*_result(task_id)   (result once)

Store and load are handed the caller's ``MemoryObj`` buffers, so this adapter
reads DAOS payloads **straight into pinned L1 memory** (``obj.byte_array`` is a
writable memoryview) and writes from it -- no intermediate copy either way.

Design choices (see doc/MP-MODE-PLAN.md):

* One DFS object per (key): raw payload bytes only, no header. The layout is
  known to the caller, so length is the integrity check for a *store*: a
  lookup advertises a hit only if ``st_size`` equals the expected size, and a
  load succeeds only if ``bytes read == len(buffer)``. That holds only
  because a store writes the object's last byte on its own, after the rest
  succeeded: a DFS write that fails part-way keeps the chunks that landed,
  and if the last chunk was one of them the object would have its full size
  with holes in it. As it is, a partially written object reads as a miss.
* Length says nothing about a *remove*. A DFS read is one fetch per chunk
  with no snapshot across them, and the array layer decides "short read or
  hole?" from the highest chunk alone: if a remove lands between the fetches
  and the last chunk was fetched before it, the read returns every byte it
  was asked for with the punched chunks zero-filled (dc_array.c
  check_short_read_cb; measured on DAOS 2.8.0 and 2.8.1, replicated or not).
  Seen only on an object written moments before: about 1 racing read in
  1,000 at under a second old, 1 in 3,000 at one second, none in 28,800 at
  three seconds or more (haetae, same write load at every age). Why age
  matters is not established. An eviction normally removes objects far older
  than that, so this is a narrow case -- but the wrong bytes arrive as a
  hit, and avoiding it costs the load path nothing. The lock below keeps
  this server's ``delete()`` away from its own loads; nothing keeps another
  server's away, and it shares the container.
* So nothing here removes an object a reader may hold. ``delete()`` renames
  it into ``<root>/.trash`` -- the directory entry moves, the object is not
  touched, a read already under way completes -- and a reaper removes trash
  entries ``delete_grace_s`` (default 10) after they got there. A path opened
  after the rename is simply absent: a miss. The load path pays nothing.
  Every server sharing a root must run this; one that removes directly
  brings the race back for the others.
* ``verify_checksum`` (default off) adds a 16-byte trailer (magic, CRC-32,
  length) after the payload and makes a load a hit only if the CRC matches.
  For a container something else may delete from (an operator, a cleanup
  job): it costs a pass over every loaded byte, 3-35 % of load throughput.
  The two layouts differ in size, so servers on one root must agree.
* Idempotent store: an object that already exists with the right size is
  skipped. Writers race benignly; the last complete write wins and both are
  identical by construction (same key == same content).
* Locking is client-side reference counting, as in LMCache's own
  ``native_connector_l2_adapter``: DAOS does not evict behind our back, so a
  lock only has to stop *our* ``delete()`` from removing an object that a
  prefetch is about to load.
* ``"rank_guard": true`` swaps DFS for :class:`.guarded_kv.GuardedKV` -- the
  same calls over the rank guard, for an rd_fac 0 ``self_heal:none`` pool where
  a rebooting node should cost misses, not stalls. See guarded_kv.py for why
  its loads and stores go through a private buffer.
* Blocking libdfs calls run on a private thread pool; ``dfs_sys_read`` /
  ``dfs_sys_write`` release the GIL, so per-key I/O inside a task really does
  overlap.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import os
import math
import re
import struct
import threading
import time
import zlib
from typing import Any, Callable, Dict, List, Optional

try:  # LMCache >= 0.5.9 moved logging under v1.common
    from lmcache.v1.common.logging import init_logger
except ImportError:  # 0.5.2 .. 0.5.8
    from lmcache.logging import init_logger
try:  # LMCache >= 0.5.5 moved Bitmap into its native module
    from lmcache.lmcache_native import Bitmap
except ImportError:  # 0.5.2
    from lmcache.native_storage_ops import Bitmap
from lmcache.v1.distributed.api import MemoryLayoutDesc, ObjectKey
from lmcache.v1.distributed.internal_api import L2StoreResult
from lmcache.v1.distributed.l2_adapters.base import L2AdapterInterface, L2TaskId
from lmcache.v1.distributed.l2_adapters.config import (
    L2AdapterConfigBase,
    register_l2_adapter_type,
)
from lmcache.v1.distributed.l2_adapters.factory import register_l2_adapter_factory
from lmcache.v1.platform import create_event_notifier

try:  # LMCache >= 0.5.7: every L2 adapter reports where its bytes live
    from lmcache.v1.distributed.api import MemoryResidency, MemorySegment, MemoryTags
except ImportError:  # 0.5.2 .. 0.5.6 have no memory tags
    MemoryTags = None

from ..dfs_binding import DaosError, DfsSys, warm_up_all_targets
from ..rank_guard import Breaker, S1BucketStore
from .guarded_kv import GuardedKV

logger = init_logger(__name__)

ADAPTER_TYPE = "daos"

# Same wire format as native_connector_l2_adapter / fs_l2_adapter so keys stay
# reversible and greppable. ObjectKey forbids '@' in its string fields, so the
# separator is unambiguous. '/' is legal in model names (HF ids) and would
# create directories, so it is folded to '_'.
_SEP = "@"


# Trailer after the payload: magic, CRC-32 of the payload, payload length.
# zlib's CRC-32 releases the GIL and runs at ~25 GB/s per thread on zlib-ng
# (1 GB/s on zlib 1.2.11), against a link that gives one I/O thread 1-3 GB/s.
_TRAILER = struct.Struct("<4sIQ")
_TRAILER_MAGIC = b"LDK1"
_TRAILER_LEN = _TRAILER.size

# Trash entries are named for the moment they may be removed, by the clock of
# the server that put them there. Another server's reaper adds this much
# before acting on it, for the difference between the two clocks.
_CLOCK_SKEW_S = 2.0

# In a key's queue of put-off work, next to store tasks: a delete of that key.
_DELETE = object()
# _store_one return value when a store failed *and* removed the physical object
# (so any prior announced accounting for that name must be dropped).
_STORE_FAILED_REMOVED = -2


# Explicit tag for percent-encoded cache_salt (used ONLY when cache_salt
# contains '/'). ObjectKey forbids '@' in its string fields, so a 6-part
# name ``model@rank@group@chunk@s1@<encoded>`` is disjoint from all 4-part
# and 5-part legacy names: pre-existing objects whose cache_salt contains
# literal '%' (e.g. ``a%25b``) keep their exact 5-part filename and stay
# lookup-, scan-, and delete-compatible across upgrades.
_SALT_ENC_TAG = "s1"


def _encode_salt(salt: str) -> str:
    """Reversible encoding for cache_salt values containing '/'."""
    return salt.replace("%", "%25").replace("/", "%2F")


def _decode_salt(token: str) -> str:
    return re.sub(
        r"%(2[Ff]|25)",
        lambda m: "/" if m.group(1).upper() == "2F" else "%",
        token,
    )


def _key_to_name(key: ObjectKey) -> str:
    model = key.model_name.replace("/", "_")
    base = (
        f"{model}{_SEP}{key.kv_rank:08x}{_SEP}{key.object_group_id:x}"
        f"{_SEP}{key.chunk_hash.hex()}"
    )
    if key.cache_salt:
        if "/" in key.cache_salt:
            return f"{base}{_SEP}{_SALT_ENC_TAG}{_SEP}{_encode_salt(key.cache_salt)}"
        return f"{base}{_SEP}{key.cache_salt}"
    return base


def _name_to_key(name: str) -> Optional[ObjectKey]:
    """Inverse of :func:`_key_to_name`, or None for anything that is not a key
    (the warm-up probe, ``.trash``, a stray file).

    4-part and 5-part names are the original wire format (no salt, or plain
    ``cache_salt`` without ``/``), kept verbatim so pre-existing objects --
    including salts with literal ``%`` such as ``a%25b`` -- remain directly
    addressable across upgrades. When ``cache_salt`` contains ``/`` (older
    LMCache releases), :func:`_key_to_name` writes a distinct 6-part name
    tagged with ``s1`` and percent-encodes ``%`` and ``/`` so ``tenant/a``
    stays distinct from ``tenant_a`` and round-trips losslessly into
    ``bytes_by_cache_salt``.

    The model-name ``/`` -> ``_`` fold is not reversible, so a model id such
    as ``Qwen/Qwen3-14B`` comes back as ``Qwen_Qwen3-14B``. That key still
    maps to the same object (``_key_to_name`` of it is the same name), and
    locks, in-flight stores, and accounting are keyed by physical DFS name
    (with the announced ``ObjectKey`` retained alongside its size) so the
    folded alias and the live key coordinate cleanly. What it loses is
    recency -- a live request touches the real key, not this alias -- so a
    pre-existing object is evicted in scan order, before anything stored or
    touched since the start.
    """
    parts = name.split(_SEP)
    if len(parts) not in (4, 5, 6) or not parts[0]:
        return None
    if len(parts) == 5:
        salt = parts[4]
        if not salt or "/" in salt:
            return None
    elif len(parts) == 6:
        if parts[4] != _SALT_ENC_TAG:
            return None
        salt = _decode_salt(parts[5])
        if "/" not in salt or _encode_salt(salt) != parts[5]:
            return None
    else:
        salt = ""
    try:
        rank = int(parts[1], 16)
        group = int(parts[2], 16)
        chunk = bytes.fromhex(parts[3])
        key = ObjectKey(
            chunk_hash=chunk,
            model_name=parts[0],
            kv_rank=rank,
            object_group_id=group,
            cache_salt=salt,
        )
    except ValueError:
        return None
    # Guarantee canonical round-trip: every accepted physical DFS name must
    # map back to itself via _key_to_name(key) so lookup, delete, and
    # listener replay always target the exact physical file.
    if _key_to_name(key) != name:
        return None
    return key


def _expected_bytes(layout: Optional[MemoryLayoutDesc]) -> Optional[int]:
    """Byte size implied by a MemoryLayoutDesc, or None if unknown."""
    if layout is None:
        return None
    try:
        import torch  # noqa: PLC0415  (only needed for element sizes)

        total = 0
        for shape, dtype in zip(layout.shapes, layout.dtypes):
            total += math.prod(shape) * torch.empty(0, dtype=dtype).element_size()
        return total
    except Exception:  # pragma: no cover - advisory only
        return None


class _FairDispatcher:
    """Round-robin key scheduler across concurrent load tasks.

    ``pool.map`` per task is FIFO by task: with 12 requests in flight on a
    saturated 34 GB/s link the first task finishes in ~25 ms and the last in
    ~230 ms, so TTFT p95 is ~2x p50 (measured: 235 / 465 ms). Interleaving
    the keys of all active tasks one-by-one makes the tasks progress
    together (processor sharing): p95 drops toward the wave time at the cost
    of a higher p50. Total throughput is unchanged -- the link is the limit.
    """

    def __init__(self, pool: concurrent.futures.ThreadPoolExecutor, slots: int):
        self._pool = pool
        self._slots = threading.Semaphore(slots)
        self._cv = threading.Condition()
        self._queues: Dict[int, Any] = {}   # token -> deque of (idx, item, fn, state)
        self._order: List[int] = []
        self._rr = 0
        self._next = 0
        self._stop = False
        self._thread = threading.Thread(target=self._loop, name="daos-l2-fair", daemon=True)
        self._thread.start()

    def run(self, fn, items) -> list:
        """Schedule ``fn`` over ``items`` fairly against other callers; block
        until all complete; return results in input order."""
        import collections
        n = len(items)
        state = {"results": [None] * n, "left": n, "done": threading.Event()}
        if n == 0:
            return []
        with self._cv:
            token = self._next
            self._next += 1
            self._queues[token] = collections.deque(
                (i, it, fn, state) for i, it in enumerate(items))
            self._order.append(token)
            self._cv.notify()
        state["done"].wait()
        return state["results"]

    def _loop(self) -> None:
        while not self._stop:
            with self._cv:
                while not self._order and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                # next non-empty queue in round-robin order
                self._rr %= len(self._order)
                token = self._order[self._rr]
                q = self._queues[token]
                idx, item, fn, state = q.popleft()
                if q:
                    self._rr += 1
                else:
                    del self._queues[token]
                    self._order.pop(self._rr)
            self._slots.acquire()          # wait for an I/O slot
            self._pool.submit(self._one, fn, item, idx, state)

    def _one(self, fn, item, idx, state) -> None:
        try:
            state["results"][idx] = fn(item)
        except Exception as e:  # pragma: no cover
            logger.warning("fair dispatcher item failed: %s", e)
            state["results"][idx] = False
        finally:
            self._slots.release()
            with self._cv:
                state["left"] -= 1
                if state["left"] == 0:
                    state["done"].set()

    def close(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()


class DaosL2AdapterConfig(L2AdapterConfigBase):
    """``--l2-adapter`` JSON for the DAOS adapter::

        {"type": "daos", "pool": "attr1", "container": "kvlmc5",
         "root": "/mp", "workers": 8, "max_capacity_gb": 0,
         "verify_size": true, "delete_grace_s": 10,
         "verify_checksum": false}
    """

    def __init__(
        self,
        pool: str,
        container: str,
        sys: Optional[str] = None,
        root: str = "/mp",
        workers: int = 8,
        max_capacity_gb: float = 0.0,
        verify_size: bool = True,
        verify_checksum: bool = False,
        # Has to outlast one read, open to last byte: 3-10 ms for a 28 MiB
        # object, 230 ms at worst under mixed load on haetae. 10 s is ~40x
        # that; 2 s measured clean over 19,200 racing loads. What it does not
        # cover is a read stalled longer than this by an outage that then
        # completes.
        delete_grace_s: float = 10.0,
        # Defaulted off, which meant the status thread never started and a
        # default deployment reported nothing at all. 60 s is quiet enough to
        # leave on and frequent enough that an outage is noticed within a
        # minute; 0 still disables it.
        status_interval_s: float = 60.0,
        task_workers: int = 32,
        load_schedule: str = "fifo",
        probe_chunks: int = 64,
        rank_guard: bool = False,
        guard: Optional[dict] = None,
        scan_on_start: Optional[bool] = None,
    ):
        self.pool = pool
        self.container = container
        self.sys = sys
        self.root = root.rstrip("/") or "/"
        self.workers = workers
        self.max_capacity_gb = max_capacity_gb
        self.verify_size = verify_size
        self.verify_checksum = verify_checksum
        self.delete_grace_s = delete_grace_s
        self.status_interval_s = status_interval_s
        self.task_workers = task_workers
        self.load_schedule = load_schedule
        self.probe_chunks = probe_chunks
        self.rank_guard = rank_guard
        self.guard = dict(guard or {})
        # None = scan iff there is a capacity to account against.
        self.scan_on_start = (
            max_capacity_gb > 0 if scan_on_start is None else scan_on_start
        )

    @classmethod
    def from_dict(cls, d: dict) -> "DaosL2AdapterConfig":
        pool = d.get("pool")
        container = d.get("container")
        if not isinstance(pool, str) or not pool:
            raise ValueError("daos: 'pool' must be a non-empty string")
        if not isinstance(container, str) or not container:
            raise ValueError("daos: 'container' must be a non-empty string")
        sysname = d.get("sys")
        if sysname is not None and not isinstance(sysname, str):
            raise ValueError("daos: 'sys' must be a string")
        root = d.get("root", "/mp")
        if not isinstance(root, str) or not root.startswith("/"):
            raise ValueError("daos: 'root' must be an absolute DFS path")
        workers = d.get("workers", 8)
        if not isinstance(workers, int) or workers <= 0:
            raise ValueError("daos: 'workers' must be a positive integer")
        cap = d.get("max_capacity_gb", 0)
        if not isinstance(cap, (int, float)) or cap < 0:
            raise ValueError("daos: 'max_capacity_gb' must be >= 0")
        verify_size = d.get("verify_size", True)
        if not isinstance(verify_size, bool):
            raise ValueError("daos: 'verify_size' must be a boolean")
        verify_checksum = d.get("verify_checksum", False)
        if not isinstance(verify_checksum, bool):
            raise ValueError("daos: 'verify_checksum' must be a boolean")
        grace = d.get("delete_grace_s", 10)
        if not isinstance(grace, (int, float)) or isinstance(grace, bool) or grace < 0:
            raise ValueError("daos: 'delete_grace_s' must be >= 0")
        status_interval = d.get("status_interval_s", 0)
        if not isinstance(status_interval, (int, float)) or status_interval < 0:
            raise ValueError("daos: 'status_interval_s' must be >= 0")
        task_workers = d.get("task_workers", 32)
        if not isinstance(task_workers, int) or task_workers <= 0:
            raise ValueError("daos: 'task_workers' must be a positive integer")
        load_schedule = d.get("load_schedule", "fifo")
        if load_schedule not in ("fifo", "fair"):
            raise ValueError("daos: 'load_schedule' must be 'fifo' or 'fair'")
        probe_chunks = d.get("probe_chunks", 64)
        if not isinstance(probe_chunks, int) or probe_chunks < 0:
            raise ValueError("daos: 'probe_chunks' must be a non-negative integer")
        rank_guard = d.get("rank_guard", False)
        if not isinstance(rank_guard, bool):
            raise ValueError("daos: 'rank_guard' must be a boolean")
        scan_on_start = d.get("scan_on_start")
        if scan_on_start is not None and not isinstance(scan_on_start, bool):
            raise ValueError("daos: 'scan_on_start' must be a boolean")
        guard = {}
        for k, typ in (("buckets", int), ("deadline", (int, float)),
                       ("write_deadline", (int, float)), ("min_bw", (int, float)),
                       ("max_open", (int, float)), ("relocate_budget_gb", (int, float)),
                       ("space_poll", (int, float)), ("admit_new_at", (int, float)),
                       ("admit_all_at", (int, float))):
            if "guard_" + k in d:
                v = d["guard_" + k]
                if not isinstance(v, typ) or isinstance(v, bool) or v <= 0:
                    raise ValueError("daos: 'guard_%s' must be a positive number" % k)
                guard[k] = v
        if "guard_punch_hold" in d:
            v = d["guard_punch_hold"]
            if not isinstance(v, bool):
                raise ValueError("daos: 'guard_punch_hold' must be a boolean")
            guard["punch_hold"] = v
        if "guard_relocate" in d:
            v = d["guard_relocate"]
            if not isinstance(v, bool):
                raise ValueError("daos: 'guard_relocate' must be a boolean")
            guard["relocate"] = v
        if "guard_oclass" in d:
            v = d["guard_oclass"]
            if not isinstance(v, str) or not v:
                raise ValueError("daos: 'guard_oclass' must be a non-empty string")
            guard["oclass"] = v
        cfg = cls(
            pool=pool,
            container=container,
            sys=sysname,
            root=root,
            workers=workers,
            max_capacity_gb=float(cap),
            verify_size=verify_size,
            verify_checksum=verify_checksum,
            delete_grace_s=float(grace),
            status_interval_s=float(status_interval),
            task_workers=task_workers,
            load_schedule=load_schedule,
            probe_chunks=probe_chunks,
            rank_guard=rank_guard,
            guard=guard,
            scan_on_start=scan_on_start,
        )
        # Optional common sub-configs handled by the base class parsers.
        cfg.eviction_config = cls._parse_eviction_config(d)
        cfg.persist_config = cls._parse_persist_config(d)
        cfg.serde_config = cls._parse_serde_config(d)
        return cfg

    @classmethod
    def help(cls) -> str:
        return (
            "DAOS L2 adapter config fields:\n"
            "- pool (str): DAOS pool label or UUID (required)\n"
            "- container (str): POSIX container label or UUID (required)\n"
            "- sys (str): DAOS system name (optional)\n"
            "- root (str): DFS directory holding the objects "
            "(optional, default '/mp')\n"
            "- workers (int): I/O threads (optional, default 8)\n"
            "- load_schedule ('fifo'|'fair'): how concurrent load tasks share the I/O "
            "threads. fifo (default) minimises mean latency; fair interleaves keys "
            "across tasks so TTFT p95 approaches p50 under saturation\n"
            "- task_workers (int): concurrent tasks admitted (optional, default 32). "
            "Must exceed the number of requests the server keeps in flight, or "
            "the excess requests queue a whole task time behind the others\n"
            "- max_capacity_gb (number): declared capacity for global "
            "eviction; 0 = unbounded (optional)\n"
            "- verify_size (bool): treat size mismatches as misses "
            "(optional, default true)\n"
            "- delete_grace_s (number): delete() renames the object into "
            "<root>/.trash and removes it this many seconds later (optional, "
            "default 10; 0 removes at once). A DAOS read that overlaps a remove "
            "returns full length with zero-filled chunks; the rename leaves "
            "reads under way intact. Space comes back after the grace period. "
            "Every server sharing a root must use it; not applied with rank_guard\n"
            "- verify_checksum (bool): store a CRC-32 trailer after each payload "
            "and treat a load whose bytes do not match it as a miss (optional, "
            "default false). For a container that something other than these "
            "servers deletes from; costs 3-35 % of load throughput. Every "
            "server sharing a root must use the same value; not applied with "
            "rank_guard\n"
            "- status_interval_s (number): log report_status() this often "
            "while active; 0 disables (optional). The MP server's own "
            "--enable-extra-logging needs observability, which the image lacks\n"
            "- rank_guard (bool): store keys through the rank guard (S1 buckets, "
            "per-request deadline, per-rank breaker) instead of DFS, for an "
            "rd_fac 0 self_heal:none pool where a rebooting node should cost "
            "misses, not stalls. The container must be non-POSIX (optional, "
            "default false). guard_buckets / guard_deadline / "
            "guard_write_deadline / guard_min_bw tune it (see rank_guard.py). "
            "guard_oclass (default S1) picks the buckets' object class: any other "
            "class (e.g. EC_2P1G1 on an rd_fac 1 pool) spreads a bucket over "
            "ranks and the breaker covers the whole pool. guard_max_open "
            "(default 60 s) is the longest a breaker stays open between probes. "
            "guard_relocate (default false) writes keys whose home rank is down "
            "to another rank's bucket and reads them back from there "
            "(S1 buckets only, doc/RANK-GUARD-RELOCATION.md). "
            "guard_relocate_budget_gb (default a quarter of max_capacity_gb) bounds "
            "what is relocated for one down rank before its keys' writes are dropped. "
            "guard_space_poll (default 10 s) reads each bucket target's free share; "
            "guard_admit_new_at / guard_admit_all_at (0.15 / 0.05) refuse relocated / all "
            "writes to a target under them; guard_punch_hold (default true) holds deletes "
            "while a rank is down (doc/EVICTION-DESIGN.md)\n"
            "- scan_on_start (bool): enumerate pre-existing DFS objects under root on "
            "start-up so byte accounting and eviction cover objects left by earlier runs "
            "(optional, default true when max_capacity_gb > 0; not supported with rank_guard)\n"
            "- eviction / persist_enabled / serde: common L2 options"
        )


class DaosL2Adapter(L2AdapterInterface):
    def __init__(
        self,
        config: DaosL2AdapterConfig,
        dfs_factory: Optional[Callable[[], Any]] = None,
    ):
        super().__init__(max_capacity_bytes=int(config.max_capacity_gb * (1 << 30)))
        self._config = config
        self._root = config.root
        self._verify_size = config.verify_size
        # The guarded store moves whole objects at offset 0 through its own
        # layout (payload akey + length akey); a trailer has nowhere to go
        # there, and its read path is not the DFS one the defect was found in.
        self._cksum = bool(config.verify_checksum) and not config.rank_guard
        if config.verify_checksum and config.rank_guard:
            logger.warning("daos: verify_checksum is not applied with rank_guard")
        self._tail = _TRAILER_LEN if self._cksum else 0
        # A DFS object's size is the highest byte written, so a store writes
        # its last byte on its own, after everything else succeeded: an object
        # that a failed store left behind is then always short, which every
        # size check on every server takes for a miss. The guarded store
        # writes whole objects only (its length akey goes last already).
        self._seal_last = not config.rank_guard
        self._chunk: Optional[int] = None
        # Physical DFS object names (_key_to_name(key)) are used as the map
        # keys below so an alias restored by start-up scan ('/' folded to '_')
        # shares locks, in-flight serialization, suspect state, and byte
        # accounting with the live ObjectKey.
        self._suspect: set = set()
        # Names this server has announced as stored, mapped to
        # (announced_ObjectKey, payload_size): retaining the exact ObjectKey
        # that was announced ensures size replacements and deletes always
        # remove the exact key registered with listeners (e.g. a folded scan
        # alias) instead of leaving stale eviction candidates behind.
        self._announced: Dict[str, tuple] = {}
        # Names a store/delete of this server is holding now, each with the
        # tasks put off until it is done.
        self._storing: Dict[str, list] = {}

        if dfs_factory is None and config.rank_guard:
            # As in DaosConnector: rank_guard logs breaker transitions, zombie
            # reaps and "S1BucketStore ready" (the cache coming on after a
            # start-up during an outage) on a stdlib logger with no handler,
            # where INFO is dropped. Send them where this module's lines go.
            rg_log = logging.getLogger("lmcache_daos.rank_guard")
            if not rg_log.handlers and logger.handlers:
                for h in logger.handlers:
                    rg_log.addHandler(h)
                rg_log.setLevel(logging.INFO)
                rg_log.propagate = False

            def dfs_factory():
                g = config.guard
                return GuardedKV(S1BucketStore(
                    config.pool, config.container, sys=config.sys,
                    nbuckets=g.get("buckets", 64), deadline=g.get("deadline", 0.5),
                    write_deadline=g.get("write_deadline", 10.0),
                    min_bw=g.get("min_bw", 50e6),
                    oclass=g.get("oclass", "S1"),
                    relocate=g.get("relocate", False),
                    # bytes relocated for one down rank; default a quarter of L2
                    relocate_budget=int(g.get("relocate_budget_gb", config.max_capacity_gb / 4)
                                        * (1 << 30)) or None,
                    space_poll=g.get("space_poll", 10.0),
                    admit_new_at=g.get("admit_new_at", 0.15),
                    admit_all_at=g.get("admit_all_at", 0.05),
                    punch_hold=g.get("punch_hold", True),
                    breaker=Breaker(max_open_secs=g.get("max_open", 60.0))))
        factory = dfs_factory or (
            lambda: DfsSys(pool=config.pool, cont=config.container, sys=config.sys)
        )
        self._dfs = factory()
        if self._root != "/":
            self._dfs.mkdir_p(self._root)

        # Two pools on purpose. A task thread fans its keys out to the I/O
        # pool and waits for them; if both ran on one pool, N concurrent
        # tasks would occupy all N workers and wait forever for sub-work that
        # can never be scheduled (classic executor self-deadlock).
        #
        # The task pool must be *wider* than the server's request
        # concurrency: a task that cannot get a thread is not even submitted
        # to the I/O pool and pays a whole task duration extra. Measured on
        # client-5 (12 inflight, 8 task threads): a burst of 12 requests at
        # ~2x latency every run -- the p95 tail. Task threads are cheap
        # (they block on futures), so default to 32.
        self._tasks = concurrent.futures.ThreadPoolExecutor(
            max_workers=config.task_workers,
            thread_name_prefix="daos-l2-task",
        )
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=config.workers, thread_name_prefix="daos-l2-io"
        )
        # Metadata ops (stat for lookup, remove for delete) get their own
        # small pool: a 16-key lookup queued behind 640 MiB of bulk reads on
        # the I/O pool inflated request latency by a whole load time.
        self._meta = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(4, config.workers), thread_name_prefix="daos-l2-meta"
        )
        self._fair = (_FairDispatcher(self._pool, config.workers)
                      if config.load_schedule == "fair" else None)
        self._warm_up()

        # Deferred delete (module docstring). Needs rename, which the guarded
        # store's dkey namespace does not have.
        self._grace = 0.0
        self._trash = (self._root if self._root != "/" else "") + "/.trash"
        self._trash_seq = 0
        self._trash_id = os.urandom(4).hex()     # pids repeat across hosts
        self._root_h = self._trash_h = None
        self._reaper = None
        self._reaper_wake = threading.Event()
        if config.delete_grace_s > 0 and not config.rank_guard:
            if hasattr(self._dfs, "move") and hasattr(self._dfs, "lookup"):
                self._dfs.mkdir_p(self._trash)
                self._root_h = self._dfs.lookup(self._root)
                self._trash_h = self._dfs.lookup(self._trash)
                self._grace = float(config.delete_grace_s)
            else:
                logger.warning("daos: backend has no rename; delete_grace_s not applied")
        elif config.delete_grace_s > 0:
            logger.warning("daos: delete_grace_s is not applied with rank_guard")

        self._store_efd = create_event_notifier()
        self._lookup_efd = create_event_notifier()
        self._load_efd = create_event_notifier()

        self._lock = threading.Lock()
        self._next_task_id: L2TaskId = 0
        self._completed_store: Dict[L2TaskId, L2StoreResult] = {}
        self._completed_lookup: Dict[L2TaskId, Bitmap] = {}
        self._completed_load: Dict[L2TaskId, Bitmap] = {}
        self._locks: Dict[str, int] = {}
        self._inflight = 0
        # Lock hierarchy: _scan_lock (outer) -> _lock (inner). Never acquire
        # _scan_lock while holding _lock.
        self._scan_lock = threading.Lock()
        self._scan_seen: Optional[set] = None
        self._scan_published = True
        self._scanned: Optional[List[str]] = None
        self._scan_thread: Optional[threading.Thread] = None
        self._scan_close_timeout_s = 30.0
        self._dfs_close_lock = threading.Lock()
        self._scan_active = False
        self._defer_dfs_close = False
        self._dfs_closed = False
        self._stats = {
            "store_tasks": 0, "store_keys": 0, "store_skipped": 0,
            "store_failed_keys": 0, "lookup_tasks": 0, "lookup_hits": 0,
            "lookup_misses": 0, "load_tasks": 0, "load_ok": 0,
            "load_failed": 0, "deleted": 0, "errors": 0,
            # Misses by design, not errors: bytes that arrived at full length
            # and failed the CRC, and objects with no (or a foreign) trailer.
            "load_checksum_mismatch": 0, "load_no_trailer": 0,
            "store_rewritten": 0, "store_deferred": 0, "delete_deferred": 0,
            # A store that failed part-way: what it left taken away, or (when
            # even that failed) left in place and marked for a rewrite.
            "store_failed_cleared": 0, "store_failed_left": 0,
            # Deferred delete: renamed into the trash / removed from it by
            # this server (another server may reap what this one trashed).
            "trashed": 0, "reaped": 0,
            "load_bytes": 0, "load_seconds": 0.0, "lookup_seconds": 0.0,
            "store_bytes": 0, "store_seconds": 0.0,
            # Counts alone cannot tell an outage from an idle node: when DAOS
            # goes away the adapter turns every error into a miss and the task
            # counters simply stop moving, which looks exactly like nobody
            # asking. These three carry the timeline that separates them.
            #
            # errors_by_op splits what "errors" lumps together, because
            # "stores are failing" and "loads are failing" are different
            # tickets, and last_error keeps the text so the operator does not
            # have to go find the log line that already scrolled past.
            "errors_by_op": {"store": 0, "lookup": 0, "load": 0, "delete": 0},
            "last_ok": 0.0,
            "last_error": "",
            "last_error_at": 0.0,
            "scan": {
                "state": "off", "objects": 0, "bytes": 0,
                "skipped": 0, "seconds": 0.0,
            },
        }
        self._closing = False
        if self._grace > 0:
            self._reaper = threading.Thread(target=self._reap_loop,
                                            name="daos-l2-reaper", daemon=True)
            self._reaper.start()
        self._start_scan()
        self._status_thread = None
        if config.status_interval_s > 0:
            self._status_thread = threading.Thread(
                target=self._status_loop, args=(config.status_interval_s,),
                name="daos-l2-status", daemon=True,
            )
            self._status_thread.start()
        logger.info(
            "DaosL2Adapter: pool=%s container=%s root=%s workers=%d "
            "capacity=%d verify_size=%s delete_grace_s=%g verify_checksum=%s "
            "schedule=%s rank_guard=%s",
            config.pool, config.container, self._root, config.workers,
            self._max_capacity_bytes, self._verify_size, self._grace, self._cksum,
            config.load_schedule, config.rank_guard,
        )

    def _warm_up(self) -> None:
        """Open a transport connection to EVERY target before serving.

        Root cause of the 14-17 s stalls seen on ``ucx+rc_v`` (MP-MODE-PLAN
        7.7e): mercury NA-UCX connects to a server xstream lazily, on the
        first RPC to it, through rdma_cm. When that first contact happens in
        the middle of a store -- the client->server direction is then saturated
        by the servers' RDMA reads on a lossy RoCE fabric -- the CM ``RTU``
        message is dropped, the server's endpoint stays half-open until the
        kernel CM retransmits ``REP`` (~16 s), and every RPC to that one
        rank:tag waits. The 16-chunk S16 probe used before covered only 12 of
        16 targets, so the last four were first contacted by user traffic.

        Fix: create the probe with object class ``SX`` (one shard on every
        target) and read ``probe_chunks`` chunks (>= target count), so all
        connections are established here, while the fabric is quiet and
        before the MP server accepts requests. The probe is per process and
        removed afterwards; ``probe_chunks: 0`` disables the warm-up.
        """
        nchunks = int(getattr(self._config, "probe_chunks", 64) or 0)
        if nchunks <= 0 or getattr(self._config, "rank_guard", False):
            # The probe writes DFS files; the guarded store has none, and its
            # own connect runs in the background (it may be waiting out an
            # outage, where a pool connect does not complete).
            return
        path = f"{self._root}/.daos-l2-probe.{os.getpid()}"
        t0 = time.monotonic()
        try:
            r = warm_up_all_targets(self._dfs, path, nchunks, self._pool)
            logger.info("DaosL2Adapter warm-up: SX probe, %d targets contacted in %.1f ms, "
                        "%d chunk writes+reads (%d ok), total %.1f ms",
                        r["n"], r["connect_ms"], r["n"], r["ok"], r["total_ms"])
        except Exception as e:  # pragma: no cover - best effort
            logger.warning("DaosL2Adapter warm-up failed (%s) after %.1f ms",
                           e, (time.monotonic() - t0) * 1e3)

    # -- start-up scan ------------------------------------------------------
    def _start_scan(self) -> None:
        if not self._config.scan_on_start:
            return
        if self._config.rank_guard or not hasattr(self._dfs, "iterdir"):
            if self._config.rank_guard:
                logger.warning("daos: scan_on_start is not supported with rank_guard")
            with self._lock:
                self._stats["scan"]["state"] = "unsupported"
            return
        with self._lock:
            self._scan_seen = set()
            self._scan_published = False
            self._stats["scan"]["state"] = "running"
        with self._dfs_close_lock:
            self._scan_active = True
        self._scan_thread = threading.Thread(
            target=self._scan_run, name="daos-l2-scan", daemon=True
        )
        self._scan_thread.start()

    def _scan_run(self) -> None:
        t0 = time.monotonic()
        names: List[str] = []
        keys: List[ObjectKey] = []
        sizes_out: List[int] = []
        skipped = 0
        state = "done"

        def stat_one(name: str):
            try:
                return self._dfs.stat_size(f"{self._root}/{name}")
            except (DaosError, OSError):
                return None

        batch: List[str] = []

        def flush() -> None:
            nonlocal skipped
            if self._closing:
                batch.clear()
                return
            try:
                res = list(self._meta.map(stat_one, batch))
            except RuntimeError:
                batch.clear()
                return
            for name, sz in zip(batch, res):
                if sz is None or sz <= self._tail:
                    skipped += 1
                    continue
                k = _name_to_key(name)
                if k is None:
                    skipped += 1
                    continue
                names.append(name)
                keys.append(k)
                sizes_out.append(sz - self._tail)
            batch.clear()

        try:
            it = iter(self._dfs.iterdir(self._root))
            try:
                for name in it:
                    if self._closing:
                        state = "aborted"
                        break
                    if _name_to_key(name) is None:
                        skipped += 1
                        continue
                    batch.append(name)
                    if len(batch) >= 1024:
                        flush()
                if batch and state == "done" and not self._closing:
                    flush()
                elif self._closing:
                    state = "aborted"
            finally:
                # Close the iterator explicitly so libdfs releases the native
                # directory handle BEFORE self._dfs.close() can ever run.
                close_it = getattr(it, "close", None)
                if close_it is not None:
                    close_it()
        except Exception as e:
            logger.warning(
                "DaosL2Adapter start-up scan failed after %d objects: %s",
                len(keys), e,
            )
            # Not _note_error: health is about serving, and a failed scan only
            # means older objects stay uncounted, as before this existed.
            state = "failed"
        finally:
            pub_keys: List[ObjectKey] = []
            pub_sizes: List[int] = []
            with self._scan_lock:
                with self._lock:
                    seen = self._scan_seen or set()
                    self._scan_seen = None
                    keep = [
                        i for i, n in enumerate(names)
                        if n not in seen and n not in self._announced
                    ]
                    pub_names = [names[i] for i in keep]
                    pub_keys = [keys[i] for i in keep]
                    pub_sizes = [sizes_out[i] for i in keep]
                    if state != "aborted":
                        for idx in keep:
                            self._announced[names[idx]] = (keys[idx], sizes_out[idx])
                        self._scanned = pub_names
                if state != "aborted" and pub_keys:
                    # Under _scan_lock (not _lock) so register_listener()
                    # cannot slip in between: every listener gets these keys
                    # exactly once.
                    self._notify_keys_stored(pub_keys, pub_sizes)
                self._scan_published = True

            total = sum(pub_sizes)
            secs = time.monotonic() - t0
            with self._lock:
                self._stats["scan"] = {
                    "state": state, "objects": len(pub_keys),
                    "bytes": total, "skipped": skipped,
                    "seconds": round(secs, 1),
                }
            logger.info(
                "DaosL2Adapter start-up scan %s: %d objects, %.1f GiB already in %s "
                "(%d other entries skipped) in %.1f s; capacity %.1f GiB",
                state, len(pub_keys), total / (1 << 30), self._root, skipped, secs,
                self._max_capacity_bytes / (1 << 30),
            )
            if self._max_capacity_bytes and total > self._max_capacity_bytes:
                logger.warning(
                    "DaosL2Adapter: %.1f GiB from earlier runs exceeds max_capacity_gb "
                    "%.1f; eviction will delete the excess",
                    total / (1 << 30), self._max_capacity_bytes / (1 << 30),
                )

            with self._dfs_close_lock:
                self._scan_active = False
                should_close = self._defer_dfs_close and not self._dfs_closed
                if should_close:
                    self._dfs_closed = True
            if should_close:
                self._close_dfs_handles()

    def register_listener(self, listener) -> None:
        """Register, and replay surviving scanned keys if the scan already finished."""
        with self._scan_lock:
            super().register_listener(listener)
            if self._scanned:
                with self._lock:
                    live = [
                        self._announced[name]
                        for name in self._scanned
                        if name in self._announced
                    ]
                if live:
                    ks, szs = map(list, zip(*live))
                    try:
                        listener.on_l2_keys_stored(ks, szs)
                    except Exception as e:  # pragma: no cover - listener's problem
                        logger.warning("DaosL2Adapter scan replay to listener failed: %s", e)

    def wait_scan(self, timeout: Optional[float] = None) -> bool:
        """Block until the start-up scan is over (tests, tools)."""
        t = self._scan_thread
        if t is not None:
            t.join(timeout)
            return not t.is_alive()
        return True

    # -- event fds ----------------------------------------------------------
    def get_store_event_fd(self) -> int:
        return self._store_efd.fileno()

    def get_lookup_and_lock_event_fd(self) -> int:
        return self._lookup_efd.fileno()

    def get_load_event_fd(self) -> int:
        return self._load_efd.fileno()

    # -- helpers ------------------------------------------------------------
    def _path(self, key: ObjectKey) -> str:
        return f"{self._root}/{_key_to_name(key)}"

    def _new_task_id(self) -> L2TaskId:
        with self._lock:
            tid = self._next_task_id
            self._next_task_id += 1
            self._inflight += 1
            return tid

    # -- health accounting --------------------------------------------------
    # Both take the lock themselves: they are called from the task pool, the
    # I/O pool and the caller's thread.
    def _note_ok(self) -> None:
        with self._lock:
            self._stats["last_ok"] = time.time()

    def _note_error(self, op: str, err: object) -> None:
        with self._lock:
            self._stats["errors"] += 1
            self._stats["errors_by_op"][op] += 1
            # Type as well as text: a DaosError carries an rc saying which
            # failure this was, and "DaosError: rc=-1005" is a different
            # problem from "OSError: ...".
            self._stats["last_error"] = "%s: %s" % (type(err).__name__, err)
            self._stats["last_error_at"] = time.time()

    def _finish(self) -> None:
        with self._lock:
            self._inflight -= 1

    @staticmethod
    def _cbuf(obj) :
        """ctypes view aliasing the MemoryObj payload (no copy)."""
        mv = obj.byte_array
        n = len(mv)
        return (ctypes.c_char * n).from_buffer(mv), n

    # -- deferred delete ----------------------------------------------------
    def _discard(self, path: str) -> bool:
        """Take ``path`` out of the namespace without touching its object.
        True if it was there. With no grace period this is a plain remove."""
        if self._grace <= 0:
            return self._dfs.remove(path)
        with self._lock:
            self._trash_seq += 1
            seq = self._trash_seq
        # When it may be removed (ms) is in the name, decided here with *this*
        # server's grace period: a reaper elsewhere, or this one restarted
        # with another setting, must not cut it short. No original name: key
        # names run up to the 255-byte limit already.
        name = "%x.%s.%x" % (int((time.time() + self._grace) * 1000), self._trash_id, seq)
        try:
            self._dfs.move(self._root_h, path.rsplit("/", 1)[1], self._trash_h, name)
        except OSError as e:
            if e.errno == 2:                 # another server got there first
                return False
            raise
        with self._lock:
            self._stats["trashed"] += 1
        return True

    def _reap_once(self) -> int:
        """Remove trash entries that are due, whoever put them there. Returns
        how many this call removed."""
        n = 0
        for name in list(self._dfs.iterdir(self._trash)):
            if self._closing:
                break                        # close() is waiting for us
            try:
                due = int(name.split(".", 1)[0], 16) / 1000.0
                mine = name.split(".")[1] == self._trash_id
            except (ValueError, IndexError):
                continue                     # not ours to judge
            if time.time() < due + (0.0 if mine else _CLOCK_SKEW_S):
                continue
            try:
                if self._dfs.remove(self._trash + "/" + name):
                    n += 1
            except (DaosError, OSError) as e:
                logger.warning("daos trash reap failed %s: %s", name, e)
                self._note_error("delete", e)
        if n:
            with self._lock:
                self._stats["reaped"] += n
        return n

    def _reap_loop(self) -> None:
        # Often enough that space returns within ~1.25 grace periods, never a
        # busy loop, never slower than 15 s.
        interval = min(max(self._grace / 4.0, 0.05), 15.0)
        while not self._closing:
            try:
                self._reap_once()
            except Exception as e:  # pragma: no cover - keep the reaper alive
                logger.warning("daos trash scan failed: %s", e)
            self._reaper_wake.wait(interval)

    def _map(self, fn, items):
        """Run ``fn`` over ``items`` on the pool; return results in order."""
        return list(self._pool.map(fn, items))

    # -- store --------------------------------------------------------------
    def submit_store_task(
        self, keys: List[ObjectKey], objects: List["Any"]
    ) -> L2TaskId:
        tid = self._new_task_id()
        self._tasks.submit(self._execute_store, list(keys), list(objects), tid)
        return tid

    def _store_one(self, item) -> int:
        """Returns payload bytes written (>0), 0 if skipped (already present),
        -1 on error, or ``_STORE_FAILED_REMOVED`` (-2) on error when this store
        removed the physical object from DFS (so stale accounting must be
        dropped). Sizes reported upward are payload sizes throughout; the
        trailer is this module's business."""
        key, obj = item
        name = _key_to_name(key)
        path = f"{self._root}/{name}"
        opened = False
        discarded = False
        try:
            src, n = self._cbuf(obj)
            total = n + self._tail
            have = self._dfs.stat_size(path)
            with self._lock:
                suspect = name in self._suspect
            if have == total and not suspect:
                return 0
            if have is not None:
                # Another size: torn, short, or the other layout. The create
                # below does not truncate, so a longer object would keep its
                # length and never pass the size check again. A suspect one
                # has the right size: rewritten in place, a write that failed
                # part-way would leave it at that size, part old and part new.
                # Another server may be reading it, so it goes the way a
                # delete does.
                discarded = self._discard(path)
            h = self._dfs.open_rdwr_create(path)
            opened = True
            try:
                wrote = self._write_sealed(h, obj, src, n)
            finally:
                self._dfs.close_obj(h)
            if wrote != n:
                logger.warning("daos store short write %s: %d/%d", path, wrote, n)
                removed = self._clear_failed_store(key, path, total)
                return _STORE_FAILED_REMOVED if removed else -1
            if suspect:
                with self._lock:
                    self._suspect.discard(name)
                    self._stats["store_rewritten"] += 1
            return n
        except (DaosError, OSError, ValueError) as e:
            logger.warning("daos store failed %s: %s", path, e)
            self._note_error("store", e)
            if opened:
                removed = self._clear_failed_store(key, path, n + self._tail)
                return _STORE_FAILED_REMOVED if removed else -1
            return _STORE_FAILED_REMOVED if discarded else -1

    def _write_sealed(self, h, obj, src, n: int) -> int:
        """Write the payload (and trailer) so that the object reaches its
        full size only once all of it is there. Returns ``n`` on success.

        A DFS write that fails -- ENOSPC is the usual one -- does not undo
        the chunks that did land, and the chunk that sets the size may be
        among them: the object would have its full length with zero-filled
        chunks in it, which a lookup on any server takes for a hit and a
        load returns as KV data. So the write that sets the size goes last,
        on its own, and within one chunk: one chunk is one dkey, written in
        one update that lands on every replica or on none (DTX). Until it
        lands the object is short: a miss everywhere, and replaced by the
        next store of the key.
        """
        if not self._seal_last:              # guarded: no trailer, whole only
            return self._dfs.write_obj_from(h, 0, n, src)
        chunk = self._chunk_of(h)
        if not self._cksum:
            if n == 0:
                return 0
            if n <= chunk:                   # one chunk: one write is atomic
                return self._dfs.write_obj_from(h, 0, n, src)
            if self._dfs.write_obj_from(h, 0, n - 1, src) != n - 1:
                return -1
            last = (ctypes.c_char * 1).from_buffer_copy(bytes(obj.byte_array[n - 1:n]))
            return n if self._dfs.write_obj_from(h, n - 1, 1, last) == 1 else -1
        tail = _TRAILER.pack(_TRAILER_MAGIC, zlib.crc32(obj.byte_array), n)
        total = n + len(tail)
        if n and self._dfs.write_obj_from(h, 0, n, src) != n:
            return -1
        if chunk and n // chunk == (total - 1) // chunk:
            # The trailer sits in one chunk: written whole, it seals. Writing
            # it after the payload, not before, costs 28 MiB stores from 8
            # threads about a fifth of their rate (DAOS 2.8.0, cxl2; one
            # thread and objects of 1 MiB or less: no change). Not explained;
            # the trailer is off by default.
            parts = [(n, tail)]
        else:                                # it straddles two chunks
            parts = [(n, tail[:-1]), (total - 1, tail[-1:])]
        for off, part in parts:
            buf = (ctypes.c_char * len(part)).from_buffer_copy(part)
            if self._dfs.write_obj_from(h, off, len(part), buf) != len(part):
                return -1
        return n

    def _chunk_of(self, h) -> int:
        """The container's file chunk size, learnt from the first object
        opened for a store (every store here uses the container default).
        0 when unknown, which makes every store write its last byte apart."""
        if self._chunk is None:
            try:
                self._chunk = int(self._dfs.chunk_size(h))
            except (AttributeError, DaosError, OSError, TypeError, ValueError) as e:
                logger.info("daos: chunk size unknown (%s); sealing every store", e)
                self._chunk = 0
        return self._chunk

    def _clear_failed_store(self, key: ObjectKey, path: str, total: int) -> bool:
        """Take away what a store that failed part-way left behind, to give
        the space back; it is short (see :meth:`_write_sealed`), so leaving
        it would cost space, not a wrong hit. Returns True when ``path`` is
        confirmed absent from DFS afterwards.

        Only if it is still short: another server that stored the key in the
        meantime has a whole object there, which must stay. (One that is
        still writing has a short one; taking that away costs it a miss.)
        It goes the way a delete does, since another server may be reading
        it; should that fail, a plain remove; should that fail, it stays,
        and the next store of the key replaces it.
        """
        name = _key_to_name(key)
        try:
            have = self._dfs.stat_size(path)
        except (DaosError, OSError) as e:
            logger.warning("daos store cleanup stat failed %s: %s", path, e)
            have = -1
        if have is None:
            return True
        if have == total and self._seal_last:
            return False
        try:
            self._discard(path)
            with self._lock:
                if self._scan_seen is not None:
                    self._scan_seen.add(name)
                self._stats["store_failed_cleared"] += 1
            return True
        except (DaosError, OSError) as e:
            logger.warning("daos store cleanup move failed %s: %s", path, e)
        try:
            self._dfs.remove(path)
            with self._lock:
                if self._scan_seen is not None:
                    self._scan_seen.add(name)
                self._stats["store_failed_cleared"] += 1
            return True
        except (DaosError, OSError) as e:
            logger.warning("daos store cleanup remove failed %s: %s", path, e)
            self._note_error("store", e)
        with self._lock:
            if not self._seal_last:
                self._suspect.add(name)
            self._stats["store_failed_left"] += 1
        return False

    def _claim_for_store(self, keys, objects, tid) -> bool:
        """One store of a key at a time in this server. An object being
        written is short until its last byte lands (see
        :meth:`_write_sealed`), so a second store that only looked at the
        size would take it for torn and move it away from under the first.

        The second is put off, not made to wait: a waiting store would sit on
        a task thread or an I/O worker that loads of other keys need. It is
        submitted again when the key is released, and looks then. Two
        *servers* storing one key can still do this to each other; the cost
        is a miss on a key one of them was told is stored."""
        names = list(dict.fromkeys(_key_to_name(k) for k in keys))
        with self._lock:
            for name in names:
                waiting = self._storing.get(name)
                if waiting is not None:
                    waiting.append((keys, objects, tid))
                    self._stats["store_deferred"] += 1
                    return False
            for name in names:
                self._storing[name] = []
        return True

    def _release_after_store(self, keys) -> None:
        """Give up the keys and start what was put off behind them.

        A key with a delete waiting is not given up but handed to that
        delete, with the stores queued behind it left in place: they are
        submitted when the delete has moved the object and settled the
        usage, not alongside it. Stores that queued up ahead of the delete
        wait for it as well -- the one order that needs no second hand-over.
        """
        again, handed = [], []
        names = list(dict.fromkeys(_key_to_name(k) for k in keys))
        with self._lock:
            for name in names:
                queue = self._storing.get(name)
                if queue is None:
                    continue
                del_items = [t[1] for t in queue if t[0] is _DELETE]
                if del_items:
                    self._storing[name] = [t for t in queue if t[0] is not _DELETE]
                    handed.append(del_items[0])
                else:
                    del self._storing[name]
                    again.extend(queue)
        if handed:
            try:
                self._tasks.submit(self._delete_handed_over, handed)
            except RuntimeError:             # shut down under us: eviction is lost
                with self._lock:
                    for key in handed:
                        again.extend(self._storing.pop(_key_to_name(key), ()))
        for task in again:
            try:
                self._tasks.submit(self._execute_store, *task)
            except RuntimeError:             # shut down under us: fail the task
                with self._lock:
                    self._completed_store[task[2]] = L2StoreResult(False, 0)
                self._finish()
                self._store_efd.notify()

    def _delete_handed_over(self, keys) -> None:
        """A delete that met a store of its key, now holding the key itself."""
        try:
            with self._lock:
                todo = [k for k in keys if self._locks.get(_key_to_name(k), 0) == 0]
            self._delete_claimed(todo)
        finally:
            self._release_after_store(keys)

    def _execute_store(self, keys, objects, tid: L2TaskId) -> None:
        if not self._claim_for_store(keys, objects, tid):
            return                           # comes back through _release_after_store
        try:
            self._execute_store_claimed(keys, objects, tid)
        finally:
            self._release_after_store(keys)

    def _execute_store_claimed(self, keys, objects, tid: L2TaskId) -> None:
        t0 = time.monotonic()
        success = True
        total = 0
        stored_keys: List[ObjectKey] = []
        sizes: List[int] = []
        dropped_keys: List[ObjectKey] = []
        dropped_sizes: List[int] = []
        try:
            results = self._map(self._store_one, list(zip(keys, objects)))
            for key, r in zip(keys, results):
                if r < 0:
                    success = False
                    self._stats["store_failed_keys"] += 1
                    if r == _STORE_FAILED_REMOVED:
                        name = _key_to_name(key)
                        with self._lock:
                            prev = self._announced.pop(name, None)
                        if prev is not None:
                            dropped_keys.append(prev[0])
                            dropped_sizes.append(prev[1])
                elif r == 0:
                    self._stats["store_skipped"] += 1
                else:
                    total += r
                    # Bytes moved are not always new usage: a repair, or a
                    # replacement of an object this server stored before,
                    # is the key it already counts. Announce the difference
                    # from what was announced, whatever is on disk, using the
                    # exact previously announced key on replacement so no
                    # stale scan alias stays registered with listeners.
                    name = _key_to_name(key)
                    with self._lock:
                        if self._scan_seen is not None:
                            self._scan_seen.add(name)
                        prev = self._announced.get(name)
                        if prev is not None and prev[1] == r:
                            continue
                        self._announced[name] = (key, r)
                    if prev is not None:
                        dropped_keys.append(prev[0])
                        dropped_sizes.append(prev[1])
                    stored_keys.append(key)
                    sizes.append(r)
        except Exception as e:
            logger.exception("daos store task %d failed", tid)
            success = False
            self._note_error("store", e)
        with self._lock:
            self._completed_store[tid] = L2StoreResult(success, total)
            self._stats["store_tasks"] += 1
            self._stats["store_keys"] += len(keys)
            self._stats["store_bytes"] += total
            self._stats["store_seconds"] += time.monotonic() - t0
        if dropped_keys:
            self._notify_keys_deleted(dropped_keys, dropped_sizes)
        if stored_keys:
            self._note_ok()
            self._notify_keys_stored(stored_keys, sizes)
        self._finish()
        self._store_efd.notify()

    def pop_completed_store_tasks(self) -> Dict[L2TaskId, L2StoreResult]:
        with self._lock:
            done = self._completed_store
            self._completed_store = {}
        return done

    # -- lookup and lock ----------------------------------------------------
    def submit_lookup_and_lock_task(
        self, keys: List[ObjectKey], layout_desc
    ) -> L2TaskId:
        """``layout_desc`` is one MemoryLayoutDesc (LMCache 0.5.2) or a dict
        ``object_group_id -> MemoryLayoutDesc`` (0.5.5, ``group_layout_descs``).
        Given a dict, each key is checked against its own group's size; a
        group missing from it is checked by length at load time only."""
        tid = self._new_task_id()
        if not self._verify_size:
            expected = [None] * len(keys)
        elif isinstance(layout_desc, dict):
            sizes = {g: _expected_bytes(d) for g, d in layout_desc.items()}
            expected = [sizes.get(k.object_group_id) for k in keys]
        else:
            expected = [_expected_bytes(layout_desc)] * len(keys)
        self._tasks.submit(self._execute_lookup, list(keys), expected, tid)
        return tid

    def _lookup_one(self, item) -> bool:
        key, expected = item
        path = self._path(key)
        try:
            size = self._dfs.stat_size(path)
        except (DaosError, OSError) as e:
            logger.warning("daos stat failed %s: %s", path, e)
            self._note_error("lookup", e)
            return False
        if size is None:
            return False
        if expected is not None and size != expected + self._tail:
            return False
        return True

    def _execute_lookup(self, keys, expected, tid: L2TaskId) -> None:
        t0 = time.monotonic()
        bitmap = Bitmap(len(keys))
        try:
            hits = list(self._meta.map(self._lookup_one, list(zip(keys, expected))))
            with self._lock:
                for i, (key, hit) in enumerate(zip(keys, hits)):
                    if hit:
                        bitmap.set(i)
                        name = _key_to_name(key)
                        self._locks[name] = self._locks.get(name, 0) + 1
                        self._stats["lookup_hits"] += 1
                    else:
                        self._stats["lookup_misses"] += 1
        except Exception as e:
            logger.exception("daos lookup task %d failed", tid)
            self._note_error("lookup", e)
        el = time.monotonic() - t0
        with self._lock:
            self._completed_lookup[tid] = bitmap
            self._stats["lookup_tasks"] += 1
            self._stats["lookup_seconds"] += el
        if bitmap is not None and self._stats["lookup_hits"]:
            self._note_ok()
        if el > 0.05:
            logger.info("daos l2 lookup task %d: %d keys in %.1f ms", tid, len(keys), el * 1e3)
        self._finish()
        self._lookup_efd.notify()

    def query_lookup_and_lock_result(self, task_id: L2TaskId) -> Optional[Bitmap]:
        with self._lock:
            return self._completed_lookup.pop(task_id, None)

    def submit_unlock(self, keys: List[ObjectKey]) -> None:
        with self._lock:
            for key in keys:
                name = _key_to_name(key)
                n = self._locks.get(name, 0) - 1
                if n <= 0:
                    self._locks.pop(name, None)
                else:
                    self._locks[name] = n

    # -- load ---------------------------------------------------------------
    def submit_load_task(
        self, keys: List[ObjectKey], objects: List["Any"]
    ) -> L2TaskId:
        tid = self._new_task_id()
        self._tasks.submit(self._execute_load, list(keys), list(objects), tid)
        return tid

    def _load_one(self, item) -> bool:
        key, obj = item
        name = _key_to_name(key)
        path = f"{self._root}/{name}"
        try:
            dst, n = self._cbuf(obj)
            want = None
            h = self._dfs.open_rdonly(path)
            try:
                if self._cksum:
                    # Trailer first: 16 bytes decide whether the payload is
                    # worth reading at all (gone, or the bare-payload layout).
                    tail = ctypes.create_string_buffer(_TRAILER_LEN)
                    got = self._dfs.read_obj_into(h, n, _TRAILER_LEN, tail)
                    magic, want, length = (_TRAILER.unpack(tail.raw) if got == _TRAILER_LEN
                                           else (b"", 0, -1))
                    if magic != _TRAILER_MAGIC or length != n:
                        # Suspect as a CRC mismatch is: an object of the right
                        # size with a bad trailer would otherwise be skipped
                        # by every store and missed by every load.
                        with self._lock:
                            self._stats["load_no_trailer"] += 1
                            self._suspect.add(name)
                        return False
                got = self._dfs.read_obj_into(h, 0, n, dst)
            finally:
                self._dfs.close_obj(h)
            if got != n:
                logger.warning("daos load short read %s: %d/%d", path, got, n)
                return False
            if want is not None and zlib.crc32(obj.byte_array) != want:
                # Full length, wrong bytes. Usually a remove that overlapped
                # this read (the object is on its way out anyway); if it is
                # wrong at rest instead, the next store rewrites it.
                logger.warning("daos load checksum mismatch %s (%d bytes): miss", path, n)
                with self._lock:
                    self._stats["load_checksum_mismatch"] += 1
                    self._suspect.add(name)
                return False
            return True
        except (DaosError, OSError, ValueError) as e:
            logger.warning("daos load failed %s: %s", path, e)
            self._note_error("load", e)
            return False

    def _execute_load(self, keys, objects, tid: L2TaskId) -> None:
        t0 = time.monotonic()
        nbytes = 0
        bitmap = Bitmap(len(keys))
        hit_keys: List[ObjectKey] = []
        try:
            items = list(zip(keys, objects))
            oks = (self._fair.run(self._load_one, items) if self._fair
                   else self._map(self._load_one, items))
            for i, (key, ok) in enumerate(zip(keys, oks)):
                if ok:
                    bitmap.set(i)
                    hit_keys.append(key)
                    self._stats["load_ok"] += 1
                    nbytes += len(objects[i].byte_array)
                else:
                    self._stats["load_failed"] += 1
        except Exception as e:
            logger.exception("daos load task %d failed", tid)
            self._note_error("load", e)
        el = time.monotonic() - t0
        with self._lock:
            self._completed_load[tid] = bitmap
            self._stats["load_tasks"] += 1
            self._stats["load_bytes"] += nbytes
            self._stats["load_seconds"] += el
        if nbytes:
            self._note_ok()
        if nbytes:
            logger.info(
                "daos l2 load task %d: %d/%d keys, %.1f MiB in %.1f ms (%.2f GB/s)",
                tid, len(hit_keys), len(keys), nbytes / 2**20, el * 1e3,
                nbytes / el / 1e9 if el > 0 else 0.0,
            )
        if hit_keys:
            self._notify_keys_accessed(hit_keys)
        self._finish()
        self._load_efd.notify()

    def query_load_result(self, task_id: L2TaskId) -> Optional[Bitmap]:
        with self._lock:
            return self._completed_load.pop(task_id, None)

    # -- memory tags (LMCache >= 0.5.7) --------------------------------------
    def get_memory_tags(self):
        """Storage, off this host: a DAOS container is shared by every server
        that opens it. Abstract in LMCache 0.5.7, so without it the adapter
        cannot be instantiated there; older releases never call it."""
        if MemoryTags is None:
            raise NotImplementedError("memory tags need LMCache >= 0.5.7")
        return MemoryTags(MemorySegment.STORAGE, MemoryResidency.REMOTE)

    # -- optional interface -------------------------------------------------
    def delete(self, keys: List[ObjectKey]) -> None:
        """Remove unlocked keys. Runs synchronously (eviction is rare and the
        controller expects the accounting update to be visible on return)."""
        # Keys are held against stores until the usage is settled. Otherwise a
        # store could slip in between the object leaving its name and the
        # usage record going: it would find the key still counted, announce
        # nothing, and the delete would then take the count away from under
        # the new object.
        #
        # A key that a store task of this server holds -- which may only be
        # in the same batch as the one being written -- is not dropped: the
        # controller chose it for eviction and will not ask again soon. Its
        # delete is left with the key, takes it over when the store lets go
        # (see _release_after_store), and looks at the read lock afresh.
        with self._lock:
            todo = []
            seen_names = set()
            for k in keys:
                name = _key_to_name(k)
                if name in seen_names:
                    continue
                seen_names.add(name)
                if self._locks.get(name, 0) != 0:
                    continue
                waiting = self._storing.get(name)
                if waiting is not None:
                    if not any(t[0] is _DELETE for t in waiting):
                        waiting.append((_DELETE, k))
                        self._stats["delete_deferred"] += 1
                    continue
                self._storing[name] = []
                todo.append(k)
        try:
            self._delete_claimed(todo)
        finally:
            self._release_after_store(todo)

    def _delete_claimed(self, todo: List[ObjectKey]) -> None:
        deleted: List[ObjectKey] = []
        sizes: List[int] = []
        deleted_names: List[str] = []
        removed_unannounced = 0
        for key in todo:
            name = _key_to_name(key)
            path = f"{self._root}/{name}"
            try:
                size = self._dfs.stat_size(path)
                gone = size is None or not self._discard(path)
                # Only now, with the object known to be out of the way: a
                # delete that failed leaves the key counted (and leaves
                # _scan_seen untouched so a running start-up scan still
                # accounts for it).
                with self._lock:
                    prev = self._announced.pop(name, None)
                    suppressed_scan = False
                    if self._scan_seen is not None:
                        self._scan_seen.add(name)
                        suppressed_scan = True
                if gone:
                    if prev is not None:
                        # Gone already -- another server's delete -- but still
                        # in the usage this one reports. Give it back using
                        # the exact key previously announced.
                        deleted.append(prev[0])
                        sizes.append(prev[1])
                        deleted_names.append(name)
                    continue
                if prev is None and suppressed_scan:
                    # Removed before the running start-up scan ever announced
                    # it; _scan_seen will drop it from the scan's notification
                    # so net accounting stays balanced at 0.
                    removed_unannounced += 1
                    deleted_names.append(name)
                    continue
                deleted.append(prev[0] if prev is not None else key)
                deleted_names.append(name)
                # What this server announced for it; for an object it never
                # announced, the payload size on disk.
                sizes.append(prev[1] if prev is not None
                             else size - self._tail if size > self._tail else size)
            except (DaosError, OSError) as e:
                logger.warning("daos delete failed %s: %s", path, e)
                self._note_error("delete", e)
        if deleted_names:
            with self._lock:
                self._suspect.difference_update(deleted_names)
                self._stats["deleted"] += len(deleted) + removed_unannounced
            self._note_ok()
        if deleted:
            if not self._scan_published:
                with self._scan_lock:
                    self._notify_keys_deleted(deleted, sizes)
            else:
                self._notify_keys_deleted(deleted, sizes)

    def report_status(self) -> dict:
        with self._lock:
            st = dict(self._stats)
            st.update(
                {
                    "type": ADAPTER_TYPE,
                    "pool": self._config.pool,
                    "container": self._config.container,
                    "root": self._root,
                    "workers": self._config.workers,
                    "verify_checksum": self._cksum,
                    "delete_grace_s": self._grace,
                    "inflight_tasks": self._inflight,
                    "locked_keys": len(self._locks),
                    "bytes_used": self._total_bytes_used,
                }
            )
            st["healthy"] = self._healthy_locked()
            last_ok = float(self._stats["last_ok"])
            st["since_last_success_s"] = (
                round(time.time() - last_ok, 1) if last_ok > 0 else None)
        return st

    def _healthy_locked(self):
        """True / False / None, with the lock already held.

        None until something has happened. Reporting False before the first
        operation would make every start-up look like an outage, and "no
        opinion yet" is the honest answer.

        Otherwise: healthy unless the most recent event was a failure and
        nothing has succeeded since. Kept this simple deliberately -- a ratio
        over a sliding window needs a window length nobody here has measured,
        and this already separates the case that matters, "some keys are
        missing" versus "the backend is gone".
        """
        last_ok = float(self._stats["last_ok"])
        last_err = float(self._stats["last_error_at"])
        if last_ok == 0.0 and last_err == 0.0:
            return None
        if last_err == 0.0:
            return True
        return last_ok > last_err

    def _status_loop(self, interval: float) -> None:
        last = None
        was_healthy = None
        while not self._closing:
            time.sleep(interval)
            st = self.report_status()
            sig = (st["store_tasks"], st["lookup_tasks"], st["load_tasks"], st["deleted"])
            healthy = st["healthy"]

            # Emitting only on a change of task counts was the original rule,
            # and it goes quiet at exactly the wrong moment: when DAOS is gone
            # the adapter turns errors into misses, the task counters stop
            # advancing, and an outage becomes indistinguishable from an idle
            # node. So an unhealthy backend reports on every tick regardless,
            # and each transition is called out once at WARNING.
            if healthy is False and was_healthy is not False:
                logger.warning(
                    "daos l2 UNHEALTHY: last error %s, %s since last success",
                    st["last_error"],
                    "never succeeded" if st["since_last_success_s"] is None
                    else "%.1fs" % st["since_last_success_s"])
            elif healthy is True and was_healthy is False:
                logger.warning("daos l2 recovered: %s", st)
            was_healthy = healthy

            if healthy is False:
                logger.warning("daos l2 status (unhealthy): %s", st)
            elif sig != last:
                last = sig
                logger.info("daos l2 status: %s", st)

    def _close_dfs_handles(self) -> None:
        for h in (self._root_h, self._trash_h):
            if h is not None:
                try:
                    self._dfs.release(h)
                except Exception:  # pragma: no cover
                    pass
        self._root_h = self._trash_h = None
        try:
            self._dfs.close()
        except Exception:  # pragma: no cover
            logger.exception("daos close failed")

    def close(self) -> None:
        self._closing = True
        self.wait_scan(self._scan_close_timeout_s)
        # Let in-flight tasks drain (they hold MemoryObj buffers the caller
        # still owns), then release the pool and the DFS mount.
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            with self._lock:
                if self._inflight == 0:
                    break
            time.sleep(0.05)
        if self._fair:
            self._fair.close()
        self._tasks.shutdown(wait=True)
        self._pool.shutdown(wait=True)
        self._meta.shutdown(wait=True)
        # What is still in the trash stays: its grace period is not over, and
        # the next reaper (another server's, or this one restarted) takes it.
        # No timeout: the connection is released below, and a reaper still
        # inside a DFS call would be using it. It checks _closing between
        # entries, so this waits for one call at most -- as the pool
        # shutdowns above wait for theirs.
        if self._reaper is not None:
            self._reaper_wake.set()
            self._reaper.join()
        with self._dfs_close_lock:
            if self._scan_active:
                # Start-up scan timed out inside iterdir(): defer closing DFS
                # until the scan thread closes its directory iterator and exits.
                self._defer_dfs_close = True
                should_close = False
            elif not self._dfs_closed:
                self._dfs_closed = True
                should_close = True
            else:
                should_close = False
        if should_close:
            self._close_dfs_handles()
        for efd in (self._store_efd, self._lookup_efd, self._load_efd):
            try:
                efd.close()
            except Exception:  # pragma: no cover
                pass


def _factory(config, l1_memory_desc=None):
    if not isinstance(config, DaosL2AdapterConfig):
        raise TypeError(f"daos factory got {type(config).__name__}")
    return DaosL2Adapter(config)


def register() -> None:
    """Idempotent registration of the 'daos' L2 adapter type."""
    try:
        register_l2_adapter_type(ADAPTER_TYPE, DaosL2AdapterConfig)
    except ValueError:
        return  # already registered
    register_l2_adapter_factory(ADAPTER_TYPE, _factory)


register()
