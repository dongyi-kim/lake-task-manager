"""Verified Windows listener-owner retirement for an explicit launcher handoff."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


def _image(value):
    return str(Path(value).resolve()).casefold() if isinstance(value, str) and value else ''


def _started(row):
    return datetime.fromisoformat(row['started']).astimezone(timezone.utc)


def _creation_matches(ticks, row):
    delta = _started(row) - datetime(1601, 1, 1, tzinfo=timezone.utc)
    micros = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    return ticks // 10 == micros  # WMI preserves microseconds, unlike PyTime's millisecond truncation.


def select_processes(snapshot, expected_image, current_pid):
    """Return supervisor-first rows, refusing ambiguous or recycled ancestry."""
    try:
        owners = snapshot['owners']
        if not isinstance(owners, list) or len(owners) != 1 or type(owners[0]) is not int:
            return []
        rows = {row['pid']: row for row in snapshot['processes'] if type(row.get('pid')) is int}
        row = rows.get(owners[0])
        chain, seen = [], set()
        while row is not None and _image(row.get('image')) == _image(expected_image):
            if row['pid'] == current_pid or row['pid'] <= 0 or row['pid'] in seen:
                return []
            if chain and _started(row) > _started(chain[-1]):
                return []
            _started(row)
            chain.append(row); seen.add(row['pid'])
            row = rows.get(row['parent'])
        return list(reversed(chain))
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        return []


def _windows_snapshot(port):
    # Read-only OS inventory. No executable path or arbitrary command is interpolated.
    script = r'''
      [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
      $owners=@(Get-NetTCPConnection -LocalPort __PORT__ -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
      $rows=@(Get-CimInstance Win32_Process -Filter "Name='LakeTaskManager.exe' OR Name='LakeTaskManagerDev.exe'" |
        ForEach-Object { @{pid=[int]$_.ProcessId;parent=[int]$_.ParentProcessId;image=[string]$_.ExecutablePath;
          started=$_.CreationDate.ToUniversalTime().ToString('o')} })
      @{owners=$owners;processes=$rows}|ConvertTo-Json -Depth 4 -Compress
    '''.replace('__PORT__', str(port))
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
        capture_output=True, text=True, encoding='utf-8', timeout=8,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout) > 65536:
        raise OSError('Listener ownership inventory unavailable')
    return json.loads(result.stdout)


class _HeldProcess:
    def __init__(self, row, expected_image):
        import ctypes
        from ctypes import wintypes
        import win32api
        self.handle = win32api.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, row['pid'])
        try:
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            query = kernel.QueryFullProcessImageNameW
            query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            query.restype = wintypes.BOOL
            value, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            if not query(int(self.handle), 0, value, ctypes.byref(size)):
                raise OSError('Cannot verify executable image')
            times = [wintypes.FILETIME() for _ in range(4)]
            get_times = kernel.GetProcessTimes
            get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            get_times.restype = wintypes.BOOL
            if not get_times(int(self.handle), *(ctypes.byref(item) for item in times)):
                raise OSError('Cannot verify process creation time')
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            if _image(value.value) != _image(expected_image) or not _creation_matches(created, row):
                raise OSError('Process identity changed before handoff')
        except BaseException:
            self.close()
            raise

    def terminate(self):
        import win32api
        import win32event
        if win32event.WaitForSingleObject(self.handle, 0) == win32event.WAIT_TIMEOUT:
            win32api.TerminateProcess(self.handle, 1)
            if win32event.WaitForSingleObject(self.handle, 5000) == win32event.WAIT_TIMEOUT:
                raise OSError('Previous LTM process has not exited')

    def close(self):
        import win32api
        if self.handle is not None:
            win32api.CloseHandle(self.handle)
            self.handle = None


def force_stop_existing(port, jira_env, *, expected_pid=None):
    """Retire only this installation's named listener and its verified owner chain.

    Held handles fence PID reuse. Stopping the supervisor first closes its owned
    Windows Job, including old browser/MCP children, without terminating an updater
    launched outside that job. No process is selected by a bare Python/Chrome name.
    """
    if os.name != 'nt' or os.environ.get('LAKE_SUPERVISED_WORKER') or type(port) is not int or not 0 < port < 65536:
        return False
    from app.infra.process_identity import named_launcher_path
    from app.launcher.instance import wait_port_free
    import pywintypes
    expected = named_launcher_path(Path(sys.executable).resolve(), jira_env)
    held = []
    try:
        snapshot = _windows_snapshot(port)
        if expected_pid is not None and snapshot.get('owners') != [expected_pid]:
            return False
        chain = select_processes(snapshot, str(expected), os.getpid())
        if not chain:
            return False
        for row in chain:
            held.append(_HeldProcess(row, str(expected)))
        # Verify the port did not move to an unrelated/new generation while opening handles.
        current = _windows_snapshot(port).get('owners')
        if current and current != snapshot['owners']:
            return False
        for process in held:
            process.terminate()
        return wait_port_free(port)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, pywintypes.error):
        return False
    finally:
        for process in reversed(held):
            process.close()
