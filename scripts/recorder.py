# scripts/recorder.py
# Video : mss (X11) or desktop portal + PipeWire (Wayland) -> ffmpeg libx264 (H.264) via stdin pipe
# Audio : parecord / pw-record subprocesses (PipeWire/PulseAudio)
#         system output via the default sink's MONITOR source + default
#         microphone source, both captured in parallel threads -> raw s16le
#         PCM files, converted to WAV headers on completion (streaming)
# Final : ffmpeg stream-copies the in-RAM H.264 + AAC audio -> .mkv / .mp4
#
# ============================================================================
# PIPELINE OVERVIEW
# ============================================================================
#
#  CAPTURE THREAD                        MUX THREAD  (ThreadPoolExecutor)
#  ─────────────────────────────────     ──────────────────────────────────────
#  mss grab → BGR24 bytes                (previous segment RAM buffer / spill)
#      │                                     │
#  [frame queue - bounded, 30 frames]        │  ffmpeg mux:
#      │                                     │   -f h264 -i pipe:0   ← RAM chunks
#  pipe_writer thread → ffmpeg stdin         │   -i loopback.wav      streamed in
#      │                                     │   -i mic.wav           a thread
#  ffmpeg libx264 (real-time)                │   -c:v copy  -c:a aac
#      │                                     │   → Output/file.mkv
#  stdout_reader thread → _VideoBuffer       │
#      ├── in RAM (50% free RAM cap)      RAM buffer freed after mux reads it
#      └── spill to .h264 temp file       (spill file deleted if it existed)
#
# ============================================================================
# WHY NO DISK INTERMEDIATE FOR VIDEO
# ============================================================================
#
# Previous approach (MJPG AVI → background libx264 re-encode):
#   - Temp AVI: 10-20 GB / hour  (uncompressed MJPG at capture quality)
#   - Mux re-encode: 30-60+ minutes on a mid-range CPU
#   - During that 45-min window, the next segment's AVI was ALSO growing on
#     the same temp drive.  When the temp disk filled, cv2.VideoWriter.write()
#     silently dropped every frame while audio continued.  Result: correct
#     video for ~45 min, last ~15 min frozen per segment, every segment.
#
# This approach:
#   - Video encoded to H.264 in real time via ffmpeg pipe; output buffered in RAM
#   - Typical H.264 size at CRF 22 veryfast: 0.5-4 GB / hour
#   - Mux is stream copy (-c:v copy) + AAC encode: completes in 5-60 seconds
#   - Previous segment's RAM buffer is freed as soon as the mux reads it
#   - No two large temp artifacts ever coexist; disk I/O for video is zero
#     in the normal case
#
# ============================================================================
# NIXOS 25 AUDIO CONVERSION NOTES
# ============================================================================
#
# Windows used pyaudiowpatch (WASAPI loopback).  NixOS 25 runs PipeWire with
# the PulseAudio compatibility layer, and pip cannot build pyaudio there (no
# portaudio headers in the non-FHS environment).  The audio capture was
# therefore re-implemented on the PipeWire/PulseAudio CLI tools:
#
#   parecord (pulseaudio-utils, aliased by pipewire-pulse on NixOS 25):
#     parecord --raw --format=s16le --rate=48000 --channels=2 \
#             --device=@DEFAULT_MONITOR@ system.raw
#   pw-record (native PipeWire, fallback):
#     pw-record --raw --format=s16 --rate=48000 --channels=2 \
#              --target=<node> system.raw
#
# Both tools write raw s16le PCM incrementally, exactly like the WASAPI
# streaming writes did.  The default sink's monitor source (@DEFAULT_MONITOR@)
# plays the role of the WASAPI loopback: whatever the system is playing.
# The default source (@DEFAULT_SOURCE@) is the microphone.
#
# The monitor/loopback silence-padding logic from the Windows version is kept
# identically: a PipeWire monitor ALSO blocks (emits no data) while nothing
# renders to the sink, so the WAV timeline must be padded with silence to stay
# aligned with the video clock.
#
# ============================================================================
# MEMORY BUDGET
# ============================================================================
#
# At segment start, free RAM is sampled and the buffer limit is set to:
#   min(free_RAM × 0.50,  _RAM_BUFFER_HARD_CAP_GB)
#
# For 64 GB RAM with ~50 GB free: limit ≈ 25 GB  (a 1-hr segment at CRF 22
# veryfast on 1080p desktop content is typically 0.5-2 GB, well within budget)
#
# If the buffer would overflow (unexpectedly high bitrate, very long segment,
# or low-RAM system) it spills transparently to a .h264 temp file mid-segment
# with no interruption to recording.
#
# ============================================================================
# CPU THREADING
# ============================================================================
#
# _thread_cap (config "max_threads", never above 10) is applied to:
#   - The real-time libx264 capture encoder
#   - The mux-step AAC audio encoder / filter graph
# Any remaining cores are left for the OS and the game being recorded.

import concurrent.futures
import contextlib
import json
import os
import queue as _queue
import select
import shutil
import subprocess
import tempfile
import threading
import time
import wave

import cv2
import mss
import numpy as np

import scripts.configure as configure
import scripts.nixenv as nixenv

# ===========================================================================
# Module-level state
# ===========================================================================
is_capturing        = False
capture_thread      = None
last_output_file    = None       # path of most-recently completed segment
last_segment_count  = 0          # segments saved in the last session
capture_start_time  = None       # time.time() when current capture started
current_temp_video  = None       # "RAM" normally; spill path if buffer exceeded
current_segment_num = 1          # 1-based segment counter (live)
_segment_start_time = None       # time.time() when current segment started
_current_video_buf  = None       # Reference to current segment's video buffer (for RAM monitoring)
is_paused           = False
pause_started       = None       # time.time() of the pause in progress
_portal_source      = None       # PortalSource while recording on Wayland

# ---------------------------------------------------------------------------
# Audio format  (must match the parecord/pw-record arguments below)
# ---------------------------------------------------------------------------
AUDIO_FORMAT       = "s16le"     # signed 16-bit little-endian raw PCM
AUDIO_SAMPLE_WIDTH = 2           # bytes per sample (s16le)
AUDIO_RATE         = 48000       # Hz; PipeWire/PulseAudio native default
AUDIO_CHANNELS     = 2           # stereo capture for both system + mic

# AUDIO_CHUNK is set during init based on available RAM.
AUDIO_CHUNK = 4096  # overridden by _detect_audio_chunk() at init

# ---------------------------------------------------------------------------
# Audio backend selection (NixOS 25)
# ---------------------------------------------------------------------------
_audio_backend = None   # "parecord" | "pw-record" | None (set at init)

# ---------------------------------------------------------------------------
# Segment duration
# ---------------------------------------------------------------------------
SPLIT_DURATION = 3600.0  # seconds per segment (1 hour)

