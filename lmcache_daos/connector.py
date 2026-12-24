# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""LMCache RemoteConnector backed by a DAOS DFS (dfs_sys) namespace.

Pinned to LMCache **v0.5.2**. Verified against that tag:
  * connector ctor signature: ``(self, url, loop, local_cpu_backend)``;
    base ``RemoteConnector.__init__(config, metadata)`` is fed from
    ``local_cpu_backend.config`` / ``.metadata``
    (lmcache/v1/storage_backend/connector/redis_connector.py)
  * metadata codec: ``lmcache.v1.protocol.RemoteMetadata(length, shapes, dtypes,
    fmt)`` with ``.serialize()`` / ``.deserialize()`` (shapes/dtypes are LISTS)
  * MemoryObj reconstruction: ``local_cpu_backend.allocate(shapes, dtypes, fmt)``
    then copy bytes into ``memory_obj.byte_array``
  * registration: config ``remote_storage_plugins`` + ``extra_config``
    module_path/class_name; a RemoteConnector subclass is auto-wrapped in
    LMCache's ``DynamicConnectorAdapter`` (connector/__init__.py::CreateConnector)

Wire-up (config.yaml)::

    remote_url: "daos://<pool>/<container>[?sys=<sysname>]"
    remote_storage_plugins: ["daos"]
    extra_config:
      remote_storage_plugin.daos.module_path: lmcache_daos.connector
      remote_storage_plugin.daos.class_name: DaosConnector

Blocking libdfs calls run in a thread pool so LMCache's asyncio loop is never
blocked.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ctypes
import errno
import hashlib
import logging
import os
import sys
import threading
import time
from typing import List, Optional
from urllib.parse import urlparse, parse_qs

from . import serde
from . import serde_v3
from .dfs_binding import DfsSys, DaosError, warm_up_all_targets
from .obj_binding import (DAOS_PROP_CO_LAYOUT_POSIX, ObjSys, container_layout)
from .rank_guard import (CLOSED, Breaker, CapacityIndex, Dropped, GuardedObj, S3FifoIndex,
                         Parked, S1BucketStore)
from .reuse_stats import ReuseStats
from .streaming import stream_completions

# LMCache is only present on the serving host. Guard the import so this module
# stays inspectable/unit-testable elsewhere.
try:
    from lmcache.v1.storage_backend.connector.base_connector import RemoteConnector
    from lmcache.v1.storage_backend.local_cpu_backend import LocalCPUBackend  # noqa: F401
    from lmcache.v1.memory_management import MemoryObj  # noqa: F401
    from lmcache.v1.memory_management import BytesBufferMemoryObj, MemoryFormat
    from lmcache.v1.protocol import RemoteMetadata

    from lmcache.logging import init_logger

    _HAS_LMCACHE = True
except Exception:  # pragma: no cover - exercised only off the serving host
    _HAS_LMCACHE = False

# This module is importable without LMCache on purpose (see above), so the
# logger has to survive that too: falling back to the stdlib keeps the module
# inspectable off the serving host, which is where the unit tests run.
if _HAS_LMCACHE:
    logger = init_logger(__name__)
else:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

    class RemoteConnector:  # minimal stand-in so the class body imports
        def __init__(self, *a, **k):
            pass


# How many bytes past the 8-byte prefix to grab in the header read. LMCache's
# RemoteMetadata for a KV chunk serializes to ~28 B; 512 leaves ample room so
# prefix+meta come back in a single round-trip.
_HDR_CAP = 512

def _parse_daos_url(url: str):
    """Parse a DAOS target out of either URL spelling.

    LMCache's ``DynamicConnectorAdapter`` builds its schema as
    ``plugin://<plugin_type>`` and only matches URLs with that prefix -- a
    plain ``daos://`` url is never routed to us. Since ``can_parse`` uses
    ``startswith``, extra path components survive, so the pool/container ride
    along in the path:

        plugin://daos/<pool>/<container>[?sys=<sysname>]

    ``daos://<pool>/<container>`` is still accepted for direct construction
    (unit tests, embedding this connector without LMCache's factory).
    """
    parsed = urlparse(url)
    if parsed.scheme == "plugin":
        # netloc is the plugin name ("daos" / "daos.instance"); pool+cont are path
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            raise ValueError(
                "daos plugin url must be plugin://<name>/<pool>/<container>, "
                f"got {url!r}")
        pool, cont = parts[0], parts[1]
    else:
        pool = parsed.netloc
        parts = [p for p in parsed.path.split("/") if p]
        cont = parts[0] if parts else ""
    if not pool or not cont:
        raise ValueError(
            "daos url must be daos://<pool>/<container> or "
            f"plugin://<name>/<pool>/<container>, got {url!r}")
    return pool, cont, parse_qs(parsed.query).get("sys", [None])[0]


def _layer_of(key):
    """The layer this key addresses, or None in whole-chunk mode.

    LMCache's layerwise path hands the connector a ``LayerCacheEngineKey`` per
    layer (``CacheEngineKey.split_layers``). Duck-typed rather than isinstance'd
    so the module stays importable without LMCache.
    """
    return getattr(key, "layer_id", None)


def _chunk_str(key) -> str:
    """The chunk's identity string -- a layer key without its layer field.

    This is what the dkey hashes, so the layers of one chunk share a dkey and a
    batched call can fold them into a single RPC. The layer's own string would
    scatter them across N dkeys, which is the layout serde_v3 exists to avoid.

    ``LayerCacheEngineKey`` subclasses ``CacheEngineKey`` and its to_string()
    only inserts the layer field, so the PARENT's to_string() is exactly the
    chunk string. It is reached through the MRO rather than by importing
    CacheEngineKey, for two reasons: this module stays importable without
    LMCache (so the mapping is unit-testable off the serving host), and
    rebuilding the format by hand here would drift from theirs.
    """
    if _layer_of(key) is not None:
        for base in type(key).__mro__[1:]:
            fn = base.__dict__.get("to_string")
            if fn is not None:
                return fn(key)
    return key.to_string() if hasattr(key, "to_string") else str(key)


def _raw_addr(key):
    """Raw-mode address: ``(dkey, layer)``. ``layer`` is None in whole-chunk mode."""
    return serde_v3.dkey_for_str(_chunk_str(key)), _layer_of(key)


def _akeys_for(layer):
    """``(payload akey, metadata akey)`` for a layer, or for the whole chunk."""
    if layer is None:
        return serde_v3.AKEY_PAYLOAD, serde_v3.AKEY_META
    return serde_v3.akey_layer(layer), serde_v3.akey_meta_layer(layer)


def _repack_header(header) -> bytes:
    """v1 header (what _prep_write builds, and what the DFS path writes) -> v3.

    Repacked here rather than teaching _prep_write about two formats: the
    metadata is ~28 bytes, so the cost is a slice, and the DFS path stays
    byte-identical.
    """
    ps = serde.prefix_size()
    meta_len, payload_len = serde.parse_prefix(bytes(header[:ps]))
    return serde_v3.pack_meta(bytes(header[ps:ps + meta_len]), payload_len)


def _choose_backend(pool: str, cont: str, sysname) -> bool:
    """True for the object API, False for DFS.

    The container decides. DAOS_FORCE_LAYOUT exists for a host where the probe
    cannot run, and is still checked against the container when the probe does
    work -- an override that silently disagrees with the storage is the failure
    this whole mechanism exists to prevent.
    """
    forced = os.environ.get("DAOS_FORCE_LAYOUT", "").strip().lower()
    if forced and forced not in ("posix", "raw"):
        raise ValueError("DAOS_FORCE_LAYOUT must be 'posix' or 'raw', "
                         f"not {forced!r}")
    try:
        raw = container_layout(pool, cont, sysname) != DAOS_PROP_CO_LAYOUT_POSIX
    except Exception as e:  # noqa: BLE001 - the probe is best effort
        if not forced:
            raise
        logger.warning("DAOS: layout probe failed (%s); using DAOS_FORCE_LAYOUT=%s",
                       e, forced)
        return forced == "raw"
    if forced and (forced == "raw") != raw:
        raise ValueError(
            f"DAOS_FORCE_LAYOUT={forced} disagrees with {pool}/{cont}, which is "
            f"{'non-POSIX' if raw else 'POSIX'}. Pointing a backend at the wrong "
            "container does not fail cleanly; it repeats DER_HG forever.")
    return raw


def _key_to_path(key) -> str:
    """Map a CacheEngineKey to a flat DFS path.

    ``key.to_string()`` can contain '/', which DFS treats as a path separator,
    so we hash to a fixed, filesystem-safe name. Directory fanout (to avoid one
    huge directory) is a Phase 4 optimization needing dfs_sys_mkdir.
    """
    s = key.to_string() if hasattr(key, "to_string") else str(key)
    return "/" + hashlib.sha256(s.encode()).hexdigest()


