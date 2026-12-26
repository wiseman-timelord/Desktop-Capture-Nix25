# scripts/portal.py - Wayland screen capture.
# Runs under the Nix helper interpreter.  Writes raw BGRx frames to stdout.
#   portal.py GST_LAUNCH WIDTH HEIGHT TOKEN_FILE MONITORS_JSON
# GNOME: Mutter's ScreenCast API records the named monitor, no dialog.
# Others: xdg-desktop-portal; each monitor is approved once (token per monitor).
import json
import os
import signal
import subprocess
import sys

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

MUTTER = "org.gnome.Mutter.ScreenCast"
PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_CAST = "org.freedesktop.portal.ScreenCast"

bus = Gio.bus_get_sync(Gio.BusType.SESSION)
_count = 0


def call(name, path, iface, method, args=None):
    reply = bus.call_sync(name, path, iface, method, args, None,
                          Gio.DBusCallFlags.NONE, -1, None)
    return reply.unpack()


def wait_signal(name, iface, member, path, trigger, seconds=None):
    """Subscribe, run trigger(), return the signal's arguments."""
    loop, got = GLib.MainLoop(), []

    def on_signal(*a):
        got.extend(a[5].unpack())
        loop.quit()

    sub = bus.signal_subscribe(name, iface, member, path, None,
                               Gio.DBusSignalFlags.NONE, on_signal)
    trigger()
    if seconds:
        GLib.timeout_add_seconds(seconds, loop.quit)
    loop.run()
    bus.signal_unsubscribe(sub)
    if not got:
        sys.exit(f"no {member} reply from the desktop")
    return got


# ----- GNOME -----------------------------------------------------------------
def has_mutter():
    return call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "NameHasOwner",
                GLib.Variant("(s)", (MUTTER,)))[0]


def mutter_node(connector):
    session = call(MUTTER, "/org/gnome/Mutter/ScreenCast", MUTTER, "CreateSession",
                   GLib.Variant("(a{sv})", ({},)))[0]
    stream = call(MUTTER, session, MUTTER + ".Session", "RecordMonitor",
                  GLib.Variant("(sa{sv})", (connector, {
                      "cursor-mode": GLib.Variant("u", 1)})))[0]  # 1 = embedded
    return wait_signal(
        MUTTER, MUTTER + ".Stream", "PipeWireStreamAdded", stream,
        lambda: call(MUTTER, session, MUTTER + ".Session", "Start"), 10)[0]


# ----- xdg-desktop-portal ----------------------------------------------------
def request(method, signature, args, options):
    global _count
    _count += 1
    token = f"dcn25_{os.getpid()}_{_count}"
    options["handle_token"] = GLib.Variant("s", token)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    code, results = wait_signal(
        PORTAL, "org.freedesktop.portal.Request", "Response",
        f"{PORTAL_PATH}/request/{sender}/{token}",
        lambda: call(PORTAL, PORTAL_PATH, PORTAL_CAST, method,
                     GLib.Variant(signature, (*args, options))))
    if code != 0:
        sys.exit(f"{method}: screen sharing was cancelled or refused")
    return results


def wrong_monitor(props, target, monitors):
    """Name of the monitor picked instead of the target, or None."""
    others = [m for m in monitors if m["name"] != target["name"]]
    if "position" in props:
        pos = tuple(props["position"])
        if pos == (target["x"], target["y"]):
            return None
        return next((m["name"] for m in others if (m["x"], m["y"]) == pos), None)
    if "size" in props:
        def sizes(m):
            return {(m["w"], m["h"]),
                    (round(m["w"] / m["scale"]), round(m["h"] / m["scale"]))}
        size = tuple(props["size"])
        if size not in sizes(target):
            return next((m["name"] for m in others if size in sizes(m)), None)
    return None


def portal_node(token_file, target, monitors):
    session = request("CreateSession", "(a{sv})", (), {
        "session_handle_token": GLib.Variant("s", f"dcn25_{os.getpid()}"),
    })["session_handle"]
    options = {
        "types":        GLib.Variant("u", 1),   # monitors
        "multiple":     GLib.Variant("b", False),
        "cursor_mode":  GLib.Variant("u", 2),   # cursor drawn into the video
        "persist_mode": GLib.Variant("u", 2),   # remember the choice
    }
    if os.path.isfile(token_file):
        with open(token_file) as f:
            options["restore_token"] = GLib.Variant("s", f.read().strip())
    request("SelectSources", "(oa{sv})", (session,), options)
    started = request("Start", "(osa{sv})", (session, ""), {})
    node, props = started["streams"][0]

    picked = wrong_monitor(props, target, monitors)
    if picked:
        if os.path.isfile(token_file):
            os.remove(token_file)
        sys.exit(f"{picked} was shared but {target['name']} is selected; "
                 f"press Start again and choose {target['name']}")
    if started.get("restore_token"):
        with open(token_file, "w") as f:
            f.write(started["restore_token"])

    result, fds = bus.call_with_unix_fd_list_sync(
        PORTAL, PORTAL_PATH, PORTAL_CAST, "OpenPipeWireRemote",
        GLib.Variant("(oa{sv})", (session, {})), None,
        Gio.DBusCallFlags.NONE, -1, None, None)
    return node, fds.get(result.unpack()[0])


def main():
    gst, width, height, token_file, spec = sys.argv[1:6]
    spec = json.loads(spec)
    target = spec["target"]
    if has_mutter():
        node, fd = mutter_node(target["name"]), None
    else:
        node, fd = portal_node(token_file, target, spec["all"])

    source = ["pipewiresrc", f"path={node}", "do-timestamp=true", "keepalive-time=100"]
    if fd is not None:
        source.append(f"fd={fd}")
    # BGRx (4 bytes/pixel) has no row padding at any width, unlike BGR.
    child = subprocess.Popen(
        [gst, "-q", *source, "!",
         "videoconvert", "!", "videoscale", "add-borders=false", "!",
         f"video/x-raw,format=BGRx,width={width},height={height}", "!",
         "fdsink", "fd=1", "sync=false"],
        pass_fds=() if fd is None else (fd,))
    signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    # This process stays alive: closing its D-Bus connection ends the share.
    sys.exit(child.wait())


if __name__ == "__main__":
    main()
