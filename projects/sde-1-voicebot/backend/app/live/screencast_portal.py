"""Grab one screen frame silently through the ScreenCast portal + PipeWire (GNOME Wayland).

No flash and no shutter sound, unlike the Screenshot portal. The first run shows
GNOME's "share your screen" picker once; the choice is remembered with a restore
token, so later runs don't ask. While the frame is read (about a second), GNOME
shows its screen-sharing indicator in the top bar.

Run with the *system* Python (PyGObject + GStreamer):
    /usr/bin/python3 screencast_portal.py OUT.png [MAX_WIDTH]
Exits 0 after writing OUT.png, non-zero otherwise.
"""

import os
import sys
import uuid
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

PORTAL = "org.freedesktop.portal.Desktop"
OBJ = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"
TOKEN_FILE = Path.home() / ".local/share/jarvis/screencast-token"


class Portal:
    def __init__(self) -> None:
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.loop = GLib.MainLoop()

    def request(self, method: str, args: tuple, sig: str, opts_index: int) -> dict:
        token = "jarvis" + uuid.uuid4().hex[:8]
        handle = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        out: dict = {}

        def on_response(_c, _s, _p, _i, _sig, params):
            code, res = params.unpack()
            out["code"], out["res"] = code, res
            self.loop.quit()

        sub = self.bus.signal_subscribe(
            PORTAL,
            "org.freedesktop.portal.Request",
            "Response",
            handle,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )
        args = list(args)
        args[opts_index] = {
            **args[opts_index],
            "handle_token": GLib.Variant("s", token),
        }
        self.bus.call_sync(
            PORTAL,
            OBJ,
            IFACE,
            method,
            GLib.Variant(sig, tuple(args)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        timer = GLib.timeout_add_seconds(60, self.loop.quit)
        self.loop.run()
        GLib.source_remove(timer) if out else None
        self.bus.signal_unsubscribe(sub)
        if out.get("code") != 0:
            raise SystemExit(f"{method} refused ({out.get('code')})")
        return out["res"]


def main() -> int:
    out_path = sys.argv[1]
    max_w = int(sys.argv[2]) if len(sys.argv) > 2 else 1280
    p = Portal()
    res = p.request(
        "CreateSession",
        ({"session_handle_token": GLib.Variant("s", "jarvis" + uuid.uuid4().hex[:8])},),
        "(a{sv})",
        0,
    )
    session = res["session_handle"]
    try:
        opts = {
            "types": GLib.Variant("u", 1),  # monitor
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 1),  # hidden
            "persist_mode": GLib.Variant("u", 2),  # remember until revoked
        }
        if TOKEN_FILE.exists():
            opts["restore_token"] = GLib.Variant("s", TOKEN_FILE.read_text().strip())
        p.request("SelectSources", (session, opts), "(oa{sv})", 1)
        started = p.request("Start", (session, "", {}), "(osa{sv})", 2)
        if started.get("restore_token"):
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(started["restore_token"])
            os.chmod(TOKEN_FILE, 0o600)
        node = started["streams"][0][0]
        fd_list = Gio.UnixFDList()
        ret, fds = p.bus.call_with_unix_fd_list_sync(
            PORTAL,
            OBJ,
            IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session, {})),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            fd_list,
            None,
        )
        fd = fds.get(ret.unpack()[0])

        Gst.init(None)
        pipe = Gst.parse_launch(
            f"pipewiresrc fd={fd} path={node} do-timestamp=true keepalive-time=1000 ! "
            f"videoconvert ! video/x-raw,format=RGB ! pngenc snapshot=true compression-level=1 ! "
            f"filesink location={out_path}"
        )
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(
            10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
        )
        pipe.set_state(Gst.State.NULL)
        ok = (
            msg is not None
            and msg.type == Gst.MessageType.EOS
            and os.path.getsize(out_path) > 0
        )
        if not ok:
            return 2
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        pix = GdkPixbuf.Pixbuf.new_from_file(out_path)
        w, h = pix.get_width(), pix.get_height()
        if w > max_w:
            pix = pix.scale_simple(
                max_w, int(h * max_w / w), GdkPixbuf.InterpType.BILINEAR
            )
            pix.savev(out_path, "png", [], [])
        return 0
    finally:
        try:
            p.bus.call_sync(
                PORTAL,
                session,
                "org.freedesktop.portal.Session",
                "Close",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
        except GLib.Error:
            pass


if __name__ == "__main__":
    sys.exit(main())
