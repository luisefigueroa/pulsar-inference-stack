#!/usr/bin/env bash
# Browse saved state; only selected actions invoke storage or serving services.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
# lib.sh supplies process/.env configuration; loading it performs no live checks.
# shellcheck source=lib.sh
. "$REPO_DIR/scripts/lib.sh"
export PULSAR_MODEL_LIBRARY_DIR
BROWSE_PAGE=0
if [[ -n ${PULSAR_MENU_PARENT:-} && ${PULSAR_CATALOG_BROWSE:-0} = 1 ]]; then BROWSE_PAGE=1; fi
unset PULSAR_CATALOG_BROWSE

catalog() { python3 -m model_library.catalog "$@"; }
# The menu captures what catalog_menu prints, so Python can't see the
# terminal; it gets the width ui.sh reads from it.
catalog_menu() {
  local columns
  if columns=$(_ui_terminal_columns); then
    COLUMNS=$columns python3 -m model_library.catalog_menu "$@"
  else
    python3 -m model_library.catalog_menu "$@"
  fi
}

# lib.sh has already applied the process value, then .env, for the archive root.
archive_location() {
  if [ -z "${PULSAR_COLD_ROOT+x}" ]; then echo not-configured
  elif [ -z "$PULSAR_COLD_ROOT" ]; then echo disabled
  else echo configured; fi
}

# select_node ACTION SPEC [--live FILE] [--files FILE] — asks which confirmed
# machine to use and prints its node_id. Each choice names the machine by
# hostname and what saved records place there (the home, a prepared copy);
# nothing is probed. The cursor starts on the recorded node, except where the
# files go (Download, Restore, Move home). A Stop given an inventory captured
# just now that saw the service on one confirmed node uses that node without
# asking. A Download given this session's Model files scan starts on the one
# machine where it found the snapshot's files with no record naming them.
select_node() {
  local action="$1" spec="$2" index rc kind first second title="Which machine?" seen="" default="" start=""
  shift 2
  local -a names=() args=() ids=() labels=()
  local rows
  require_cluster_nodes 1 >/dev/null || { [ "$?" != 130 ] || return 130; return 2; }
  for index in "${!CLUSTER_NODE_IDS[@]}"; do
    names+=("$(human_node_name "$index")")
    args+=(--node-name "${CLUSTER_NODE_IDS[$index]}=${names[$index]}")
  done
  rows=$(printf '%s' "$ROW_JSON" | catalog_menu node-choices --spec-id "$spec" --action "$action" \
    ${MENU_SNAPSHOT:+--snapshot "$MENU_SNAPSHOT"} "${args[@]}" "$@") || return $?
  while IFS=$'\t' read -r kind first second; do
    case "$kind" in
      title) title="$first" ;;
      seen) seen="$first" ;;
      default) default="$first" ;;
      node) ids+=("$first"); labels+=("$second") ;;
    esac
  done <<<"$rows"
  if [ "${#ids[@]}" -ne "${#CLUSTER_NODE_IDS[@]}" ]; then
    printf 'The machine list is incomplete. Review the recipe again.\n' >&2
    return 2
  fi
  for index in "${!ids[@]}"; do
    if [ -n "$seen" ] && [ "${ids[$index]}" = "$seen" ]; then
      printf '%s\n' "$seen"
      return 0
    fi
    [ "${ids[$index]}" != "$default" ] || start="$index"
  done
  [ -z "$PICKER_PATH" ] || labels+=("Back")
  index=$(_UI_MENU_PATH="${PICKER_PATH:+$PICKER_PATH › $title}" _UI_KEEP_PARENT="$PICKER_KEEP" \
    PULSAR_CHOOSE_DEFAULT="$start" choose_index "$title" "${labels[@]}") || return $?
  [ "$index" -lt "${#ids[@]}" ] || return 1
  printf '%s\n' "${ids[$index]}"
}

# The last relevant outcome for each recipe in this menu session. A recorded
# check supersedes a prior mutation even when it found missing/changed files.
# LAST_AT holds when a successful operation set it, as a Unix time.
declare -A LAST_RESULT=() LAST_AT=()
OPERATION_RC=0 OPERATION_INTERRUPTED=0
CATALOG_RAN=0

# Output to read before the menu redraws: an operation's outcome, or a preview
# that ended without a question. The action that produced it releases it with
# one Continue when it returns.
HOLD_SCREEN=0
hold_screen() {
  [ "$HOLD_SCREEN" = 1 ] || return 0
  HOLD_SCREEN=0
  wait_continue
}

# What this session observed about services: a service inventory captured only
# on request, and each spec's latest Live status, Start or Stop outcome as
# ACTION:STATUS:EPOCH[:NODE]. The cards and frame show their age. FILES_ARGS
# names the catalog's own Model files scan (Model files and disk space), which
# the frame and Download's machine question read for files no record names. A
# failed scan leaves its error in that file; catalog_menu also ignores what it
# cannot read.
LIVE_FILE="" CATALOG_WORK=""
# A service shortcut selects a launch. Refreshing the catalog or clearing
# its observations must not redirect an action to a later launch.
CATALOG_SERVICE_SPEC="" CATALOG_SERVICE_FILE=""
declare -A SERVICE_OUTCOME=()
LIVE_ARGS=() FILES_ARGS=()
live_args() {
  local spec files="${CATALOG_WORK:+$CATALOG_WORK/files.json}"
  LIVE_ARGS=() FILES_ARGS=()
  [ -z "$LIVE_FILE" ] || LIVE_ARGS+=(--live "$LIVE_FILE")
  for spec in "${!SERVICE_OUTCOME[@]}"; do LIVE_ARGS+=(--service-outcome "$spec:${SERVICE_OUTCOME[$spec]}"); done
  if [ -n "$files" ] && [ -s "$files" ] && grep -q '"pulsar-model-file-inventory"' "$files" 2>/dev/null; then
    FILES_ARGS=(--files "$files")
    LIVE_ARGS+=("${FILES_ARGS[@]}")
  fi
}

# A guided run or a visit to Detailed inventory can change other services
# and file sets. Let the caller refresh its capture on return.
discard_catalog_observations() {
  CATALOG_RAN=1 FILES_REFRESH=1
  LIVE_FILE="" LIVE_REFRESHED=0 SERVICE_OUTCOME=() LAST_RESULT=() LAST_AT=()
  [ -z "$CATALOG_WORK" ] || rm -f -- "$CATALOG_WORK/files.json"
}

open_inventory() {
  if [ "$BROWSE_PAGE" = 1 ]; then discard_catalog_observations; fi
  PULSAR_MENU_PARENT="$1" "$REPO_DIR/pulsar" inventory menu
}

catalog_work() {
  [ -z "$CATALOG_WORK" ] || return 0
  CATALOG_WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-catalog-menu.XXXXXX") || return 1
  trap 'rm -rf -- "$CATALOG_WORK"' EXIT
}

# check_running_services CATALOG_JSON — one service inventory, kept for this
# session. A failed or unreadable capture keeps the earlier one for the frame,
# and LIVE_REFRESHED stays 0 so a Stop question does not present it as current.
LIVE_REFRESHED=0
check_running_services() {
  local catalog_json="$1" captured rc=0 spec
  CATALOG_RAN=1
  LIVE_REFRESHED=0
  catalog_work || return 0
  captured="$CATALOG_WORK/inventory.next.json"
  spin "Checking running services on every machine…" "$REPO_DIR/pulsar" inventory --json >"$captured" || rc=$?
  [ "$rc" -ne 130 ] || { rm -f -- "$captured"; return 130; }
  if [ "$rc" -eq 0 ] && printf '%s' "$catalog_json" | catalog_menu cards --live "$captured" >/dev/null; then
    mv -f -- "$captured" "$CATALOG_WORK/inventory.json"
    LIVE_FILE="$CATALOG_WORK/inventory.json" LIVE_REFRESHED=1
    # A successful refresh replaces any inventory invalidated by verification.
    for spec in "${!SERVICE_OUTCOME[@]}"; do
      if [[ ${SERVICE_OUTCOME[$spec]} = verify:* ]]; then unset 'SERVICE_OUTCOME[$spec]'; fi
    done
    return 0
  fi
  rm -f -- "$captured"
  local detail=""
  [ -z "$LIVE_FILE" ] || detail="the earlier service inventory is still shown, with its age"
  if [ "$rc" -eq 0 ]; then
    printf '✗ The service inventory could not be read; running services are not shown.\n'
  else
    printf '✗ Running services could not be checked; the reason is above.\n'
    detail="exit $rc${detail:+ · $detail}"
  fi
  [ -z "$detail" ] || printf '  %s\n' "$detail"
  HOLD_SCREEN=1
  return 0
}

