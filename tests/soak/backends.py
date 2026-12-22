# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""What the soak engine drives. Three stores behind one small interface.

    put(kid, size, buf) -> bool     stored (or already there)
    get(kid, size, buf) -> buf|None None is a miss; a short object is a miss.
                                    ``buf`` is the caller's bytearray to fill
    delete(kid, size) -> bool|None  False if it was already gone; None if it
                                    is still there (in use, left alone)
    scan() -> iter of (kid, size)   every soak object in the container
    stat(kid, size) -> int|None     bytes on disk, None if absent
    probe() -> (write_s, read_s)    one 4 KiB write + read, for the latency brake

``DfsBackend`` calls the libdfs binding directly. ``AdapterBackend`` goes
through the MP-mode L2 adapter the way LMCache's L2 controller does -- submit a
task, wait on the eventfd, collect the result -- so a soak on it exercises the
code a production cache server runs. Running both on the same cluster is how a
failure is attributed: one that shows on the adapter but not on DFS is ours.

``FakeBackend`` is an in-memory store with switches for the faults the engine
has to notice. It is what the unit test runs against; no DAOS needed.
"""

import ctypes
import os
import select
import struct
import threading
import time

# Object identity <-> name. The name must carry everything needed to rebuild
# the content, because a restarted run learns what exists from a listing.
_NAME = "k{kid:016x}-{size:x}"
_TAG = b"soak-harness-v1!"            # fills chunk_hash to 32 bytes
PROBE_BYTES = 4096


def name_of(kid: int, size: int) -> str:
    return _NAME.format(kid=kid, size=size)


def parse_name(name: str):
    """(kid, size) or None for anything that is not ours."""
    if len(name) < 19 or name[0] != "k" or name[17] != "-":
        return None
    try:
        return int(name[1:17], 16), int(name[18:], 16)
    except ValueError:
        return None


class Backend:
    # True when a delete cannot damage a read that is under way. False for
    # raw libdfs: a remove that lands between the per-chunk fetches of a read
    # makes it return full length with zero-filled chunks (README).
    delete_is_safe = True

    def delete_as_peer(self, kid, size):
        """Delete as another cache server on the same container would: not
        held back by this process's own locks."""
        return self.delete(kid, size)

    layer = "?"

    def put(self, kid, size, buf): raise NotImplementedError
    def get(self, kid, size, buf=None): raise NotImplementedError
    def delete(self, kid, size): raise NotImplementedError
    def scan(self): raise NotImplementedError
    def stat(self, kid, size): raise NotImplementedError
    def probe(self): raise NotImplementedError
    def status(self) -> dict: return {}
    def close(self): pass


