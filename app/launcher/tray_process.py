"""Keep native menu ownership outside the interpreter doing UI, MCP and Jira work."""
import base64
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.launcher.tray_protocol import read_frame, write_frame


def menu_snapshot(menu):
    """Evaluate backend-owned labels once; no callable crosses the process boundary."""
    actions = {}

    def rows(items, prefix=()):
        result = []
        for index, item in enumerate(items):
            if item is type(menu).SEPARATOR:
                result.append({"separator": True})
                continue
            submenu = item.submenu
            row = {"text": str(item.text), "enabled": bool(item.enabled),
                   "checked": item.checked, "radio": bool(item.radio), "default": bool(item.default)}
            path = (*prefix, (index, row["text"]))
            if submenu is not None:
                row["children"] = rows(submenu, path)
            else:
                action = json.dumps(path, ensure_ascii=False)
                row["action"] = action
                actions[action] = item
            result.append(row)
        return result

    return rows(menu), actions


class ProcessTrayIcon:
    """The small Icon surface used by run.py, backed by an owned native child.

    Native callbacks only queue action IDs. Menu reads and existing application
    callbacks run on independent backend workers; either may wait without stopping
    the native message loop. Only a child that actually exits is recreated.
    """
    def __init__(self, name, image, title, menu, *, process_factory=subprocess.Popen, record=None, urgent_items=()):
        self.name, self.title, self.menu = name, title, menu
        self._image = None
        if image is not None:
            output = io.BytesIO()
            image.save(output, format="PNG")
            self._image = output.getvalue()
        self._spawn, self._record = process_factory, record
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._refresh.set()
        self._clicks = queue.SimpleQueue()
        self._urgent_clicks = queue.SimpleQueue()
        self._urgent_items = tuple(urgent_items)
        self._snapshot, self._actions = [], {}
        self._version, self._visible = 0, False
        self._probe = (None, 0.)
        self.host_pid = None

    @property
    def visible(self):
        return self._visible

    @visible.setter
    def visible(self, value):
        self._visible = bool(value)
        self.update_menu()

    @property
    def last_probe_at(self):
        return self._probe[1]

    def probe_message_loop(self):
        ok, at = self._probe
        return ok if at and time.monotonic() - at < 5 else (False if at else None)

    def update_menu(self):
        self._refresh.set()

    def stop(self):
        self._stop.set()
        self._refresh.set()
        self._clicks.put(None)
        self._urgent_clicks.put(None)

    def _note(self, event, **fields):
        if self._record:
            self._record(event, **fields)
        else:
            try:
                from app.infra.runtime_diagnostics import RuntimeLog
                from app.infra.settings import CACHE_DIR
                log = RuntimeLog(CACHE_DIR / "logs" / "runtime", "tray")
                try:
                    log.record(event, **fields)
                finally:
                    log.close()
            except Exception:
                print(f"[tray] {event}", file=sys.stderr, flush=True)

    def _menus(self):
        while not self._stop.is_set():
            self._refresh.wait()
            self._refresh.clear()
            if self._stop.is_set():
                return
            try:
                snapshot, actions = menu_snapshot(self.menu)
                # Fixed launcher commands have a small finite set of labels. Keep
                # earlier bindings so a click from a menu already on screen cannot
                # be reinterpreted as another command after a snapshot update.
                self._actions.update(actions)
                self._snapshot = snapshot
                self._version += 1
            except Exception as error:
                self._note("tray_menu_failed", error=str(error)[:200])

    def _queue_action(self, action):
        callback = self._actions.get(action)
        target = self._urgent_clicks if any(callback is item for item in self._urgent_items) else self._clicks
        target.put(action)

    def _dispatch(self, source=None):
        source = self._clicks if source is None else source
        while not self._stop.is_set():
            action = source.get()
            if action is None:
                return
            callback = self._actions.get(action)
            if callback is not None:
                try:
                    callback(self)
                except Exception as error:
                    self._note("tray_action_failed", error=str(error)[:200])

    def run(self, setup=None):
        threading.Thread(target=self._menus, name="tray-menu-snapshots", daemon=True).start()
        threading.Thread(target=self._dispatch, name="tray-actions", daemon=True).start()
        threading.Thread(target=self._dispatch, args=(self._urgent_clicks,), name="tray-lifecycle", daemon=True).start()
        if setup:
            threading.Thread(target=setup, args=(self,), name="tray-setup", daemon=True).start()
        while not self._stop.is_set():
            try:
                self._run_owner()
            except Exception as error:
                if not self._stop.is_set():
                    self._note("tray_owner_failed", error=str(error)[:200])
            if not self._stop.is_set():
                self._stop.wait(1)

    def _run_owner(self):
        incoming = queue.Queue()
        condition = threading.Condition()
        sending = {"menu": None, "stop": False}
        self._probe = (None, 0.)
        options = {"env": dict(os.environ), "close_fds": True, "stdin": subprocess.PIPE,
                   "stdout": subprocess.PIPE, "cwd": str(Path(__file__).resolve().parents[2])}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        child = self._spawn([sys.executable, "-u", "-m", "app.launcher.tray_host"], **options)
        self.host_pid = child.pid

        def receive():
            try:
                while True:
                    message = read_frame(child.stdout)
                    if message is None:
                        return
                    incoming.put(message)
            except (OSError, ValueError):
                pass
            finally:
                incoming.put({"event": "closed"})

        def send():
            try:
                write_frame(child.stdin, {"op": "init", "name": self.name, "title": self.title,
                    "image": base64.b64encode(self._image).decode("ascii") if self._image else None})
                while True:
                    with condition:
                        condition.wait_for(lambda: sending["stop"] or sending["menu"] is not None)
                        message = {"op": "stop"} if sending["stop"] else sending["menu"]
                        sending["menu"] = None
                    write_frame(child.stdin, message)
                    if message["op"] == "stop":
                        return
            except (OSError, ValueError):
                pass

        threading.Thread(target=receive, name="tray-receive", daemon=True).start()
        threading.Thread(target=send, name="tray-send", daemon=True).start()
        version, visible = -1, None
        try:
            while child.poll() is None and not self._stop.is_set():
                if version != self._version or visible != self._visible:
                    version, visible = self._version, self._visible
                    with condition:
                        sending["menu"] = {"op": "menu", "menu": self._snapshot, "visible": visible}
                        condition.notify()
                try:
                    message = incoming.get(timeout=.05)
                except queue.Empty:
                    continue
                if message.get("event") == "pump":
                    self._probe = (message.get("ok"), message.get("at", time.monotonic()))
                elif message.get("event") == "click":
                    self._queue_action(message.get("action"))
            if not self._stop.is_set():
                self._note("tray_owner_exited", returncode=child.poll())
        finally:
            with condition:
                sending["stop"] = True
                condition.notify()
            # This path never waits for a pipe sender. A live owner is not killed
            # for latency; explicit app shutdown alone permits bounded termination.
            while child.poll() is None:
                if self._stop.is_set():
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.terminate()
                        child.wait(timeout=5)
                    break
                self._stop.wait(.05)
            child.stdin.close()
            child.stdout.close()
            self.host_pid = None