# Probed by ping(). A name that no key can produce: _key_to_path() returns
# "/" + sha256 hexdigest, so a leading dot never collides with real data.
_PING_PATH = "/.daos-ping"

# base_connector's ping() contract is "0 means success"; anything non-zero is
# an error code. DAOS returns negative DER_* values, so a positive sentinel
# cannot be confused with one.
PING_UNKNOWN_ERROR = 1

# LMCache's health monitor already reserves these two for the cases it detects
# itself (health_monitor/constants.py), so reusing them keeps one vocabulary in
# the metric rather than inventing a second one for the same conditions.
PING_TIMEOUT_ERROR = -1

# How long a ping may take before it is called a failure. LMCache's health
# monitor applies its own timeout of 5 s (DEFAULT_PING_TIMEOUT) around the
# future, so this is deliberately shorter: whoever times out first should be
# the one that can also stop waiting for the thread, and that is us.
#
# Why any timeout at all: DAOS retries an RPC internally for a long time before
# giving up. With the server down, a ping took well over three minutes to
# return DER_TIMEDOUT in testing -- long past the point where the answer was
# still useful. The monitor's own timeout would return control to it, but the
# executor thread would stay blocked for those minutes, which is how a probe
# meant to report on the I/O path ends up consuming it.
PING_TIMEOUT_SECS = float(os.environ.get("DAOS_PING_TIMEOUT", "3.0"))


# A DAOS call whose engine has died does not come back. Measured on cxl2
# (doc/FAILURE-MODES.md): SIGKILL of daos_server during a batched_put left 16
# of 16 daos-io threads inside dfs_sys_write, still there 16 minutes later and
# spinning at ~1300% CPU across the pool. CRT_TIMEOUT=10 changed nothing. A
# thread blocked inside a C call cannot be cancelled from Python -- asyncio's
# wait_for() abandons the await and the thread stays gone -- so at that point
# the pool is finished for the life of the process and every later submission
# queues behind it forever.
#
# Queuing forever is strictly worse than failing. LMCache treats a raised
# get/put as a miss and serves the request from the model; a submission that
# never returns takes the request with it. So once the pool is provably
# wedged, say so at once instead of joining the queue.
#
# "Provably wedged" is: every worker busy AND nothing has completed for
# DAOS_STALL_SECS. Saturation on its own is not evidence -- a large store keeps
# all 16 workers busy for minutes quite legitimately -- but under load
# completions keep arriving, and under a wedge there are exactly none.
STALL_SECS = float(os.environ.get("DAOS_STALL_SECS", "60"))

# DAOS_DEBUG_OBJ=1 logs what get() hands back. Off by default: it fires once per
# chunk. Added while tracking down an assertion inside LMCache's GPU connector
# that only appears when a remote backend is configured.
_DEBUG_OBJ = os.environ.get("DAOS_DEBUG_OBJ") == "1"



def _ref_of(mo):
    """MemoryObj reference count, or None if this build does not expose one."""
    fn = getattr(mo, "get_ref_count", None)
    if fn is not None:
        try:
            return fn()
        except Exception:
            return None
    return getattr(getattr(mo, "metadata", None), "ref_count", None)


def _pin_of(mo):
    """Pin count. Zero pins plus zero refs is what triggers the free."""
    return getattr(getattr(mo, "metadata", None), "pin_count", None)


# How large a buffer every read of the metadata akey offers.
#
# A DAOS_IOD_SINGLE value is fetched whole or not at all: ask with a buffer
# smaller than the stored value and DAOS returns DER_REC2BIG(-2013) rather than
# a short read. Arrays do not behave this way -- an extent shorter than asked
# comes back short and succeeds -- so the difference is easy to trip over, and
# it did: exists() probed with just the fixed part and every call failed.
#
# So the size must be an upper bound on fixed + metadata, not a guess at the
# typical case. KV RemoteMetadata is ~28 bytes; _HDR_CAP is the same headroom
# the DFS path already allows for it.
_META_CAP = serde_v3.FIXED_SIZE + _HDR_CAP


class DaosPoolWedged(DaosError):
    """Every IO worker is inside a DAOS call that is not going to return.

    A distinct type so callers can tell "this one object is unreadable" from
    "this backend is over"; rc is EBUSY so the existing ``e.rc`` paths (ping's
    return code, the MP adapter's error tally) keep working unchanged.
    """

    def __init__(self, workers: int, stalled_s: float):
        self.rc = errno.EBUSY
        OSError.__init__(
            self, errno.EBUSY,
            "daos-io pool wedged: all %d workers are inside a DAOS call and "
            "none has completed in %.0fs" % (workers, stalled_s))

def _dtypes_of(memory_obj) -> list:
    """One dtype per shape, as RemoteMetadata zips them strictly. A serialised
    object (CacheGen's BytesBufferMemoryObj) reports one shape and no dtype,
    which made every CacheGen store fail ("zip() argument 2 is shorter than
    argument 1", LMCache 0.5.5, lane A 2026-10-24): its bytes go as uint8."""
    dtypes = memory_obj.get_dtypes()
    if not dtypes and memory_obj.get_shapes():
        import torch
        dtypes = [torch.uint8] * len(memory_obj.get_shapes())
    return dtypes


