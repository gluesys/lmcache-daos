# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""A store that runs out of space part-way. Needs a real DAOS container on a
pool it may fill: use a small pool of its own, never a shared one.

A DFS write that fails with ENOSPC does not undo the chunks that landed. When
the one that sets the size is among them, the object is left at its full
length with zero-filled chunks. The question is whether any server can then
take it for stored KV.

Two adapters on one root, as two cache servers share a container:

  1. fill   A stores distinct keys from T threads until stores fail (FAILS of
            them, or MAX_TRIES attempts in all), while READERS threads on B
            load keys already stored;
  2. check  every key whose store reported success is loaded on B: it must
            come back whole. Then, for each failed key, B looks it up and, on
            a hit, loads it;
  3. again  room is made (every stored key removed, WAIT_S for DAOS to give
            the space back) and A stores each failed key once more, then loads
            it.

A miss is always a right answer. A hit with other bytes than were stored is
the defect (WRONG in any of the counts); so is a store in step 3 that reports
the key already there when no whole object is (SKIPPED_NOT_WHOLE).

Measured on DAOS 2.8.0 (4 ranks, RP_2GX, 1 MiB chunks, 32 GB pool, 28 MiB
objects): of 67 stores failed with ENOSPC, 36 left a full-length object;
before the fix B hit all 36 with zero-filled chunks and a second store of
each skipped it as already there. With the size set by the last write
(and NO_CLEAR=1, so that nothing tidies up after it), every failed store
left a short object: 67 of 67 at 28 MiB, 65 of 65 with CKSUM=1, 62 and 64
at 1 MiB; B missed them all. With the clean-up on, all 67 were removed.

    DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/mp/live_store_enospc.py
    T=8 SIZE_MIB=28 FAILS=60 ...    threads, object size, failures to collect
    SIZE_KIB=64 NO_CLEAR=1          size in KiB instead; leave failed objects as they are
    CKSUM=1 GRACE=10 WAIT_S=120     adapter settings; seconds to wait for space
    DAOS_SYS=<name>                 DAOS system name when it is not daos_server

Exit status: 0 pass, 1 wrong hits or a skip over an incomplete object, 2 not a
valid run (no store failed).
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
SIZE = (int(os.environ["SIZE_KIB"]) << 10 if os.environ.get("SIZE_KIB")
        else int(os.environ.get("SIZE_MIB", "28")) << 20)
# Leave what failed stores wrote where it is, to see what they leave.
NO_CLEAR = os.environ.get("NO_CLEAR", "0") == "1"
T = int(os.environ.get("T", "8"))
FAILS = int(os.environ.get("FAILS", "60"))
MAX_TRIES = int(os.environ.get("MAX_TRIES", "20000"))
CKSUM = os.environ.get("CKSUM", "0") == "1"
GRACE = float(os.environ.get("GRACE", "10"))
WAIT_S = float(os.environ.get("WAIT_S", "120"))
ROOT = os.environ.get("ROOT", "/mp-live-enospc")


class Obj:
    def __init__(self, data):
        self.buf = data

    @property
    def byte_array(self):
        return memoryview(self.buf)


def key(w, i):
    return ObjectKey(chunk_hash=(w << 32 | i).to_bytes(32, "big"), model_name="live",
                     kv_rank=0, object_group_id=0, cache_salt="")


