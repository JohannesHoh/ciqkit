"""``ciqkit.app``: the broker's own name in macOS' privacy settings.

macOS grants Accessibility and Screen Recording to the *responsible* process,
which for a command-line tool is whatever started it: a terminal, an editor, or
(for a tool run by a launchd service) ``node`` or ``Python``. The grant then
covers every script that program runs, and it goes missing whenever the program
is replaced or the session is started some other way.

A process that LaunchServices starts is responsible for itself, and its children
inherit that. So ``ciqkit mac-app install`` builds a tiny background app whose
only job is to run this install's broker, and the client starts the broker
through it. Opt-in; without the app nothing changes.

What it does not do: isolate. The launcher runs one fixed interpreter and module
(never a program named on its command line), isolated from PYTHON*/DYLD_*
variables, but ciqkit's own Python files are yours to edit, so anything that
runs as you can still reach the permission by changing them.
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import secrets
import shutil
import subprocess
import sys
import tempfile

from . import paths

__all__ = ["BUNDLE_ID", "AppError", "app_path", "info", "install", "installed_for_me",
           "forget_identity", "launch", "uninstall"]

BUNDLE_ID = "io.github.johanneshoh.ciqkit"

# The launcher must NOT exec the interpreter: it has to stay alive as the
# responsible process, with python as an ordinary child.
_SOURCE = r"""
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#define MAX_ENV (1 << 20)
#define MAX_VARS 8192
static volatile sig_atomic_t child = 0;
static void forward(int sig) { if (child > 0) kill((pid_t)child, sig); }

static const char *value(const char *var, const char *name) {
  size_t n = strlen(name);
  return strncmp(var, name, n) == 0 && var[n] == '=' ? var + n + 1 : 0;
}

int main(int argc, char **argv) {
  if (argc != 2) return 64;
  int fd = open(argv[1], O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  struct stat st;
  if (fd < 0) return 66;
  if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid != getuid() ||
      (st.st_mode & 077) || st.st_size > MAX_ENV) return 77;
  char *buf = calloc(1, (size_t)st.st_size + 1);
  if (!buf) return 71;
  ssize_t got = 0, r;
  while (got < st.st_size && (r = read(fd, buf + got, (size_t)(st.st_size - got))) > 0) got += r;
  close(fd);
  unlink(argv[1]);
  if (got != st.st_size) return 74;

  static char *env[MAX_VARS + 1];
  int n = 0;
  for (char *p = buf; p < buf + got; p += strlen(p) + 1) {
    if (!*p || !strncmp(p, "DYLD_", 5) || !strncmp(p, "PYTHON", 6)) continue;
    const char *v;
    if ((v = value(p, "CIQKIT_APP_LOG"))) {
      int log = open(v, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, 0600);
      if (log >= 0) { dup2(log, 1); dup2(log, 2); if (log > 2) close(log); }
    } else if ((v = value(p, "CIQKIT_APP_CWD"))) {
      if (chdir(v)) { /* gone: keep / */ }
    }
    if (n < MAX_VARS) env[n++] = p;
  }
  int null = open("/dev/null", O_RDONLY);
  if (null > 0) { dup2(null, 0); close(null); }

  char *args[] = {CIQKIT_PY, "-I", "-m", "ciqkit.sim.broker", 0};
  struct sigaction sa;
  memset(&sa, 0, sizeof sa);
  sa.sa_handler = forward;
  sigaction(SIGTERM, &sa, 0); sigaction(SIGINT, &sa, 0); sigaction(SIGHUP, &sa, 0);
  pid_t pid;
  if (posix_spawn(&pid, CIQKIT_PY, 0, 0, args, env)) return 71;
  child = pid;
  int status;
  while (waitpid(pid, &status, 0) < 0) if (errno != EINTR) return 71;
  return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
"""

_PROBE = "import PIL, numpy, pyautogui, ciqkit, ciqkit.sim.broker; print(ciqkit.__file__)"


class AppError(RuntimeError):
    """ciqkit.app could not be built, or is not usable."""


def app_path() -> str:
    base = os.environ.get("CIQKIT_APP_DIR") or os.path.expanduser("~/Applications")
    return os.path.join(base, "ciqkit.app")


def _install_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def info() -> dict | None:
    """The installed app's Info.plist, if there is one and it is ours."""
    if sys.platform != "darwin":
        return None
    try:
        with open(os.path.join(app_path(), "Contents", "Info.plist"), "rb") as f:
            plist = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    return plist if plist.get("CFBundleIdentifier") == BUNDLE_ID else None


def installed_for_me() -> bool:
    """Is there an app, built to run the same ciqkit that is asking?

    Two checkouts each have their own broker code; the app must never start the
    other one's behind the caller's back.
    """
    plist = info()
    return bool(plist and plist.get("CIQKitInstall") == _install_dir())


def _run(argv, **kw):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, **kw)
    except FileNotFoundError as exc:
        raise AppError(f"{argv[0]} is missing; install Apple's command line tools "
                       f"(xcode-select --install)") from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"{argv[0]} did not finish within 120 s") from exc


