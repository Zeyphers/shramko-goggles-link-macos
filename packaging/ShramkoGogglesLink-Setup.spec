# -*- mode: python ; coding: utf-8 -*-
# Single-file installer ShramkoGogglesLink-Setup-<version>.exe (PyInstaller 6.x, console app).
# Build from the repo root: powershell -ExecutionPolicy Bypass -File scripts\build_onefile.ps1
# Part of Shramko Goggles Link (AGPL-3.0-or-later).
#
# The version is read from __version__ in shramko_goggles_link.py - the one place it is written.
# It goes into the file name, into the Windows version resource and into the program's first line.
#
# Programs bundled next to the launcher (run as separate processes, not linked):
#   SHRAMKO_FFMPEG   ffmpeg.exe with h264_nvenc + ddagrab (a GPL build)
#   SHRAMKO_ADB_DIR  Android platform-tools folder with adb.exe, AdbWinApi.dll, AdbWinUsbApi.dll
# goggles-mods/dist comes from goggles-mods/build.sh (unmodified natartos PR #5 sources, see THIRD_PARTY.md).
import os
import re
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))
FFMPEG = os.environ.get('SHRAMKO_FFMPEG') or os.path.join(
    ROOT, 'installer-out', 'dist', 'ShramkoGogglesLink', '_internal', 'ffmpeg.exe')
ADB_DIR = os.environ.get('SHRAMKO_ADB_DIR') or r'C:\dev\_tools\platform-tools'

with open(os.path.join(ROOT, 'shramko_goggles_link.py'), encoding='utf-8') as _f:
    VERSION = re.search(r"^__version__ = '(\d+)\.(\d+)\.(\d+)'", _f.read(), re.M).groups()
VER = '.'.join(VERSION)
NAME = 'ShramkoGogglesLink-Setup-' + VER

# Windows version resource, generated from the template so the numbers cannot drift apart.
with open(os.path.join(ROOT, 'packaging', 'version_info.txt'), encoding='utf-8') as _f:
    _info = _f.read().replace('{VERSION}', VER).replace('{VERSION_TUPLE}', ', '.join(VERSION) + ', 0')
os.makedirs(os.path.join(ROOT, 'installer-out'), exist_ok=True)
VERSION_FILE = os.path.join(ROOT, 'installer-out', 'version_info.generated.txt')
with open(VERSION_FILE, 'w', encoding='utf-8') as _f:
    _f.write(_info)

hiddenimports = ['_paths', 'goggles_usb', 'deploy_goggles3', 'duml', 'eyepiece_pc', 'ep_protocol', 'annexb',
                 'winpnp', 'winreg', 'deadman', 'update_notice']
# Imported inside functions (T1/T2): without them the built file says "autotune not available" and the
# one-copy guard, notices and device profiles depend on PyInstaller's guess. tests/test_spec_hiddenimports.py
# checks that every in-repo module the launcher can reach is listed here.
hiddenimports += ['device_profiles', 'instance_guard', 'notices', 'bridge_goggles2', 'n3_report',  # orchestrator
                  'autotune', 'gpu_probe', 'settings', 'capture_base', 'capture_win',  # eyepiece-pc (t2-a, t2-b)
                  'latency', 'health', 'flvdemux',
                  'latprobe', 'analyze', 'marker', 'clockfit', '_lp_paths',
                  'fake_receiver']                                                      # tools/latprobe (t2-c, --tune-full)
hiddenimports += ['feedback', 'foreground', 'timeline']   # t3-d: report a problem (orchestrator, eyepiece-pc)
# t5-a's 360 player (contract 15): the sender imports vr360.backend; the player and its parts load with --play360
hiddenimports += ['vr360', 'vr360.backend', 'vr360.player', 'vr360.decode', 'vr360.gl_view', 'vr360.view_math',
                  'vr360.audio_win', 'vr360.pose_predict']
# web360: lane t3-a stage 4; the sender imports web360.session and web360.browser with --web360
hiddenimports += ['web360', 'web360.session', 'web360.sites', 'web360.proof', 'web360.browser', 'web360.cdp_ws',
                  'web360.display', 'web360.posestep', 'web360.predict']
hiddenimports += collect_submodules('usb')
# moderngl picks its GL context backend (glcontext.wgl) by name at run time: collect both packages whole.
# Build environment: pip install moderngl (brings glcontext); licences in packaging/licenses/ (MIT).
hiddenimports += collect_submodules('moderngl') + collect_submodules('glcontext')
# Build check (review t5a-s5 m5): without these the exe would refuse every 360 video; stop the build instead.
_gl_missing = [n for n in ('moderngl', 'moderngl.mgl', 'glcontext', 'glcontext.wgl') if n not in hiddenimports]
if _gl_missing:
    raise SystemExit('build stopped: %s not collected; run "pip install moderngl" in the build Python'
                     % ', '.join(_gl_missing))

# --- goggles-bridge (begin) ---
# The --experimental-bridge path (Goggles 2 / Integra) runs goggles-bridge (GPL-3.0, unmodified) from the bundle.
# Source: SHRAMKO_GOGGLES_BRIDGE, else _upstream/goggles-bridge filled by scripts\fetch_upstreams.ps1 at the pin.
# bridge_goggles2.bundle_datas runs the loader's own check (verified_sources against
# orchestrator/goggles_bridge.sha256): a changed, missing or extra file stops the build. Only the files the
# manifest lists go in (with the manifest), under goggles-bridge/; their imports become hidden imports
# (PyInstaller does not read data files), those the build Python cannot find (macOS-only, the GUI) left out.
import importlib.util
import sys
sys.path.insert(0, os.path.join(ROOT, 'orchestrator'))
import bridge_goggles2 as _bridge
try:
    BRIDGE_DATAS, _bridge_imports = _bridge.bundle_datas(os.environ.get(_bridge.UPSTREAM_ENV) or None)
except _bridge.BridgeError as _e:
    raise SystemExit('build stopped: %s' % _e)


def _importable(name):
    try:
        return importlib.util.find_spec(name.split('.')[0]) is not None and importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


hiddenimports += [n for n in _bridge_imports if _importable(n)]
# --- goggles-bridge (end) ---

a = Analysis(
    [os.path.join(ROOT, 'shramko_goggles_link.py')],
    pathex=[os.path.join(ROOT, 'orchestrator'), os.path.join(ROOT, 'eyepiece-pc'),
            os.path.join(ROOT, 'tools', 'latprobe')],
    binaries=[
        (FFMPEG, '.'),
        (os.path.join(ADB_DIR, 'adb.exe'), '.'),
        (os.path.join(ADB_DIR, 'AdbWinApi.dll'), '.'),
        (os.path.join(ADB_DIR, 'AdbWinUsbApi.dll'), '.'),
    ],
    datas=[(os.path.join(ROOT, 'goggles-mods', 'dist'), 'goggles-mods/dist'),
           (os.path.join(ROOT, 'packaging', 'licenses'), 'licenses')] + BRIDGE_DATAS,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                      # UPX-packed files get flagged by antivirus far more often
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    icon=os.path.join(ROOT, 'packaging', 'icon', 'shramko-goggles-link.ico'),
    version=VERSION_FILE,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
