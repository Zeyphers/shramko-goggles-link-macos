"""Shramko Goggles Link - one launcher: plug in the goggles, see your monitor.

Run it and it does the rest, whatever the PC looks like:

  1. waits for DJI Goggles 3 on USB (no need to start it in any particular order);
  2. reaches the goggles through whichever USB driver the PC already has - DJI Assistant 2
     old or new - and on a PC with no DJI software at all it binds Windows' own WinUSB
     driver by itself (one Windows confirmation, first run only);
  3. closes DJI Assistant 2 if it is open, because it keeps the goggles to itself;
  4. turns on the goggles' service mode (temporary, gone after a power cycle), installs the
     receiver and starts streaming the desktop;
  5. picks an encoder that works on this PC (NVIDIA, AMD, Intel or the processor) and only
     says "ready" once the goggles report frames on their display;
  6. keeps a log of every run in %LOCALAPPDATA%\\ShramkoGogglesLink\\logs.

    python shramko_goggles_link.py            # the normal run
    python shramko_goggles_link.py --selfcheck
    python shramko_goggles_link.py --goggles <name>   # several DJI devices on USB; name as --selfcheck prints it

AGPL-3.0-or-later.
"""
import math
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

__version__ = '1.4.0'

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'orchestrator'))
sys.path.insert(0, str(HERE / 'eyepiece-pc'))

ISSUES = 'https://github.com/AndriiShramko/shramko-goggles-link/issues'
PAGE = 'https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/'
DETAILS = PAGE + 'safety/'               # "How it works and safety" page (mirror: docs/warnings.md)
DJI_ASSISTANT = 'https://www.dji.com/downloads/softwares/dji-assistant-2-consumer-drones-series'


# ---------------------------------------------------------------------------------------------
# Log: everything the window shows also goes to a file, so a failed run can be read afterwards
# ---------------------------------------------------------------------------------------------

class Tee:
    def __init__(self, stream, fh):
        self.stream, self.fh = stream, fh

    def write(self, s):
        try:
            self.stream.write(s)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.fh.write(s)
            self.fh.flush()
        except Exception:  # noqa: BLE001
            pass
        return len(s)

    def flush(self):
        try:
            self.stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def reconfigure(self, **_kw):
        pass

    def isatty(self):
        return False


LOG = {'path': None, 'fh': None, 'console': None}


def start_log():
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'ShramkoGogglesLink' / 'logs'
    try:
        base.mkdir(parents=True, exist_ok=True)
        old = sorted(base.glob('run-*.log'))
        for f in old[:-19]:
            f.unlink(missing_ok=True)
        path = base / time.strftime('run-%Y%m%d-%H%M%S.log')
        fh = open(path, 'w', encoding='utf-8', errors='replace')
    except OSError:
        return
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        except Exception:  # noqa: BLE001
            pass
    LOG.update(path=path, fh=fh, console=sys.stdout)
    sys.stdout = Tee(sys.stdout, fh)
    sys.stderr = Tee(sys.stderr, fh)


def _progress():
    """A log or status line from the main thread = the program is making progress (the keep-alive for the
    goggles' watchdog needs it, t1-d round 2)."""
    dm = sys.modules.get('deadman')
    if dm is not None:
        dm.progress()


ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080


def quick_edit_off(kernel32):
    """Clear conhost's QuickEdit (Windows 10 default): one click into the window starts a selection that
    blocks every console write of the main thread, the stuck loop stops the keep-alive after 45 s and the
    goggles' watchdog then ends the stream (gate-5 review). True when the mode was changed."""
    try:
        import ctypes
        from ctypes import wintypes
        h = kernel32.GetStdHandle(-10)                       # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            return False                                     # no console of ours (redirected, pythonw)
        new = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
        return new != mode.value and bool(kernel32.SetConsoleMode(h, new))
    except Exception:  # noqa: BLE001
        return False


def log_only(text):
    """Details for the log file that would only be noise in the window."""
    _progress()
    if LOG['fh']:
        try:
            LOG['fh'].write(text.rstrip('\n') + '\n')
            LOG['fh'].flush()
        except Exception:  # noqa: BLE001
            pass


def console_status(line):
    """A status line that overwrites itself in the window (and is not written to the log)."""
    _progress()
    out = LOG['console'] or sys.stdout
    try:
        out.write('\r' + line[:118].ljust(118))
        out.flush()
    except Exception:  # noqa: BLE001
        pass


def say(text=''):
    _progress()
    print(text, flush=True)


# ---------------------------------------------------------------------------------------------
# Command line: an unknown flag never starts a run (a smoke test must not reach the goggles)
# ---------------------------------------------------------------------------------------------

FLAGS = {'--selfcheck', '--restore-usb', '--version', '--about', '--scan-report', '--uninstall', '--once',
         '--help', '-h',
         '--no-update-check',             # 1.3.1 contract 6: read by update_notice.at_start (lane d)
         '--goggles-buttons',             # 1.3.1 lane b2: experimental button grab (bridge -b), off by default
         '--list-monitors', '--tune-full', '--tuning-json'}   # T2 contract 9: passed on to the sender as they are
BUTTONS_FLAG = '--goggles-buttons'
TUNING_FLAGS = ('--list-monitors', '--tune-full', '--tuning-json')
REPORT_FLAGS = ('--list-monitors', '--tuning-json')     # answer and exit: no goggles, no guard, no admin, no adb
PLAY360_FLAGS = ('--play360', '--fov360', '--predict360-ms')   # contract 15 (t5-a stage 5): the 360 player
STREAM_VALUE_FLAGS = ('--preset', '--monitor', '--latprobe', '--latprobe-dir', '--framing',
                      *PLAY360_FLAGS)   # also "--name value"
VALUE_FLAGS = {'--goggles', *STREAM_VALUE_FLAGS}
STREAM_PREFIXES = ('--encoder', '--capture', '--fps', '--frames', '--idle-minutes',
                   '--x264-threads',      # passed on as --name=value; --x264-threads: 1.3.1 contract 3 (lane c)
                   '--preset', '--monitor', '--framing',   # T2 contract 9 (t2-b stage 8); --framing: t2-a
                   '--latprobe', '--latprobe-dir',   # contract 14 probe mode
                   *PLAY360_FLAGS)
# t2-w r2 M1: the names are matched exactly (`--mon=X` or `--latprobe-d=X` would be argparse abbreviations in the
# sender, a value the launcher never checked), and each is taken once: argparse keeps the LAST of a repeated key.


def stream_name(a):
    """`--name` of a `--name=value` the sender gets, else None (exact names only, no abbreviations)."""
    name, eq, _ = a.partition('=')
    return name if eq and name in STREAM_PREFIXES else None


VIDEO_EXTENSIONS = ('.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi')


def dropped_video(argv):
    """argv with a bare video path (a file dropped on the program) as `--play360=<path>` (contract 15).

    A bare argument maps when it has a video extension or is an existing file; values of `--name value`
    options stay as they are. Anything else is left for `check_argv` to refuse."""
    out, k = [], 0
    while k < len(argv):
        a = argv[k]
        if a in VALUE_FLAGS and k + 1 < len(argv):
            out += [a, argv[k + 1]]
            k += 2
            continue
        if a and not a.startswith('-') and (os.path.splitext(a)[1].lower() in VIDEO_EXTENSIONS
                                            or os.path.isfile(a)):
            a = '--play360=' + a
        out.append(a)
        k += 1
    return out


PLAY360_GL_TIMEOUT_S = 10.0   # a new process + one OpenGL context: about a second on a working driver
PLAY360_GL_CHECK = None       # the function the check process runs (None = gl_view.check_gl; tests set their own)


