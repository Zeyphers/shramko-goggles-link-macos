"""Goggles 2 / Integra path ("path A" in docs/ARCHITECTURE.md): the PC screen into stock DJI Goggles 2
(zv900) or DJI Goggles Integra (zv901) while they show More > DJI Virtual Flight, through goggles-bridge
(Ammaar-Alam, GPL-3.0). The goggles keep their firmware; nothing is written to them.

Experimental. The launcher reaches this module only with --experimental-bridge (device_profiles.BRIDGE_FLAG).
Without the flag it behaves as 1.3.1: these models are refused and nothing is sent to them.

What this path sends, and nothing else: whole packets of TEMPLATES (heartbeat 00/00, identity 00/ff,
simulator mode 0b/1a, video 0b/53, each with its fixed route, flags and payload). GuardedTransport reads every
outgoing USB write and refuses anything else; on a new open only the identity request goes out (stage 1),
the rest only after the goggles named themselves (stage 2). So no service mode (cmd 0x64), no ADB, no
command scan, no file ever reaches a device on this path. The device is
chosen by its USB bus name / port from PnP data, never "the first DJI device" (two DJI devices share 2ca3:0020).
The PC's driver is never changed here: the DJI driver 5.0.0.7 (libusb0_device, from DJI Assistant 2
Consumer Drones Series) is required and WinUSB is not bound for these models.

Frame guard: a frame of about 65 KB or more can leave the goggles' screen black until they are power-cycled.
goggles-bridge caps the encoder buffer at MAX_FRAME_BYTES (56 000 bytes) and skips larger frames on Windows;
GuardedTransport measures every frame across writes and stops the stream at the first larger one on every
OS as well. These limits are never raised.

goggles-bridge is a dependency: scripts/fetch_upstreams.ps1 puts it in _upstream/goggles-bridge at the commit
in THIRD_PARTY.md. It is not copied into this tree and its files keep their licence. The installer carries the
files the manifest lists, unmodified, under BUNDLE_DIR (packaging/ShramkoGogglesLink-Setup.spec calls
bundle_datas, which refuses the build on any difference); the frozen program checks them again before import.

No head tracking on this path: Virtual Flight sends no pose to the PC.

Part of Shramko Goggles Link, AGPL-3.0-or-later.
"""
import collections
import errno
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import os
import re
import struct
import sys
import threading
import time
import types
from pathlib import Path

import _paths
import device_profiles
import duml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
FLAG = device_profiles.BRIDGE_FLAG
UPSTREAM_ENV = 'SHRAMKO_GOGGLES_BRIDGE'           # another checkout of goggles-bridge (source runs only; D8)
UPSTREAM_DIR = REPO / '_upstream' / 'goggles-bridge'
UPSTREAM_PACKAGE = 'goggles_bridge'
PINNED_COMMIT = 'f15306426c0ba063daec9acf4dfdcf4538f5be69'      # THIRD_PARTY.md: goggles-bridge 0.3.2
MANIFEST_NAME = 'goggles_bridge.sha256'
MANIFEST = HERE / MANIFEST_NAME                   # SHA-256 of every file of goggles_bridge/ at PINNED_COMMIT (D13)
BUNDLE_DIR = 'goggles-bridge'                     # in the frozen bundle: <bundle>/goggles-bridge/goggles_bridge/...
UPSTREAM_GUI = UPSTREAM_PACKAGE + '/app/'         # upstream's window program: bundled as data, never imported here
FETCH_HINT = 'powershell -ExecutionPolicy Bypass -File scripts\\fetch_upstreams.ps1'      # source runs only
BUNDLE_HINT = 'Download the installer again from the project page.'                      # frozen build
DJI_ASSISTANT = 'https://www.dji.com/downloads/softwares/dji-assistant-2-consumer-drones-series'
DRIVER_SERVICE = 'libusb0_device'                 # DJI driver 5.0.0.7 on the control interface MI_04

MAX_FRAME_BYTES = 56_000                          # = goggles_bridge.engine.MAX_FRAME_BYTES; never raised
MAX_VBV_BITS = MAX_FRAME_BYTES * 8
# DUML V1 on the wire: 1023-byte packets, 13 bytes framing + 32 bytes video metadata, 978 encoded bytes each
V1_PACKET, V1_FRAMING, V1_CHUNK = 1023, 45, 978
V1_HEADER = 13
VIDEO_HEADER, VIDEO_LAST = 32, 2                  # video payload: 32-byte header, byte 2 = 1 on a frame's last packet

HEARTBEAT, IDENTITY, SIM_MODE, VIDEO = (0x00, 0x00), (0x00, 0xFF), (0x0B, 0x1A), (0x0B, 0x53)
# Addresses: type in the low 5 bits, index in the high 3. Flags byte: response bit 0x80, ack type in bits 5-6,
# encryption in bits 0-2; control packets go out with ack 2 (0x40), video with 0, never a response or encrypted.
HOST_ADDR = 10 | (1 << 5)                         # the PC, 10/1
GOGGLES_0, GOGGLES_1 = 28, 28 | (1 << 5)          # the goggles, 28/0 and 28/1
FLAGS_CONTROL, FLAGS_VIDEO = 0x40, 0x00
Template = collections.namedtuple('Template', 'cmd receiver flags payload')     # payload None: video, checked by size
# The whole packets this path ever sends (sender 10/1, version 1, both CRCs valid), by name.
TEMPLATES = {
    'heartbeat': Template(HEARTBEAT, GOGGLES_0, FLAGS_CONTROL, bytes.fromhex('000020000000')),
    'identity': Template(IDENTITY, GOGGLES_1, FLAGS_CONTROL, b'\x00'),
    'simulator mode': Template(SIM_MODE, GOGGLES_0, FLAGS_CONTROL, bytes.fromhex('01010000')),
    'video': Template(VIDEO, GOGGLES_1, FLAGS_VIDEO, None),
}
# Stage 1: a new open, the goggles have not named themselves. Stage 2: exact Goggles 2 / Integra identity.
# (A lead amendment N1 would add 'heartbeat' to stage 1 for the probe only: see the lane plan, S7.)
STAGE_TEMPLATES = {1: ('identity',), 2: ('heartbeat', 'identity', 'simulator mode', 'video')}
ALLOWED = {t.cmd: name for name, t in TEMPLATES.items()}       # (cmd_set, cmd_id) -> name, for counting and logs
MODELS = {'ZV900': 'DJI Goggles 2', 'ZV901': 'DJI Goggles Integra'}      # identity codes this path streams to

FPS_CHOICES = (60, 100)                           # only what ran live on Goggles 2 (t4-c r1 m1)
STOP_TEXT = '\nStopped. Nothing more is sent to the goggles.'      # Ctrl+C: what the program did, nothing more
BITRATE_CHOICES = (8, 10, 12, 16, 20, 24, 30, 32, 40)
ENCODERS = {'nvenc': 'nvenc', 'h264_nvenc': 'nvenc', 'amf': 'amf', 'h264_amf': 'amf'}
CAPTURES = ('gfxcapture', 'ddagrab')
# t4-c r2 R2: the bridge path's default capture. goggles-bridge f153064 defaults NVENC to gfxcapture, whose pacing
# filter (select + setpts=N/...) sends no picture while the screen is still; its engine then restarts the capture
# after SILENT_SECONDS = 5 (engine.py, "FFmpeg 9.0 sends no pictures on a still screen"). ddagrab sends at the asked
# rate on a still screen (live: Integra 01.09 on RTX 4070, 3,122 frames in 60 s, no restart; Integra 03.12 on a
# hybrid laptop, 1,246.9 s), and it is the capture that works where gfxcapture + NVENC cannot open the encoder.
DEFAULT_CAPTURE = 'ddagrab'
STILL_SCREEN_TEXT = ('The screen is still: gfxcapture sends no picture then, so the capture restarts about every '
                     '5 s; the goggles keep the last picture.\n  For a steady picture start with --capture=ddagrab '
                     '(the default).')
