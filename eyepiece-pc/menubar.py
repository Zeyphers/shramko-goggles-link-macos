"""macOS menu bar icon: picture mode, virtual screen sliders, capture source (a screen or one window).

Runs on the main thread (AppKit needs it) while the stream runs in another; reads and changes the
live settings in eyepiece_pc.CURRENT['screen'], which saves them to the settings file. rumps runs
the status item; the rows are native AppKit views (labels, sliders, a segmented control).

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import signal
import subprocess
import time

import objc
import rumps
from AppKit import (NSApplication, NSColor, NSControlSizeSmall, NSFont, NSImage, NSMenuItem, NSScreen,
                    NSSegmentedControl, NSSlider, NSTextAlignmentRight, NSTextField, NSView)
from Foundation import NSMakeRect, NSObject
from PyObjCTools import AppHelper

import eyepiece_pc
import world_screen as ws

WIDTH, PAD = 300, 14                      # row width, left/right inset matching menu item text
SECTIONS = [('Screen', ('size', 'curve')), ('Position', ('x', 'y', 'z')), ('Tracking', ('predict_ms', 'fov'))]
SHORT = dict(size='Size', curve='Curve', x='Left – right', y='Down – up', z='Distance',
             predict_ms='Prediction', fov='Lens field of view')


def stop():
    """End the menu loop from any thread; the program then exits normally."""
    AppHelper.callAfter(AppHelper.stopEventLoop)


def symbol(name, fallback=None):
    img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    if img is None and fallback:
        img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(fallback, None)
    return img


def display_name(i):
    """'Built-in Retina Display', 'LG ULTRAWIDE', ... for display index i."""
    did = ws.displays()[i]
    for scr in NSScreen.screens():
        if scr.deviceDescription().get('NSScreenNumber') == did:
            return scr.localizedName()
    return 'Display %d' % (i + 1)


class _Action(NSObject):
    """Target/action trampoline from an AppKit control to a Python callable."""

    def initWithCallback_(self, callback):
        self = objc.super(_Action, self).init()
        if self is not None:
            self.callback = callback
        return self

    def fire_(self, sender):
        self.callback(sender)


class _Row:
    """Anything rumps can put in a menu: it only needs `_menuitem`."""

    def __init__(self, item):
        self._menuitem = item


def _view_row(view):
    item = NSMenuItem.alloc().init()
    item.setView_(view)
    return _Row(item)


def _label(text, frame, size=13, weight=0.0, color=None, right=False, digits=False):
    f = NSTextField.labelWithString_(text)
    f.setFrame_(frame)
    f.setFont_(NSFont.monospacedDigitSystemFontOfSize_weight_(size, weight) if digits
               else NSFont.systemFontOfSize_weight_(size, weight))
    if color is not None:
        f.setTextColor_(color)
    if right:
        f.setAlignment_(NSTextAlignmentRight)
    return f


class SliderRow:
    """Name on the left, value on the right, slider underneath."""

    def __init__(self, name, on_change):
        _label_text, lo, hi, _step, _unit = ws.RANGES[name]
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 44))
        self.title = _label(SHORT[name], NSMakeRect(PAD, 23, 180, 17))
        self.value = _label('', NSMakeRect(WIDTH - PAD - 90, 23, 90, 17), size=12,
                            color=NSColor.secondaryLabelColor(), right=True, digits=True)
        self.slider = NSSlider.sliderWithValue_minValue_maxValue_target_action_(ws.DEFAULTS[name], lo, hi, None, None)
        self.slider.setFrame_(NSMakeRect(PAD - 2, 3, WIDTH - 2 * PAD + 4, 20))
        self.slider.setControlSize_(NSControlSizeSmall)
        self.slider.setContinuous_(True)
        self._target = _Action.alloc().initWithCallback_(lambda s: on_change(name, s.doubleValue()))
        self.slider.setTarget_(self._target)
        self.slider.setAction_('fire:')
        for v in (self.title, self.value, self.slider):
            view.addSubview_(v)
        self.row = _view_row(view)

    def show(self, value, text, enabled):
        if abs(self.slider.doubleValue() - value) > 1e-6:
            self.slider.setDoubleValue_(value)
        self.value.setStringValue_(text)
        self.slider.setEnabled_(enabled)
        self.title.setTextColor_(NSColor.labelColor() if enabled else NSColor.tertiaryLabelColor())


def fmt(name, v):
    if name == 'size':
        return '%d°' % v
    if name == 'fov':
        return '%.1f°' % v
    if name == 'predict_ms':
        return '%d ms' % v
    if name in ('x', 'y'):
        return '%+.2f' % v
    return '%.2f' % v


class Menu(rumps.App):
    def __init__(self):
        super().__init__('Goggles', quit_button=None)
        # header: name + one line of state
        head = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 40))
        head.addSubview_(_label('Goggles Link', NSMakeRect(PAD, 19, WIDTH - 2 * PAD, 17), weight=0.4))
        self.state = _label('Starting…', NSMakeRect(PAD, 3, WIDTH - 2 * PAD, 15), size=11,
                            color=NSColor.secondaryLabelColor())
        head.addSubview_(self.state)
        # mode switch
        seg_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 34))
        self._mode_target = _Action.alloc().initWithCallback_(lambda s: self._mode(('mirror', 'world')[s.selectedSegment()]))
        self.seg = NSSegmentedControl.segmentedControlWithLabels_trackingMode_target_action_(
            ['Mirror', 'Fixed in space'], 0, self._mode_target, 'fire:')
        self.seg.setFrame_(NSMakeRect(PAD, 5, WIDTH - 2 * PAD, 24))
        self.seg.setSegmentDistribution_(1)     # fill equally
        seg_view.addSubview_(self.seg)

        recenter = self._item('Recenter', lambda _: self._key('r'), 'scope')
        items = [_view_row(head), None, _view_row(seg_view), recenter]
        self.sliders = {}
        for section, names in SECTIONS:
            items += [None, _Row(NSMenuItem.sectionHeaderWithTitle_(section))]
            for name in names:
                self.sliders[name] = SliderRow(name, self._slide)
                items.append(self.sliders[name].row)
        self.capture = self._item('Capture', None, 'rectangle.dashed')
        items += [None, self.capture, None,
                  self._item('Reset to Defaults', self._reset, 'arrow.counterclockwise'),
                  self._item('Open Settings File…', self._open_settings, 'doc.text'),
                  self._item('Stop and Quit', lambda _: stop(), 'power')]
        self.menu = items
        self._listed = None
        self._listed_at = 0.0
        self._first_tick = True
        rumps.events.before_start.register(self._status_icon)
        rumps.Timer(self._tick, 0.5).start()

    @staticmethod
    def _item(title, callback, icon):
        item = rumps.MenuItem(title, callback=callback)
        img = symbol(icon)
        if img is not None:
            item._menuitem.setImage_(img)
        return item

    def _status_icon(self):
        img = symbol('visionpro', 'eyeglasses')
        img.setTemplate_(True)                 # monochrome, follows the menu bar's light/dark look
        button = self._nsapp.nsstatusitem.button()
        button.setTitle_('')
        button.setImage_(img)

    @staticmethod
    def screen():
        return eyepiece_pc.CURRENT['screen']

    # ---- actions ----------------------------------------------------------
    def _key(self, k):
        if self.screen():
            ws.adjust(self.screen(), k)
            self._refresh()

    def _mode(self, mode):
        s = self.screen()
        if s and s.mode != mode:
            ws.adjust(s, 'm')
        self._refresh()

    def _slide(self, name, value):
        s = self.screen()
        if s:
            s.set(name, value)
            self.sliders[name].show(getattr(s, name), fmt(name, getattr(s, name)), True)
            self._state(s)

    def _reset(self, _):
        if self.screen():
            self.screen().reset()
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

    # ---- refresh ----------------------------------------------------------
    def _tick(self, _):
        if self._first_tick:           # menu bar only (no Dock icon), and our own Ctrl+C
            NSApplication.sharedApplication().setActivationPolicy_(1)
            signal.signal(signal.SIGINT, lambda *_: stop())    # replaces rumps' handler, which kills the app
            self._first_tick = False
        s = self.screen()
        if not s:
            return
        s.reload_if_edited()
        s.track()
        self._refresh()
        if time.monotonic() - self._listed_at > 3:
            self._list_sources(s)

    def _source_name(self, s):
        if s.window:
            return next((label for n, label in ws.windows() if n == s.window), 'a window')
        return display_name(s.display)

    def _state(self, s):
        mode = 'Mirror' if s.mode == 'mirror' else 'Fixed in space'
        self.state.setStringValue_('%s · %s' % (mode, self._source_name(s)))

    def _refresh(self):
        s = self.screen()
        if not s:
            return
        self._state(s)
        self.seg.setSelectedSegment_(0 if s.mode == 'mirror' else 1)
        world = s.mode == 'world'
        for name, row in self.sliders.items():
            row.show(getattr(s, name), fmt(name, getattr(s, name)), world)

    def _list_sources(self, s):
        self._listed_at = time.monotonic()
        screens = [(i, display_name(i)) for i in range(len(ws.displays()))]
        wins, seen = [], set()
        for n, label in ws.windows():     # menu items are keyed by title: keep them unique
            wins.append((n, label if label not in seen else '%s (%d)' % (label, n)))
            seen.add(label)
        key = (screens, wins, s.window, s.display)
        if key == self._listed:
            return
        self._listed = key
        if self.capture._menu is not None:
            self.capture.clear()
        self.capture.add(_Row(NSMenuItem.sectionHeaderWithTitle_('Whole screen')))
        for i, label in screens:
            item = self._item(label, lambda _, i=i: self._source(display=i), 'display')
            item.state = s.window is None and s.display == i
            self.capture.add(item)
        if wins:
            self.capture.add(None)
            self.capture.add(_Row(NSMenuItem.sectionHeaderWithTitle_('One window')))
        for n, label in wins:
            item = self._item(label, lambda _, n=n: self._source(window=n), 'macwindow')
            item.state = s.window == n
            self.capture.add(item)


def run(icon=None):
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
    Menu().run()
    NSProcessInfo.processInfo().endActivity_(activity)
