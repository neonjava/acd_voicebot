"""Take a screenshot through the xdg-desktop-portal (works on GNOME Wayland).

Run with the *system* Python (it needs PyGObject): ``/usr/bin/python3 screenshot_portal.py``.
Prints the saved file path, or exits non-zero. GNOME may ask once for permission.
"""

import sys
import uuid

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402


def main() -> int:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    token = "jarvis" + uuid.uuid4().hex[:8]
    sender = bus.get_unique_name()[1:].replace(".", "_")
    handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = GLib.MainLoop()
    result: dict = {}

    def on_response(_conn, _sender, _path, _iface, _signal, params):
        code, res = params.unpack()
        result["code"] = code
        result["uri"] = res.get("uri", "")
        loop.quit()

    bus.signal_subscribe(
        "org.freedesktop.portal.Desktop",
        "org.freedesktop.portal.Request",
        "Response",
        handle,
        None,
        Gio.DBusSignalFlags.NO_MATCH_RULE,
        on_response,
    )
    bus.call_sync(
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        GLib.Variant(
            "(sa{sv})",
            (
                "",
                {
                    "handle_token": GLib.Variant("s", token),
                    "interactive": GLib.Variant("b", False),
                },
            ),
        ),
        None,
        Gio.DBusCallFlags.NONE,
        -1,
        None,
    )
    GLib.timeout_add_seconds(30, loop.quit)
    loop.run()
    if result.get("code") != 0 or not result.get("uri"):
        return 1
    path = Gio.File.new_for_uri(result["uri"]).get_path()
    if (
        "--small" in sys.argv
    ):  # downscale for the vision model, drop the full-size original
        import os
        import tempfile

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        pix = GdkPixbuf.Pixbuf.new_from_file(path)
        os.unlink(path)
        w, h = pix.get_width(), pix.get_height()
        scale = min(1.0, 1600 / max(w, 1))
        if scale < 1.0:
            pix = pix.scale_simple(
                int(w * scale), int(h * scale), GdkPixbuf.InterpType.BILINEAR
            )
        fd, path = tempfile.mkstemp(prefix="jarvis-screen-", suffix=".png")
        os.close(fd)
        pix.savev(path, "png", [], [])
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
