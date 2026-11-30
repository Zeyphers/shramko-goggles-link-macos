"""macOS menu bar icon: picture mode, virtual screen values, capture source (a screen or one window).

Runs on the main thread (AppKit needs it) while the stream runs in another; reads and changes the
live settings in eyepiece_pc.CURRENT['screen'], which saves them to the settings file.

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import signal
import subprocess
import time

import rumps
from AppKit import NSApplication
from PyObjCTools import AppHelper

import eyepiece_pc
import world_screen as ws

GROUP_STARTS = ('x', 'predict_ms')        # a separator before these sliders


def stop():
    """End the menu loop from any thread; the program then exits normally."""
    AppHelper.callAfter(AppHelper.stopEventLoop)


class Menu(rumps.App):
    def __init__(self, icon):
        super().__init__('Goggles', icon=icon, quit_button=None)
        self.status = rumps.MenuItem('Starting...')
        self.mirror = rumps.MenuItem('Mirror (fills the view)', callback=lambda _: self._mode('mirror'))
        self.world = rumps.MenuItem('Fixed in space', callback=lambda _: self._mode('world'))
        self.values = {}
        items = [self.status, None, self.mirror, self.world,
                 rumps.MenuItem('Recenter', callback=lambda _: self._key('r')), None]
        for name, (label, lo, hi, _step, _unit) in ws.RANGES.items():
            if name in GROUP_STARTS:
                items.append(None)
            title = rumps.MenuItem(label)          # no callback: a plain label above its slider
            slider = rumps.SliderMenuItem(value=ws.DEFAULTS[name], min_value=lo, max_value=hi,
                                          callback=lambda sender, n=name: self._slide(n, sender),
                                          dimensions=(240, 22))
            self.values[name] = (title, slider)
            items += [title, slider]
        self.capture = rumps.MenuItem('Capture')
        items += [None, self.capture, None,
                  rumps.MenuItem('Reset to defaults', callback=self._reset),
                  rumps.MenuItem('Open settings file', callback=self._open_settings),
                  rumps.MenuItem('Stop and quit', callback=lambda _: stop())]
        self.menu = items
        self._listed = None
        self._listed_at = 0.0
        self._hidden_dock = False
        rumps.Timer(self._tick, 0.5).start()

    @staticmethod
    def screen():
        return eyepiece_pc.CURRENT['screen']

    def _key(self, k):
        if self.screen():
            ws.adjust(self.screen(), k)
            self._refresh()

    def _slide(self, name, slider):
        s = self.screen()
        if s:
            s.set(name, slider.value)
            self._label(name, s)

    def _reset(self, _):
        if self.screen():
            self.screen().reset()
            self._refresh()

    def _label(self, name, s):
        label, _lo, _hi, step, unit = ws.RANGES[name]
        digits = 0 if step >= 1 else (1 if step >= 0.1 else 2)
        self.values[name][0].title = '%s: %.*f%s' % (label, digits, getattr(s, name), unit)

    def _mode(self, mode):
        s = self.screen()
        if s and s.mode != mode:
            ws.adjust(s, 'm')
            self._refresh()

    def _source(self, display=None, window=None):
        s = self.screen()
        if not s:
            return
        s.window = window
        if window is None:
            s.display, s.crop = display, None
        s.track()
        s.save()
        self._listed = None            # redraw the checkmarks
        self._refresh()

    def _open_settings(self, _):
        s = self.screen()
        if s:
            s.save()
        subprocess.run(['open', '-t', str(ws.SETTINGS)])

    def _tick(self, _):
        if not self._hidden_dock:      # first tick: menu bar only (no Dock icon), our own Ctrl+C
            NSApplication.sharedApplication().setActivationPolicy_(1)
            signal.signal(signal.SIGINT, lambda *_: stop())    # replaces rumps' handler, which kills the app
            self._hidden_dock = True
        s = self.screen()
        if not s:
            return
        s.reload_if_edited()
        s.track()
        self._refresh()
        if time.monotonic() - self._listed_at > 3:
            self._list_sources(s)

    def _refresh(self):
        s = self.screen()
        if not s:
            return
        self.status.title = s.describe()[:70]
        self.mirror.state = s.mode == 'mirror'
        self.world.state = s.mode == 'world'
        for name, (_title, slider) in self.values.items():
            self._label(name, s)
            if abs(slider.value - getattr(s, name)) > 1e-6:
                slider.value = getattr(s, name)

    def _list_sources(self, s):
        self._listed_at = time.monotonic()
        shown = [('d', i, 'Whole screen %d (%dx%d)' % ((i + 1,) + ws.display_info(i)[:2]))
                 for i in range(len(ws.displays()))]
        seen = set()
        for n, label in ws.windows():     # menu items are keyed by title: keep them unique
            label = 'Window: ' + label if label not in seen else 'Window: %s (%d)' % (label, n)
            seen.add(label[8:])
            shown.append(('w', n, label))
        key = (shown, s.window, s.display)
        if key == self._listed:
            return
        self._listed = key
        if self.capture._menu is not None:
            self.capture.clear()
        for kind, v, label in shown:
            if kind == 'd':
                item = rumps.MenuItem(label, callback=lambda _, i=v: self._source(display=i))
                item.state = s.window is None and s.display == v
            else:
                item = rumps.MenuItem(label, callback=lambda _, n=v: self._source(window=n))
                item.state = s.window == v
            self.capture.add(item)


def run(icon):
    """Show the icon and block until stop() or Ctrl+C."""
    from Foundation import NSActivityLatencyCritical, NSActivityUserInitiated, NSProcessInfo
    # As a menu bar app macOS would App Nap us (timers and threads throttled) whenever we are not in front.
    activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
        NSActivityUserInitiated | NSActivityLatencyCritical, 'streaming to the goggles')
    import atexit
    # AppKit's terminate ends the process with C exit(), skipping Python's exit handlers (capture
    # ffmpeg would be orphaned, the terminal left in single-key mode): run them first.
    rumps.events.before_quit.register(lambda: print('\nStopped.', flush=True))
    rumps.events.before_quit.register(atexit._run_exitfuncs)
    Menu(icon).run()
    NSProcessInfo.processInfo().endActivity_(activity)
