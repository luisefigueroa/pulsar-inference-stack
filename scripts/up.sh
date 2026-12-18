#!/usr/bin/env bash
# Orchestrate checks then launch serve.sh or start-cluster.sh.
#   pulsar start SPEC_ID [--spec-file FILE] [--node NODE]
#                [--dry-run] [--yes] [--verbose]
set -euo pipefail
SCRIPT_NAME=up
PLACEMENT_NODES=""
# Capture the MCP preview restriction before lib.sh loads the user's .env.
readonly _pulsar_mcp_start_preview="${PULSAR_MCP_START_PREVIEW:-0}"
# shellcheck disable=SC1091
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

up_usage() {
  python3 "$REPO_DIR/scripts/terminal_format.py" <<'HELP'
usage: pulsar start SPEC_ID [options]

  --spec-file FILE       Use an explicit workbench candidate
  --settings-file FILE   Review one launch with typed settings and --dry-run
  --settings-id ID       Require this review for Start with --settings-file
  --override-file FILE   Legacy recipe changes. Cannot be combined with launch settings
  --memory-estimate-file FILE  Explicit estimate of resident weights for this spec
  --memory-estimate-id ID      Require the previously reviewed estimate digest
  --dry-run             Check prerequisites without launching
  --verbose             Show full diagnostic output
  --node NODE           Select a confirmed node, by hostname or node ID, for a one-node spec
  --placement-nodes LIST  Saved nodes for a multi-node spec, in role order; the first runs the API. They must be cabled as the spec needs
  --accept-memory-warn  Explicitly accept a memory warning
  --pull-image          Permit staging the pinned image when missing
  --replace             Permit stopping an existing exact-name service
  --yes                 Deprecated; start asks no confirmation and --yes never implies the above
  --skip-preflight      Use when the cluster preflight was run separately

Model-file verification cannot be skipped. Overrides create a distinct effective
spec without changing the selected catalog entry or inheriting its measurements.
Explicit memory estimates are admission guidance; see docs/MEMORY_ESTIMATES.md.
Flare requires prepared files, staged images and prior site configuration.
It uses the saved four-node ring. See docs/CONTRACT.md for the Flare prototype.
HELP
}
case "${1:-}" in -h|--help) up_usage; exit 0 ;; esac

NAME="${1:-}"
unset PULSAR_OVERRIDE_FILE PULSAR_EFFECTIVE_SPEC_ID _PULSAR_MODE_REVIEW
unset PULSAR_MEMORY_ESTIMATE_JSON _PULSAR_SETTINGS_JSON _PULSAR_SETTINGS_ID _PULSAR_SETTINGS_PROFILE
SETTINGS_FILE="" SETTINGS_ID=""
[ -n "$NAME" ] || usage_die "usage: pulsar start SPEC_ID [options]; see ./pulsar start --help"
shift

SPEC_MODE=auto SKIP_PF=0 SKIP_W=0 ACCEPT_MEM=0 PULL_IMG=0 REPLACE=0
DRY=0 VERBOSE=0 NODE_SELECTOR=""
MEMORY_ESTIMATE_FILE="" MEMORY_ESTIMATE_ID=""
while [ $# -gt 0 ]; do
  case "$1" in
    --placement-nodes) [ -n "${2:-}" ] || usage_die "--placement-nodes requires an ordered node list"; PLACEMENT_NODES="$2"; shift ;;
    --settings-file) [[ -z $SETTINGS_FILE && -n ${2:-} && $2 != --* ]] || usage_die "supply one --settings-file FILE"; SETTINGS_FILE=$2; shift ;;
    --settings-id) [[ -z $SETTINGS_ID && ${2:-} =~ ^[0-9a-f]{64}$ ]] || usage_die "supply one --settings-id digest"; SETTINGS_ID=$2; shift ;;
    --override-file) [ -n "${2:-}" ] || usage_die "--override-file requires a JSON file"; export PULSAR_OVERRIDE_FILE="$2"; shift ;;
    --spec-file) [ "$#" -ge 2 ] || usage_die "--spec-file requires a file"; export PULSAR_SPEC_FILE="$2"; shift ;;
    --memory-estimate-file) [ "$#" -ge 2 ] && [ -n "$2" ] || usage_die "--memory-estimate-file requires a file"; MEMORY_ESTIMATE_FILE="$2"; shift ;;
    --memory-estimate-id) [ "$#" -ge 2 ] && [ -n "$2" ] || usage_die "--memory-estimate-id requires a digest"; MEMORY_ESTIMATE_ID="$2"; shift ;;
    --spec-decode) set_spec_decode_mode SPEC_MODE on ;;
    --no-spec-decode) set_spec_decode_mode SPEC_MODE off ;;
    --force) refuse_removed_force_flag ;;
    --skip-preflight) SKIP_PF=1 ;;
    --skip-weights-check) usage_die "model-file verification cannot be skipped" ;;
    --accept-memory-warn) ACCEPT_MEM=1 ;;
    --pull-image) PULL_IMG=1 ;;
    --replace) REPLACE=1 ;;
    --weight-source|--weight-mode)
      refuse_removed_weight_mode_flag
      ;;
    --node)
      [ "$#" -ge 2 ] || usage_die "--node requires a topology node id or hostname"
      NODE_SELECTOR="$2"
      shift
      ;;
    --dry-run) DRY=1 ;;
    --yes|-y)
      # Accepted until CLI contract 2; --replace, --pull-image and --accept-memory-warn grant start's permissions.
      warn "pulsar start --yes is deprecated: start asks no confirmation; --replace, --pull-image and --accept-memory-warn grant its permissions. It is removed in CLI contract 2." ;;
    --verbose|-v) VERBOSE=1; export PULSAR_VERBOSE=1 ;;
    -h|--help)
      up_usage
      exit 0
      ;;
    *) usage_die "unknown argument: $1" ;;
  esac
  shift
done
if [ -n "$SETTINGS_FILE" ]; then
  [ -z "${PULSAR_OVERRIDE_FILE:-}" ] || usage_die "choose --settings-file or --override-file"
  [[ $DRY = 1 || -n $SETTINGS_ID ]] || usage_die "preview --settings-file with --dry-run first, then supply --settings-id"
  _PULSAR_SETTINGS_JSON=$(python3 -m scripts.launch_review freeze "$SETTINGS_FILE") || usage_die "cannot read --settings-file"
  export _PULSAR_SETTINGS_JSON
  export _PULSAR_SETTINGS_ID="$SETTINGS_ID" START_BLOCKER_SETTINGS_FILE="$SETTINGS_FILE"
elif [ -n "$SETTINGS_ID" ]; then
  usage_die "--settings-id requires --settings-file"
fi
if [ "$DRY" = 1 ] && [ "$_pulsar_mcp_start_preview" = 1 ]; then
  # The command can report its plan, but must not export it to a configured path.
  unset PULSAR_LAUNCH_PLAN_OUT
fi
# The launchers receive only the frozen estimate; suggestions they record keep
# the operator's own estimate arguments.
export START_BLOCKER_MEMORY_ESTIMATE_FILE="$MEMORY_ESTIMATE_FILE" START_BLOCKER_MEMORY_ESTIMATE_ID="$MEMORY_ESTIMATE_ID"

