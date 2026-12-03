"""Fixed-in-space screen (eyepiece-pc/world_screen.py): geometry, prediction, recenter, mirror,
the frame source between two real ffmpegs, the --world option, and a loopback stream through the
real sender. No goggles needed."""
import argparse
import math
import shutil
import subprocess

import pytest

np = pytest.importorskip('numpy')
pytest.importorskip('cv2')
import world_screen as ws_mod  # noqa: E402
from world_screen import GRID_H, GRID_W, LOST_RECENTER_S, WorldScreen, _rot, _wrap  # noqa: E402

FFMPEG = shutil.which('ffmpeg')
need_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason='ffmpeg not on PATH')
POSE0 = dict(yaw=0, pitch=0, roll=0)


def _mid(u):
    return u[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean()


def _full_view():
    """A flat screen exactly as wide as the goggles' horizontal field of view."""
    hfov = 2 * math.degrees(math.atan(math.tan(math.radians(22)) * 1920 / math.hypot(1920, 1080)))
    return WorldScreen(mode='world', size=hfov, predict_ms=0, curve=0.0)


def test_straight_ahead_fills_the_view():
    u, w = _full_view()._grid(POSE0, 1920, 1080)
    assert abs(u[0, 0]) < 1 and abs(u[-1, -1] - 1919) < 1 and abs(w[0, 0]) < 1 and abs(w[-1, -1] - 1079) < 1


def test_turning_right_moves_the_view_right_across_the_screen():
    s = _full_view()
    s._grid(POSE0, 1920, 1080)
    assert s._grid(dict(yaw=10, pitch=0, roll=0), 1920, 1080)[0][GRID_H // 2, GRID_W // 2] > 960


def test_curved_screen_keeps_its_centre():
    s = _full_view()
    s.curve = 1.0
    assert abs(_mid(s._grid(POSE0, 1920, 1080)[0]) - 959.5) < 1
    s.curve = 0.7
    assert abs(_mid(s._grid(POSE0, 1920, 1080)[0]) - 959.5) < 1


def test_prediction_follows_the_head_across_180():
    s = WorldScreen(predict_ms=20)
    poses = [dict(t_dev_us=i * 10000, yaw=170 + i * 2.0, pitch=0, roll=0) for i in range(6)]   # 200 deg/s
    assert abs(_wrap(s.predicted(poses)['yaw'] - 184.0)) < 0.01


def test_lost_screen_comes_back_after_the_limit():
    s = _full_view()
    s.center, s._recenter = _rot(180, 0, 0), False       # screen behind you
    s._grid(POSE0, 1920, 1080)
    s._lost_since -= LOST_RECENTER_S + 1                  # ... for longer than the limit
    s._grid(POSE0, 1920, 1080)
    assert abs(_mid(s._grid(POSE0, 1920, 1080)[0]) - 959.5) < 1


def test_position_and_distance():
    s = _full_view()
    flat = s._grid(POSE0, 1920, 1080)[0]
    s.x = math.tan(math.radians(10))                      # moved right by 10 deg worth at distance 1
    assert abs(_mid(s._grid(dict(yaw=10, pitch=0, roll=0), 1920, 1080)[0]) - 959.5) < 2
    s.x, s.z = 0.0, 2.0                                   # twice as far looks half as wide
    far = s._grid(POSE0, 1920, 1080)[0]
    row = GRID_H // 2
    assert abs((far[row, -1] - far[row, 0]) / (flat[row, -1] - flat[row, 0]) - 2) < 0.05


def test_values_are_clamped():
    s = WorldScreen()
    s.set('size', 999)
    assert s.size == 120


def test_mirror_letterboxes_a_tall_screen():
    s = WorldScreen(mode='mirror')
    mu, mv = s._grid(None, 2560, 1656)                    # taller than 16:9: bars left and right
    assert mu[0, 0] < 0 and mu[-1, -1] > 2559 and abs(mv[0, 0] + 0.5) < 1 and abs(mv[-1, -1] - 1655.5) < 1
    assert s.warp(bytes(2560 * 1656 * 3 // 2), 2560, 1656).shape == (1620, 1920)


def test_keys():
    s = WorldScreen()
    assert ws_mod.adjust(s, 'm') and s.mode == 'mirror'
    assert ws_mod.adjust(s, '+') and s.size == 57
    assert not ws_mod.adjust(s, 'x')


def test_world_option_is_off_by_default():
    import eyepiece_pc
    assert eyepiece_pc.parse_args([]).world_screen is None
    a = eyepiece_pc.parse_args(['--world', '--world-size', '70', '--world-curve', '0'])
    assert a.world_screen.size == 70 and a.world_screen.curve == 0 and a.world_screen.mode == 'world'
    if eyepiece_pc.IS_MAC:     # VideoToolbox's frame delay would lag the head: x264 at 100 unless chosen
        assert (a.encoder, a.fps, a.x264_threads, a.mbit) == ('libx264', 100, 6, 80)
        b = eyepiece_pc.parse_args(['--world', '--encoder', 'h264_videotoolbox', '--fps', '50'])
        assert (b.encoder, b.fps, b.x264_threads, b.mbit) == ('h264_videotoolbox', 50, 1, 40)


def test_render_rate_stays_at_fps_even_with_a_fresh_pose_every_check():
    """Rendering on new poses must not outrun --fps: above 105 fps the sender's pile-up guard restarts."""
    import threading
    import time
    src = ws_mod.WorldSource(WorldScreen(), [], 100,
                             lambda: dict(t_dev_us=time.monotonic_ns(), yaw=0.0, pitch=0.0, roll=0.0))
    src.frame = (bytes(64 * 36 * 3 // 2), 64, 36)
    n = [0]

    class Sink:
        def write(self, b):
            n[0] += 1

        def close(self):
            pass

    t = threading.Thread(target=src._render, args=(Sink(),))
    t.start()
    time.sleep(1.0)
    src.stop_ev.set()
    t.join()
    assert 50 <= n[0] <= 102, n[0]


def test_flv_units_releases_each_picture_without_waiting_for_the_next():
    import subprocess as sp
    if FFMPEG is None:
        pytest.skip('ffmpeg not on PATH')
    flv = sp.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25', '-frames:v', '3',
                  '-c:v', 'libx264', '-bf', '0', '-x264-params', 'aud=1', '-f', 'flv', 'pipe:1'],
                 capture_output=True, check=True).stdout
    units = ws_mod.FlvUnits().feed(flv)
    assert len(units) == 3 and all(u.startswith(b'\x00\x00\x00\x01\x09') for u in units)


@need_ffmpeg
def test_source_feeds_an_encoder_ffmpeg():
    s = WorldScreen()
    src = ws_mod.WorldSource(s, ws_mod.grab_command(FFMPEG, 'test', None, 0, 50), 50, lambda: None, log=lambda *_: None)
    enc = subprocess.Popen([FFMPEG, '-hide_banner', '-loglevel', 'error'] + src.input_args() +
                           ['-frames:v', '20', '-f', 'null', '-'], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    src.start(enc.stdin)
    try:
        assert enc.wait(timeout=30) == 0, enc.stderr.read()
    finally:
        src.stop()


@need_ffmpeg
def test_loopback_stream_with_world(tmp_path):
    """The real sender with --world into selftest's fake receiver: frames arrive and decode as 1080p."""
    import eyepiece_pc
    import selftest
    out = tmp_path / 'world.h264'
    rx = selftest.FakeReceiver(out)
    rx.start()
    stats = eyepiece_pc.run(argparse.Namespace(
        host='127.0.0.1', port=rx.port, source='test', display=0, fps=50, mbit=20,
        keyframe_seconds=1, frames=100, headtrack=False, opentrack_port=0,
        ffmpeg=None, quiet=True, encoder='libx264', capture=None,
        blind_seconds=10.0, on_stats=lambda *_: None, on_goggles_log=None,
        on_picture=lambda *_: None, idle_minutes=0, world_screen=WorldScreen(curve=0.3)))
    rx.join(timeout=10)
    pr = selftest.probe(FFMPEG, out)
    assert rx.result['video'] == stats['sent'] >= 95
    assert rx.result['key_mismatch'] == 0
    assert pr.get('width') == 1920 and pr.get('height') == 1080, pr
    assert int(pr.get('nb_read_frames', 0)) == stats['sent'], pr
