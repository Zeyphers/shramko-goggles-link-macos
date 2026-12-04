# FAQ

Unofficial project, not affiliated with or endorsed by DJI. Not legal advice. Everything in one place: [How it works and safety](warnings.md); the technical table: [SECURITY.md](../SECURITY.md).

## Safety

### Does it work, and on which goggles?
Yes. DJI Goggles 3 is verified on real goggles, and pilots run it on firmware 01.00.1300, 1400 and 1600. Other models (Integra, Goggles 2, N3) are not supported yet: the program says what it found and leaves them as they are.

### Do I have to accept anything before it starts?
No question, no typing. Every start shows a short notice: what the program does, the terms (free and open source, provided as is, used at your own risk) and a link to the details. Using the program means accepting those terms; the full text is in [warnings.md](warnings.md#terms-of-use).

### What does the program change on my goggles?
On DJI Goggles 3 it uses the goggles' service mode: root ADB in memory until power-off. While the picture runs, an injected `dji_glasses` service and SELinux permissive; when the program stops, and also when the PC goes away, the goggles' own `dji_glasses` comes back and SELinux is set back to enforcing (if that cannot be done safely, the recovery steps are printed and SELinux stays permissive until power-off). A small receiver stays in `/vendor/natartos/` and `/data/local/tmp/` until `--uninstall`. `/system` is never touched; `/vendor` is remounted read-only after each write.

### What goes away after a reboot, and what does not?
A power cycle ends debugging, the injected service and SELinux permissive if the program could not set it back. The receiver files stay until you run `--uninstall`. A WinUSB driver set up on your PC stays until `--restore-usb`.

### What happens if I close the window, the PC sleeps or the cable comes out?
Since 1.3.0 the goggles go back to the DJI screen by themselves. Closing the window sends them a stop request and they are back within about a quarter of a minute. If the PC cannot reach them, a watchdog on the goggles does the same stop. After the program was killed that took about half a minute. When the PC's side is gone while the cable stays connected (the program is stuck or its connection service died), it took under a minute (measured from source). A pulled cable and a sleeping PC are covered by tests only, not yet tried on real goggles. Ctrl+C does the full stop from the PC. Details: [SECURITY.md](../SECURITY.md#when-the-window-is-closed-or-the-pc-goes-away-130-and-later).

With older versions the goggles stayed frozen on the last picture until power-off, so switch them off and on after using one. One user reported that after this his goggles did not power on until he connected a charger (cause unknown); if yours do not power on, connect a charger.

### What if something goes wrong?
Go in this order: switch the goggles off and on; run `--uninstall`; reflash the firmware with DJI Assistant 2; contact DJI support. This project cannot repair goggles, and it cannot rule out every problem on firmware it has not seen.

### Does a DJI update still work?
Not verified. Whether a DJI over-the-air update installs with our folder present has not been tested. Run `--uninstall` first.

### What do the goggles' buttons do during the picture?
By default, as in 1.3.0, the receiver leaves the goggles' buttons alone: the DJI menu is hidden under the picture but still gets the presses, so leave the buttons untouched while the picture is on and stop with the window on the PC. If Back is held for about 2 seconds without the key, the picture stops and the program brings it back by itself in about 35 seconds (seen on real goggles, press sent from the PC). With `--goggles-buttons` (experimental, off by default) the goggles' own buttons belong to the receiver during the picture: the 5D does nothing and the DJI menu gets no presses. **Back** ends the picture: the receiver stops by itself, the program on the PC ends calmly (it does not start the picture again), and the goggles' own screen comes back in about 15 seconds. To show the screen again, start Shramko Goggles Link again. This was checked from the PC with simulated presses; a finger on the buttons and the power button during the picture are not yet tried. If the goggles do not react to their buttons, close the program on the PC or unplug the USB cable, and please tell us how it went in the [issues](https://github.com/AndriiShramko/shramko-goggles-link/issues).

**Versions 1.2.0 and 1.3.0, and 1.3.1 without `--goggles-buttons`, do not hold the buttons.** If you pressed the 5D or other buttons during the picture, DJI's hidden menu may have received those presses and changed a setting of the goggles (for example a display or OSD size). The program cannot undo that. Reset it in the goggles' own settings; which menu item holds it is not verified, so look through the display and OSD settings, or reset the goggles' settings to default as DJI describes.

**One copy per PC.** Run one Shramko Goggles Link window at a time. A second window tells you that another one is running, does nothing and closes by itself (to stop the picture, close the first window).

### Does it affect my warranty?
It may affect the DJI warranty, DJI Care Refresh or your DJI account. Your statutory consumer rights against the seller are not changed by this text.

### Can the goggles get hot?
Long sessions warm them up. The Goggles 3 firmware we tested reports neither temperature nor battery level, so the program cannot pause for heat or a low battery and does not promise to; it says so once when the picture starts. Give the goggles airflow, take breaks and stop if they feel hot.

### Can I watch a 360 video in the goggles?
Yes, as an experiment on DJI Goggles 3. Drop an equirectangular 360 or 180 video file (mp4, mkv, mov, webm) on the program, or start it with `--play360 <file>`. The PC renders the part of the video in front of you and the view follows your head; the picture is the same stream as the screen, so the goggles need nothing new. Before the goggles are touched, the program checks that the file is a 360 video and that this PC can open an OpenGL 3.3 view for the player; if not, it stops with one line and nothing was started. A problem that only shows while the video plays (for example a damaged file) can leave the last picture in the goggles or restart the player; after three such stops in a row the session ends. Q, Esc or Ctrl+C stops it at any time. In the program's window: Space pauses, Left and Right seek a little, Up and Down seek more, R makes the current direction the front, + and - change the field of view (`--fov360`, 30 to 110, default 60), Q or Esc stops. At the end of the video the last picture stays in the goggles until you press Q, Esc or Ctrl+C. `--predict360-ms` sets the head prediction from 0 (off) to 200; the default `auto` uses the measured delay. There is a delay between a head turn and the picture: turn slowly at first and stop if you feel sick.

### Anything else to know?
The battery drains while the picture runs; a picture that never changes can wear the panels (the program dims it after 10 minutes); the goggles' menu and anti-fog may be unavailable while streaming; root ADB is open on the USB link until power-off, so connect the goggles only to a PC you trust. Do not use it to fly a real aircraft.
