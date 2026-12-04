"""Small per-generation explicit-stop channel, independent of HTTP and Jira."""

import json
import os
from pathlib import Path
import subprocess
import tempfile


LIFECYCLE_ENV = "LAKE_LIFECYCLE_PATH"
WORKER_ENV = "LAKE_SUPERVISED_WORKER"


def request_lifecycle(operation, *, env=None):
    """Queue an explicit request; caller stays alive until its owner handles it.

    False preserves legacy/unsupervised fallback. A successful write must never
    stop the worker itself: restart launch can still fail in the supervisor.
    """
    if operation not in ("quit", "restart"):
        raise ValueError("unknown lifecycle operation")
    env = os.environ if env is None else env
    path, instance = env.get(LIFECYCLE_ENV), env.get(WORKER_ENV)
    if not path or not instance:
        return False
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path(path).parent,
                                         delete=False) as output:
            temporary = Path(output.name)
            json.dump({"instance": instance, "operation": operation}, output)
        os.replace(temporary, path)
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class LifecycleControl:
    """The supervisor owns and removes this unpredictable OS-temp directory."""

    def __init__(self, instance):
        self.instance = instance
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "intent"

    def pending(self):
        return self.path.exists()

    def _read(self, path):
        try:
            with path.open(encoding="utf-8") as source:
                payload = json.loads(source.read(257))
            if (isinstance(payload, dict) and payload.get("instance") == self.instance
                    and payload.get("operation") in ("quit", "restart")):
                return payload["operation"]
        except (OSError, ValueError):
            pass
        return None

    def consume(self):
        claimed = self.path.with_name("claimed")
        try:
            os.replace(self.path, claimed)
        except OSError:
            return None  # A publication after this observation belongs to the next poll.
        try:
            return self._read(claimed)
        finally:
            claimed.unlink(missing_ok=True)

    def close(self):
        self._temporary.cleanup()


def launch_restart():
    """Launch update from the supervisor, outside the old worker's owned job."""
    from app.launcher.shortcuts import launcher_bat

    bat = launcher_bat()
    if os.name != "nt" or not bat.is_file():
        raise OSError("restart launcher is unavailable")
    env = dict(os.environ, LAKE_RESTART="1")
    for name in (WORKER_ENV, LIFECYCLE_ENV, "LAKE_WORKER_JOB_NAME"):
        env.pop(name, None)
    # Keep the existing delayed run.bat / fixed-port wait policy. The parent
    # starts this before terminating the owned worker, so launch errors keep it up.
    command = 'cmd /c timeout /t 2 /nobreak >nul & "%s"' % str(bat)
    subprocess.Popen(command, cwd=str(bat.parent), env=env,
                     creationflags=subprocess.CREATE_NO_WINDOW)