# run_operation ACTION LABEL SPEC MODEL COMMAND...
# Runs one explicit operation and reports its outcome, held on screen until
# the caller's Continue. The command owns interruption and cleanup; the menu
# cannot independently confirm its effects.
run_operation() {
  local action="$1" label="$2" spec="$3" model="$4" started=$SECONDS rc interrupted=0 result="" outcome
  shift 4
  CATALOG_RAN=1
  # The outcome names the ./pulsar command equivalent to what ran.
  local -a command=("$@") context=()
  # A request to interrupt a menu action can arrive as the action exits 0.
  # Keep that notification separate from both its raw output and exit status.
  local managed="" notice="" notice_fd
  case "$1" in
    "$REPO_DIR/scripts/down.sh") managed=stop ;;
    "$REPO_DIR/scripts/model-library.sh") [ "$action" = verify ] || managed=model ;;
  esac
  if [ -n "$managed" ]; then
    notice=$(mktemp) || return 1
    exec {notice_fd}>"$notice" || { rm -f "$notice"; return 1; }
    shift
    set -- python3 "$REPO_DIR/scripts/controller_jobs.py" _menu-wait "$notice_fd" "$managed" "$@"
  fi
  [ "$BROWSE_PAGE" = 0 ] || context=(--browse)
  [ "$action" != check ] || result=$(mktemp)
  case "$action" in start|status) set -- "$REPO_DIR/scripts/with-connect-card.sh" "$@" ;; esac
  printf '\n→ %s %s. Ctrl-C requests interruption; this menu returns when the command exits.\n' "$label" "$model" \
    | python3 -m scripts.terminal_format
  trap 'interrupted=1' INT
  set +e
  if [ "$action" = check ]; then
    "$@" --json >"$result"
  elif [[ $action = start && -n ${MENU_START_REVIEW:-} ]]; then
    _PULSAR_SERVE_TOPOLOGY="${MENU_START_REVIEW%%:*}" "$@"
  elif [ -n "${MENU_IMAGE_REVIEW:-}" ] && [ "$action" = image-stage ]; then
    _PULSAR_IMAGE_REVIEW="$MENU_IMAGE_REVIEW" "$@"
  elif [ -n "${MENU_STORAGE_REVIEW:-}" ]; then
    _PULSAR_STORAGE_REVIEW="$MENU_STORAGE_REVIEW" "$@"
  else
    "$@"
  fi
  rc=$?
  set -e
  trap - INT
  if [ -n "$notice" ]; then
    exec {notice_fd}>&-
    [ ! -s "$notice" ] || interrupted=1
    rm -f "$notice"
  fi
  if [ "$action" = check ]; then
    LAST_RESULT[$spec]=check-failed
    # Check emits this result only after saving the observation. Missing files
    # still return a nonzero status, but their recorded state can guide repair.
    if [ -s "$result" ] && python3 -m model_library.render --operation check <"$result"; then
      LAST_RESULT[$spec]=check
    elif [ "$rc" -eq 0 ]; then
      # Unreadable Stack output leaves the result unknown: the contract's exit 3.
      printf 'error: check did not return a readable saved observation\n' >&2
      rc=3
    fi
    rm -f "$result"
  fi
  local took
  took=$(elapsed_text $((SECONDS - started)))
  # The contract reports a command interrupted by a signal as 128+signal.
  if [ "$interrupted" = 1 ] || { [ "$rc" -gt 128 ] && [ "$rc" -lt 160 ]; }; then
    interrupted=1
    case "$action" in
      acquire|restore|prepare|move|archive|pin|unpin|purge|remove) LAST_RESULT[$spec]=storage-interrupted ;;
      start|stop) LAST_RESULT[$spec]=service-interrupted ;;
      image-stage) LAST_RESULT[$spec]=image-interrupted ;;
      check) LAST_RESULT[$spec]=check-interrupted ;;
    esac
    report_outcome "$action" "$label" "$model" "$rc" "$took" "${context[@]}" --interrupted --command "${command[@]}"
  elif [ "$rc" -ne 0 ] && [ "$action" = check ] && [ "${LAST_RESULT[$spec]:-}" = check ]; then
    report_outcome check "$label" "$model" "$rc" "$took" --recorded --command "${command[@]}"
  else
    if [ "$rc" -eq 0 ]; then
      case "$action" in
        status|verify|check|readiness|image-check|image-stage) ;;
        *) LAST_RESULT[$spec]="$action" LAST_AT[$spec]=$(date +%s) ;;
      esac
    elif [ "$rc" -ne 2 ]; then
      # A failed storage change invalidates the last success; exit 2 was
      # rejected before any action.
      case "$action" in
        acquire|restore|prepare|move|archive|pin|unpin|purge|remove) LAST_RESULT[$spec]=storage-failed ;;
      esac
    fi
    report_outcome "$action" "$label" "$model" "$rc" "$took" "${context[@]}" --command "${command[@]}"
  fi
  if [ -n "$spec" ]; then
    case "$action" in
      start|stop|status)
        # MENU_NODE scopes a one-node recipe's command; a Stop there leaves
        # other nodes unobserved.
        if [ "$interrupted" = 1 ]; then outcome=interrupted; else outcome="$rc"; fi
        SERVICE_OUTCOME[$spec]="$action:$outcome:$(date +%s)${MENU_NODE:+:$MENU_NODE}" ;;
    esac
  fi
  OPERATION_RC="$rc" OPERATION_INTERRUPTED="$interrupted" HOLD_SCREEN=1
  return 0
}


# A failed Start already reports its checks. Offer one narrowly scoped retry
# only when the existing structured blocker records contain memory warnings;
# otherwise offer the menu operations that address the recorded blockers.
# print_start_checks FILE — Start's checks on one line: what passed, failed
# or did not run (scripts/start_checks.py); nothing when none were recorded.
print_start_checks() {
  python3 -m scripts.start_checks checklist --checks-file "$1" 2>/dev/null || true
}

# start_question_document — the catalog document a Start question reads: every
# entry from saved records, so the question can name what tells this recipe
# apart from others of its model; the selected recipe's document otherwise.
start_question_document() {
  local document
  document=$(catalog list --json 2>/dev/null) || document=$ROW_JSON
  printf '%s' "$document"
}

# The first confirmation and any memory retry must name the same machines.
# Check again after the answer. The launcher also checks the topology it loads.
confirm_catalog_start() {
  local action="$1" spec="$2" document question placement current
  local -a args=(confirm --spec-id "$spec" --action "$action") review=()
  [ -z "$MENU_NODE" ] || args+=(--node "$MENU_NODE")
  if [ "$BROWSE_PAGE" = 1 ]; then
    review=(--placement include)
    HOLD_SCREEN=1
  fi
  document=$(start_question_document) || return $?
  question=$(printf '%s' "$document" | catalog_menu "${args[@]}" "${review[@]}") || return $?
  if [ "$BROWSE_PAGE" = 1 ]; then
    placement=${question%%$'\n'*}
    question=${question#*$'\n'}
    if [[ ! $placement =~ ^[0-9a-f]{64}:[0-9a-f]{64}$ || -z $question || $question = "$placement" ||
          ( -n $MENU_START_REVIEW && $placement != "$MENU_START_REVIEW" ) ]]; then
      printf 'The serving machines changed. Review the recipe and cluster again.\n' >&2
      return 1
    fi
  fi
  HOLD_SCREEN=0
  confirm "$question" no || return $?
  if [ "$BROWSE_PAGE" = 1 ]; then
    HOLD_SCREEN=1
    current=$(printf '%s' "$document" | catalog_menu "${args[@]}" --placement only) || return $?
    if [ "$current" != "$placement" ]; then
      printf 'The serving machines changed. Review the recipe and cluster again.\n' >&2
      return 1
    fi
    MENU_START_REVIEW=$placement
    HOLD_SCREEN=0
  fi
}

start_catalog_spec() {
  local label="$1" spec="$2" blockers checks allow=0 rc receipt=""
  local -a receipt_env=()
  shift 2
  # The launcher writes only to a new path. Never reuse an earlier attempt.
  if [ "$BROWSE_PAGE" = 1 ]; then
    catalog_work || return 1
    receipt=$(mktemp -d "$CATALOG_WORK/start.XXXXXX") || return 1
    receipt+=/ids
    receipt_env=("_PULSAR_START_IDS_OUT=$receipt")
  fi
  blockers=$(mktemp) || return 1
  checks=$(mktemp) || { rm -f "$blockers"; return 1; }
  run_operation start "$label" "$spec" "$RECIPE_MODEL" env "${receipt_env[@]}" PULSAR_START_BLOCKERS_FILE="$blockers" \
    PULSAR_START_CHECKS_FILE="$checks" "$REPO_DIR/pulsar" start "$spec" "$@"
  [ "$OPERATION_INTERRUPTED" -ne 0 ] || print_start_checks "$checks"
  rm -f "$checks"
  if [ "$OPERATION_RC" -eq 1 ] && [ "$OPERATION_INTERRUPTED" -eq 0 ]; then
    rc=0
    catalog_menu memory-warning --blockers-file "$blockers" || rc=$?
    case "$rc" in
      0) allow=1 ;;
      1) ;;
      *) rm -f "$blockers"; [ "$rc" != 130 ] || return 130; return 0 ;;
    esac
  fi
  if [ "$allow" = 0 ] && [ "$OPERATION_RC" -ne 0 ] && [ "$OPERATION_INTERRUPTED" -eq 0 ]; then
    rc=0
    start_choices "$spec" "$blockers" "" "$receipt" "$@" || rc=$?
    rm -f "$blockers"
    return "$rc"
  fi
  rm -f "$blockers"
  [ "$allow" -eq 1 ] || return 0
  # The question keeps the first outcome on screen. No Continue before it.
  HOLD_SCREEN=0
  confirm_catalog_start start-memory "$spec" || {
    rc=$?
    echo 'Start was not retried.'
    [ "$rc" -ne 130 ] || return 130
    return 0
  }
  # The retry's own checks replace the refused attempt's.
  checks=$(mktemp) || return 1
  run_operation start 'Start accepting memory warning' "$spec" "$RECIPE_MODEL" \
    env PULSAR_START_CHECKS_FILE="$checks" "$REPO_DIR/pulsar" start "$spec" "$@" --accept-memory-warn
  [ "$OPERATION_INTERRUPTED" -ne 0 ] || print_start_checks "$checks"
  rm -f "$checks"
}

# Returned by start_choices, and the Start functions above it, when the
# operator chose Start again after a choice fixed something. The caller asks
# Start's own question again for the same spec, node and snapshot.
START_AGAIN=4

# ask_start LABEL SPEC START_ARGS... — Start's question, then Start. Returns 0
# when Start ran or could not be asked, 1 when declined, START_AGAIN, or 130.
ask_start() {
  local label="$1" spec="$2" rc
  shift 2
  confirm_catalog_start start "$spec" || {
    rc=$?
    [ "$rc" != 130 ] || return 130
    echo 'Nothing changed.'
    return 1
  }
  start_catalog_spec "$label" "$spec" "$@"
}

# start_until_done RC NODE SNAPSHOT LABEL SPEC START_ARGS... — while RC is
# START_AGAIN, asks Start's question again with the node and snapshot
# selected before the refusal (a choice in between selects its own). No
# recursion: the machine question is not asked again and no screen hold is
# nested. Returns the last ask_start status.
start_until_done() {
  local rc="$1" node="$2" snapshot="$3" label="$4" spec="$5"
  shift 5
  while [ "$rc" -eq "$START_AGAIN" ]; do
    MENU_NODE="$node" MENU_SNAPSHOT="$snapshot" HOLD_SCREEN=0 rc=0
    ask_start "$label" "$spec" "$@" || rc=$?
  done
  return "$rc"
}

