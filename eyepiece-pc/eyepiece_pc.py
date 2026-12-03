"""eyepiece-pc: stream the Windows desktop into DJI Goggles 3 (Eyepiece receiver).

Screen capture -> H.264 1080p -> Annex-B access units -> Eyepiece protocol over TCP
(adb-forwarded to the goggles). Head pose coming back is forwarded to opentrack (UDP 4242).

It works on any PC, not only on the one it was written on:
  - the encoder is picked by trying them for real: NVIDIA (h264_nvenc), AMD (h264_amf),
    Intel (h264_qsv), then software x264 which needs no particular graphics card;
  - the screen grabber is picked the same way: Desktop Duplication (ddagrab), then GDI;
  - a choice only counts once the goggles report frames on their display; if they do not,
    the next encoder is tried;
  - when the capture stops (resolution change, a game taking the screen, the lock screen)
    the stream is started again instead of ending.

Usage:
    python eyepiece_pc.py                      # desktop -> 127.0.0.1:42420
    python eyepiece_pc.py --source test        # synthetic moving pattern
    python eyepiece_pc.py --encoder libx264 --capture gdigrab

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import argparse
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'orchestrator'))
import ep_protocol as ep  # noqa: E402
from annexb import AccessUnitSplitter, PtsClock, is_idr, strip_filler  # noqa: E402
from _paths import bundled_exe  # noqa: E402
from health import IDLE_TEXT, THUMB_H, THUMB_W, HealthMonitor, IdleWatch, make_pause_frame  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
IS_MAC = sys.platform == 'darwin'
IS_LINUX = sys.platform.startswith('linux')
ALL_ENCODERS = ['h264_nvenc', 'h264_amf', 'h264_qsv', 'h264_vaapi', 'h264_videotoolbox', 'libx264']
ALL_CAPTURES = ['ddagrab', 'gdigrab', 'avfoundation', 'x11grab']
# macOS: Apple's hardware encoder (VideoToolbox) first, then the processor. Screen via AVFoundation.
if IS_MAC:
    ENCODERS = ['h264_videotoolbox', 'libx264']
elif IS_LINUX:
    ENCODERS = ['h264_nvenc', 'h264_vaapi', 'h264_qsv', 'libx264']
else:
    ENCODERS = ['h264_nvenc', 'h264_amf', 'h264_qsv', 'libx264']
ENCODER_NAMES = {'h264_nvenc': 'NVIDIA', 'h264_amf': 'AMD', 'h264_qsv': 'Intel',
                 'h264_videotoolbox': 'Apple VideoToolbox', 'h264_vaapi': 'VAAPI (Intel/AMD)', 'libx264': 'processor (x264)'}
CAPTURES = ['avfoundation'] if IS_MAC else ['x11grab'] if IS_LINUX else ['ddagrab', 'gdigrab']
SOFTWARE_FPS = 50          # x264 on the processor: 50 divides the ~100 Hz panel evenly and is what most PCs keep up with
ALLOWED_FPS = (50, 100)    # the panel runs about 100 Hz: only 50 and 100 divide it evenly


def normalize_fps(fps):
    """Map any old --fps value to an allowed one. Returns (fps, log line or None); 0 stays 0 (automatic)."""
    if fps == 0 or fps in ALLOWED_FPS:
        return fps, None
    best = min(ALLOWED_FPS, key=lambda a: (abs(a - fps), -a))
    return best, '--fps %d is not used any more (the panel runs about 100 Hz); using %d instead.' % (fps, best)

FFMPEG_CANDIDATES = [
    bundled_exe('ffmpeg.exe'),        # frozen build: ffmpeg.exe next to the app; None in dev
    os.environ.get('SHRAMKO_FFMPEG', ''),
]
# Fixed paths only for their own system: on Windows '/usr/local/bin/ffmpeg' means the root of the
# current drive (writable by ordinary users), and on macOS/Linux 'C:\...' is a file name relative
# to the current folder.
if IS_MAC:
    FFMPEG_CANDIDATES += ['/opt/homebrew/bin/ffmpeg',   # Homebrew on Apple Silicon
                          '/usr/local/bin/ffmpeg']      # Homebrew on Intel
elif IS_LINUX:
    FFMPEG_CANDIDATES.append('/usr/bin/ffmpeg')
else:
    FFMPEG_CANDIDATES += [r'C:\Program Files\Shutter Encoder\Library\ffmpeg.exe',
                          r'C:\ffmpeg\bin\ffmpeg.exe']
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class StreamError(RuntimeError):
    """The stream could not be started with any encoder / grabber."""


class GogglesLost(RuntimeError):
    """The connection to the goggles ended (unplugged, switched off)."""


def find_ffmpeg(explicit=None):
    for c in [explicit] + FFMPEG_CANDIDATES:
        if c and Path(c).is_file() and Path(c).stat().st_size > 0:
            return str(Path(c))
    w = shutil.which('ffmpeg')
    if w and Path(w).stat().st_size > 0:
        return w
    raise SystemExit('ffmpeg not found; set SHRAMKO_FFMPEG')


def _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads=1):
    """Encoder settings the goggles' hardware decoder accepts.

    1 reference frame, no B-frames, real IDRs on a fixed period (the receiver waits for an IDR
    before decoding), an access unit delimiter before each picture, constant bitrate, low latency.
    """
    bitrate = mbit * 1_000_000
    vbv = max(bitrate * 2 // fps, 200_000)
    period = fps * keyframe_s
    rate = ['-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv)]
    gop = ['-g', str(period), '-force_key_frames', 'expr:not(mod(n,%d))' % period]
    if encoder == 'h264_nvenc':
        return (['-c:v', 'h264_nvenc', '-preset', 'p1', '-tune', 'ull', '-rc', 'cbr', '-zerolatency', '1',
                 '-delay', '0', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced-idr', '1', '-aud', '1'] + gop)
    if encoder == 'h264_amf':
        return (['-c:v', 'h264_amf', '-usage', 'ultralowlatency', '-quality', 'speed', '-rc', 'cbr',
                 '-latency', '1', '-profile:v', 'high', '-level', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-header_spacing', str(period)] + gop)
    if encoder == 'h264_qsv':
        return (['-c:v', 'h264_qsv', '-preset', 'veryfast', '-async_depth', '1', '-look_ahead', '0',
                 '-low_delay_brc', '1', '-profile:v', 'high'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-idr_interval', '0'] + gop)
    if encoder == 'h264_vaapi':
        def _vaapi_qp():
            # SHRAMKO_VAAPI_QP: an H.264 QP 0..51; anything else falls back to 22 (PR #52 intake).
            v = os.environ.get('SHRAMKO_VAAPI_QP', '').strip()
            return str(int(v)) if v.isascii() and v.isdigit() and int(v) <= 51 else '22'
        # LINUX PORT. Frames arrive as nv12 in system memory and are uploaded by encoder_command's
        # hwupload filter. 1 reference frame, no B-frames, AUD from the encoder itself (-aud; the
        # h264_metadata filter crashed on VAAPI output). Constant quality, not CBR: AMD VAAPI CBR sat at a
        # very high quantiser on a still desktop (blocky text at 0.1 Mbit/s); QP 22 is sharp. Tune with SHRAMKO_VAAPI_QP.
        return (['-vaapi_device', os.environ.get('SHRAMKO_VAAPI_DEVICE', '/dev/dri/renderD128'),
                 '-c:v', 'h264_vaapi', '-rc_mode', 'CQP', '-qp', _vaapi_qp(),
                 '-profile:v', 'high'] +
                ['-bf', '0', '-refs', '1', '-aud', '1'] + gop)
    if encoder == 'h264_videotoolbox':
        # MAC PORT - UNTESTED ON GOGGLES. The goggles' decoder wants 1 reference frame, no B-frames,
        # one slice per frame and an AUD before each picture. VideoToolbox does no B-frames with -bf 0;
        # max_ref_frames needs FFmpeg 6.1+; the AUD is added by the h264_metadata bitstream filter.
        # If the goggles stay blind with this encoder, the launcher falls back to libx264 by itself.
        return (['-c:v', 'h264_videotoolbox', '-realtime', '1', '-prio_speed', '1', '-allow_sw', '0',
                 '-constant_bit_rate', '1', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-max_ref_frames', '1', '-bsf:v', 'h264_metadata=aud=insert'] + gop)
    if encoder == 'libx264':
        # threads=1: with -tune zerolatency x264 uses sliced threads, one slice per thread, and the
        # goggles' decoder wants one slice per frame. 8x8dct=1: ultrafast switches it off, which
        # drops the stream to Constrained Baseline; the hardware encoders send High. No colour
        # tags: the hardware branches send none either (the grab is converted with swscale defaults).
        x264 = ('aud=1:keyint=%d:min-keyint=%d:scenecut=0:ref=1:bframes=0:nal-hrd=cbr:force-cfr=1:'
                'repeat-headers=1:threads=%d:8x8dct=1' % (period, period, max(1, int(x264_threads))))
        return (['-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-pix_fmt', 'yuv420p',
                 '-profile:v', 'high', '-level:v', '5.1'] + rate + ['-x264-params', x264] + gop)
    raise ValueError('unknown encoder %r' % encoder)


def encoder_command(ffmpeg, source, fps, mbit, display, keyframe_s, frames=0,
                    encoder='h264_nvenc', capture='ddagrab', out='pipe:1', zoom=1.0, x264_threads=1,
                    region=None, pan_port=0):
    """Full ffmpeg command: grab the screen, fit it into 1920x1080, encode, write raw H.264."""
    # zoom > 1 crops a centred region (W/zoom x H/zoom) and scales it back up to fill the
    # goggles, so the Mac's screen looks bigger inside them. zoom = 1 is the whole screen.
    crop = '' if zoom <= 1.0 else 'crop=iw/%g:ih/%g,' % (zoom, zoom)
    fit = (crop + 'scale=%d:%d:force_original_aspect_ratio=decrease:flags=bicubic,'
           'pad=%d:%d:(ow-iw)/2:(oh-ih)/2,format=nv12' % (WIDTH, HEIGHT, WIDTH, HEIGHT))
    if pan_port and capture == 'x11grab' and source != 'test':
        # head-tracked pan: grab the whole screen, crop a 1920x1080 window whose x/y the PanController
        # moves live through ffmpeg's zmq filter (no scaling, text stays 1:1)
        fit = ("zmq=bind_address=tcp\\\\://127.0.0.1\\\\:%d,crop@pan=%d:%d:(in_w-out_w)/2:(in_h-out_h)/2,format=nv12"
               % (pan_port, WIDTH, HEIGHT))
    upload = ',hwupload' if encoder == 'h264_vaapi' else ''
    fit += upload
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error']
    if source == 'test':
        cmd += ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=%dx%d:rate=%d' % (WIDTH, HEIGHT, fps),
                '-vf', 'format=nv12' + upload]
    elif capture == 'avfoundation':
        # macOS screen grab. Needs Screen Recording permission for Terminal (System Settings >
        # Privacy & Security > Screen Recording). `display` picks the screen: 0 = main display.
        cmd += ['-f', 'avfoundation', '-capture_cursor', '1', '-framerate', str(fps),
                '-pixel_format', 'nv12', '-i', 'Capture screen %d:none' % display, '-vf', fit]
    elif capture == 'x11grab':
        # Linux X11 screen grab. `region` 'WxH+X+Y' grabs just that part of the X screen (1:1, no
        # shrinking on a wide desktop). Wayland sessions need XWayland or a different grabber.
        src = os.environ.get('DISPLAY', ':0')
        grab = []
        if region:
            m = re.fullmatch(r'(\d+)x(\d+)\+(\d+)\+(\d+)', region)
            if not m:
                raise SystemExit('--region must look like 1920x1080+0+600')
            grab = ['-video_size', '%sx%s' % m.group(1, 2)]
            src += '+%s,%s' % m.group(3, 4)
        cmd += ['-f', 'x11grab', '-draw_mouse', '1', '-framerate', str(fps)] + grab + ['-i', src, '-vf', fit]
    elif capture == 'gdigrab':
        cmd += ['-f', 'gdigrab', '-framerate', str(fps), '-draw_mouse', '1', '-i', 'desktop', '-vf', fit]
    else:
        cmd += ['-f', 'lavfi', '-i', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1' % (display, fps),
                '-vf', 'hwdownload,format=bgra,' + fit]
    # vfr, not cfr: when capture falls behind (GPU load) cfr inserted duplicates for the
    # missed time and the encoder drained that backlog later (35 s lag in the recon). The grabber
    # already runs at the target rate, so each captured picture is sent once (no -r: ffmpeg
    # refuses -r here; the input's rate sets the encoder's). Not passthrough: ddagrab's
    # microsecond timestamps collide in the encoder's 1/fps time base, and passthrough then
    # printed ~2.3 KB/s of "non monotonically increasing dts" errors (train-1 D1); vfr drops the
    # colliding picture instead, without a message.
    cmd += ['-fps_mode', 'vfr', '-an'] + _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads)
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    if out == 'null':
        return cmd + ['-f', 'null', '-']
    return cmd + ['-f', 'h264', out]


def probe(ffmpeg, source, capture, encoder, fps, display):
    """Encode a few real frames with this grabber + encoder. Returns (ok, last error lines)."""
    cmd = encoder_command(ffmpeg, source, fps, 20, display, 1, frames=6, encoder=encoder, capture=capture,
                          out='null')
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace').strip()
    return r.returncode == 0, ' | '.join(error_lines(err))


def error_lines(text):
    """First 3 lines that name an error, plus the last line (the generic summary)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    hits = [ln for ln in lines if any(w in ln.lower() for w in ('error', 'failed', 'cannot'))][:3]
    if lines and lines[-1] not in hits:
        hits.append(lines[-1])
    return hits