def _security_secret(args: list[str], what: str):
    """``security <args>`` with the keychain password kept off argv.

    Any local user can read another process's argv (``ps``) while it runs; in
    ``-i`` mode ``security`` reads the command line from stdin instead. One
    command per call so a failure is attributed to its own step (``-i`` would
    carry on with the next line)."""
    if any('"' in a or "\n" in a for a in args):
        # Never the arguments themselves: one of them is the password, and this
        # text reaches the terminal, the log and an agent's transcript.
        raise AppError(f"{what}: an argument holds a double quote or a line break, which "
                       f"security -i cannot take (is one in the signing folder's path, "
                       f"{_signing_dir()!r}?)")
    line = " ".join(f'"{a}"' for a in args) + "\n"
    return _check(_run(["security", "-i"], input=line), what)


def _digest(python: str, signer: str) -> str:
    return hashlib.sha256("\0".join((_SOURCE, python, _install_dir(), signer)).encode()
                          ).hexdigest()


# ── signing ──────────────────────────────────────────────────────────────────
# macOS stores a privacy grant against the app's *designated requirement*. An
# ad-hoc signature's requirement is its cdhash, so every rebuild (a new Python,
# a launcher change, --force) was a new app to macOS and the switches had to be
# flipped again. Signed with a certificate, the requirement is "this identifier
# and this leaf certificate", which survives rebuilds. The certificate is
# self-signed and never trusted system-wide: TCC only compares the hash.
_CN = "ciqkit local code signing"
ADHOC = "adhoc"


def _signing_dir() -> str:
    return os.environ.get("CIQKIT_SIGNING_DIR") or os.path.expanduser(
        "~/Library/Application Support/ciqkit/signing")


def _keychain() -> str:
    return os.path.join(_signing_dir(), "ciqkit-signing.keychain-db")


def _check(r, what: str):
    if r.returncode != 0:
        raise AppError(f"{what} failed:\n{(r.stderr or r.stdout or '').strip()}")
    return r


def _create_identity(d: str) -> None:
    """A fresh self-signed code-signing identity in a keychain of its own.

    A keychain of its own, so the login keychain is never touched; its password
    sits beside it (0600): it guards nothing that running as you could not
    already reach. /usr/bin/openssl (LibreSSL) on purpose: OpenSSL 3 writes a
    PKCS#12 that `security import` cannot read.
    """
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    password = secrets.token_hex(24)
    pw_file = os.path.join(d, "password")
    fd = os.open(pw_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(password)
    tmp = tempfile.mkdtemp(prefix=".new-", dir=d)
    try:
        cfg = os.path.join(tmp, "cfg")
        with open(cfg, "w") as f:
            f.write(f"[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                    f"[dn]\nCN={_CN}\n[ext]\nbasicConstraints=critical,CA:false\n"
                    "keyUsage=critical,digitalSignature\n"
                    "extendedKeyUsage=critical,codeSigning\n")
        key, crt, p12 = (os.path.join(tmp, n) for n in ("key.pem", "crt.pem", "id.p12"))
        _check(_run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                     "-keyout", key, "-out", crt, "-days", "36500", "-config", cfg]),
               "creating the signing certificate")
        _check(_run(["/usr/bin/openssl", "pkcs12", "-export", "-inkey", key, "-in", crt,
                     "-out", p12, "-passout", "pass:ciqkit"]), "packing the certificate")
        kc = _keychain()
        if os.path.lexists(kc):
            os.unlink(kc)
        _security_secret(["create-keychain", "-p", password, kc], "create-keychain")
        # No auto-lock: install unlocks it anyway, but a lock mid-sign would prompt.
        _check(_run(["security", "set-keychain-settings", kc]), "set-keychain-settings")
        _security_secret(["unlock-keychain", "-p", password, kc], "unlock-keychain")
        _check(_run(["security", "import", p12, "-k", kc, "-P", "ciqkit", "-f", "pkcs12",
                     "-T", "/usr/bin/codesign"]), "importing the certificate")
        # Without this, codesign asks for the key in a dialog nobody at a phone
        # can answer.
        _security_secret(["set-key-partition-list", "-S", "apple-tool:,apple:",
                          "-s", "-k", password, kc], "set-key-partition-list")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _identity() -> str:
    """SHA-1 of the signing certificate, its keychain unlocked; created once."""
    d = _signing_dir()
    for attempt in (0, 1):
        try:
            with open(os.path.join(d, "password")) as f:
                password = f.read().strip()
            _security_secret(["unlock-keychain", "-p", password, _keychain()],
                             "unlock-keychain")
            r = _check(_run(["security", "find-certificate", "-c", _CN, "-Z", _keychain()]),
                       "find-certificate")
            for line in r.stdout.splitlines():
                if line.startswith("SHA-1 hash:"):
                    return line.split(":", 1)[1].strip()
            raise AppError("the signing keychain holds no certificate")
        except (OSError, AppError):
            if attempt:
                raise
            _create_identity(d)
    raise AssertionError("unreachable")