SECONDS_STOP_TEXT = '\nStopped after %d s (--bridge-seconds). Nothing more is sent to the goggles.'
VALUE_OPTIONS = ('--fps', '--encoder', '--capture', '--bridge-bitrate-mbps', '--bridge-seconds')
PROBE_FLAG = '--bridge-probe'                     # diagnostic (D16): one identity request, print the reply, exit
BRIDGE_FLAGS = (PROBE_FLAG,)                      # bare flags of this path, accepted only with FLAG
# Identity probe (D12): one identity write per attempt, replies read for up to 1.5 s in 500 ms reads; at most
# 3 attempts without a valid reply per run, counted across reconnects and never reset.
PROBE_ATTEMPTS, PROBE_WINDOW_S, PROBE_READ_MS, PROBE_MAX_READS = 3, 1.5, 500, 30
PROBE_SEQ = 0x2700                                # sequence of attempt k is PROBE_SEQ + k
RESPONSE_BIT = 0x80
IDENTITY_TEXT = re.compile(rb'E3T (ZV90[01])(?= |\x00|\Z)')     # D11: byte-exact, case-sensitive, at the start
HINT_AFTER_S, REMIND_EVERY_S = 12.0, 25.0

EXPERIMENTAL_NOTICE = ('Experimental: DJI Goggles 2 / Goggles Integra path (--experimental-bridge). The goggles keep '
                       'their firmware;\n  this program sends them only the Virtual Flight handshake and the picture. '
                       'No head tracking on this path.')
VIRTUAL_FLIGHT_HINT = ('On the goggles, open More > DJI Virtual Flight and leave that screen showing.\n'
                       '  The goggles answer, but outside that screen they do not take the picture. '
                       'This window keeps waiting.')
READY_TEXT = 'READY: the first frame was sent to the goggles (no head tracking on this path).'
READY_STOP = 'Put the goggles on. Leave this window open; close it or press Ctrl+C to stop.'
LOST_TEXT = 'The goggles left USB (cable pulled or switched off). Waiting for them to come back...'
BACK_TEXT = 'The goggles are back on USB.'


class BridgeError(RuntimeError):
    """The bridge path cannot run or had to stop; the message is for the window."""


class ForbiddenPacket(BridgeError):
    """A write held a DUML command this path never sends (device-safety rule 2)."""


class FrameTooLarge(BridgeError):
    """Frames over MAX_FRAME_BYTES kept coming (hard safety rule 2)."""


class Refused(BridgeError):
    """The run stops, nothing more is sent, and the factory refuses every later open (not retried)."""


class IdentityRefused(Refused):
    """The device named another model, or gave no valid identity reply PROBE_ATTEMPTS times."""


class DeviceRefused(Refused):
    """More than one DJI device on USB, or the one device is not the launcher's pick (D5): refused before any
    write, checked at every open."""


class BusyClaim(Refused):
    """Another program (most likely DJI Assistant 2) holds interface 4: the run stops with BUSY_TEXT (D17), no
    waiting loop, no attempt counted, nothing written."""


BUSY_TEXT = ("Another program holds the goggles' USB link, most likely DJI Assistant 2. Close DJI Assistant 2, "
             'then start again.\n  Nothing was sent to the goggles.')
LIBUSB_ERROR_BUSY = -6                            # libusb1 code
LIBUSB0_ERROR_BUSY = -errno.EBUSY                 # libusb0 returns -errno (PyUSB: backend_error_code)
ERROR_BUSY = 170                                  # Windows: "The requested resource is in use."
LIBUSB0_CLAIM = 'could not claim interface'      # libusb0's own English prefix, then "win error: <Windows text>"


def windows_message(code):
    """The text Windows gives for `code` in the language of this Windows (FormatMessage); '' elsewhere."""
    try:
        import ctypes
        return ctypes.FormatError(code).strip().rstrip('.').strip()
    except Exception:  # noqa: BLE001 - no Windows, no text
        return ''


def ansi_encoding():
    """The code page libusb0 writes its messages in (the ANSI code page of this Windows)."""
    return 'mbcs' if os.name == 'nt' else 'latin-1'


def error_texts(exc):
    """str(exc) and every text argument; bytes (libusb0's message through PyUSB) decoded from the ANSI code page."""
    texts = [str(exc)]
    for a in getattr(exc, 'args', ()):
        if isinstance(a, (bytes, bytearray)):
            texts.append(bytes(a).decode(ansi_encoding(), errors='replace'))
        elif isinstance(a, str):
            texts.append(a)
    return [t.lower() for t in texts]


def is_busy_claim(exc):
    """True when `exc` (or an exception it was raised from) is a busy claim of the USB interface. By code first:
    errno EBUSY, the libusb1 / libusb0 busy codes, Windows ERROR_BUSY (winerror 170), or libusb0's claim message
    carrying the Windows text of ERROR_BUSY in this Windows' own language (FormatMessage, so a French or German
    Windows matches too). English words ("busy", "in use") only as the last fallback. libusb0 itself maps
    ERROR_BUSY to a general code (not checked against its source here), so its text is the code it gives."""
    busy_text = windows_message(ERROR_BUSY).lower()
    seen = 0
    while exc is not None and seen < 8:
        if (getattr(exc, 'errno', None) == errno.EBUSY or getattr(exc, 'winerror', None) == ERROR_BUSY
                or getattr(exc, 'backend_error_code', None) in (LIBUSB_ERROR_BUSY, LIBUSB0_ERROR_BUSY)):
            return True
        texts = error_texts(exc)
        if busy_text and any(LIBUSB0_CLAIM in t and busy_text in t for t in texts):
            return True
        if any('busy' in t or 'in use' in t for t in texts):
            return True
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return False


# ---------------------------------------------------------------------------------------------
# The guard: what may go out, and how large a frame may be
# ---------------------------------------------------------------------------------------------

Packet = collections.namedtuple('Packet', 'sender receiver seq flags cmd payload')


def parse_packets(data):
    """Every DUML V1 packet of one USB write, in order, as Packet.

    Checks the 0x55 start, the 10-bit length, version 1, the header CRC-8 and the packet CRC-16; anything
    else raises ForbiddenPacket, so bytes that are not whole, valid V1 packets never go out either."""
    data = bytes(data)
    k, out = 0, []
    while k < len(data):
        if len(data) - k < V1_HEADER or data[k] != 0x55:
            raise ForbiddenPacket('not a DUML V1 packet at byte %d of the write' % k)
        word = struct.unpack_from('<H', data, k + 1)[0]
        size, version = word & 0x3FF, word >> 10
        if size < V1_HEADER or k + size > len(data):
            raise ForbiddenPacket('bad DUML V1 length at byte %d of the write' % k)
        if version != 1:
            raise ForbiddenPacket('DUML version %d at byte %d of the write: this path sends only V1' % (version, k))
        pkt = data[k:k + size]
        if duml.crc8(pkt[:3]) != pkt[3] or duml.crc16(pkt[:-2]) != struct.unpack_from('<H', pkt, size - 2)[0]:
            raise ForbiddenPacket('bad DUML V1 checksum at byte %d of the write' % k)
        out.append(Packet(pkt[4], pkt[5], struct.unpack_from('<H', pkt, 6)[0], pkt[8], (pkt[9], pkt[10]),
                          pkt[11:-2]))
        k += size
    return out


def packets_in(data):
    """(cmd_set, cmd_id) of every DUML V1 packet in one USB write, in order (see parse_packets)."""
    return [p.cmd for p in parse_packets(data)]


def template_of(pkt):
    """The name of the TEMPLATES entry this packet matches as a whole, or None."""
    for name, t in TEMPLATES.items():
        if (pkt.sender, pkt.receiver, pkt.flags, pkt.cmd) != (HOST_ADDR, t.receiver, t.flags, t.cmd):
            continue
        if t.payload is not None:
            return name if pkt.payload == t.payload else None
        size = len(pkt.payload) - VIDEO_HEADER                 # video: 32-byte header + 1 to 978 encoded bytes
        return name if 1 <= size <= V1_CHUNK else None
    return None