# check_launch_prerequisites LABEL SPEC START_ARGS... — the existing dry run;
# when it records blockers, the same choices as a refused Start follow.
check_launch_prerequisites() {
  local label="$1" spec="$2" blockers checks rc=0 node="$MENU_NODE" snapshot="$MENU_SNAPSHOT"
  shift 2
  blockers=$(mktemp) || return 1
  checks=$(mktemp) || { rm -f "$blockers"; return 1; }
  run_operation readiness "$label" "$spec" "$RECIPE_MODEL" env PULSAR_START_BLOCKERS_FILE="$blockers" \
    PULSAR_START_CHECKS_FILE="$checks" "$REPO_DIR/pulsar" start "$spec" "$@" --dry-run
  [ "$OPERATION_INTERRUPTED" -ne 0 ] || print_start_checks "$checks"
  rm -f "$checks"
  if [ "$OPERATION_RC" -ne 0 ] && [ "$OPERATION_INTERRUPTED" -eq 0 ]; then
    start_choices "$spec" "$blockers" --dry-run "" "$@" || rc=$?
  fi
  rm -f "$blockers"
  # Start now leads to Start's own question, never straight to a launch.
  start_until_done "$rc" "$node" "$snapshot" Start "$spec" "$@"
}

# Recovery concerns the failed attempt. A new service can use the same spec.
catalog_recovery_logs() {
  local spec="$1" receipt="$2" containers
  if [ "$BROWSE_PAGE" != 1 ]; then
    page_output "Reading service logs…" "$REPO_DIR/pulsar" logs "$spec"
    return $?
  fi
  containers=$(python3 -c 'import sys
from scripts.serve_recovery import started_containers
print(",".join(started_containers(sys.argv[1], int(sys.argv[2])).values()))' "$receipt" "$RECIPE_NODES") || return $?
  if [ -z "$containers" ]; then
    _UI_PAGER_LINES=0 page_output "" python3 -m scripts.terminal_format --status fail "Service logs unavailable" \
      "Pulsar could not identify the containers from this Start. Open Running services to inspect the current service."
    return $?
  fi
  selected_service_logs "" "$spec" "$containers"
}

# start_choices SPEC BLOCKERS_FILE DRY_RUN RECEIPT START_ARGS...
# After a refused or failed Start (or dry run), offers the menu operations that
# address its recorded blockers, from the codes rather than the printed text.
# Each runs with its own selection, preview and confirmation, and none passes
# --replace or --pull-image. The choice stands in for the Continue hold. Read-only
# choices return here; a declined one returns here too.
#
# A busy port or too little memory may be held by another service, which start
# cannot name: the menu takes one service inventory before the choices, and
# again after a Stop or the inventory menu, and offers Stop for each
# Pulsar-managed service on the serving nodes. After a finished Stop, image
# staging, Download, Restore or Prepare, and after the inventory menu, the
# choices return with Start again (Start now after a dry run) first. Returns
# START_AGAIN for it, 130 on Ctrl-C, else 0.
start_choices() {
  local spec="$1" blockers="$2" dry_run="$3" title="" line kind label choice rc conf name
  local refresh=1 wants_live=0 node="$MENU_NODE" snapshot="$MENU_SNAPSHOT" rows receipt="$4"
  shift 4
  local -a kinds=() labels=() confs=() names=() notes=() live=() again=() browse=()
  local path="$PICKER_PATH"
  if [ "$BROWSE_PAGE" = 1 ]; then browse=(--browse); path+=" › Recovery"; fi
  while true; do
    wants_live=0
    rc=0
    catalog_menu service-blockers --blockers-file "$blockers" || rc=$?
    case "$rc" in
      0) wants_live=1 ;;
      1) ;;
      130) return 130 ;;
      *) return 0 ;;
    esac
    # The first list, and one after a change, read what runs now. A failed
    # capture leaves today's choices; its line stays above them.
    if [ "$wants_live" = 1 ] && [ "$refresh" = 1 ]; then
      refresh=0
      check_running_services "$ROW_JSON" || return $?
      live=(--repo-root "$REPO_DIR" ${node:+--node "$node"})
      [ "$LIVE_REFRESHED" = 0 ] || live+=(--live "$LIVE_FILE")
    fi
    title=""; kinds=(); labels=(); confs=(); names=(); notes=()
    rows=$(printf '%s' "$ROW_JSON" | catalog_menu start-choices --spec-id "$spec" \
      --archive-location "$(archive_location)" --blockers-file "$blockers" ${dry_run:+--dry-run} \
      "${live[@]}" "${again[@]}" "${browse[@]}") || { [ "$?" != 130 ] || return 130; return 0; }
    # Each line is KIND, a tab and a nonempty label; a stop-other line puts
    # the spec ID and the model, each followed by a tab, before its label.
    while IFS= read -r line; do
      kind=${line%%$'\t'*}; label=${line#*$'\t'}
      [ -n "$kind" ] && [ "$kind" != "$line" ] || continue
      conf="" name=""
      case "$kind" in
        title) title=$label; continue ;;
        note) notes+=("$label"); continue ;;
        stop-other)
          conf=${label%%$'\t'*}; label=${label#*$'\t'}
          name=${label%%$'\t'*}; label=${label#*$'\t'} ;;
      esac
      kinds+=("$kind"); labels+=("$label"); confs+=("$conf"); names+=("$name")
    done <<<"$rows"
    [ "${#kinds[@]}" -gt 0 ] || return 0
    HOLD_SCREEN=0
    [ "${#notes[@]}" -eq 0 ] || { echo; printf '%s\n' "${notes[@]}"; } | python3 -m scripts.terminal_format --text
    choice=$(_UI_MENU_PATH="${PICKER_PATH:+$PICKER_PATH › $title}" _UI_KEEP_PARENT="$PICKER_KEEP" \
      PULSAR_CHOOSE_DEFAULT=${#labels[@]} choose_index "$title" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ "$choice" -lt "${#kinds[@]}" ] || return 0
    rc=0
    case "${kinds[$choice]}" in
      start-again)
        MENU_NODE="$node" MENU_SNAPSHOT="$snapshot"
        return "$START_AGAIN" ;;
      stop-other)
        OPERATION_RC=-1 OPERATION_INTERRUPTED=0
        stop_other_service "${confs[$choice]}" "${names[$choice]}" || rc=$?
        if [ "$rc" -eq 0 ]; then
          # A failed or interrupted Stop leaves its outcome on screen and returns to the recipe.
          [ "$OPERATION_RC" -eq 0 ] && [ "$OPERATION_INTERRUPTED" -eq 0 ] || return 0
          again=(--start-again) refresh=1
        fi ;;
      inventory)
        # Whatever was stopped there, the next list reads what runs now.
        open_inventory "$path" || rc=$?
        again=(--start-again) refresh=1 ;;
      topology-menu)
        _PULSAR_MANAGE_MACHINES="$BROWSE_PAGE" PULSAR_MENU_PARENT="$path" \
          "$REPO_DIR/pulsar" topology menu || rc=$? ;;
      topology-check) page_output "Checking saved nodes and fabric…" "$REPO_DIR/pulsar" topology check || rc=$? ;;
      doctor) page_output "Running host diagnostics…" "$REPO_DIR/pulsar" doctor || rc=$? ;;
      # Read-only like the diagnostics: whatever it finds, the choices return.
      logs) catalog_recovery_logs "$spec" "$receipt" || rc=$? ;;
      verbose)
        # A fresh dry run replaces the recorded blockers, and the choices follow it.
        : >"$blockers"
        run_operation readiness 'Check launch prerequisites with full diagnostics' "$spec" "$RECIPE_MODEL" \
          env PULSAR_START_BLOCKERS_FILE="$blockers" "$REPO_DIR/pulsar" start "$spec" "$@" --dry-run --verbose
        [ "$OPERATION_INTERRUPTED" -eq 0 ] || return 0
        [ "$OPERATION_RC" -ne 0 ] || return 0
        # Diagnostics do not launch new containers. Keep the failed attempt's log targets.
        dry_run=--dry-run ;;
      *)
        OPERATION_RC=-1 OPERATION_INTERRUPTED=0
        perform_action "${kinds[$choice]}" "${labels[$choice]}" "$spec" || rc=$?
        if [ "$rc" -eq 0 ] && [ "$HOLD_SCREEN" = 1 ]; then
          # A finished fix returns here with Start again first; Live status,
          # a failed or interrupted operation, and a preview that ended
          # without a question return to the recipe with their outcome.
          case "${kinds[$choice]}" in
            stop|image-stage|prepare|acquire|restore)
              [ "$OPERATION_RC" -eq 0 ] && [ "$OPERATION_INTERRUPTED" -eq 0 ] || return 0
              again=(--start-again)
              [ "${kinds[$choice]}" != stop ] || refresh=1 ;;
            *) return 0 ;;
          esac
        fi ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# A stop opened through Home has its own live target check. Never use a
# recipe's saved machine or a failed check as authority to stop it.
stop_from_catalog() {
  local action="$1" spec="$2" rc=0 STOP_REVIEW_NODE="" outcome
  local -a source=()
  # A blocked file plan identifies its mounting containers. A service
  # selected from an inventory must still match that observation.
  if [ -n "${3:-}" ]; then
    source=(--blocked-plan "$3")
  elif [[ $action = stop && $spec = "$CATALOG_SERVICE_SPEC" ]]; then
    source=(--reference "$CATALOG_SERVICE_FILE")
  elif [ -n "$LIVE_FILE" ]; then
    source=(--reference "$LIVE_FILE")
  fi
  reviewed_stop "${source[@]}" "$action" "$spec" || rc=$?
  if [[ $rc != 1 || ${STOP_REVIEW_CHANGED:-0} = 1 ]]; then CATALOG_RAN=1; fi
  [[ $rc != 130 && $rc != 1 ]] || return "$rc"
  # reviewed_stop uses 2 for a possibly partial stop. Service outcomes
  # use the CLI codes, where 2 means rejection before any changes.
  [ "$rc" -ne 2 ] || rc=1
  OPERATION_RC=$rc OPERATION_INTERRUPTED=0 HOLD_SCREEN=1
  if [ "$rc" -ne 3 ]; then
    LAST_AT[$spec]=$(date +%s)
    # A reviewed stop proves removal of the approved containers only.
    outcome=$rc
    [ "$rc" != 0 ] || outcome=reviewed
    SERVICE_OUTCOME[$spec]="stop:$outcome:${LAST_AT[$spec]}${STOP_REVIEW_NODE:+:$STOP_REVIEW_NODE}"
    if [ "$rc" = 0 ]; then LAST_RESULT[$spec]=stop; else LAST_RESULT[$spec]=service-failed; fi
  fi
  return 0
}

