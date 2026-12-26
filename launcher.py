# launcher.py - Main entry point for Desktop-Capture-Nix25.
# Initialisation, shutdown, and main loop.
# Serves the Gradio UI on localhost and shows it in the app's own window
# (scripts/window.py).  The system browser is never used.

import os
import subprocess
import sys
import time

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(APP_ROOT)                        # relative "Output" / "data" paths
sys.path.insert(0, APP_ROOT)

# MUST run before numpy/cv2/mss/gradio imports.
import scripts.nixenv as nixenv
nixenv.ensure_runtime_env()
os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import scripts.configure as configure
import scripts.displays as displays
from scripts.recorder import init_capture_system, start_capture, stop_capture, cleanup

# ---------------------------------------------------------------------------
# Recording control
# ---------------------------------------------------------------------------

def _do_start_recording(config):
    """Begin a recording session."""
    if configure.is_recording:
        return
    start_capture(config)
    configure.is_recording         = True
    configure.recording_start_time = time.time()

def _do_stop_recording():
    """Stop the current recording session and wait for mux to finish.

    configure.is_recording is intentionally NOT checked here.  displays.py
    flips that flag early (so the polling timer goes quiet) and then calls
    this function from a background thread.  stop_capture() guards itself
    against double-calls via its own recorder.is_capturing flag.
    """
    stop_capture()
    configure.is_recording         = False
    configure.recording_start_time = None

# ---------------------------------------------------------------------------
# Exit handler
# ---------------------------------------------------------------------------

_window = None   # the window subprocess


def _do_exit():
    """Graceful shutdown: stop recording, cleanup, close GUI."""
    if configure.is_recording:
        _do_stop_recording()
    cleanup()
    print("Goodbye.")
    if _window is not None and _window.poll() is None:
        _window.terminate()
    os._exit(0)


def _critical(reason: str, detail: str = ""):
    text = f"CRITICAL ERROR: {reason}\n{detail}\n"
    print("\n" + text)
    with open(os.path.join("data", "launcher_debug.log"), "w", encoding="utf-8") as f:
        f.write(text)
    print("Debug log saved to: data/launcher_debug.log")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

_HOST, _PORT = "127.0.0.1", 7833
_ICON = os.path.join(APP_ROOT, "data", "desktop_264_capture_icon.ico")


def main():
    global _window
    debug_mode = "--debug" in sys.argv
    print("Desktop-Capture-Nix25: Initialising"
          + (" (Debug Mode) ..." if debug_mode else " ..."))

    config = configure.load_configuration()
    configure.load_constants()     # GPU list written by the installer
    from scripts import utilities
    utilities.refresh_monitors()   # keeps [monitors] current if cables change

    if not init_capture_system(config):
        _critical("capture system could not initialise",
                  "Run option 3 (Install) in the bash menu, then try again.")
    os.makedirs(config.get("output_path", "Output"), exist_ok=True)

    app = displays.build_interface(
        config   = config,
        start_cb = lambda: _do_start_recording(config),
        stop_cb  = _do_stop_recording,
        exit_cb  = _do_exit,
    )
    try:
        app.launch(inbrowser=False, server_name=_HOST, server_port=_PORT,
                   show_error=True, quiet=not debug_mode,
                   prevent_thread_lock=True)
    except Exception as e:                                   # noqa: BLE001
        _critical("the UI server could not start (is the app already running?)", str(e))

    url = f"http://{_HOST}:{_PORT}"
    print(f"UI server running at {url}")

    log_path = os.path.join("data", "window.log")
    with open(log_path, "w") as log:
        _window = subprocess.Popen(
            [nixenv.tool("helper"), os.path.join(APP_ROOT, "scripts", "window.py"),
             url, _ICON],
            env=nixenv.child_env(),
            stderr=None if debug_mode else log,
        )
        code = _window.wait()      # blocks until the window is closed
    if code not in (0, -15):
        with open(log_path, errors="replace") as f:
            _critical(f"app window exited with code {code}", f.read()[-3000:])
    _do_exit()


if __name__ == "__main__":
    main()
