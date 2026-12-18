# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Out-of-tree DAOS L3 storage backend for SGLang HiCache.

Loaded by stock SGLang without upstream modifications via::

    sglang serve --model-path <model> \\
        --enable-hierarchical-cache \\
        --hicache-mem-layout page_first_direct \\
        --hicache-storage-backend dynamic \\
        --hicache-storage-backend-extra-config '{
            "backend_name": "daos",
            "module_path": "lmcache_daos.sglang_hicache",
            "class_name": "DaosHiCacheStorage",
            "interface_v1": 1,
            "pool": "<pool>",
            "container": "<container>",
            "sys": "<daos_sys>",
            "root": "/sgl-hicache",
            "workers": 16
        }'

Design notes:

* Zero dependency on ``lmcache``: reuses only the pure ctypes DAOS layer
  (:mod:`lmcache_daos.dfs_binding`).
* Direct zero-copy I/O to SGLang's pinned HostKVCache pages when the host pool
  uses ``page_first`` or ``page_first_direct`` layout (via
  ``mem_pool_host.get_page_buffer_meta(host_indices)``). Falls back cleanly to
  flat staging tensors for ``layer_first`` or pools without buffer metadata.
* Raw page payload per DFS object (no custom framing header). Integrity against
  torn/partial writes is enforced both by atomic publish (write unique temp
  object + ``dfs_move``) and by exact byte-length verification on ``stat`` and
  ``read``.