class DfsBackend(Backend):
    """Raw libdfs. One shared handle by default, as the connector uses it;
    ``per_thread=True`` gives each worker thread its own, as the benches do."""

    layer = "dfs"
    delete_is_safe = False

    def __init__(self, pool, cont, root="/soak", sysname=None, per_thread=False):
        from lmcache_daos.dfs_binding import DfsSys
        self._mk = lambda: DfsSys(pool=pool, cont=cont, sys=sysname)
        self._root = root.rstrip("/") or "/soak"
        self._shared = self._mk()
        self._shared.mkdir_p(self._root)
        self._per_thread = per_thread
        self._tls = threading.local()
        self._all = [self._shared]
        self._lock = threading.Lock()
        self._probe_n = 0
        self._probe_id = f"{os.uname().nodename}-{os.getpid()}"

    def _h(self):
        if not self._per_thread:
            return self._shared
        h = getattr(self._tls, "h", None)
        if h is None:
            h = self._tls.h = self._mk()
            with self._lock:
                self._all.append(h)
        return h

    def _path(self, kid, size):
        return f"{self._root}/{name_of(kid, size)}"

    def put(self, kid, size, buf):
        h = self._h()
        src = (ctypes.c_char * size).from_buffer(buf)
        path = self._path(kid, size)
        obj = h.open_rdwr_create(path)
        try:
            try:
                return h.write_obj_from(obj, 0, size, src) == size
            finally:
                h.close_obj(obj)
        except Exception:
            # A write that failed part-way (ENOSPC) can leave the object at
            # full length with zero-filled chunks. Left there, a later run on
            # this root adopts it and reports it as corrupt -- a finding of
            # the harness, not of the storage. The adapter clears these too.
            try:
                h.remove(path)
            except Exception:
                pass
            raise

    def get(self, kid, size, buf=None):
        from lmcache_daos.dfs_binding import DaosError
        h = self._h()
        try:
            obj = h.open_rdonly(self._path(kid, size))
        except DaosError as e:
            if e.rc == 2:
                return None
            raise
        try:
            if buf is None:
                buf = bytearray(size)
            got = h.read_obj_into(obj, 0, size, (ctypes.c_char * size).from_buffer(buf))
        finally:
            h.close_obj(obj)
        return buf if got == size else None

    def delete(self, kid, size):
        return self._h().remove(self._path(kid, size))

    def stat(self, kid, size):
        return self._h().stat_size(self._path(kid, size))

    def scan(self):
        for name in self._shared.iterdir(self._root):
            ks = parse_name(name)
            if ks:
                yield ks

    def probe(self):
        self._probe_n += 1
        path = f"{self._root}/.probe-{self._probe_id}-{self._probe_n % 8}"
        data = os.urandom(PROBE_BYTES)
        t0 = time.monotonic()
        self._shared.write(path, data)
        t1 = time.monotonic()
        got = self._shared.read(path, 0, PROBE_BYTES)
        t2 = time.monotonic()
        if got != data:
            raise IOError("probe read back different bytes")
        return t1 - t0, t2 - t1

    def close(self):
        for i in range(8):
            try:
                self._shared.remove(f"{self._root}/.probe-{self._probe_id}-{i}")
            except Exception:
                pass
        for h in self._all:
            try:
                h.close()
            except Exception:
                pass


class _Obj:
    """The one attribute of MemoryObj the adapter touches."""

    def __init__(self, buf):
        self._buf = buf

    @property
    def byte_array(self):
        return memoryview(self._buf)


