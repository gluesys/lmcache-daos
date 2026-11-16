# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Unit test for the MP-mode DAOS L2 adapter against an in-memory fake DFS.

Runs anywhere LMCache is importable (no DAOS needed):

    PYTHONPATH=/lmd python3 /lmd/tests/mp/test_l2_adapter.py
    PYTHONPATH=/lmd python3 -m pytest /lmd/tests/mp -q

What it proves:
  * store -> lookup(hit, locked) -> load returns the same bytes, zero-copy
    into the caller's buffer;
  * a missing key and a torn (short) object are misses, not errors;
  * store is idempotent (second store skipped, bytes not double counted);
  * a locked key survives delete(), an unlocked one does not, and the byte
    accounting goes back to zero;
  * every task signals its eventfd exactly once and results are popped once;
  * a restarted adapter counts the objects an earlier run left (start-up
    scan) and hands them to the eviction listener exactly once.
"""

from __future__ import annotations

import ctypes
import os
import select
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import torch  # noqa: E402

from lmcache.v1.distributed.api import MemoryLayoutDesc, ObjectKey  # noqa: E402

from lmcache_daos.mp.l2_adapter import (  # noqa: E402
    DaosL2Adapter,
    DaosL2AdapterConfig,
    _key_to_name,
    _name_to_key,
)


class FakeDfs:
    """Dict-backed stand-in for DfsSys exposing only what the adapter uses."""

    def __init__(self):
        self.files = {}
        self.dirs = set()
        self.lock = threading.Lock()

    def mkdir_p(self, path):
        self.dirs.add(path)

    def stat_size(self, path):
        with self.lock:
            b = self.files.get(path)
        return None if b is None else len(b)

    def open_rdwr_create(self, path, oclass=0):
        with self.lock:
            self.files.setdefault(path, bytearray())
        return path

    def open_rdonly(self, path):
        with self.lock:
            if path not in self.files:
                raise OSError(2, "ENOENT", path)
        return path

    def close_obj(self, h):
        pass

    def write_obj_from(self, h, offset, length, src):
        data = ctypes.string_at(src, length)
        with self.lock:
            buf = self.files[h]
            buf[offset:offset + length] = data
        return length

    def read_obj_into(self, h, offset, length, dest):
        with self.lock:
            data = bytes(self.files[h][offset:offset + length])
        ctypes.memmove(dest, data, len(data))
        return len(data)

    def remove(self, path):
        with self.lock:
            return self.files.pop(path, None) is not None

    def iterdir(self, path):
        with self.lock:
            names = [p[len(path) + 1:] for p in self.files if p.startswith(path + "/")]
        yield from names

    def close(self):
        pass


class FakeObj:
    def __init__(self, n, fill=None):
        self.buf = bytearray(n) if fill is None else bytearray(fill)

    @property
    def byte_array(self):
        return memoryview(self.buf)


def key(i, salt=""):
    return ObjectKey(
        chunk_hash=bytes([i]) * 32,
        model_name="Qwen/Qwen3-14B",
        kv_rank=0,
        object_group_id=0,
        cache_salt=salt,
    )


def wait_fd(fd, timeout=5.0):
    r, _, _ = select.select([fd], [], [], timeout)
    assert r, "eventfd not signalled"
    os.read(fd, 8)  # drain the counter as the L2 controller would


def wait_result(fn, tid, fd):
    wait_fd(fd)
    res = fn(tid)
    assert res is not None
    assert fn(tid) is None, "result must be returned exactly once"
    return res


def make(schedule="fifo", dfs=None, **extra):
    cfg = DaosL2AdapterConfig.from_dict(
        {"type": "daos", "pool": "p", "container": "c", "root": "/mp",
         "workers": 4, "max_capacity_gb": 1, "load_schedule": schedule, **extra}
    )
    dfs = dfs or FakeDfs()
    ad = DaosL2Adapter(cfg, dfs_factory=lambda: dfs)
    # The constructor writes, reads and removes a per-process SX warm-up
    # probe; nothing of it may remain, so the object counts below are exact.
    assert not any(k.startswith("/mp/.daos-l2-probe") for k in dfs.files)
    return ad, dfs


def test_key_name():
    k = key(1, salt="tenant-a")
    n = _key_to_name(k)
    assert n.startswith("Qwen_Qwen3-14B@00000000@0@" + ("01" * 32))
    assert n.endswith("@tenant-a")
    assert "/" not in n


def test_store_lookup_load_roundtrip():
    ad, dfs = make()
    n = 4096
    keys = [key(1), key(2)]
    objs = [FakeObj(n, bytes([0xA1]) * n), FakeObj(n, bytes([0xB2]) * n)]
    tid = ad.submit_store_task(keys, objs)
    wait_fd(ad.get_store_event_fd())
    done = ad.pop_completed_store_tasks()
    assert set(done) == {tid} and done[tid].is_successful()
    assert done[tid].bytes_transferred() == 2 * n
    assert ad.pop_completed_store_tasks() == {}
    assert ad.get_usage().total_bytes_used == 2 * n
    assert len(dfs.files) == 2 and all(p.startswith("/mp/") for p in dfs.files)

    layout = MemoryLayoutDesc(shapes=[torch.Size([n // 2])], dtypes=[torch.float16])
    tid = ad.submit_lookup_and_lock_task(keys + [key(9)], layout)
    bm = wait_result(ad.query_lookup_and_lock_result, tid, ad.get_lookup_and_lock_event_fd())
    assert bm.test(0) and bm.test(1) and not bm.test(2)

    dst = [FakeObj(n), FakeObj(n), FakeObj(n)]
    tid = ad.submit_load_task(keys + [key(9)], dst)
    bm = wait_result(ad.query_load_result, tid, ad.get_load_event_fd())
    assert bm.test(0) and bm.test(1) and not bm.test(2)
    assert bytes(dst[0].buf) == bytes([0xA1]) * n
    assert bytes(dst[1].buf) == bytes([0xB2]) * n

    # locked by the lookup: delete must skip; after unlock it must remove.
    ad.delete(keys)
    assert len(dfs.files) == 2
    ad.submit_unlock(keys)
    ad.delete(keys)
    assert len(dfs.files) == 0
    assert ad.get_usage().total_bytes_used == 0
    st = ad.report_status()
    assert st["deleted"] == 2 and st["load_ok"] == 2 and st["load_failed"] == 1
    ad.close()


def test_idempotent_store_and_size_check():
    ad, dfs = make()
    n = 2048
    k = key(3)
    tid = ad.submit_store_task([k], [FakeObj(n, b"x" * n)])
    wait_fd(ad.get_store_event_fd())
    assert ad.pop_completed_store_tasks()[tid].bytes_transferred() == n
    tid = ad.submit_store_task([k], [FakeObj(n, b"x" * n)])
    wait_fd(ad.get_store_event_fd())
    r = ad.pop_completed_store_tasks()[tid]
    assert r.is_successful() and r.bytes_transferred() == 0
    assert ad.get_usage().total_bytes_used == n
    assert ad.report_status()["store_skipped"] == 1

    # Torn object: truncate behind the adapter's back -> lookup with the
    # expected layout misses, and a load into a full-size buffer fails.
    path = next(iter(dfs.files))
    del dfs.files[path][n // 2:]
    layout = MemoryLayoutDesc(shapes=[torch.Size([n])], dtypes=[torch.uint8])
    tid = ad.submit_lookup_and_lock_task([k], layout)
    bm = wait_result(ad.query_lookup_and_lock_result, tid, ad.get_lookup_and_lock_event_fd())
    assert not bm.test(0)
    tid = ad.submit_load_task([k], [FakeObj(n)])
    bm = wait_result(ad.query_load_result, tid, ad.get_load_event_fd())
    assert not bm.test(0)
    ad.close()



def test_lookup_with_group_layout_dict():
    """LMCache 0.5.5 passes ``{object_group_id: MemoryLayoutDesc}``: each key is
    checked against its own group's size, and a group the dict does not name is
    not size-checked at lookup (the load still checks the length)."""
    ad, dfs = make()
    n = 1024
    a = ObjectKey(chunk_hash=b"\x01" * 32, model_name="m", kv_rank=0,
                  object_group_id=0, cache_salt="")
    b = ObjectKey(chunk_hash=b"\x02" * 32, model_name="m", kv_rank=0,
                  object_group_id=1, cache_salt="")
    c = ObjectKey(chunk_hash=b"\x03" * 32, model_name="m", kv_rank=0,
                  object_group_id=2, cache_salt="")
    tid = ad.submit_store_task([a, b, c], [FakeObj(n, b"a" * n), FakeObj(n, b"b" * n),
                                           FakeObj(n, b"c" * n)])
    wait_fd(ad.get_store_event_fd())
    ad.pop_completed_store_tasks()
    right = MemoryLayoutDesc(shapes=[torch.Size([n])], dtypes=[torch.uint8])
    wrong = MemoryLayoutDesc(shapes=[torch.Size([n * 2])], dtypes=[torch.uint8])
    tid = ad.submit_lookup_and_lock_task([a, b, c], {0: right, 1: wrong})
    bm = wait_result(ad.query_lookup_and_lock_result, tid, ad.get_lookup_and_lock_event_fd())
    assert bm.test(0), "group 0 has the right size"
    assert not bm.test(1), "group 1's layout says 2x: a miss"
    assert bm.test(2), "group 2 is not in the dict: not size-checked at lookup"
    ad.close()


def test_concurrent_tasks_complete_once_each():
    ad, _ = make()
    n = 1024
    tids = [ad.submit_store_task([key(10 + i)], [FakeObj(n, bytes([i]) * n)])
            for i in range(16)]
    seen = {}
    fd = ad.get_store_event_fd()
    while len(seen) < 16:
        wait_fd(fd)
        seen.update(ad.pop_completed_store_tasks())
    assert set(seen) == set(tids)
    assert all(r.is_successful() and r.bytes_transferred() == n for r in seen.values())
    assert ad.report_status()["inflight_tasks"] == 0
    ad.close()


def test_fair_schedule_loads_concurrent_tasks():
    ad, _ = make("fair")
    n = 8192
    keys = [key(40 + i) for i in range(6)]
    tid = ad.submit_store_task(keys, [FakeObj(n, bytes([i]) * n) for i in range(6)])
    wait_fd(ad.get_store_event_fd()); ad.pop_completed_store_tasks()
    # three concurrent load tasks of two keys each, all must complete once
    dsts = [[FakeObj(n), FakeObj(n)] for _ in range(3)]
    tids = [ad.submit_load_task(keys[2*j:2*j+2], dsts[j]) for j in range(3)]
    got = {}
    fd = ad.get_load_event_fd()
    while len(got) < 3:
        wait_fd(fd)
        for t in tids:
            if t not in got:
                bm = ad.query_load_result(t)
                if bm is not None:
                    got[t] = bm
    for j, t in enumerate(tids):
        assert got[t].test(0) and got[t].test(1)
        assert bytes(dsts[j][0].buf) == bytes([2*j]) * n
        assert bytes(dsts[j][1].buf) == bytes([2*j+1]) * n
    ad.close()


def test_health_starts_with_no_opinion():
    """A fresh adapter must not claim to be unhealthy.

    The constructor runs a warm-up probe, so "nothing has happened yet" is
    briefly true and briefly false; what must never happen is reporting
    False at start-up, which would make every launch look like an outage.
    """
    ad, _ = make()
    try:
        assert ad.report_status()["healthy"] is not False
    finally:
        ad.close()


def test_health_turns_false_when_daos_fails_and_back_when_it_recovers():
    """The signal this whole change exists for.

    The adapter converts DAOS errors into cache misses -- right for a cache,
    and the reason an outage is invisible from outside: the hit rate drops
    and nothing else changes. report_status() has to say which it is.
    """
    ad, dfs = make()
    try:
        ks = [key(i) for i in range(2)]
        objs = [FakeObj(256) for _ in ks]
        tid = ad.submit_store_task(ks, objs)
        wait_fd(ad.get_store_event_fd())
        assert set(ad.pop_completed_store_tasks()) == {tid}
        assert ad.report_status()["healthy"] is True

        # Break the backend the way a dead server does: every call raises.
        def boom(*a, **kw):
            raise OSError("daos down")

        saved = dfs.open_rdwr_create
        dfs.open_rdwr_create = boom
        tid = ad.submit_store_task([key(9)], [FakeObj(256)])
        wait_fd(ad.get_store_event_fd())
        ad.pop_completed_store_tasks()

        st = ad.report_status()
        assert st["healthy"] is False, st
        assert st["errors_by_op"]["store"] >= 1, st
        # The text has to survive: the log line it came from has scrolled away
        # by the time anyone looks.
        assert "OSError" in st["last_error"], st
        assert st["since_last_success_s"] is not None

        dfs.open_rdwr_create = saved
        tid = ad.submit_store_task([key(10)], [FakeObj(256)])
        wait_fd(ad.get_store_event_fd())
        ad.pop_completed_store_tasks()
        assert ad.report_status()["healthy"] is True
    finally:
        ad.close()


def test_errors_are_attributed_to_the_operation():
    """'errors' alone cannot tell stores failing from loads failing."""
    ad, dfs = make()
    try:
        def boom(*a, **kw):
            raise OSError("daos down")

        dfs.open_rdonly = boom
        ks = [key(i) for i in range(2)]
        objs = [FakeObj(256) for _ in ks]
        tid = ad.submit_store_task(ks, objs)
        wait_fd(ad.get_store_event_fd())
        ad.pop_completed_store_tasks()

        tid = ad.submit_load_task(ks, objs)
        wait_result(ad.query_load_result, tid, ad.get_load_event_fd())

        st = ad.report_status()
        assert st["errors_by_op"]["load"] >= 1, st
        assert st["errors_by_op"]["store"] == 0, st
    finally:
        ad.close()


def test_guard_oclass_and_max_open_reach_the_store():
    """MP mode once dropped them, so its buckets were always S1 (no EC)."""
    import lmcache_daos.mp.l2_adapter as l2

    seen = {}

    class Stop(Exception):
        pass

    def fake_store(pool, cont, **kw):
        seen.update(kw)
        raise Stop

    base = {"type": "daos", "pool": "p", "container": "c", "rank_guard": True}
    real = l2.S1BucketStore
    l2.S1BucketStore = fake_store
    try:
        for extra, oclass, max_open, relocate in (
                ({}, "S1", 60.0, False),
                ({"guard_oclass": "EC_2P1G1", "guard_max_open": 20}, "EC_2P1G1", 20, False),
                ({"guard_relocate": True}, "S1", 60.0, True)):
            seen.clear()
            try:
                DaosL2Adapter(DaosL2AdapterConfig.from_dict({**base, **extra}))
            except Stop:
                pass
            assert seen["oclass"] == oclass, seen
            assert seen["breaker"].max_open_secs == max_open, seen
            assert seen["relocate"] is relocate, seen
    finally:
        l2.S1BucketStore = real

    for bad in ({"guard_oclass": ""}, {"guard_oclass": 5},
                {"guard_max_open": 0}, {"guard_max_open": True},
                {"guard_relocate": "yes"}):
        try:
            DaosL2AdapterConfig.from_dict({**base, **bad})
        except ValueError:
            continue
        raise AssertionError("accepted %r" % bad)


def test_memory_tags_say_remote_storage():
    """LMCache 0.5.7 made get_memory_tags abstract: without it make() itself
    raises TypeError there. Older releases have no tags and never ask."""
    ad, _dfs = make()
    try:
        from lmcache.v1.distributed.api import (
            MemoryResidency,
            MemorySegment,
            MemoryTags,
        )
    except ImportError:
        try:
            ad.get_memory_tags()
        except NotImplementedError:
            return
        finally:
            ad.close()
        raise AssertionError("tags returned without LMCache support")
    try:
        assert ad.get_memory_tags() == MemoryTags(
            MemorySegment.STORAGE, MemoryResidency.REMOTE)
    finally:
        ad.close()


class Listener:
    def __init__(self):
        self.stored = []

    def on_l2_keys_stored(self, keys, sizes):
        self.stored.extend(zip(keys, sizes))

    def on_l2_keys_accessed(self, keys):
        pass

    def on_l2_keys_deleted(self, keys):
        pass


def store(ad, keys, n):
    tid = ad.submit_store_task(keys, [FakeObj(n, b"z" * n) for _ in keys])
    wait_fd(ad.get_store_event_fd())
    assert ad.pop_completed_store_tasks()[tid].is_successful()


def test_name_to_key_round_trip():
    for k in (key(1), key(2, salt="tenant-a"),
              ObjectKey(chunk_hash=b"\x07" * 32, model_name="m", kv_rank=0x1234,
                        object_group_id=3)):
        back = _name_to_key(_key_to_name(k))
        assert _key_to_name(back) == _key_to_name(k)
        assert (back.kv_rank, back.object_group_id, back.chunk_hash, back.cache_salt) == \
            (k.kv_rank, k.object_group_id, k.chunk_hash, k.cache_salt)
    # '/' is folded, so the model comes back folded (same object, see docstring)
    assert _name_to_key(_key_to_name(key(1))).model_name == "Qwen_Qwen3-14B"
    for junk in (".daos-l2-probe.123", "a@b", "m@zz@0@00", "m@0@0@0g", "@0@0@00"):
        assert _name_to_key(junk) is None, junk


def test_restart_counts_objects_from_earlier_run():
    n = 4096
    ad, dfs = make()
    store(ad, [key(1), key(2), key(3, salt="t")], n)
    ad.close()
    dfs.files["/mp/not-a-key"] = bytearray(b"x" * 10)

    # Before the fix a restart started at 0 bytes and these three objects
    # were never charged or evictable.
    ad, _ = make(dfs=dfs)
    assert ad.wait_scan(5)
    assert ad.get_usage().total_bytes_used == 3 * n
    st = ad.report_status()["scan"]
    assert st["state"] == "done" and st["objects"] == 3 and st["bytes"] == 3 * n
    assert st["skipped"] == 1
    assert ad.get_usage().bytes_by_cache_salt["t"] == n

    # The eviction controller registers after construction: it must still
    # learn the keys, and deleting them must bring accounting back to 0.
    lis = Listener()
    ad.register_listener(lis)
    assert sorted(_key_to_name(k) for k, _ in lis.stored) == \
        sorted(_key_to_name(k) for k in (key(1), key(2), key(3, salt="t")))
    assert all(sz == n for _, sz in lis.stored)
    ad.delete([k for k, _ in lis.stored])
    assert ad.get_usage().total_bytes_used == 0
    assert set(dfs.files) == {"/mp/not-a-key"}
    ad.close()


class GatedDfs(FakeDfs):
    """iterdir blocks until the test opens the gate -- after listing, or
    (``list_after_gate``) before it, so what the test writes meanwhile is
    listed and stat'ed by the scan."""

    def __init__(self, files, list_after_gate=False):
        super().__init__()
        self.files = files
        self.list_after_gate = list_after_gate
        self.listed = threading.Event()
        self.gate = threading.Event()

    def iterdir(self, path):
        if self.list_after_gate:
            self.listed.set()
            assert self.gate.wait(5)
        names = list(super().iterdir(path))
        if not self.list_after_gate:
            self.listed.set()
            assert self.gate.wait(5)
        yield from names


