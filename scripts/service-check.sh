#!/usr/bin/env bash
# Live checks requested from a service card or the catalog. Keep captured
# documents private and never accept output from a failed command.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
case "$1" in
  verify|request|health) ;;
  *) exit 2 ;;
esac
conf=$2
work=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-service-check.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

capture() {
  local file=$1 rc=0 reason
  shift
  "$REPO_DIR/pulsar" "$@" --json </dev/null >"$file" 2>/dev/null || rc=$?
  keep_interrupt "$rc" || exit 130
  [ "$rc" != 0 ] || return 0
  if [ "$1" = observe ]; then
    reason="Pulsar could not verify the launch. Check the service logs and model files."
  else
    reason="Pulsar could not refresh the service inventory."
  fi
  python3 -m scripts.terminal_format --status fail "✗" "$reason"
  exit 1
}

if [ "$1" != verify ]; then
  access=(python3 -m scripts.service_connection --repo-root "$REPO_DIR" --conf "$conf")
  capture "$work/before" inventory
  if [ "$1" = request ]; then
    "${access[@]}" request --selected "$3" --inventory "$work/before"
    exit 0
  fi
  # Load the key only for the existing status adapter. A response belongs
  # to this launch only if the same endpoint and containers still exist.
  bash -c '
    . "$0/scripts/lib.sh" >/dev/null 2>&1 || { echo "Could not load the API settings."; exit 1; }
    exec "$@"
  ' "$REPO_DIR" "${access[@]}" health --selected "$3" --inventory "$work/before" --result "$work/probe"
  capture "$work/after" inventory
  "${access[@]}" report --result "$work/probe" --inventory "$work/after" --status "$4"
  exit 0
fi

check() {
  python3 -m scripts.service_verification --repo-root "$REPO_DIR" --conf "$conf" "$@"
}

reference=()
if [ -n "${3:-}" ]; then
  check select --input "$3" --record "$work/selected"
  reference=(--reference "$work/selected")
fi
capture "$work/before" inventory
check select --input "$work/before" --record "$work/launch" "${reference[@]}" --service-id-file "$work/id"
service=$(<"$work/id")
[[ $service =~ ^[0-9a-f]{64}$ ]] || exit 1
capture "$work/observation" observe --service-id "$service"
check confirm --input "$work/observation" --record "$work/launch"
capture "$work/after" inventory
check report --input "$work/after" --record "$work/launch"