def play360_gl_ready(timeout=None):
    """Review t5a-s5 m4/m8: moderngl and one OpenGL 3.3 context on the player's adapter, tried in a child process
    (moderngl and glcontext keep the GIL while a driver hangs, so a thread's limit could not fire); the child is
    ended when the limit passes. Raises gl_view.GLUnavailable (no moderngl, no GL 3.3, no answer in time).
    The frozen build needs multiprocessing.freeze_support() first in __main__ (below)."""
    import multiprocessing
    from vr360 import gl_view
    timeout = PLAY360_GL_TIMEOUT_S if timeout is None else timeout
    mp = multiprocessing.get_context('spawn')
    recv, send = mp.Pipe(duplex=False)
    p = mp.Process(target=gl_view.check_gl_child, args=(send, PLAY360_GL_CHECK), name='gl-check', daemon=True)
    try:
        p.start()
    except Exception as e:  # noqa: BLE001 - no check process = no 360 player
        recv.close()
        raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the OpenGL check could not start (%s)'
                                    % (str(e).splitlines() or [repr(e)])[0][:160]) from None
    finally:
        send.close()
    try:
        if not recv.poll(timeout):
            p.terminate()
            p.join(2.0)
            raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the graphics driver did not create a '
                                        'context within %g s' % timeout)
        try:
            kind, text = recv.recv()
        except (EOFError, OSError):
            p.join(2.0)
            raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the OpenGL check ended without an answer '
                                        '(exit code %s)' % p.exitcode) from None
    finally:
        recv.close()
    p.join(2.0)
    if p.is_alive():
        p.terminate()
    if kind == 'ok':
        return text
    if kind == 'gl':
        raise gl_view.GLUnavailable(text)
    raise gl_view.GLUnavailable('360 player needs OpenGL 3.3, not available here (%s)' % text)


def play360_option(args, find_ffmpeg=None, probe=None):
    """`--play360 FILE` is checked here, before the instance guard, adb, USB or the goggles: a missing file,
    a file that is not a 360 video, or a PC where the player cannot render (no moderngl, no OpenGL 3.3 context
    within PLAY360_GL_TIMEOUT_S) stops with one line. `args` = `sender_args(...)` (None: no picture session).
    Returns the probe of the file, or None."""
    path = getattr(args, 'play360', None)
    if not path:
        return None
    if not os.path.isfile(path):
        say(f'--play360 {path!r} is not a file: nothing was started')
        raise SystemExit(2)
    import eyepiece_pc
    from vr360 import decode, gl_view
    try:
        ffmpeg = (find_ffmpeg or eyepiece_pc.find_ffmpeg)(getattr(args, 'ffmpeg', None))
        info = (probe or decode.probe)(path, ffmpeg)
        play360_gl_ready()
        return info
    except (decode.Refused, gl_view.GLUnavailable) as e:
        say(f'{e}: nothing was started')
        raise SystemExit(2) from None


def stream_options(argv):
    """The launcher arguments the sender gets, each as one `--name=value` (or a bare tuning flag).

    A key without a value, with an empty value or given twice stops here: the launcher checks the same value
    the sender takes (t2-w r2 M1)."""
    out, seen, k = [], set(), 0
    while k < len(argv):
        a = argv[k]
        if a in STREAM_VALUE_FLAGS:
            if k + 1 >= len(argv) or argv[k + 1].startswith('--'):
                raise SystemExit(f'{a} needs a value: nothing was started')
            a = f'{a}={argv[k + 1]}'
            k += 1
        elif a in VALUE_FLAGS:
            k += 2
            continue
        name = stream_name(a)
        if name:
            if not a.partition('=')[2].strip():
                raise SystemExit(f'{name} needs a value: nothing was started')
            if name in seen:
                raise SystemExit(f'{name} is given twice: nothing was started')
            seen.add(name)
            out.append(a)
        elif a in TUNING_FLAGS:
            out.append(a)
        k += 1
    return out


def sender_args(argv, options):
    """The sender's own `parse_args` on the options it will get, before the instance guard, adb, USB or the
    goggles (t2-w r2 M1): a value the sender refuses (`--fps=33`, `--encoder=x`) stops here, not after the
    deploy, and the checks below read the parsed values the sender uses. None for modes without a picture."""
    if any(f in argv for f in NOT_STREAMING):
        return None
    import contextlib
    import io
    import eyepiece_pc
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
    except SystemExit:
        lines = [x for x in err.getvalue().splitlines() if x.strip()]
        say('%s: nothing was started' % (lines[-1] if lines else 'wrong stream option'))
        raise SystemExit(2) from None


LATPROBE_SESSION_ENV = 'GGL_LATPROBE_SESSION'   # set by tools/latprobe/run_goggles.py; the sender writes it to meta.json
LATPROBE_NOT_WITH = ('--selfcheck', '--restore-usb', '--scan-report', '--uninstall', *REPORT_FLAGS)


def latprobe_options(argv, options):
    """`(seconds, run dir)` for `--latprobe N --latprobe-dir DIR`, None without them (contract 14).

    Every wrong value stops here with one line, before the instance guard, adb, USB or the goggles: the probe
    mode is a normal picture session and opens no other path."""
    vals = {}
    for o in options:
        name, _, value = o.partition('=')
        if name in ('--latprobe', '--latprobe-dir'):
            if name in vals:
                raise SystemExit(f'{name} is given twice: nothing was started')
            vals[name] = value
    if not vals:
        return None
    if len(vals) == 1:
        raise SystemExit('--latprobe <seconds> and --latprobe-dir <folder> go together: nothing was started')
    raw = vals['--latprobe']
    try:
        seconds = float(raw)
    except ValueError:
        raise SystemExit(f'--latprobe needs a number of seconds, not {raw!r}: nothing was started') from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise SystemExit(f'--latprobe needs more than 0 seconds, not {raw!r}: nothing was started')
    if seconds > LATPROBE_MAX_S:
        raise SystemExit(f'--latprobe is at most {LATPROBE_MAX_S} seconds (sent.h264 keeps every frame), '
                         f'not {raw!r}: nothing was started')
    run_dir = vals['--latprobe-dir']
    if not run_dir or not os.path.isdir(run_dir):
        raise SystemExit(f'--latprobe-dir {run_dir!r} is not an existing folder: nothing was started')
    clash = [f for f in LATPROBE_NOT_WITH if f in argv]
    if clash:
        raise SystemExit(f'--latprobe is a picture session and does not go with {clash[0]}: nothing was started')
    why = run_dir_unwritable(run_dir)
    if why:
        raise SystemExit(f'--latprobe-dir {run_dir!r} cannot be written ({why}): nothing was started')
    return seconds, run_dir


LATPROBE_MAX_S = 600                      # sent.h264 grows by every AU (about 3.7 MB/s at 30 Mbit/s)
LATPROBE_FILES = ('sends.csv', 'pongs.csv', 'frames.csv', 'sent.h264', 'meta.json')   # the sender's RunDirWriter
WRITE_CHECK = '.ggl_write_check'