def test_listener_registered_during_scan_hears_keys_once():
    n = 1024
    ad, dfs = make()
    store(ad, [key(1), key(2)], n)
    ad.close()
    gated = GatedDfs(dfs.files)
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    lis = Listener()
    ad.register_listener(lis)        # scan still running
    assert lis.stored == []
    gated.gate.set()
    assert ad.wait_scan(5)
    assert len(lis.stored) == 2
    ad.close()


def test_store_during_scan_is_not_double_counted():
    n = 1024
    ad, dfs = make()
    store(ad, [key(1)], n)
    ad.close()
    gated = GatedDfs(dfs.files, list_after_gate=True)
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    # key(1) re-store: same size, skipped. key(2): new, written before the scan
    # lists the directory -- the scan sees it too, and must leave it to the
    # store's own notification.
    store(ad, [key(1), key(2)], n)
    assert ad.get_usage().total_bytes_used == n
    gated.gate.set()
    assert ad.wait_scan(5)
    assert ad.get_usage().total_bytes_used == 2 * n
    ad.close()


def test_scan_defaults_and_opt_out():
    ad, dfs = make()
    store(ad, [key(1)], 512)
    ad.close()
    # no capacity -> no eviction -> no scan by default
    ad, _ = make(dfs=dfs, max_capacity_gb=0)
    assert ad.report_status()["scan"]["state"] == "off"
    assert ad.get_usage().total_bytes_used == 0
    ad.close()
    ad, _ = make(dfs=dfs, scan_on_start=False)
    assert ad.report_status()["scan"]["state"] == "off"
    ad.close()
    ad, _ = make(dfs=dfs, max_capacity_gb=0, scan_on_start=True)
    assert ad.wait_scan(5) and ad.get_usage().total_bytes_used == 512
    ad.close()
    try:
        DaosL2AdapterConfig.from_dict({"type": "daos", "pool": "p", "container": "c",
                                       "scan_on_start": "yes"})
    except ValueError:
        pass
    else:
        raise AssertionError("accepted scan_on_start='yes'")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL PASS")
