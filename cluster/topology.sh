#!/usr/bin/env bash
# Confirmed cluster topology loader. Source only — do not execute.
# shellcheck shell=bash

if [ -n "${_PULSAR_CLUSTER_TOPOLOGY:-}" ]; then
  return 0 2>/dev/null || exit 0
fi
_PULSAR_CLUSTER_TOPOLOGY=1

_topology_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_topology_repo="$(cd "$_topology_dir/.." && pwd)"
# shellcheck source=../scripts/interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../scripts/interrupt.sh"

CLUSTER_TOPOLOGY_FILE="${CLUSTER_TOPOLOGY_FILE:-$_topology_repo/.cluster-topology.json}"
# Python renderers name nodes from the same saved membership.
export CLUSTER_TOPOLOGY_FILE
CLUSTER_SSH_CONFIG_FILE="${CLUSTER_SSH_CONFIG_FILE:-$_topology_repo/.cluster-ssh-config}"
CLUSTER_TOPOLOGY_LOADED=0
CLUSTER_TOPOLOGY_ID=""
CLUSTER_TOPOLOGY_COUNT=0
CLUSTER_TOPOLOGY_FULL_MESH=0
CLUSTER_TOPOLOGY_MIN_RAILS=0
CLUSTER_TOPOLOGY_SCHEMA=0
CLUSTER_TOPOLOGY_SSH_TRUSTED=0
CLUSTER_TOPOLOGY_CLASS=""
CLUSTER_TOPOLOGY_REFUSAL=""
CLUSTER_PROFILE_NODE_COUNT=0

declare -ag CLUSTER_NODE_IDS=()
declare -ag CLUSTER_NODE_HOSTNAMES=()
declare -ag CLUSTER_NODE_SSH_HOSTS=()
declare -ag CLUSTER_NODE_CONTROL_IPS=()
declare -ag CLUSTER_NODE_CONTROL_IFS=()
declare -ag CLUSTER_NODE_HCAS=()
declare -ag CLUSTER_NODE_RDMA_IFS=()
declare -ag CLUSTER_NODE_SSH_ALIASES=()
declare -ag CLUSTER_NODE_SSH_FINGERPRINTS=()
declare -ag CLUSTER_PROFILE_HCAS=()
declare -ag CLUSTER_PROFILE_RDMA_IFS=()
declare -Ag CLUSTER_PAIR_RAILS=()

_cluster_topology_reset() {
  CLUSTER_TOPOLOGY_ID=""
  CLUSTER_TOPOLOGY_COUNT=0
  CLUSTER_TOPOLOGY_FULL_MESH=0
  CLUSTER_TOPOLOGY_MIN_RAILS=0
  CLUSTER_TOPOLOGY_SCHEMA=0
  CLUSTER_TOPOLOGY_SSH_TRUSTED=0
  CLUSTER_TOPOLOGY_CLASS=""
  CLUSTER_PROFILE_NODE_COUNT=0
  CLUSTER_NODE_IDS=()
  CLUSTER_NODE_HOSTNAMES=()
  CLUSTER_NODE_SSH_HOSTS=()
  CLUSTER_NODE_CONTROL_IPS=()
  CLUSTER_NODE_CONTROL_IFS=()
  CLUSTER_NODE_HCAS=()
  CLUSTER_NODE_RDMA_IFS=()
  CLUSTER_NODE_SSH_ALIASES=()
  CLUSTER_NODE_SSH_FINGERPRINTS=()
  CLUSTER_PROFILE_HCAS=()
  CLUSTER_PROFILE_RDMA_IFS=()
  CLUSTER_PAIR_RAILS=()
}