def build_packet(name, seq):
    """The bytes of a control template (heartbeat, identity, simulator mode) with sequence `seq`."""
    t = TEMPLATES[name]
    if t.payload is None:
        raise ValueError('%s has no fixed payload' % name)
    body = bytes([HOST_ADDR, t.receiver, seq & 0xFF, (seq >> 8) & 0xFF, t.flags, t.cmd[0], t.cmd[1]]) + t.payload
    return duml.frame(body)


def check_outgoing(data, stage=1):
    """The packets of one write; ForbiddenPacket unless every packet is a whole template of `stage`
    (STAGE_TEMPLATES) and video is not mixed with control packets in the same write."""
    if stage not in STAGE_TEMPLATES:
        raise ForbiddenPacket('unknown guard stage %r' % (stage,))
    allowed = STAGE_TEMPLATES[stage]
    pkts = parse_packets(data)
    for p in pkts:
        name = template_of(p)
        if name is None:
            raise ForbiddenPacket('refused to send DUML %02x/%02x from %02x to %02x, flags %02x, %d payload bytes: '
                                  'not one of the packets this path sends (%s)'
                                  % (p.cmd[0], p.cmd[1], p.sender, p.receiver, p.flags, len(p.payload),
                                     ', '.join(TEMPLATES)))
        if name not in allowed:
            raise ForbiddenPacket('refused to send %s (DUML %02x/%02x) in guard stage %d: before the goggles named '
                                  'themselves only %s goes out' % (name, p.cmd[0], p.cmd[1], stage, ', '.join(allowed)))
    kinds = {p.cmd == VIDEO for p in pkts}
    if len(kinds) > 1:
        raise ForbiddenPacket('refused a write that mixes video with control packets')
    return pkts


def wire_limit(frame_bytes=MAX_FRAME_BYTES):
    """Bytes one video frame of `frame_bytes` takes on the wire once packetized (978 encoded bytes a packet)."""
    full, rest = divmod(frame_bytes, V1_CHUNK)
    return full * V1_PACKET + (rest + V1_FRAMING if rest else 0)


class GuardedTransport:
    """The upstream USB transport behind the whole-packet guard and the frame guard.

    Stage 1 (every new transport): only the identity template goes out. open_stage2() is called by the
    wrapper's identity probe after an exact Goggles 2 / Integra reply on this open; then the four templates
    of STAGE_TEMPLATES[2] go out. A reconnect builds a new transport, so it starts in stage 1 again.

    write(): every packet must be a whole template of the current stage; a write never mixes video with
    control packets. The frame guard adds the encoded bytes of the video packets across writes until the
    packet with the last-fragment flag; the first frame over MAX_FRAME_BYTES raises FrameTooLarge before its
    write goes out, and every later write is refused (no silent drop, no resync in the middle of a frame).
    On Windows goggles-bridge skips such frames before they get here; on other systems this is the only guard."""

    def __init__(self, inner, on_event=None, limit=MAX_FRAME_BYTES, stage=1):
        if stage not in STAGE_TEMPLATES:
            raise ValueError('unknown guard stage %r' % (stage,))
        self.inner = inner
        self.on_event = on_event or (lambda event, **fields: None)
        self.limit = limit
        self.stage = stage
        self.frame_bytes = 0              # encoded bytes of the video frame in progress
        self.stopped = None               # the FrameTooLarge message once the guard stopped the stream
        self.sent = {}                    # (cmd_set, cmd_id) -> packets written

    def open_stage2(self):
        """The goggles named themselves as Goggles 2 / Integra on this open: heartbeat, simulator mode and
        video may go out from now on. Only the identity probe calls this."""
        self.stage = 2

    def write(self, data):
        data = bytes(data)
        if self.stopped:
            raise FrameTooLarge(self.stopped)
        pkts = check_outgoing(data, self.stage)
        frame = self.frame_bytes
        for p in pkts:
            if p.cmd != VIDEO:
                continue
            frame += len(p.payload) - VIDEO_HEADER
            if frame > self.limit:
                self.stopped = ('A frame larger than the goggles accept (over %d bytes) reached the guard; it was '
                                'not sent. The stream stopped; lower the bitrate (--bridge-bitrate-mbps=16)'
                                % self.limit)
                self.on_event('frame_guard', wire_bytes=len(data), frame_bytes=frame, limit=self.limit, dropped=1)
                raise FrameTooLarge(self.stopped)
            if p.payload[VIDEO_LAST] == 1:
                frame = 0
        self.inner.write(data)
        self.frame_bytes = frame
        for p in pkts:
            self.sent[p.cmd] = self.sent.get(p.cmd, 0) + 1

    def read(self, timeout_ms=100):
        return self.inner.read(timeout_ms)

    def close(self):
        close = getattr(self.inner, 'close', None)
        if close is not None:
            close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        exit_ = getattr(self.inner, '__exit__', None)
        if exit_ is not None:
            return exit_(*exc)
        self.close()
        return False


# ---------------------------------------------------------------------------------------------
# The identity probe: stage 1 of every open (D3, D11, D12)
# ---------------------------------------------------------------------------------------------

Identity = collections.namedtuple('Identity', 'code text')      # code 'ZV900' / 'ZV901', or None: another model


def incoming_packets(data):
    """Every CRC-valid DUML V1 packet found in bytes read from the device, as Packet; anything else is skipped."""
    data = bytes(data)
    k, out = 0, []
    while k <= len(data) - V1_HEADER:
        if data[k] != 0x55:
            k += 1
            continue
        word = struct.unpack_from('<H', data, k + 1)[0]
        size, version = word & 0x3FF, word >> 10
        pkt = data[k:k + size]
        if (version != 1 or size < V1_HEADER or len(pkt) < size or duml.crc8(pkt[:3]) != pkt[3]
                or duml.crc16(pkt[:-2]) != struct.unpack_from('<H', pkt, size - 2)[0]):
            k += 1
            continue
        out.append(Packet(pkt[4], pkt[5], struct.unpack_from('<H', pkt, 6)[0], pkt[8], (pkt[9], pkt[10]),
                          pkt[11:-2]))
        k += size
    return out


def reply_text(body):
    """The identity text of a reply body (after the status byte) for the window: up to the first NUL, printable."""
    raw = bytes(body).split(b'\x00', 1)[0][:80]
    return ''.join(chr(c) if 32 <= c < 127 else '?' for c in raw)


def match_identity(reply, seq):
    """Identity of the goggles' reply to our identity request `seq` found in `reply` (bytes read), or None.

    A reply counts only as a CRC-valid V1 packet with the response bit, command 00/ff, sender 28/1, receiver
    10/1, sequence `seq` and status 00. Its code is 'ZV900' or 'ZV901' only when the text starts byte-exact
    and case-sensitive with 'E3T ZV900' / 'E3T ZV901' followed by a space, NUL or the end (D11); any other
    text gives code None (another model: the caller stops)."""
    for p in incoming_packets(reply):
        if (p.cmd != IDENTITY or not p.flags & RESPONSE_BIT or p.sender != GOGGLES_1 or p.receiver != HOST_ADDR
                or p.seq != seq & 0xFFFF or not p.payload or p.payload[0] != 0):
            continue
        body = p.payload[1:]
        m = IDENTITY_TEXT.match(body)
        return Identity(m.group(1).decode('ascii') if m else None, reply_text(body))
    return None


def probe_identity(inner, seq, *, clock=time.monotonic):
    """Stage 1 of one open: write the identity template with sequence `seq` once through `inner` (the stage-1
    GuardedTransport), then read for up to PROBE_WINDOW_S in PROBE_READ_MS reads. Returns the Identity of the
    reply (see match_identity) or None when no valid reply came. Writes exactly one packet; never opens stage 2."""
    inner.write(build_packet('identity', seq))
    buf, deadline = b'', clock() + PROBE_WINDOW_S
    for _ in range(PROBE_MAX_READS):
        buf = (buf + bytes(inner.read(PROBE_READ_MS) or b''))[-8192:]
        found = match_identity(buf, seq)
        if found is not None or clock() >= deadline:
            return found
    return None


def refused_text(identity):
    return ('The device answered the identity request as "%s", not as DJI Goggles 2 (E3T ZV900) or Goggles '
            'Integra (E3T ZV901).\n  This path does not stream to it. Only the identity request was sent to it.' % identity.text)