# stop_other_service SPEC_ID MODEL — Stop for another service a refused Start
# named, as a blocked plan's Stop does: refresh what runs, ask Stop's own
# question (a service outside the catalog says so), then run down.sh SPEC_ID,
# which removes its containers on every node. Returns 0 when Stop ran, 1 when
# it was declined or could not be asked, 130 on Ctrl-C.
stop_other_service() {
  if [ -n "${PULSAR_MENU_PARENT:-}" ]; then stop_from_catalog blocker "$1"; return $?; fi
  local conf="$1" name="$2" row question rc node="$MENU_NODE"
  local -a scope=()
  if row=$(catalog show "$conf" --json 2>/dev/null); then
    check_running_services "$row" || return $?
    live_args
    [ "$LIVE_REFRESHED" = 0 ] || scope=("${LIVE_ARGS[@]}")
    question=$(printf '%s' "$row" | catalog_menu confirm --spec-id "$conf" --action stop "${scope[@]}") || return 1
  else
    check_running_services "$ROW_JSON" || return $?
    [ "$LIVE_REFRESHED" = 0 ] || scope=(--live "$LIVE_FILE")
    question=$(catalog_menu other-stop-question --conf "$conf" --served-name "$name" "${scope[@]}") || return 1
  fi
  confirm "$question" no || { rc=$?; echo 'Nothing changed.'; [ "$rc" -ne 130 ] || return 130; return 1; }
  # run_operation stamps MENU_NODE on the stopped spec's outcome, which would
  # read as a one-node Stop of that spec; this Stop has no node.
  MENU_NODE=""
  run_operation stop Stop "$conf" "$name" "$REPO_DIR/scripts/down.sh" "$conf"
  MENU_NODE="$node"
  return 0
}

stage_catalog_image() {
  local label="$1" spec="$2" choice plan rc index verb mode_name question approval MENU_IMAGE_REVIEW=""
  shift 2
  local -a mode=() names=()
  local title="Stage the serving image (exact digest)" pull_label="Pull exact digest from registry"
  local copy_label="Copy serving image from this node"
  if [ "$BROWSE_PAGE" = 1 ]; then
    title="Stage serving image" pull_label="Pull from registry" copy_label="Copy from this machine"
  fi
  if [[ $VIEW = *$'\nimage-review\tflare\n'* ]]; then
    # Flare requires a separate, source-specific approval. The preview directs
    # operators to the CLI instead of offering an unnamed controller copy.
    choice=0
  else
    choice=$(_UI_MENU_PATH="${PICKER_PATH:+$PICKER_PATH › $title}" _UI_KEEP_PARENT="$PICKER_KEEP" \
      choose_index "$title" "$pull_label" "$copy_label" "Back") || return $?
  fi
  case "$choice" in
    0) mode=(--pull); verb=Pull; mode_name=pull-exact-digest ;;
    1) verb=Copy; mode_name=stream-from-controller ;;
    *) return 1 ;;
  esac
  require_cluster_nodes "$RECIPE_NODES" >/dev/null || return 0
  for index in "${!CLUSTER_NODE_IDS[@]}"; do
    names+=(--node-id "${CLUSTER_NODE_IDS[$index]}" --node-name "$index=$(human_node_name "$index")")
  done
  plan=$(mktemp) || return 1
  if spin "Planning serving image staging…" "$REPO_DIR/pulsar" image stage "$spec" "$@" \
      "${mode[@]}" --plan --json >"$plan"; then
    :
  else
    rc=$?
    rm -f "$plan"
    if [ "$rc" -eq 130 ]; then
      printf 'Image preview interrupted; staging was not requested. Review command output for cleanup status.\n'
    else
      report_outcome image-stage "$label" "$RECIPE_MODEL" "$rc" "" --preview \
        --command "$REPO_DIR/pulsar" image stage "$spec" "$@" "${mode[@]}" --plan
    fi
    HOLD_SCREEN=1
    return 0
  fi
  printf '%s' "$ROW_JSON" | catalog_menu image-plan --repo-root "$REPO_DIR" --spec-id "$spec" --plan-file "$plan" \
      --mode "$mode_name" "${names[@]}" || {
    rc=$?
    rm -f "$plan"
    [ "$rc" -ne 130 ] || return 130
    HOLD_SCREEN=1
    return 0
  }
  question="$verb the serving image for $RECIPE_MODEL on the nodes shown? No service starts or is replaced."
  if [ "$BROWSE_PAGE" = 1 ]; then
    local -a review=("$spec" "$mode_name" "${CLUSTER_TOPOLOGY_ID:-}")
    for index in "${!CLUSTER_NODE_IDS[@]}"; do
      review+=(--node "${CLUSTER_NODE_IDS[$index]}" --label "$(human_node_name "$index")")
    done
    if [ "$RECIPE_NODES" = 1 ]; then
      review+=(--serving "$MENU_NODE")
    else
      for index in "${CLUSTER_NODE_IDS[@]:0:RECIPE_NODES}"; do review+=(--serving "$index"); done
    fi
    approval=$(python3 -m scripts.image_review "${review[@]}" <"$plan") || {
      rc=$?
      rm -f "$plan"
      [ "$rc" -ne 130 ] || return 130
      HOLD_SCREEN=1
      return 0
    }
    MENU_IMAGE_REVIEW=${approval%%$'\n'*}
    question=${approval#*$'\n'}
    if [[ ! $MENU_IMAGE_REVIEW =~ ^[0-9a-f]{64}$ || -z $question || $question = "$approval" || $question = *$'\n'* ]]; then
      rm -f "$plan"
      printf 'The image plan could not be verified. Nothing was staged.\n'
      HOLD_SCREEN=1
      return 0
    fi
  fi
  rm -f "$plan"
  confirm "$question" no \
    || { rc=$?; echo 'Nothing was staged.'; return "$rc"; }
  run_operation image-stage "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/pulsar" image stage "$spec" "$@" "${mode[@]}" --yes
}

# FULL_PREVIEW PLAN RENDER_ARGS... runs the whole rendered plan, for page_output.
FULL_PREVIEW=(bash -c 'python3 -m model_library.render "${@:2}" <"$1"' _)