def run_dir_unwritable(run_dir):
    """'' when a probe file can be made and removed in `run_dir` and the run files that already exist open for
    writing (a frames.csv held by Excel fails here, not after the goggles were set up); else the reason."""
    import secrets
    try:
        # unique and O_EXCL: a file of the user is never touched. Not tempfile.mkstemp: on Windows it retries
        # an access-denied create up to os.TMP_MAX (2**31 - 1) times when os.access says writable (ACL deny).
        test = os.path.join(run_dir, '%s-%d-%s' % (WRITE_CHECK, os.getpid(), secrets.token_hex(4)))
        fd = os.open(test, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            os.write(fd, b'ok\n')
        finally:
            try:
                os.close(fd)
            finally:
                try:
                    os.remove(test)
                except OSError as e:     # t2-w r2 m1: the folder is writable; a leftover probe does not stop the run
                    log_only('latency probe: could not remove the write check file %s (%s: %s)'
                             % (test, type(e).__name__, e.strerror or e))
        for name in LATPROBE_FILES:
            path = os.path.join(run_dir, name)
            if os.path.exists(path):
                with open(path, 'ab'):
                    pass
    except OSError as e:
        return '%s: %s' % (type(e).__name__, e.strerror or e)
    return ''


NOT_STREAMING = LATPROBE_NOT_WITH     # modes without a picture session


def monitor_option(argv, options, args=None):
    """An unknown `--monitor` stops here with the monitor list, before the instance guard, adb, USB or the goggles
    (t2-w r1 M1): a typo must not cost the goggles a service-mode cycle. The check is the sender's own
    (`autotune.resolve_monitor` via `eyepiece_pc._autotune_monitor`). No monitor list (autotune missing, other OS,
    DXGI failed): nothing is decided here, the sender keeps its own lookup. `args` = `sender_args(...)`: the
    value checked is the one the sender's argparse took (t2-w r2 M1)."""
    if any(f in argv for f in NOT_STREAMING):
        return                           # no picture session: the report path resolves the monitor itself
    if args is not None:
        text = args.monitor
    else:
        text = ([o.partition('=')[2] for o in options if o.partition('=')[0] == '--monitor'] or [None])[-1]
    if text is None or not str(text).strip():
        return
    try:
        import autotune
        analysis = autotune.analyse()
        if not isinstance(analysis, dict) or not analysis.get('monitors'):
            return                       # same guard as the sender's `_autotune_monitor`
        autotune.resolve_monitor(analysis, text.strip())
    except Exception as e:  # noqa: BLE001 - autotune failing must not stop the picture; the sender decides
        if type(e).__name__ != 'MonitorNotFound':
            return
        say(str(e))                      # autotune's message carries the monitor list
        say('Unknown --monitor %r: nothing was started (see --list-monitors).' % text)
        raise SystemExit(2) from None


def tune_before_goggles(options):
    """`--tune-full` on a stream start: measure here, before service mode, adb or the receiver, and give the
    sender the options without it, so its plan reads the measured result from the cache. Measuring while
    the receiver runs would starve the keep-alive (deadman PROGRESS_S) and repeat on every redeploy round."""
    if '--tune-full' not in options:
        return options
    import eyepiece_pc
    say('Measuring this PC before connecting to the goggles (--tune-full): a marker strip blinks in the '
        'top-left corner for a few seconds per encoder.')
    args = eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
    try:
        import autotune
        o = autotune.Options(preset=args.preset, monitor=args.monitor, fps=args.fps or None, encoder=args.encoder,
                             capture=args.capture, **eyepiece_pc.tune_kwargs(autotune, args))
        p = autotune.plan(autotune.analyse(), o, progress=say)
        for line in p.messages:
            log_only(line)
    except Exception as e:  # noqa: BLE001 - the measurement never stops the picture
        say('The measurement did not finish (%s: %s); the fixed order is used.' % (type(e).__name__, str(e)[:160]))
    return [a for a in options if a != '--tune-full']


def check_argv(argv):
    """Return the first argument this launcher does not know, or None."""
    k = 0
    while k < len(argv):
        a = argv[k]
        if a in VALUE_FLAGS:
            k += 2
            continue
        if a not in FLAGS and not stream_name(a):
            return a
        k += 1
    return None


def usage():
    return (f'Shramko Goggles Link {__version__}\n'
            '  (no options)              the normal run: service mode, receiver install, picture\n'
            '  --goggles <name>          which DJI device to use when several are on USB: the name\n'
            '                            --selfcheck prints, e.g. Goggles3-753XN9N702FSPF\n'
            '  --selfcheck               list the DJI devices on USB, change nothing\n'
            '  --scan-report             read-only SELinux report for a bug report\n'
            '  --uninstall               remove the receiver files from the goggles\n'
            '  --restore-usb             undo the USB driver change on this PC\n'
            '  --once                    do not wait for the goggles again after the picture ends\n'
            '  --encoder=, --capture=, --fps=, --frames=   stream options\n'
            '  --x264-threads=<n>        processor encoder only: 1 (default) = one slice per frame;\n'
            '                            more is faster on a weak PC but may break the picture\n'
            '  --no-update-check         do not look for a newer version on GitHub\n'
            '  --goggles-buttons         experimental: during the picture the receiver on the goggles\n'
            '                            takes their buttons, Back on the goggles stops the picture\n'
            '  --idle-minutes=<m>       dim the picture after it has not changed for m minutes\n'
            '                            (default 10, 0 = never; protects the goggles\' screens)\n'
            '  --preset latency|fps|quality   automatic tuning goal (default: fps on laptops with two\n'
            '                            graphics chips, latency elsewhere)\n'
            '  --monitor <n|name>        which monitor to show (default: the main one)\n'
            '  --list-monitors           list the monitors and their graphics chip, then exit\n'
            '                            (no goggles needed, changes nothing)\n'
            '  --tuning-json             print the automatic tuning as JSON, then exit (no goggles needed)\n'
            '  --tune-full               measure every encoder path once (slow; draws a marker strip in\n'
            '                            the top-left corner of the screen)\n'
            '  --latprobe <s> --latprobe-dir <dir>   latency probe: a normal run that records what it\n'
            '                            sends into <dir> and stops after <s> seconds (tools/latprobe)\n'
            '  --play360 <file>          play a 360 video (equirectangular) instead of the screen; the\n'
            '                            view follows the head. Dropping a video on the program does the same\n'
            '  --fov360 <deg>            360 player: field of view, 30 to 110 (default 60)\n'
            '  --predict360-ms <ms>      360 player: head prediction; auto (default), 0 = off, up to 200\n'
            '  --about, --version, --help\n'
            'Free and open source (AGPL-3.0), not affiliated with DJI, provided as is; you use it at your own risk.\n'
            f'How it works and the full terms: {DETAILS}')


# --- 1.3.1 hooks (contracts commit). Each one is a no-op until the lane that provides the other half is merged:
# lane b `deploy_goggles3.ended_on_goggles` (contract 2), lane d `orchestrator/update_notice.py` (contract 6).
BACK_STOPPED_TEXT = ('You pressed Back on the goggles: the picture has stopped and the goggles go back to their '
                     'own menu; their own screen comes back in about 15 seconds. To show the screen again, '
                     'start Shramko Goggles Link again.')   # contract 4 + lane b2 (G8 H3/H4: 13 s and 15 s)
READY_STOP = 'Put the goggles on. Leave this window open; close it or press Ctrl+C to stop.'   # as 1.3.0
READY_STOP_BUTTONS = ('Put the goggles on. Leave this window open; to stop, press Back on the goggles, close this '
                      'window or press Ctrl+C.')                         # contract 4, only with --goggles-buttons


def _update_notice():
    """Lane d's module (contract 6), or None while it is not part of this build. Never raises."""
    try:
        import update_notice
    except Exception:  # noqa: BLE001
        return None
    return update_notice


def update_check_at_start(argv):
    """Contract 6, hook 1: plain stream start only, right after show_start_notice(); never waits, never raises."""
    un = _update_notice()
    if un is None:
        return
    try:
        un.at_start(__version__, argv, PAGE, say, log_only)
    except Exception as e:  # noqa: BLE001
        log_only('update check: start hook failed: %r' % e)


def remember_device(name):
    """Contract 6, hook 2: the goggles model, where it is known. Never raises."""
    un = _update_notice()
    if un is None or not name:
        return
    try:
        un.remember_device(name)
    except Exception as e:  # noqa: BLE001
        log_only('update check: remember_device failed: %r' % e)


def ended_on_goggles(deploy, adb):
    """Contract 2: True only when lane b's read-only check says the bridge ended by a Back press.
    Missing function, error or doubt = False (the 1.3.0 behaviour: wait and redeploy)."""
    check = getattr(deploy, 'ended_on_goggles', None)
    if check is None:
        return False
    try:
        return check(adb) is True
    except Exception as e:  # noqa: BLE001
        log_only('back stop check failed: %r' % e)
        return False


def notice(text):
    """A notices.py text with the version filled in ('' while lane t1-c has not filled it)."""
    return (text or '').replace('{version}', __version__)


def start_notice_text():
    """notices.START with the version and the details link filled in."""
    import notices
    return notice(notices.START).replace('{url}', DETAILS)


def show_start_notice():
    """Every start, before any packet or write to the goggles: print notices.START. Asks nothing.

    Using the program means accepting the terms in the notice (owner requirement R40: no typed
    answer, no pause). The log gets one line with the version and the SHA-256 of the text shown,
    so a run log says which terms were on screen. A consent.json left by an older version in
    %APPDATA%\\ShramkoGogglesLink is neither read nor removed. Returns the SHA-256."""
    import hashlib
    text = start_notice_text()
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    say(text)
    say()
    log_only(f'start notice shown: version {__version__}, text sha256 {digest}')
    return digest


# ---------------------------------------------------------------------------------------------

def selfcheck():
    """Print one PASS/FAIL line per prerequisite. Return 0 if all pass else 1."""
    ok = True
    import eyepiece_pc
    import deploy_goggles3 as deploy
    import goggles_usb
    try:
        ff = eyepiece_pc.find_ffmpeg()
        enc = subprocess.run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout or ''
        have = [e for e in eyepiece_pc.ENCODERS if e in enc]
        if 'libx264' in have:
            print('PASS  ffmpeg: %s (encoders: %s)' % (ff, ', '.join(have)))
        else:
            ok = False
            print('FAIL  ffmpeg: %s has no software encoder (found: %s)' % (ff, ', '.join(have)))
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  ffmpeg: %s' % e)
    try:
        adb = deploy.find_adb()
        r = subprocess.run([adb, 'version'], capture_output=True, text=True, env=deploy.ADB_ENV)
        print('PASS  adb: %s (%s)' % (adb, (r.stdout or '').splitlines()[0].strip()))
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  adb: %s' % e)
    try:
        mods = [m for m in deploy.MODS + ['natartos_loader.so', 'eyepiece_bridge', 'inject.sh']
                if not (deploy.DIST / m).is_file()]
        if mods:
            ok = False
            print('FAIL  receiver files missing: %s' % ', '.join(mods))
        else:
            print('PASS  receiver files for the goggles: %s' % deploy.DIST)
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  receiver files: %s' % e)
    if os.name == 'nt':
        # review t5a-s6 m3: the same OpenGL check process as --play360 (G7 proves the frozen child path with it);
        # one INFO line, PASS/FAIL unchanged, nothing of USB, adb or the goggles is touched
        try:
            gl = 'OpenGL for the 360 player: %s' % play360_gl_ready()
        except Exception as e:  # noqa: BLE001 - GLUnavailable or anything else: the refusal text, one line
            gl = 'OpenGL for the 360 player: %s' % (str(e).strip() or repr(e))
        print('INFO  %s' % ' '.join(gl.split()))
    if os.name == 'nt':
        import device_profiles
        import winpnp
        verdicts = {'unknown': 'model unknown (identity request only)', 'not_zv902': 'not Goggles 3'}
        for d in winpnp.dji_devices():           # PnP data only: nothing is opened or sent here
            layout = ' '.join(f'MI_{mi:02X}={tag}' for mi, tag in sorted(d['layout'].items())) or '-'
            model = device_profiles.lookup(d['code']).name if d['code'] else verdicts.get(d['verdict'], d['verdict'])
            print(f"INFO  DJI device {d['bus_name'] or '(no name)'} ({d['instance_id']}) "
                  f"port {d['port'] or '?'}: interfaces {layout} -> {model}")
        try:
            nodes = winpnp.list_goggles()
        except device_profiles.TwoGoggles as e:
            print(f'INFO  {e} - choose one with --goggles <name>')
            nodes = []
        m = winpnp.mode(nodes)
        if m == 'absent':
            print(absent_text(os.environ.get('SHRAMKO_GOGGLES')))
        else:
            print('PASS  goggles on USB, mode: %s' % m)
            print(winpnp.describe(nodes))
            try:
                g = goggles_usb.Goggles.open()
                print('PASS  USB link: %s' % g.driver)
            except goggles_usb.NoDriver as e:
                print('INFO  USB link: %s - the program sets it up on the first run' % e)
            except BaseException as e:  # noqa: BLE001
                print('INFO  USB link: %s' % e)
        print('INFO  DJI USB libraries on this PC: %s' % (', '.join(goggles_usb.libusb0_dlls()) or 'none (not needed)'))
    print('selfcheck: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


def absent_text(chosen):
    """Selfcheck line when no goggles are found; names the --goggles choice if one was given."""
    if chosen:
        return (f"INFO  goggles: no device named '{chosen}' is connected "
                '(the DJI device lines above show the names; pass one of them to --goggles)')
    return 'INFO  goggles: not connected right now (connect them and run the program)'


def bind_winusb_elevated(argv):
    """Entry point of the elevated copy: `--bind-winusb <instance id> <model> <result file>`."""
    inst, model, result = argv[0], argv[1], argv[2]
    lines = []
    code = 0
    try:
        import winpnp
        winpnp.bind_winusb(inst, model=model, log=lines.append)
        lines.append('OK')
    except BaseException as e:  # noqa: BLE001
        code = 1
        lines.append('ERROR: %s' % e)
    try:
        with open(result, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
    except OSError:
        pass
    return code


def setup_winusb(instance_id, model, why):
    """Bind Windows' own WinUSB driver to one interface of the goggles (asks for administrator rights)."""
    import tempfile
    import winpnp
    say()
    say('First run on this PC: the goggles need a one-time USB setup in Windows (no DJI software required).')
    say(ELEVATION_WAIT_LINE)
    log_only('driver setup for %s (%s): %s' % (instance_id, model, why))
    result = os.path.join(tempfile.gettempdir(), 'shramko-goggles-driver-%d.txt' % os.getpid())
    try:
        os.remove(result)
    except OSError:
        pass
    args = ['--bind-winusb', instance_id, model, result]
    if winpnp.is_admin():
        code = bind_winusb_elevated(args[1:])
    else:
        code = winpnp.run_elevated(args)
    text = ''
    try:
        text = open(result, encoding='utf-8').read()
        os.remove(result)
    except OSError:
        pass
    log_only('driver setup: exit=%r\n%s' % (code, text))
    if code == 0 and 'OK' in text:
        say('Driver is set up.')
        time.sleep(2)
        return True
    if isinstance(code, str):
        say(elevation_message(code, 'the driver was not set up'))
    else:
        say('Driver setup did not work: %s' % (text.strip().splitlines() or ['no details'])[-1])
    return False


ELEVATION_WAIT_LINE = ('Windows will now ask "Do you want to allow this app to make changes?" - click Yes. '
                       'The program waits about 2 minutes for your answer.')


def elevation_message(code, what):
    """One line for a run_elevated() result that is not an exit code; `what` says what did not happen."""
    import winpnp
    if code == winpnp.ELEVATION_DECLINED:
        return 'The Windows confirmation was declined (No), so %s.' % what
    if code == winpnp.ELEVATION_NO_ANSWER:
        return ('The Windows confirmation got no answer in time and closed by itself, so %s. '
                'Run the program again and click Yes.' % what)
    if code == winpnp.ELEVATION_UNFINISHED:
        return 'The step with administrator rights did not finish in time, so %s.' % what
    return 'Windows could not start the step with administrator rights, so %s.' % what


def restore_usb():
    """Undo setup_winusb: give the goggles' control interface back to Windows' normal driver choice.

    Needed only when DJI Assistant 2 is installed AFTER this program set up WinUSB and then does not
    see the goggles: with the node removed, Windows picks DJI's own driver on the next scan.
    """
    import winpnp
    nodes = [n for n in winpnp.list_goggles() if n['mi'] in (3, 4, 5, 6, 7) and (n['service'] or '').upper() == 'WINUSB']
    if not nodes:
        say('Nothing to undo: the goggles are not connected in their normal mode, or their USB interface is\n'
            'not on the WinUSB driver. Switch the goggles off and on, connect them and run this again.')
        return 0
    if not winpnp.is_admin():
        say(ELEVATION_WAIT_LINE)
        code = winpnp.run_elevated(['--restore-usb'])
        if code == 0:
            say('Done. DJI Assistant 2 can use the goggles again.')
        elif isinstance(code, str):
            say(elevation_message(code, 'nothing was changed'))
        else:
            say('Not changed: the step failed (exit code %s).' % code)
        return 0 if code == 0 else 1
    for n in nodes:
        subprocess.run(['pnputil', '/remove-device', n['id']], capture_output=True)
    time.sleep(1.5)
    subprocess.run(['pnputil', '/scan-devices'], capture_output=True)
    time.sleep(4)
    left = [n for n in winpnp.list_goggles() if n['mi'] == 4 and (n['service'] or '').upper() == 'WINUSB']
    return 1 if left else 0


class Fatal(Exception):
    """A problem the person has to act on; the message says what to do."""


HINT_AFTER_S = 12          # no goggles for this long: say what the PC sees and what to do
REMIND_EVERY_S = 60        # then one line every minute, so the window never looks dead
SILENT_HINT_S = 25         # on USB but not answering for this long: most likely switched off, charging

POWER_ON = 'press the power button once, then press it again and hold for 2 seconds'


def _ago(seconds):
    return '%d min' % (seconds // 60) if seconds >= 60 else '%d s' % seconds


class AbsentWait:
    """The goggles are not on USB. Keep the person informed instead of showing one line forever.

    Found out the hard way (2026-11-29): goggles that sleep, that are switched off, or that were
    switched on before the cable went in are completely silent on USB - Windows shows nothing at
    all, so the only thing a program can do is say so and say what to do.
    """

    def __init__(self, winpnp, first=True):
        self.winpnp = winpnp
        self.t0 = time.monotonic()
        self.hinted = False
        self.last_line = self.t0
        self.last_scan = 0.0
        self.baseline = {}
        self.told = {}
        try:
            self.baseline = winpnp.usb_devices()
        except Exception as e:  # noqa: BLE001
            log_only('USB list failed: %r' % e)
        say('Waiting for the goggles: switch DJI Goggles 3 on and connect them to this PC '
            'with the USB-C cable...' if first else
            'Waiting for the goggles to appear on USB again...')
        log_only('USB devices at this moment: %s'
                 % ('; '.join(winpnp.usb_label(n) for n in self.baseline.values()) or 'none'))

    def _new_devices(self, nodes):
        """Say once about every USB device that appeared while waiting and is not the goggles."""
        devs = self.winpnp.usb_devices(nodes)
        for key in [k for k in self.told if k not in devs]:
            del self.told[key]                      # unplugged: a new attempt is reported again
        for key, n in devs.items():
            if key in self.baseline or key in self.told:
                continue
            self.told[key] = n
            if self.winpnp.usb_failed(n):
                say('Windows noticed a device on a USB port just now but could not identify it ("%s").\n'
                    '  That is what a charge-only or damaged cable, a loose plug or a weak port looks like.\n'
                    '  Use the USB-C cable from the goggles\' box and a port on the PC itself.' % n['name'])
            elif n['vid'] == 0x2CA3:
                say('A DJI device appeared on USB, but it is not the goggles: %s.\n'
                    '  This program works with DJI Goggles 3.' % self.winpnp.usb_label(n))
            else:
                say('A USB device appeared, but it is not the goggles: %s.' % self.winpnp.usb_label(n))
        for key in [k for k in self.baseline if k not in devs]:
            del self.baseline[key]                  # was there at the start, gone now: report if it returns

    def _sees(self, nodes):
        """Lines describing what this PC sees on USB right now."""
        w = self.winpnp
        devs = w.usb_devices(nodes)
        lines = []
        dji = w.other_dji(nodes)
        if dji:
            lines.append('a DJI device that is not the goggles: %s' % ', '.join(w.usb_label(n) for n in dji))
        else:
            lines.append('no DJI device on any USB port')
        failed = [n for n in devs.values() if w.usb_failed(n)]
        if failed:
            lines.append('%d USB device(s) that Windows could not identify - a cable or port problem'
                         % len(failed))
        try:
            known = w.known_goggles()
        except Exception:  # noqa: BLE001
            known = []
        if known:
            lines.append('%s worked on this PC before, so the drivers are fine' % ' and '.join(known))
        else:
            lines.append('this PC has never seen DJI goggles on USB yet')
        return lines

    def tick(self):
        now = time.monotonic()
        if now - self.last_scan < 2.0:
            return
        self.last_scan = now
        try:
            nodes = self.winpnp.usb_nodes()
            self._new_devices(nodes)
            waited = now - self.t0
            if not self.hinted and waited >= HINT_AFTER_S:
                self.hinted = True
                self.last_line = now
                say()
                say('No goggles on USB after %d seconds. This PC sees right now:' % waited)
                for line in self._sees(nodes):
                    say('  - ' + line)
                say('What to do - leave the cable connected and put the goggles on:')
                say('  1. Their screen stays dark: they are switched off (goggles that nobody wears fall asleep\n'
                    '     and switch off after 10 minutes). Switch them on:\n'
                    '     %s.' % POWER_ON)
                say('  2. Their screen is lit, but this window still waits: switch the goggles off and on again\n'
                    '     with the cable connected. Goggles that were switched on before the cable went in keep\n'
                    '     their USB port in "phone" mode, and a PC does not see them at all.')
                say('  3. Still nothing: the cable or the port. Use the USB-C cable from the goggles\' box (a\n'
                    '     charge-only cable gives power and nothing else) and a port on the PC itself, not a hub.')
                say('This window keeps waiting and goes on by itself as soon as the goggles appear.')
                say()
            elif self.hinted and now - self.last_line >= REMIND_EVERY_S:
                self.last_line = now
                say('Still waiting for the goggles (%s). This PC sees %s.' % (_ago(waited), self._sees(nodes)[0]))
        except Exception as e:  # noqa: BLE001 - explaining must never stop the waiting
            log_only('wait hint failed: %r' % e)


def refuse_service_mode(info):
    """Fatal unless the device that answered is one service mode is allowed on (device-safety rule 2)."""
    import device_profiles
    if not (info.get('refused') or info.get('handshake_ok')):
        return                  # silent: nothing identified yet, nothing was sent beyond identification
    prof = device_profiles.lookup(info.get('device_id'))
    if info.get('refused') or not prof.service_mode_allowed:
        raise Fatal(f'{prof.name} found on USB. It is not supported yet, so this program left it as it is:\n'
                    f'  no service mode, nothing changed on the device. {device_profiles.SUPPORTED_TEXT}\n'
                    f'  {prof.why}')


def not_goggles3_text(bus_name, code):
    """The refusal for a DJI device known from PnP data as another model (nothing sent, no driver change)."""
    import device_profiles
    prof = device_profiles.lookup(code)
    name = prof.name if code else 'The DJI device %s' % (bus_name or '2CA3:0020')
    return (f'{name} found on USB. It is not a DJI Goggles 3, so this program leaves it as it is.\n'
            f'  {device_profiles.SUPPORTED_TEXT} Nothing was sent to it and its USB driver was not changed.\n'
            '  If a Goggles 3 is connected too, run again with --goggles <its name> (see --selfcheck).')


def adb_wait_text(adb, winpnp):
    """Why service mode did not come up after the wait: what was looked for and what was seen."""
    seen = getattr(adb, 'seen', None) or {}
    want = os.environ.get('SHRAMKO_GOGGLES')
    rows = seen.get('adb') or []
    g3 = [s for s, st, p in rows if p == 'e3t_zv902']
    if not want and not g3:
        return ('The goggles are in service mode but Windows did not attach them.\n'
                '  Unplug the USB cable, plug it in again and run this program again.')
    bus = seen.get('bus')
    if bus is None:
        try:
            bus = [(d['bus_name'] or d['instance_id'], winpnp.mode(d['nodes'])) for d in winpnp.dji_devices()]
        except Exception as e:  # noqa: BLE001 - the message must still come out
            log_only('listing the bus for the message failed: %r' % e)
            bus = []
    lines = ['The goggles were not found in service mode.',
             '  Looked for: %s' % (want or 'one DJI Goggles 3 (no --goggles given)'),
             '  On USB: %s' % (', '.join('%s (%s mode)' % b for b in bus) or 'no DJI device'),
             '  Over adb: %s' % (', '.join('%s %s product=%s' % (s, st, p or '?') for s, st, p in rows) or 'nothing')]
    if g3 and want:
        lines.append('  A DJI Goggles 3 answers over adb, but it could not be tied to %s: that name must be\n'
                     '  the only Goggles 3 in service mode. Check the name with --selfcheck.' % want)
    lines.append('  Unplug the USB cable, plug it in again and run this program again.')
    return '\n'.join(lines)


def _bind_allowed(nodes):
    """Service-mode driver setup only on a device PnP calls Goggles 3 or cannot classify."""
    import winpnp
    devs = winpnp.dji_devices(nodes)
    return not devs or devs[0]['verdict'] in ('zv902', 'unknown')


def reach_service_mode(adb, first=True):
    """Bring the goggles into service (ADB) mode whatever state the PC and goggles are in."""
    import device_profiles
    import goggles_usb
    import winpnp
    wait = None
    seen = False               # the goggles were on USB at least once during this call
    absent_since = None
    busy_rounds = 0
    silent_since = None
    silent_line = 0.0
    driver_tries = 0
    unsettled = 0
    odd_said = False
    adb_since = None
    adb_bound = False
    while True:
        try:
            if adb.find_goggles():      # only a serial whose getprop says e3t_zv902 (rule 2)
                if wait is not None:
                    say('The goggles are back on USB.')
                return
            nodes = winpnp.list_goggles()
        except device_profiles.TwoGoggles as e:
            want = os.environ.get('SHRAMKO_GOGGLES')
            if want:        # adb cannot tell two Goggles 3 apart: never a guess (device-safety rule)
                raise Fatal(f'Two or more DJI Goggles 3 are connected: {", ".join(e.names)}.\n'
                            f'  In service mode this program cannot tell which of them is {want}.\n'
                            f'  Unplug the other goggles (or switch them off) and run again with --goggles {want}.'
                            ) from None
            raise Fatal(f'Two or more DJI Goggles 3 are connected: {", ".join(e.names)}.\n'
                        f'  Run again with --goggles <name> to choose one, e.g. --goggles {e.names[0]}') from None
        m = winpnp.mode(nodes)
        if m == 'absent':
            now = time.monotonic()
            if absent_since is None:
                absent_since = now
            # The goggles leave USB for a few seconds on their own when they change mode; only a
            # longer absence (or never having seen them) is worth a line in the window.
            if wait is None and (not seen or now - absent_since > 5):
                wait = AbsentWait(winpnp, first and not seen)
            if wait is not None:
                wait.tick()
            adb_since = silent_since = None
            unsettled = 0
            time.sleep(1.0)
            continue
        absent_since = None
        seen = True
        if wait is not None:
            say('Goggles found on USB (%s).' % (winpnp.goggles_name(nodes) or 'DJI device 2CA3:0020'))
            wait = None
            time.sleep(2.0)            # let Windows finish attaching the interfaces
            continue
        if m == 'adb':
            if adb_since is None:
                adb_since = time.monotonic()
                say('Service mode is on. Waiting for Windows to attach it (the first time can take a minute)...')
            waited = time.monotonic() - adb_since
            node = next((n for n in nodes if n['mi'] == 2), None)
            if node and waited > 20 and not adb_bound and (node['problem'] or not node['service']) \
                    and _bind_allowed(nodes):
                adb_bound = True       # older Windows without the in-box ADB entry: bind WinUSB ourselves
                log_only('ADB interface has no driver:\n' + winpnp.describe(nodes))
                setup_winusb(node['id'], 'ADB Device', 'service-mode interface')
                adb.kill_server()
            elif waited > 45 and int(waited) % 30 == 0:
                adb.kill_server()      # a stale adb server sometimes misses a new device
            if waited > 150:
                log_only(winpnp.describe(nodes))
                raise Fatal(adb_wait_text(adb, winpnp))
            time.sleep(1.0)
            continue
        # stock mode: send the enable command over the control interface
        adb_since = None
        try:
            g = goggles_usb.Goggles.open()
        except goggles_usb.NotConnected:
            continue
        except goggles_usb.NotGoggles3 as e:
            if e.code:
                remember_device(device_profiles.lookup(e.code).name)    # contract 6, hook 2
            raise Fatal(not_goggles3_text(e.bus_name, e.code)) from None
        except goggles_usb.NoDriver as e:
            if e.verdict not in ('zv902', 'unknown'):     # never a driver change on another model
                raise Fatal(not_goggles3_text(winpnp.goggles_name(nodes), None)) from None
            # Right after plugging in, Windows is still attaching the interfaces and installing its
            # own drivers (on a PC that sees the goggles for the first time this takes a while).
            # Acting on a half-built device list would ask for a driver setup nobody needs.
            unsettled += 1
            if unsettled <= (20 if e.instance_id is None else 4):
                if unsettled == 6:
                    say('Windows is still setting up the goggles\' USB connection. Waiting...')
                time.sleep(1.5)
                continue
            log_only('no usable driver: %s\n%s' % (e, winpnp.describe(nodes)))
            if e.instance_id is None:
                # on USB for half a minute, but the control interface never showed up
                if not odd_said:
                    odd_said = True
                    say('Windows shows the goggles on USB, but without the interface this program talks to.\n'
                        '  Pull the USB-C cable out, wait 5 seconds and plug it in again.\n'
                        '  This window continues by itself.')
                time.sleep(3.0)
                continue
            driver_tries += 1
            if driver_tries <= 2 and setup_winusb(e.instance_id, 'WinUsb Device', str(e)):
                unsettled = 0
                continue
            raise Fatal('Windows has no working USB driver for the goggles and it could not be set up.\n'
                        '  Either run this program again and choose Yes in the Windows confirmation,\n'
                        '  or install DJI Assistant 2 (Consumer Drones Series) and run this program again:\n'
                        '  %s' % DJI_ASSISTANT)
        unsettled = 0
        if g.adb_mode:
            time.sleep(1.0)
            continue
        log_only('USB link: %s; interfaces: %s' % (g.driver, '; '.join(g.iface_summary)))
        try:
            info = g.detect()
        except goggles_usb.UsbBusy as e:
            busy_rounds += 1
            log_only('USB link busy: %s' % e)
            procs = winpnp.dji_assistant_processes()
            if procs and busy_rounds <= 3:
                say('DJI Assistant 2 is open and keeps the goggles to itself. Closing it...')
                closed, left = winpnp.close_dji_assistant()
                log_only('closed %d DJI Assistant process(es), %d left' % (closed, left))
                time.sleep(2.0)
                continue
            if busy_rounds == 1 or busy_rounds % 10 == 0:
                say('Another program is using the goggles over USB. Close DJI Assistant 2 and any other DJI '
                    'program - this window continues by itself.')
            if busy_rounds > 150:
                raise Fatal('Another program keeps the goggles busy. Close DJI Assistant 2, or restart the PC, '
                            'and run this program again.')
            time.sleep(2.0)
            continue
        refuse_service_mode(info)
        if not info.get('handshake_ok'):
            # On USB but silent. Seen live: goggles that are switched off while the cable is in sit in
            # a charging mode that still shows all the USB interfaces - and answers nothing.
            now = time.monotonic()
            if silent_since is None:
                silent_since = now
                silent_line = 0.0
                say('The goggles are connected but not answering yet (they may still be starting up). Waiting...')
            quiet = now - silent_since
            if quiet >= SILENT_HINT_S and not silent_line:
                silent_line = now
                say()
                say('The goggles are on USB but have been silent for %d seconds.' % quiet)
                say('  Most likely they are switched off and only charging: goggles that were left alone fall\n'
                    '  asleep and switch off after 10 minutes, and off-but-charging still looks connected.\n'
                    '  Switch them on: %s.\n'
                    '  If they are on and show their normal view, switch them off and on again.' % POWER_ON)
                log_only(winpnp.describe(nodes))
                say('This window keeps waiting and goes on by itself.')
                say()
            elif silent_line and now - silent_line >= REMIND_EVERY_S:
                silent_line = now
                say('Still no answer from the goggles (%s). Switch them on:\n  %s.' % (_ago(quiet), POWER_ON))
            time.sleep(2.0)
            continue
        silent_since = None
        model = info.get('model') or ('DJI goggles (%s)' % info.get('device_id'))
        say('%s, firmware %s - turning on service mode (temporary, until the goggles are switched off)...'
            % (model, info.get('firmware')))
        try:
            ok = g.enable(log=lambda s: log_only('    ' + s))
        except goggles_usb.UsbBusy:
            continue
        if not ok:
            raise Fatal('The goggles refused the service-mode command (firmware %s).\n'
                        '  Tell us the firmware version: %s' % (info.get('firmware'), ISSUES))
        time.sleep(2.0)


def environment_report():
    lines = ['Shramko Goggles Link %s%s' % (__version__, ' (single file)' if getattr(sys, 'frozen', False) else ''),
             'Windows: %s' % platform.platform(),
             'Processor: %s (%s logical cores)' % (platform.processor(), os.cpu_count())]
    if os.name == 'nt':
        try:
            import goggles_usb
            import winpnp
            lines.append('Graphics: %s' % '; '.join(winpnp.display_adapters()))
            lines.append('DJI USB libraries: %s' % (', '.join(goggles_usb.libusb0_dlls()) or 'none'))
            lines.append('DJI Assistant running: %s'
                         % (', '.join(n for _p, n, _x in winpnp.dji_assistant_processes()) or 'no'))
            everything = winpnp.usb_nodes()
            nodes = winpnp.list_goggles(everything)
            lines.append('Goggles on USB: %s %s\n%s' % (winpnp.mode(nodes), winpnp.goggles_name(nodes),
                                                        winpnp.describe(nodes)))
            lines.append('Other DJI devices on USB: %s'
                         % (', '.join(winpnp.usb_label(n) for n in winpnp.other_dji(everything)) or 'none'))
            lines.append('Goggles seen on this PC before: %s' % (', '.join(winpnp.known_goggles()) or 'none'))
        except Exception as e:  # noqa: BLE001
            lines.append('environment probe failed: %r' % e)
    return '\n'.join(lines)


SECOND_COPY_RC = 3        # contract 5: another copy runs; this one touched nothing
UNINSTALL_WAIT_S = 600    # Q6: --uninstall waits at most 10 min for the other copy to close
BUSY_MODES = ('--restore-usb', '--selfcheck', '--scan-report')


def take_instance_guard(argv):
    """Lane p131-a: one running copy per PC. Called once in main(), before the first USB, adb or goggles contact.

    Plain start and the busy modes: take the guard or exit with rc 3. --uninstall: wait (touching nothing) until
    the other copy is gone, at most UNINSTALL_WAIT_S; Ctrl+C or the time-out = rc 3. The guard (an OS object the
    kernel frees when this process dies) is kept for the process lifetime; no stop path ever reads it.
    """
    import instance_guard
    import notices
    mode = next((m for m in BUSY_MODES if m in argv), None)
    if mode is None and '--uninstall' in argv:
        mode = '--uninstall'
    guard = instance_guard.acquire(log=log_only)
    if guard is not None:
        return guard
    log_only('another copy of Shramko Goggles Link holds the one-copy guard; mode: %s' % (mode or 'stream'))
    if mode == '--uninstall':
        guard = instance_guard.wait_free(UNINSTALL_WAIT_S, lambda: say(notices.UNINSTALL_WAITS.rstrip()),
                                         log=log_only)
        if guard is not None:
            log_only('the other copy is gone; uninstall goes on')
            return guard
        log_only('uninstall: stopped waiting for the other copy (time-out or Ctrl+C)')
        say(notices.UNINSTALL_NOT_DONE.rstrip())     # UNINSTALL_WAITS promised removal; say it did not happen
    elif mode is None:
        say(notices.ALREADY_RUNNING.rstrip())
    else:
        say(notices.BUSY_OTHER_MODE.replace('{mode}', mode).rstrip())
    raise SystemExit(SECOND_COPY_RC)


def main():
    argv = dropped_video(sys.argv[1:])   # contract 15: a video dropped on the program plays in 360
    if argv[:1] == ['--bind-winusb']:
        raise SystemExit(bind_winusb_elevated(argv[1:]))
    unknown = check_argv(argv)
    if unknown is not None:
        say(usage())
        raise SystemExit(f'unknown option {unknown!r}: nothing was started')
    if '--help' in argv or '-h' in argv:
        say(usage())
        return
    import notices
    if '--about' in argv:
        say(notice(notices.ABOUT) or f'Shramko Goggles Link {__version__}, AGPL-3.0-or-later. Source: {ISSUES[:-7]}')
        return
    if '--goggles' in argv:
        k = argv.index('--goggles')
        if k + 1 >= len(argv):
            raise SystemExit('--goggles needs the USB name of the goggles (see --selfcheck)')
        os.environ['SHRAMKO_GOGGLES'] = argv[k + 1]     # read by winpnp.pick_device / Goggles.open
    start_log()
    if '--version' in argv:
        say(__version__)
        return
    options = stream_options(argv)       # a missing value stops here, before anything is started
    probe = latprobe_options(argv, options)   # contract 14: a wrong probe value stops here too
    checked = sender_args(argv, options)   # t2-w r2 M1: the sender's own parse, before the goggles
    monitor_option(argv, options, checked)   # t2-w r1 M1: an unknown --monitor stops here, before the goggles
    play360_info = play360_option(checked)   # contract 15: no file / not a 360 video stops here, before the goggles
    if any(f in argv for f in REPORT_FLAGS):   # contract 9: no USB, no adb, no goggles, no elevation
        if '--tune-full' in argv:        # it starts measuring ffmpeg runs: one copy per PC first
            take_instance_guard(argv)
        import eyepiece_pc
        args = eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
        raise SystemExit(eyepiece_pc.tuning_report(args, out=say) or 0)
    take_instance_guard(argv)            # one copy per PC: decided here, before any USB, adb or goggles contact
    if '--restore-usb' in argv:
        raise SystemExit(restore_usb())
    if '--selfcheck' in argv:
        raise SystemExit(selfcheck())
    if '--scan-report' not in argv and '--uninstall' not in argv:
        options = tune_before_goggles(options)   # review bb r1 M1: measure before any goggles contact

    import deploy_goggles3 as deploy
    import eyepiece_pc

    show_start_notice()                  # printed before any packet or write to goggles; asks nothing
    if '--scan-report' not in argv and '--uninstall' not in argv:
        update_check_at_start(argv)      # contract 6, hook 1: plain stream start only
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW('Shramko Goggles Link %s' % __version__)
            quick_edit_off(ctypes.windll.kernel32)
        except Exception:  # noqa: BLE001
            pass
    log_only(environment_report())
    adb = deploy.Adb(deploy.find_adb())
    if '--scan-report' in argv:          # read-only SELinux report for volunteers: never writes
        reach_service_mode(adb)
        deploy.scan_report(adb, log=say)
        say('Nothing was changed on the goggles. Send the line above and the report file named below.')
        return
    import deadman                       # window closed / log-off / shutdown: tell the goggles to stop (t1-d)
    deadman.install(adb, active=lambda: deadman.session_active(deploy.SESSION), log=log_only)
    if '--uninstall' in argv:            # remove our files from the goggles; the rest resets on power-off
        reach_service_mode(adb)
        say('Service mode is on. Removing the receiver files from the goggles...')
        try:
            deploy.uninstall(adb, log=say)
        except deploy.SelinuxWriteMismatch as e:
            import notices
            raise Fatal(f'Uninstall stopped for safety: {e}\n'
                        f'{notices.RECOVERY or "  Switch the goggles off and on."}') from e
        return
    if BUTTONS_FLAG in argv:             # lane b2: one calm line, stream start only
        import notices
        say(notices.BUTTONS_EXPERIMENTAL.replace('{issues}', ISSUES).rstrip())
        log_only('goggles buttons: on (--goggles-buttons, bridge -b)')
    stream_args = ['--source', 'desktop', '--keyframe-seconds', '1', '--headtrack', '--quiet']
    stream_args += options
    args = eyepiece_pc.parse_args(stream_args)
    args.play360_info = play360_info     # contract 15: the sender does not probe the file again
    state = {'n': 0}
    if probe:                            # the sender runs in this process: GGL_LATPROBE_SESSION reaches it as set
        log_only('latency probe: stops %g s after the picture, run folder %s, session %s'
                 % (probe[0], probe[1], os.environ.get(LATPROBE_SESSION_ENV) or '(none: %s not set)'
                    % LATPROBE_SESSION_ENV))

    def on_stats(line):
        state['n'] += 1
        console_status(line)
        if state['n'] % 10 == 1:
            log_only(line)

    def on_picture(capture, encoder, fps, stats):
        say()
        say('READY: the goggles are showing your screen (%d frames on their display so far).' % stats['shown'])
        say(READY_STOP_BUTTONS if BUTTONS_FLAG in argv else READY_STOP)
        say()
        log_only('picture confirmed: %s + %s at %d fps' % (capture, encoder, fps))
        if probe and not state.get('probe_clock'):
            # contract 14: N s of picture from here; the sender's loop then ends with 'probe done' and returns
            # normally, so its on_stop and this main()'s finally do the same checked stop as Ctrl+C
            state['probe_clock'] = True
            args.latprobe_deadline = time.monotonic() + probe[0]
            log_only('latency probe: the picture is up, stopping in %g s' % probe[0])

    args.on_stats = on_stats
    args.on_picture = on_picture
    args.on_goggles_log = lambda line: log_only('[goggles] ' + line)
    args.on_progress = _progress                                         # quiet steps keep the keep-alive going
    def stop_once():
        """Contract 3 stop hook; also the launcher's own finally, so quitting never depends on the
        sender calling on_stop. Does nothing when nothing of ours runs and SELinux was not written."""
        if (deploy.SESSION.get('receiver_started') or deploy.SESSION.get('selinux_wrote')
                or deploy.SESSION.get('unrestorable')):
            deploy.stop_receiver(adb, log=log_only, warn=say)   # RECOVERY reaches the console

    args.on_stop = stop_once                                             # contract 3
    args.health_probe = lambda: deploy.read_health(adb)                  # contract 2
    try:
        stream_rounds(argv, adb, args, deploy, eyepiece_pc)
    finally:
        stop_once()


def stream_rounds(argv, adb, args, deploy, eyepiece_pc):
    """Deploy and stream until the user quits; redeploys after the goggles come back."""
    rounds = 0
    buttons = BUTTONS_FLAG in argv       # without it: bridge without -b, Back never ends the program (as 1.3.0)
    while True:
        rounds += 1
        reach_service_mode(adb, first=(rounds == 1))
        if rounds == 1:
            import device_profiles
            remember_device(device_profiles.lookup('zv902').name)   # contract 6, hook 2: Goggles 3 confirmed
        say('Service mode is on. Installing the receiver in the goggles...')
        try:
            if buttons:
                deploy.deploy(adb, log=log_only, warn=say, buttons=True)
            else:
                deploy.deploy(adb, log=log_only, warn=say)              # the 1.3.0 call
        except deploy.SelinuxWriteMismatch as e:     # never retried: no second /dev/mem write
            import notices
            raise Fatal(f'Setting up the receiver stopped for safety: {e}\n'
                        f'{notices.RECOVERY or "  Switch the goggles off and on."}') from e
        except (RuntimeError, SystemExit) as e:
            if not adb.find_goggles() and rounds < 5:
                say('The goggles went away during setup. Starting over...')
                time.sleep(2)
                continue
            raise Fatal('Setting up the receiver in the goggles failed: %s\n'
                        '  Switch the goggles off and on, connect them again and run this program again.\n'
                        '  If it repeats, send us the report file named below - it has the firmware version.' % e)
        if buttons and rounds > 1:       # the cable came back: the new bridge took the buttons again
            say('The receiver on the goggles holds the goggles buttons again (--goggles-buttons).')
        say('Receiver is running. Starting the picture...')
        try:
            eyepiece_pc.run(args, log=say)
            return
        except eyepiece_pc.GogglesLost as e:
            if buttons and ended_on_goggles(deploy, adb):   # contract 2: Back on the goggles = a normal stop
                import notices
                say()
                say((getattr(notices, 'BACK_STOPPED', '') or BACK_STOPPED_TEXT).rstrip())
                return                                   # main()'s finally: stop_once() does the checked stop
            say()
            say('The connection to the goggles ended (%s).' % e)
            if '--once' in argv or getattr(args, 'latprobe', 0):   # a probe never measures a second connection
                return
            say('Leave this window open: the picture comes back by itself when the goggles are there again.')
            time.sleep(3)
        except eyepiece_pc.StreamError as e:
            if getattr(args, 'play360', None):     # review t5a-s5 m4: the 360 player's own failure text
                raise Fatal('%s\n  The 360 player stopped on this PC. Try another video file, or update the graphics driver and run this program again.'
                            % e)
            raise Fatal('%s\n  This PC could not encode the screen. Update the graphics driver and run this '
                        'program again.' % e)


def _owns_console():
    """True when this program got its own console window (double-click), not a terminal."""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        buf = (ctypes.c_uint * 8)()
        n = ctypes.windll.kernel32.GetConsoleProcessList(buf, 8)
        # a frozen onefile build runs as bootloader + child, both on the console
        return 0 < n <= (2 if getattr(sys, 'frozen', False) else 1)
    except Exception:  # noqa: BLE001
        return False


def _stop_bundled_adb():
    """Stop the adb server that runs from this build's own temp folder, if any.

    Left running, it keeps that folder (bundled ffmpeg, adb: ~150 MB) from being removed at exit.
    An adb server the user started from elsewhere is left alone.
    """
    base = getattr(sys, '_MEIPASS', None)
    if not base:
        return
    adb = os.path.join(base, 'adb.exe')
    if not os.path.isfile(adb):
        return
    try:
        import winpnp
        mine = [pid for pid, name in winpnp._processes()
                if name.lower() == 'adb.exe' and winpnp._process_path(pid).lower().startswith(base.lower())]
        if mine:
            subprocess.run([adb, 'kill-server'], capture_output=True, timeout=15)
    except Exception:  # noqa: BLE001
        pass


def run():
    code = 0
    try:
        main()
    except KeyboardInterrupt:
        say('\nStopped.')
    except SystemExit as e:
        if isinstance(e.code, int) or e.code is None:
            code = e.code or 0
        else:
            code = 1
            say('\nProblem: %s' % e.code)
    except Fatal as e:
        code = 1
        say('\nProblem: %s' % e)
    except Exception as e:  # noqa: BLE001
        code = 1
        import traceback
        log_only(traceback.format_exc())
        say('\nUnexpected problem: %s' % e)
    _stop_bundled_adb()
    if code == SECOND_COPY_RC and sys.argv[1:2] != ['--bind-winusb']:
        # contract 5: nothing went wrong here; no report hint, nothing to press; an own window closes by itself
        if _owns_console():
            try:
                time.sleep(10)
            except KeyboardInterrupt:
                pass
    elif code and sys.argv[1:2] != ['--bind-winusb']:
        if LOG['path']:
            say('\nA report of this run was saved here:\n  %s' % LOG['path'])
            say('If it keeps happening, send that file to us: %s' % ISSUES)
        if _owns_console():
            try:
                input('\nPress Enter to close this window...')
            except (EOFError, KeyboardInterrupt):
                pass
    return code


if __name__ == '__main__':
    # first: in the frozen build the OpenGL check process (play360_gl_ready) starts this same exe; there
    # freeze_support() runs the check and exits, so the child never reaches run() (no launcher, no goggles)
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(run())