# Ctrl-C or a stop signal says what this start left and removes nothing:
# removing a service is stop's job, which takes the lock, probes every rank and
# confirms absence. START_PHASE says how far start got, from the first lock
# wait on; a multi-node launch reports its own phases from cluster/start-cluster.sh.
START_PHASE=checks
HEALTH_INTERRUPT_HANDLER=start_interrupted
HEALTH_WAIT_STARTING=0 HEALTH_WAIT_SIGNAL="" HEALTH_WAIT_RESULT="" HEALTH_WAIT_PID=""
start_interrupted() {
  if [ "${HEALTH_WAIT_STARTING:-0}" = 1 ]; then HEALTH_WAIT_SIGNAL=$1; return; fi
  local detail=""
  trap - INT TERM HUP
  if [ -n "${HEALTH_WAIT_RESULT:-}" ]; then cancel_health_wait; fi
  load_progress_end
  case "$START_PHASE" in
    checks) printf 'Interrupted before launch; nothing was started.\n' >&2 || true ;;
    creating) detail="while its container was being created; the container may exist" ;;
    loading) detail="while the service was loading; it keeps loading" ;;
    testing) detail="during the test completion; the service is running and passed its health check" ;;
  esac
  if [ -n "$detail" ]; then
    # With --replace, the launcher removed the existing service before launching.
    local -a noted=()
    if [ "$REPLACE" = 1 ] && [ "${#existing_hosts[@]}" -gt 0 ]; then
      if [ "$START_PHASE" = creating ]; then
        noted=(--note "Start was replacing the previous service, which may already be removed. To remove what remains: {stop}")
      else
        LAUNCH_AFTER_REPLACE=1
      fi
    fi
    blocked start_interrupted --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "${SERVICE_ID:-}" \
      --detail "$detail" ${noted[@]+"${noted[@]}"} || true
  fi
  exit $((128 + $1))
}
trap 'start_interrupted 2' INT
trap 'start_interrupted 15' TERM
trap 'start_interrupted 1' HUP

acquire_model_library_lifecycle_lock shared
SERVING_ENGINE=vllm
load_conf "$NAME"
if [ "$SERVING_ENGINE" = flare ]; then
  [[ "$REPLACE$PULL_IMG$ACCEPT_MEM$SKIP_PF" = 0000 && -z "$MEMORY_ESTIMATE_FILE$MEMORY_ESTIMATE_ID" ]] \
    || usage_die "Flare needs staged images and a separate stop. Its host and memory checks cannot be overridden."
fi
[ "$NODES" != 1 ] || [ -z "$PLACEMENT_NODES" ] || usage_die "--placement-nodes requires a multi-node spec; use --node"
if [ -n "$MEMORY_ESTIMATE_FILE$MEMORY_ESTIMATE_ID" ]; then
  select_memory_estimate "$MEMORY_ESTIMATE_FILE" "" "$MEMORY_ESTIMATE_ID"
fi
if [ "${CONF_SOURCE:-conf}" = spec ] && [ "$SPEC_MODE" != auto ]; then
  usage_die "selected spec $NAME: --spec-decode/--no-spec-decode are refused (the identity is fixed)"
fi
if [ "$DRY" = 1 ]; then
  require_spec_launch_admission "$NAME" dry-run
else
  require_spec_launch_admission "$NAME"
fi
NODE_SELECTOR=$(spec_overlay_node_selector "$NODE_SELECTOR")
acquire_model_library_hot_lock shared
PLACEMENT_ARGS=()
SERVICE_API_BASE="http://127.0.0.1:$PORT"
if [ "$NODES" -eq 1 ]; then
  if ! resolve_single_node_placement "$NODE_SELECTOR"; then
    # Without a confirmed topology no node can be selected: report the topology.
    if ! require_cluster_nodes 1 >/dev/null 2>&1; then
      START_BLOCKER_PLACEMENT="" start_blocker topology_incomplete --detail "needs 1, confirmed ${CLUSTER_TOPOLOGY_COUNT:-0}"
      die "start is blocked by 1 blocker(s) above; nothing was launched"
    fi
    die "--node '$NODE_SELECTOR' does not select exactly one confirmed node; use a hostname or node ID from ./pulsar topology show"
  fi
  PLACEMENT_SELECTOR="${SINGLE_NODE_ID:-$SINGLE_NODE_KEY}"
  PLACEMENT_ARGS=(--node "$PLACEMENT_SELECTOR")
  # Suggested commands name the node by hostname, which --node also accepts.
  # Exported so serve.sh, which records service_exists, names the node too.
  export START_BLOCKER_PLACEMENT="--node ${SINGLE_NODE_HOSTNAME:-$PLACEMENT_SELECTOR}"
  SERVICE_API_BASE=$(single_node_api_base_url "$PORT")
else
  # Whether the named nodes are cabled as the spec needs is the fabric check
  # below, reported with the others.
  resolve_serving_placement "$NODE_SELECTOR" "$PLACEMENT_NODES" defer-fabric \
    || die "confirmed serving placement is unavailable"
  [ -z "$PLACEMENT_NODES" ] || PLACEMENT_ARGS=(--placement-nodes "$PLACEMENT_NODES")
  # The API runs on the first node: its own address, the loopback address only
  # when it is this machine (saved position 0).
  FIRST_INDEX="${SERVING_NODE_INDEXES[0]}"
  if [ "$FIRST_INDEX" != 0 ] || [ "$SERVING_ENGINE" = flare ]; then
    SERVICE_API_BASE="http://$(url_host "${CLUSTER_NODE_CONTROL_IPS[$FIRST_INDEX]}"):$PORT"
  fi
  OFF_DEFAULT_ORDER=0
  for ((slot=0;slot<NODES;slot++)); do [ "${SERVING_NODE_INDEXES[$slot]}" = "$slot" ] || OFF_DEFAULT_ORDER=1; done
  if [ "$REPLACE" = 1 ] && [ "$OFF_DEFAULT_ORDER" = 1 ]; then
    usage_die "--replace replaces a service on the default node order only. To start this spec on $PLACEMENT_NODES, stop its service first (./pulsar stop $(spec_reference "$NAME")), then start it without --replace"
  fi
  # Off the default order, scripts/start_placement.py alone decides whether an
  # ordinary Start runs this recipe there; a refusal comes before any probe.
  if [ "$DRY" != 1 ] && [ "$OFF_DEFAULT_ORDER" = 1 ]; then
    placement_refusal=$(python3 "$REPO_DIR/scripts/start_placement.py" check --topology "$CLUSTER_TOPOLOGY_FILE" \
      --spec "$CONF_PATH" "${SERVING_NODE_IDS[@]}") \
      || usage_die "start does not run this recipe on $PLACEMENT_NODES: ${placement_refusal:-the placement could not be judged}"
  fi
fi
if [ -n "$SETTINGS_FILE" ]; then
  review_nodes=()
  if [ "$NODES" = 1 ]; then review_nodes=("$SINGLE_NODE_ID")
  else review_nodes=("${SERVING_NODE_IDS[@]}"); fi
  _PULSAR_SETTINGS_ID=$(python3 -m scripts.launch_review bind "$CONF_PATH" "$CLUSTER_TOPOLOGY_ID" \
    "$PORT" "$SERVED_NAME" "${FLARE_RENDEZVOUS_PORT:-${MASTER_PORT:-29500}}" "${review_nodes[@]}") || die "launch settings review failed"
  export _PULSAR_SETTINGS_ID