* Model/topology/layout isolation via a deterministic namespace directory under
  ``root`` (matching SGLang's ``HiCacheFastFile`` identity fields), so
  different models, page sizes, layouts, or dtypes never collide in the same
  DAOS container.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import ctypes
import errno
import hashlib
import logging
import os
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

import torch
from sglang.srt.mem_cache.hicache_storage import (
    HiCacheStorage,
    HiCacheStorageConfig,
    HiCacheStorageExtraInfo,
    PoolHitPolicy,
    PoolName,
    PoolTransfer,
    PoolTransferResult,
    l3_page_span,
)

from .dfs_binding import DaosError, DfsSys, warm_up_all_targets

if TYPE_CHECKING:
    from sglang.srt.mem_cache.pool_host import HostKVCache

logger = logging.getLogger(__name__)

_NAMESPACE_FORMAT_VERSION = 1
_DIRECT_IO_LAYOUTS = ("page_first", "page_first_direct")
_EXISTS_CHUNK = 32
_CREATE_RETRY_LIMIT = 3


def _cfg_value(
    extra: Dict[str, Any], key: str, env_key: str, default: Any = None
) -> Any:
    if key in extra and extra[key] is not None and extra[key] != "":
        return extra[key]
    val = os.environ.get(env_key)
    if val is not None and val != "":
        return val
    return default


def _as_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _sanitize_key(key: str) -> str:
    return key.replace("/", "_")


def _tensor_as_cbuf(tensor: torch.Tensor, *, writable: bool) -> Tuple[Any, int]:
    if tensor.device.type != "cpu":
        raise ValueError("DaosHiCacheStorage tensors must reside in CPU memory")
    if not tensor.is_contiguous():
        if writable:
            raise ValueError("DaosHiCacheStorage read targets must be contiguous")
        tensor = tensor.contiguous()
    nbytes = tensor.numel() * tensor.element_size()
    return (ctypes.c_char * nbytes).from_address(tensor.data_ptr()), nbytes


class DaosHiCacheStorage(HiCacheStorage):
    """SGLang HiCache L3 storage backend over DAOS DFS (``dfs_sys``)."""

    def __init__(
        self,
        storage_config: HiCacheStorageConfig,
        extra_kwargs: Optional[Dict[str, Any]] = None,
        *,
        dfs: Any = None,
    ) -> None:
        super().__init__()
        self.storage_config = storage_config
        merged: Dict[str, Any] = {}
        if storage_config.extra_config:
            merged.update(storage_config.extra_config)
        if extra_kwargs:
            merged.update(extra_kwargs)

        pool = _cfg_value(merged, "pool", "SGLANG_DAOS_POOL")
        container = _cfg_value(merged, "container", "SGLANG_DAOS_CONTAINER")
        if dfs is None and (not pool or not container):
            raise ValueError(
                "DaosHiCacheStorage requires 'pool' and 'container' in "
                "extra_config (or SGLANG_DAOS_POOL / SGLANG_DAOS_CONTAINER)"
            )

        self._pool_name: str = str(pool or "")
        self._cont_name: str = str(container or "")
        self._sys_name: Optional[str] = _cfg_value(
            merged, "sys", "DAOS_SYSTEM", None
        )
        raw_root = str(_cfg_value(merged, "root", "SGLANG_DAOS_ROOT", "/sgl-hicache"))
        if not raw_root.startswith("/"):
            raw_root = "/" + raw_root
        self._root: str = raw_root.rstrip("/") or "/"
        self._workers: int = max(
            1, int(_cfg_value(merged, "workers", "SGLANG_DAOS_WORKERS", 16))
        )
        self._probe_chunks: int = max(
            0, int(_cfg_value(merged, "probe_chunks", "SGLANG_DAOS_PROBE_CHUNKS", 64))
        )
        self._verify_size: bool = _as_bool(
            _cfg_value(merged, "verify_size", "SGLANG_DAOS_VERIFY_SIZE", True), True
        )
        atomic_write = _as_bool(
            _cfg_value(merged, "atomic_write", "SGLANG_DAOS_ATOMIC_WRITE", True), True
        )
        if not atomic_write:
            raise ValueError(
                "DaosHiCacheStorage requires atomic publish; atomic_write=False is not supported"
            )
        self._atomic_write: bool = True
        self.enable_storage_metrics = bool(storage_config.enable_storage_metrics)

        self._is_writer: bool = bool(storage_config.is_storage_writer)
        self.registered_pools: Dict[str, Any] = {}
        self._pool_direct_io: Dict[str, bool] = {}
        self._pool_page_bytes: Dict[str, int] = {}
        self.mem_pool_host: Any = None

        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._workers,
            thread_name_prefix=f"DaosHiCache-{storage_config.tp_rank}",
        )
        self._lock = threading.Lock()
        self._instance_id: str = uuid.uuid4().hex[:16]
        self._tmp_seq = 0
        self._closed = False
        self._stats: Dict[str, Any] = {
            "exists_calls": 0,
            "exists_checked": 0,
            "exists_hits": 0,
            "get_pages": 0,
            "get_misses": 0,
            "get_bytes": 0,
            "get_seconds": 0.0,
            "set_pages": 0,
            "set_skipped": 0,
            "set_bytes": 0,
            "set_seconds": 0.0,
            "errors": 0,
            "by_pool": {},
        }
        self._prefetch_pgs: List[int] = []
        self._prefetch_bandwidth: List[float] = []
        self._backup_pgs: List[int] = []
        self._backup_bandwidth: List[float] = []

        self._owns_dfs = dfs is None
        self._dfs = (
            dfs
            if dfs is not None
            else DfsSys(self._pool_name, self._cont_name, sys=self._sys_name)
        )
        self._ns_dir: str = self._root
        self._ns_dir_obj: Any = None
        self._ns_ready = False

        # Ensure root exists and warm up fabric connections before serving.
        self._dfs.mkdir_p(self._root)
        if self._probe_chunks > 0 and self._owns_dfs:
            self._warm_up()
        atexit.register(self.close)

        logger.info(
            "DaosHiCacheStorage initialized: pool=%s cont=%s sys=%s root=%s "
            "workers=%d writer=%s atomic_write=%s",
            self._pool_name,
            self._cont_name,
            self._sys_name,
            self._root,
            self._workers,
            self._is_writer,
            self._atomic_write,
        )

    def _warm_up(self) -> None:
        probe_path = f"{self._root}/.daos-sgl-probe.{os.getpid()}.{self._instance_id}"
        t0 = time.monotonic()
        try:
            r = warm_up_all_targets(
                self._dfs, probe_path, self._probe_chunks, self._executor
            )
            logger.info(
                "DaosHiCacheStorage warm-up: SX probe %d chunks (%d ok) in %.1f ms",
                r["n"],
                r["ok"],
                r["total_ms"],
            )
        except Exception as e:  # pragma: no cover - best effort
            logger.warning(
                "DaosHiCacheStorage warm-up failed (%s) after %.1f ms",
                e,
                (time.monotonic() - t0) * 1e3,
            )

    # -- namespace & host pool registration -----------------------------------

    def _compute_namespace(self, host_pool: Optional[HostKVCache]) -> str:
        cfg = self.storage_config
        storage_rank = cfg.dcp_rank if cfg.is_rank_replicated else cfg.tp_rank
        fields: List[Any] = [
            _NAMESPACE_FORMAT_VERSION,
            cfg.model_name or "",
            storage_rank,
            cfg.tp_size,
            cfg.pp_rank,
            cfg.pp_size,
            cfg.attn_cp_rank,
            cfg.attn_cp_size,
            cfg.is_mla_model,
            cfg.dcp_size,
            cfg.dcp_rank,
            cfg.tp_lcm_size,
            cfg.should_split_heads,
        ]
        if host_pool is not None:
            fields.extend(
                (
                    getattr(host_pool, "layout", ""),
                    getattr(host_pool, "page_size", 0),
                    str(getattr(host_pool, "dtype", "")),
                    getattr(host_pool, "size_per_token", 0),
                )
            )
        digest = hashlib.sha256("\0".join(str(x) for x in fields).encode()).hexdigest()[
            :24
        ]
        return f"ns-{digest}"

    def _ensure_namespace_dir(self, host_pool: Optional[HostKVCache]) -> None:
        ns = self._compute_namespace(host_pool)
        ns_dir = f"{self._root}/{ns}"
        if self._ns_ready and ns_dir == self._ns_dir:
            return
        self._release_ns_dir_obj()
        self._dfs.mkdir_p(ns_dir)
        self._ns_dir = ns_dir
        if hasattr(self._dfs, "lookup") and hasattr(self._dfs, "move"):
            try:
                self._ns_dir_obj = self._dfs.lookup(ns_dir)
            except Exception as e:
                logger.warning(
                    "DaosHiCacheStorage lookup(%s) failed (%s); atomic publish unavailable",
                    ns_dir,
                    e,
                )
                self._ns_dir_obj = None
        self._ns_ready = True
        logger.info("DaosHiCacheStorage namespace dir: %s", self._ns_dir)

    def _get_ns_dir_obj(self) -> Any:
        dir_obj = self._ns_dir_obj
        if dir_obj is not None:
            return dir_obj
        if not hasattr(self._dfs, "lookup"):
            return None
        ns_dir = self._ns_dir
        try:
            looked = self._dfs.lookup(ns_dir)
        except Exception as e:
            logger.warning(
                "DaosHiCacheStorage lookup(%s) failed (%s)", ns_dir, e
            )
            return None
        with self._lock:
            if self._ns_dir_obj is None and self._ns_dir == ns_dir and not self._closed:
                self._ns_dir_obj = looked
                return looked
            existing = self._ns_dir_obj if self._ns_dir == ns_dir and not self._closed else None
        if hasattr(self._dfs, "release"):
            try:
                self._dfs.release(looked)
            except Exception:
                pass
        return existing

    def _release_ns_dir_obj(self) -> None:
        with self._lock:
            dir_obj = self._ns_dir_obj
            self._ns_dir_obj = None
        if dir_obj is not None and hasattr(self._dfs, "release"):
            try:
                self._dfs.release(dir_obj)
            except Exception:
                pass

    @staticmethod
    def _probe_pool_direct_io(host_pool: Any) -> Tuple[bool, int]:
        layout = getattr(host_pool, "layout", "")
        page_size = l3_page_span(host_pool)
        if layout in _DIRECT_IO_LAYOUTS and hasattr(host_pool, "get_page_buffer_meta"):
            try:
                probe = torch.arange(page_size, dtype=torch.int64)
                meta = host_pool.get_page_buffer_meta(probe)
                if meta is not None:
                    ptrs, sizes = meta
                    if ptrs and len(ptrs) == len(sizes):
                        return True, sum(int(s) for s in sizes)
            except Exception as e:
                logger.debug("Direct I/O probe failed for layout=%s: %s", layout, e)
        # Fallback: inspect flat staging page size
        page_bytes = 0
        if hasattr(host_pool, "get_dummy_flat_data_page"):
            try:
                dummy = host_pool.get_dummy_flat_data_page()
                page_bytes = int(dummy.numel() * dummy.element_size())
            except Exception:
                page_bytes = 0
        return False, page_bytes

    def register_mem_pool_host(self, mem_pool_host: HostKVCache) -> None:
        super().register_mem_pool_host(mem_pool_host)
        self.register_mem_host_pool_v2(mem_pool_host, PoolName.KV)

    def register_mem_host_pool_v2(
        self, host_pool: HostKVCache, host_pool_name: str
    ) -> None:
        name = str(host_pool_name)
        super().register_mem_host_pool_v2(host_pool, name)
        direct, page_bytes = self._probe_pool_direct_io(host_pool)
        self._pool_direct_io[name] = direct
        if page_bytes > 0:
            self._pool_page_bytes[name] = page_bytes
        if name == str(PoolName.KV):
            self.mem_pool_host = host_pool
            self._ensure_namespace_dir(host_pool)
        logger.info(
            "DaosHiCacheStorage registered pool=%s layout=%s direct_io=%s page_bytes=%d",
            name,
            getattr(host_pool, "layout", "?"),
            direct,
            page_bytes,
        )

    def on_host_pools_registered(self) -> None:
        if not self._ns_ready:
            self._ensure_namespace_dir(self.mem_pool_host)

    # -- key/path & low-level DAOS I/O ----------------------------------------

    def _entry_name(self, key: str, pool_name: str = str(PoolName.KV)) -> str:
        safe = _sanitize_key(key)
        if pool_name == str(PoolName.KV):
            return safe
        return f"{safe}.{_sanitize_key(pool_name)}"

    def _entry_path(self, key: str, pool_name: str = str(PoolName.KV)) -> str:
        return f"{self._ns_dir}/{self._entry_name(key, pool_name)}"

    def _next_tmp_name(self, name: str) -> str:
        with self._lock:
            self._tmp_seq += 1
            seq = self._tmp_seq
        return f".tmp.{os.getpid()}.{self._instance_id}.{seq}.{name[:32]}"

    def _open_create_with_retry(self, path: str):
        for attempt in range(_CREATE_RETRY_LIMIT):
            try:
                return self._dfs.open_rdwr_create(path)
            except DaosError as e:
                if e.rc == errno.EINVAL and attempt + 1 < _CREATE_RETRY_LIMIT:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                raise

    def _stat_ok(self, key: str, pool_name: str) -> bool:
        path = self._entry_path(key, pool_name)
        try:
            size = self._dfs.stat_size(path)
        except (DaosError, OSError) as e:
            logger.warning("daos stat failed %s: %s", path, e)
            with self._lock:
                self._stats["errors"] += 1
            return False
        if size is None:
            return False
        expected = self._pool_page_bytes.get(pool_name, 0)
        if self._verify_size and expected > 0 and size != expected:
            return False
        return True

    def _read_segments(
        self, key: str, pool_name: str, segments: Sequence[Tuple[int, int]]
    ) -> Tuple[bool, int]:
        """Read DAOS object straight into (ptr, nbytes) memory segments."""
        path = self._entry_path(key, pool_name)
        total_expected = sum(n for _, n in segments)
        try:
            h = self._dfs.open_rdonly(path)
            try:
                off = 0
                for ptr, n in segments:
                    if n == 0:
                        continue
                    cbuf = (ctypes.c_char * n).from_address(ptr)
                    got = self._dfs.read_obj_into(h, off, n, cbuf)
                    if got != n:
                        logger.warning(
                            "daos short read %s at +%d: %d/%d", path, off, got, n
                        )
                        return False, 0
                    off += n
            finally:
                self._dfs.close_obj(h)
            return True, total_expected
        except DaosError as e:
            if e.rc != errno.ENOENT:
                logger.warning("daos read failed %s: %s", path, e)
                with self._lock:
                    self._stats["errors"] += 1
            return False, 0
        except (OSError, ValueError) as e:
            logger.warning("daos read failed %s: %s", path, e)
            with self._lock:
                self._stats["errors"] += 1
            return False, 0

    def _cleanup_unpublished(self, path: str) -> None:
        try:
            self._dfs.remove(path)
        except Exception as cleanup_err:
            logger.warning("daos cleanup remove failed %s: %s", path, cleanup_err)

    def _write_segments(
        self, key: str, pool_name: str, segments: Sequence[Tuple[int, int]]
    ) -> Tuple[bool, int]:
        """Atomically write (ptr, nbytes) memory segments to a DAOS object.

        Always stages into a unique temporary object and publishes via
        ``dfs_move`` so readers and concurrent writers never observe torn bytes
        or delete a page already published by another writer.

        Returns ``(ok, bytes_written)``; ``bytes_written == 0`` means the
        object was already present with the exact size (idempotent skip).
        """
        if not self._is_writer:
            return True, 0
        name = self._entry_name(key, pool_name)
        final_path = f"{self._ns_dir}/{name}"
        total = sum(n for _, n in segments)
        write_path: Optional[str] = None
        h = None
        created = False
        published = False
        try:
            have = self._dfs.stat_size(final_path)
            if have == total:
                return True, 0

            dir_obj = self._get_ns_dir_obj() if hasattr(self._dfs, "move") else None
            if dir_obj is None:
                logger.warning(
                    "daos atomic publish unavailable for %s; refusing direct overwrite",
                    final_path,
                )
                with self._lock:
                    self._stats["errors"] += 1
                return False, 0

            tmp_name = self._next_tmp_name(name)
            write_path = f"{self._ns_dir}/{tmp_name}"

            h = self._open_create_with_retry(write_path)
            created = True
            off = 0
            for ptr, n in segments:
                if n == 0:
                    continue
                cbuf = (ctypes.c_char * n).from_address(ptr)
                wrote = self._dfs.write_obj_from(h, off, n, cbuf)
                if wrote != n:
                    logger.warning(
                        "daos short write %s at +%d: %d/%d",
                        write_path,
                        off,
                        wrote,
                        n,
                    )
                    return False, 0
                off += n

            handle, h = h, None
            self._dfs.close_obj(handle)

            try:
                self._dfs.move(dir_obj, tmp_name, dir_obj, name)
            except DaosError as e:
                # Another writer may have published the identical page concurrently.
                if e.rc == errno.EEXIST and self._dfs.stat_size(final_path) == total:
                    return True, 0
                raise
            published = True
            return True, total
        except (DaosError, OSError, ValueError) as e:
            logger.warning("daos write failed %s: %s", final_path, e)
            with self._lock:
                self._stats["errors"] += 1
            return False, 0
        finally:
            if h is not None:
                try:
                    self._dfs.close_obj(h)
                except Exception as close_err:
                    logger.warning(
                        "daos cleanup close failed %s: %s", write_path, close_err
                    )
            if created and not published and write_path is not None:
                self._cleanup_unpublished(write_path)

    def _parallel_map(self, fn: Callable, items: Sequence[Any]) -> list:
        if len(items) <= 1 or self._workers <= 1:
            return [fn(x) for x in items]
        return list(self._executor.map(fn, items))

    @staticmethod
    def _pool_page_segments(
        host_pool: Any, host_indices: torch.Tensor, page_count: int
    ) -> Optional[List[List[Tuple[int, int]]]]:
        if page_count == 0:
            return []
        meta = host_pool.get_page_buffer_meta(host_indices)
        if meta is None:
            return None
        ptrs, sizes = meta
        if not ptrs or len(ptrs) != len(sizes) or len(ptrs) % page_count:
            logger.error(
                "DaosHiCacheStorage invalid page buffer meta: %d ptrs for %d pages",
                len(ptrs) if ptrs else 0,
                page_count,
            )
            return None
        per_page = len(ptrs) // page_count
        return [
            [(int(ptrs[i + j]), int(sizes[i + j])) for j in range(per_page)]
            for i in range(0, len(ptrs), per_page)
        ]

    # -- batch transfer helper (shared by v1 and v2) --------------------------

    def _transfer_pages(
        self,
        pool_name: str,
        host_pool: Any,
        keys: List[str],
        host_indices: Optional[torch.Tensor],
        *,
        read: bool,
    ) -> List[bool]:
        if not keys:
            return []
        if not read and not self._is_writer:
            return [True] * len(keys)
        if not self._ns_ready:
            self._ensure_namespace_dir(host_pool)

        page_span = l3_page_span(host_pool)
        expected_idx = len(keys) * page_span
        if host_indices is None or host_indices.numel() != expected_idx:
            logger.error(
                "DaosHiCacheStorage %s indices mismatch for %s: expected %d, got %d",
                "read" if read else "write",
                pool_name,
                expected_idx,
                host_indices.numel() if host_indices is not None else 0,
            )
            return [False] * len(keys)

        t0 = time.monotonic()
        direct = self._pool_direct_io.get(pool_name, False)
        if direct:
            page_segs = self._pool_page_segments(host_pool, host_indices, len(keys))
            if page_segs is None:
                return [False] * len(keys)
            if read:
                outcomes = self._parallel_map(
                    lambda item: self._read_segments(item[0], pool_name, item[1]),
                    list(zip(keys, page_segs)),
                )
            else:
                outcomes = self._parallel_map(
                    lambda item: self._write_segments(item[0], pool_name, item[1]),
                    list(zip(keys, page_segs)),
                )
        else:
            offsets = [
                int(host_indices[i * page_span].item()) for i in range(len(keys))
            ]
            if read:

                def _staged_read(item: Tuple[str, int]) -> Tuple[bool, int]:
                    k, off = item
                    target = host_pool.get_dummy_flat_data_page()
                    cbuf, nbytes = _tensor_as_cbuf(target, writable=True)
                    del cbuf
                    ok, got = self._read_segments(
                        k, pool_name, [(target.data_ptr(), nbytes)]
                    )
                    if not ok:
                        return False, 0
                    host_pool.set_from_flat_data_page(off, target)
                    return True, got

                outcomes = self._parallel_map(_staged_read, list(zip(keys, offsets)))
            else:

                def _staged_write(item: Tuple[str, int]) -> Tuple[bool, int]:
                    k, off = item
                    page = host_pool.get_data_page(off, flat=True)
                    if not page.is_contiguous():
                        page = page.contiguous()
                    nbytes = page.numel() * page.element_size()
                    return self._write_segments(
                        k, pool_name, [(page.data_ptr(), nbytes)]
                    )

                outcomes = self._parallel_map(_staged_write, list(zip(keys, offsets)))

        elapsed = time.monotonic() - t0
        results = [ok for ok, _ in outcomes]
        moved_bytes = sum(nb for ok, nb in outcomes if ok)
        moved_pages = sum(1 for ok, nb in outcomes if ok and nb > 0)
        with self._lock:
            ps = self._stats["by_pool"].setdefault(
                pool_name, {"get_pages": 0, "get_bytes": 0, "set_pages": 0, "set_bytes": 0}
            )
            if read:
                self._stats["get_pages"] += moved_pages
                self._stats["get_misses"] += sum(1 for ok in results if not ok)
                self._stats["get_bytes"] += moved_bytes
                self._stats["get_seconds"] += elapsed
                ps["get_pages"] += moved_pages
                ps["get_bytes"] += moved_bytes
                if self.enable_storage_metrics and moved_pages > 0:
                    self._prefetch_pgs.append(moved_pages)
                    self._prefetch_bandwidth.append(
                        moved_bytes / 1e9 / max(elapsed, 1e-9)
                    )
            else:
                self._stats["set_pages"] += moved_pages
                self._stats["set_skipped"] += sum(
                    1 for ok, nb in outcomes if ok and nb == 0
                )
                self._stats["set_bytes"] += moved_bytes
                self._stats["set_seconds"] += elapsed
                ps["set_pages"] += moved_pages
                ps["set_bytes"] += moved_bytes
                if self.enable_storage_metrics and moved_pages > 0:
                    self._backup_pgs.append(moved_pages)
                    self._backup_bandwidth.append(
                        moved_bytes / 1e9 / max(elapsed, 1e-9)
                    )
        return results

    # -- HiCacheStorage v1 / v2 / generic interface ---------------------------

    def batch_get_v1(
        self,
        keys: List[str],
        host_indices: torch.Tensor,
        extra_info: Optional[HiCacheStorageExtraInfo] = None,
    ) -> List[bool]:
        return self._transfer_pages(
            str(PoolName.KV), self.mem_pool_host, keys, host_indices, read=True
        )

    def batch_set_v1(
        self,
        keys: List[str],
        host_indices: torch.Tensor,
        extra_info: Optional[HiCacheStorageExtraInfo] = None,
    ) -> List[bool]:
        return self._transfer_pages(
            str(PoolName.KV), self.mem_pool_host, keys, host_indices, read=False
        )

    def exists(self, key: str) -> bool:
        if not self._ns_ready:
            self._ensure_namespace_dir(self.mem_pool_host)
        ok = self._stat_ok(key, str(PoolName.KV))
        with self._lock:
            self._stats["exists_calls"] += 1
            self._stats["exists_checked"] += 1
            if ok:
                self._stats["exists_hits"] += 1
        return ok

    def batch_exists(
        self, keys: List[str], extra_info: Optional[HiCacheStorageExtraInfo] = None
    ) -> int:
        if not keys:
            return 0
        if not self._ns_ready:
            self._ensure_namespace_dir(self.mem_pool_host)

        kv_pool = str(PoolName.KV)
        hit = 0
        checked = 0
        for start in range(0, len(keys), _EXISTS_CHUNK):
            chunk = keys[start : start + _EXISTS_CHUNK]
            flags = self._parallel_map(lambda k: self._stat_ok(k, kv_pool), chunk)
            checked += len(chunk)
            for ok in flags:
                if not ok:
                    with self._lock:
                        self._stats["exists_calls"] += 1
                        self._stats["exists_checked"] += checked
                        self._stats["exists_hits"] += hit
                    return hit
                hit += 1
        with self._lock:
            self._stats["exists_calls"] += 1
            self._stats["exists_checked"] += checked
            self._stats["exists_hits"] += hit
        return hit

    def batch_exists_v2(
        self,
        keys: List[str],
        pool_transfers: Optional[List[PoolTransfer]] = None,
        extra_info: Optional[HiCacheStorageExtraInfo] = None,
    ) -> PoolTransferResult:
        kv_pages = self.batch_exists(keys, extra_info)
        if kv_pages == 0:
            return PoolTransferResult.empty()

        hit_count: Dict[str, int] = {str(PoolName.KV): kv_pages}
        restorable = list(range(1, kv_pages + 1))

        for transfer in pool_transfers or []:
            if not restorable:
                break
            pname = str(transfer.name)
            present = self._parallel_map(
                lambda k: self._stat_ok(k, pname), keys[:kv_pages]
            )
            if transfer.hit_policy == PoolHitPolicy.ALL_PAGES:
                boundary = next(
                    (i for i, ok in enumerate(present) if not ok), kv_pages
                )
                pool_restorable = set(range(1, boundary + 1))
            elif transfer.hit_policy == PoolHitPolicy.TRAILING_PAGES:
                trailing = max(1, len(transfer.keys) if transfer.keys else 1)
                pool_restorable = set()
                for prefix_len in range(1, kv_pages + 1):
                    if all(present[max(0, prefix_len - trailing) : prefix_len]):
                        pool_restorable.add(prefix_len)
                boundary = max(pool_restorable, default=0)
            else:
                raise ValueError(f"Unsupported pool hit policy: {transfer.hit_policy}")
            if boundary:
                hit_count[pname] = boundary
            restorable = [p for p in restorable if p in pool_restorable]

        final_pages = restorable[-1] if restorable else 0
        return PoolTransferResult(final_pages, hit_count, restorable)

    def batch_get_v2(
        self,
        transfers: List[PoolTransfer],
        extra_info: Optional[HiCacheStorageExtraInfo] = None,
    ) -> Dict[str, List[bool]]:
        out: Dict[str, List[bool]] = {}
        for tr in transfers:
            pname = str(tr.name)
            host_pool = self.registered_pools[pname]
            out[pname] = self._transfer_pages(
                pname, host_pool, tr.keys or [], tr.host_indices, read=True
            )
        return out

    def batch_set_v2(
        self,
        transfers: List[PoolTransfer],
        extra_info: Optional[HiCacheStorageExtraInfo] = None,
    ) -> Dict[str, List[bool]]:
        out: Dict[str, List[bool]] = {}
        for tr in transfers:
            pname = str(tr.name)
            host_pool = self.registered_pools[pname]
            out[pname] = self._transfer_pages(
                pname, host_pool, tr.keys or [], tr.host_indices, read=False
            )
        return out

    def get(
        self,
        key: str,
        target_location: Optional[Any] = None,
        target_sizes: Optional[Any] = None,
    ) -> Optional[torch.Tensor]:
        if target_location is None:
            return None
        if not self._ns_ready:
            self._ensure_namespace_dir(self.mem_pool_host)
        cbuf, nbytes = _tensor_as_cbuf(target_location, writable=True)
        del cbuf
        ok, _ = self._read_segments(
            key, str(PoolName.KV), [(target_location.data_ptr(), nbytes)]
        )
        return target_location if ok else None

    def batch_get(
        self,
        keys: List[str],
        target_locations: Optional[Any] = None,
        target_sizes: Optional[Any] = None,
    ) -> List[Optional[torch.Tensor]]:
        if not keys or target_locations is None:
            return []
        return self._parallel_map(
            lambda item: self.get(item[0], item[1]), list(zip(keys, target_locations))
        )

    def set(
        self,
        key: str,
        value: Optional[Any] = None,
        target_location: Optional[Any] = None,
        target_sizes: Optional[Any] = None,
    ) -> bool:
        if value is None:
            return False
        if not self._ns_ready:
            self._ensure_namespace_dir(self.mem_pool_host)
        if not value.is_contiguous():
            value = value.contiguous()
        nbytes = value.numel() * value.element_size()
        ok, _ = self._write_segments(
            key, str(PoolName.KV), [(value.data_ptr(), nbytes)]
        )
        return ok

    def batch_set(
        self,
        keys: List[str],
        values: Optional[Any] = None,
        target_locations: Optional[Any] = None,
        target_sizes: Optional[Any] = None,
    ) -> bool:
        if not keys or values is None:
            return True
        res = self._parallel_map(
            lambda item: self.set(item[0], item[1]), list(zip(keys, values))
        )
        return all(res)

    def clear(self) -> None:
        if not self._ns_ready:
            return
        removed = 0
        try:
            names = list(self._dfs.iterdir(self._ns_dir))
            for name in names:
                if self._dfs.remove(f"{self._ns_dir}/{name}"):
                    removed += 1
            logger.info("DaosHiCacheStorage cleared %d objects in %s", removed, self._ns_dir)
        except Exception as e:
            logger.warning("DaosHiCacheStorage clear(%s) failed: %s", self._ns_dir, e)

    def report_stats(self) -> Dict[str, Any]:
        with self._lock:
            st = dict(self._stats)
            st["by_pool"] = {k: dict(v) for k, v in self._stats["by_pool"].items()}
        if st["get_seconds"] > 0:
            st["get_gbps"] = round(st["get_bytes"] / 1e9 / st["get_seconds"], 3)
        if st["set_seconds"] > 0:
            st["set_gbps"] = round(st["set_bytes"] / 1e9 / st["set_seconds"], 3)
        st["namespace"] = self._ns_dir
        return st

    def get_stats(self):
        if not self.enable_storage_metrics:
            return None
        try:
            from sglang.srt.observability.metrics_collector import StorageMetrics
        except ImportError:
            return None
        with self._lock:
            metrics = StorageMetrics(
                prefetch_pgs=self._prefetch_pgs,
                backup_pgs=self._backup_pgs,
                prefetch_bandwidth=self._prefetch_bandwidth,
                backup_bandwidth=self._backup_bandwidth,
            )
            self._prefetch_pgs = []
            self._backup_pgs = []
            self._prefetch_bandwidth = []
            self._backup_bandwidth = []
        return metrics

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        logger.info("DaosHiCacheStorage closing stats=%s", self.report_stats())
        self._executor.shutdown(wait=True)
        self._release_ns_dir_obj()
        if self._owns_dfs:
            try:
                self._dfs.close()
            except Exception:
                logger.exception("DaosHiCacheStorage dfs.close() failed")
