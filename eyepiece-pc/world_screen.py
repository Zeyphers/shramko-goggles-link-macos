"""World-locked virtual screen: the desktop drawn on a flat or curved screen that stays put in space.

Each captured frame is re-drawn from the head pose the goggles report, so turning your head moves
your view across the screen instead of carrying the screen with you. Keys in the launcher window
change size, curve and centre live.

Geometry: viewer at the origin looking +z, y up. The screen's centre is 1 unit ahead. `size` is its
width in degrees (seen from the viewer when flat); `curve` 0 = flat, 1 = a cylinder centred on you.

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import math
import re
import subprocess
import sys
import threading

import cv2
import numpy as np

GRID_W, GRID_H = 240, 135          # the map is computed on this grid, then smoothly upscaled
BLACK_Y, BLACK_C = 16, 128         # black in limited-range YUV
SIGN_YAW, SIGN_PITCH, SIGN_ROLL = 1.0, 1.0, 1.0   # flip one if the screen moves the wrong way


def screen_size(ffmpeg, display):
    """Native pixel size of macOS screen `display`, read from one captured frame."""
    r = subprocess.run([ffmpeg, '-hide_banner', '-nostdin', '-f', 'avfoundation', '-framerate', '30',
                        '-i', 'Capture screen %d:none' % display,
                        '-frames:v', '1', '-f', 'null', '-'], capture_output=True, text=True, timeout=20)
    m = re.search(r'Video: .*?, (\d{3,5})x(\d{3,5})', r.stderr)
    if not m:
        raise RuntimeError('cannot read the size of screen %d: %s' % (display, r.stderr[-300:]))
    return int(m.group(1)), int(m.group(2))


def texture_size(native_w, native_h, max_w=2560):
    """Size the desktop is captured at: native, capped, even numbers (yuv420p)."""
    w = min(native_w, max_w) // 2 * 2
    return w, round(w * native_h / native_w / 2) * 2


def _rot(yaw, pitch, roll):
    """Head rotation (degrees) as a matrix taking head directions to world directions."""
    y, p, r = (math.radians(a) for a in (yaw * SIGN_YAW, pitch * SIGN_PITCH, roll * SIGN_ROLL))
    ry = np.array([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
    rx = np.array([[1, 0, 0], [0, math.cos(p), math.sin(p)], [0, -math.sin(p), math.cos(p)]])
    rz = np.array([[math.cos(r), math.sin(r), 0], [-math.sin(r), math.cos(r), 0], [0, 0, 1]])
    return ry @ rx @ rz


class WorldScreen:
    def __init__(self, tex_w, tex_h, out_w=1920, out_h=1080, size=32.0, curve=0.0, fov=44.0):
        self.tex_w, self.tex_h, self.out_w, self.out_h = tex_w, tex_h, out_w, out_h
        self.size, self.curve, self.fov = size, curve, fov
        self.center = None               # head rotation the screen is placed in front of
        self._recenter = True            # the first pose seen becomes the centre
        self.tex_bytes = tex_w * tex_h * 3 // 2
        gx, gy = np.meshgrid(np.linspace(0, out_w - 1, GRID_W), np.linspace(0, out_h - 1, GRID_H))
        self._px = np.stack([gx.ravel(), gy.ravel()])

    def recenter(self):
        self._recenter = True

    def describe(self):
        return 'screen %d deg wide, curve %.1f, lens fov %.1f deg' % (self.size, self.curve, self.fov)

    def _grid(self, pose):
        """Texture pixel (u, v) for each grid point of the output, as two GRID_H x GRID_W arrays."""
        head = _rot(pose['yaw'], pose['pitch'], pose['roll']) if pose else np.eye(3)
        if pose and self._recenter:       # wait for a real pose before placing the screen
            self.center, self._recenter = head, False
        center = head if self.center is None else self.center
        f =math.hypot(self.out_w, self.out_h) / 2 / math.tan(math.radians(self.fov) / 2)
        cam = np.stack([(self._px[0] - (self.out_w - 1) / 2) / f, -(self._px[1] - (self.out_h - 1) / 2) / f,
                        np.ones(self._px.shape[1])])
        dx, dy, dz = (center.T @ head) @ (cam / np.linalg.norm(cam, axis=0))
        width = 2 * math.tan(math.radians(self.size) / 2)
        height = width * self.tex_h / self.tex_w
        if self.curve < 1e-3:
            t = 1.0 / np.maximum(dz, 0.05)      # behind you lands far off-screen, keeps the map smooth
            s, v = t * dx, t * dy
        else:
            rad = 1.0 / self.curve              # cylinder through the screen centre, axis behind it
            c = 1.0 - rad
            a = dx * dx + dz * dz
            b = c * dz
            t = (b + np.sqrt(b * b - a * (c * c - rad * rad))) / np.maximum(a, 1e-9)
            s = rad * np.arctan2(t * dx, t * dz - c)
            v = t * dy
        u = (s / width + 0.5) * self.tex_w - 0.5
        w = (0.5 - v / height) * self.tex_h - 0.5
        return u.reshape(GRID_H, GRID_W).astype(np.float32), w.reshape(GRID_H, GRID_W).astype(np.float32)

    def warp(self, frame, pose):
        """yuv420p texture bytes -> yuv420p output bytes seen from `pose`."""
        tw, th, ow, oh = self.tex_w, self.tex_h, self.out_w, self.out_h
        src = np.frombuffer(frame, np.uint8)
        y = src[:tw * th].reshape(th, tw)
        cu = src[tw * th:tw * th * 5 // 4].reshape(th // 2, tw // 2)
        cv = src[tw * th * 5 // 4:].reshape(th // 2, tw // 2)
        u, w = self._grid(pose)
        full = cv2.convertMaps(cv2.resize(u, (ow, oh)), cv2.resize(w, (ow, oh)), cv2.CV_16SC2)
        half = cv2.convertMaps(cv2.resize((u + 0.5) / 2 - 0.5, (ow // 2, oh // 2)),
                               cv2.resize((w + 0.5) / 2 - 0.5, (ow // 2, oh // 2)), cv2.CV_16SC2)
        out = [cv2.remap(y, *full, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=BLACK_Y)]
        for plane in (cu, cv):
            out.append(cv2.remap(plane, *half, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                 borderValue=BLACK_C))
        return b''.join(p.tobytes() for p in out)


KEYS = ('  r recenter   + / - bigger / smaller   ] / [ more / less curve\n'
        '  . / , lens fov up / down (if the screen slides when you turn your head)')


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
    log('Virtual screen keys (this window must be in front):\n' + KEYS)

    def loop():
        while True:
            k = sys.stdin.read(1)
            if not k:
                return
            if k == 'r':
                screen.recenter()
            elif k in '+=':
                screen.size = min(screen.size + 5, 120)
            elif k == '-':
                screen.size = max(screen.size - 5, 10)
            elif k == ']':
                screen.curve = min(round(screen.curve + 0.1, 1), 1.0)
            elif k == '[':
                screen.curve = max(round(screen.curve - 0.1, 1), 0.0)
            elif k == '.':
                screen.fov = min(screen.fov + 1, 120)
            elif k == ',':
                screen.fov = max(screen.fov - 1, 10)
            else:
                continue
            log('\n' + ('recentered' if k == 'r' else screen.describe()))

    threading.Thread(target=loop, daemon=True).start()


if __name__ == '__main__':
    # self-check: looking straight ahead at a flat screen as wide as the view shows the whole texture
    ws = WorldScreen(1920, 1080, size=2 * math.degrees(math.atan(math.tan(math.radians(22)) * 1920
                                                                  / math.hypot(1920, 1080))))
    u, w = ws._grid(dict(yaw=0, pitch=0, roll=0))
    assert abs(u[0, 0] - 0) < 1 and abs(u[-1, -1] - 1919) < 1 and abs(w[0, 0]) < 1 and abs(w[-1, -1] - 1079) < 1
    yaw = ws._grid(dict(yaw=10, pitch=0, roll=0))[0]
    assert yaw[GRID_H // 2, GRID_W // 2] > 960, 'turning right must move the view right across the screen'
    ws.curve = 1.0
    u1, w1 = ws._grid(dict(yaw=0, pitch=0, roll=0))
    mid = u1[GRID_H // 2, GRID_W // 2 - 1:GRID_W // 2 + 1].mean()     # the two columns either side of centre
    assert abs(mid - 959.5) < 1, 'curved: centre stays centre'
    frame = bytes(1920 * 1080 * 3 // 2)
    assert len(ws.warp(frame, None)) == 1920 * 1080 * 3 // 2
    print('world_screen self-check OK')
