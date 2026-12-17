# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Gluesys Co., Ltd.
"""Object content that can be rebuilt from its name, and checked against it.

A soak run reads far more than any one process wrote: the other node's
objects, and objects left by a run that ended days ago. Keeping the originals
to compare against is therefore not an option. Instead an object's bytes are
a pure function of ``(kid, size)``, both of which are in its name, so any
reader can regenerate what it should have got.

Layout: the object is cut into BLOCK-sized blocks. Each block is the same
per-object pseudo-random pattern, with a header stamped over its first bytes:

    magic "SOAK" | kid (u64) | block index (u32) | object size (u64)

The pattern makes two objects differ everywhere, so content blended from
another object shows up at once. The header makes a block that is correct for
the object but in the wrong place show up too, and it lets a mismatch be
attributed: the header found in the bad block names the object and offset the
bytes really belong to.

BLOCK is deliberately not the DAOS chunk size (1 MiB here, 4 MiB on the perf
testbed): 256 KiB puts several headers inside every chunk, so a swapped or
stale chunk cannot line up with a block boundary and hide.
"""

import ctypes
import hashlib
import struct

# Building and comparing through libc rather than with Python's own bytes
# operations is what lets a dozen worker threads make progress at once: a
# ctypes call drops the GIL for its duration, a bytearray multiply or a
# memoryview compare does not. With the pure-Python version the whole harness
# moved 0.3 GB/s whatever the storage could do, and its 4 KiB latency probe
# measured GIL queueing (220 ms) instead of the cluster.
_libc = ctypes.CDLL(None)
_libc.memcpy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
_libc.memcpy.restype = ctypes.c_void_p
_libc.memcmp.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
_libc.memcmp.restype = ctypes.c_int

BLOCK = 256 * 1024
MAGIC = b"SOAK"
_HDR = struct.Struct("<4sQIQ")
HDR_LEN = _HDR.size  # 24


def _pattern(kid: int) -> bytes:
    return hashlib.shake_256(b"lmcache-daos-soak\0" + struct.pack("<Q", kid)).digest(BLOCK)


def _addr(buf):
    """(keep-alive object, address) of a writable buffer's first byte."""
    view = (ctypes.c_char * len(buf)).from_buffer(buf)
    return view, ctypes.addressof(view)


def build(kid: int, size: int, into: bytearray = None) -> bytearray:
    """The bytes object ``(kid, size)`` must contain.

    ``into`` is a buffer of exactly ``size`` bytes to fill instead of making a
    new one. Callers in a hot loop want that: ``bytearray(n)`` zero-fills under
    the GIL, which on its own held eight reader threads to the throughput of
    one.
    """
    if size < HDR_LEN:
        raise ValueError(f"object must be at least {HDR_LEN} bytes, got {size}")
    pat = _pattern(kid)
    buf = bytearray(size) if into is None else into
    if len(buf) != size:
        raise ValueError(f"buffer is {len(buf)} bytes, object is {size}")
    view, base = _addr(buf)
    for i, off in enumerate(range(0, size, BLOCK)):
        n = min(BLOCK, size - off)
        _libc.memcpy(base + off, pat, n)
        if n >= HDR_LEN:            # a tail shorter than a header keeps the pattern
            _HDR.pack_into(buf, off, MAGIC, kid, i, size)
    del view
    return buf


def poison(buf: bytearray) -> None:
    """Wipe every block header in a buffer about to be read into.

    A reused buffer still holds the last object read into it. Reading that
    same object again through a call that claims success but transfers nothing
    would then verify. With the headers gone it cannot.
    """
    blank = bytes(HDR_LEN)
    for off in range(0, len(buf) - HDR_LEN + 1, BLOCK):
        buf[off:off + HDR_LEN] = blank


