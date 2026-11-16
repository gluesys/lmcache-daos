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
  known to the caller, so the only integrity check needed is *length*: a
  lookup advertises a hit only if ``st_size`` equals the expected size, and a
  load succeeds only if ``bytes read == len(buffer)``. A partially written
  object therefore reads as a miss, never as garbage (the same guarantee the
  in-process connector gets from its 8-byte prefix, at zero header cost).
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
import threading
import time
from typing import Any, Callable, Dict, List, Optional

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


def _key_to_name(key: ObjectKey) -> str:
    model = key.model_name.replace("/", "_")
    base = (
        f"{model}{_SEP}{key.kv_rank:08x}{_SEP}{key.object_group_id:x}"
        f"{_SEP}{key.chunk_hash.hex()}"
    )
    if key.cache_salt:
        return f"{base}{_SEP}{key.cache_salt.replace('/', '_')}"
    return base


def _name_to_key(name: str) -> Optional[ObjectKey]:
    """Inverse of :func:`_key_to_name`, or None for anything that is not a key
    (the warm-up probe, a stray file).

    The '/' -> '_' fold is not reversible, so a model id such as
    ``Qwen/Qwen3-14B`` comes back as ``Qwen_Qwen3-14B``. That key still maps
    to the same object (``_key_to_name`` of it is the same name), which is
    all eviction needs: accounting and ``delete()`` stay exact. What it loses
    is recency -- a live request touches the real key, not this alias -- so a
    pre-existing object is evicted in scan order, before anything stored or
    touched since the start.
    """
    parts = name.split(_SEP)
    if len(parts) not in (4, 5) or not parts[0]:
        return None
    try:
        rank = int(parts[1], 16)
        group = int(parts[2], 16)
        chunk = bytes.fromhex(parts[3])
        return ObjectKey(
            chunk_hash=chunk,
            model_name=parts[0],
            kv_rank=rank,
            object_group_id=group,
            cache_salt=parts[4] if len(parts) == 5 else "",
        )
    except ValueError:
        return None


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
         "verify_size": true}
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
        self.status_interval_s = status_interval_s
        self.task_workers = task_workers
        self.load_schedule = load_schedule
        self.probe_chunks = probe_chunks
        self.rank_guard = rank_guard
        self.guard = dict(guard or {})
        # None = scan iff there is a capacity to account against.
        self.scan_on_start = (max_capacity_gb > 0 if scan_on_start is None
                              else scan_on_start)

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
            "- scan_on_start (bool): at start-up, list the objects already under "
            "root and count them against max_capacity_gb, so eviction also covers "
            "what earlier runs wrote (optional, default true when "
            "max_capacity_gb > 0). Runs in the background; DFS only, not with "
            "rank_guard\n"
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

        self._store_efd = create_event_notifier()
        self._lookup_efd = create_event_notifier()
        self._load_efd = create_event_notifier()

        self._lock = threading.Lock()
        self._next_task_id: L2TaskId = 0
        self._completed_store: Dict[L2TaskId, L2StoreResult] = {}
        self._completed_lookup: Dict[L2TaskId, Bitmap] = {}
        self._completed_load: Dict[L2TaskId, Bitmap] = {}
        self._locks: Dict[ObjectKey, int] = {}
        self._inflight = 0
        self._stats = {
            "store_tasks": 0, "store_keys": 0, "store_skipped": 0,
            "store_failed_keys": 0, "lookup_tasks": 0, "lookup_hits": 0,
            "lookup_misses": 0, "load_tasks": 0, "load_ok": 0,
            "load_failed": 0, "deleted": 0, "errors": 0,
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
        }
        self._closing = False
        # Start-up scan (see _scan_existing). Until it finishes, names that
        # stores and deletes report are remembered so the scan neither counts
        # an object twice nor counts one that is already gone; afterwards the
        # set is dropped. _scanned keeps what the scan found so a listener
        # registered after it finished still hears about those keys.
        self._scan_lock = threading.Lock()
        self._scan_seen: Optional[set] = None
        self._scanned: Optional[tuple] = None
        self._scan_thread = None
        self._stats["scan"] = {"state": "off", "objects": 0, "bytes": 0,
                               "skipped": 0, "seconds": 0.0}
        if config.scan_on_start:
            if config.rank_guard or not hasattr(self._dfs, "iterdir"):
                logger.warning(
                    "DaosL2Adapter: scan_on_start needs DFS enumeration, which "
                    "rank_guard does not have; objects from earlier runs are not "
                    "counted against max_capacity_gb")
            else:
                self._scan_seen = set()
                self._stats["scan"]["state"] = "running"
                self._scan_thread = threading.Thread(
                    target=self._scan_existing, name="daos-l2-scan", daemon=True)
                self._scan_thread.start()
        self._status_thread = None
        if config.status_interval_s > 0:
            self._status_thread = threading.Thread(
                target=self._status_loop, args=(config.status_interval_s,),
                name="daos-l2-status", daemon=True,
            )
            self._status_thread.start()
        logger.info(
            "DaosL2Adapter: pool=%s container=%s root=%s workers=%d "
            "capacity=%d verify_size=%s schedule=%s rank_guard=%s",
            config.pool, config.container, self._root, config.workers,
            self._max_capacity_bytes, self._verify_size, config.load_schedule,
            config.rank_guard,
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
    def _scan_existing(self) -> None:
        """Count objects that earlier runs left under ``root``.

        Without this, accounting starts at zero on every restart: what is
        already in the container is never charged against max_capacity_gb and
        the eviction controller never hears of it, so it can never be deleted
        and the container grows by one run's worth per restart (moon aging,
        2026-11-16). The upstream raw_block adapter does the same at start-up
        (RawBlockCore recovery + listener seeding).

        Runs on its own thread so the server starts serving at once; sizes are
        stat'ed on the metadata pool in batches. Keys are reported to listeners
        through ``_notify_keys_stored`` in one go at the end, minus any name a
        store or delete touched while the scan ran (``_scan_note``): those are
        reported by the store/delete itself.
        """
        t0 = time.monotonic()
        keys: List[ObjectKey] = []
        names: List[str] = []
        sizes_out: List[int] = []
        skipped = 0
        state = "done"
        try:
            batch: List[str] = []

            def flush():
                nonlocal skipped
                sizes = list(self._meta.map(
                    lambda n: self._dfs.stat_size(f"{self._root}/{n}"), batch))
                for n, sz in zip(batch, sizes):
                    if sz:
                        names.append(n)
                        keys.append(_name_to_key(n))
                        sizes_out.append(sz)
                    else:
                        skipped += 1  # gone since listed, or empty (torn)
                batch.clear()

            for name in self._dfs.iterdir(self._root):
                if self._closing:
                    state = "aborted"
                    break
                if _name_to_key(name) is None:
                    skipped += 1
                    continue
                batch.append(name)
                if len(batch) >= 1024:
                    flush()
            if batch and state == "done":
                flush()
        except Exception as e:
            logger.warning("DaosL2Adapter start-up scan failed after %d objects: %s",
                           len(keys), e)
            # Not _note_error: health is about serving, and a failed scan only
            # means older objects stay uncounted, as before this existed.
            state = "failed"

        with self._scan_lock:
            seen = self._scan_seen or set()
            self._scan_seen = None
            keep = [i for i, n in enumerate(names) if n not in seen]
            keys = [keys[i] for i in keep]
            sizes = [sizes_out[i] for i in keep]
            if state != "aborted":
                self._scanned = (keys, sizes)
                if keys:
                    # Under _scan_lock so register_listener() cannot slip in
                    # between: every listener gets these keys exactly once.
                    self._notify_keys_stored(keys, sizes)
        total = sum(sizes)
        secs = time.monotonic() - t0
        with self._lock:
            self._stats["scan"] = {"state": state, "objects": len(keys),
                                   "bytes": total, "skipped": skipped,
                                   "seconds": round(secs, 1)}
        logger.info(
            "DaosL2Adapter start-up scan %s: %d objects, %.1f GiB already in %s "
            "(%d other entries skipped) in %.1f s; capacity %.1f GiB",
            state, len(keys), total / (1 << 30), self._root, skipped, secs,
            self._max_capacity_bytes / (1 << 30))
        if self._max_capacity_bytes and total > self._max_capacity_bytes:
            logger.warning(
                "DaosL2Adapter: %.1f GiB from earlier runs exceeds max_capacity_gb "
                "%.1f; eviction will delete the excess",
                total / (1 << 30), self._max_capacity_bytes / (1 << 30))

    def _scan_note(self, key: ObjectKey) -> None:
        """Called *before* a store writes or a delete removes ``key``: if the
        scan has not filtered yet it drops the name, if it has, the scan
        listed the container before this write/remove and did not see it."""
        if self._scan_seen is None:
            return
        with self._scan_lock:
            if self._scan_seen is not None:
                self._scan_seen.add(_key_to_name(key))

    def register_listener(self, listener) -> None:
        """Register, and replay the scan's keys if it already finished."""
        with self._scan_lock:
            super().register_listener(listener)
            if self._scanned and self._scanned[0]:
                try:
                    listener.on_l2_keys_stored(*self._scanned)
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
        """Returns bytes written (>0), 0 if skipped (already present), -1 on error."""
        key, obj = item
        path = self._path(key)
        try:
            src, n = self._cbuf(obj)
            have = self._dfs.stat_size(path)
            if have == n:
                return 0
            self._scan_note(key)
            h = self._dfs.open_rdwr_create(path)
            try:
                wrote = self._dfs.write_obj_from(h, 0, n, src)
            finally:
                self._dfs.close_obj(h)
            if wrote != n:
                logger.warning("daos store short write %s: %d/%d", path, wrote, n)
                self._dfs.remove(path)
                return -1
            return n
        except (DaosError, OSError, ValueError) as e:
            logger.warning("daos store failed %s: %s", path, e)
            self._note_error("store", e)
            return -1

    def _execute_store(self, keys, objects, tid: L2TaskId) -> None:
        t0 = time.monotonic()
        success = True
        total = 0
        stored_keys: List[ObjectKey] = []
        sizes: List[int] = []
        try:
            results = self._map(self._store_one, list(zip(keys, objects)))
            for key, r in zip(keys, results):
                if r < 0:
                    success = False
                    self._stats["store_failed_keys"] += 1
                elif r == 0:
                    self._stats["store_skipped"] += 1
                else:
                    total += r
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
        if expected is not None and size != expected:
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
                        self._locks[key] = self._locks.get(key, 0) + 1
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
                n = self._locks.get(key, 0) - 1
                if n <= 0:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = n

    # -- load ---------------------------------------------------------------
    def submit_load_task(
        self, keys: List[ObjectKey], objects: List["Any"]
    ) -> L2TaskId:
        tid = self._new_task_id()
        self._tasks.submit(self._execute_load, list(keys), list(objects), tid)
        return tid

    def _load_one(self, item) -> bool:
        key, obj = item
        path = self._path(key)
        try:
            dst, n = self._cbuf(obj)
            h = self._dfs.open_rdonly(path)
            try:
                got = self._dfs.read_obj_into(h, 0, n, dst)
            finally:
                self._dfs.close_obj(h)
            if got != n:
                logger.warning("daos load short read %s: %d/%d", path, got, n)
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
        with self._lock:
            todo = [k for k in keys if self._locks.get(k, 0) == 0]
        deleted: List[ObjectKey] = []
        sizes: List[int] = []
        for key in todo:
            path = self._path(key)
            try:
                size = self._dfs.stat_size(path)
                if size is None:
                    continue
                self._scan_note(key)
                if self._dfs.remove(path):
                    deleted.append(key)
                    sizes.append(size)
            except (DaosError, OSError) as e:
                logger.warning("daos delete failed %s: %s", path, e)
                self._note_error("delete", e)
        if deleted:
            self._stats["deleted"] += len(deleted)
            self._note_ok()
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

    def close(self) -> None:
        self._closing = True
        self.wait_scan(30.0)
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
        try:
            self._dfs.close()
        except Exception:  # pragma: no cover
            logger.exception("daos close failed")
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
