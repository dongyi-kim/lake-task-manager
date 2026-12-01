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