fi
resolve_spec_decode "$SPEC_MODE"
SPEC_REVIEW_CELL="${SPEC_REVIEW_STATUS:-not specified}"
export QUIET=1
if [ "$VERBOSE" = 1 ]; then export QUIET=0 PULSAR_VERBOSE=1; fi
# The check scripts leave the next step to start's own blocker lines.
export PULSAR_RUN_BY_START=1

echo "┌─ up  $NAME"
if [ "${CONF_SOURCE:-conf}" = spec ]; then
  echo "│  source=spec $CONF_NAME"
  echo "│  overlay=${OVERLAY_SOURCE:-?}"
fi
echo "│  nodes=$NODES  served=$SERVED_NAME  port=$PORT"
echo "│  model files=home and prepared copies"
if [ "$NODES" -eq 1 ]; then
  echo "│  placement=$(single_node_display)"
fi
if [ "${PULSAR_EFFECTIVE_SPEC_ID:-$NAME}" != "$NAME" ]; then
  echo "│  Modified recipe: ${PULSAR_EFFECTIVE_SPEC_ID}"
  if [ -n "${_PULSAR_MODE_REVIEW:-}" ]; then
    echo "│  Speculative decoding off · paired review ${_PULSAR_MODE_REVIEW:0:12}"
  fi
  echo "│  Selected spec: $NAME; its measurements are reference only"
else
  echo "│  recipe=exact selected spec"
fi
echo "│  spec-review=$SPEC_REVIEW_CELL (display-only)"
[ "$DRY" = 1 ] && echo "│  mode=DRY-RUN (checks only)"
echo "├─ checks"

# start_check OUTCOME ID MESSAGE [--node NODE] — records one check for start
# --json and the menu's checklist (scripts/start_checks.py), beside the human
# line printed as before. Recording never changes what start does.
start_check() {
  [ -n "${PULSAR_START_CHECKS_FILE:-}" ] || return 0
  python3 "$REPO_DIR/scripts/start_checks.py" record "$@" || warn "the $2 check could not be recorded for start --json"
}
# The checks this start expects; any a blocker keeps it from running are not_run.
if [ -n "${PULSAR_START_CHECKS_FILE:-}" ]; then
  expected_checks=(spec-review recipe topology)
  [ "$NODES" -le 1 ] || expected_checks+=(fabric)
  expected_checks+=(image service model-files memory port)
  [ "$NODES" -le 1 ] || expected_checks+=(preflight)
  python3 "$REPO_DIR/scripts/start_checks.py" expect "${expected_checks[@]}" plan \
    || warn "the start checks could not be recorded for start --json"
fi

echo "INFO  spec-review $SPEC_REVIEW_CELL (display-only)"
start_check info spec-review "$SPEC_REVIEW_CELL (display-only)"
echo "PASS  recipe    exact spec contract parsed"
start_check pass recipe "exact spec contract parsed"

# Every independent check runs before start reports. Each failure is one
# recorded blocker; blockers that leave nodes unobservable end the checks.
BLOCKER_COUNT=0
blocked() {
  BLOCKER_COUNT=$((BLOCKER_COUNT + 1))
  start_blocker "$@"
}
stop_if_blocked() {
  [ "$BLOCKER_COUNT" -eq 0 ] \
    || die "start is blocked by $BLOCKER_COUNT blocker(s) above; nothing was launched"
}

# Suggested start commands repeat the operator's own flags, so following one
# keeps a dry run dry and keeps permissions already granted.
start_flags=()
[ "$DRY" != 1 ] || start_flags+=(--dry-run)
[ "$PULL_IMG" != 1 ] || start_flags+=(--pull-image)
[ "$ACCEPT_MEM" != 1 ] || start_flags+=(--accept-memory-warn)
[ "$REPLACE" != 1 ] || start_flags+=(--replace)
[ "$VERBOSE" != 1 ] || start_flags+=(--verbose)
[ "$SKIP_PF" != 1 ] || start_flags+=(--skip-preflight)
export START_BLOCKER_START_FLAGS="${start_flags[*]:-}"

# Suggested follow-up commands name the node by hostname and a catalog spec by
# its 12-character prefix when that prefix is unique; a candidate keeps its full ID.
SUGGEST_SPEC="$NAME"
if [ -z "${PULSAR_SPEC_FILE:-}" ] && [ -f "$REPO_DIR/releases/$NAME.json" ]; then
  shopt -s nullglob; prefix_matches=("$REPO_DIR/releases/${NAME:0:12}"*.json); shopt -u nullglob
  [ "${#prefix_matches[@]}" -ne 1 ] || SUGGEST_SPEC="${NAME:0:12}"
fi

# check_error FILE — the last "error:" line a check script printed, for a detail.
check_error() {
  sed -nE 's/^(\[[^]]+\] )?error: //p' "$1" 2>/dev/null | tail -n1
}