# ---------------------------------------------------------------------------
# Frame pipe queue depth
# ---------------------------------------------------------------------------
# Number of raw BGR frames buffered between the grab loop and the ffmpeg
# stdin writer thread.  Each 1080p BGR frame ≈ 6 MB; 30 frames ≈ 180 MB.
# Absorbs short encoder stalls.  If the encoder genuinely falls behind,
# frames are dropped (with a warning) rather than RAM growing unbounded.
_PIPE_QUEUE_DEPTH = 30  # frames

# ---------------------------------------------------------------------------
# RAM buffer limits
# ---------------------------------------------------------------------------
# The encoded H.264 output from the capture ffmpeg process is buffered here
# instead of written to disk.  The limit adapts to available RAM at the
# start of each segment; this is the ceiling regardless of system size.
_RAM_BUFFER_HARD_CAP_GB: float = 16.0   # never allocate more than this for video
_RAM_BUFFER_FRACTION:    float = 0.50   # default fraction of *free* RAM to use

# ---------------------------------------------------------------------------
# CPU thread budget
# ---------------------------------------------------------------------------
_MAX_THREADS = 10


def _cap_threads(requested) -> int:
    return max(1, min(int(requested), _MAX_THREADS, os.cpu_count() or 2))


_thread_cap: int = _cap_threads(_MAX_THREADS)

# Mux pipeline ---------------------------------------------------------------
pending_mux_count  = 0
_pending_mux_lock  = threading.Lock()
_mux_executor: concurrent.futures.ThreadPoolExecutor | None = None
_mux_futures: list[concurrent.futures.Future] = []

# CPU info cache -------------------------------------------------------------
_cpu_info: dict | None = None


# ===========================================================================
# Adaptive in-RAM video buffer with transparent disk spill
# ===========================================================================
class _VideoBuffer:
    """
    Buffers encoded H.264 bytes from ffmpeg's stdout in a list of byte chunks.

    As long as total size stays under `max_bytes`, all data lives in RAM.
    If the budget would be exceeded the buffer spills transparently to
    `spill_path` on disk for the remainder of the segment.  Recording is
    never interrupted during a spill transition.

    After the mux step reads the buffer it should call `discard()` to free
    RAM (in-RAM path) or delete the spill file (disk path).
    """

    def __init__(self, max_bytes: int, spill_path: str):
        self._max         = max_bytes
        self._spill_path  = spill_path
        self._chunks: list[bytes] = []
        self._size        = 0
        self._spill_file  = None
        self._spilled     = False

    # ---- write (called from stdout_reader thread) -------------------------
    def write(self, data: bytes) -> None:
        if self._spilled:
            self._spill_file.write(data)
            return

        if self._size + len(data) > self._max:
            # Transition to disk spill.
            self._spill_file = open(self._spill_path, "wb")
            for chunk in self._chunks:
                self._spill_file.write(chunk)
            self._spill_file.write(data)
            self._chunks = []       # free RAM immediately
            self._size   = 0
            self._spilled = True
            print(f"  _VideoBuffer: RAM limit reached – spilling to disk "
                  f"({self._spill_path})")
        else:
            self._chunks.append(data)
            self._size += len(data)

    def close(self) -> None:
        """Flush and close the spill file if open (call after stdout closes)."""
        if self._spill_file is not None:
            try:
                self._spill_file.flush()
                self._spill_file.close()
            except OSError:
                pass
            self._spill_file = None

    # ---- properties -------------------------------------------------------
    @property
    def spilled(self) -> bool:
        return self._spilled

    @property
    def spill_path(self) -> str:
        return self._spill_path

    @property
    def ram_size_mb(self) -> float:
        return self._size / (1024 * 1024)

    # ---- iteration (in-RAM path only) ------------------------------------
    def iter_chunks(self):
        """Yield in-RAM bytes chunks.  Only valid when spilled is False."""
        yield from self._chunks

    # ---- cleanup ---------------------------------------------------------
    def discard(self) -> None:
        """Free RAM / delete spill file.  Safe to call multiple times."""
        self._chunks = []
        self._size   = 0
        if self._spill_file is not None:
            try:
                self._spill_file.close()
            except OSError:
                pass
            self._spill_file = None
        if self._spilled and os.path.exists(self._spill_path):
            try:
                os.remove(self._spill_path)
            except OSError:
                pass
        self._spilled = False


# ===========================================================================
# RAM detection  (NixOS/Linux: psutil with /proc/meminfo fallback)
# ===========================================================================
def _get_available_ram_gb() -> float:
    """Return available physical RAM in GiB via psutil, falling back to
    /proc/meminfo (always present on NixOS) and then to a conservative 2 GB."""
    try:
        import psutil
        return psutil.virtual_memory().available / (1024 ** 3)
    except Exception:
        pass
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    # value is in kB
                    return int(line.split()[1]) * 1024 / (1024 ** 3)
    except Exception:
        pass
    return 2.0


def _detect_audio_chunk() -> int:
    """Choose AUDIO_CHUNK size based on available RAM."""
    ram = _get_available_ram_gb()
    if ram >= 4.0:
        return 8192
    if ram >= 2.0:
        return 4096
    return 2048


def _calc_buffer_limit(config: dict | None = None) -> int:
    """
    Return the maximum bytes the in-RAM video buffer may use for this segment.
    Samples current free RAM each time so successive segments adapt if memory
    pressure changes (e.g. the game loads a large level between segments).
    Uses the max_ram_usage config setting if available.
    """
    if config is not None:
        fraction = config.get("max_ram_usage", 50) / 100.0
    else:
        fraction = _RAM_BUFFER_FRACTION
    free_gb   = _get_available_ram_gb()
    budget_gb = min(free_gb * fraction, _RAM_BUFFER_HARD_CAP_GB)
    # Floor: at least 512 MB so the buffer is useful even on low-RAM systems.
    budget_gb = max(budget_gb, 0.5)
    return int(budget_gb * (1024 ** 3))


# ===========================================================================
# CPU feature detection  (NixOS/Linux)
# ===========================================================================
def _detect_avx_support() -> dict:
    """Read SIMD flags from /proc/cpuinfo (always present on NixOS/Linux)."""
    result = {"SSE2": False, "AVX": False, "AVX2": False, "AVX512F": False}
    try:
        with open("/proc/cpuinfo", "r") as f:
            flags_line = None
            for line in f:
                if line.startswith("flags") or line.startswith("Features"):
                    flags_line = line
                    break
        if flags_line:
            toks = flags_line.split()
            result["SSE2"]    = "sse2"    in toks
            result["AVX"]     = "avx"     in toks
            result["AVX2"]    = "avx2"    in toks
            result["AVX512F"] = "avx512f" in toks
    except Exception:
        pass

    # SSE2 is architecturally guaranteed on x86-64.
    if os.uname().machine in ("x86_64", "amd64"):
        result["SSE2"] = True
    return result