ENCODER_VENDOR = {'h264_nvenc': 'nvidia', 'h264_amf': 'amd', 'h264_qsv': 'intel'}


def encoder_possible(encoder, adapter_names):
    """False when the PC has adapters and none of them is of the encoder's vendor."""
    vendor = ENCODER_VENDOR.get(encoder)
    if not vendor or not adapter_names:
        return True
    return any(vendor in n.lower() for n in adapter_names)


def _adapter_names():
    try:
        import winpnp
        return winpnp.display_adapters()
    except Exception:  # noqa: BLE001
        return []


class FrameWindow:
    """All EP_FRAME reports of the last `seconds`: latency percentiles and the shown rate."""

    def __init__(self, seconds=3.0):
        self.seconds = seconds
        self.items = []          # (arrival time, latency ms)

    def add(self, now, t_recv, t_shown):
        self.items.append((now, (t_shown - t_recv) / 1000.0))
        cut = now - self.seconds
        while self.items and self.items[0][0] < cut:
            self.items.pop(0)

    @staticmethod
    def _pct(sorted_vals, q):
        if not sorted_vals:
            return 0.0
        return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]

    def summary(self):
        lat = sorted(v for _, v in self.items)
        return dict(lat_p50_ms=self._pct(lat, 0.50), lat_p95_ms=self._pct(lat, 0.95),
                    shown_fps=len(lat) / self.seconds)


