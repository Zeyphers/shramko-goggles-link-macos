"""Adversary cases for mac/debug_usb.py (intake 18): nothing but the identity request reaches a
device that is not a Goggles 3, whatever else is on the bus, whatever the device answers,
and when the device list changes between the script's listing and Goggles.open().

Same fake PyUSB as tests/test_mac_debug_usb.py; no USB device is opened."""
import runpy
import sys
import types

import device_profiles
import duml
import goggles_usb
import pytest
from test_mac_debug_usb import BULK_ONLY, HANDSHAKE, N3_LAYOUT, SCRIPT, FakeDevice, USBError, USBTimeoutError

IDENTITY = duml.identity_pkt()


class Answering(FakeDevice):
    """A device that answers every write with the next canned reply (e.g. an identity string)."""

    def __init__(self, product, layout, replies, port=1, fail_write=False):
        super().__init__(product, layout, port)
        self.replies, self.fail_write, self.attempts = list(replies), fail_write, 0

    def write(self, endpoint, data, timeout=0):
        self.attempts += 1
        if self.fail_write:
            raise USBError('pipe error')
        return super().write(endpoint, data, timeout)

    def read(self, endpoint, length, timeout=0):
        if self.sent and self.replies:
            return bytearray(self.replies.pop(0))
        raise USBTimeoutError('timed out')


def _run(monkeypatch, lists, env=None):
    """Run the script; usb.core.find returns lists[0] on the first call, lists[1] on the next ones."""
    calls = []

    def find(find_all=False, **ids):
        devs = lists[min(len(calls), len(lists) - 1)]
        calls.append(1)
        return list(devs) if find_all else (devs[0] if devs else None)

    usb, core, util = (types.ModuleType(n) for n in ('usb', 'usb.core', 'usb.util'))
    core.USBError, core.USBTimeoutError = USBError, USBTimeoutError
    core.find = find
    util.get_string = lambda dev, index: dev.product
    util.claim_interface = util.release_interface = lambda dev, interface: None
    usb.core, usb.util = core, util
    for name, module in (('usb', usb), ('usb.core', core), ('usb.util', util)):
        monkeypatch.setitem(sys.modules, name, module)
    if env is None:
        monkeypatch.delenv('SHRAMKO_GOGGLES', raising=False)
    else:
        monkeypatch.setenv('SHRAMKO_GOGGLES', env)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    wanted = {(p.ep_out, p.ep_in | 0x80) for p in duml.enable_plan()['ports']}
    monkeypatch.setattr(goggles_usb.Goggles, 'open', classmethod(lambda cls: cls._open_libusb1(wanted)))
    runpy.run_path(str(SCRIPT))


def test_unknown_device_answering_integra_gets_only_the_identity_request(monkeypatch):
    dev = Answering('', BULK_ONLY, [b'\x00E3T ZV901\x00'])
    _run(monkeypatch, [[dev]])
    assert dev.sent == [IDENTITY]


def test_unknown_device_answering_goggles_3_gets_the_handshake(monkeypatch):
    """Positive control: the identity path does let a real Goggles 3 through."""
    dev = Answering('', BULK_ONLY, [b'\x00E3T ZV902\x00'])
    _run(monkeypatch, [[dev]])
    assert dev.sent == [IDENTITY] + HANDSHAKE


def test_n3_and_unknown_on_one_bus(monkeypatch):
    n3 = FakeDevice('Goggles_N3-FAKE', N3_LAYOUT, port=1)
    unknown = Answering('', BULK_ONLY, [b'\x00E3T ZV300\x00'], port=2)
    _run(monkeypatch, [[n3, unknown]])
    assert (n3.sent, unknown.sent) == ([], [IDENTITY])


def test_two_goggles_3_and_none_named_sends_nothing(monkeypatch):
    a = FakeDevice('Goggles3-A', BULK_ONLY, port=1)
    b = FakeDevice('Goggles3-B', BULK_ONLY, port=2)
    with pytest.raises(device_profiles.TwoGoggles):
        _run(monkeypatch, [[a, b]])
    assert (a.sent, b.sent) == ([], [])


def test_goggles_3_listed_but_an_n3_there_at_open(monkeypatch, capsys):
    g3 = FakeDevice('Goggles3-FAKE', BULK_ONLY, port=1)
    n3 = FakeDevice('Goggles_N3-FAKE', N3_LAYOUT, port=1)
    _run(monkeypatch, [[g3], [n3]])
    assert (g3.sent, n3.sent) == ([], [])
    assert 'no handshake sent' in capsys.readouterr().out


def test_env_naming_the_n3_never_reaches_the_goggles_3(monkeypatch):
    g3 = FakeDevice('Goggles3-FAKE', BULK_ONLY, port=1)
    n3 = FakeDevice('Goggles_N3-FAKE', N3_LAYOUT, port=2)
    _run(monkeypatch, [[g3, n3]], env='N3')
    assert (g3.sent, n3.sent) == ([], [])


def test_failed_identity_write_is_not_followed_by_a_handshake(monkeypatch):
    dev = Answering('', BULK_ONLY, [], fail_write=True)
    _run(monkeypatch, [[dev]])
    assert dev.attempts == 1 and dev.sent == []
