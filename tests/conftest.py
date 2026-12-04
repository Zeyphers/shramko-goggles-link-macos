"""Test setup: make orchestrator/ and eyepiece-pc/ importable as flat modules.

Tests use plain asserts; pytest is only the runner (gate G4).
Tests never open USB devices and never call adb against a real device.
"""
import os
import sys
import threading

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _sub in ('orchestrator', 'eyepiece-pc'):
    _p = os.path.join(_ROOT, _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)


# Lead 22 (CI run 47334490316): a background thread of the program must end inside the test that started it and
# never use the owner's own folders. update-check GETs the feed after 0-30 s of jitter; started by a launcher test
# with the real %LOCALAPPDATA% it outlived that test and its GETs reached the next test's recorded transport.
_NET_THREADS = ('update-check', 'feedback-queue', 'feedback-post')
_STARTED = []                  # (thread, folder it uses or None)
_REAL_START = threading.Thread.start


def _thread_folder(t):
    """The folder the thread reads and writes: update-check's state file, the queue flush's base."""
    if t.name == 'update-check':
        args = getattr(t, '_args', ())
        return os.path.dirname(str(args[1])) if len(args) > 1 else None
    if t.name == 'feedback-queue':
        base = (getattr(t, '_kwargs', None) or {}).get('base')
        return str(base) if base else os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return None


def _recording_start(self):
    if self.name in _NET_THREADS:
        _STARTED.append((self, _thread_folder(self)))
    return _REAL_START(self)


threading.Thread.start = _recording_start


@pytest.fixture(autouse=True)
def _program_threads_end_in_their_test(tmp_path_factory):
    """Every update-check / report thread a test starts is joined at its end (bounded) and used only pytest's own
    temporary folders: a thread left alive or one on the owner's folder fails the test that started it."""
    _STARTED[:] = []
    yield
    started, _STARTED[:] = list(_STARTED), []
    base = os.path.normcase(os.path.abspath(str(tmp_path_factory.getbasetemp())))
    bad = []
    for t, folder in started:
        if folder is not None and not os.path.normcase(os.path.abspath(folder)).startswith(base):
            bad.append('%s used %s (not a test folder)' % (t.name, folder))
        t.join(35)
        if t.is_alive():
            bad.append('%s still running after the test' % t.name)
    assert not bad, bad


@pytest.fixture(autouse=True)
def _no_deadman_left_from_another_test():
    """deadman.current() is the last Deadman made in the process; a test sees only the one it makes itself."""
    dm = sys.modules.get('deadman')
    if dm is not None and hasattr(dm, '_CURRENT'):
        dm._CURRENT[:] = []
    if dm is not None and hasattr(dm, 'STOPPING'):
        dm.STOPPING.clear()          # fix D6: a test that fired a Deadman (fake exit) must not park the next one
    yield
    dm = sys.modules.get('deadman')
    if dm is not None and hasattr(dm, 'STOPPING'):
        dm.STOPPING.clear()


@pytest.fixture(autouse=True)
def _display_note_in_tmp(tmp_path):
    """web360 L5 (chat 21): the launcher calls eyepiece_pc.display_startup at its start; in tests it reads a note
    under tmp_path (never the owner's %LOCALAPPDATA% note) and runs again in every test."""
    try:
        import eyepiece_pc as ep
    except Exception:  # noqa: BLE001 - a test without the sender's imports
        ep = None
    if ep is None or not hasattr(ep, 'DISPLAY_STATE_PATH'):
        yield
        return
    old = ep.DISPLAY_STATE_PATH, list(ep._DISPLAY_STARTUP), getattr(ep, 'WEB360_OS', None)
    ep.DISPLAY_STATE_PATH = str(tmp_path / 'web360-display-none.json')
    ep._DISPLAY_STARTUP[:] = []
    if old[2] is not None:
        ep.WEB360_OS = True     # t3-ci: the logic of --web360 is tested on every OS; its refusal elsewhere has its own test
    yield
    ep.DISPLAY_STATE_PATH = old[0]
    ep._DISPLAY_STARTUP[:] = old[1]
    if old[2] is not None:
        ep.WEB360_OS = old[2]


@pytest.fixture(autouse=True)
def _one_copy_guard_freed_after_each_test():
    """The launcher keeps its one-copy guard (orchestrator/instance_guard.py) for the life of the process; the
    kernel frees it when the process ends. Tests start the launcher many times inside one pytest process. On
    Windows that works by itself: a named mutex can be taken again by the thread that owns it. On Linux and macOS
    a second flock() on the lock file is refused even inside the same process, so the next launcher test would
    get "already running" (exit code 3). Free what a test left behind; the program itself is not changed."""
    yield
    for name, mod in list(sys.modules.items()):
        if name.split('.')[-1] == 'instance_guard':
            for guard in list(getattr(mod, '_HELD', ())):
                guard.release()