# blocked_plan PLAN RENDER_ARGS... — choices after a blocked plan: the full
# preview, Stop for a Pulsar service whose container mounts the files (asked
# first), inventory, and Back. Returns 90 on Home, 130 on Ctrl-C, else 1.
blocked_plan() {
  local plan="$1" choice rc kind spec model label question line field
  shift
  local -a kinds=() specs=() models=() labels=() browse=()
  local path="$PICKER_PATH" full="Show full preview"
  if [ "$BROWSE_PAGE" = 1 ]; then
    browse=(--browse); path+=" › Blocked plan"; full="Show full plan"
  fi
  local rows
  rows=$(catalog list --json | catalog_menu blocked-choices --plan-file "$plan" "${browse[@]}") || {
    [ "$?" != 130 ] || return 130
    rows=""
    printf '\nThe recovery choices could not be read. Review the plan again.\n' | python3 -m scripts.terminal_format --text
  }
  # Each line is KIND, SPEC, MODEL and LABEL; the inventory line leaves SPEC
  # and MODEL empty. IFS=$'\t' read would merge those empty fields, so split on
  # each of the first three tabs; the label is the rest of the line.
  while IFS= read -r line; do
    for field in kind spec model; do
      if [[ "$line" == *$'\t'* ]]; then
        printf -v "$field" '%s' "${line%%$'\t'*}"; line=${line#*$'\t'}
      else
        printf -v "$field" '%s' "$line"; line=""
      fi
    done
    label=$line
    [ -n "$kind" ] || continue
    kinds+=("$kind"); specs+=("$spec"); models+=("$model"); labels+=("$label")
  done <<<"$rows"
  while true; do
    choice=$(_UI_MENU_PATH="${PICKER_PATH:+$PICKER_PATH › Blocked plan}" _UI_KEEP_PARENT="$PICKER_KEEP" \
      PULSAR_CHOOSE_DEFAULT=$((${#labels[@]} + 1)) choose_index "Blocked plan" "$full" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 1; }
    if [ "$choice" -eq 0 ]; then
      page_output "" "${FULL_PREVIEW[@]}" "$plan" "$@" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
      continue
    fi
    choice=$((choice - 1))
    [ "$choice" -lt "${#kinds[@]}" ] || return 1
    case "${kinds[$choice]}" in
      stop)
        if [ -n "${PULSAR_MENU_PARENT:-}" ]; then
          rc=0
          stop_from_catalog blocker "${specs[$choice]}" "$plan" || rc=$?
          [ "$rc" -ne 130 ] || return 130
          [ "$rc" -ne 1 ] || continue
          return 1
        fi
        # Standalone catalog operations use the command's normal scope.
        local stop_row
        stop_row=$(catalog show "${specs[$choice]}" --json) || continue
        check_running_services "$stop_row" || return $?
        live_args
        [ "$LIVE_REFRESHED" = 1 ] || LIVE_ARGS=()
        question=$(printf '%s' "$stop_row" \
          | catalog_menu confirm --spec-id "${specs[$choice]}" --action stop "${LIVE_ARGS[@]}") || continue
        confirm "$question" no || { rc=$?; echo 'Nothing changed.'; [ "$rc" -ne 130 ] || return 130; continue; }
        run_operation stop Stop "${specs[$choice]}" "${models[$choice]}" "$REPO_DIR/scripts/down.sh" "${specs[$choice]}"
        return 1 ;;
      inventory)
        open_inventory "$path" || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; } ;;
    esac
  done
}

# plan_and_confirm ACTION LABEL SPEC OPERATION_ARGS...
# Runs the operation's own --plan preview and shows its summary, then asks a
# question that names the model, placement and consequence. Show full preview
# opens the whole rendered plan. Returns 0 only after an explicit yes; No is
# selected first, and Esc also changes nothing.
plan_and_confirm() {
  local action="$1" label="$2" spec="$3" plan question rc summary scope_text=""
  local -a FULL_PREVIEW=("${FULL_PREVIEW[@]}")
  shift 3
  local -a render_args=(--operation "$1") plan_args=()
  [ "$1" != archive ] || render_args+=(--archive-action create)
  plan=$(mktemp)
  if spin "Planning ${label,,}…" "$REPO_DIR/scripts/model-library.sh" "$@" --plan --json >"$plan"; then
    :
  else
    rc=$?
    rm -f "$plan"
    if [ "$rc" -eq 130 ]; then
      printf 'Preview interrupted; %s was not requested. Review command output for cleanup status.\n' "${label,,}"
      return 130
    else
      report_outcome "$action" "$label" "$RECIPE_MODEL" "$rc" "" --preview \
        --command "$REPO_DIR/scripts/model-library.sh" "$@" --plan
    fi
    HOLD_SCREEN=1
    return 1
  fi
  plan_args=(--spec-id "$spec" --action "$action" --plan-file "$plan")
  if [ "$BROWSE_PAGE" = 1 ]; then
    scope_text=$(printf '%s' "$ROW_JSON" | catalog_menu scope "${plan_args[@]}" \
        ${MENU_SNAPSHOT:+--snapshot "$MENU_SNAPSHOT"}) || {
      rc=$?
      rm -f "$plan"
      [ "$rc" != 130 ] || return 130
      HOLD_SCREEN=1
      return 1
    }
    if [[ ! $scope_text =~ [^[:space:]] ]]; then
      printf 'The affected files could not be identified. Nothing changed.\n' >&2
      rm -f "$plan"
      HOLD_SCREEN=1
      return 1
    fi
    FULL_PREVIEW=(bash -c 'python3 -m scripts.terminal_format --question "${COLUMNS:-80}" <<<"$1" &&
      python3 -m model_library.render "${@:3}" <"$2"' _ "$scope_text")
  fi
  echo
  rc=0
  summary=$(printf '%s' "$ROW_JSON" | catalog_menu preview "${plan_args[@]}") || rc=$?
  if [[ ( $rc != 0 && $rc != 3 ) || ! $summary =~ [^[:space:]] ]]; then
    # A failed summary can still be inspected. It cannot open a confirmation.
    if [ "$rc" != 130 ]; then
      printf 'The summary is unavailable. Review the full plan below. Nothing changed.\n' >&2
      python3 -m model_library.render "${render_args[@]}" <"$plan" || rc=$?
    fi
    rm -f "$plan"
    [ "$rc" != 130 ] || return 130
    HOLD_SCREEN=1
    return 1
  fi
  local summary_rc=$rc
  printf '%s\n' "$summary"
  rc=0
  question=$(printf '%s' "$ROW_JSON" | catalog_menu confirm "${plan_args[@]}" \
    ${MENU_SNAPSHOT:+--snapshot "$MENU_SNAPSHOT"} ${MENU_NODE:+--node "$MENU_NODE"}) || rc=$?
  if [[ $rc != "$summary_rc" || ( $rc = 0 && ! $question =~ [^[:space:]] ) ]]; then
    rm -f "$plan"
    [ "$rc" != 130 ] || return 130
    printf 'The confirmation is incomplete. Nothing changed.\n' >&2
    HOLD_SCREEN=1
    return 1
  fi
  if [ "$rc" -eq 3 ]; then
    printf '✗ The plan is blocked; nothing changed.\n'
    rc=0
    blocked_plan "$plan" "${render_args[@]}" || rc=$?
    rm -f "$plan"
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    return 1
  fi
  # Gum Ctrl-C (130) at the question or in the pager leaves the menu, as at
  # any other prompt.
  rc=0
  if [ -n "$scope_text" ]; then question="$scope_text"$'\n'"$question"; fi
  confirm_or_review "$question" "$label" "${FULL_PREVIEW[@]}" "$plan" "${render_args[@]}" || rc=$?
  case "$action:$rc" in
    pin:0|unpin:0|purge:0|remove:0|archive:0|move:0|acquire:0|restore:0|prepare:0)
      MENU_STORAGE_REVIEW=$(python3 -m model_library.menu_review "$action" "$spec" <"$plan") || rc=$?
      [[ $rc != 0 || $MENU_STORAGE_REVIEW =~ ^(reuse:)?[0-9a-f]{64}$ ]] || rc=1 ;;
  esac
  rm -f "$plan"
  [ "$rc" -ne 0 ] || return 0
  echo 'Nothing changed.'
  [ "$rc" -ne 130 ] || return 130
  return 1
}

# perform ACTION LABEL SPEC [PARENT [KEEP]] — run one action, then hold
# its output until Continue. Only ordinary selection menus use the path.
perform() {
  local rc=0 PICKER_PATH="${4:-}" PICKER_KEEP="${5:-1}"
  HOLD_SCREEN=0
  perform_action "$1" "$2" "$3" || rc=$?
  if [[ $rc = 90 || $rc = 130 ]]; then HOLD_SCREEN=0; return "$rc"; fi
  hold_screen || return $?
  return "$rc"
}

# perform_action ACTION LABEL SPEC — gathers snapshot and node, previews, confirms, runs.
perform_action() {
  local action="$1" label="$2" spec="$3" rc question choice MENU_STORAGE_REVIEW="" MENU_START_REVIEW=""
  local -a args=() snapshots=() choices=()
  MENU_SNAPSHOT="" MENU_NODE=""
  if [[ $BROWSE_PAGE = 1 && $action = observe ]]; then
    # Observe the recorded placement. A machine picker cannot identify a launch.
    local reference="$LIVE_FILE"
    [ "$spec" != "$CATALOG_SERVICE_SPEC" ] || reference="$CATALOG_SERVICE_FILE"
    CATALOG_RAN=1 rc=0
    page_output "Verifying the recorded launch on every serving machine…" \
      "$REPO_DIR/scripts/service-check.sh" verify "$spec" "$reference" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
    HOLD_SCREEN=${PAGE_OUTPUT_IN_PLACE:-1}
    # Verification checks one launch. Suppress its old status without
    # losing other recipes' inventory or their individual Start and Stop results.
    SERVICE_OUTCOME[$spec]="verify:$rc:$(date +%s)"
    return 0
  fi
  # Each snapshot line names the snapshot the operation takes, then its choice label.
  mapfile -t snapshots < <(printf '%s' "$VIEW" | awk -F'\t' -v a="$action" '$1 == "snapshot" && $2 == a {print $3}')
  mapfile -t choices < <(printf '%s' "$VIEW" | awk -F'\t' -v a="$action" '$1 == "snapshot" && $2 == a {print $4}')
  if [ "${#snapshots[@]}" -eq 1 ]; then
    MENU_SNAPSHOT="${snapshots[0]}"
  elif [ "${#snapshots[@]}" -gt 1 ]; then
    [ -z "$PICKER_PATH" ] || choices+=("Back")
    local selector="Select a required snapshot"
    [ "$BROWSE_PAGE" = 0 ] || selector="Select a required file set"
    choice=$(_UI_MENU_PATH="${PICKER_PATH:+$PICKER_PATH › $selector}" _UI_KEEP_PARENT="$PICKER_KEEP" \
      choose_index "$selector" "${choices[@]}") || return $?
    [ "$choice" -lt "${#snapshots[@]}" ] || return 1
    MENU_SNAPSHOT="${snapshots[$choice]}"
  fi
  [ -z "$MENU_SNAPSHOT" ] || args+=(--snapshot "$MENU_SNAPSHOT")
  local -a seen_in=()
  if [ "$action" = stop ]; then
    if [ -n "${PULSAR_MENU_PARENT:-}" ]; then stop_from_catalog stop "$spec"; return $?; fi
    # As the inventory menu does, refresh what runs before asking, so the
    # question names the nodes the service runs on now. A one-node service
    # this capture saw on one confirmed node needs no machine question; after
    # a failed refresh the question stays.
    check_running_services "$ROW_JSON" || return $?
    [ "$LIVE_REFRESHED" = 0 ] || seen_in=(--live "$LIVE_FILE")
  fi
  # Live status asks no machine: status uses the service's recorded node.
  case "$action" in
    acquire)
      live_args
      MENU_NODE=$(select_node "$action" "$spec" "${FILES_ARGS[@]}") || { rc=$?; return "$rc"; } ;;
    restore|move) MENU_NODE=$(select_node "$action" "$spec") || { rc=$?; return "$rc"; } ;;
    prepare|start|stop|observe|audit|check|readiness|image-check|image-stage)
      if [ "$RECIPE_NODES" -eq 1 ]; then
        MENU_NODE=$(select_node "$action" "$spec" "${seen_in[@]}") || { rc=$?; return "$rc"; }
      fi ;;
  esac
  [ -z "$MENU_NODE" ] || args+=(--node "$MENU_NODE")
  if [ "$BROWSE_PAGE" = 1 ]; then
    case "$action" in
      check|audit|verify)
        printf '%s' "$ROW_JSON" | catalog_menu scope --spec-id "$spec" --action "$action" \
          ${MENU_NODE:+--node "$MENU_NODE"} || { HOLD_SCREEN=1; return 1; } ;;
    esac
  fi
  case "$action" in
    check) run_operation check "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/model-library.sh" check "$spec" "${args[@]}" ;;
    status) run_operation status "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/status.sh" "$spec" "${args[@]}" ;;
    verify) run_operation verify "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/model-library.sh" archive verify "$spec" ;;
    readiness) check_launch_prerequisites "$label" "$spec" "${args[@]}" ;;
    image-check) run_operation image-check "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/pulsar" image check "$spec" "${args[@]}" ;;
    image-stage) stage_catalog_image "$label" "$spec" "${args[@]}" ;;
    # Read-only, so nothing to confirm; a failure is held on screen to read.
    logs)
      rc=0
      if [ "$spec" = "$CATALOG_SERVICE_SPEC" ]; then
        selected_service_logs "$CATALOG_SERVICE_FILE" "$spec" || rc=$?
        [ "$rc" = 0 ] || CATALOG_RAN=1
      else
        page_output "Reading service logs…" "$REPO_DIR/pulsar" logs "$spec" || rc=$?
      fi
      [ "$rc" -ne 130 ] || return 130
      [ "$rc" = 0 ] || HOLD_SCREEN=1 ;;
    observe)
      page_output "Verifying the running service on every rank…" "$REPO_DIR/pulsar" observe "$spec" "${args[@]}" \
        || { rc=$?; [ "$rc" -ne 130 ] || return 130; HOLD_SCREEN=1; } ;;
    audit)
      page_output "Hashing every prepared file; this can take many minutes…" \
        "$REPO_DIR/pulsar" model info "$spec" --full "${args[@]}" \
        || { rc=$?; [ "$rc" -ne 130 ] || return 130; HOLD_SCREEN=1; } ;;
    start)
      rc=0
      ask_start "$label" "$spec" "${args[@]}" || rc=$?
      start_until_done "$rc" "$MENU_NODE" "$MENU_SNAPSHOT" "$label" "$spec" "${args[@]}" ;;
    stop)
      # The inventory was refreshed before the node step. After a failed
      # refresh the question names only where Stop acts.
      local -a scope=()
      live_args
      [ "$LIVE_REFRESHED" = 0 ] || scope=("${LIVE_ARGS[@]}")
      question=$(printf '%s' "$ROW_JSON" | catalog_menu confirm --spec-id "$spec" --action stop \
        ${MENU_NODE:+--node "$MENU_NODE"} "${scope[@]}") || return 0
      confirm "$question" no || { rc=$?; echo 'Nothing changed.'; return "$rc"; }
      run_operation stop "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/down.sh" "$spec" "${args[@]}" ;;
    archive)
      plan_and_confirm archive "$label" "$spec" archive create "$spec" "${args[@]}" || return $?
      run_operation archive "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/model-library.sh" archive create "$spec" "${args[@]}" --yes ;;
    *)
      plan_and_confirm "$action" "$label" "$spec" "$action" "$spec" "${args[@]}" || return $?
      run_operation "$action" "$label" "$spec" "$RECIPE_MODEL" "$REPO_DIR/scripts/model-library.sh" "$action" "$spec" "${args[@]}" --yes ;;
  esac
}

