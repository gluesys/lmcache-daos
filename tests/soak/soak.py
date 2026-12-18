# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Long-running store / load / delete load with every read verified.

    python3 tests/soak/soak.py --pool P --cont C --layer adapter \
        --hours 8 --target-gib 800 --out /path/results

Run one per client node against the same container. See README.md here for
what it checks, what stops it, and how to read the output.

The run keeps no state of its own. What exists is learned from a listing of
the container and what each object must contain is rebuilt from its name
(content.py), so a run that is killed -- by a crash, or by a scheduler's time
limit -- is simply continued by the next one, which also verifies whatever the
dead one left half-written.
"""

import argparse
import json
import os
import random
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_HERE)))

import content  # noqa: E402

MIB = 1 << 20
GIB = 1 << 30
RACE_NODE = 0xFF          # node byte of kids that every node derives the same
RACE_BUCKET_S = 30
RACE_KIDS = 16

# What ends a run as FAILED. Everything else is counted and reported.
FATAL = ("corrupt", "lost", "unreadable", "truncated", "hung", "error")


class Config:
    def __init__(self, **kw):
        self.duration_s = 60.0
        self.target_bytes = 1 * GIB
        self.sizes = [(28 * MIB, 50), (42 * MIB, 20), (112 * MIB, 15),
                      (203 * MIB, 10), (1 * MIB, 5)]
        self.writers = 4
        self.readers = 8
        self.write_bps = 0.0            # 0 = unlimited
        self.read_bps = 0.0
        self.race_frac = 0.05
        self.race_spread_s = 0.03       # read-vs-delete: the delete starts 0..this after the read
        self.exclusive = False          # nobody else deletes: a vanished object is lost
        self.op_timeout_s = 300.0
        self.torn_grace_s = 120.0
        self.probe_interval_s = 5.0
        self.report_interval_s = 60.0
        # Short on purpose: between scans a node does not see what the others
        # wrote, so the container can overshoot --target-gib by their write
        # rate times this. A listing is one readdir of a few thousand names.
        self.rescan_interval_s = 30.0
        self.pool_free_min = 0.25
        self.target_free_min = 0.15
        self.lat_factor = 10.0
        self.lat_floor_s = 0.020
        self.lat_baseline_s = 0.0       # 0 = learn from the first probes
        self.stop_file = None
        self.out_dir = None
        self.node = None
        self.seed = None
        for k, v in kw.items():
            if not hasattr(self, k):
                raise TypeError(f"unknown config field {k}")
            setattr(self, k, v)
        if self.node is None:
            self.node = socket.gethostname()
        self.node_id = zlib.crc32(self.node.encode()) % 0xFF   # never RACE_NODE


def parse_sizes(text):
    out = []
    for part in text.split(","):
        mib, _, w = part.partition(":")
        size = int(float(mib) * MIB) & ~1          # the adapter layout is float16
        if size < content.HDR_LEN:
            raise ValueError(f"size too small: {part}")
        out.append((size, float(w or 1)))
    return out


def race_size(kid, sizes):
    """Size of a shared kid: every node must derive the same one."""
    return random.Random(kid).choice([s for s, _ in sizes])


def pct(sorted_vals, q):
    if not sorted_vals:
        return None
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def daos_pool_space(pool, sysname=None, timeout=30):
    """(pool free fraction, emptiest target's free fraction), each taken from
    whichever storage tier is worse off: a pool whose metadata tier is full is
    as full as one whose data tier is. None if it cannot be told -- the caller
    must not read that as "plenty"."""
    cmd = ["daos", "pool", "query", pool, "--json"]
    if sysname:
        cmd += ["--sys-name", sysname]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=timeout, check=True).stdout
        resp = json.loads(raw).get("response") or {}
        tiers = [t for t in resp.get("tier_stats") or [] if t.get("total")]
        ntgt = resp.get("total_targets") or 0
        if not tiers or not ntgt:
            return None
        return (min(t["free"] / t["total"] for t in tiers),
                min(t.get("min", 0) / (t["total"] / ntgt) for t in tiers))
    except Exception:
        return None


class Pacer:
    """Byte-rate limit, scaled by the latency brake's throttle."""

    def __init__(self, bps, engine):
        self.bps = bps
        self.eng = engine
        self.lock = threading.Lock()
        self.next_free = time.monotonic()

    def before(self, nbytes):
        while not self.eng.stop.is_set() and self.eng.throttle <= 0:
            time.sleep(0.2)
        if self.bps <= 0:
            return
        rate = self.bps * max(self.eng.throttle, 1e-3)
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_free)
            self.next_free = start + nbytes / rate
        self.eng.sleep(start - now)

    def after(self, op_seconds):
        """With no byte limit the throttle still has to bite: stretch the gap
        between operations so the duty cycle is ``throttle``."""
        th = self.eng.throttle
        if self.bps <= 0 and 0 < th < 1:
            self.eng.sleep(op_seconds * (1 / th - 1))