def get_cpu_info() -> dict:
    """Return a cached dict with CPU name, logical core count, and SIMD flags.
    NixOS replacement for WMIC: /proc/cpuinfo "model name"."""
    global _cpu_info
    if _cpu_info is not None:
        return _cpu_info

    info: dict = {
        "name":           "Unknown",
        "logical_cores":   os.cpu_count() or 1,
        "avx":            False,
        "avx2":           False,
        "avx512f":        False,
        "sse2":           False,
        "numpy_threads":   1,
        "thread_cap":     _thread_cap,
    }

    try:
        with open("/proc/cpuinfo", "r") as f:
            for line in f:
                if line.startswith("model name"):
                    info["name"] = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass

    avx = _detect_avx_support()
    info["sse2"]    = avx.get("SSE2",    False)
    info["avx"]     = avx.get("AVX",     False)
    info["avx2"]    = avx.get("AVX2",    False)
    info["avx512f"] = avx.get("AVX512F", False)

    try:
        info["numpy_threads"] = np.__config__.blas_opt_info.get(    # type: ignore
            "num_threads", os.cpu_count() or 1)
    except Exception:
        info["numpy_threads"] = os.cpu_count() or 1

    _cpu_info = info
    return info


# ---------------------------------------------------------------------------
# Segment elapsed helper  (called by displays.recording_monitor)
# ---------------------------------------------------------------------------
def current_segment_elapsed() -> float:
    """Seconds elapsed in the current recording segment (0.0 if not recording)."""
    if _segment_start_time is None:
        return 0.0
    return (pause_started or time.time()) - _segment_start_time


def pause_capture():
    global is_paused, pause_started
    if is_capturing and not is_paused:
        is_paused, pause_started = True, time.time()


def resume_capture():
    """Resume and shift the clocks so paused time is not counted."""
    global is_paused, pause_started, _segment_start_time
    if is_paused:
        gap = time.time() - pause_started
        if _segment_start_time is not None:
            _segment_start_time += gap
        if configure.recording_start_time is not None:
            configure.recording_start_time += gap
        is_paused, pause_started = False, None


# ===========================================================================
# Frame sources
# ===========================================================================
def is_wayland() -> bool:
    return (os.environ.get("XDG_SESSION_TYPE") == "wayland"
            or bool(os.environ.get("WAYLAND_DISPLAY")))


class PortalSource:
    """Wayland: scripts/portal.py streams BGRx frames; keep only the newest."""

    def __init__(self, width: int, height: int, monitor: dict):
        self._shape = (height, width, 4)
        self._size  = height * width * 4
        self._latest = None
        self._ready  = threading.Event()
        self._log = tempfile.TemporaryFile()
        root = nixenv.APP_ROOT
        self._proc = subprocess.Popen(
            [nixenv.tool("helper"), os.path.join(root, "scripts", "portal.py"),
             nixenv.tool("gst_launch"), str(width), str(height),
             os.path.join(root, "data", f"portal_token_{monitor['name']}"),
             json.dumps({"target": monitor, "all": configure.monitors})],
            stdout=subprocess.PIPE, stderr=self._log, env=nixenv.child_env())
        threading.Thread(target=self._read, daemon=True, name="portal").start()
        # GNOME starts directly; other desktops approve each monitor once.
        self._ready.wait(timeout=120)
        if self._latest is None:
            self.close()
            self._log.seek(0)
            detail = self._log.read().decode(errors="replace").strip()[-300:]
            raise RuntimeError(f"Wayland screen capture failed: {detail or 'timed out'}")

    def _read(self):
        while True:
            data = self._proc.stdout.read(self._size)
            if len(data) < self._size:
                break
            self._latest = data
            self._ready.set()
        self._ready.set()

    def grab(self):
        if self._proc.poll() is not None:
            raise RuntimeError("screen share ended")
        return np.frombuffer(self._latest, dtype=np.uint8).reshape(self._shape)

    def close(self):
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()


# ===========================================================================
# Audio backend detection  (NixOS 25 - replaces PyAudio)
# ===========================================================================
def _detect_audio_backend() -> str | None:
    """
    Return "parecord", "pw-record" or None (first found on PATH).
    Both ship with NixOS 25 base setups:
      - parecord : pulseaudio-utils (or pipewire's pulseaudio-utils alias)
      - pw-record: pipewire tools
    """
    for tool in ("parecord", "pw-record"):
        if shutil.which(tool):
            return tool
    return None


def _audio_cmd(tool: str, device: str, raw_path: str | None) -> list:
    """
    Build the raw-PCM capture command for the chosen backend.

    parecord (PulseAudio-compatible layer over PipeWire on NixOS 25):
        device "@DEFAULT_MONITOR@" -> monitor of the default sink
        (system/loopback audio),  "@DEFAULT_SOURCE@" -> default microphone.
        Raw PCM goes to stdout when no FILE is given.

    pw-record (native PipeWire):
        has NO monitor device names - capturing what the speakers play
        requires the stream property  stream.capture.sink=true  instead.
        Without the property the session manager links the capture stream
        to an INPUT (the microphone) even when --target names a sink.
        The default microphone is captured with plain --target auto.

    raw_path: output file, or None to stream raw bytes on stdout.
    Raw format matches the old pyaudiowpatch paInt16 stream bit-for-bit,
    so the mux/WAV logic is unchanged.
    """
    if tool == "parecord":
        cmd = [
            "parecord",
            "--raw",
            "--format=s16le",
            f"--rate={AUDIO_RATE}",
            f"--channels={AUDIO_CHANNELS}",
            f"--device={device}",
            "--latency-msec=30",
        ]
    else:
        # pw-record (native PipeWire)
        cmd = [
            "pw-record",
            "--raw",           # long form of "-a"
            "--format=s16",
            f"--rate={AUDIO_RATE}",
            f"--channels={AUDIO_CHANNELS}",
        ]
        if device == "@DEFAULT_MONITOR@":
            # Capture what the default sink plays: stream.capture.sink=true
            # re-routes the capture stream onto the sink's monitor.
            cmd += [
                "-P", '{"stream.capture.sink": true}',
                "--media-type=Audio",
                "--media-category=Capture",
            ]
        else:
            # Default microphone: let the session manager link the capture
            # stream to the default input.
            cmd += ["--target", "auto"]

    if raw_path:
        cmd.append(raw_path)
    elif tool == "pw-record":
        # pw-record needs an explicit '-' to write raw samples to STDOUT
        # (parecord writes to stdout when no FILE is given).
        cmd.append("-")
    return cmd


# ===========================================================================
# ffmpeg resolver  (NixOS 25)
# ===========================================================================
def _ffmpeg_works(exe: str) -> bool:
    """True if the binary can actually execute here (exit code 0 on -version).
    On NixOS a dynamically linked binary without its interpreter (for
    example imageio-ffmpeg's bundled ffmpeg, which expects /lib64/ld-linux)
    fails with ENOENT even though the file exists."""
    try:
        r = subprocess.run(
            [exe, "-version"],
            capture_output=True, timeout=15,
        )
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _ffmpeg_exe() -> str:
    """The nixpkgs ffmpeg from the Nix environment, else one on PATH."""
    for cand in (nixenv.load().get("ffmpeg"), shutil.which("ffmpeg")):
        if cand and _ffmpeg_works(cand):
            return cand
    raise RuntimeError("ffmpeg not available - run option 3 (Install)")


