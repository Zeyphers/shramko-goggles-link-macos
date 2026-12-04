"""Split an H.264 Annex-B elementary stream into access units.

The encoder is asked to emit an access unit delimiter (AUD, NAL type 9) before
every picture (`-aud 1`). Each yielded access unit starts with its AUD and
keeps every following NAL (SPS/PPS on keyframes, then the slice) - a complete,
standard Annex-B access unit the goggles' hardware decoder accepts.

Approach adapted from Ammaar-Alam/goggles-bridge goggles_bridge/annexb.py
(GPL-3.0); here the AUD is kept, not stripped.
"""
import re
import time

_AUD = re.compile(rb'\x00\x00\x00\x01\x09|\x00\x00\x01\x09')
_START = re.compile(rb'\x00\x00\x00\x01|\x00\x00\x01')


def nal_types(au):
    """Return the list of NAL unit types in an access unit."""
    types = []
    for m in _START.finditer(au):
        i = m.end()
        if i < len(au):
            types.append(au[i] & 0x1F)
    return types


def strip_filler(au):
    """Remove filler NAL units (type 12) with their start codes; other bytes stay identical.

    NVENC CBR pads pictures with filler NALs (80 % of sent bytes in the recon); the decoder
    does not need them. Returns (stripped_au, bytes_removed).
    """
    starts = [(m.start(), m.end()) for m in _START.finditer(au)]
    if not starts:
        return au, 0
    out = bytearray()
    removed = 0
    for k, (a, e) in enumerate(starts):
        b = starts[k + 1][0] if k + 1 < len(starts) else len(au)
        if e < len(au) and (au[e] & 0x1F) == 12:
            removed += b - a
        else:
            out += au[a:b]
    if not removed:
        return au, 0
    return bytes(out), removed


class PtsClock:
    """Microsecond pts that is strictly increasing (perf_counter, not the 15.6 ms monotonic tick)."""

    def __init__(self):
        self.last = -1

    def next(self):
        t = time.perf_counter_ns() // 1000
        if t <= self.last:
            t = self.last + 1
        self.last = t
        return t

    def at(self, t_us):
        """pts for a given time in microseconds (a capture time in 1 ms FLV steps): kept unique and
        strictly increasing, so two pictures stamped in the same millisecond never share a pts."""
        t = int(t_us)
        if t <= self.last:
            t = self.last + 1
        self.last = t
        return t


def is_idr(au):
    """True if the access unit holds an IDR picture (NAL type 5)."""
    return 5 in nal_types(au)


class AccessUnitSplitter:
    """Feed raw encoder bytes, get back whole access units."""

    def __init__(self, max_au_bytes=4 * 1024 * 1024):
        self.max = max_au_bytes
        self.buf = bytearray()

    def feed(self, data):
        self.buf.extend(data)
        starts = [m.start() for m in _AUD.finditer(self.buf)]
        units = []
        if not starts:
            if len(self.buf) > self.max:
                raise ValueError('no AUD found; is -aud 1 set?')
            return units
        # bytes before the first AUD cannot start an AU; drop them
        if starts[0] > 0:
            del self.buf[:starts[0]]
            starts = [s - starts[0] for s in starts]
        for a, b in zip(starts, starts[1:]):
            au = bytes(self.buf[a:b])
            if len(au) > self.max:
                raise ValueError('access unit exceeds %d bytes' % self.max)
            units.append(au)
        # keep the last (possibly incomplete) AU in the buffer
        if len(starts) > 1:
            del self.buf[:starts[-1]]
        return units

    def flush(self):
        if self.buf and _AUD.match(self.buf):
            au = bytes(self.buf)
            self.buf.clear()
            return [au]
        self.buf.clear()
        return []