# image_ranks STATE... — "rank<TAB>hostname<TAB>node_id" for image-check ranks in STATE.
image_ranks() {
  local rank index
  while IFS=$'\t' read -r rank index; do
    printf '%s\t%s\t%s\n' "$rank" "$(human_node_name "$index")" "${CLUSTER_NODE_IDS[$index]:-}"
  done < <(printf '%s' "$img_json" | python3 -c '
import json,sys
for row in (json.load(sys.stdin).get("ranks") or []):
    if row.get("state") in sys.argv[1:]: print(row["rank"], row["topology_index"], sep="\t")
' "$@" 2>/dev/null)
}

# --- topology: every spec; the later checks need the confirmed nodes ---
if ! require_cluster_nodes "$NODES" >/dev/null 2>&1; then
  status_line "FAIL  topology  spec needs $NODES confirmed node(s); confirmed ${CLUSTER_TOPOLOGY_COUNT:-0}"
  start_check fail topology "spec needs $NODES confirmed node(s); confirmed ${CLUSTER_TOPOLOGY_COUNT:-0}"
  blocked topology_incomplete --detail "needs $NODES, confirmed ${CLUSTER_TOPOLOGY_COUNT:-0}"
  stop_if_blocked
fi
# Recorded and shown before the fabric check, in check order, so a fabric blocker leaves it passed.
start_check pass topology "spec needs $NODES node(s); confirmed $CLUSTER_TOPOLOGY_COUNT"
echo "PASS  topology  spec needs $NODES node(s)  confirmed=$CLUSTER_TOPOLOGY_COUNT  id=${CLUSTER_TOPOLOGY_ID:0:12}"
if [ "$NODES" -gt 1 ]; then
  fabric_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-fabric.XXXXXX")
  if ! require_profile_topology "$NODES" "$TOPOLOGY_CLASS" "$MIN_RAILS_PER_PAIR" 2>"$fabric_err"; then
    fabric_reason=$(sed -n 's/^topology: //p' "$fabric_err" | tail -n1)
    rm -f "$fabric_err"
    status_line "FAIL  fabric    ${fabric_reason:-the confirmed fabric does not meet this spec}"
    start_check fail fabric "${fabric_reason:-the confirmed fabric does not meet this spec}"
    if [ "${CLUSTER_TOPOLOGY_REFUSAL:-}" = cabling ]; then
      # No command changes the cabling, so the record names none.
      if [ "$TOPOLOGY_CLASS" = roce-ring ] && [ "$NODES" -gt 2 ] && [ "$NODES" -lt "$CLUSTER_TOPOLOGY_COUNT" ]; then
        # A recipe that passes data around a loop closes it only on the whole ring.
        cabling_note="On this ring no $NODES machines form a closed loop of cables; only all $CLUSTER_TOPOLOGY_COUNT do, in cable order."
      elif [ "$TOPOLOGY_CLASS" = roce-ring ] && [ "$NODES" -gt 2 ]; then
        cabling_note="Serve it on the ring's machines in cable order, the default order."
      elif [ "$NODES" = 2 ]; then
        cabling_note="Choose two machines that are neighbours on the ring, which share a cable."
      else
        cabling_note="On this cluster no $NODES machines are all cabled to each other."
      fi
      blocked fabric_incomplete --detail "$fabric_reason" --no-command --note "$cabling_note"
    else
      blocked fabric_incomplete --detail "${fabric_reason:-run ./pulsar topology check for details}"
    fi
    stop_if_blocked
  fi
  rm -f "$fabric_err"
  start_check pass fabric "the confirmed fabric meets this spec"
  # Judged from the saved links; preflight pings them before a launch.
  echo "PASS  fabric    the confirmed fabric meets this spec"
fi

# --- one service per spec: the saved records, read here, never by probing ---
# A multi-node spec recorded on other nodes (or in another order, or under an
# earlier saved cluster) is another service of it; Start never runs a second.
# A guarded spec reaches here only as a guarded run's prerequisite dry run;
# guarded trials keep their own lifecycle and records, so none is read here.
if [ "$NODES" -gt 1 ] && [ "${SPEC_GUARDED:-0}" = 0 ]; then
  elsewhere_args=()
  for node in "${SERVING_NODE_IDS[@]}"; do elsewhere_args+=(--node-id "$node"); done
  elsewhere_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-elsewhere.XXXXXX")
  if ! elsewhere=$(python3 "$REPO_DIR/scripts/service_state.py" elsewhere --state-root "$PULSAR_MODEL_LIBRARY_DIR" \
      --selected-spec-id "$NAME" --topology-id "$CLUSTER_TOPOLOGY_ID" "${elsewhere_args[@]}" 2>"$elsewhere_err"); then
    # The reader's own reason goes into the blocker's detail.
    elsewhere_reason=$(sed -n 's/^error: //p' "$elsewhere_err" | tail -n1)
    rm -f "$elsewhere_err"
    start_check fail service "the saved service records cannot be read${elsewhere_reason:+: $elsewhere_reason}"
    blocked service_recorded_elsewhere --detail "the saved service records cannot be read${elsewhere_reason:+: $elsewhere_reason}"
    stop_if_blocked
  fi
  rm -f "$elsewhere_err"
  if [ -n "$elsewhere" ]; then
    while IFS= read -r hosts; do
      start_check fail service "a service of this spec is recorded on $hosts"
      blocked service_recorded_elsewhere --detail "on $hosts"
    done <<<"$elsewhere"
    stop_if_blocked
  fi
fi
# A new home goes on the start placement (one node) or on rank 0.
if [ "$NODES" -eq 1 ]; then
  START_BLOCKER_HOME_NODE="${SINGLE_NODE_HOSTNAME:-}"
else
  START_BLOCKER_HOME_NODE="$(human_node_name "${SERVING_NODE_INDEXES[0]:-0}")"
fi
export START_BLOCKER_HOME_NODE

# --- image ---
# With --pull-image a missing image is staged only after every other check
# passes, so a start that is blocked anyway changes nothing.
IMAGE_SYNC=""
# Each check's stderr is kept in a file for the blocker detail and shown after
# the check ends.
img_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-image.XXXXXX")
set +e
if [ "$VERBOSE" = 1 ]; then
  "$REPO_DIR/scripts/check-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" 2>"$img_err"
  img_rc=$?
else
  img_line=$(QUIET=1 "$REPO_DIR/scripts/check-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" 2>"$img_err")
  img_rc=$?
  [ -z "$img_line" ] || echo "$img_line"
fi
cat "$img_err" >&2
img_json=$(QUIET=0 "$REPO_DIR/scripts/check-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" --json 2>/dev/null)
set -e
img_state=$(printf '%s' "$img_json" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("state",""))' 2>/dev/null || true)
# The check's own line, without its styling or PASS/FAIL tag, is the recorded message.
img_message=$(printf '%s' "${img_line:-}" | python3 -c '
import re,sys
text=re.sub(r"\x1b\[[0-9;]*[A-Za-z]","",sys.stdin.read())
print(" ".join(re.sub(r"^(PASS|FAIL|INFO|WARN) +image +","",text).split()))')
if [ "$img_rc" = 0 ]; then
  start_check pass image "${img_message:-pinned image verified on every serving rank}"
elif [ "$SERVING_ENGINE" = flare ]; then
  start_check fail image "the pinned Flare image must be present on every node"
  blocked image_check_failed --detail "Check the four references with pulsar flare check --spec SPEC before reviewing image staging."
  stop_if_blocked
else
  if [ -z "$img_state" ]; then
    # No report: the check itself failed, which says nothing about the image.
    img_detail=$(check_error "$img_err")
    start_check fail image "the image check could not complete: ${img_detail:-exit $img_rc}"
    blocked image_check_failed --detail "${img_detail:-exit $img_rc}"
  else
    # other-name: the pinned content under another repository name still lacks the pinned reference.
    missing_on=$(image_ranks missing other-name | cut -f2 | paste -sd, - | sed 's/,/, /g')
    case "$img_state" in
      need-topology)
        start_check fail image "the image check found fewer confirmed nodes than the spec needs"
        blocked topology_incomplete --detail "the image check found fewer confirmed nodes than the spec needs"
        stop_if_blocked
        ;;
      worker-unreachable|rank-unreachable|target-unreachable|worker-docker-error|rank-docker-error|head-docker-error|target-docker-error)
        # Name every affected node; later checks need every node observable.
        start_check fail image "${img_message:-image check state $img_state}"
        while IFS=$'\t' read -r rank host node_id; do
          blocked node_unreachable --node "$host" --node-id "$node_id" --rank "$rank"
        done < <(image_ranks unreachable)
        while IFS=$'\t' read -r rank host node_id; do
          blocked docker_unavailable --node "$host" --node-id "$node_id" --rank "$rank"
        done < <(image_ranks docker-error)
        [ "$BLOCKER_COUNT" -gt 0 ] || blocked docker_unavailable --detail "image check state $img_state"
        # Ranks already known to lack the image are reported now, not after repair.
        if [ -n "$missing_on" ] && [ "$PULL_IMG" != 1 ]; then
          blocked image_missing --detail "$IMAGE on $missing_on"
        elif [ -n "$missing_on" ]; then
          echo "INFO  image     missing on $missing_on; --pull-image stages it once the other blockers are resolved"
        fi
        stop_if_blocked
        ;;
      missing-on-worker|missing-on-rank|missing-on-head|missing-on-target|missing-both)
        if [ "$PULL_IMG" != 1 ]; then
          start_check fail image "${img_message:-the pinned image is missing${missing_on:+ on $missing_on}}"
          stage_note=()
          if [ -n "$(image_ranks missing)" ] && controller_holds_pinned_image; then
            # A copy from this machine, previewed first, on the same nodes.
            stage_args=("$SUGGEST_SPEC")
            [ -z "${PULSAR_SPEC_FILE:-}" ] || stage_args+=(--spec-file "$PULSAR_SPEC_FILE")
            if [ "$NODES" -eq 1 ]; then
              stage_args+=(--node "${SINGLE_NODE_HOSTNAME:-$PLACEMENT_SELECTOR}")
            else
              stage_args+=(${PLACEMENT_ARGS[@]+"${PLACEMENT_ARGS[@]}"})
            fi
            stage_note=(--note "This machine holds the pinned image, so it can also be copied from here: ./pulsar image stage $(python3 -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' "${stage_args[@]}") --plan, then the same command with --yes instead of --plan.")
          fi
          blocked image_missing --detail "$IMAGE${missing_on:+ on $missing_on}" ${stage_note[@]+"${stage_note[@]}"}
        elif [ "$DRY" = 1 ]; then
          # Which staging --pull-image would run: decided as the staging below decides it.
          if controller_holds_pinned_image; then
            would_stage="--pull-image would copy it from this machine; a registry call adds only the pinned name where the copy does not keep it"
          else
            would_stage="--pull-image would pull it from its registry on each of those nodes, because this machine does not hold it"
          fi
          echo "INFO  image     missing${missing_on:+ on $missing_on}; $would_stage"
          start_check info image "missing${missing_on:+ on $missing_on}; $would_stage"
        else
          start_check info image "missing${missing_on:+ on $missing_on}; --pull-image stages it after the other checks"
          IMAGE_SYNC="$img_state"
        fi
        ;;
      *)
        start_check fail image "image check state $img_state"
        blocked image_check_failed --detail "image check state $img_state"
        ;;
    esac
  fi
