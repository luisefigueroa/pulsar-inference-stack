#!/usr/bin/env bash
# Read-only transport for flare.check. The caller owns the private scratch directory.
set -euo pipefail
umask 077
work=${1:?private observation directory required}
expected=${2:?topology ID required}
# shellcheck source=scripts/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
# shellcheck source=scripts/topology-probes.sh
. "$REPO_DIR/scripts/topology-probes.sh"

same_ring() {
  reload_cluster_topology && require_topology_ssh_trust &&
    [[ $CLUSTER_TOPOLOGY_ID == "$expected" && $CLUSTER_TOPOLOGY_COUNT == 4 ]]
}

same_ring || die "Flare needs the same confirmed four-node ring and enrolled SSH configuration." 3
for setting in "${PULSAR_HOT_RESERVE_BYTES:-}" "${PULSAR_HOT_BUDGET_BYTES:-}"; do
  [[ "$setting" =~ ^[0-9]*$ ]] || die "Check the storage reserve and prepared-copy budget." 3
  printf '%s\n' "$setting" >>"$work/storage-policy"
done
root=""
[ "$PULSAR_HOT_ROOT_EXPLICIT" = 0 ] || root="$PULSAR_HOT_ROOT"
# Run the identical, isolated program locally and on peers without a checkout.
cat "$REPO_DIR/release_spec/flare_requirements.py" "$REPO_DIR/scripts/flare_node.py" >"$work/flare_node.py"
all_identified=1
for rank in 0 1 2 3; do
  # Never trust partial stdout from a failed SSH session.
  if ! probe_node_json_for_rank "$rank" >"$work/probe-$rank" 2>/dev/null; then
    all_identified=0
    continue
  fi
  touch "$work/answered-$rank"
  if request=$(PULSAR_FLARE_DIR="${PULSAR_FLARE_DIR:-}" python3 -m scripts.flare_live "$work" "$rank" "$root"); then
    :
  else
    [[ $? != 2 ]] || die "Select an absolute Flare site directory without special components." 3
    all_identified=0
    continue
  fi
  # Only a base64 JSON argument crosses the remote shell. No model or site executable.
  [[ "$request" =~ ^[A-Za-z0-9+/]+=*$ ]] || die "Invalid Flare probe request." 3
  if [ "$rank" = 0 ]; then
    python3 -I -B "$work/flare_node.py" "$request" >"$work/host-$rank" 2>/dev/null || continue
  else
    confirmed_control_ssh "${CLUSTER_NODE_SSH_HOSTS[$rank]}" "${CLUSTER_NODE_CONTROL_IPS[$rank]}" \
      "python3 -I -B - $request" <"$work/flare_node.py" >"$work/host-$rank" 2>/dev/null || continue
  fi
  date -u +%Y-%m-%dT%H:%M:%SZ >"$work/time-$rank"
done

same_ring || die "Membership changed during the Flare check. Repeat the check." 3
if [ "$all_identified" = 1 ] && topology_ping_links "$work/ring.json" 4 loop >"$work/links"; then
  touch "$work/fabric-checked"
fi
same_ring || die "Membership changed during the Flare check. Repeat the check." 3
