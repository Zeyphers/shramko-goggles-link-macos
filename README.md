# Shramko Goggles Link for macOS

<img src="packaging/icon/shramko-goggles-link.png" alt="Goggles with a screen in the visor and a USB cable" width="96" align="right">

**Use your Mac's screen inside DJI Goggles 3 over the USB-C cable, with head tracking.** You need no HDMI input, capture card or DJI software. The picture can either fill your view or sit on a virtual screen that stays put in space as you turn your head.

This is a macOS fork of [AndriiShramko/shramko-goggles-link](https://github.com/AndriiShramko/shramko-goggles-link), which is Windows-only. The Windows path still works here; see [docs/README-windows.md](docs/README-windows.md).

**Verified 2026-11-29:** MacBook Pro M1 Max on macOS 15.7, connected to DJI Goggles 3 on firmware 01.00.1400. The stream ran at 1080p and 60 fps with about 3 ms decode time, and head tracking worked.

## Requirements

| | |
|---|---|
| Mac | Apple Silicon, tested on M1 Max with macOS 15. Intel Macs are untested. |
| Goggles | **DJI Goggles 3** only. Goggles 2 and Integra are not supported. |
| Cable | A USB-C data cable plugged straight into the Mac. A charge-only cable or a hub can fail. |
| Software | Homebrew, Python 3.11 or newer, ffmpeg, libusb, adb |

## Install

```bash
git clone https://github.com/Zeyphers/shramko-goggles-link-macos
cd shramko-goggles-link-macos
brew install python ffmpeg libusb
brew install --cask android-platform-tools
python3 -m venv .venv
.venv/bin/pip install pyusb numpy opencv-python-headless
.venv/bin/python shramko_goggles_link.py --selfcheck     # should end in "selfcheck: PASS"
```

## Run

1. **Plug in the cable first, then switch the goggles on.** To switch them on, press the power button once, then press and hold it for 2 seconds. Goggles that were switched on before the cable went in keep their port in phone mode, and the Mac won't see them.
2. Start the program:
   ```bash
   .venv/bin/python shramko_goggles_link.py            # mirror: your screen fills the view
   .venv/bin/python shramko_goggles_link.py --world    # virtual screen fixed in space
   ```
3. The first time, macOS asks to let your terminal **record the screen**. Allow it in System Settings → Privacy & Security → Screen Recording, then run the command again.
4. Wait for `READY`, then put the goggles on. To stop, press Ctrl+C or switch the goggles off.

The first run takes about 30 seconds. The program turns on the goggles' service mode, installs the receiver and starts the stream. If the cable is pulled out, the program waits and picks up again by itself when the goggles come back.

## Virtual screen (`--world`)

The goggles report where your head points 100 times a second. Each frame of your desktop is redrawn on a flat or curved screen fixed in space, as seen from that direction. Turning your head moves your view across the screen instead of carrying the screen with you. The screen is placed straight ahead of wherever you were looking when the stream started.

Live keys work while the terminal window is in front. You can see the desktop in the goggles, so you can click into it with them on:

| Key | Effect |
|---|---|
| `r` | Put the screen straight ahead of you again |
| `+` / `-` | Make the screen 5° wider or narrower |
| `]` / `[` | More or less curve: 0 is flat, 1 wraps around you |
| `.` / `,` | Adjust the lens field of view. Use this if the screen slides a little when you turn your head |

Start-up options (keys don't save between runs, so use these for settings you want to keep):

```bash
.venv/bin/python shramko_goggles_link.py --world --screen-size=60 --curve=0.5 --lens-fov=44
```

| Option | Default | Meaning |
|---|---|---|
| `--screen-size` | 32 | Screen width in degrees. At 32° the whole screen fits in view; go larger and look around |
| `--curve` | 0 | 0 is flat, 1 is a cylinder centred on you |
| `--lens-fov` | 44 | The goggles' diagonal field of view, from DJI's spec |

**Limits**
- **Lag when turning:** the screen trails your head slightly, then catches up. Each frame has to be warped, encoded, sent over USB and decoded after you move. The goggles' decoder sends frames straight to the display, so they can't correct the lag on their own.
- **Same picture in both eyes:** this is a flat 2D screen, not 3D. Head tracking covers rotation only, so leaning in doesn't move you closer.
- **CPU cost:** the warp takes about 7 ms per frame on an M1 Max.

## Head tracking in games

The goggles' yaw, pitch and roll are sent to UDP port 4242 in the format of opentrack's "UDP over network" input. Any game or tool that reads opentrack can use it. On macOS few games support head tracking, so check your game first.

## Other options

| Option | What it does |
|---|---|
| `--display=1` | Use the second monitor (counting from 0) |
| `--fps=60` | Frame rate. x264 defaults to 60 |
| `--selfcheck` | Check ffmpeg, adb and the receiver files, then exit |

Logs are written to `~/ShramkoGogglesLink/logs/`, one file per run, and the last 20 are kept.

## Troubleshooting

| What you see | Do this |
|---|---|
| Stuck on "Waiting for the goggles" | Unplug the cable. Switch the goggles off, plug the cable in, then switch them on. Use a port on the Mac itself, not a hub. |
| "on USB but not answering" | The goggles are probably off and only charging. Switch them on. |
| Black picture, or an error about screen capture | Grant Screen Recording to your terminal app, then restart the terminal. |
| Low frame rate when started from an IDE, AI agent or other background tool | macOS may run the program at background priority. Start it with `taskpolicy -t 0 -l 0 .venv/bin/python shramko_goggles_link.py`, or from Terminal. |
| "Another program is using the goggles" | Quit DJI Assistant 2. |

## What it does to the goggles

- **Service mode:** a USB command switches on the goggles' ADB debug mode, which gives temporary root. It ends when the goggles power off.
- **Receiver files:** the receiver is copied to `/vendor/natartos/` and `/data`. Nothing is ever written to `/system`. After a power cycle the receiver isn't loaded until you run this program again.
- **Risk:** modifying the goggles may affect your DJI warranty. See [docs/warnings.md](docs/warnings.md).

## How the Mac version works

| Step | Windows (upstream) | macOS (this fork) |
|---|---|---|
| Reaching the goggles over USB | DJI's libusb0 or WinUSB, with driver binding | libusb-1.0, no driver needed |
| Screen capture | `ddagrab` / `gdigrab` | AVFoundation (`Capture screen N`) |
| Encoder | NVENC, AMF, QSV or x264 | x264 only |
| Virtual screen | — | `eyepiece-pc/world_screen.py` (numpy + OpenCV remap) |

Apple's hardware encoder (VideoToolbox) can't be used. It numbers frames past 15, and the goggles' decoder rejects that. The fork's code changes are in `eyepiece-pc/eyepiece_pc.py`, `eyepiece-pc/world_screen.py`, `orchestrator/goggles_usb.py` and `shramko_goggles_link.py`.

Checks:

```bash
.venv/bin/python orchestrator/duml.py                                       # USB command self-test
.venv/bin/python eyepiece-pc/world_screen.py                                # virtual screen geometry
.venv/bin/python eyepiece-pc/selftest.py --source desktop --frames 300 --fps 60 [--world]   # sender loopback, no goggles
```

More: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (protocol, in Russian) · [docs/STATUS.md](docs/STATUS.md) · [THIRD_PARTY.md](THIRD_PARTY.md) · [SECURITY.md](SECURITY.md)

## Credits and license

The original tool and the Eyepiece sender are by **[Andrii Shramko](https://github.com/AndriiShramko)**. The on-goggles receiver comes from natartos and the USB service-mode sequence from toolya; see [THIRD_PARTY.md](THIRD_PARTY.md) and [NOTICE](NOTICE). This fork adds the macOS port and the virtual screen.

**AGPL-3.0-or-later.** ffmpeg runs as a separate program. This project is not affiliated with DJI. DJI and Goggles are trademarks of their owner.
