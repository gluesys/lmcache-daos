# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""A reader racing the first store of a key must see a miss or the payload.

tests/test_concurrent_writers.py (T5) drives the connector through its asyncio
loop, and the reader it gets that way is slow: about three reads a round. The
window this test is after is the few hundred microseconds between a writer's
two DFS writes, and T5 only fell into it once in a few runs, and only on a
replicated container where the writes take longer.

Here the writers call ``_put_sync`` directly and two plain threads read
against them. One calls ``_get_sync``, the path a lookup takes. The other does
the same DFS reads with nothing in between -- no MemoryObj to allocate between
the header and the payload -- and that is the one that lands in the window
nearly every run. What they caught with the header written first: a read of
the right length, every byte zero. A DAOS byte-array read is a fetch and then a separate size query; when
the payload lands between the two, the fetch saw nothing and the size says the
range is inside the file, so the hole is zero-filled and returned whole
(connector.py, ``_HEADER_FIRST``).

Every writer stores the same bytes, which is the contract the connector is
used under: a key names a prefix, so two stores of one key carry one payload.
A racing read must then be a miss or exactly those bytes, whatever the payload
size.

``DISTINCT_PAYLOADS=1`` gives each writer its own pattern instead, as T5 does.
That is a diagnostic, not part of the pass criterion: a payload spanning more
than one DFS chunk (1 MiB) can then come back as whole chunks from different
writers, which the write order does not and cannot prevent. Such blends are
counted and printed; zeros or bytes from no writer still fail.

    DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/test_first_store_race.py

``DAOS_UNSAFE_HEADER_FIRST=1`` puts the old write order back; the test is
expected to fail with it, which is how to check that it still catches the bug.
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

POOL = os.environ.get("DAOS_TEST_POOL", "nvme_pool")
CONT = os.environ.get("DAOS_TEST_CONT", "lmcache_nvme")
WRITERS = int(os.environ.get("WRITERS", "6"))
ROUNDS = int(os.environ.get("ROUNDS", "40"))
PAYLOAD_KB = int(os.environ.get("PAYLOAD_KB", "128"))
DISTINCT = os.environ.get("DISTINCT_PAYLOADS") == "1"