load_cluster_topology() {
  [ "$CLUSTER_TOPOLOGY_LOADED" = 0 ] || return 0
  _cluster_topology_reset

  if [ ! -f "$CLUSTER_TOPOLOGY_FILE" ]; then
    if [ -n "${_PULSAR_SERVE_TOPOLOGY:-}" ]; then
      echo "topology: the reviewed cluster is unavailable. Review a new plan." >&2
      return 1
    fi
    # No confirmed membership. Standalone single-node operation only;
    # legacy HEAD_IP/WORKER_IP environment variables never construct topology.
    CLUSTER_TOPOLOGY_LOADED=1
    return 0
  fi

  local rows
  rows=$(python3 "$_topology_repo/scripts/topology_manifest.py" rows "$CLUSTER_TOPOLOGY_FILE") || {
    keep_interrupt || return 130
    echo "topology: invalid manifest $CLUSTER_TOPOLOGY_FILE" >&2
    return 1
  }

  local kind a b c d e f g h
  while IFS=$'\t' read -r kind a b c d e f g h; do
    case "$kind" in
      META)
        CLUSTER_TOPOLOGY_COUNT="$a"
        CLUSTER_TOPOLOGY_ID="$b"
        CLUSTER_TOPOLOGY_FULL_MESH="$c"
        CLUSTER_TOPOLOGY_MIN_RAILS="$d"
        CLUSTER_TOPOLOGY_SCHEMA="${e:-1}"
        CLUSTER_TOPOLOGY_SSH_TRUSTED="${f:-0}"
        CLUSTER_TOPOLOGY_CLASS="${g:-}"
        ;;
      NODE)
        CLUSTER_NODE_IDS["$a"]="$b"
        CLUSTER_NODE_HOSTNAMES["$a"]="$c"
        CLUSTER_NODE_SSH_HOSTS["$a"]="$d"
        CLUSTER_NODE_CONTROL_IPS["$a"]="$e"
        CLUSTER_NODE_CONTROL_IFS["$a"]="$f"
        CLUSTER_NODE_HCAS["$a"]="$g"
        CLUSTER_NODE_RDMA_IFS["$a"]="$h"
        ;;
      TRUST)
        CLUSTER_NODE_SSH_ALIASES["$a"]="$b"
        CLUSTER_NODE_SSH_FINGERPRINTS["$a"]="$c"
        ;;
      LINK)
        CLUSTER_PAIR_RAILS["$a:$b"]="$c"
        ;;
    esac
  done <<<"$rows"

  if [ "${#CLUSTER_NODE_IDS[@]}" -ne "$CLUSTER_TOPOLOGY_COUNT" ]; then
    echo "topology: row count does not match manifest node count" >&2
    return 1
  fi

  # The manifest loader validates this digest over all ordered nodes and links.
  # Compare the actual rows this command will use, including after a lock wait.
  if [[ -n ${_PULSAR_SERVE_TOPOLOGY:-} && $CLUSTER_TOPOLOGY_ID != "$_PULSAR_SERVE_TOPOLOGY" ]]; then
    _cluster_topology_reset
    echo "topology: the reviewed cluster changed. Review a new plan." >&2
    return 1
  fi

  if [ "$CLUSTER_TOPOLOGY_SSH_TRUSTED" = 1 ]; then
    python3 "$_topology_repo/scripts/topology_manifest.py" \
        validate-ssh-config "$CLUSTER_TOPOLOGY_FILE" \
        "$CLUSTER_SSH_CONFIG_FILE" || {
      keep_interrupt || return 130
      echo "topology: trusted SSH configuration is unavailable or stale" >&2
      return 1
    }
  fi

  CLUSTER_TOPOLOGY_LOADED=1
  if declare -F _pulsar_configure_topology_ssh >/dev/null 2>&1; then
    if ! _pulsar_configure_topology_ssh; then
      CLUSTER_TOPOLOGY_LOADED=0
      return 1
    fi
  fi
}

require_topology_ssh_trust() {
  load_cluster_topology || return 1
  if [ "$CLUSTER_TOPOLOGY_SCHEMA" != 2 ] \
      || [ "$CLUSTER_TOPOLOGY_SSH_TRUSTED" != 1 ]; then
    echo "topology: SSH identity is not enrolled" >&2
    echo "  Run ./pulsar ssh-trust enroll before using SSH-over-RoCE." >&2
    return 1
  fi
}

