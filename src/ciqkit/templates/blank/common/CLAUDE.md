# CLAUDE.md

Guidance for AI agents (and people) working on this Connect IQ project.

## What this is

`{{DISPLAY_NAME}}`: a Connect IQ `{{MANIFEST_TYPE}}`, started with `ciqkit new`.
Targets: {{DEVICES}}. Add a device by adding a `<iq:product id="..."/>` line to
`manifest.xml` (it must be installed in the SDK Manager).

## Commands

Run from this directory. ciqkit builds the app itself inside each `sim` job
(no build script), so there is no separate build step.

```bash
ciqkit doctor --project .             # SDK, devices, key, build, tests
ciqkit sim test                       # unit tests in source/tests/
ciqkit sim shot NAME --native --anchor TEXT   # screenshot + OCR check
ciqkit sim shots --all --native --out-dir shots   # every [[screens]] in ciqkit.toml
ciqkit layout --round shots           # --rect for rectangular devices
```

If a job exits 75 or a result says `code: "held"`, the developer has paused the
simulator: do not retry or loop. If it gave an `until` time, do other work and
run the command once more after it; if the hold is open-ended, tell the developer
what is waiting and stop. On `user_stopped`, report what did not
run and stop. Never run `ciqkit resume` yourself.

## Code map

* `source/{{ID}}App.mc` -- application entry (`getInitialView`).
* `source/{{ID}}View.mc` -- drawing.
* `source/tests/` -- `(:test)` functions, compiled only by `monkeyc -t`, which
  `ciqkit sim test` does for you. Do not add `base.excludeAnnotations = test`
  to `monkey.jungle`: it strips the tests even under `-t`.
* `ciqkit.toml` -- device and named screens. Add a `[[screens]]` entry for
  every screen you add.

{{CIQKIT_BLOCK}}
