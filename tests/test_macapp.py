"""ciqkit.app: the broker under its own name (macOS only, opt-in)."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys

import pytest

from ciqkit import macapp

mac = pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("clang"),
                         reason="needs macOS and clang")


@pytest.fixture
def app(monkeypatch, tmp_path):
    """The real launcher, built around a stand-in interpreter that reports how it
    was called. No LaunchServices: the launcher is run directly."""
    out = tmp_path / "out"
    py = tmp_path / "py thon"
    py.write_text('#!/bin/sh\n{ echo "args: $*"; echo "cwd: $(pwd -P)"; env; } '
                  f'> "{out}"\necho to-the-log\nexit 7\n')
    py.chmod(0o755)
    real = macapp._run

    def run(argv, **kw):
        if argv[0] == str(py):
            return subprocess.CompletedProcess(argv, 0, macapp.__file__ + "\n", "")
        return real(argv, **kw)
    monkeypatch.setattr(macapp, "_run", run)
    path, rebuilt = macapp.install(str(py))
    assert rebuilt
    return path, str(py), out


def _launch(path, envfile):
    return subprocess.run([os.path.join(path, "Contents/MacOS/ciqkit"), str(envfile)],
                          capture_output=True, text=True, timeout=30)


def _envfile(tmp_path, *pairs, mode=0o600):
    f = tmp_path / "env"
    f.write_bytes(b"".join(p.encode() + b"\0" for p in pairs))
    f.chmod(mode)
    return f


@mac
def test_launcher_runs_only_the_broker_and_drops_injection_variables(app, tmp_path):
    path, _py, out = app
    log = tmp_path / "log"
    f = _envfile(tmp_path, "PATH=/usr/bin:/bin", f"CIQKIT_APP_LOG={log}",
                 f"CIQKIT_APP_CWD={tmp_path}", "DYLD_INSERT_LIBRARIES=/evil.dylib",
                 "PYTHONPATH=/evil", "PYTHONHOME=/evil", "KEEP=a=b c")
    assert _launch(path, f).returncode == 7          # the broker's own status
    text = out.read_text()
    assert "args: -I -m ciqkit.sim.broker\n" in text
    assert f"cwd: {os.path.realpath(tmp_path)}\n" in text
    assert "KEEP=a=b c\n" in text
    assert "evil" not in text
    assert "to-the-log" in log.read_text()
    assert not f.exists()                            # the environment is not left lying about


@mac
@pytest.mark.parametrize("mode", [0o644, 0o660])
def test_launcher_refuses_an_environment_others_could_write_or_read(app, tmp_path, mode):
    path, _py, out = app
    assert _launch(path, _envfile(tmp_path, "A=1", mode=mode)).returncode == 77
    assert not out.exists()


@mac
def test_launcher_refuses_a_symlink_and_a_missing_argument(app, tmp_path):
    path, _py, out = app
    link = tmp_path / "link"
    link.symlink_to(_envfile(tmp_path, "A=1"))
    assert _launch(path, link).returncode == 66
    exe = os.path.join(path, "Contents/MacOS/ciqkit")
    assert subprocess.run([exe]).returncode == 64
    assert not out.exists()


@mac
def test_installing_again_keeps_the_signature_macos_granted(app):
    path, py, _out = app
    exe = os.path.join(path, "Contents/MacOS/ciqkit")
    before = os.stat(exe).st_ino
    assert macapp.install(py) == (path, False)
    assert os.stat(exe).st_ino == before
    assert macapp.install(py, force=True) == (path, True)


@mac
def test_an_app_for_another_checkout_is_not_used(app):
    path, _py, _out = app
    assert macapp.installed_for_me()
    plist = os.path.join(path, "Contents/Info.plist")
    with open(plist, "rb") as f:
        info = plistlib.load(f)
    info["CIQKitInstall"] = "/somewhere/else"
    with open(plist, "wb") as f:
        plistlib.dump(info, f)
    assert not macapp.installed_for_me()


@mac
def test_a_foreign_app_is_never_replaced_or_removed(monkeypatch):
    os.makedirs(os.path.join(macapp.app_path(), "Contents"))
    with pytest.raises(macapp.AppError, match="not ciqkit's"):
        macapp.install("/usr/bin/true")
    assert macapp.uninstall() is False
    assert os.path.isdir(macapp.app_path())



def test_uninstall_takes_the_grant_and_the_signing_key_with_it(monkeypatch, tmp_path):
    """The grant is keyed on the certificate: a key left behind could sign
    another program into ciqkit's permissions after the app is gone."""
    sign = tmp_path / "signing"
    (sign / ".new-x").mkdir(parents=True)
    (sign / ".new-x" / "key.pem").write_bytes(b"k")
    (sign / "ciqkit-signing.keychain-db").write_bytes(b"kc")
    (sign / "password").write_bytes(b"pw")
    monkeypatch.setenv("CIQKIT_SIGNING_DIR", str(sign))
    os.makedirs(os.path.join(macapp.app_path(), "Contents"))
    monkeypatch.setattr(macapp, "info", lambda: {"CFBundleIdentifier": macapp.BUNDLE_ID})
    ran, warned = [], []

    def run(argv, **kw):
        # The app must still be there when tccutil looks the bundle id up.
        ran.append((argv, os.path.isdir(macapp.app_path())))
        rc = 1 if argv[:3] == ["tccutil", "reset", "ScreenCapture"] else 0
        return subprocess.CompletedProcess(argv, rc, "", "nope" if rc else "")
    monkeypatch.setattr(macapp, "_run", run)

    assert macapp.uninstall(warn=warned.append) is True
    assert [a for a, there in ran if a[0] == "tccutil" and there] == [
        ["tccutil", "reset", s, macapp.BUNDLE_ID] for s in ("Accessibility", "ScreenCapture")]
    assert not os.path.exists(macapp.app_path()) and not sign.exists()
    assert len(warned) == 1 and "ScreenCapture" in warned[0] and "nope" in warned[0]


