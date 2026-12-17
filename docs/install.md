# Install and first run

Reference version. If you are new to Connect IQ, the step-by-step
[tutorial](tutorial/01-install.md) covers the same ground with more hand-holding.

## 1. Install the Connect IQ SDK

ciqkit does not bundle, download, or install any Garmin software. Get the SDK
from Garmin's [SDK Manager](https://developer.garmin.com/connect-iq/sdk/) and
install at least one SDK version and one device.

ciqkit finds the newest installed SDK automatically under:

| Platform | Location |
| --- | --- |
| macOS | `~/Library/Application Support/Garmin/ConnectIQ/Sdks` |
| Windows | `%APPDATA%/Garmin/ConnectIQ/Sdks` |

Set `CIQ_HOME` to an SDK directory to override the search — the same variable
Garmin's own tooling uses.

## 2. Install ciqkit

```bash
pip install "ciqkit[sim] @ git+https://github.com/JohannesHoh/ciqkit"
```

ciqkit is not on PyPI yet, so it installs from GitHub; add extras inside the
brackets the same way. Once it is published, `pip install "ciqkit[sim]"` will do.

| Extra | Pulls in | For |
| --- | --- | --- |
| `sim` | Pillow, numpy, pyautogui | driving the simulator (capture + input) |
| `checks` | Pillow, numpy | `layout`, `shot-score`, `icon` only — no GUI |
| `ocr` | ocrmac (macOS), winocr (Windows) | verifying on-screen text with `--anchor` |
| `cv` | opencv-python-headless | sharper watch-face detection in `shot-score` |

With no extras, only `ciqkit lease`, `ciqkit storage` and `ciqkit doctor` are
useful. That is intentional: the base install has zero dependencies.

On Windows, quote the extras with double quotes as above: single quotes are
passed to pip literally by `cmd.exe` and PowerShell.

## 3. macOS permissions

ciqkit positions and reads the simulator window through AppleScript and
captures it from the screen, so macOS has to allow both: **Accessibility** and
**Screen & System Audio Recording**. Without Accessibility every window call
fails with error `-25211` and the symptom is a misleading
`simulator did not start`; without Screen Recording captures come back without
the app in them.

### Recommended: ciqkit.app

macOS grants these to whatever started the program. Run from a terminal, that
is the terminal; started by an agent or a background service, it is `node` or
`Python`, and it changes with every restart. So give ciqkit an entry of its own:

```bash
ciqkit mac-app install    # builds ~/Applications/ciqkit.app (needs clang)
ciqkit mac-app request    # macOS lists ciqkit; it may ask on screen
```

Switch on `ciqkit` under **Accessibility** and **Screen & System Audio Recording**
(macOS also asks once whether it may control System Events), then:

```bash
ciqkit mac-app status     # both "allowed"
```

The broker runs through the app from then on. `ciqkit mac-app uninstall` undoes it:
it removes the app, clears ciqkit's two entries in the privacy settings and deletes
the signing certificate (below), so nothing that could carry the permission stays.

If `mac-app status` still says NOT allowed with the switch on, the entry belongs
to an earlier build of the app (an ad-hoc one, or a deleted certificate), and
flipping it does nothing. `ciqkit mac-app reset` clears ciqkit's entries (only
those, through `tccutil reset`), restarts an idle broker and has macOS list it
afresh; switch the new entry on.

### Or: grant the terminal

Without `clang`, or if you only ever run ciqkit by hand from one terminal:
**System Settings → Privacy & Security**, and for the terminal or editor you run
ciqkit from (Terminal, iTerm, VS Code, …) switch on

* **Accessibility**, and `/usr/bin/osascript` there too, and
* **Screen & System Audio Recording**.

Then fully quit and reopen that app — a running process does not pick up a new
grant. This grant does not reach a broker an agent starts.

### About the app

The app runs one fixed interpreter and module and is not a sandbox: anything
that runs as you and can edit ciqkit's files can still use its permission.

`install` signs the app with a self-signed certificate it creates once, in a
keychain of its own under `~/Library/Application Support/ciqkit/signing` (never
the login keychain, and on your keychain search list only while signing). macOS
keys the permission on that certificate, so rebuilding the app (another
interpreter, a ciqkit update, `--force`) keeps it. Deleting that folder makes a
new certificate, and macOS asks again. If signing fails, `install` says so and
signs ad-hoc: that app loses its permissions on every rebuild.

