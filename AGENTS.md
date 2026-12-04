# AGENTS.md — notes for AI coding agents

Shramko Goggles Link: a Windows tool that mirrors a PC screen / FPV simulator into **DJI Goggles 3** over the USB cable, with head tracking (1080p, ~100 fps). Verified live on **Goggles 3 only**; the DJI Goggles Integra / Goggles 2 path exists since 1.5.0 only as an **experiment** behind `--experimental-bridge` (run by three people on two models on earlier code, not confirmed on the code as released). AGPL-3.0-or-later.

For a step-by-step build/deploy walkthrough and a copy-paste prompt, see [AGENT_SETUP.md](AGENT_SETUP.md).

## Map

| Path | What |
|---|---|
| `shramko_goggles_link.py` | The single launcher. Detects the goggles model over USB, picks the path, deploys the receiver and starts streaming. One entry point for the user. |
| `orchestrator/` | USB + goggles control: model detect, DUML ADB-enable (temporary root), receiver install/inject, port forward, path selection. |
| `orchestrator/duml.py` | DUML protocol: CRC from polynomials, frame build, the ADB-enable plan (ported from toolya). Self-test: `python orchestrator/duml.py`. |
| `orchestrator/goggles_usb.py` | USB access via pyusb over the DJI libusb0 fork (no driver swap). `detect()` = read model only; `enable()` = turn on ADB. |
| `orchestrator/deploy_goggles3.py` | Goggles 3 deploy: SELinux permissive, `/vendor` rw, push + inject the receiver, start the bridge, `adb forward`. |
| `eyepiece-pc/` | The Windows H.264 sender + the Eyepiece protocol (this is the main original code — no public PC sender for Eyepiece existed). |
| `eyepiece-pc/eyepiece_pc.py` | Screen capture → NVENC H.264 1080p → Eyepiece over TCP (forwarded via adb); receives head pose → opentrack (UDP 4242). |
| `eyepiece-pc/ep_protocol.py` | The Eyepiece (EP) wire protocol (from natartos PR #5 `proto.h`). |
| `eyepiece-pc/annexb.py` | Splits the H.264 stream into access units at AUDs; IDR detection. |
| `eyepiece-pc/selftest.py` | Loopback self-test, no goggles: real sender → fake receiver → ffmpeg decode. `python eyepiece-pc/selftest.py`. |
| `goggles-mods/` | The on-goggles receiver, **built from source** (natartos PR #5) with the Android NDK — not shipped as a prebuilt binary we run blindly. |
| `goggles-mods/build.sh` | Cross-compiles the aarch64 Android receiver (loader + overlay + menu + eyepiece mod + bridge) into `dist/`. Needs NDK r26+. |
| `scripts/fetch_upstreams.ps1` | Fetch upstream sources (goggles-bridge, toolya, natartos) at the pinned commits in THIRD_PARTY.md. |
| `mac/` | The macOS port (menu-bar app, `HANDOFF-mac-port.md`, `selftest_mac.sh`). Separate from the Windows launcher. |
| `scripts/` | Helper scripts: `fetch_upstreams.ps1`, `build_onefile.ps1`, `roundtrip_frame.py`, `simulate_waiting.py` (no-goggles check). |
| `packaging/` | PyInstaller spec, version info, icon and (stage 6) `licenses/` for the installer. |
| `tests/` | pytest tests, no goggles needed. Run `python -m pytest -q tests`. |
| `docs/` | `ARCHITECTURE.md` (two paths + Eyepiece protocol), `STATUS.md` (what works / next), `warnings.md`, `FAQ.md`, `agent-map.md` (entry points per area). |

## Rules that matter

- **Build the goggles binaries from source** (`goggles-mods/build.sh`); do not run anyone's prebuilt binary as root on the goggles. The dist is committed only so the launcher can deploy a known build; its SHA-256 is in `goggles-mods/dist/SHA256SUMS.txt`.
- **Never write to the goggles' `/system`.** The receiver goes only to `/vendor/natartos/` and `/data`. Writing `/system` can brick the goggles. Root, SELinux permissive and the injected process last until the goggles are powered off; files in `/vendor/natartos/` and `/data/local/tmp/` stay until `--uninstall`.
- **Pin upstreams at the commits in [THIRD_PARTY.md](THIRD_PARTY.md).** `fetch_upstreams.ps1` uses those; do not float them.
- **Encoder constraints are strict** (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) → encoder requirements): 1080p exact, 1 reference frame, no B-frames, Annex-B with an access unit delimiter, 4-bit `frame_num`. Several slices per frame are fine (x264 with 17 slices decodes to the full correct picture, read back from the goggles with `scripts/roundtrip_frame.py`, 2026-11-29). Changing them must be re-checked on live goggles with that script.
- **Keep the AGPL obligations** (THIRD_PARTY.md / NOTICE). Goggles-side code from natartos / Eyepiece stays AGPL; toolya attribution is kept.
- **Two DJI devices can share one VID:PID (`2ca3:0020`)**, for example Goggles 3 and an Integra. Select every USB open by bus name or port; never scan or send to "the first DJI device". Service mode only for a device already identified as Goggles 3 (`zv902`); any other identity is refused.
- **Device-safety rules** (never `/system`, `/vendor` back to read-only after writes, checksums before and after push, `/dev/mem` only after a read-check, one live run at a time): [docs/wip/train-plan/00-common.md](docs/wip/train-plan/00-common.md). No live run against real goggles unless the task says so; use the simulation and fake adb/receiver tests.
- **Agent-steering files** (`CLAUDE.md`, `AGENTS.md`, `AGENT_SETUP.md`, `llms.txt`, `.claude/`, `.github/`) change only in a separate PR that says so, for the owner to review.
- **Do not commit** build output (`work/`, `dist/` except `goggles-mods/dist/`, `_upstream/`, `platform-tools/`, `*.h264`, `*.mp4`) — see `.gitignore`.

## Checks before a PR

```bash
python orchestrator/duml.py                               # DUML CRC / frame self-test
python scripts/simulate_waiting.py                        # waiting / reconnect logic, no goggles
python -m pytest -q tests                                 # unit tests
python -m ruff check .                                    # lint
python eyepiece-pc/selftest.py --source test --frames 300 # sender: encode -> loopback -> ffmpeg decode, all PASS
bash goggles-mods/build.sh                                 # rebuild the receiver from source (NDK r26+)
python shramko_goggles_link.py                             # live: deploy + stream on a connected Goggles 3
```