def no_reply_text(attempts):
    return ('The goggles did not answer the identity request (%d tries). Only the identity request was sent to them.\n'
            '  Switch them off and on, plug the cable in again and start again.' % attempts)


# ---------------------------------------------------------------------------------------------
# goggles-bridge, the dependency
# ---------------------------------------------------------------------------------------------

def upstream_root():
    """The goggles-bridge checkout: UPSTREAM_ENV in a source run, else UPSTREAM_DIR. A frozen build ignores the
    environment (D8) and uses the copy in its bundle (BUNDLE_DIR)."""
    if _paths.frozen():
        return Path(_paths.resource_path(BUNDLE_DIR))
    return Path(os.environ.get(UPSTREAM_ENV) or UPSTREAM_DIR)


def manifest_path():
    """The manifest the loader checks against: MANIFEST in a source run, the copy in the bundle when frozen."""
    if _paths.frozen():
        return Path(_paths.resource_path(BUNDLE_DIR + '/' + MANIFEST_NAME))
    return MANIFEST


def _hint():
    return BUNDLE_HINT if _paths.frozen() else 'Fetch it again: ' + FETCH_HINT


def read_manifest(path=None):
    """{'goggles_bridge/<file>': sha256 hex} from a sha256sum-style manifest ('#' lines are comments)."""
    out = {}
    for line in Path(path or manifest_path()).read_text(encoding='ascii').splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            digest, name = line.split(None, 1)
            out[name.strip().lstrip('*')] = digest.lower()
    return out


def verified_sources(root, manifest=None):
    """Bytes of every file under root/goggles_bridge, checked against the manifest before anything is imported.

    CRLF is read as LF (a Windows checkout); `__pycache__` folders are skipped (the loader never reads bytecode).
    BridgeError when a file is changed, missing or extra. Returns {'goggles_bridge/<file>': bytes}."""
    expected = read_manifest(manifest)
    pkg = Path(root) / UPSTREAM_PACKAGE
    found = {}
    for p in sorted(pkg.rglob('*')):
        if '__pycache__' in p.relative_to(pkg).parts or p.is_dir():
            continue
        found[p.relative_to(root).as_posix()] = p.read_bytes().replace(b'\r\n', b'\n')
    changed = sorted(n for n in expected if n in found and hashlib.sha256(found[n]).hexdigest() != expected[n])
    missing = sorted(set(expected) - set(found))
    extra = sorted(set(found) - set(expected))
    if changed or missing or extra:
        what = ['%s: %s' % (k, ', '.join(v[:3]) + (' ...' if len(v) > 3 else ''))
                for k, v in (('changed', changed), ('missing', missing), ('extra', extra)) if v]
        raise BridgeError('goggles-bridge at %s is not the pinned commit %s (%s). Nothing was imported or sent.\n'
                          '  %s' % (root, PINNED_COMMIT[:7], '; '.join(what), _hint()))
    return found


def upstream_imports(sources):
    """Absolute module names the checked goggles-bridge files import (read with ast, nothing run). PyInstaller
    does not look inside data files, so the build lists them as hidden imports. `from m import n` gives m and
    m.n (n may be a submodule); relative imports and goggles_bridge itself are left out. Files of upstream's
    own window program (UPSTREAM_GUI: pywebview, winreg, update download) are left out too: this program never
    imports them, and a GUI package found in the build Python would enter every run of the installer with its
    PyInstaller hooks, also a run without --experimental-bridge (review r22 M1)."""
    import ast
    names = set()
    for name, data in sources.items():
        if not name.endswith('.py') or name.startswith(UPSTREAM_GUI):
            continue
        for node in ast.walk(ast.parse(data, name)):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.add(node.module)
                names.update(node.module + '.' + a.name for a in node.names if a.name != '*')
    return sorted(n for n in names if n.split('.')[0] != UPSTREAM_PACKAGE)


def bundle_datas(root=None, manifest=None):
    """For the installer build (packaging/ShramkoGogglesLink-Setup.spec): the PyInstaller `datas` entries of
    goggles-bridge and the modules it imports. Every file is checked with verified_sources first (the same check
    the frozen loader does), so a changed, missing or extra file stops the build with BridgeError. Only the files
    the manifest lists go in, plus the manifest itself, all under BUNDLE_DIR. Reads files only."""
    root = Path(root or upstream_root())
    manifest = Path(manifest or manifest_path())
    if not (root / UPSTREAM_PACKAGE / 'engine.py').is_file():
        raise BridgeError('goggles-bridge is not fetched (%s).\n  Run: %s' % (root, FETCH_HINT))
    sources = verified_sources(root, manifest)
    datas = [(str(root / name), str(Path(BUNDLE_DIR, name).parent)) for name in sorted(read_manifest(manifest))]
    datas.append((str(manifest), BUNDLE_DIR))
    return datas, upstream_imports(sources)


def bundle_line():
    """--selfcheck of the frozen program: one line, whether the bundled goggles-bridge matches its manifest.
    None in a source run (the per-device line there names the fetched checkout). Reads files only."""
    if not _paths.frozen():
        return None
    try:
        n = len(verified_sources(upstream_root(), manifest_path()))
    except (BridgeError, OSError, ValueError) as e:
        return 'FAIL  goggles-bridge in this build does not match its manifest: %s' % str(e).splitlines()[0]
    return 'PASS  goggles-bridge in this build: %d files match the manifest of %s' % (n, PINNED_COMMIT[:7])


class _VerifiedLoader(importlib.abc.Loader):
    """Runs the checked bytes, never the file read again and never bytecode."""

    def __init__(self, path, source):
        self.path, self.source = path, source

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(compile(self.source, self.path, 'exec', dont_inherit=True), module.__dict__)


class _VerifiedFinder(importlib.abc.MetaPathFinder):
    """Finds goggles_bridge and its submodules among the checked sources only; nothing goes on sys.path."""

    def __init__(self, root, sources):
        self.root, self.sources = Path(root), sources

    def find_spec(self, name, path=None, target=None):
        if name != UPSTREAM_PACKAGE and not name.startswith(UPSTREAM_PACKAGE + '.'):
            return None
        rel = name.replace('.', '/')
        for key, is_pkg in ((rel + '/__init__.py', True), (rel + '.py', False)):
            if key in self.sources:
                origin = str(self.root / key)
                spec = importlib.machinery.ModuleSpec(name, _VerifiedLoader(origin, self.sources[key]),
                                                      origin=origin, is_package=is_pkg)
                spec.has_location = True        # __file__ = origin; __path__ stays [] so no other finder looks
                return spec
        raise ModuleNotFoundError('%s is not in the checked goggles-bridge files' % name, name=name)


def _inside(path, root):
    if not path:
        return False
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, TypeError, ValueError):
        return True


def load_pyusb(root):
    """PyUSB (usb.core, usb.util, usb.backend.libusb0) from the Python install, never from the upstream folder."""
    if 'usb' not in sys.modules:
        try:
            spec = importlib.util.find_spec('usb')
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            raise BridgeError('PyUSB is missing: python -m pip install pyusb. Nothing was sent.')
        if _inside(spec.origin or '', root) or any(_inside(p, root) for p in spec.submodule_search_locations or ()):
            raise BridgeError('A "usb" package inside %s would replace PyUSB; refused before import.' % root)
    import usb.backend.libusb0
    import usb.core
    import usb.util  # noqa: F401 - imported first, before goggles-bridge (D13)
    if _inside(getattr(usb, '__file__', None) or '', root):
        raise BridgeError('PyUSB was loaded from inside %s (%s); refused.' % (root, usb.__file__))
    return usb


