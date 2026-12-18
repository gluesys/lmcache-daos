# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""The soak harness, checked against an in-memory store. No DAOS needed.

A harness that reports PASSED is only worth something if it would have said
FAILED. So most of this file plants a fault -- a flipped byte, another
object's bytes, a truncated store, a call that never returns, a full pool --
and asserts the run notices and names it.

    python3 tests/soak/test_soak_unit.py
"""

import os
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import content  # noqa: E402
from backends import FakeBackend, name_of, parse_name  # noqa: E402
from soak import Config, Soak, parse_sizes, race_size  # noqa: E402

KIB = 1024
SMALL = [(64 * KIB, 3), (300 * KIB, 2), (1024 * KIB + 2, 1)]   # spans 1, 2 and 5 blocks


def quiet(*a, **k):
    pass


def cfg(**kw):
    base = dict(duration_s=1.5, target_bytes=8 << 20, sizes=SMALL, writers=2, readers=3,
                probe_interval_s=0.05, report_interval_s=0.3, rescan_interval_s=0.2,
                op_timeout_s=5.0, torn_grace_s=0.3, seed=7, node="unit-a")
    base.update(kw)
    return Config(**base)


def run(be, c, space_fn=None):
    return Soak(be, c, space_fn=space_fn, log=quiet).run()


# -- content ---------------------------------------------------------------
def test_content_roundtrip_and_sizes():
    for size in (content.HDR_LEN, 100, content.BLOCK, content.BLOCK + 7,
                 3 * content.BLOCK, 5 * content.BLOCK + 12345):
        buf = content.build(0xABCDEF, size)
        assert len(buf) == size
        assert content.verify(0xABCDEF, size, buf) is None
        assert content.build(0xABCDEF, size) == buf, "must be deterministic"
    assert content.build(1, 4096) != content.build(2, 4096)


def test_content_names_the_first_bad_byte():
    size = 3 * content.BLOCK + 100
    buf = content.build(5, size)
    off = content.BLOCK + 4321
    buf[off] ^= 1
    m = content.verify(5, size, buf)
    assert m is not None and m.offset == off
    assert m.as_dict()["found_header"]["same_object"] is True


def test_content_attributes_foreign_and_misplaced_blocks():
    size = 4 * content.BLOCK
    mine, other = content.build(5, size), content.build(6, size)
    # another object's block
    buf = bytearray(mine)
    buf[content.BLOCK:2 * content.BLOCK] = other[content.BLOCK:2 * content.BLOCK]
    m = content.verify(5, size, buf)
    # the magic is the same in every header, so the first difference is the kid
    assert m.offset == content.BLOCK + 4 and m.foreign[0] == 6
    assert m.as_dict()["found_header"]["same_object"] is False
    # our own block, in the wrong place: the pattern matches, only the header differs
    buf = bytearray(mine)
    buf[content.BLOCK:2 * content.BLOCK] = mine[2 * content.BLOCK:3 * content.BLOCK]
    m = content.verify(5, size, buf)
    assert m is not None and m.foreign == (5, 2, size)
    # short read
    m = content.verify(5, size, mine[:size - 10])
    assert m is not None and m.offset == size - 10


def test_content_reports_a_hole_as_a_hole():
    size = 8 * content.BLOCK
    buf = content.build(5, size)
    buf[4 * content.BLOCK:8 * content.BLOCK] = bytes(4 * content.BLOCK)
    d = content.verify(5, size, buf).as_dict()
    assert d["first_bad_offset"] == 4 * content.BLOCK
    assert d["zero_blocks"] == 4 and d["zero_ranges_mib"] == [[1.0, 2.0]]
    assert "found_header" not in d


def test_hole_from_a_racing_delete_fails_where_delete_is_meant_to_be_safe():
    """Full length, a zero-filled block, object gone: through the adapter
    that is the defect; over raw libdfs it is DAOS as built, and counted."""
    for safe, verdict in ((True, "FAILED"), (False, "PASSED")):
        be = FakeBackend()
        be.delete_is_safe = safe
        be.hole_next_get = 2
        out = run(be, cfg(duration_s=1.2))
        t = out["totals"]
        assert out["verdict"] == verdict, (safe, out["checks"])
        assert (t.get("corrupt", 0), t.get("hole_on_delete", 0)) == ((2, 0) if safe else (0, 2)), t

    # Over raw libdfs a hole in an object that is still there is not that.
    be = FakeBackend()
    be.delete_is_safe = False
    be.corrupt_next_get = 1
    assert run(be, cfg(duration_s=1.0))["verdict"] == "FAILED"


def test_the_racing_delete_comes_from_the_peer():
    class Peered(FakeBackend):
        peer_deletes = 0

        def delete_as_peer(self, kid, size):
            Peered.peer_deletes += 1
            return self.delete(kid, size)
    be = Peered()
    out = run(be, cfg(duration_s=1.5, race_frac=0.3))
    assert out["verdict"] == "PASSED", out["checks"]
    # Not one for one: a key some thread is already deleting is left to it.
    assert 0 < Peered.peer_deletes <= out["totals"]["race_read_delete"]
    assert be.deletes > Peered.peer_deletes, "ordinary deletes do not go through the peer"


def test_content_only_holes():
    size = 8 * content.BLOCK
    buf = content.build(5, size)
    buf[2 * content.BLOCK:3 * content.BLOCK] = bytes(content.BLOCK)
    assert content.verify(5, size, buf).only_holes
    buf[5 * content.BLOCK + 9] ^= 1
    assert not content.verify(5, size, buf).only_holes
    assert not content.verify(5, size, content.build(5, size)[:size // 2]).only_holes


def test_names_roundtrip():
    for kid, size in ((0, 24), (0x1234567890ABCDEF, 203 << 20)):
        assert parse_name(name_of(kid, size)) == (kid, size)
    for junk in (".probe-x-1", "k123", "x" * 30, "k" + "g" * 16 + "-10"):
        assert parse_name(junk) is None
    assert parse_sizes("28:50,1.5") == [(28 << 20, 50.0), (3 << 19, 1.0)]
    assert race_size(77, SMALL) == race_size(77, SMALL)


# -- a clean run -----------------------------------------------------------
def test_clean_run_passes_and_respects_the_target():
    be = FakeBackend()
    # The races are drawn at random; ask for enough of them that a run with
    # none of one kind means the code path is dead, not that it was unlucky.
    out = run(be, cfg(race_frac=0.3, duration_s=2.0))
    assert out["verdict"] == "PASSED", out["checks"]
    t = out["totals"]
    assert t["put"] > 20 and t["get"] > 20 and t["delete"] > 0, t
    assert t.get("race_shared_put", 0) and t.get("race_read_delete", 0), t
    assert t.get("race_create_burst", 0), t
    stored = sum(len(v) for v in be.files.values())
    assert stored <= (8 << 20) + 2 * (1024 * KIB + 2) + 8 * (1 << 20), stored


def test_two_nodes_share_one_container():
    files = {}
    a, b = FakeBackend(files), FakeBackend(files)
    outs = [None, None]

    def go(i, be, node):
        outs[i] = run(be, cfg(node=node, seed=i))
    ts = [threading.Thread(target=go, args=(0, a, "unit-a")),
          threading.Thread(target=go, args=(1, b, "unit-b"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    for o in outs:
        assert o["verdict"] == "PASSED", o["checks"]
        assert o["totals"].get("miss_gone", 0) >= 0
    # each read things the other wrote: their kids carry different node bytes
    assert a.gets > 0 and b.gets > 0


def test_resume_adopts_and_verifies_what_an_earlier_run_left():
    be = FakeBackend()
    for kid in range(1, 6):
        be.files[(kid << 32, 64 * KIB)] = bytes(content.build(kid << 32, 64 * KIB))
    # one left half-written by a writer that died
    be.files[(9 << 32, 300 * KIB)] = bytes(content.build(9 << 32, 300 * KIB))[:1000]
    eng = Soak(be, cfg(writers=0, race_frac=0.0, duration_s=1.2), log=quiet)
    out = eng.run()
    assert out["verdict"] == "PASSED", out["checks"]
    assert out["totals"]["get"] >= 5
    assert out["totals"].get("torn_reaped") == 1
    assert (9 << 32, 300 * KIB) not in be.files, "the torn leftover must be cleared"


# -- planted faults ----------------------------------------------------------
def test_flipped_byte_is_corrupt_and_quarantined():
    be = FakeBackend()
    be.corrupt_next_get = 1
    out = run(be, cfg(race_frac=0.0))
    assert out["verdict"] == "FAILED"
    assert out["checks"]["corrupt"]["value"] == 1
    assert len(out["quarantined"]) == 1
    kid, size = parse_name("k" + out["quarantined"][0])
    assert (kid, size) in be.files, "evidence must be left on disk"


def test_read_that_transfers_nothing_is_corrupt():
    """Buffers are reused, so a 'successful' read that wrote nothing would
    otherwise be judged on whatever the buffer held before."""
    be = FakeBackend()
    k = 3 << 32
    be.files[(k, 64 * KIB)] = bytes(content.build(k, 64 * KIB))
    eng = Soak(be, cfg(writers=0, readers=1, race_frac=0.0, duration_s=1.0), log=quiet)
    # The third read into the buffer is the empty one: by then the buffer
    # holds this object's bytes from the reads before. Counted, not timed --
    # a timer lost the race with the end of the run on a stalled CI runner.
    real, seen = be.get, []

    def get(kid, size, buf=None):
        if buf is not None:
            seen.append(1)
            if len(seen) == 3:
                be.noop_next_get = 1
        return real(kid, size, buf)

    be.get = get
    out = eng.run()
    assert out["totals"]["get"] > 2
    assert out["verdict"] == "FAILED" and out["checks"]["corrupt"]["value"] == 1


def test_another_objects_bytes_are_corrupt():
    be = FakeBackend()
    be.swap_next_get = 1
    # one size, so there is always another object long enough to swap in
    out = run(be, cfg(race_frac=0.0, sizes=[(64 * KIB, 1)]))
    assert out["verdict"] == "FAILED" and out["checks"]["corrupt"]["value"] >= 1


def test_store_that_lied_about_being_whole_is_truncated():
    be = FakeBackend()
    be.tear_next_put = 1
    out = run(be, cfg(race_frac=0.0))
    assert out["verdict"] == "FAILED"
    assert out["checks"]["truncated"]["value"] == 1, out["totals"]


def test_vanished_object_is_lost_only_when_exclusive():
    for exclusive, want in ((True, "FAILED"), (False, "PASSED")):
        be = FakeBackend()
        eng = Soak(be, cfg(race_frac=0.0, exclusive=exclusive, rescan_interval_s=60,
                           target_bytes=64 << 20), log=quiet)

        def thief():
            time.sleep(0.5)
            with be.lock:
                for k in list(be.files)[:3]:
                    del be.files[k]
        threading.Thread(target=thief, daemon=True).start()
        out = eng.run()
        assert out["verdict"] == want, (exclusive, out["checks"])
        if exclusive:
            assert out["checks"]["lost"]["value"] >= 1


def test_call_that_never_returns_is_hung():
    be = FakeBackend()
    be.hang_get = threading.Event()
    try:
        out = run(be, cfg(race_frac=0.0, op_timeout_s=0.4, duration_s=1.5))
        assert out["verdict"] == "FAILED"
        assert out["checks"]["hung"]["value"] >= 1
    finally:
        be.hang_get.set()


def test_unexpected_exception_is_an_error():
    be = FakeBackend()
    be.fail_put = RuntimeError("boom")
    out = run(be, cfg(race_frac=0.0, duration_s=0.6))
    assert out["verdict"] == "FAILED" and out["checks"]["error"]["value"] >= 1


def test_store_refused_without_an_exception_is_an_error():
    """The adapter reports a failed store as 'not successful' and raises
    nothing. A run in which every store was refused must not pass."""
    be = FakeBackend()
    be.refuse_put = True
    out = run(be, cfg(race_frac=0.0, duration_s=0.6))
    assert out["verdict"] == "FAILED" and out["checks"]["error"]["value"] > 0
    assert out["totals"].get("put", 0) == 0

    # ...unless the pool is short of space: then it is the brake's business.
    be = FakeBackend()
    space = {"v": (0.80, 0.80)}
    eng = Soak(be, cfg(race_frac=0.0, duration_s=0.8, report_interval_s=60,
                       target_bytes=1 << 30),          # never full: writers keep going
               space_fn=lambda: space["v"], log=quiet)
    # Runs out after the start-up check and long before the next periodic
    # one: the refused store has to go and look for itself.
    def run_out():
        space.update(v=(0.80, 0.01))
        be.refuse_put = True
    threading.Timer(0.2, run_out).start()
    out = eng.run()
    assert out["verdict"] == "PASSED", out["checks"]
    assert out["totals"].get("enospc", 0) >= 1 and out["totals"]["brake_pool"] >= 1, out["totals"]


def test_probe_that_never_returns_is_hung_and_ends_the_run():
    be = FakeBackend()
    be.hang_probe = threading.Event()
    try:
        t0 = time.monotonic()
        out = run(be, cfg(race_frac=0.0, op_timeout_s=0.4, duration_s=30))
        assert time.monotonic() - t0 < 10, "must end by itself, long before the duration"
        assert out["verdict"] == "FAILED" and out["checks"]["hung"]["value"] >= 1
        assert out["stop_reason"] == "the probe call hung", out["stop_reason"]
    finally:
        be.hang_probe.set()


def test_rescan_reports_a_vanished_object_as_lost_when_exclusive():
    """With no reader to stumble on it and no delete to go looking, the
    rescan is the only thing that can notice."""
    old = int(time.time()) - 600
    for exclusive, stolen, want in ((True, True, 1), (False, True, 0), (True, False, 0)):
        be = FakeBackend()
        keys = [((old << 32) | i, 64 * KIB) for i in range(4)]
        for kid, size in keys:
            be.files[(kid, size)] = bytes(content.build(kid, size))
        eng = Soak(be, cfg(race_frac=0.0, exclusive=exclusive, readers=0, writers=0,
                           target_bytes=64 << 20, duration_s=1.2), log=quiet)

        def thief():
            time.sleep(0.4)
            if stolen:
                with be.lock:
                    del be.files[keys[0]]
            else:
                eng.do_delete(keys[0])               # our own: not a loss
        threading.Thread(target=thief, daemon=True).start()
        out = eng.run()
        assert out["checks"]["lost"]["value"] == want, (exclusive, stolen, out["checks"])
        assert out["verdict"] == ("FAILED" if want else "PASSED")


def test_racing_read_waits_for_the_latency_brake_and_the_read_budget():
    be = FakeBackend()
    eng = Soak(be, cfg(), log=quiet)
    eng.t0 = time.monotonic()
    paid = []
    real = eng.rp.before
    eng.rp.before = lambda n: (paid.append(n), real(n))[1]
    eng.throttle = 0.0
    t = threading.Thread(target=eng.race_read_delete, daemon=True)
    t.start()
    time.sleep(0.5)
    assert be.gets == 0 and be.puts == 0, "stopped by the brake: no I/O at all"
    eng.throttle = 1.0
    t.join(5)
    assert be.gets == 1 and len(paid) == 1, (be.gets, paid)


def test_stat_before_the_race_that_never_returns_is_hung():
    class Peered(FakeBackend):
        peer_deletes = 0

        def delete_as_peer(self, kid, size):
            Peered.peer_deletes += 1
            return self.delete(kid, size)
    be = Peered()
    be.hang_stat = threading.Event()
    try:
        # only racing readers, and nothing else that would stat
        out = run(be, cfg(race_frac=1.0, writers=0, readers=2, op_timeout_s=0.4,
                          duration_s=1.5, target_bytes=1 << 30))
        assert out["verdict"] == "FAILED" and out["checks"]["hung"]["value"] >= 1
        assert be.gets == 0 and Peered.peer_deletes == 0
    finally:
        be.hang_stat.set()


def test_racing_read_writes_nothing_once_the_pool_brake_is_on():
    be = FakeBackend()
    eng = Soak(be, cfg(), log=quiet)
    eng.t0 = time.monotonic()
    waiting, go = threading.Event(), threading.Event()
    eng.rp.before = lambda n: (waiting.set(), go.wait(5))
    t = threading.Thread(target=eng.race_read_delete, daemon=True)
    t.start()
    assert waiting.wait(5)
    eng.space_fn = lambda: (0.80, 0.01)                # runs short during the wait
    eng._check_space()
    assert eng.pool_brake
    go.set()
    t.join(5)
    assert be.puts == 0 and be.gets == 0
    assert eng.total.get("race_skipped_pool_brake") == 1


def test_racing_read_does_not_hide_a_store_that_came_up_short():
    class Peered(FakeBackend):
        peer_deletes = 0

        def delete_as_peer(self, kid, size):
            Peered.peer_deletes += 1
            return self.delete(kid, size)
    be = Peered()
    eng = Soak(be, cfg(), log=quiet)
    eng.t0 = time.monotonic()
    be.tear_next_put = 1
    eng.race_read_delete()
    out = eng.summary()
    assert out["checks"]["truncated"]["value"] == 1 and out["verdict"] == "FAILED"
    assert Peered.peer_deletes == 0 and be.gets == 0, "the evidence is left where it is"


def test_delete_refused_by_a_lock_is_not_a_loss():
    be = FakeBackend()
    be.busy_next_delete = 5
    out = run(be, cfg(race_frac=0.0, exclusive=True, duration_s=2.0))
    assert out["verdict"] == "PASSED", out["checks"]
    assert out["totals"].get("delete_busy") == 5, out["totals"]
    assert out["totals"]["delete"] > 5, "the refused ones must be retried, not forgotten"


def test_content_speed_is_not_the_bottleneck():
    """Threads must overlap. Pure-Python build/verify held the GIL and capped
    the whole harness at a fraction of a GB/s."""
    size = 64 << 20
    bufs = [content.build(i, size) for i in range(4)]
    t0 = time.monotonic()
    for i, b in enumerate(bufs):
        assert content.verify(i, size, b) is None
    one = (time.monotonic() - t0) / 4
    # The rate is a property of the machine and of what else it is doing, so
    # it only fails the run where someone asked: SOAK_PERF=1 on a quiet node.
    if os.environ.get("SOAK_PERF") == "1":
        assert size / one > 1e9, f"verify runs at {size / one / 1e9:.2f} GB/s"


# -- brakes ------------------------------------------------------------------
def test_low_pool_space_stops_writes_and_trims():
    be = FakeBackend()
    space = {"v": (0.60, 0.50)}
    eng = Soak(be, cfg(duration_s=2.4, race_frac=0.0), space_fn=lambda: space["v"],
               log=quiet)
    seen = {}

    def squeeze():
        time.sleep(0.8)
        seen["before"] = eng.live_bytes
        space["v"] = (0.20, 0.50)           # pool below 25 %
        time.sleep(1.2)
        seen["braked"] = eng.pool_brake
        seen["after"] = eng.live_bytes
        seen["puts"] = eng.total.get("put", 0)
        time.sleep(0.25)
        seen["puts_later"] = eng.total.get("put", 0)
    threading.Thread(target=squeeze, daemon=True).start()
    out = eng.run()
    assert out["verdict"] == "PASSED"
    assert seen["braked"] is True
    assert seen["after"] <= 0.55 * (8 << 20), seen
    assert seen["puts_later"] == seen["puts"], "no stores while the pool is low"
    assert out["totals"].get("brake_pool") == 1


def test_emptiest_target_trips_the_brake_too():
    eng = Soak(FakeBackend(), cfg(duration_s=0.9), space_fn=lambda: (0.80, 0.10), log=quiet)
    out = eng.run()
    assert out["totals"].get("brake_pool") == 1 and out["totals"].get("put", 0) == 0


def test_enospc_from_a_store_brakes_without_failing():
    be = FakeBackend()
    be.fail_put = OSError(28, "No space left on device")
    out = run(be, cfg(race_frac=0.0, duration_s=0.6))
    assert out["verdict"] == "PASSED", out["checks"]
    assert out["totals"]["enospc"] >= 1


def test_slow_probes_throttle_then_release():
    be = FakeBackend()
    eng = Soak(be, cfg(duration_s=3.0, lat_baseline_s=0.001, lat_factor=5,
                       lat_floor_s=0.004, probe_interval_s=0.02), log=quiet)
    seen = {}

    def slow():
        time.sleep(0.4)
        be.probe_delay = 0.02               # 40 ms round trip against a 5 ms limit
        time.sleep(1.0)
        seen["throttled"] = eng.throttle
        be.probe_delay = 0.0
        time.sleep(1.2)
        seen["released"] = eng.throttle
    threading.Thread(target=slow, daemon=True).start()
    out = eng.run()
    assert seen["throttled"] < 1.0, seen
    assert seen["released"] == 1.0, seen
    assert out["totals"].get("brake_latency", 0) >= 1
    assert out["verdict"] == "PASSED"


def test_stop_file_ends_the_run_and_output_is_written():
    with tempfile.TemporaryDirectory() as d:
        stop = os.path.join(d, "STOP")
        eng = Soak(FakeBackend(), cfg(duration_s=30, stop_file=stop, out_dir=d), log=quiet)
        threading.Timer(0.6, lambda: open(stop, "w").close()).start()
        t0 = time.monotonic()
        out = eng.run()
        assert time.monotonic() - t0 < 5
        assert out["stop_reason"] == "stop file" and out["verdict"] == "PASSED"
        kinds = sorted(f.split("-")[1] for f in os.listdir(d) if f.startswith("soak-"))
        assert kinds == ["events", "failures", "metrics", "summary"], kinds
        metrics = [f for f in os.listdir(d) if f.startswith("soak-metrics")][0]
        assert os.path.getsize(os.path.join(d, metrics)) > 0


def main():
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"all {len(tests)} soak harness tests passed")


if __name__ == "__main__":
    main()
