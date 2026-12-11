"""Explicit lifecycle commands bypass health/Jira and reclaim only the owned tree."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from app.launcher import supervisor


@pytest.mark.parametrize("operation", ["quit", "restart"])
def test_explicit_request_wins_over_clean_exit_and_does_not_recover(operation, tmp_path):
    from app.launcher.lifecycle import request_lifecycle
    events, workers, launches, channel_paths = [], [], [], []

    def factory(argv, cwd, env):
        assert request_lifecycle(operation, env=env)
        channel_paths.append(Path(env["LAKE_LIFECYCLE_PATH"]))
        worker = SimpleNamespace(pid=123, poll=lambda: 0,
                                 close=lambda **kw: events.append(("close", kw["clean_exit"])))
        workers.append(worker)
        return worker

    assert supervisor.run_supervisor(["worker"], cwd=str(tmp_path), env={}, base_url="unused",
        worker_factory=factory, probe=lambda *_: pytest.fail("explicit stop must precede health probe"),
        restart_launcher=lambda: launches.append("launch"),
        record=lambda event, **kw: events.append((event, kw))) == 0
    assert len(workers) == 1
    assert ("close", False) in events
    stopped = [item for item in events if item[0] == 'worker_stopped']
    assert len(stopped) == 1 and 'exitCode' not in stopped[0][1]
    assert events.index(("close", False)) < events.index(stopped[0])
    assert launches == (["launch"] if operation == "restart" else [])
    assert all(not path.parent.exists() for path in channel_paths)


def test_restart_launch_failure_keeps_the_live_worker(tmp_path):
    from app.launcher.lifecycle import request_lifecycle
    state = {"failed": False, "probes": 0}
    closes = []

    def factory(argv, cwd, env):
        assert request_lifecycle("restart", env=env)
        def poll():
            return 0 if state["probes"] else None
        return SimpleNamespace(pid=123, poll=poll, close=lambda **kw: closes.append(kw["clean_exit"]))

    def launch():
        state["failed"] = True
        raise OSError("controlled launcher failure")

    def probe(*_):
        assert state["failed"] and not closes
        state["probes"] += 1
        return True

    assert supervisor.run_supervisor(["worker"], cwd=str(tmp_path), env={}, base_url="unused",
        worker_factory=factory, probe=probe, restart_launcher=launch, interval=0,
        report=lambda *_: None) == 0
    assert state["probes"] == 1


def test_intent_published_after_an_empty_read_is_not_deleted(monkeypatch):
    from app.launcher import lifecycle
    control = lifecycle.LifecycleControl('generation')
    env = {'LAKE_LIFECYCLE_PATH': str(control.path), 'LAKE_SUPERVISED_WORKER': 'generation'}
    original_open, original_replace = Path.open, os.replace
    published = []
    def publish():
        if not published:
            published.append(True)
            assert lifecycle.request_lifecycle('quit', env=env)
    def raced_open(path, *args, **kwargs):
        try:
            return original_open(path, *args, **kwargs)
        except FileNotFoundError:
            if path == control.path:
                publish()
            raise
    def raced_replace(source, target):
        try:
            return original_replace(source, target)
        except FileNotFoundError:
            if Path(source) == control.path:
                publish()
            raise
    monkeypatch.setattr(Path, 'open', raced_open)
    monkeypatch.setattr(os, 'replace', raced_replace)
    try:
        assert control.consume() is None
        assert published and control.consume() == 'quit'
    finally:
        control.close()


@pytest.mark.parametrize("operation", ["quit", "restart"])
def test_explicit_stop_reaps_owned_descendant_but_preserves_outside_canary(operation, tmp_path):
    from app.launcher.lifecycle import request_lifecycle
    ready, release, orphan = [tmp_path / name for name in ("ready", "release", "orphan")]
    outside = tmp_path / "outside"
    canary_code = "import pathlib,sys,time; time.sleep(.15); pathlib.Path(sys.argv[1]).write_text('alive'); time.sleep(30)"
    canaries, owners, seen = [], [], []
    child = ("import pathlib,sys,time; r,f,d=map(pathlib.Path,sys.argv[1:]); r.write_text('ready'); "
             "\nwhile not f.exists(): time.sleep(.01)\nd.write_text('survived')")
    worker_code = ("import subprocess,sys,time; "
                   "subprocess.Popen([sys.executable,'-B','-c',sys.argv[1],*sys.argv[2:]]); time.sleep(30)")
    child_env = {}

    def factory(argv, cwd, env):
        child_env.update(env)
        owner = supervisor.OwnedWorker(argv, cwd, env)
        owners.append(owner)
        return owner

    def launch():
        process = subprocess.Popen([sys.executable, "-B", "-c", canary_code, str(outside)])
        canaries.append(process)
        assert not owners[0].owns_pid(process.pid)

    def probe(*_):
        if ready.exists() and not seen:
            seen.append(True)
            assert request_lifecycle(operation, env=child_env)
        return False  # Alive process with an unresponsive HTTP/Jira workload.

    if operation == "quit":
        launch_outside = subprocess.Popen([sys.executable, "-B", "-c", canary_code, str(outside)])
        canaries.append(launch_outside)
    try:
        assert supervisor.run_supervisor(
            [sys.executable, "-B", "-c", worker_code, child, str(ready), str(release), str(orphan)],
            cwd=str(tmp_path), env=dict(os.environ), base_url="unused", worker_factory=factory,
            probe=probe, restart_launcher=launch, interval=.01, report=lambda *_: None) == 0
        assert seen and len(owners) == 1
        release.write_text("check owned descendant was terminated")
        deadline = time.monotonic() + 3
        while not outside.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        time.sleep(.1)
        assert outside.read_text() == "alive" and not orphan.exists()
        assert canaries[0].poll() is None
    finally:
        release.write_text("release on failed assertion")
        for owner in owners:
            owner.close()
        for process in canaries:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
def test_channel_rejects_wrong_generation_and_unsupported_intent_and_legacy_falls_back():
    from app.launcher.lifecycle import LifecycleControl, request_lifecycle
    control = LifecycleControl("current-generation")
    try:
        env = {"LAKE_LIFECYCLE_PATH": str(control.path), "LAKE_SUPERVISED_WORKER": "old-generation"}
        assert request_lifecycle("quit", env=env)
        assert control.consume() is None
        control.path.write_text(json.dumps({"instance": "current-generation", "operation": "kill"}))
        assert control.consume() is None
        assert not request_lifecycle("quit", env={})
        assert not request_lifecycle("restart", env={"LAKE_SUPERVISED_WORKER": "older-supervisor"})
        with pytest.raises(ValueError):
            request_lifecycle("kill", env=env)
    finally:
        control.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows update launcher")
def test_parent_update_launch_clears_old_ownership_and_keeps_fixed_port(monkeypatch, tmp_path):
    from app.launcher import lifecycle, shortcuts
    bat = tmp_path / "deploy path" / "run.bat"
    bat.parent.mkdir()
    bat.write_text("@exit /b 0")
    monkeypatch.setattr(shortcuts, "launcher_bat", lambda: bat)
    for key in ("LAKE_LIFECYCLE_PATH", "LAKE_SUPERVISED_WORKER", "LAKE_WORKER_JOB_NAME"):
        monkeypatch.setenv(key, "old ownership")
    monkeypatch.setenv("APP_PORT", "4457")
    calls = []
    monkeypatch.setattr(lifecycle.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs)))
    lifecycle.launch_restart()
    command, options = calls[0]
    assert isinstance(command, str) and str(bat) in command
    assert options["cwd"] == str(bat.parent)
    assert options["env"]["LAKE_RESTART"] == "1" and options["env"]["APP_PORT"] == "4457"
    assert not {"LAKE_LIFECYCLE_PATH", "LAKE_SUPERVISED_WORKER", "LAKE_WORKER_JOB_NAME"} & options["env"].keys()
    assert not options["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB


def test_restart_never_starts_a_server_while_the_old_port_is_occupied(monkeypatch):
    import run as launcher
    from app.infra import runtime_diagnostics
    from app.launcher.instance import wait_port_free
    from app.launcher import instance

    monkeypatch.setenv("LAKE_RESTART", "1")
    monkeypatch.setattr(sys, "argv", ["run.py"])
    monkeypatch.setattr(launcher, "_ensure_deps", lambda: None)
    monkeypatch.setattr(runtime_diagnostics, "install_exception_hooks", lambda *args, **kwargs: None)
    monkeypatch.setattr(instance, "wait_port_free", lambda port: wait_port_free(port, timeout=.01))
    monkeypatch.setattr(instance, "force_stop_existing", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(launcher, "_supervise_runtime", lambda *args, **kwargs: pytest.fail("occupied port spawned server"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        settings = SimpleNamespace(app_port=listener.getsockname()[1], jira_env="mock")
        monkeypatch.setattr(launcher, "get_settings", lambda: settings)
        with pytest.raises(SystemExit, match=str(settings.app_port)):
            launcher.main()