fi
rm -f "$img_err"

# A menu switch must compare the same ports even when an existing
# container prevents the dry run from reaching the normal port check.
check_start_ports() {
  local -a port_rows
  local ports_busy head_index row index checked_port port_host port_rc ports
  local deferred=""
  port_rows=() ports_busy=0
  if [ "$NODES" -eq 1 ]; then
    port_rows=("${SINGLE_NODE_INDEX:-0}:$PORT")
  else
    head_index="${SERVING_NODE_INDEXES[0]:-0}"
    port_rows=("$head_index:$PORT" "$head_index:${FLARE_RENDEZVOUS_PORT:-${MASTER_PORT:-29500}}")
  fi
  for row in "${port_rows[@]}"; do
    index="${row%%:*}" checked_port="${row#*:}" port_host="" port_rc=0
    if [ "$index" -gt 0 ]; then port_host="${CLUSTER_NODE_SSH_HOSTS[$index]}"; fi
    port_free "$checked_port" ${port_host:+"$port_host"} || port_rc=$?
    [ "$port_rc" != 0 ] || continue
    if [[ $port_rc = 1 && $REPLACING = 1 && -n $SETTINGS_FILE ]] &&
        reviewed_replacement_uses_port "$port_host" "$checked_port"; then
      deferred="${deferred:+$deferred, }$checked_port"
      continue
    fi
    ports_busy=1
    if [ "$port_rc" = 1 ]; then
      status_line "FAIL  port      $checked_port is in use on $(human_node_name "$index")"
      start_check fail port "$checked_port is in use" --node "$(human_node_name "$index")"
      blocked port_in_use --node "$(human_node_name "$index")" --node-id "${CLUSTER_NODE_IDS[$index]:-}" \
        --busy-port "$checked_port" --detail "port $checked_port"
    else
      # Unknown is not in use: the node did not answer the check.
      status_line "FAIL  port      $checked_port could not be checked on $(human_node_name "$index")"
      start_check fail port "$checked_port could not be checked" --node "$(human_node_name "$index")"
      blocked port_check_failed --node "$(human_node_name "$index")" --node-id "${CLUSTER_NODE_IDS[$index]:-}" \
        --detail "port $checked_port"
    fi
  done
  if [ -n "$deferred" ]; then
    echo "INFO  port      recheck $deferred after removing the recorded service"
    start_check info port "recheck $deferred after removing the recorded service" --deferred
  elif [ "$ports_busy" = 0 ]; then
    ports=$(printf '%s, ' "${port_rows[@]##*:}")
    start_check pass port "${ports%, } free on $(human_node_name "${port_rows[0]%%:*}")"
  fi
}

# --- existing service: before memory and port, which a running service distorts ---
CONTAINER=$(container_name_for "$NAME" "$NODES")
REPLACING=0
existing_hosts=() existing_ids=() uninspectable=()
for ((rank = 0; rank < NODES; rank++)); do
  probe_rc=0
  if [ "$NODES" -eq 1 ]; then
    index="${SINGLE_NODE_INDEX:-0}"
    if [ "${SINGLE_NODE_REMOTE:-0}" = 1 ]; then
      container_ownership_inspect_remote "$SINGLE_NODE_SSH_HOST" "$CONTAINER" >/dev/null || probe_rc=$?
    else
      container_ownership_inspect_local "$CONTAINER" >/dev/null || probe_rc=$?
    fi
  else
    index="${SERVING_NODE_INDEXES[$rank]:-$rank}"
    if [ "$index" -gt 0 ]; then
      container_ownership_inspect_remote "${CLUSTER_NODE_SSH_HOSTS[$index]}" "$CONTAINER" >/dev/null || probe_rc=$?
    else
      container_ownership_inspect_local "$CONTAINER" >/dev/null || probe_rc=$?
    fi
  fi
  case "$probe_rc" in
    0) existing_hosts+=("$(human_node_name "$index")"); existing_ids+=("${CLUSTER_NODE_IDS[$index]:-}") ;;
    3) ;;
    *) uninspectable+=("$index") ;;
  esac
done
# A node whose containers cannot be inspected ends the checks; the later ones
# would misread a service that may be running there.
if [ "${#uninspectable[@]}" -gt 0 ]; then
  for index in "${uninspectable[@]}"; do
    start_check fail service "could not inspect existing containers" --node "$(human_node_name "$index")"
    blocked docker_unavailable --node "$(human_node_name "$index")" --node-id "${CLUSTER_NODE_IDS[$index]:-}" \
      --detail "could not inspect existing containers"
  done
  stop_if_blocked
fi
if [ "${#existing_hosts[@]}" -gt 0 ]; then
  where=$(printf '%s, ' "${existing_hosts[@]}"); where="${where%, }"
  if [ "$REPLACE" = 1 ]; then
    REPLACING=1
    echo "INFO  service   $CONTAINER exists on $where; --replace removes it after the image recheck"
    start_check info service "$CONTAINER exists on $where; --replace removes it after the image recheck"
  else
    start_check fail service "container $CONTAINER exists on $where"
    if [ "$SERVING_ENGINE" = flare ]; then
      blocked service_exists --detail "container $CONTAINER on $where" --note "Stop the recorded Flare service before restarting."
    elif [ "$NODES" -eq 1 ]; then
      blocked service_exists --node "${existing_hosts[0]}" --node-id "${existing_ids[0]}" --detail "container $CONTAINER"
    else
      blocked service_exists --detail "container $CONTAINER on $where"
    fi
    if [[ $DRY = 1 && ${_PULSAR_CHECK_BLOCKED_PORTS:-0} = 1 ]]; then check_start_ports; fi
    stop_if_blocked
  fi
