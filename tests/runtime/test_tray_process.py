"""Native tray ownership is independent of delayed backend callbacks and menu reads."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace


class Item:
    def __init__(self, text, action=None, *, enabled=True, checked=None, radio=False, default=False):
        self.text, self.action = text, action
        if checked is not None and not callable(checked):
            raise ValueError('pystray checked must be callable or None')
        self.enabled, self._checked, self.radio, self.default = enabled, checked, radio, default

    @property
    def checked(self):
        return self._checked(self) if self._checked is not None else None

    @property
    def submenu(self):
        return self.action if isinstance(self.action, Menu) else None

    def __call__(self, icon):
        return self.action(icon, self)


class Menu:
    SEPARATOR = object()

    def __init__(self, *items):
        self.items = items

    def __iter__(self):
        return iter(self.items)


def test_quit_and_restart_do_not_wait_for_a_stuck_regular_callback():
    from app.launcher.tray_process import ProcessTrayIcon, menu_snapshot
    held, release, quit_seen, restart_seen = (threading.Event() for _ in range(4))
    def slow(_icon, _item):
        held.set()
        release.wait(3)
    quit_item = Item('Quit', lambda *_: quit_seen.set())
    restart_item = Item('Restart', lambda *_: restart_seen.set())
    menu = Menu(Item('Open', slow), quit_item, restart_item)
    icon = ProcessTrayIcon('fixture', None, 'fixture', menu, urgent_items=(quit_item, restart_item))
    rows, icon._actions = menu_snapshot(menu)
    normal = threading.Thread(target=icon._dispatch, daemon=True)
    urgent = threading.Thread(target=icon._dispatch, args=(icon._urgent_clicks,), daemon=True)
    normal.start(); urgent.start()
    try:
        icon._queue_action(rows[0]['action'])
        assert held.wait(1)
        icon._queue_action(rows[1]['action']); icon._queue_action(rows[2]['action'])
        assert quit_seen.wait(1) and restart_seen.wait(1)
        assert not release.is_set()
    finally:
        release.set(); icon.stop(); normal.join(2); urgent.join(2)


def test_native_menu_contains_only_cached_values_and_enqueues_click_without_backend_call():
    from app.launcher.tray_process import menu_snapshot
    from app.launcher.tray_host import build_menu
    calls, messages = [], []
    menu = Menu(Item('Open', lambda icon, item: calls.append('open'), default=True), Menu.SEPARATOR,
                Item('Options', Menu(Item('Chosen', lambda icon, item: calls.append('chosen'), checked=lambda item: True))))
    rows, actions = menu_snapshot(menu)
    native = build_menu(rows, messages.append, ui=SimpleNamespace(Menu=Menu, MenuItem=Item))
    native.items[0](None)
    native.items[2].submenu.items[0](None)
    assert calls == []
    assert [row['action'] for row in messages] == [rows[0]['action'], rows[2]['children'][0]['action']]
    assert native.items[0].text == 'Open' and native.items[0].default
    assert native.items[2].submenu.items[0].checked is True
    actions[messages[-1]['action']](None)
    assert calls == ['chosen']


PEER = '''
import json, os, time, sys, queue, threading
def send(m):
    print(json.dumps(m),flush=True)
json.loads(sys.stdin.readline())
send({'event':'ready','pid':os.getpid()})
if os.environ.get('TRAY_TEST_STALL_READS')=='1':
    while True:
        send({'event':'pump','ok':True,'at':time.monotonic()});time.sleep(.03)
incoming=queue.Queue()
def receive():
    for line in sys.stdin:incoming.put(json.loads(line))
threading.Thread(target=receive,daemon=True).start()
clicked=False; first_action=None
while True:
    send({'event':'pump','ok':True,'at':time.monotonic()})
    try:m=incoming.get(timeout=.03)
    except queue.Empty:continue
    if m['op']=='stop': break
    if m['op']=='menu' and m['menu'] and not clicked:
        action=m['menu'][0]['action']
        if os.environ.get('TRAY_TEST_LATE_CLICK')=='1':
            if first_action is None:
                first_action=action; continue
            action=first_action
        clicked=True
        send({'event':'click','action':action})
        if os.environ.get('TRAY_TEST_EXIT')=='1':
            time.sleep(.1); os._exit(23)
'''


def peer_factory(tmp_path, *, crash_first=False, late_click=False, require_app=False, stall_reads=False):
    script = tmp_path / 'tray_peer.py'
    script.write_text(('import app.launcher.tray_host\n' if require_app else '') + PEER, encoding='utf8')
    children = []

    def spawn(argv, **kwargs):
        if stall_reads:
            kwargs['env'] = {**kwargs['env'], 'TRAY_TEST_STALL_READS': '1'}
        if require_app:
            kwargs['env'] = {key: value for key, value in kwargs['env'].items() if key != 'PYTHONPATH'}
        if late_click:
            kwargs['env'] = {**kwargs['env'], 'TRAY_TEST_LATE_CLICK': '1'}
        if crash_first and not children:
            kwargs['env'] = {**kwargs['env'], 'TRAY_TEST_EXIT': '1'}
        executable = getattr(sys, '_base_executable', sys.executable) if os.name == 'nt' else sys.executable
        source = f"exec(compile(__import__('pathlib').Path({str(script)!r}).read_text(encoding='utf8'), {str(script)!r}, 'exec'))"
        child = subprocess.Popen([executable, '-B', '-c', source], **kwargs)
        children.append(child)
        return child

    return spawn, children


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'tray process did not make progress'
        time.sleep(.01)


def test_separate_process_pump_continues_while_backend_action_waits_and_stop_reaps_child(tmp_path):
    from app.launcher.tray_process import ProcessTrayIcon
    entered, release = threading.Event(), threading.Event()
    spawn, children = peer_factory(tmp_path)

    def blocked(icon, item):
        entered.set()
        release.wait(10)

    icon = ProcessTrayIcon('test', None, 'Test', Menu(Item('Work', blocked)), process_factory=spawn)
    worker = threading.Thread(target=icon.run, daemon=True)
    worker.start()
    try:
        assert entered.wait(8)
        assert icon.host_pid != os.getpid()
        wait_until(lambda: icon.probe_message_loop() is True)
        # A second health observation after the backend callback has blocked is
        # supplied by the other interpreter, not the blocked callback thread.
        first = icon.last_probe_at
        wait_until(lambda: icon.last_probe_at > first)
        assert icon.probe_message_loop() is True
        started = time.monotonic()
        icon.stop()
        assert time.monotonic() - started < .1
        worker.join(5)
        assert not worker.is_alive()
        assert all(child.poll() is not None for child in children)
    finally:
        release.set()
        icon.stop()
        worker.join(5)
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(5)


def test_click_from_a_previously_open_menu_keeps_its_original_action(tmp_path):
    from app.launcher.tray_process import ProcessTrayIcon
    spawn, children = peer_factory(tmp_path, late_click=True)
    calls = []
    icon = ProcessTrayIcon('test', None, 'Test', Menu(Item('Open', lambda icon, item: calls.append('open'))),
                          process_factory=spawn)
    worker = threading.Thread(target=icon.run, daemon=True)
    worker.start()
    try:
        wait_until(lambda: icon.probe_message_loop() is True)
        icon.menu = Menu(Item('Quit', lambda icon, item: calls.append('quit')))
        icon.update_menu()
        wait_until(lambda: bool(calls))
        assert calls == ['open'], 'a menu refresh must not reinterpret an already selected command'
    finally:
        icon.stop(); worker.join(5)
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(5)


def test_child_can_import_application_when_launcher_cwd_is_deploy_directory(tmp_path, monkeypatch):
    from app.launcher.tray_process import ProcessTrayIcon
    spawn, children = peer_factory(tmp_path, require_app=True)
    calls = []
    monkeypatch.chdir(tmp_path)
    icon = ProcessTrayIcon('test', None, 'Test', Menu(Item('Open', lambda icon, item: calls.append('open'))),
                          process_factory=spawn, record=lambda *args, **kwargs: None)
    worker = threading.Thread(target=icon.run, daemon=True)
    worker.start()
    try:
        wait_until(lambda: bool(calls) or bool(children and children[0].poll() is not None))
        assert calls == ['open'], 'native child must resolve app modules independently of launcher cwd'
    finally:
        icon.stop(); worker.join(5)
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(5)


def test_explicit_stop_reaps_native_child_even_when_its_input_pipe_is_full(tmp_path):
    from app.launcher.tray_process import ProcessTrayIcon
    spawn, children = peer_factory(tmp_path, stall_reads=True)
    icon = ProcessTrayIcon('test', None, 'Test', Menu(Item('Initial', lambda icon, item: None)),
                          process_factory=spawn, record=lambda *args, **kwargs: None)
    worker = threading.Thread(target=icon.run, daemon=True)
    worker.start()
    try:
        wait_until(lambda: icon.probe_message_loop() is True)
        for revision in range(20):
            icon.menu = Menu(*(Item(f'{revision}-{index}-' + 'x'*200, lambda icon, item: None)
                               for index in range(15)))
            icon.update_menu()
            time.sleep(.03)
        icon.stop()
        worker.join(7)
        assert not worker.is_alive(), 'native IPC backpressure must not prevent explicit cleanup'
        assert all(child.poll() is not None for child in children)
    finally:
        icon.stop()
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(5)
        worker.join(5)


def test_actual_tray_child_exit_recreates_only_child_and_keeps_callback_dispatch(tmp_path):
    from app.launcher.tray_process import ProcessTrayIcon
    spawn, children = peer_factory(tmp_path, crash_first=True)
    calls, records = [], []
    icon = ProcessTrayIcon('test', None, 'Test', Menu(Item('Open', lambda icon, item: calls.append(os.getpid()))),
                          process_factory=spawn, record=lambda *args, **kwargs: records.append((args, kwargs)))
    worker = threading.Thread(target=icon.run, daemon=True)
    worker.start()
    try:
        wait_until(lambda: len(calls) == 2)
        assert len(children) == 2 and children[0].poll() == 23
        assert icon.host_pid == children[1].pid
        assert calls == [os.getpid()] * 2 and worker.is_alive()
        assert records, 'a real native owner exit is recorded'
    finally:
        icon.stop(); worker.join(5)
        assert not worker.is_alive()
        for child in children:
            if child.poll() is None:
                child.kill(); child.wait(5)
