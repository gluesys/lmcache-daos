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
  (:mod:`lmcache_daos.dfs_binding`) and, when ``rank_guard`` is enabled, the
  guarded S1 bucket object store (:mod:`lmcache_daos.rank_guard` /
  :mod:`lmcache_daos.mp.guarded_kv`) for non-POSIX ``rd_fac=0`` pools.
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
import math
import os
import struct
import threading
import time
import uuid
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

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
from .mp.guarded_kv import GuardedKV
from .rank_guard import (
    CLOSED,
    DEADLINE,
    FULL,
    NOT_READY,
    SKIPPED,
    UNREACHABLE,
    Breaker,
    CapacityIndex,
    S1BucketStore,
    S3FifoIndex,
)

if TYPE_CHECKING:
    from sglang.srt.mem_cache.pool_host import HostKVCache

logger = logging.getLogger(__name__)

_NAMESPACE_FORMAT_VERSION = 1
_DIRECT_IO_LAYOUTS = ("page_first", "page_first_direct")
_EXISTS_CHUNK = 32
_CREATE_RETRY_LIMIT = 3
_CLOCK_SKEW_S = 2.0
_TRASH_DIR_NAME = ".trash"
_GUARDED_DKEY_MAGIC = b"SGH1"
_GUARDED_DKEY_LEN = 48  # 4B magic + 12B ns_tag + 8B epoch + 24B name_hash
_EPOCH_COMMIT_STRUCT = struct.Struct("<Q")  # committed_epoch
_EPOCH_COMMIT_LEN = _EPOCH_COMMIT_STRUCT.size
# <epoch_path>.prep layout:
#   header (32B: <QQQQ): (prepared_epoch, attempt_id, committed_floor, overflow_chunks)
#   body   (16B * K: <QQ): up to _EPOCH_PREP_MAX_PENDING inline un-aborted prior
#                          (pending_epoch, pending_attempt_id) entries; any
#                          additional entries spill to immutable attempt-scoped
#                          chunk keys <epoch_path>.pend.<attempt_id>.<chunk_idx>.
# Separating confirmed committed_floor from attempt-identified pending prepares
# guarantees an aborted prepare never masks a confirmed commit on an unreachable
# rank, while still allowing a definitively aborted Phase-2 attempt to unblock
# healthy ranks once its persistent ABORT tombstone is recorded and never
# blocking clear() even past the inline pending limit.
_EPOCH_PREP_LEGACY_HDR_STRUCT = struct.Struct("<QQQ")
_EPOCH_PREP_LEGACY_HDR_LEN = _EPOCH_PREP_LEGACY_HDR_STRUCT.size
_EPOCH_PREP_HDR_STRUCT = struct.Struct("<QQQQ")
_EPOCH_PREP_HDR_LEN = _EPOCH_PREP_HDR_STRUCT.size
_EPOCH_PREP_ITEM_STRUCT = struct.Struct("<QQ")
_EPOCH_PREP_ITEM_LEN = _EPOCH_PREP_ITEM_STRUCT.size
_EPOCH_PREP_MAX_PENDING = 128
_EPOCH_PREP_MAX_LEN = (
    _EPOCH_PREP_HDR_LEN + _EPOCH_PREP_MAX_PENDING * _EPOCH_PREP_ITEM_LEN
)
_EPOCH_OVERFLOW_MAX_LEN = _EPOCH_PREP_MAX_PENDING * _EPOCH_PREP_ITEM_LEN
_EPOCH_ABORT_MARKER = b"A"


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


def _as_nonneg_float(val: Any, name: str, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"DaosHiCacheStorage '{name}' must be a number, not bool")
    try:
        out = float(val)
    except (TypeError, ValueError) as e:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be a number: {val!r}") from e
    if not math.isfinite(out) or out < 0.0:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be finite and >= 0")
    return out


def _as_nonneg_int(val: Any, name: str, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"DaosHiCacheStorage '{name}' must be an integer, not bool")
    try:
        out = int(val)
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"DaosHiCacheStorage '{name}' must be an integer: {val!r}"
        ) from e
    if out < 0:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be >= 0")
    return out


def _as_pos_int(val: Any, name: str, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, (bool, float)):
        raise ValueError(f"DaosHiCacheStorage '{name}' must be an integer")
    try:
        out = int(val)
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"DaosHiCacheStorage '{name}' must be an integer: {val!r}"
        ) from e
    if out <= 0:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be > 0")
    return out