# ===========================================================================
# Initialisation
# ===========================================================================
def init_capture_system(config: dict | None = None) -> bool:
    """Verify all runtime deps, choose buffer sizes, check the audio backend.
    Returns True on success."""
    global AUDIO_CHUNK, _thread_cap, _audio_backend

    missing = []
    for mod in ("cv2", "mss", "numpy"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)

    if missing:
        print(f"ERROR: missing packages: {', '.join(missing)}")
        print("       Please run the installer (option 3 in the bash menu).")
        return False

    try:
        _ffmpeg_exe()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        return False

    # Audio backend (NixOS): parecord or pw-record must be on PATH.
    _audio_backend = _detect_audio_backend()
    if _audio_backend is None:
        print("WARNING: neither parecord nor pw-record found on PATH -")
        print("         recordings will have NO audio. Install pulseaudioUtils")
        print("         / pipewire through your NixOS system packages.")

    # Apply thread budget from config so the correct value is used from the start
    # (start_capture() will re-apply it again when recording begins, which is fine).
    if config is not None:
        _thread_cap = _cap_threads(config.get("max_threads", _MAX_THREADS))

    AUDIO_CHUNK = _detect_audio_chunk()
    cv2.setNumThreads(_thread_cap)

    ci     = get_cpu_info()

    simd = []
    if ci["sse2"]:    simd.append("SSE2")
    if ci["avx"]:     simd.append("AVX")
    if ci["avx2"]:    simd.append("AVX2")
    if ci["avx512f"]: simd.append("AVX-512F")
    simd_str = ", ".join(simd) if simd else "none detected"

    ram_gb      = _get_available_ram_gb()
    buf_limit   = _calc_buffer_limit(config)
    ram_pct     = config.get("max_ram_usage", int(_RAM_BUFFER_FRACTION * 100)) \
                  if config is not None else int(_RAM_BUFFER_FRACTION * 100)
    backend_str = _audio_backend if _audio_backend else "NONE (no audio!)"
    print(f"Capture system initialised  (mss + ffmpeg libx264 pipe + RAM buffer).")
    print(f"  CPU          : {ci['name']}")
    print(f"  Logical CPUs : {ci['logical_cores']}   SIMD: {simd_str}")
    print(f"  Thread cap   : {_thread_cap} thread(s)")
    print(f"  Free RAM     : {ram_gb:.1f} GB   "
          f"Video buffer cap: {buf_limit / (1024**3):.1f} GB  "
          f"({ram_pct}% of free, max {_RAM_BUFFER_HARD_CAP_GB:.0f} GB)")
    print(f"  Audio chunk  : {AUDIO_CHUNK} frames   Backend: {backend_str}")
    return True


