# Contributors

People who build Shramko Goggles Link. The program shows this list in its about screen; the list grows with every merged contribution and every useful test report. Testing on your own goggles and a good report count as contributions too.

## Maintainer

- **Andrii Shramko** ([@AndriiShramko](https://github.com/AndriiShramko)) — author, Windows version, integration and releases.

## Code on main

- [@deanpayne-rgb](https://github.com/deanpayne-rgb) — the macOS version (PR #8): AVFoundation + VideoToolbox sender, the errno 60 USB timeout fix that made the handshake work, `mac/debug_usb.py`, the PyObjC menu-bar app and `Goggles.app`, `--zoom`, clean stop and fast reconnect, `mac/README.md`. Tested live in Goggles 3 on firmware 01.00.1600.
- [@JF-Belanger](https://github.com/JF-Belanger) — the native macOS capture helper `macos-native/sgl-capture.swift` (ScreenCaptureKit + VideoToolbox) with timestamped SGLF records, `NativeDemuxer` in `eyepiece-pc/flvdemux.py`, `build.sh` and `bench.sh` (part of PR #12). Ran it 2 h live in Goggles 3 on firmware 01.00.1300.
- [@jonkers71](https://github.com/jonkers71) — the independent FFmpeg `trace_headers`/`framehash` stream validator `macos-native/validate.py` (part of PR #11), its `--sglf` record check for `sgl-capture` and the refusal of two IDRs in a row (PR #82), and the regression test that a stream retry after the goggles watchdog has acted starts a fresh guarded deploy, watchdog first (`tests/test_watchdog_retry.py`, PR #83), and the clean close of the fake receiver in the sender-stall test, found on macOS (`tests/test_sender_stall.py`, PR #86), and three validator regression tests: malformed access units at a later record, the `--sglf` record count, informational timestamps (PR #117), and the matched normal / low-latency VideoToolbox benchmark `macos-native/bench-vt.py` with its worker `vtbench.swift` (PR #119).
- [@Mazen-alshryfy](https://github.com/Mazen-alshryfy) — unit tests for the eyepiece wire protocol `tests/test_ep_protocol.py` (PR #44): message builders, `Reader.feed` across every split point and random chunks, resync and the payload limit, the pose/frame/info parsers.
- [@guy111a](https://github.com/guy111a) — the Linux (X11) port (PR #52): `x11grab` capture, the VAAPI encoder with constant quality, head-tracked pan (`--pan`), the launcher `linux/goggles_link_linux.py`, the udev rule and `linux/setup.sh`. Ran it live in his own Goggles 3 on firmware 01.00.1600 (Debian 13, AMD graphics). Experimental: on the project side it was read and tested without goggles, not run on Linux.
- [@Zethrus](https://github.com/Zethrus) — the DJI Goggles N3 research pack `docs/research/n3/` (PR #20): stock-firmware analysis, authorization and secure-debug notes, root risks and why not to run them, with an import manifest. N3 is still not supported; this is the map for whoever takes it next.
- [@LAP87](https://github.com/LAP87) — the DJI Goggles N3 firmware version matrix `docs/research/n3/N3_VERSION_MATRIX.md` (PR #70): sizes and hashes of `dji_sys` and `dji_upgrade` across system firmware 01.00.0112 to 01.00.1000, taken offline from the signed OTA modules. A community measurement, not reproduced on the project side.
- [@venglov](https://github.com/venglov) — the model check in `mac/debug_usb.py` (PR #100): no handshake to a device that is not a DJI Goggles 3, every DJI device and the one `Goggles.open()` picked named in the output, with tests on a fake PyUSB; and the first reports from a real DJI Goggles N3 (firmware 01.00.04.00) on macOS and Windows in #7.

## In the 1.3.0 safety release

- [@Zethrus](https://github.com/Zethrus) — device guards: model profiles, refusing several DJI devices on one USB id, picking Goggles 3 over ADB without shell probes, with tests.
- [@IIIEBA](https://github.com/IIIEBA) — checking the receiver files against `SHA256SUMS` before anything is sent to the goggles.
- [@Timon-sys](https://github.com/Timon-sys) — the localized-Windows WinUSB fix (match the driver, not its translated name) and the N3 report in #7.

## In the 1.3.1 release

- [@wolfik958](https://github.com/wolfik958) — the x264 report in #48: the processor encoder sent one slice per thread in the Constrained Baseline profile, with the cause (`-tune zerolatency` turns on sliced threads, `ultrafast` turns off `8x8dct`) and the arguments that fix it (`threads=1:8x8dct=1`), measured with a stream validator. 1.3.1 sends one slice per frame in the High profile because of this report.

## In the 1.3.2 release

- [@VoltagoSG](https://github.com/VoltagoSG) — the logs of repeated connection drops in #9: they showed that the watchdog on the goggles ended together with the goggles' USB service, which 1.3.2 fixes.

## In the 1.4.0 release

- [@jonkers71](https://github.com/jonkers71) — the fix of the stall test's fake receiver, which now closes cleanly (`fccf029`).
- [@igoromelchuk997](https://github.com/igoromelchuk997) — the report in #76: three simulators, the display modes, and what the goggles and the PC showed. The cause is not found yet.

## In the 1.5.0 release

- [@jonkers71](https://github.com/jonkers71) — tests for SGLF record counts, NAL layout and timestamp diagnostics (`9f0aa80`, PR #117).
- [@jonkers71](https://github.com/jonkers71) — `mac/README.md`: the note that the VideoToolbox encoder needs FFmpeg 6.1 or newer (`1a8240b`, PR #130).
- Vyacheslav Venglovsky ([@venglov](https://github.com/venglov)) — `mac/debug_usb.py`: no handshake to goggles that are not Goggles 3, and every DJI device named with the one `Goggles.open()` picked (`9efdd99`, `5235413`, PR #100 through #106).
- [@itamarbeer](https://github.com/itamarbeer) — code: the Goggles 2 / Integra path behind `--experimental-bridge` (pull request #73; commits `16cccc9`, `79fb84a`, `3e43b1e` and others kept with their authorship), and live runs of it on his Goggles 2, firmware 01.13.00.00.
- [@Canaill51](https://github.com/Canaill51) — tested on an Integra, firmware 01.09.00.00, on a French Windows (comment on pull request #73): step-by-step results and logs; his run showed that the busy claim of DJI Assistant 2 was not recognised on a non-English Windows.
- [@lawiz22](https://github.com/lawiz22) (`d19d55f`), [@Axelman8](https://github.com/Axelman8) (`d24b1e1`) and [@aaas72](https://github.com/aaas72) (`c6fdc23`, `43a412a`) — the README translations and the FAQ proofread listed under Translations below.

## Translations

- [@lawiz22](https://github.com/lawiz22) — the README in French, `docs/i18n/README.fr.md` (PR #101).
- [@Axelman8](https://github.com/Axelman8) — the README in Dutch, `docs/i18n/README.nl.md` (PR #102).
- [@aaas72](https://github.com/aaas72) — the README in Turkish, `docs/i18n/README.tr.md` (PR #120), and a proofread of `docs/FAQ.md` (PR #123).
- Brayan Rincon ([@bracodev](https://github.com/bracodev)) — the README in Italian, `docs/i18n/README.it.md` (PR #138, merged through #140), and in Spanish, `docs/i18n/README.es.md` (PR #137, merged through #141); his commits kept with his authorship.

## In progress (not merged yet)

- **macOS:** [@kot-ezhva](https://github.com/kot-ezhva) (PR #13: VideoToolbox helper, the base of the macOS native design, lands after 1.3.0), [@jonkers71](https://github.com/jonkers71) (PR #11: native session lifecycle, SwiftUI app), [@JF-Belanger](https://github.com/JF-Belanger) (PR #12: remaining parts, notarization), [@IIIEBA](https://github.com/IIIEBA), [@Zeyphers](https://github.com/Zeyphers) (fixed-in-space screen, head prediction)
- **Linux:** [@wolfik958](https://github.com/wolfik958) (PipeWire + VAAPI sender), [@Rockthecasbahh](https://github.com/Rockthecasbahh) (Rust build, source not published yet), [@fricsamuel](https://github.com/fricsamuel)
- **Goggles 2 / Integra:** [@devilcg](https://github.com/devilcg) (bridge over the stock Virtual Flight mode, seen on Goggles 2 firmware 01.11)
- **Goggles N3:** [@Zethrus](https://github.com/Zethrus) (the research pack is on main, support itself is not built), [@Timon-sys](https://github.com/Timon-sys)

## Testing and reports

- [@wolfik958](https://github.com/wolfik958) — Goggles 3 firmware 01.00.1300 works (1.2.0 on Windows, AMD GPU).
- [@MrPepon](https://github.com/MrPepon) — N3 logs (#2) that showed 1.2.0 tries the Goggles 3 command on other models; this is why 1.3.0 checks the model first.
- [@zoladkow](https://github.com/zoladkow) — N3 log on firmware 01.00.1100 (#7).
- [@Timon-sys](https://github.com/Timon-sys) — N3 on firmware 01.00.0500: the ADB command scan changes nothing, the USB Client mode tip (#7).
- [@joeman2116](https://github.com/joeman2116), [@NayHead](https://github.com/NayHead), [@enriquetosabioiii](https://github.com/enriquetosabioiii), [@VoltagoSG](https://github.com/VoltagoSG), [@mromero-convoso](https://github.com/mromero-convoso) — reports from the first days.

Upstream projects this builds on are credited in [THIRD_PARTY.md](THIRD_PARTY.md).

Where the maintainer rewrote an idea from a contributor's fork, the commit carries a `Co-authored-by` line for that person and they are listed here.