## 3. Windows

No permission prompt is involved. What is needed:

* **Java.** Every push and test run is a Java process (the SDK's
  `bin\monkeydo.bat` wraps one), so `java -version` must work in a new
  terminal. `ciqkit doctor` fails without it.
* **Git for Windows**, if your build command is a shell script — the default
  `./scripts/build.sh -d <device>` is. ciqkit runs `.sh` scripts with the bash
  that ships with Git (found next to `git.exe`, or set `CIQKIT_BASH`). It never
  uses the `bash.exe` Windows puts on `PATH`, which is WSL's: it would build
  inside a Linux VM that cannot see the Windows SDK. Without Git Bash, a
  `scripts\build.cmd`, `.bat` or `.ps1` beside `build.sh` is used instead, or
  set `CIQKIT_BUILD_CMD` (Windows paths with backslashes are fine), or pass
  `--prg`.
* **An interactive, unlocked desktop for gestures.** Taps, swipes and keys are
  real input, which Windows discards while the session is locked. Screenshots,
  recordings, loads and test runs keep working when it is locked.
* **The simulator's Touch Screen setting** (Settings menu) must be on for taps
  and swipes to do anything. Button keys work either way. `ciqkit doctor`
  reports it.

High-DPI displays are handled: the simulator is drawn scaled by Windows, and
ciqkit captures it at the watch's native pixel size and converts every
gesture back to screen pixels. If the simulator window hangs below the
taskbar, ciqkit moves it up before a gesture.

## 4. Verify

```bash
ciqkit doctor
```

Expected output on a working machine:

```
ciqkit 0.1.0  (Darwin 24.x, python 3.12.x)
runtime dir      /var/.../ciqkit-501  (private, 0700)
Connect IQ SDK   /Users/you/Library/.../connectiq-sdk-mac-9.1.0-...
simulator        preflight OK
Pillow           installed
numpy            installed
...
```

`ciqkit doctor` exits non-zero if something is actually broken, so it works as
a CI or setup gate.

## Troubleshooting

**`No Connect IQ SDK found`**
The SDK Manager has not installed an SDK, or it went somewhere unusual. Set
`CIQ_HOME=/path/to/connectiq-sdk-...`.

**`macOS Accessibility permission is missing`**
See step 3. With ciqkit.app, `ciqkit mac-app status` says which switch is
missing, and `ciqkit mac-app reset` fixes one that is on but not taking. With a
terminal grant, quit the terminal app completely (⌘Q, not just closing the
window) and reopen.

**`simulator did not start (timeout)`**
macOS: almost always one of the Accessibility grant (above), or running over
SSH / VNC / Screen Sharing. The simulator needs a local WindowServer and aborts
on a headless session — run it on the physical Mac console.
Windows: it needs a logged-in desktop — not a service, and not a scheduled task
set to run whether or not the user is logged on.

**`refusing to listen in <dir>`**
The runtime directory exists but is owned by another user or (POSIX) is
group/world accessible and could not be tightened. That is the guard described
in
[SECURITY.md](../SECURITY.md#1-the-brokers-control-socket-is-an-execution-channel).
Remove the directory, or point `XDG_RUNTIME_DIR` at one you own.

**`the Windows session is locked, so taps, swipes and keys cannot reach the simulator`**
Exactly that: unlock it. Shots and recordings do not need it unlocked; `nav`
and gestures do.

**"There is no data connection. Please connect an Android device to ADB" (macOS)**
The app tried to reach its phone (`transmit`, `makeWebRequest`, `openWebPage`).
The simulator's phone link was "Connected", but no Android phone was attached
through adb. Nothing is wrong with the app. A simulator that ciqkit launches
starts with Settings → Connection Type → BLE → **Not Connected**, unless an
`adb forward tcp:7381 tcp:7381` is running. In a simulator you started yourself,
pick that menu item once; the simulator saves it (`BleState` in its
`simulator.ini`) and starts with it next time.
To test against a real phone, run the `adb forward` first, then
`ciqkit sim phone connected`.

**A tap or swipe "did not change the screen" on Windows**
Check the simulator's Settings → Touch Screen (`ciqkit doctor` warns when it is
off), and that no always-on-top window covers the watch.

