# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Two adapters on one root, as two cache servers share one container: one
loads a key while the other deletes it. Needs a real DAOS container.

Each key is stored a moment before the race on it, which is the only case
the defect has been seen in (none in 28,800 races on objects 3 s or older).

A load may hit or miss. It may never hit with bytes other than those stored.
With a direct remove (GRACE=0) that happens about once in 500 overlapping
loads: DAOS returns the full length with zero-filled chunks. With the
default deferred delete it does not happen; with CKSUM=1 it is caught as
load_checksum_mismatch.

    DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/mp/live_load_vs_delete.py
    GRACE=0 ...        remove at once, to see the defect
    CKSUM=1 ...        CRC trailer
    T=12 N=400 ...     threads, trials per thread
    BENCH=1 ...        load throughput: default, GRACE=0, CKSUM=1
"""

import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from lmcache.v1.distributed.api import ObjectKey  # noqa: E402

from lmcache_daos.mp.l2_adapter import DaosL2Adapter, DaosL2AdapterConfig  # noqa: E402

POOL, CONT = os.environ["DAOS_TEST_POOL"], os.environ["DAOS_TEST_CONT"]
SIZE = int(os.environ.get("SIZE_MIB", "28")) << 20
T = int(os.environ.get("T", "12"))
N = int(os.environ.get("N", "400"))
ROOT = "/mp-live-lvd"


class Obj:
    def __init__(self, data):
        self.buf = data

    @property
    def byte_array(self):
        return memoryview(self.buf)


def key(w, i):
    return ObjectKey(chunk_hash=(w << 32 | i).to_bytes(32, "big"), model_name="live",
                     kv_rank=0, object_group_id=0, cache_salt="")


def adapter(cksum, grace, root=ROOT):
    cfg = DaosL2AdapterConfig.from_dict({
        "type": "daos", "pool": POOL, "container": CONT, "root": root,
        "sys": os.environ.get("DAOS_SYS") or None, "workers": 4,
        "verify_checksum": cksum, "delete_grace_s": grace, "status_interval_s": 0})
    return DaosL2Adapter(cfg)


def payload(seed):
    # No zero bytes anywhere, so a zero-filled chunk cannot pass for data.
    one = bytes(random.Random(seed).choices(range(1, 256), k=1 << 16))
    return bytearray(one * (SIZE >> 16))


def race(cksum, grace):
    a, b = adapter(cksum, grace), adapter(cksum, grace)
    res = {"hit_ok": 0, "miss": 0, "HIT_WRONG": 0, "store_failed": 0}
    lock = threading.Lock()

    def worker(w):
        rng = random.Random(w)
        data = payload(w)
        want = bytes(data)
        dst = Obj(bytearray(SIZE))
        for i in range(N):
            k = key(w, i)
            if a._store_one((k, Obj(data))) < 0:
                with lock:
                    res["store_failed"] += 1
                continue
            dst.buf[:] = b"\xff" * SIZE            # nothing of the last trial left
            timer = threading.Timer(rng.random() * 0.03, b.delete, args=([k],))
            timer.start()
            ok = a._load_one((k, dst))
            timer.join()
            kind = "miss" if not ok else ("hit_ok" if dst.buf == want else "HIT_WRONG")
            with lock:
                res[kind] += 1

    ts = [threading.Thread(target=worker, args=(w,)) for w in range(T)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    st, sb = a.report_status(), b.report_status()
    print("grace=%g verify_checksum=%s %s  checksum_mismatch=%d trashed=%d errors=%d" % (
        grace, cksum, res, st["load_checksum_mismatch"], sb["trashed"], st["errors"]))
    if grace > 0:
        # Space must come back: wait out the grace period and look.
        deadline = time.monotonic() + grace * 2 + 30
        left = None
        while time.monotonic() < deadline:
            left = len(a._dfs.listdir(a._trash))
            if left == 0:
                break
            time.sleep(1)
        print("trash after the grace period: %d entries (reaped a=%d b=%d)" % (
            left, a.report_status()["reaped"], b.report_status()["reaped"]))
        if left:
            res["HIT_WRONG"] += 1
    a.close()
    b.close()
    # A run that did not race is not a pass: every store must have worked,
    # every trial must be accounted for, and both outcomes must have occurred
    # (all hits means no delete landed in time, all misses means no read did).
    done = res["hit_ok"] + res["miss"] + res["HIT_WRONG"]
    if res["store_failed"] or done != T * N or not res["hit_ok"] or not res["miss"]:
        print("NOT A VALID RUN: %d of %d trials raced, %d stores failed" % (
            done, T * N, res["store_failed"]))
        return 1
    return res["HIT_WRONG"]


def bench():
    for cksum, grace in ((False, 10), (False, 0), (True, 10), (False, 10), (False, 0), (True, 10)):
        a = adapter(cksum, grace, ROOT + "-bench")
        keys = [key(99, i) for i in range(64)]
        data = payload(7)
        for k in keys:
            assert a._store_one((k, Obj(data))) >= 0
        out = []
        for threads in (1, 8, 16):
            def run():
                dst = Obj(bytearray(SIZE))
                for k in keys:
                    assert a._load_one((k, dst))
            ts = [threading.Thread(target=run) for _ in range(threads)]
            t0 = time.perf_counter()
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            out.append("%d thr %.1f GB/s" % (
                threads, threads * len(keys) * SIZE / (time.perf_counter() - t0) / 1e9))
        print("grace=%g verify_checksum=%s load: %s" % (grace, cksum, ", ".join(out)))
        a._grace = 0                        # bench objects: remove at once
        a.delete(keys)
        a.close()


if __name__ == "__main__":
    if os.environ.get("BENCH") == "1":
        bench()
        sys.exit(0)
    sys.exit(1 if race(os.environ.get("CKSUM", "0") == "1",
                       float(os.environ.get("GRACE", "10"))) else 0)