class AdapterBackend(Backend):
    """The MP-mode L2 adapter, driven as LMCache's L2 controller drives it."""

    layer = "adapter"
    MODEL = "soak"

    def __init__(self, pool, cont, root="/soak-mp", sysname=None, workers=8,
                 op_timeout=600.0, adapter=None, lister=None, peer=None,
                 delete_grace=None, verify_checksum=None):
        import torch
        from lmcache.v1.distributed.api import MemoryLayoutDesc, ObjectKey
        self._torch, self._Layout, self._Key = torch, MemoryLayoutDesc, ObjectKey
        if adapter is None:
            from lmcache_daos.dfs_binding import DfsSys
            from lmcache_daos.mp.l2_adapter import DaosL2Adapter, DaosL2AdapterConfig
            cfg = {"type": "daos", "pool": pool, "container": cont, "root": root,
                   "workers": workers, "max_capacity_gb": 0, "status_interval_s": 0}
            if sysname:
                cfg["sys"] = sysname
            # Left out unless asked for, so the adapter's own defaults are
            # what gets soaked.
            if delete_grace is not None:
                cfg["delete_grace_s"] = delete_grace
            if verify_checksum is not None:
                cfg["verify_checksum"] = verify_checksum
            adapter = DaosL2Adapter(DaosL2AdapterConfig.from_dict(cfg))
            # A second adapter on the same root: the other cache server. Its
            # deletes are not held back by the first one's locks, which is
            # the only way a delete reaches an object mid-load.
            peer = DaosL2Adapter(DaosL2AdapterConfig.from_dict(dict(cfg, workers=2)))
            lister = DfsSys(pool=pool, cont=cont, sys=sysname)
        self._ad = adapter
        self._peer = peer
        # Bytes the adapter appends to the payload (its CRC trailer, if on).
        self._tail = int(getattr(adapter, "_tail", 0) or 0)
        self._ls = lister            # the adapter has no enumeration of its own
        self._root = root.rstrip("/")
        self._timeout = op_timeout
        self._lock = threading.Lock()
        self._wait = {"store": {}, "lookup": {}, "load": {}}
        self._stop = threading.Event()
        self._probe_n = 0
        self._probe_id = f"{os.uname().nodename}-{os.getpid()}"
        self._t = threading.Thread(target=self._dispatch, name="soak-adapter-disp",
                                   daemon=True)
        self._t.start()

    # One thread owns the three eventfds, because results are handed out once:
    # two waiters polling the same fd would steal each other's wake-ups.
    def _dispatch(self):
        ad = self._ad
        fds = {ad.get_store_event_fd(): "store",
               ad.get_lookup_and_lock_event_fd(): "lookup",
               ad.get_load_event_fd(): "load"}
        while not self._stop.is_set():
            ready, _, _ = select.select(list(fds), [], [], 0.2)
            for fd in ready:
                try:
                    os.read(fd, 8)
                except OSError:
                    pass
            # Sweep every kind each pass: a wake-up coalesced with an earlier
            # one must not leave a finished task uncollected.
            with self._lock:
                pend = {k: dict(v) for k, v in self._wait.items()}
            if pend["store"]:
                for tid, res in ad.pop_completed_store_tasks().items():
                    self._resolve("store", tid, res)
            for kind, query in (("lookup", ad.query_lookup_and_lock_result),
                                ("load", ad.query_load_result)):
                for tid in pend[kind]:
                    res = query(tid)
                    if res is not None:
                        self._resolve(kind, tid, res)

    def _resolve(self, kind, tid, res):
        with self._lock:
            slot = self._wait[kind].pop(tid, None)
        if slot is not None:
            slot[1] = res
            slot[0].set()

    def _call(self, kind, submit):
        slot = [threading.Event(), None]
        # Register under the lock that the dispatcher sweeps with, so a task
        # that finishes before we record its id is still found.
        with self._lock:
            tid = submit()
            self._wait[kind][tid] = slot
        if not slot[0].wait(self._timeout):
            with self._lock:
                self._wait[kind].pop(tid, None)
            raise TimeoutError(f"adapter {kind} task did not complete in {self._timeout}s")
        return slot[1]

    def _key(self, kid, size):
        return self._Key(chunk_hash=struct.pack("<QQ", kid, size) + _TAG,
                         model_name=self.MODEL, kv_rank=0, object_group_id=0,
                         cache_salt="")

    def _layout(self, size):
        return self._Layout(shapes=[self._torch.Size([size // 2])],
                            dtypes=[self._torch.float16])

    def put(self, kid, size, buf):
        k = self._key(kid, size)
        res = self._call("store", lambda: self._ad.submit_store_task([k], [_Obj(buf)]))
        return bool(res.is_successful())

    def get(self, kid, size, buf=None):
        k = self._key(kid, size)
        bm = self._call("lookup", lambda: self._ad.submit_lookup_and_lock_task(
            [k], self._layout(size)))
        if not bm.test(0):
            return None
        try:
            if buf is None:
                buf = bytearray(size)
            bm = self._call("load", lambda: self._ad.submit_load_task([k], [_Obj(buf)]))
            return buf if bm.test(0) else None
        finally:
            self._ad.submit_unlock([k])

    def delete(self, kid, size):
        # The adapter's delete returns nothing and silently skips a key that a
        # lookup has locked, so tell the three outcomes apart by looking.
        if self.stat(kid, size) is None:
            return False
        self._ad.delete([self._key(kid, size)])
        return True if self.stat(kid, size) is None else None

    def delete_as_peer(self, kid, size):
        if self._peer is None:
            return self.delete(kid, size)
        if self.stat(kid, size) is None:
            return False
        self._peer.delete([self._key(kid, size)])
        return True if self.stat(kid, size) is None else None

    def _fname(self, kid, size):
        from lmcache_daos.mp.l2_adapter import _key_to_name
        return f"{self._root}/{_key_to_name(self._key(kid, size))}"

    def stat(self, kid, size):
        have = self._ls.stat_size(self._fname(kid, size))
        if have is not None and self._tail and have >= self._tail:
            have -= self._tail               # report payload bytes
        return have

    def scan(self):
        prefix = f"{self.MODEL}@00000000@0@"
        for name in self._ls.iterdir(self._root):
            if not name.startswith(prefix):
                continue
            try:
                raw = bytes.fromhex(name[len(prefix):])
            except ValueError:
                continue
            if len(raw) == 32 and raw[16:] == _TAG:
                yield struct.unpack("<QQ", raw[:16])

    def probe(self):
        self._probe_n += 1
        path = f"{self._root}/.probe-{self._probe_id}-{self._probe_n % 8}"
        data = os.urandom(PROBE_BYTES)
        t0 = time.monotonic()
        self._ls.write(path, data)
        t1 = time.monotonic()
        got = self._ls.read(path, 0, PROBE_BYTES)
        t2 = time.monotonic()
        if got != data:
            raise IOError("probe read back different bytes")
        return t1 - t0, t2 - t1

    def status(self):
        try:
            return dict(self._ad.report_status())
        except Exception as e:
            return {"error": repr(e)}

    def close(self):
        self._stop.set()
        self._t.join(timeout=2)
        for i in range(8):
            try:
                self._ls.remove(f"{self._root}/.probe-{self._probe_id}-{i}")
            except Exception:
                pass
        for c in (self._ad, self._peer, self._ls):
            if c is None:
                continue
            try:
                c.close()
            except Exception:
                pass


class FakeBackend(Backend):
    """In-memory store with fault switches. Several instances can share one
    ``files`` dict to stand in for several nodes on one container."""

    layer = "fake"

    def __init__(self, files=None):
        self.files = {} if files is None else files
        self.lock = threading.Lock()
        self.corrupt_next_get = 0      # flip a byte in the next N gets
        self.swap_next_get = 0         # return another object's bytes
        self.tear_next_put = 0         # store only half of the next N puts
        self.fail_put = None           # exception to raise from put
        self.refuse_put = False        # put returns False, as the adapter does
        self.hang_probe = None         # threading.Event to block probe on
        self.hang_stat = None          # threading.Event to block stat on
        self.hang_get = None           # threading.Event to block get on
        self.noop_next_get = 0         # claim a hit but transfer nothing
        self.busy_next_delete = 0      # refuse the next N deletes, as a lock would
        self.hole_next_get = 0         # a read that raced a remove: zero-filled block, object gone
        self.probe_delay = 0.0
        self.puts = self.gets = self.deletes = 0

    def put(self, kid, size, buf):
        if self.fail_put is not None:
            raise self.fail_put
        if self.refuse_put:
            return False
        with self.lock:
            self.puts += 1
            data = bytes(buf)
            if self.tear_next_put > 0:
                self.tear_next_put -= 1
                data = data[:size // 2]
            self.files[(kid, size)] = data
        return True

    def get(self, kid, size, buf=None):
        if self.hang_get is not None:
            self.hang_get.wait()
        with self.lock:
            self.gets += 1
            data = self.files.get((kid, size))
            if data is None or len(data) != size:
                return None
            if self.noop_next_get > 0 and buf is not None:
                self.noop_next_get -= 1
                return buf
            out = bytearray(data)
            if self.swap_next_get > 0:
                other = [v for k, v in self.files.items()
                         if k != (kid, size) and len(v) >= size]
                if other:
                    self.swap_next_get -= 1
                    out = bytearray(other[0][:size])
            if self.corrupt_next_get > 0:
                self.corrupt_next_get -= 1
                out[size // 2] ^= 0xFF
            if self.hole_next_get > 0 and size >= 2 * (256 << 10):
                self.hole_next_get -= 1
                out[0:256 << 10] = bytes(256 << 10)
                del self.files[(kid, size)]
            if buf is None:
                return out
            buf[:] = out
            return buf

    def delete(self, kid, size):
        with self.lock:
            self.deletes += 1
            if self.busy_next_delete > 0 and (kid, size) in self.files:
                self.busy_next_delete -= 1
                return None
            return self.files.pop((kid, size), None) is not None

    def stat(self, kid, size):
        if self.hang_stat is not None:
            self.hang_stat.wait()
        with self.lock:
            d = self.files.get((kid, size))
            return None if d is None else len(d)

    def scan(self):
        with self.lock:
            return list(self.files)

    def probe(self):
        if self.hang_probe is not None:
            self.hang_probe.wait()
        if self.probe_delay:
            time.sleep(self.probe_delay)
        return self.probe_delay, self.probe_delay