else
  if [ "$SERVING_ENGINE" = flare ] && ! python3 -c '
import sys
from model_library.state import Store
from scripts.container_runtime import service_identifier
service = service_identifier(sys.argv[2], sys.argv[3], sys.argv[4:])
sys.exit(int(Store(sys.argv[1]).get("services", service) is not None))
' "$PULSAR_MODEL_LIBRARY_DIR" "$NAME" "$CLUSTER_TOPOLOGY_ID" "${SERVING_NODE_IDS[@]}" 2>/dev/null; then
    start_check fail service "a Flare service record needs review"
    blocked service_exists --detail "the Flare service record could not be confirmed absent" \
      --note "Check Inventory. Use Stop to verify all four machines before retrying."
    stop_if_blocked
  fi
  start_check pass service "no container of this spec exists on its serving nodes"
fi

# --- model files ---
if [ "$SKIP_W" != 1 ]; then
  w_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-files.XXXXXX")
  set +e
  if [ "$VERBOSE" = 1 ]; then
    "$REPO_DIR/scripts/check-weights.sh" "$NAME" "${PLACEMENT_ARGS[@]}" 2>"$w_err"
    w_rc=$?
  else
    QUIET=1 "$REPO_DIR/scripts/check-weights.sh" "$NAME" "${PLACEMENT_ARGS[@]}" 2>"$w_err"
    w_rc=$?
  fi
  set -e
  cat "$w_err" >&2
  case "$w_rc" in
    0) start_check pass model-files "prepared files verified on every serving rank" ;;
    1)
      start_check fail model-files "prepared files are not ready on every serving rank"
      if [ -n "$PLACEMENT_NODES" ] && [ "$NODES" -gt 1 ]; then
        # Prepared copies hold one rank per node: another order needs Prepare again.
        blocked model_files_not_ready --detail "see the model-files check above" \
          --note "Each node's prepared copy serves one rank. Copies prepared for these nodes in another order are prepared again for this order by the command above; if a service of this spec still runs on them, stop it first: ./pulsar stop $(spec_reference "$NAME")"
      else
        blocked model_files_not_ready --detail "see the model-files check above"
      fi ;;
    *)
      w_detail=$(check_error "$w_err")
      start_check fail model-files "the model-files check could not complete: ${w_detail:-exit $w_rc}"
      blocked model_files_check_failed --detail "${w_detail:-exit $w_rc}" ;;
  esac
  rm -f "$w_err"
else
  echo "SKIP  model files"
  start_check info model-files "skipped"
fi

# --- memory ---
MEMORY_ARGS=()
if [ -n "${PULSAR_MEMORY_ESTIMATE_JSON:-}" ]; then
  MEMORY_ARGS=(--memory-estimate-frozen "$PULSAR_MEMORY_ESTIMATE_JSON")
fi
# The per-node reason (available versus needed) comes from the JSON report,
# requested only when memory blocks the start.
memory_reason() {
  QUIET=1 "$REPO_DIR/scripts/check-memory.sh" "$NAME" "${PLACEMENT_ARGS[@]}" "${MEMORY_ARGS[@]}" --json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("reason","").strip().rstrip(";"))' 2>/dev/null || true
}
# Flare checks each rank's subtotal and system reserve in its host preflight.
if [ "$REPLACING" = 1 ]; then
  echo "SKIP  memory    rechecked after the previous service is removed"
  start_check info memory "rechecked after the previous service is removed" --deferred
elif [ "$SERVING_ENGINE" != flare ]; then
  m_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-memory.XXXXXX")
  set +e
  if [ "$VERBOSE" = 1 ]; then
    "$REPO_DIR/scripts/check-memory.sh" "$NAME" "${PLACEMENT_ARGS[@]}" "${MEMORY_ARGS[@]}" 2>"$m_err"
    mem_rc=$?
  else
    QUIET=1 "$REPO_DIR/scripts/check-memory.sh" "$NAME" "${PLACEMENT_ARGS[@]}" "${MEMORY_ARGS[@]}" 2>"$m_err"
    mem_rc=$?
  fi
  set -e
  cat "$m_err" >&2
  case "$mem_rc" in
    0) start_check pass memory "enough available memory on every serving node" ;;
    1)
      mem_reason=$(memory_reason)
      start_check fail memory "${mem_reason:-not enough available memory}"
      blocked memory_insufficient --detail "$mem_reason"
      ;;
    2)
      if [ "$DRY" = 1 ]; then
        echo "      (WARN accepted for dry-run)"
        start_check info memory "below the recommended headroom; accepted for the dry run"
      elif [ "$ACCEPT_MEM" = 1 ]; then
        echo "      (WARN accepted via --accept-memory-warn)"
        start_check info memory "below the recommended headroom; accepted via --accept-memory-warn"
      else
        mem_reason=$(memory_reason)
        start_check fail memory "${mem_reason:-below the recommended headroom}"
        blocked memory_warning --detail "$mem_reason"
      fi
      ;;
    *)
      m_detail=$(check_error "$m_err")
      start_check fail memory "the memory check could not complete: ${m_detail:-exit $mem_rc}"
      blocked memory_check_failed --detail "${m_detail:-exit $mem_rc}"
      ;;
  esac
  rm -f "$m_err"
fi

# --- port: after the existence check; a service being replaced frees its port ---
if [[ $REPLACING = 1 && -z $SETTINGS_FILE ]]; then
  echo "SKIP  port      rechecked after the previous service is removed"
  start_check info port "rechecked after the previous service is removed" --deferred
else
  check_start_ports
fi
stop_if_blocked

# --- deferred image staging (--pull-image) ---
# Whatever the image check's state name, which counts role ranks: when this
# machine holds the pinned image, it is copied from here, and --pull-image
# also permits pulling the exact digest on a node where the copy did not keep
# the pinned name. When this machine lacks it, only a pull works.
if [ -n "$IMAGE_SYNC" ]; then
  if controller_holds_pinned_image; then
    "$REPO_DIR/scripts/sync-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" --yes --pull-if-stream-incomplete
    QUIET=1 "$REPO_DIR/scripts/check-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" \
      || die "the pinned image is still missing after staging; see the staging errors above"
  else
    "$REPO_DIR/scripts/sync-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" --pull --yes
    QUIET=1 "$REPO_DIR/scripts/check-image.sh" "$NAME" "${PLACEMENT_ARGS[@]}" \
      || die "the pinned image is still missing after pulling it; see the pull errors above"
  fi
fi

