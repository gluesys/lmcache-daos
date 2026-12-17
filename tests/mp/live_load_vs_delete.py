# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Two adapters on one root, as two cache servers share one container: one
loads a key while the other deletes it. Needs a real DAOS container.

A load may hit or miss. It may never hit with bytes other than those stored.
With verify_checksum off that happens about once in 500 overlapping loads
(DAOS returns the full length with zero-filled chunks); with it on, those
loads show up as load_checksum_mismatch and the hit-with-wrong-bytes count
stays 0.

    DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/mp/live_load_vs_delete.py
    CKSUM=0 ...        the bare-payload layout, to see the defect
    T=12 N=400 ...     threads, trials per thread
    BENCH=1 ...        load throughput only, checksum on vs off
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


def adapter(cksum, root=ROOT):
    cfg = DaosL2AdapterConfig.from_dict({
        "type": "daos", "pool": POOL, "container": CONT, "root": root,
        "sys": os.environ.get("DAOS_SYS") or None, "workers": 4,
        "verify_checksum": cksum, "status_interval_s": 0})
    return DaosL2Adapter(cfg)


def payload(seed):
    # No zero bytes anywhere, so a zero-filled chunk cannot pass for data.
    one = bytes(random.Random(seed).choices(range(1, 256), k=1 << 16))
    return bytearray(one * (SIZE >> 16))


def race(cksum):
    a, b = adapter(cksum), adapter(cksum)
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
    st = a.report_status()
    print("verify_checksum=%s %s  checksum_mismatch=%d no_trailer=%d errors=%d" % (
        cksum, res, st["load_checksum_mismatch"], st["load_no_trailer"], st["errors"]))
    a.close()
    b.close()
    return res["HIT_WRONG"]


def bench():
    for cksum in (False, True, False, True):
        a = adapter(cksum, ROOT + "-bench")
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
        print("verify_checksum=%s load: %s" % (cksum, ", ".join(out)))
        a.delete(keys)
        a.close()


if __name__ == "__main__":
    if os.environ.get("BENCH") == "1":
        bench()
        sys.exit(0)
    sys.exit(1 if race(os.environ.get("CKSUM", "1") == "1") else 0)