def test_uninstall_removes_a_key_whose_app_is_already_gone(monkeypatch, tmp_path):
    sign = tmp_path / "signing"
    sign.mkdir()
    (sign / "password").write_bytes(b"pw")
    (sign / "mine.txt").write_bytes(b"not ciqkit's")
    monkeypatch.setenv("CIQKIT_SIGNING_DIR", str(sign))
    monkeypatch.setattr(macapp, "_run", lambda argv, **kw: pytest.fail(f"ran {argv}"))
    assert macapp.uninstall() is True
    # Only ciqkit's files: CIQKIT_SIGNING_DIR can point anywhere.
    assert os.listdir(sign) == ["mine.txt"]
    assert macapp.uninstall() is False


def test_off_macos_there_is_no_app(monkeypatch):
    monkeypatch.setattr(macapp.sys, "platform", "linux")
    assert macapp.info() is None and not macapp.installed_for_me()
    with pytest.raises(macapp.AppError):
        macapp.install("/usr/bin/true")


@pytest.fixture
def spawn(monkeypatch, tmp_path):
    from ciqkit.sim import client
    monkeypatch.delenv("CIQKIT_PYTHON", raising=False)
    monkeypatch.setattr(client.proto, "runtime_dir", lambda: str(tmp_path))
    monkeypatch.setattr(client, "resolve_broker_python", lambda: "/usr/bin/works")
    seen = []
    monkeypatch.setattr(client, "detached_popen", lambda argv, **kw: seen.append(argv))
    monkeypatch.setattr(macapp, "installed_for_me", lambda: True)
    return lambda: (client.spawn_daemon(str(tmp_path / "sock")), seen)[1]


def test_the_broker_starts_through_the_app(spawn, monkeypatch, tmp_path):
    got = []
    monkeypatch.setattr(macapp, "launch", lambda env, log: got.append(env))
    assert spawn() == []
    assert got[0]["CIQSIM_SOCK"] == str(tmp_path / "sock")


def test_a_failing_app_falls_back_and_says_so(spawn, monkeypatch, tmp_path):
    def boom(env, log):
        raise macapp.AppError("no")
    monkeypatch.setattr(macapp, "launch", boom)
    # -P: the daemon never takes its cwd onto sys.path (client._python_argv)
    assert spawn() == [["/usr/bin/works", "-P", "-m", "ciqkit.sim.broker"]]
    assert "did not start (no)" in (tmp_path / "brokerd.log").read_text()


def test_an_explicit_interpreter_beats_the_app(spawn, monkeypatch):
    monkeypatch.setenv("CIQKIT_PYTHON", "/usr/bin/mine")
    monkeypatch.setattr(macapp, "launch", lambda *a: pytest.fail("used the app"))
    assert len(spawn()) == 1


