#!/usr/bin/env bash
# Run Connect IQ unit tests headless via matco/connectiq-tester (Docker), locally
# or on an OrbStack machine. Ships no SDK: the image is the user's own pull.
# Usage: unit_tests_headless.sh [--host MACHINE] [--image IMG] PROJECT_DIR [DEVICE [CERT]]
# Exit: 0 pass, 1 test failure, 2 setup problem (no docker, bad path).
set -u
# Pinned by digest (the :latest index as of 2026-12-17): the container gets the
# project mounted read-write, so a re-pushed tag must not silently change what
# runs there. To move on, look up the new digest and update it here, or pass
# --image / CIQKIT_TESTER_IMAGE.
default_image="ghcr.io/matco/connectiq-tester:latest@sha256:802009faf9d65f4c321c059038272e027a79b120cf932abbb00856ae7cc4204f"
host="" image="${CIQKIT_TESTER_IMAGE:-$default_image}"
while [ $# -gt 0 ]; do
  case "$1" in
    --host) host="${2:?--host needs a machine}"; shift 2 ;;
    --image) image="${2:?--image needs a value}"; shift 2 ;;
    -h|--help) sed -n 2,5p "$0"; exit 0 ;;
    *) break ;;
  esac
done
proj="${1:?usage: $0 [--host M] [--image I] PROJECT_DIR [DEVICE [CERT]]}"
shift
[ -f "$proj/manifest.xml" ] || { echo "no manifest.xml in $proj" >&2; exit 2; }
proj="$(cd "$proj" && pwd -P)"
args=("$@")   # device_id, certificate_path (relative to the project)

run=(docker run --rm -v "$proj:/app" -w /app "$image" ${args[@]+"${args[@]}"})
if [ -n "$host" ]; then
  # OrbStack mounts the Mac's /Users into machines at the same path.
  orb -m "$host" test -d "$proj" || { echo "$proj is not visible on $host" >&2; exit 2; }
  orb -m "$host" which docker >/dev/null 2>&1 \
    || { echo "docker is not installed on $host" >&2; exit 2; }
  cmd=(orb -m "$host" "${run[@]}")
else
  command -v docker >/dev/null || { echo "docker not found" >&2; exit 2; }
  cmd=("${run[@]}")
fi

# Tell the broker's STATUS this run exists (src/ciqkit/lanes.py). Best-effort:
# no python or no ciqkit just means the run is not listed. client_pid is our
# parent -- the agent session's shell, which the panel maps to a session.
lane=""; pidarg=(--pid $$)
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) pidarg=() ;; esac  # $$ is no Windows pid
for py in python3 python; do
  command -v "$py" >/dev/null 2>&1 || continue
  lane="$("$py" -m ciqkit.lanes register headless --where "${host:-local}" \
          --label "unit tests" --project "$proj" --device "${args[0]:-}" \
          ${pidarg[@]+"${pidarg[@]}"} --client-pid "$PPID" 2>/dev/null)" || lane=""
  break
done
lane="${lane%$'\r'}"   # a Windows python prints CRLF; $(...) strips only the LF
lane_done() {  # $1 = ok|fail
  [ -n "$lane" ] && "$py" -m ciqkit.lanes finish "$lane" "$1" >/dev/null 2>&1
  return 0
}
log="$(mktemp)"
trap 'rm -f "$log"; lane_done fail' EXIT
"${cmd[@]}" 2>&1 | tee "$log"; rc=${PIPESTATUS[0]}
lane_done "$([ "$rc" -eq 0 ] && echo ok || echo fail)"; lane=""
echo "---- unit tests: $([ "$rc" -eq 0 ] && echo PASS || echo "FAIL (exit $rc)")" \
     "device=${args[0]:-default} host=${host:-local}"
grep -iE '(passed|failed|error)' "$log" | tail -5
[ "$rc" -eq 0 ] && exit 0 || exit 1
