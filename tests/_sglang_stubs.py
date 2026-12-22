# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Lightweight stdlib-only stubs for ``torch`` and ``sglang`` HiCache types.

Used exclusively by offline unit tests when running in bare Python environments
(such as CI containers) where PyTorch and SGLang are not installed. When real
``torch`` or ``sglang`` packages are present on ``sys.path``, they are never
replaced.

The tensor stub is backed by a real ``ctypes`` memory buffer so that
``DaosHiCacheStorage`` exercises actual ``data_ptr()`` / ``from_address()``
zero-copy reads and writes rather than mocked byte transfers.
"""

from __future__ import annotations

import ctypes
import importlib
import importlib.util
import random
import struct
import sys
import types
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class _DType:
    __slots__ = ("name", "itemsize", "fmt")

    def __init__(self, name: str, itemsize: int, fmt: str) -> None:
        self.name = name
        self.itemsize = itemsize
        self.fmt = fmt

    def __repr__(self) -> str:
        return self.name

    def __str__(self) -> str:
        return self.name


class _Device:
    __slots__ = ("type",)

    def __init__(self, dev_type: str = "cpu") -> None:
        self.type = dev_type

    def __repr__(self) -> str:
        return f"device(type='{self.type}')"


def _prod(shape: Tuple[int, ...]) -> int:
    n = 1
    for d in shape:
        n *= d
    return n


class _StubTensor:
    """Minimal CPU tensor backed by a pinned ctypes byte array."""

    def __init__(
        self,
        storage: Any,
        shape: Tuple[int, ...],
        dtype: _DType,
        *,
        byte_offset: int = 0,
        contiguous: bool = True,
    ) -> None:
        self._storage = storage
        self.shape = tuple(int(d) for d in shape)
        self.dtype = dtype
        self.device = _Device("cpu")
        self._byte_offset = int(byte_offset)
        self._contiguous = contiguous

    def numel(self) -> int:
        return _prod(self.shape)

    def element_size(self) -> int:
        return self.dtype.itemsize

    def _nbytes(self) -> int:
        return self.numel() * self.element_size()

    def data_ptr(self) -> int:
        return ctypes.addressof(self._storage) + self._byte_offset

    def is_contiguous(self) -> bool:
        return self._contiguous

    def contiguous(self) -> _StubTensor:
        return self if self._contiguous else self.clone()

    def _to_bytes(self) -> bytes:
        nb = self._nbytes()
        if nb == 0:
            return b""
        return ctypes.string_at(self.data_ptr(), nb)

    def clone(self) -> _StubTensor:
        nb = self._nbytes()
        buf = (ctypes.c_ubyte * max(1, nb))()
        if nb > 0:
            ctypes.memmove(ctypes.addressof(buf), self.data_ptr(), nb)
        return _StubTensor(buf, self.shape, self.dtype)

    def copy_(self, src: _StubTensor) -> _StubTensor:
        if not isinstance(src, _StubTensor):
            raise TypeError(f"expected _StubTensor, got {type(src).__name__}")
        if src.shape != self.shape:
            raise ValueError(
                f"copy_ shape mismatch: dst {self.shape} vs src {src.shape}"
            )
        if src.dtype != self.dtype:
            raise ValueError(
                f"copy_ dtype mismatch: dst {self.dtype} vs src {src.dtype}"
            )
        nb = self._nbytes()
        if nb > 0:
            ctypes.memmove(self.data_ptr(), src.data_ptr(), nb)
        return self

    def fill_(self, value: Any) -> _StubTensor:
        n = self.numel()
        if n > 0:
            raw = struct.pack(self.dtype.fmt, value) * n
            ctypes.memmove(self.data_ptr(), raw, len(raw))
        return self

    def reshape(self, *shape: Any) -> _StubTensor:
        if len(shape) == 1 and isinstance(shape[0], (tuple, list)):
            dims = tuple(int(d) for d in shape[0])
        else:
            dims = tuple(int(d) for d in shape)
        neg_count = dims.count(-1)
        if neg_count > 1:
            raise ValueError("can only specify one unknown dimension")
        total = self.numel()
        if neg_count == 1:
            known = _prod(tuple(d for d in dims if d != -1))
            if known == 0 or total % known != 0:
                raise ValueError(f"cannot reshape {self.shape} to {dims}")
            inferred = total // known
            dims = tuple(inferred if d == -1 else d for d in dims)
        elif _prod(dims) != total:
            raise ValueError(f"cannot reshape {self.shape} to {dims}")
        return _StubTensor(
            self._storage, dims, self.dtype, byte_offset=self._byte_offset
        )

    def view_as(self, other: _StubTensor) -> _StubTensor:
        return self.reshape(other.shape)

    def item(self) -> Any:
        if self.numel() != 1:
            raise ValueError(
                "only one element tensors can be converted to Python scalars"
            )
        return struct.unpack_from(self.dtype.fmt, self._to_bytes(), 0)[0]

    def __getitem__(self, key: Any) -> _StubTensor:
        keys = key if isinstance(key, tuple) else (key,)
        if len(keys) > len(self.shape):
            raise IndexError("too many indices for tensor")
        byte_offset = self._byte_offset
        out_shape: List[int] = []
        for dim, k in enumerate(keys):
            dim_size = self.shape[dim]
            byte_stride = _prod(self.shape[dim + 1 :]) * self.element_size()
            if isinstance(k, int) and not isinstance(k, bool):
                idx = k + dim_size if k < 0 else k
                if not (0 <= idx < dim_size):
                    raise IndexError(
                        f"index {k} out of bounds for dimension {dim} with size {dim_size}"
                    )
                byte_offset += idx * byte_stride
            elif isinstance(k, slice):
                start, stop, step = k.indices(dim_size)
                if step != 1:
                    raise NotImplementedError(
                        "non-unit slice step is not supported by _StubTensor"
                    )
                if dim + 1 < len(keys) and (start != 0 or stop != dim_size):
                    raise NotImplementedError(
                        "non-contiguous multi-dim slicing is not supported by _StubTensor"
                    )
                byte_offset += start * byte_stride
                out_shape.append(max(0, stop - start))
            else:
                raise TypeError(f"unsupported index type: {type(k).__name__}")
        out_shape.extend(self.shape[len(keys) :])
        return _StubTensor(
            self._storage, tuple(out_shape), self.dtype, byte_offset=byte_offset
        )


def _build_torch_stub() -> types.ModuleType:
    mod = types.ModuleType("torch")
    float16 = _DType("torch.float16", 2, "<e")
    float32 = _DType("torch.float32", 4, "<f")
    int64 = _DType("torch.int64", 8, "<q")
    uint8 = _DType("torch.uint8", 1, "<B")
    rng = random.Random(0)

    def _norm_shape(size: Any) -> Tuple[int, ...]:
        if isinstance(size, int):
            return (size,)
        return tuple(int(d) for d in size)

    def manual_seed(seed: int) -> None:
        rng.seed(int(seed))

    def zeros(size: Any, *, dtype: Optional[_DType] = None) -> _StubTensor:
        dt = dtype or float32
        shape = _norm_shape(size)
        nb = _prod(shape) * dt.itemsize
        buf = (ctypes.c_ubyte * max(1, nb))()
        return _StubTensor(buf, shape, dt)

    def empty(size: Any, *, dtype: Optional[_DType] = None) -> _StubTensor:
        dt = dtype or float32
        shape = _norm_shape(size)
        nb = _prod(shape) * dt.itemsize
        buf = (ctypes.c_ubyte * max(1, nb))()
        if nb > 0:
            ctypes.memset(ctypes.addressof(buf), 0xA5, nb)
        return _StubTensor(buf, shape, dt)

    def arange(
        start_or_stop: int,
        stop: Optional[int] = None,
        step: int = 1,
        *,
        dtype: Optional[_DType] = None,
    ) -> _StubTensor:
        if stop is None:
            start, end = 0, int(start_or_stop)
        else:
            start, end = int(start_or_stop), int(stop)
        dt = dtype or int64
        vals = list(range(start, end, int(step)))
        nb = len(vals) * dt.itemsize
        buf = (ctypes.c_ubyte * max(1, nb))()
        if vals:
            raw = b"".join(struct.pack(dt.fmt, v) for v in vals)
            ctypes.memmove(ctypes.addressof(buf), raw, len(raw))
        return _StubTensor(buf, (len(vals),), dt)

    def randn_like(tensor: _StubTensor) -> _StubTensor:
        n = tensor.numel()
        dt = tensor.dtype
        nb = n * dt.itemsize
        buf = (ctypes.c_ubyte * max(1, nb))()
        if n > 0:
            raw = b"".join(
                struct.pack(dt.fmt, max(-100.0, min(100.0, rng.gauss(0.0, 1.0))))
                for _ in range(n)
            )
            ctypes.memmove(ctypes.addressof(buf), raw, len(raw))
        return _StubTensor(buf, tensor.shape, dt)

    def equal(a: _StubTensor, b: _StubTensor) -> bool:
        return a.shape == b.shape and a.dtype == b.dtype and a._to_bytes() == b._to_bytes()

    mod.Tensor = _StubTensor
    mod.float16 = float16
    mod.float32 = float32
    mod.int64 = int64
    mod.uint8 = uint8
    mod.manual_seed = manual_seed
    mod.zeros = zeros
    mod.empty = empty
    mod.arange = arange
    mod.randn_like = randn_like
    mod.equal = equal
    return mod


def _install_sglang_stubs() -> None:
    """Register minimal SGLang HiCache packages matching SGLang 1.0.0 contracts."""

    class PoolName(str, Enum):
        KV = "kv"
        MAMBA = "mamba"
        SWA = "swa"
        INDEXER = "indexer"

        def __str__(self) -> str:
            return self.value

    class PoolHitPolicy(str, Enum):
        ALL_PAGES = "all_pages"
        TRAILING_PAGES = "trailing_pages"
        BLOCK_GROUPS = "block_groups"

    @dataclass
    class PoolTransfer:
        name: Any
        host_indices: Optional[Any] = None
        device_indices: Optional[Any] = None
        keys: Optional[List[str]] = None
        hit_policy: PoolHitPolicy = PoolHitPolicy.ALL_PAGES
        nodes_to_load: Optional[List[Any]] = None
        indices_from_pool: Optional[Any] = None
        block_pages: int = 0
        group_pages: int = 0

        def __post_init__(self) -> None:
            self.name = str(self.name)
            if self.indices_from_pool is not None:
                self.indices_from_pool = str(self.indices_from_pool)

    @dataclass
    class PoolTransferResult:
        kv_hit_pages: int
        extra_pool_hit_pages: Dict[str, int]
        restorable_prefix_pages: Optional[List[int]] = None

        @classmethod
        def empty(cls) -> PoolTransferResult:
            return cls(0, {})

        def update_kv_hit_pages(self, kv_hit_pages: int) -> None:
            self.kv_hit_pages = max(self.kv_hit_pages, kv_hit_pages)

        def update_extra_pool_hit_pages(self, results: Dict[str, int]) -> None:
            self.extra_pool_hit_pages.update(results)

    @dataclass
    class HiCacheStorageExtraInfo:
        prefix_keys: Optional[List[str]] = None
        extra_info: Optional[dict] = None

    @dataclass
    class HiCacheStorageConfig:
        tp_rank: int
        tp_size: int
        pp_rank: int
        pp_size: int
        attn_cp_rank: int
        attn_cp_size: int
        is_mla_model: bool
        enable_storage_metrics: bool
        is_page_first_layout: bool
        model_name: Optional[str]
        tp_lcm_size: Optional[int] = None
        should_split_heads: bool = False
        dp_rank: int = 0
        extra_config: Optional[dict] = None
        unified_suffixes: Optional[List[str]] = None
        dcp_size: int = 1
        dcp_rank: int = 0
        logical_page_size: Optional[int] = None
        unified_chunk_spans: Optional[List[Tuple[int, int]]] = None
        rank_replicated: Optional[bool] = None

        def __post_init__(self) -> None:
            if self.dcp_size < 1 or not 0 <= self.dcp_rank < self.dcp_size:
                raise ValueError("Invalid DCP size or rank for HiCache storage.")
            if self.dcp_size == 1:
                return
            if not self.is_mla_model:
                raise ValueError("DCP storage shard identity currently requires MLA.")
            if (
                self.tp_size % self.dcp_size != 0
                or not 0 <= self.tp_rank < self.tp_size
                or self.tp_rank % self.dcp_size != self.dcp_rank
            ):
                raise ValueError(
                    "DCP storage requires contiguous DCP groups within TP."
                )
            if (
                self.logical_page_size is None
                or self.logical_page_size <= 0
                or self.logical_page_size % self.dcp_size != 0
            ):
                raise ValueError(
                    "DCP storage requires a DCP-aligned logical page size."
                )

        @property
        def is_rank_replicated(self) -> bool:
            return (
                self.is_mla_model
                if self.rank_replicated is None
                else self.rank_replicated
            )

        @property
        def is_storage_writer(self) -> bool:
            if self.unified_suffixes is not None and self.attn_cp_rank != 0:
                return False
            return not self.is_rank_replicated or self.tp_rank == self.dcp_rank

    def l3_page_span(host_pool: Any) -> int:
        span = getattr(host_pool, "storage_page_span", None)
        if span:
            return int(span)
        page_size = getattr(host_pool, "page_size", 1) or 1
        return page_size * (getattr(host_pool, "dcp_size", 1) or 1)

    class HiCacheStorage(ABC):
        def register_mem_pool_host(self, mem_pool_host: Any) -> None:
            self.mem_pool_host = mem_pool_host

        def register_mem_host_pool_v2(
            self, host_pool: Any, host_pool_name: Any
        ) -> None:
            if not hasattr(self, "registered_pools"):
                self.registered_pools = {}
            self.registered_pools[host_pool_name] = host_pool

        def on_host_pools_registered(self) -> None:
            pass

        def batch_exists_v2(
            self,
            keys: List[str],
            pool_transfers: Optional[List[PoolTransfer]] = None,
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> PoolTransferResult:
            raise NotImplementedError()

        def batch_get_v2(
            self,
            transfers: List[PoolTransfer],
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> Dict[str, List[bool]]:
            raise NotImplementedError()

        def batch_set_v2(
            self,
            transfers: List[PoolTransfer],
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> Dict[str, List[bool]]:
            raise NotImplementedError()

        def batch_get_v1(
            self,
            keys: List[str],
            host_indices: Any,
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> List[bool]:
            pass

        def batch_set_v1(
            self,
            keys: List[str],
            host_indices: Any,
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> List[bool]:
            pass

        @abstractmethod
        def get(
            self,
            key: str,
            target_location: Optional[Any] = None,
            target_sizes: Optional[Any] = None,
        ) -> Any:
            pass

        @abstractmethod
        def batch_get(
            self,
            keys: List[str],
            target_locations: Optional[Any] = None,
            target_sizes: Optional[Any] = None,
        ) -> Any:
            pass

        @abstractmethod
        def set(
            self,
            key: str,
            value: Optional[Any] = None,
            target_location: Optional[Any] = None,
            target_sizes: Optional[Any] = None,
        ) -> bool:
            pass

        @abstractmethod
        def batch_set(
            self,
            keys: List[str],
            values: Optional[Any] = None,
            target_locations: Optional[Any] = None,
            target_sizes: Optional[Any] = None,
        ) -> bool:
            pass

        @abstractmethod
        def exists(self, key: str) -> bool:
            pass

        def batch_exists(
            self,
            keys: List[str],
            extra_info: Optional[HiCacheStorageExtraInfo] = None,
        ) -> int:
            for i in range(len(keys)):
                if not self.exists(keys[i]):
                    return i
            return len(keys)

        def clear(self) -> None:
            pass

        def get_stats(self) -> Any:
            return None

    class StorageBackendFactory:
        @staticmethod
        def _load_backend_class(
            module_path: str, class_name: str, backend_name: str
        ) -> type:
            try:
                module = importlib.import_module(module_path)
                backend_class = getattr(module, class_name)
                if not issubclass(backend_class, HiCacheStorage):
                    raise TypeError(
                        f"Backend class {class_name} must inherit from HiCacheStorage"
                    )
                return backend_class
            except ImportError as e:
                raise ImportError(
                    f"Failed to import backend '{backend_name}' from '{module_path}': {e}"
                ) from e
            except AttributeError as e:
                raise AttributeError(
                    f"Class '{class_name}' not found in module '{module_path}': {e}"
                ) from e

    @dataclass
    class StorageMetrics:
        prefetch_pgs: List[int] = field(default_factory=list)
        backup_pgs: List[int] = field(default_factory=list)
        prefetch_bandwidth: List[float] = field(default_factory=list)
        backup_bandwidth: List[float] = field(default_factory=list)

    def _pkg(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__path__ = []
        return m

    sglang_pkg = _pkg("sglang")
    srt_pkg = _pkg("sglang.srt")
    mem_cache_pkg = _pkg("sglang.srt.mem_cache")
    obs_pkg = _pkg("sglang.srt.observability")

    hs_mod = types.ModuleType("sglang.srt.mem_cache.hicache_storage")
    hs_mod.PoolName = PoolName
    hs_mod.PoolHitPolicy = PoolHitPolicy
    hs_mod.PoolTransfer = PoolTransfer
    hs_mod.PoolTransferResult = PoolTransferResult
    hs_mod.HiCacheStorageExtraInfo = HiCacheStorageExtraInfo
    hs_mod.HiCacheStorageConfig = HiCacheStorageConfig
    hs_mod.l3_page_span = l3_page_span
    hs_mod.HiCacheStorage = HiCacheStorage

    storage_mod = types.ModuleType("sglang.srt.mem_cache.storage")
    storage_mod.StorageBackendFactory = StorageBackendFactory

    mc_mod = types.ModuleType("sglang.srt.observability.metrics_collector")
    mc_mod.StorageMetrics = StorageMetrics

    sglang_pkg.srt = srt_pkg
    srt_pkg.mem_cache = mem_cache_pkg
    srt_pkg.observability = obs_pkg
    mem_cache_pkg.hicache_storage = hs_mod
    mem_cache_pkg.storage = storage_mod
    obs_pkg.metrics_collector = mc_mod

    for mod in (
        sglang_pkg,
        srt_pkg,
        mem_cache_pkg,
        obs_pkg,
        hs_mod,
        storage_mod,
        mc_mod,
    ):
        sys.modules[mod.__name__] = mod


def install_if_missing() -> List[str]:
    """Install stub ``torch`` / ``sglang`` modules only when absent.

    Returns the list of top-level package names that were stubbed.
    """
    stubbed: List[str] = []
    if "torch" not in sys.modules and importlib.util.find_spec("torch") is None:
        sys.modules["torch"] = _build_torch_stub()
        stubbed.append("torch")
    if "sglang" not in sys.modules and importlib.util.find_spec("sglang") is None:
        _install_sglang_stubs()
        stubbed.append("sglang")
    return stubbed