cluster_node_ssh_host() {
  local rank="${1:?rank required}"
  load_cluster_topology || return 1
  [ "$rank" -ge 0 ] 2>/dev/null || return 1
  [ "$rank" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  printf '%s\n' "${CLUSTER_NODE_SSH_HOSTS[$rank]}"
}

cluster_node_control_ip() {
  local rank="${1:?rank required}"
  load_cluster_topology || return 1
  [ "$rank" -ge 0 ] 2>/dev/null || return 1
  [ "$rank" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  printf '%s\n' "${CLUSTER_NODE_CONTROL_IPS[$rank]}"
}

cluster_remote_ranks() {
  local limit="${1:-$CLUSTER_TOPOLOGY_COUNT}" rank
  load_cluster_topology || return 1
  [ "$limit" -le "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  for ((rank = 1; rank < limit; rank++)); do
    printf '%s\n' "$rank"
  done
}

require_cluster_nodes() {
  local required="${1:?required node count}"
  if ! [[ "$required" =~ ^[1-9][0-9]*$ ]]; then
    echo "topology: invalid required node count '$required'" >&2
    return 1
  fi
  load_cluster_topology || return 1
  if [ "$CLUSTER_TOPOLOGY_COUNT" -lt "$required" ]; then
    echo "topology: spec requires exactly $required active node(s), but only $CLUSTER_TOPOLOGY_COUNT confirmed." >&2
    if [ "$required" -gt 1 ] && [ ! -f "$CLUSTER_TOPOLOGY_FILE" ]; then
      echo "  No confirmed topology manifest exists at $CLUSTER_TOPOLOGY_FILE." >&2
      echo "  HEAD_IP/WORKER_IP environment variables do not confirm membership." >&2
    fi
    echo "  Run ./pulsar topology setup to discover and confirm cluster membership." >&2
    return 1
  fi
}

select_cluster_profile_fabric() {
  local required="${1:?required node count}"
  local rank physical hcas rdma_ifs fabric_rows
  local -a fabric_args=()
  require_cluster_nodes "$required" || return 1

  CLUSTER_PROFILE_NODE_COUNT=0
  CLUSTER_PROFILE_HCAS=()
  CLUSTER_PROFILE_RDMA_IFS=()
  fabric_args=(profile-fabric "$CLUSTER_TOPOLOGY_FILE" "$required")
  for ((rank=0;rank<required;rank++)); do
    physical="${SERVING_NODE_INDEXES[$rank]:-$rank}"
    fabric_args+=(--node-id "${CLUSTER_NODE_IDS[$physical]}")
  done
  if ! fabric_rows=$(python3 "$_topology_repo/scripts/topology_manifest.py" "${fabric_args[@]}"); then
    echo "topology: cannot resolve RDMA fabric for $required selected ranks" >&2
    return 1
  fi
  while IFS=$'\t' read -r rank hcas rdma_ifs; do
    [ -n "$rank" ] || continue
    CLUSTER_PROFILE_HCAS["$rank"]="$hcas"
    CLUSTER_PROFILE_RDMA_IFS["$rank"]="$rdma_ifs"
  done <<<"$fabric_rows"

  if [ "${#CLUSTER_PROFILE_HCAS[@]}" -ne "$required" ]; then
    echo "topology: selected fabric row count does not match $required ranks" >&2
    return 1
  fi
  for ((rank = 0; rank < required; rank++)); do
    physical="${SERVING_NODE_INDEXES[$rank]:-$rank}"
    [ -n "${CLUSTER_PROFILE_HCAS[$physical]:-}" ] || {
      echo "topology: ${CLUSTER_NODE_HOSTNAMES[$rank]:-unnamed node} (rank $rank) has no HCA in the spec's fabric" >&2
      return 1
    }
  done
  CLUSTER_PROFILE_NODE_COUNT="$required"
}


require_profile_topology() {
  local required="${1:?required node count}"
  local topology_class="${2:-roce-full-mesh}"
  local min_rails="${3:-2}"
  require_cluster_nodes "$required" || return 1
  [ "$required" -gt 1 ] || return 0

  case "$topology_class" in
    roce-full-mesh|roce-ring) ;;
    *)
      echo "topology: unsupported spec topology class '$topology_class'" >&2
      return 1
      ;;
  esac
  # roce-full-mesh: every pair of the recipe's chosen nodes must share the
  # required links; on a full mesh every pair does, on a ring only neighbours.
  # roce-ring: the recipe passes data around a loop of its chosen nodes in
  # role order, so only each node and the next must, and the last and the
  # first; nothing is required of other pairs.
  # CLUSTER_TOPOLOGY_REFUSAL says why the check refused, for callers that
  # choose the next step: "cabling" when two chosen nodes share no link on a
  # ring, "links" when they share too few.
  CLUSTER_TOPOLOGY_REFUSAL=""
  local a b ai bi low high rails
  if [ "$topology_class" = roce-ring ]; then
    for ((a = 0; a < required; a++)); do
      ai="${SERVING_NODE_INDEXES[$a]:-$a}"
      [ -n "${CLUSTER_NODE_HCAS[$ai]:-}" ] || {
        echo "topology: rank $a has no active RDMA HCA" >&2
        return 1
      }
    done
    # In role order: 0 and 1, 1 and 2, …, then the last and the first. Two
    # nodes are their own loop: one pair.
    for ((a = 0; a < required; a++)); do
      [ "$required" -gt 2 ] || [ "$a" = 0 ] || break
      b=$(((a + 1) % required))
      ai="${SERVING_NODE_INDEXES[$a]:-$a}" bi="${SERVING_NODE_INDEXES[$b]:-$b}"
      low="$ai" high="$bi"; if [ "$low" -gt "$high" ]; then low="$bi"; high="$ai"; fi
      rails="${CLUSTER_PAIR_RAILS["$low:$high"]:-0}"
      [ "$rails" -lt "$min_rails" ] || continue
      if [ "$CLUSTER_TOPOLOGY_CLASS" = roce-ring ] && [ "$rails" = 0 ]; then
        # The same words as RING_LOOP in scripts/topology_manifest.py.
        CLUSTER_TOPOLOGY_REFUSAL=cabling
        echo "topology: ${CLUSTER_NODE_HOSTNAMES[$ai]} and ${CLUSTER_NODE_HOSTNAMES[$bi]} are not cabled to each other: this recipe passes data around a closed loop of its nodes, each cabled to the next and the last to the first" >&2
      elif [ "$CLUSTER_TOPOLOGY_CLASS" = roce-ring ]; then
        CLUSTER_TOPOLOGY_REFUSAL=links
        echo "topology: ${CLUSTER_NODE_HOSTNAMES[$ai]} and ${CLUSTER_NODE_HOSTNAMES[$bi]} share $rails link$([ "$rails" = 1 ] || printf s) on their cable; this recipe needs $min_rails" >&2
      else
        CLUSTER_TOPOLOGY_REFUSAL=links
        echo "topology: ranks $a/$b expose $rails shared RoCE rail(s); the spec requires $min_rails" >&2
      fi
      return 1
    done
    select_cluster_profile_fabric "$required" || return 1
    return 0
  fi
  for ((a = 0; a < required; a++)); do
    ai="${SERVING_NODE_INDEXES[$a]:-$a}"
    [ -n "${CLUSTER_NODE_HCAS[$ai]:-}" ] || {
      echo "topology: rank $a has no active RDMA HCA" >&2
      return 1
    }
    for ((b = a + 1; b < required; b++)); do
      bi="${SERVING_NODE_INDEXES[$b]:-$b}"
      low="$ai" high="$bi"; if [ "$low" -gt "$high" ]; then low="$bi"; high="$ai"; fi
      rails="${CLUSTER_PAIR_RAILS["$low:$high"]:-0}"
      [ "$rails" -lt "$min_rails" ] || continue
      if [ "$CLUSTER_TOPOLOGY_CLASS" = roce-ring ] && [ "$rails" = 0 ]; then
        # The same words as RING_CABLING in scripts/topology_manifest.py.
        CLUSTER_TOPOLOGY_REFUSAL=cabling
        echo "topology: ${CLUSTER_NODE_HOSTNAMES[$ai]} and ${CLUSTER_NODE_HOSTNAMES[$bi]} are not cabled to each other: the cluster is a ring, and this recipe needs every one of its nodes cabled to the others" >&2
      elif [ "$CLUSTER_TOPOLOGY_CLASS" = roce-ring ]; then
        CLUSTER_TOPOLOGY_REFUSAL=links
        echo "topology: ${CLUSTER_NODE_HOSTNAMES[$ai]} and ${CLUSTER_NODE_HOSTNAMES[$bi]} share $rails link$([ "$rails" = 1 ] || printf s) on their cable; this recipe needs $min_rails" >&2
      else
        CLUSTER_TOPOLOGY_REFUSAL=links
        echo "topology: ranks $a/$b expose $rails shared RoCE rail(s); the spec requires $min_rails" >&2
      fi
      return 1
    done
  done
  select_cluster_profile_fabric "$required" || return 1
}

reload_cluster_topology() {
  CLUSTER_TOPOLOGY_LOADED=0
  load_cluster_topology
}

cluster_topology_summary() {
  load_cluster_topology || return 1
  printf '%s node%s confirmed' "$CLUSTER_TOPOLOGY_COUNT" \
    "$([ "$CLUSTER_TOPOLOGY_COUNT" = 1 ] || printf s)"
  if [ -n "$CLUSTER_TOPOLOGY_ID" ]; then
    printf ' · topology %s' "${CLUSTER_TOPOLOGY_ID:0:12}"
  fi
  printf '\n'
}