def load_upstream(root=None, *, manifest=None):
    """Import goggles-bridge from its fetched checkout (frozen: from the bundle), every file checked against the
    manifest first (D13). No folder is put on sys.path: the package is served by a meta path finder from the
    checked bytes. BridgeError when it is not there, differs from the pin, PyUSB is missing or shadowed, or its
    frame limit differs; nothing is imported or sent then."""
    root = Path(root or upstream_root())
    manifest = manifest or manifest_path()
    if not (root / UPSTREAM_PACKAGE / 'engine.py').is_file():
        if _paths.frozen():
            raise BridgeError('goggles-bridge is missing from this build (%s). Nothing was imported or sent.\n'
                              '  %s' % (root, BUNDLE_HINT))
        raise BridgeError('goggles-bridge is not fetched (%s).\n  Run: %s' % (root, FETCH_HINT))
    sources = verified_sources(root, manifest)
    load_pyusb(root)
    for name in [n for n in sys.modules if n == UPSTREAM_PACKAGE or n.startswith(UPSTREAM_PACKAGE + '.')]:
        del sys.modules[name]
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _VerifiedFinder)]
    sys.meta_path.insert(0, _VerifiedFinder(root, sources))
    import goggles_bridge.engine as engine
    import goggles_bridge.session as session
    import goggles_bridge.usb_transport as usb
    if engine.MAX_FRAME_BYTES != MAX_FRAME_BYTES:
        raise BridgeError('goggles-bridge at %s limits frames at %d bytes; this program expects %d. %s'
                          % (root, engine.MAX_FRAME_BYTES, MAX_FRAME_BYTES, _hint()))
    return types.SimpleNamespace(engine=engine, session=session, usb=usb, root=root)


def upstream_commit(root=None):
    """The checked-out goggles-bridge commit (short), from its .git, or '' when unknown or frozen. Reads files
    only."""
    if _paths.frozen():
        return ''
    root = Path(root or upstream_root())
    try:
        head = (root / '.git' / 'HEAD').read_text(encoding='ascii').strip()
        if head.startswith('ref: '):
            head = (root / '.git' / head[5:]).read_text(encoding='ascii').strip()
        return head[:7]
    except OSError:
        return ''


def find_ffmpeg():
    """FFmpeg for this path. Frozen: the ffmpeg.exe in the bundle (it has h264_nvenc and ddagrab). Else, and when
    the bundle has none: SHRAMKO_FFMPEG, GOGGLES_FFMPEG, the absolute folders of PATH in order, or winget's
    links folder; else None. No shutil.which: on Windows it looks in the current folder first (m5), and a
    relative PATH entry ('.', '') is skipped for the same reason."""
    bundled = _paths.bundled_exe('ffmpeg.exe')
    if bundled and Path(bundled).is_file():
        return str(Path(bundled))
    for env in ('SHRAMKO_FFMPEG', 'GOGGLES_FFMPEG'):
        p = os.environ.get(env, '')
        if p and Path(p).is_file():
            return str(Path(p))
    folders = os.environ.get('PATH', '').split(os.pathsep)
    folders.append(str(Path(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'WinGet', 'Links')))
    name = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
    for folder in folders:
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        p = Path(folder) / name
        if p.is_file():
            return str(p)
    return None


def parse_options(argv):
    """Stream options from the launcher's argv (--name=value), checked here so a typo never starts a run."""
    opts = dict(fps=None, bitrate_mbps=None, seconds=0, capture=None, encoder=None, once='--once' in argv,
                probe=PROBE_FLAG in argv)
    for a in argv:
        if '=' not in a or not a.startswith(VALUE_OPTIONS):
            continue
        name, value = a.split('=', 1)
        if name == '--fps':
            if not value.isdigit() or int(value) not in FPS_CHOICES:
                raise BridgeError('--fps on this path: %s' % ', '.join(map(str, FPS_CHOICES)))
            opts['fps'] = int(value)
        elif name == '--bridge-bitrate-mbps':
            if not value.isdigit() or int(value) not in BITRATE_CHOICES:
                raise BridgeError('--bridge-bitrate-mbps: %s' % ', '.join(map(str, BITRATE_CHOICES)))
            opts['bitrate_mbps'] = int(value)
        elif name == '--bridge-seconds':
            if not value.isdigit() or not 0 <= int(value) <= 3600:
                raise BridgeError('--bridge-seconds: 0 (no limit) to 3600')
            opts['seconds'] = int(value)
        elif name == '--encoder':
            if value.lower() not in ENCODERS:
                raise BridgeError('--encoder on this path: nvenc (NVIDIA) or amf (AMD); the processor and Intel '
                                  'encoders of the Goggles 3 path are not available here')
            opts['encoder'] = ENCODERS[value.lower()]
        elif name == '--capture':
            if value.lower() not in CAPTURES:
                raise BridgeError('--capture on this path: %s' % ' or '.join(CAPTURES))
            opts['capture'] = value.lower()
    return opts


def make_settings(up, opts, dll, ffmpeg):
    kw = {k: v for k, v in opts.items() if k in ('fps', 'bitrate_mbps', 'capture', 'encoder') and v is not None}
    kw.setdefault('capture', DEFAULT_CAPTURE)     # R2: not upstream's gfxcapture (restarts on a still screen)
    try:
        return up.engine.BridgeSettings(Path(dll), Path(ffmpeg), **kw)
    except ValueError as e:
        raise BridgeError(str(e)) from None


def check_settings(up, settings):
    """The encoder contract (hard safety rule 2) read from the command goggles-bridge would run: NVENC or AMF,
    no B-frames, rate-control buffer at most MAX_VBV_BITS. Returns the command."""
    if not settings.windows:
        raise BridgeError('this path streams with NVENC (NVIDIA) or AMF (AMD) through gfxcapture or ddagrab')
    cmd = [str(c) for c in up.engine.encoder_command(settings)]

    def option(name):
        try:
            return cmd[cmd.index(name) + 1]
        except (ValueError, IndexError):
            return None

    problems = []
    if not any(c in ('h264_nvenc', 'h264_amf') for c in cmd):
        problems.append('no NVENC or AMF encoder')
    if option('-bf') != '0':
        problems.append('B-frames not disabled')
    bufsize = option('-bufsize')
    if bufsize is None or not bufsize.isdigit() or int(bufsize) > MAX_VBV_BITS:
        problems.append('encoder buffer %s bits > %d' % (bufsize, MAX_VBV_BITS))
    if problems:
        raise BridgeError('goggles-bridge encoder settings refused: %s' % '; '.join(problems))
    return cmd


# ---------------------------------------------------------------------------------------------
# Which device, and is the PC ready for it (PnP data and files only: nothing is opened or sent)
# ---------------------------------------------------------------------------------------------

def control_node(dev):
    """The PnP node of the control interface MI_04 of one winpnp.dji_devices() entry, or None."""
    return next((n for n in dev.get('nodes') or [] if n.get('mi') == 4), None)


def driver_problem(dev, dll=None):
    """Why this PC cannot run the bridge path for `dev`, or None. Never changes a driver."""
    node = control_node(dev)
    service = (node or {}).get('service') or ''
    if node is None or service.lower() != DRIVER_SERVICE:
        return ('The goggles\' control interface (MI_04) is on driver "%s"; this path needs DJI driver 5.0.0.7 '
                '(%s).\n  Install DJI Assistant 2 (Consumer Drones Series) and plug the goggles in again:\n  %s\n'
                '  No driver was changed on this PC.' % (service or 'none', DRIVER_SERVICE, DJI_ASSISTANT))
    dll = Path(dll) if dll else Path(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'libusb0_device.dll')
    if not dll.is_file():
        return ('%s is missing; it comes with DJI Assistant 2 (Consumer Drones Series): %s' % (dll, DJI_ASSISTANT))
    return None


def selfcheck_lines(dev):
    """--selfcheck lines for one DJI device that would take this path. Reads PnP data and files only."""
    code, verdict = dev.get('code'), dev.get('verdict')
    if device_profiles.dispatch(code, verdict, experimental=True) != 'bridge':
        return []
    name = device_profiles.lookup(code).name if code else 'DJI Goggles 2 / Integra by USB layout (identity decides)'
    lines = ['INFO  Goggles 2 / Integra path (experimental, %s): %s' % (FLAG, name)]
    if _paths.frozen():                    # the launcher prints bundle_line() once for the bundled copy
        problem = driver_problem(dev)
        return lines + ['INFO  ' + problem.splitlines()[0] if problem
                        else 'PASS  DJI driver 5.0.0.7 on MI_04 and libusb0_device.dll present']
    commit = upstream_commit()
    lines.append('%s  goggles-bridge: %s' % (('PASS', 'at ' + (commit or 'unknown commit') + ' in ' + str(upstream_root()))
                                          if (upstream_root() / 'goggles_bridge' / 'engine.py').is_file()
                                          else ('INFO', 'not fetched - run ' + FETCH_HINT)))
    problem = driver_problem(dev)
    lines.append('INFO  ' + problem.splitlines()[0] if problem else 'PASS  DJI driver 5.0.0.7 on MI_04 and libusb0_device.dll present')
    return lines