# --- multi-node preflight ---
if [ "$NODES" -gt 1 ] && [ "$SERVING_ENGINE" != flare ]; then
  if [ "$SKIP_PF" != 1 ]; then
    if [ "$DRY" = 1 ]; then
      echo "PASS  preflight would run before launch"
      start_check info preflight "would run before launch" --deferred
    else
      echo "│  running cluster preflight…"
      preflight_flags=("${PLACEMENT_ARGS[@]}")
      [ "$REPLACE" != 1 ] || preflight_flags+=(--replace)
      if [ "$VERBOSE" = 1 ]; then
        if "$REPO_DIR/cluster/preflight.sh" "$NAME" "${preflight_flags[@]}"; then
          start_check pass preflight "cluster OK"
        else
          start_check fail preflight "see the preflight output above"
          blocked preflight_failed --detail "see the preflight output above"
          stop_if_blocked
        fi
      else
        _pf_log=$(mktemp "${TMPDIR:-/tmp}/pulsar-preflight.XXXXXX")
        # shellcheck disable=SC2064
        trap 'rm -f "${_pf_log:-}"' RETURN
        if "$REPO_DIR/cluster/preflight.sh" "$NAME" "${preflight_flags[@]}" \
            >"$_pf_log" 2>&1; then
          echo "PASS  preflight cluster OK"
          # The links preflight pinged between the serving nodes, as it
          # counted them; its rows name role ranks.
          pf_links=""
          while IFS=' ' read -r pf_first pf_second pf_count; do
            pf_links+="${pf_links:+; }$pf_count between $(human_node_name "${SERVING_NODE_INDEXES[$pf_first]:-$pf_first}") and $(human_node_name "${SERVING_NODE_INDEXES[$pf_second]:-$pf_second}")"
          done < <(sed -nE 's|^  ok   ranks ([0-9]+)/([0-9]+): ([0-9]+ of [0-9]+) links answered both ways$|\1 \2 \3|p' "$_pf_log")
          [ -z "$pf_links" ] || echo "      links that answered both ways: $pf_links"
          start_check pass preflight "cluster OK"
          rm -f "$_pf_log"
        else
          status_line "FAIL  preflight — see $_pf_log"
          start_check fail preflight "see $_pf_log"
          tail -20 "$_pf_log" >&2 || true
          blocked preflight_failed --detail "log: $_pf_log"
          stop_if_blocked
        fi
      fi
    fi
  else
    echo "SKIP  preflight"
    start_check info preflight "skipped with --skip-preflight"
  fi
fi

spec_flag=()
case "$SPEC_MODE" in
  on) spec_flag=(--spec-decode) ;;
  off) spec_flag=(--no-spec-decode) ;;
  auto) ;;
esac

launch_flags=()
if [ "$REPLACE" = 1 ]; then
  launch_flags+=(--replace)
fi
if [ "$NODES" -gt 1 ] && [ "$SERVING_ENGINE" != flare ]; then
  # up.sh already ran (or explicitly skipped) this preflight. Always suppress
  # start-cluster.sh's duplicate run while preserving the caller's decision.
  launch_flags+=(--skip-preflight)
fi

echo "└─"

resolve_library_hot_for_profile "$NAME"
PLAN_FILE="${PULSAR_LAUNCH_PLAN_OUT:-$(mktemp "${TMPDIR:-/tmp}/pulsar-launch-plan.XXXXXX")}"
if [ -z "${PULSAR_LAUNCH_PLAN_OUT:-}" ]; then
  # shellcheck disable=SC2064
  trap 'rm -f "${PLAN_FILE:-}"' EXIT
fi
LAUNCH_ACTION=start
[ "$REPLACE" != 1 ] || LAUNCH_ACTION=replace
write_launch_plan_file "$PLAN_FILE" "$([ "$DRY" = 1 ] && echo dry-run || echo "$LAUNCH_ACTION")"
if [ "$SERVING_ENGINE" = flare ]; then
  if ! flare_detail=$(bash "$REPO_DIR/scripts/flare-preflight.sh" "$PLAN_FILE" hosts 2>&1); then
    start_check fail preflight "${flare_detail:-Flare host checks failed}"
    blocked preflight_failed --detail "${flare_detail:-Flare host checks failed}"
    stop_if_blocked
  fi
  start_check pass memory "each rank exceeds its Flare subtotal and system reserve. Dynamic allocations remain unknown."
  start_check pass preflight "four Flare hosts, images, links and site files checked"
  echo "PASS  Flare     host checks passed. Only a real start checks the signed core in each container."
fi
plan_schema=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["schema_version"])' "$PLAN_FILE")
echo "PASS  plan      schema=$plan_schema ranks=$NODES; prerequisites checked separately"
start_check pass plan "schema $plan_schema, $NODES rank(s)"

# Status and stop take --node for a one-node service and no placement for a
# multi-node one, which they find from its record.
SUGGEST_ARGS=()
if [ "${PLACEMENT_ARGS[0]:-}" = --node ] && [ -n "${SINGLE_NODE_HOSTNAME:-}" ]; then
  SUGGEST_ARGS=(--node "$SINGLE_NODE_HOSTNAME")
elif [ "${PLACEMENT_ARGS[0]:-}" = --node ]; then
  SUGGEST_ARGS=("${PLACEMENT_ARGS[@]}")
fi

if [ "$DRY" = 1 ]; then
  # What start would do, in words: the nodes it would serve on and what it replaces.
  if [ "$NODES" -gt 1 ]; then
    would_where=""
    for ((slot = 0; slot < NODES; slot++)); do
      would_where+="${would_where:+, }$(human_node_name "${SERVING_NODE_INDEXES[$slot]:-$slot}") (rank $slot)"
    done
    would="start a $NODES-node service on $would_where"
  else
    would="start the service on ${SINGLE_NODE_HOSTNAME:-$(single_node_display)}"
  fi
  [ "$REPLACE" != 1 ] || would="replace the existing service, then $would"
  case "$SPEC_MODE" in on) would+=" with speculative decoding" ;; off) would+=" without speculative decoding" ;; esac
  cat <<EOF

DRY-RUN OK
  spec:     $NAME
  served:   $SERVED_NAME
  plan:     $PLAN_FILE
  would:    $would
  live:     ./pulsar status $SUGGEST_SPEC ${SUGGEST_ARGS[*]:-}
  note:     no containers changed
EOF
  exit 0
fi

# Tell open storage menus that container references can change during launch.
storage_overview_changed service
finish_start() {
  local rc=$1 detail=""
  if [ "$rc" != 0 ] && [ "$BLOCKER_COUNT" = 0 ]; then
    case "$START_PHASE" in
      loading) detail="after detached launch and before health was confirmed" ;;
      testing) detail="after the service passed its health check and before its test completion was confirmed" ;;
    esac
    if [ -n "$detail" ]; then
      load_progress_end
      start_blocker start_incomplete --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" \
        --service-id "$SERVICE_ID" --detail "$detail (exit $rc)" || true
    fi
  fi
  if [ -z "${PULSAR_LAUNCH_PLAN_OUT:-}" ]; then rm -f -- "${PLAN_FILE:-}"; fi
  storage_overview_changed service
}
trap 'finish_start "$?"' EXIT
# --- launch ---
if [ -n "${PULSAR_MEMORY_ESTIMATE_JSON:-}" ]; then
  launch_flags+=(--memory-estimate-frozen "$PULSAR_MEMORY_ESTIMATE_JSON")