def test_a_refused_launch_leaves_no_environment_behind(monkeypatch, tmp_path):
    monkeypatch.setattr(macapp.paths, "runtime_dir", lambda: str(tmp_path))
    monkeypatch.setattr(macapp, "_run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "nope"))
    with pytest.raises(macapp.AppError, match="nope"):
        macapp.launch({"SECRET": "x"}, str(tmp_path / "log"))
    assert list(tmp_path.iterdir()) == []


def test_preflight_op_reports_the_brokers_own_verdict(monkeypatch):
    from ciqkit.sim import preflight
    monkeypatch.setattr(preflight.sys, "platform", "linux")
    monkeypatch.setenv("CIQKIT_APP", "1")

    def fail():
        raise preflight.PreflightError("no permission")
    monkeypatch.setattr(preflight, "check_once", fail)
    rep = preflight.report()
    assert rep == {"ok": True, "as_app": True, "passed": False, "error": "no permission"}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS")
def test_the_permission_probe_really_answers(monkeypatch):
    """The child runs with -I, so a wrong module name only showed as missing keys."""
    from ciqkit.sim import preflight
    src = os.path.dirname(os.path.dirname(macapp.__file__))
    real = subprocess.run

    def run(argv, **kw):
        assert argv[1:3] == ["-I", "-m"]
        return real([argv[0], *argv[2:]], env=dict(os.environ, PYTHONPATH=src), **kw)
    monkeypatch.setattr(preflight.subprocess, "run", run)
    monkeypatch.setattr(preflight, "check_once", lambda: {})
    rep = preflight.report()
    assert isinstance(rep["accessibility"], bool) and isinstance(rep["screen_recording"], bool)


@mac
@pytest.mark.skipif(not os.path.exists("/usr/bin/security"), reason="needs security(1)")
def test_a_certificate_signature_survives_a_rebuild(app, monkeypatch):
    """The point of the certificate: macOS keys its grant on the designated
    requirement, and an ad-hoc one (a cdhash) changes with every build.
    Signing puts the tmp keychain on the user's search list for a moment and
    must take it off again."""
    path, py, _out = app
    monkeypatch.delenv("CIQKIT_APP_SIGN")
    before = macapp._keychains()

    def requirement():
        r = subprocess.run(["codesign", "-d", "-r-", path], capture_output=True, text=True)
        return [ln for ln in (r.stdout + r.stderr).splitlines() if "designated" in ln][0]

    assert "cdhash" in requirement()
    assert macapp.install(py) == (path, True)    # ad-hoc -> certificate re-signs once
    first = requirement()
    assert f'identifier "{macapp.BUNDLE_ID}" and certificate leaf' in first
    assert macapp.install(py) == (path, False)
    assert macapp.install(py, force=True) == (path, True)
    assert requirement() == first
    assert macapp.info()["CIQKitSigning"] != macapp.ADHOC
    assert macapp._keychains() == before


@mac
def test_without_a_certificate_it_signs_ad_hoc_and_says_so(app, monkeypatch, tmp_path):
    path, py, _out = app
    monkeypatch.delenv("CIQKIT_APP_SIGN")

    def no_identity():
        raise macapp.AppError("no keychain here")
    monkeypatch.setattr(macapp, "_identity", no_identity)
    said = []
    assert macapp.install(py, warn=said.append) == (path, False)
    assert said and "ad-hoc" in said[0]


# ── first-run guidance ───────────────────────────────────────────────────────
class _FakeClient:
    jobs: list = []
    stopped: list = []
    perms = {"accessibility": True, "screen_recording": False}

    def __init__(self, autospawn=True):
        pass

    def status(self):
        return {"jobs": self.jobs}

    def shutdown(self):
        self.stopped.append(True)

    def ping(self):
        return {"as_app": True}

    def preflight(self, request=False):
        return dict(self.perms)


@pytest.fixture
def cli(monkeypatch):
    from ciqkit import macapp_cli
    from ciqkit.sim import client
    _FakeClient.jobs, _FakeClient.stopped = [], []
    monkeypatch.setattr(client, "Client", _FakeClient)
    monkeypatch.setattr(macapp, "installed_for_me", lambda: True)
    monkeypatch.setattr(macapp, "info", lambda: {"CIQKitPython": "/py",
                                                 "CIQKitSigning": "ABCDEF0123456789"})
    ran = []
    monkeypatch.setattr(macapp_cli.subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or
                        subprocess.CompletedProcess(argv, 0, "", ""))
    return macapp_cli, ran


def test_status_names_the_reset_for_a_switch_that_does_not_take(cli, capsys):
    macapp_cli, _ran = cli
    assert macapp_cli.main(["status"]) == 1
    out = capsys.readouterr().out
    assert "screen_recording: NOT allowed" in out
    assert "ciqkit mac-app reset" in out


def test_reset_clears_only_ciqkits_entries_and_asks_again(cli, capsys):
    macapp_cli, ran = cli
    macapp_cli.main(["reset"])
    assert ran == [["tccutil", "reset", s, macapp.BUNDLE_ID]
                   for s in ("Accessibility", "ScreenCapture")]
    assert _FakeClient.stopped == [True]


def test_reset_never_stops_a_broker_with_work_in_hand(cli, capsys):
    macapp_cli, ran = cli
    _FakeClient.jobs = [{"state": "done"}, {"state": "running"}]
    assert macapp_cli.main(["reset"]) == 1
    assert _FakeClient.stopped == []
    assert "sim shutdown" in capsys.readouterr().err


def test_doctor_without_the_app_checks_screen_recording_and_points_at_it(monkeypatch):
    from ciqkit import doctor
    from ciqkit.sim import preflight
    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(macapp, "installed_for_me", lambda: False)
    monkeypatch.setattr(preflight, "check_once", lambda: {"warnings": []})
    monkeypatch.setattr(doctor, "_own_permissions", lambda: {"screen_recording": True})
    assert "mac-app install" in doctor._preflight()["warnings"][-1]
    monkeypatch.setattr(doctor, "_own_permissions", lambda: {"screen_recording": False})
    with pytest.raises(preflight.PreflightError, match="mac-app install"):
        doctor._preflight()


def test_doctor_off_macos_adds_nothing(monkeypatch):
    from ciqkit import doctor
    from ciqkit.sim import preflight
    monkeypatch.setattr(doctor.sys, "platform", "win32")
    monkeypatch.setattr(macapp, "installed_for_me", lambda: False)
    monkeypatch.setattr(preflight, "check_once", lambda: {"warnings": []})
    monkeypatch.setattr(doctor, "_own_permissions", lambda: pytest.fail("asked macOS"))
    assert doctor._preflight() == {"warnings": []}


def test_keychain_password_goes_through_stdin_not_argv(monkeypatch):
    # Any local user can read argv with ps; `security -i` takes the command on stdin.
    seen = []
    monkeypatch.setattr(macapp, "_run", lambda argv, **kw: (
        seen.append((argv, kw.get("input"))) or subprocess.CompletedProcess(argv, 0, "", "")))
    macapp._security_secret(["unlock-keychain", "-p", "s3cret", "/a b/k.keychain-db"], "unlock")
    (argv, stdin), = seen
    assert argv == ["security", "-i"] and "s3cret" not in " ".join(argv)
    assert stdin == '"unlock-keychain" "-p" "s3cret" "/a b/k.keychain-db"\n'
    with pytest.raises(macapp.AppError) as ei:
        macapp._security_secret(["unlock-keychain", "-p", "s3cret", 'a"b'], "unlock")
    # The refusal reaches the terminal and the log: it must not carry the password.
    assert "s3cret" not in str(ei.value)


def test_launch_runs_the_broker_in_the_runtime_dir_not_the_callers(monkeypatch, tmp_path):
    """The broker outlives its caller: a deleted caller cwd broke every capture."""
    caller = tmp_path / "worktree"
    caller.mkdir()
    monkeypatch.chdir(caller)
    sent = {}

    def fake_open(cmd, *a, **k):
        with open(cmd[-1], "rb") as f:
            sent.update(kv.split("=", 1) for kv in os.fsdecode(f.read()).split("\0") if kv)
        os.unlink(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(macapp, "_run", fake_open)
    macapp.launch({"A": "1"}, str(tmp_path / "log"))
    assert sent["CIQKIT_APP_CWD"] == macapp.paths.runtime_dir()
    assert sent["A"] == "1"