class DaosConnector(RemoteConnector):
    def __init__(self, url=None, loop=None, local_cpu_backend=None, config=None):
        # LMCache's DynamicConnectorAdapter instantiates us as
        #   cls(loop=..., local_cpu_backend=..., config=...)
        # -- no url argument -- so the target is taken from config.remote_url.
        # Direct construction (tests) may still pass url positionally.
        if not _HAS_LMCACHE:
            raise RuntimeError("DaosConnector requires LMCache to be installed")
        if local_cpu_backend is None:
            raise ValueError("DaosConnector requires a local_cpu_backend")
        cfg = config if config is not None else local_cpu_backend.config
        super().__init__(cfg, local_cpu_backend.metadata)

        #
        # remote_url alone does not reach us: LMCache registers the plugin
        # adapter only for names in remote_storage_plugins. Both together
        # build two RemoteBackends on the same container (LMCache 0.5.5) --
        # every chunk stored twice, two connectors. So the plugin route can
        # carry the target in extra_config instead, with remote_url unset.
        if url is None:
            extra = getattr(cfg, "extra_config", None) or {}
            url = getattr(cfg, "remote_url", None) or extra.get(
                "remote_storage_plugin.daos.url")
            if not url:
                raise ValueError(
                    "DaosConnector: no url given, and neither config.remote_url "
                    "nor extra_config remote_storage_plugin.daos.url is set")
        pool, cont, sysname = _parse_daos_url(url)

        self.loop = loop
        self.local_cpu_backend = local_cpu_backend

        # Which layout this container holds is not ours to choose: it was fixed
        # when the container was created, and each API refuses the other's
        # container. Asking costs one extra connect at startup and removes a
        # failure that is very hard to read -- a backend pointed at the wrong
        # container repeats DER_HG every 15 s at ~100% CPU rather than erroring
        # (doc/FAILURE-MODES.md).
        #
        # DAOS_FORCE_LAYOUT=posix|raw overrides the probe, for a host where the
        # probe itself cannot run. It is checked against the container anyway,
        # because a silent disagreement is the thing being avoided.
        #
        # DAOS_RANK_GUARD=1 is the kvcache pool profile (rd_fac 0,
        # self_heal:none; hub 1f09478a 6.3): keys over S1 bucket objects, a
        # deadline on every request and a breaker per rank, so a rebooting
        # node costs its share of the cache as misses rather than stalling
        # every worker. It implies the object API and skips the probe, which
        # is a pool connect -- and a pool connect does not complete while any
        # rank is down (hub 2.2), where the store's own connect runs in the
        # background instead. DAOS_RANK_GUARD_BUCKETS must not change for a
        # container: keys would move to other buckets and read as misses,
        # leaving the old copies unreachable. Deadlines: rank_guard.op_deadline.
        self._guard = os.environ.get("DAOS_RANK_GUARD") == "1"
        self._cap = None
        self._raw = self._guard or _choose_backend(pool, cont, sysname)
        if self._guard:
            cap_gb = float(os.environ.get("DAOS_RANK_GUARD_CAPACITY_GB", "0") or 0)
            # bytes relocated for one down rank before its keys' writes are
            # dropped (Relocator); default a quarter of the capacity bound
            budget_gb = float(os.environ.get("DAOS_RANK_GUARD_RELOCATE_BUDGET_GB", "0") or 0) \
                or cap_gb / 4
            self._obj = GuardedObj(S1BucketStore(
                pool, cont, sys=sysname,
                nbuckets=int(os.environ.get("DAOS_RANK_GUARD_BUCKETS", "64")),
                deadline=float(os.environ.get("DAOS_RANK_GUARD_DEADLINE", "0.5")),
                write_deadline=float(os.environ.get("DAOS_RANK_GUARD_WRITE_DEADLINE", "10")),
                min_bw=float(os.environ.get("DAOS_RANK_GUARD_MIN_BW", "50e6")),
                oclass=os.environ.get("DAOS_RANK_GUARD_OCLASS", "S1"),
                # keys whose home rank is down go to another rank's bucket
                # (doc/RANK-GUARD-RELOCATION.md); S1 buckets only
                relocate=os.environ.get("DAOS_RANK_GUARD_RELOCATE") == "1",
                relocate_budget=int(budget_gb * (1 << 30)) if budget_gb > 0 else None,
                # doc/EVICTION-DESIGN.md §4.1-4.4: per-target free share every
                # SPACE_POLL s (0 = off), writes refused under the ADMIT marks,
                # punches held while a rank is down
                space_poll=float(os.environ.get("DAOS_RANK_GUARD_SPACE_POLL", "10")),
                admit_new_at=float(os.environ.get("DAOS_RANK_GUARD_ADMIT_NEW_AT", "0.15")),
                admit_all_at=float(os.environ.get("DAOS_RANK_GUARD_ADMIT_ALL_AT", "0.05")),
                punch_hold=os.environ.get("DAOS_RANK_GUARD_PUNCH_HOLD", "1") == "1",
                # the longest a rank (or, with EC buckets, the pool) stays open
                # between probes; probe failures double the period up to it
                breaker=Breaker(max_open_secs=float(
                    os.environ.get("DAOS_RANK_GUARD_MAX_OPEN", "60")))))
            self._dfs = None
            self._addr = _raw_addr
            logger.info("DAOS: %s/%s through the rank guard (S1 buckets, "
                        "per-rank breaker)", pool, cont)
            # rank_guard logs breaker transitions and zombie reaps on a stdlib
            # logger with no handler, where INFO is dropped. Send them where
            # this module's lines go, which under LMCache is its own handler.
            rg_log = logging.getLogger("lmcache_daos.rank_guard")
            if not rg_log.handlers and logger.handlers:
                for h in logger.handlers:
                    rg_log.addHandler(h)
                rg_log.setLevel(logging.INFO)
                rg_log.propagate = False
            # DAOS_RANK_GUARD_CAPACITY_GB bounds what this process keeps in the
            # container: an approximate LRU, evicted by punching the oldest
            # dkeys (rank_guard.CapacityIndex). 0 or unset = unbounded.
            # S3-FIFO by default (doc/EVICTION-DESIGN.md §4.3); lru = the old index
            idx = CapacityIndex if os.environ.get("DAOS_RANK_GUARD_EVICTION") == "lru" \
                else S3FifoIndex
            self._cap = idx(int(cap_gb * (1 << 30))) if cap_gb > 0 else None
            self._evict_at = float(os.environ.get("DAOS_RANK_GUARD_EVICT_AT", "0.30"))
            if self._cap is not None:
                threading.Thread(target=self._evict_loop, name="daos-evict",
                                 daemon=True).start()
        elif self._raw:
            self._obj = ObjSys(pool=pool, cont=cont, sys=sysname,
                               oclass=os.environ.get("DAOS_OBJ_CLASS") or None)
            self._dfs = None
            self._addr = _raw_addr
            logger.info("DAOS: %s/%s is a non-POSIX container, using the "
                        "object API (dkey/akey)", pool, cont)
        else:
            self._obj = None
            self._dfs = DfsSys(pool=pool, cont=cont, sys=sysname)
            self._addr = _key_to_path
        # 16 was measured as the sweet spot for the 40 MiB objects this
        # connector normally sees. It is a knob because layerwise mode
        # (use_layerwise) shrinks objects by the layer count, which changes
        # the in-flight byte budget -- see doc/LAYERWISE-MEASUREMENT.md,
        # where raising it to 128 made things 9-10% WORSE, showing the cost
        # is serialised rather than concurrency-bound.
        self._workers = int(os.environ.get("DAOS_WORKERS", "16"))
        # DAOS_REUSE_STATS=<s>: how often evicted chunks are asked for again,
        # logged that often -- the numbers a tiering decision needs (reuse_stats)
        rs = float(os.environ.get("DAOS_REUSE_STATS", "0") or 0)
        self._reuse = ReuseStats(rs, int(os.environ.get("DAOS_REUSE_STATS_GHOST", "100000"))) \
            if rs > 0 else None
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._workers, thread_name_prefix="daos-io")

        # Health probes get their own thread, deliberately not the IO pool. A
        # ping against a dead server sits in libdaos for minutes, and if it
        # were competing for the same 16 workers then the probe meant to report
        # on the data path would be taking capacity away from it -- the failure
        # would make its own reporting worse. One thread also bounds the damage:
        # at most one blocked thread, ever, however long the outage lasts.
        self._ping_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="daos-ping")
        self._ping_inflight = False

        # Wedge detection -- see STALL_SECS. Two ints and a timestamp under a
        # lock, touched twice per operation; the cost is measured in
        # doc/FAILURE-MODES.md rather than assumed.
        self._io_lock = threading.Lock()
        self._inflight = 0
        self._last_done = time.monotonic()
        self._warm_up()

    def _warm_up(self) -> None:
        """Connect to every target now, not on the first user request.

        Same exposure as the MP adapter (doc/MP-MODE-PLAN.md 7.7e): a lazy
        first RPC to a target in the middle of a store can wait ~16 s for the
        rdma_cm handshake on a lossy fabric. ``DAOS_PROBE_CHUNKS`` (default
        64, must be >= target count; 0 disables) sets the SX probe size.
        """
        import sys as _s
        import time as _t
        try:
            nchunks = int(os.environ.get("DAOS_PROBE_CHUNKS", "64"))
        except ValueError:
            nchunks = 64
        if nchunks <= 0:
            return
        t0 = _t.monotonic()
        try:
            if self._raw:
                # warm_up_all_targets writes DFS files. The object path needs an
                # equivalent before it meets a lossy verbs fabric; until then
                # say so rather than appear to have warmed up.
                logger.info("DAOS: object-API backend, SX warm-up skipped")
                return
            r = warm_up_all_targets(self._dfs, f"/.daos-probe.{os.getpid()}",
                                    nchunks, self._pool)
            _s.stderr.write(f"[DaosConnector] warm-up: {r['oclass']} probe, {r['n']} targets "
                            f"contacted in {r['connect_ms']:.1f} ms, {r['ok']}/{r['n']} chunks ok, "
                            f"total {r['total_ms']:.1f} ms\n")
        except Exception as e:  # best effort
            # Loud, because what follows is a slow first store rather than an
            # error: without the warm-up the first RPC to each target pays the
            # lazy connect, and the health monitor's ping can lose its race
            # against that (exastor/lmcache-daos#3).
            logger.warning("DAOS warm-up failed after %.1f ms (%s); the first "
                           "store will pay the per-target connect",
                           (_t.monotonic() - t0) * 1e3, e)
            _s.stderr.write(f"[DaosConnector] warm-up failed ({e}) after "
                            f"{(_t.monotonic() - t0) * 1e3:.1f} ms\n")
        _s.stderr.flush()

    def _run(self, fn, *args):
        with self._io_lock:
            stalled = time.monotonic() - self._last_done
            if self._inflight >= self._workers and stalled > STALL_SECS:
                # Raised rather than returned: this is the coroutine's own
                # failure, and awaiting a future that will never be scheduled
                # is the thing being avoided.
                raise DaosPoolWedged(self._workers, stalled)
            self._inflight += 1
        return self.loop.run_in_executor(self._pool, self._tracked, fn, args)

    def _tracked(self, fn, args):
        """Run one blocking DAOS call and record that it finished.

        The completion timestamp is the whole signal: a wedged pool is not one
        that is busy, it is one where nothing finishes.
        """
        try:
            return fn(*args)
        finally:
            with self._io_lock:
                self._inflight -= 1
                self._last_done = time.monotonic()

    def _wedged_for(self) -> float:
        """Seconds the pool has been saturated with no completion, else 0.0."""
        with self._io_lock:
            stalled = time.monotonic() - self._last_done
            return stalled if (self._inflight >= self._workers
                               and stalled > STALL_SECS) else 0.0

    # -- RemoteConnector interface -----------------------------------------
    async def exists(self, key) -> bool:
        return await self._run(self._exists_sync, self._addr(key))

    def _exists_sync(self, addr) -> bool:
        if self._raw:
            # Presence of the metadata akey, not of the payload: metadata is
            # written last, so it is the commit record (serde_v3). In layerwise
            # mode the question is whether THIS layer committed -- the chunk's
            # other layers live under the same dkey and say nothing about it.
            dkey, layer = addr
            mak = serde_v3.AKEY_META if layer is None else serde_v3.akey_meta_layer(layer)
            probe = ctypes.create_string_buffer(_META_CAP)
            (got,) = self._obj.fetch(dkey, [(mak, probe, _META_CAP)],
                                     single=True)
            hit = got > 0
        else:
            hit = self._dfs.exists(addr)
        if not hit:
            self._stat("missed", addr)
        return hit

    def _stat(self, what, addr, nbytes=None) -> None:
        """Feed ReuseStats one chunk event. ``addr`` is a DFS path, a raw
        (dkey, layer) pair -- counted for layer 0 or a whole chunk only, so a
        layerwise chunk counts once -- or a bare dkey."""
        if self._reuse is None:
            return
        if isinstance(addr, tuple):
            if addr[1] not in (None, 0):
                return
            addr = addr[0]
        fn = getattr(self._reuse, what)
        fn(addr) if nbytes is None else fn(addr, nbytes)
        self._reuse.maybe_log(logger)

    def exists_sync(self, key) -> bool:
        return self._exists_sync(self._addr(key))

    async def get(self, key) -> Optional["MemoryObj"]:
        return await self._run(self._get_sync, self._addr(key))

    def _dbg(self, mo, where):
        """Log what a read path is about to hand back (DAOS_DEBUG_OBJ=1)."""
        if not _DEBUG_OBJ or mo is None:
            return mo
        t = getattr(mo, "tensor", "<no attr>")
        logger.info("DAOS debug: %s -> %s tensor=%s fmt=%s len=%s", where,
                    type(mo).__name__,
                    "None" if t is None else getattr(t, "shape", t),
                    getattr(getattr(mo, "metadata", None), "fmt", "?"),
                    getattr(getattr(mo, "metadata", None), "length", "?"))
        return mo

    # LMCache dispatches per-chunk get() concurrently, but also probes for a
    # batched hook. Advertising it lets us gather every chunk of a request onto
    # the thread pool in one shot; because _get_sync reads the payload straight
    # into the target buffer via a GIL-releasing ctypes call, the chunk reads
    # actually overlap instead of serializing on the interpreter lock.
    def support_batched_get(self) -> bool:
        return True

    async def batched_get(self, keys) -> List[Optional["MemoryObj"]]:
        """Fetch every key. Unlike the *_non_blocking variant this has no prefix
        semantics -- the result is positional, with None for a miss."""
        import time as _t
        t0 = _t.perf_counter()
        paths = [self._addr(k) for k in keys]
        # return_exceptions: one unreadable object must not fail the whole
        # batch. A cache reports a miss and lets the engine recompute that
        # range. (Adopted from the main branch's batched_get.)
        groups = self._group_layers(paths) if self._raw else None
        if groups:
            # Layerwise: one RPC pair per chunk instead of per layer.
            order = list(groups.items())
            gathered = await asyncio.gather(
                *(self._run(self._get_raw_folded, dkey, [l for _, l in members])
                  for dkey, members in order),
                return_exceptions=True)
            res = [None] * len(keys)
            for (_dkey, members), got in zip(order, gathered):
                if isinstance(got, BaseException):
                    continue                     # whole chunk reads as a miss
                for (pos, _layer), mo in zip(members, got):
                    res[pos] = mo
        else:
            gathered = await asyncio.gather(
                *(self._run(self._get_sync, p) for p in paths),
                return_exceptions=True)
            res = [None if isinstance(r, BaseException) else r for r in gathered]
        # Instrumentation: connector-side batched_get wall time. LMCache's own
        # "Retrieved ... cost" covers connector-read + H2D staging; subtracting
        # this isolates the H2D stage (env DAOS_BG_PROF=1 to enable).
        if os.environ.get("DAOS_BG_PROF") == "1" and len(keys) > 2:
            nb = 0
            for o in res:
                if o is not None:
                    try:
                        nb += len(memoryview(o.byte_array).cast("B"))
                    except Exception:
                        pass
            dt = _t.perf_counter() - t0
            import sys as _s
            _s.stderr.write(
                f"[CONN-BG] chunks={len(keys)} bytes={nb} wall={dt*1000:.1f}ms "
                f"= {nb/dt/1e9:.2f} GB/s\n")
            _s.stderr.flush()
        return res

    # LMCache's async-loading path (storage_manager) prefers this over the
    # blocking variant: it is awaited as a coroutine so the engine can overlap
    # scheduling/H2D with the DAOS reads instead of running read-all → H2D-all
    # strictly serially (that serialization is what caps retrieve at
    # read⊕H2D ≈ 19 GB/s even though read alone does 34 and H2D 46).
    # Contract (per base_connector): return only the CONSECUTIVE prefix of
    # successfully retrieved objects; release anything after the first miss.
    # -- health ----------------------------------------------------------
    # Until this existed, LMCache's RemoteBackendHealthCheck read
    # support_ping() as False and took the documented shortcut:
    #
    #     # If connector doesn't support ping, assume it's healthy
    #     if not connector.support_ping():
    #         return True
    #
    # So the backend reported healthy no matter what DAOS was doing. That
    # matters more here than for most connectors, because every DAOS error in
    # this file is caught and turned into a cache miss -- correct behaviour for
    # a cache, but it means an outage and a cold cache look identical from the
    # outside: the hit rate drops, nothing else changes, and vLLM just gets
    # slower. Answering the ping is what separates the two.
    def support_ping(self) -> bool:
        return True

    # Deliberately a metadata operation, not a data round trip. LMCache runs
    # this on a timer and already has _put_and_get_check() for exercising the
    # data path; a ping that moved bytes would add load in proportion to how
    # worried the operator is. Looking up a name that cannot exist reaches the
    # container -- pool handle, container handle, DFS namespace -- and comes
    # back ENOENT, which is the cheapest end-to-end answer available.
    #
    # Return value is an error code, 0 for healthy, per base_connector. The
    # DAOS rc is passed through rather than flattened to 1 so the recorded
    # code says *how* it failed: the monitor feeds it to
    # update_remote_ping_error_code(), and -1005 (DER_NONEXIST, container
    # gone) is a different operational problem from -1020 (DER_UNREACH,
    # network) even though both stop the cache working.
    async def ping(self) -> int:
        # A wedged IO pool is an unhealthy backend even while the control path
        # still answers. The probe runs on its own thread, so it can come back
        # a cheerful 0 from a pool where every data worker has been inside
        # libdaos for minutes -- which is the one report that must never
        # happen, since the health check is what decides whether LMCache keeps
        # sending work here.
        wedged = self._wedged_for()
        if wedged:
            logger.warning("DAOS ping: IO pool wedged, no completion in %.0fs", wedged)
            return errno.EBUSY

        # A ping that is already stuck answers the next one too. run_in_executor
        # futures cannot really be cancelled -- wait_for() below stops waiting
        # but the thread keeps running inside libdaos until DAOS gives up -- so
        # without this, a dead server would queue one blocked thread per probe
        # interval. Reporting the outstanding failure immediately is both
        # cheaper and more accurate: the backend is still unreachable.
        if self._ping_inflight:
            return PING_TIMEOUT_ERROR

        self._ping_inflight = True
        try:
            await asyncio.wait_for(
                self.loop.run_in_executor(self._ping_pool, self._ping_sync),
                timeout=PING_TIMEOUT_SECS)
            return 0
        except asyncio.TimeoutError:
            logger.warning("DAOS ping timed out after %.1fs", PING_TIMEOUT_SECS)
            # Leave _ping_inflight set: the thread is still in libdaos, and the
            # finally block below only clears it when the call actually
            # returned. _ping_done() is what releases it.
            return PING_TIMEOUT_ERROR
        except DaosError as e:
            self._ping_inflight = False
            logger.warning("DAOS ping failed: rc=%s", e.rc)
            return e.rc if e.rc != 0 else PING_UNKNOWN_ERROR
        except Exception as e:  # transport gone, handle closed, anything else
            self._ping_inflight = False
            logger.warning("DAOS ping failed: %s", e)
            return PING_UNKNOWN_ERROR

    def _ping_sync(self) -> None:
        # ENOENT is the expected answer and means the path was resolved, so
        # exists() returning False is success. Any DaosError other than ENOENT
        # propagates, because exists() only swallows that one.
        try:
            if self._raw:
                # Same probe shape as the DFS path: a read that must not raise.
                # A dkey no key can produce -- dkeys are sha256 digests, and
                # this one is short.
                self._obj.fetch(b"ping", [(serde_v3.AKEY_META,
                                           ctypes.create_string_buffer(8), 8)],
                                single=True)
            else:
                self._dfs.exists(_PING_PATH)
        finally:
            # Runs on the ping thread, so it clears the flag whenever the call
            # actually came back -- including long after wait_for() gave up.
            # That is what lets a recovered backend start answering again
            # instead of being stuck reporting the old timeout forever.
            self._ping_inflight = False

    # MEASURED (2026-08-25): enabling this path did NOT unlock read↔H2D
    # pipelining — the API returns a list, so all chunks must still be read
    # before LMCache starts H2D. Aggregate was flat (conc4 +6%) and single
    # request regressed 1.7× (172→288ms), so we opt out and keep the blocking
    # batched_get. The implementation is retained for the day LMCache offers
    # incremental/streaming chunk delivery.
    def support_batched_get_non_blocking(self) -> bool:
        return False

    async def batched_get_non_blocking(self, lookup_id, keys):
        paths = [self._addr(k) for k in keys]
        res = await asyncio.gather(
            *(self._run(self._get_sync, p) for p in paths))
        prefix = []
        for obj in res:
            if obj is None:
                break
            prefix.append(obj)
        for obj in res[len(prefix):]:
            if obj is None:
                continue
            # avoid leaking allocations past the first miss
            for meth in ("ref_count_down", "release", "free"):
                fn = getattr(obj, meth, None)
                if fn is not None:
                    try:
                        fn()
                    except Exception:
                        pass
                    break
        return prefix

    # -- P4: completion-ordered streaming --------------------------------
    # Not part of LMCache 0.5.2's connector interface -- this is the reference
    # implementation for the upstream streaming-get RFC. LMCache will not call
    # it until such an API lands; until then it costs nothing and is exercised
    # by tests/bench_stream_h2d.py, which measures the overlap it enables.
    #
    # Deliberately built on the existing blocking thread pool rather than DAOS
    # event queues: measured, the event path caps near 7-12 GB/s however the
    # queues are arranged (per-EQ eqx_lock serialises submit+completion, and
    # each extra EQ costs a network context), while the blocking pool reaches
    # 34.3 GB/s on a 100 GB NVMe-resident working set. Completion ordering does
    # not require DAOS events -- a resolved future is a completion.
    def support_stream_get(self) -> bool:
        return True

    async def stream_get(self, keys, max_inflight: int = 16):
        """Yield ``(index, MemoryObj | None)`` as each chunk finishes reading.

        ``index`` is the position in ``keys``, so the consumer can copy each
        chunk into its slot the moment it lands instead of waiting for the whole
        batch. ``None`` means miss-or-error for that chunk; the stream continues
        (per-chunk error semantics, as the RFC proposes).
        """
        paths = [self._addr(k) for k in keys]
        async for idx, res in stream_completions(
                self.loop, self._pool, self._get_sync, paths, max_inflight):
            if isinstance(res, BaseException):
                # A single unreadable chunk must not poison the batch; the
                # engine treats it as a miss and recomputes that range.
                yield idx, None
            else:
                yield idx, res

    @staticmethod
    def _drop_put_ref(memory_obj) -> None:
        """Do nothing. The wrapper above us owns that reference.

        This used to call ref_count_down() once, on the reading that
        NaiveSerializer.serialize() adds a reference "for the consumer" and the
        consumer is the connector. The serializer does add one; the consumer is
        not us.

        Every connector is wrapped before anyone sees it --
        ``connector/__init__.py:423`` ends ``CreateConnector`` with
        ``return InstrumentedRemoteConnector(connector)`` -- and that wrapper
        drops it, in a finally, for both entry points::

            async def put(self, key, memory_obj):
                try:     await self._connector.put(key, memory_obj)
                finally: memory_obj.ref_count_down()          # :34

            async def batched_put(self, keys, memory_objs):
                try:     await self._connector.batched_put(keys, memory_objs)
                finally: for mo in memory_objs: mo.ref_count_down()   # :188

        The built-in connectors say the same in words. AzureConnector.put:
        "The caller (InstrumentedRemoteConnector.put) owns the reference count
        of memory_obj and decrements it after this returns; this method must
        not call ref_count_down itself, matching S3Connector."

        So dropping here was a second drop. Measured, it was the one that
        reached zero: `drop_put_ref 1 -> 0 (pin=0 valid=False)`. At zero refs
        and zero pins the allocator frees the object, a freed MemoryObj is
        invalidated, and .tensor on an invalidated object returns None -- which
        is the assertion in LMCache's GPU connector that killed the vLLM engine
        on every second pass through tests/kv_correctness_gate.sh.

        Kept as a method rather than deleted at the call sites so the reasoning
        stays next to the thing it explains. DAOS_SKIP_PUT_REF_DROP is gone with
        it: skipping the drop is no longer a diagnostic, it is the behaviour.
        """
        return

    async def put(self, key, memory_obj: "MemoryObj"):
        header, src, n = self._prep_write(memory_obj)
        try:
            await self._run(self._put_sync, self._addr(key), header, src, n)
        finally:
            self._drop_put_ref(memory_obj)

    # Aliasing the MemoryObj on the store path is UNSAFE and is off by default.
    # See _prep_write. Set DAOS_UNSAFE_ALIAS_STORE=1 only to reproduce the bug.
    _ALIAS_STORE = os.environ.get("DAOS_UNSAFE_ALIAS_STORE") == "1"

    # Diagnostic for the KV corruption: read into a private bytearray and copy
    # into the MemoryObj, instead of letting DAOS write straight into the
    # MemoryObj's (torch-backed) memory.
    #
    # It discriminates the one hypothesis left standing. Concurrency is the
    # trigger -- 0/200 sequential against 6/208 concurrent -- and the failures
    # start at exact 4 MiB DFS chunk boundaries and lose exactly one or two
    # chunks, with the head of the buffer holding the CORRECT key's data. The
    # same 28 MiB at the same thread count into a plain bytearray
    # (tests/test_rawio_integrity.py) is byte-exact 80/80, so the destination
    # buffer is the variable that decides whether the defect appears.
    #
    #   corruption disappears -> the aliased MemoryObj destination is the
    #       cause, and the fix is a copy here or a registered/pinned buffer
    #   corruption persists   -> the destination is innocent and the fault is
    #       in concurrent multi-chunk DFS reads, one layer down
    #
    # Off by default: it reintroduces the full copy per chunk that the aliased
    # read exists to avoid.
    _READ_VIA_BYTEARRAY = os.environ.get("DAOS_READ_VIA_BYTEARRAY") == "1"

    def _prep_write(self, memory_obj):
        """Build ``(header, src, n)`` for the write.

        History, because the obvious "optimisation" here is a correctness bug.

        The original path did ``bytes(byte_array)`` -> ``serde.pack`` concat ->
        ``create_string_buffer``: THREE full copies of every chunk, 120 MB of
        GIL-held memcpy per 40 MB chunk, ~1 GB/s effective store (+5.2 s on a
        5.24 GB store). That was replaced by having ``src`` merely *alias* the
        MemoryObj buffer, with header and payload written as two offset writes
        so the payload is never concatenated: +5178 -> +65 ms at 8K.

        The alias is unsafe in principle: ``put()`` is driven from LMCache's
        ``batched_put()``, which is an ASYNC SUBMIT, and LMCache drops its
        reference (``ref_count_down``) and recycles the MemoryObj without
        waiting for us -- so an aliased write can land after the buffer has
        become someone else's KV. Nothing fails: the write succeeds, the sizes
        agree, and the object holds the wrong tensor.

        Copying is the default as a precaution, and that is ALL the evidence
        supports. Do not read it as a fix.

        The honest history: this was claimed as the cause, retracted, re-claimed
        with a "100% vs 10%" rate comparison, and then that comparison turned
        out to be invalid too. The 10% came from a measurement whose reference
        pass was itself a cache hit -- prompts repeated across runs, so pass A
        read the same stale object as pass B and corrupt-matching-corrupt scored
        as success. With the instrument fixed (per-run nonce, pass A asserted to
        miss, container verified empty, non-perturbing checks) the rates are:

            aliased store : 100%  95% CI [83.9%, 100%]
            copied store  :  85%  95% CI [64.0%, 94.8%]

        Those intervals overlap, so copying is NOT shown to help. It stays
        because the alias is unsafe on its own terms -- batched_put() is an
        async submit and LMCache ref_count_downs without waiting -- and because
        it costs nothing measurable: one from_buffer_copy is not the old
        three-copy path, it runs in this connector's thread pool rather than on
        the latency path, and LMCache's reported store cost is unchanged either
        way (offload ~62 ms, put_time ~0.12 ms).

        The path is broken roughly 85% of the time either way. What IS
        established is the layer: raw DFS reads and writes are byte-exact at 16
        threads (tests/test_rawio_integrity.py, 80/80) while end-to-end KV
        fails 85%, so the fault is in how this connector uses DFS or in the
        LMCache integration -- not in transport or storage.

        The zero-copy write can be recovered once the residual failures are
        understood, but by PINNING the MemoryObj for the duration
        (``pin()``/``unpin()``, as ``cache_engine`` does), not by reinstating an
        unheld alias.
        """
        view = memory_obj.byte_array
        if not isinstance(view, memoryview):
            view = memoryview(view)
        view = view.cast("B")
        n = len(view)
        meta_bytes = RemoteMetadata(
            n,
            memory_obj.get_shapes(),
            _dtypes_of(memory_obj),
            memory_obj.get_memory_format(),
        ).serialize()
        header = serde.prefix_pack(len(meta_bytes), n) + meta_bytes
        buf = (ctypes.c_char * n)
        if self._ALIAS_STORE:
            return header, buf.from_buffer(view), n
        return header, buf.from_buffer_copy(view), n

    # The header is what makes an object a hit, so it is written last.
    #
    # Written first, it opened a window on the first store of a key: a reader
    # on another process sees a valid header while the payload is still on its
    # way. A DAOS byte-array read is a fetch followed by a separate size query
    # (dc_array.c, check_short_read_cb) and the two do not share a snapshot, so
    # when the payload lands in between, the fetch has seen nothing and the
    # size says the bytes are inside the file: the read returns the full
    # length, zero-filled. Every length check in _get_sync passes and zeros go
    # out as KV. Measured on cxl2 (DAOS 2.8.0 servers, 2.8.2 client, rd_fac 0
    # and 3) with tests/test_first_store_race.py: header first, 19 of 20 runs
    # read a zero payload at 128 KiB and 6 of 6 at 4 MiB with a single writer
    # (there the zeros also come a chunk at a time); header last, none in 60
    # and none in 12.
    #
    # With the header last, a reader that arrives early finds zeros where the
    # prefix should be, which _get_sync reports as a miss, and by the time the
    # header is visible the payload write has already returned. A writer
    # killed in between leaves a payload with no header: also a miss, and the
    # next store of the key completes it.
    #
    # DAOS_UNSAFE_HEADER_FIRST=1 restores the old order, only to reproduce.
    _HEADER_FIRST = os.environ.get("DAOS_UNSAFE_HEADER_FIRST") == "1"

    def _put_sync(self, addr, header, src, n):
        if self._raw:
            return self._put_raw(addr, header, src, n)
        obj = self._dfs.open_rdwr_create(addr)
        try:
            hdr = (ctypes.c_char * len(header)).from_buffer_copy(header)
            if self._HEADER_FIRST:
                self._dfs.write_obj_from(obj, 0, len(header), hdr)
                self._dfs.write_obj_from(obj, len(header), n, src)
            else:
                # Payload first, header last: see _HEADER_FIRST.
                self._dfs.write_obj_from(obj, len(header), n, src)  # bulk, no copy
                self._dfs.write_obj_from(obj, 0, len(header), hdr)  # tiny (~36 B), seals
        finally:
            self._dfs.close_obj(obj)
        self._stat("written", addr, n)

    # -- batched interface --------------------------------------------------
    # Only get/put are overridden, and only because measurement said so.
    #
    # Every chunk is its own DFS object, so these are concurrent fan-outs over
    # the thread pool, not true batch RPCs the way Redis's batch_exists_sync is.
    # Collapsing N operations into one request needs the dkey/akey layout where
    # the chunks of a prefix share a dkey.
    #
    # Measured on nvme_pool, 19 objects per batch (a 4864-token prefix):
    #
    #   chunk    PUT seq -> batched        GET seq -> batched
    #    1 MiB   106.8 -> 44.4 ms  2.41x    69.3 -> 19.8 ms  3.49x
    #    4 MiB   248.1 -> 152.8 ms 1.62x   133.9 -> 54.9 ms  2.44x
    #   16 MiB   862.4 -> 643.6 ms 1.34x   436.1 -> 148.1 ms 2.95x
    #
    # batched_contains is deliberately NOT overridden. It looks like the obvious
    # win -- the inherited fallback is a *sequential* `for key in keys:
    # contains(key)` loop, 128 round trips for a 32K prefix -- but dfs_sys_open +
    # close on an existing object costs only ~69 us, so the whole sequential
    # probe is 8.8 ms and thread-dispatch overhead cancels the parallelism: a
    # windowed fan-out measured 9.4 ms, i.e. 0.9x. Against a ~500 ms retrieve it
    # is noise either way. Left inherited (support_batched_contains() -> False)
    # rather than carrying code that buys nothing. Worth revisiting only with
    # data from a low-hit-rate fleet, where the argument would be about wasted
    # server operations rather than latency.
    #
    # batched_async_contains and batched_get_non_blocking are also left
    # inherited: both already fan out via asyncio.gather over our per-key
    # methods, and get_non_blocking carries the ref_count_down() discipline for
    # objects after the first failure -- reimplementing that risks a MemoryObj
    # leak for no measured gain.


    def support_batched_put(self) -> bool:
        return True

    async def batched_put(self, keys, memory_objs):
        # Zero-copy, same as put(). main's version built every blob first via
        # _pack() -- for a 5.24 GB store that is 10.5 GB of GIL-held memcpy on
        # the asyncio loop thread plus a 5.24 GB transient. _prep_write only
        # aliases each buffer, so nothing is materialised here.
        prepped = [self._prep_write(mo) for mo in memory_objs]
        addrs = [self._addr(k) for k in keys]
        groups = self._group_layers(addrs) if self._raw else None
        try:
            if groups:
                # Layerwise: the chunk's layers go out in one update each for
                # payload and metadata, rather than two RPCs per layer.
                await asyncio.gather(*(
                    self._run(self._put_raw_folded, dkey,
                              [(layer, *prepped[pos]) for pos, layer in members])
                    for dkey, members in groups.items()
                ))
            else:
                await asyncio.gather(*(
                    self._run(self._put_sync, a, h, s, n)
                    for a, (h, s, n) in zip(addrs, prepped)
                ))
        finally:
            # One reference owed per object -- see _drop_put_ref. This is the
            # path LMCache actually uses, since support_batched_put() is True.
            for mo in memory_objs:
                self._drop_put_ref(mo)



    async def list(self) -> List[str]:
        """Enumerate the object names in the container.

        LIMITATION -- the names are NOT reversible to ``CacheEngineKey``.
        ``_key_to_path`` hashes the key with sha256, so what comes back here is
        the 64-char digest. That is enough for capacity work (count, total
        bytes, sweep-and-delete by path) but not for consumers that expect to
        rebuild keys from names: LMCache's own ``fs_connector`` encodes the key
        into the filename ('/' -> '-SEP-') and
        ``internal_api_server/vllm/load_fs_chunks_api`` reverses it with
        ``CacheEngineKey.from_string``. Making our names reversible means
        changing the on-disk naming scheme, which invalidates every cached
        object and interacts with the directory-fanout design -- so it is left
        as an explicit decision rather than a silent change.
        """
        if self._raw:
            # daos_obj_list_dkey is not bound yet; list() is a capacity tool,
            # not a serving path, and claiming an empty container would be
            # worse than saying so.
            raise NotImplementedError(
                "list() is not implemented for the object-API backend")
        return await self._run(self._dfs.listdir, "/")

    def remove_sync(self, key) -> bool:
        """Delete one object. ``RemoteBackend.remove()`` calls this, so this is
        what makes remote eviction work at all -- without it the container grows
        without bound."""
        return self._remove_one(self._addr(key))

    async def close(self):
        # wait=False on BOTH pools, for one reason: a DAOS call whose engine
        # has died does not return, so joining its thread does not terminate.
        # This was `wait=True` and it hung exactly that way -- the process sat
        # in shutdown() -> Thread.join() while 16 daos-io threads stayed inside
        # dfs_sys_write, and close() never came back. cancel_futures drops the
        # work that has not started yet, which is the only part still
        # cancellable; the threads already inside libdaos are not ours to
        # reclaim.
        #
        # Note this does NOT make the process exitable. Even with wait=False --
        # and even though these threads are daemon threads --
        # concurrent.futures registers _python_exit, which joins every worker at
        # interpreter shutdown. Verified: a process whose only stuck worker was
        # a 30 s sleep lived the full 30 s after shutdown(wait=False) returned.
        # Escaping that needs the call itself to be bounded, which is a DAOS
        # question, not a Python one.
        if sys.version_info >= (3, 9):
            # cancel_futures landed in 3.9 and pyproject still declares >=3.8.
            # A version check rather than catching TypeError, which would also
            # swallow a real one from inside shutdown().
            self._pool.shutdown(wait=False, cancel_futures=True)
        else:
            self._pool.shutdown(wait=False)
        self._ping_pool.shutdown(wait=False)
        try:
            (self._obj or self._dfs).close()
        except Exception:
            pass

    def _allocate(self, metadata):
        """The MemoryObj a stored value is read into. A serialised one (CacheGen,
        BINARY_BUFFER: compressed bytes, not a KV tensor) is a plain byte buffer,
        which the deserializer turns back into KV; the CPU allocator cannot make
        one -- its shape is [n, 0, 0, 0]."""
        if metadata.fmt == MemoryFormat.BINARY_BUFFER:
            return BytesBufferMemoryObj(bytearray(metadata.length))
        return self.local_cpu_backend.allocate(metadata.shapes, metadata.dtypes, metadata.fmt)

    # -- runs inside the thread pool ---------------------------------------
    @staticmethod
    def _release(memory_obj) -> None:
        """Hand a MemoryObj back to the allocator (best effort).

        Needed on the torn-object path: reading straight into the destination
        means the buffer is allocated *before* the payload length is known to be
        good, so a short read has to give it back or it leaks.
        """
        for meth in ("ref_count_down", "release", "free"):
            fn = getattr(memory_obj, meth, None)
            if fn is not None:
                try:
                    fn()
                except Exception:
                    pass
                return

    def _put_raw(self, addr, header, src, n) -> None:
        """Payload akey first, metadata akey last.

        The order is the commit protocol, not an optimisation: the metadata
        akey is what a reader looks for, so a crash between the two calls
        leaves a dkey that reads as a miss. Doing both in one update would save
        a round trip and would not be a single commit point -- a dkey's akeys
        can land on different shards under replication or EC. See serde_v3.
        """
        dkey, layer = addr
        pak, mak = _akeys_for(layer)
        hdr = _repack_header(header)
        if self._guard and self._committed(dkey, [mak])[0]:
            if self._cap is not None:
                self._cap.touch(dkey)
            return              # same key, same bytes: already there

        try:
            self._obj.update(dkey, [(pak, src, n)])
            meta = (ctypes.c_char * len(hdr)).from_buffer_copy(hdr)
            self._obj.update(dkey, [(mak, meta, len(hdr))], single=True)
        except Dropped:
            return              # rank guard: not stored, which a cache allows
        if self._cap is not None:
            self._cap.add(dkey, n + len(hdr))
        self._stat("written", addr, n)

    def _get_raw(self, addr) -> Optional["MemoryObj"]:
        """The object-API read. Same contract as _get_sync: absent or
        incomplete is None, never a raise and never a partial object.

        Two round trips, metadata then payload, because the payload's size is
        not known until the metadata is read and over-asking would mean sizing
        every fetch to the largest object this container might hold.

        The absence test is ``got == 0`` from ObjSys.fetch, which gates on
        ``sg_nr_out``. Trusting the iov length instead would report a full
        buffer of uninitialised memory as a hit -- DAOS leaves that field
        untouched for an akey that is not there. See ObjSys.fetch.
        """
        dkey, layer = addr
        pak, mak = _akeys_for(layer)
        hdr_buf = ctypes.create_string_buffer(_META_CAP)
        (got,) = self._obj.fetch(dkey, [(mak, hdr_buf, _META_CAP)],
                                 single=True)
        if got == 0:
            return None                          # no metadata akey => miss
        try:
            hdr = serde_v3.parse_meta(bytes(hdr_buf[:got]))
        except serde_v3.BadHeader:
            return None                          # torn or uncommitted => miss
        try:
            metadata = RemoteMetadata.deserialize(hdr.meta)
        except Exception:
            return None
        if hdr.payload_len < metadata.length:
            return None                          # header disagrees with itself

        memory_obj = self._allocate(metadata)
        if memory_obj is None:
            return None

        view = memory_obj.byte_array
        if not isinstance(view, memoryview):
            view = memoryview(view)
        view = view.cast("B")
        n = metadata.length
        dst = (ctypes.c_char * n).from_buffer(view)
        try:
            (readn,) = self._fetch_into(dkey, [(pak, dst, n)], [memory_obj])
        except Parked:
            return None                          # released when DAOS lets go
        except Exception:
            self._release(memory_obj)
            raise
        if readn != n:
            # Short payload: the writer died between the payload and metadata
            # akeys, or the value really is shorter than the header promised.
            # Either way a miss, and the staging buffer goes back -- a leak here
            # would be one buffer per torn key.
            self._release(memory_obj)
            return None
        if self._cap is not None:
            self._cap.touch(dkey)
        self._stat("read", addr, n)
        return self._dbg(memory_obj, "read")

    # -- layerwise folding ---------------------------------------------------
    # The point of the dkey/akey layout: a chunk's layers share a dkey, so N
    # layers become N iods in ONE RPC instead of N round trips (obj_binding
    # .build_vectors). Without this, layerwise pays the per-object fixed cost
    # (~0.63 ms, doc/LAYERWISE-MEASUREMENT.md) once per layer, which is why
    # measured hit TTFT was 11.5x worse than whole-chunk at the same chunk size.

    @staticmethod
    def _group_layers(addrs):
        """``{dkey: [(position, layer), ...]}`` for addresses that carry a layer.

        Returns None when the batch is not foldable -- whole-chunk keys, or a
        mix -- so the caller keeps the per-key path rather than growing a second
        code path for a case that does not arise.
        """
        groups = {}
        for i, (dkey, layer) in enumerate(addrs):
            if layer is None:
                return None
            groups.setdefault(dkey, []).append((i, layer))
        return groups

    def _committed(self, dkey, meta_akeys):
        """Which of these metadata akeys are present, in one fetch.

        Under the rank guard a put first asks, because keys are content
        hashes: a present key already holds these bytes. It matters during
        an outage -- a partly hit prompt makes LMCache store again every
        chunk after its first miss, most of them already on live ranks, and
        those overwrites ran the live ranks out of space (DER_NOSPACE with
        8.5 GB of the pool free, vLLM run I). Unknown counts as absent.
        """
        bufs = [ctypes.create_string_buffer(_META_CAP) for _ in meta_akeys]
        got = self._obj.fetch(dkey, [(ak, b, _META_CAP) for ak, b in zip(meta_akeys, bufs)],
                              single=True)
        return [g > 0 for g in got]

    # -- capacity (rank guard) ---------------------------------------------
    def _evict_loop(self) -> None:
        """Rebuild the index from what is stored, then keep under capacity.

        Start-up scan: each bucket's dkeys (``list_dkeys``, deadline-bound) and
        each one's committed payload length from its whole-chunk metadata akey.
        A dkey without one (layerwise, or not committed) is left out: it is
        not counted, so layerwise data written before this process started
        is not bounded by this index.

        Then once a second: punch the oldest keys until under the low mark.
        Keys on a rank whose breaker is not closed are passed over and stay
        for a later round, so a dead rank does not stop eviction elsewhere.
        """
        st = self._obj.store
        st.ready.wait()
        if st.error is not None:
            return
        t0 = time.monotonic()
        found = 0
        for b in range(st.nbuckets):
            keys = st.list_dkeys(b)
            for dk in keys or ():
                buf = ctypes.create_string_buffer(_META_CAP)
                (got,) = self._obj.fetch(dk, [(serde_v3.AKEY_META, buf, _META_CAP)],
                                         single=True)
                if not got:
                    continue
                try:
                    hdr = serde_v3.parse_meta(bytes(buf[:got]))
                except serde_v3.BadHeader:
                    continue
                self._cap.add_old(dk, hdr.payload_len + got)
                found += 1
        logger.info("DAOS rank guard: capacity %.1f GiB, %d stored keys found "
                    "(%.1f GiB) in %.1f s", self._cap.capacity / 2**30, found,
                    self._cap.total / 2**30, time.monotonic() - t0)
        last_space_evict = 0.0
        while True:
            time.sleep(1.0)
            if st.holding():                  # a punch frees nothing now (RANK-GUARD.md §4)
                continue
            victims = self._cap.victims()
            # once per space poll: a punch shows in the free share only after
            # aggregation and the next poll, and evicting on every second's stale
            # reading took 2.5 GiB down to 0.6 GiB after an outage (lane A, lo3)
            if not victims and st.space is not None and not st.recovering() \
                    and time.monotonic() - last_space_evict >= st.space_poll:
                hot = st.space.buckets_under(self._evict_at)
                if hot:
                    last_space_evict = time.monotonic()
                    # a target is filling though this process is under its bound
                    # (other writers, reclaim lag): a twentieth of the bound a
                    # round, from the keys on the filling targets only
                    victims = self._cap.oldest(self._cap.capacity // 20,
                                               only=lambda k: st.placement.bucket(k) in hot)
            if not victims:
                continue
            freed = 0
            for dk in victims:
                rank = st.placement.rank(st.placement.bucket(dk))
                if st.breaker.state(rank) != CLOSED:
                    continue
                try:
                    self._obj.punch(dk)
                except Dropped:
                    continue
                self._cap.discard(dk)
                self._stat("evicted", dk)
                freed += 1
            if freed:
                logger.info("DAOS rank guard: evicted %d keys, %.2f GiB stored",
                            freed, self._cap.total / 2**30)

    def _fetch_into(self, dkey, items, owners):
        """Fetch into MemoryObj buffers.

        Under the rank guard a fetch past its deadline goes on writing into
        its destination until the rank returns (check 2a, hub 2.4). Releasing
        the MemoryObj then would hand the allocator a buffer DAOS still
        writes to -- someone else's KV, overwritten minutes later. So the
        release is deferred to the reap, and Parked tells the caller it no
        longer owns them.
        """
        if not self._guard:
            return self._obj.fetch(dkey, items)

        def release():
            for mo in owners:
                self._release(mo)
        return self._obj.fetch(dkey, items, release=release)

    def _put_raw_folded(self, dkey, entries) -> None:
        """Write every layer of one chunk: one update for payloads, one for
        metadata.

        The two-call order is the same commit protocol as _put_raw and for the
        same reason: metadata is what a reader looks for. Folding actually
        strengthens it -- a crash between the calls now leaves the whole chunk
        reading as a miss rather than a torn subset of layers.
        """
        if self._guard:
            have = self._committed(dkey, [serde_v3.akey_meta_layer(e[0]) for e in entries])
            entries = [e for e, h in zip(entries, have) if not h]
            if not entries:
                return
        payloads, metas, keep = [], [], []
        for layer, header, src, n in entries:
            pak, mak = _akeys_for(layer)
            hdr = _repack_header(header)
            buf = (ctypes.c_char * len(hdr)).from_buffer_copy(hdr)
            keep.append(buf)
            payloads.append((pak, src, n))
            metas.append((mak, buf, len(hdr)))
        try:
            self._obj.update(dkey, payloads)
            self._obj.update(dkey, metas, single=True)
        except Dropped:
            del keep
            return              # rank guard: not stored, which a cache allows
        del keep
        if self._cap is not None:
            # layers of one chunk share the dkey and are evicted together
            self._cap.add(dkey, sum(n for _l, _h, _s, n in entries))
        self._stat("written", dkey, sum(n for _l, _h, _s, n in entries))

    def _get_raw_folded(self, dkey, layers):
        """Read the named layers of one chunk. Returns a list positional to
        ``layers``, with None for a miss -- same contract as _get_raw, per layer.

        Two RPCs, metadata then payload, for the reason _get_raw gives: a
        payload's size is not known until its header is read.
        """
        hdr_bufs = [ctypes.create_string_buffer(_META_CAP) for _ in layers]
        got = self._obj.fetch(
            dkey,
            [(serde_v3.akey_meta_layer(l), b, _META_CAP)
             for l, b in zip(layers, hdr_bufs)],
            single=True)

        out = [None] * len(layers)
        items, staged = [], []
        for i, (layer, n_meta, buf) in enumerate(zip(layers, got, hdr_bufs)):
            if n_meta == 0:
                continue                         # no metadata akey => miss
            try:
                hdr = serde_v3.parse_meta(bytes(buf[:n_meta]))
                metadata = RemoteMetadata.deserialize(hdr.meta)
            except Exception:
                continue                         # torn, uncommitted => miss
            if hdr.payload_len < metadata.length:
                continue                         # header disagrees with itself
            mo = self._allocate(metadata)
            if mo is None:
                continue
            view = mo.byte_array
            if not isinstance(view, memoryview):
                view = memoryview(view)
            n = metadata.length
            dst = (ctypes.c_char * n).from_buffer(view.cast("B"))
            items.append((serde_v3.akey_layer(layer), dst, n))
            staged.append((i, mo, n))

        if not items:
            return out
        try:
            readn = self._fetch_into(dkey, items, [mo for _, mo, _n in staged])
        except Parked:
            return out                           # released when DAOS lets go
        except Exception:
            for _, mo, _n in staged:
                self._release(mo)
            raise
        for (i, mo, n), got_n in zip(staged, readn):
            if got_n != n:
                # Short payload: writer died between the payload and metadata
                # updates, or the value is shorter than the header promised.
                # A miss either way, and the staging buffer goes back.
                self._release(mo)
            else:
                out[i] = self._dbg(mo, "read")
        if any(o is not None for o in out):
            if self._cap is not None:
                self._cap.touch(dkey)
            self._stat("read", dkey)
        return out

    def _remove_one(self, addr) -> bool:
        if self._raw:
            dkey, layer = addr
            try:
                if layer is not None:
                    # One layer, not the chunk: its siblings share this dkey, so
                    # punching the dkey would evict thirty-nine innocent layers.
                    self._obj.punch_akeys(dkey, list(_akeys_for(layer)))
                    return True
                addr = dkey
                self._obj.punch(addr)
            except Dropped:
                return False
            if self._cap is not None:
                self._cap.discard(dkey)
            self._stat("evicted", dkey)
            return True
        ok = self._dfs.remove(addr)
        if ok:
            self._stat("evicted", addr)
        return ok

    def _get_sync(self, path) -> Optional["MemoryObj"]:
        """Load one object, or return None if it is absent OR incomplete.

        Every length is checked and any shortfall is reported as a plain miss.
        A writer killed mid-store leaves a short file behind and `exists()` is
        only an open(), so a torn object still looks present; raising here would
        surface as a failed request, because vLLM's default
        ``kv_load_failure_policy`` is ``fail`` rather than recompute.

        The checks are the same ones the main branch performs, but they cost
        nothing here because the payload is never materialised: the destination
        is the MemoryObj buffer and ``read_obj_into`` returns the byte count, so
        a truncated payload is detected from the return value. Measured
        (tests/bench_readpath_merge.py, 32 x 28 MiB):

            arm                          1 thread   16 threads
            main-style (4 opens, 2 copies)   2.78        2.61
            zero-copy, no checks           14.37       33.55
            zero-copy + these checks       12.31       32.75

        main's path does not scale at all -- the two full Python-level copies
        hold the GIL, so 16 threads serialise. Keeping its safety costs 2%.
        """
        if self._raw:
            return self._get_raw(path)
        dfs = self._dfs
        # One open for prefix + metadata + payload (was 3 opens: exists + meta +
        # payload). Missing key => open raises ENOENT, which we map to None.
        try:
            obj = dfs.open_rdonly(path)
        except DaosError as e:
            if getattr(e, "rc", None) == 2:  # ENOENT
                return None
            raise
        try:
            # One small read grabs the prefix AND the (tiny) metadata together
            # -- KV RemoteMetadata is ~28 B, so prefix+meta almost always fit in
            # _HDR_CAP, cutting the per-chunk round-trips from 3 reads to 2
            # (header + payload). Only a pathologically large meta needs a
            # second read.
            ps = serde.prefix_size()
            hdr = dfs.read_obj(obj, 0, ps + _HDR_CAP)
            if len(hdr) < ps:
                return None                      # empty or mid-prefix
            meta_len, payload_len = serde.parse_prefix(hdr[:ps])
            if meta_len == 0 or payload_len == 0:
                # Zeros where the prefix should be: the payload is there (or
                # on its way) and the header, which is written last, is not.
                return None
            if meta_len <= len(hdr) - ps:
                meta_bytes = hdr[ps:ps + meta_len]
            else:
                meta_bytes = dfs.read_obj(obj, ps, meta_len)
            if len(meta_bytes) != meta_len:
                return None                      # mid-metadata
            try:
                metadata = RemoteMetadata.deserialize(meta_bytes)
            except Exception:
                return None                      # unparseable header
            if payload_len < metadata.length:
                return None                      # header itself is inconsistent

            memory_obj = self._allocate(metadata)
            if memory_obj is None:
                return None

            # Read the (large) payload straight into the target MemoryObj
            # buffer: no intermediate bytes object, no second GIL-held memcpy.
            # dfs_sys_read is a ctypes C call that releases the GIL, so with the
            # thread-pool + per-thread handles the concurrent chunk reads truly
            # overlap -- this is the retrieve-pipeline parallelization. (Over
            # UCX the aliased buffer reads back correctly; the corruption seen
            # earlier was the libfabric verbs;ofi_rxm bug, not this alias.)
            view = memory_obj.byte_array
            if not isinstance(view, memoryview):
                view = memoryview(view)
            view = view.cast("B")
            n = metadata.length
            off = serde.prefix_size() + meta_len

            if self._READ_VIA_BYTEARRAY:
                # Experiment: read into a private bytearray, then copy. Costs
                # one full copy per chunk, which is exactly what the aliased
                # path exists to avoid -- see _READ_VIA_BYTEARRAY.
                tmp = bytearray(payload_len)
                got = dfs.read_obj_into(
                    obj, off, payload_len,
                    (ctypes.c_char * payload_len).from_buffer(tmp))
                if got != payload_len:
                    self._release(memory_obj)
                    return None
                view[:n] = memoryview(tmp)[:n]
                self._stat("read", path, n)
                return self._dbg(memory_obj, "read")

            dest = (ctypes.c_char * n).from_buffer(view[:n])
            got = dfs.read_obj_into(obj, off, payload_len, dest)
            if got != payload_len:
                # Truncated payload: give the buffer back and report a miss.
                self._release(memory_obj)
                return None
            self._stat("read", path, n)
            return self._dbg(memory_obj, "read")
        finally:
            dfs.close_obj(obj)