def working_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print, failed=None):
    """Yield (capture, encoder) pairs that really produce frames on this PC, best first.

    `failed` (dict or None) gets the first probe error of each grabber that failed."""
    encoders = [want_encoder] if want_encoder else ENCODERS
    captures = [want_capture] if want_capture else CAPTURES
    if source == 'test':
        captures = ['test']
    found = False
    names = _adapter_names()
    for capture in captures:
        for encoder in encoders:
            fps = SOFTWARE_FPS if encoder == 'libx264' else 100
            if source != 'test' and not want_encoder and not encoder_possible(encoder, names):
                log('  skip %-10s: no %s graphics adapter' % (encoder, ENCODER_VENDOR[encoder]))
                continue
            ok, err = probe(ffmpeg, source, capture, encoder, fps, display)
            log('  try %-8s + %-10s: %s' % (capture, encoder, 'ok' if ok else 'no (%s)' % (err[:160] or 'failed')))
            if not ok and failed is not None:
                failed.setdefault(capture, err or 'failed')
            if ok:
                found = True
                yield capture, encoder
        if found and not want_capture:
            return          # the first grabber that works is enough; the second is only a fallback


REPROBE_S = 60.0           # on a fallback grabber, try the better one again this often


def fallback_note(capture, encoder, failed):
    """Why the session runs on a fallback grabber; None when it is the first choice."""
    if not failed or capture == 'test' or capture == CAPTURES[0]:
        return None
    err = failed.get(CAPTURES[0], '')
    why = ''
    if 'Operation not permitted' in err:
        why = ' The screen was probably off or locked (Windows turns it off after a while without input).'
    return ('Using %s instead of %s: %s failed (%s).%s Trying %s again every %d s.'
            % (capture, CAPTURES[0], CAPTURES[0], err[:160] or 'no message', why, CAPTURES[0], REPROBE_S))


class BetterCapture:
    """Background thread: while on a fallback grabber, re-probe the first choice every REPROBE_S."""

    def __init__(self, ffmpeg, source, display, encoders, probe_fn=None, every_s=None):
        self.args = (ffmpeg, source, display)
        self.encoders = encoders
        self.probe_fn = probe_fn or probe
        self.every = REPROBE_S if every_s is None else every_s
        self.found = None            # (capture, encoder) once the better grabber works
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()

    def _loop(self):
        ffmpeg, source, display = self.args
        while not self.stop.wait(self.every):
            for encoder in self.encoders:
                fps = SOFTWARE_FPS if encoder == 'libx264' else 100
                ok, _err = self.probe_fn(ffmpeg, source, CAPTURES[0], encoder, fps, display)
                if ok:
                    self.found = (CAPTURES[0], encoder)
                    self.ready.set()
                    return


class KeepAwake:
    """While streaming, keep the display and the system on: a pilot on a radio or gamepad gives
    Windows no keyboard/mouse input, and with the display off ddagrab fails with 'Operation not
    permitted' (train-1 D2). Windows: SetThreadExecutionState from the streaming thread; macOS:
    `caffeinate -d -i -w <pid>`. Released by release() (and by Windows when the thread ends)."""

    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002

    def __init__(self, log=print, kernel32=None, popen=subprocess.Popen):
        self.log = log
        self.k32 = kernel32
        self.popen = popen
        self.proc = None
        self.held = False

    def hold(self):
        if sys.platform == 'win32' or self.k32 is not None:
            k32 = self.k32
            if k32 is None:
                import ctypes
                k32 = self.k32 = ctypes.windll.kernel32
            prev = k32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED |
                                               self.ES_DISPLAY_REQUIRED)
            self.held = bool(prev)
            self.log('Keeping the display and the PC awake while streaming.' if self.held else
                     'Could not keep the display awake; if Windows turns it off, the picture may stop.')
        elif IS_MAC and shutil.which('caffeinate'):
            try:
                self.proc = self.popen(['caffeinate', '-d', '-i', '-w', str(os.getpid())])
                self.held = True
                self.log('Keeping the display and the Mac awake while streaming.')
            except OSError:
                pass
        return self

    def release(self):
        if self.held and self.k32 is not None:
            self.k32.SetThreadExecutionState(self.ES_CONTINUOUS)
        if self.proc is not None:
            self.proc.terminate()
            self.proc = None
        self.held = False


