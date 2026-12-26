#!/usr/bin/env bash
# Desktop-Capture-Nix25 - NixOS 25 / Python 3.12
# Converted from Desktop-264-Capture.bat (Windows 8.1+ / Python 3.11)

set -u

# ==== Admin Check ============================================================
# NixOS has no "run as administrator" equivalent for user programs; instead we
# check that this is a normal (non-root) user session.  Recording, the venv and
# the data folder all live inside the user's home directory, so root is not
# needed (and running as root would actually be harmful to the venv ownership).
if [ "$(id -u)" -eq 0 ]; then
    echo "Error: Do NOT run this script as root!"
    sleep 2
    echo "Start it as your normal desktop user instead."
    sleep 2
    exit 1
fi
echo "Status: Desktop user session"
sleep 1

# Fix working Dir (same trick as 'cd /d "%~dp0"' in the batch file)
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR" || exit 1

# ==== Static Configuration ===================================================
TITLE="Desktop-Capture-Nix25"
printf '\033]2;%s\007' "$TITLE"          # set terminal title (replaces 'title %TITLE%')
printf '\033[8;30;80t'                      # request an 80x30 console (replaces 'mode con')

VENV=".venv"
PY="$VENV/bin/python"

MAIN_MENU() {
    clear
    echo "==============================================================================="
    echo "   Desktop-Capture-Nix25: Bash Menu"
    echo "==============================================================================="
    echo
    echo
    echo
    echo
    echo
    echo
    echo
    echo "   1) Launch Desktop-Capture-Nix25"
    echo
    echo "   2) Launch Desktop-Capture-Nix25 (debug)"
    echo
    echo "   3) Install Requirements"
    echo
    echo
    echo
    echo
    echo
    echo
    echo "-------------------------------------------------------------------------------"
    read -r -p "Selection; Menu Options = 1-3, Quit = Q: " choice
    case "$choice" in
        1) LAUNCH_NORMAL ;;
        2) LAUNCH_DEBUG ;;
        3) INSTALL ;;
        [Qq]) exit 0 ;;
        *)
            echo "Invalid selection."
            read -r -p "Press ENTER to continue..." _
            MAIN_MENU
            ;;
    esac
}

LAUNCH_NORMAL() {
    clear
    echo "==============================================================================="
    echo "   Desktop-Capture-Nix25: Launching (Normal Mode)..."
    echo "==============================================================================="
    echo
    echo "   The console will close in 3 seconds."
    echo "   The application will continue running in the background."
    echo
    sleep 1
    if [ ! -x "$PY" ]; then
        echo
        echo " Virtual environment not found. Run option 3 first."
        echo
        read -r -p "Press ENTER to continue..." _
        MAIN_MENU
        return
    fi
    # Start detached so this bash script can exit while Python keeps running
    mkdir -p data
    nohup "$PY" launcher.py >data/launcher.log 2>&1 &
    APP_PID=$!
    sleep 3
    if ! kill -0 "$APP_PID" 2>/dev/null; then
        echo
        echo " The program stopped during startup:"
        tail -n 20 data/launcher.log
        read -r -p "Press ENTER to continue..." _
        MAIN_MENU
        return
    fi
    exit 0
}

LAUNCH_DEBUG() {
    clear
    echo "==============================================================================="
    echo "   Desktop-Capture-Nix25: Launching (Debug Mode)..."
    echo "==============================================================================="
    echo
    echo "   Console will remain open to show logs."
    echo "   Close the App Window to return to this menu."
    echo
    sleep 1
    if [ ! -x "$PY" ]; then
        echo
        echo " Virtual environment not found. Run option 3 first."
        echo
        read -r -p "Press ENTER to continue..." _
        MAIN_MENU
        return
    fi
    # Pass --debug flag to enable verbose logging in launcher.py
    "$PY" launcher.py --debug
    MAIN_MENU
}

INSTALL() {
    clear
    echo "==============================================================================="
    echo "   Desktop-Capture-Nix25: Installing..."
    echo "==============================================================================="
    echo
    sleep 1
    # Any python3 can run the installer; the app's venv is always built from
    # the Nix python 3.12, whatever python3 happens to be on this system.
    PY_BIN="$(command -v python3.12 || command -v python3 || true)"
    if [ -n "$PY_BIN" ]; then
        "$PY_BIN" "$APP_DIR/installer.py"
    else
        nix-shell -p python312 --run "python3 installer.py"
    fi
    MAIN_MENU
}

MAIN_MENU