def _same(kid: int, size: int, got: bytearray) -> bool:
    """Exactly object ``(kid, size)``? Compared block by block against the
    pattern, so the expected object is never materialised."""
    pat = _pattern(kid)
    pat_addr = ctypes.cast(ctypes.c_char_p(pat), ctypes.c_void_p).value
    view, base = _addr(got)
    try:
        for i, off in enumerate(range(0, size, BLOCK)):
            n = min(BLOCK, size - off)
            skip = 0
            if n >= HDR_LEN:
                if _HDR.unpack_from(got, off) != (MAGIC, kid, i, size):
                    return False
                skip = HDR_LEN
            if n > skip and _libc.memcmp(base + off + skip, pat_addr + skip, n - skip) != 0:
                return False
        return True
    finally:
        del view


def _ranges(blocks):
    """Block indices as [start_MiB, end_MiB) pairs, merged."""
    out = []
    for b in blocks:
        lo, hi = b * BLOCK / (1 << 20), (b + 1) * BLOCK / (1 << 20)
        if out and out[-1][1] == lo:
            out[-1][1] = hi
        else:
            out.append([lo, hi])
    return out


class Mismatch:
    """Where and how a read differed from what it should have been."""

    def __init__(self, kid, size, offset, got_len, foreign, zero_blocks=None,
                 bad_blocks=0):
        self.zero_blocks = zero_blocks or []   # indices of blocks that are all zero
        self.bad_blocks = bad_blocks           # how many blocks differ at all
        self.kid = kid
        self.size = size
        self.offset = offset        # first differing byte (or got_len if short)
        self.got_len = got_len
        self.foreign = foreign      # (kid, block, size) of the header found there

    @property
    def only_holes(self) -> bool:
        """Full length, and every block that differs is zero-filled: the
        shape of a read that overlapped a remove (README), and of nothing
        else this harness has seen."""
        return (self.got_len == self.size and self.bad_blocks > 0
                and len(self.zero_blocks) == self.bad_blocks)

    def as_dict(self) -> dict:
        d = {"kid": f"{self.kid:016x}", "size": self.size,
             "first_bad_offset": self.offset, "got_len": self.got_len}
        if self.zero_blocks:
            # A hole, not foreign data: what a read returns for a range that
            # was punched (deleted) underneath it.
            d["zero_blocks"] = len(self.zero_blocks)
            d["zero_ranges_mib"] = _ranges(self.zero_blocks)
        if self.foreign:
            fk, fb, fs = self.foreign
            d["found_header"] = {"kid": f"{fk:016x}", "block": fb, "size": fs,
                                 "same_object": fk == self.kid and fs == self.size}
        return d

    def __repr__(self) -> str:
        return f"Mismatch({self.as_dict()})"


def verify(kid: int, size: int, got) -> "Mismatch | None":
    """None if ``got`` is exactly object ``(kid, size)``; else a Mismatch.

    ``got`` is any buffer. A short buffer is a mismatch at its own length --
    callers that treat a short read as a miss must check the length first.
    """
    if len(got) == size:
        if not isinstance(got, bytearray):
            got = bytearray(got)
        if _same(kid, size, got):
            return None
    # Slow path, taken only to describe a failure.
    want = build(kid, size)
    mv = memoryview(got)
    n = min(len(mv), size)
    bad = n
    for off in range(0, n, BLOCK):
        end = min(off + BLOCK, n)
        if mv[off:end] != memoryview(want)[off:end]:
            a, b = bytes(mv[off:end]), bytes(want[off:end])
            bad = off + next(i for i in range(len(a)) if a[i] != b[i])
            break
    foreign = None
    blk = (bad // BLOCK) * BLOCK
    if len(mv) - blk >= HDR_LEN:
        magic, fk, fb, fs = _HDR.unpack_from(mv, blk)
        if magic == MAGIC:
            foreign = (fk, fb, fs)
    zero = bytes(BLOCK)
    zeros = [off // BLOCK for off in range(0, n, BLOCK)
             if mv[off:min(off + BLOCK, n)] == zero[:min(BLOCK, n - off)]]
    wmv = memoryview(want)
    nbad = sum(1 for off in range(0, n, BLOCK)
               if mv[off:min(off + BLOCK, n)] != wmv[off:min(off + BLOCK, n)])
    return Mismatch(kid, size, bad, len(mv), foreign, zeros, nbad)