FRESH_PERIODS = 2          # never send a picture older than 2 frame periods
GUARD_FPS = 105            # encoder output above this rate means it is draining a backlog
GUARD_WINDOW_S = 3
GUARD_WINDOWS = 2          # consecutive windows above GUARD_FPS before the pipeline restarts
STALL_S = 5.0              # no access unit from the encoder for this long (not paused) = stalled


class StderrTail:
    """Thread that keeps reading ffmpeg's stderr so the pipe never fills; keeps the last lines."""

    def __init__(self, stream, keep=40):
        self.stream = stream
        self.lines = []
        self.keep = keep
        self.count = 0
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._read, daemon=True)

    def start(self):
        self.thread.start()

    def join(self, timeout=None):
        self.thread.join(timeout)

    def _read(self):
        buf = b''
        try:
            while True:
                chunk = self.stream.read(4096)
                if not chunk:
                    break
                buf += chunk
                *done, buf = buf.split(b'\n')
                for ln in done:
                    self._add(ln)
        except (OSError, ValueError):
            pass
        if buf:
            self._add(buf)

    def _add(self, raw):
        ln = raw.decode('utf-8', 'replace').strip()
        if not ln:
            return
        with self.lock:
            self.count += 1
            self.lines.append(ln)
            del self.lines[:-self.keep]

    def last(self):
        with self.lock:
            return self.lines[-1] if self.lines else ''

    def text(self):
        with self.lock:
            return '\n'.join(self.lines)


class FreshQueue:
    """Access units from the encoder reader thread to the sender; stale ones are dropped.

    Age of a queued AU = max(time since it left the encoder, newer AUs queued x frame period):
    the grabber runs at the target rate, so pictures are at least one period apart. A dropped
    picture breaks the reference chain (1 reference frame), so after a drop everything up to the
    next IDR is skipped. A late IDR is sent only when nothing newer is queued. If no IDR comes
    within 2 keyframe periods the pipeline is restarted
    (a running ffmpeg cannot be asked for an IDR).
    """

    END = object()

    def __init__(self, fps, keyframe_s, clock=time.monotonic):
        self.period = 1.0 / fps
        self.limit = FRESH_PERIODS * self.period
        self.idr_wait_max = 2 * max(keyframe_s, 1)
        self.clock = clock
        self.cond = threading.Condition()
        self.items = []
        self.closed = False
        self.pileup = False
        self.need_idr = False
        self.idr_wait_since = None
        self.dropped = 0
        self.last_put = clock()

    def put(self, item, key, t=None):
        with self.cond:
            t = self.clock() if t is None else t
            self.last_put = t
            self.items.append((item, key, t))
            self.cond.notify()

    def stalled(self, now, limit_s=None):
        """True when the encoder has delivered nothing for STALL_S (counted from creation)."""
        return not self.closed and now - self.last_put > (STALL_S if limit_s is None else limit_s)

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify()

    def pick(self, now):
        """Return (item, key) to send now, or None; drops stale AUs on the way."""
        while self.items:
            item, key, t = self.items[0]
            newer = len(self.items) - 1
            age = max(now - t, now - self.items[-1][2] + newer * self.period)
            del self.items[0]
            # a late IDR still goes out when nothing newer is queued: it is the freshest picture
            # there is and it restores the reference chain
            late = age > self.limit + 1e-9 and not (key and newer == 0)
            if late or (self.need_idr and not key):
                self.dropped += 1
                if not self.need_idr:
                    self.need_idr, self.idr_wait_since = True, now
                continue
            if key:
                self.need_idr, self.idr_wait_since = False, None
            return item, key
        return None

    def need_restart(self, now):
        return self.need_idr and now - self.idr_wait_since > self.idr_wait_max

    def get(self, timeout=0.5):
        """Block until an AU can be sent; None on timeout, END when the encoder has stopped."""
        with self.cond:
            while True:
                got = self.pick(self.clock())
                if got is not None:
                    return got
                if self.closed:
                    return self.END
                if not self.cond.wait(timeout):
                    return None


class PileUpGuard:
    """Fires when the encoder delivers more than GUARD_FPS for GUARD_WINDOWS windows in a row."""

    def __init__(self, limit_fps=GUARD_FPS, window_s=GUARD_WINDOW_S, windows=GUARD_WINDOWS):
        self.limit, self.window, self.windows = limit_fps, window_s, windows
        self.start = None
        self.n = 0
        self.streak = 0
        self.fired = 0

    def count(self, now):
        """Count one AU leaving the encoder at `now`; True when the guard fires."""
        fire = False
        if self.start is None:
            self.start = now
        while now - self.start >= self.window:
            self.streak = self.streak + 1 if self.n / self.window > self.limit else 0
            self.n = 0
            self.start += self.window
            if self.streak >= self.windows:
                self.streak = 0
                self.fired += 1
                fire = True
        self.n += 1
        return fire


class KeyframeThumbs:
    """Idle dim input (train-1 D10): decodes only the keyframes to THUMB_W x THUMB_H gray.

    One short ffmpeg per keyframe (keyframe in, one thumbnail out, exit): a long-running decoder
    held 2 keyframes back whatever the options (2 s late, fix/d10/c-decoder-lag.txt). ``feed(au)``
    never blocks the encoder reader; a keyframe that arrives while the previous one is still being
    decoded replaces it. After FAILS_OFF failures in a row the check stops with one log line; then
    no thumbnail arrives and the idle dim never dims (fails open).
    """

    FAILS_OFF = 3

    def __init__(self, ffmpeg, on_thumb, log=print, run=subprocess.run):
        self.cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-threads', '1', '-f', 'h264',
                    '-i', 'pipe:0', '-frames:v', '1',
                    '-vf', 'scale=%d:%d:flags=area,format=gray' % (THUMB_W, THUMB_H),
                    '-f', 'rawvideo', 'pipe:1']
        self.on_thumb, self.log, self.run = on_thumb, log, run
        self.cond = threading.Condition()
        self.pending = None
        self.closed = False
        self.decoded = 0

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        return self

    def feed(self, au):
        with self.cond:
            if not self.closed:
                self.pending = au
                self.cond.notify()

    def _loop(self):
        size = THUMB_W * THUMB_H
        fails = 0
        while True:
            with self.cond:
                while self.pending is None and not self.closed:
                    self.cond.wait()
                if self.closed:
                    return
                au, self.pending = self.pending, None
            why = ''
            try:
                r = self.run(self.cmd, input=au, capture_output=True, timeout=10, creationflags=NO_WINDOW)
                if len(r.stdout) >= size:
                    fails = 0
                    self.decoded += 1
                    self.on_thumb(r.stdout[:size])
                    continue
                why = (r.stderr or b'').decode('utf-8', 'replace').strip()[-160:] or 'no picture'
            except (OSError, subprocess.SubprocessError) as e:
                why = str(e)
            fails += 1
            if fails >= self.FAILS_OFF:
                self.log('Idle dim off: keyframes of this encoder cannot be decoded here (%s); '
                         'the picture never dims.' % why)
                with self.cond:
                    self.closed = True
                return

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify()


