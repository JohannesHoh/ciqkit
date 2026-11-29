# security

### R-security-001 · shipped
Every GitHub Action and every pip and npm install in the repo is pinned by full hash, and Dependabot keeps the pins updated.
- asked: 2026-10-29 (session 01a18a16)
- shipped: 13765a4, 8f199db

### R-security-002 · shipped
CodeQL static analysis runs on every pull request and on pushes to the default branch.
- asked: 2026-10-29 (session d9525dd3)
- shipped: 13765a4

### R-security-003 · requested
The broker drops connections that send nothing after a timeout, and running out of file descriptors in accept neither crashes it nor lets unauthenticated clients block others.
- asked: 2026-11-19 (session e69f4d35)

### R-security-004 · requested
Reading a project's git configuration (fsmonitor, filter drivers, hooks, diff and textconv drivers, remotes) cannot run commands beyond what SECURITY.md accepts.
- asked: 2026-11-19 (session e69f4d35)

### R-security-005 · requested
Device ids and project paths cannot inject arguments into AppleScript or subprocess calls, and paths cannot escape the project directory.
- asked: 2026-11-19 (session e69f4d35)

### R-security-006 · requested
State files are fsynced and atomically replaced, so a crash never leaves them half-written.
- asked: 2026-11-19 (session e69f4d35)

