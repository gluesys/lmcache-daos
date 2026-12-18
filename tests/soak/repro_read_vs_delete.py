# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""What does a read get when the object is removed underneath it?

The soak harness found this; this file is the finding on its own, with nothing
of the harness's scheduling in the way.

Each trial writes one object, opens it, starts a read, and removes the object
a random 0-30 ms later from another thread. The read can only legitimately
end one of two ways: the whole object, or nothing. Measured on DAOS 2.8.0
(4 ranks, RP_2GX, 1 MiB chunks, 2.8.1 client, 12 threads x 400 trials):

    whole            4529      the read won
    short (0 bytes)   265      the remove won
    full length, wrong   6     <-- returned every byte it was asked for, with
                                   one or more 1 MiB chunks zero-filled

That third outcome is why "the length is right" cannot be the integrity check
for an object that another client may delete: dfs_sys_read reports a full read
and the buffer has a hole in it. A DFS read is one fetch per chunk with no
snapshot across them, and the array layer decides "short read or hole?" from
the highest chunk alone (dc_array.c check_short_read_cb) -- the last chunk is
never in a hole. Same result on stock 2.8.0 (real hardware and single host)
and 2.8.1-3.exastor, replicated or not; none seen in 9,600 trials with 4 MiB
chunks.

The MP L2 adapter therefore never removes an object directly: delete() renames
it into a trash directory and removes it later (delete_grace_s).

    DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/soak/repro_read_vs_delete.py
    T=12 N=400 SHARED=0 ...      threads, trials per thread, own handle per thread
    AGE_S=10 ...                 let each object sit this long before the race
    DAOS_SYS=<name> ...          DAOS system name when it is not daos_server
"""

import ctypes
import os
import random
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_HERE)))

import content  # noqa: E402
from lmcache_daos.dfs_binding import DaosError, DfsSys  # noqa: E402

POOL, CONT = os.environ["DAOS_TEST_POOL"], os.environ["DAOS_TEST_CONT"]
SIZE = int(os.environ.get("SIZE_MIB", "28")) << 20
N = int(os.environ.get("N", "400"))
T = int(os.environ.get("T", "12"))
SHARED = os.environ.get("SHARED", "1") == "1"
# Seconds an object sits between its write and the race on it. 0 races on
# an object written a moment ago; an evicted cache object is minutes old.
AGE = float(os.environ.get("AGE_S", "0"))
SYS = os.environ.get("DAOS_SYS") or None      # system name, if not the default
ROOT = "/soak-repro-rvd"


def main():
    h0 = DfsSys(pool=POOL, cont=CONT, sys=SYS)
    h0.mkdir_p(ROOT)
    res = {"whole": 0, "gone_at_open": 0, "short_0": 0, "short_partial": 0,
           "full_length_wrong": 0, "error": 0, "write_retry": 0, "write_gave_up": 0}
    detail, lock, errs = [], threading.Lock(), {}

    def worker(w):
        rd = h0 if SHARED else DfsSys(pool=POOL, cont=CONT, sys=SYS)
        rm = h0 if SHARED else DfsSys(pool=POOL, cont=CONT, sys=SYS)
        rng = random.Random(w)
        buf, data = bytearray(SIZE), bytearray(SIZE)
        cbuf = (ctypes.c_char * SIZE).from_buffer(buf)
        cdata = (ctypes.c_char * SIZE).from_buffer(data)
        def write(i):
            kid = 0x7700000000000000 | (w << 24) | i
            path = f"{ROOT}/o{w}_{i}"
            content.build(kid, SIZE, into=data)
            # A small pool reclaims deleted space behind us; wait for it
            # instead of dying on ENOSPC.
            for attempt in range(60):
                try:
                    o = rm.open_rdwr_create(path)
                    try:
                        rm.write_obj_from(o, 0, SIZE, cdata)
                    finally:
                        rm.close_obj(o)
                    break
                except DaosError as e:
                    with lock:
                        res["write_retry"] += 1
                        errs[e.rc] = errs.get(e.rc, 0) + 1
                    try:
                        rm.remove(path)
                    except DaosError:
                        pass
                    time.sleep(0.5)
            else:
                with lock:
                    res["write_gave_up"] += 1
                return None
            return kid, path

        def race(kid, path):
            delay = rng.random() * 0.03
            timer = threading.Timer(delay, lambda p=path: rm.remove(p))
            # The buffer still holds the previous trial's object -- non-zero
            # everywhere -- so a zero chunk afterwards was written by the read.
            content.poison(buf)
            try:
                o = rd.open_rdonly(path)
            except DaosError as e:
                with lock:
                    res["gone_at_open" if e.rc == 2 else "error"] += 1
                return
            timer.start()
            try:
                got = rd.read_obj_into(o, 0, SIZE, cbuf)
                if got == 0:
                    kind = "short_0"
                elif got != SIZE:
                    kind = "short_partial"
                    detail.append({"short": got})
                else:
                    m = content.verify(kid, SIZE, buf)
                    kind = "whole" if m is None else "full_length_wrong"
                    if m is not None:
                        detail.append(dict(m.as_dict(), remove_after_ms=round(delay * 1e3, 2)))
            except DaosError as e:
                kind = "error"
                detail.append({"read_error": e.rc})
            finally:
                rd.close_obj(o)
                timer.join()
            with lock:
                res[kind] += 1

        # Keep writing while racing, whatever the age: each object waits in
        # a queue until it is AGE old. The load on the servers is then the
        # same at every age and only the age differs.
        import collections
        queue = collections.deque()
        for i in range(N):
            it = write(i)
            if it:
                queue.append((time.monotonic(), it))
            while queue and time.monotonic() - queue[0][0] >= AGE:
                race(*queue.popleft()[1])
        while queue:
            born, it = queue.popleft()
            time.sleep(max(0.0, AGE - (time.monotonic() - born)))
            race(*it)

    ts = [threading.Thread(target=worker, args=(w,)) for w in range(T)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    print("shared handle" if SHARED else "own handle per thread",
          "objects aged %gs" % AGE if AGE else "objects fresh", res)
    if errs:
        print("  write errors by rc:", errs)
    for d in detail[:20]:
        print(" ", d)
    try:
        h0.remove(ROOT)
    except DaosError:
        pass
    # A run that could not prepare its objects has not shown anything: no
    # trial raced, or some were given up on, is a failed run, not a clean one.
    raced = res["whole"] + res["short_0"] + res["full_length_wrong"] + res["short_partial"]
    if res["write_gave_up"] or not raced:
        print("NOT A VALID RUN: %d trials raced, %d writes given up" % (
            raced, res["write_gave_up"]))
        return 1
    return 1 if res["full_length_wrong"] or res["short_partial"] or res["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
