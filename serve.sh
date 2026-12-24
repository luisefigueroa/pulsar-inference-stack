#!/usr/bin/env bash
# Launch one exact catalog or candidate spec on a selected confirmed node.
# Usage: serve.sh SPEC_ID [-d] [--spec-file FILE] [--node NODE_ID] [--dry-run]
# Multi-node specs use cluster/start-cluster.sh. Recipe variants belong in
# frozen candidate specs; deployment-only settings belong in the overlay.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

SCRIPT_NAME=serve
# shellcheck disable=SC1091
. "$REPO_DIR/scripts/lib.sh"

if [ "${1:-}" = "--list" ]; then
  for f in "${PULSAR_RELEASES_ROOT:-$REPO_DIR/releases}"/*.json; do
    [ -e "$f" ] || continue
    name=$(basename "$f" .json)
    [[ "$name" =~ ^[0-9a-f]{64}$ ]] || continue
    (
      load_conf "$name"
      printf "%s nodes=%s %s\n" "$name" "$NODES" "$MODEL"
    )
  done
  exit 0
fi

case "${1:-}" in -h|--help)
  echo 'usage: serve.sh SPEC_ID [-d] [--spec-file FILE] [--override-file FILE] [--memory-estimate-file FILE] [--memory-estimate-id ID] [--node NODE_ID] [--port N] [--replace] [--dry-run]'
  echo 'Use --list to inspect catalog specs. Explicit overrides produce a modified recipe.'
  exit 0 ;;
esac
MODEL_NAME="${1:?usage: serve.sh SPEC_ID [-d] [--spec-file FILE] [--node NODE_ID] [--dry-run]}"
shift
unset PULSAR_MEMORY_ESTIMATE_JSON
MEMORY_ESTIMATE_FILE="" MEMORY_ESTIMATE_FROZEN="" MEMORY_ESTIMATE_ID=""

DETACH="" SPEC_MODE=auto DRY_RUN=0 PORT_OVERRIDE="" NODE_SELECTOR="" REPLACE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --memory-estimate-file) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--memory-estimate-file requires a file" 2; MEMORY_ESTIMATE_FILE="$2"; shift ;;
    --memory-estimate-id) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--memory-estimate-id requires a digest" 2; MEMORY_ESTIMATE_ID="$2"; shift ;;
    --memory-estimate-frozen) [ "$#" -ge 2 ] && [ -n "$2" ] || die "internal memory estimate is missing" 2; MEMORY_ESTIMATE_FROZEN="$2"; shift ;;
    --accept-memory-warn) export PULSAR_ACCEPT_MEMORY_WARN=1 ;;
    --override-file) [ "$#" -ge 2 ] || die "--override-file requires a JSON file" 2; export PULSAR_OVERRIDE_FILE="$2"; shift ;;
    --spec-file) [ "$#" -ge 2 ] || die "--spec-file requires a file" 2; export PULSAR_SPEC_FILE="$2"; shift ;;
    -d) DETACH="-d" ;;
    --spec-decode) set_spec_decode_mode SPEC_MODE on ;;
    --no-spec-decode) set_spec_decode_mode SPEC_MODE off ;;
    --dry-run) DRY_RUN=1 ;;
    --replace) REPLACE=1 ;;
    --force) refuse_removed_force_flag ;;
    --weight-source|--weight-mode)
      refuse_removed_weight_mode_flag
      ;;
    --node)
      [ "$#" -ge 2 ] || die "--node requires a topology node id or hostname" 2
      NODE_SELECTOR="$2"
      shift
      ;;
    --port)
      [ "$#" -ge 2 ] || die "--port requires a value (1-65535)" 2
      PORT_OVERRIDE="$2"
      shift
      ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done

acquire_model_library_lifecycle_lock shared
load_conf "$MODEL_NAME"
if [ -n "$MEMORY_ESTIMATE_FILE$MEMORY_ESTIMATE_FROZEN$MEMORY_ESTIMATE_ID" ]; then
  select_memory_estimate "$MEMORY_ESTIMATE_FILE" "$MEMORY_ESTIMATE_FROZEN" "$MEMORY_ESTIMATE_ID"
fi
require_spec_launch_admission "$MODEL_NAME"
acquire_model_library_hot_lock shared
if [ -n "$PORT_OVERRIDE" ]; then
  case "$PORT_OVERRIDE" in
    *[!0-9]*|"") die "invalid --port '$PORT_OVERRIDE' (expected 1-65535)" 2 ;;
  esac
  [ "$PORT_OVERRIDE" -ge 1 ] && [ "$PORT_OVERRIDE" -le 65535 ] \
    || die "invalid --port '$PORT_OVERRIDE' (expected 1-65535)" 2
  PORT="$PORT_OVERRIDE"
fi
resolve_spec_decode "$SPEC_MODE"
SPEC_DECODE_STATE=$([ "$SPEC_DECODE_ENABLED" = 1 ] && printf on || printf off)


if [ "$NODES" != "1" ]; then
  echo "$MODEL_NAME is a ${NODES}-node config. Use: cluster/start-cluster.sh $MODEL_NAME" >&2
  exit 1
fi
resolve_single_node_placement "$NODE_SELECTOR" \
  || die "cannot resolve physical node placement '$NODE_SELECTOR'"

[ "$(model_source_kind)" = hf ] \
  || die "non-HF model specs are not servable (ADR 0006)"
LIBRARY_VIEW_HOME_NODE_ID=""
LIBRARY_VIEW_CONTENT_ID=""
# Prefer topology from placement when available
if [ -z "${CLUSTER_TOPOLOGY_ID:-}" ] && [ -n "${SINGLE_NODE_TOPOLOGY_ID:-}" ]; then
  CLUSTER_TOPOLOGY_ID="$SINGLE_NODE_TOPOLOGY_ID"
fi
load_cluster_topology >/dev/null 2>&1 && [ -n "${CLUSTER_TOPOLOGY_ID:-}" ] \
  || die "serving requires a confirmed topology manifest (one machine is fine): run ./pulsar topology setup"
resolve_library_hot_for_profile "$MODEL_NAME"
runtime_model="$LIBRARY_VIEW_CONTAINER_MODEL_PATH"
echo "library identity=$LIBRARY_VIEW_IDENTITY_STATUS revision=${LIBRARY_VIEW_REVISION:0:12} model_path=$runtime_model"

CONTAINER=$(container_name_for "$MODEL_NAME" 1)
PLAN_FILE=$(mktemp "${TMPDIR:-/tmp}/pulsar-launch-plan.XXXXXX")
# shellcheck disable=SC2064
trap 'rm -f "${PLAN_FILE:-}"' EXIT
LAUNCH_ACTION=start
[ "$REPLACE" != 1 ] || LAUNCH_ACTION=replace
write_launch_plan_file "$PLAN_FILE" "$([ "$DRY_RUN" = 1 ] && echo dry-run || echo "$LAUNCH_ACTION")"
CMD=()
load_docker_argv_from_plan "$PLAN_FILE" 0 CMD "$([ -n "$DETACH" ] && echo 1 || echo 0)"
_api_key="${VLLM_API_KEY:-${API_KEY:-}}"

if [ "$DRY_RUN" = "1" ]; then
  if [ "$SINGLE_NODE_REMOTE" = 1 ]; then
    remote_redacted=$(shell_join_q_redacted "${CMD[@]}")
    print_shell_command_redacted "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- \
      "$SINGLE_NODE_SSH_HOST" "$remote_redacted"
  else
    CMD[0]="$PULSAR_DOCKER"
    print_shell_command_redacted "${CMD[@]}"
  fi
  exit 0
fi

require_launch_image_check

# Starting is non-replacing by default. Inspect the exact target before the
# memory recheck, which a running service would fail; only an explicit
# --replace reaches the ownership-proven removal transaction.
existing_rc=0
if [ "$SINGLE_NODE_REMOTE" = 1 ]; then
  container_ownership_inspect_remote "$SINGLE_NODE_SSH_HOST" "$CONTAINER" >/dev/null \
    || existing_rc=$?
else
  container_ownership_inspect_local "$CONTAINER" >/dev/null || existing_rc=$?
fi
case "$existing_rc" in
  0)
    if [ "$REPLACE" != 1 ]; then
      START_BLOCKER_SPEC="$MODEL_NAME" start_blocker service_exists --node "${SINGLE_NODE_HOSTNAME:-}" \
        --node-id "${SINGLE_NODE_ID:-}" --detail "container $CONTAINER"
      die "service $CONTAINER already exists on $(single_node_display); inspect it, then pass --replace only with explicit replacement approval"
    fi
    ;;
  3) ;;
  *) die "cannot determine whether $CONTAINER already exists on $(single_node_display); refusing launch" ;;
esac
if [ "$REPLACE" = 1 ]; then
  if [ -n "${_PULSAR_SETTINGS_JSON:-}" ]; then
    host=""
    [ "$SINGLE_NODE_REMOTE" != 1 ] || host="$SINGLE_NODE_SSH_HOST"
    check_reviewed_replacement_ports "$host" "$PORT"
  fi
  stale_rc=0
  remove_stack_owned_single_at_resolved_node "$MODEL_NAME" || stale_rc=$?
  if [ "$stale_rc" -eq 2 ]; then
    error_line "refusing to replace $CONTAINER on $(single_node_display) — ownership or physical node identity is not proven"
    log "Inspect labels (${PULSAR_MANAGED_LABEL}/${PULSAR_CONF_LABEL}/${PULSAR_RANK_LABEL}/${PULSAR_NODE_ID_LABEL}) or remove manually if you intend to clobber it." >&2
    exit 1
  fi
  if [ "$stale_rc" -ne 0 ]; then
    error_line "failed while removing prior container $CONTAINER on $(single_node_display) (rc=$stale_rc)"
    exit 1
  fi
  # shellcheck disable=SC2034 # read by start_blocker and refuse_launch in lib.sh
  [ "$existing_rc" != 0 ] || LAUNCH_AFTER_REPLACE=1
fi

require_launch_memory_check
# Rebuild from immediately rechecked files.
write_launch_plan_file "$PLAN_FILE" "$LAUNCH_ACTION"
load_docker_argv_from_plan "$PLAN_FILE" 0 CMD "$([ -n "$DETACH" ] && echo 1 || echo 0)"

port_host=""
[ "$SINGLE_NODE_REMOTE" != 1 ] || port_host="$SINGLE_NODE_SSH_HOST"
port_rc=0
port_free "$PORT" ${port_host:+"$port_host"} || port_rc=$?
if [ "$port_rc" = 1 ]; then
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker port_in_use --node "${SINGLE_NODE_HOSTNAME:-}" \
    --node-id "${SINGLE_NODE_ID:-}" --busy-port "$PORT" --detail "port $PORT"
  refuse_launch "port $PORT is unavailable on $(single_node_display); refusing launch"
elif [ "$port_rc" != 0 ]; then
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker port_check_failed --node "${SINGLE_NODE_HOSTNAME:-}" \
    --node-id "${SINGLE_NODE_ID:-}" --detail "port $PORT"
  refuse_launch "port $PORT could not be checked on $(single_node_display); refusing launch"
fi

log "$MODEL_NAME ($MODEL) on $(single_node_display), port $PORT, image $IMAGE container=$CONTAINER"
log "recipe is fixed by the selected spec"
[ -n "${NOTES:-}" ] && log "notes: $NOTES"
if [ -n "$_api_key" ]; then
  log "API key auth enabled (VLLM_API_KEY/API_KEY)"
else
  log "API open (no VLLM_API_KEY) — lab network only"
fi
# Hold the locks until the container exists; its references protect its files
# afterwards, so they are released before anyone waits for health.
persist_launch_plan_file "$PLAN_FILE"
SERVICE_ID=$(launch_plan_service_id "$PLAN_FILE")
launch_rc=0
if [ "$SINGLE_NODE_REMOTE" = 1 ]; then
  remote_cmd=$(shell_join_q "${CMD[@]}")
  ssh_management_command "$SINGLE_NODE_SSH_HOST" || exit $?
  CMD=("${SSH_NODE_COMMAND[@]}" "$remote_cmd")
else
  CMD[0]="$PULSAR_DOCKER"
fi
if [[ -n $DETACH && -n ${_PULSAR_START_IDS_OUT:-} ]]; then
  raw_id=$("${CMD[@]}") || launch_rc=$?
  [ -z "$raw_id" ] || printf '%s\n' "$raw_id"
  [ "$launch_rc" != 0 ] || record_started_containers "$raw_id"
else
  "${CMD[@]}" || launch_rc=$?
fi
if [ "$launch_rc" != 0 ]; then
  # In the foreground docker run returns when the container stops: pass it on.
  [ -n "$DETACH" ] || exit "$launch_rc"
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker container_start_failed --node "${SINGLE_NODE_HOSTNAME:-}" \
    --node-id "${SINGLE_NODE_ID:-}" --service-id "$SERVICE_ID" --detail "docker run exit $launch_rc"
  refuse_launch "docker run failed on $(single_node_display)"
fi
release_model_library_locks