def payload(seed):
    # No zero bytes anywhere, so a zero-filled chunk cannot pass for data.
    one = bytes(random.Random(seed).choices(range(1, 256), k=1 << 16))
    data = bytearray((one * (SIZE // len(one) + 1))[:SIZE])
    assert len(data) == SIZE, (len(data), SIZE)
    return data


def adapter():
    cfg = DaosL2AdapterConfig.from_dict({
        "type": "daos", "pool": POOL, "container": CONT, "root": ROOT,
        "sys": os.environ.get("DAOS_SYS") or None, "workers": 4,
        "verify_checksum": CKSUM, "delete_grace_s": GRACE, "status_interval_s": 0})
    return DaosL2Adapter(cfg)


def main():
    a, b = adapter(), adapter()
    if NO_CLEAR:
        a._clear_failed_store = lambda *args: None
    data = {w: payload(w) for w in range(T)}
    stored, failed = [], []
    lock = threading.Lock()
    tries = [0]

    def fill(w):
        i = 0
        while True:
            with lock:
                if len(failed) >= FAILS or tries[0] >= MAX_TRIES:
                    return
                tries[0] += 1
            k = key(w, i)
            i += 1
            r = a._store_one((k, Obj(data[w])))
            with lock:
                (failed if r < 0 else stored).append((w, k))

    # Reads alongside the fill, of keys already stored: a hole seen here and
    # not in the read-back after the fill is a read-side fault under
    # pressure; one seen in both is in the data.
    during = {"ok": 0, "miss": 0, "WRONG": 0}
    during_wrong = set()
    filling = threading.Event()
    filling.set()

    def reader(r):
        rng = random.Random(1000 + r)
        dst = Obj(bytearray(SIZE))
        while filling.is_set():
            with lock:
                pick = stored[rng.randrange(len(stored))] if stored else None
            if pick is None:
                time.sleep(0.01)
                continue
            w, k = pick
            dst.buf[:] = b"\xff" * SIZE
            if not b._load_one((k, dst)):
                kind = "miss"
            elif dst.buf == data[w]:
                kind = "ok"
            else:
                kind = "WRONG"
            with lock:
                during[kind] += 1
                if kind == "WRONG":
                    during_wrong.add(k)

    t0 = time.monotonic()
    ts = [threading.Thread(target=fill, args=(w,)) for w in range(T)]
    rs = [threading.Thread(target=reader, args=(r,)) for r in range(int(os.environ.get("READERS", "4")))]
    for t in ts + rs:
        t.start()
    for t in ts:
        t.join()
    filling.clear()
    for t in rs:
        t.join()
    print("reads during the fill: %s" % during)
    st = a.report_status()
    print("fill: %d stored, %d failed in %.0f s; last error: %s" % (
        len(stored), len(failed), time.monotonic() - t0, st.get("last_error")))
    if not failed:
        print("NOT A VALID RUN: no store failed")
        return 2

    # What the failed stores left under their names.
    left = {"none": 0, "short": 0, "full": 0}
    for _, k in failed:
        have = a._dfs.stat_size(a._path(k))
        left["none" if have is None else "full" if have == SIZE + a._tail else "short"] += 1
    print("left behind by the failed stores: %s" % left)

    dst = Obj(bytearray(SIZE))
    # The stores that reported success under the same pressure: every one of
    # them must read back whole.
    ok = {"ok": 0, "miss": 0, "STORED_WRONG": 0}
    wrong_at = []
    for w, k in stored:
        dst.buf[:] = b"\xff" * SIZE
        if not b._load_one((k, dst)):
            ok["miss"] += 1
        elif dst.buf == data[w]:
            ok["ok"] += 1
        else:
            ok["STORED_WRONG"] += 1
            if len(wrong_at) < 5:
                z = [i for i in range(0, SIZE, 1 << 20) if not any(dst.buf[i:i + 4096])]
                wrong_at.append("%d zero MiB of %d, first at %s" % (
                    len(z), SIZE >> 20, z[0] >> 20 if z else "-"))
    print("stored keys read back: %s %s" % (ok, wrong_at))
    if during_wrong:
        again_ok = 0
        for w, k in stored:
            if k in during_wrong:
                dst.buf[:] = b"\xff" * SIZE
                again_ok += bool(b._load_one((k, dst)) and dst.buf == data[w])
        print("keys read wrong during the fill: %d, whole on reading again: %d" % (
            len(during_wrong), again_ok))

    res = {"peer_miss": 0, "peer_hit_ok": 0, "PEER_HIT_WRONG": 0}
    for w, k in failed:
        if not b._lookup_one((k, SIZE)):
            res["peer_miss"] += 1
            continue
        dst.buf[:] = b"\xff" * SIZE
        if not b._load_one((k, dst)):
            res["peer_miss"] += 1
        elif dst.buf == data[w]:
            res["peer_hit_ok"] += 1          # every chunk landed before the error
        else:
            res["PEER_HIT_WRONG"] += 1
    print("peer reads: %s" % res)

    # Make room, then store the failed keys again.
    for _, k in stored:
        try:
            a._dfs.remove(a._path(k))
        except OSError:
            pass
    time.sleep(WAIT_S)
    # A skip is right only for an object that really is whole: one whose
    # every chunk landed before the error. A skip followed by a miss leaves
    # the key unusable until some later store; followed by other bytes, it
    # serves them.
    again = {"rewritten": 0, "skipped_whole": 0, "SKIPPED_NOT_WHOLE": 0, "store_failed": 0,
             "load_miss": 0, "load_ok": 0, "LOAD_WRONG": 0}
    for w, k in failed:
        r = a._store_one((k, Obj(data[w])))
        if r < 0:
            again["store_failed"] += 1
            continue
        if r > 0:
            again["rewritten"] += 1
        dst.buf[:] = b"\xff" * SIZE
        if not a._load_one((k, dst)):
            kind = "load_miss"
        elif dst.buf == data[w]:
            kind = "load_ok"
        else:
            kind = "LOAD_WRONG"
        again[kind] += 1
        if r == 0:
            again["skipped_whole" if kind == "load_ok" else "SKIPPED_NOT_WHOLE"] += 1
    print("store again: %s" % again)
    sa, sb = a.report_status(), b.report_status()
    print("adapter: store_failed_cleared=%s store_failed_left=%s errors=%d "
          "load_checksum_mismatch=%d (peer %d)" % (
              sa.get("store_failed_cleared", "n/a"), sa.get("store_failed_left", "n/a"),
              sa["errors"], sa["load_checksum_mismatch"], sb["load_checksum_mismatch"]))

    for _, k in failed:                          # leave the pool as found
        try:
            a._dfs.remove(a._path(k))
        except OSError:
            pass
    a.close()
    b.close()
    wrong = (res["PEER_HIT_WRONG"] + again["LOAD_WRONG"] + ok["STORED_WRONG"]
             + during["WRONG"])
    skipped = again["SKIPPED_NOT_WHOLE"]
    print("VERDICT: %s (wrong hits %d, stores skipped over an incomplete object %d)" % (
        "FAIL" if wrong or skipped else "PASS", wrong, skipped))
    return 1 if wrong or skipped else 0


if __name__ == "__main__":
    sys.exit(main())
