# testing

### R-testing-001 · shipped
The health index reports the share of simulator ops with a passing real-simulator run in the last 30 days. With no smoke history it prints no value and exits non-zero with the reason on stderr.
- asked: 2026-10-28 (session ee343a5c)
- shipped: 0f77724

### R-testing-002 · shipped
The unit test suite runs without a simulator, SDK or display, on Windows as well as macOS.
- asked: 2026-10-28 (session ee343a5c), 2026-11-21 (session e69f4d35)
- shipped: a5da993

### R-testing-003 · requested
A test fails if any class in the simulator session module defines the same method name twice.
- asked: 2026-10-29 (session d71ff630)

### R-testing-004 · shipped
The input parsers and protocol code are covered by fuzz testing, set up the same way as in the waterplane repo.
- asked: 2026-11-02 (session 1c3b3fa0)
- shipped: 9ccddcb

### R-testing-005 · requested
Every push from the desktop runs lint, type check and tests through a committed pre-push hook that is fast enough not to be skipped. Slow suites run as a separate command, and an emergency bypass is documented.
- asked: 2026-11-25 (session f5629c9e)

