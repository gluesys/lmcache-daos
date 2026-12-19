#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""GuardedKV (the MP adapter's storage over the rank guard), without DAOS.

The store is a dict that can be told a key's rank is down: requests then end
the way S1BucketStore ends them on a dead rank (DEADLINE, the buffers kept by
the caller's zombie) and are recorded, so the test can check that L1's buffer
was never handed to DAOS.

    python3 tests/test_guarded_kv.py
"""
import ctypes
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lmcache_daos import rank_guard as G                 # noqa: E402
from lmcache_daos.mp.guarded_kv import AKEY_DATA, AKEY_LEN, GuardedKV  # noqa: E402

fails = 0


def ck(what, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print("  %-62s %s %s" % (what, "PASS" if ok else "FAIL", extra))


class DictStore:
    """S1BucketStore's call shape over a dict; ``down`` makes every request a DEADLINE."""

    def __init__(self):
        self.data = {}
        self.down = False
        self.error = None
        self.seen = []                   # addresses of every buffer handed to "DAOS"
        self.parked = []                 # what a zombie would keep alive

    def _addr(self, buf):
        return ctypes.addressof(buf)

    def fetch(self, dkey, items, single=False, on_reap=None):
        self.seen += [self._addr(b) for _, b, _ in items]
        if self.down:
            self.parked.append(list(items))
            return G.DEADLINE, None
        got = []
        for ak, buf, n in items:
            v = self.data.get((dkey, ak))
            if v is None:
                got.append(0)
            else:
                ctypes.memmove(buf, v, min(n, len(v)))
                got.append(min(n, len(v)))
        return 0, got

    def update(self, dkey, items, single=False):
        self.seen += [self._addr(b) for _, b, _ in items]
        if self.down:
            self.parked.append(list(items))
            return G.DEADLINE
        for ak, buf, n in items:
            self.data[(dkey, ak)] = ctypes.string_at(buf, n)
        return 0

    def punch(self, dkey, akeys=None):
        if self.down:
            return G.DEADLINE
        for k in [k for k in self.data if k[0] == dkey]:
            del self.data[k]
        return 0

    def close(self):
        pass


def roundtrip():
    st = DictStore()
    kv = GuardedKV(st)
    src = ctypes.create_string_buffer(b"x" * 1000, 1000)
    ck("store: returns the length", kv.write_obj_from(kv.open_rdwr_create("/a"), 0, 1000, src) == 1000)
    ck("stat: committed length", kv.stat_size("/a") == 1000)
    dst = ctypes.create_string_buffer(1000)
    n = kv.read_obj_into(kv.open_rdonly("/a"), 0, 1000, dst)
    ck("load: bytes and content", n == 1000 and dst.raw == b"x" * 1000)
    ck("stat: absent key is None", kv.stat_size("/nope") is None)
    ck("load: absent key reads 0", kv.read_obj_into("/nope", 0, 10, ctypes.create_string_buffer(10)) == 0)
    ck("load: wrong size reads 0", kv.read_obj_into("/a", 0, 999, ctypes.create_string_buffer(999)) == 0)
    ck("remove: punches", kv.remove("/a") and kv.stat_size("/a") is None)


def uncommitted_is_absent():
    st = DictStore()
    kv = GuardedKV(st)
    dk = kv._dkey("/b")
    st.data[(dk, AKEY_DATA)] = b"y" * 10       # payload landed, length never did
    ck("commit: payload without length reads as absent", kv.stat_size("/b") is None)
    ck("commit: and loads 0", kv.read_obj_into("/b", 0, 10, ctypes.create_string_buffer(10)) == 0)


def l1_buffers_never_reach_daos():
    st = DictStore()
    kv = GuardedKV(st)
    # both allocated first: a freed private copy's address could otherwise be
    # handed to dst and look like dst itself
    src = ctypes.create_string_buffer(b"z" * 64, 64)
    dst = ctypes.create_string_buffer(64)
    kv.write_obj_from("/c", 0, 64, src)
    kv.read_obj_into("/c", 0, 64, dst)
    ck("copy: neither the L1 source nor destination went to DAOS",
       ctypes.addressof(src) not in st.seen and ctypes.addressof(dst) not in st.seen)


def dead_rank():
    st = DictStore()
    kv = GuardedKV(st)
    kv.write_obj_from("/d", 0, 32, ctypes.create_string_buffer(b"w" * 32, 32))
    st.down = True
    dst = ctypes.create_string_buffer(b"L" * 32, 32)
    ck("down: stat is a miss, not an error", kv.stat_size("/d") is None)
    # the length fetch already missed; force the payload path too
    st.down = False
    have = kv.stat_size("/d")
    st.down = True
    orig = kv.stat_size
    kv.stat_size = lambda p: have
    n = kv.read_obj_into("/d", 0, 32, dst)
    kv.stat_size = orig
    ck("down: load past its deadline reads 0", n == 0)
    ck("down: L1 destination untouched", dst.raw == b"L" * 32)
    ck("down: the zombie keeps a private buffer, not L1's",
       st.parked and all(ctypes.addressof(b) != ctypes.addressof(dst) for _, b, _ in st.parked[-1]))
    src = ctypes.create_string_buffer(b"q" * 32, 32)
    ck("down: store is dropped, returns 0", kv.write_obj_from("/e", 0, 32, src) == 0)
    ck("down: remove fails softly", kv.remove("/d") is False)
    st.down = False
    ck("up again: the earlier key still reads", kv.stat_size("/d") == 32)


def bounce_reuse():
    """Completed ops recycle their private buffer; a zombie's is never reused."""
    st = DictStore()
    kv = GuardedKV(st)
    src = ctypes.create_string_buffer(b"r" * 128, 128)
    kv.write_obj_from("/f", 0, 128, src)
    w = st.seen[0]                       # the write's payload buffer
    dst = ctypes.create_string_buffer(128)
    st.seen = []
    kv.read_obj_into("/f", 0, 128, dst)
    kv.read_obj_into("/f", 0, 128, dst)
    ck("reuse: the write and both reads used one pooled buffer",
       st.seen[1] == w and st.seen[3] == w and kv._bounce.idle_bytes() == 128,
       "idle=%d" % kv._bounce.idle_bytes())
    have = kv.stat_size("/f")
    kv.stat_size = lambda p: have
    st.down = True
    seen0 = len(st.seen)
    kv.read_obj_into("/f", 0, 128, dst)
    zombie = st.seen[seen0]
    ck("reuse: a timed-out read keeps its buffer out of the pool",
       kv._bounce.idle_bytes() == 0)
    st.down = False
    st.seen = []
    kv.read_obj_into("/f", 0, 128, dst)
    ck("reuse: the next read does not get the zombie's buffer",
       zombie not in st.seen and dst.raw == b"r" * 128)
    kv.write_obj_from("/g", 0, 128, src)
    st.down = True
    n = kv.write_obj_from("/h", 0, 128, src)
    ck("reuse: a dropped write keeps its buffer out of the pool",
       n == 0 and kv._bounce.idle_bytes() == 0)


def multi_segment_scatter_gather():
    """Multi-segment write_segments/read_segments keep host buffers off DAOS."""
    st = DictStore()
    kv = GuardedKV(st)
    s0 = ctypes.create_string_buffer(b"A" * 40, 40)
    s1 = ctypes.create_string_buffer(b"B" * 24, 24)
    d0 = ctypes.create_string_buffer(b"0" * 40, 40)
    d1 = ctypes.create_string_buffer(b"1" * 24, 24)
    src_segs = [(ctypes.addressof(s0), 40), (ctypes.addressof(s1), 24)]
    dst_segs = [(ctypes.addressof(d0), 40), (ctypes.addressof(d1), 24)]
    ck("segs: write_segments commits combined length",
       kv.write_segments("/ms", src_segs) and kv.stat_size("/ms") == 64)
    ck("segs: read_segments scatters exact bytes",
       kv.read_segments("/ms", dst_segs) and d0.raw == b"A" * 40 and d1.raw == b"B" * 24)
    host_addrs = {ctypes.addressof(b) for b in (s0, s1, d0, d1)}
    ck("segs: no caller segment buffer reached DAOS",
       not (host_addrs & set(st.seen)))
    ck("segs: bounce buffer returned to pool", kv._bounce.idle_bytes() == 64)

    # Dead rank during payload fetch leaves destination segments untouched.
    have = kv.stat_size("/ms")
    orig_stat = kv.stat_size
    kv.stat_size = lambda p: have
    st.down = True
    d0_before = ctypes.create_string_buffer(b"X" * 40, 40)
    d1_before = ctypes.create_string_buffer(b"Y" * 24, 24)
    ok = kv.read_segments(
        "/ms", [(ctypes.addressof(d0_before), 40), (ctypes.addressof(d1_before), 24)]
    )
    kv.stat_size = orig_stat
    ck("segs: dead-rank read misses without touching caller segments",
       (not ok) and d0_before.raw == b"X" * 40 and d1_before.raw == b"Y" * 24
       and kv._bounce.idle_bytes() == 0)

    # Dead rank during write drops cleanly and returns False.
    ck("segs: dead-rank write_segments returns False",
       kv.write_segments("/ms2", src_segs) is False)
    st.down = False
    ck("segs: empty 0-byte segments commit and read back cleanly",
       kv.write_segments("/empty", [(0, 0)]) and kv.stat_size("/empty") == 0
       and kv.read_segments("/empty", [(0, 0)]))


def relocator_budget_boundary():
    """Single atomic update lets a page that reaches the exact relocation budget
    commit both payload and length, while the next page is rejected."""
    pl = G.BucketPlacement(16, lambda b: b % 2)
    br = G.Breaker(threshold=1, max_open_secs=60.0)
    br.miss(0)                               # rank 0 is down; rank 1 is live
    rl = G.Relocator(pl, br, budget=64)

    class RelocatingDictStore(DictStore):
        def __init__(self, *, expose_home_ops=True):
            super().__init__()
            self.buckets = {}
            self.placement = pl
            self.breaker = br
            self._expose_home_ops = expose_home_ops

        def _bucket_fetch(self, b, dkey, items):
            if br.state(pl.rank(b)) != G.CLOSED:
                return G.SKIPPED, None
            got = []
            for ak, buf, n in items:
                v = self.buckets.get((b, dkey, ak))
                if v is None:
                    got.append(0)
                else:
                    ctypes.memmove(buf, v, min(n, len(v)))
                    got.append(min(n, len(v)))
            return 0, got

        def _bucket_update(self, b, dkey, items):
            if br.state(pl.rank(b)) != G.CLOSED:
                return G.SKIPPED
            for ak, buf, n in items:
                self.buckets[(b, dkey, ak)] = ctypes.string_at(buf, n)
            return 0

        def fetch(self, dkey, items, single=False, on_reap=None):
            return rl.fetch(dkey, lambda b: self._bucket_fetch(b, dkey, items))

        def update(self, dkey, items, single=False):
            return rl.update(
                dkey,
                lambda b: self._bucket_update(b, dkey, items),
                sum(int(x[2]) for x in items),
            )

        def fetch_bucket(self, b, dkey, items, single=False, on_reap=None):
            return self._bucket_fetch(b, dkey, items)

        def update_bucket(self, b, dkey, items, single=False):
            return self._bucket_update(b, dkey, items)

        def fetch_home(self, dkey, items, single=False, on_reap=None):
            return self._bucket_fetch(pl.bucket(dkey), dkey, items)

        def update_home(self, dkey, items, single=False):
            return self._bucket_update(pl.bucket(dkey), dkey, items)

    st = RelocatingDictStore()
    kv = GuardedKV(st)

    # Pick two keys whose home rank is down rank 0.
    r0_paths = []
    i = 0
    while len(r0_paths) < 2:
        p = "/reloc_%d" % i
        i += 1
        if pl.rank(pl.bucket(kv._dkey(p))) == 0:
            r0_paths.append(p)

    s0 = ctypes.create_string_buffer(b"P" * 40, 40)
    s1 = ctypes.create_string_buffer(b"Q" * 24, 24)
    d0 = ctypes.create_string_buffer(40)
    d1 = ctypes.create_string_buffer(24)
    src_segs = [(ctypes.addressof(s0), 40), (ctypes.addressof(s1), 24)]
    dst_segs = [(ctypes.addressof(d0), 40), (ctypes.addressof(d1), 24)]

    # Page 1 size == budget (64 B): must commit payload + length atomically.
    ok1 = kv.write_segments(r0_paths[0], src_segs)
    ck("reloc: boundary page commits payload and length",
       ok1 and kv.stat_size(r0_paths[0]) == 64)
    ck("reloc: boundary page reads back full bytes",
       kv.read_segments(r0_paths[0], dst_segs)
       and d0.raw == b"P" * 40 and d1.raw == b"Q" * 24)

    # Page 2: budget already exhausted -> rejected cleanly without partial write.
    ok2 = kv.write_segments(r0_paths[1], src_segs)
    ck("reloc: next page after budget exhaustion is rejected",
       (not ok2) and kv.stat_size(r0_paths[1]) is None)


def home_only_bytes_skip_relocation():
    """put_bytes/get_bytes target only the home bucket (never relocate), while
    ordinary KV pages still relocate across ranks."""
    pl = G.BucketPlacement(16, lambda b: b % 2)
    br = G.Breaker(threshold=1, max_open_secs=60.0)
    rl = G.Relocator(pl, br, budget=1024)

    class HomeAwareRelocatingStore(DictStore):
        def __init__(self):
            super().__init__()
            self.buckets = {}
            self.placement = pl
            self.breaker = br

        def _bucket_fetch(self, b, dkey, items):
            if br.state(pl.rank(b)) != G.CLOSED:
                return G.SKIPPED, None
            got = []
            for ak, buf, n in items:
                v = self.buckets.get((b, dkey, ak))
                if v is None:
                    got.append(0)
                else:
                    ctypes.memmove(buf, v, min(n, len(v)))
                    got.append(min(n, len(v)))
            return 0, got

        def _bucket_update(self, b, dkey, items):
            if br.state(pl.rank(b)) != G.CLOSED:
                return G.SKIPPED
            for ak, buf, n in items:
                self.buckets[(b, dkey, ak)] = ctypes.string_at(buf, n)
            return 0

        def fetch(self, dkey, items, single=False, on_reap=None):
            return rl.fetch(dkey, lambda b: self._bucket_fetch(b, dkey, items))

        def update(self, dkey, items, single=False):
            return rl.update(
                dkey,
                lambda b: self._bucket_update(b, dkey, items),
                sum(int(x[2]) for x in items),
            )

        def fetch_home(self, dkey, items, single=False, on_reap=None):
            return self._bucket_fetch(pl.bucket(dkey), dkey, items)

        def update_home(self, dkey, items, single=False):
            return self._bucket_update(pl.bucket(dkey), dkey, items)

    st = HomeAwareRelocatingStore()
    kv = GuardedKV(st)
    epoch_path = "/hc/.ns_epoch.ns-test"
    home_rank = pl.rank(pl.bucket(kv._dkey(epoch_path)))
    e1 = (1).to_bytes(8, "little")
    e2 = (2).to_bytes(8, "little")

    ck("home_bytes: write epoch 1 to home succeeds", kv.put_bytes(epoch_path, e1))
    ck("home_bytes: read epoch 1 from home hits", kv.get_bytes(epoch_path, 8) == (True, e1))

    # Open home breaker: put_bytes must NOT relocate to alt, and get_bytes must
    # report unreachable (False, None). Ordinary KV writes still relocate.
    br.miss(home_rank)
    alt_b = pl.alt(kv._dkey(epoch_path))
    ck("home_bytes: epoch 2 write fails when home rank is down",
       kv.put_bytes(epoch_path, e2) is False
       and (alt_b, kv._dkey(epoch_path), AKEY_LEN) not in st.buckets)
    ck("home_bytes: get_bytes reports unreachable when home rank is down",
       kv.get_bytes(epoch_path, 8) == (False, None))

    # Find a KV page whose home rank is down and confirm KV relocation still works.
    kv_path = "/kv_reloc_0"
    idx = 0
    while pl.rank(pl.bucket(kv._dkey(kv_path))) != home_rank:
        idx += 1
        kv_path = "/kv_reloc_%d" % idx
    src = ctypes.create_string_buffer(b"K" * 32, 32)
    dst = ctypes.create_string_buffer(32)
    ck("home_bytes: normal KV page still relocates during home outage",
       kv.write_segments(kv_path, [(ctypes.addressof(src), 32)])
       and kv.read_segments(kv_path, [(ctypes.addressof(dst), 32)])
       and dst.raw == b"K" * 32)

    # After home recovers, get_bytes returns the original epoch 1 untouched.
    br.success(home_rank)
    ck("home_bytes: after home recovery epoch 1 is preserved",
       kv.get_bytes(epoch_path, 8) == (True, e1))

    # Variable-length get_bytes(max_bytes=...) and put_bytes_rc() return codes.
    var_path = "/hc/.ns_epoch.ns-test.prep"
    blob = b"A" * 40
    ck("home_bytes: put_bytes_rc returns 0 on success",
       kv.put_bytes_rc(var_path, blob) == 0)
    ck("home_bytes: get_bytes with max_bytes reads variable-length blob",
       kv.get_bytes(var_path, 24, max_bytes=64) == (True, blob))
    ck("home_bytes: get_bytes fails closed on blob larger than max_bytes",
       kv.get_bytes(var_path, 24, max_bytes=32) == (False, None))

    # Concurrent 24B -> 40B replacement during get_bytes(): mixed single+array
    # fetch reads length and payload in ONE snapshot, so a concurrent swap
    # never returns only the first 24 bytes of the 40-byte record.
    swap_path = "/hc/.ns_epoch.ns-swap.prep"
    old24 = b"O" * 24
    new40 = b"N" * 24 + b"P" * 16
    ck("home_bytes: seed 24B record", kv.put_bytes(swap_path, old24))
    swap_dk = kv._dkey(swap_path)
    swap_b = pl.bucket(swap_dk)
    orig_fetch_home = st.fetch_home
    fetch_calls = [0]

    def _swap_after_first_fetch(dkey, items, single=False, on_reap=None):
        res = orig_fetch_home(dkey, items, single=single, on_reap=on_reap)
        if dkey == swap_dk:
            fetch_calls[0] += 1
            if fetch_calls[0] == 1:
                st.buckets[(swap_b, swap_dk, AKEY_DATA)] = new40
                st.buckets[(swap_b, swap_dk, AKEY_LEN)] = (40).to_bytes(8, "little")
        return res

    st.fetch_home = _swap_after_first_fetch
    r1 = kv.get_bytes(swap_path, 24, max_bytes=64)
    r2 = kv.get_bytes(swap_path, 24, max_bytes=64)
    st.fetch_home = orig_fetch_home
    ck("home_bytes: 24->40 swap fetches length+payload in one call",
       fetch_calls[0] == 2 and r1 == (True, old24) and r2 == (True, new40)
       and r1 != (True, new40[:24]) and r2 != (True, new40[:24]))

    # Torn/truncated payload (declared 40B, only 24B payload) fails closed.
    st.buckets[(swap_b, swap_dk, AKEY_DATA)] = new40[:24]
    st.buckets[(swap_b, swap_dk, AKEY_LEN)] = (40).to_bytes(8, "little")
    ck("home_bytes: truncated variable payload returns (False, None)",
       kv.get_bytes(swap_path, 24, max_bytes=64) == (False, None))

    br.miss(pl.rank(pl.bucket(kv._dkey(var_path))))
    ck("home_bytes: put_bytes_rc returns SKIPPED when home rank is open",
       kv.put_bytes_rc(var_path, blob) == G.SKIPPED)
    br.success(pl.rank(pl.bucket(kv._dkey(var_path))))


def main():
    for t in (roundtrip, uncommitted_is_absent, l1_buffers_never_reach_daos, dead_rank,
              bounce_reuse, multi_segment_scatter_gather, relocator_budget_boundary,
              home_only_bytes_skip_relocation):
        print(t.__name__)
        t()
    print("FAIL" if fails else "OK", "(%d failed)" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
