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
