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
import dataclasses
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'orchestrator'))
import ep_protocol as ep  # noqa: E402
from annexb import AccessUnitSplitter, PtsClock, is_idr, strip_filler  # noqa: E402
from flvdemux import FlvDemuxer  # noqa: E402
import latency  # noqa: E402
from capture_base import ProbeContext  # noqa: E402
from capture_win import WindowsBackend  # noqa: E402
from vr360.backend import PIPE360, RENDER_CLOCK, Pipe360Backend, RenderPts  # noqa: E402  (contract 15)

FOV360_MIN, FOV360_MAX = 30.0, 110.0   # as vr360.player FOV_MIN/FOV_MAX (that module loads only with --play360)
PREDICT360_MAX_MS = 200
PREDICT360_DEFAULT_MS = 50.0           # --predict360-ms auto before the session has a measured latency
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


def _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads=1, preset='', vbv_frames=0):
    """Encoder settings the goggles' hardware decoder accepts.

    1 reference frame, no B-frames, real IDRs on a fixed period (the receiver waits for an IDR
    before decoding), an access unit delimiter before each picture, constant bitrate, low latency.

    `preset` is the plan's `encoder_preset[encoder]` (request 5): for h264_nvenc 'PRESET [TUNE]'
    ('p1 ull' latency, 'p4' quality; no tune keeps ull), for h264_qsv its words ('low_delay_brc' is
    always on; another word is the qsv -preset). '' = the defaults below. `vbv_frames` (plan) sizes the
    VBV buffer as vbv_frames x bitrate / fps; 0 = 2 frames.
    """
    bitrate = int(mbit * 1_000_000)
    vbv = max(bitrate * (int(vbv_frames) or 2) // fps, 200_000)
    period = fps * keyframe_s
    rate = ['-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv)]
    gop = ['-g', str(period), '-force_key_frames', 'expr:not(mod(n,%d))' % period]
    words = str(preset or '').split()
    if encoder == 'h264_nvenc':
        nv_preset = words[0] if words else 'p1'
        nv_tune = words[1] if len(words) > 1 else 'ull'
        return (['-c:v', 'h264_nvenc', '-preset', nv_preset, '-tune', nv_tune, '-rc', 'cbr', '-zerolatency', '1',
                 '-delay', '0', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced-idr', '1', '-aud', '1'] + gop)
    if encoder == 'h264_amf':
        return (['-c:v', 'h264_amf', '-usage', 'ultralowlatency', '-quality', 'speed', '-rc', 'cbr',
                 '-latency', '1', '-profile:v', 'high', '-level', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-header_spacing', str(period)] + gop)
    if encoder == 'h264_qsv':
        qsv_preset = next((w for w in words if w != 'low_delay_brc'), 'veryfast')
        return (['-c:v', 'h264_qsv', '-preset', qsv_preset, '-async_depth', '1', '-look_ahead', '0',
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


# Zero-copy scale chains after ddagrab (bgra D3D11 texture) per encoder, t2-a stage 3. Each one keeps
# the frame on the screen owner's GPU: no hwdownload anywhere before the encoder.
#  - Intel: vpp_qsv, not scale_qsv: vpp_qsv has async_depth (default 4 = up to 4 frames held inside the
#    VPP, the suspect of the recon's ~300 ms GPU-scale variant together with the hwdownload from the QSV
#    surface); scale_qsv has no such option. Measured on the test laptop (Intel owns the screen).
#  - NVIDIA and AMD: scale_d3d11 (FFmpeg 8+) straight into h264_nvenc / h264_amf, both take D3D11 nv12
#    frames. Not `hwmap=derive_device=cuda,scale_cuda`: FFmpeg 7.1 cannot derive CUDA from D3D11 at all
#    ("Failed to created derived device context: -40", ENOSYS, test laptop 2026-12-03). Built, not
#    measured (no NVIDIA- or AMD-owned screen here); on an ffmpeg without scale_d3d11 the probe fails
#    ("Filter not found") and the copy path is used.
GPU_SCALE = {
    'h264_qsv': 'hwmap=derive_device=qsv,format=qsv,vpp_qsv=%sw=%d:h=%d:format=nv12:async_depth=1',
    'h264_nvenc': 'scale_d3d11=%sw=%d:h=%d:format=nv12',
    'h264_amf': 'scale_d3d11=%sw=%d:h=%d:format=nv12',
}


# t2-a stage 4: the screen owner has no usable encoder (or the encoder is on the game's GPU): scale on the
# owner, download only the 1080p nv12 picture (3 MB instead of 15-20 MB) and encode on the other adapter.
OWNER_SCALE = {
    'intel': 'hwmap=derive_device=qsv,format=qsv,vpp_qsv=w=%d:h=%d:format=nv12:async_depth=1,hwdownload,format=nv12',
    'nvidia': 'scale_d3d11=w=%d:h=%d:format=nv12,hwdownload,format=nv12',
    'amd': 'scale_d3d11=w=%d:h=%d:format=nv12,hwdownload,format=nv12',
}


def gpu_scale_chain(encoder, zoom=1.0):
    """The GPU filter chain for `encoder`; zoom > 1 crops the centre on the GPU (vpp_qsv crop, else crop
    expressions are not available on the GPU filters, so zoom stays on the copy path)."""
    crop = ''
    if zoom > 1.0:
        if encoder != 'h264_qsv':
            raise ValueError('zoom is only available on the Intel GPU path')
        crop = 'cw=iw/%g:ch=ih/%g:' % (zoom, zoom)
    return GPU_SCALE[encoder] % (crop, WIDTH, HEIGHT)


def screen_is_16_9(w, h):
    """True when w x h fills 1920x1080 without bars (1% tolerance: 1366x768 counts)."""
    return w > 0 and h > 0 and abs(w * 9 - h * 16) <= h * 16 * 0.01


STAMPED_ENCODERS = ('h264_nvenc', 'libx264')     # FLV framing stamps the capture time (t2-a stage 5)
# Default framing: annexb. Stage 5d (G9 fake, test laptop, NVENC copy path, idle, 3 runs each): FLV with the
# wall-clock stamp gave A p95 131.7-133.8 ms against Annex-B 49.5-54.5 ms, so FLV stays opt-in (--framing flv).
DEFAULT_FRAMING = 'annexb'


def encoder_command(ffmpeg, source, fps, mbit, display, keyframe_s, frames=0,
                    encoder='h264_nvenc', capture='ddagrab', out='pipe:1', zoom=1.0, x264_threads=1,
                    region=None, pan_port=0, gpu_path=False, owner_scale='', framing='annexb', stamp_epoch=0,
                    encoder_preset='', vbv_frames=0, pipe_input=()):
    """Full ffmpeg command: grab the screen, fit it into 1920x1080, encode, write raw H.264.

    encoder_preset / vbv_frames: the plan's numbers for this encoder (see `_encoder_args`).

    framing='flv' (t2-a stage 5): write FLV instead (one tag = one access unit, read by
    flvdemux.FlvDemuxer), with `-copyts` and each picture stamped with the wall clock right after the
    grabber (`setpts=RTCTIME`, minus `stamp_epoch` whole seconds of Unix time), so the tag timestamp
    is the capture time (flvdemux.CaptureClock with the same epoch).

    gpu_path=True (ddagrab only): scale and encode on the GPU that owns the screen (see GPU_SCALE).
    owner_scale='intel'|'nvidia'|'amd' (ddagrab only): the screen's owner scales, only 1080p nv12 is
    downloaded and `encoder` (on another adapter, or libx264) encodes it (see OWNER_SCALE)."""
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
    flv = framing == 'flv'
    # wall-clock stamp as the first filter after the grabber (ms in the FLV tag); 7.1's ddagrab
    # rebases its own QPC frame time to 0 even with -copyts (measured 2026-12-03). Minus an epoch:
    # Only for the encoders it was measured with: h264_qsv fails to open after setpts ("Current frame rate
    # is unsupported": setpts clears the link's frame rate); AMF, VAAPI and VideoToolbox are not tried.
    # Without the stamp the FLV tag time starts at 0 and CaptureClock falls back to its spawn anchor.
    stamp = ('setpts=(RTCTIME-%d000000)/(TB*1000000),' % stamp_epoch
             if flv and encoder in STAMPED_ENCODERS else '')
    cmd =[ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error'] + (['-copyts'] if flv else [])
    extra = []
    # D3D11 device of the monitor's adapter (DdaOutput from resolve_monitor): it must come before the
    # ddagrab graph; with `-f lavfi -i ddagrab` ffmpeg ignores -filter_hw_device (request 2)
    dda_device = list(getattr(display, 'device_args', None) or ())
    if capture == PIPE360 and pipe_input:
        # contract 15: the 360 player writes NV12 1920x1080 frames on stdin; no grabber, no fit, no stamp.
        # --world with FLV: stamp the wall clock on arrival, so the reader judges each picture's real age
        cmd += list(pipe_input) + (['-vf', stamp.rstrip(',')] if stamp else [])
    elif source == 'test':
        cmd += ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=%dx%d:rate=%d' % (WIDTH, HEIGHT, fps),
                '-vf', stamp + 'format=nv12' + upload]
    elif capture == PIPE360:
        raise ValueError('pipe360 needs the input arguments of the 360 player')
    elif capture == 'avfoundation':
        # macOS screen grab. Needs Screen Recording permission for Terminal (System Settings >
        # Privacy & Security > Screen Recording). `display` picks the screen: 0 = main display.
        cmd += ['-f', 'avfoundation', '-capture_cursor', '1', '-framerate', str(fps),
                '-pixel_format', 'nv12', '-i', 'Capture screen %d:none' % display, '-vf', stamp + fit]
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
        cmd += ['-f', 'x11grab', '-draw_mouse', '1', '-framerate', str(fps)] + grab + ['-i', src, '-vf', stamp + fit]
    elif capture == 'gdigrab':
        cmd += ['-f', 'gdigrab', '-framerate', str(fps), '-draw_mouse', '1', '-i', 'desktop', '-vf', stamp + fit]
    elif gpu_path and encoder in GPU_SCALE and (zoom <= 1.0 or encoder == 'h264_qsv'):
        # t2-a stage 3, zero-copy on the adapter that owns the screen: the grabbed D3D11 texture is
        # scaled to 1080p nv12 and encoded on the same GPU, nothing is downloaded. Only offered when
        # probe_gpu_path() opened it (owner of the screen = encoder's vendor) and the screen is 16:9
        # (the GPU filters of this ffmpeg have no pad, and a CPU pad would bring the download back).
        cmd += dda_device + ['-filter_complex', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%s%s[v]'
                             % (display, fps, stamp, gpu_scale_chain(encoder, zoom)), '-map', '[v]']
        if encoder == 'h264_qsv':
            # VDEnc (fixed-function encoder): G9 fake A p50/p95 43/56 ms against 54-57/67-157 ms without
            # it (test laptop). Only here: an old iGPU without VDEnc fails this probe and keeps the copy path.
            extra = ['-low_power', '1']
    elif owner_scale in OWNER_SCALE and zoom <= 1.0:
        # t2-a stage 4: scale on the owner's GPU BEFORE hwdownload (the only copy is 1080p nv12). Same single
        # source-filter graph as the copy path. 16:9 screens only (no pad on the GPU): probe_owner_scale.
        cmd += dda_device + ['-filter_complex', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%s%s[v]'
                             % (display, fps, stamp, OWNER_SCALE[owner_scale] % (WIDTH, HEIGHT)), '-map', '[v]']
    else:
        # ddagrab as the source filter of ONE -filter_complex graph, never `-f lavfi -i ddagrab`: the
        # lavfi input is a demuxer, and its demux->decode->filter queues filled up whenever hwdownload +
        # CPU scale was slower than the grabber (t2-a stage 2, latprobe fake: 1.3.2 command A p95
        # 409-417 ms). In one graph the encoder pulls each frame, so the grabber can never run ahead
        # of the filter: it skips desktop frames instead of queueing them (A p95 60-72 ms). Default
        # filter threads: `-filter_complex_threads 1` made the CPU scale single-threaded (57 instead
        # of 69 frames/s, A p95 91-105 ms).
        cmd += dda_device + ['-filter_complex',
                             'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%shwdownload,format=bgra,%s[v]'
                             % (display, fps, stamp, fit), '-map', '[v]']
    # vfr, not cfr: when capture falls behind (GPU load) cfr inserted duplicates for the
    # missed time and the encoder drained that backlog later (35 s lag in the recon). The grabber
    # already runs at the target rate, so each captured picture is sent once (no -r: ffmpeg
    # refuses -r here; the input's rate sets the encoder's). Not passthrough: ddagrab's
    # microsecond timestamps collide in the encoder's 1/fps time base, and passthrough then
    # printed ~2.3 KB/s of "non monotonically increasing dts" errors (train-1 D1); vfr drops the
    # colliding picture instead, without a message.
    cmd += ['-fps_mode', 'vfr', '-an'] + _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads,
                                                       preset=encoder_preset, vbv_frames=vbv_frames)
    cmd += extra
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    if out == 'null':
        return cmd + ['-f', 'null', '-']
    if flv:
        return cmd + ['-f', 'flv', '-flvflags', 'no_duration_filesize', out]
    return cmd + ['-f', 'h264', out]


def probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=False):
    """Encode a few real frames with this grabber + encoder. Returns (ok, last error lines)."""
    if gpu_path:
        return probe_gpu_path(ffmpeg, encoder, fps, display)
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


_DXGI_SIZE = re.compile(r'Opened dxgi output \d+ with dimensions (\d+)x(\d+)')


def probe_gpu_path(ffmpeg, encoder, fps, display):
    """Encode a few frames on the zero-copy path. Returns (ok, why not).

    Opens only when the encoder's GPU owns the screen (ddagrab's D3D11 device is the owner's; mapping it
    to another vendor's encoder fails within a second) and the screen is 16:9 (no GPU pad)."""
    cmd = encoder_command(ffmpeg, 'desktop', fps, 20, display, 1, frames=6, encoder=encoder, capture='ddagrab',
                          out='null', gpu_path=True)
    cmd[cmd.index('-loglevel') + 1] = 'verbose'          # for ddagrab's "Opened dxgi output N with dimensions"
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace')
    size = _DXGI_SIZE.search(err)
    if size and not screen_is_16_9(int(size.group(1)), int(size.group(2))):
        return False, 'screen %sx%s is not 16:9 (no letterbox on the GPU yet)' % size.groups()
    if r.returncode != 0:
        return False, ' | '.join(error_lines('\n'.join(ln for ln in err.splitlines()
                                                      if 'error' in ln.lower() or 'fail' in ln.lower())))
    return True, ''


def probe_owner_scale(ffmpeg, encoder, owner, fps, display):
    """Encode a few frames with the owner-scale path. Returns (ok, why not); 16:9 screens only."""
    cmd = encoder_command(ffmpeg, 'desktop', fps, 20, display, 1, frames=6, encoder=encoder, capture='ddagrab',
                          out='null', owner_scale=owner)
    cmd[cmd.index('-loglevel') + 1] = 'verbose'
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace')
    size = _DXGI_SIZE.search(err)
    if size and not screen_is_16_9(int(size.group(1)), int(size.group(2))):
        return False, 'screen %sx%s is not 16:9 (no letterbox on the GPU yet)' % size.groups()
    if r.returncode != 0:
        return False, ' | '.join(error_lines(chr(10).join(ln for ln in err.splitlines()
                                                      if 'error' in ln.lower() or 'fail' in ln.lower())))
    return True, ''


probe.gpu_path_capable = True     # a stand-in probe (tests) without this mark is never asked for the GPU path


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


def _default_backend():
    """The capture backend of this platform; None on macOS and Linux (their code stays below, as on the base)."""
    return None if (IS_MAC or IS_LINUX) else WindowsBackend()


def _context(source, display, probe_fn, encoders, want_encoder, want_capture, log, failed, gpu_paths,
             check_adapters=True):
    ctx = ProbeContext(source, display, probe_fn, CAPTURES, encoders, want_encoder, want_capture, log, failed,
                       encoder_possible=lambda e: encoder_possible(e, _adapter_names()),
                       gpu_capable=getattr(probe, 'gpu_path_capable', False), gpu_encoders=tuple(GPU_SCALE),
                       software_fps=SOFTWARE_FPS, check_adapters=check_adapters, try_gpu=gpu_paths is not None)
    ctx.vendors = ENCODER_VENDOR
    return ctx


def working_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print, failed=None,
                      gpu_paths=None, backend=None):
    """Yield (capture, encoder) pairs, best first: the walk of `CaptureBackend.candidates` (t2-a stage 6).

    macOS and Linux have no backend yet and walk their own list (`_legacy_pipelines`, as on the base)."""
    backend = backend or _default_backend()
    if backend is None:
        yield from _legacy_pipelines(ffmpeg, source, display, want_encoder, want_capture, log, failed, gpu_paths)
        return

    def probe_fn(capture, encoder, fps, gpu_path):
        if gpu_path:
            return probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=True)
        return probe(ffmpeg, source, capture, encoder, fps, display)
    if gpu_paths is not None:
        for e in GPU_SCALE:
            gpu_paths.discard(e)
    ctx = _context(source, display, probe_fn, ENCODERS, want_encoder, want_capture, log, failed, gpu_paths)
    for p in backend.candidates(ctx):
        if gpu_paths is not None and p.gpu_path:
            gpu_paths.add(p.encoder)
        yield p.capture, p.encoder


def _legacy_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print, failed=None,
                      gpu_paths=None):
    """Yield (capture, encoder) pairs that really produce frames on this PC, best first.

    `failed` (dict or None) gets the first probe error of each grabber that failed.
    `gpu_paths` (set or None): for ddagrab, the zero-copy path of each GPU encoder is probed first and the
    encoders whose path opened are added (the session then builds the command with gpu_path=True)."""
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
            if (gpu_paths is not None and capture == 'ddagrab' and source != 'test' and encoder in GPU_SCALE
                    and getattr(probe, 'gpu_path_capable', False)):
                gpu_paths.discard(encoder)
                ok, err = probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=True)
                log('  try %-8s + %-10s on the screen\'s GPU (no copy): %s'
                    % (capture, encoder, 'ok' if ok else 'no (%s)' % (err[:160] or 'failed')))
                if ok:
                    gpu_paths.add(encoder)
                    found = True
                    yield capture, encoder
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

    def __init__(self, ffmpeg, source, display, encoders, probe_fn=None, every_s=None, backend=None):
        self.backend = backend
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
            backend = self.backend or _default_backend()
            if backend is None:
                for encoder in self.encoders:
                    fps = SOFTWARE_FPS if encoder == 'libx264' else 100
                    ok, _err = self.probe_fn(ffmpeg, source, CAPTURES[0], encoder, fps, display)
                    if ok:
                        self.found = (CAPTURES[0], encoder)
                        self.ready.set()
                        return
                continue
            ctx = _context(source, display,
                           lambda capture, encoder, fps, gpu: self.probe_fn(ffmpeg, source, capture, encoder, fps,
                                                                            display),
                           self.encoders, None, CAPTURES[0], lambda m: None, None, None, check_adapters=False)
            for p in backend.candidates(ctx):
                self.found = (p.capture, p.encoder)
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
IDR_CAP_BYTES = 1 << 20    # goggles limit: an AU above 1 MiB is never sent (R22)
STEP_DOWN = 0.9            # bitrate factor after an AU over the cap (sender's own step without autotune)
PING_S = 1.0               # EP_PING period (contract 10): PONGs feed latency.ClockFit
PLAN_CHECK_S = 1.0         # how often the session asks the plan (contract 8) whether to step down
LAT_KEYS = ('lat_b_p95_ms', 'lat_c_p95_ms', 'lat_total_p95_ms', 'clock_rtt_min_ms')


def perf_us():
    """PC time for EP_PING, PONG arrival and send times: the perf_counter clock of pts (contract 7)."""
    return time.perf_counter_ns() // 1000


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


CLOCK_WINDOW_MS = 5000      # a first tag older than this (or in the future) is not on that clock
CALIB_AUS = 32              # pictures whose median grab -> read time becomes the pipeline floor
FLOOR_CAP_S = 0.050         # the floor never exceeds this: older pictures always count as late


class CaptureClock:
    """Capture time of each FLV tag on the perf_counter clock, and its age.

    Modes, chosen once at the first tag and logged once by the caller (`mode`):
    - 'wall': the command stamps each picture with `setpts=RTCTIME` right after the grabber
      (wall clock, ms); converted with the wall - perf_counter offset sampled at every tag.
    - 'qpc': the tag timestamp already is perf_counter (DXGI frame time kept by -copyts). FFmpeg 7.1's
      ddagrab rebases to 0, so this only applies if a build keeps the QPC time.
    - 'spawn': neither matched: perf_counter right before ffmpeg was spawned + (ts - first ts). It can
      only over-state the age (startup counted), never under-state it. `trusted` is False: that age
      includes the startup for the whole run, so the sender does not drop pictures by it.
    """

    def __init__(self, spawn_perf=None, perf=time.perf_counter, wall=time.time, epoch=None):
        """epoch: the Unix second the command's wall-clock stamp counts from; None = not stamped."""
        self.perf, self.wall, self.epoch = perf, wall, epoch
        self.spawn = perf() if spawn_perf is None else spawn_perf
        self.mode = None
        self.first_ts = None
        self.calib = []
        self.floor = FLOOR_CAP_S

    @staticmethod
    def _age_ms(now_ms, ts):
        """now - ts on a 32-bit millisecond clock (FLV wraps every 49.7 days); negative = future."""
        d = (int(now_ms) - ts) & 0xFFFFFFFF
        return d - (1 << 32) if d >= 1 << 31 else d

    TRUSTED_MODES = ('wall', 'qpc')

    @property
    def trusted(self):
        return self.mode in self.TRUSTED_MODES

    def capture(self, ts):
        """Tag timestamp (ms) -> (capture time in perf_counter seconds, age in seconds, >= 0)."""
        now = self.perf()
        wall_ms = (self.wall() - (self.epoch or 0)) * 1000.0
        if self.mode is None:
            self.first_ts = ts
            if self.epoch is not None and 0 <= self._age_ms(wall_ms, ts) <= CLOCK_WINDOW_MS:
                self.mode = 'wall'
            elif 0 <= self._age_ms(now * 1000.0, ts) <= CLOCK_WINDOW_MS:
                self.mode = 'qpc'
            else:
                self.mode = 'spawn'
        if self.mode == 'wall':
            age = self._age_ms(wall_ms, ts) / 1000.0
        elif self.mode == 'qpc':
            age = self._age_ms(now * 1000.0, ts) / 1000.0
        else:
            age = now - (self.spawn + ((ts - self.first_ts) & 0xFFFFFFFF) / 1000.0)
        age = max(age, 0.0)
        if self.trusted and len(self.calib) < CALIB_AUS:
            self.calib.append(age)
            if len(self.calib) == CALIB_AUS:
                self.floor = min(FLOOR_CAP_S, sorted(self.calib)[CALIB_AUS // 2])
        return now - age, age

    def queue_age(self, age):
        """Age the drop-old queue judges: capture age minus the pipeline's own grab -> read time.

        Measured on the test laptop (2026-12-03, 400 frames each, 100 fps): grab -> read 11 ms p50,
        19 ms p95, 27 ms max (NVENC and x264); the queue allows 2 periods (20 ms), so the raw age
        dropped 52-65 % of all pictures. The floor is the median of the first CALIB_AUS ages, capped
        at FLOOR_CAP_S (FLOOR_CAP_S itself until then), and then fixed: a later slow drain inside
        ffmpeg raises the age above it and the queue drops those pictures (the train-1 gap); a
        first picture that waited 300 ms still counts 250 ms old (never a first-AU anchor)."""
        return max(age - self.floor, 0.0)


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


def encoder_reader(stdout, fq, guard, stats, pts_clock, clock=time.monotonic, on_key=None, capture_clock=None,
                   log=None):
    """Thread: split the encoder output into AUs, strip filler, stamp pts, queue them.
    ``on_key(au)`` gets every keyframe (the idle dim's picture check).

    The framing is read from the stream: FLV (starts with b'FLV', t2-a stage 5) gives one AU per tag
    the moment its last byte is read, with its capture time (``capture_clock``, a
    flvdemux.CaptureClock): that time is the pts and sets the AU's age in ``fq``, so a picture that
    sat in ffmpeg is old even when the queue is empty. Anything else is raw Annex-B (``--framing
    annexb``): split at the next AUD, pts and age from the read time, as before."""
    state = {'demux': None, 'head': b'', 'over_cap': False}
    skip = getattr(pts_clock, 'skip', None)    # RenderPts: a dropped AU still used its frame (t5a-s5 m2)

    def queue(units):
        for item in units:
            au, ts = (item[0], item[2]) if isinstance(item, tuple) else (item, None)
            now = clock()
            key = is_idr(au)
            au, cut = strip_filler(au)
            stats['filler_bytes'] += cut
            if guard.count(now):
                fq.pileup = True
            # send-side IDR cap (R22): the goggles take at most 1 MiB per AU. An AU above it never
            # leaves; the pictures after it reference it, so they go too, up to the next IDR that fits.
            if len(au) > IDR_CAP_BYTES:
                state['over_cap'] = True
                stats['idr_over_cap'] = stats.get('idr_over_cap', 0) + 1
                stats['idr_over_cap_bytes'] = len(au)
                stats['step_down'] = True
                if skip is not None:
                    skip()
                continue
            if state['over_cap']:
                if not key:
                    stats['cap_dropped'] = stats.get('cap_dropped', 0) + 1
                    if skip is not None:
                        skip()
                    continue
                state['over_cap'] = False
            if key and on_key is not None:
                on_key(au)
            if ts is None:
                fq.put((au, pts_clock.next()), key, now)
                continue
            first = capture_clock.mode is None
            t_cap, age = capture_clock.capture(ts)
            if first:
                stats['capture_clock'] = capture_clock.mode
                if log is not None:
                    log('Frame age: capture clock %s%s.' % (capture_clock.mode, '' if capture_clock.trusted else
                        ' (startup included, so the age only shows in pts; stale frames are judged by read time)'))
            stats['au_age_ms'] = round(age * 1000.0, 1)
            # the queue's own clock may differ from perf_counter: carry the age over, not the time
            fq.put((au, pts_clock.at(t_cap * 1e6)), key,
                   now - capture_clock.queue_age(age) if capture_clock.trusted else now)

    def split(chunk):
        if state['demux'] is None:
            state['head'] += chunk
            if len(state['head']) < 3:
                return []
            chunk, state['head'] = state['head'], b''
            if chunk[:3] == b'FLV':
                state['demux'] = FlvDemuxer()
            else:
                state['demux'] = AccessUnitSplitter()
        d = state['demux']
        return d.feed_timed(chunk) if isinstance(d, FlvDemuxer) else d.feed(chunk)

    if capture_clock is None:
        capture_clock = CaptureClock()
    try:
        while True:
            chunk = stdout.read(1 << 16)
            if not chunk:
                break
            queue(split(chunk))
        if isinstance(state['demux'], AccessUnitSplitter):
            queue(state['demux'].flush())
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
        t_recv = perf_us()
        join, lock = stats.get('latency'), stats.get('lat_lock')
        for mtype, _flags, payload in rd.feed(data):
            if mtype == ep.EP_PONG and join is not None:
                pong = ep.parse_pong(payload)
                with lock:
                    join.pong(pong['t_pc_us'], pong['t_dev_us'], t_recv)
                if stats.get('recorder') is not None:
                    stats['recorder'].pong(pong['t_pc_us'], pong['t_dev_us'], t_recv)
                continue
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
                if join is not None:
                    with lock:
                        join.frame(fr)
                if stats.get('recorder') is not None:
                    stats['recorder'].frame(fr, t_recv)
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


def tune_kwargs(autotune, args):
    """Extra `autotune.Options` fields from the contract 9 flags (only ones this Options has)."""
    fields = getattr(autotune.Options, '__dataclass_fields__', None)
    out = {}
    if getattr(args, 'tune_full', False) and (fields is None or 'tune_full' in fields):
        out['tune_full'] = True
    return out


def load_plan(args, log=print, ffmpeg=None, analysis=None):
    """Contract 8: ask `autotune.plan(analysis, options, ffmpeg=...)` when autotune provides it.

    `ffmpeg` is the path the sender resolved (the tuning cache key names that file, request 4);
    `fps` goes as None when `--fps` was not given, so the preset's "50 when short" rule and the fps
    saved in settings.json apply. Returns the plan or None (autotune missing, without `plan`, or
    raising: one log line, the default order of `working_pipelines` and the sender's own numbers stay)."""
    try:
        import autotune
    except ImportError:
        return None
    if not (hasattr(autotune, 'plan') and hasattr(autotune, 'analyse')):
        return None
    try:
        options = autotune.Options(preset=getattr(args, 'preset', None), monitor=getattr(args, 'monitor', None),
                                   fps=getattr(args, 'fps', None) or None, encoder=getattr(args, 'encoder', None),
                                   capture=getattr(args, 'capture', None), **tune_kwargs(autotune, args))
        if analysis is None:
            analysis = autotune.analyse()
        kw = {'ffmpeg': ffmpeg} if ffmpeg else {}
        plan = autotune.plan(analysis, options, **kw)
    except Exception as e:  # autotune must never stop the picture
        log('Automatic tuning failed (%s: %s); using the default order.' % (type(e).__name__, str(e)[:160]))
        return None
    for line in getattr(plan, 'messages', None) or ():
        log(line)
    return plan


def apply_plan(args, plan, fps, user_fps=0):
    """Take the plan's encoder numbers into `args`; returns the frame rate to stream at.

    `user_fps` is the user's `--fps` at the start (0 = not given): a given one wins over the start plan's
    (request 4). A step-down passes none: its lower fps applies even under `--fps`. `fps` is the
    fallback when the plan has no fps."""
    if user_fps:
        runs = normalize_fps(int(user_fps))[0]        # what _stream_one will really stream
        # t2-w r1 m3: the step policy judges the fps that really runs, so the plan carries the user's fps
        # (before its StepPolicy exists: `Plan._policy` is made from `plan.fps` on the first step)
        if getattr(plan, 'fps', None) not in (None, runs) and dataclasses.is_dataclass(plan) \
                and getattr(plan, 'policy', None) is None:
            plan = dataclasses.replace(plan, fps=runs)
    args.plan = plan
    if getattr(plan, 'mbit', None):
        args.mbit = plan.mbit
    if getattr(plan, 'keyframe_s', None):
        args.keyframe_seconds = plan.keyframe_s
    if user_fps:
        return int(user_fps)
    return int(getattr(plan, 'fps', None) or fps)


def plan_encoder_numbers(plan, encoder):
    """(`plan.encoder_preset[encoder]` or '', `plan.vbv_frames` or 0) of a plan, (``, 0) without one."""
    presets = getattr(plan, 'encoder_preset', None)
    preset = presets.get(encoder, '') if isinstance(presets, dict) else ''
    try:
        vbv = int(getattr(plan, 'vbv_frames', 0) or 0)
    except (TypeError, ValueError):
        vbv = 0
    return str(preset or ''), max(vbv, 0)


def ask_step_down(plan, stats, log):
    """`plan.step_down(stats)` -> a new plan or None; an autotune error is logged and means no step."""
    step = getattr(plan, 'step_down', None)
    if step is None:
        return None
    try:
        return step(stats)
    except Exception as e:
        log('autotune step-down failed (%s: %s); keeping the current numbers' % (type(e).__name__, str(e)[:160]))
        return None


def ask_step_up(plan, stats, log, user_fps=0):
    """`plan.step_up(stats)` -> a new plan or None (request 6). An explicit `--fps` (`user_fps`) is a
    ceiling: a step up to a higher fps than the user's is not taken. An autotune error = no step."""
    step = getattr(plan, 'step_up', None)
    if step is None:
        return None
    try:
        new = step(stats)
    except Exception as e:
        log('autotune step-up failed (%s: %s); keeping the current numbers' % (type(e).__name__, str(e)[:160]))
        return None
    if new is not None and user_fps and int(getattr(new, 'fps', 0) or 0) > int(user_fps):
        return None
    return new


def _field(x, *names):
    for n in names:
        v = x.get(n) if isinstance(x, dict) else getattr(x, n, None)
        if v is not None:
            return v
    return None


class DdaOutput(int):
    """A ddagrab output_idx that also carries the ffmpeg args of its D3D11 device (lane t2-w, request 2).

    `int` on purpose: the display number travels through `working_pipelines`, the probes, `BetterCapture`
    and `capture_win` unchanged, and `encoder_command` puts `device_args` before the ddagrab graph.
    A monitor on DXGI adapter 1 has output_idx 0 *of that adapter*; without the device ffmpeg grabs
    output 0 of adapter 0 instead."""

    def __new__(cls, output_idx, device_args=()):
        obj = super().__new__(cls, int(output_idx))
        obj.device_args = list(device_args or ())
        return obj


def _autotune_monitor(text, analysis, autotune, log):
    """`autotune.resolve_monitor` -> DdaOutput; None when autotune has no monitor list (other OS, no DXGI).

    An unknown NAME/N prints autotune's message with the monitor list and exits with code 2 before any
    probe or connection (request 1)."""
    if not (analysis or {}).get('monitors'):
        return None
    try:
        m = autotune.resolve_monitor(analysis, text)
    except autotune.MonitorNotFound as e:
        log(str(e))
        raise SystemExit(2) from None
    if text is not None and m.get('hint'):
        log(m['hint'])
    t = autotune.ddagrab_target(m)
    return DdaOutput(t['output_idx'], t['device_args'])


def resolve_monitor(args, log=print, analyse=None, analysis=None):
    """`--monitor N|NAME` (contract 9) -> the display to capture (ddagrab output_idx, 0-based, as DdaOutput
    when autotune resolved it).

    With autotune and a monitor list (Windows): `autotune.resolve_monitor` decides (index of
    `--list-monitors`, device name `\\\\.\\DISPLAY2` or `DISPLAY2`, label, monitor name); without
    `--monitor` the primary monitor, not output 0; an unknown name exits 2 with the list. The ddagrab
    index is `ddagrab_target(m)['output_idx']` (per adapter), not the monitor's flat index.
    Without autotune or its list: a number is the index itself; a name is matched in `analyse()`'s
    list if there is one, else `args.display` stays and one line says so."""
    m = getattr(args, 'monitor', None)
    display = getattr(args, 'display', 0)
    text = None if m is None or str(m).strip() == '' else str(m).strip()
    if text is None and getattr(args, 'display_given', False):
        return int(display)             # t2-w r1 m4: the sender's own --display N, as before autotune
    try:
        import autotune
        if not hasattr(autotune, 'resolve_monitor'):
            autotune = None
    except ImportError:
        autotune = None
    failed = False
    if autotune is not None and getattr(args, 'source', 'desktop') != 'test':
        if analysis is None:
            try:
                analysis = (analyse or autotune.analyse)()
            except Exception:  # autotune must never stop the picture: the old lookup below says what it streams
                analysis, failed = None, True
        if isinstance(analysis, dict):
            got = _autotune_monitor(text, analysis, autotune, log)
            if got is not None:
                return got
    if text is None:
        return display
    if text.isdigit():
        return int(text)
    monitors = None
    try:
        if failed:
            raise RuntimeError('monitor list failed above')
        if analysis is None:
            if analyse is None:
                import autotune
                analyse = autotune.analyse
            analysis = analyse()
        monitors = _field(analysis, 'monitors')
    except Exception:  # autotune missing or failing: the line below says which screen is streamed
        monitors = None
    for pos, mon in enumerate(monitors or ()):
        name = _field(mon, 'name', 'device', 'id')
        if name is not None and str(name).strip().lower() == text.lower():
            idx = _field(mon, 'index', 'monitor', 'output_idx')
            return int(idx) if isinstance(idx, int) else pos
    log('Monitor %r not found%s; streaming display %d instead.'
        % (text, '' if monitors else ' (no monitor list from autotune)', display))
    return display


def plan_display(args, capture, encoder):
    """Display for one session: `--monitor` wins; else `Pipeline.monitor` of the plan pipeline that runs.

    A display resolved by autotune (DdaOutput, with its adapter's device) is the plan's monitor already;
    it is kept so the device args reach the command."""
    if isinstance(getattr(args, 'display', None), DdaOutput):
        return args.display
    if getattr(args, 'monitor', None) is None and not getattr(args, 'display_given', False):
        for p in getattr(getattr(args, 'plan', None), 'pipelines', None) or ():
            if (getattr(p, 'capture', None), getattr(p, 'encoder', None)) == (capture, encoder):
                mon = getattr(p, 'monitor', None)
                if isinstance(mon, int) and not isinstance(mon, bool):
                    return mon
                break
    return args.display


def plan_order(pairs, plan):
    """Yield the working (capture, encoder) pairs in the plan's order, probing lazily.

    Pairs the plan names come first in its order (a plan pair that does not work is skipped); the rest
    follow in the default order."""
    wanted = [(p.capture, p.encoder) for p in (getattr(plan, 'pipelines', None) or ())]
    if not wanted:
        yield from pairs
        return
    it = iter(pairs)
    seen = []
    done = set()
    for w in wanted:
        if w in done:
            continue
        while w not in seen:
            nxt = next(it, None)
            if nxt is None:
                break
            seen.append(nxt)
        if w in seen:
            done.add(w)
            yield w
    for p in seen:
        if p not in done:
            yield p
    for p in it:
        if p not in done:
            yield p


def predict360_ms(args, stats):
    """Contract 15: `--predict360-ms` as a number, or for 'auto' the session's measured `lat_total_p95_ms`
    (contract 10) when present, else 50 ms."""
    value = getattr(args, 'predict360_ms', 'auto')
    if value != 'auto':
        return float(value)
    measured = stats.get('lat_total_p95_ms')
    return float(measured) if measured else PREDICT360_DEFAULT_MS


def player360_keys():
    """The player's keys (pause, seek, recentre, quit) only from a real Windows console."""
    stdin = sys.stdin
    return os.name == 'nt' and stdin is not None and stdin.isatty()


PLAYER360_STOPPED = '360 player stopped'   # session err when the player died; _stream_one counts them
PLAYER360_MAX_DEATHS = 3                   # review t5a-s5 m6: player deaths in a row before the run ends
PLAYER360_GOOD_RUN_S = 30.0                # review t5a-s6 m2: a stop after this long with pictures starts the count again


def new_player360(args, fps, stats, ffmpeg=None):
    """Contract 15: the 360 player for one encoder. The head pose comes from `stats` (set by reader_loop);
    `args.player360_factory` (tests) replaces `vr360.player.Player360`. The file's probe is kept in
    `args.play360_info`, so a restart does not probe again."""
    factory = getattr(args, 'player360_factory', None)
    if factory is None:
        from vr360.player import Player360 as factory

    def pose_fn():
        return stats.get('pose'), stats.get('pose_t')
    player = factory(args.play360, fps=fps, fov=args.fov360, predict_ms=predict360_ms(args, stats),
                     pose_fn=pose_fn, log=print, ffmpeg=ffmpeg,
                     info=getattr(args, 'play360_info', None))
    args.play360_info = player.info
    return player


def new_world_source(args, fps, stats, ffmpeg):
    """--world: the fixed-in-space screen is the frame source (contract 15, like the 360 player). It grabs the
    screen itself (`args.capture`, else this system's first grabber) and draws it from the head pose."""
    import world_screen
    world_screen.start_keys(args.world_screen, args.on_stats)
    grab = world_screen.grab_command(ffmpeg, args.source, args.capture or CAPTURES[0], args.display, fps)
    return world_screen.WorldSource(args.world_screen, grab, fps, lambda: stats.get('pose'), log=args.on_stats,
                                    creationflags=NO_WINDOW)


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
    # FLV capture stamps count ms from this Unix second; 100000 s back keeps them far from a 0-based
    # tag time (no stamp) and inside the 32-bit FLV millisecond field
    epoch = int(time.time()) - 100000
    display = plan_display(args, capture, encoder)

    play360 = capture == PIPE360
    world = play360 and getattr(args, 'world_screen', None) is not None    # --world rides the same path
    holder = {'player': None}            # contract 15: the 360 player of the running encoder

    def command(fps, pipe_input=()):
        # the current plan (a step changes it) gives this encoder's preset and the VBV size (request 5)
        preset, vbv_frames = plan_encoder_numbers(getattr(args, 'plan', None), encoder)
        cmd = encoder_command(ffmpeg, args.source, fps, args.mbit, display, args.keyframe_seconds,
                               encoder_preset=preset, vbv_frames=vbv_frames,
                               frames=args.frames, encoder=encoder, capture=capture,
                               zoom=getattr(args, 'zoom', 1.0),
                               x264_threads=getattr(args, 'x264_threads', 1),
                               region=getattr(args, 'region', None), pan_port=pan_port,
                               gpu_path=capture == 'ddagrab' and encoder in (getattr(args, 'gpu_paths', None) or ()),
                               framing='annexb' if play360 and not world else getattr(args, 'framing', None) or DEFAULT_FRAMING,
                               stamp_epoch=epoch, pipe_input=pipe_input)
        if world and encoder == 'libx264' and getattr(args, 'x264_threads', 1) > 1:
            cmd[cmd.index('ultrafast')] = 'superfast'   # --world: sliced threads leave time for it (see parse_args)
        return cmd

    def start_pipeline(fps):
        """Spawn ffmpeg and its stderr drain, queue and reader; returns (proc, err_tail, fq)."""
        try:
            player = ((new_world_source if world else new_player360)(args, fps, stats, ffmpeg)
                      if play360 else None)
        except Exception as e:     # decode.Refused (not a 360 video) or a broken file: one line
            raise StreamError(str(e).splitlines()[0] if str(e) else repr(e)) from e
        cmd = command(fps, player.input_args() if player is not None else ())
        capture_clock = CaptureClock(epoch=epoch if encoder in STAMPED_ENCODERS else None)    # spawn anchor: perf_counter right before ffmpeg starts
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                             stdin=subprocess.PIPE if player is not None else None, creationflags=NO_WINDOW)
        # ffmpeg blocks when nobody reads its stderr and the 4 KB pipe fills (train-1 D1)
        tail = StderrTail(p.stderr)
        tail.start()
        pts = PtsClock()
        if player is not None:
            try:
                player.start(p.stdin, keys=player360_keys(), pos_s=getattr(args, 'play360_pos', 0.0))
            except Exception as e:
                p.kill()
                tail.join(1.0)
                raise StreamError(str(e).splitlines()[0] if str(e) else repr(e)) from e
            holder['player'] = player
            pts = RenderPts(player, pts)              # pts = the moment the view was rendered (contract 7)
            stats['capture_clock'] = RENDER_CLOCK
        stats['render_pts'] = pts if player is not None else None
        q = FreshQueue(fps, args.keyframe_seconds)
        threading.Thread(target=encoder_reader,
                         args=(p.stdout, q, PileUpGuard(), stats, pts),
                         kwargs={'on_key': getattr(args, 'on_keyframe', None),
                                 'capture_clock': capture_clock,
                                 'log': None if getattr(args, 'quiet', False) else print},
                         daemon=True).start()
        return p, tail, q

    def stop_player():
        player, holder['player'] = holder['player'], None
        if player is not None:
            args.play360_pos = player.media_time()   # the next encoder goes on from here
            player.stop()

    def stop_pipeline(p, tail):
        stop_player()
        p.kill()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        tail.join(1.0)

    try:
        sock = socket.create_connection((args.host, args.port), timeout=10)
    except OSError as e:
        raise GogglesLost('cannot reach the receiver in the goggles (%s)' % e)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(window=FrameWindow(), paused=False, sent=0, keys=0, filler_bytes=0, stale_dropped=0, bytes=0, shown=0, dropped=0, decode_us=0, pose=None, info=None,
                 goggles_log=[], lost=False, idr_over_cap=0,
                 latency=latency.FrameJoin(), lat_lock=threading.Lock(),
                 recorder=getattr(args, 'recorder', None))
    stats.update(dict.fromkeys(LAT_KEYS))
    last_ping = 0.0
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
        proc, err_tail, fq = start_pipeline(fps)
        if pan_port:
            pan = PanController(pan_port, stats, ppd=args.pan_ppd, invert_yaw=args.pan_invert_yaw,
                                invert_pitch=args.pan_invert_pitch)
            pan.start()
        last_plan_check = time.monotonic()
        t0 = time.monotonic()
        last = t0
        if getattr(args, 'latprobe', 0) and getattr(args, 'latprobe_deadline', None) is None:
            args.latprobe_deadline = t0 + args.latprobe       # contract 14: the clock starts with the picture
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
            deadline = getattr(args, 'latprobe_deadline', None)
            if deadline is not None and time.monotonic() >= deadline:
                result['reason'] = 'probe done'
                break
            player = holder['player']
            if player is not None:
                if player.quit_requested.is_set():
                    result['reason'] = 'player quit'
                    break
                if player.error is not None or not player.alive:
                    result['err'] = '%s: %s' % (PLAYER360_STOPPED, player.error or 'no reason given')
                    break
            if item is FreshQueue.END:
                if stats.get('reader_err'):
                    result['err'] = stats['reader_err']
                break
            if fq.pileup:
                args.on_stats(f'pile-up guard: the encoder delivered over {GUARD_FPS} fps for '
                              f'{GUARD_WINDOW_S * GUARD_WINDOWS} s, restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'pile-up guard'
                break
            over_cap = stats.pop('step_down', False)
            plan = getattr(args, 'plan', None)
            new_plan, step_word = None, 'autotune step-down'
            if plan is not None and (over_cap or time.monotonic() - last_plan_check >= PLAN_CHECK_S):
                last_plan_check = time.monotonic()
                new_plan = ask_step_down(plan, stats, args.on_stats)
                if new_plan is None and not over_cap:
                    # request 6: no step down in this tick -> may the plan go one step back up?
                    new_plan = ask_step_up(plan, stats, args.on_stats, getattr(args, 'user_fps', 0) or 0)
                    if new_plan is not None:
                        step_word = 'autotune step-up'
            cap_note = ('picture of %d bytes over the goggles\' 1 MiB limit dropped (not sent, nor the pictures '
                        'after it up to the next keyframe that fits)' % stats.get('idr_over_cap_bytes', 0))
            if over_cap and new_plan is None:
                old = args.mbit
                args.mbit = round(args.mbit * STEP_DOWN, 2)     # the sender's own step without a plan
                args.on_stats('%s; bitrate %s -> %s Mbit/s, restarting the pipeline' % (cap_note, old, args.mbit))
                result['reason'], result['err'] = 'restart', 'idr over cap'
                break
            if new_plan is not None:
                # t2-a stage 7: the plan's step-down restarts only ffmpeg; the connection stays and the
                # goggles get EP_STREAM again with the new rate before the first picture of the new encoder
                old_fps, old_mbit = fps, args.mbit
                fps = apply_plan(args, new_plan, fps)
                args.on_stats('%s: %d fps %s Mbit/s -> %d fps %s Mbit/s, restarting the encoder in the same '
                              'connection' % (cap_note if over_cap else step_word, old_fps, old_mbit,
                                              fps, args.mbit))
                stop_pipeline(proc, err_tail)
                proc = None
                sock.sendall(ep.stream_msg(WIDTH, HEIGHT, fps))
                proc, err_tail, fq = start_pipeline(fps)
                counter = 'step_ups' if step_word == 'autotune step-up' else 'step_downs'
                stats[counter] = stats.get(counter, 0) + 1
                continue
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
            if time.monotonic() - last_ping >= PING_S:
                # pinged from this thread only: two writers on one socket would interleave messages
                sock.sendall(ep.ping_msg(perf_us()))
                last_ping = time.monotonic()
            if item is not None:
                (au, pts), key = item
                sock.sendall(ep.video_msg(au, pts, key))
                # pts is a capture time only with a trusted capture clock (wall/qpc). Annex-B pts is the
                # read time and a 'spawn' pts counts the ffmpeg startup: both give send->push, never an
                # unmeasured capture->push (line, lat_total_p95_ms, plan.step_down)
                with stats['lat_lock']:
                    t_send = perf_us()
                    trusted = stats.get('capture_clock') in CaptureClock.TRUSTED_MODES + (RENDER_CLOCK,)
                    render_pts = stats.get('render_pts')      # t5a-s5 m1: a read-time pts is not trusted
                    if trusted and render_pts is not None and not render_pts.trusted(pts):
                        trusted = False
                    stats['latency'].sent(pts, t_send, pts if trusted else None)
                if stats['recorder'] is not None:
                    stats['recorder'].sent(pts, t_send, len(au), key, au=au)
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
                with stats['lat_lock']:
                    lat = stats['latency'].stats()
                    lat_line = stats['latency'].line(lat)
                stats.update(lat)
                line += ' | ' + lat_line + stats_tail(stats, w)
                player = holder['player']
                if player is not None:
                    player.predict_ms = predict360_ms(args, stats)
                    line = player.status_line() + ' | ' + line
                args.on_stats(line)
                stats['bytes'] = 0
                last = now
    except OSError as e:
        stats['lost'] = True
        result['err'] = str(e)
    finally:
        result['seconds'] = time.monotonic() - (locals().get('t0') or time.monotonic())
        stop_player()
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
    result['idr_over_cap'] = stats['idr_over_cap']
    result['fps'], result['step_downs'] = fps, stats.get('step_downs', 0)
    with stats['lat_lock']:
        result.update(stats['latency'].stats())         # contract 10 keys, also for a short session
    result['goggles_log'] = stats['goggles_log'][-12:]
    if stats['lost'] and result['reason'] not in ('blind', 'restart'):
        result['reason'] = 'lost'
    return result


LATPROBE_SESSION_ENV = 'GGL_LATPROBE_SESSION'     # set by tools/latprobe/run_goggles.py (t2-c)


class RunDirWriter:
    """Contract 14: the sent AUs with send times, the PONGs and the EP_FRAMEs, as csv in a run dir.

    Read by tools/latprobe/analyze.py with the column meanings of latprobe's own writer:
    - sends.csv (i, pts, t_read, bytes, key): `pts` is the SEND time (analyze takes it as the send
      time and as the key of frames.csv); `t_read` is the pts on the wire (contract 7: the capture
      time with a trusted capture clock, else the read time). analyze never reads `t_read`.
    - frames.csv (pts, t_recv, t_shown, decode_us, convert_us, queue_depth, dropped, t_pc_arrival):
      the EP_FRAME's wire pts is translated to the send time of that AU, so it matches sends.csv;
      `t_pc_arrival` is when the message reached the PC. A frame for an AU not recorded is skipped.
    - pongs.csv (t_pc, t_dev, t_pc_recv), meta.json.
    Times are perf_counter (QPC) microseconds."""
    SEND_COLS = ('i', 'pts', 't_read', 'bytes', 'key')
    FRAME_COLS = ('pts', 't_recv', 't_shown', 'decode_us', 'convert_us', 'queue_depth', 'dropped')
    FRAME_HEAD = FRAME_COLS + ('t_pc_arrival',)
    MAX_PENDING = 4096          # wire pts -> send time kept for AUs the goggles have not reported yet

    def __init__(self, path, meta=None):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.n = 0
        self.send_of = OrderedDict()
        self.files = {}
        for name, head in (('sends', ','.join(self.SEND_COLS)), ('pongs', 't_pc,t_dev,t_pc_recv'),
                           ('frames', ','.join(self.FRAME_HEAD))):
            fh = open(self.path / (name + '.csv'), 'w', newline='', encoding='utf-8')
            fh.write(head + '\n')
            self.files[name] = fh
        # sent.h264: the AUs as sent (Annex B), so run_goggles can decode segment A (request 7)
        self.files['h264'] = open(self.path / 'sent.h264', 'wb')
        # request 7: run_goggles checks that this process (it holds the connection to the receiver) and
        # the session id it put into the env started this run dir; no env -> null (the probe refuses)
        meta = dict(meta or {})
        meta.setdefault('pid', os.getpid())
        meta.setdefault('session_id', os.environ.get(LATPROBE_SESSION_ENV) or None)
        self.meta = meta
        (self.path / 'meta.json').write_text(json.dumps(meta), encoding='utf-8')

    def update_meta(self, **kw):
        """Rewrite meta.json when a value changed: `fps` = the frame rate the stream really runs at (the start
        plan's, then each step), which run_goggles hands to analyze (t2-w r1 m2: not the CLI's 0)."""
        with self.lock:
            if all(self.meta.get(k) == v for k, v in kw.items()):
                return
            self.meta.update(kw)
            (self.path / 'meta.json').write_text(json.dumps(self.meta), encoding='utf-8')

    def _row(self, name, *vals):
        with self.lock:
            fh = self.files.get(name)
            if fh is not None:
                fh.write(','.join(str(int(v)) for v in vals) + '\n')
                if name == 'frames':
                    fh.flush()      # the probe waits for the first EP_FRAME row while the session runs

    def sent(self, pts, t_send_us, size, key, au=None):
        """pts: the pts sent on the wire; t_send_us: when the AU went onto the socket; au: its bytes."""
        with self.lock:
            i, self.n = self.n, self.n + 1
            self.send_of[pts] = t_send_us
            while len(self.send_of) > self.MAX_PENDING:
                self.send_of.popitem(last=False)
            fh = self.files.get('h264')
            if au and fh is not None:
                fh.write(au)
        self._row('sends', i, t_send_us, pts, size, key)

    def pong(self, t_pc, t_dev, t_pc_recv):
        self._row('pongs', t_pc, t_dev, t_pc_recv)

    def frame(self, fr, t_pc_arrival):
        with self.lock:
            t_send = self.send_of.pop(fr['pts'], None)
        if t_send is None:
            return
        self._row('frames', t_send, *[fr[c] for c in self.FRAME_COLS[1:]], t_pc_arrival)

    def close(self):
        with self.lock:
            files, self.files = self.files, {}
        for fh in files.values():
            fh.close()


def run(args, log=print):
    """Keep the picture in the goggles: pick a working pipeline, restart it when capture stops.

    ``args.on_stop`` (callable or None) is called once before this returns or raises.
    """
    if getattr(args, 'latprobe_dir', None) and getattr(args, 'recorder', None) is None:
        args.recorder = RunDirWriter(args.latprobe_dir, dict(latprobe=getattr(args, 'latprobe', 0),
                                                              fps=args.fps, mbit=args.mbit, source=args.source))
    try:
        return _run(args, log)
    finally:
        if getattr(args, 'recorder', None) is not None:
            args.recorder.close()
        monitor = getattr(args, 'health_monitor', None)
        if monitor is not None:
            monitor.close()
        on_stop = getattr(args, 'on_stop', None)
        if on_stop is not None:
            try:
                on_stop()
            except Exception as e:  # the hook must not hide the original error
                log('Stop hook failed: %s' % e)


def _analysis(log=print):
    """`autotune.analyse()` once per run, or None (autotune missing or failing: the old lookups stay)."""
    try:
        import autotune
        analyse = autotune.analyse
    except (ImportError, AttributeError):
        return None
    try:
        return analyse()
    except Exception as e:  # autotune must never stop the picture
        log('Monitor list not available (%s: %s).' % (type(e).__name__, str(e)[:160]))
        return None


def _run(args, log=print):
    ffmpeg = find_ffmpeg(args.ffmpeg)
    log('Choosing how to grab and encode the screen on this PC...')
    failed = {}                # first error per grabber that failed its probe (for the fallback note)
    args.gpu_paths = set()     # GPU encoders whose zero-copy path opened (t2-a stage 3)
    analysis = _analysis(log)                       # one DXGI walk for the monitor and the plan
    # contract 9 / request 1: --monitor (or the primary monitor) picks the captured screen; unknown -> exit 2
    args.display = resolve_monitor(args, log, analysis=analysis)
    if getattr(args, 'play360', None) or getattr(args, 'world_screen', None) is not None:
        # contract 15: the 360 player (or --world) feeds the encoder; encoders are probed on ffmpeg's test picture
        args.headtrack = True
        if getattr(args, 'play360', None):
            args.framing = 'annexb'
        pipelines = working_pipelines(ffmpeg, 'test', args.display, args.encoder, None, log=log,
                                      failed=None, gpu_paths=None, backend=Pipe360Backend())
    else:
        pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture, log=log,
                                      failed=failed, gpu_paths=args.gpu_paths)
    # contract 8 (t2-a stage 7): candidate order and encoder numbers. --world keeps its own numbers (set in
    # parse_args for head-motion delay); the plan's bitrate, preset and fps steps would replace them.
    args.plan = None if getattr(args, 'world_screen', None) is not None else load_plan(args, log, ffmpeg=ffmpeg,
                                                                                         analysis=analysis)
    if args.plan is not None:
        args.user_fps = args.fps or 0       # the ceiling of an in-session step-up (request 6)
        args.fps = apply_plan(args, args.plan, args.fps, user_fps=args.fps)
        pipelines = plan_order(pipelines, args.plan)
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
                                      log=log, failed=failed, gpu_paths=getattr(args, 'gpu_paths', None))
        pipelines = plan_order(pipelines, getattr(args, 'plan', None))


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


def _record_fps(args, fps):
    """The stream's fps into the latprobe run dir's meta.json (t2-w r1 m2); no recorder = nothing."""
    update = getattr(getattr(args, 'recorder', None), 'update_meta', None)
    if update is not None:
        update(fps=int(fps))


def _stream_one(args, ffmpeg, capture, encoder, total, tried, log):
    """Keep one grabber + encoder going; True = switch to the better grabber."""
    if True:
        fps, fps_note = normalize_fps(args.fps)
        if fps_note:
            log(fps_note)
        fps = fps or (SOFTWARE_FPS if encoder == 'libx264' else 100)
        tried.append('%s+%s' % (capture, encoder))
        on_gpu = capture == 'ddagrab' and encoder in (getattr(args, 'gpu_paths', None) or ())
        gpu = ", on the screen's GPU, no copy" if on_gpu else ''
        log('Streaming with %s (%s%s), %d frames per second.' % (ENCODER_NAMES.get(encoder, encoder), capture, gpu, fps))
        quick_fails = 0
        while True:
            _record_fps(args, fps)
            r = session(args, ffmpeg, capture, encoder, fps)
            fps = r.get('fps', fps)          # a step-down inside the session lowered it
            total['fps'] = fps               # what the goggles' last EP_STREAM said (self-test G2 checks it)
            _record_fps(args, fps)
            total['sent'] += r['sent']
            total['shown'] += r['shown']
            total['sessions'] += 1
            if args.frames or r['reason'] in ('probe done', 'player quit'):
                total['done'] = True
                return False
            if r['reason'] == 'lost':
                raise GogglesLost('the goggles stopped answering (%s)' % (r['err'][:200] or 'connection closed'))
            died = r['reason'] == 'ended' and (r.get('err') or '').startswith(PLAYER360_STOPPED)
            # review t5a-s5 m9: in a 360 run an encoder stall (the player hung or the encoder hung: only "no
            # picture from the encoder" is measured) counts like a death
            hung = bool(getattr(args, 'play360', None)) and r['reason'] == 'restart' and r.get('err') == 'encoder stalled'
            if died or hung:
                # review t5a-s6 m2: a session that showed pictures for a while starts the count again; only stops
                # close together end the run
                if r.get('seconds', 0) >= PLAYER360_GOOD_RUN_S and r.get('shown', 0) > 0:
                    total['player_deaths'] = 0
                total['player_deaths'] = total.get('player_deaths', 0) + 1
                if total['player_deaths'] >= PLAYER360_MAX_DEATHS:
                    # review t5a-s5 m6: no endless restarts; the run ends the normal way (on_stop, as Ctrl+C)
                    # review t5a-s6 m1: name what was measured, not a cause that was not checked
                    why = ('no picture from the encoder for %.0f s' % STALL_S) if hung else r['err'].splitlines()[0][:160]
                    log('The 360 session stopped %d times in a row (last: %s). Ending the session.'
                        % (total['player_deaths'], why))
                    total['done'] = True
                    return False
            else:
                total['player_deaths'] = 0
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
    p.add_argument('--display', type=int, default=None,
                   help='capture this ddagrab output / avfoundation screen as is (old option; --monitor wins; '
                        'without both: the primary monitor)')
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
    p.add_argument('--framing', choices=('flv', 'annexb'), default=DEFAULT_FRAMING,
                   help='how ffmpeg hands over the pictures: annexb (default, raw H.264 as in 1.3) or flv '
                        '(each picture leaves when complete, with its capture time; measured slower here)')
    p.add_argument('--preset', choices=('latency', 'fps', 'quality'), default=None,
                   help='tuning preset for the automatic plan (needs autotune)')
    p.add_argument('--monitor', default=None, metavar='N|NAME', help='monitor number or name for the plan')
    p.add_argument('--list-monitors', action='store_true', dest='list_monitors',
                   help='print the monitors and the GPU that owns each, then exit')
    p.add_argument('--tune-full', action='store_true', dest='tune_full',
                   help='let the plan take the long measuring path')
    p.add_argument('--tuning-json', action='store_true', dest='tuning_json',
                   help='print {analysis, options, plan, messages} as JSON, then exit')
    p.add_argument('--latprobe', type=float, default=0, metavar='SECONDS',
                   help='probe mode: stream normally, record into --latprobe-dir, stop after SECONDS')
    p.add_argument('--latprobe-dir', default=None, dest='latprobe_dir', metavar='DIR',
                   help='probe mode: run directory for the sent pictures, PONGs and EP_FRAMEs')
    # contract 15 (t5-a stage 5): the 360 player is the frame source instead of the screen
    p.add_argument('--play360', default=None, metavar='FILE',
                   help='play this 360 video in the goggles; the view follows the head')
    p.add_argument('--fov360', type=float, default=60.0, metavar='DEG',
                   help='360 player: field of view in degrees (default 60)')
    p.add_argument('--predict360-ms', default='auto', dest='predict360_ms', metavar='MS',
                   help='360 player: head prediction in ms, 0 to 200; auto (default) = measured latency, 0 = off')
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
        if args.pan or args.play360:
            p.error('--world cannot be used with --pan or --play360')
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
            # FLV: each picture leaves when encoded instead of at the next AUD (pose -> AU p50 36 -> 21 ms).
            args.encoder, args.fps = 'libx264', args.fps or 100
            args.x264_threads = 6 if args.x264_threads == 1 else args.x264_threads
            args.mbit = 80 if args.mbit == 40 else args.mbit
            args.framing = 'flv' if args.framing == DEFAULT_FRAMING else args.framing
    if args.play360 is not None and not args.play360.strip():
        p.error('--play360 needs a video file')
    if not FOV360_MIN <= args.fov360 <= FOV360_MAX:
        p.error('--fov360 must be between %g and %g degrees' % (FOV360_MIN, FOV360_MAX))
    if args.predict360_ms != 'auto':
        try:
            args.predict360_ms = float(args.predict360_ms)
        except ValueError:
            args.predict360_ms = -1.0
        if not 0 <= args.predict360_ms <= PREDICT360_MAX_MS:
            p.error('--predict360-ms must be auto or 0 to %d' % PREDICT360_MAX_MS)
    # t2-w r1 m4: a given --display (without --monitor) keeps its old meaning; absent = the primary monitor
    args.display_given = args.display is not None
    if args.display is None:
        args.display = 0
    if bool(args.latprobe) != bool(args.latprobe_dir) or args.latprobe < 0:
        p.error('--latprobe SECONDS and --latprobe-dir DIR go together')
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


def _ffmpeg_or_none(explicit):
    """The sender's ffmpeg path for the tuning cache key, or None (autotune then looks for one itself)."""
    try:
        return find_ffmpeg(explicit)
    except (SystemExit, Exception):
        return None


def list_monitor_notes(autotune, analysis, args):
    """`autotune.explain` lines for `--list-monitors` (request 3), with nothing probed.

    `selected` = the first static candidate's encoder and the monitor `--monitor` (or the primary) names,
    so the "frames copied between adapters" case shows before a start; probe results are empty here
    (`explain` accepts `(ok, err)` or `{ok, error, skipped}` entries; no probe runs for a list)."""
    if not hasattr(autotune, 'explain'):
        return []
    try:
        selected = None
        cands = autotune.candidates(analysis, autotune.Options(monitor=args.monitor, encoder=args.encoder,
                                                               capture=args.capture))
        mon = autotune.resolve_monitor(analysis, args.monitor) if analysis.get('monitors') else None
        if cands:
            selected = {'encoder': cands[0].encoder, 'monitor': (mon or {}).get('index')}
        return list(autotune.explain(analysis, {}, selected))
    except Exception:  # the list itself was printed; notes are extra
        return []


def tuning_report(args, out=print):
    """--list-monitors / --tuning-json: answer from `autotune` and return an exit code, or None."""
    if not (args.list_monitors or args.tuning_json):
        return None
    try:
        import autotune
        analyse = autotune.analyse
        plan_fn = None if args.list_monitors else autotune.plan      # --list-monitors needs no plan
    except (ImportError, AttributeError):
        out('autotune not available')
        return 2

    def plain(x):
        if hasattr(x, '__dataclass_fields__'):
            import dataclasses
            return plain(dataclasses.asdict(x))
        if isinstance(x, dict):
            return {str(k): plain(v) for k, v in x.items()}
        if isinstance(x, (list, tuple, set)):
            return [plain(v) for v in x]
        if isinstance(x, (int, float, str, bool, type(None))):
            return x
        return plain(vars(x)) if hasattr(x, '__dict__') else str(x)
    analysis = analyse()
    if args.list_monitors:
        if not hasattr(autotune, 'monitor_lines'):            # an older autotune: its raw list
            out(json.dumps(plain(getattr(analysis, 'monitors', analysis)), indent=1))
            return 0
        for line in autotune.monitor_lines(analysis):
            out(line)
        for line in list_monitor_notes(autotune, analysis, args):
            out(line)
        return 0
    options = autotune.Options(preset=args.preset, monitor=args.monitor, fps=args.fps or None,
                               encoder=args.encoder, capture=args.capture, **tune_kwargs(autotune, args))
    plan = plan_fn(analysis, options, ffmpeg=_ffmpeg_or_none(args.ffmpeg))
    out(json.dumps(dict(analysis=plain(analysis), options=plain(options), plan=plain(plan),
                        messages=list(getattr(plan, 'messages', None) or ())), indent=1))
    return 0


def main(argv=None):
    utf8_line_output()
    args = parse_args(argv)
    code = tuning_report(args)
    if code is not None:
        sys.exit(code)
    total = run(args)
    print('done: sent %d frames, goggles displayed %d' % (total['sent'], total['shown']))


if __name__ == '__main__':
    main()
