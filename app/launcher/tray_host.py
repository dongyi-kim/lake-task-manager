"""Native-only tray process. No app server, Jira provider or business callbacks."""
import base64
import io
import os
import queue
import sys
import threading
import time
from app.launcher.tray_protocol import read_frame, write_frame


def build_menu(rows, emit, *, ui=None):
    if ui is None:
        import pystray as ui

    def action_for(action):
        def clicked(icon, item):
            emit({"event": "click", "action": action})
        return clicked

    def checked_for(value):
        return None if value is None else lambda item: value

    items = []
    for row in rows:
        if row.get("separator"):
            items.append(ui.Menu.SEPARATOR)
            continue
        action = (build_menu(row["children"], emit, ui=ui) if "children" in row
                  else action_for(row["action"]))
        items.append(ui.MenuItem(row["text"], action, enabled=row["enabled"],
                                checked=checked_for(row["checked"]), radio=row["radio"], default=row["default"]))
    return ui.Menu(*items)


def run(source, output):
    import pystray
    from PIL import Image
    from app.launcher.runtime_health import probe_tray_pump

    initial = read_frame(source)
    if initial is None:
        return
    image = Image.open(io.BytesIO(base64.b64decode(initial["image"], validate=True))) if initial["image"] else None
    outgoing = queue.SimpleQueue()
    pump_pending = threading.Event()
    stopped = threading.Event()
    # emit is a memory-only put, including when the backend stops reading IPC.
    icon = pystray.Icon(initial["name"], image, initial["title"], pystray.Menu())

    def sender():
        try:
            while not stopped.is_set():
                message = outgoing.get()
                if message is None:
                    return
                if message.get("event") == "pump":
                    pump_pending.clear()
                write_frame(output, message)
        except (OSError, EOFError):
            icon.stop()

    def receiver():
        try:
            while not stopped.is_set():
                message = read_frame(source)
                if message is None or message["op"] == "stop":
                    return
                if message["op"] == "menu":
                    icon.menu = build_menu(message["menu"], outgoing.put)
                    icon.update_menu()
                    icon.visible = message["visible"]
        except (OSError, ValueError):
            pass
        finally:
            icon.stop()

    def probe():
        while not stopped.wait(.5):
            if not pump_pending.is_set():
                pump_pending.set()
                outgoing.put({"event": "pump", "ok": probe_tray_pump(icon), "at": time.monotonic()})

    def setup(icon):
        outgoing.put({"event": "ready", "pid": os.getpid()})
        for name, target in (("tray-send", sender), ("tray-receive", receiver), ("tray-pump-probe", probe)):
            threading.Thread(target=target, name=name, daemon=True).start()

    try:
        icon.run(setup=setup)
    finally:
        stopped.set()
        outgoing.put(None)


def main():
    run(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
