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
import unittest
from typing import Dict, List, Optional, Tuple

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
from lmcache_daos.sglang_hicache import DaosHiCacheStorage  # noqa: E402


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
            return self._files.pop(path, None) is not None

    def iterdir(self, path: str = "/"):
        prefix = path.rstrip("/") + "/"
        with self._lock:
            names = [
                k[len(prefix) :]
                for k in self._files
                if k.startswith(prefix) and "/" not in k[len(prefix) :]
            ]
        yield from names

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

    def test_dynamic_factory_class_load(self):
        cls = StorageBackendFactory._load_backend_class(
            "lmcache_daos.sglang_hicache", "DaosHiCacheStorage", "daos"
        )
        self.assertIs(cls, DaosHiCacheStorage)


if __name__ == "__main__":
    unittest.main()