def main():
    import asyncio

    import torch
    from lmcache.utils import CacheEngineKey
    from lmcache.v1.config import LMCacheEngineConfig
    from lmcache.v1.memory_management import MemoryFormat
    from lmcache.v1.metadata import LMCacheMetadata
    from lmcache.v1.storage_backend.local_cpu_backend import LocalCPUBackend
    from lmcache_daos import serde
    from lmcache_daos.connector import DaosConnector, _key_to_path
    from lmcache_daos.dfs_binding import DaosError

    config = LMCacheEngineConfig.from_defaults()
    metadata = LMCacheMetadata(
        model_name="test-model", world_size=1, local_world_size=1,
        worker_id=0, local_worker_id=0, kv_dtype=torch.bfloat16,
        kv_shape=(2, 256, 8, 1, 8),
    )
    lcb = LocalCPUBackend(config, metadata)
    loop = asyncio.new_event_loop()
    conn = DaosConnector(f"daos://{POOL}/{CONT}", loop, lcb)

    elems = (PAYLOAD_KB * 1024) // 2 // 8 // 2   # bfloat16, shape [2, N, 8]
    shape, dtype = torch.Size([2, elems, 8]), torch.bfloat16

    def as_bytes(mo, n=None):
        v = mo.byte_array
        if not isinstance(v, memoryview):
            v = memoryview(v)
        v = v.cast("B")
        return v if n is None else bytes(v[:n])

    def fresh_obj(seed):
        mo = lcb.allocate(shape, dtype, MemoryFormat.KV_2LTD)
        assert mo is not None, "allocate returned None"
        v = as_bytes(mo)
        n = len(v)
        v[:n] = bytes((i * 31 + seed) & 0xFF for i in range(n))
        return mo, bytes(v[:n])

    def seed_of(w):
        return 17 * w + 3 if DISTINCT else 3

    patterns = []
    for w in range(WRITERS):
        mo, pat = fresh_obj(seed_of(w))
        patterns.append(pat)
        mo.ref_count_down()
    nbytes = len(patterns[0])
    valid = set(patterns)
    assert len(valid) == (WRITERS if DISTINCT else 1)
    order = "header FIRST (unsafe, expected to fail)" if conn._HEADER_FIRST \
        else "header last"
    print(f"payload {nbytes} B, {WRITERS} writers x {ROUNDS} rounds, {order}, "
          f"{'distinct payloads (diagnostic)' if DISTINCT else 'one payload'}")

    seeds = {seed_of(w): w for w in range(WRITERS)}

    def classify(seen):
        """None if good, else (is_failure, description)."""
        if seen in valid:
            return None
        if not any(seen):
            return True, "ZERO payload (right length, no data)"
        # Which writer each byte belongs to, as runs: "offset+length:who".
        runs, cur, start = [], None, 0
        for i, b in enumerate(seen):
            who = "zero" if b == 0 and ((-i * 31) & 0xFF) not in seeds \
                else seeds.get((b - i * 31) & 0xFF, "?")
            if who != cur:
                if cur is not None:
                    runs.append((start, i - start, cur))
                cur, start = who, i
        runs.append((start, len(seen) - start, cur))
        # a zero byte can also be a pattern byte; fold 1-byte runs into neighbours
        big = [r for r in runs if r[1] > 1] or runs
        txt = " ".join(f"{a}+{n}:{w}" for a, n, w in big[:8])
        what = f"({len(big)} runs: {txt}{' ...' if len(big) > 8 else ''})"
        if DISTINCT and all(isinstance(w, int) for _, _, w in big):
            return False, f"blend of writers {what}"
        return True, f"CORRUPT payload {what}"

    ps = serde.prefix_size()

    def raw_get(path):
        """connector._get_sync's reads and checks, without the MemoryObj."""
        dfs = conn._dfs
        try:
            h = dfs.open_rdonly(path)
        except DaosError as e:
            if getattr(e, "rc", None) == 2:
                return None
            raise
        try:
            hdr = dfs.read_obj(h, 0, ps + 512)
            if len(hdr) < ps:
                return None
            meta_len, payload_len = serde.parse_prefix(hdr[:ps])
            if meta_len == 0 or payload_len == 0 or meta_len > len(hdr) - ps:
                return None
            seen = dfs.read_obj(h, ps + meta_len, payload_len)
            return seen if len(seen) == payload_len else None
        finally:
            dfs.close_obj(h)

    bad = []
    blends = []
    lock = threading.Lock()
    reads = hits = 0

    def record(msg):
        with lock:
            bad.append(msg)

    for rnd in range(ROUNDS):
        key = CacheEngineKey("test-model", 1, 0, 0xF1257000 + rnd, dtype)
        path = _key_to_path(key)
        conn._dfs.remove(path)
        stop = threading.Event()
        counts = [0, 0]

        def writer(i):
            mo = None
            try:
                mo, _ = fresh_obj(seed_of(i))
                header, src, n = conn._prep_write(mo)
                conn._put_sync(path, header, src, n)
            except Exception as e:
                record(f"round {rnd} writer raised {type(e).__name__}: {e}")
            finally:
                if mo is not None:
                    mo.ref_count_down()

        def reader(raw):
            name = "raw reader" if raw else "_get_sync"
            while not stop.is_set():
                try:
                    if raw:
                        seen = raw_get(path)
                    else:
                        got = conn._get_sync(path)
                        seen = None if got is None else as_bytes(got, nbytes)
                        if got is not None:
                            conn._release(got)
                except Exception as e:
                    record(f"round {rnd} {name} raised {type(e).__name__}: {e}")
                    return
                with lock:
                    counts[0] += 1
                    counts[1] += seen is not None
                if seen is None:
                    continue
                what = classify(seen[:nbytes])
                if what and what[0]:
                    record(f"round {rnd} {name} saw a {what[1]}")
                    return
                if what:
                    with lock:
                        blends.append(f"round {rnd} {name}: {what[1]}")

        rds = [threading.Thread(target=reader, args=(raw,), daemon=True)
               for raw in (True, False)]
        for rd in rds:
            rd.start()
        ws = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)]
        for w in ws:
            w.start()
        for w in ws:
            w.join()
        stop.set()
        for rd in rds:
            rd.join(timeout=30)
        reads += counts[0]
        hits += counts[1]

        final = conn._get_sync(path)
        if final is None:
            record(f"round {rnd} final read was a MISS after {WRITERS} writers")
        else:
            what = classify(as_bytes(final, nbytes))
            conn._release(final)
            if what and what[0]:
                record(f"round {rnd} final read: {what[1]}")
            elif what:
                blends.append(f"round {rnd} final read: {what[1]}")
        conn._dfs.remove(path)

    loop.run_until_complete(conn.close())
    loop.close()

    if blends:
        print(f"\nnote: {len(blends)} read(s) blended chunks of distinct writers "
              f"(diagnostic, not a failure):")
        for m in blends[:5]:
            print("  -", m)
    if bad:
        print(f"\nFAIL {len(bad)} problem(s) over {reads} racing reads ({hits} hits):")
        for m in bad[:15]:
            print("  -", m)
        return 1
    print(f"\nPASS first-store race ({ROUNDS} rounds x {WRITERS} writers, "
          f"{reads} racing reads, {hits} hits, each a miss or "
          f"{'whole chunks of the writers' if DISTINCT else 'the stored'} "
          f"payload)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
