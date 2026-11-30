"""macOS picture pipeline: capture -> draw from the head pose -> x264 in-process -> access units.

Two modes, switchable live:
  mirror  the captured picture fills the goggles' view (letterboxed)
  world   a virtual screen that stays put in space as you turn your head

Latency: each frame is drawn from the newest head pose pushed `predict_ms` ahead, and encoded in
this process so every access unit leaves the moment it is done (the ffmpeg pipe path holds each
one a frame). 60 frames per second: x264 at 100 collapses the goggles' receive rate.

Geometry: viewer at the origin looking +z, y up. The screen's centre is 1 unit ahead. `size` is its
width in degrees (seen from the viewer when flat); `curve` 0 = flat, 1 = a cylinder centred on you.
Optics: DJI Goggles 3 show 1920x1080 per eye over a 44 degree field of view (DJI spec).

Settings live in ~/ShramkoGogglesLink/settings.json; edits to that file apply while running.

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import json
import math
import subprocess
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

GRID_W, GRID_H = 240, 135          # the map is computed on this grid, then smoothly upscaled
BLACK_Y, BLACK_C = 16, 128         # black in limited-range YUV
SIGN_YAW, SIGN_PITCH, SIGN_ROLL = 1.0, 1.0, 1.0   # flip one if the screen moves the wrong way
CAPTURE_FPS = 60                   # desktop content rate; head motion is redrawn at the output rate
LOST_RECENTER_S = 3.0              # screen wholly out of view this long (goggles were off your head): bring it back
SETTINGS = Path.home() / 'ShramkoGogglesLink' / 'settings.json'
DEFAULTS = dict(mode='world', size=52.0, curve=0.1, x=0.0, y=0.0, z=1.0, predict_ms=25.0, fov=44.0, display=0)
# name: (label, low, high, step, unit) - shared by the menu sliders, the keys and the settings file
RANGES = dict(size=('Screen size', 10, 120, 1, '\u00b0'), curve=('Curve', 0, 1, 0.05, ''),
              x=('Left / right', -2, 2, 0.01, ''), y=('Down / up', -1.5, 1.5, 0.01, ''),
              z=('Distance', 0.3, 3, 0.01, ''), predict_ms=('Head prediction', 0, 100, 1, ' ms'),
              fov=('Lens field of view', 30, 60, 0.5, '\u00b0'))


# ---------------------------------------------------------------------------------------------
# Displays and windows (Quartz). Display i is AVFoundation's "Capture screen i".
# ---------------------------------------------------------------------------------------------

def displays():
    import Quartz
    return list(Quartz.CGGetActiveDisplayList(16, None, None)[1])


def display_info(index):
    """(pixel_w, pixel_h, bounds in points) of display `index`."""
    import Quartz
    d = displays()[index]
    mode = Quartz.CGDisplayCopyDisplayMode(d)
    return Quartz.CGDisplayModeGetPixelWidth(mode), Quartz.CGDisplayModeGetPixelHeight(mode), Quartz.CGDisplayBounds(d)


def texture_size(native_w, native_h, max_w=2560):
    """Size the desktop is captured at: native, capped, even numbers (yuv420p)."""
    w = min(native_w, max_w) // 2 * 2
    return w, round(w * native_h / native_w / 2) * 2


def windows():
    """[(window number, label)] of normal on-screen windows, front first."""
    import Quartz
    out = []
    for w in Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []:
        b = w.get('kCGWindowBounds') or {}
        if w.get('kCGWindowLayer') != 0 or b.get('Width', 0) < 100 or b.get('Height', 0) < 100:
            continue
        label = w.get('kCGWindowOwnerName') or '?'
        if w.get('kCGWindowName'):
            label += ' - ' + w['kCGWindowName']
        out.append((int(w['kCGWindowNumber']), label[:60]))
    return out


def window_bounds(number):
    """(x, y, w, h) in global points of window `number`, or None when it is gone."""
    import Quartz
    info = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, number) or []
    if not info:
        return None
    b = info[0]['kCGWindowBounds']
    return b['X'], b['Y'], b['Width'], b['Height']


# ---------------------------------------------------------------------------------------------

def _rot(yaw, pitch, roll):
    """Head rotation (degrees) as a matrix taking head directions to world directions."""
    y, p, r = (math.radians(a) for a in (yaw * SIGN_YAW, pitch * SIGN_PITCH, roll * SIGN_ROLL))
    ry = np.array([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
    rx = np.array([[1, 0, 0], [0, math.cos(p), math.sin(p)], [0, -math.sin(p), math.cos(p)]])
    rz = np.array([[math.cos(r), math.sin(r), 0], [-math.sin(r), math.cos(r), 0], [0, 0, 1]])
    return ry @ rx @ rz


def _wrap(a):
    return (a + 180.0) % 360.0 - 180.0


class WorldScreen:
    def __init__(self, out_w=1920, out_h=1080, **settings):
        self.out_w, self.out_h = out_w, out_h
        s = dict(DEFAULTS, **settings)
        self.mode, self.display = s['mode'], int(s['display'])
        for name in RANGES:
            setattr(self, name, float(s[name]))
        self.window = None               # CGWindow number to show instead of the whole screen
        self.crop = None                 # that window's (x, y, w, h) in texture pixels, kept fresh by track()
        self.center = None               # head rotation the screen is placed in front of
        self._recenter = True            # the first real pose becomes the centre
        self._lost_since = None
        self._saved = None
        gx, gy = np.meshgrid(np.linspace(0, out_w - 1, GRID_W), np.linspace(0, out_h - 1, GRID_H))
        self._px = np.stack([gx.ravel(), gy.ravel()])

    # ---- settings -------------------------------------------------------
    def settings(self):
        return dict({n: getattr(self, n) for n in RANGES}, mode=self.mode, display=self.display)

    def set(self, name, value, save=True):
        """Set one RANGES value, clamped to its range and step."""
        _label, lo, hi, step, _unit = RANGES[name]
        setattr(self, name, round(round(min(max(float(value), lo), hi) / step) * step, 4))
        if save:
            self.save()

    def reset(self):
        for name in RANGES:
            self.set(name, DEFAULTS[name], save=False)
        self.mode = DEFAULTS['mode']
        self.recenter()
        self.save()

    def save(self):
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS.write_text(json.dumps(self.settings(), indent=2) + '\n')
            self._saved = SETTINGS.stat().st_mtime
        except OSError:
            pass

    def reload_if_edited(self):
        """Apply hand edits to the settings file. True when something changed."""
        try:
            m = SETTINGS.stat().st_mtime
            if m == self._saved:
                return False
            self._saved = m
            s = dict(DEFAULTS, **json.loads(SETTINGS.read_text()))
            self.mode = s['mode'] if s['mode'] in ('mirror', 'world') else 'mirror'
            for name in RANGES:
                self.set(name, s[name], save=False)
            self.display = int(s['display']) if 0 <= int(s['display']) < len(displays()) else 0
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def recenter(self):
        self._recenter = True

    def describe(self):
        src = 'window' if self.window else 'screen %d' % self.display
        if self.mode == 'mirror':
            return 'mirror, %s' % src
        return 'fixed in space, %s: %d deg wide, curve %.2f, at x %+.2f y %+.2f z %.2f, prediction %d ms' % (
            src, self.size, self.curve, self.x, self.y, self.z, self.predict_ms)

    # ---- window tracking ------------------------------------------------
    def track(self):
        """Point capture at the chosen window's display and crop. Call a few times a second."""
        if not self.window:
            self.crop = None
            return
        b = window_bounds(self.window)
        if b is None:                      # window closed: back to the whole screen
            self.window, self.crop = None, None
            return
        cx, cy = b[0] + b[2] / 2, b[1] + b[3] / 2
        for i in range(len(displays())):
            pw, ph, db = display_info(i)
            if db.origin.x <= cx < db.origin.x + db.size.width and db.origin.y <= cy < db.origin.y + db.size.height:
                tw, th = texture_size(pw, ph)
                k = tw / db.size.width
                x0 = max(int((b[0] - db.origin.x) * k) // 2 * 2, 0)
                y0 = max(int((b[1] - db.origin.y) * k) // 2 * 2, 0)
                x1 = min(int((b[0] + b[2] - db.origin.x) * k) // 2 * 2, tw)
                y1 = min(int((b[1] + b[3] - db.origin.y) * k) // 2 * 2, th)
                self.display = i
                self.crop = (x0, y0, x1 - x0, y1 - y0) if x1 - x0 >= 32 and y1 - y0 >= 32 else None
                return

    # ---- drawing --------------------------------------------------------
    def predicted(self, poses):
        """Newest pose pushed `predict_ms` ahead along the head's motion over the last 40 ms."""
        if not poses:
            return None
        last = poses[-1]
        old = next((p for p in poses if last['t_dev_us'] - p['t_dev_us'] <= 40000), last)
        dt = (last['t_dev_us'] - old['t_dev_us']) / 1e6
        if self.predict_ms <= 0 or dt <= 0.005:
            return last
        k = self.predict_ms / 1000.0 / dt
        return {a: last[a] + _wrap(last[a] - old[a]) * k for a in ('yaw', 'pitch', 'roll')}

    def _grid(self, pose, cw, ch):
        """Picture pixel (u, v) for each grid point of the output, as two GRID_H x GRID_W arrays."""
        if self.mode == 'mirror':
            s = min(self.out_w / cw, self.out_h / ch)
            u = (self._px[0] + 0.5 - (self.out_w - cw * s) / 2) / s - 0.5
            v = (self._px[1] + 0.5 - (self.out_h - ch * s) / 2) / s - 0.5
            return u.reshape(GRID_H, GRID_W).astype(np.float32), v.reshape(GRID_H, GRID_W).astype(np.float32)
        head = _rot(pose['yaw'], pose['pitch'], pose['roll']) if pose else np.eye(3)
        if pose and self._recenter:       # wait for a real pose before placing the screen
            self.center, self._recenter = head, False
        center = head if self.center is None else self.center
        f = math.hypot(self.out_w, self.out_h) / 2 / math.tan(math.radians(self.fov) / 2)
        cam = np.stack([(self._px[0] - (self.out_w - 1) / 2) / f, -(self._px[1] - (self.out_h - 1) / 2) / f,
                        np.ones(self._px.shape[1])])
        dx, dy, dz = (center.T @ head) @ (cam / np.linalg.norm(cam, axis=0))
        width = 2 * math.tan(math.radians(self.size) / 2)    # size = its angular width at distance 1
        height = width * ch / cw
        sx, sy, sz = self.x, self.y, self.z
        far_x, far_y = np.where(dx >= 0, 1e3, -1e3), np.where(dy >= 0, 1e3, -1e3)
        if self.curve < 1e-3:                   # flat, in the plane z = sz
            t = sz / np.maximum(dz, 0.05)
            s, v = t * dx - sx, t * dy - sy
            # behind you: far off-screen with the same signs, so the upscaled map never crosses the screen
            s, v = np.where(dz < 0.05, far_x, s), np.where(dz < 0.05, far_y, v)
        else:                                   # cylinder through the screen centre, vertical axis behind it
            rad = sz / self.curve
            ax, az = sx, sz - rad
            a = dx * dx + dz * dz
            b = dx * ax + dz * az
            disc = b * b - a * (ax * ax + az * az - rad * rad)
            t = (b + np.sqrt(np.maximum(disc, 0))) / np.maximum(a, 1e-9)
            theta = np.arctan2(t * dx - ax, t * dz - az)
            s = rad * theta
            # back half of the cylinder, or a ray that misses it: off-screen
            v = np.where((np.abs(theta) > 2.5) | (disc < 0), far_y, t * dy - sy)
        u = (s / width + 0.5) * cw - 0.5
        w = (0.5 - v / height) * ch - 0.5
        if pose and not ((u > -0.5) & (u < cw - 0.5) & (w > -0.5) & (w < ch - 0.5)).any():
            now = time.monotonic()
            self._lost_since = self._lost_since or now
            if now - self._lost_since > LOST_RECENTER_S:
                self._recenter, self._lost_since = True, None
        else:
            self._lost_since = None
        return u.reshape(GRID_H, GRID_W).astype(np.float32), w.reshape(GRID_H, GRID_W).astype(np.float32)

    def warp(self, frame, tex_w, tex_h, poses=()):
        """yuv420p picture bytes (tex_w x tex_h) -> (out_h*3/2, out_w) yuv420p array to encode."""
        ow, oh = self.out_w, self.out_h
        src = np.frombuffer(frame, np.uint8)
        y = src[:tex_w * tex_h].reshape(tex_h, tex_w)
        cu = src[tex_w * tex_h:tex_w * tex_h * 5 // 4].reshape(tex_h // 2, tex_w // 2)
        cv = src[tex_w * tex_h * 5 // 4:].reshape(tex_h // 2, tex_w // 2)
        crop = self.crop
        if crop and crop[0] + crop[2] <= tex_w and crop[1] + crop[3] <= tex_h:
            x0, y0, cw, ch = crop
            y = y[y0:y0 + ch, x0:x0 + cw]
            cu = cu[y0 // 2:(y0 + ch) // 2, x0 // 2:(x0 + cw) // 2]
            cv = cv[y0 // 2:(y0 + ch) // 2, x0 // 2:(x0 + cw) // 2]
        else:
            cw, ch = tex_w, tex_h
        u, w = self._grid(self.predicted(poses), cw, ch)
        full = cv2.convertMaps(cv2.resize(u, (ow, oh)), cv2.resize(w, (ow, oh)), cv2.CV_16SC2)
        half = cv2.convertMaps(cv2.resize((u + 0.5) / 2 - 0.5, (ow // 2, oh // 2)),
                               cv2.resize((w + 0.5) / 2 - 0.5, (ow // 2, oh // 2)), cv2.CV_16SC2)
        out = np.empty((oh * 3 // 2, ow), np.uint8)
        out[:oh] = cv2.remap(y, *full, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=BLACK_Y)
        q = oh // 4                         # each chroma plane is oh/2 rows of ow/2 = oh/4 rows of ow
        out[oh:oh + q] = cv2.remap(cu, *half, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                   borderValue=BLACK_C).reshape(q, ow)
        out[oh + q:] = cv2.remap(cv, *half, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                 borderValue=BLACK_C).reshape(q, ow)
        return out


# ---------------------------------------------------------------------------------------------
# Capture + encode
# ---------------------------------------------------------------------------------------------

class Capture:
    """ffmpeg grabbing one display as raw frames; follows `screen.display`, keeps only the newest frame."""

    def __init__(self, ffmpeg, screen):
        self.ffmpeg, self.screen = ffmpeg, screen
        self.proc, self.display, self.frame, self.dead = None, None, None, False
        import atexit
        atexit.register(self.stop)       # the stream thread may be cut off at exit before its cleanup runs

    def _start(self, display):
        self.stop()
        tw, th = texture_size(*display_info(display)[:2])
        self.display, self.frame = display, None
        self.proc = subprocess.Popen(
            [self.ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-f', 'avfoundation',
             '-capture_cursor', '1', '-framerate', str(CAPTURE_FPS), '-pixel_format', 'nv12',
             '-i', 'Capture screen %d:none' % display, '-vf', 'scale=%d:%d:flags=bilinear,format=yuv420p' % (tw, th),
             # passthrough: AVFoundation's 1 MHz timebase otherwise makes ffmpeg pad to "1000k fps" with copies,
             # and the picture falls ever further behind (looked frozen in the goggles)
             '-fps_mode', 'passthrough', '-f', 'rawvideo', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._read, args=(self.proc, tw, th), daemon=True).start()

    def _read(self, proc, tw, th):
        n = tw * th * 3 // 2
        while True:
            b = proc.stdout.read(n)
            if len(b) < n:
                if proc is self.proc:
                    self.dead = True
                return
            self.frame = (b, tw, th)

    def latest(self):
        """(bytes, w, h) of the newest frame, None before the first. Raises EOFError if capture stopped."""
        if self.display != self.screen.display:
            self._start(self.screen.display)
        if self.dead:
            raise EOFError('screen capture stopped')
        return self.frame

    def stop(self):
        if self.proc:
            p, self.proc = self.proc, None
            p.kill()


def x264(width, height, fps, mbit, keyframe_s):
    """In-process x264 with the settings the goggles' decoder needs (same as the ffmpeg path)."""
    import av
    c = av.CodecContext.create('libx264', 'w')
    c.width, c.height, c.pix_fmt = width, height, 'yuv420p'
    c.time_base, c.framerate = Fraction(1, fps), fps
    c.bit_rate = mbit * 1_000_000
    period = fps * keyframe_s
    c.options = {'preset': 'ultrafast', 'tune': 'zerolatency', 'profile': 'high', 'level': '5.1',
                 'x264-params': 'aud=1:keyint=%d:min-keyint=%d:scenecut=0:ref=1:bframes=0:nal-hrd=cbr:force-cfr=1:'
                                'repeat-headers=1:vbv-maxrate=%d:vbv-bufsize=%d'
                                % (period, period, mbit * 1000, max(mbit * 2000 // fps, 200))}
    c.open()
    return c


def access_units(ffmpeg, screen, fps, mbit, keyframe_s, stats, stop):
    """Yield the encoded H.264 access units of each output frame (a list of one), paced at `fps`."""
    import av
    cap = Capture(ffmpeg, screen)
    enc = x264(screen.out_w, screen.out_h, fps, mbit, keyframe_s)
    period, n = 1.0 / fps, 0
    due = time.monotonic()
    try:
        while not stop.is_set():
            got = cap.latest()
            if got is None:
                time.sleep(0.005)
                due = time.monotonic()
                continue
            vf = av.VideoFrame.from_ndarray(screen.warp(*got, list(stats['poses'])), format='yuv420p')
            vf.pts = n
            n += 1
            yield [bytes(pkt) for pkt in enc.encode(vf)]
            due += period
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            elif wait < -period:            # fell behind: do not try to catch up with a burst
                due = time.monotonic()
    finally:
        cap.stop()


# ---------------------------------------------------------------------------------------------

KEYS = ('  m mirror / fixed in space   r recenter   + / - bigger / smaller   ] / [ more / less curve\n'
        '  p / o more / less head prediction   . / , lens fov (if the screen slides when you turn)')


def adjust(screen, key):
    """Apply one key (shared by the terminal and the menu bar). Returns True when it did something."""
    if key == 'r':
        screen.recenter()
        return True
    steps = {'+': ('size', 5), '=': ('size', 5), '-': ('size', -5), ']': ('curve', 0.1), '[': ('curve', -0.1),
             'p': ('predict_ms', 5), 'o': ('predict_ms', -5), '.': ('fov', 1), ',': ('fov', -1)}
    if key == 'm':
        screen.mode = 'world' if screen.mode == 'mirror' else 'mirror'
        screen.recenter()
    elif key in steps:
        name, d = steps[key]
        screen.set(name, getattr(screen, name) + d, save=False)
    else:
        return False
    screen.save()
    return True


def start_keys(screen, log=print):
    """Read single keys from this terminal and adjust `screen` live. No-op without a terminal."""
    if not sys.stdin.isatty():
        return
    import atexit
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    atexit.register(termios.tcsetattr, fd, termios.TCSADRAIN, old)
    log('Keys (this window in front), or use the goggles icon in the menu bar:\n' + KEYS)

    def loop():
        while True:
            k = sys.stdin.read(1)
            if not k:
                return
            if adjust(screen, k):
                log('\n' + ('recentered' if k == 'r' else screen.describe()))

    threading.Thread(target=loop, daemon=True).start()


if __name__ == '__main__':
    # self-check of the geometry and the prediction, no hardware needed
    hfov = 2 * math.degrees(math.atan(math.tan(math.radians(22)) * 1920 / math.hypot(1920, 1080)))
    ws = WorldScreen(mode='world', size=hfov, predict_ms=0, curve=0.0)
    u, w = ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    assert abs(u[0, 0]) < 1 and abs(u[-1, -1] - 1919) < 1 and abs(w[0, 0]) < 1 and abs(w[-1, -1] - 1079) < 1
    yaw = ws._grid(dict(yaw=10, pitch=0, roll=0), 1920, 1080)[0]
    assert yaw[GRID_H // 2, GRID_W // 2] > 960, 'turning right must move the view right across the screen'
    ws.curve = 1.0
    u1, _ = ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    assert abs(u1[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean() - 959.5) < 1, 'curved: centre stays centre'
    ws.predict_ms = 20
    poses = [dict(t_dev_us=i * 10000, yaw=170 + i * 2.0, pitch=0, roll=0) for i in range(6)]   # 200 deg/s, crosses 180
    p = ws.predicted(poses)
    assert abs(_wrap(p['yaw'] - (180 + 4.0))) < 0.01, p
    ws.predict_ms, ws.curve = 0, 0.0
    ws.center = _rot(180, 0, 0)                          # screen behind you
    ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    ws._lost_since -= LOST_RECENTER_S + 1                # ... for longer than the limit
    ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    u2, _ = ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    assert abs(u2[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean() - 959.5) < 1, 'lost screen comes back'
    ws.center, ws.curve = np.eye(3), 0.0
    ws.x = math.tan(math.radians(10))                    # moved right by 10 deg worth at distance 1
    u3, _ = ws._grid(dict(yaw=10, pitch=0, roll=0), 1920, 1080)
    assert abs(u3[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean() - 959.5) < 2, 'x: turn 10 deg to face it'
    ws.x, ws.z = 0.0, 2.0                                # twice as far looks half as wide
    u4, _ = ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    assert abs((u4[GRID_H // 2, -1] - u4[GRID_H // 2, 0]) / (u[GRID_H // 2, -1] - u[GRID_H // 2, 0]) - 2) < 0.05
    ws.curve = 0.7                                       # curved and moved still centres where you look
    ws.x, ws.z = 0.0, 1.0
    u5, _ = ws._grid(dict(yaw=0, pitch=0, roll=0), 1920, 1080)
    assert abs(u5[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean() - 959.5) < 1
    ws.set('size', 999, save=False)
    assert ws.size == 120
    ws.mode = 'mirror'
    mu, mv = ws._grid(None, 2560, 1656)                  # taller than 16:9: bars left and right
    assert mu[0, 0] < 0 and mu[-1, -1] > 2559 and abs(mv[0, 0] + 0.5) < 1 and abs(mv[-1, -1] - 1655.5) < 1
    ws.crop = (100, 50, 640, 480)
    assert ws.warp(bytes(2560 * 1656 * 3 // 2), 2560, 1656).shape == (1620, 1920)
    print('world_screen self-check OK')