fi
export PULSAR_ACCEPT_MEMORY_WARN="$ACCEPT_MEM"
SERVICE_ID=$(launch_plan_service_id "$PLAN_FILE")
# The launch scripts take their own locks and recheck image, model files and
# memory under them before creating containers, then release them. Start's own
# locks are released here, so stop, status and model-file work are not blocked
# while a service loads; the containers' references protect their files.
release_model_library_locks
api_auth_args=()
if [ "$SERVING_ENGINE" != flare ]; then api_auth_curl_args api_auth_args; fi
if [ "$NODES" -gt 1 ]; then
  log "starting exact $NODES-node cluster…"
  SERVICE_NODE="$(human_node_name "$FIRST_INDEX")" SERVICE_NODE_ID="${CLUSTER_NODE_IDS[$FIRST_INDEX]:-}"
  START_PHASE=cluster
  # The launcher resolves the same placement and must build this same plan;
  # without the ID of the plan checked here, nothing is launched.
  checked_plan_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$PLAN_FILE") \
    || checked_plan_id=""
  [[ "$checked_plan_id" =~ ^[0-9a-f]{64}$ ]] \
    || die "the launch plan start checked cannot be read, so the launcher could not confirm it builds the same one; nothing was launched"
  launch_flags+=(--launch-plan-id "$checked_plan_id")
  "$REPO_DIR/cluster/start-cluster.sh" "$NAME" \
    ${spec_flag[@]+"${spec_flag[@]}"} "${launch_flags[@]}" "${PLACEMENT_ARGS[@]}"
else
  log "starting single-node…"
  SERVICE_NODE="${SINGLE_NODE_HOSTNAME:-}" SERVICE_NODE_ID="${SINGLE_NODE_ID:-}"
  START_PHASE=creating
  "$REPO_DIR/serve.sh" "$NAME" -d \
    "${PLACEMENT_ARGS[@]}" \
    ${spec_flag[@]+"${spec_flag[@]}"} "${launch_flags[@]}"
  START_PHASE=loading
  state_host=""
  [ "$SINGLE_NODE_REMOTE" != 1 ] || state_host="$SINGLE_NODE_SSH_HOST"
  service_logs() {
    if [ "$SINGLE_NODE_REMOTE" = 1 ]; then
      "$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -- "$SINGLE_NODE_SSH_HOST" "$(shell_join_q docker logs --tail "$1" "$CONTAINER")" >&2 || true
    else
      "$PULSAR_DOCKER" logs --tail "$1" "$CONTAINER" >&2 || true
    fi
  }
  # As long as a multi-node Start's wait (START_HEALTH_WAIT_SECONDS), checked
  # every 5 s so an exited container is seen as soon as before.
  wait_attempts="${WAIT_ATTEMPTS:-$((START_HEALTH_WAIT_SECONDS / 5))}"
  log "waiting for ${SERVICE_API_BASE}/health on $(single_node_display) (cold load can take minutes;" \
    "up to $wait_attempts health checks, ${WAIT_SECONDS:-5} s apart)"
  wait_for_start_health "$SERVICE_API_BASE" "$wait_attempts" "${WAIT_SECONDS:-5}" single "$state_host" || {
    probe_status=$?
    blocked health_probe_failed --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID" \
      --detail "probe exit $probe_status"
    exit 1
  }
  case "$HEALTH_OUTCOME" in
    healthy) ;;
    exited)
      error_line "the container $CONTAINER exited before it became healthy; last logs:"
      service_log=$(mktemp "${TMPDIR:-/tmp}/pulsar-service-log.XXXXXX")
      service_logs "${ENGINE_LOG_LINES:-400}" 2>"$service_log"
      tail -n 80 "$service_log" >&2
      blocked container_exited --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID"
      engine_memory_refusal "$(single_node_display)" "$service_log" || true
      rm -f "$service_log"
      exit 1
      ;;
    absent)
      error_line "the container $CONTAINER was removed before it became healthy"
      blocked service_stopped --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID"
      exit 1
      ;;
    timeout)
      if [ "$HEALTH_LAST_STATE" = unknown ]; then
        # Docker or SSH stopped answering: the service is not known to run.
        error_line "timed out waiting for health; the container on $(single_node_display) could not be observed"
        blocked health_timeout --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID" \
          --note "Its state could not be observed when the wait ended, so it may still be running."
      else
        error_line "timed out waiting for health; last logs:"
        service_logs 100
        blocked health_timeout --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID"
      fi
      exit 1 ;;
    *) die "health probe returned an unknown outcome" ;;
  esac
fi

# --- smoke test: READY only after the model answers a request ---
if [ "$SERVING_ENGINE" != flare ]; then
  START_PHASE=testing
  log "healthy — sending a test completion"
  smoke_body=$(mktemp "${TMPDIR:-/tmp}/pulsar-smoke.XXXXXX")
  smoke_status=0
  smoke_http=$(curl -sS --max-time 120 -o "$smoke_body" -w '%{http_code}' "${api_auth_args[@]}" \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"${SERVED_NAME}\",\"prompt\":\"2+2=\",\"max_tokens\":4,\"temperature\":0}" \
    "${SERVICE_API_BASE}/v1/completions" 2>"$smoke_body.err") || smoke_status=$?
  if [ "$smoke_status" != 0 ] || [ "${smoke_http:-000}" != 200 ]; then
    if [ "$smoke_status" != 0 ]; then
      smoke_detail="curl: $(tr '\n' ' ' <"$smoke_body.err" | sed 's/^curl: ([0-9]*) //; s/ *$//')"
    else
      smoke_detail="HTTP $smoke_http: $(head -c 200 "$smoke_body" | tr '\n' ' ')"
    fi
    error_line "the test completion failed ($smoke_detail); the service is still running; last logs:"
    if [ "$NODES" -gt 1 ] && [ "$FIRST_INDEX" != 0 ]; then
      "$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -- "${CLUSTER_NODE_SSH_HOSTS[$FIRST_INDEX]}" \
        "$(shell_join_q docker logs --tail 80 "$CONTAINER")" >&2 || true
    elif [ "$NODES" -gt 1 ]; then
      "$PULSAR_DOCKER" logs --tail 80 "$CONTAINER" >&2 || true
    else
      service_logs 80
    fi
    rm -f "$smoke_body" "$smoke_body.err"
    blocked smoke_test_failed --node "$SERVICE_NODE" --node-id "$SERVICE_NODE_ID" --service-id "$SERVICE_ID" \
      --detail "$smoke_detail"
    exit 1
  fi
  START_PHASE=ready
  head -c 400 "$smoke_body"; echo
  rm -f "$smoke_body" "$smoke_body.err"
else
  START_PHASE=ready
fi
# The menu's Connect card reads this (scripts/connect_card.py).
if [ -n "${PULSAR_SERVICE_RESULT_FILE:-}" ]; then
  python3 -c 'import json,sys; from scripts.container_runtime import is_flare_plan
plan=json.load(open(sys.argv[1]))
open(sys.argv[2],"w").write(json.dumps(dict(state="running",service_id=plan["service_id"],api_url=sys.argv[3],
    served_name=plan.get("served_name"),api_auth=plan.get("api_auth"),
    **({"engine":"flare"} if is_flare_plan(plan) else {}))))' \
    "$PLAN_FILE" "$PULSAR_SERVICE_RESULT_FILE" "$SERVICE_API_BASE" || true
fi

echo
status_line "READY"
cat <<EOF
  spec:     $NAME
  served:   $SERVED_NAME
  url:      ${SERVICE_API_BASE}/v1
  inspect:  ./pulsar inventory
  status:   ./pulsar status $SUGGEST_SPEC ${SUGGEST_ARGS[*]:-}
  stop:     ./pulsar stop $SUGGEST_SPEC ${SUGGEST_ARGS[*]:-}
  security: do not expose :${PORT} without authentication
EOF
