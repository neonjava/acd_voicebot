"""See and control the desktop through the RemoteDesktop portal (GNOME Wayland).

A small line-based server, run with the *system* Python (PyGObject + GStreamer):
    /usr/bin/python3 desktop_portal.py
Reads one JSON command per line on stdin, answers one JSON line on stdout:
    {"op": "shot", "path": "/tmp/x.png", "max_w": 1280}  -> {"ok": true, "w": .., "h": .., "sw": .., "sh": ..}
    {"op": "click", "x": 100, "y": 200, "button": "left", "double": false}   (x/y in screen pixels)
    {"op": "move", "x": .., "y": ..}
    {"op": "scroll", "x": .., "y": .., "steps": 3}     (positive = down)
    {"op": "type", "text": "hello"}
    {"op": "key", "keys": ["ctrl", "l"]}
    {"op": "quit"}
GNOME asks once to allow remote control; the choice is remembered (restore token).
The screen-sharing indicator shows while the session is open.
"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib, Gst  # noqa: E402

PORTAL = "org.freedesktop.portal.Desktop"
OBJ = "/org/freedesktop/portal/desktop"
RD = "org.freedesktop.portal.RemoteDesktop"
SC = "org.freedesktop.portal.ScreenCast"
TOKEN_FILE = Path.home() / ".local/share/jarvis/remotedesktop-token"

KEYSYMS = {
    "enter": 0xFF0D,
    "return": 0xFF0D,
    "tab": 0xFF09,
    "esc": 0xFF1B,
    "escape": 0xFF1B,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "space": 0x20,
    "up": 0xFF52,
    "down": 0xFF54,
    "left": 0xFF51,
    "right": 0xFF53,
    "home": 0xFF50,
    "end": 0xFF57,
    "pageup": 0xFF55,
    "pagedown": 0xFF56,
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "shift": 0xFFE1,
    "alt": 0xFFE9,
    "super": 0xFFEB,
    "meta": 0xFFEB,
    "win": 0xFFEB,
    **{f"f{i}": 0xFFBE + i - 1 for i in range(1, 13)},
}
BUTTONS = {"left": 272, "right": 273, "middle": 274}


def keysym(name: str) -> int:
    n = name.lower()
    if n in KEYSYMS:
        return KEYSYMS[n]
    if len(name) == 1:
        c = ord(name)
        return c if c < 0x100 else 0x01000000 + c
    raise ValueError(f"unknown key {name}")


class Session:
    def __init__(self) -> None:
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.loop = GLib.MainLoop()
        self.handle = ""
        self.node = 0
        self.size = (0, 0)
        self.pipe = None
        self.sink = None

    def _request(
        self, iface: str, method: str, args: list, sig: str, opts_index: int
    ) -> dict:
        token = "jarvis" + uuid.uuid4().hex[:8]
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        out: dict = {}

        def on_response(_c, _s, _p, _i, _sig, params):
            out["code"], out["res"] = params.unpack()
            self.loop.quit()

        sub = self.bus.signal_subscribe(
            PORTAL,
            "org.freedesktop.portal.Request",
            "Response",
            path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )
        args[opts_index] = {
            **args[opts_index],
            "handle_token": GLib.Variant("s", token),
        }
        self.bus.call_sync(
            PORTAL,
            OBJ,
            iface,
            method,
            GLib.Variant(sig, tuple(args)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        GLib.timeout_add_seconds(90, self.loop.quit)
        self.loop.run()
        self.bus.signal_unsubscribe(sub)
        if out.get("code") != 0:
            raise RuntimeError(f"{method} refused")
        return out["res"]

    def open(self) -> None:
        res = self._request(
            RD,
            "CreateSession",
            [
                {
                    "session_handle_token": GLib.Variant(
                        "s", "jarvis" + uuid.uuid4().hex[:8]
                    )
                }
            ],
            "(a{sv})",
            0,
        )
        self.handle = res["session_handle"]
        dev = {"types": GLib.Variant("u", 1 | 2), "persist_mode": GLib.Variant("u", 2)}
        if TOKEN_FILE.exists():
            dev["restore_token"] = GLib.Variant("s", TOKEN_FILE.read_text().strip())
        self._request(RD, "SelectDevices", [self.handle, dev], "(oa{sv})", 1)
        self._request(
            SC,
            "SelectSources",
            [
                self.handle,
                {
                    "types": GLib.Variant("u", 1),
                    "multiple": GLib.Variant("b", False),
                    "cursor_mode": GLib.Variant("u", 1),
                },
            ],
            "(oa{sv})",
            1,
        )
        started = self._request(RD, "Start", [self.handle, "", {}], "(osa{sv})", 2)
        if started.get("restore_token"):
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(started["restore_token"])
            os.chmod(TOKEN_FILE, 0o600)
        if not (
            int(started.get("devices", 0)) & 2
        ):  # pointer not granted ("Allow remote interaction" off)
            TOKEN_FILE.unlink(missing_ok=True)
            raise RuntimeError("REMOTE_INTERACTION_OFF")
        node, props = started["streams"][0]
        self.node = node
        self.size = tuple(props.get("size", (0, 0)))
        ret, fds = self.bus.call_with_unix_fd_list_sync(
            PORTAL,
            OBJ,
            SC,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.handle, {})),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            Gio.UnixFDList(),
            None,
        )
        fd = fds.get(ret.unpack()[0])
        Gst.init(None)
        self.pipe = Gst.parse_launch(
            f"pipewiresrc fd={fd} path={node} keepalive-time=500 ! videoconvert ! video/x-raw,format=RGB ! "
            "appsink name=s max-buffers=1 drop=true sync=false"
        )
        self.sink = self.pipe.get_by_name("s")
        self.pipe.set_state(Gst.State.PLAYING)

    def close(self) -> None:
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
        if self.handle:
            try:
                self.bus.call_sync(
                    PORTAL,
                    self.handle,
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

    # ---------------------------------------------------------------- see
    def shot(self, path: str, max_w: int) -> dict:
        sample = None
        end = time.time() + 0.35  # drain, keep the freshest frame
        while time.time() < end or sample is None:
            s = self.sink.emit("try-pull-sample", 200 * Gst.MSECOND)
            if s is not None:
                sample = s
            elif sample is not None:
                break
            if time.time() > end + 5:
                raise RuntimeError("no frame")
        caps = sample.get_caps().get_structure(0)
        w, h = caps.get_value("width"), caps.get_value("height")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        data = bytes(info.data)
        buf.unmap(info)
        stride = len(data) // h
        pix = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8, w, h, stride
        )
        if w > max_w:
            pix = pix.scale_simple(
                max_w, int(h * max_w / w), GdkPixbuf.InterpType.BILINEAR
            )
        pix.savev(path, "png", [], [])
        sw, sh = self.size if all(self.size) else (w, h)
        return {
            "ok": True,
            "w": pix.get_width(),
            "h": pix.get_height(),
            "sw": sw,
            "sh": sh,
        }

    # ---------------------------------------------------------------- act
    def _rd(self, method: str, sig: str, *args) -> None:
        self.bus.call_sync(
            PORTAL,
            OBJ,
            RD,
            method,
            GLib.Variant(sig, (self.handle, {}, *args)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )

    def move(self, x: float, y: float) -> None:
        self._rd(
            "NotifyPointerMotionAbsolute", "(oa{sv}udd)", self.node, float(x), float(y)
        )

    def click(
        self, x: float, y: float, button: str = "left", double: bool = False
    ) -> None:
        self.move(x, y)
        time.sleep(0.05)
        b = BUTTONS.get(button, 272)
        for _ in range(2 if double else 1):
            self._rd("NotifyPointerButton", "(oa{sv}iu)", b, 1)
            time.sleep(0.04)
            self._rd("NotifyPointerButton", "(oa{sv}iu)", b, 0)
            time.sleep(0.08)

    def scroll(self, x: float, y: float, steps: int) -> None:
        self.move(x, y)
        self._rd("NotifyPointerAxisDiscrete", "(oa{sv}ui)", 0, int(steps))

    def key(self, keys: list[str]) -> None:
        syms = [keysym(k) for k in keys]
        for s in syms:
            self._rd("NotifyKeyboardKeysym", "(oa{sv}iu)", s, 1)
            time.sleep(0.02)
        for s in reversed(syms):
            self._rd("NotifyKeyboardKeysym", "(oa{sv}iu)", s, 0)
            time.sleep(0.02)

    def type(self, text: str) -> None:
        for ch in text:
            s = KEYSYMS["enter"] if ch == "\n" else keysym(ch)
            self._rd("NotifyKeyboardKeysym", "(oa{sv}iu)", s, 1)
            self._rd("NotifyKeyboardKeysym", "(oa{sv}iu)", s, 0)
            time.sleep(0.015)


def main() -> int:
    s = Session()
    try:
        s.open()
    except Exception as exc:  # refused or no portal
        print(json.dumps({"ok": False, "error": str(exc)}), flush=True)
        return 1
    print(
        json.dumps({"ok": True, "ready": True, "sw": s.size[0], "sh": s.size[1]}),
        flush=True,
    )
    try:
        for line in sys.stdin:
            try:
                cmd = json.loads(line)
                op = cmd.get("op")
                if op == "quit":
                    break
                if op == "shot":
                    out = s.shot(cmd["path"], int(cmd.get("max_w", 1280)))
                elif op == "click":
                    s.click(
                        cmd["x"],
                        cmd["y"],
                        cmd.get("button", "left"),
                        bool(cmd.get("double")),
                    )
                    out = {"ok": True}
                elif op == "move":
                    s.move(cmd["x"], cmd["y"])
                    out = {"ok": True}
                elif op == "scroll":
                    s.scroll(cmd["x"], cmd["y"], int(cmd.get("steps", 3)))
                    out = {"ok": True}
                elif op == "type":
                    s.type(str(cmd.get("text", "")))
                    out = {"ok": True}
                elif op == "key":
                    s.key([str(k) for k in cmd.get("keys", [])])
                    out = {"ok": True}
                else:
                    out = {"ok": False, "error": f"unknown op {op}"}
            except Exception as exc:
                out = {"ok": False, "error": str(exc)[:300]}
            print(json.dumps(out), flush=True)
    finally:
        s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
