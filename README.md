# Shramko Goggles Link for macOS

<img src="packaging/icon/shramko-goggles-link.png" alt="Goggles with a screen in the visor and a USB cable" width="96" align="right">

**Use your Mac's screen inside DJI Goggles 3 over the USB-C cable, with head tracking.** You need no HDMI input, capture card or DJI software. The picture can fill your view or sit on a virtual screen that stays put in space as you turn your head. A menu-bar icon switches modes, adjusts the screen and picks what to capture: a whole screen or one window.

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
.venv/bin/pip install pyusb numpy opencv-python-headless av rumps pyobjc-framework-Quartz
.venv/bin/python shramko_goggles_link.py --selfcheck     # should end in "selfcheck: PASS"
```

## Run

1. **Plug in the cable first, then switch the goggles on.** To switch them on, press the power button once, then press and hold it for 2 seconds. Goggles that were switched on before the cable went in keep their port in phone mode, and the Mac won't see them.
2. Start the program:
   ```bash
   .venv/bin/python shramko_goggles_link.py            # your saved settings ("fixed in space" the first time)
   .venv/bin/python shramko_goggles_link.py --mirror   # start with the picture filling the view
   ```
3. The first time, macOS asks to let your terminal **record the screen**. Allow it in System Settings → Privacy & Security → Screen Recording, then run the command again.
4. Wait for `READY`, then put the goggles on. To stop, use **Stop and quit** in the menu-bar icon, press Ctrl+C, or switch the goggles off.

The first run takes about 30 seconds. The program turns on the goggles' service mode, installs the receiver and starts the stream. If the cable is pulled out, the program waits and picks up again by itself when the goggles come back.

You may see two `objc[...] Class AVF... is implemented in both` warnings at start. They're harmless: OpenCV and PyAV each bundle a part of ffmpeg this program doesn't use.

## Menu-bar icon

While the program runs, a goggles icon sits in the menu bar:

- **Mirror | Fixed in space:** a switch at the top; the status line under the title shows the mode and what is captured (sliders that only apply to "Fixed in space" grey out in Mirror)
- **Recenter:** put the screen straight ahead of you again
- **Sliders** for screen size, curve, left/right, down/up, distance, head prediction and lens field of view. The value shows above each slider, and changes apply as you drag.
- **Capture:** each whole screen (built-in and external) or any open window. A window is cut out of its screen, so it must be visible: whatever covers it shows too. The cut follows the window if you move or resize it, and it switches screens if you drag the window to another display.
- **Reset to defaults:** back to the values in the table below (keeps the capture choice)
- **Open settings file:** opens the settings in TextEdit
- **Stop and quit**

## Modes

**Mirror** fills the goggles' view with the screen or window, with black bars where the shapes differ.

**Fixed in space** puts a flat or curved virtual screen in front of you. The goggles report where your head points 100 times a second, and each frame is redrawn from that direction, so turning your head moves your view across the screen instead of carrying the screen with you. The screen is placed where you were looking when the mode started, or where you are looking when you choose Recenter. If the screen is completely out of view for 3 seconds (for example, the program started while the goggles were on the desk), it comes back in front of you by itself.

## Settings

Every change from the sliders, menu or keys is saved to `~/ShramkoGogglesLink/settings.json` and used next time. You can also edit that file while the program runs; changes apply within half a second:

```json
{
  "size": 52.0,
  "curve": 0.1,
  "x": 0.0,
  "y": 0.0,
  "z": 1.0,
  "predict_ms": 25.0,
  "fov": 44.0,
  "mode": "world",
  "display": 0
}
```

| Setting | Default | Range | Key | Meaning |
|---|---|---|---|---|
| `size` | 52 | 10–120 | `+` / `-` | Screen width in degrees, seen from distance 1. About 32° fits entirely in the goggles' 44° view; bigger means looking around |
| `curve` | 0.1 | 0–1 | `]` / `[` | 0 is flat, 1 is a cylinder centred on you |
| `x` | 0 | −2 to 2 | | Move the screen left (−) or right (+) |
| `y` | 0 | −1.5 to 1.5 | | Move the screen down (−) or up (+) |
| `z` | 1 | 0.3–3 | | Distance. 2 is twice as far, so it looks half as big. Units are relative: 1 is the default distance |
| `predict_ms` | 25 | 0–100 | `p` / `o` | How far ahead to predict your head motion. Raise it if the screen trails your head when you turn; lower it if the screen overshoots and wobbles when you stop |
| `fov` | 44 | 30–60 | `.` / `,` | Lens field of view. 44 is DJI's spec; adjust it only if the screen slides slightly as you turn |
| `mode` | `world` | `world` / `mirror` | `m` | Fixed in space, or fills the view |
| `display` | 0 | 0, 1, … | | Which screen to capture (also in the Capture menu) |
| | | | `r` | Recenter |

The screen always faces straight ahead, like a monitor on a desk: moving it with `x`/`y` puts it off to the side rather than turning it toward you. Head tracking is rotation only, so leaning doesn't change your view of it.

The keys work while the program's terminal window is in front. Command-line options (`--mirror`, `--world`, `--screen-size=60`, `--curve=0.5`, `--predict-ms=30`, `--lens-fov=44`, `--display=1`) override the file for that run and are saved too.

## Latency

The Mac version keeps the delay between a head turn and the picture moving short:
- **Encoding in-process:** each frame is encoded inside the program and sent the moment it's ready, so frames no longer wait in an ffmpeg pipe.
- **Newest pose:** each frame is drawn from the head pose received just before it.
- **Prediction:** the pose is pushed ahead along your head's current motion (`predict_ms`), which hides most of the remaining delay.

It runs at **60 fps**. Sending 100 fps from the processor encoder made the goggles' receiver drop to about 2 fps, so 60 is the default. `--fps=90` is there to try.

**Goggles 3 optics** (DJI spec): one 1920×1080 micro-OLED per eye, 44° field of view, panel up to 100 Hz (it follows the incoming frame rate). The geometry assumes a distortion-free 44° lens, and the goggles show the same picture to both eyes.

**Limits**
- **2D only:** this is a flat screen, not 3D. Head tracking covers rotation only, so leaning in doesn't move you closer.
- **CPU cost:** drawing and encoding take about 10 ms per frame on an M1 Max.

## Head tracking in games

The goggles' yaw, pitch and roll are sent to UDP port 4242 in the format of opentrack's "UDP over network" input. Any game or tool that reads opentrack can use it. On macOS few games support head tracking, so check your game first.

## Other options

| Option | What it does |
|---|---|
| `--fps=60` | Frame rate |
| `--selfcheck` | Check ffmpeg, adb and the receiver files, then exit |

Logs are written to `~/ShramkoGogglesLink/logs/`, one file per run, and the last 20 are kept.

## Troubleshooting

| What you see | Do this |
|---|---|
| Black picture in "Fixed in space" | The screen is where the goggles pointed at start. Look around, choose Recenter (`r`), or wait 3 seconds and it recenters itself. |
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
| Picture pipeline | ffmpeg capture + encode in one process | ffmpeg capture → `eyepiece-pc/world_screen.py` (numpy + OpenCV remap, PyAV x264 in-process) |
| Menu bar | — | `eyepiece-pc/menubar.py` (rumps) |

Apple's hardware encoder (VideoToolbox) can't be used. It numbers frames past 15, and the goggles' decoder rejects that. The fork's code changes are in `eyepiece-pc/eyepiece_pc.py`, `eyepiece-pc/world_screen.py`, `eyepiece-pc/menubar.py`, `orchestrator/goggles_usb.py` and `shramko_goggles_link.py`.

Checks:

```bash
.venv/bin/python orchestrator/duml.py                                       # USB command self-test
.venv/bin/python eyepiece-pc/world_screen.py                                # geometry, prediction, crop
.venv/bin/python eyepiece-pc/selftest.py --source desktop --frames 300 --fps 60 [--world]   # sender loopback, no goggles
```

More: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (protocol, in Russian) · [docs/STATUS.md](docs/STATUS.md) · [THIRD_PARTY.md](THIRD_PARTY.md) · [SECURITY.md](SECURITY.md)

## Credits and license

The original tool and the Eyepiece sender are by **[Andrii Shramko](https://github.com/AndriiShramko)**. The on-goggles receiver comes from natartos and the USB service-mode sequence from toolya; see [THIRD_PARTY.md](THIRD_PARTY.md) and [NOTICE](NOTICE). This fork adds the macOS port and the virtual screen.

**AGPL-3.0-or-later.** ffmpeg runs as a separate program. This project is not affiliated with DJI. DJI and Goggles are trademarks of their owner.
