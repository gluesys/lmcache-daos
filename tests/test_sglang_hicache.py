# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Offline unit tests for lmcache_daos.sglang_hicache (no live DAOS required)."""

from __future__ import annotations

import concurrent.futures
import ctypes
import errno
import importlib.util
import os
import sys
import threading
import time
import unittest
from typing import Dict, List, Optional, Set, Tuple

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TESTS_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _load_sglang_stubs():
    # Load sibling _sglang_stubs.py by path so an unrelated site-packages
    # ``tests`` package cannot shadow our namespace ``tests/`` directory.
    stub_path = os.path.join(_TESTS_DIR, "_sglang_stubs.py")
    spec = importlib.util.spec_from_file_location("_sglang_hicache_stubs", stub_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


STUBBED_DEPS = _load_sglang_stubs().install_if_missing()

import torch  # noqa: E402
from sglang.srt.mem_cache.hicache_storage import (  # noqa: E402
    HiCacheStorageConfig,
    PoolHitPolicy,
    PoolName,
    PoolTransfer,
)
from sglang.srt.mem_cache.storage import StorageBackendFactory  # noqa: E402

from lmcache_daos.dfs_binding import DaosError  # noqa: E402
from lmcache_daos.mp.guarded_kv import GuardedKV  # noqa: E402
from lmcache_daos.rank_guard import (  # noqa: E402
    CLOSED,
    DEADLINE,
    DER_NOSPACE,
    DER_TIMEDOUT,
    NOT_READY,
    Breaker,
    BucketPlacement,
)
from lmcache_daos.sglang_hicache import DaosHiCacheStorage  # noqa: E402


class FakeGuardedStore:
    """In-memory S1BucketStore stub for offline GuardedKV / rank_guard tests."""

    def __init__(self, nbuckets: int = 64, *, punch_hold: bool = False) -> None:
        self._lock = threading.Lock()
        self._data: Dict[Tuple[int, bytes, bytes], bytes] = {}
        self.nbuckets = nbuckets
        self.placement = BucketPlacement(nbuckets, lambda b: b % 2)
        self.breaker = Breaker(max_open_secs=60.0)
        self.ready = threading.Event()
        self.ready.set()
        self.error: Optional[BaseException] = None
        self.punch_hold = punch_hold
        self.down = False
        self.down_data_fetch = False
        self.down_ranks: Set[int] = set()
        self.seen: List[int] = []
        self.parked: List[object] = []
        self.held: Set[bytes] = set()
        self.punch_calls: int = 0
        self.closed = False

    def holding(self) -> bool:
        return bool(
            self.punch_hold
            and any(self.breaker.state(r) != CLOSED for r in (0, 1))
        )

    def _is_bucket_down(self, b: int) -> bool:
        rank = self.placement.rank(b)
        return (
            self.down
            or rank in self.down_ranks
            or self.breaker.state(rank) != CLOSED
        )

    def fetch_bucket(self, b: int, dkey: bytes, items, single=False, on_reap=None):
        if not self.ready.is_set():
            return NOT_READY, None
        with self._lock:
            for _, buf, _ in items:
                self.seen.append(ctypes.addressof(buf))
            if self._is_bucket_down(b) or (
                self.down_data_fetch and any(ak == b"d" for ak, _, _ in items)
            ):
                self.parked.extend(buf for _, buf, _ in items)
                return DEADLINE, None
            got: List[int] = []
            for akey, buf, n in items:
                val = self._data.get((b, dkey, akey))
                if val is None or len(val) > n:
                    got.append(0)
                else:
                    ctypes.memmove(buf, val, len(val))
                    got.append(len(val))
            return 0, got

    def fetch_home(self, dkey: bytes, items, single=False, on_reap=None):
        return self.fetch_bucket(
            self.placement.bucket(dkey), dkey, items, single=single, on_reap=on_reap
        )

    def fetch(self, dkey: bytes, items, single=False, on_reap=None):
        return self.fetch_home(dkey, items, single=single, on_reap=on_reap)

    def update_bucket(
        self, b: int, dkey: bytes, items, single=False, on_reap=None
    ) -> int:
        del on_reap
        if not self.ready.is_set():
            return NOT_READY
        with self._lock:
            for _, buf, _ in items:
                self.seen.append(ctypes.addressof(buf))
            if self._is_bucket_down(b):
                self.parked.extend(buf for _, buf, _ in items)
                return DEADLINE
            for akey, buf, n in items:
                self._data[(b, dkey, akey)] = ctypes.string_at(ctypes.addressof(buf), n)
            return 0

    def update_home(self, dkey: bytes, items, single=False, on_reap=None) -> int:
        if on_reap is None:
            return self.update_bucket(
                self.placement.bucket(dkey), dkey, items, single=single
            )
        return self.update_bucket(
            self.placement.bucket(dkey), dkey, items, single=single, on_reap=on_reap
        )

    def update(self, dkey: bytes, items, single=False) -> int:
        return self.update_home(dkey, items, single=single)

    def punch(self, dkey: bytes, akeys=None) -> int:
        if not self.ready.is_set():
            return NOT_READY
        b = self.placement.bucket(dkey)
        with self._lock:
            self.punch_calls += 1
            if self.holding():
                # Mirror S1BucketStore.punch(): queues into _held and returns 0
                # without deleting from live ranks while a rank is down.
                self.held.add(dkey)
                return 0
            if self._is_bucket_down(b):
                return DEADLINE
            for k in [k for k in self._data if k[0] == b and k[1] == dkey]:
                if akeys is None or k[2] in akeys:
                    del self._data[k]
            return 0

    def list_dkeys(self, bucket: int) -> Optional[List[bytes]]:
        if not self.ready.is_set():
            return None
        with self._lock:
            if self._is_bucket_down(bucket):
                return None
            return sorted({dk for bk, dk, _ in self._data if bk == bucket})

    def has_dkey(self, dkey: bytes) -> bool:
        with self._lock:
            return any(dk == dkey for _, dk, _ in self._data)

    def close(self) -> None:
        self.closed = True


class FakeDfs:
    """In-memory POSIX-like stub implementing the DfsSys methods used by DaosHiCacheStorage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dirs: set[str] = {"/"}
        self._files: Dict[str, bytearray] = {}
        self._handles: Dict[int, Tuple[str, str]] = {}
        self._next_h = 1
        self._dir_objs: Dict[int, str] = {}
        self._next_d = 1000
        self.closed = False

    def mkdir_p(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        cur = ""
        with self._lock:
            for p in parts:
                cur += "/" + p
                self._dirs.add(cur)

    def lookup(self, path: str) -> int:
        with self._lock:
            if path not in self._dirs:
                raise DaosError(f"dfs_lookup({path})", errno.ENOENT)
            d = self._next_d
            self._next_d += 1
            self._dir_objs[d] = path
            return d

    def release(self, obj: int) -> None:
        with self._lock:
            self._dir_objs.pop(obj, None)

    def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
        with self._lock:
            src = f"{self._dir_objs[parent]}/{name}"
            dst = f"{self._dir_objs[new_parent]}/{new_name}"
            if src not in self._files:
                raise DaosError(f"dfs_move({name}->{new_name})", errno.ENOENT)
            self._files[dst] = self._files.pop(src)

    def stat_size(self, path: str) -> Optional[int]:
        with self._lock:
            buf = self._files.get(path)
            return None if buf is None else len(buf)

    def open_rdwr_create(self, path: str) -> int:
        with self._lock:
            # Mirror DfsSys.open_rdwr_create (DFS_RDWR | O_CREAT without O_TRUNC):
            # preserve existing bytes when opening an already-present object.
            self._files.setdefault(path, bytearray())
            h = self._next_h
            self._next_h += 1
            self._handles[h] = (path, "rw")
            return h

    def open_rdonly(self, path: str) -> int:
        with self._lock:
            if path not in self._files:
                raise DaosError(f"dfs_sys_open({path})", errno.ENOENT)
            h = self._next_h
            self._next_h += 1
            self._handles[h] = (path, "r")
            return h

    def write_obj_from(self, h: int, offset: int, length: int, cbuf) -> int:
        raw = ctypes.string_at(ctypes.addressof(cbuf), length)
        with self._lock:
            path, _ = self._handles[h]
            buf = self._files[path]
            end = offset + length
            if len(buf) < end:
                buf.extend(b"\x00" * (end - len(buf)))
            buf[offset:end] = raw
            return length

    def read_obj_into(self, h: int, offset: int, length: int, cbuf) -> int:
        with self._lock:
            path, _ = self._handles[h]
            data = bytes(self._files[path][offset : offset + length])
        ctypes.memmove(ctypes.addressof(cbuf), data, len(data))
        return len(data)

    def close_obj(self, h: int) -> None:
        with self._lock:
            self._handles.pop(h, None)

    def remove(self, path: str) -> bool:
        with self._lock:
            if path in self._dirs:
                raise DaosError(f"dfs_sys_remove_type({path})", errno.EISDIR)
            return self._files.pop(path, None) is not None

    def iterdir(self, path: str = "/"):
        prefix = path.rstrip("/") + "/"
        with self._lock:
            names = [
                k[len(prefix) :]
                for k in self._files
                if k.startswith(prefix) and "/" not in k[len(prefix) :]
            ]
            dirs = [
                d[len(prefix) :]
                for d in self._dirs
                if d.startswith(prefix) and "/" not in d[len(prefix) :]
            ]
        yield from sorted(set(names) | set(dirs))

    def close(self) -> None:
        self.closed = True


class FakeHostPool:
    """Minimal HostKVCache stand-in supporting page_first_direct, page_first (2 segs), and layer_first."""

    def __init__(
        self,
        num_pages: int = 8,
        page_size: int = 4,
        elems_per_token: int = 16,
        layout: str = "page_first_direct",
        segs_per_page: int = 1,
    ) -> None:
        self.layout = layout
        self.page_size = page_size
        self.dtype = torch.float16
        self.size_per_token = elems_per_token * 2
        self.segs_per_page = segs_per_page
        # Backing contiguous tensors: [num_pages, segs_per_page, page_size, elems_per_token // segs_per_page]
        assert elems_per_token % segs_per_page == 0
        self.data = torch.zeros(
            (num_pages, segs_per_page, page_size, elems_per_token // segs_per_page),
            dtype=torch.float16,
        )

    def get_page_buffer_meta(self, host_indices: torch.Tensor):
        if self.layout == "layer_first":
            return None
        ptrs: List[int] = []
        sizes: List[int] = []
        n_pages = host_indices.numel() // self.page_size
        for i in range(n_pages):
            tok_off = int(host_indices[i * self.page_size].item())
            page_id = tok_off // self.page_size
            for s in range(self.segs_per_page):
                seg = self.data[page_id, s]
                ptrs.append(seg.data_ptr())
                sizes.append(seg.numel() * seg.element_size())
        return ptrs, sizes

    def get_dummy_flat_data_page(self) -> torch.Tensor:
        return torch.empty(
            self.data[0].numel(), dtype=self.dtype
        )

    def get_data_page(self, page_offset: int, flat: bool = True) -> torch.Tensor:
        page_id = page_offset // self.page_size
        return self.data[page_id].reshape(-1).clone()

    def set_from_flat_data_page(self, page_offset: int, flat_tensor: torch.Tensor) -> None:
        page_id = page_offset // self.page_size
        self.data[page_id].copy_(flat_tensor.view_as(self.data[page_id]))


def _make_cfg(**overrides) -> HiCacheStorageConfig:
    base = dict(
        tp_rank=0,
        tp_size=1,
        pp_rank=0,
        pp_size=1,
        attn_cp_rank=0,
        attn_cp_size=1,
        is_mla_model=False,
        enable_storage_metrics=True,
        is_page_first_layout=True,
        model_name="test-model",
        extra_config={"pool": "p", "container": "c", "root": "/hc", "workers": 4},
    )
    base.update(overrides)
    return HiCacheStorageConfig(**base)


class TestDaosHiCacheStorage(unittest.TestCase):
    def test_zero_copy_direct_roundtrip_and_idempotency(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct", segs_per_page=1)
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(pool)
        st.on_host_pools_registered()
        self.assertTrue(st._pool_direct_io["kv"])

        # Populate pages 0, 1, 2
        torch.manual_seed(42)
        pool.data[0:3].copy_(torch.randn_like(pool.data[0:3]))
        orig = pool.data[0:3].clone()

        keys = ["k0", "k1", "k2"]
        idx_write = torch.arange(0, 12, dtype=torch.int64)
        self.assertEqual(st.batch_set_v1(keys, idx_write), [True, True, True])
        # Second identical write is idempotently skipped
        self.assertEqual(st.batch_set_v1(keys, idx_write), [True, True, True])
        self.assertEqual(st.report_stats()["set_skipped"], 3)
        self.assertEqual(st.report_stats()["by_pool"]["kv"]["set_pages"], 3)
        metrics = st.get_stats()
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics.backup_pgs, [3])

        # Exists checks contiguous prefix
        self.assertEqual(st.batch_exists(["k0", "k1", "k2", "k_missing"]), 3)
        self.assertEqual(st.batch_exists(["k0", "k_missing", "k2"]), 1)
        self.assertEqual(st.batch_exists(["k_missing", "k0"]), 0)

        # Read back into pages 3, 4, 5
        idx_read = torch.arange(12, 24, dtype=torch.int64)
        self.assertEqual(st.batch_get_v1(keys, idx_read), [True, True, True])
        self.assertTrue(torch.equal(pool.data[3:6], orig))
        st.close()

    def test_multi_segment_page_first_and_truncation_rejected(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(pool)

        torch.manual_seed(7)
        pool.data[0:2].copy_(torch.randn_like(pool.data[0:2]))
        orig = pool.data[0:2].clone()

        self.assertEqual(st.batch_set_v1(["a", "b"], torch.arange(0, 8, dtype=torch.int64)), [True, True])
        self.assertEqual(st.batch_get_v1(["a", "b"], torch.arange(8, 16, dtype=torch.int64)), [True, True])
        self.assertTrue(torch.equal(pool.data[2:4], orig))

        # Corrupt (truncate) page "b" in DAOS -> must NOT report as hit
        path_b = st._entry_path("b", "kv")
        dfs._files[path_b] = dfs._files[path_b][:-5]
        self.assertEqual(st.batch_exists(["a", "b"]), 1)
        self.assertEqual(st.batch_get_v1(["a", "b"], torch.arange(8, 16, dtype=torch.int64)), [True, False])
        st.close()

    def test_staged_layer_first_fallback(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="layer_first", segs_per_page=1)
        st = DaosHiCacheStorage(_make_cfg(is_page_first_layout=False), dfs=dfs)
        st.register_mem_pool_host(pool)
        self.assertFalse(st._pool_direct_io["kv"])

        torch.manual_seed(99)
        pool.data[0:2].copy_(torch.randn_like(pool.data[0:2]))
        orig = pool.data[0:2].clone()

        self.assertEqual(st.batch_set_v1(["l0", "l1"], torch.arange(0, 8, dtype=torch.int64)), [True, True])
        self.assertEqual(st.batch_get_v1(["l0", "l1"], torch.arange(8, 16, dtype=torch.int64)), [True, True])
        self.assertTrue(torch.equal(pool.data[2:4], orig))
        st.close()

    def test_mla_non_writer_rank_skips_writes_and_reads_rank0_namespace(self):
        dfs = FakeDfs()
        pool0 = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        pool1 = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        st0 = DaosHiCacheStorage(_make_cfg(is_mla_model=True, tp_rank=0, tp_size=2), dfs=dfs)
        st1 = DaosHiCacheStorage(_make_cfg(is_mla_model=True, tp_rank=1, tp_size=2), dfs=dfs)
        st0.register_mem_pool_host(pool0)
        st1.register_mem_pool_host(pool1)
        self.assertEqual(st0._ns_dir, st1._ns_dir)

        pool0.data[0].fill_(3.25)
        # Rank 1 write is a no-op
        self.assertEqual(st1.batch_set_v1(["m0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st0.batch_exists(["m0"]), 0)
        # Rank 0 writes; Rank 1 reads
        self.assertEqual(st0.batch_set_v1(["m0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st1.batch_exists(["m0"]), 1)
        self.assertEqual(st1.batch_get_v1(["m0"], torch.arange(4, 8, dtype=torch.int64)), [True])
        self.assertTrue(torch.equal(pool1.data[1], pool0.data[0]))
        st0.close()
        st1.close()

    def test_v2_hybrid_trailing_pages_and_namespace_clear(self):
        dfs = FakeDfs()
        kv_pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        mamba_pool = FakeHostPool(num_pages=6, page_size=1, elems_per_token=8, layout="page_first_direct")
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(kv_pool)
        st.register_mem_host_pool_v2(mamba_pool, PoolName.MAMBA)
        st.on_host_pools_registered()

        kv_pool.data[0:3].fill_(1.5)
        mamba_pool.data[0].fill_(7.0)
        # Store 3 KV pages, but only trailing mamba state at page index 2 ("p2")
        res = st.batch_set_v2([
            PoolTransfer(name=PoolName.KV, keys=["p0", "p1", "p2"], host_indices=torch.arange(0, 12, dtype=torch.int64)),
            PoolTransfer(name=PoolName.MAMBA, keys=["p2"], host_indices=torch.arange(0, 1, dtype=torch.int64)),
        ])
        self.assertEqual(res["kv"], [True, True, True])
        self.assertEqual(res["mamba"], [True])

        ex = st.batch_exists_v2(
            ["p0", "p1", "p2"],
            [PoolTransfer(name=PoolName.MAMBA, keys=["p2"], hit_policy=PoolHitPolicy.TRAILING_PAGES)],
        )
        self.assertEqual(ex.kv_hit_pages, 3)
        self.assertEqual(ex.restorable_prefix_pages, [3])

        # Load back via v2
        got = st.batch_get_v2([
            PoolTransfer(name=PoolName.KV, keys=["p0", "p1", "p2"], host_indices=torch.arange(12, 24, dtype=torch.int64)),
            PoolTransfer(name=PoolName.MAMBA, keys=["p2"], host_indices=torch.arange(2, 3, dtype=torch.int64)),
        ])
        self.assertEqual(got["kv"], [True, True, True])
        self.assertEqual(got["mamba"], [True])
        self.assertTrue(torch.equal(mamba_pool.data[2], mamba_pool.data[0]))

        # Clear removes entries in this namespace only
        dfs._files["/hc/other-ns/keep"] = bytearray(b"hello")
        st.clear()
        self.assertEqual(st.batch_exists(["p0", "p1", "p2"]), 0)
        self.assertIn("/hc/other-ns/keep", dfs._files)
        st.close()

    def test_concurrent_same_pid_instances_use_distinct_temp_paths(self):
        open_barrier = threading.Barrier(2, timeout=5.0)
        move_barrier = threading.Barrier(2, timeout=5.0)
        opened_tmp_paths: List[str] = []
        rec_lock = threading.Lock()

        class InterleavingFakeDfs(FakeDfs):
            def open_rdwr_create(self, path: str) -> int:
                h = super().open_rdwr_create(path)
                if "/.tmp." in path:
                    with rec_lock:
                        opened_tmp_paths.append(path)
                    open_barrier.wait()
                return h

            def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
                if name.startswith(".tmp."):
                    move_barrier.wait()
                super().move(parent, name, new_parent, new_name)

        dfs = InterleavingFakeDfs()
        pool1 = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct", segs_per_page=1)
        pool2 = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct", segs_per_page=1)
        st1 = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st2 = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st1.register_mem_pool_host(pool1)
        st2.register_mem_pool_host(pool2)

        torch.manual_seed(123)
        orig = torch.randn_like(pool1.data[0])
        pool1.data[0].copy_(orig)
        pool2.data[0].copy_(orig)

        idx_write = torch.arange(0, 4, dtype=torch.int64)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(st1.batch_set_v1, ["same_k"], idx_write)
            f2 = ex.submit(st2.batch_set_v1, ["same_k"], idx_write)
            res1, res2 = f1.result(timeout=5.0), f2.result(timeout=5.0)

        self.assertEqual(res1, [True])
        self.assertEqual(res2, [True])
        self.assertEqual(len(opened_tmp_paths), 2)
        self.assertEqual(len(set(opened_tmp_paths)), 2)
        self.assertEqual([p for p in dfs._files if "/.tmp." in p], [])

        self.assertEqual(st1.batch_exists(["same_k"]), 1)
        self.assertEqual(
            st1.batch_get_v1(["same_k"], torch.arange(4, 8, dtype=torch.int64)), [True]
        )
        self.assertTrue(torch.equal(pool1.data[1], orig))
        st1.close()
        st2.close()

    def test_write_daos_error_cleans_up_temp_object(self):
        class FailSecondSegDfs(FakeDfs):
            def __init__(self) -> None:
                super().__init__()
                self.write_calls = 0
                self.fail_remove = False

            def write_obj_from(self, h: int, offset: int, length: int, cbuf) -> int:
                self.write_calls += 1
                if self.write_calls % 2 == 0:
                    raise DaosError("dfs_sys_write", errno.EIO)
                return super().write_obj_from(h, offset, length, cbuf)

            def remove(self, path: str) -> bool:
                if self.fail_remove:
                    raise DaosError(f"dfs_sys_remove_type({path})", errno.EACCES)
                return super().remove(path)

        dfs = FailSecondSegDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(pool)

        torch.manual_seed(11)
        pool.data[0].copy_(torch.randn_like(pool.data[0]))

        res = st.batch_set_v1(["err_k"], torch.arange(0, 4, dtype=torch.int64))
        self.assertEqual(res, [False])
        self.assertEqual(dfs.write_calls, 2)
        self.assertNotIn(st._entry_path("err_k", "kv"), dfs._files)
        self.assertEqual([p for p in dfs._files if "/.tmp." in p], [])
        self.assertEqual(dfs._handles, {})
        self.assertEqual(st.report_stats()["errors"], 1)

        # Cleanup failure must be logged separately without masking the write error.
        dfs.fail_remove = True
        with self.assertLogs("lmcache_daos.sglang_hicache", level="WARNING") as cm:
            res2 = st.batch_set_v1(["err_k2"], torch.arange(0, 4, dtype=torch.int64))
        self.assertEqual(res2, [False])
        self.assertTrue(any("daos write failed" in m for m in cm.output))
        self.assertTrue(any("daos cleanup remove failed" in m for m in cm.output))
        self.assertEqual(dfs._handles, {})
        st.close()

    def test_overwrite_oversized_object_atomically_replaces_and_restores(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(pool)

        expected_bytes = pool.data[0].numel() * pool.data[0].element_size()
        path_k = st._entry_path("oversized_k", "kv")
        dfs._files[path_k] = bytearray(b"\xab" * (expected_bytes + 37))
        self.assertEqual(st.batch_exists(["oversized_k"]), 0)

        torch.manual_seed(55)
        pool.data[0].copy_(torch.randn_like(pool.data[0]))
        orig = pool.data[0].clone()

        self.assertEqual(
            st.batch_set_v1(["oversized_k"], torch.arange(0, 4, dtype=torch.int64)),
            [True],
        )
        self.assertEqual(dfs.stat_size(path_k), expected_bytes)
        self.assertEqual(st.batch_exists(["oversized_k"]), 1)
        self.assertEqual(
            st.batch_get_v1(["oversized_k"], torch.arange(4, 8, dtype=torch.int64)),
            [True],
        )
        self.assertTrue(torch.equal(pool.data[1], orig))
        st.close()

    def test_concurrent_stale_stat_and_create_failure_preserves_published_page(self):
        b_saw_intermediate = threading.Event()
        a_finished = threading.Event()
        b_observed_sizes: List[Optional[int]] = []
        removed_paths: List[str] = []
        rec_lock = threading.Lock()
        target_path_holder: List[str] = []

        class InterleavingFakeDfs(FakeDfs):
            def stat_size(self, path: str) -> Optional[int]:
                sz = super().stat_size(path)
                if (
                    threading.current_thread().name == "writer-b"
                    and target_path_holder
                    and path == target_path_holder[0]
                ):
                    with rec_lock:
                        b_observed_sizes.append(sz)
                    b_saw_intermediate.set()
                    if not a_finished.wait(timeout=5.0):
                        raise TimeoutError("writer-a did not finish in time")
                return sz

            def open_rdwr_create(self, path: str) -> int:
                if threading.current_thread().name == "writer-b":
                    raise DaosError(f"dfs_sys_open({path})", errno.EIO)
                return super().open_rdwr_create(path)

            def remove(self, path: str) -> bool:
                with rec_lock:
                    removed_paths.append(path)
                return super().remove(path)

        dfs = InterleavingFakeDfs()
        pool_a = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        pool_b = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        st_a = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st_b = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st_a.register_mem_pool_host(pool_a)
        st_b.register_mem_pool_host(pool_b)

        expected_bytes = pool_a.data[0].numel() * pool_a.data[0].element_size()
        final_path = st_a._entry_path("race_k", "kv")
        target_path_holder.append(final_path)
        # Pre-populate intermediate (partial) size that writer B observes before A publishes.
        dfs._files[final_path] = bytearray(b"\x11" * (expected_bytes // 2))

        torch.manual_seed(77)
        orig_a = torch.randn_like(pool_a.data[0])
        pool_a.data[0].copy_(orig_a)
        pool_b.data[0].copy_(orig_a)

        idx_write = torch.arange(0, 4, dtype=torch.int64)
        res_b_holder: List[List[bool]] = []

        def _run_b() -> None:
            res_b_holder.append(st_b.batch_set_v1(["race_k"], idx_write))

        tb = threading.Thread(target=_run_b, name="writer-b")
        tb.start()
        self.assertTrue(b_saw_intermediate.wait(timeout=5.0))

        # Writer A publishes the full page and succeeds while writer B is paused.
        res_a = st_a.batch_set_v1(["race_k"], idx_write)
        self.assertEqual(res_a, [True])
        a_finished.set()
        tb.join(timeout=5.0)
        self.assertFalse(tb.is_alive())

        self.assertEqual(b_observed_sizes, [expected_bytes // 2])
        self.assertEqual(res_b_holder, [[False]])
        self.assertNotIn(final_path, removed_paths)
        self.assertEqual(dfs.stat_size(final_path), expected_bytes)
        self.assertEqual(st_a.batch_exists(["race_k"]), 1)
        self.assertEqual(
            st_a.batch_get_v1(["race_k"], torch.arange(4, 8, dtype=torch.int64)),
            [True],
        )
        self.assertTrue(torch.equal(pool_a.data[1], orig_a))
        self.assertEqual([p for p in dfs._files if "/.tmp." in p], [])
        st_a.close()
        st_b.close()

    def test_atomic_publish_required_refuses_direct_overwrite(self):
        dfs = FakeDfs()
        bad_cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "atomic_write": False,
            }
        )
        with self.assertRaises(ValueError):
            DaosHiCacheStorage(bad_cfg, dfs=dfs)

        class LookupFailDfs(FakeDfs):
            def lookup(self, path: str) -> int:
                raise DaosError(f"dfs_lookup({path})", errno.EIO)

        dfs_no_atomic = LookupFailDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs_no_atomic)
        st.register_mem_pool_host(pool)

        final_path = st._entry_path("protected_k", "kv")
        sentinel = bytearray(b"existing-partial")
        dfs_no_atomic._files[final_path] = bytearray(sentinel)

        res = st.batch_set_v1(["protected_k"], torch.arange(0, 4, dtype=torch.int64))
        self.assertEqual(res, [False])
        # Direct overwrite/removal of shared final_path must never occur.
        self.assertEqual(dfs_no_atomic._files[final_path], sentinel)
        self.assertEqual(st.report_stats()["errors"], 1)
        st.close()

    def test_generic_single_and_batch_get_set_exists(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=2, page_size=4, layout="page_first_direct")
        st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        st.register_mem_pool_host(pool)

        torch.manual_seed(2026)
        v0 = torch.randn_like(pool.data[0].reshape(-1))
        v1 = torch.randn_like(pool.data[1].reshape(-1))
        self.assertFalse(st.exists("g0"))
        self.assertTrue(st.set("g0", v0))
        self.assertTrue(st.exists("g0"))

        dst0 = torch.zeros(v0.shape, dtype=torch.float16)
        got0 = st.get("g0", dst0)
        self.assertIs(got0, dst0)
        self.assertTrue(torch.equal(dst0, v0))
        self.assertIsNone(st.get("g_missing", torch.zeros(v0.shape, dtype=torch.float16)))

        self.assertTrue(st.batch_set(["g0", "g1"], [v0, v1]))
        dsts = [
            torch.zeros(v0.shape, dtype=torch.float16),
            torch.zeros(v1.shape, dtype=torch.float16),
        ]
        got_batch = st.batch_get(["g0", "g1"], dsts)
        self.assertEqual(len(got_batch), 2)
        self.assertIs(got_batch[0], dsts[0])
        self.assertIs(got_batch[1], dsts[1])
        self.assertTrue(torch.equal(dsts[0], v0))
        self.assertTrue(torch.equal(dsts[1], v1))
        st.close()

    def test_capacity_s3fifo_eviction_and_deferred_trash_reap(self):
        dfs = FakeDfs()
        now = [1000.0]
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 3,
                "eviction_policy": "s3fifo",
                "eviction_low_water": 0.6,
                "delete_grace_s": 10.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs, clock=lambda: now[0])
        # Drive eviction deterministically in this test so the 4 writes complete
        # before the first S3-FIFO eviction pass runs.
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool)

        torch.manual_seed(301)
        pool.data[0:4].copy_(torch.randn_like(pool.data[0:4]))

        # Write k0 and read it once so S3-FIFO protects it as warm.
        self.assertEqual(st.batch_set_v1(["k0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st.batch_get_v1(["k0"], torch.arange(16, 20, dtype=torch.int64)), [True])
        # Write 3 unread one-time pages sequentially so S-queue order is deterministic.
        for idx, k in enumerate(("k1", "k2", "k3"), start=1):
            self.assertEqual(
                st.batch_set_v1([k], torch.arange(idx * 4, (idx + 1) * 4, dtype=torch.int64)),
                [True],
            )
        evicted = st.evict_now()
        self.assertEqual(evicted, 3)

        stats = st.report_stats()
        self.assertEqual(stats["tracked_bytes"], page_bytes)
        self.assertEqual(stats["evicted_objects"], 3)
        self.assertEqual(stats["evict_trashed"], 3)
        # Warm page k0 survives; all 3 unread pages k1..k3 are evicted.
        self.assertEqual(st.batch_exists(["k0"]), 1)
        self.assertEqual(st.batch_exists(["k1"]), 0)
        self.assertEqual(st.batch_exists(["k2"]), 0)
        self.assertEqual(st.batch_exists(["k3"]), 0)

        # Evicted entries reside in .trash and are NOT reaped before grace expires.
        trash_prefix = f"{st._ns_dir}/.trash/"
        trashed_files = [p for p in dfs._files if p.startswith(trash_prefix)]
        self.assertEqual(len(trashed_files), 3)

        # Plant a foreign trash entry from another replica to check clock-skew grace.
        foreign_due_ms = int((1000.0 + 10.0) * 1000)
        foreign_path = f"{trash_prefix}{foreign_due_ms:x}.otherreplica0000.1"
        dfs._files[foreign_path] = bytearray(b"old-foreign")

        now[0] = 1009.5
        st.reap_trash_now()
        self.assertEqual(st.report_stats()["evict_reaped"], 0)
        self.assertIn(foreign_path, dfs._files)

        # At 1010.5: own 3 entries are due, foreign entry still within +2.0s clock skew.
        now[0] = 1010.5
        st.reap_trash_now()
        self.assertEqual(st.report_stats()["evict_reaped"], 3)
        self.assertIn(foreign_path, dfs._files)

        # At 1012.5: foreign entry is past due + clock skew and is reaped too.
        now[0] = 1012.5
        st.reap_trash_now()
        self.assertEqual(st.report_stats()["evict_reaped"], 4)
        self.assertEqual([p for p in dfs._files if p.startswith(trash_prefix)], [])
        st.close()

    def test_capacity_lru_policy_and_immediate_delete_grace_zero(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 3,
                "eviction_policy": "lru",
                "eviction_low_water": 0.75,
                "delete_grace_s": 0.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st.register_mem_pool_host(pool)

        pool.data[0:4].fill_(2.5)
        self.assertEqual(
            st.batch_set_v1(["a", "b", "c"], torch.arange(0, 12, dtype=torch.int64)),
            [True, True, True],
        )
        # Touch 'a' so LRU order becomes: b (oldest), c, a (MRU).
        self.assertEqual(st.batch_get_v1(["a"], torch.arange(16, 20, dtype=torch.int64)), [True])
        # Writing 'd' pushes total to 4*P > 3*P; low=2.25*P evicts b and c, keeping a and d.
        self.assertEqual(st.batch_set_v1(["d"], torch.arange(12, 16, dtype=torch.int64)), [True])
        st.evict_now()

        self.assertEqual(st.batch_exists(["b"]), 0)
        self.assertEqual(st.batch_exists(["c"]), 0)
        self.assertEqual(st.batch_exists(["a"]), 1)
        self.assertEqual(st.batch_exists(["d"]), 1)
        self.assertNotIn(f"{st._ns_dir}/.trash", dfs._dirs)
        self.assertEqual(st.report_stats()["evict_trashed"], 0)
        st.close()

    def test_startup_scan_accounts_preexisting_objects_and_evicts_old_first(self):
        dfs = FakeDfs()
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 3,
                "eviction_policy": "s3fifo",
                "eviction_low_water": 0.7,
                "delete_grace_s": 0.0,
                "scan_on_start": True,
            }
        )
        # Pre-populate the exact namespace dir before the backend starts.
        probe_st = DaosHiCacheStorage(_make_cfg(), dfs=dfs)
        ns_dir = f"/hc/{probe_st._compute_namespace(pool)}"
        probe_st.close()
        dfs.mkdir_p(f"{ns_dir}/.trash")
        for k in ("old0", "old1", "old2"):
            dfs._files[f"{ns_dir}/{k}"] = bytearray(b"\x22" * page_bytes)
        dfs._files[f"{ns_dir}/.tmp.999.stale"] = bytearray(b"\x99" * page_bytes)
        dfs._files[f"{ns_dir}/.trash/deadbeef.other00000000000.1"] = bytearray(b"trash")

        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st.register_mem_pool_host(pool)
        self.assertTrue(st.wait_for_scan(timeout=5.0))

        stats = st.report_stats()
        self.assertTrue(stats["scan_done"])
        self.assertEqual(stats["scan_objects"], 3)
        self.assertEqual(stats["scan_bytes"], page_bytes * 3)
        self.assertEqual(stats["tracked_bytes"], page_bytes * 3)

        # Reading old1 promotes it from startup queue O to main queue M.
        self.assertEqual(st.batch_get_v1(["old1"], torch.arange(0, 4, dtype=torch.int64)), [True])
        # Writing new0 pushes total over capacity; unread startup objects leave first.
        pool.data[1].fill_(4.0)
        self.assertEqual(st.batch_set_v1(["new0"], torch.arange(4, 8, dtype=torch.int64)), [True])
        st.evict_now()

        self.assertEqual(st.batch_exists(["old0"]), 0)
        self.assertEqual(st.batch_exists(["old1"]), 1)
        self.assertEqual(st.batch_exists(["new0"]), 1)
        st.close()

    def test_eviction_skips_inflight_read_and_preserves_accounting_on_error(self):
        read_started = threading.Event()
        release_read = threading.Event()

        class BlockingEvictDfs(FakeDfs):
            def __init__(self) -> None:
                super().__init__()
                self.block_key: Optional[str] = None
                self.fail_trash_move = False

            def read_obj_into(self, h: int, offset: int, length: int, cbuf) -> int:
                path, _ = self._handles[h]
                if self.block_key and path.endswith("/" + self.block_key):
                    read_started.set()
                    if not release_read.wait(timeout=5.0):
                        raise TimeoutError("release_read not set")
                return super().read_obj_into(h, offset, length, cbuf)

            def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
                if self.fail_trash_move and self._dir_objs[new_parent].endswith("/.trash"):
                    raise DaosError(f"dfs_move({name}->trash)", errno.EIO)
                super().move(parent, name, new_parent, new_name)

        dfs = BlockingEvictDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
                "delete_grace_s": 0.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st.register_mem_pool_host(pool)

        torch.manual_seed(404)
        orig = torch.randn_like(pool.data[0])
        pool.data[0].copy_(orig)
        self.assertEqual(st.batch_set_v1(["pin_k"], torch.arange(0, 4, dtype=torch.int64)), [True])

        # Hold a read in-flight on pin_k while writing a second key that forces eviction.
        dfs.block_key = "pin_k"
        read_res: List[List[bool]] = []

        def _reader() -> None:
            read_res.append(st.batch_get_v1(["pin_k"], torch.arange(8, 12, dtype=torch.int64)))

        t = threading.Thread(target=_reader)
        t.start()
        self.assertTrue(read_started.wait(timeout=5.0))

        pool.data[1].fill_(5.0)
        self.assertEqual(st.batch_set_v1(["other_k"], torch.arange(4, 8, dtype=torch.int64)), [True])
        st.evict_now()
        # pin_k must remain untouched while its read is active.
        self.assertIn(st._entry_path("pin_k", "kv"), dfs._files)

        release_read.set()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(read_res, [[True]])
        self.assertTrue(torch.equal(pool.data[2], orig))
        st.close()

        # Verify failed trash move keeps entry in capacity accounting.
        dfs2 = BlockingEvictDfs()
        dfs2.fail_trash_move = True
        cfg2 = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
                "delete_grace_s": 5.0,
                "scan_on_start": False,
            }
        )
        st2 = DaosHiCacheStorage(cfg2, dfs=dfs2)
        st2.register_mem_pool_host(pool)
        self.assertEqual(st2.batch_set_v1(["e0", "e1"], torch.arange(0, 8, dtype=torch.int64)), [True, True])
        self.assertEqual(st2.evict_now(), 0)
        self.assertEqual(st2.report_stats()["tracked_objects"], 2)
        self.assertGreaterEqual(st2.report_stats()["errors"], 1)
        st2.close()

    def test_clear_with_capacity_uses_trash_and_waits_for_inflight_read(self):
        read_started = threading.Event()
        release_read = threading.Event()

        class BlockingReadDfs(FakeDfs):
            def read_obj_into(self, h: int, offset: int, length: int, cbuf) -> int:
                path, _ = self._handles[h]
                if path.endswith("/c0"):
                    read_started.set()
                    if not release_read.wait(timeout=5.0):
                        raise TimeoutError("release_read not set")
                return super().read_obj_into(h, offset, length, cbuf)

        dfs = BlockingReadDfs()
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 2,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
                "delete_grace_s": 10.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool)
        torch.manual_seed(606)
        orig = torch.randn_like(pool.data[0])
        pool.data[0].copy_(orig)
        pool.data[1:4].fill_(2.0)
        self.assertEqual(st.batch_set_v1(["c0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st.batch_set_v1(["c_idle"], torch.arange(4, 8, dtype=torch.int64)), [True])

        read_res: List[List[bool]] = []

        def _reader() -> None:
            read_res.append(st.batch_get_v1(["c0"], torch.arange(16, 20, dtype=torch.int64)))

        t_read = threading.Thread(target=_reader)
        t_read.start()
        self.assertTrue(read_started.wait(timeout=5.0))

        t_clear = threading.Thread(target=st.clear)
        t_clear.start()
        # Wait until clear() has cleared idle c_idle and reserved c0 while waiting on its read.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with st._lock:
                c0_reserved = (st._ns_gen, "c0") in st._evicting
            if c0_reserved and st.batch_exists(["c_idle"]) == 0:
                break
            time.sleep(0.005)
        self.assertIn((st._ns_gen, "c0"), st._evicting)
        self.assertEqual(st.batch_exists(["c_idle"]), 0)
        self.assertTrue(t_clear.is_alive())

        # While clear() is blocked on c0's read, writing new keys past capacity
        # and invoking evict_now() must still evict unrelated keys without stalling
        # (capacity=2*P, low=1*P, total=3*P -> evicts c1 and c2 while skipping c0).
        self.assertEqual(st.batch_set_v1(["c1"], torch.arange(8, 12, dtype=torch.int64)), [True])
        self.assertEqual(st.batch_set_v1(["c2"], torch.arange(12, 16, dtype=torch.int64)), [True])
        evicted = st.evict_now()
        self.assertEqual(evicted, 2)
        self.assertEqual(st.batch_exists(["c1"]), 0)
        self.assertEqual(st.batch_exists(["c2"]), 0)
        self.assertEqual(st.batch_exists(["c0"]), 1)

        release_read.set()
        t_read.join(timeout=5.0)
        t_clear.join(timeout=5.0)
        self.assertFalse(t_read.is_alive())
        self.assertFalse(t_clear.is_alive())

        self.assertEqual(read_res, [[True]])
        self.assertTrue(torch.equal(pool.data[4], orig))
        self.assertEqual(st.batch_exists(["c0"]), 0)
        stats = st.report_stats()
        self.assertEqual(stats["tracked_objects"], 0)
        self.assertEqual(stats["tracked_bytes"], 0)
        trash_files = [p for p in dfs._files if p.startswith(f"{st._ns_dir}/.trash/")]
        self.assertEqual(len(trash_files), 4)
        st.close()

    def test_clear_does_not_delete_new_namespace_entry_after_switch(self):
        read_started = threading.Event()
        release_read = threading.Event()
        moved_ops: List[Tuple[str, str]] = []
        removed_paths: List[str] = []
        rec_lock = threading.Lock()
        block_path_holder: List[str] = []

        class SwitchGuardDfs(FakeDfs):
            def read_obj_into(self, h: int, offset: int, length: int, cbuf) -> int:
                path, _ = self._handles[h]
                if block_path_holder and path == block_path_holder[0]:
                    read_started.set()
                    if not release_read.wait(timeout=5.0):
                        raise TimeoutError("release_read not set")
                return super().read_obj_into(h, offset, length, cbuf)

            def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
                with rec_lock:
                    src = f"{self._dir_objs[parent]}/{name}"
                    dst = f"{self._dir_objs[new_parent]}/{new_name}"
                    moved_ops.append((src, dst))
                super().move(parent, name, new_parent, new_name)

            def remove(self, path: str) -> bool:
                with rec_lock:
                    removed_paths.append(path)
                return super().remove(path)

        dfs = SwitchGuardDfs()
        pool_a = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct", segs_per_page=1)
        pool_b = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        page_bytes = pool_a.data[0].numel() * pool_a.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 4,
                "delete_grace_s": 10.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool_a)
        old_ns_dir = st._ns_dir
        old_gen = st._ns_gen
        old_c0_path = f"{old_ns_dir}/c0"
        block_path_holder.append(old_c0_path)

        torch.manual_seed(707)
        orig_a = torch.randn_like(pool_a.data[0])
        pool_a.data[0].copy_(orig_a)
        self.assertEqual(st.batch_set_v1(["c0"], torch.arange(0, 4, dtype=torch.int64)), [True])

        read_res: List[List[bool]] = []

        def _reader() -> None:
            read_res.append(st.batch_get_v1(["c0"], torch.arange(4, 8, dtype=torch.int64)))

        t_read = threading.Thread(target=_reader)
        t_read.start()
        self.assertTrue(read_started.wait(timeout=5.0))

        t_clear = threading.Thread(target=st.clear)
        t_clear.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with st._lock:
                if (old_gen, "c0") in st._evicting:
                    break
            time.sleep(0.005)
        self.assertIn((old_gen, "c0"), st._evicting)

        # Register a different KV pool layout to switch namespace while clear() waits on old c0.
        st.register_mem_pool_host(pool_b)
        new_ns_dir = st._ns_dir
        self.assertNotEqual(new_ns_dir, old_ns_dir)
        new_c0_path = f"{new_ns_dir}/c0"

        torch.manual_seed(808)
        orig_b = torch.randn_like(pool_b.data[0])
        pool_b.data[0].copy_(orig_b)
        self.assertEqual(st.batch_set_v1(["c0"], torch.arange(0, 4, dtype=torch.int64)), [True])

        # Record counts right after publishing new c0, then resume old read and join clear().
        with rec_lock:
            move_mark = len(moved_ops)
            remove_mark = len(removed_paths)

        release_read.set()
        t_read.join(timeout=5.0)
        t_clear.join(timeout=5.0)
        self.assertFalse(t_read.is_alive())
        self.assertFalse(t_clear.is_alive())

        self.assertEqual(read_res, [[True]])
        self.assertTrue(torch.equal(pool_a.data[1], orig_a))

        # New namespace's c0 must remain intact and never be moved or removed by stale clear().
        self.assertEqual(st.batch_exists(["c0"]), 1)
        self.assertEqual(
            st.batch_get_v1(["c0"], torch.arange(4, 8, dtype=torch.int64)), [True]
        )
        self.assertTrue(torch.equal(pool_b.data[1], orig_b))
        self.assertEqual(st.report_stats()["tracked_objects"], 1)
        self.assertEqual(st._evicting, set())
        self.assertEqual(
            [op for op in moved_ops[move_mark:] if op[0] == new_c0_path or op[1] == new_c0_path],
            [],
        )
        self.assertEqual(
            [p for p in removed_paths[remove_mark:] if p == new_c0_path],
            [],
        )
        st.close()

    def test_waiting_write_aborts_instead_of_publishing_to_new_namespace(self):
        read_started = threading.Event()
        release_read = threading.Event()
        write_waiting = threading.Event()
        moved_ops: List[Tuple[str, str]] = []
        rec_lock = threading.Lock()
        block_path_holder: List[str] = []

        class SwitchGuardDfs(FakeDfs):
            def read_obj_into(self, h: int, offset: int, length: int, cbuf) -> int:
                path, _ = self._handles[h]
                if block_path_holder and path == block_path_holder[0]:
                    read_started.set()
                    if not release_read.wait(timeout=5.0):
                        raise TimeoutError("release_read not set")
                return super().read_obj_into(h, offset, length, cbuf)

            def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
                with rec_lock:
                    src = f"{self._dir_objs[parent]}/{name}"
                    dst = f"{self._dir_objs[new_parent]}/{new_name}"
                    moved_ops.append((src, dst))
                super().move(parent, name, new_parent, new_name)

        dfs = SwitchGuardDfs()
        pool_a = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct", segs_per_page=1)
        pool_b = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        page_bytes = pool_a.data[0].numel() * pool_a.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes * 4,
                "delete_grace_s": 10.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st._evict_loop = lambda: None

        orig_cond_wait = st._key_cond.wait

        def _observed_wait(*args, **kwargs):
            if threading.current_thread().name == "waiting-writer":
                write_waiting.set()
            return orig_cond_wait(*args, **kwargs)

        st._key_cond.wait = _observed_wait  # type: ignore[assignment]
        st.register_mem_pool_host(pool_a)
        old_ns_dir = st._ns_dir
        old_gen = st._ns_gen
        block_path_holder.append(f"{old_ns_dir}/c0")

        torch.manual_seed(909)
        pool_a.data[0].copy_(torch.randn_like(pool_a.data[0]))
        self.assertEqual(st.batch_set_v1(["c0"], torch.arange(0, 4, dtype=torch.int64)), [True])

        # Hold read + clear() reservation on old namespace's c0.
        t_read = threading.Thread(
            target=lambda: st.batch_get_v1(["c0"], torch.arange(4, 8, dtype=torch.int64))
        )
        t_read.start()
        self.assertTrue(read_started.wait(timeout=5.0))

        t_clear = threading.Thread(target=st.clear)
        t_clear.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with st._lock:
                if (old_gen, "c0") in st._evicting:
                    break
            time.sleep(0.005)
        self.assertIn((old_gen, "c0"), st._evicting)

        # Start a write for c0 from pool_a; it must wait on old_gen's clear reservation.
        write_res: List[List[bool]] = []
        t_write = threading.Thread(
            target=lambda: write_res.append(
                st.batch_set_v1(["c0"], torch.arange(0, 4, dtype=torch.int64))
            ),
            name="waiting-writer",
        )
        t_write.start()
        self.assertTrue(write_waiting.wait(timeout=5.0))

        # Switch to a new KV pool (new namespace) while the old write is waiting.
        st.register_mem_pool_host(pool_b)
        new_ns_dir = st._ns_dir
        self.assertNotEqual(new_ns_dir, old_ns_dir)
        new_c0_path = f"{new_ns_dir}/c0"

        release_read.set()
        t_write.join(timeout=5.0)
        t_read.join(timeout=5.0)
        t_clear.join(timeout=5.0)
        self.assertFalse(t_write.is_alive())
        self.assertFalse(t_read.is_alive())
        self.assertFalse(t_clear.is_alive())

        # The stale waiting write must abort with [False] and never publish into new_ns_dir.
        self.assertEqual(write_res, [[False]])
        self.assertEqual(
            [op for op in moved_ops if op[1] == new_c0_path],
            [],
        )
        self.assertEqual(st.batch_exists(["c0"]), 0)
        st.close()

    def test_immediate_delete_blocks_concurrent_read_open_and_returns_miss(self):
        remove_entered = threading.Event()
        release_remove = threading.Event()
        opened_rdonly: List[str] = []
        rec_lock = threading.Lock()

        class BlockingRemoveDfs(FakeDfs):
            def remove(self, path: str) -> bool:
                if path.endswith("/imm_k0"):
                    remove_entered.set()
                    if not release_remove.wait(timeout=5.0):
                        raise TimeoutError("release_remove not set")
                return super().remove(path)

            def open_rdonly(self, path: str) -> int:
                with rec_lock:
                    opened_rdonly.append(path)
                return super().open_rdonly(path)

        dfs = BlockingRemoveDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
                "delete_grace_s": 0.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool)

        pool.data[0].fill_(1.25)
        pool.data[1].fill_(2.25)
        self.assertEqual(st.batch_set_v1(["imm_k0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st.batch_set_v1(["imm_k1"], torch.arange(4, 8, dtype=torch.int64)), [True])

        t_evict = threading.Thread(target=st.evict_now)
        t_evict.start()
        self.assertTrue(remove_entered.wait(timeout=5.0))

        # While immediate remove(imm_k0) is in progress, a read must NOT call open_rdonly
        # and must return a miss.
        read_res = st.batch_get_v1(["imm_k0"], torch.arange(8, 12, dtype=torch.int64))
        self.assertEqual(read_res, [False])
        self.assertEqual([p for p in opened_rdonly if p.endswith("/imm_k0")], [])

        release_remove.set()
        t_evict.join(timeout=5.0)
        self.assertFalse(t_evict.is_alive())
        self.assertEqual(st.batch_exists(["imm_k0"]), 0)
        st.close()

    def test_close_defers_handle_release_and_dfs_close_until_bg_move_returns(self):
        move_entered = threading.Event()
        release_move = threading.Event()

        class BlockingTrashMoveDfs(FakeDfs):
            def __init__(self) -> None:
                super().__init__()
                self.released_objs: List[int] = []

            def move(self, parent: int, name: str, new_parent: int, new_name: str) -> None:
                if self._dir_objs[new_parent].endswith("/.trash"):
                    move_entered.set()
                    if not release_move.wait(timeout=5.0):
                        raise TimeoutError("release_move not set")
                super().move(parent, name, new_parent, new_name)

            def release(self, obj: int) -> None:
                self.released_objs.append(obj)
                super().release(obj)

        dfs = BlockingTrashMoveDfs()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "max_capacity_bytes": page_bytes,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
                "delete_grace_s": 10.0,
                "scan_on_start": False,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=dfs)
        st._owns_dfs = True
        st._close_join_timeout_s = 0.05
        st.register_mem_pool_host(pool)

        pool.data[0].fill_(3.0)
        pool.data[1].fill_(4.0)
        self.assertEqual(st.batch_set_v1(["cl_k0"], torch.arange(0, 4, dtype=torch.int64)), [True])
        self.assertEqual(st.batch_set_v1(["cl_k1"], torch.arange(4, 8, dtype=torch.int64)), [True])
        self.assertTrue(move_entered.wait(timeout=5.0))

        # Calling close() while background .trash move is blocked must NOT release dir
        # handles or close DFS prematurely.
        st.close()
        self.assertEqual(dfs.released_objs, [])
        self.assertFalse(dfs.closed)

        # Once the blocked move returns, the exiting worker finalizes handles and DFS.
        release_move.set()
        assert st._evict_thread is not None
        st._evict_thread.join(timeout=5.0)
        self.assertFalse(st._evict_thread.is_alive())
        self.assertEqual(len(dfs.released_objs), 2)
        self.assertTrue(dfs.closed)

    def test_capacity_config_validation_and_non_writer_disables_eviction(self):
        dfs = FakeDfs()
        for bad_extra in (
            {"max_capacity_gb": -1},
            {"max_capacity_bytes": True},
            {"eviction_policy": "random"},
            {"eviction_low_water": 1.0},
            {"eviction_low_water": 0.0},
            {"delete_grace_s": -0.5},
        ):
            extra = {"pool": "p", "container": "c", "root": "/hc"}
            extra.update(bad_extra)
            with self.assertRaises(ValueError):
                DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=dfs)

        st_ro = DaosHiCacheStorage(
            _make_cfg(
                is_mla_model=True,
                tp_rank=1,
                tp_size=2,
                extra_config={
                    "pool": "p",
                    "container": "c",
                    "root": "/hc",
                    "max_capacity_bytes": 256,
                },
            ),
            dfs=dfs,
        )
        self.assertIsNone(st_ro._cap_index)
        st_ro.close()

    def test_rank_guard_multi_segment_and_v2_roundtrip_isolates_host_buffers(self):
        store = FakeGuardedStore()
        gkv = GuardedKV(store)
        kv_pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first", segs_per_page=2)
        mamba_pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first", segs_per_page=2)
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 4,
                "rank_guard": True,
                "max_capacity_bytes": 1 << 20,
                "delete_grace_s": 10.0,
                "scan_on_start": True,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=gkv)
        st._evict_loop = lambda: None
        self.assertEqual(st._delete_grace_s, 0.0)
        self.assertFalse(st._scan_on_start)
        self.assertTrue(st.wait_for_scan(timeout=0.0))

        st.register_mem_host_pool_v2(kv_pool, PoolName.KV)
        st.register_mem_host_pool_v2(mamba_pool, PoolName.MAMBA)
        st.on_host_pools_registered()

        torch.manual_seed(111)
        kv_orig = [torch.randn_like(kv_pool.data[i]) for i in range(2)]
        mb_orig = [torch.randn_like(mamba_pool.data[i]) for i in range(2)]
        for i in range(2):
            kv_pool.data[i].copy_(kv_orig[i])
            mamba_pool.data[i].copy_(mb_orig[i])

        keys = ["rg_p0", "rg_p1"]
        src_idx = torch.arange(0, 8, dtype=torch.int64)
        dst_idx = torch.arange(8, 16, dtype=torch.int64)
        transfers_set = [
            PoolTransfer(name=PoolName.KV, keys=keys, host_indices=src_idx),
            PoolTransfer(name=PoolName.MAMBA, keys=keys, host_indices=src_idx),
        ]
        res_set = st.batch_set_v2(transfers_set)
        self.assertEqual(res_set, {"kv": [True, True], "mamba": [True, True]})

        # Idempotent re-write hits stat_size skip path.
        res_set2 = st.batch_set_v2(transfers_set)
        self.assertEqual(res_set2, {"kv": [True, True], "mamba": [True, True]})
        self.assertEqual(st.report_stats()["set_skipped"], 4)

        ex = st.batch_exists_v2(
            keys,
            [PoolTransfer(name=PoolName.MAMBA, keys=keys, hit_policy=PoolHitPolicy.ALL_PAGES)],
        )
        self.assertEqual(ex.kv_hit_pages, 2)
        self.assertEqual(ex.restorable_prefix_pages, [1, 2])

        transfers_get = [
            PoolTransfer(name=PoolName.KV, keys=keys, host_indices=dst_idx),
            PoolTransfer(name=PoolName.MAMBA, keys=keys, host_indices=dst_idx),
        ]
        res_get = st.batch_get_v2(transfers_get)
        self.assertEqual(res_get, {"kv": [True, True], "mamba": [True, True]})
        for i in range(2):
            self.assertTrue(torch.equal(kv_pool.data[2 + i], kv_orig[i]))
            self.assertTrue(torch.equal(mamba_pool.data[2 + i], mb_orig[i]))

        # Every buffer handed to FakeGuardedStore must be a private bounce buffer,
        # never inside any host pool tensor address range.
        pool_ranges = []
        for pool in (kv_pool, mamba_pool):
            for t in pool.data:
                base = t.data_ptr()
                pool_ranges.append((base, base + t.numel() * t.element_size()))
        self.assertGreater(len(store.seen), 0)
        for addr in store.seen:
            for lo, hi in pool_ranges:
                self.assertFalse(
                    lo <= addr < hi,
                    f"host pool buffer {hex(addr)} leaked directly to guarded store",
                )

        stats = st.report_stats()
        self.assertTrue(stats["rank_guard"])
        self.assertTrue(stats["guard_ready"])
        self.assertEqual(stats["guard_dropped"], 0)
        self.assertEqual(stats["errors"], 0)
        st.close()

    def test_rank_guard_dead_rank_misses_without_touching_host_and_recovers(self):
        store = FakeGuardedStore()
        gkv = GuardedKV(store)
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first", segs_per_page=2)
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 2,
                "rank_guard": True,
                "max_capacity_bytes": page_bytes * 4,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=gkv)
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool)

        torch.manual_seed(222)
        orig = torch.randn_like(pool.data[0])
        pool.data[0].copy_(orig)
        self.assertEqual(
            st.batch_set_v1(["k_ok"], torch.arange(0, 4, dtype=torch.int64)), [True]
        )

        # Outage: reads miss without overwriting destination sentinel bytes, and
        # writes drop cleanly without polluting capacity tracking.
        sentinel = torch.randn_like(pool.data[1])
        sentinel.fill_(9.5)
        pool.data[1].copy_(sentinel)
        pool.data[2].fill_(3.25)
        store.down = True
        self.assertEqual(st.batch_exists(["k_ok"]), 0)
        self.assertEqual(
            st.batch_get_v1(["k_ok"], torch.arange(4, 8, dtype=torch.int64)), [False]
        )
        self.assertTrue(torch.equal(pool.data[1], sentinel))
        self.assertEqual(
            st.batch_set_v1(["k_drop"], torch.arange(8, 12, dtype=torch.int64)), [False]
        )
        stats = st.report_stats()
        self.assertEqual(stats["guard_dropped"], 1)
        self.assertEqual(stats["tracked_objects"], 1)
        self.assertEqual(stats["errors"], 0)

        # Mid-read deadline (stat succeeds, payload fetch times out): destination
        # host page stays untouched and the zombie holds a private bounce buffer,
        # never a host pool address (and does not return it to _bounce).
        store.down = False
        store.down_data_fetch = True
        store.parked.clear()
        idle_before = gkv._bounce.idle_bytes()
        self.assertEqual(
            st.batch_get_v1(["k_ok"], torch.arange(4, 8, dtype=torch.int64)), [False]
        )
        self.assertTrue(torch.equal(pool.data[1], sentinel))
        self.assertEqual(len(store.parked), 1)
        parked_addr = ctypes.addressof(store.parked[0])
        for t in pool.data:
            lo = t.data_ptr()
            hi = lo + t.numel() * t.element_size()
            self.assertFalse(lo <= parked_addr < hi)
        self.assertLessEqual(gkv._bounce.idle_bytes(), idle_before)
        store.down_data_fetch = False

        # Store still connecting (not ready): clean miss & dropped write, no errors.
        store.down = False
        store.ready.clear()
        self.assertEqual(st.batch_exists(["k_ok"]), 0)
        self.assertEqual(
            st.batch_set_v1(["k_nr"], torch.arange(8, 12, dtype=torch.int64)), [False]
        )
        self.assertFalse(st.report_stats()["guard_ready"])
        self.assertEqual(st.report_stats()["guard_dropped"], 2)
        self.assertEqual(st.report_stats()["errors"], 0)

        # Recovery: previously committed k_ok hits with exact bytes; dropped keys stay absent.
        store.ready.set()
        self.assertEqual(st.batch_exists(["k_ok"]), 1)
        self.assertEqual(st.batch_exists(["k_drop"]), 0)
        self.assertEqual(
            st.batch_get_v1(["k_ok"], torch.arange(4, 8, dtype=torch.int64)), [True]
        )
        self.assertTrue(torch.equal(pool.data[1], orig))
        st.close()

    def test_rank_guard_permanent_store_error_degrades_to_miss_and_counts_errors(self):
        store = FakeGuardedStore()
        gkv = GuardedKV(store)
        pool = FakeHostPool(num_pages=2, page_size=4, layout="page_first_direct")
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 2,
                "rank_guard": True,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=gkv)
        st.register_mem_pool_host(pool)

        store.error = RuntimeError("oclass S1 unknown")
        self.assertEqual(st.batch_exists(["k_err"]), 0)
        self.assertEqual(
            st.batch_get_v1(["k_err"], torch.arange(0, 4, dtype=torch.int64)), [False]
        )
        self.assertEqual(
            st.batch_set_v1(["k_err"], torch.arange(0, 4, dtype=torch.int64)), [False]
        )
        stats = st.report_stats()
        self.assertGreaterEqual(stats["errors"], 3)
        self.assertEqual(stats["guard_error"], "oclass S1 unknown")
        st.close()

    def test_rank_guard_eviction_preserves_accounting_on_drop_and_respects_holding_and_breaker(
        self,
    ):
        store = FakeGuardedStore(punch_hold=False)
        gkv = GuardedKV(store)
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        page_bytes = pool.data[0].numel() * pool.data[0].element_size()
        cfg = _make_cfg(
            extra_config={
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 2,
                "rank_guard": True,
                "max_capacity_bytes": page_bytes * 2,
                "eviction_policy": "lru",
                "eviction_low_water": 0.5,
            }
        )
        st = DaosHiCacheStorage(cfg, dfs=gkv)
        st._evict_loop = lambda: None
        st.register_mem_pool_host(pool)

        # Find deterministic keys mapping to rank 1 (oldest) and rank 0 (newer).
        r1_keys: List[str] = []
        r0_keys: List[str] = []
        idx = 0
        while len(r1_keys) < 2 or len(r0_keys) < 2:
            cand = f"rk_{idx}"
            idx += 1
            dkey = st._guarded_entry_dkey(st._ns_tag, st._ns_epoch, cand)
            rank = store.placement.rank(store.placement.bucket(dkey))
            if rank == 1 and len(r1_keys) < 2:
                r1_keys.append(cand)
            elif rank == 0 and len(r0_keys) < 2:
                r0_keys.append(cand)

        # Insert oldest on rank 1, then two keys on rank 0 (total=3*P > capacity=2*P).
        for slot, k in enumerate((r1_keys[0], r0_keys[0], r0_keys[1])):
            pool.data[slot].fill_(float(slot + 1))
            self.assertEqual(
                st.batch_set_v1(
                    [k], torch.arange(slot * 4, (slot + 1) * 4, dtype=torch.int64)
                ),
                [True],
            )
        self.assertEqual(st.report_stats()["tracked_objects"], 3)

        # A) If punch is Dropped (store.down while breaker still closed), eviction must
        # NOT drop keys from accounting and must increment guard_dropped.
        store.down = True
        self.assertEqual(st.evict_now(), 0)
        self.assertEqual(st.report_stats()["tracked_objects"], 3)
        self.assertEqual(st.report_stats()["tracked_bytes"], page_bytes * 3)
        self.assertGreaterEqual(st.report_stats()["guard_dropped"], 1)
        store.down = False

        # B) With punch_hold=True and rank 1 breaker open (holding() == True),
        # evict_now() pauses immediately without punching anything.
        store.punch_hold = True
        for _ in range(store.breaker.threshold):
            store.breaker.miss(1)
        self.assertTrue(store.holding())
        punches_before = store.punch_calls
        dropped_before = st.report_stats()["guard_dropped"]
        self.assertEqual(st.evict_now(), 0)
        self.assertEqual(store.punch_calls, punches_before)
        self.assertEqual(st.report_stats()["guard_dropped"], dropped_before)
        self.assertEqual(st.report_stats()["tracked_objects"], 3)

        # C) With punch_hold=False and rank 1 breaker still open, evict_now() skips
        # rank-1's r1_keys[0] and evicts rank-0's r0_keys[0] + r0_keys[1] down to low=1*P.
        store.punch_hold = False
        evicted = st.evict_now()
        self.assertEqual(evicted, 2)
        self.assertEqual(st.report_stats()["tracked_objects"], 1)
        self.assertEqual(st.batch_exists([r0_keys[0]]), 0)
        self.assertEqual(st.batch_exists([r0_keys[1]]), 0)

        # Recover rank 1: r1_keys[0] is still alive, and adding two more keys then
        # evicts r1_keys[0] cleanly.
        store.breaker.success(1)
        self.assertEqual(st.batch_exists([r1_keys[0]]), 1)
        for slot, k in enumerate((r1_keys[1], r0_keys[0]), start=3):
            pool.data[slot].fill_(float(slot + 1))
            self.assertEqual(
                st.batch_set_v1(
                    [k], torch.arange(slot * 4, (slot + 1) * 4, dtype=torch.int64)
                ),
                [True],
            )
        self.assertEqual(st.evict_now(), 2)
        self.assertEqual(st.batch_exists([r1_keys[0]]), 0)
        self.assertEqual(st.batch_exists([r1_keys[1]]), 0)
        self.assertEqual(st.batch_exists([r0_keys[0]]), 1)
        st.close()

    def test_rank_guard_clear_bounded_and_unbounded_without_iterdir(self):
        for cap_bytes in (0, 1 << 20):
            store = FakeGuardedStore()
            gkv = GuardedKV(store)
            self.assertFalse(hasattr(gkv, "iterdir"))
            pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
            extra = {
                "pool": "p",
                "container": "c",
                "root": "/hc",
                "workers": 2,
                "rank_guard": True,
                "max_capacity_bytes": cap_bytes,
            }
            st = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=gkv)
            st._evict_loop = lambda: None
            st.register_mem_pool_host(pool)

            pool.data[0].fill_(1.0)
            pool.data[1].fill_(2.0)
            self.assertEqual(
                st.batch_set_v1(["cl0", "cl1"], torch.arange(0, 8, dtype=torch.int64)),
                [True, True],
            )
            self.assertEqual(st.report_stats()["tracked_objects"], 2)

            # 1) Dropped punches during outage must preserve tracking so a later clear retries.
            store.down = True
            st.clear()
            self.assertEqual(st.report_stats()["tracked_objects"], 2)
            self.assertEqual(st.report_stats()["guard_dropped"], 2)
            self.assertEqual(st.report_stats()["errors"], 0)
            store.down = False

            # 2) Held punches (punch_hold=True with a rank breaker open -> store.holding()
            # is True and punch() keeps live data while returning 0): clear() must NOT drop
            # tracking or advance epoch until recovery completes real deletes.
            store.punch_hold = True
            for _ in range(store.breaker.threshold):
                store.breaker.miss(1)
            self.assertTrue(store.holding())
            st.clear()
            self.assertEqual(st.report_stats()["tracked_objects"], 2)
            self.assertEqual(st.report_stats()["guard_epoch"], 0)
            self.assertEqual(st.report_stats()["errors"], 0)

            # Once healthy, clear() punches both keys cleanly without calling iterdir()
            # and advances the persisted namespace epoch.
            store.punch_hold = False
            store.breaker.success(1)
            self.assertFalse(store.holding())
            st.clear()
            self.assertEqual(st.report_stats()["tracked_objects"], 0)
            self.assertEqual(st.report_stats()["guard_epoch"], 1)
            self.assertEqual(st.batch_exists(["cl0", "cl1"]), 0)

            # 2b) Breaker opens right after epoch read succeeds and before epoch
            # write: failed clear() must NOT advance guard_epoch.
            epoch_rank = store.placement.rank(
                store.placement.bucket(GuardedKV._dkey(st._ns_epoch_path))
            )
            orig_read_epoch = st._read_guarded_epoch_state
            tripped = [False]

            def _read_then_trip(ep_path: str, *, require_all: bool = False):
                res = orig_read_epoch(ep_path, require_all=require_all)
                if res[0] and not tripped[0]:
                    tripped[0] = True
                    for _ in range(store.breaker.threshold):
                        store.breaker.miss(epoch_rank)
                return res

            st._read_guarded_epoch_state = _read_then_trip  # type: ignore[assignment]
            st.clear()
            st._read_guarded_epoch_state = orig_read_epoch  # type: ignore[assignment]
            self.assertTrue(tripped[0])
            self.assertEqual(st.report_stats()["guard_epoch"], 1)
            store.breaker.success(epoch_rank)

            # 3) Restart scenario: instance 1 writes new keys and closes; a fresh instance 2
            # sharing the same store calls clear() WITHOUT any prior batch_get/batch_set.
            # Previous-epoch dkeys must be both logically absent AND physically deleted,
            # while new-epoch dkeys and foreign-namespace dkeys are preserved.
            self.assertEqual(
                st.batch_set_v1(["rs0", "rs1"], torch.arange(0, 8, dtype=torch.int64)),
                [True, True],
            )
            old_dkeys = [
                st._guarded_entry_dkey(st._ns_tag, st._ns_epoch, k)
                for k in ("rs0", "rs1")
            ]
            for dk in old_dkeys:
                self.assertTrue(store.has_dkey(dk))
            foreign_tag = st._ns_tag_for("/hc/ns-foreign-other-model")
            foreign_dk = st._guarded_entry_dkey(foreign_tag, 0, "keep_me")
            self.assertTrue(GuardedKV(store).put_bytes(foreign_dk, b"foreign!"))
            st.close()

            st2 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
            st2._evict_loop = lambda: None
            st2.register_mem_pool_host(pool)
            self.assertEqual(st2.report_stats()["guard_epoch"], 1)
            self.assertEqual(st2.report_stats()["tracked_objects"], 0)
            self.assertEqual(st2.batch_exists(["rs0", "rs1"]), 2)
            st2.clear()
            self.assertEqual(st2.report_stats()["guard_epoch"], 2)
            self.assertEqual(st2.batch_exists(["rs0", "rs1"]), 0)
            self.assertFalse(st2.report_stats()["guard_reclaim_pending"])
            self.assertGreaterEqual(st2.report_stats()["guard_reclaimed_objects"], 2)
            for dk in old_dkeys:
                self.assertFalse(store.has_dkey(dk))
            self.assertTrue(store.has_dkey(foreign_dk))

            # Keys written after clear() remain visible across another restart, including
            # when the restarted instance starts while the store is not yet ready.
            pool.data[2].fill_(5.5)
            self.assertEqual(
                st2.batch_set_v1(["rs2"], torch.arange(8, 12, dtype=torch.int64)),
                [True],
            )
            new_dk = st2._guarded_entry_dkey(st2._ns_tag, st2._ns_epoch, "rs2")
            self.assertTrue(store.has_dkey(new_dk))
            st2.close()

            store.ready.clear()
            st3 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
            st3._evict_loop = lambda: None
            st3.register_mem_pool_host(pool)
            self.assertEqual(st3.batch_exists(["rs0", "rs1"]), 0)
            self.assertEqual(st3.batch_exists(["rs2"]), 0)
            store.ready.set()
            self.assertEqual(st3.batch_exists(["rs0", "rs1"]), 0)
            self.assertEqual(st3.batch_exists(["rs2"]), 1)
            self.assertEqual(st3.report_stats()["guard_epoch"], 2)
            self.assertTrue(store.has_dkey(new_dk))
            st3.close()

    def test_rank_guard_single_rank_epoch_outage_keeps_live_rank_serving(self):
        store = FakeGuardedStore()
        pool = FakeHostPool(num_pages=6, page_size=4, layout="page_first_direct")
        extra = {
            "pool": "p",
            "container": "c",
            "root": "/hc",
            "workers": 2,
            "rank_guard": True,
            "max_capacity_bytes": 1 << 20,
        }
        st1 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st1._evict_loop = lambda: None
        st1.register_mem_pool_host(pool)

        # Bump epoch once so epoch=1 is replicated across every rank.
        st1.clear()
        self.assertEqual(st1.report_stats()["guard_epoch"], 1)

        epoch_home_rank = store.placement.rank(
            store.placement.bucket(GuardedKV._dkey(st1._ns_epoch_path))
        )
        live_rank = 1 - epoch_home_rank

        # Pick deterministic keys on live_rank (2 keys) and epoch_home_rank (1 key).
        live_keys: List[str] = []
        down_keys: List[str] = []
        idx = 0
        while len(live_keys) < 2 or len(down_keys) < 1:
            cand = f"sr_{idx}"
            idx += 1
            dk = st1._guarded_entry_dkey(st1._ns_tag, st1._ns_epoch, cand)
            r = store.placement.rank(store.placement.bucket(dk))
            if r == live_rank and len(live_keys) < 2:
                live_keys.append(cand)
            elif r == epoch_home_rank and len(down_keys) < 1:
                down_keys.append(cand)

        torch.manual_seed(555)
        live_orig = torch.randn_like(pool.data[0])
        pool.data[0].copy_(live_orig)
        pool.data[1].fill_(3.25)
        self.assertEqual(
            st1.batch_set_v1(
                [live_keys[0], down_keys[0]], torch.arange(0, 8, dtype=torch.int64)
            ),
            [True, True],
        )
        st1.close()

        # Mark ONLY the epoch key's primary home rank as down while store.ready is set.
        store.down_ranks.add(epoch_home_rank)
        for _ in range(store.breaker.threshold):
            store.breaker.miss(epoch_home_rank)
        self.assertTrue(store.ready.is_set())

        # A fresh instance must still load epoch=1 from the surviving rank and serve
        # hits/reads/writes on the live rank without blocking.
        st2 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st2._evict_loop = lambda: None
        st2.register_mem_pool_host(pool)
        self.assertEqual(st2.report_stats()["guard_epoch"], 1)
        self.assertEqual(st2.batch_exists([live_keys[0]]), 1)
        self.assertEqual(
            st2.batch_get_v1([live_keys[0]], torch.arange(8, 12, dtype=torch.int64)),
            [True],
        )
        self.assertTrue(torch.equal(pool.data[2], live_orig))
        pool.data[3].fill_(7.75)
        self.assertEqual(
            st2.batch_set_v1([live_keys[1]], torch.arange(12, 16, dtype=torch.int64)),
            [True],
        )
        self.assertEqual(st2.batch_exists([live_keys[1]]), 1)
        # Dead rank's shard still cleanly misses.
        self.assertEqual(st2.batch_exists([down_keys[0]]), 0)
        st2.close()

        # When ALL ranks are down on a fresh start, the instance must NOT silently
        # revert to epoch 0; once any rank recovers, it syncs to epoch=1.
        store.down = True
        st3 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st3._evict_loop = lambda: None
        st3.register_mem_pool_host(pool)
        self.assertFalse(st3._ns_epoch_loaded)
        self.assertEqual(st3.batch_exists([live_keys[0]]), 0)
        store.down = False
        self.assertEqual(st3.batch_exists([live_keys[0]]), 1)
        self.assertEqual(st3.report_stats()["guard_epoch"], 1)
        st3.close()

    def test_rank_guard_partial_epoch_write_keeps_caller_and_restarted_consistent(self):
        store = FakeGuardedStore()
        pool = FakeHostPool(num_pages=4, page_size=4, layout="page_first_direct")
        extra = {
            "pool": "p",
            "container": "c",
            "root": "/hc",
            "workers": 2,
            "rank_guard": True,
            "max_capacity_bytes": 1 << 20,
        }
        st0 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st0._evict_loop = lambda: None
        st0.register_mem_pool_host(pool)
        # Pick one key on rank 0 (live during Phase-1 failure) and one on rank 1.
        rep_buckets_init = st0._guarded_rank_buckets()
        self.assertEqual(len(rep_buckets_init), 2)
        rank0 = store.placement.rank(rep_buckets_init[0])
        rank1 = store.placement.rank(rep_buckets_init[1])
        r0_pw_key = ""
        r1_pw_key = ""
        pidx = 0
        while not r0_pw_key or not r1_pw_key:
            cand = f"pw_{pidx}"
            pidx += 1
            dk = st0._guarded_entry_dkey(st0._ns_tag, st0._ns_epoch, cand)
            r = store.placement.rank(store.placement.bucket(dk))
            if r == rank0 and not r0_pw_key:
                r0_pw_key = cand
            elif r == rank1 and not r1_pw_key:
                r1_pw_key = cand

        pool.data[0].fill_(1.25)
        pool.data[1].fill_(2.5)
        self.assertEqual(
            st0.batch_set_v1(
                [r0_pw_key, r1_pw_key], torch.arange(0, 8, dtype=torch.int64)
            ),
            [True, True],
        )
        old_dkeys = [
            st0._guarded_entry_dkey(st0._ns_tag, st0._ns_epoch, k)
            for k in (r0_pw_key, r1_pw_key)
        ]
        st0.close()

        # Restarted instance calls clear() while update_bucket succeeds on the first
        # representative bucket and returns DEADLINE on the second (Phase-1 partial write).
        # Phase-1 ABORT must restore bucket 0 so that even while rank 1 stays down,
        # a restarted instance confirms guard_epoch=0 and serves rank 0's live key.
        st1 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st1._evict_loop = lambda: None
        st1.register_mem_pool_host(pool)
        rep_buckets = st1._guarded_rank_buckets()
        self.assertEqual(len(rep_buckets), 2)
        self.assertEqual(st1.batch_exists([r0_pw_key, r1_pw_key]), 2)

        orig_update_bucket = store.update_bucket
        phase1_calls: List[int] = []

        def _fail_second_bucket(b: int, dkey: bytes, items, single=False) -> int:
            phase1_calls.append(b)
            if b == rep_buckets[1]:
                return DEADLINE
            return orig_update_bucket(b, dkey, items, single=single)

        store.update_bucket = _fail_second_bucket  # type: ignore[assignment]
        st1.clear()
        store.update_bucket = orig_update_bucket  # type: ignore[assignment]
        # Bucket 0 prepared, bucket 1 failed with DEADLINE, bucket 0 aborted.
        self.assertEqual(
            phase1_calls, [rep_buckets[0], rep_buckets[1], rep_buckets[0]]
        )

        # Keep rank 1 down across restart: because Phase 1 cleanly aborted bucket 0,
        # the restarted instance must load guard_epoch=0 and hit rank 0's live key.
        store.down_ranks.add(rank1)
        st2_down = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st2_down._evict_loop = lambda: None
        st2_down.register_mem_pool_host(pool)
        self.assertTrue(st2_down._ns_epoch_loaded)
        self.assertEqual(st2_down.report_stats()["guard_epoch"], 0)
        self.assertEqual(st2_down.batch_exists([r0_pw_key]), 1)
        st2_down.close()
        store.down_ranks.discard(rank1)

        # With both ranks healthy, caller and restarted instance both agree on
        # guard_epoch=0 and hit both existing keys.
        st2 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st2._evict_loop = lambda: None
        st2.register_mem_pool_host(pool)
        self.assertEqual(st1.report_stats()["guard_epoch"], 0)
        self.assertEqual(st2.report_stats()["guard_epoch"], 0)
        self.assertEqual(st1.batch_exists([r0_pw_key, r1_pw_key]), 2)
        self.assertEqual(st2.batch_exists([r0_pw_key, r1_pw_key]), 2)
        self.assertFalse(st2.report_stats()["guard_reclaim_pending"])
        for dk in old_dkeys:
            self.assertTrue(store.has_dkey(dk))
        st2.close()

        # Phase-2 partial commit: Phase 1 succeeds on both buckets, Phase 2 commits on
        # bucket 0 and returns DEADLINE on bucket 1. Both caller and restarted instance
        # must roll forward to the same committed epoch, delete old dkeys, and repair
        # bucket 1 so a subsequent outage of bucket 0 still serves the committed epoch.
        b1_writes = [0]

        def _fail_phase2_second_bucket(b: int, dkey: bytes, items, single=False) -> int:
            if b == rep_buckets[1]:
                b1_writes[0] += 1
                if b1_writes[0] == 2:
                    return DEADLINE
            return orig_update_bucket(b, dkey, items, single=single)

        store.update_bucket = _fail_phase2_second_bucket  # type: ignore[assignment]
        st1.clear()
        store.update_bucket = orig_update_bucket  # type: ignore[assignment]
        self.assertEqual(b1_writes[0], 2)
        committed_ep = st1.report_stats()["guard_epoch"]
        self.assertGreater(committed_ep, 0)
        self.assertTrue(st1.report_stats()["guard_epoch_repair_pending"])
        self.assertEqual(st1.batch_exists([r0_pw_key, r1_pw_key]), 0)

        # Write a new page on rank 1 at committed_ep before any repair occurs, then
        # cut off rank 0 (the ONLY rank holding committed_ep): a restarted instance
        # sees prepared > committed on rank 1 with rank 0 unreachable, so it must hold
        # I/O instead of locking onto stale epoch 0, and hit the new page once rank 0
        # recovers.
        r1_key = ""
        kidx = 0
        while not r1_key:
            cand = f"p2_r1_{kidx}"
            kidx += 1
            dk = st1._guarded_entry_dkey(st1._ns_tag, committed_ep, cand)
            if store.placement.rank(store.placement.bucket(dk)) == rank1:
                r1_key = cand
        pool.data[2].fill_(6.25)
        self.assertEqual(
            st1.batch_set_v1([r1_key], torch.arange(8, 12, dtype=torch.int64)),
            [True],
        )

        store.down_ranks.add(rank0)
        st_indoubt = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st_indoubt._evict_loop = lambda: None
        st_indoubt.register_mem_pool_host(pool)
        self.assertFalse(st_indoubt._ns_epoch_loaded)
        self.assertEqual(
            st_indoubt.batch_set_v1(["stale_w"], torch.arange(12, 16, dtype=torch.int64)),
            [False],
        )
        self.assertEqual(st_indoubt.batch_exists([r1_key]), 0)
        store.down_ranks.discard(rank0)

        # Once rank 0 recovers, st_indoubt syncs to committed_ep, repairs rank 1,
        # and hits r1_key written by st1.
        self.assertEqual(st_indoubt.batch_exists([r1_key]), 1)
        self.assertEqual(st_indoubt.report_stats()["guard_epoch"], committed_ep)
        self.assertFalse(st_indoubt.report_stats()["guard_epoch_repair_pending"])
        for dk in old_dkeys:
            self.assertFalse(store.has_dkey(dk))
        st_indoubt.close()

        # Verify bucket 1 was repaired to committed_ep even when bucket 0's rank is down.
        store.down_ranks.add(rank0)
        st4 = DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=GuardedKV(store))
        st4._evict_loop = lambda: None
        st4.register_mem_pool_host(pool)
        self.assertEqual(st4.report_stats()["guard_epoch"], committed_ep)
        st4.close()
        store.down_ranks.discard(rank0)

        # Interleaving test: trigger another Phase-2 partial commit so repair is pending,
        # pause repair inside update_bucket on rep_buckets[1], and run a concurrent
        # clear(). Serialization via (_evict_lock, _reap_lock) must guarantee both
        # replicas end at the subsequent epoch without repair overwriting it.
        b1_writes[0] = 0
        store.update_bucket = _fail_phase2_second_bucket  # type: ignore[assignment]
        st1.clear()
        store.update_bucket = orig_update_bucket  # type: ignore[assignment]
        mid_ep = st1.report_stats()["guard_epoch"]
        self.assertGreater(mid_ep, committed_ep)
        self.assertTrue(st1.report_stats()["guard_epoch_repair_pending"])

        repair_entered = threading.Event()
        release_repair = threading.Event()

        def _barrier_repair_update(b: int, dkey: bytes, items, single=False) -> int:
            if (
                threading.current_thread().name == "epoch-repair"
                and b == rep_buckets[1]
            ):
                repair_entered.set()
                if not release_repair.wait(timeout=5.0):
                    raise TimeoutError("release_repair not set")
            return orig_update_bucket(b, dkey, items, single=single)

        store.update_bucket = _barrier_repair_update  # type: ignore[assignment]
        t_repair = threading.Thread(
            target=st1.repair_guarded_epoch_now, name="epoch-repair"
        )
        t_clear = threading.Thread(target=st1.clear, name="subsequent-clear")
        t_repair.start()
        self.assertTrue(repair_entered.wait(timeout=5.0))
        t_clear.start()
        time.sleep(0.02)
        release_repair.set()
        t_repair.join(timeout=5.0)
        t_clear.join(timeout=5.0)
        store.update_bucket = orig_update_bucket  # type: ignore[assignment]
        self.assertFalse(t_repair.is_alive())
        self.assertFalse(t_clear.is_alive())

        final_ep = st1.report_stats()["guard_epoch"]
        self.assertGreater(final_ep, mid_ep)
        inspector = GuardedKV(store)
        prep_path = st1._guarded_prep_path(st1._ns_epoch_path)
        for b in rep_buckets:
            ok_c, raw_c = inspector.get_bytes(st1._ns_epoch_path, 8, bucket=b)
            ok_p, raw_p = inspector.get_bytes(prep_path, 32, max_bytes=2080, bucket=b)
            self.assertTrue(ok_c and ok_p)
            self.assertIsNotNone(raw_c)
            self.assertIsNotNone(raw_p)
            assert raw_c is not None and raw_p is not None
            c = int.from_bytes(raw_c, "little")
            p = int.from_bytes(raw_p[:8], "little")
            self.assertEqual((c, p), (final_ep, final_ep))
        st1.close()

        # Concurrent multi-instance race: instance A prepares bucket 0 and is
        # delayed before bucket 1's PREPARE while independent instance B runs
        # clear() to completion and stores a new page on bucket 0's rank.
        # Returning DEADLINE to A triggers Phase-1 ABORT, which must write only
        # an immutable attempt-scoped tombstone and leave B's committed/prepared
        # epoch pair intact on bucket 0 so a restarted instance still serves B's
        # page even if rank 1 is blocked.
        store_race = FakeGuardedStore(punch_hold=False)
        st_a = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_race)
        )
        st_b = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_race)
        )
        st_a._evict_loop = lambda: None
        st_b._evict_loop = lambda: None
        st_a.register_mem_pool_host(pool)
        st_b.register_mem_pool_host(pool)
        race_buckets = st_a._guarded_rank_buckets()
        self.assertEqual(len(race_buckets), 2)
        race_r0 = store_race.placement.rank(race_buckets[0])
        race_r1 = store_race.placement.rank(race_buckets[1])
        race_prep_path = st_a._guarded_prep_path(st_a._ns_epoch_path)
        race_commit_dkey = GuardedKV._dkey(st_a._ns_epoch_path)
        race_prep_dkey = GuardedKV._dkey(race_prep_path)

        orig_race_update = store_race.update_bucket
        a_prep_b1_entered = threading.Event()
        release_a_prep_b1 = threading.Event()
        a_calls: List[Tuple[int, bytes]] = []

        def _delay_a_second_prepare(b: int, dkey: bytes, items, single=False) -> int:
            if threading.current_thread().name == "clear-a":
                a_calls.append((b, dkey))
                if b == race_buckets[1] and dkey == race_prep_dkey:
                    a_prep_b1_entered.set()
                    if not release_a_prep_b1.wait(timeout=5.0):
                        raise TimeoutError("release_a_prep_b1 not set")
                    return DEADLINE
            return orig_race_update(b, dkey, items, single=single)

        store_race.update_bucket = _delay_a_second_prepare  # type: ignore[assignment]
        t_a = threading.Thread(target=st_a.clear, name="clear-a")
        t_a.start()
        self.assertTrue(a_prep_b1_entered.wait(timeout=5.0))

        # Instance B completes clear() and commits a newer epoch + new page on race_r0.
        st_b.clear()
        b_ep = st_b.report_stats()["guard_epoch"]
        self.assertGreater(b_ep, 0)
        b_r0_key = ""
        bidx = 0
        while not b_r0_key:
            cand = f"race_b_r0_{bidx}"
            bidx += 1
            dk = st_b._guarded_entry_dkey(st_b._ns_tag, b_ep, cand)
            if store_race.placement.rank(store_race.placement.bucket(dk)) == race_r0:
                b_r0_key = cand
        pool.data[3].fill_(9.5)
        self.assertEqual(
            st_b.batch_set_v1([b_r0_key], torch.arange(12, 16, dtype=torch.int64)),
            [True],
        )

        # Resume A -> DEADLINE on bucket 1 -> Phase-1 ABORT writes only its own tombstone.
        release_a_prep_b1.set()
        t_a.join(timeout=5.0)
        store_race.update_bucket = orig_race_update  # type: ignore[assignment]
        self.assertFalse(t_a.is_alive())
        self.assertEqual(
            [b for b, _ in a_calls],
            [race_buckets[0], race_buckets[1], race_buckets[0]],
        )
        self.assertNotEqual(a_calls[2][1], race_commit_dkey)
        self.assertNotEqual(a_calls[2][1], race_prep_dkey)

        race_inspector = GuardedKV(store_race)
        for b in race_buckets:
            ok_c, raw_c = race_inspector.get_bytes(st_b._ns_epoch_path, 8, bucket=b)
            ok_p, raw_p = race_inspector.get_bytes(
                race_prep_path, 32, max_bytes=2080, bucket=b
            )
            self.assertTrue(ok_c and ok_p)
            assert raw_c is not None and raw_p is not None
            self.assertEqual(
                (int.from_bytes(raw_c, "little"), int.from_bytes(raw_p[:8], "little")),
                (b_ep, b_ep),
            )

        # Block rank 1 and restart: fresh instance must adopt b_ep and hit b_r0_key.
        store_race.down_ranks.add(race_r1)
        st_c = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_race)
        )
        st_c._evict_loop = lambda: None
        st_c.register_mem_pool_host(pool)
        self.assertTrue(st_c._ns_epoch_loaded)
        self.assertEqual(st_c.report_stats()["guard_epoch"], b_ep)
        self.assertEqual(st_c.batch_exists([b_r0_key]), 1)
        st_c.close()
        st_b.close()
        st_a.close()

        # Subsequent aborted PREPARE on a lagging replica must NOT erase the
        # clue of an un-repaired earlier commit on another rank:
        # fail bucket 0's epoch-1 COMMIT (bucket 1 commits epoch 1), store
        # epoch-1 pages, then run a second clear() whose epoch-2 PREPARE fails
        # on bucket 1 and aborts on bucket 0. Restarting with rank 1 blocked
        # must hold I/O (never locking onto epoch 0), and once rank 1 recovers
        # it must adopt guard_epoch == 1, repair bucket 0, and hit epoch-1 pages.
        store_lag = FakeGuardedStore(punch_hold=False)
        st_lag = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_lag)
        )
        st_lag._evict_loop = lambda: None
        st_lag.register_mem_pool_host(pool)
        lag_buckets = st_lag._guarded_rank_buckets()
        self.assertEqual(len(lag_buckets), 2)
        lag_r0 = store_lag.placement.rank(lag_buckets[0])
        lag_r1 = store_lag.placement.rank(lag_buckets[1])
        lag_prep_path = st_lag._guarded_prep_path(st_lag._ns_epoch_path)
        lag_commit_dkey = GuardedKV._dkey(st_lag._ns_epoch_path)
        lag_prep_dkey = GuardedKV._dkey(lag_prep_path)
        orig_lag_update = store_lag.update_bucket
        lag_deadlines: List[Tuple[int, str, int]] = []

        def _fail_ep1_b0_commit_and_ep2_b1_prep(
            b: int, dkey: bytes, items, single=False
        ) -> int:
            payload = b""
            for akey, buf, n in items:
                if akey == b"d":
                    payload = ctypes.string_at(ctypes.addressof(buf), n)
                    break
            if (
                b == lag_buckets[0]
                and dkey == lag_commit_dkey
                and len(payload) == 8
                and int.from_bytes(payload, "little") == 1
            ):
                lag_deadlines.append((b, "commit", 1))
                return DEADLINE
            if (
                b == lag_buckets[1]
                and dkey == lag_prep_dkey
                and len(payload) >= 32
                and int.from_bytes(payload[:8], "little") == 2
            ):
                lag_deadlines.append((b, "prep", 2))
                return DEADLINE
            return orig_lag_update(b, dkey, items, single=single)

        store_lag.update_bucket = _fail_ep1_b0_commit_and_ep2_b1_prep  # type: ignore[assignment]
        st_lag.clear()
        self.assertEqual(st_lag.report_stats()["guard_epoch"], 1)
        self.assertTrue(st_lag.report_stats()["guard_epoch_repair_pending"])

        ep1_r0_key = ""
        ep1_r1_key = ""
        lidx = 0
        while not ep1_r0_key or not ep1_r1_key:
            cand = f"lag_ep1_{lidx}"
            lidx += 1
            dk = st_lag._guarded_entry_dkey(st_lag._ns_tag, 1, cand)
            r = store_lag.placement.rank(store_lag.placement.bucket(dk))
            if r == lag_r0 and not ep1_r0_key:
                ep1_r0_key = cand
            elif r == lag_r1 and not ep1_r1_key:
                ep1_r1_key = cand
        pool.data[0].fill_(3.25)
        pool.data[1].fill_(4.75)
        self.assertEqual(
            st_lag.batch_set_v1(
                [ep1_r0_key, ep1_r1_key], torch.arange(0, 8, dtype=torch.int64)
            ),
            [True, True],
        )

        # Restarted instance (empty _known_keys, so epoch-1 pages stay live
        # until epoch 2 actually commits) calls clear() while bucket 0's epoch-1
        # commit repair is still failing and bucket 1's epoch-2 PREPARE returns
        # DEADLINE: bucket 0 prepares with floor_epoch=1 and records epoch-2
        # ABORT tombstone without erasing the clue of committed epoch 1.
        st_lag.close()
        st_lag2 = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_lag)
        )
        st_lag2._evict_loop = lambda: None
        st_lag2.register_mem_pool_host(pool)
        self.assertEqual(st_lag2.report_stats()["guard_epoch"], 1)
        st_lag2.clear()
        store_lag.update_bucket = orig_lag_update  # type: ignore[assignment]
        self.assertIn((lag_buckets[0], "commit", 1), lag_deadlines)
        self.assertIn((lag_buckets[1], "prep", 2), lag_deadlines)
        self.assertEqual(st_lag2.report_stats()["guard_epoch"], 1)

        lag_inspector = GuardedKV(store_lag)
        ok_c0, raw_c0 = lag_inspector.get_bytes(
            st_lag2._ns_epoch_path, 8, bucket=lag_buckets[0]
        )
        ok_p0, raw_p0 = lag_inspector.get_bytes(
            lag_prep_path, 32, max_bytes=2080, bucket=lag_buckets[0]
        )
        self.assertTrue(ok_c0 and ok_p0)
        self.assertIsNone(raw_c0)
        assert raw_p0 is not None
        self.assertEqual(int.from_bytes(raw_p0[:8], "little"), 2)
        self.assertEqual(int.from_bytes(raw_p0[16:24], "little"), 1)

        # Block rank 1 and restart: bucket 0's floor_epoch=1 > committed=0 must
        # keep the restarted instance from adopting stale epoch 0.
        store_lag.down_ranks.add(lag_r1)
        st_lag_restart = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_lag)
        )
        st_lag_restart._evict_loop = lambda: None
        st_lag_restart.register_mem_pool_host(pool)
        self.assertFalse(st_lag_restart._ns_epoch_loaded)
        self.assertEqual(
            st_lag_restart.batch_set_v1(
                ["stale_lag_w"], torch.arange(8, 12, dtype=torch.int64)
            ),
            [False],
        )
        self.assertEqual(st_lag_restart.batch_exists([ep1_r0_key]), 0)

        # Once rank 1 recovers, the restarted instance syncs to guard_epoch == 1,
        # repairs bucket 0, and hits both epoch-1 pages.
        store_lag.down_ranks.discard(lag_r1)
        self.assertEqual(st_lag_restart.batch_exists([ep1_r0_key, ep1_r1_key]), 2)
        self.assertTrue(st_lag_restart._ns_epoch_loaded)
        self.assertEqual(st_lag_restart.report_stats()["guard_epoch"], 1)
        self.assertFalse(st_lag_restart.report_stats()["guard_epoch_repair_pending"])
        st_lag_restart.close()

        # After bucket 0 is repaired to committed=1, a later rank-1 outage can
        # serve rank 0 at guard_epoch == 1 immediately (floor_epoch=1 <= 1 and
        # epoch 2 was aborted).
        store_lag.down_ranks.add(lag_r1)
        st_lag_repaired = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_lag)
        )
        st_lag_repaired._evict_loop = lambda: None
        st_lag_repaired.register_mem_pool_host(pool)
        self.assertTrue(st_lag_repaired._ns_epoch_loaded)
        self.assertEqual(st_lag_repaired.report_stats()["guard_epoch"], 1)
        self.assertEqual(st_lag_repaired.batch_exists([ep1_r0_key]), 1)
        st_lag_repaired.close()
        st_lag2.close()

        # Uncommitted Phase-2 COMMIT (zero replicas committed) must NOT pollute
        # committed_floor once its persistent ABORT outcome is confirmed:
        # (A) Definitive non-commit on both buckets (DER_NOSPACE) + second
        #     PREPARE fails on bucket 1 -> restarting with rank 1 blocked keeps
        #     guard_epoch == 0, _ns_epoch_loaded == True, and hits rank 0's key.
        store_uncom = FakeGuardedStore(punch_hold=False)
        st_uc0 = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_uncom)
        )
        st_uc0._evict_loop = lambda: None
        st_uc0.register_mem_pool_host(pool)
        uc_buckets = st_uc0._guarded_rank_buckets()
        self.assertEqual(len(uc_buckets), 2)
        uc_r0 = store_uncom.placement.rank(uc_buckets[0])
        uc_r1 = store_uncom.placement.rank(uc_buckets[1])
        uc_r0_key = ""
        uidx = 0
        while not uc_r0_key:
            cand = f"uc_r0_{uidx}"
            uidx += 1
            dk = st_uc0._guarded_entry_dkey(st_uc0._ns_tag, 0, cand)
            if store_uncom.placement.rank(store_uncom.placement.bucket(dk)) == uc_r0:
                uc_r0_key = cand
        pool.data[0].fill_(7.25)
        self.assertEqual(
            st_uc0.batch_set_v1([uc_r0_key], torch.arange(0, 4, dtype=torch.int64)),
            [True],
        )
        st_uc0.close()

        st_uc = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_uncom)
        )
        st_uc._evict_loop = lambda: None
        st_uc.register_mem_pool_host(pool)
        uc_prep_path = st_uc._guarded_prep_path(st_uc._ns_epoch_path)
        uc_commit_dkey = GuardedKV._dkey(st_uc._ns_epoch_path)
        uc_prep_dkey = GuardedKV._dkey(uc_prep_path)
        orig_uc_update = store_uncom.update_bucket

        def _fail_both_ep1_commits_and_ep2_b1_prep(
            b: int, dkey: bytes, items, single=False, on_reap=None
        ):
            payload = b""
            for akey, buf, n in items:
                if akey == b"d":
                    payload = ctypes.string_at(ctypes.addressof(buf), n)
                    break
            if (
                dkey == uc_commit_dkey
                and len(payload) == 8
                and int.from_bytes(payload, "little") == 1
            ):
                return DER_NOSPACE
            if (
                b == uc_buckets[1]
                and dkey == uc_prep_dkey
                and len(payload) >= 32
                and int.from_bytes(payload[:8], "little") == 2
            ):
                return DEADLINE
            return orig_uc_update(b, dkey, items, single=single, on_reap=on_reap)

        store_uncom.update_bucket = _fail_both_ep1_commits_and_ep2_b1_prep  # type: ignore[assignment]
        st_uc.clear()
        self.assertEqual(st_uc.report_stats()["guard_epoch"], 0)
        st_uc.clear()
        store_uncom.update_bucket = orig_uc_update  # type: ignore[assignment]
        self.assertEqual(st_uc.report_stats()["guard_epoch"], 0)

        store_uncom.down_ranks.add(uc_r1)
        st_uc_restart = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_uncom)
        )
        st_uc_restart._evict_loop = lambda: None
        st_uc_restart.register_mem_pool_host(pool)
        self.assertTrue(st_uc_restart._ns_epoch_loaded)
        self.assertEqual(st_uc_restart.report_stats()["guard_epoch"], 0)
        self.assertEqual(st_uc_restart.batch_exists([uc_r0_key]), 1)
        st_uc_restart.close()
        st_uc.close()

        # (B) Ambiguous DEADLINE on both Phase-2 COMMIT buckets keeps partial
        #     restarts blocked while zombies are still in flight (even after a
        #     second PREPARE fails on bucket 1 and aborts on bucket 0), then
        #     unblocks once every zombie reaps with a deterministic non-commit
        #     error and its ABORT tombstone is flushed; whereas (C) if any
        #     zombie reaps with rc == 0 (late commit landed), partial restarts
        #     stay blocked.
        for late_commit_landed in (False, True):
            store_z = FakeGuardedStore(punch_hold=False)
            st_z0 = DaosHiCacheStorage(
                _make_cfg(extra_config=extra), dfs=GuardedKV(store_z)
            )
            st_z0._evict_loop = lambda: None
            st_z0.register_mem_pool_host(pool)
            z_buckets = st_z0._guarded_rank_buckets()
            z_r0 = store_z.placement.rank(z_buckets[0])
            z_r1 = store_z.placement.rank(z_buckets[1])
            z_r0_key = ""
            zidx = 0
            while not z_r0_key:
                cand = f"z_r0_{int(late_commit_landed)}_{zidx}"
                zidx += 1
                dk = st_z0._guarded_entry_dkey(st_z0._ns_tag, 0, cand)
                if store_z.placement.rank(store_z.placement.bucket(dk)) == z_r0:
                    z_r0_key = cand
            pool.data[0].fill_(8.5)
            self.assertEqual(
                st_z0.batch_set_v1([z_r0_key], torch.arange(0, 4, dtype=torch.int64)),
                [True],
            )
            st_z0.close()

            st_z = DaosHiCacheStorage(
                _make_cfg(extra_config=extra), dfs=GuardedKV(store_z)
            )
            st_z._evict_loop = lambda: None
            st_z.register_mem_pool_host(pool)
            z_prep_path = st_z._guarded_prep_path(st_z._ns_epoch_path)
            z_commit_dkey = GuardedKV._dkey(st_z._ns_epoch_path)
            z_prep_dkey = GuardedKV._dkey(z_prep_path)
            orig_z_update = store_z.update_bucket
            zombie_reaps: List[Tuple[int, Any]] = []

            def _deadline_ep1_commits_and_ep2_b1_prep(
                b: int, dkey: bytes, items, single=False, on_reap=None
            ):
                payload = b""
                for akey, buf, n in items:
                    if akey == b"d":
                        payload = ctypes.string_at(ctypes.addressof(buf), n)
                        break
                if (
                    dkey == z_commit_dkey
                    and len(payload) == 8
                    and int.from_bytes(payload, "little") == 1
                ):
                    zombie_reaps.append((b, on_reap))
                    return DEADLINE
                if (
                    b == z_buckets[1]
                    and dkey == z_prep_dkey
                    and len(payload) >= 32
                    and int.from_bytes(payload[:8], "little") == 2
                ):
                    return DEADLINE
                return orig_z_update(b, dkey, items, single=single, on_reap=on_reap)

            store_z.update_bucket = _deadline_ep1_commits_and_ep2_b1_prep  # type: ignore[assignment]
            st_z.clear()
            self.assertEqual(len(zombie_reaps), 2)
            self.assertEqual(st_z.report_stats()["guard_epoch"], 0)
            # Second clear() fails PREPARE on bucket 1 and aborts epoch 2 on
            # bucket 0 while preserving epoch 1's pending (epoch, attempt_id).
            st_z.clear()
            store_z.update_bucket = orig_z_update  # type: ignore[assignment]
            self.assertEqual(st_z.report_stats()["guard_epoch"], 0)

            # Before zombies reap, rank 1 blocked -> must hold I/O.
            store_z.down_ranks.add(z_r1)
            st_z_before = DaosHiCacheStorage(
                _make_cfg(extra_config=extra), dfs=GuardedKV(store_z)
            )
            st_z_before._evict_loop = lambda: None
            st_z_before.register_mem_pool_host(pool)
            self.assertFalse(st_z_before._ns_epoch_loaded)
            st_z_before.close()
            store_z.down_ranks.discard(z_r1)

            # Reap both Phase-2 zombies.
            for idx_z, (_zb, cb) in enumerate(zombie_reaps):
                self.assertIsNotNone(cb)
                zrc = 0 if (late_commit_landed and idx_z == 1) else DER_NOSPACE
                cb(zrc)
            st_z.repair_guarded_epoch_now()

            # Block rank 1 again and restart.
            store_z.down_ranks.add(z_r1)
            st_z_after = DaosHiCacheStorage(
                _make_cfg(extra_config=extra), dfs=GuardedKV(store_z)
            )
            st_z_after._evict_loop = lambda: None
            st_z_after.register_mem_pool_host(pool)
            if late_commit_landed:
                self.assertFalse(st_z_after._ns_epoch_loaded)
            else:
                self.assertTrue(st_z_after._ns_epoch_loaded)
                self.assertEqual(st_z_after.report_stats()["guard_epoch"], 0)
                self.assertEqual(st_z_after.batch_exists([z_r0_key]), 1)
            st_z_after.close()
            st_z.close()

        # (D) Overflow pending-history boundary (> 128 un-aborted attempts):
        # 129 consecutive clear() calls whose Phase-1 PREPARE succeeds and
        # Phase-2 COMMIT fails with DER_TIMEDOUT (UNREACHABLE, never aborted)
        # must preserve every pending attempt across overflow chunks, keep
        # partial restarts blocked while unresolved, and still allow the next
        # clear() to advance guard_epoch once ranks normalize so previously
        # stored untracked epoch-0 keys become misses on restart.
        store_ov = FakeGuardedStore(punch_hold=False)
        st_ov0 = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_ov)
        )
        st_ov0._evict_loop = lambda: None
        st_ov0.register_mem_pool_host(pool)
        ov_buckets = st_ov0._guarded_rank_buckets()
        self.assertEqual(len(ov_buckets), 2)
        ov_r0 = store_ov.placement.rank(ov_buckets[0])
        ov_r1 = store_ov.placement.rank(ov_buckets[1])
        ov_r0_key = ""
        ovidx = 0
        while not ov_r0_key:
            cand = f"ov_r0_{ovidx}"
            ovidx += 1
            dk = st_ov0._guarded_entry_dkey(st_ov0._ns_tag, 0, cand)
            if store_ov.placement.rank(store_ov.placement.bucket(dk)) == ov_r0:
                ov_r0_key = cand
        pool.data[0].fill_(5.5)
        self.assertEqual(
            st_ov0.batch_set_v1([ov_r0_key], torch.arange(0, 4, dtype=torch.int64)),
            [True],
        )
        st_ov0.close()

        st_ov = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_ov)
        )
        st_ov._evict_loop = lambda: None
        st_ov.register_mem_pool_host(pool)
        ov_commit_dkey = GuardedKV._dkey(st_ov._ns_epoch_path)
        orig_ov_update = store_ov.update_bucket

        def _fail_commit_unreachable(
            b: int, dkey: bytes, items, single=False, on_reap=None
        ):
            if dkey == ov_commit_dkey:
                return DER_TIMEDOUT
            return orig_ov_update(b, dkey, items, single=single, on_reap=on_reap)

        store_ov.update_bucket = _fail_commit_unreachable  # type: ignore[assignment]
        # 130 failed commits: #129 fills the 128-item inline body, #130 spills
        # into overflow chunk 1 (writing overflow), and #131 reads overflow back.
        for _ in range(130):
            st_ov.clear()
        self.assertEqual(st_ov.report_stats()["guard_epoch"], 0)

        # At 130 unresolved attempts (spanning inline + overflow chunk),
        # blocking rank 1 still holds I/O on restart.
        store_ov.down_ranks.add(ov_r1)
        st_ov_blocked = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_ov)
        )
        st_ov_blocked._evict_loop = lambda: None
        st_ov_blocked.register_mem_pool_host(pool)
        self.assertFalse(st_ov_blocked._ns_epoch_loaded)
        st_ov_blocked.close()
        store_ov.down_ranks.discard(ov_r1)

        # Normalize buckets: next clear() reads the overflow chunk, spills the
        # updated pending history into a fresh overflow chunk, and commits 131.
        store_ov.update_bucket = orig_ov_update  # type: ignore[assignment]
        st_ov.clear()
        self.assertEqual(st_ov.report_stats()["guard_epoch"], 131)

        # Restarted instance adopts epoch 131 and misses the untracked epoch-0 key
        # (both with all ranks healthy and with rank 1 blocked).
        st_ov_after = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_ov)
        )
        st_ov_after._evict_loop = lambda: None
        st_ov_after.register_mem_pool_host(pool)
        self.assertTrue(st_ov_after._ns_epoch_loaded)
        self.assertEqual(st_ov_after.report_stats()["guard_epoch"], 131)
        self.assertEqual(st_ov_after.batch_exists([ov_r0_key]), 0)
        st_ov_after.close()

        store_ov.down_ranks.add(ov_r1)
        st_ov_after_down = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_ov)
        )
        st_ov_after_down._evict_loop = lambda: None
        st_ov_after_down.register_mem_pool_host(pool)
        self.assertTrue(st_ov_after_down._ns_epoch_loaded)
        self.assertEqual(st_ov_after_down.report_stats()["guard_epoch"], 131)
        self.assertEqual(st_ov_after_down.batch_exists([ov_r0_key]), 0)
        st_ov_after_down.close()
        st_ov.close()

        # (E) Backward compatibility with legacy 24 + 16*K .prep records:
        # seeding every representative bucket with COMMIT epoch 1 and a legacy
        # 24B PREPARE must allow a restarted instance to load guard_epoch == 1,
        # hit epoch-1 pages, and commit epoch 2 in the new 32B format on clear().
        # A legacy 40B (24 + 16) PREPARE carrying an un-aborted pending attempt
        # must also preserve that pending attempt when another rank is blocked.
        store_leg = FakeGuardedStore(punch_hold=False)
        st_leg0 = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_leg)
        )
        st_leg0._evict_loop = lambda: None
        st_leg0.register_mem_pool_host(pool)
        st_leg0.clear()
        self.assertEqual(st_leg0.report_stats()["guard_epoch"], 1)
        leg_buckets = st_leg0._guarded_rank_buckets()
        self.assertEqual(len(leg_buckets), 2)
        leg_r1 = store_leg.placement.rank(leg_buckets[1])
        leg_ep1_key = "legacy_ep1_k0"
        pool.data[0].fill_(4.25)
        self.assertEqual(
            st_leg0.batch_set_v1([leg_ep1_key], torch.arange(0, 4, dtype=torch.int64)),
            [True],
        )
        leg_epoch_path = st_leg0._ns_epoch_path
        leg_prep_path = st_leg0._guarded_prep_path(leg_epoch_path)
        st_leg0.close()

        leg_kv = GuardedKV(store_leg)
        legacy_24 = (1).to_bytes(8, "little") + (777).to_bytes(8, "little") + (1).to_bytes(8, "little")
        for b in leg_buckets:
            self.assertTrue(leg_kv.put_bytes(leg_epoch_path, (1).to_bytes(8, "little"), bucket=b))
            self.assertTrue(leg_kv.put_bytes(leg_prep_path, legacy_24, bucket=b))

        st_leg = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_leg)
        )
        st_leg._evict_loop = lambda: None
        st_leg.register_mem_pool_host(pool)
        self.assertTrue(st_leg._ns_epoch_loaded)
        self.assertEqual(st_leg.report_stats()["guard_epoch"], 1)
        self.assertEqual(st_leg.batch_exists([leg_ep1_key]), 1)

        st_leg.clear()
        self.assertEqual(st_leg.report_stats()["guard_epoch"], 2)
        for b in leg_buckets:
            ok_p, raw_p = leg_kv.get_bytes(leg_prep_path, 32, max_bytes=2080, bucket=b)
            self.assertTrue(ok_p)
            assert raw_p is not None
            self.assertEqual(len(raw_p), 32)
            self.assertEqual(int.from_bytes(raw_p[:8], "little"), 2)
        st_leg.close()

        # Legacy 40B (24B header + 16B pending item) preserves pending attempts
        # across partial outages even when the latest prepared attempt is aborted.
        legacy_40 = (
            (4).to_bytes(8, "little")
            + (888).to_bytes(8, "little")
            + (2).to_bytes(8, "little")
            + (3).to_bytes(8, "little")
            + (999).to_bytes(8, "little")
        )
        self.assertTrue(leg_kv.put_bytes(leg_prep_path, legacy_40, bucket=leg_buckets[0]))
        self.assertTrue(
            leg_kv.put_bytes(
                DaosHiCacheStorage._guarded_abort_path(leg_epoch_path, 4, 888),
                b"A",
                bucket=leg_buckets[0],
            )
        )
        store_leg.down_ranks.add(leg_r1)
        st_leg_pend = DaosHiCacheStorage(
            _make_cfg(extra_config=extra), dfs=GuardedKV(store_leg)
        )
        st_leg_pend._evict_loop = lambda: None
        st_leg_pend.register_mem_pool_host(pool)
        self.assertFalse(st_leg_pend._ns_epoch_loaded)
        st_leg_pend.close()
        store_leg.down_ranks.discard(leg_r1)

    def test_rank_guard_config_validation(self):
        dfs = FakeDfs()
        for bad_extra in (
            {"guard_buckets": 0},
            {"guard_buckets": 1.5},
            {"guard_buckets": True},
            {"guard_deadline": 0.0},
            {"guard_deadline": float("nan")},
            {"guard_write_deadline": -1.0},
            {"guard_min_bw": 0.0},
            {"guard_max_open": -5.0},
            {"guard_oclass": ""},
            {"guard_oclass": 123},
            {"guard_relocate_budget_gb": -1.0},
            {"guard_space_poll": -0.1},
            {"guard_admit_new_at": 1.0},
            {"guard_admit_all_at": -0.1},
            {"guard_bounce_max_gb": -1.0},
        ):
            extra = {"pool": "p", "container": "c", "root": "/hc"}
            extra.update(bad_extra)
            with self.assertRaises(ValueError):
                DaosHiCacheStorage(_make_cfg(extra_config=extra), dfs=dfs)

        with self.assertRaises(TypeError):
            DaosHiCacheStorage(
                _make_cfg(
                    extra_config={
                        "pool": "p",
                        "container": "c",
                        "root": "/hc",
                        "rank_guard": True,
                    }
                ),
                dfs=dfs,
            )

    def test_dynamic_factory_class_load(self):
        cls = StorageBackendFactory._load_backend_class(
            "lmcache_daos.sglang_hicache", "DaosHiCacheStorage", "daos"
        )
        self.assertIs(cls, DaosHiCacheStorage)


if __name__ == "__main__":
    unittest.main()
