#!/usr/bin/env bash
# Called by Start with its validated plan and shared model-library locks.
# A dry run inspects hosts only. The launcher also checks every signed package.
set -euo pipefail
umask 077
plan=${1:?launch plan required}
mode=${2:?check type required}
# shellcheck source=scripts/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

work=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-flare-admission.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
reload_cluster_topology && require_topology_ssh_trust || die "Flare needs a confirmed ring and SSH trust."
topology_id="$CLUSTER_TOPOLOGY_ID"
check_flare() {
  local stage=$1
  shift
  python3 -m scripts.flare_admission "$stage" "$plan" "$CLUSTER_TOPOLOGY_FILE" "$work" "$@"
}
check_flare targets
bash "$REPO_DIR/scripts/flare-check.sh" "$work" "$topology_id"
if [[ $mode = before-stop ]]; then
  check_flare before-stop "$MIN_OS_BUFFER_GIB"
  exit 0
fi
check_flare hosts "$MIN_OS_BUFFER_GIB"
case "$mode" in
  hosts) exit 0 ;;
  launch) ;;
  *) die "unknown Flare preflight" ;;
esac

# These foreground checks have no trust mutation, stdin or API key. The
# in-container timeout bounds their lifetime even if a client disconnects.
for rank in 0 1 2 3; do
  node=${CLUSTER_NODE_IDS[$rank]}
  for operation in doctor inspect; do
    recorded_node_still "$rank" "$node" "$topology_id" || die "The ring changed during Flare preflight."
    command=$(check_flare "$operation" "$rank")
    mapfile -t argv <<<"$command"
    if ! docker_on_node "$rank" "${argv[@]}" </dev/null >"$work/$operation-$rank" 2>/dev/null; then
      die "Flare $operation failed on rank $rank. Check the pinned image and the Flare user's read access."
    fi
  done
done
check_flare verify