# read_cards — reads the catalog list (catalog_menu cards) on stdin into
# CARD_IDS and CARD_OPTIONS, one menu option per spec, and CARD_OBSERVED, the
# line dating a captured service inventory. A model's heading becomes the
# first line of its next spec's option; a gap ends that model's last option
# with an empty line. Lines keep their leading spaces: they are at their
# screen columns.
CARD_IDS=() CARD_OPTIONS=() CARD_OBSERVED=""
read_cards() {
  local line kind text heading=""
  CARD_IDS=() CARD_OPTIONS=() CARD_OBSERVED="" CARD_QUERY="" CARD_COUNTS=()
  while IFS= read -r line; do
    kind=${line%%$'\t'*} text=${line#*$'\t'}
    case "$kind" in
      observed) CARD_OBSERVED=$text ;;
      search) CARD_QUERY=$text ;;
      machines) CARD_COUNTS+=("$text") ;;
      heading) heading=$text ;;
      spec)
        CARD_IDS+=("${text%%$'\t'*}")
        CARD_OPTIONS+=("${heading:+$heading$'\n'}${text#*$'\t'}")
        heading="" ;;
      line) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n'"$text" ;;
      gap) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n' ;;
    esac
  done
}

# The Home recipe frame can scroll even a one-line report off the screen.
# Standalone commands keep the usual pager threshold.
recipe_report() {
  if [ "$BROWSE_PAGE" = 1 ]; then
    _UI_PAGER_LINES=0 page_output "" "$@"
  else
    page_output "" "$@"
  fi
}

# Compare two existing catalog specs through the canonical public comparator.
compare_catalog_spec() {
  local spec="$1" result rows index rc caption="Compare catalog specs" details="Show details"
  if [ "$BROWSE_PAGE" = 1 ]; then caption="Compare recipes"; details="View recipe"; fi
  local -a ids=() labels=() options=()
  [ "$BROWSE_PAGE" = 0 ] || options+=(--browse)
  result=$(catalog list --json) || { [ "$?" != 130 ] || return 130; return 0; }
  rows=$(printf '%s' "$result" | catalog_menu cards --compare-with "$spec" "${options[@]}") || { [ "$?" != 130 ] || return 130; return 0; }
  read_cards <<<"$rows"
  ids=("${CARD_IDS[@]}") labels=("${CARD_OPTIONS[@]}")
  if [ "${#ids[@]}" -eq 0 ]; then
    recipe_report printf 'No other catalog spec supports comparison. %s remains available.\n' "$details" || return $?
    return 0
  fi
  index=$(_UI_MENU_PATH="${2:+$2 › $caption}" _UI_KEEP_PARENT=1 \
    choose_index "Compare the selected spec with another catalog spec" "${labels[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$index" -lt "${#ids[@]}" ] || return 0
  recipe_report bash -c 'printf "Selected spec: %s\nCompared with: %s\n\n" "$1" "$2"; shift 2; exec "$@"' _ \
    "$spec" "${ids[$index]}" "$REPO_DIR/pulsar" spec compare --before "$REPO_DIR/releases/$spec.json" \
    --after "$REPO_DIR/releases/${ids[$index]}.json" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
}

# operation_label CHOICE — the operation's name in a recipe choice, without
# the effect after " — " or the "(suggested)" mark.
operation_label() {
  local label="${1%% — *}"
  printf '%s\n' "${label% (suggested)}"
}

# The recipe and its submenus share the same eligibility and snapshot
# choices. Back returns 1 to the calling menu. A completed action returns 0
# all the way to the recipe so its evidence and suggestion can be rebuilt.
recipe_group() {
  local group="$1" spec="$2" parent="$3" depth="$4" caption_title caption path="" start=""
  local kind category key label index rc
  local -a operations=() choices=()
  case "$group" in
    verify) caption="Verify files" ;;
    advanced) caption="Advanced operations" ;;
    launch) caption="Launch options" ;;
    storage) caption="Storage and archive" ;;
    *) return 1 ;;
  esac
  caption_title=$caption
  if [[ $group = launch && $BROWSE_PAGE = 0 ]]; then caption_title="Launch options for the selected catalog spec"; fi
  [ -z "$parent" ] || path="$parent › $caption"
  while IFS=$'\t' read -r kind category key label; do
    [[ $kind = option && $category = "$group" ]] || continue
    operations+=("$key"); choices+=("$label")
  done <<<"$VIEW"
  if [ "$group" = advanced ]; then
    if [ "$has_launch" = 1 ]; then choices+=("Launch options…"); operations+=(launch_group); fi
    if [ "$has_storage" = 1 ]; then choices+=("Storage and archive…"); operations+=(storage_group); fi
  fi
  while true; do
    index=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT="$depth" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "$caption_title" "${choices[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 1; }
    [ "$index" -lt "${#operations[@]}" ] || return 1
    [ -z "$path" ] || start=$index
    rc=0 key=${operations[$index]}
    case "$key" in
      launch_group|storage_group)
        recipe_group "${key%_group}" "$spec" "$path" "$((depth + 1))" || rc=$? ;;
      *) perform "$key" "$(operation_label "${choices[$index]}")" "$spec" "$path" "$((depth + 1))" || rc=$? ;;
    esac
    [ "$rc" = 1 ] || return "$rc"
  done
}

# Both menus use the recipe header and action list as one report. Never
# offer actions from a failed read or a report cut short before its last row.
load_recipe_view() {
  local spec="$1" rc=0
  shift
  ROW_JSON=$(catalog show "$spec" --json) || rc=$?
  if [ "$rc" = 0 ]; then
    live_args
    VIEW=$(printf '%s' "$ROW_JSON" | catalog_menu view --spec-id "$spec" \
      --repo-root "$REPO_DIR" --archive-location "$(archive_location)" "$@" "${LIVE_ARGS[@]}" \
      ${LAST_RESULT[$spec]:+--after "${LAST_RESULT[$spec]}"} ${LAST_AT[$spec]:+--after-at "${LAST_AT[$spec]}"}) || rc=$?
  fi
  [ "$rc" != 130 ] || return 130
  if [[ $rc = 0 && $VIEW = recipe$'\t'*$'\nheader\t'*$'\ncomplete\t'"$spec" ]]; then return 0; fi
  printf 'Pulsar could not read the selected recipe.\n' >&2
  if [ "$BROWSE_PAGE" = 1 ]; then wait_continue "Recipe unavailable" || return $?; fi
  return 1
}