def _as_pos_float(val: Any, name: str, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"DaosHiCacheStorage '{name}' must be a number, not bool")
    try:
        out = float(val)
    except (TypeError, ValueError) as e:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be a number: {val!r}") from e
    if not math.isfinite(out) or out <= 0.0:
        raise ValueError(f"DaosHiCacheStorage '{name}' must be finite and > 0")
    return out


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
        clock: Optional[Callable[[], float]] = None,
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

        max_cap_bytes = _as_nonneg_int(
            _cfg_value(
                merged, "max_capacity_bytes", "SGLANG_DAOS_MAX_CAPACITY_BYTES", None
            ),
            "max_capacity_bytes",
            0,
        )
        max_cap_gb = _as_nonneg_float(
            _cfg_value(merged, "max_capacity_gb", "SGLANG_DAOS_MAX_CAPACITY_GB", None),
            "max_capacity_gb",
            0.0,
        )
        if max_cap_bytes <= 0 and max_cap_gb > 0.0:
            max_cap_bytes = int(max_cap_gb * (1 << 30))
        self._max_capacity_bytes: int = max_cap_bytes

        eviction_policy = str(
            _cfg_value(
                merged, "eviction_policy", "SGLANG_DAOS_EVICTION_POLICY", "s3fifo"
            )
        ).strip().lower()
        if eviction_policy not in ("s3fifo", "lru"):
            raise ValueError(
                f"DaosHiCacheStorage unsupported eviction_policy: {eviction_policy!r} "
                "(expected 's3fifo' or 'lru')"
            )
        self._eviction_policy: str = eviction_policy

        low_water = _as_nonneg_float(
            _cfg_value(
                merged, "eviction_low_water", "SGLANG_DAOS_EVICTION_LOW_WATER", None
            ),
            "eviction_low_water",
            0.9,
        )
        if not (0.0 < low_water < 1.0):
            raise ValueError(
                "DaosHiCacheStorage 'eviction_low_water' must be strictly between 0 and 1"
            )
        self._eviction_low_water: float = low_water

        self._delete_grace_s: float = _as_nonneg_float(
            _cfg_value(merged, "delete_grace_s", "SGLANG_DAOS_DELETE_GRACE_S", None),
            "delete_grace_s",
            10.0,
        )
        self._scan_on_start: bool = _as_bool(
            _cfg_value(merged, "scan_on_start", "SGLANG_DAOS_SCAN_ON_START", True),
            True,
        )
        self._rank_guard: bool = _as_bool(
            _cfg_value(merged, "rank_guard", "SGLANG_DAOS_RANK_GUARD", False), False
        )
        guard_buckets = _as_pos_int(
            _cfg_value(merged, "guard_buckets", "SGLANG_DAOS_GUARD_BUCKETS", None),
            "guard_buckets",
            64,
        )
        guard_deadline = _as_pos_float(
            _cfg_value(merged, "guard_deadline", "SGLANG_DAOS_GUARD_DEADLINE", None),
            "guard_deadline",
            0.5,
        )
        guard_write_deadline = _as_pos_float(
            _cfg_value(
                merged,
                "guard_write_deadline",
                "SGLANG_DAOS_GUARD_WRITE_DEADLINE",
                None,
            ),
            "guard_write_deadline",
            10.0,
        )
        guard_min_bw = _as_pos_float(
            _cfg_value(merged, "guard_min_bw", "SGLANG_DAOS_GUARD_MIN_BW", None),
            "guard_min_bw",
            50e6,
        )
        guard_max_open = _as_pos_float(
            _cfg_value(merged, "guard_max_open", "SGLANG_DAOS_GUARD_MAX_OPEN", None),
            "guard_max_open",
            60.0,
        )
        if "guard_oclass" in merged and merged["guard_oclass"] is not None:
            raw_oclass = merged["guard_oclass"]
        else:
            raw_oclass = _cfg_value(
                merged, "guard_oclass", "SGLANG_DAOS_GUARD_OCLASS", "S1"
            )
        if not isinstance(raw_oclass, str) or not raw_oclass.strip():
            raise ValueError(
                "DaosHiCacheStorage 'guard_oclass' must be a non-empty string"
            )
        guard_oclass = raw_oclass.strip()
        guard_relocate = _as_bool(
            _cfg_value(merged, "guard_relocate", "SGLANG_DAOS_GUARD_RELOCATE", False),
            False,
        )
        raw_relocate_budget = _cfg_value(
            merged,
            "guard_relocate_budget_gb",
            "SGLANG_DAOS_GUARD_RELOCATE_BUDGET_GB",
            None,
        )
        guard_relocate_budget_gb: Optional[float] = (
            _as_nonneg_float(raw_relocate_budget, "guard_relocate_budget_gb", 0.0)
            if raw_relocate_budget is not None
            else None
        )
        guard_space_poll = _as_nonneg_float(
            _cfg_value(
                merged, "guard_space_poll", "SGLANG_DAOS_GUARD_SPACE_POLL", None
            ),
            "guard_space_poll",
            10.0,
        )
        guard_admit_new_at = _as_nonneg_float(
            _cfg_value(
                merged, "guard_admit_new_at", "SGLANG_DAOS_GUARD_ADMIT_NEW_AT", None
            ),
            "guard_admit_new_at",
            0.15,
        )
        if guard_admit_new_at >= 1.0:
            raise ValueError(
                "DaosHiCacheStorage 'guard_admit_new_at' must be in [0, 1)"
            )
        guard_admit_all_at = _as_nonneg_float(
            _cfg_value(
                merged, "guard_admit_all_at", "SGLANG_DAOS_GUARD_ADMIT_ALL_AT", None
            ),
            "guard_admit_all_at",
            0.05,
        )
        if guard_admit_all_at >= 1.0:
            raise ValueError(
                "DaosHiCacheStorage 'guard_admit_all_at' must be in [0, 1)"
            )
        guard_punch_hold = _as_bool(
            _cfg_value(
                merged, "guard_punch_hold", "SGLANG_DAOS_GUARD_PUNCH_HOLD", True
            ),
            True,
        )
        guard_bounce_max_gb = _as_nonneg_float(
            _cfg_value(
                merged,
                "guard_bounce_max_gb",
                "SGLANG_DAOS_GUARD_BOUNCE_MAX_GB",
                None,
            ),
            "guard_bounce_max_gb",
            4.0,
        )
        if self._rank_guard and dfs is not None:
            if not (
                callable(getattr(dfs, "write_segments", None))
                and callable(getattr(dfs, "read_segments", None))
            ):
                raise TypeError(
                    "DaosHiCacheStorage with rank_guard=True requires a "
                    "GuardedKV-compatible backend providing write_segments() and "
                    "read_segments()"
                )
        self._use_guarded_kv: bool = bool(
            self._rank_guard or isinstance(dfs, GuardedKV)
        )
        self._is_writer: bool = bool(storage_config.is_storage_writer)
        if self._use_guarded_kv:
            if self._delete_grace_s > 0.0:
                logger.warning(
                    "DaosHiCacheStorage: delete_grace_s is not applied with rank_guard"
                )
                self._delete_grace_s = 0.0
            if self._scan_on_start:
                if self._max_capacity_bytes > 0 and self._is_writer:
                    logger.warning(
                        "DaosHiCacheStorage: scan_on_start is not applied with rank_guard"
                    )
                self._scan_on_start = False

        self._clock: Callable[[], float] = clock or time.time

        self.registered_pools: Dict[str, Any] = {}
        self._pool_direct_io: Dict[str, bool] = {}
        self._pool_page_bytes: Dict[str, int] = {}
        self.mem_pool_host: Any = None

        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._workers,
            thread_name_prefix=f"DaosHiCache-{storage_config.tp_rank}",
        )
        self._lock = threading.Lock()
        self._key_cond = threading.Condition(self._lock)
        self._evict_lock = threading.Lock()
        self._reap_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._evict_wake = threading.Event()
        self._scan_done_event = threading.Event()
        self._instance_id: str = uuid.uuid4().hex[:16]
        self._tmp_seq = 0
        self._trash_seq = 0
        self._closed = False

        self._cap_index: Optional[Any] = None
        if self._max_capacity_bytes > 0 and self._is_writer:
            idx_cls = CapacityIndex if self._eviction_policy == "lru" else S3FifoIndex
            self._cap_index = idx_cls(
                self._max_capacity_bytes, low_water=self._eviction_low_water
            )
        if self._cap_index is None or not self._scan_on_start:
            self._scan_done_event.set()
        self._tracked_sizes: Dict[str, int] = {}
        self._known_keys: Set[str] = set()
        self._inflight: Dict[Tuple[int, str], int] = {}
        self._evicting: Set[Tuple[int, str]] = set()
        self._ns_gen: int = 0
        self._scan_active = False
        self._scan_touched: Set[str] = set()
        self._active_bg_workers = 0
        self._close_wait_done = False
        self._resources_released = False
        self._close_join_timeout_s: float = 5.0
        self._bg_threads: List[threading.Thread] = []
        self._scan_thread: Optional[threading.Thread] = None
        self._evict_thread: Optional[threading.Thread] = None
        self._reap_thread: Optional[threading.Thread] = None
        self._reclaim_thread: Optional[threading.Thread] = None
        self._reclaim_started = False
        self._stale_epoch_reclaim_pending = False
        self._epoch_repair_pending = False
        self._confirmed_aborts: Dict[Tuple[str, int, int], Set[int]] = {}
        self._pending_commit_zombies: int = 0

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
            "evicted_objects": 0,
            "evicted_bytes": 0,
            "evict_trashed": 0,
            "evict_reaped": 0,
            "guard_dropped": 0,
            "guard_reclaimed_objects": 0,
            "scan_objects": 0,
            "scan_bytes": 0,
            "scan_done": self._cap_index is None or not self._scan_on_start,
            "errors": 0,
            "by_pool": {},
        }
        self._prefetch_pgs: List[int] = []
        self._prefetch_bandwidth: List[float] = []
        self._backup_pgs: List[int] = []
        self._backup_bandwidth: List[float] = []

        self._owns_dfs = dfs is None
        if dfs is not None:
            self._dfs = dfs
        elif self._rank_guard:
            rg_log = logging.getLogger("lmcache_daos.rank_guard")
            if not rg_log.handlers and logger.handlers:
                for h in logger.handlers:
                    rg_log.addHandler(h)
                rg_log.setLevel(logging.INFO)
                rg_log.propagate = False
            relocate_budget = (
                int(guard_relocate_budget_gb * (1 << 30)) or None
                if guard_relocate_budget_gb is not None
                else (self._max_capacity_bytes // 4 or None)
            )
            store = S1BucketStore(
                self._pool_name,
                self._cont_name,
                sys=self._sys_name,
                nbuckets=guard_buckets,
                deadline=guard_deadline,
                write_deadline=guard_write_deadline,
                min_bw=guard_min_bw,
                oclass=guard_oclass,
                relocate=guard_relocate,
                relocate_budget=relocate_budget,
                space_poll=guard_space_poll,
                admit_new_at=guard_admit_new_at,
                admit_all_at=guard_admit_all_at,
                punch_hold=guard_punch_hold,
                breaker=Breaker(max_open_secs=guard_max_open),
            )
            self._dfs = GuardedKV(
                store, bounce_max_bytes=int(guard_bounce_max_gb * (1 << 30))
            )
        else:
            self._dfs = DfsSys(self._pool_name, self._cont_name, sys=self._sys_name)
        self._ns_base: str = ""
        self._ns_tag: bytes = b""
        self._ns_epoch: int = 0
        self._ns_epoch_path: str = ""
        self._ns_epoch_loaded: bool = not self._use_guarded_kv
        self._ns_dir: str = self._root
        self._ns_dir_obj: Any = None
        self._trash_dir: str = ""
        self._trash_dir_obj: Any = None
        self._ns_ready = False

        # Ensure root exists and warm up fabric connections before serving.
        self._dfs.mkdir_p(self._root)
        if self._probe_chunks > 0 and self._owns_dfs and not self._use_guarded_kv:
            self._warm_up()
        atexit.register(self.close)

        logger.info(
            "DaosHiCacheStorage initialized: pool=%s cont=%s sys=%s root=%s "
            "workers=%d writer=%s rank_guard=%s atomic_write=%s "
            "max_capacity_bytes=%d eviction=%s delete_grace_s=%.1f",
            self._pool_name,
            self._cont_name,
            self._sys_name,
            self._root,
            self._workers,
            self._is_writer,
            self._use_guarded_kv,
            self._atomic_write,
            self._max_capacity_bytes,
            self._eviction_policy if self._cap_index is not None else "none",
            self._delete_grace_s,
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

    def _guarded_epoch_path(self, ns: str) -> str:
        return f"{self._root}/.ns_epoch.{ns}"

    @staticmethod
    def _guarded_prep_path(epoch_path: str) -> str:
        return f"{epoch_path}.prep"

    @staticmethod
    def _guarded_abort_path(epoch_path: str, epoch: int, attempt_id: int) -> str:
        return f"{epoch_path}.abort.{int(epoch)}.{int(attempt_id):016x}"

    @staticmethod
    def _guarded_pending_chunk_path(
        epoch_path: str, attempt_id: int, chunk_idx: int
    ) -> str:
        return f"{epoch_path}.pend.{int(attempt_id):016x}.{int(chunk_idx)}"

    @staticmethod
    def _pack_guarded_prep(
        prepared_epoch: int,
        attempt_id: int,
        committed_floor: int,
        pending: Sequence[Tuple[int, int]] = (),
        *,
        overflow_chunks: int = 0,
    ) -> bytes:
        parts = [
            _EPOCH_PREP_HDR_STRUCT.pack(
                prepared_epoch, attempt_id, committed_floor, overflow_chunks
            )
        ]
        for ep, aid in pending:
            parts.append(_EPOCH_PREP_ITEM_STRUCT.pack(ep, aid))
        return b"".join(parts)

    @staticmethod
    def _unpack_guarded_prep(
        raw: Optional[bytes],
    ) -> Tuple[bool, int, int, int, int, List[Tuple[int, int]]]:
        if raw is None:
            return True, 0, 0, 0, 0, []
        n = len(raw)
        if n < _EPOCH_PREP_LEGACY_HDR_LEN:
            return False, 0, 0, 0, 0, []
        if (
            n >= _EPOCH_PREP_HDR_LEN
            and (n - _EPOCH_PREP_HDR_LEN) % _EPOCH_PREP_ITEM_LEN == 0
        ):
            p, aid, cfloor, overflow_chunks = _EPOCH_PREP_HDR_STRUCT.unpack_from(raw, 0)
            off = _EPOCH_PREP_HDR_LEN
        elif (n - _EPOCH_PREP_LEGACY_HDR_LEN) % _EPOCH_PREP_ITEM_LEN == 0:
            p, aid, cfloor = _EPOCH_PREP_LEGACY_HDR_STRUCT.unpack_from(raw, 0)
            overflow_chunks = 0
            off = _EPOCH_PREP_LEGACY_HDR_LEN
        else:
            return False, 0, 0, 0, 0, []
        pending: List[Tuple[int, int]] = []
        while off < n:
            pe, paid = _EPOCH_PREP_ITEM_STRUCT.unpack_from(raw, off)
            if pe > 0:
                pending.append((pe, paid))
            off += _EPOCH_PREP_ITEM_LEN
        return True, p, aid, cfloor, overflow_chunks, pending

    @staticmethod
    def _guarded_dir_for_epoch(ns_base: str, epoch: int) -> str:
        return ns_base if epoch <= 0 else f"{ns_base}/e{epoch}"

    @staticmethod
    def _ns_tag_for(ns_base: str) -> bytes:
        return hashlib.sha256(ns_base.encode()).digest()[:12]

    @staticmethod
    def _guarded_entry_dkey(ns_tag: bytes, epoch: int, name: str) -> bytes:
        return (
            _GUARDED_DKEY_MAGIC
            + ns_tag
            + int(epoch).to_bytes(8, "big")
            + hashlib.sha256(name.encode()).digest()[:24]
        )

    @staticmethod
    def _parse_guarded_dkey(dkey: bytes) -> Optional[Tuple[bytes, int]]:
        if len(dkey) != _GUARDED_DKEY_LEN or dkey[:4] != _GUARDED_DKEY_MAGIC:
            return None
        return dkey[4:16], int.from_bytes(dkey[16:24], "big")

    def _guarded_rank_buckets(self) -> List[int]:
        """Return one deterministic representative bucket per distinct rank."""
        store = self._guarded_store()
        if store is None:
            return []
        placement = getattr(store, "placement", None)
        nbuckets = getattr(store, "nbuckets", 0)
        if placement is None or nbuckets <= 0:
            return []
        seen_ranks: Set[int] = set()
        buckets: List[int] = []
        for b in range(nbuckets):
            r = placement.rank(b)
            if r not in seen_ranks:
                seen_ranks.add(r)
                buckets.append(b)
        return buckets

    def _guarded_any_rank_down(self, buckets: Sequence[int]) -> bool:
        store = self._guarded_store()
        if store is None:
            return False
        breaker = getattr(store, "breaker", None)
        placement = getattr(store, "placement", None)
        if breaker is None or placement is None:
            return False
        return any(breaker.state(placement.rank(b)) != CLOSED for b in buckets)

    @staticmethod
    def _is_definitive_non_commit_rc(rc: Any) -> bool:
        """Return True only when ``rc`` proves no write can land now or later."""
        if rc in (SKIPPED, NOT_READY, FULL):
            return True
        return isinstance(rc, int) and not isinstance(rc, bool) and rc < 0 and rc not in UNREACHABLE

    def _queue_confirmed_abort(
        self, epoch_path: str, epoch: int, attempt_id: int
    ) -> None:
        """Record a non-blocking confirmed abort (safe to call from poller)."""
        with self._lock:
            if self._closed:
                return
            self._confirmed_aborts.setdefault((epoch_path, epoch, attempt_id), set())
            self._epoch_repair_pending = True
        self._evict_wake.set()

    def _persist_confirmed_abort(
        self,
        epoch_path: str,
        epoch: int,
        attempt_id: int,
        buckets: Sequence[int],
    ) -> bool:
        """Write an immutable abort tombstone across ``buckets``; queue failures."""
        put_bytes = getattr(self._dfs, "put_bytes", None)
        if not callable(put_bytes) or not buckets:
            return True
        ab_path = self._guarded_abort_path(epoch_path, epoch, attempt_id)
        remaining: Set[int] = set()
        for b in buckets:
            try:
                ok = bool(put_bytes(ab_path, _EPOCH_ABORT_MARKER, bucket=b))
            except (DaosError, OSError, ValueError, RuntimeError) as e:
                logger.warning("daos epoch abort write failed %s: %s", ab_path, e)
                with self._lock:
                    self._stats["errors"] += 1
                ok = False
            if not ok:
                remaining.add(b)
        if remaining:
            with self._lock:
                if not self._closed:
                    prev = self._confirmed_aborts.get((epoch_path, epoch, attempt_id))
                    if prev is None:
                        self._confirmed_aborts[(epoch_path, epoch, attempt_id)] = (
                            remaining
                        )
                    elif prev:
                        prev.update(remaining)
                    self._epoch_repair_pending = True
            self._evict_wake.set()
            return False
        return True

    def _flush_confirmed_aborts(self) -> bool:
        """Flush queued confirmed Phase-2 abort tombstones to DAOS."""
        with self._lock:
            if not self._confirmed_aborts:
                return True
            snapshot = [
                (k, set(v)) for k, v in self._confirmed_aborts.items()
            ]
        put_bytes = getattr(self._dfs, "put_bytes", None)
        all_buckets = self._guarded_rank_buckets()
        if not callable(put_bytes) or not all_buckets:
            return False
        all_done = True
        for (ep_path, ep, aid), pending_b in snapshot:
            targets = sorted(pending_b) if pending_b else list(all_buckets)
            ab_path = self._guarded_abort_path(ep_path, ep, aid)
            failed: Set[int] = set()
            for b in targets:
                if self._closed or self._stop_event.is_set():
                    return False
                try:
                    ok = bool(put_bytes(ab_path, _EPOCH_ABORT_MARKER, bucket=b))
                except (DaosError, OSError, ValueError, RuntimeError) as e:
                    logger.warning("daos epoch abort flush failed %s: %s", ab_path, e)
                    with self._lock:
                        self._stats["errors"] += 1
                    ok = False
                if not ok:
                    failed.add(b)
            with self._lock:
                if not failed:
                    self._confirmed_aborts.pop((ep_path, ep, aid), None)
                else:
                    self._confirmed_aborts[(ep_path, ep, aid)] = failed
                    all_done = False
        return all_done

    def _read_guarded_epoch_state(
        self, epoch_path: str, *, require_all: bool = False
    ) -> Tuple[bool, int, int, bool, int, Tuple[Tuple[int, int], ...]]:
        """Read 2-phase epoch state across rank replicas.

        Committed epochs live at ``epoch_path`` (8B), Phase-1 prepares live at
        ``<epoch_path>.prep`` (24B header ``(prepared_epoch, attempt_id,
        committed_floor)`` plus 16B ``(pending_epoch, pending_attempt_id)``
        entries for any prior un-aborted attempts), and confirmed aborts write
        an immutable per-attempt tombstone at
        ``<epoch_path>.abort.<epoch>.<attempt_id>``.

        Separating ``committed_floor`` from attempt-identified pending prepares
        guarantees that:
        * neither a delayed PREPARE nor a delayed ABORT can overwrite a newer
          committed epoch from another instance,
        * an aborted subsequent PREPARE on a lagging replica can never mask a
          confirmed commit on an unreachable rank, and
        * an uncommitted Phase-2 attempt whose persistent abort outcome is later
          confirmed can unblock healthy ranks without forcing an epoch bump.

        Returns ``(ok, committed_epoch, max_prepared, needs_repair,
        committed_floor, pending_attempts)``.
        """
        store = self._guarded_store()
        ready = getattr(store, "ready", None) if store is not None else None
        if ready is not None and not ready.is_set():
            return False, 0, 0, False, 0, ()
        prep_path = self._guarded_prep_path(epoch_path)
        try:
            get_bytes = getattr(self._dfs, "get_bytes", None)
            buckets = self._guarded_rank_buckets()
            if (
                callable(get_bytes)
                and buckets
                and callable(getattr(store, "fetch_bucket", None))
            ):
                answered = 0
                max_c = 0
                max_p = 0
                max_cfloor = 0
                min_c: Optional[int] = None
                answering_buckets: List[int] = []
                attempt_buckets: Dict[Tuple[int, int], List[int]] = {}
                for b in buckets:
                    ok_c, raw_c = get_bytes(epoch_path, _EPOCH_COMMIT_LEN, bucket=b)
                    if not ok_c:
                        continue
                    ok_p, raw_p = get_bytes(
                        prep_path,
                        _EPOCH_PREP_LEGACY_HDR_LEN,
                        max_bytes=_EPOCH_PREP_MAX_LEN,
                        bucket=b,
                    )
                    if not ok_p:
                        continue
                    c = 0 if raw_c is None else _EPOCH_COMMIT_STRUCT.unpack(raw_c)[0]
                    valid_p, p, aid, cfloor, overflow_chunks, pend = (
                        self._unpack_guarded_prep(raw_p)
                    )
                    if not valid_p:
                        continue
                    if overflow_chunks > 0 and c < p:
                        ov_ok = True
                        for chunk_idx in range(1, overflow_chunks + 1):
                            ov_path = self._guarded_pending_chunk_path(
                                epoch_path, aid, chunk_idx
                            )
                            ok_ov, raw_ov = get_bytes(
                                ov_path,
                                _EPOCH_PREP_ITEM_LEN,
                                max_bytes=_EPOCH_OVERFLOW_MAX_LEN,
                                bucket=b,
                            )
                            if (
                                not ok_ov
                                or raw_ov is None
                                or len(raw_ov) % _EPOCH_PREP_ITEM_LEN != 0
                            ):
                                ov_ok = False
                                break
                            off = 0
                            while off < len(raw_ov):
                                pe, paid = _EPOCH_PREP_ITEM_STRUCT.unpack_from(
                                    raw_ov, off
                                )
                                if pe > 0:
                                    pend.append((pe, paid))
                                off += _EPOCH_PREP_ITEM_LEN
                        if not ov_ok:
                            continue
                    answered += 1
                    answering_buckets.append(b)
                    if c > max_c:
                        max_c = c
                    if p > max_p:
                        max_p = p
                    if c > max_p:
                        max_p = c
                    if cfloor > max_cfloor:
                        max_cfloor = cfloor
                    min_c = c if min_c is None else min(min_c, c)
                    if p > 0:
                        attempt_buckets.setdefault((p, aid), []).append(b)
                    for pe, paid in pend:
                        if pe > max_p:
                            max_p = pe
                        attempt_buckets.setdefault((pe, paid), []).append(b)
                if require_all:
                    if answered != len(buckets):
                        return False, 0, 0, False, 0, ()
                elif answered == 0:
                    return False, 0, 0, False, 0, ()

                committed_floor = max(max_c, max_cfloor)
                pending_out: List[Tuple[int, int]] = []
                if require_all or answered < len(buckets):
                    if (
                        not require_all
                        and answered < len(buckets)
                        and committed_floor > max_c
                    ):
                        # A confirmed committed epoch > max_c exists on an
                        # unreachable rank: hold I/O until recovery.
                        return False, 0, 0, False, 0, ()
                    for (ep, aid), seen_in in sorted(attempt_buckets.items()):
                        if ep <= committed_floor:
                            continue
                        ab_path = self._guarded_abort_path(epoch_path, ep, aid)
                        aborted = False
                        probe_order = list(seen_in)
                        for ob in answering_buckets:
                            if ob not in seen_in:
                                probe_order.append(ob)
                        for pb in probe_order:
                            ok_ab, raw_ab = get_bytes(ab_path, 1, bucket=pb)
                            if ok_ab and raw_ab == _EPOCH_ABORT_MARKER:
                                aborted = True
                                break
                        if not aborted:
                            if not require_all and answered < len(buckets):
                                return False, 0, 0, False, 0, ()
                            pending_out.append((ep, aid))

                needs_repair = bool(
                    max_c > 0
                    and (
                        answered < len(buckets)
                        or (min_c is not None and min_c < max_c)
                    )
                )
                return (
                    True,
                    max_c,
                    max_p,
                    needs_repair,
                    committed_floor,
                    tuple(pending_out),
                )
            if callable(get_bytes):
                ok, raw = get_bytes(epoch_path, _EPOCH_COMMIT_LEN)
                if not ok:
                    return False, 0, 0, False, 0, ()
                if raw is None:
                    return True, 0, 0, False, 0, ()
                c = _EPOCH_COMMIT_STRUCT.unpack(raw)[0]
                return True, c, c, False, c, ()
            size = self._dfs.stat_size(epoch_path)
            if size is None or size != _EPOCH_COMMIT_LEN:
                return True, 0, 0, False, 0, ()
            buf = ctypes.create_string_buffer(_EPOCH_COMMIT_LEN)
            if not self._dfs.read_segments(
                epoch_path, [(ctypes.addressof(buf), _EPOCH_COMMIT_LEN)]
            ):
                return False, 0, 0, False, 0, ()
            c = _EPOCH_COMMIT_STRUCT.unpack(buf.raw)[0]
            return True, c, c, False, c, ()
        except (DaosError, OSError, ValueError, RuntimeError) as e:
            logger.warning("daos epoch read failed %s: %s", epoch_path, e)
            with self._lock:
                self._stats["errors"] += 1
            return False, 0, 0, False, 0, ()

    def _commit_guarded_epoch(
        self,
        epoch_path: str,
        next_epoch: int,
        *,
        committed_floor: int = 0,
        pending_attempts: Sequence[Tuple[int, int]] = (),
    ) -> Tuple[Optional[int], bool]:
        """Persist ``next_epoch`` using 2-phase prepare -> commit across ranks.

        Phase 1 writes ``(next_epoch, attempt_id, committed_floor,
        pending_attempts)`` to ``<epoch_path>.prep`` only (never touching
        ``epoch_path``). If any rank fails in Phase 1, an immutable per-attempt
        abort tombstone is written to already-prepared buckets.

        Phase 2 writes ``next_epoch`` to ``epoch_path`` only after every rank
        confirmed Phase 1. If at least one rank commits in Phase 2, the epoch
        rolls forward to ``next_epoch`` and any lagging rank is marked for
        repair. If no rank commits in Phase 2:
        * when every failure was a definitive non-commit (e.g. ``SKIPPED``,
          ``NOT_READY``, ``FULL``, or deterministic server error — no
          ``DEADLINE`` zombie or ``UNREACHABLE``), an immutable abort tombstone
          is immediately persisted (or queued for flush on recovery);
        * when any bucket returned ``DEADLINE``, the attempt remains pending
          (holding partial restarts) until every parked zombie reaps with a
          deterministic non-commit error, at which point its abort tombstone is
          queued for persistence.

        Returns ``(committed_epoch_or_None, repair_needed)``.
        """
        store = self._guarded_store()
        prep_path = self._guarded_prep_path(epoch_path)
        commit_data = _EPOCH_COMMIT_STRUCT.pack(next_epoch)
        try:
            put_bytes = getattr(self._dfs, "put_bytes", None)
            put_bytes_rc = getattr(self._dfs, "put_bytes_rc", None)
            buckets = self._guarded_rank_buckets()
            if (
                callable(put_bytes)
                and buckets
                and callable(getattr(store, "update_bucket", None))
            ):
                if self._guarded_holding() or self._guarded_any_rank_down(buckets):
                    with self._lock:
                        self._stats["guard_dropped"] += 1
                    return None, False
                attempt_id = (uuid.uuid4().int & ((1 << 64) - 1)) or 1
                inline_pending = pending_attempts[:_EPOCH_PREP_MAX_PENDING]
                overflow_blobs: List[bytes] = []
                for start in range(
                    _EPOCH_PREP_MAX_PENDING,
                    len(pending_attempts),
                    _EPOCH_PREP_MAX_PENDING,
                ):
                    chunk = pending_attempts[start : start + _EPOCH_PREP_MAX_PENDING]
                    overflow_blobs.append(
                        b"".join(
                            _EPOCH_PREP_ITEM_STRUCT.pack(ep, aid)
                            for ep, aid in chunk
                        )
                    )
                prep_data = self._pack_guarded_prep(
                    next_epoch,
                    attempt_id,
                    committed_floor,
                    inline_pending,
                    overflow_chunks=len(overflow_blobs),
                )
                prepared_buckets: List[int] = []
                for b in buckets:
                    prep_ok = True
                    for chunk_idx, ov_blob in enumerate(overflow_blobs, start=1):
                        ov_path = self._guarded_pending_chunk_path(
                            epoch_path, attempt_id, chunk_idx
                        )
                        if not put_bytes(ov_path, ov_blob, bucket=b):
                            prep_ok = False
                            break
                    if prep_ok and not put_bytes(prep_path, prep_data, bucket=b):
                        prep_ok = False
                    if not prep_ok:
                        with self._lock:
                            self._stats["guard_dropped"] += 1
                        if prepared_buckets:
                            self._persist_confirmed_abort(
                                epoch_path, next_epoch, attempt_id, prepared_buckets
                            )
                        return None, False
                    prepared_buckets.append(b)
                # Phase 2: COMMIT on all rank replicas (writes committed key only).
                committed_any = False
                all_committed = True
                ambiguous_any = False
                reap_state: Dict[str, Any] = {
                    "lock": threading.Lock(),
                    "remaining": 0,
                    "sealed": False,
                    "unsafe": False,
                    "tracked": False,
                }

                def _make_on_reap():
                    def _on_reap(zrc) -> None:
                        trigger_abort = False
                        with reap_state["lock"]:
                            if not (
                                isinstance(zrc, int)
                                and not isinstance(zrc, bool)
                                and zrc < 0
                                and zrc not in UNREACHABLE
                            ):
                                reap_state["unsafe"] = True
                            reap_state["remaining"] -= 1
                            if reap_state["sealed"] and reap_state["remaining"] == 0:
                                if reap_state["tracked"]:
                                    reap_state["tracked"] = False
                                    with self._lock:
                                        self._pending_commit_zombies = max(
                                            0, self._pending_commit_zombies - 1
                                        )
                                if not reap_state["unsafe"]:
                                    trigger_abort = True
                        if trigger_abort:
                            self._queue_confirmed_abort(
                                epoch_path, next_epoch, attempt_id
                            )

                    return _on_reap

                for b in buckets:
                    if callable(put_bytes_rc):
                        with reap_state["lock"]:
                            reap_state["remaining"] += 1
                        rc = put_bytes_rc(
                            epoch_path,
                            commit_data,
                            bucket=b,
                            on_reap=_make_on_reap(),
                        )
                    else:
                        rc = (
                            0
                            if put_bytes(epoch_path, commit_data, bucket=b)
                            else DEADLINE
                        )
                    if rc == 0:
                        committed_any = True
                        if callable(put_bytes_rc):
                            with reap_state["lock"]:
                                reap_state["remaining"] -= 1
                                reap_state["unsafe"] = True
                    else:
                        all_committed = False
                        with self._lock:
                            self._stats["guard_dropped"] += 1
                        if rc == DEADLINE:
                            ambiguous_any = True
                        elif self._is_definitive_non_commit_rc(rc):
                            if callable(put_bytes_rc):
                                with reap_state["lock"]:
                                    reap_state["remaining"] -= 1
                        else:
                            ambiguous_any = True
                            if callable(put_bytes_rc):
                                with reap_state["lock"]:
                                    reap_state["remaining"] -= 1
                                    reap_state["unsafe"] = True
                if committed_any:
                    return next_epoch, (not all_committed)
                if not ambiguous_any:
                    self._persist_confirmed_abort(
                        epoch_path, next_epoch, attempt_id, buckets
                    )
                    return None, False
                trigger_now = False
                if callable(put_bytes_rc):
                    with reap_state["lock"]:
                        reap_state["sealed"] = True
                        if reap_state["remaining"] == 0:
                            if not reap_state["unsafe"]:
                                trigger_now = True
                        elif not reap_state["unsafe"]:
                            reap_state["tracked"] = True
                            with self._lock:
                                self._pending_commit_zombies += 1
                if trigger_now:
                    self._persist_confirmed_abort(
                        epoch_path, next_epoch, attempt_id, buckets
                    )
                return None, False
            if callable(put_bytes):
                ok = bool(put_bytes(epoch_path, commit_data))
            else:
                buf = ctypes.create_string_buffer(commit_data, _EPOCH_COMMIT_LEN)
                ok = bool(
                    self._dfs.write_segments(
                        epoch_path, [(ctypes.addressof(buf), _EPOCH_COMMIT_LEN)]
                    )
                )
        except (DaosError, OSError, ValueError, RuntimeError) as e:
            logger.warning("daos epoch write failed %s: %s", epoch_path, e)
            with self._lock:
                self._stats["errors"] += 1
            return None, False
        if not ok:
            with self._lock:
                self._stats["guard_dropped"] += 1
            return None, False
        return next_epoch, False

    def _repair_guarded_epoch_once(self) -> bool:
        """Flush confirmed abort tombstones and sync lagging epoch replicas."""
        if not self._use_guarded_kv or not self._enter_dfs_user():
            return False
        try:
            with self._evict_lock, self._reap_lock:
                store = self._guarded_store()
                put_bytes = getattr(self._dfs, "put_bytes", None)
                get_bytes = getattr(self._dfs, "get_bytes", None)
                buckets = self._guarded_rank_buckets()
                if (
                    not callable(put_bytes)
                    or not callable(get_bytes)
                    or not buckets
                    or not callable(getattr(store, "update_bucket", None))
                    or not callable(getattr(store, "fetch_bucket", None))
                ):
                    with self._lock:
                        self._epoch_repair_pending = False
                    return True
                aborts_flushed = self._flush_confirmed_aborts()
                with self._lock:
                    if self._closed or not self._ns_epoch_loaded:
                        return False
                    epoch_path = self._ns_epoch_path
                    target_c = self._ns_epoch
                if not epoch_path or target_c <= 0:
                    if aborts_flushed:
                        with self._lock:
                            if not self._confirmed_aborts:
                                self._epoch_repair_pending = False
                    return aborts_flushed
                readings: Dict[int, int] = {}
                all_read = True
                max_seen_c = target_c
                for b in buckets:
                    if self._closed or self._stop_event.is_set():
                        return False
                    try:
                        ok, raw = get_bytes(epoch_path, _EPOCH_COMMIT_LEN, bucket=b)
                    except (DaosError, OSError, ValueError, RuntimeError) as e:
                        logger.warning("daos epoch repair read failed: %s", e)
                        with self._lock:
                            self._stats["errors"] += 1
                        all_read = False
                        continue
                    if not ok:
                        all_read = False
                        continue
                    c = 0 if raw is None else _EPOCH_COMMIT_STRUCT.unpack(raw)[0]
                    readings[b] = c
                    if c > max_seen_c:
                        max_seen_c = c
                if max_seen_c > target_c:
                    target_c = max_seen_c
                repaired = _EPOCH_COMMIT_STRUCT.pack(target_c)
                all_synced = all_read and aborts_flushed
                for b, c in readings.items():
                    if self._closed or self._stop_event.is_set():
                        return False
                    if c >= target_c:
                        continue
                    try:
                        wrote = bool(put_bytes(epoch_path, repaired, bucket=b))
                    except (DaosError, OSError, ValueError, RuntimeError) as e:
                        logger.warning("daos epoch repair write failed: %s", e)
                        with self._lock:
                            self._stats["errors"] += 1
                        all_synced = False
                        continue
                    if not wrote:
                        all_synced = False
                if all_synced:
                    with self._lock:
                        if (
                            not self._closed
                            and self._ns_epoch <= target_c
                            and not self._confirmed_aborts
                        ):
                            self._epoch_repair_pending = False
                return all_synced
        finally:
            self._exit_dfs_user()

    def repair_guarded_epoch_now(self) -> bool:
        """Synchronously repair lagging rank epoch replicas in ``rank_guard`` mode."""
        return self._repair_guarded_epoch_once()

    def _sync_guarded_epoch(self) -> bool:
        """Ensure the persisted namespace epoch has been loaded at least once."""
        if not self._use_guarded_kv or self._ns_epoch_loaded:
            return True
        if not self._enter_dfs_user():
            return False
        need_worker = False
        repair_now = False
        try:
            with self._evict_lock:
                with self._lock:
                    if self._closed:
                        return False
                    if self._ns_epoch_loaded:
                        return True
                    epoch_path = self._ns_epoch_path
                    ns_base = self._ns_base
                if not epoch_path:
                    return False
                ok, epoch, _prep, needs_repair, _cfloor, _pending = (
                    self._read_guarded_epoch_state(epoch_path)
                )
                if not ok:
                    return False
                ns_dir = self._guarded_dir_for_epoch(ns_base, epoch)
                with self._lock:
                    if self._closed or self._ns_base != ns_base:
                        return False
                    changed = epoch != self._ns_epoch or ns_dir != self._ns_dir
                    self._ns_epoch = epoch
                    self._ns_epoch_loaded = True
                    if epoch > 0 and self._is_writer:
                        self._stale_epoch_reclaim_pending = True
                        need_worker = True
                    if needs_repair and self._is_writer:
                        self._epoch_repair_pending = True
                        repair_now = True
                        need_worker = True
                    if changed:
                        self._ns_dir = ns_dir
                        self._ns_gen += 1
                        self._known_keys.clear()
                        if self._cap_index is not None:
                            idx_cls = (
                                CapacityIndex
                                if self._eviction_policy == "lru"
                                else S3FifoIndex
                            )
                            self._cap_index = idx_cls(
                                self._max_capacity_bytes,
                                low_water=self._eviction_low_water,
                            )
                            self._tracked_sizes.clear()
                            self._scan_touched.clear()
                        self._key_cond.notify_all()
            if repair_now:
                self._repair_guarded_epoch_once()
            if need_worker:
                self._ensure_reclaim_worker()
            return True
        finally:
            self._exit_dfs_user()

    def _ensure_namespace_dir(self, host_pool: Optional[HostKVCache]) -> None:
        ns = self._compute_namespace(host_pool)
        ns_base = f"{self._root}/{ns}"
        if self._ns_ready and ns_base == self._ns_base:
            return
        start_reclaim = False
        repair_now = False
        with self._evict_lock, self._reap_lock:
            if self._ns_ready and ns_base == self._ns_base:
                return
            switching = self._ns_ready and ns_base != self._ns_base
            self._release_ns_dir_obj()
            epoch = 0
            epoch_loaded = True
            epoch_path = ""
            needs_repair = False
            if self._use_guarded_kv:
                epoch_path = self._guarded_epoch_path(ns)
                epoch_loaded, epoch, _prep, needs_repair, _cfloor, _pending = (
                    self._read_guarded_epoch_state(epoch_path)
                )
            ns_dir = (
                self._guarded_dir_for_epoch(ns_base, epoch)
                if self._use_guarded_kv
                else ns_base
            )
            ns_tag = self._ns_tag_for(ns_base) if self._use_guarded_kv else b""
            self._dfs.mkdir_p(ns_dir)
            with self._lock:
                self._ns_base = ns_base
                self._ns_tag = ns_tag
                self._ns_epoch = epoch
                self._ns_epoch_path = epoch_path
                self._ns_epoch_loaded = epoch_loaded
                self._ns_dir = ns_dir
                self._ns_gen += 1
                self._stale_epoch_reclaim_pending = bool(
                    self._use_guarded_kv
                    and epoch_loaded
                    and epoch > 0
                    and self._is_writer
                )
                self._epoch_repair_pending = bool(
                    self._use_guarded_kv
                    and epoch_loaded
                    and needs_repair
                    and self._is_writer
                )
                repair_now = self._epoch_repair_pending
                start_reclaim = (
                    self._stale_epoch_reclaim_pending or self._epoch_repair_pending
                )
                if switching:
                    self._known_keys.clear()
                    if self._cap_index is not None:
                        idx_cls = (
                            CapacityIndex
                            if self._eviction_policy == "lru"
                            else S3FifoIndex
                        )
                        self._cap_index = idx_cls(
                            self._max_capacity_bytes,
                            low_water=self._eviction_low_water,
                        )
                        self._tracked_sizes.clear()
                        self._scan_touched.clear()
                self._key_cond.notify_all()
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
            if self._cap_index is not None and self._delete_grace_s > 0:
                self._trash_dir = f"{ns_dir}/{_TRASH_DIR_NAME}"
                try:
                    self._dfs.mkdir_p(self._trash_dir)
                    if hasattr(self._dfs, "lookup") and hasattr(self._dfs, "move"):
                        self._trash_dir_obj = self._dfs.lookup(self._trash_dir)
                except Exception as e:
                    logger.warning(
                        "DaosHiCacheStorage trash dir init(%s) failed (%s)",
                        self._trash_dir,
                        e,
                    )
                    self._trash_dir_obj = None
            else:
                self._trash_dir = ""
                self._trash_dir_obj = None
            self._ns_ready = True
        if repair_now:
            self._repair_guarded_epoch_once()
        self._start_capacity_workers(ns_dir)
        if start_reclaim:
            self._ensure_reclaim_worker()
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
            existing = (
                self._ns_dir_obj
                if self._ns_dir == ns_dir and not self._closed
                else None
            )
        if hasattr(self._dfs, "release"):
            try:
                self._dfs.release(looked)
            except Exception:
                pass
        return existing

    def _get_trash_dir_obj(self) -> Any:
        dir_obj = self._trash_dir_obj
        if dir_obj is not None:
            return dir_obj
        trash_dir = self._trash_dir
        if not trash_dir or not hasattr(self._dfs, "lookup"):
            return None
        try:
            self._dfs.mkdir_p(trash_dir)
            looked = self._dfs.lookup(trash_dir)
        except Exception as e:
            logger.warning(
                "DaosHiCacheStorage lookup(%s) failed (%s)", trash_dir, e
            )
            return None
        with self._lock:
            if (
                self._trash_dir_obj is None
                and self._trash_dir == trash_dir
                and not self._closed
            ):
                self._trash_dir_obj = looked
                return looked
            existing = (
                self._trash_dir_obj
                if self._trash_dir == trash_dir and not self._closed
                else None
            )
        if hasattr(self._dfs, "release"):
            try:
                self._dfs.release(looked)
            except Exception:
                pass
        return existing

    def _release_ns_dir_obj(self) -> None:
        with self._lock:
            dir_obj = self._ns_dir_obj
            trash_obj = self._trash_dir_obj
            self._ns_dir_obj = None
            self._trash_dir_obj = None
        if hasattr(self._dfs, "release"):
            for obj in (dir_obj, trash_obj):
                if obj is not None:
                    try:
                        self._dfs.release(obj)
                    except Exception:
                        pass

    # -- capacity accounting, startup scan, eviction & deferred delete --------

    def _finalize_dfs_resources(self) -> None:
        with self._lock:
            if (
                not self._close_wait_done
                or self._resources_released
                or self._active_bg_workers > 0
            ):
                return
            self._resources_released = True
        self._release_ns_dir_obj()
        if self._owns_dfs:
            try:
                self._dfs.close()
            except Exception:
                logger.exception("DaosHiCacheStorage dfs.close() failed")

    def _enter_dfs_user(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._active_bg_workers += 1
            return True

    def _exit_dfs_user(self) -> None:
        with self._lock:
            self._active_bg_workers -= 1
        self._finalize_dfs_resources()

    def _run_bg_worker(self, target: Callable[..., None], *args: Any) -> None:
        try:
            target(*args)
        finally:
            self._exit_dfs_user()

    def _spawn_bg_worker(
        self, name: str, target: Callable[..., None], *args: Any
    ) -> Optional[threading.Thread]:
        t = threading.Thread(
            target=self._run_bg_worker,
            args=(target, *args),
            name=name,
            daemon=True,
        )
        with self._lock:
            if self._closed:
                return None
            self._active_bg_workers += 1
            self._bg_threads.append(t)
        try:
            t.start()
        except Exception:
            with self._lock:
                self._active_bg_workers -= 1
                if t in self._bg_threads:
                    self._bg_threads.remove(t)
            self._finalize_dfs_resources()
            raise
        return t

    def _start_capacity_workers(self, ns_dir: str) -> None:
        if self._cap_index is None or not self._is_writer:
            return
        start_evict = False
        start_reap = False
        start_scan = False
        with self._lock:
            if self._closed:
                return
            if self._evict_thread is None:
                start_evict = True
            if (
                self._delete_grace_s > 0
                and self._trash_dir
                and self._reap_thread is None
            ):
                start_reap = True
            if self._scan_on_start:
                self._scan_active = True
                self._scan_touched.clear()
                self._scan_done_event.clear()
                self._stats["scan_done"] = False
                start_scan = True
            else:
                self._scan_done_event.set()
        if start_evict:
            self._evict_thread = self._spawn_bg_worker(
                f"DaosHiCache-evict-{self.storage_config.tp_rank}",
                self._evict_loop,
            )
        if start_reap:
            self._reap_thread = self._spawn_bg_worker(
                f"DaosHiCache-reap-{self.storage_config.tp_rank}",
                self._reap_loop,
            )
        if start_scan:
            self._scan_thread = self._spawn_bg_worker(
                f"DaosHiCache-scan-{self.storage_config.tp_rank}",
                self._scan_existing_objects,
                ns_dir,
            )

    def _scan_existing_objects(self, ns_dir: str) -> None:
        cap = self._cap_index
        if cap is None:
            self._scan_done_event.set()
            return
        found_objects = 0
        found_bytes = 0
        t0 = time.monotonic()
        try:
            for name in list(self._dfs.iterdir(ns_dir)):
                if self._closed or self._stop_event.is_set() or self._ns_dir != ns_dir:
                    break
                if name.startswith("."):
                    continue
                with self._lock:
                    if name in self._scan_touched:
                        continue
                try:
                    size = self._dfs.stat_size(f"{ns_dir}/{name}")
                except (DaosError, OSError) as e:
                    logger.warning("daos startup scan stat failed %s/%s: %s", ns_dir, name, e)
                    continue
                if size is None or size <= 0:
                    continue
                with self._lock:
                    if (
                        self._closed
                        or self._ns_dir != ns_dir
                        or name in self._scan_touched
                        or name in self._tracked_sizes
                    ):
                        continue
                    cap.add_old(name, size)
                    self._tracked_sizes[name] = size
                found_objects += 1
                found_bytes += size
        except Exception as e:
            logger.warning("DaosHiCacheStorage startup scan(%s) failed: %s", ns_dir, e)
        finally:
            with self._lock:
                self._scan_active = False
                self._scan_touched.clear()
                self._stats["scan_objects"] = found_objects
                self._stats["scan_bytes"] = found_bytes
                self._stats["scan_done"] = True
            self._scan_done_event.set()
        logger.info(
            "DaosHiCacheStorage startup scan(%s): %d objects (%.2f MiB) in %.1f ms",
            ns_dir,
            found_objects,
            found_bytes / (1 << 20),
            (time.monotonic() - t0) * 1e3,
        )
        if not self._closed and cap.total > cap.capacity:
            self._evict_wake.set()

    def wait_for_scan(self, timeout: Optional[float] = None) -> bool:
        """Wait for the start-up namespace scan (if enabled) to complete."""
        return self._scan_done_event.wait(timeout=timeout)

    def _enter_read_inflight(
        self, name: str, expected_ns_gen: Optional[int] = None
    ) -> Optional[Tuple[int, str, bytes, int]]:
        with self._lock:
            if self._closed:
                return None
            ns_gen = self._ns_gen if expected_ns_gen is None else expected_ns_gen
            if self._ns_gen != ns_gen:
                return None
            ns_dir = self._ns_dir
            ns_tag = self._ns_tag
            ns_epoch = self._ns_epoch
            if self._cap_index is not None or self._use_guarded_kv:
                key = (ns_gen, name)
                if key in self._evicting:
                    return None
                self._inflight[key] = self._inflight.get(key, 0) + 1
            return ns_gen, ns_dir, ns_tag, ns_epoch

    def _enter_write_inflight(
        self, name: str, expected_ns_gen: Optional[int] = None
    ) -> Optional[Tuple[int, str, bytes, int]]:
        with self._lock:
            if self._closed:
                return None
            ns_gen = self._ns_gen if expected_ns_gen is None else expected_ns_gen
            if self._ns_gen != ns_gen:
                return None
            ns_dir = self._ns_dir
            ns_tag = self._ns_tag
            ns_epoch = self._ns_epoch
            if self._cap_index is None and not self._use_guarded_kv:
                return ns_gen, ns_dir, ns_tag, ns_epoch
            key = (ns_gen, name)
            while (
                key in self._evicting
                and not self._closed
                and self._ns_gen == ns_gen
            ):
                self._key_cond.wait()
            if self._closed or self._ns_gen != ns_gen:
                return None
            self._inflight[key] = self._inflight.get(key, 0) + 1
            return ns_gen, self._ns_dir, self._ns_tag, self._ns_epoch

    def _exit_inflight(self, ns_gen: int, name: str) -> None:
        wake = False
        with self._lock:
            key = (ns_gen, name)
            cnt = self._inflight.get(key, 0)
            if cnt == 0:
                return
            if cnt == 1:
                del self._inflight[key]
                self._key_cond.notify_all()
                cap = self._cap_index
                wake = (
                    cap is not None
                    and not self._closed
                    and self._ns_gen == ns_gen
                    and cap.total > cap.capacity
                )
            else:
                self._inflight[key] = cnt - 1
        if wake:
            self._evict_wake.set()

    def _record_read_hit(self, ns_gen: int, name: str, nbytes: int) -> None:
        with self._lock:
            if self._ns_gen != ns_gen:
                return
            cap = self._cap_index
            if cap is None:
                if self._use_guarded_kv:
                    self._known_keys.add(name)
                return
            if name in self._tracked_sizes:
                cap.touch(name)
            elif nbytes > 0:
                cap.add(name, nbytes)
                cap.touch(name)
                self._tracked_sizes[name] = nbytes
                if self._scan_active:
                    self._scan_touched.add(name)

    def _record_write_live(
        self, ns_gen: int, name: str, nbytes: int, *, skipped: bool
    ) -> None:
        with self._lock:
            if self._ns_gen != ns_gen:
                return
            cap = self._cap_index
            if cap is None:
                if self._use_guarded_kv:
                    self._known_keys.add(name)
                return
            if nbytes <= 0:
                return
            if skipped and self._tracked_sizes.get(name) == nbytes:
                cap.touch(name)
            else:
                cap.add(name, nbytes)
                if skipped:
                    cap.touch(name)
                self._tracked_sizes[name] = nbytes
            if self._scan_active:
                self._scan_touched.add(name)

    def _guarded_store(self) -> Any:
        return getattr(self._dfs, "store", None) if self._use_guarded_kv else None

    def _guarded_holding(self) -> bool:
        store = self._guarded_store()
        if store is None:
            return False
        ready = getattr(store, "ready", None)
        if ready is not None and not ready.is_set():
            return True
        holding = getattr(store, "holding", None)
        return bool(holding()) if callable(holding) else False

    def _guarded_down_keys(
        self, ns_tag: bytes, ns_epoch: int, names: Sequence[str]
    ) -> Set[str]:
        store = self._guarded_store()
        if store is None:
            return set()
        breaker = getattr(store, "breaker", None)
        placement = getattr(store, "placement", None)
        if breaker is None or placement is None:
            return set()
        snap = breaker.snapshot()
        down_ranks = {
            r for r, info in snap.items() if info.get("state") != CLOSED
        }
        if not down_ranks:
            return set()
        down: Set[str] = set()
        for name in names:
            dkey = self._guarded_entry_dkey(ns_tag, ns_epoch, name)
            if placement.rank(placement.bucket(dkey)) in down_ranks:
                down.add(name)
        return down

    def _discard_entry(self, name: str) -> Optional[bool]:
        """Remove ``name`` from the active namespace (via ``.trash`` when grace > 0).

        Returns ``True`` if moved/removed/punched, ``False`` if already absent
        (``ENOENT``), or ``None`` if deferred delete is unavailable or a
        ``rank_guard`` punch was held or dropped (entry may still be alive).
        Raises on unexpected DAOS errors.
        """
        if self._use_guarded_kv:
            # When S1BucketStore.holding() is True, punch() only queues the dkey
            # in _held and returns 0 without deleting from live ranks; treat as
            # deferred (None) so accounting retains the key until a real punch
            # completes after recovery.
            if self._guarded_holding():
                return None
            target = self._guarded_entry_dkey(self._ns_tag, self._ns_epoch, name)
            if not self._dfs.remove(target):
                with self._lock:
                    self._stats["guard_dropped"] += 1
                return None
            if self._guarded_holding():
                return None
            return True
        if self._delete_grace_s > 0:
            dir_obj = self._get_ns_dir_obj() if hasattr(self._dfs, "move") else None
            trash_obj = self._get_trash_dir_obj()
            if dir_obj is None or trash_obj is None:
                logger.warning(
                    "daos deferred delete unavailable for %s/%s; skipping direct remove",
                    self._ns_dir,
                    name,
                )
                return None
            with self._lock:
                self._trash_seq += 1
                seq = self._trash_seq
            due_ms = max(0, int((self._clock() + self._delete_grace_s) * 1000))
            trash_name = f"{due_ms:x}.{self._instance_id}.{seq:x}"
            try:
                self._dfs.move(dir_obj, name, trash_obj, trash_name)
            except DaosError as e:
                if e.rc == errno.ENOENT:
                    return False
                raise
            with self._lock:
                self._stats["evict_trashed"] += 1
            return True
        return self._dfs.remove(f"{self._ns_dir}/{name}")

    def _evict_once(self) -> int:
        if self._cap_index is None or not self._enter_dfs_user():
            return 0
        evicted_total = 0
        try:
            with self._evict_lock:
                if self._guarded_holding():
                    return 0
                with self._lock:
                    cap = self._cap_index
                    ns_gen = self._ns_gen
                    ns_tag = self._ns_tag
                    ns_epoch = self._ns_epoch
                if cap is None:
                    return 0
                failed: Set[str] = set()
                while not self._closed and cap.total > cap.capacity:
                    if self._guarded_holding():
                        break
                    with self._lock:
                        if self._ns_gen != ns_gen or self._cap_index is not cap:
                            break
                        skip = (
                            {n for g, n in self._inflight if g == ns_gen}
                            | {n for g, n in self._evicting if g == ns_gen}
                            | failed
                        )
                        tracked_names = (
                            list(self._tracked_sizes.keys())
                            if self._use_guarded_kv
                            else ()
                        )
                    if tracked_names:
                        skip |= self._guarded_down_keys(ns_tag, ns_epoch, tracked_names)
                    victims = cap.victims(skip=skip)
                    if not victims:
                        break
                    progressed = 0
                    for name in victims:
                        if self._closed or self._guarded_holding():
                            break
                        key = (ns_gen, name)
                        with self._lock:
                            if self._ns_gen != ns_gen or self._cap_index is not cap:
                                break
                            if key in self._inflight or key in self._evicting:
                                failed.add(name)
                                continue
                            self._evicting.add(key)
                        discarded: Optional[bool] = None
                        err: Optional[Exception] = None
                        try:
                            discarded = self._discard_entry(name)
                        except (DaosError, OSError, ValueError, RuntimeError) as e:
                            err = e
                        finally:
                            with self._lock:
                                if err is not None:
                                    logger.warning(
                                        "daos evict failed %s/%s: %s",
                                        self._ns_dir,
                                        name,
                                        err,
                                    )
                                    self._stats["errors"] += 1
                                    failed.add(name)
                                elif discarded is None:
                                    if not self._use_guarded_kv:
                                        self._stats["errors"] += 1
                                    failed.add(name)
                                else:
                                    sz = self._tracked_sizes.pop(name, 0)
                                    self._known_keys.discard(name)
                                    cap.discard(name)
                                    if self._scan_active:
                                        self._scan_touched.add(name)
                                    if discarded:
                                        self._stats["evicted_objects"] += 1
                                        self._stats["evicted_bytes"] += sz
                                        evicted_total += 1
                                    progressed += 1
                                self._evicting.discard(key)
                                self._key_cond.notify_all()
                    if progressed == 0:
                        break
        finally:
            self._exit_dfs_user()
        return evicted_total

    def evict_now(self) -> int:
        """Synchronously run an eviction pass if tracked bytes exceed capacity."""
        return self._evict_once()

    def _evict_loop(self) -> None:
        while not self._stop_event.is_set():
            self._evict_wake.wait(timeout=1.0)
            self._evict_wake.clear()
            if self._stop_event.is_set():
                break
            try:
                self._evict_once()
                if self._epoch_repair_pending:
                    self._repair_guarded_epoch_once()
                if self._stale_epoch_reclaim_pending:
                    self._reclaim_stale_epochs_once()
            except Exception as e:  # pragma: no cover - keep worker alive
                logger.warning("DaosHiCacheStorage evict loop failed: %s", e)

    def _ensure_reclaim_worker(self) -> None:
        if not self._use_guarded_kv or not self._is_writer:
            return
        with self._lock:
            if self._closed or not (
                self._stale_epoch_reclaim_pending
                or self._epoch_repair_pending
                or self._pending_commit_zombies > 0
            ):
                return
            if self._evict_thread is not None:
                self._evict_wake.set()
                return
            if self._reclaim_started:
                return
            self._reclaim_started = True
        try:
            t = self._spawn_bg_worker(
                f"DaosHiCache-reclaim-{self.storage_config.tp_rank}",
                self._reclaim_loop,
            )
        except Exception:
            with self._lock:
                self._reclaim_started = False
            raise
        with self._lock:
            self._reclaim_thread = t
            if t is None:
                self._reclaim_started = False

    def _reclaim_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._epoch_repair_pending:
                try:
                    self._repair_guarded_epoch_once()
                except Exception as e:  # pragma: no cover - keep worker alive
                    logger.warning("DaosHiCacheStorage epoch repair loop failed: %s", e)
            if self._stale_epoch_reclaim_pending:
                try:
                    self._reclaim_stale_epochs_once()
                except Exception as e:  # pragma: no cover - keep worker alive
                    logger.warning("DaosHiCacheStorage reclaim loop failed: %s", e)
            self._stop_event.wait(timeout=1.0)

    def _reclaim_stale_epochs_once(self) -> int:
        """Physically punch previous-epoch tagged dkeys for this namespace.

        Retains ``_stale_epoch_reclaim_pending = True`` until every bucket has
        been enumerated and every obsolete dkey (``epoch < current_epoch``) has
        been confirmed deleted without ``holding()`` or ``Dropped``.
        """
        if not self._use_guarded_kv or not self._enter_dfs_user():
            return 0
        reclaimed = 0
        try:
            with self._reap_lock:
                store = self._guarded_store()
                list_dkeys = (
                    getattr(store, "list_dkeys", None) if store is not None else None
                )
                nbuckets = getattr(store, "nbuckets", 0) if store is not None else 0
                if not callable(list_dkeys) or nbuckets <= 0:
                    with self._lock:
                        self._stale_epoch_reclaim_pending = False
                    return 0
                if self._guarded_holding():
                    return 0
                with self._lock:
                    if self._closed:
                        return 0
                    ns_tag = self._ns_tag
                    target_epoch = self._ns_epoch
                if target_epoch <= 0 or not ns_tag:
                    with self._lock:
                        self._stale_epoch_reclaim_pending = False
                    return 0

                complete = True
                for b in range(nbuckets):
                    if (
                        self._closed
                        or self._stop_event.is_set()
                        or self._guarded_holding()
                    ):
                        complete = False
                        break
                    with self._lock:
                        if self._ns_tag != ns_tag or self._ns_epoch != target_epoch:
                            complete = False
                            break
                    try:
                        dkeys = list_dkeys(b)
                    except (DaosError, OSError, ValueError, RuntimeError) as e:
                        logger.warning(
                            "daos stale epoch list_dkeys(bucket=%d) failed: %s", b, e
                        )
                        with self._lock:
                            self._stats["errors"] += 1
                        complete = False
                        continue
                    if dkeys is None:
                        complete = False
                        continue
                    for dk in dkeys:
                        if (
                            self._closed
                            or self._stop_event.is_set()
                            or self._guarded_holding()
                        ):
                            complete = False
                            break
                        parsed = self._parse_guarded_dkey(dk)
                        if parsed is None:
                            continue
                        dk_tag, dk_epoch = parsed
                        if dk_tag != ns_tag or dk_epoch >= target_epoch:
                            continue
                        try:
                            ok = bool(self._dfs.remove(dk))
                        except (DaosError, OSError, ValueError, RuntimeError) as e:
                            logger.warning("daos stale epoch punch failed: %s", e)
                            with self._lock:
                                self._stats["errors"] += 1
                            complete = False
                            continue
                        if not ok or self._guarded_holding():
                            if not ok:
                                with self._lock:
                                    self._stats["guard_dropped"] += 1
                            complete = False
                            continue
                        reclaimed += 1
                with self._lock:
                    if reclaimed:
                        self._stats["guard_reclaimed_objects"] += reclaimed
                    if (
                        complete
                        and not self._closed
                        and self._ns_tag == ns_tag
                        and self._ns_epoch == target_epoch
                    ):
                        self._stale_epoch_reclaim_pending = False
        finally:
            self._exit_dfs_user()
        return reclaimed

    def reclaim_stale_epochs_now(self) -> int:
        """Synchronously reclaim previous-epoch dkeys in ``rank_guard`` mode."""
        return self._reclaim_stale_epochs_once()

    def _reap_trash_once(self) -> int:
        trash_dir = self._trash_dir
        if not trash_dir or not self._enter_dfs_user():
            return 0
        reaped = 0
        try:
            with self._reap_lock:
                if self._closed or self._trash_dir != trash_dir:
                    return 0
                try:
                    entries = list(self._dfs.iterdir(trash_dir))
                except (DaosError, OSError) as e:
                    if isinstance(e, DaosError) and e.rc == errno.ENOENT:
                        return 0
                    logger.warning("daos trash iterdir(%s) failed: %s", trash_dir, e)
                    with self._lock:
                        self._stats["errors"] += 1
                    return 0
                now = self._clock()
                for entry in entries:
                    if self._closed or self._stop_event.is_set():
                        break
                    parts = entry.split(".")
                    if len(parts) != 3:
                        continue
                    try:
                        due = int(parts[0], 16) / 1000.0
                    except ValueError:
                        continue
                    mine = parts[1] == self._instance_id
                    if now < due + (0.0 if mine else _CLOCK_SKEW_S):
                        continue
                    try:
                        if self._dfs.remove(f"{trash_dir}/{entry}"):
                            reaped += 1
                    except (DaosError, OSError) as e:
                        logger.warning(
                            "daos trash reap failed %s/%s: %s", trash_dir, entry, e
                        )
                        with self._lock:
                            self._stats["errors"] += 1
            if reaped:
                with self._lock:
                    self._stats["evict_reaped"] += reaped
        finally:
            self._exit_dfs_user()
        return reaped

    def reap_trash_now(self) -> int:
        """Synchronously remove expired entries from the namespace ``.trash`` dir."""
        return self._reap_trash_once()

    def _reap_loop(self) -> None:
        interval = min(max(self._delete_grace_s / 4.0, 0.05), 15.0)
        while not self._stop_event.is_set():
            try:
                self._reap_trash_once()
            except Exception as e:  # pragma: no cover - keep reaper alive
                logger.warning("DaosHiCacheStorage trash reap loop failed: %s", e)
            self._stop_event.wait(timeout=interval)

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
        if self._use_guarded_kv and not self._sync_guarded_epoch():
            return False
        name = self._entry_name(key, pool_name)
        if self._use_guarded_kv:
            with self._lock:
                ns_dir = self._ns_dir
                ns_tag = self._ns_tag
                ns_epoch = self._ns_epoch
            path_label = f"{ns_dir}/{name}"
            target: Any = self._guarded_entry_dkey(ns_tag, ns_epoch, name)
        else:
            path_label = f"{self._ns_dir}/{name}"
            target = path_label
        try:
            size = self._dfs.stat_size(target)
        except (DaosError, OSError, ValueError, RuntimeError) as e:
            logger.warning("daos stat failed %s: %s", path_label, e)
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
        self,
        key: str,
        pool_name: str,
        segments: Sequence[Tuple[int, int]],
        *,
        expected_ns_gen: Optional[int] = None,
    ) -> Tuple[bool, int]:
        """Read DAOS object straight into (ptr, nbytes) memory segments."""
        if self._use_guarded_kv and not self._sync_guarded_epoch():
            return False, 0
        name = self._entry_name(key, pool_name)
        total_expected = sum(n for _, n in segments)
        ns_info = self._enter_read_inflight(name, expected_ns_gen=expected_ns_gen)
        if ns_info is None:
            return False, 0
        ns_gen, ns_dir, ns_tag, ns_epoch = ns_info
        path = f"{ns_dir}/{name}"
        try:
            if self._use_guarded_kv:
                target = self._guarded_entry_dkey(ns_tag, ns_epoch, name)
                if not self._dfs.read_segments(target, segments):
                    return False, 0
                self._record_read_hit(ns_gen, name, total_expected)
                return True, total_expected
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
            self._record_read_hit(ns_gen, name, total_expected)
            return True, total_expected
        except DaosError as e:
            if e.rc != errno.ENOENT:
                logger.warning("daos read failed %s: %s", path, e)
                with self._lock:
                    self._stats["errors"] += 1
            return False, 0
        except (OSError, ValueError, RuntimeError) as e:
            logger.warning("daos read failed %s: %s", path, e)
            with self._lock:
                self._stats["errors"] += 1
            return False, 0
        finally:
            self._exit_inflight(ns_gen, name)

    def _cleanup_unpublished(self, path: str) -> None:
        try:
            self._dfs.remove(path)
        except Exception as cleanup_err:
            logger.warning("daos cleanup remove failed %s: %s", path, cleanup_err)

    def _write_segments(
        self,
        key: str,
        pool_name: str,
        segments: Sequence[Tuple[int, int]],
        *,
        expected_ns_gen: Optional[int] = None,
    ) -> Tuple[bool, int]:
        """Atomically write (ptr, nbytes) memory segments to a DAOS object.

        In DFS mode, stages into a unique temporary object and publishes via
        ``dfs_move`` so readers and concurrent writers never observe torn bytes
        or delete a page already published by another writer. In ``rank_guard``
        mode, commits payload then length akeys through a private bounce buffer
        so a timed-out DAOS RPC never touches caller memory.

        Returns ``(ok, bytes_written)``; ``bytes_written == 0`` means the
        object was already present with the exact size (idempotent skip).
        """
        if not self._is_writer:
            return True, 0
        if self._use_guarded_kv and not self._sync_guarded_epoch():
            with self._lock:
                self._stats["guard_dropped"] += 1
            return False, 0
        name = self._entry_name(key, pool_name)
        total = sum(n for _, n in segments)
        write_path: Optional[str] = None
        h = None
        created = False
        published = False
        ns_info = self._enter_write_inflight(name, expected_ns_gen=expected_ns_gen)
        if ns_info is None:
            return False, 0
        ns_gen, ns_dir, ns_tag, ns_epoch = ns_info
        final_path = f"{ns_dir}/{name}"
        try:
            if self._use_guarded_kv:
                target = self._guarded_entry_dkey(ns_tag, ns_epoch, name)
                have = self._dfs.stat_size(target)
                if have == total:
                    self._record_write_live(ns_gen, name, total, skipped=True)
                    return True, 0
                if self._ns_gen != ns_gen:
                    return False, 0
                if not self._dfs.write_segments(target, segments):
                    with self._lock:
                        self._stats["guard_dropped"] += 1
                    return False, 0
                self._record_write_live(ns_gen, name, total, skipped=False)
                return True, total

            have = self._dfs.stat_size(final_path)
            if have == total:
                self._record_write_live(ns_gen, name, total, skipped=True)
                return True, 0

            dir_obj = self._get_ns_dir_obj() if hasattr(self._dfs, "move") else None
            if dir_obj is None or self._ns_gen != ns_gen:
                logger.warning(
                    "daos atomic publish unavailable for %s; refusing direct overwrite",
                    final_path,
                )
                with self._lock:
                    self._stats["errors"] += 1
                return False, 0

            tmp_name = self._next_tmp_name(name)
            write_path = f"{ns_dir}/{tmp_name}"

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

            if self._ns_gen != ns_gen:
                return False, 0
            try:
                self._dfs.move(dir_obj, tmp_name, dir_obj, name)
            except DaosError as e:
                # Another writer may have published the identical page concurrently.
                if e.rc == errno.EEXIST and self._dfs.stat_size(final_path) == total:
                    self._record_write_live(ns_gen, name, total, skipped=True)
                    return True, 0
                raise
            published = True
            self._record_write_live(ns_gen, name, total, skipped=False)
            return True, total
        except (DaosError, OSError, ValueError, RuntimeError) as e:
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
            self._exit_inflight(ns_gen, name)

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
        if self._use_guarded_kv and not self._ns_epoch_loaded:
            self._sync_guarded_epoch()
        with self._lock:
            ns_gen = self._ns_gen
        direct = self._pool_direct_io.get(pool_name, False)
        if direct:
            page_segs = self._pool_page_segments(host_pool, host_indices, len(keys))
            if page_segs is None:
                return [False] * len(keys)
            if read:
                outcomes = self._parallel_map(
                    lambda item: self._read_segments(
                        item[0], pool_name, item[1], expected_ns_gen=ns_gen
                    ),
                    list(zip(keys, page_segs)),
                )
            else:
                outcomes = self._parallel_map(
                    lambda item: self._write_segments(
                        item[0], pool_name, item[1], expected_ns_gen=ns_gen
                    ),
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
                        k,
                        pool_name,
                        [(target.data_ptr(), nbytes)],
                        expected_ns_gen=ns_gen,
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
                        k,
                        pool_name,
                        [(page.data_ptr(), nbytes)],
                        expected_ns_gen=ns_gen,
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

    def _clear_reserved_entry(
        self, ns_gen: int, name: str, cap: Any
    ) -> Optional[bool]:
        """Discard a key already reserved in ``self._evicting`` and release it.

        Serializes the discard step with namespace switching via ``_evict_lock``
        so a stale ``clear()`` can never delete an entry from a newly switched
        namespace or mutate its accounting.

        Returns ``True`` if discarded, ``False`` if already absent, or ``None``
        if the discard failed, was held/dropped, or became stale.
        """
        key = (ns_gen, name)
        discarded: Optional[bool] = None
        err: Optional[Exception] = None
        with self._evict_lock:
            with self._lock:
                if (
                    self._closed
                    or self._ns_gen != ns_gen
                    or self._cap_index is not cap
                ):
                    self._evicting.discard(key)
                    self._key_cond.notify_all()
                    return None
            try:
                discarded = self._discard_entry(name)
            except (DaosError, OSError, ValueError, RuntimeError) as e:
                err = e
            finally:
                with self._lock:
                    if err is not None:
                        logger.warning(
                            "DaosHiCacheStorage clear(%s/%s) failed: %s",
                            self._ns_dir,
                            name,
                            err,
                        )
                        self._stats["errors"] += 1
                        result: Optional[bool] = None
                    elif discarded is None:
                        if not self._use_guarded_kv:
                            self._stats["errors"] += 1
                        result = None
                    elif self._ns_gen == ns_gen and self._cap_index is cap:
                        self._tracked_sizes.pop(name, None)
                        self._known_keys.discard(name)
                        if cap is not None:
                            cap.discard(name)
                        if self._scan_active:
                            self._scan_touched.add(name)
                        result = bool(discarded)
                    else:
                        result = None
                    self._evicting.discard(key)
                    self._key_cond.notify_all()
        return result

    def _advance_guarded_epoch(
        self, ns_gen: int, ns_base: str, epoch_path: str, cap: Any
    ) -> bool:
        """Persist the next namespace epoch across every rank via 2-phase commit."""
        with self._evict_lock, self._reap_lock:
            with self._lock:
                if (
                    self._closed
                    or self._ns_gen != ns_gen
                    or self._ns_base != ns_base
                    or self._cap_index is not cap
                ):
                    return False
                cur_epoch = self._ns_epoch
            buckets = self._guarded_rank_buckets()
            if self._guarded_holding() or self._guarded_any_rank_down(buckets):
                with self._lock:
                    self._stats["guard_dropped"] += 1
                return False
            self._flush_confirmed_aborts()
            ok, persisted_c, persisted_p, _, persisted_cfloor, pending_attempts = (
                self._read_guarded_epoch_state(epoch_path, require_all=True)
            )
            if not ok:
                with self._lock:
                    self._stats["guard_dropped"] += 1
                return False
            base_c = max(cur_epoch, persisted_c)
            committed_floor = max(base_c, persisted_cfloor)
            filtered_pending = tuple(
                (ep, aid) for ep, aid in pending_attempts if ep > committed_floor
            )
            next_epoch = max(base_c, persisted_p) + 1
            committed_epoch, repair_needed = self._commit_guarded_epoch(
                epoch_path,
                next_epoch,
                committed_floor=committed_floor,
                pending_attempts=filtered_pending,
            )
            if committed_epoch is None:
                return False
            new_ns_dir = self._guarded_dir_for_epoch(ns_base, committed_epoch)
            with self._lock:
                if (
                    self._closed
                    or self._ns_gen != ns_gen
                    or self._ns_base != ns_base
                    or self._cap_index is not cap
                ):
                    return False
                self._ns_epoch = committed_epoch
                self._ns_epoch_loaded = True
                self._ns_dir = new_ns_dir
                self._ns_gen += 1
                self._stale_epoch_reclaim_pending = True
                if repair_needed:
                    self._epoch_repair_pending = True
                self._known_keys.clear()
                if self._cap_index is not None:
                    idx_cls = (
                        CapacityIndex
                        if self._eviction_policy == "lru"
                        else S3FifoIndex
                    )
                    self._cap_index = idx_cls(
                        self._max_capacity_bytes,
                        low_water=self._eviction_low_water,
                    )
                    self._tracked_sizes.clear()
                    self._scan_touched.clear()
                self._key_cond.notify_all()
            return True

    def clear(self) -> None:
        if not self._ns_ready or not self._enter_dfs_user():
            return
        removed = 0
        all_cleared = True
        if self._use_guarded_kv and not self._sync_guarded_epoch():
            self._exit_dfs_user()
            return
        with self._lock:
            ns_gen = self._ns_gen
            ns_dir = self._ns_dir
            ns_base = self._ns_base
            epoch_path = self._ns_epoch_path
            cap = self._cap_index
            names: Optional[List[str]] = (
                (
                    list(self._tracked_sizes.keys())
                    if cap is not None
                    else list(self._known_keys)
                )
                if self._use_guarded_kv
                else None
            )
        deferred_reserved: List[str] = []
        deferred_unreserved: List[str] = []
        try:
            if names is None:
                names = list(self._dfs.iterdir(ns_dir))
            if cap is None and not self._use_guarded_kv:
                for name in names:
                    if name.startswith("."):
                        continue
                    with self._evict_lock:
                        if self._closed or self._ns_gen != ns_gen:
                            break
                        if self._dfs.remove(f"{ns_dir}/{name}"):
                            removed += 1
            else:
                # Pass 1: immediately clear idle keys without holding _evict_lock
                # across I/O waits, while reserving busy keys in _evicting so new
                # I/O cannot enter them and eviction can still run on other keys.
                for name in names:
                    if name.startswith("."):
                        continue
                    key = (ns_gen, name)
                    action = "clear"
                    with self._lock:
                        if (
                            self._closed
                            or self._ns_gen != ns_gen
                            or self._cap_index is not cap
                        ):
                            all_cleared = False
                            break
                        if key in self._evicting:
                            action = "defer_unreserved"
                        elif self._inflight.get(key, 0) > 0:
                            self._evicting.add(key)
                            action = "defer_reserved"
                        else:
                            self._evicting.add(key)
                    if action == "defer_reserved":
                        deferred_reserved.append(name)
                    elif action == "defer_unreserved":
                        deferred_unreserved.append(name)
                    else:
                        res = self._clear_reserved_entry(ns_gen, name, cap)
                        if res is None:
                            all_cleared = False
                        elif res:
                            removed += 1

                # Pass 2a: drain already-reserved keys once their active I/O completes.
                while deferred_reserved:
                    name = deferred_reserved.pop(0)
                    key = (ns_gen, name)
                    stale = False
                    with self._lock:
                        while (
                            self._inflight.get(key, 0) > 0
                            and not self._closed
                            and self._ns_gen == ns_gen
                        ):
                            self._key_cond.wait()
                        if (
                            self._closed
                            or self._ns_gen != ns_gen
                            or self._cap_index is not cap
                        ):
                            self._evicting.discard(key)
                            self._key_cond.notify_all()
                            stale = True
                    if stale:
                        all_cleared = False
                        break
                    res = self._clear_reserved_entry(ns_gen, name, cap)
                    if res is None:
                        all_cleared = False
                    elif res:
                        removed += 1

                # Pass 2b: wait for keys that were already being evicted during pass 1.
                for name in deferred_unreserved:
                    key = (ns_gen, name)
                    stale = False
                    with self._lock:
                        while (
                            key in self._evicting
                            and not self._closed
                            and self._ns_gen == ns_gen
                        ):
                            self._key_cond.wait()
                        if (
                            self._closed
                            or self._ns_gen != ns_gen
                            or self._cap_index is not cap
                        ):
                            stale = True
                        else:
                            self._evicting.add(key)
                            while (
                                self._inflight.get(key, 0) > 0
                                and not self._closed
                                and self._ns_gen == ns_gen
                            ):
                                self._key_cond.wait()
                            if (
                                self._closed
                                or self._ns_gen != ns_gen
                                or self._cap_index is not cap
                            ):
                                self._evicting.discard(key)
                                self._key_cond.notify_all()
                                stale = True
                    if stale:
                        all_cleared = False
                        break
                    res = self._clear_reserved_entry(ns_gen, name, cap)
                    if res is None:
                        all_cleared = False
                    elif res:
                        removed += 1

                if (
                    self._use_guarded_kv
                    and all_cleared
                    and epoch_path
                    and not self._guarded_holding()
                ):
                    if self._advance_guarded_epoch(ns_gen, ns_base, epoch_path, cap):
                        # Drain any remaining in-flight ops pinned to the previous
                        # generation before physically punching obsolete dkeys.
                        with self._lock:
                            while (
                                any(g == ns_gen for g, _ in self._inflight)
                                and not self._closed
                            ):
                                self._key_cond.wait()
                        removed += self._reclaim_stale_epochs_once()
                        if (
                            self._stale_epoch_reclaim_pending
                            or self._epoch_repair_pending
                        ):
                            self._ensure_reclaim_worker()
                    else:
                        if self._stale_epoch_reclaim_pending:
                            self._reclaim_stale_epochs_once()
                        if (
                            self._stale_epoch_reclaim_pending
                            or self._epoch_repair_pending
                            or self._pending_commit_zombies > 0
                        ):
                            self._ensure_reclaim_worker()

            logger.info(
                "DaosHiCacheStorage cleared %d objects in %s",
                removed,
                ns_dir,
            )
        except Exception as e:
            logger.warning(
                "DaosHiCacheStorage clear(%s) failed: %s", ns_dir, e
            )
        finally:
            if deferred_reserved:
                with self._lock:
                    for name in deferred_reserved:
                        self._evicting.discard((ns_gen, name))
                    self._key_cond.notify_all()
            self._exit_dfs_user()

    def report_stats(self) -> Dict[str, Any]:
        with self._lock:
            st = dict(self._stats)
            st["by_pool"] = {k: dict(v) for k, v in self._stats["by_pool"].items()}
            st["rank_guard"] = self._use_guarded_kv
            if self._use_guarded_kv:
                st["guard_epoch"] = self._ns_epoch
                st["guard_reclaim_pending"] = self._stale_epoch_reclaim_pending
                st["guard_epoch_repair_pending"] = self._epoch_repair_pending
            if self._cap_index is not None:
                st["capacity_bytes"] = self._cap_index.capacity
                st["tracked_bytes"] = self._cap_index.total
                st["tracked_objects"] = len(self._cap_index)
                st["eviction_policy"] = self._eviction_policy
            elif self._use_guarded_kv:
                st["tracked_objects"] = len(self._known_keys)
        store = self._guarded_store()
        if store is not None:
            ready = getattr(store, "ready", None)
            if ready is not None:
                st["guard_ready"] = bool(ready.is_set())
            err = getattr(store, "error", None)
            if err is not None:
                st["guard_error"] = str(err)
            breaker = getattr(store, "breaker", None)
            if breaker is not None and callable(getattr(breaker, "snapshot", None)):
                st["guard_breaker"] = breaker.snapshot()
            engine = getattr(store, "engine", None)
            if engine is not None and callable(getattr(engine, "zombies", None)):
                st["guard_zombies"] = engine.zombies()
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
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._key_cond.notify_all()
        logger.info("DaosHiCacheStorage closing stats=%s", self.report_stats())
        self._stop_event.set()
        self._evict_wake.set()
        self._executor.shutdown(wait=True)
        with self._lock:
            threads = list(self._bg_threads)
        for t in threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=self._close_join_timeout_s)
        with self._lock:
            self._close_wait_done = True
            remaining = self._active_bg_workers
        if remaining > 0:
            logger.warning(
                "DaosHiCacheStorage close: %d background worker(s) still active; "
                "deferring DFS handle release until they finish",
                remaining,
            )
        self._finalize_dfs_resources()