def encoder_reader(stdout, fq, guard, stats, pts_clock, clock=time.monotonic, on_key=None, splitter=None):
    """Thread: split the encoder output into AUs, strip filler, stamp pts, queue them.
    ``on_key(au)`` gets every keyframe (the idle dim's picture check). ``splitter``: anything with
    feed(bytes) -> [au] and flush() -> [au]; Annex-B delimiter splitting when None."""
    splitter = splitter or AccessUnitSplitter()

    def queue(units):
        for au in units:
            now = clock()
            key = is_idr(au)
            au, cut = strip_filler(au)
            if key and on_key is not None:
                on_key(au)
            stats['filler_bytes'] += cut
            if guard.count(now):
                fq.pileup = True
            fq.put((au, pts_clock.next()), key, now)

    try:
        while True:
            chunk = stdout.read(1 << 16)
            if not chunk:
                break
            queue(splitter.feed(chunk))
        queue(splitter.flush())
    except (OSError, ValueError) as e:
        stats['reader_err'] = str(e)
    finally:
        fq.close()


class PanController(threading.Thread):
    """Move the 1920x1080 crop window over a large screen with the goggles' head pose.

    The first pose sample is the centre. Turning the head right/left moves the window, nodding
    up/down moves it vertically. ppd = screen pixels per degree of head movement (about 38 keeps
    the screen fixed in space for the goggles' ~50 degree view). crop clamps at the screen edge.
    """

    def __init__(self, port, stats, ppd=38.0, invert_yaw=False, invert_pitch=False, smooth=0.35, hz=60):
        super().__init__(daemon=True)
        import zmq
        self.zmq = zmq
        self.port, self.stats, self.ppd = port, stats, ppd
        self.sy = -1.0 if invert_yaw else 1.0
        self.sp = -1.0 if invert_pitch else 1.0
        self.smooth, self.period = smooth, 1.0 / hz
        self.stop = threading.Event()
        self.centre = None
        self.dx = self.dy = 0.0

    def _connect(self):
        sock = self.zmq.Context.instance().socket(self.zmq.REQ)
        sock.setsockopt(self.zmq.LINGER, 0)
        sock.setsockopt(self.zmq.RCVTIMEO, 200)
        sock.setsockopt(self.zmq.SNDTIMEO, 200)
        sock.connect('tcp://127.0.0.1:%d' % self.port)
        return sock

    def recentre(self):
        self.centre = None

    def run(self):
        sock = self._connect()
        n = 0
        while not self.stop.wait(self.period):
            pose = self.stats.get('pose')
            n += 1
            if os.environ.get('SHRAMKO_POSE_DEBUG') and n % 30 == 0:
                print('POSE', pose, flush=True)
            if not pose:
                continue
            if self.centre is None:
                self.centre = (pose['yaw'], pose['pitch'])
            dyaw = (pose['yaw'] - self.centre[0] + 180.0) % 360.0 - 180.0
            dpitch = pose['pitch'] - self.centre[1]
            tx, ty = self.sy * dyaw * self.ppd, -self.sp * dpitch * self.ppd
            self.dx += (tx - self.dx) * self.smooth
            self.dy += (ty - self.dy) * self.smooth
            try:
                for arg, val in (('x', '(in_w-out_w)/2%+d' % round(self.dx)),
                                 ('y', '(in_h-out_h)/2%+d' % round(self.dy))):
                    sock.send_string('crop@pan %s %s' % (arg, val))
                    rep = sock.recv()
                    if os.environ.get('SHRAMKO_POSE_DEBUG') and n % 30 == 0:
                        print('PAN', arg, val, rep, flush=True)
            except self.zmq.ZMQError:
                sock.close()           # ffmpeg not listening yet, or restarted: reconnect
                sock = self._connect()
        sock.close()