def wait_for_device(winpnp, say, log_only, *, sleep=time.sleep, clock=time.monotonic):
    """The DJI device the launcher would use, from PnP data, waiting until one is there. Sends nothing."""
    since, hinted, last = clock(), False, 0.0
    while True:
        try:
            dev = winpnp.pick_device()
        except device_profiles.TwoGoggles as e:
            raise BridgeError('Two or more DJI Goggles 3 are connected: %s.\n  Run again with --goggles <name>'
                              % ', '.join(e.names)) from None
        if dev is not None:
            return dev
        waited = clock() - since
        if not hinted and waited >= HINT_AFTER_S:
            hinted, last = True, clock()
            say('Waiting for the goggles on USB. Switch them on and connect the USB data cable '
                '(a USB-A to USB-C cable if the PC does not see them).')
        elif hinted and clock() - last >= REMIND_EVERY_S:
            last = clock()
            say('Still waiting for the goggles on USB (%d s).' % waited)
        sleep(1.0)


# ---------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------

class Reporter:
    """Turns goggles-bridge events into window lines, the status line and the log; keeps the summary."""

    def __init__(self, say, log_only, status=None, remember_device=None, clock=time.monotonic):
        self.say, self.log_only, self.status = say, log_only, status or (lambda line: None)
        self.remember_device = remember_device or (lambda name: None)
        self.clock = clock
        self.summary = dict(model=None, identity=None, frames=0, bytes=0, largest_frame=0, oversize_frames=0,
                            guard_dropped=0, sessions=0, lost=0, capture_restarts=0, errors=[])
        self.waiting = None               # ('virtual_flight' | 'usb' | 'other', since)
        self.stats_seen = 0
        self.ready_said = False
        self.capture_restarting = False   # R2: the next 'streaming' follows a capture restart, not a lost picture

    def __call__(self, row):
        """on_event of BridgeEngine: `row` is the logged dict (event + fields)."""
        event = row.get('event')
        handler = getattr(self, 'on_' + str(event), None)
        if handler is not None:
            handler(row)
        if event not in ('stats', 'control_send', 'control_receive'):
            self.log_only('[bridge] %s' % {k: v for k, v in row.items() if k != 'seconds'})

    def on_connected(self, row):
        self.summary['sessions'] += 1
        if self.waiting and self.waiting[0] in ('usb', 'other'):
            self.say(BACK_TEXT)
            self.waiting = None
        # a 'virtual_flight' wait stays: the engine reopens the link for every handshake retry and repeats
        # its waiting event only when the reason changes, so the reminders keep their clock here

    def on_waiting(self, row):
        message = str(row.get('message', ''))
        low = message.lower()
        if 'waiting for powered goggles' in low or 'not attached' in low or 'no such device' in low:
            kind = 'usb'                  # upstream DeviceNotFoundError: the goggles are not on USB
        elif 'simulator' in low or 'virtual flight' in low:
            kind = 'virtual_flight'       # upstream SIMULATOR_SILENT: they answer, Virtual Flight is closed
        else:
            kind = 'other'                # the USB link failed (cable pulled during the picture)
        if self.waiting and self.waiting[0] == kind:
            return
        self.waiting = (kind, self.clock())
        if kind == 'virtual_flight':
            self.say(VIRTUAL_FLIGHT_HINT)
        elif kind == 'usb':
            self.summary['lost'] += 1
            self.say(LOST_TEXT if self.summary['sessions'] else
                     'Waiting for the goggles on USB (switched on, data cable, DJI Assistant 2 closed)...')
        else:
            self.summary['lost'] += 1 if self.summary['sessions'] else 0
            self.say('The USB link ended (%s). Waiting for the goggles...' % message)

    def remind(self):
        """Called about once a second from the run: a calm reminder while Virtual Flight stays closed."""
        if self.waiting and self.waiting[0] == 'virtual_flight' and self.clock() - self.waiting[1] >= REMIND_EVERY_S:
            self.waiting = ('virtual_flight', self.clock())
            self.say('Still waiting for More > DJI Virtual Flight on the goggles.')

    def on_ready(self, row):
        self.waiting = None
        self.summary['model'], self.summary['identity'] = row.get('model'), row.get('identity')
        self.say('%s answered (%s). Starting the picture...' % (row.get('model'), row.get('identity')))
        self.remember_device(row.get('model'))

    def on_streaming(self, row):
        if not self.ready_said:
            self.ready_said = True
            self.say('')
            self.say(READY_TEXT)
            self.say(READY_STOP)
            self.say('')
        elif self.capture_restarting:
            self.capture_restarting = False   # the picture never left the goggles: nothing to say
        else:
            self.say('The picture is back.')

    def on_capture_restart(self, row):
        """goggles-bridge restarted a capture that sent nothing for 5 s (gfxcapture on a still screen): said once."""
        self.summary['capture_restarts'] += 1
        self.capture_restarting = True
        if self.summary['capture_restarts'] == 1:
            self.say(STILL_SCREEN_TEXT)

    def on_stats(self, row):
        self.stats_seen += 1
        s = self.summary
        s['largest_frame'] = max(s['largest_frame'], int(row.get('frame_bytes_max', 0) or 0))
        s['oversize_frames'] = max(s['oversize_frames'], int(row.get('oversize_frames', 0) or 0))
        line = ('sent %.1f fps | largest frame %d KB | oversize %d | guard %d | usb send p95 %s ms'
                % (row.get('fps', 0), (row.get('frame_bytes_max', 0) or 0) // 1000, row.get('oversize_frames', 0),
                   s['guard_dropped'], row.get('send_ms_p95', 0)))
        self.status(line)
        if self.stats_seen % 6 == 1:
            self.log_only('[bridge] ' + line)

    def on_oversize_frame(self, row):
        self.say('A frame was larger than the goggles accept (%s bytes, limit %s): not sent, encoder restarted.'
                 % (row.get('bytes'), row.get('limit')))

    def on_frame_guard(self, row):
        self.summary['guard_dropped'] = int(row.get('dropped', 0) or 0)
        self.say('Stopped: a frame of %s bytes was over the %s-byte limit. It was not sent, and nothing more was '
                 'written to the goggles.' % (row.get('frame_bytes') or row.get('wire_bytes'), row.get('limit')))

    def on_session_ended(self, row):
        self.summary['frames'] += int(row.get('frames', 0) or 0)   # all sessions of the run, not the last one
        self.summary['bytes'] += int(row.get('bytes', 0) or 0)

    def on_error(self, row):
        self.summary['errors'].append(str(row.get('message')))


CAPTURE_ENDED = 'Capture ended. See '            # upstream engine: RuntimeError(f'Capture ended. See {encoder_path}')
# ffmpeg h264_nvenc could not open its session (NV_ENC_ERR_NO_ENCODE_DEVICE); seen live 03.12 with gfxcapture on a
# hybrid Intel + NVIDIA laptop, where ddagrab worked
NVENC_REFUSED = ('openencodesessionex failed', 'no encode device')
HYBRID_GPU_TEXT = ('The graphics card encoder did not accept the frames of this capture method (%s). This can '
                   'happen on laptops with two graphics cards.\n  Start the program again with --capture=ddagrab.')


NO_CAPTURE_TEXT = ('This FFmpeg has no %s capture. Start the program again with --capture=%s, or install a current '
                   'FFmpeg (winget install Gyan.FFmpeg).')
NO_ENCODER_TEXT = ('This FFmpeg has no %s encoder for this graphics card. Install a current FFmpeg (winget install '
                   'Gyan.FFmpeg), or start with --encoder=%s if the PC has that card.')