# recipe_menu SPEC [READ_ONLY [PARENT]] — loops over one selected spec until Back.
recipe_menu() {
  local spec="$1" read_only="${2:-0}" kind a b c index rc default group title="Choose one operation"
  local parent="${3:-}" path="" focus="" has_launch has_storage home_rows=0 columns above
  local -a view_args=() keys=() guide=() gaps=()
  local guided reference=0
  if [ "$read_only" = 1 ]; then view_args+=(--read-only); title="Catalog spec (read-only)"; fi
  if [ "$BROWSE_PAGE" = 1 ]; then
    view_args+=(--browse)
    title="Selected recipe"
    [ "$read_only" = 0 ] || title+=" (read-only)"
  fi
  local -a header=() next=() frame=() main=() main_labels=()
  local -a labels=()
  local rows
  while true; do
    load_recipe_view "$spec" "${view_args[@]}" || return $?
    header=(); next=(); main=(); main_labels=(); has_launch=0 has_storage=0 default="" guided=0
    while IFS=$'\t' read -r kind a b c; do
      case "$kind" in
        recipe) RECIPE_NODES="$a"; RECIPE_MODEL="$b" ;;
        guided) guided=1 ;;
        reference)
          # A guided action discards stale service data. Keep the warning
          # about the recipe we came from until we leave this catalog entry.
          if [ "$reference" = 0 ]; then view_args+=(--reference-results); reference=1; fi ;;
        header) header+=("$a") ;;
        next) next+=("$a") ;;
        option)
          if [ "$a" = main ]; then main+=("$b"); main_labels+=("$c")
          elif [ "$a" = launch ]; then has_launch=1
          elif [ "$a" = storage ]; then has_storage=1; fi ;;
        suggest)
          for index in "${!main[@]}"; do [ "${main[$index]}" != "$a" ] || default="$index"; done ;;
      esac
    done <<<"$VIEW"
    if [[ $BROWSE_PAGE = 1 && $read_only = 1 ]]; then
      labels=("View recipe" "Published results" "Compare recipes…" "Back")
      keys=(details results compare back)
      default=0
    elif [ "$BROWSE_PAGE" = 1 ]; then
      labels=() keys=()
      if [ "$guided" = 1 ]; then
        labels+=("Serve model…" "Prepare without starting…"); keys+=(serve ready)
      fi
      # Repeated Enter in a local browser opens only local recipe details.
      default=${#keys[@]}
      labels+=("View recipe" "Published results" "Compare recipes…" "Verify files…")
      keys+=(details results compare verify_group)
      if [ "$guided" = 1 ]; then labels+=("Diagnose startup problems…"); keys+=(diagnose); fi
      labels+=("Advanced operations…" "Back"); keys+=(advanced_group back)
    else
      labels=("${main_labels[@]}")
      keys=("${main[@]}")
      if [ "$has_launch" = 1 ]; then labels+=("Launch options…"); keys+=(launch_group); fi
      if [ "$has_storage" = 1 ]; then labels+=("Storage and archive…"); keys+=(storage_group); fi
      labels+=("Show details" "Published results" "Compare catalog specs" "Back")
      keys+=(details results compare back)
    fi
    if [ -n "$parent" ]; then
      path="$parent › $RECIPE_MODEL"
      [[ $parent != "Home › "*" › "* ]] || home_rows=1
      [ "$read_only" = 0 ] || path+=" (read-only)"
      for index in "${!keys[@]}"; do
        if [ "${keys[$index]}" = "$focus" ]; then default=$index; break; fi
      done
    fi
    # Next is the frame's last line. When the frame (with its border and the
    # blank line above) and every choice (with Gum's 5 rows) don't fit the
    # terminal, the frame keeps only its first line and Next.
    frame=("${header[@]}" "${next[@]}")
    if rows=$(_ui_terminal_rows) \
        && [ $(( ${#frame[@]} + 3 + ${#labels[@]} + home_rows + 5 )) -gt "$rows" ]; then
      frame=("${header[0]}" "${next[@]}")
    fi
    # The text renderer uses at least 32 columns. The frame adds four.
    # On short screens reserve the selected spec before Gum lays out pages.
    columns=$(_ui_terminal_columns) || columns=80
    above=""
    if ((columns < 36)) || [[ -n $rows && $rows -le 14 ]]; then
      if [[ -n $rows ]] && ((${#frame[@]} + 9 > rows)); then frame=("${header[0]}"); fi
      printf '%s\n' "${frame[@]}"
      above=${#frame[@]}
    else
      echo
      printf '%s\n' "${frame[@]}" | emit_frame
    fi
    # Reserve the frame before paging, even when the recipe title wraps.
    # Optional gaps belong to the preceding choice, never a new cursor stop.
    gaps=()
    if [[ $BROWSE_PAGE = 1 && -n $rows ]] && ((columns >= 32)); then
      above=${above:-$((${#frame[@]} + 3))}
      for index in "${!keys[@]}"; do
        case "${keys[$index]}" in
          ready|verify_group|advanced_group) gaps+=("$index") ;;
          compare) [ "$read_only" = 0 ] || gaps+=("$index") ;;
        esac
      done
      for index in "${gaps[@]}"; do labels[index]+=$'\n'; done
    fi
    index=$(_UI_MENU_PATH="$path" _UI_CHOOSE_ABOVE="$above" _UI_OPTIONAL_GAPS="${#gaps[@]}" \
      PULSAR_CHOOSE_DEFAULT="$default" choose_index "$title" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    if [[ $read_only = 0 && $index -lt ${#main[@]} ]]; then
      # An operation can change the suggested next step. A cancelled
      # choice returns to the operation which opened it.
      rc=0 focus=""
      perform "${main[$index]}" "$(operation_label "${main_labels[$index]}")" "$spec" "$path" || rc=$?
      [[ $rc != 90 && $rc != 130 ]] || return "$rc"
      if [[ -n $path && $rc = 1 ]]; then focus=${keys[$index]}; fi
      continue
    fi
    group="${keys[$index]}"
    focus=$group
    case "$group" in
      serve|ready|diagnose)
        case "$group" in
          serve) guide=("$REPO_DIR/scripts/serve-menu.sh") ;;
          ready) guide=("$REPO_DIR/scripts/serve-menu.sh" --ready) ;;
          diagnose) guide=("$REPO_DIR/scripts/why-not-start.sh") ;;
        esac
        rc=0
        PULSAR_MENU_PARENT="$path" "${guide[@]}" --selected-spec "$spec" || rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
        if [ "$rc" = 4 ]; then discard_catalog_observations; fi ;;
      verify_group|advanced_group|launch_group|storage_group)
        rc=0
        recipe_group "${group%_group}" "$spec" "$path" 1 || rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
        [ "$rc" = 1 ] || focus="" ;;
      details)
        recipe_report python3 -m model_library.catalog show "$spec" || { rc=$?; [ "$rc" -ne 130 ] || return 130; } ;;
      results)
        if [ "$reference" = 1 ]; then
          recipe_report bash -c '
            printf "Modified recipe. Published results are for the selected catalog spec only.\n\n" \
              | python3 -m scripts.terminal_format --text || exit $?
            exec python3 -m model_library.catalog results "$1"' _ "$spec" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
        else
          recipe_report python3 -m model_library.catalog results "$spec" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
        fi ;;
      compare) compare_catalog_spec "$spec" "$path" || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; } ;;
      *) return 0 ;;
    esac
  done
}

browse() {
  # shellcheck source=ui.sh
  . "$REPO_DIR/scripts/ui.sh"
  require_gum "the catalog menu" "./pulsar models list" "browse the catalog" \
    "./pulsar models show SPEC" "one spec's saved details" "./pulsar models check SPEC" "refresh its saved file records"
  ui_keep_styles
  local read_only="${1:-0}" result index rc observed cards title="Select a catalog spec"
  local rows columns above
  [ "$read_only" = 0 ] || title+=" (read-only)"
  local path="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Browse catalog}" location="" focus="" default
  if [ -n "$path" ]; then
    location=$path
    [ "$read_only" = 0 ] || location+=" (read-only)"
  fi
  local FILTER_MODEL="" FILTER_MACHINES=0 RECIPE_INDEX=""
  local -a ids=() labels=() keys=() filters=()
  while true; do
    result=$(catalog list --json) || return $?
    # A card per spec, grouped by model: the same saved state as models list,
    # plus services this session observed. The observed line dates that
    # observation.
    live_args
    if [[ -n $path && ( $read_only = 1 || $BROWSE_PAGE = 1 ) ]]; then
      filters=("--search=$FILTER_MODEL" --machines "$FILTER_MACHINES")
      [ "$BROWSE_PAGE" = 0 ] || filters+=(--browse)
    fi
    cards=$(printf '%s' "$result" | catalog_menu cards "${LIVE_ARGS[@]}" "${filters[@]}") || return $?
    read_cards <<<"$cards"
    ids=("${CARD_IDS[@]}") labels=("${CARD_OPTIONS[@]}") observed=$CARD_OBSERVED
    if [[ ${#ids[@]} = 0 && -z $FILTER_MODEL && $FILTER_MACHINES = 0 ]]; then
      catalog list
      [ "$read_only" = 0 ] || return 0
    fi
    # Before setup the catalog stays saved records only: nothing probes nodes.
    keys=("${ids[@]}")
    if [ "$BROWSE_PAGE" = 1 ]; then
      if [ "$read_only" = 0 ]; then
        labels+=("Check running services" "Check model files on machines")
        keys+=(services files)
      fi
      labels+=("Status labels" "Back")
    else
      if [ "$read_only" = 0 ]; then
        labels+=("Check running services (service inventory)" "Model files and disk space (checks nodes now)")
        keys+=(services files)
      fi
      labels+=("What the labels mean" "Back")
    fi
    keys+=(legend back)
    # The list may change between visits. Find the same spec, never the
    # item which happened to take its row.
    default=""
    [ -n "$path" ] || default=${PULSAR_CHOOSE_DEFAULT:-}
    for index in "${!keys[@]}"; do
      if [ "${keys[$index]}" = "$focus" ]; then default=$index; break; fi
    done
    [ -z "$observed" ] || printf '\n%s\n' "$observed" | python3 -m scripts.terminal_format
    if [ "${#filters[@]}" -gt 0 ]; then
      above=""
      if [[ $BROWSE_PAGE = 1 && -z $observed && ${#ids[@]} -gt 0 ]] &&
         rows=$(_ui_terminal_rows) && columns=$(_ui_terminal_columns) && ((rows >= 24 && columns >= 40)); then
        if [[ -z $FILTER_MODEL && $FILTER_MACHINES = 0 ]]; then
          printf 'Showing all catalog specs\n'
        else
          printf 'Showing matching catalog specs\n'
        fi
        printf 'File information from saved observations\n'
        above=2
      fi
      _UI_CHOOSE_ABOVE="$above" choose_recipe_index "$title" "$location" "${default:-0}" "$CARD_QUERY" "${labels[@]}" \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      [ -n "$RECIPE_INDEX" ] || continue
      index=$RECIPE_INDEX
    else
      index=$(_UI_MENU_PATH="$location" PULSAR_CHOOSE_DEFAULT="$default" choose_index "$title" "${labels[@]}") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    fi
    if [ -n "$path" ]; then focus=${keys[$index]}; fi
    if [ "$index" -lt "${#ids[@]}" ]; then
      recipe_menu "${ids[$index]}" "$read_only" "$path" || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; }
      continue
    fi
    case "${keys[$index]:-back}" in
      services)
        check_running_services "$result" || return $?
        hold_screen || return $? ;;
      files)
        PULSAR_MENU_PARENT="$path" free_disk_space || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; } ;;
      legend)
        page_output "" "$REPO_DIR/pulsar" help labels || { rc=$?; [ "$rc" -ne 130 ] || return 130; } ;;
      *) return 0 ;;
    esac
  done
}

# reclaim_menu SPEC PARENT MANIFEST PREFIX — the recipe's own Stop, Unpin, Purge and Remove home, in
# that order and only where the recipe offers them; each runs with its usual
# preview and confirmation, so pins and container references still hold.
reclaim_menu() {
  local spec="$1" kind a b c index rc action path="" focus="" start="" OPERATION_RC prefix="$4"
  local -a header=() actions=() action_labels=() selected=()
  if [ "$BROWSE_PAGE" = 1 ]; then selected=(--browse --inventory-manifest "$3"); fi
  while true; do
    load_recipe_view "$spec" "${selected[@]}" || return $?
    header=(); actions=(); action_labels=()
    for action in stop unpin purge remove; do
      while IFS=$'\t' read -r kind a b c; do
        case "$kind" in
          recipe) RECIPE_NODES="$a"; RECIPE_MODEL="$b" ;;
          header) [ "$action" != stop ] || header+=("$a") ;;
          option) [ "$b" != "$action" ] || { actions+=("$b"); action_labels+=("$c"); } ;;
        esac
      done <<<"$VIEW"
    done
    echo
    printf '%s\n' "${header[@]}" | emit_frame
    if [ -n "$2" ]; then
      path="$2 › $RECIPE_MODEL [$prefix] › Free disk space"
      start=$(menu_position "$focus" "${actions[@]}")
    fi
    index=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT=1 PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Free disk space from this spec" "${action_labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ "$index" -lt "${#actions[@]}" ] || return 0
    focus=${actions[$index]}
    # A cancelled picker or preview leaves the captured files valid.
    # A command or a visit to Detailed inventory can change files.
    OPERATION_RC=-1
    perform "$focus" "$(operation_label "${action_labels[$index]}")" "$spec" "$path" 2 \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; }
    if [[ $OPERATION_RC -ge 0 || $FILES_REFRESH = 1 ]]; then
      FILES_REFRESH=1
      [ "$BROWSE_PAGE" = 0 ] || return 0
    fi
  done
}

