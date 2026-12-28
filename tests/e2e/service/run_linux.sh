#!/usr/bin/env bash
# The Linux service-manager tier in a disposable Docker container with systemd as PID 1:
# install N-1 and N, crashes under systemd, reboot with linger, uninstall
# (CORE-E2E-28, 31, 32, 33). Nothing is installed on this computer; the container is
# removed at the end.
#
#   bash tests/e2e/service/run_linux.sh            the current working tree as release N
#   KEEP=1 bash tests/e2e/service/run_linux.sh     keep the container for a look afterwards
#
# Needs Docker (Docker Desktop on macOS works). Release N-1 is the newest git tag before
# HEAD (OLD_REF to choose another). The same phases run in a real VM (kick-linux):
# copy the code to /opt/src and N-1 to /opt/old, then run, as root,
# `KICKAGENTS_SERVICE_VM=1 bash /opt/src/tests/e2e/service/linux_inside.sh PHASE` for
# each phase below, rebooting where this script restarts the container.
set -euo pipefail
cd "$(dirname "$0")/../../.."
IMAGE=kickagents-systemd-e2e
NAME="kickagents-svc-e2e-$$"
OLD_REF="${OLD_REF:-$(git describe --tags --abbrev=0 HEAD 2>/dev/null || true)}"
[[ -n "$OLD_REF" ]] || { echo "no release tag for N-1 (set OLD_REF)" >&2; exit 2; }

docker ps >/dev/null || { echo "Docker is not running" >&2; exit 2; }

cleanup() {
  if [[ "${KEEP:-}" == 1 ]]; then
    echo "kept: docker exec -it $NAME bash   (remove: docker rm -f $NAME)"
  else
    docker rm -f "$NAME" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "==> image"
docker build -q -t "$IMAGE" tests/e2e/service/linux >/dev/null

echo "==> container (systemd as PID 1)"
docker run -d --name "$NAME" --privileged --cgroupns=private \
  --tmpfs /run --tmpfs /run/lock "$IMAGE" >/dev/null

booted() {   # wait until systemd is up (degraded is fine: some units do not apply here)
  local _ state
  for _ in $(seq 1 300); do
    state="$(docker exec "$NAME" systemctl is-system-running 2>/dev/null || true)"
    case "$state" in running|degraded) return 0 ;; esac
    sleep 0.2
  done
  echo "systemd did not boot (state: $state)" >&2
  docker exec "$NAME" systemctl --failed --no-pager >&2 || true
  return 1
}
booted

echo "==> code: working tree as N, $OLD_REF as N-1"
docker exec "$NAME" mkdir -p /opt/src /opt/old
# tracked and new files of the working tree (never secrets.env, state or logs: git-ignored)
git ls-files -z -co --exclude-standard | tar --null -T - -cf - | docker exec -i "$NAME" tar -xf - -C /opt/src
git archive "$OLD_REF" | docker exec -i "$NAME" tar -xf - -C /opt/old
docker exec "$NAME" chmod -R a+rX /opt/src /opt/old

phase() {
  echo "==> $1"
  docker exec "$NAME" bash /opt/src/tests/e2e/service/linux_inside.sh "$1"
}
reboot() {
  echo "==> reboot (docker restart)"
  docker restart -t 30 "$NAME" >/dev/null
  booted
}

phase setup
phase install-old
phase pair
phase upgrade
phase crash
phase guard
reboot
phase after-reboot
phase uninstall
reboot
phase after-uninstall
echo
echo "Linux service tier: all phases passed"
