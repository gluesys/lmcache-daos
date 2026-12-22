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
  * every task signals its eventfd exactly once and results are popped once.
"""

from __future__ import annotations

import ctypes
import os
import select
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import torch  # noqa: E402

from lmcache.v1.distributed.api import MemoryLayoutDesc, ObjectKey  # noqa: E402

from lmcache_daos.mp.l2_adapter import (  # noqa: E402
    DaosL2Adapter,
    DaosL2AdapterConfig,
    _decode_salt,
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
            if len(buf) < offset:                      # sparse, as a file is
                buf.extend(bytes(offset - len(buf)))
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

    def lookup(self, path, flags=0):
        return path

    def release(self, h):
        pass

    def move(self, parent, name, new_parent, new_name):
        with self.lock:
            if parent + "/" + name not in self.files:
                raise OSError(2, "ENOENT", name)
            self.files[new_parent + "/" + new_name] = self.files.pop(parent + "/" + name)

    def iterdir(self, path="/"):
        with self.lock:
            return [p[len(path) + 1:] for p in self.files
                    if p.startswith(path + "/") and "/" not in p[len(path) + 1:]]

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
        # delete_grace_s 0 unless a test asks: the older tests count files
        # right after a delete.
        dict({"type": "daos", "pool": "p", "container": "c", "root": "/mp",
              "workers": 4, "max_capacity_gb": 1, "load_schedule": schedule,
              "delete_grace_s": 0}, **extra)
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



def _store(ad, keys, objs):
    tid = ad.submit_store_task(keys, objs)
    wait_fd(ad.get_store_event_fd())
    return ad.pop_completed_store_tasks()[tid]


def _load(ad, keys, objs):
    tid = ad.submit_load_task(keys, objs)
    return wait_result(ad.query_load_result, tid, ad.get_load_event_fd())


def _lookup(ad, keys, n):
    layout = MemoryLayoutDesc(shapes=[torch.Size([n])], dtypes=[torch.uint8])
    tid = ad.submit_lookup_and_lock_task(keys, layout)
    bm = wait_result(ad.query_lookup_and_lock_result, tid, ad.get_lookup_and_lock_event_fd())
    ad.submit_unlock(keys)
    return bm


def test_full_length_read_with_a_hole_is_a_miss():
    """What DAOS returns when another server removes the object mid-read:
    every byte asked for, one chunk of them zero. Length says hit."""
    ad, dfs = make(verify_checksum=True)
    n = 1 << 16
    k = key(4)
    payload = bytes(range(256)) * (n // 256)
    assert _store(ad, [k], [FakeObj(n, payload)]).is_successful()
    path = next(iter(dfs.files))
    assert len(dfs.files[path]) == n + 16, "payload + trailer"
    assert ad.get_usage().total_bytes_used == n, "accounting stays in payload bytes"

    dst = FakeObj(n)
    assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == payload

    dfs.files[path][8192:12288] = bytes(4096)          # the hole
    assert _lookup(ad, [k], n).test(0), "size is still right"
    assert not _load(ad, [k], [FakeObj(n)]).test(0)
    st = ad.report_status()
    assert st["load_checksum_mismatch"] == 1 and st["verify_checksum"] is True
    assert st["errors"] == 0 and st["healthy"] is True, "a miss, not an outage"

    # Wrong at rest: the next store must rewrite, not skip on size.
    r = _store(ad, [k], [FakeObj(n, payload)])
    assert r.is_successful() and r.bytes_transferred() == n
    assert ad.report_status()["store_rewritten"] == 1
    dst = FakeObj(n)
    assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == payload
    assert _store(ad, [k], [FakeObj(n, payload)]).bytes_transferred() == 0, "skips again"
    ad.delete([k])
    assert not dfs.files and ad.get_usage().total_bytes_used == 0
    ad.close()


def test_damaged_trailer_is_a_miss():
    ad, dfs = make(verify_checksum=True)
    n = 4096
    k = key(5)
    _store(ad, [k], [FakeObj(n, b"q" * n)])
    path = next(iter(dfs.files))
    dfs.files[path][n:n + 16] = bytes(16)              # a hole over the trailer
    assert not _load(ad, [k], [FakeObj(n)]).test(0)
    assert ad.report_status()["load_no_trailer"] == 1
    # Right size, bad trailer: the next store must repair it, not skip it.
    assert _store(ad, [k], [FakeObj(n, b"q" * n)]).bytes_transferred() == n
    dst = FakeObj(n)
    assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"q" * n
    assert ad.report_status()["store_rewritten"] == 1
    ad.close()


def _wait_stores(ad, tids, timeout=5.0):
    done, end = {}, time.time() + timeout
    while time.time() < end and not all(t in done for t in tids):
        done.update(ad.pop_completed_store_tasks())
        time.sleep(0.01)
    return done


def test_later_stores_of_a_key_are_put_off_and_hold_no_worker():
    """An object has its final size before its payload is all there, so a
    second store that only looked at the size would call it stored. It is put
    off until the first is done -- without sitting on a thread that loads of
    other keys need."""
    for cksum in (True, False):
        dfs = FakeDfs()
        ad, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=30)
        n = 4096
        k, other = key(11), key(15)
        _store(ad, [other], [FakeObj(n, b"z" * n)])
        in_payload, go = threading.Event(), threading.Event()
        real = dfs.write_obj_from

        def slow(h, offset, length, src):
            if offset == 0 and not in_payload.is_set():
                in_payload.set()                       # first store, mid-way
                go.wait(5)
            return real(h, offset, length, src)
        dfs.write_obj_from = slow
        first = ad.submit_store_task([k], [FakeObj(n, b"s" * n)])
        assert in_payload.wait(5)
        # more of them than there are workers of either kind
        later = [ad.submit_store_task([k], [FakeObj(n, b"s" * n)]) for _ in range(12)]
        time.sleep(0.3)
        assert not ad.pop_completed_store_tasks(), "final size, but not stored yet"
        dst = FakeObj(n)
        assert _load(ad, [other], [dst]).test(0) and bytes(dst.buf) == b"z" * n, \
            "a load of another key gets through meanwhile"
        go.set()
        done = _wait_stores(ad, [first] + later)
        assert done[first].is_successful() and done[first].bytes_transferred() == n
        assert all(done[t].is_successful() and done[t].bytes_transferred() == 0 for t in later)
        assert not any("/.trash/" in p for p in dfs.files), "nothing was moved away"
        assert ad.report_status()["store_deferred"] >= 12
        assert ad.get_usage().total_bytes_used == 2 * n
        dst = FakeObj(n)
        assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
        ad.close()


def test_second_store_does_not_report_success_for_an_object_the_first_fails_on():
    for cksum in (True, False):
        dfs = FakeDfs()
        ad, _ = make(dfs=dfs, verify_checksum=cksum)
        n = 4096
        k = key(13)
        in_payload, go = threading.Event(), threading.Event()
        real = dfs.write_obj_from

        def torn(h, offset, length, src):
            if offset == 0 and not in_payload.is_set():
                in_payload.set()
                go.wait(5)
                return real(h, offset, length // 2, src)   # the first one's: short
            return real(h, offset, length, src)
        dfs.write_obj_from = torn
        first = ad.submit_store_task([k], [FakeObj(n, b"s" * n)])
        assert in_payload.wait(5)
        second = ad.submit_store_task([k], [FakeObj(n, b"s" * n)])
        time.sleep(0.2)
        go.set()
        done = _wait_stores(ad, [first, second])
        assert not done[first].is_successful()
        assert done[second].is_successful() and done[second].bytes_transferred() == n, \
            "it wrote the object itself"
        dst = FakeObj(n)
        assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
        assert ad.get_usage().total_bytes_used == n
        ad.close()


def _write_then_enospc(dfs):
    """A DFS write that runs out of space part-way, as DAOS does it: the
    chunk that sets the size lands, the ones before it do not, and the call
    raises. What is left has the full length and a zero-filled hole."""
    from lmcache_daos.dfs_binding import DaosError
    real = dfs.write_obj_from

    def write(h, offset, length, src):
        if offset == 0 and length > 64:
            half = length // 2
            tail = ctypes.cast(ctypes.addressof(src) + half, ctypes.POINTER(ctypes.c_char))
            real(h, half, length - half, tail)
            raise DaosError("dfs_sys_write", 28)
        return real(h, offset, length, src)
    dfs.write_obj_from = write
    return real


def test_a_store_that_fails_part_way_leaves_nothing_a_lookup_could_hit():
    for cksum in (False, True):
        for grace in (0, 10):
            dfs = FakeDfs()
            ad, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=grace)
            peer, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=grace)
            n, k = 4096, key(21)
            real = _write_then_enospc(dfs)
            assert not _store(ad, [k], [FakeObj(n, b"s" * n)]).is_successful()
            assert not _lookup(peer, [k], n).test(0), "another server: a miss"
            assert not _lookup(ad, [k], n).test(0)
            assert dfs.stat_size(ad._path(k)) is None, "nothing left under the key"
            st = ad.report_status()
            assert st.get("store_failed_cleared") == 1 and st.get("store_failed_left") == 0
            dfs.write_obj_from = real                  # space again
            res = _store(ad, [k], [FakeObj(n, b"s" * n)])
            assert res.is_successful() and res.bytes_transferred() == n, \
                "written, not skipped as already there"
            dst = FakeObj(n)
            assert _load(peer, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
            ad.close()
            peer.close()


def test_a_failed_store_that_cannot_be_cleared_is_a_miss_everywhere():
    # The object it leaves is short, so no server needs to know it failed:
    # not the peer, not without a checksum, not this server after a restart.
    for cksum in (False, True):
        dfs = FakeDfs()
        ad, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=10)
        peer, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=10)
        n, k = 4096, key(22)
        total = n + ad._tail
        real = _write_then_enospc(dfs)
        move, remove = dfs.move, dfs.remove

        def refuse(*a):
            raise OSError(28, "ENOSPC")
        dfs.move = dfs.remove = refuse
        assert not _store(ad, [k], [FakeObj(n, b"s" * n)]).is_successful()
        left = dfs.stat_size(ad._path(k))
        assert left is not None and left < total, "left in place, short"
        assert not _lookup(peer, [k], n).test(0), "another server: a miss"
        assert not _lookup(ad, [k], n).test(0)
        assert not _load(peer, [k], [FakeObj(n)]).test(0)
        assert ad.report_status().get("store_failed_left") == 1
        dfs.write_obj_from, dfs.move, dfs.remove = real, move, remove
        res = _store(peer, [k], [FakeObj(n, b"s" * n)])
        assert res.is_successful() and res.bytes_transferred() == n, "replaced, not skipped"
        dst = FakeObj(n)
        assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
        ad.close()
        peer.close()


def test_a_failed_store_does_not_take_away_what_another_server_stored():
    # A's write fails; before A gets to clean up, B stores the key whole.
    from lmcache_daos.dfs_binding import DaosError
    for cksum in (False, True):
        for grace in (0, 10):
            dfs = FakeDfs()
            a, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=grace)
            b, _ = make(dfs=dfs, verify_checksum=cksum, delete_grace_s=grace)
            n, k = 4096, key(23)
            real = dfs.write_obj_from
            armed = [True]

            def write(h, offset, length, src):
                if armed[0] and offset == 0 and length > 64:
                    armed[0] = False
                    half = length // 2
                    t = ctypes.cast(ctypes.addressof(src) + half, ctypes.POINTER(ctypes.c_char))
                    real(h, half, length - half, t)
                    assert _store(b, [k], [FakeObj(n, b"b" * n)]).is_successful()
                    raise DaosError("dfs_sys_write", 28)
                return real(h, offset, length, src)
            dfs.write_obj_from = write
            assert not _store(a, [k], [FakeObj(n, b"a" * n)]).is_successful()
            assert dfs.stat_size(a._path(k)) == n + a._tail, "B's object stays"
            assert a.report_status().get("store_failed_cleared") == 0
            for ad in (a, b):
                assert _lookup(ad, [k], n).test(0)
                dst = FakeObj(n)
                assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"b" * n
            a.close()
            b.close()


def test_an_object_being_written_is_short_until_its_last_byte():
    for cksum in (False, True):
        dfs = FakeDfs()
        ad, _ = make(dfs=dfs, verify_checksum=cksum)
        n, k = 4096, key(24)
        total = n + ad._tail
        real = dfs.write_obj_from
        seen = []

        def write(h, offset, length, src):
            seen.append((offset, length, dfs.stat_size(h)))
            return real(h, offset, length, src)
        dfs.write_obj_from = write
        assert _store(ad, [k], [FakeObj(n, b"s" * n)]).is_successful()
        assert seen[-1] == (total - 1, 1, total - 1), seen
        assert all(off + ln < total for off, ln, _ in seen[:-1]), seen
        dst = FakeObj(n)
        assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
        ad.close()


def test_an_object_within_one_chunk_is_written_in_one_go():
    # One chunk is one dkey and one update: no partial object to guard
    # against. Larger ones, or any with a trailer, still seal.
    # With a trailer, the payload goes first and the trailer seals: whole
    # when it fits in one chunk, else its last byte apart.
    for cksum, n, writes in ((False, 8192, [(0, 8192)]),
                             (False, 8193, [(0, 8192), (8192, 1)]),
                             (True, 4096, [(0, 4096), (4096, 16)]),
                             (True, 8180, [(0, 8180), (8180, 15), (8195, 1)])):
        dfs = FakeDfs()
        dfs.chunk_size = lambda h: 8192
        ad, _ = make(dfs=dfs, verify_checksum=cksum)
        real = dfs.write_obj_from
        seen = []

        def write(h, offset, length, src):
            seen.append((offset, length))
            return real(h, offset, length, src)
        dfs.write_obj_from = write
        k = key(25)
        assert _store(ad, [k], [FakeObj(n, b"s" * n)]).is_successful()
        assert seen == writes, (cksum, n, seen)
        dst = FakeObj(n)
        assert _load(ad, [k], [dst]).test(0) and bytes(dst.buf) == b"s" * n
        ad.close()


def test_replacing_an_object_this_server_counted_does_not_count_it_twice():
    dfs = FakeDfs()
    ad, _ = make(dfs=dfs, verify_checksum=True)
    n = 4096
    k = key(16)
    _store(ad, [k], [FakeObj(n, b"u" * n)])
    path = next(iter(dfs.files))
    del dfs.files[path][n:]                            # the trailer cut off
    assert not _load(ad, [k], [FakeObj(n)]).test(0)
    assert _store(ad, [k], [FakeObj(n, b"u" * n)]).bytes_transferred() == n
    assert ad.get_usage().total_bytes_used == n, "replaced, not added"
    assert _load(ad, [k], [FakeObj(n)]).test(0)
    ad.delete([k])
    assert ad.get_usage().total_bytes_used == 0

    # A delete that fails changes nothing: the key stays counted once, through
    # a repair of the object and to the delete that does work.
    ad2, dfs2 = make(verify_checksum=True, delete_grace_s=30)
    _store(ad2, [k], [FakeObj(n, b"u" * n)])
    real_move, failed = dfs2.move, []

    def move(*a, **kw):
        if not failed:
            failed.append(1)
            raise OSError(5, "Input/output error")
        return real_move(*a, **kw)
    dfs2.move = move
    ad2.delete([k])
    path2 = next(p for p in dfs2.files if "/.trash/" not in p)
    assert failed and ad2.get_usage().total_bytes_used == n, "still there, still counted"
    dfs2.files[path2][n:n + 16] = bytes(16)            # same size, trailer damaged
    assert not _load(ad2, [k], [FakeObj(n)]).test(0)
    assert _store(ad2, [k], [FakeObj(n, b"u" * n)]).bytes_transferred() == n
    assert ad2.get_usage().total_bytes_used == n
    ad2.delete([k])
    assert ad2.get_usage().total_bytes_used == 0
    ad2.close()

    # A store of the key while its delete is between the move and the
    # accounting: put off until the delete is done, then counted as new.
    ad3, dfs3 = make(delete_grace_s=30)
    _store(ad3, [k], [FakeObj(n, b"u" * n)])
    moved, go = threading.Event(), threading.Event()
    real_move3 = dfs3.move

    def move3(*a, **kw):
        r = real_move3(*a, **kw)
        moved.set()
        go.wait(5)
        return r
    dfs3.move = move3
    deleter = threading.Thread(target=ad3.delete, args=([k],))
    deleter.start()
    assert moved.wait(5)
    tid = ad3.submit_store_task([k], [FakeObj(n, b"v" * n)])
    time.sleep(0.2)
    assert not ad3.pop_completed_store_tasks(), "not before the delete has settled"
    go.set()
    deleter.join(5)
    done = _wait_stores(ad3, [tid])
    assert done[tid].is_successful() and done[tid].bytes_transferred() == n
    dst = FakeObj(n)
    assert _load(ad3, [k], [dst]).test(0) and bytes(dst.buf) == b"v" * n
    assert ad3.get_usage().total_bytes_used == n
    dfs3.move = real_move3
    ad3.delete([k])
    assert ad3.get_usage().total_bytes_used == 0
    ad3.close()

    # The other way round: an eviction of A while a batch holding A and a new
    # B is being stored. The delete is not dropped; it runs after the batch.
    ad4, dfs4 = make(delete_grace_s=30)
    a_key, b_key = key(17), key(18)
    _store(ad4, [a_key], [FakeObj(n, b"a" * n)])
    in_b, go4 = threading.Event(), threading.Event()
    real_w = dfs4.write_obj_from

    def write4(h, offset, length, src):
        if not in_b.is_set():                          # the only write: A is skipped
            in_b.set()
            go4.wait(5)
        return real_w(h, offset, length, src)
    dfs4.write_obj_from = write4
    tid = ad4.submit_store_task([a_key, b_key], [FakeObj(n, b"a" * n), FakeObj(n, b"b" * n)])
    assert in_b.wait(5)
    ad4.delete([a_key])
    assert ad4.report_status()["delete_deferred"] == 1
    go4.set()
    done = _wait_stores(ad4, [tid])
    assert done[tid].is_successful() and done[tid].bytes_transferred() == n
    end = time.time() + 5
    while time.time() < end and ad4.get_usage().total_bytes_used != n:
        time.sleep(0.01)
    assert ad4.get_usage().total_bytes_used == n, "B's payload only"
    assert not _lookup(ad4, [a_key], n).test(0) and _lookup(ad4, [b_key], n).test(0)
    ad4.close()

    # ...and a store of A accepted after that delete comes after it, however
    # late the delete gets going: it writes A anew, and A stays.
    ad5, dfs5 = make(delete_grace_s=30)
    _store(ad5, [a_key], [FakeObj(n, b"a" * n)])
    in_b5, go5, go_del = threading.Event(), threading.Event(), threading.Event()
    real_w5, real_del = dfs5.write_obj_from, ad5._delete_claimed

    def write5(h, offset, length, src):
        if not in_b5.is_set():
            in_b5.set()
            go5.wait(5)
        return real_w5(h, offset, length, src)

    def slow_delete(todo):
        go_del.wait(5)                                 # the delete worker starts late
        return real_del(todo)
    dfs5.write_obj_from = write5
    batch = ad5.submit_store_task([a_key, b_key], [FakeObj(n, b"a" * n), FakeObj(n, b"b" * n)])
    assert in_b5.wait(5)
    ad5._delete_claimed = slow_delete
    ad5.delete([a_key])
    again = ad5.submit_store_task([a_key], [FakeObj(n, b"A" * n)])
    go5.set()
    assert batch in _wait_stores(ad5, [batch])
    time.sleep(0.3)
    assert again not in ad5.pop_completed_store_tasks(), "not ahead of the delete"
    go_del.set()
    done = _wait_stores(ad5, [again])
    assert done[again].is_successful() and done[again].bytes_transferred() == n
    assert _lookup(ad5, [a_key], n).test(0) and _lookup(ad5, [b_key], n).test(0)
    dst = FakeObj(n)
    assert _load(ad5, [a_key], [dst]).test(0) and bytes(dst.buf) == b"A" * n
    assert ad5.get_usage().total_bytes_used == 2 * n
    ad5.close()

    # Deleted by another server meanwhile: evicting it here gives the usage back.
    _store(ad, [k], [FakeObj(n, b"u" * n)])
    del dfs.files[next(p for p in dfs.files if "/.trash/" not in p)]
    ad.delete([k])
    assert ad.get_usage().total_bytes_used == 0
    ad.close()


def test_a_reaper_with_a_shorter_grace_period_waits_for_the_deleters():
    dfs = FakeDfs()
    slow, _ = make(dfs=dfs, delete_grace_s=10)
    n = 1024
    _store(slow, [key(12)], [FakeObj(n, b"t" * n)])
    quick, _ = make(dfs=dfs, delete_grace_s=0.2)      # its reaper scans every 50 ms
    slow.delete([key(12)])
    time.sleep(1.0)
    assert [p for p in dfs.files if "/.trash/" in p], "10 s entry outlives a 0.2 s reaper"
    assert quick.report_status()["reaped"] == 0
    quick.close()
    slow.close()


def test_close_waits_for_the_reaper_before_releasing_the_connection():
    dfs = FakeDfs()
    dfs.files["/mp/.trash/%x.deadbeef.1" % int((time.time() - 3600) * 1000)] = bytearray(b"x")
    dfs.files["/mp/.trash/%x.deadbeef.2" % int((time.time() - 3600) * 1000)] = bytearray(b"y")
    in_remove, go, order = threading.Event(), threading.Event(), []
    real_remove, real_close = dfs.remove, dfs.close

    def remove(path):
        if "/.trash/" not in path:                     # the start-up probe's
            return real_remove(path)
        in_remove.set()
        go.wait(5)
        order.append("remove")
        return real_remove(path)

    def close():
        order.append("close")
        return real_close()
    dfs.remove, dfs.close = remove, close
    ad, _ = make(dfs=dfs, delete_grace_s=30)
    assert in_remove.wait(5)
    closer = threading.Thread(target=ad.close)
    closer.start()
    time.sleep(0.3)
    assert order == [], "close() must not release the connection under a DFS call"
    go.set()
    closer.join(10)
    assert order == ["remove", "close"], order         # and no second remove after it



def test_bare_payload_objects_are_misses_and_get_replaced():
    """Objects written with verify_checksum off (or by an older adapter) have
    no trailer: unverifiable, so a miss -- and the store that follows the
    miss replaces them. The reverse direction likewise."""
    dfs = FakeDfs()
    old, _ = make(dfs=dfs)
    n = 4096
    k = key(6)
    _store(old, [k], [FakeObj(n, b"o" * n)])
    path = next(iter(dfs.files))
    assert len(dfs.files[path]) == n, "bare payload when off"
    dst = FakeObj(n)
    assert _load(old, [k], [dst]).test(0) and bytes(dst.buf) == b"o" * n

    new, _ = make(dfs=dfs, verify_checksum=True)
    assert not _lookup(new, [k], n).test(0)
    assert not _load(new, [k], [FakeObj(n)]).test(0)
    assert _store(new, [k], [FakeObj(n, b"o" * n)]).bytes_transferred() == n
    assert len(dfs.files[path]) == n + 16
    assert _lookup(new, [k], n).test(0) and _load(new, [k], [FakeObj(n)]).test(0)
    assert new.get_usage().total_bytes_used == n, "a replacement is this server's to count"

    # The same with the size check off: lookup takes the bare object for a
    # hit, load finds no trailer, and the store that replaces it is counted.
    # Disable start-up scan here because ``k`` from ``new`` is already in
    # ``dfs`` and this assertion checks accounting for ``k2`` alone.
    loose, _ = make(dfs=dfs, verify_checksum=True, verify_size=False,
                    scan_on_start=False)
    k2 = key(14)
    _store(old, [k2], [FakeObj(n, b"p" * n)])
    assert _lookup(loose, [k2], n).test(0)
    assert not _load(loose, [k2], [FakeObj(n)]).test(0)
    assert _store(loose, [k2], [FakeObj(n, b"p" * n)]).bytes_transferred() == n
    assert loose.get_usage().total_bytes_used == n
    loose.delete([k2])
    assert loose.get_usage().total_bytes_used == 0
    loose.close()

    assert not _lookup(old, [k], n).test(0), "the other layout is a miss here too"
    assert _store(old, [k], [FakeObj(n, b"o" * n)]).bytes_transferred() == n
    assert len(dfs.files[path]) == n, "replaced, not left longer"
    old.close()
    new.close()


def test_delete_renames_into_the_trash_and_reaps_after_the_grace_period():
    """A read under way holds the object, not the name: delete() may take the
    name at once but must leave the object alone until no read can hold it."""
    ad, dfs = make(delete_grace_s=0.4)
    n = 4096
    ks = [key(8), key(9)]
    _store(ad, ks, [FakeObj(n, b"a" * n), FakeObj(n, b"b" * n)])
    assert ad.get_usage().total_bytes_used == 2 * n
    ad.delete(ks)
    live = [p for p in dfs.files if "/.trash/" not in p]
    trash = [p for p in dfs.files if p.startswith("/mp/.trash/")]
    assert live == [] and len(trash) == 2, "gone from the namespace, bytes still there"
    assert sorted(bytes(dfs.files[p][:1]) for p in trash) == [b"a", b"b"]
    assert ad.get_usage().total_bytes_used == 0
    assert not _lookup(ad, ks, n).test(0) and not _load(ad, [ks[0]], [FakeObj(n)]).test(0)
    st = ad.report_status()
    assert st["trashed"] == 2 and st["deleted"] == 2 and st["delete_grace_s"] == 0.4

    ad.delete(ks)                                   # already gone: nothing to do
    assert ad.report_status()["trashed"] == 2

    # The same key stored again is a new object; the old one is still trash.
    _store(ad, [ks[0]], [FakeObj(n, b"c" * n)])
    assert _load(ad, [ks[0]], [FakeObj(n)]).test(0)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any("/.trash/" in p for p in dfs.files):
        time.sleep(0.05)
    assert not any("/.trash/" in p for p in dfs.files), "reaped after the grace period"
    assert len(dfs.files) == 1 and ad.report_status()["reaped"] == 2
    ad.close()


def test_trash_left_by_another_server_is_reaped_only_when_due():
    dfs = FakeDfs()
    dfs.files["/mp/.trash/%x.deadbeef.1" % int((time.time() - 3600) * 1000)] = bytearray(b"old")
    dfs.files["/mp/.trash/%x.deadbeef.2" % int((time.time() + 600) * 1000)] = bytearray(b"fresh")
    dfs.files["/mp/.trash/not-a-trash-name"] = bytearray(b"?")
    ad, _ = make(dfs=dfs, delete_grace_s=30)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(dfs.files) == 3:
        time.sleep(0.05)
    assert sorted(bytes(v) for v in dfs.files.values()) == [b"?", b"fresh"]
    ad.close()
    assert len(dfs.files) == 2, "close() leaves what is not due"


def test_a_replaced_object_goes_through_the_trash_too():
    ad, dfs = make(delete_grace_s=30)
    n = 2048
    k = key(10)
    _store(ad, [k], [FakeObj(n, b"x" * n)])
    path = next(p for p in dfs.files if "/.trash/" not in p)
    del dfs.files[path][n // 2:]                    # torn
    _store(ad, [k], [FakeObj(n, b"x" * n)])
    assert len(dfs.files[path]) == n
    assert [len(v) for p, v in dfs.files.items() if "/.trash/" in p] == [n // 2]
    ad.close()


def test_defaults():
    cfg = DaosL2AdapterConfig.from_dict({"type": "daos", "pool": "p", "container": "c"})
    assert cfg.delete_grace_s == 10.0 and cfg.verify_checksum is False
    for bad in ({"delete_grace_s": -1}, {"delete_grace_s": True}, {"delete_grace_s": "1"}):
        try:
            DaosL2AdapterConfig.from_dict(
                dict({"type": "daos", "pool": "p", "container": "c"}, **bad))
        except ValueError:
            continue
        raise AssertionError("accepted %r" % bad)


def test_checksum_is_not_applied_with_rank_guard():
    cfg = DaosL2AdapterConfig.from_dict(
        {"type": "daos", "pool": "p", "container": "c", "rank_guard": True,
         "verify_checksum": True})
    ad = DaosL2Adapter(cfg, dfs_factory=FakeDfs)
    assert ad.report_status()["verify_checksum"] is False
    assert ad.report_status()["delete_grace_s"] == 0.0
    n = 1024
    _store(ad, [key(7)], [FakeObj(n, b"g" * n)])
    assert [len(b) for b in ad._dfs.files.values()] == [n]
    ad.close()
    try:
        DaosL2AdapterConfig.from_dict(
            {"type": "daos", "pool": "p", "container": "c", "verify_checksum": 1})
    except ValueError:
        pass
    else:
        raise AssertionError("verify_checksum must be a boolean")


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


class _ScanListener:
    def __init__(self):
        self.stored = []
        self.deleted = []

    def on_l2_keys_stored(self, keys, sizes):
        self.stored.extend(zip(keys, sizes))

    def on_l2_keys_accessed(self, keys):
        pass

    def on_l2_keys_deleted(self, keys):
        self.deleted.extend(keys)


def _store_keys(ad, keys, n):
    objs = [FakeObj(n, bytes([i + 1]) * n) for i in range(len(keys))]
    tid = ad.submit_store_task(keys, objs)
    wait_fd(ad.get_store_event_fd())
    done = ad.pop_completed_store_tasks()
    assert done[tid].is_successful()


def test_name_to_key_roundtrip():
    from types import SimpleNamespace

    for k in (key(1), key(2, salt="tenant-a"), key(3, salt="tenant_a"),
              key(4, salt="a%25b"), key(5, salt="a%b"), key(6, salt="s1"),
              ObjectKey(chunk_hash=b"\x07" * 32, model_name="m", kv_rank=0x1234,
                        object_group_id=3)):
        name = _key_to_name(k)
        assert "/" not in name, name
        back = _name_to_key(name)
        assert back is not None and _key_to_name(back) == name
        assert (back.kv_rank, back.object_group_id, back.chunk_hash, back.cache_salt) == \
            (k.kv_rank, k.object_group_id, k.chunk_hash, k.cache_salt)
    # Plain salts without '/' keep the exact 5-part legacy format verbatim.
    assert _key_to_name(key(4, salt="a%25b")).endswith("@a%25b")
    assert _key_to_name(key(5, salt="a%b")).endswith("@a%b")
    assert _key_to_name(key(6, salt="s1")).endswith("@s1")
    # Older LMCache builds permitted '/' in cache_salt (newer LMCache rejects it
    # in ObjectKeyIdentity.__post_init__): verify the distinct 6-part 's1'
    # format stays lossless and never collides 'tenant/a' with 'tenant_a' or
    # 'a%25/b' with 'a%25b'.
    slash_stub = SimpleNamespace(
        chunk_hash=bytes([3]) * 32,
        model_name="Qwen/Qwen3-14B",
        kv_rank=0,
        object_group_id=0,
        cache_salt="tenant/a",
    )
    slash_name = _key_to_name(slash_stub)
    assert "/" not in slash_name and slash_name.endswith("@s1@tenant%2Fa")
    assert slash_name != _key_to_name(key(3, salt="tenant_a"))
    assert _decode_salt(slash_name.rsplit("@", 1)[1]) == "tenant/a"
    slash_pct_stub = SimpleNamespace(
        chunk_hash=bytes([4]) * 32,
        model_name="Qwen/Qwen3-14B",
        kv_rank=0,
        object_group_id=0,
        cache_salt="a%25/b",
    )
    slash_pct_name = _key_to_name(slash_pct_stub)
    assert slash_pct_name.endswith("@s1@a%2525%2Fb")
    assert _decode_salt(slash_pct_name.rsplit("@", 1)[1]) == "a%25/b"
    # '/' is folded, so the model comes back folded (same object, see docstring)
    assert _name_to_key(_key_to_name(key(1))).model_name == "Qwen_Qwen3-14B"
    for junk in (".daos-l2-probe.123", ".trash", "a@b", "m@zz@0@00", "m@0@0@0g",
                 "@0@0@00", "m@0@0@00", "m@00000000@0@00@",
                 "m@00000000@0@00@s1@tenant_a", "m@00000000@0@00@s1@tenant%2fa",
                 "m@00000000@0@00@v2@tenant%2Fa"):
        assert _name_to_key(junk) is None, junk


def test_restart_counts_objects_from_earlier_run():
    n = 4096
    ad, dfs = make()
    try:
        slash_key = key(4, salt="tenant/a")
    except ValueError:
        # Newer LMCache forbids '/' in ObjectKey.cache_salt; test distinct
        # salts including literal '%2F' instead.
        slash_key = key(4, salt="tenant%2Fa")
    stored_input = [key(1), key(2), key(3, salt="t"), slash_key]
    _store_keys(ad, stored_input, n)
    ad.close()
    # Pre-existing legacy object whose literal cache_salt contains '%',
    # placed directly in DFS without going through _store_keys().
    legacy_pct_key = key(5, salt="a%25b")
    legacy_pct_name = (
        f"Qwen_Qwen3-14B@00000000@0@{legacy_pct_key.chunk_hash.hex()}@a%25b"
    )
    dfs.files[f"/mp/{legacy_pct_name}"] = bytearray(b"p" * n)
    dfs.files["/mp/not-a-key"] = bytearray(b"x" * 10)
    expected_keys = stored_input + [legacy_pct_key]

    # Before the fix a restart started at 0 bytes and these objects
    # were never charged or evictable.
    ad, _ = make(dfs=dfs)
    assert ad.wait_scan(5)
    assert ad.get_usage().total_bytes_used == 5 * n
    st = ad.report_status()["scan"]
    assert st["state"] == "done" and st["objects"] == 5 and st["bytes"] == 5 * n
    assert st["skipped"] == 1
    by_salt = ad.get_usage().bytes_by_cache_salt
    assert by_salt["t"] == n
    assert by_salt[slash_key.cache_salt] == n
    assert by_salt["a%25b"] == n
    assert "tenant_a" not in by_salt

    # The eviction controller registers after construction: it must still
    # learn the keys, and deleting them must bring accounting back to 0.
    lis = _ScanListener()
    ad.register_listener(lis)
    assert sorted(_key_to_name(k) for k, _ in lis.stored) == \
        sorted(_key_to_name(k) for k in expected_keys)
    assert all(sz == n for _, sz in lis.stored)

    # Pre-existing '@a%25b' object must remain a lookup HIT under
    # key(..., salt="a%25b"), and locking the original 'Qwen/Qwen3-14B' key
    # must protect its physical DFS object against delete() of the folded
    # scan alias ('Qwen_Qwen3-14B') until submit_unlock().
    layout = MemoryLayoutDesc(shapes=[torch.Size([n // 2])], dtypes=[torch.float16])
    tid = ad.submit_lookup_and_lock_task([key(1), legacy_pct_key], layout)
    bm = wait_result(ad.query_lookup_and_lock_result, tid, ad.get_lookup_and_lock_event_fd())
    assert bm.test(0) and bm.test(1)

    folded_k1 = [k for k, _ in lis.stored if _key_to_name(k) == _key_to_name(key(1))]
    assert len(folded_k1) == 1 and folded_k1[0].model_name == "Qwen_Qwen3-14B"
    ad.delete(folded_k1)
    assert f"/mp/{_key_to_name(key(1))}" in dfs.files
    assert ad.get_usage().total_bytes_used == 5 * n

    ad.submit_unlock([key(1), legacy_pct_key])
    ad.delete([k for k, _ in lis.stored])
    assert ad.get_usage().total_bytes_used == 0
    assert f"/mp/{legacy_pct_name}" not in dfs.files
    assert set(dfs.files) == {"/mp/not-a-key"}
    ad.close()


def test_scan_alias_replacement_drops_folded_key_and_records_new_size():
    n = 4096
    ad, dfs = make()
    _store_keys(ad, [key(1)], n)
    ad.close()

    ad, _ = make(dfs=dfs)
    assert ad.wait_scan(5)
    lis = _ScanListener()
    ad.register_listener(lis)
    assert len(lis.stored) == 1
    folded_key, old_sz = lis.stored[0]
    assert folded_key.model_name == "Qwen_Qwen3-14B" and old_sz == n

    # Replacing with the original model name and a different size must drop
    # the previously announced folded alias key and announce the new key/size.
    lis.stored.clear()
    lis.deleted.clear()
    _store_keys(ad, [key(1)], 2 * n)
    assert lis.deleted == [folded_key], lis.deleted
    assert lis.stored == [(key(1), 2 * n)], lis.stored
    assert ad.get_usage().total_bytes_used == 2 * n
    ad.close()


def test_failed_replacement_after_scan_drops_removed_object_usage():
    n = 4096
    ad, dfs = make()
    _store_keys(ad, [key(1)], n)
    ad.close()

    ad, _ = make(dfs=dfs)
    assert ad.wait_scan(5)
    lis = _ScanListener()
    ad.register_listener(lis)
    assert ad.get_usage().total_bytes_used == n
    folded_key = lis.stored[0][0]
    lis.deleted.clear()

    target_path = f"/mp/{_key_to_name(key(1))}"
    orig_write = dfs.write_obj_from

    def fail_replace(h, offset, length, src):
        if h == target_path:
            raise OSError("ENOSPC during replacement")
        return orig_write(h, offset, length, src)

    dfs.write_obj_from = fail_replace
    tid = ad.submit_store_task([key(1)], [FakeObj(2 * n, b"z" * (2 * n))])
    wait_fd(ad.get_store_event_fd())
    res = ad.pop_completed_store_tasks()[tid]
    assert not res.is_successful()
    assert target_path not in dfs.files
    assert lis.deleted == [folded_key], lis.deleted
    assert ad.get_usage().total_bytes_used == 0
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
        self.events = []
        self.closed = threading.Event()

    def iterdir(self, path):
        try:
            if self.list_after_gate:
                self.listed.set()
                assert self.gate.wait(5)
            names = list(super().iterdir(path))
            if not self.list_after_gate:
                self.listed.set()
                assert self.gate.wait(5)
            yield from names
        finally:
            self.events.append("iterdir_closed")

    def close(self):
        self.events.append("dfs_closed")
        self.closed.set()
        super().close()


def test_listener_registered_during_scan_hears_keys_once():
    n = 1024
    ad, dfs = make()
    _store_keys(ad, [key(1), key(2)], n)
    ad.close()
    gated = GatedDfs(dfs.files)
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    lis = _ScanListener()
    ad.register_listener(lis)        # scan still running
    assert lis.stored == []
    gated.gate.set()
    assert ad.wait_scan(5)
    assert len(lis.stored) == 2
    ad.close()


def test_store_during_scan_is_not_double_counted():
    n = 1024
    ad, dfs = make()
    _store_keys(ad, [key(1)], n)
    ad.close()
    gated = GatedDfs(dfs.files, list_after_gate=True)
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    # key(1) re-store: same size, skipped. key(2): new, written before the scan
    # lists the directory -- the scan sees it too, and must leave it to the
    # store's own notification.
    _store_keys(ad, [key(1), key(2)], n)
    assert ad.get_usage().total_bytes_used == n
    gated.gate.set()
    assert ad.wait_scan(5)
    assert ad.get_usage().total_bytes_used == 2 * n
    ad.close()


def test_delete_failure_during_scan_keeps_existing_object_counted():
    n = 1024
    ad, dfs = make()
    _store_keys(ad, [key(1), key(2)], n)
    ad.close()

    gated = GatedDfs(dfs.files)
    fail_path = f"/mp/{_key_to_name(key(1))}"
    orig_remove = gated.remove

    def flaky_remove(path):
        if path == fail_path:
            raise OSError("transient daos remove failure")
        return orig_remove(path)

    gated.remove = flaky_remove
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    lis = _ScanListener()
    ad.register_listener(lis)

    # key(1) remove fails -> must remain counted by scan; key(2) remove
    # succeeds -> must be excluded from scan and net usage stays balanced.
    ad.delete([key(1), key(2)])
    gated.gate.set()
    assert ad.wait_scan(5)

    assert fail_path in dfs.files
    assert f"/mp/{_key_to_name(key(2))}" not in dfs.files
    assert ad.get_usage().total_bytes_used == n
    assert len(lis.stored) == 1
    assert _key_to_name(lis.stored[0][0]) == _key_to_name(key(1))
    assert lis.stored[0][1] == n
    assert lis.deleted == []
    ad.close()


def test_close_defers_dfs_close_until_slow_iterdir_finishes():
    n = 512
    ad, dfs = make()
    _store_keys(ad, [key(1)], n)
    ad.close()

    gated = GatedDfs(dfs.files)
    ad, _ = make(dfs=gated)
    assert gated.listed.wait(5)
    ad._scan_close_timeout_s = 0.05

    # close() times out waiting for the blocked iterdir(): it must NOT close
    # DFS while iterdir() is still active.
    ad.close()
    assert not gated.closed.is_set()
    assert gated.events == []

    # Once iterdir() unblocks and finishes its finally cleanup, DFS closes.
    gated.gate.set()
    assert gated.closed.wait(5)
    assert gated.events == ["iterdir_closed", "dfs_closed"], gated.events


def test_scan_defaults_and_opt_out():
    ad, dfs = make()
    _store_keys(ad, [key(1)], 512)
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