# File inventory opens from Storage or an explicit catalog check. The
# standalone command keeps its original headings and actions.
file_inventory() {
  local columns
  if columns=$(_ui_terminal_columns); then
    COLUMNS=$columns python3 -m model_library.file_inventory "$@"
  else
    python3 -m model_library.file_inventory "$@"
  fi
}

FILES_REFRESH=0
files_snapshot_menu() {
  local snapshot="$1" index rc spec label prefix path="$2" start="" records
  local -a specs=() labels=() prefixes=()
  page_output "" python3 -m model_library.file_inventory render "${file_options[@]}" --file "$CATALOG_WORK/files.json" --snapshot "$snapshot" \
    || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
  records=$(file_inventory recipes "${file_options[@]}" --file "$CATALOG_WORK/files.json" --snapshot "$snapshot") || return $?
  while IFS=$'\t' read -r spec label prefix; do
    [ -n "$spec" ] || continue
    specs+=("$spec"); labels+=("$label"); prefixes+=("${prefix:-${spec:0:12}}")
  done <<<"$records"
  # Files no catalog spec uses have no cleanup here: the page above is the whole answer.
  [ "${#specs[@]}" -gt 0 ] || return 0
  # Standalone file management has always refreshed after the recipe.
  if [ "${#specs[@]}" -eq 1 ]; then
    reclaim_menu "${specs[0]}" "$path" "$snapshot" "${prefixes[0]}" || return $?
    [ -n "$path" ] || FILES_REFRESH=1
    return 0
  fi
  local selector="Clean up through which spec?"
  [ "$BROWSE_PAGE" = 0 ] || selector="Select associated spec"
  [ -z "$path" ] || path+=" › $selector"
  while true; do
    index=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT=1 PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "$selector" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ "$index" -lt "${#specs[@]}" ] || return 0
    reclaim_menu "${specs[$index]}" "$path" "$snapshot" "${prefixes[$index]}" || return $?
    [ -n "$path" ] || FILES_REFRESH=1
    [ "$FILES_REFRESH" -eq 0 ] || return 0
    start=$index
  done
}

free_disk_space() {
  local rc index snapshot label prefix focus="" start="" records
  local title="Model files and disk space" refresh="Refresh (checks nodes now)"
  local -a ids=() labels=() prefixes=() file_options=()
  if [ "$BROWSE_PAGE" = 1 ]; then
    title="File inventory" refresh="Refresh inventory"
    file_options=(--management)
  fi
  local path="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › $title}"
  catalog_work || return 0
  while true; do
    rc=0
    spin "Checking model files on every machine…" "$REPO_DIR/pulsar" model files --json \
      >"$CATALOG_WORK/files.json" || rc=$?
    [ "$rc" -ne 130 ] || return 130
    if [ "$rc" -ne 0 ]; then
      file_inventory render --file "$CATALOG_WORK/files.json" || :
      python3 -m scripts.terminal_format --status fail "Not observed" \
        "Model files could not be listed; see the reason above."
      wait_continue "Model files error" || return $?
      return 0
    fi
    # Read-only, but it takes the shared storage lock, so it runs after the
    # file scan, as the cluster overview does. A failure shows its reason on
    # the page; the files stay visible. Its stderr is kept out of the spinner.
    rc=0
    spin "Reading storage budgets…" bash -c '"$@" 2>"$0"' "$CATALOG_WORK/budget.err" \
      "$REPO_DIR/pulsar" model budget --json >"$CATALOG_WORK/budget.json" || rc=$?
    [ "$rc" -ne 130 ] || return 130
    while true; do
      page_output "" python3 -m model_library.file_inventory render "${file_options[@]}" --file "$CATALOG_WORK/files.json" --menu \
        --budget "$CATALOG_WORK/budget.json" \
        || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
      ids=(); labels=(); prefixes=()
      records=$(file_inventory choices "${file_options[@]}" --file "$CATALOG_WORK/files.json") || return $?
      while IFS=$'\t' read -r snapshot label prefix; do
        [ -n "$snapshot" ] || continue
        ids+=("$snapshot"); labels+=("$label"); prefixes+=("${prefix:-${snapshot:0:12}}")
      done <<<"$records"
      if [ -n "$path" ]; then
        start=0
        [ -z "$focus" ] || start=$(menu_position --or-back "$focus" "${ids[@]}" refresh back)
      fi
      index=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" \
        choose_index "$title" "${labels[@]}" "$refresh" "Back") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      if [ "$index" -lt "${#ids[@]}" ]; then
        FILES_REFRESH=0
        focus=${ids[$index]}
        files_snapshot_menu "$focus" "${path:+$path › File set [${prefixes[$index]}]}" \
          || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; }
        [ "$FILES_REFRESH" -eq 0 ] || break
      elif [ "$index" -eq "${#ids[@]}" ]; then
        break
      else
        return 0
      fi
    done
  done
}

# Open one recipe for a service or local model. The caller owns the return screen.
open_recipe() {
  local spec="$PULSAR_CATALOG_OPEN_SPEC" inventory="${PULSAR_CATALOG_INVENTORY:-}"
  local picker="${_PULSAR_CATALOG_PICKER:-0}" rc=0
  unset PULSAR_CATALOG_OPEN_SPEC PULSAR_CATALOG_INVENTORY _PULSAR_CATALOG_PICKER
  # shellcheck source=ui.sh
  . "$REPO_DIR/scripts/ui.sh"
  require_gum "the catalog menu" "./pulsar models show SPEC" "one spec's saved details"
  ui_keep_styles
  if [ -n "$inventory" ]; then
    if [ -s "$inventory" ] && catalog_work && cp -- "$inventory" "$CATALOG_WORK/selected.json"; then
      LIVE_FILE="$CATALOG_WORK/selected.json"
      if [ "$BROWSE_PAGE" = 1 ]; then
        CATALOG_SERVICE_SPEC="$spec" CATALOG_SERVICE_FILE="$LIVE_FILE"
      fi
    elif [ "$BROWSE_PAGE" = 1 ]; then
      printf 'Selected service unavailable. Refresh service information.\n' | python3 -m scripts.terminal_format --text
      wait_continue "Running services" || return $?
      return 4
    fi
  fi
  recipe_menu "$spec" 0 "${PULSAR_MENU_PARENT:-}" || rc=$?
  [[ $rc = 0 || $rc = 1 ]] || return "$rc"
  # A failed local read invalidates the recipe picker, not the service
  # inventory. A command that ran still requires a fresh capture.
  if [[ $rc = 1 && $CATALOG_RAN = 0 && -z $inventory ]]; then return 1; fi
  if [[ $BROWSE_PAGE = 1 && $CATALOG_RAN = 1 && ( -n $inventory || $picker = 1 ) ]]; then return 4; fi
  return 0
}

command="${1:-}"
[ $# -eq 0 ] || shift
case "$command" in
  "")
    if [ -t 0 ]; then
      # shellcheck source=ui.sh
      . "$REPO_DIR/scripts/ui.sh"
      if gum_available; then browse; else
        # Asked for no menu by name: show the same saved state as a list.
        printf 'warning: the catalog menu needs Gum on this terminal; showing pulsar models list\n' >&2
        catalog list
      fi
    else catalog list; fi ;;
  menu)
    for arg in "$@"; do
      [ "$arg" != --json ] || { echo "error: the catalog menu is interactive; use ./pulsar models list --json" >&2; exit 2; }
    done
    read_only=0
    if [ "${1:-}" = --read-only ]; then
      read_only=1
      # Home shares the catalog's browsing labels before setup. The
      # read-only flag still determines every available action.
      [ -z "${PULSAR_MENU_PARENT:-}" ] || BROWSE_PAGE=1
      shift
    fi
    [ $# -eq 0 ] || { echo "error: use ./pulsar models menu [--read-only], or ./pulsar models list --json" >&2; exit 2; }
    if [ -n "${PULSAR_CATALOG_OPEN_SPEC:-}" ] && [ "$read_only" = 0 ]; then open_recipe; else browse "$read_only"; fi ;;
  files)
    [ $# -eq 0 ] || { echo "error: use ./pulsar models files for the menu or ./pulsar model files --json" >&2; exit 2; }
    . "$REPO_DIR/scripts/ui.sh"
    require_gum "model files and disk space" "./pulsar model files" "model placement across all confirmed nodes"
    ui_keep_styles
    [ -z "${PULSAR_MENU_PARENT:-}" ] || BROWSE_PAGE=1
    free_disk_space ;;
  list|show|results) catalog "$command" "$@" ;;
  check) exec "$REPO_DIR/scripts/model-library.sh" check "$@" ;;
  --json) catalog list --json "$@" ;;
  --help|-h|help) catalog --help ;;
  *) echo 'usage: pulsar models list|show SPEC|results SPEC|check SPEC|files|menu [--read-only]' >&2; exit 2 ;;
esac
