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