**`... is a shell script, and there is no Git for Windows bash`**
Install Git for Windows, set `CIQKIT_BASH` to its `bash.exe`, add a native
`scripts\build.cmd`, set `CIQKIT_BUILD_CMD`, or pass `--prg`.

**`pyautogui is required to send input to the simulator`**
You installed the `checks` extra but are trying to drive the simulator. Install
`ciqkit[sim]`.

**A job hangs, or the queue looks stuck**

```bash
ciqkit sim status        # what is running, what is queued, ETAs
ciqkit sim wait <id>     # re-attach to a job whose command timed out
ciqkit sim cancel <id>   # drop one job
ciqkit sim shutdown      # stop the broker; it restarts on the next command
```

None of these start a broker: `ciqkit sim status` on a quiet machine tells you
nothing is running rather than booting a daemon to say so.

A command that prints `wait timeout` has **not** cancelled anything — the job
keeps running and still writes its output. Collect it with `ciqkit sim wait
<id>`; finished jobs stay answerable for 15 minutes
(`CIQSIM_JOB_RETENTION_S`).

The broker also exits on its own after 30 minutes idle
(`CIQSIM_IDLE_EXIT_S`).

## Environment variables

| Variable | Effect |
| --- | --- |
| `CIQ_HOME` | Use this SDK instead of auto-detecting |
| `CIQKIT_BUILD_CMD` | Build command run in the project dir; `{device}` is substituted. Default: `./scripts/build.sh -d {device}` if the project has one, else the built-in `monkeyc` build (`-f monkey.jungle -d DEVICE -y KEY -o bin/<project-dir>.prg`) |
| `CIQKIT_DEV_KEY` | Developer key (.der) the built-in build signs with. Default `$XDG_CONFIG_HOME/ciqkit/developer_key.der` (`~/.config/...`); create one with `ciqkit keygen` (openssl, RSA 4096, mode 0600, never overwrites) |
| `CIQKIT_BASH` | Windows: the bash that runs `.sh` build commands and `ciqkit lease` scripts (default: Git for Windows' bash) |
| `CIQKIT_OCR_LANG` | Windows OCR language for `--anchor` (default `en`; needs that Windows OCR language pack) |
| `CIQSIM_SOCK` | Broker socket path (on Windows: its endpoint file). Only override if you understand [SECURITY.md](../SECURITY.md) |
| `CIQSIM_TRANSPORT` | `tcp` forces the Windows control channel on POSIX too (used by the test suite) |
| `CIQSIM_IDLE_EXIT_S` | Seconds of idleness before the broker exits (default 1800) |
| `CIQSIM_JOB_RETENTION_S` | How long a finished job stays visible in `sim status` and answerable by `sim wait` (default 900) |
| `CIQSIM_ZOMBIE_GRACE_S` | How long to wait for a timed-out chunk's worker to stop before running the next job anyway (default 60) |
| `CIQSIM_SPAWN_WAIT_S` | How long a client waits for an auto-started broker to answer (default 20) |
| `CIQSIM_MAX_CONNS` | Most client connections the broker serves at once; more are turned away with `busy` (default 64, at least 1) |
| `CIQKIT_PYTHON` | Interpreter the client starts the broker with; tried first, before its own and its venv's |
| `CIQKIT_SIM_APPS_DIR` | The simulator's app storage folder (`.../GARMIN/APPS`) that storage seeding writes to, when it is not in the default temp location |
| `CIQKIT_SESSION_LABEL` | Name shown as the holder in `ciqkit sim status` and `ciqkit lease status` |
| `XDG_RUNTIME_DIR` | Parent of the private runtime directory, when set (default: `<tmp>/ciqkit-<uid>`; Windows `%LOCALAPPDATA%\ciqkit\runtime`) |
| `CIQKIT_LOG_LEVEL` | Broker log level (default `INFO`). `DEBUG` adds the face detector's per-frame reasoning — the first thing to turn on when a screenshot comes out wrong. |

A numeric `CIQSIM_*` value that does not parse or is out of range is ignored
with a warning in the broker log, and the default is used.

ciqkit never writes diagnostics to stdout: the CLI prints JSON there, and the
MCP server speaks JSON-RPC over it. Everything else goes to the broker log at
`<runtime dir>/brokerd.log`.
