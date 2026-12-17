# Unit tests without the simulator broker

ciqkit's broker drives the one macOS/Windows Connect IQ simulator, one job at a
time. Unit tests do not need that window, so they can run elsewhere, in parallel.

## Routing rule

| Work | Where |
| --- | --- |
| Unit tests (`ciqkit sim test`, `ciqsim_test`, `--unit-test` builds) | CI, or a Linux box/VM, via [matco/connectiq-tester](https://github.com/matco/connectiq-tester) |
| Anything that needs a screen: navigation, gestures, screenshots, `peek`, `load` | the ciqkit broker |

Agents and scripts: prefer the headless route for pure test runs, and keep the
broker free for screens. Headless results say nothing about what is on screen.

## Locally or on an OrbStack machine

```bash
scripts/unit_tests_headless.sh path/to/app fenix7            # local Docker
scripts/unit_tests_headless.sh --host wp-peer path/to/app venu2 certificate/key.der
```

Exit 0 = pass, 1 = tests failed, 2 = setup problem. `--host` runs
`orb -m <machine> docker run ...`; OrbStack mounts your Mac's `/Users` into
machines at the same path, and the script checks the project path is visible
there. Docker must already be installed on that machine. The image
(`ghcr.io/matco/connectiq-tester`, pinned by digest in the script; override
with `--image` or `CIQKIT_TESTER_IMAGE`) contains the SDK and simulator: it is your pull, and
ciqkit ships none of it. Check the image's platform with
`docker manifest inspect ghcr.io/matco/connectiq-tester:latest`; on an arm64
host an amd64-only image needs emulation (`--platform linux/amd64`, which the
script does not add for you: set `DOCKER_DEFAULT_PLATFORM=linux/amd64`).

## GitHub Actions

```yaml
jobs:
  unit-tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Test application
        id: run_tests
        uses: matco/action-connectiq-tester@v1
        with:
          path: .             # app directory (default: repo root)
          device: fenix7      # a device in manifest.xml
          # certificate: certificate/key.der   # default: a temporary one
```
