# simulator

### R-simulator-001 · shipped
Each public simulator op has a recorded real-simulator smoke result stating platform, device, SDK and commit, with macOS and Windows runs both counting. A failing op is recorded as failing, and an op that cannot run on the platform is listed with its reason, never as a silent pass.
- asked: 2026-10-28 (session ee343a5c)
- shipped: 0f77724

### R-simulator-002 · shipped
Seeding, restore and recording-timing logic live in their own modules that are readable and testable without the GUI. session.py is the only code that captures frames or sends input to the simulator, and `import ciqkit.sim.session` works on a base install.
- asked: 2026-10-28 (session 293f2ba9)
- shipped: c2ac50e

### R-simulator-003 · requested
SimSession has exactly one device lookup, and a button step with no app loaded fails with a clear error instead of using venu3's key layout.
- asked: 2026-10-29 (session d71ff630)

### R-simulator-004 · shipped
Only one scheduler thread drives the simulator, so concurrent clients queue instead of racing on it.
- asked: 2026-11-20 (session 68532013)
- shipped: a5da993

### R-simulator-005 · requested
A failed seed restore keeps the seed for a later retry. After three failed restores, jobs held by the seed gate fail with a clear message instead of hanging, and the hint says to fix the file or run shutdown and restore.
- asked: 2026-11-20 (session 68532013)

### R-simulator-006 · shipped
A build gets its time limit minus a 5 second margin and the test run gets only the time left, so a slow build cannot silently starve the tests.
- asked: 2026-11-20 (session 68532013)
- shipped: a1ac951

### R-simulator-007 · shipped
A malformed broker request gets a 'bad request' reply, and a request longer than 1 MiB is rejected instead of being read without bound.
- asked: 2026-11-20 (session 68532013)
- shipped: a1ac951

### R-simulator-008 · requested
While CIQKit is running, the user can take the computer back through a control panel that pauses simulator driving for five minutes, a custom period or an unknown duration, or stops it entirely.
- asked: 2026-11-30 (session 8659a063)

### R-simulator-009 · shipped
During a user hold, every action that drives the simulator, including fit-panel capture, is held back, and calling agents and scripts are told it is paused and for how long. They wait through a timed hold and exit with code 75 on an indefinite hold or Stop, which also closes the simulator; an expired hold is ignored and a corrupt hold file counts as indefinite.
- asked: 2026-11-30 (session 8659a063)
- shipped: c337c1e, 10ac0f5

### R-simulator-010 · requested
A Waterplane plugin in its own separate repository shows Garmin simulator activity, including how long the simulator has been running, as an extra tile or icon on Waterplane's main view. CIQKit has no dependency on this plugin.
- asked: 2026-11-30 (session 8659a063)

### R-simulator-011 · requested
The Waterplane plugins for the Garmin (CIQKit) and Android simulators show the current simulator screen on the main view, with a manual refresh button and tap to enlarge.
- asked: 2026-11-30 (session 8659a063)

### R-simulator-012 · requested
The simulator screen in the Waterplane plugins can optionally refresh automatically every 2 seconds. Auto-refresh is off by default, and the setting warns that it uses mobile traffic and battery.
- asked: 2026-11-30 (session 8659a063)

### R-simulator-013 · shipped
When using CIQKit with the Garmin simulator, no error dialog keeps reappearing and needing the user to click OK each time.
- asked: 2026-11-30 (session 12a76217)
- shipped: 54d371f

