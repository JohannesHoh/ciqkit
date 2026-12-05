# platform

### R-platform-001 · requested
ciqkit works on Windows: setup and installation are validated end to end on a real Windows machine with every finding fixed, and the full test suite, including the real-simulator checks, passes there.
- asked: 2026-10-02 (session 88e2608f), 2026-10-09 (session 02028093), 2026-11-20 (session 68532013), 2026-11-20 (session e69f4d35)

### R-platform-002 · requested
ciqkit builds and runs on Linux, including a headless path that drives the Garmin simulator and takes screenshots without a display, and the README says Linux is supported.
- asked: 2026-10-09 (session 4af3d52a), 2026-10-19 (session 5405b9ed)

### R-platform-003 · shipped
On Windows, ciqkit finds the Connect IQ SDK devices folder at %APPDATA%\Garmin\ConnectIQ\Devices, and the paths it prints and uses, such as the developer key path, consistently use Windows separators.
- asked: 2026-10-10 (session d79461f3)
- shipped: a5da993

### R-platform-004 · requested
The public PyPI release of ciqkit matches the current main branch, so users get the latest version.
- asked: 2026-10-27 (session 851eb1e4)

### R-platform-005 · shipped
ciqkit's library code never writes to stdout.
- asked: 2026-11-21 (session e69f4d35)
- shipped: a1ac951

### R-platform-006 · shipped
ciqkit covers only simulator and SDK tooling and does not use Garmin's private portal endpoints.
- asked: 2026-11-26 (session 812ce57a)
- shipped: a5da993

### R-platform-007 · requested
Release builds are signed with a stable certificate, so each new version installs over the previous one.
- asked: 2026-11-29 (session c723e3e9)