class Soak:
    def __init__(self, backend, cfg, space_fn=None, log=print):
        self.be = backend
        self.cfg = cfg
        self.space_fn = space_fn or (lambda: None)
        self.log = log
        self.rng = random.Random(cfg.seed)
        self.stop = threading.Event()
        self.stop_reason = None
        self.lock = threading.Lock()
        self.live = {}                 # (kid, size) -> True if this process stored it whole
        self.ver = 0                   # bumped whenever live changes
        self.base_samples = []         # first probes, to learn the baseline from
        self.live_bytes = 0
        self.gone = {}                 # (kid, size) -> when we deleted it
        self.quarantine = set()        # failed verification; left on disk as evidence
        self.torn = {}                 # (kid, size) -> first seen short
        self.inflight = {}             # thread name -> (op, key, t0, flagged)
        self.ctr = 0
        self.total = {}                # cumulative counters
        self.ival = {}                 # this report interval's counters
        self.lat = {}                  # this interval's latencies, per op
        self.fail_n = 0
        self.throttle = 1.0
        self.pool_brake = False
        self.lat_brake_strikes = 0
        self.probe_hist = []
        self.baseline = cfg.lat_baseline_s or None
        self.space = None
        self.reports = []
        self.t0 = None
        self._tls = threading.local()
        self.wp = Pacer(cfg.write_bps, self)
        self.rp = Pacer(cfg.read_bps, self)
        self._files = {}
        if cfg.out_dir:
            os.makedirs(cfg.out_dir, exist_ok=True)
            tag = f"{cfg.node}-{time.strftime('%Y%m%d-%H%M%S')}"
            for kind in ("metrics", "failures", "events"):
                self._files[kind] = open(
                    os.path.join(cfg.out_dir, f"soak-{kind}-{tag}.jsonl"), "a", buffering=1)
            self.summary_path = os.path.join(cfg.out_dir, f"soak-summary-{tag}.json")
        else:
            self.summary_path = None

    # -- bookkeeping ---------------------------------------------------------
    def sleep(self, seconds):
        if seconds > 0:
            self.stop.wait(seconds)

    def count(self, name, n=1):
        with self.lock:
            self.total[name] = self.total.get(name, 0) + n
            self.ival[name] = self.ival.get(name, 0) + n

    def timing(self, op, seconds):
        with self.lock:
            self.lat.setdefault(op, []).append(seconds)

    def _emit(self, kind, rec):
        rec = dict(rec, ts=round(time.time(), 3), node=self.cfg.node)
        f = self._files.get(kind)
        if f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def event(self, what, **kw):
        self.log(f"[soak] {what} {kw if kw else ''}")
        self._emit("events", dict(event=what, **kw))

    def fail(self, kind, key=None, **kw):
        """A result that must not happen. Recorded with what is needed to look
        for it again; the run goes on, because one bad read is a finding and
        the next thousand say whether it is one object or the cluster."""
        self.count(kind)
        with self.lock:
            self.fail_n += 1
        rec = dict(kind=kind, **kw)
        if key:
            rec.update(kid=f"{key[0]:016x}", size=key[1])
        self._emit("failures", rec)
        self.log(f"[soak] FAILURE {rec}")

    def corrupt(self, key, bad, quarantine=False, **kw):
        """A read that returned the wrong bytes. One shape of it is DAOS
        behaving as built: a read that overlapped a remove comes back at full
        length with the removed chunks zero-filled. Over raw libdfs with a
        direct remove that is expected, so it is counted (``hole_on_delete``)
        and not failed -- provided the object really is gone now. Through a
        backend whose delete is meant to be safe it is exactly the failure
        this harness exists to find."""
        kid, size = key
        if not self.be.delete_is_safe and bad.only_holes:
            try:
                gone = self.be.stat(kid, size) is None
            except Exception:
                gone = False
            if gone:
                self.count("hole_on_delete")
                self._drop(key)
                self._emit("events", dict(event="hole_on_delete", **bad.as_dict(), **kw))
                return
        if quarantine:
            with self.lock:
                self.quarantine.add(key)
            self._drop(key)
        self.fail("corrupt", key, **bad.as_dict(), **kw)

    def _add(self, key, mine=False):
        with self.lock:
            if key in self.quarantine:
                return
            if key not in self.live:
                self.live_bytes += key[1]
                self.ver += 1
            self.live[key] = mine or self.live.get(key, False)

    def _drop(self, key):
        with self.lock:
            if key in self.live:
                del self.live[key]
                self.live_bytes -= key[1]
                self.ver += 1

    def _pick(self):
        with self.lock:
            if not self.live:
                return None
            # dicts have no random access; keep a list and rebuild it only
            # when the set changed.
            snap = getattr(self, "_snap", None)
            if snap is None or snap[0] != self.ver:
                snap = self._snap = (self.ver, list(self.live))
            return snap[1][self.rng.randrange(len(snap[1]))]

    def _new_kid(self):
        with self.lock:
            self.ctr += 1
            return (int(time.time()) << 32) | (self.cfg.node_id << 24) | (self.ctr & 0xFFFFFF)

    def _new_size(self):
        sizes, weights = zip(*self.cfg.sizes)
        return self.rng.choices(sizes, weights)[0]

    def _buf(self, size, slot):
        """This thread's buffer of ``size`` bytes for reads or for writes.

        Reused across operations. The alternative, a new bytearray each time,
        is zero-filled by the interpreter with the GIL held, and that -- not
        the storage -- then sets the pace of the run.
        """
        pool = getattr(self._tls, "pool", None)
        if pool is None:
            pool = self._tls.pool = {}
        buf = pool.get((slot, size))
        if buf is None:
            buf = pool[(slot, size)] = bytearray(size)
        return buf

    def _guard(self, op, key):
        name = threading.current_thread().name
        self.inflight[name] = [op, key, time.monotonic(), False]
        return name

    # -- operations ----------------------------------------------------------
    def do_put(self, key, pacer=True, may_fail=False):
        kid, size = key
        buf = content.build(kid, size, into=self._buf(size, "w"))
        if pacer:
            self.wp.before(size)
        name = self._guard("put", key)
        t0 = time.monotonic()
        try:
            ok = self.be.put(kid, size, buf)
        except Exception as e:
            self._put_error(key, e)
            return False
        finally:
            dt = time.monotonic() - t0
            self.inflight.pop(name, None)
        if not ok:
            # The adapter turns every store exception into "not successful",
            # so this is all that is left of one. Unexplained, it is an error:
            # a run whose stores were all refused has verified nothing and
            # must not pass. Explained is: the caller expects it and retries
            # (the create burst), or the pool is short of space.
            self.count("put_failed")
            if may_fail:
                return False
            if not self.pool_brake:
                self._check_space()
            if self.pool_brake:
                self.count("enospc")
            else:
                self.fail("error", key, op="put", error="store reported failure")
            return False
        self.timing("put", dt)
        self.count("put")
        self.count("put_bytes", size)
        self._add(key, mine=True)
        if pacer:
            self.wp.after(dt)
        return True

    def _put_error(self, key, e):
        errno_ = getattr(e, "rc", None) or getattr(e, "errno", None)
        if errno_ == 28:                       # ENOSPC: stop writing, start trimming
            self.count("enospc")
            if not self.pool_brake:
                self.pool_brake = True
                self.event("brake_pool", why="ENOSPC from a store")
        elif errno_ == 22:                     # EINVAL on create: a known race, measured
            self.count("einval_create")
        else:
            self.fail("error", key, op="put", error=repr(e))

    def do_get(self, key, pacer=True):
        kid, size = key
        if pacer:
            self.rp.before(size)
        mine = self._buf(size, "r")
        content.poison(mine)
        name = self._guard("get", key)
        t0 = time.monotonic()
        try:
            buf = self.be.get(kid, size, mine)
        except Exception as e:
            self.fail("error", key, op="get", error=repr(e))
            return
        finally:
            dt = time.monotonic() - t0
            self.inflight.pop(name, None)
        if buf is None:
            self._miss(key)
            return
        self.timing("get", dt)
        self.count("get")
        self.count("get_bytes", size)
        bad = content.verify(kid, size, buf)
        if bad is not None:
            self.corrupt(key, bad, quarantine=True)
        self.torn.pop(key, None)
        if pacer:
            self.rp.after(dt)

    def _miss(self, key):
        """A miss is the right answer for an object that is gone or not yet
        whole. Work out which this is; the cases left over are the findings."""
        kid, size = key
        try:
            have = self.be.stat(kid, size)
        except Exception as e:
            self.fail("error", key, op="stat", error=repr(e))
            return
        now = time.monotonic()
        if have is None:
            self._drop(key)
            if key in self.gone or not self.cfg.exclusive:
                self.count("miss_gone")
            else:
                self.fail("lost", key, note="nobody deleted it and it is not there")
            return
        if have != size:
            if self.live.get(key) and (kid >> 24) & 0xFF != RACE_NODE:
                # We stored this one and were told it was whole. (A shared
                # race kid is exempt: another node may have deleted it and be
                # storing it again right now.)
                self.fail("truncated", key, on_disk=have)
                with self.lock:
                    self.quarantine.add(key)
                self._drop(key)
                return
            first = self.torn.setdefault(key, now)
            if now - first < self.cfg.torn_grace_s:
                self.count("miss_torn")          # being written right now
                return
            # A writer that died mid-store leaves this, and reading it as a
            # miss is the correct behaviour. Clear it away and say so.
            if self.torn.pop(key, None) is None:
                return                           # another reader got here first
            self.count("torn_reaped")
            self._emit("events", dict(event="torn_reaped", kid=f"{kid:016x}",
                                      size=size, on_disk=have))
            self._drop(key)
            try:
                self.be.delete(kid, size)
            except Exception:
                pass
            return
        # Whole on disk, yet the read said miss.
        try:
            again = self.be.get(kid, size)
        except Exception as e:
            self.fail("error", key, op="get-retry", error=repr(e))
            return
        if again is None:
            if self.be.stat(kid, size) is None:
                self._drop(key)
                self.count("miss_gone")          # deleted between our two looks
            else:
                self.fail("unreadable", key, on_disk=have)
            return
        self.count("miss_transient")
        self._emit("events", dict(event="miss_transient", kid=f"{kid:016x}", size=size))
        bad = content.verify(kid, size, again)
        if bad is not None:
            self.corrupt(key, bad)

    def do_delete(self, key, peer=False):
        kid, size = key
        with self.lock:
            if key in self.gone:
                return                           # one of our threads is on it
            self.gone[key] = time.monotonic()
            mine = self.live.get(key)
        # Last chance to look at an object we stored: if it is deleted before
        # any reader happens to pick it, a store that came up short would go
        # unnoticed. One stat per delete.
        if mine and (kid >> 24) & 0xFF != RACE_NODE:
            try:
                have = self.be.stat(kid, size)
            except Exception:
                have = size
            if have is not None and have != size:
                self.fail("truncated", key, on_disk=have, seen="at delete")
        self._drop(key)
        name = self._guard("delete", key)
        t0 = time.monotonic()
        try:
            was_there = (self.be.delete_as_peer if peer else self.be.delete)(kid, size)
        except Exception as e:
            self.fail("error", key, op="delete", error=repr(e))
            return
        finally:
            dt = time.monotonic() - t0
            self.inflight.pop(name, None)
        self.timing("delete", dt)
        if was_there is None:
            # Still there: a reader on this node holds it. Not ours to count as
            # gone -- put it back and let the deleter come round again.
            self.count("delete_busy")
            with self.lock:
                self.gone.pop(key, None)
            self._add(key)
            return
        self.count("delete" if was_there else "delete_gone")
        if not was_there and self.cfg.exclusive:
            self.fail("lost", key, note="went to delete it and it was not there")
        if was_there:
            self.count("delete_bytes", size)

    # -- deliberate races ----------------------------------------------------
    def race_shared_put(self):
        """Two nodes storing the same key at once. They derive the kid from the
        clock, so nodes collide without talking to each other."""
        bucket = int(time.time()) // RACE_BUCKET_S * RACE_BUCKET_S
        kid = (bucket << 32) | (RACE_NODE << 24) | self.rng.randrange(RACE_KIDS)
        self.count("race_shared_put")
        self.do_put((kid, race_size(kid, self.cfg.sizes)))

    def race_create_burst(self, n=8):
        """Many creates in one directory in the same instant: the pattern that
        gave dfs_sys_open EINVAL once in 160 on the perf testbed."""
        keys = [(self._new_kid(), MIB) for _ in range(n)]
        barrier = threading.Barrier(n)

        def one(key):
            barrier.wait(timeout=30)
            if not self.do_put(key, pacer=False, may_fail=True):
                self.count("burst_put_failed")
                if self.do_put(key, pacer=False):   # the mitigation is a retry
                    self.count("burst_retry_ok")
        self.count("race_create_burst")
        ts = [threading.Thread(target=one, args=(k,), name=f"soak-burst-{i}", daemon=True)
              for i, k in enumerate(keys)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(self.cfg.op_timeout_s)

    def race_read_delete(self):
        """Read an object while another cache server deletes it. Whole and
        right, or a miss; never anything in between.

        On an object stored a moment ago, because that is where the defect
        this guards against lives: racing reads against removes at one write
        load, 8 holes in 9,600 at under a second old, 3 at one second, none
        at three seconds or more. Picking a live object instead -- tens of
        seconds old here -- ran 8,600 races without one and proved nothing.
        """
        key = fresh = None
        if not self.pool_brake and not self.stop.is_set():
            fresh = (self._new_kid(), self._new_size())
        else:
            key = self._pick()               # no room to write: an old one
            if key is None:
                return
        # The read is paid for like any other -- the rate limit, and the
        # latency brake's full stop -- and before the object is written, so
        # that waiting for the budget does not age it.
        self.rp.before((fresh or key)[1])
        if self.stop.is_set():
            return
        if fresh is not None:
            # The wait may have been long. If the pool ran short meanwhile,
            # writes are stopped, this one included; the trial is dropped.
            if self.pool_brake:
                self.count("race_skipped_pool_brake")
                return
            if not self.do_put(fresh):
                return
            key = fresh
            # A store that came up short would pass below for an ordinary
            # miss, and the delete would then remove the evidence.
            name = self._guard("stat", key)
            try:
                have = self.be.stat(*key)
            except Exception:
                have = key[1]
            finally:
                self.inflight.pop(name, None)
            if have is not None and have != key[1]:
                self.fail("truncated", key, on_disk=have, seen="before the race")
                return
        self.count("race_read_delete")
        # The delete has to land *inside* the read to matter; spread it over
        # the time a read takes rather than starting the two together.
        delay = self.rng.random() * self.cfg.race_spread_s

        def late_delete():
            time.sleep(delay)
            self.do_delete(key, True)
        t = threading.Thread(target=late_delete,
                             name=f"soak-rd-{self.ctr}", daemon=True)
        t.start()
        kid, size = key
        try:
            buf = self.be.get(kid, size)
        except Exception as e:
            self.fail("error", key, op="get-vs-delete", error=repr(e))
            buf = None
        if buf is not None:
            bad = content.verify(kid, size, buf)
            if bad is not None:
                self.corrupt(key, bad, race="read_delete")
        t.join(self.cfg.op_timeout_s)

    # -- workers -------------------------------------------------------------
    def _writer(self):
        while not self.stop.is_set():
            if self.pool_brake or self.live_bytes >= self.cfg.target_bytes:
                self.sleep(0.5)
                continue
            r = self.rng.random()
            if r < self.cfg.race_frac / 2:
                self.race_shared_put()
            elif r < self.cfg.race_frac:
                self.race_create_burst()
            else:
                self.do_put((self._new_kid(), self._new_size()))

    def _reader(self):
        while not self.stop.is_set():
            if self.rng.random() < self.cfg.race_frac:
                self.race_read_delete()
                continue
            key = self._pick()
            if key is None:
                self.sleep(0.2)
                continue
            self.do_get(key)

    def _deleter(self):
        while not self.stop.is_set():
            # Trim to a little under the target and start early, so that the
            # writers always find room. Waiting until the target is exceeded
            # made the turnover rate a property of this loop's hysteresis
            # (0.5 GB/s) rather than of --write-gbps or the storage.
            limit = self.cfg.target_bytes * (0.5 if self.pool_brake else 0.95)
            if self.live_bytes <= limit:
                self.sleep(0.05)
                continue
            with self.lock:
                oldest = sorted(self.live, key=lambda k: k[0] >> 32)[:32]
            for key in oldest:
                if self.stop.is_set() or self.live_bytes <= limit * 0.95:
                    break
                self.do_delete(key)

    # -- monitor -------------------------------------------------------------
    def rescan(self, first=False):
        """Adopt what is in the container: other nodes' objects, and at start
        whatever an earlier run left."""
        try:
            seen = set(self.be.scan())
        except Exception as e:
            self.fail("error", None, op="scan", error=repr(e))
            return
        now = time.monotonic()
        with self.lock:
            for key in seen:
                if (key not in self.live and key not in self.quarantine
                        and now - self.gone.get(key, -1e9) > 60):
                    self.live[key] = False
                    self.live_bytes += key[1]
            missing = [] if first else [
                k for k in self.live if k not in seen and k not in self.gone
                and (k[0] >> 32) < time.time() - 60]
            if not self.cfg.exclusive:
                # Another node deleted them: that is its business.
                for key in missing:
                    del self.live[key]
                    self.live_bytes -= key[1]
                missing = []
            self.ver += 1
            for key in [k for k, t in self.gone.items() if now - t > 600]:
                del self.gone[key]
            n, b = len(self.live), self.live_bytes
        # Alone in the container, an object that is no longer listed is one
        # nobody deleted. Look before saying so -- the listing is a moment
        # old -- and leave alone what one of our own threads took meanwhile.
        for key in missing:
            try:
                there = self.be.stat(*key) is not None
            except Exception:
                there = True
            with self.lock:
                if there or key in self.gone or key not in self.live:
                    continue
                del self.live[key]
                self.live_bytes -= key[1]
                self.ver += 1
            self.fail("lost", key, note="was listed, is no longer; nobody deleted it")
        if first:
            self.event("adopted", objects=n, gib=round(b / GIB, 2))

    def _probe(self):
        name = self._guard("probe", None)
        try:
            w, r = self.be.probe()
        except Exception as e:
            self.count("probe_error")
            self._emit("events", dict(event="probe_error", error=repr(e)))
            return
        finally:
            self.inflight.pop(name, None)
        self.timing("probe_w", w)
        self.timing("probe_r", r)
        self.probe_hist.append(w + r)
        del self.probe_hist[:-12]
        if self.baseline is None:
            self.base_samples.append(w + r)
            if len(self.base_samples) < 24:
                return
            self.baseline = statistics.median(self.base_samples)
            self.event("probe_baseline", ms=round(self.baseline * 1e3, 3))
        self._latency_brake()

    def _latency_brake(self):
        if self.baseline is None or len(self.probe_hist) < 6:
            return
        limit = max(self.cfg.lat_factor * self.baseline, self.cfg.lat_floor_s)
        now = statistics.median(self.probe_hist)
        if now > limit:
            self.lat_brake_strikes += 1
            if self.lat_brake_strikes % 6 == 1:            # every ~30 s it persists
                new = 0.5 if self.throttle >= 1 else (
                    self.throttle / 2 if self.throttle > 0.125 else 0.0)
                if new != self.throttle:
                    self.throttle = new
                    self.count("brake_latency")
                    self.event("brake_latency", throttle=new,
                               probe_ms=round(now * 1e3, 2), limit_ms=round(limit * 1e3, 2))
        elif now < limit / 2:
            self.lat_brake_strikes = 0
            if self.throttle < 1:
                self.throttle = min(1.0, max(self.throttle, 0.0625) * 2)
                self.event("brake_latency_release", throttle=self.throttle)

    def _check_space(self):
        sp = self.space_fn()
        self.space = sp
        if sp is None:
            self.count("space_unknown")
            return
        pool_free, tgt_free = sp
        low = pool_free < self.cfg.pool_free_min or tgt_free < self.cfg.target_free_min
        ok = (pool_free > self.cfg.pool_free_min + 0.02
              and tgt_free > self.cfg.target_free_min + 0.02)
        if low and not self.pool_brake:
            self.pool_brake = True
            self.count("brake_pool")
            self.event("brake_pool", pool_free=round(pool_free, 4),
                       target_free_min=round(tgt_free, 4))
        elif ok and self.pool_brake:
            self.pool_brake = False
            self.event("brake_pool_release", pool_free=round(pool_free, 4))

    def _check_hung(self):
        now = time.monotonic()
        for name, rec in list(self.inflight.items()):
            op, key, t0, flagged = rec
            if not flagged and now - t0 > self.cfg.op_timeout_s:
                rec[3] = True
                self.fail("hung", key, op=op, thread=name,
                          seconds=round(now - t0, 1),
                          note="call has not returned; the thread is lost")
                if op in ("probe", "rescan", "space"):
                    # The brakes are fed by these. Without them the load would
                    # run on blind, on whatever they said last.
                    self.finish("the %s call hung" % op)

    def _proc(self):
        rss = 0
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
            fds = len(os.listdir("/proc/self/fd"))
        except OSError:
            fds = 0
        return rss, threading.active_count(), fds

    def report(self):
        with self.lock:
            ival, self.ival = self.ival, {}
            lat, self.lat = self.lat, {}
            total = dict(self.total)
            live_n, live_b = len(self.live), self.live_bytes
        span = self.cfg.report_interval_s
        rss, nthr, fds = self._proc()
        rec = {
            "elapsed_s": round(time.monotonic() - self.t0, 1), "layer": self.be.layer,
            "put": ival.get("put", 0), "get": ival.get("get", 0),
            "delete": ival.get("delete", 0),
            "put_gbps": round(ival.get("put_bytes", 0) / span / 1e9, 3),
            "get_gbps": round(ival.get("get_bytes", 0) / span / 1e9, 3),
            "live_objects": live_n, "live_gib": round(live_b / GIB, 2),
            "rss_kb": rss, "threads": nthr, "fds": fds,
            "throttle": self.throttle, "pool_brake": self.pool_brake,
            "pool_free": None if not self.space else round(self.space[0], 4),
            "target_free_min": None if not self.space else round(self.space[1], 4),
            "lat_ms": {}, "total": total, "failures": self.fail_n,
        }
        for op, vals in lat.items():
            vals.sort()
            rec["lat_ms"][op] = {q: round(pct(vals, f) * 1e3, 3) for q, f in
                                 (("p50", 0.5), ("p99", 0.99), ("p999", 0.999))}
            rec["lat_ms"][op]["max"] = round(vals[-1] * 1e3, 3)
        st = self.be.status()
        if st:
            rec["backend"] = {k: st[k] for k in ("healthy", "inflight_tasks", "locked_keys",
                                                 "bytes_used", "error") if k in st}
        self.reports.append(rec)
        self._emit("metrics", rec)
        self.log(f"[soak] t={rec['elapsed_s']:.0f}s put {rec['put_gbps']} get "
                 f"{rec['get_gbps']} GB/s live {rec['live_gib']} GiB/{live_n} "
                 f"rss {rss // 1024} MiB fail {self.fail_n} thr {self.throttle}")

    def _monitor(self):
        """Ends the run and notices calls that do not return. It makes no
        call to the storage itself: when the storage stops answering, this
        is the thread that has to go on running."""
        cfg = self.cfg
        nxt_report = self.t0 + cfg.report_interval_s
        while not self.stop.is_set():
            self.sleep(min(cfg.probe_interval_s, 1.0))
            now = time.monotonic()
            if cfg.stop_file and os.path.exists(cfg.stop_file):
                self.finish("stop file")
            if now - self.t0 >= cfg.duration_s:
                self.finish("duration reached")
            self._check_hung()
            if self.stop.is_set():
                break
            if now >= nxt_report:
                nxt_report = now + cfg.report_interval_s
                self.report()

    def _prober(self):
        """Everything periodic that does talk to the storage: the latency
        probe, the rescan, the space query. Each under the watchdog; if one
        hangs, the monitor reports it and the load keeps the brakes it had."""
        cfg = self.cfg
        nxt_scan = self.t0 + cfg.rescan_interval_s
        nxt_space = self.t0 + cfg.report_interval_s
        while not self.stop.is_set():
            self.sleep(cfg.probe_interval_s)
            if self.stop.is_set():
                break
            self._probe()
            now = time.monotonic()
            if now >= nxt_scan:
                nxt_scan = now + cfg.rescan_interval_s
                name = self._guard("rescan", None)
                try:
                    self.rescan()
                finally:
                    self.inflight.pop(name, None)
            if now >= nxt_space:
                nxt_space = now + cfg.report_interval_s
                name = self._guard("space", None)
                try:
                    self._check_space()
                finally:
                    self.inflight.pop(name, None)

    def finish(self, why):
        if not self.stop.is_set():
            self.stop_reason = why
            self.stop.set()

    # -- run -----------------------------------------------------------------
    def run(self):
        cfg = self.cfg
        self.t0 = time.monotonic()
        self.event("start", layer=self.be.layer, target_gib=round(cfg.target_bytes / GIB, 2),
                   writers=cfg.writers, readers=cfg.readers, hours=round(cfg.duration_s / 3600, 3))
        self.rescan(first=True)
        self._check_space()
        if self.space is not None:
            self.event("space", pool_free=round(self.space[0], 4),
                       target_free_min=round(self.space[1], 4))
        threads = [threading.Thread(target=self._monitor, name="soak-monitor", daemon=True),
                   threading.Thread(target=self._prober, name="soak-prober", daemon=True),
                   threading.Thread(target=self._deleter, name="soak-deleter", daemon=True)]
        threads += [threading.Thread(target=self._writer, name=f"soak-w{i}", daemon=True)
                    for i in range(cfg.writers)]
        threads += [threading.Thread(target=self._reader, name=f"soak-r{i}", daemon=True)
                    for i in range(cfg.readers)]
        for t in threads:
            t.start()
        while not self.stop.is_set():
            self.stop.wait(1.0)
        deadline = time.monotonic() + min(cfg.op_timeout_s, 120)
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        stuck = [t.name for t in threads if t.is_alive()]
        if stuck:
            self.event("threads_did_not_stop", threads=stuck)
        self.report()
        return self.summary()

    def summary(self):
        t = dict(self.total)
        checks = {k: {"value": t.get(k, 0), "ok": t.get(k, 0) == 0} for k in FATAL}
        reps = [r for r in self.reports if r["throttle"] >= 1 and not r["pool_brake"]]
        n = len(reps)

        def drift(op):
            vals = [r["lat_ms"][op]["p99"] for r in reps if op in r["lat_ms"]]
            # Fewer than this and the quartiles are a handful of intervals:
            # noise, not a trend.
            if len(vals) < 24:
                return None
            q = len(vals) // 4
            first, last = statistics.median(vals[:q]), statistics.median(vals[-q:])
            return {"first_ms": first, "last_ms": last,
                    "change": round(last / first - 1, 3) if first > 0 else None}

        for op in ("get", "put"):
            d = drift(op)
            checks[f"p99_drift_{op}"] = (
                {"value": None, "ok": None, "note": "run too short to judge"} if d is None
                else dict(d, value=d["change"], ok=d["change"] is not None and d["change"] <= 0.20))
        rss = [r["rss_kb"] for r in self.reports if r["rss_kb"]]
        if len(rss) >= 30:
            a = statistics.median(rss[len(rss) // 10: len(rss) // 4])
            b = statistics.median(rss[-max(1, len(rss) * 15 // 100):])
            grow = b - a
            checks["rss_growth"] = {"early_kb": a, "late_kb": b, "value": grow,
                                    "ok": grow <= max(0.10 * a, 200 * 1024)}
        else:
            checks["rss_growth"] = {"value": None, "ok": None, "note": "run too short to judge"}
        verdict = "FAILED" if any(c["ok"] is False for c in checks.values()) else "PASSED"
        out = {
            "verdict": verdict, "node": self.cfg.node, "layer": self.be.layer,
            "stop_reason": self.stop_reason,
            "elapsed_s": round(time.monotonic() - self.t0, 1),
            "checks": checks, "totals": t, "reports": n,
            "live_objects": len(self.live), "live_gib": round(self.live_bytes / GIB, 2),
            "quarantined": [f"{k:016x}-{s:x}" for k, s in sorted(self.quarantine)],
            "known_issue_counters": {k: t.get(k, 0) for k in
                                     ("einval_create", "burst_retry_ok", "miss_transient",
                                      "torn_reaped",
                                      "probe_error", "space_unknown", "brake_latency",
                                      "brake_pool", "enospc")},
        }
        if self.summary_path:
            with open(self.summary_path, "w") as f:
                json.dump(out, f, indent=1, ensure_ascii=False)
        for f in self._files.values():
            f.close()
        self._files = {}
        self.log(f"[soak] {verdict} after {out['elapsed_s']}s ({self.stop_reason}); "
                 + ", ".join(f"{k}={c['value']}" for k, c in checks.items()))
        return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--pool", default=os.environ.get("DAOS_TEST_POOL"))
    ap.add_argument("--cont", default=os.environ.get("DAOS_TEST_CONT"))
    ap.add_argument("--sys-name", default=None)
    ap.add_argument("--layer", choices=("adapter", "dfs"), default="adapter")
    ap.add_argument("--root", default=None, help="directory in the container "
                    "(default /soak-mp for adapter, /soak for dfs)")
    ap.add_argument("--per-thread-handles", action="store_true", help="dfs layer only")
    ap.add_argument("--delete-grace", type=float, default=None, help="adapter layer: "
                    "delete_grace_s to give the adapter (default: the adapter's own)")
    ap.add_argument("--verify-checksum", action="store_true", default=None,
                    help="adapter layer: turn the adapter's CRC trailer on")
    ap.add_argument("--hours", type=float, default=1.0)
    ap.add_argument("--target-gib", type=float, required=True,
                    help="bytes this soak keeps in the container, all nodes together")
    ap.add_argument("--sizes", default="28:50,42:20,112:15,203:10,1:5",
                    help="object sizes, MiB:weight,...")
    ap.add_argument("--writers", type=int, default=4)
    ap.add_argument("--readers", type=int, default=8)
    ap.add_argument("--write-gbps", type=float, default=0.0, help="0 = unlimited")
    ap.add_argument("--read-gbps", type=float, default=0.0, help="0 = unlimited")
    ap.add_argument("--race-frac", type=float, default=0.05)
    ap.add_argument("--exclusive", action="store_true",
                    help="this is the only process deleting: a vanished object is a failure")
    ap.add_argument("--op-timeout", type=float, default=300.0)
    ap.add_argument("--pool-free-min", type=float, default=0.25)
    ap.add_argument("--target-free-min", type=float, default=0.15)
    ap.add_argument("--lat-factor", type=float, default=10.0)
    ap.add_argument("--lat-floor-ms", type=float, default=20.0)
    ap.add_argument("--stop-file", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-space-check", action="store_true",
                    help="do not query pool space (then only --target-gib bounds the run)")
    a = ap.parse_args(argv)
    if not a.pool or not a.cont:
        ap.error("--pool and --cont (or DAOS_TEST_POOL / DAOS_TEST_CONT) are required")

    cfg = Config(duration_s=a.hours * 3600, target_bytes=int(a.target_gib * GIB),
                 sizes=parse_sizes(a.sizes), writers=a.writers, readers=a.readers,
                 write_bps=a.write_gbps * 1e9, read_bps=a.read_gbps * 1e9,
                 race_frac=a.race_frac, exclusive=a.exclusive, op_timeout_s=a.op_timeout,
                 pool_free_min=a.pool_free_min, target_free_min=a.target_free_min,
                 lat_factor=a.lat_factor, lat_floor_s=a.lat_floor_ms / 1e3,
                 stop_file=a.stop_file, out_dir=a.out)
    import backends
    if a.layer == "adapter":
        be = backends.AdapterBackend(a.pool, a.cont, root=a.root or "/soak-mp",
                                     sysname=a.sys_name, workers=a.writers + a.readers,
                                     op_timeout=a.op_timeout * 2,
                                     delete_grace=a.delete_grace,
                                     verify_checksum=a.verify_checksum)
    else:
        be = backends.DfsBackend(a.pool, a.cont, root=a.root or "/soak",
                                 sysname=a.sys_name, per_thread=a.per_thread_handles)
    space = None if a.no_space_check else (lambda: daos_pool_space(a.pool, a.sys_name))
    eng = Soak(be, cfg, space_fn=space)
    if space is not None and space() is None:
        print("[soak] cannot read pool space with `daos pool query --json`; refusing to "
              "run unbounded. Fix that or pass --no-space-check.", file=sys.stderr)
        return 2
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda s, f: eng.finish(f"signal {s}"))
    try:
        out = eng.run()
    finally:
        be.close()
    return 0 if out["verdict"] == "PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
