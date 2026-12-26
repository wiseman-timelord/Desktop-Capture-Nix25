![Desktop-Capture-Nix25](https://raw.githubusercontent.com/wiseman-timelord/Desktop-264-Capture/refs/heads/main/media/project_banner.jpg)

Status: Beta - the NixOS 25 port of Desktop-264-Capture v1.14+. Installation and the interface have been tested on NixOS, recording seemed ok from a short test.

### Description
x264 Desktop recording with multi-channel audio on NixOS 25.11, using Python 3.12. Bash launched with a menu to install or run, and a GUI in the program's own window (not your web browser). Having quality/optimal/HighCompression options for audio/video, having researched parameters behind simplified configuration. Intended to be used on a secondary display, while recording the primary display with default audio output plus default audio input, set through your desktop's sound settings. After recording, edit the raw footage in your own choice of video editor that supports mp4 or mkv, and once the final movie is saved, purge the raw recordings before creating the next video, in order to keep things tidy.

### Features
- Choose which monitor to record, from a detected list with friendly names.
- Resolutions 1080p, 720p and 480p, at 30, 45 or 60 FPS.
- System audio and microphone, mixed into one AAC track at 96 to 256 kbps.
- MKV or MP4 output, with optional 1 hour splits.
- Pause and resume, a file list, and purge of old recordings.
- Settings for encoder threads (2 to 10) and video RAM buffer.

### Media
These screenshots are from the Windows version; the NixOS layout is much the same.

- The Dynamic Recording page, where we list outputted files and commence recording...

![recording_page](https://raw.githubusercontent.com/wiseman-timelord/Desktop-Capture-Win1011/refs/heads/main/media/recording_page.jpg)

- The Configure page, showing the detailed options available for recording...

![configure_page](https://raw.githubusercontent.com/wiseman-timelord/Desktop-Capture-Win1011/refs/heads/main/media/configure_page.jpg)

### Videos
- Recorded with the Windows version (v1.10): a [4 hour RimWorld video](https://www.youtube.com/watch?v=kivaRE3n7qU) using optimized 1080p settings, worked out at ~2.5GB/Hr. The NixOS version uses x264 too, but file sizes have not been measured on it yet.

### Output
<details>
<summary>The installer for clean install, shortened...(v6)</summary>

```
===============================================================================
   Desktop-Capture-Nix25: Installer
===============================================================================

Install Method: Clean Install

Building the Nix environment (first run downloads from the NixOS cache) ...
Creating virtual-environment (Python 3.12) ...
Installing Python packages ...

Detecting GPUs for constants.ini ...
  found GPU : Advanced Micro Devices, Inc. [AMD/ATI] Ellesmere [Radeon RX 470/480/570/570X/580/580X/590]
  found GPU : NVIDIA Corporation GP106 [GeForce GTX 1060 3GB]

============================================================
INSTALLATION SUMMARY
============================================================
  ok  Python packages import (numpy, cv2, mss, gradio, psutil)
  ok  App window (PyQt6 WebEngine) and portal bindings
  ok  GStreamer PipeWire capture plugin (Wayland)
  ok  ffmpeg has libx264
  ok  parecord (system + microphone audio)

  All components installed successfully.
============================================================
```
</details>

### Requirements
- NixOS 25.11 (x86_64), with a graphical desktop, Wayland or X11.
- PipeWire or PulseAudio sound (PipeWire is the usual NixOS desktop setup).
- Python 3.12 for the program. The installer obtains it through Nix, so your system's default Python does not matter.
- Internet for installation: the Nix download was about 140 MB on the test system, plus the Python packages.

### Instructions
```
1. Unzip, open a terminal in the folder, and run:  bash Desktop-Capture-Nix25.sh
   (as your normal user, not root)
2. Select 3 (Install Requirements), then 1 (Clean Install). You are returned to the menu afterwards.
3. Select 1 to launch, or 2 to launch with a debug console.
4. On the Configuration page, choose the monitor, output folder, resolution etc, and save.
5. On the Management page, click Start Recording, and Stop Recording when finished.
6. Repeat as required, then click Exit Program.
```
- The program does NOT over-write previous files, hence the purge option, which I suggest running before recording, as otherwise filenames may get confusing. Purge deletes all `Desktop_Video_*` recordings in the output folder.
- Do not reconfigure monitors or sound devices mid-recording.
- Run Install Requirements again (Check Install) after a NixOS upgrade.

### Notes for NixOS
- **Monitors:** detected at install and at each start, and listed in `data/constants.ini`. With one monitor it is used by default.
- **GNOME Wayland and X11:** recording starts on the selected monitor with no dialog.
- **KDE and other Wayland desktops:** the desktop asks you to approve each monitor once; the approval is remembered. Sharing a different monitor from the one selected is refused.
- **GPU selection:** the Muxer / Encoder Card choice is saved but not yet used; video is encoded on the CPU with x264.
- **Nix packages:** Python 3.12, ffmpeg, the audio and capture tools and the app window are built from nixpkgs for this program only. Your system configuration is not changed. Python libraries go into `.venv`.
- **Logs:** `data/installer_debug.log` (failed installs), `data/launcher.log` (normal launch), `data/launcher_debug.log` (startup errors), `data/window.log` (app window).

### Structure
```
./Desktop-Capture-Nix25.sh   (bash menu: launch, launch debug, install)
./installer.py           (standalone: Nix environment, .venv, data folder, json/ini)
./launcher.py            (main program, startup/shutdown, app window)
./scripts/displays.py    (interface)
./scripts/configure.py   (globals/maps/lists, save/load json/ini)
./scripts/recorder.py    (capture, encoding, recording)
./scripts/utilities.py   (maintenance, system/utility functions)
./scripts/nixenv.py      (use of the Nix environment at runtime)
./scripts/window.py      (app window, folder dialog, monitor list)
./scripts/portal.py      (Wayland screen capture)
./data/persistent.json   (persistent settings, created by the installer)
./data/constants.ini     (detected GPUs and monitors, created by the installer)
```

### Development
- Testing and fixing/updating of recent conversion.

### Credits
- Grok, Claude (Opus/Sonnet) and GLM - used in the production of the program and its NixOS port.
- mss / python-mss - Screen capture on X11.
- GStreamer, PipeWire and xdg-desktop-portal / Mutter - Screen capture on Wayland.
- OpenCV / opencv-python-headless and NumPy - Frame conversion and resizing.
- Gradio - The interface, shown in a PyQt6 WebEngine window.
- PulseAudio tools (parecord) - System audio and microphone capture.
- FFmpeg with libx264 - Encoding, audio mixing, and writing the final MKV/MP4.
