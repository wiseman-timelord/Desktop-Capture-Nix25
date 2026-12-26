# scripts/nixenv.py
# Runtime side of the Nix environment built by installer.py (data/nix-env.json).
# Standard library only: it runs before numpy/cv2/gradio are imported.

import ctypes.util
import json
import os
import shutil
import sys

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(APP_ROOT, "data", "nix-env.json")
_MARKER  = "DCN25_LD_APPLIED"


def load() -> dict:
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def tool(name: str, fallback: str = "") -> str:
    """Path of a tool from the Nix environment, else from PATH."""
    return load().get(name) or shutil.which(fallback or name) or ""


def ensure_runtime_env():
    """Re-exec once with LD_LIBRARY_PATH set (pip wheels need libstdc++ etc.),
    add the Nix audio/PCI/xdg tools to PATH, and fix find_library for mss."""
    env = load()
    if not env:
        sys.exit("data/nix-env.json is missing or stale - run option 3 (Install).")
    if not os.environ.get(_MARKER):
        os.environ["DCN25_ORIG_LD"] = os.environ.get("LD_LIBRARY_PATH", "")
        os.environ["LD_LIBRARY_PATH"] = ":".join(
            p for p in (env["lib_path"], os.environ["DCN25_ORIG_LD"]) if p)
        os.environ[_MARKER] = "1"
        os.execv(sys.executable, [sys.executable] + sys.argv)

    # Appended, so tools already on the system keep priority.
    extra = [os.path.dirname(env[k]) for k in ("parecord", "lspci", "xdg_open")]
    os.environ["PATH"] = ":".join([os.environ.get("PATH", "")] + extra)

    # NixOS has no ldconfig cache, so find_library("X11") returns None.
    original = ctypes.util.find_library
    dirs = env["lib_path"].split(":")

    def find_library(name):
        for d in dirs:
            for suffix in (".so", ".so.1", ".so.2", ".so.3", ".so.6"):
                path = os.path.join(d, f"lib{name}{suffix}")
                if os.path.exists(path):
                    return path
        return original(name)

    ctypes.util.find_library = find_library      # must run before "import mss"


def child_env() -> dict:
    """Environment for programs outside the venv (window, portal, players):
    they must not inherit our LD_LIBRARY_PATH."""
    env = dict(os.environ)
    original = env.pop("DCN25_ORIG_LD", "")
    env.pop("LD_LIBRARY_PATH", None)
    env.pop(_MARKER, None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    return env