# ===========================================================================
# Audio device helpers  (NixOS 25 - PipeWire/PulseAudio)
# ===========================================================================
def _get_loopback_device():
    """Return the monitor source capturing the default output, or None.

    Windows version found the WASAPI loopback matching the default output.
    On NixOS the PulseAudio server (provided by pipewire-pulse) resolves
    @DEFAULT_MONITOR@ to exactly that: the monitor of the default sink.
    Returns a device descriptor understood by _audio_cmd().
    """
    if _audio_backend is None:
        return None
    # The descriptor is the logical "@DEFAULT_MONITOR@" name; _audio_cmd()
    # translates it per backend (parecord: --device=, pw-record:
    # stream.capture.sink property).  If pactl exists, probe the server so a
    # dead daemon is reported at capture time rather than silently guessed.
    try:
        subprocess.run(
            ["pactl", "info"],
            capture_output=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        pass   # not fatal - the thread prints a warning if capture fails
    return "@DEFAULT_MONITOR@"


def _get_default_mic():
    """Return the default input (microphone) source, or None.

    Windows version used the WASAPI default input device.  On NixOS the
    descriptor is the logical "@DEFAULT_SOURCE@" name; _audio_cmd()
    translates it per backend (parecord: --device=@DEFAULT_SOURCE@,
    pw-record: --target auto, which the session manager links to the
    default input).
    """
    if _audio_backend is None:
        return None
    return "@DEFAULT_SOURCE@"


# ===========================================================================
# Audio capture thread  —  STREAMING RAW PCM -> WAV (O(1) RAM)
# ===========================================================================
def _audio_capture_thread(device: str, raw_path: str, wav_path: str,
                           stop_event: threading.Event):
    """
    Stream audio from a PipeWire/PulseAudio source into a WAV file.

    NixOS 25 conversion of the pyaudiowpatch thread:
      * The CLI tool (parecord/pw-record) is launched as a subprocess writing
        raw s16le PCM.  To keep RAM O(1) the raw bytes are NOT accumulated:
        the tool writes to stdout and this loop converts each chunk straight
        into the WAV.  (If stdout capture is unavailable, a fallback lets the
        tool write the raw file directly, and the WAV conversion happens once
        after the stop.)
      * Peak in-memory usage per device is a single AUDIO_CHUNK.

    Monitor silence-padding (kept from the Windows version):
        A PipeWire/PulseAudio monitor source - like the WASAPI loopback -
        emits NO data while nothing renders to the sink.  Without correction
        the WAV contains no silence for that period, so all subsequent audio
        shifts earlier than the video.  Fix: before writing each real chunk,
        compare the WAV's logical timeline (frames_written / sample_rate)
        against wall-clock elapsed time.  Any gap larger than one chunk
        duration means the source was blocked; pad the WAV with zero-byte
        (silence) frames to cover the missing time.  Applied to the monitor
        (system) source only; the mic captures continuously and needs no
        correction.
    """
    tool        = _audio_backend
    is_loopback = (device == "@DEFAULT_MONITOR@")
    channels    = AUDIO_CHANNELS
    rate        = AUDIO_RATE
    sample_width = AUDIO_SAMPLE_WIDTH

    if tool is None:
        return

    proc = None
    wav_created = False
    try:
        cmd = _audio_cmd(tool, device, None)   # None -> stdout mode
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError as e:
        print(f"WARNING: could not start {tool} for '{device}': {e}")
        return

    # One chunk of digital silence: AUDIO_CHUNK frames × channels × bytes-per-sample.
    silence_chunk    = bytes(AUDIO_CHUNK * channels * sample_width)
    chunk_frames     = AUDIO_CHUNK            # PCM frames per chunk
    chunk_duration   = AUDIO_CHUNK / rate     # seconds of audio per chunk
    chunk_bytes      = chunk_frames * channels * sample_width
    frames_written   = 0                      # total PCM frames written to WAV
    wrote_any       = False
    raw_leftover    = b""                     # sub-chunk byte alignment buffer

    try:
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(sample_width)
            wf.setframerate(rate)
            wav_created = True

            # t_start is set here — after the capture process is running and
            # we are about to enter the read loop — so the wall-clock
            # reference matches the audio capture start time used by the
            # caller (_capture_segment).
            t_start = time.perf_counter()

            paused_at = None
            while not stop_event.is_set():
                paused = is_paused       # one snapshot per iteration
                if paused and paused_at is None:
                    paused_at = time.perf_counter()
                elif not paused and paused_at is not None:
                    t_start += time.perf_counter() - paused_at
                    paused_at = None
                try:
                    # Never block: an idle source must still see stop/pause.
                    if not select.select([proc.stdout], [], [], 0.1)[0]:
                        continue
                    data = proc.stdout.read(chunk_bytes)
                except OSError:
                    break
                if not data:
                    break   # capture process exited (server stopped / device gone)

                # Align to whole PCM frames before the sync logic.
                data = raw_leftover + data
                usable = (len(data) // (channels * sample_width)) * (channels * sample_width)
                raw_leftover = data[usable:]
                data = data[:usable]
                if not data:
                    continue
                if paused:
                    continue        # drain and discard while paused
                got_frames = len(data) // (channels * sample_width)

                if is_loopback:
                    # How far the WAV timeline has progressed (seconds).
                    elapsed_audio = frames_written / rate
                    # How much real time has passed since we started reading.
                    elapsed_real  = time.perf_counter() - t_start
                    # Gap = real time ahead of WAV timeline, minus the time the
                    # chunk we are about to write already accounts for.
                    chunk_dur_now = got_frames / rate
                    gap = elapsed_real - elapsed_audio - chunk_dur_now
                    if gap > chunk_duration:
                        # Source was blocked (no system audio playing).
                        # Insert silence frames to cover the missing time so
                        # subsequent audio lands at the correct WAV position.
                        silent_frames = int(gap * rate)
                        # write silence in whole chunks to bound RAM usage
                        while silent_frames >= AUDIO_CHUNK:
                            wf.writeframes(silence_chunk)
                            frames_written += AUDIO_CHUNK
                            silent_frames -= AUDIO_CHUNK
                        if silent_frames > 0:
                            wf.writeframes(bytes(silent_frames * channels * sample_width))
                            frames_written += silent_frames

                wf.writeframes(data)
                frames_written += got_frames
                wrote_any = True
    finally:
        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            except OSError:
                pass
        try:
            proc.stdout.close()  # type: ignore[union-attr]
        except Exception:
            pass

        if not wrote_any and os.path.exists(wav_path):
            try:
                os.remove(wav_path)
            except OSError:
                pass


# ===========================================================================
# ffmpeg mux  —  stream-copy video, encode audio only
# ===========================================================================
def _mux(video_buf: "_VideoBuffer", loopback_wav, mic_wav,
         output_path: str, config: dict):
    """
    Mux pre-encoded H.264 (from _VideoBuffer) with up to two WAV audio sources.

    VIDEO IS STREAM-COPIED (-c:v copy).
      - In-RAM path : video bytes are streamed from the chunk list to ffmpeg
                      stdin via a dedicated feeder thread.
      - Spill path  : video is read from the spill .h264 file on disk.
      Either way, no libx264 re-encode happens here.

    Mux time: 5-60 seconds (AAC audio encode + container remux only).
    After ffmpeg finishes reading, video_buf.discard() frees RAM / deletes the
    spill file so the previous segment's storage is reclaimed immediately.
    """
    ffmpeg = _ffmpeg_exe()
    cmd    = [ffmpeg, "-y",
              "-threads", str(_thread_cap)]
    rate = ["-r", str(config["fps"])]       # raw H.264 carries no timestamps

    # ---- video input -------------------------------------------------------
    if video_buf.spilled:
        # Spill file on disk – feed as a normal path input.
        cmd += rate + ["-f", "h264", "-i", video_buf.spill_path]
        feeder_thread = None
    else:
        # In-RAM chunks – pipe to ffmpeg stdin.
        cmd += rate + ["-f", "h264", "-i", "pipe:0"]
        feeder_thread = None      # created after Popen below

    # ---- audio inputs ------------------------------------------------------
    audio_src_indices = []
    for wav in (loopback_wav, mic_wav):
        if wav and os.path.exists(wav) and os.path.getsize(wav) > 44:
            cmd += ["-i", wav]
            audio_src_indices.append(len(audio_src_indices) + 1)

    # ---- stream-copy video; encode audio -----------------------------------
    cmd += ["-c:v", "copy"]

    if len(audio_src_indices) == 2:
        fc = (f"[{audio_src_indices[0]}:a][{audio_src_indices[1]}:a]"
              f"amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[aout]")
        cmd += ["-filter_complex", fc,
                "-filter_complex_threads", str(_thread_cap),
                "-map", "0:v", "-map", "[aout]"]
    elif len(audio_src_indices) == 1:
        cmd += ["-map", "0:v", "-map", f"{audio_src_indices[0]}:a"]
    else:
        cmd += ["-map", "0:v"]

    if audio_src_indices:
        bitrate_kbps = configure.effective_audio_bitrate(config)
        cmd += ["-c:a", "aac", "-b:a", f"{bitrate_kbps}k"]

    cmd += [output_path]

    src_desc = (f"spill:{os.path.basename(video_buf.spill_path)}"
                if video_buf.spilled
                else f"RAM:{video_buf.ram_size_mb:.0f} MB")
    print(f"Muxing (BG)  -> {os.path.basename(output_path)}"
          f"  [stream copy + AAC, src={src_desc}, "
          f"threads={_thread_cap}/{os.cpu_count() or 2}]")

    stdin_pipe = subprocess.PIPE if not video_buf.spilled else None

    proc = subprocess.Popen(
        cmd,
        stdin  = stdin_pipe,
        stdout = subprocess.DEVNULL,
        stderr = subprocess.PIPE,
    )

    # ---- stderr drainer thread ---------------------------------------------
    # CRITICAL: ffmpeg writes progress stats to stderr continuously.
    # If stderr is piped but never read, the 64 KB OS pipe buffer fills and
    # ffmpeg blocks trying to write more output.  proc.wait() then waits for
    # ffmpeg to exit, ffmpeg never exits → deadlock.
    # This thread drains stderr into a list so it is always available for
    # error reporting without ever blocking ffmpeg.
    _stderr_buf: list[bytes] = []

    def _stderr_drainer():
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                _stderr_buf.append(chunk)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_stderr_drainer, daemon=True,
                                      name="mux-stderr")
    stderr_thread.start()

    # ---- RAM feeder thread -------------------------------------------------
    # Streams in-RAM chunks to ffmpeg's stdin without blocking the caller.
    # Runs as a daemon thread; closes stdin when done so ffmpeg knows EOF.
    def _feed_stdin():
        try:
            for chunk in video_buf.iter_chunks():
                proc.stdin.write(chunk)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            try:
                proc.stdin.close()
            except OSError:
                pass

    if not video_buf.spilled:
        feeder_thread = threading.Thread(target=_feed_stdin, daemon=True,
                                         name="mux-feeder")
        feeder_thread.start()

    ret = proc.wait()

    if feeder_thread is not None:
        feeder_thread.join(timeout=30)

    # stderr drainer should be done since ffmpeg has exited; short join.
    stderr_thread.join(timeout=10)

    # Free RAM / delete spill file now that ffmpeg has consumed the buffer.
    video_buf.discard()

    if ret != 0:
        stderr_text = b"".join(_stderr_buf).decode(errors="replace")
        print(f"WARNING: ffmpeg mux failed for {os.path.basename(output_path)}.")
        print(stderr_text[-2000:])


# ===========================================================================
# Background mux-and-cleanup task
# ===========================================================================
def _mux_and_cleanup(video_buf: "_VideoBuffer",
                     lb_wav: str | None, mic_wav: str | None,
                     final_path: str, config: dict):
    """
    Runs in a ThreadPoolExecutor worker.
    1. Mux H.264 buffer + audio WAVs -> final_path  (stream copy, seconds).
    2. _mux() calls video_buf.discard() on completion  -> RAM freed.
    3. Delete audio WAV temp files.
    4. Update shared globals.
    """
    global last_output_file, pending_mux_count

    try:
        _mux(video_buf, lb_wav, mic_wav, final_path, config)
    finally:
        for p in filter(None, (lb_wav, mic_wav)):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

        with _pending_mux_lock:
            pending_mux_count = max(0, pending_mux_count - 1)

    if os.path.exists(final_path):
        last_output_file = final_path
        print(f"Segment saved : {final_path}")
    else:
        print(f"WARNING: expected output not found: {final_path}")

# ===========================================================================
# Segment capture  (inner)
# ===========================================================================
def _capture_segment(config: dict, segment_num: int,
                     split_limit: float | None,
                     sct
                     ) -> tuple | None:
    """
    Capture one segment of frames and encode them in real-time via an ffmpeg
    stdin pipe.  Encoded H.264 output is buffered in RAM (_VideoBuffer) rather
    than written to disk.

    Pipeline:
        mss grab -> cv2 BGRA->BGR -> [frame queue, 30 frames]
        -> pipe_writer thread -> ffmpeg stdin (rawvideo)
        -> libx264 real-time encoder
        -> ffmpeg stdout -> stdout_reader thread -> _VideoBuffer (RAM / spill)

    The pipe_writer and stdout_reader threads run concurrently so neither the
    grab loop nor the encoder ever blocks waiting for the other.

    Returns:
        (outcome, video_buf, lb_wav_or_None, mic_wav_or_None, final_path)
        outcome: "split" | "done"
    Returns None on a fatal ffmpeg startup error.
    """
    global current_temp_video, _segment_start_time, current_segment_num
    global _current_video_buf

    current_segment_num = segment_num

    w       = config["resolution"]["width"]
    h       = config["resolution"]["height"]
    fps     = config["fps"]
    out_dir = config["output_path"]
    os.makedirs(out_dir, exist_ok=True)

    # Audio WAV paths still go to temp dir (audio is tiny: ~100 MB / hr).
    stamp   = int(time.time())
    tmp_dir = tempfile.gettempdir()
    lb_wav  = os.path.join(tmp_dir, f"d264_loopback_{stamp}_s{segment_num:03d}.wav")
    mic_wav = os.path.join(tmp_dir, f"d264_mic_{stamp}_s{segment_num:03d}.wav")

    # Spill path is only used if the RAM buffer overflows.
    spill_path = os.path.join(tmp_dir, f"d264_spill_{stamp}_s{segment_num:03d}.h264")

    # Determine final output path.
    container = config.get("container_format", "MKV").lower()
    date_str  = time.strftime("%Y_%m_%d")
    if split_limit is not None:
        base_name = f"Desktop_Video_{date_str}_S{segment_num:03d}"
    else:
        base_name = f"Desktop_Video_{date_str}"
    base  = os.path.join(out_dir, base_name)
    final = f"{base}.{container}"
    ctr   = 1
    while os.path.exists(final):
        final = f"{base}_{ctr:03d}.{container}"
        ctr  += 1

    # Adaptive RAM buffer limit for this segment.
    buf_limit  = _calc_buffer_limit(config)
    video_buf  = _VideoBuffer(max_bytes=buf_limit, spill_path=spill_path)
    _current_video_buf = video_buf  # Make accessible for RAM monitoring in displays.py

    # current_temp_video shows "RAM" in the monitor display; if spilled the
    # display will still show "RAM" (the spill is an implementation detail).
    current_temp_video = "(RAM buffer)"

    # ---- Identify audio devices (NixOS: monitor + default source) ----------
    loopback_info = _get_loopback_device()
    mic_info      = _get_default_mic()

    if segment_num == 1:
        ram_frac_pct = config.get("max_ram_usage", 50)
        print(f"  Video buffer : {buf_limit / (1024**3):.1f} GB cap "
              f"({ram_frac_pct}% of {_get_available_ram_gb():.1f} GB free RAM, "
              f"max {_RAM_BUFFER_HARD_CAP_GB:.0f} GB)")
        if loopback_info:
            print(f"  System audio : default sink monitor ({loopback_info})")
        else:
            print("  System audio : unavailable")
        if mic_info:
            print(f"  Microphone   : default source ({mic_info})")
        else:
            print("  Microphone   : unavailable")

    # NOTE: Audio threads are started later, after the ffmpeg pipeline is fully
    # ready (see below).  Starting audio here — before ffmpeg launches — creates
    # a 200–400 ms gap between the audio clock and the first video frame.
    # A PipeWire monitor does not emit silence packets when the sink is
    # idle, so that gap produces no WAV data; the WAV then begins at the first
    # real sound, which the muxer places at timestamp 0 while the video is
    # already hundreds of milliseconds in.  Result: audio permanently ahead of
    # picture.  Keeping audio/video start times as close as possible avoids this.
    stop_audio    = threading.Event()
    audio_threads = []

    # ---- Launch ffmpeg: rawvideo -> libx264 -> raw H.264 on stdout --------
    #
    # Output format is raw H.264 Annex B (-f h264) because:
    #   a) It does not require seeking to write a container header, so the
    #      stream can start immediately and be buffered linearly in RAM.
    #   b) ffmpeg's mux step reads it back with -f h264 -i pipe:0 (or file),
    #      which also doesn't require seeking.  -c:v copy then just rewraps
    #      the already-encoded stream into MKV/MP4.
    #
    # -thread_queue_size 512 : ffmpeg input demuxer read-ahead buffer;
    #                          decouples I/O from the encoder thread pool.
    # -an                    : no audio here; audio is added at mux time.
    ffmpeg_exe   = _ffmpeg_exe()
    video_params = configure.get_video_params(config)

    ffmpeg_cmd = [
        ffmpeg_exe, "-y",
        "-f",                "rawvideo",
        "-vcodec",           "rawvideo",
        "-s",                f"{w}x{h}",
        "-pix_fmt",          "bgr24",
        "-r",                str(fps),
        "-thread_queue_size", "512",
        "-i",                "pipe:0",
        "-c:v",              "libx264",
        "-threads",          str(_thread_cap),
    ] + video_params + [
        "-an",
        "-f", "h264",
        "pipe:1",           # encoded H.264 -> Python's stdout read loop
    ]

    try:
        ffmpeg_proc = subprocess.Popen(
            ffmpeg_cmd,
            stdin  = subprocess.PIPE,
            stdout = subprocess.PIPE,
            stderr = subprocess.PIPE,
        )
    except OSError as e:
        print(f"ERROR: could not launch ffmpeg for segment {segment_num}: {e}")
        video_buf.discard()
        _current_video_buf = None  # Clear reference on error
        stop_audio.set()
        for t in audio_threads:
            t.join(timeout=5)
        current_temp_video = None
        return None

    # ---- stderr drainer thread --------------------------------------------
    # CRITICAL: ffmpeg writes progress stats to stderr continuously.
    # If stderr is piped but never read, the 64 KB OS pipe buffer fills and
    # ffmpeg blocks trying to write more output.  wait() then waits for ffmpeg
    # to exit, ffmpeg never exits → deadlock → 120 s timeout → killed process.
    # This thread drains stderr into a list so it is always available for
    # error reporting without ever blocking ffmpeg.
    _stderr_buf: list[bytes] = []

    def _stderr_drainer():
        try:
            while True:
                chunk = ffmpeg_proc.stderr.read(4096)
                if not chunk:
                    break
                _stderr_buf.append(chunk)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_stderr_drainer, daemon=True,
                                     name=f"stderr-s{segment_num}")
    stderr_thread.start()

    # ---- stdout reader thread ---------------------------------------------
    # Reads encoded H.264 bytes from ffmpeg's stdout into the video_buf.
    # Must run concurrently with the grab loop; if this thread stalls,
    # the stdout pipe fills and ffmpeg blocks, which would starve the encoder.
    _STDOUT_READ_SIZE = 256 * 1024   # 256 KB per read – balances latency/overhead

    def _stdout_reader():
        try:
            while True:
                chunk = ffmpeg_proc.stdout.read(_STDOUT_READ_SIZE)
                if not chunk:
                    break
                video_buf.write(chunk)
        except OSError:
            pass
        finally:
            video_buf.close()

    stdout_thread = threading.Thread(target=_stdout_reader, daemon=True,
                                     name=f"stdout-s{segment_num}")
    stdout_thread.start()

    # ---- pipe writer thread -----------------------------------------------
    # Writes raw BGR frames from the bounded queue to ffmpeg's stdin.
    frame_q = _queue.Queue(maxsize=_PIPE_QUEUE_DEPTH)

    def _pipe_writer():
        while True:
            item = frame_q.get()
            if item is None:
                break
            try:
                ffmpeg_proc.stdin.write(item)
            except (BrokenPipeError, OSError):
                while True:
                    try:
                        frame_q.get_nowait()
                    except _queue.Empty:
                        break
                break

    pipe_thread = threading.Thread(target=_pipe_writer, daemon=True,
                                   name=f"pipe-s{segment_num}")
    pipe_thread.start()

    seg_label = f"S{segment_num:03d}" if split_limit else "recording"
    print(f"Capturing {seg_label} -> {final}")

    # ---- Start audio threads (deferred until ffmpeg pipeline is ready) -----
    # Starting audio here — after ffmpeg has launched and all pipeline threads
    # are running — keeps the audio start time within ~50 ms of the first
    # video frame.  The brief sleep gives the capture subprocesses time to
    # connect to the PipeWire sources before the grab loop fires so the two
    # clocks are tightly aligned.
    if loopback_info:
        t = threading.Thread(target=_audio_capture_thread,
                             args=(loopback_info, lb_wav + ".raw", lb_wav, stop_audio),
                             daemon=True, name=f"audio-lb-s{segment_num}")
        t.start()
        audio_threads.append(t)

    if mic_info:
        t = threading.Thread(target=_audio_capture_thread,
                             args=(mic_info, mic_wav + ".raw", mic_wav, stop_audio),
                             daemon=True, name=f"audio-mic-s{segment_num}")
        t.start()
        audio_threads.append(t)

    # Allow the capture subprocesses to connect before the first frame is
    # grabbed.  50 ms is enough for the source connection to complete; it
    # costs half a frame at 30 fps but eliminates the 200-400 ms gap that
    # caused the sync drift.
    if audio_threads:
        time.sleep(0.05)

    frame_dur            = 1.0 / fps
    next_tick            = time.perf_counter()
    _segment_start_time  = time.time()
    result               = "done"
    frames_dropped       = 0
    # Use configured display index (1 = primary by default). Clamp to valid range.
    disp_idx = 1
    wanted = configure.selected_monitor(config)
    if sct and wanted:                      # X11: match mss monitor by position
        for i, m in enumerate(sct.monitors[1:], 1):
            if (m["left"], m["top"]) == (wanted["x"], wanted["y"]):
                disp_idx = i
    if sct and (disp_idx < 1 or disp_idx >= len(sct.monitors)):
        disp_idx = 1
    monitor = sct.monitors[disp_idx] if sct else None

    # ---- Frame grab loop --------------------------------------------------
    while is_capturing:
        if is_paused:
            time.sleep(0.05)
            next_tick = time.perf_counter()
            continue

        if split_limit is not None:
            if (time.time() - _segment_start_time) >= split_limit:
                result = "split"
                break

        now = time.perf_counter()
        if now < next_tick:
            time.sleep(max(0.0, next_tick - now - 0.001))
            continue

        try:
            frame = (np.asarray(sct.grab(monitor), dtype=np.uint8) if sct
                     else _portal_source.grab())
        except Exception as e:                              # noqa: BLE001
            print(f"  ERROR: screen grab failed: {e}")
            break
        bgr   = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

        if bgr.shape[1] != w or bgr.shape[0] != h:
            bgr = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_LINEAR)

        # tobytes() produces a safe copy (mss may reuse its internal buffer).
        # Non-blocking put: drop frame rather than stall the grab timer.
        try:
            frame_q.put_nowait(bgr.tobytes())
        except _queue.Full:
            frames_dropped += 1

        next_tick += frame_dur

    # ---- Flush and close stdin -------------------------------------------
    if pipe_thread.is_alive():
        frame_q.put(None)       # sentinel: tells pipe_writer to exit
    pipe_thread.join(timeout=60)

    try:
        ffmpeg_proc.stdin.close()
    except OSError:
        pass

    # Wait for ffmpeg to flush encoder buffers.  With zerolatency tune the
    # flush is near-instant; 120 s is a generous safety margin.
    try:
        ret = ffmpeg_proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        ffmpeg_proc.kill()
        ret = ffmpeg_proc.wait()
        print(f"  WARNING: ffmpeg timed out flushing segment {segment_num}; process killed.")

    # stdout_reader exits when stdout closes (which happens after ffmpeg exits)
    stdout_thread.join(timeout=30)

    # stderr_drainer should already be done since ffmpeg has exited; short join.
    stderr_thread.join(timeout=10)

    if frames_dropped:
        print(f"  Warning: {frames_dropped} frame(s) dropped "
              f"(pipe queue full – encoder may need faster preset or lower thread cap)")
    if ret != 0:
        stderr_text = b"".join(_stderr_buf).decode(errors="replace")
        print(f"  WARNING: ffmpeg exited with code {ret} for segment {segment_num}.")
        print(stderr_text[-2000:])

    if video_buf.spilled:
        print(f"  Note: segment {segment_num} spilled to disk "
              f"({video_buf.spill_path}) – RAM cap was reached.")

    # ---- Stop audio -------------------------------------------------------
    stop_audio.set()
    for t in audio_threads:
        t.join(timeout=10)

    actual_lb_wav  = lb_wav  if (loopback_info and os.path.exists(lb_wav))  else None
    actual_mic_wav = mic_wav if (mic_info      and os.path.exists(mic_wav)) else None

    # Remove leftover intermediate raw files (normally absent: stdout mode
    # never creates them; kept for safety if a backend wrote them anyway).
    for p in (lb_wav + ".raw", mic_wav + ".raw"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    current_temp_video  = None
    _segment_start_time = None
    _current_video_buf  = None  # Clear reference when segment completes

    return result, video_buf, actual_lb_wav, actual_mic_wav, final

# ===========================================================================
# Main capture loop  (outer – manages segment pipeline)
# ===========================================================================
def _capture_loop(config: dict):
    """
    Outer loop managing multi-segment capture with a pipelined mux.

    Memory lifecycle per segment:
      1. _capture_segment() fills a _VideoBuffer in RAM (or spill file).
      2. _mux_and_cleanup() is submitted to the background executor;
         it reads the buffer (seconds), calls discard() immediately on
         completion, then encodes audio and finalises the container.
      3. By the time the next segment's buffer begins filling, the previous
         segment's RAM has already been freed.  At steady state, only one
         segment's worth of encoded video occupies RAM at any given moment.
    """
    global is_capturing, last_segment_count, current_segment_num
    global pending_mux_count, _mux_executor, _mux_futures

    splits_enabled = config.get("video_splits", False)
    split_limit    = SPLIT_DURATION if splits_enabled else None

    executor       = concurrent.futures.ThreadPoolExecutor(max_workers=1,
                                                           thread_name_prefix="mux")
    _mux_executor  = executor
    futures: list[concurrent.futures.Future] = []
    _mux_futures   = futures

    segment_num        = 1
    last_segment_count = 0

    # Reuse a single mss context to avoid X11/Wayland connection re-init.
    with (contextlib.nullcontext() if _portal_source else mss.mss()) as sct:
        while is_capturing:
            result = _capture_segment(config, segment_num, split_limit, sct)

            if result is None:
                break

            outcome, video_buf, lb_wav, mic_wav, final_path = result
            last_segment_count += 1

            with _pending_mux_lock:
                pending_mux_count += 1

            future = executor.submit(
                _mux_and_cleanup, video_buf, lb_wav, mic_wav, final_path, config
            )
            futures.append(future)

            if outcome == "split" and is_capturing:
                segment_num += 1
                # The new segment's _VideoBuffer is allocated fresh in
                # _capture_segment before the old one has been freed.
                # Peak RAM: current segment buffer + previous segment buffer.
                # _calc_buffer_limit() samples free RAM at segment start,
                # so if the previous buffer is still being read by the mux
                # (unlikely given stream-copy speed but possible on slow
                # storage for the output file), the new limit is reduced
                # accordingly.
            else:
                break

    # _capture_loop owns the executor it created; shut it down here so that
    # stop_capture() cannot race executor.submit() by shutting the executor
    # down from a different thread while this loop might still be submitting.
    # shutdown(wait=False) means "stop accepting new futures but let any
    # already-submitted futures run to completion."
    executor.shutdown(wait=False)
    _mux_executor = None

    current_segment_num = 1


# ===========================================================================
# Public API  (called by launcher.py / displays.py)
# ===========================================================================
def start_capture(config: dict):
    global is_capturing, capture_thread, capture_start_time
    global last_output_file, current_temp_video
    global last_segment_count, current_segment_num, _segment_start_time
    global pending_mux_count, _mux_futures
    global is_paused, pause_started, _portal_source

    if is_capturing:
        print("Already capturing.")
        return

    global _thread_cap
    _thread_cap = _cap_threads(config.get("max_threads", _MAX_THREADS))
    cv2.setNumThreads(_thread_cap)
    print(f"  Threads : {_thread_cap} / {os.cpu_count() or 2}")

    is_paused, pause_started = False, None
    if is_wayland():
        res = config["resolution"]
        # Raises if the share is cancelled, before anything is marked active.
        monitor = configure.selected_monitor(config)
        if not monitor:
            raise RuntimeError("no monitor detected - restart the program")
        _portal_source = PortalSource(res["width"], res["height"], monitor)

    last_output_file    = None
    current_temp_video  = None
    last_segment_count  = 0
    current_segment_num = 1
    _segment_start_time = None
    pending_mux_count   = 0
    _mux_futures        = []
    capture_start_time  = time.time()
    is_capturing        = True

    capture_thread = threading.Thread(target=_capture_loop, args=(config,),
                                      daemon=True, name="capture-loop")
    capture_thread.start()


def stop_capture():
    """
    Signal the capture loop to stop, then wait for all work to complete.

    Sequence:
      1. Set is_capturing = False  -> grab loop exits on next iteration.
      2. Join capture thread (up to 60 s).  With the stderr drainer fix the
         ffmpeg flush is near-instant; 60 s is a generous safety margin.
         The executor is shut down by _capture_loop itself when it exits,
         so there is no race between this join and executor.submit().
      3. Wait for any already-submitted mux futures.  These are fast
         (stream copy + AAC); they may already be done by the time we get here.
    """
    global is_capturing, capture_thread, _mux_executor
    global is_paused, pause_started, _portal_source

    if not is_capturing:
        print("Not currently capturing.")
        return

    is_capturing = False

    # Wait for the capture thread to finish.  It exits once the grab loop
    # stops, ffmpeg flushes (fast with stderr drainer), and _capture_loop
    # shuts down the executor.  60 s covers any edge-case encoder flush.
    if capture_thread and capture_thread.is_alive():
        capture_thread.join(timeout=60)

    capture_thread = None
    is_paused, pause_started = False, None
    if _portal_source:
        _portal_source.close()
        _portal_source = None

    # Wait for any in-flight mux futures.  The executor is already shut down
    # (or being shut down) by _capture_loop; we just need the results.
    futures_to_wait = list(_mux_futures)
    if futures_to_wait:
        remaining = sum(1 for f in futures_to_wait if not f.done())
        if remaining:
            print(f"  Waiting for {remaining} segment mux job(s) to complete ...")
        for future in futures_to_wait:
            try:
                future.result()
            except Exception as e:
                print(f"  Mux error: {e}")

    # Executor is owned and shut down by _capture_loop.  If for any reason
    # it was not cleaned up there (e.g. fatal exception in the loop), do it now.
    if _mux_executor is not None:
        _mux_executor.shutdown(wait=False)
        _mux_executor = None


def cleanup():
    """Called on application exit – nothing to terminate on NixOS (the audio
    subprocesses are owned and reaped by their capture threads); kept for API
    compatibility with launcher.py."""
    if is_capturing:
        stop_capture()