def capture_ended_hint(message, capture, read_bytes=65536):
    """The extra window line for upstream's 'Capture ended. See <encoder log>', read from the start of that log:
    a missing capture filter (review r22 m: ddagrab is the default now, an old FFmpeg has none) or encoder gives
    NO_CAPTURE_TEXT / NO_ENCODER_TEXT; an NVENC session refusal with a capture other than ddagrab gives
    HYBRID_GPU_TEXT; '' otherwise (also when unreadable)."""
    if not message.startswith(CAPTURE_ENDED):
        return ''
    try:
        with open(message[len(CAPTURE_ENDED):].strip(), 'rb') as f:
            head = f.read(read_bytes).decode('utf-8', 'replace').lower()
    except (OSError, ValueError):
        return ''
    if capture in CAPTURES and "no such filter: '%s'" % capture in head:
        return NO_CAPTURE_TEXT % (capture, 'gfxcapture' if capture == 'ddagrab' else 'ddagrab')
    for codec, name, other in (('h264_nvenc', 'NVIDIA NVENC', 'amf'), ('h264_amf', 'AMD AMF', 'nvenc')):
        if "unknown encoder '%s'" % codec in head:
            return NO_ENCODER_TEXT % (name, other)
    if capture == 'ddagrab':
        return ''
    return HYBRID_GPU_TEXT % capture if any(m in head for m in NVENC_REFUSED) else ''


DJI_USB_ID = (0x2CA3, 0x0020)                     # the VID:PID upstream's backend enumerates
CONTROL_INTERFACE = (4, 0xFF, 0x43, 0x01)         # MI_04: number, class, subclass, protocol


def is_control_node(node):
    """True when one node of upstream's backend list is a 2ca3:0020 control interface MI_04 (ff/43/01).

    Reads the descriptors PyUSB already holds; no string descriptor, no transfer. A 2ca3:0020 node whose
    descriptors cannot be read counts as a control node (doubt refuses, D5)."""
    if (getattr(node, 'idVendor', None), getattr(node, 'idProduct', None)) != DJI_USB_ID:
        return False
    try:
        return any((i.bInterfaceNumber, i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol)
                   == CONTROL_INTERFACE for cfg in node for i in cfg)
    except Exception:  # noqa: BLE001 - unreadable descriptor: counted
        return True


def device_selector(up):
    """select_control_device that refuses (DeviceRefused) when upstream's backend list holds more than one
    2ca3:0020 MI_04 node; with one, the list goes to upstream's own selector unchanged. Nothing is opened."""
    base = up.usb.select_control_device

    def select(devices):
        devices = list(devices)
        n = sum(1 for d in devices if is_control_node(d))
        if n > 1:
            raise DeviceRefused(two_devices_text('%d control interfaces of DJI devices on the DJI driver' % n))
        return base(devices)
    return select


def control_opener(up, write_size=16384):
    """dll -> upstream ControlUsb, refused when the backend shows more than one DJI control interface
    (nothing is written by opening); a busy claim of interface 4 raises BusyClaim (D17)."""
    def open_inner(dll):
        real = up.usb.select_control_device
        up.usb.select_control_device = device_selector(up)
        try:
            return up.usb.ControlUsb(dll, write_size=write_size)
        except Refused:
            raise
        except Exception as e:
            if is_busy_claim(e):
                raise BusyClaim(BUSY_TEXT) from e
            raise
        finally:
            up.usb.select_control_device = real
    return open_inner


def two_devices_text(what):
    return ('More than one DJI device is on USB (%s). Unplug the other DJI device (or switch it off) and run '
            'again.\n  Nothing was sent to them.' % what)


def check_one_device(pnp, bus_name, port):
    """The one-device rule (D5) from PnP data: `pnp()` lists the DJI devices (winpnp.dji_devices). None when
    exactly one is there and it is the launcher's pick (same bus name and port); False when none is there
    (gone, no attempt); DeviceRefused when there are more, or the one is another device. Sends nothing."""
    devices = list(pnp() or [])
    if not devices:
        return False
    if len(devices) > 1:
        raise DeviceRefused(two_devices_text(', '.join(str(d.get('bus_name') or d.get('instance_id') or '?')
                                                       for d in devices)))
    got = devices[0]

    def norm(text):
        return (text or '').strip().lower()
    if (norm(got.get('bus_name')), norm(got.get('port'))) != (norm(bus_name), norm(port)):
        raise DeviceRefused('Another DJI device is on USB now ("%s" at %s, not "%s" at %s). Run again with the '
                            'goggles only.\n  Nothing was sent to it.'
                            % (got.get('bus_name') or '', got.get('port') or '', bus_name or '', port or ''))
    return None


def transport_factory(up, bus_name, port, on_event, write_size=16384, *, pnp, open_inner=None,
                      clock=time.monotonic):
    """BridgeEngine transport_factory: the chosen device only, behind GuardedTransport, after the identity probe.

    Every call first checks the one-device rule from PnP data (`pnp`, winpnp.dji_devices): more than one DJI
    device, or one that is not the launcher's pick (`bus_name`, `port`), raises DeviceRefused before anything
    is opened; none raises the upstream UsbTransportError (no attempt counted). Then it opens the device
    (`open_inner(dll)`, default control_opener: upstream ControlUsb, refused with more than one DJI control
    interface in the backend list), wraps it in a stage-1 GuardedTransport and probes the identity. Only an
    exact ZV900 / ZV901 reply opens stage 2 and returns the transport to the engine. A reply naming another
    model raises IdentityRefused at once; no valid reply raises the upstream UsbTransportError (the engine
    retries after its delay) until PROBE_ATTEMPTS failed probes, then IdentityRefused. The inner transport is
    closed on every failed probe. Failed probes are counted in this closure across reconnects and never
    reset; an open that fails before the write does not count; once refused, every later call raises the same
    Refused type without opening anything.
    factory.state: failed (int), refused (message or None), refused_as (the Refused type), identity (the last
    accepted Identity)."""
    open_inner = open_inner or control_opener(up, write_size)
    retry = getattr(getattr(up, 'usb', None), 'UsbTransportError', BridgeError)
    state = dict(failed=0, refused=None, refused_as=IdentityRefused, identity=None)

    def refuse(message, kind=IdentityRefused):
        state['refused'], state['refused_as'] = message, kind
        raise kind(message)

    def factory(dll):
        if state['refused']:
            raise state['refused_as'](state['refused'])
        try:
            if check_one_device(pnp, bus_name, port) is False:
                raise retry('no DJI device on USB')       # gone: no attempt, the engine waits and retries
            inner = open_inner(dll)
        except Refused as e:              # DeviceRefused, BusyClaim: before any write, no attempt counted
            refuse(str(e), type(e))
        guarded = GuardedTransport(inner, on_event)
        try:
            found = probe_identity(guarded, PROBE_SEQ + state['failed'], clock=clock)
        except BaseException as e:
            guarded.close()
            if not isinstance(e, Exception):
                raise                     # Ctrl+C: closed, not counted
            state['failed'] += 1          # the write may have gone out: counted
            if state['failed'] >= PROBE_ATTEMPTS:
                refuse(no_reply_text(state['failed']))
            raise
        if found is not None and found.code in MODELS:
            state['identity'] = found
            guarded.open_stage2()
            return guarded
        guarded.close()
        if found is not None:
            refuse(refused_text(found))
        state['failed'] += 1
        if state['failed'] >= PROBE_ATTEMPTS:
            refuse(no_reply_text(state['failed']))
        raise retry('no valid identity reply within %.1f s (try %d of %d)'
                    % (PROBE_WINDOW_S, state['failed'], PROBE_ATTEMPTS))
    factory.state = state
    return factory