class OpentrackForwarder:
    """Send yaw/pitch/roll to opentrack's 'UDP over network' input (6 doubles)."""

    def __init__(self, port):
        self.addr = ('127.0.0.1', port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if port else None

    def send(self, pose):
        if self.sock:
            pkt = struct.pack('<6d', 0.0, 0.0, 0.0, pose['yaw'], pose['pitch'], pose['roll'])
            self.sock.sendto(pkt, self.addr)


def reader_loop(sock, stats, opentrack, stop, on_log):
    rd = ep.Reader()
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not data:
            break
        for mtype, _flags, payload in rd.feed(data):
            if mtype == ep.EP_POSE:
                pose = ep.parse_pose(payload)
                stats['pose'] = pose
                stats['pose_t'] = time.monotonic()
                opentrack.send(pose)
            elif mtype == ep.EP_FRAME:
                fr = ep.parse_frame(payload)
                stats['shown'] += 1
                stats['dropped'] = fr['dropped']
                stats['decode_us'] = fr['decode_us']
                stats['window'].add(time.monotonic(), fr['t_recv'], fr['t_shown'])
            elif mtype == ep.EP_INFO:
                stats['info'] = ep.parse_info(payload)
            elif mtype == ep.EP_LOG:
                line = payload.decode('utf-8', 'replace').rstrip()
                stats['goggles_log'].append(line)
                del stats['goggles_log'][:-200]
                if on_log:
                    on_log(line)
    # only a connection that ended by itself is lost; the sender stopping us (restart, end) is not
    if not stop.is_set():
        stats['lost'] = True
    stop.set()


def stats_tail(stats, w):
    """Second half of the 3 s stats line; carries the health state when a monitor feeds stats."""
    tail = (" | send %.1f fps | lat p50 %.1f p95 %.1f ms | shown %.1f fps | paused %s"
            % (stats['send_fps'], w['lat_p50_ms'], w['lat_p95_ms'], w['shown_fps'], stats.get('pause_reason') or stats['paused']))
    if stats.get('health') is not None:
        tail += f" | health {stats['health']}"
    return tail


def session(args, ffmpeg, capture, encoder, fps):
    """One connection to the goggles with one grabber + encoder.

    Returns a dict: reason ('lost' = goggles gone, 'ended' = ffmpeg stopped, 'blind' = the
    goggles never displayed a frame), shown, sent, seconds, err.
    """
    pan_port = 0
    if getattr(args, 'pan', False) and capture == 'x11grab' and args.source != 'test':
        with socket.socket() as probe_sock:
            probe_sock.bind(('127.0.0.1', 0))
            pan_port = probe_sock.getsockname()[1]
        args.headtrack = True
    cmd = encoder_command(ffmpeg, args.source, fps, args.mbit, args.display, args.keyframe_seconds,
                          frames=args.frames, encoder=encoder, capture=capture,
                          zoom=getattr(args, 'zoom', 1.0),
                          x264_threads=getattr(args, 'x264_threads', 1),
                          region=getattr(args, 'region', None), pan_port=pan_port)
    world = None
    if getattr(args, 'world_screen', None) is not None:
        # fixed-in-space screen (opt-in): the grab goes through world_screen, the encoder reads its frames
        import world_screen
        args.headtrack = True
        world = world_screen.WorldSource(args.world_screen,
                                         world_screen.grab_command(ffmpeg, args.source, capture, args.display, fps),
                                         fps, lambda: stats['pose'], log=args.on_stats, creationflags=NO_WINDOW)
        enc_args = _encoder_args(encoder, fps, args.mbit, args.keyframe_seconds, getattr(args, 'x264_threads', 1))
        if encoder == 'libx264' and getattr(args, 'x264_threads', 1) > 1:
            enc_args[enc_args.index('ultrafast')] = 'superfast'   # sliced threads leave time for it (see parse_args)
        cmd = ([ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error'] + world.input_args() +
               (['-vf', 'format=nv12,hwupload'] if encoder == 'h264_vaapi' else []) + ['-fps_mode', 'vfr', '-an'] +
               enc_args +
               ['-flush_packets', '1'] + (['-frames:v', str(args.frames)] if args.frames else []) +
               ['-f', 'flv', 'pipe:1'])          # FLV: each picture leaves when done (world_screen.FlvUnits)
        world_screen.start_keys(args.world_screen, args.on_stats)
    try:
        sock = socket.create_connection((args.host, args.port), timeout=10)
    except OSError as e:
        raise GogglesLost('cannot reach the receiver in the goggles (%s)' % e)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(window=FrameWindow(), paused=False, sent=0, keys=0, filler_bytes=0, stale_dropped=0, bytes=0, shown=0, dropped=0, decode_us=0, pose=None, info=None,
                 goggles_log=[], lost=False)
    stop = threading.Event()
    result = dict(reason='ended', shown=0, sent=0, seconds=0.0, err='')
    proc = None
    pan = None
    try:
        sock.sendall(ep.stream_msg(WIDTH, HEIGHT, fps))
        if args.headtrack:
            sock.sendall(ep.ctrl_msg(ep.EP_OP_HEADTRACK, 1))
        opentrack = OpentrackForwarder(args.opentrack_port)
        t = threading.Thread(target=reader_loop, args=(sock, stats, opentrack, stop, args.on_goggles_log),
                             daemon=True)
        t.start()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                stdin=subprocess.PIPE if world else None, creationflags=NO_WINDOW)
        if world:
            world.start(proc.stdin)
        if pan_port:
            pan = PanController(pan_port, stats, ppd=args.pan_ppd, invert_yaw=args.pan_invert_yaw,
                                invert_pitch=args.pan_invert_pitch)
            pan.start()
        # ffmpeg blocks when nobody reads its stderr and the 4 KB pipe fills (train-1 D1)
        err_tail = StderrTail(proc.stderr)
        err_tail.start()
        fq = FreshQueue(fps, args.keyframe_seconds)
        feeder = threading.Thread(target=encoder_reader,
                                  args=(proc.stdout, fq, PileUpGuard(), stats, PtsClock()),
                                  kwargs={'on_key': getattr(args, 'on_keyframe', None),
                                          'splitter': world_screen.FlvUnits() if world else None}, daemon=True)
        feeder.start()
        t0 = time.monotonic()
        last = t0
        confirmed = False
        monitor = getattr(args, 'health_monitor', None)
        pause_au = getattr(args, 'pause_frame', None)
        pause_clock = PtsClock()
        last_pause_send = 0.0
        idle = getattr(args, 'idle_watch', None)
        idle_au = getattr(args, 'idle_frame', None)
        while not stop.is_set():
            item = fq.get(0.5)
            if monitor is not None:
                stats['health'] = monitor.health
            if idle is not None:
                idle.poll()
            heat = monitor is not None and monitor.paused
            idled = idle is not None and idle.paused
            if heat or idled:
                # no video while paused; the dark frame goes out once a second
                stats['paused'], stats['pause_reason'] = True, ('health' if heat else 'idle')
                fq.need_idr, fq.idr_wait_since = True, time.monotonic()
                item = None if item is not FreshQueue.END else item
                au = pause_au if heat else (idle_au or pause_au)
                if au and time.monotonic() - last_pause_send >= 1.0:
                    sock.sendall(ep.video_msg(au, pause_clock.next(), True))
                    last_pause_send = time.monotonic()
            else:
                stats['paused'], stats['pause_reason'] = False, None
            if item is FreshQueue.END:
                if stats.get('reader_err'):
                    result['err'] = stats['reader_err']
                break
            if fq.pileup:
                args.on_stats(f'pile-up guard: the encoder delivered over {GUARD_FPS} fps for '
                              f'{GUARD_WINDOW_S * GUARD_WINDOWS} s, restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'pile-up guard'
                break
            better = getattr(args, 'better_capture', None)
            if better is not None and better.ready.is_set():
                args.on_stats('%s + %s works again (probe ok), restarting the pipeline with it' % better.found)
                result['reason'], result['err'] = 'restart', 'better capture'
                break
            if not stats['paused'] and fq.stalled(time.monotonic()):
                last_err = err_tail.last() or 'no message from ffmpeg'
                args.on_stats(f'encoder stalled: no picture from ffmpeg for {STALL_S:.0f} s while not paused '
                              f'(ffmpeg still running; last ffmpeg line: {last_err[:160]}), restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'encoder stalled'
                break
            if fq.need_restart(time.monotonic()):
                args.on_stats('no keyframe after dropping late frames, restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'no keyframe after drop'
                break
            if item is not None:
                (au, pts), key = item
                sock.sendall(ep.video_msg(au, pts, key))
                stats['sent'] += 1
                stats['keys'] += key
                stats['bytes'] += len(au)
            stats['stale_dropped'] = fq.dropped
            now = time.monotonic()
            if not confirmed and stats['shown'] >= 30:
                confirmed = True
                args.on_picture(capture, encoder, fps, stats)
            if not confirmed and now - t0 > args.blind_seconds and stats['sent'] > fps * 3:
                result['reason'] = 'blind'
                break
            if now - last >= 3:
                dt = now - last
                line = ("send %5.1f fps avg | %5.1f Mbit/s | keys %d | late-dropped %d | shown %d dropped %d"
                        " decode %dus"
                        % (stats['sent'] / max(now - t0, 1e-6), stats['bytes'] * 8 / dt / 1e6, stats['keys'],
                           stats['stale_dropped'], stats['shown'], stats['dropped'], stats['decode_us']))
                w = stats['window'].summary()
                stats.update(w)
                stats['send_fps'] = (stats['sent'] - stats.get('sent_prev', 0)) / dt
                stats['sent_prev'] = stats['sent']
                line += stats_tail(stats, w)
                args.on_stats(line)
                stats['bytes'] = 0
                last = now
    except OSError as e:
        stats['lost'] = True
        result['err'] = str(e)
    finally:
        result['seconds'] = time.monotonic() - (locals().get('t0') or time.monotonic())
        if world is not None:
            world.stop()
        if proc is not None:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            tail = locals().get('err_tail')
            if tail is not None:
                tail.join(1.0)
                result['err'] = (result['err'] + ' ' + tail.text()[-800:]).strip()
        stop.set()
        if pan is not None:
            pan.stop.set()
        try:
            sock.close()
        except OSError:
            pass
    result['shown'], result['sent'] = stats['shown'], stats['sent']
    result['goggles_log'] = stats['goggles_log'][-12:]
    if stats['lost'] and result['reason'] not in ('blind', 'restart'):
        result['reason'] = 'lost'
    return result


def run(args, log=print):
    """Keep the picture in the goggles: pick a working pipeline, restart it when capture stops.

    ``args.on_stop`` (callable or None) is called once before this returns or raises.
    """
    try:
        return _run(args, log)
    finally:
        monitor = getattr(args, 'health_monitor', None)
        if monitor is not None:
            monitor.close()
        on_stop = getattr(args, 'on_stop', None)
        if on_stop is not None:
            try:
                on_stop()
            except Exception as e:  # the hook must not hide the original error
                log('Stop hook failed: %s' % e)


def _run(args, log=print):
    ffmpeg = find_ffmpeg(args.ffmpeg)
    log('Choosing how to grab and encode the screen on this PC...')
    failed = {}                # first error per grabber that failed its probe (for the fallback note)
    pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture, log=log,
                                  failed=failed)
    total = dict(sent=0, shown=0, sessions=0)
    tried = []
    probe_fn = getattr(args, 'health_probe', None)
    # each make_pause_frame may take up to 2 x 20 s with no log line; the launcher's keep-alive for the goggles'
    # watchdog stops after 45 s without main-loop progress, so mark progress before each (defect D, gate 5)
    beat = getattr(args, 'on_progress', None) or (lambda: None)
    if probe_fn is not None:
        args.health_monitor = HealthMonitor(probe_fn, log=log)
        beat()
        args.pause_frame = make_pause_frame(ffmpeg)
        if args.pause_frame is None:
            log('Could not make the pause picture; the picture will stop without a message when paused.')
        args.health_monitor.start()
    idle_min = getattr(args, 'idle_minutes', 0) or 0
    thumbs = None
    if idle_min > 0 and getattr(args, 'idle_watch', None) is None:
        args.idle_watch = IdleWatch(idle_min, log=log)
        beat()
        args.idle_frame = make_pause_frame(ffmpeg, text=IDLE_TEXT)
        beat()
        thumbs = KeyframeThumbs(ffmpeg, args.idle_watch.thumb, log=log).start()
        args.on_keyframe = thumbs.feed
    keep = KeepAwake(log=log).hold() if args.source != 'test' else None
    try:
        return _stream(args, ffmpeg, pipelines, failed, total, tried, log)
    finally:
        if keep is not None:
            keep.release()
        if thumbs is not None:
            thumbs.close()
            args.on_keyframe = None


def _stream(args, ffmpeg, pipelines, failed, total, tried, log):
    while True:
        upgrade = _stream_pipelines(args, ffmpeg, pipelines, failed, total, tried, log)
        if total.pop('done', False):
            return total
        if not upgrade:
            raise StreamError('could not get a picture into the goggles with any encoder (tried: %s)'
                              % (', '.join(tried) or 'none worked on this PC'))
        log('%s works again; switching back to it.' % CAPTURES[0])
        failed.clear()
        pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture,
                                      log=log, failed=failed)


def _stream_pipelines(args, ffmpeg, pipelines, failed, total, tried, log):
    """Run the pipelines in order; True when a better grabber works again (start over)."""
    for capture, encoder in pipelines:
        note = None if args.capture else fallback_note(capture, encoder, failed)
        better = None
        if note:
            log(note)
            better = BetterCapture(ffmpeg, args.source, args.display,
                                   [args.encoder] if args.encoder else ENCODERS).start()
        args.better_capture = better
        try:
            if _stream_one(args, ffmpeg, capture, encoder, total, tried, log):
                return True
            if total.get('done'):
                return False
        finally:
            if better is not None:
                better.close()
            args.better_capture = None
    return False


def _stream_one(args, ffmpeg, capture, encoder, total, tried, log):
    """Keep one grabber + encoder going; True = switch to the better grabber."""
    if True:
        fps, fps_note = normalize_fps(args.fps)
        if fps_note:
            log(fps_note)
        fps = fps or (SOFTWARE_FPS if encoder == 'libx264' else 100)
        tried.append('%s+%s' % (capture, encoder))
        log('Streaming with %s (%s), %d frames per second.' % (ENCODER_NAMES.get(encoder, encoder), capture, fps))
        quick_fails = 0
        while True:
            r = session(args, ffmpeg, capture, encoder, fps)
            total['sent'] += r['sent']
            total['shown'] += r['shown']
            total['sessions'] += 1
            if args.frames:
                total['done'] = True
                return False
            if r['reason'] == 'lost':
                raise GogglesLost('the goggles stopped answering (%s)' % (r['err'][:200] or 'connection closed'))
            if r['reason'] == 'restart' and r['err'] == 'better capture':
                return True
            if r['reason'] == 'restart':
                log(f"Restarting the screen capture ({r['err']}).")
                time.sleep(0.2)
                continue
            if r['reason'] == 'blind':
                log('The goggles received %d frames but showed none with this encoder - trying the next one.'
                    % r['sent'])
                for line in r['goggles_log'][-4:]:
                    log('  [goggles] ' + line)
                break
            # ffmpeg stopped by itself
            if r['shown'] >= 30:
                quick_fails = 0
                log('Screen capture stopped (%s). Starting it again...'
                    % ((r['err'].splitlines() or ['no message'])[-1][:160]))
            else:
                quick_fails += 1
                log('Capture ended after %d frames (%s).' % (r['sent'], r['err'][-300:] or 'no message'))
                if quick_fails >= 3:
                    break
            time.sleep(1.0)
    return False


def utf8_line_output():
    """Print any text (the goggles' log has arrows and such) and flush each line."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        except Exception:  # noqa: BLE001 - not a TextIOWrapper (embedded console, a tee, etc.)
            pass


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='Stream the PC screen into DJI Goggles 3 (Eyepiece).')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=ep.EP_PORT)
    p.add_argument('--source', choices=('desktop', 'test'), default='desktop')
    p.add_argument('--display', type=int, default=0, help='monitor index (ddagrab on Windows, avfoundation screen on macOS)')
    p.add_argument('--pan', action='store_true', help='Linux: head-track pans a 1920x1080 window over the whole screen')
    p.add_argument('--pan-ppd', type=float, default=38.0, help='screen pixels per degree of head turn (default 38)')
    p.add_argument('--pan-invert-yaw', action='store_true')
    p.add_argument('--pan-invert-pitch', action='store_true')
    p.add_argument('--region', default=None, help='Linux x11grab: grab only WxH+X+Y of the screen, e.g. 1920x1080+0+600')
    p.add_argument('--zoom', type=float, default=1.0,
                   help='zoom into the centre of the screen so it looks bigger in the goggles '
                        '(1 = whole screen, 1.5 = 1.5x, 2 = half the screen filling the view)')
    p.add_argument('--fps', type=int, default=0, choices=(0, 50, 60, 75, 90, 100, 120),
                   help='0 = automatic (100 on a graphics card encoder, 50 on the processor); '
                        'only 50 and 100 are used, 60/75/90/120 are mapped to the nearest')
    p.add_argument('--mbit', type=int, default=40,
                   help='stream bitrate in Mbit/s. On Linux with VAAPI (h264_vaapi) the stream uses constant '
                        'quality, not a fixed bitrate, so --mbit has no effect: the bitrate follows the screen '
                        'content. If the picture stutters or drops on a busy screen, raise SHRAMKO_VAAPI_QP '
                        '(default 22, range 0 to 51; higher means fewer bits and a softer picture)')
    p.add_argument('--x264-threads', type=int, default=1, dest='x264_threads',
                   help='processor encoder (x264) only. 1 = one slice per frame, which the goggles want. '
                        'More threads are faster on a weak processor but make x264 cut each frame into '
                        'as many slices as threads; the goggles may then show nothing or a broken picture')
    p.add_argument('--keyframe-seconds', type=int, default=1)
    p.add_argument('--frames', type=int, default=0, help='stop after N frames (testing)')
    p.add_argument('--headtrack', action='store_true', help='ask goggles for head pose')
    p.add_argument('--idle-minutes', type=float, default=10.0,
                   help='dim the picture after it has not changed for this many minutes (protects '
                        'the goggles\' OLED screens from a still picture; 0 disables)')
    p.add_argument('--opentrack-port', type=int, default=4242, help='0 disables')
    p.add_argument('--encoder', choices=ALL_ENCODERS, default=os.environ.get('SHRAMKO_ENCODER') or None,
                   help='force one encoder instead of trying them in order')
    p.add_argument('--capture', choices=ALL_CAPTURES, default=os.environ.get('SHRAMKO_CAPTURE') or None,
                   help='force one screen grabber')
    p.add_argument('--blind-seconds', type=float, default=10.0,
                   help='give up on an encoder when the goggles show nothing for this long')
    p.add_argument('--world', action='store_true',
                   help='fixed-in-space screen: the picture stays put as you turn your head (needs numpy and '
                        'opencv-python). In a terminal: m mirror / fixed, r recenter, + - size, ] [ curve')
    p.add_argument('--world-size', type=float, default=52.0, help='--world: screen width in degrees (default 52)')
    p.add_argument('--world-curve', type=float, default=0.1, help='--world: 0 flat .. 1 a cylinder around you (default 0.1)')
    p.add_argument('--world-predict-ms', type=float, default=25.0,
                   help='--world: draw the head pose this far ahead to hide the delay (default 25)')
    p.add_argument('--ffmpeg')
    p.add_argument('--quiet', action='store_true')
    args = p.parse_args(argv)
    args.world_screen = None
    if args.world:
        if args.pan:
            p.error('--world and --pan cannot be used together')
        try:
            import world_screen
        except ImportError:
            p.error('--world needs the Python packages numpy and opencv-python (pip install numpy opencv-python-headless)')
        args.world_screen = world_screen.WorldScreen(size=args.world_size, curve=args.world_curve,
                                                     predict_ms=args.world_predict_ms)
        if IS_MAC and args.encoder is None:
            # Head motion goes through the encoder. VideoToolbox via ffmpeg holds about 11 frames
            # (112 ms at 100 fps, 223 ms at 50, measured on an M1 Max); x264 at 100 fps about 18 ms.
            # The turning picture changes every pixel each frame: at 40 Mbit and one slice, ultrafast
            # lost thin low-contrast lines (they stuck to the view). Superfast in 6 slices at 80 Mbit:
            # +5 dB, half the line error, 134 fps encode (several slices decode fine on the goggles).
            args.encoder, args.fps = 'libx264', args.fps or 100
            args.x264_threads = 6 if args.x264_threads == 1 else args.x264_threads
            args.mbit = 80 if args.mbit == 40 else args.mbit
    if not IS_LINUX:
        for flag, used in (('--pan', args.pan), ('--region', args.region),
                           ('--encoder h264_vaapi', args.encoder == 'h264_vaapi'),
                           ('--capture x11grab', args.capture == 'x11grab')):
            if used:
                p.error('%s is only available on Linux' % flag)
    elif args.pan:
        try:
            import zmq  # noqa: F401
        except ImportError:
            p.error('--pan needs the Python package pyzmq (pip install pyzmq)')
    args.on_stats = print
    args.on_goggles_log = None if args.quiet else (lambda line: print('[goggles]', line))
    args.on_picture = lambda capture, encoder, fps, stats: print(
        'PICTURE IN GOGGLES: %d frames displayed (%s + %s, %d fps)' % (stats['shown'], capture, encoder, fps))
    return args


def main(argv=None):
    utf8_line_output()
    args = parse_args(argv)
    total = run(args)
    print('done: sent %d frames, goggles displayed %d' % (total['sent'], total['shown']))


if __name__ == '__main__':
    main()
