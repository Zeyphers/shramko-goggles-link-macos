"""The whole-packet guard and the frame guard of the Goggles 2 path (lane t4-c, stage S1).

Fakes only: packets are built with the repo's orchestrator/duml.py (crc8, crc16, frame) and a recording inner
transport; no USB device, no goggles-bridge code (except the needs_upstream test, which runs in CI only).

- stage 1 (a new open) sends only the identity template; heartbeat, simulator mode and video are refused
  (adversary tests 1 and 2);
- stage 2 (after open_stage2) sends only whole templates: route, flags and payload count, not set and id
  (adversary test 3);
- a write that mixes video with control is refused, nothing written (adversary test 9);
- response bit, encryption bits, wrong CRC, wrong version, video with 0 or 979 encoded bytes: refused;
- a frame is measured across writes; the first frame over 56 000 bytes raises and nothing more goes out.
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'orchestrator'))

import bridge_goggles2 as bridge  # noqa: E402
import duml  # noqa: E402

UPSTREAM = (Path(os.environ.get(bridge.UPSTREAM_ENV) or bridge.UPSTREAM_DIR) / 'goggles_bridge').is_dir()
needs_upstream = pytest.mark.skipif(not UPSTREAM, reason='goggles-bridge not fetched (scripts/fetch_upstreams.ps1)')


class Inner:
    def __init__(self):
        self.writes = []

    def write(self, data):
        self.writes.append(bytes(data))

    def read(self, timeout_ms=100):
        return b''

    def close(self):
        pass


# Literal addresses (not the module's names), so every test runs, and fails on its own, on the old guard.
HOST, G28_0, G28_1, LAST = 0x2A, 0x1C, 0x3C, 2          # 10/1, 28/0, 28/1, byte of the last-fragment flag


def pkt(cmd, receiver, flags, payload, seq=7, sender=HOST):
    body = bytes([sender, receiver, seq & 0xFF, seq >> 8, flags, cmd[0], cmd[1]]) + bytes(payload)
    return duml.frame(body)


def video(encoded, last=True, seq=9):
    header = bytearray(32)
    header[LAST] = 1 if last else 0
    return pkt(bridge.VIDEO, G28_1, 0x00, bytes(header) + b'\x00' * encoded, seq)


def frame_packets(size, last=True):
    """`size` encoded bytes as 978-byte video packets; the last one carries the last flag if `last`."""
    out, k = b'', 0
    while k < size:
        n = min(bridge.V1_CHUNK, size - k)
        out += video(n, last=last and k + n == size, seq=k)
        k += n
    return out


HEARTBEAT = pkt(bridge.HEARTBEAT, G28_0, 0x40, bytes.fromhex('000020000000'), 1)
IDENTITY = pkt(bridge.IDENTITY, G28_1, 0x40, b'\x00', 2)
SIM_MODE = pkt(bridge.SIM_MODE, G28_0, 0x40, bytes.fromhex('01010000'), 3)


def guard(stage=1):
    inner = Inner()
    g = bridge.GuardedTransport(inner)
    if stage == 2:
        g.open_stage2()
    return g, inner


def refused(g, data, exc=bridge.ForbiddenPacket):
    with pytest.raises(exc):
        g.write(data)


def test_templates_are_the_exact_bytes():
    assert bridge.build_packet('heartbeat', 1) == HEARTBEAT == duml.make_pkt(0x1C, 0, 0, bytes.fromhex('000020000000'),
                                                                             0x40, 1)
    assert bridge.build_packet('identity', 2) == IDENTITY == duml.identity_pkt(2)    # 10/1 -> 28/1, ack 2, payload 00
    assert bridge.build_packet('simulator mode', 3) == SIM_MODE
    assert (bridge.HOST_ADDR, bridge.GOGGLES_0, bridge.GOGGLES_1, bridge.VIDEO_LAST) == (HOST, G28_0, G28_1, LAST)
    with pytest.raises(ValueError):
        bridge.build_packet('video', 1)


def test_stage1_refuses_heartbeat_before_identity():
    """Adversary test 1."""
    g, inner = guard()
    assert g.stage == 1
    for data in (HEARTBEAT, SIM_MODE, video(100), HEARTBEAT + IDENTITY):
        refused(g, data)
    assert inner.writes == []
    g.write(IDENTITY)
    g.write(bridge.build_packet('identity', 0x1234))      # any sequence
    assert len(inner.writes) == 2 and g.stage == 1


def test_identity_template_route_and_payload():
    """Adversary test 2: route, payload and the response bit of the identity request are checked."""
    for stage in (1, 2):
        g, inner = guard(stage)
        for data in (pkt(bridge.IDENTITY, 28 | (2 << 5), 0x40, b'\x00'),     # module 28/2
                     pkt(bridge.IDENTITY, G28_1, 0x40, b'\x01'),  # payload 01
                     pkt(bridge.IDENTITY, G28_1, 0x40, b''),      # no payload
                     pkt(bridge.IDENTITY, G28_1, 0xC0, b'\x00'),  # is_response
                     pkt(bridge.IDENTITY, G28_0,0x40, b'\x00'),  # 28/0
                     pkt(bridge.IDENTITY, G28_1, 0x40, b'\x00', sender=0x2A ^ 0x01)):   # sender 11/1
            refused(g, data)
        assert inner.writes == []


def test_sim_mode_template_after_identity():
    """Adversary test 3: in stage 2 only the whole simulator-mode template goes out."""
    g, inner = guard(2)
    refused(g, pkt(bridge.SIM_MODE, G28_1, 0x40, bytes.fromhex('01010000')))      # to 28/1
    refused(g, pkt(bridge.SIM_MODE, G28_0,0x40, bytes.fromhex('00000000')))      # payload 00000000
    refused(g, pkt(bridge.HEARTBEAT, G28_0,0x40, bytes.fromhex('000020000001')))
    refused(g, pkt(bridge.HEARTBEAT, G28_1, 0x40, bytes.fromhex('000020000000')))
    assert inner.writes == []
    for data in (HEARTBEAT, IDENTITY, SIM_MODE, video(978)):
        g.write(data)
    assert inner.writes == [HEARTBEAT, IDENTITY, SIM_MODE, video(978)]
    assert g.sent == {(0, 0): 1, (0, 255): 1, (11, 26): 1, (11, 83): 1}


def test_each_new_transport_starts_in_stage1():
    g, _ = guard(2)
    assert g.stage == 2
    g2, inner2 = guard()
    refused(g2, HEARTBEAT)
    assert inner2.writes == []
    with pytest.raises(ValueError):
        bridge.GuardedTransport(Inner(), stage=3)


def test_mixed_write_is_refused_and_nothing_written():
    """Adversary test 9."""
    g, inner = guard(2)
    refused(g, SIM_MODE + frame_packets(60_000))          # oversize video behind a control packet
    refused(g, SIM_MODE + video(100))                     # even a small frame
    refused(g, video(100) + HEARTBEAT)
    assert inner.writes == [] and g.frame_bytes == 0


def test_flags_crc_and_version_are_checked():
    g, inner = guard(2)
    for flags in (0xC0, 0x41, 0x47, 0x00, 0x20, 0x60):  # response, encryption bits, other ack types
        refused(g, pkt(bridge.HEARTBEAT, G28_0,flags, bytes.fromhex('000020000000')))
    refused(g, pkt(bridge.VIDEO, G28_1, 0x80, bytes(32 + 10)))      # video as a response
    refused(g, pkt(bridge.VIDEO, G28_1, 0x01, bytes(32 + 10)))      # encrypted video
    refused(g, pkt(bridge.VIDEO, G28_1, 0x40, bytes(32 + 10)))      # video with ack 2
    refused(g, pkt(bridge.VIDEO, G28_0,0x00, bytes(32 + 10)))      # video to 28/0
    bad16 = bytearray(HEARTBEAT)
    bad16[-1] ^= 0x01
    refused(g, bytes(bad16))
    bad8 = bytearray(HEARTBEAT)
    bad8[3] ^= 0x01
    refused(g, bytes(bad8))
    payload = bytearray(HEARTBEAT)
    payload[12] ^= 0x01                                   # payload changed, CRC-16 left as it was
    refused(g, bytes(payload))
    v2 = bytearray(HEARTBEAT)
    v2[2] = (v2[2] & 0x03) | (2 << 2)                     # version 2, header CRC fixed
    v2[3] = duml.crc8(bytes(v2[:3]))
    crc = duml.crc16(bytes(v2[:-2]))
    v2[-2:] = bytes([crc & 0xFF, crc >> 8])
    refused(g, bytes(v2))
    assert inner.writes == []


def test_video_payload_size():
    g, inner = guard(2)
    refused(g, video(0))
    refused(g, video(979))
    g.write(video(1))
    g.write(video(978))
    assert len(inner.writes) == 2


def test_frame_split_over_two_writes_is_measured_as_one():
    events = []
    inner = Inner()
    g = bridge.GuardedTransport(inner, on_event=lambda e, **f: events.append((e, f)), stage=2)
    g.write(frame_packets(30_000, last=False))            # first half, no last flag yet
    assert g.frame_bytes == 30_000
    with pytest.raises(bridge.FrameTooLarge):
        g.write(frame_packets(26_001))                    # 56 001 bytes in one frame: refused
    assert len(inner.writes) == 1
    assert events == [('frame_guard', {'wire_bytes': len(frame_packets(26_001)), 'frame_bytes': 56_001,
                                       'limit': 56_000, 'dropped': 1})]
    refused(g, HEARTBEAT, bridge.FrameTooLarge)           # nothing at all after the stop
    assert len(inner.writes) == 1


def test_frame_of_exactly_the_limit_over_writes_passes():
    g, inner = guard(2)
    g.write(frame_packets(30_000, last=False))
    g.write(frame_packets(26_000))                        # 56 000 together, last flag: frame done
    assert g.frame_bytes == 0
    g.write(HEARTBEAT)
    g.write(frame_packets(56_000))                        # a new frame starts from zero
    assert len(inner.writes) == 4


def test_first_oversize_frame_raises_no_silent_drop():
    g, inner = guard(2)
    with pytest.raises(bridge.FrameTooLarge):
        g.write(frame_packets(56_001))
    assert inner.writes == []
    refused(g, frame_packets(100), bridge.FrameTooLarge)
    assert inner.writes == []


def test_frame_without_last_flag_cannot_grow_past_the_limit():
    g, inner = guard(2)
    for _ in range(57):
        g.write(video(978, last=False))                   # 55 746 bytes, frame still open
    with pytest.raises(bridge.FrameTooLarge):
        g.write(video(978, last=False))
    assert len(inner.writes) == 57


@needs_upstream
def test_upstream_packets_match_the_templates():
    """CI only (D18): what goggles-bridge at the pin builds passes stage 2 as whole templates."""
    up = bridge.load_upstream()
    from dataclasses import replace
    from goggles_bridge.pc_video import PcVideoPacketizer
    session = up.session.ControlSession(models=bridge.MODELS)
    sent = list(session.poll(0.0))

    def reply(req, payload):
        return replace(req, sender_type=req.receiver_type, sender_id=req.receiver_id, receiver_type=req.sender_type,
                       receiver_id=req.sender_id, is_response=1, ack=2, payload=payload)
    nxt = session.receive(reply(sent[0], b'\0'), 0.1)
    sent += nxt
    sent += session.receive(reply(nxt[0], b'\0E3T ZV900 AC'), 0.2)
    names = [bridge.template_of(bridge.parse_packets(p.serialize())[0]) for p in sent]
    assert names == ['heartbeat', 'identity', 'simulator mode']
    seq = iter(range(1 << 16))
    g, inner = guard(2)
    for size in (1, 977, 978, 979, 56_000):
        g.write(b''.join(PcVideoPacketizer().packetize(b'\x00' * size, lambda: next(seq))))
        assert g.frame_bytes == 0, size                   # the last flag closed the frame
    assert len(inner.writes) == 5