def _keychains() -> list[str]:
    r = _check(_run(["security", "list-keychains", "-d", "user"]), "list-keychains")
    return [ln.strip().strip('"') for ln in r.stdout.splitlines() if ln.strip()]


def _sign(bundle: str, cert: str) -> None:
    """codesign finds identities only through the user's keychain search list
    (``--keychain`` alone says "no identity found"), so ours is on it only for
    the moment of signing. Removing just ours, not writing back a snapshot,
    keeps a change someone else made meanwhile."""
    kc = _keychain()
    listed = _keychains()
    added = kc not in listed
    if added:
        _check(_run(["security", "list-keychains", "-d", "user", "-s", *listed, kc]),
               "list-keychains")
    try:
        _check(_run(["codesign", "--sign", cert, "--force", "--identifier", BUNDLE_ID,
                     bundle]), "codesign")
    finally:
        if added:
            rest = [k for k in _keychains() if k != kc]
            _run(["security", "list-keychains", "-d", "user", "-s", *rest])


def install(python: str, *, force: bool = False,
            warn=lambda msg: None) -> tuple[str, bool]:
    """Build the app for ``python``. Returns (path, rebuilt).

    Signed with ciqkit's own certificate, a rebuild keeps macOS' grant; only an
    ad-hoc signature (the fallback, reported through ``warn``) loses it. An app
    that is already right is left alone either way.
    """
    if sys.platform != "darwin":
        raise AppError("ciqkit.app is a macOS thing; nothing to do here")
    path = app_path()
    if os.environ.get("CIQKIT_APP_SIGN") == ADHOC:
        signer = ADHOC
    else:
        try:
            signer = _identity()
        except AppError as exc:
            signer = ADHOC
            warn(f"signing ad-hoc, so macOS will forget its permissions on every "
                 f"rebuild: {exc}")
    digest = _digest(python, signer)
    current = info()
    if current and current.get("CIQKitDigest") == digest and not force:
        return path, False
    if os.path.lexists(path) and current is None:
        raise AppError(f"{path} exists and is not ciqkit's; move it away first")
    # -I is how the launcher runs it, so ciqkit has to be installed there
    # (an editable install counts), not merely on PYTHONPATH.
    probe = _run([python, "-I", "-c", _PROBE])
    if probe.returncode != 0:
        raise AppError(f"{python} cannot run the broker on its own:\n"
                       f"  {(probe.stderr or '').strip().splitlines()[-1:]}\n"
                       f"  install ciqkit[sim] into it, or pass --python")
    theirs = os.path.dirname(os.path.abspath(probe.stdout.strip()))
    if theirs != _install_dir():
        raise AppError(f"{python} would run ciqkit from {theirs}, not {_install_dir()}")

    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".ciqkit-app-", dir=os.path.dirname(path))
    try:
        staged = os.path.join(tmp, "ciqkit.app")
        macos = os.path.join(staged, "Contents", "MacOS")
        os.makedirs(macos)
        src = os.path.join(tmp, "launcher.c")
        with open(src, "w", encoding="utf-8") as f:
            quoted = python.replace("\\", "\\\\").replace('"', '\\"')
            f.write(f'#define CIQKIT_PY "{quoted}"\n{_SOURCE}')
        built = _run(["clang", "-O2", "-Wall", "-o", os.path.join(macos, "ciqkit"), src])
        if built.returncode != 0:
            raise AppError(f"the launcher did not compile:\n{built.stderr}")
        with open(os.path.join(staged, "Contents", "Info.plist"), "wb") as f:
            plistlib.dump({
                "CFBundleIdentifier": BUNDLE_ID, "CFBundleName": "ciqkit",
                "CFBundleDisplayName": "ciqkit", "CFBundleExecutable": "ciqkit",
                "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "1",
                "CFBundleVersion": "1", "LSUIElement": True,
                "NSAppleEventsUsageDescription":
                    "ciqkit positions and drives the Connect IQ simulator window.",
                "CIQKitPython": python, "CIQKitInstall": _install_dir(),
                "CIQKitDigest": digest, "CIQKitSigning": signer}, f)
        if signer == ADHOC:
            _check(_run(["codesign", "--sign", "-", "--force", "--identifier", BUNDLE_ID,
                         staged]), "codesign")
        else:
            _sign(staged, signer)
        if os.path.lexists(path):
            os.rename(path, os.path.join(tmp, "old.app"))
        os.rename(staged, path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return path, True


#: The privacy services ciqkit.app is granted; what `tccutil reset` is asked to clear.
TCC_SERVICES = ("Accessibility", "ScreenCapture")


def forget_identity() -> bool:
    """Delete the signing keychain and its password. True if there was one.

    Only the files ciqkit put there, then the folder if that left it empty:
    CIQKIT_SIGNING_DIR can point anywhere.
    """
    d, kc = _signing_dir(), _keychain()
    found = False
    if os.path.lexists(kc):
        found = True
        if sys.platform == "darwin":
            # Also takes it off the search list, should a killed install have
            # left it there. Best effort: the unlink below is what counts.
            try:
                _run(["security", "delete-keychain", kc])
            except AppError:
                pass
        if os.path.lexists(kc):
            os.unlink(kc)
    pw = os.path.join(d, "password")
    if os.path.lexists(pw):
        found = True
        os.unlink(pw)
    try:
        for name in os.listdir(d):
            if name.startswith(".new-"):     # a killed _create_identity's key files
                shutil.rmtree(os.path.join(d, name), ignore_errors=True)
        os.rmdir(d)
    except OSError:
        pass
    return found


def uninstall(warn=lambda msg: None) -> bool:
    """Remove the app, macOS' grant to it and the signing identity.

    All three, because the grant is keyed on the certificate, not on the app:
    with only the app gone, anything running as the user could sign another
    program with the key left behind and inherit Accessibility and Screen
    Recording without a prompt, on a Mac whose owner thinks ciqkit's
    permission is gone. The identity goes even when there is no app (one
    removed by hand, or by an earlier ciqkit that left the key).
    """
    removed = False
    if info() is not None:
        # While the app is still there: tccutil looks the bundle id up.
        for service in TCC_SERVICES:
            try:
                r = _run(["tccutil", "reset", service, BUNDLE_ID])
                failed = (r.stderr or r.stdout).strip() if r.returncode else ""
            except AppError as exc:
                failed = str(exc)
            if failed:
                warn(f"could not clear ciqkit's {service} entry ({failed}); switch it "
                     f"off in System Settings > Privacy & Security")
        shutil.rmtree(app_path())
        removed = True
    return forget_identity() or removed


def launch(env: dict, log_path: str) -> None:
    """Start the broker through the app. Raises AppError if macOS refuses.

    The environment travels in a private file the launcher deletes, not in
    ``open --env``: arguments are readable by every process on the machine.
    """
    # The private runtime dir, never the caller's cwd, as in client.spawn_daemon:
    # the broker outlives the caller, and every os.path.abspath() in it raises
    # once that directory is deleted (a removed git worktree).
    env = dict(env, CIQKIT_APP_LOG=log_path, CIQKIT_APP_CWD=paths.runtime_dir(), CIQKIT_APP="1")
    fd, path = tempfile.mkstemp(prefix="app-env-", dir=paths.runtime_dir())
    try:
        with os.fdopen(fd, "wb") as f:
            for k, v in env.items():
                f.write(os.fsencode(f"{k}={v}") + b"\0")
        r = _run(["/usr/bin/open", "-g", "-n", app_path(), "--args", path])
        if r.returncode != 0:
            raise AppError((r.stderr or "open failed").strip())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