def run_probe(open_inner, dll, say, *, clock=time.monotonic):
    """--bridge-probe (D16): open, one identity request, print the reply and the verdict, close. Never builds the
    engine; nothing but the identity template is sent. Returns dict(identity, verdict)."""
    try:
        inner = open_inner(dll)
    except BridgeError:
        raise
    except Exception as e:            # t4-c r1 m1: an open error is raised before any write
        raise BridgeError('Identity probe: the goggles could not be opened (%s).\n  Nothing was sent.' % e) from None
    guarded = GuardedTransport(inner)
    try:
        found = probe_identity(guarded, PROBE_SEQ, clock=clock)
    except BridgeError:
        raise
    except Exception as e:
        raise BridgeError('Identity probe: sending the identity request or reading its reply failed (%s).\n  Only the identity request was sent.'
                          % e) from None
    finally:
        guarded.close()
    if found is None:
        verdict = 'no valid reply within %.1f s' % PROBE_WINDOW_S
    elif found.code in MODELS:
        verdict = '%s: this path would stream to it' % MODELS[found.code]
    else:
        verdict = 'another model: this path would refuse it'
    say('Identity probe: reply %s' % ('"%s"' % found.text if found else 'none'))
    say('Identity probe: %s. Only the identity request was sent.' % verdict)
    return dict(identity=found.text if found else None, verdict=verdict)


CLOSE_EVENTS = {1: 'Ctrl+Break', 2: 'the window was closed', 5: 'Windows log-off', 6: 'Windows shutdown'}
CLOSE_WAIT_S = 3.0                                # Windows ends the process about 5 s after a close event
_KEEP = []                                        # installed ctypes callbacks stay referenced


def install_console_close(on_close, log_only=lambda text: None):
    """Windows: call on_close(event name) on window close, log-off, shutdown or Ctrl+Break (Ctrl+C is left to
    KeyboardInterrupt). Returns remove(). Elsewhere, or when it cannot be installed, a no-op remove."""
    if os.name != 'nt':
        return lambda: None
    try:
        import ctypes
        from ctypes import wintypes
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def handler(event):
            if event not in CLOSE_EVENTS:
                return False
            on_close(CLOSE_EVENTS[event])
            return True
        cb = proto(handler)
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True):
            return lambda: None
        _KEEP.append(cb)
    except Exception as e:  # noqa: BLE001
        log_only('bridge path: console close handler not installed (%s)' % e)
        return lambda: None

    def remove():
        try:
            ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, False)
        finally:
            if cb in _KEEP:
                _KEEP.remove(cb)
    return remove


def run_bridge(dev, argv, say, log_only, *, status=None, ffmpeg=None, log_dir=None, pnp=None,
               remember_device=None, transport=None, process_factory=None, dll=None, up=None, console_close=None):
    """Stream to one PnP-chosen device on the bridge path until Ctrl+C, --bridge-seconds or a fatal error.

    `dev` is a winpnp.dji_devices() entry already dispatched to 'bridge'. With `transport` (dll -> a fake inner
    device link) and `process_factory` the run is simulated and the PC prerequisites are not checked; the fake
    link still goes through GuardedTransport and the identity probe. With PROBE_FLAG only the probe runs
    (run_probe) and the engine is never built. Returns the Reporter summary (the probe result with PROBE_FLAG).
    `pnp` lists the DJI devices from PnP data (default winpnp.dji_devices; simulated: `dev` alone); the
    one-device rule is checked with it before every open (D5).
    Raises BridgeError (the window text) when the run cannot start or had to stop; IdentityRefused when the
    device did not name itself as Goggles 2 / Integra; DeviceRefused when more than one DJI device is on USB or
    the one there is not `dev`."""
    opts = parse_options(argv)
    up = up or load_upstream()
    simulated = transport is not None
    if pnp is None:
        if simulated:
            pnp = lambda: [dev]  # noqa: E731 - the simulated device alone
        else:
            import winpnp
            pnp = winpnp.dji_devices
    if not simulated:
        problem = driver_problem(dev, dll)
        if problem:
            raise BridgeError(problem)
        dll = dll or up.usb.find_dll()
    bus_name, port = dev.get('bus_name') or '', dev.get('port') or ''
    open_inner = transport or control_opener(up)
    if opts['probe']:
        if check_one_device(pnp, bus_name, port) is False:
            raise BridgeError('No DJI device on USB any more. Nothing was sent.')
        return run_probe(open_inner, dll or 'simulated.dll', say)
    if not simulated:
        if _paths.frozen():                # the bundled ffmpeg.exe first (h264_nvenc + ddagrab), not the caller's
            ffmpeg = find_ffmpeg() or ffmpeg
        ffmpeg = ffmpeg or find_ffmpeg()
        if not ffmpeg:
            raise BridgeError('FFmpeg not found. Run "winget install Gyan.FFmpeg" (NVENC or AMF build), or set SHRAMKO_FFMPEG')
    settings = make_settings(up, opts, dll or 'simulated.dll', ffmpeg or 'ffmpeg.exe')
    check_settings(up, settings)
    reporter = Reporter(say, log_only, status, remember_device)
    stop = threading.Event()
    log_dir = Path(log_dir or Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'ShramkoGogglesLink' / 'logs')
    log_path = log_dir / time.strftime('bridge-%Y%m%d-%H%M%S.jsonl')
    k = 0
    while log_path.exists():
        k += 1
        log_path = log_dir / (time.strftime('bridge-%Y%m%d-%H%M%S') + '-%d.jsonl' % k)
    factory = transport_factory(up, bus_name, port, lambda event, **fields: reporter(dict(event=event, **fields)),
                                pnp=pnp, open_inner=open_inner)

    def engine_factory(dll):
        try:
            return factory(dll)
        except Refused:
            stop.set()                    # also if the engine caught it: its loop ends, nothing more is opened
            raise
    kw = dict(on_event=reporter, stop_event=stop, duration=opts['seconds'], reconnect=not opts['once'],
              transport_factory=engine_factory)
    if process_factory is not None:
        kw['process_factory'] = process_factory
    say('%s: %s at %d fps, %d Mbps, %s + %s. %s'
        % (device_profiles.lookup(dev.get('code')).name if dev.get('code') else 'Goggles 2 / Integra (by USB layout)',
           'picture' if not opts['seconds'] else '%d s picture' % opts['seconds'], settings.fps, settings.bitrate_mbps,
           settings.capture, settings.encoder, 'Reads the identity first; only ZV900 / ZV901 get the picture.'))
    log_only('bridge path: device %s (%s) port %s; goggles-bridge %s at %s; settings %s; log %s'
             % (dev.get('bus_name'), dev.get('instance_id'), dev.get('port'), upstream_commit(up.root), up.root,
                settings, log_path))
    engine = up.engine.BridgeEngine(settings, log_path, **kw)

    def reminders():
        while not stop.is_set():
            reporter.remind()
            stop.wait(1.0)
    threading.Thread(target=reminders, daemon=True).start()
    ended = threading.Event()

    closed = []

    def on_close(event):                  # m4: the engine stops (and ends its ffmpeg) before Windows ends us
        log_only('bridge path: %s: stopping the engine' % event)
        closed.append(event)
        stop.set()
        ended.wait(CLOSE_WAIT_S)
    if console_close is None:
        console_close = (lambda on_close: (lambda: None)) if simulated else install_console_close
    remove_close = console_close(on_close)
    try:
        engine.run()
        if opts['seconds'] and not closed and not factory.state['refused']:
            say(SECONDS_STOP_TEXT % opts['seconds'])   # the run ended by --bridge-seconds: say so, as Ctrl+C does
    except KeyboardInterrupt:
        stop.set()
        say(STOP_TEXT)
    except Refused:
        raise
    except FrameTooLarge as e:
        raise BridgeError(str(e)) from None
    except up.session.SessionError as e:
        raise BridgeError('%s\n  Nothing else was sent to them.' % e) from None
    except RuntimeError as e:
        if 'exceed the size limit' in str(e):
            raise BridgeError('%s (--bridge-bitrate-mbps=16).' % e) from None
        hint = capture_ended_hint(str(e), getattr(settings, 'capture', None))
        raise BridgeError('%s\n  %s' % (e, hint) if hint else str(e)) from None
    finally:
        stop.set()
        ended.set()
        remove_close()
    if factory.state['refused']:          # the engine swallowed the refusal: the run still ends with it
        raise factory.state['refused_as'](factory.state['refused'])
    return reporter.summary
