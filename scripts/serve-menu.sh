#!/usr/bin/env bash
# Serve a model… (home menu): review the plan, then any required stop.
#
# 1. The cluster change check: one discovery (./pulsar topology detect --json,
#    which saves the changes noticed) unless the saved record is for the saved
#    membership and under ten minutes old. No change, or only nodes the
#    operator kept as only down: straight to the list. A change: the Review
#    screen (scripts/cluster-review.sh --serve) with Serve on the cluster as
#    saved and, while a service runs, Stop it, save the change, then continue.
# 2. The list: each recipe with one readiness phrase (scripts/serve_plan.py
#    list), from saved records and one service inventory, reused while it is
#    under a minute old.
# 3. A one-node recipe asks which machine serves it, among those that pass the
#    Docker and cold-start memory checks, recommending an idle one. A two-node
#    recipe on a saved ring asks which two neighbours serve
#    it, starting on this machine and its rank-1 neighbour, the order Start
#    uses when no machines are named; the plan then names the pair to
#    Prepare, the image and Start (--placement-nodes) unless it is that order.
#    Any other multi-node recipe serves on the saved node order, as Start does.
# 4. The plan: the previews that can run now, composed into ordered steps
#    (scripts/serve_plan.py compose). Cancel first, then Go ahead, Get it
#    ready but do not start, Change… and Details.
# 5. The run: each step runs its own preview first and stops the run when it
#    is blocked or would do what the plan did not say. A step that fails or is
#    interrupted ends the run; the outcome names the commands that ran.
#
# Running services… opens it in two more ways, sharing its service inventory
# (--inventory FILE --inventory-at EPOCH; on exit FILE.at holds the capture's
# time, 0 once a Stop or Start made it stale):
#   --switch-from SPEC  Switch to another model…: the list, then a plan that
#                       stops that service directly before Start, wherever it
#                       runs (serve_plan.py compose --stop).
#   --restart SPEC [--node NODE_ID]
#                       Restart…: no change check and no list; a plan of Stop
#                       then Start of that recipe on the nodes it runs on.
# Models and disk space… opens it as Get a model with a recipe ready to serve…:
#   --ready             the same change check, list and plan, composed
#                       without its Stop and Start (serve_plan.py compose
#                       --ready-only); it exits 4 when the plan ran.
# The plan lists the image and any conflicting services. From Home, Stop
# needs separate approval. Nothing here passes --replace or --pull-image. Only the
# outcome of a Start refused for nothing but its memory warning offers Start
# with --accept-memory-warn, as a choice of its own.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"
require_gum "Serve a model…" \
  "./pulsar topology detect" "look for changes to the cluster first" \
  "./pulsar models list" "each recipe's saved state" \
  "./pulsar model acquire SPEC --node NODE --plan" "download preview; then --yes" \
  "./pulsar model restore SPEC --node NODE --plan" "restore preview; then --yes" \
  "./pulsar model prepare SPEC --plan" "copy preview; then --yes" \
  "./pulsar image stage SPEC --plan" "serving image preview, a copy from this machine; then --yes" \
  "./pulsar image stage SPEC --pull --plan" "or a pull from its registry; then --yes" \
  "./pulsar stop SPEC" "stop the service in the way" \
  "./pulsar start SPEC --dry-run" "Start's checks; then start it" \
  "./pulsar spec compare --before releases/SPEC.json --after releases/OTHER.json" "compare two recipes"
ui_keep_styles

MODE=serve SWITCH_FROM="" RESTART_SPEC="" REQUESTED_NODE="" SHARED="" SHARED_AT=0 SELECTED_SPEC=""
DIAGNOSIS_TARGET=${_PULSAR_DIAGNOSIS_TARGET:-}
unset _PULSAR_DIAGNOSIS_TARGET
usage() { printf 'error: %s\n' "$1" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --switch-from) [ -n "${2:-}" ] || usage "--switch-from needs a spec ID"; MODE=switch SWITCH_FROM=$2; shift ;;
    --restart) [ -n "${2:-}" ] || usage "--restart needs a spec ID"; MODE=restart RESTART_SPEC=$2; shift ;;
    --ready) MODE=ready ;;
    --selected-spec)
      [[ -z $SELECTED_SPEC && ${2:-} =~ ^[a-f0-9]{64}$ ]] || usage "choose one exact catalog spec"
      SELECTED_SPEC=$2; shift ;;
    --node) [ -n "${2:-}" ] || usage "--node needs a node ID"; REQUESTED_NODE=$2; shift ;;
    --inventory) [ -n "${2:-}" ] || usage "--inventory needs a file"; SHARED=$2; shift ;;
    --inventory-at) [[ "${2:-}" =~ ^[0-9]+$ ]] || usage "--inventory-at needs a time"; SHARED_AT=$2; shift ;;
    *) usage "unknown argument: $1" ;;
  esac
  shift
done
# The list's and the plan's title; Review's flag and its way on without a save.
REVIEW=--serve AS_SAVED="Serve on the cluster as saved"
[ "$MODE" != ready ] || REVIEW=--ready AS_SAVED="Get it ready on the cluster as saved"
case "$MODE" in
  switch) TITLE="Switch to another model" ;;
  restart) TITLE="Restart a service" ;;
  ready) TITLE="Get a model ready" ;;
  *) TITLE="Serve a model" ;;
esac
if [ -n "$SELECTED_SPEC" ]; then
  [[ -n ${PULSAR_MENU_PARENT:-} && ( $MODE = serve || $MODE = ready ) ]] || usage "invalid catalog route"
  TITLE="Serve model"
  [ "$MODE" != ready ] || TITLE="Prepare without starting"
fi
SERVE_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › $TITLE}"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-serve.XXXXXX")
# A shared capture tells Running services… whether it is still current.
trap 'rm -rf -- "$WORK"; [ -z "$SHARED" ] || printf "%s\n" "$INVENTORY_AT" >"$SHARED.at"' EXIT
# The width is read once, before any capture: a captured stdout hides the terminal.
COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
serve_plan() { python3 -m scripts.serve_plan "$@" --repo-root "$REPO_DIR" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"}; }
text() { python3 -m scripts.terminal_format --text; }
same_as() { python3 -m scripts.terminal_format --same-as "$1"; }

# resolve COMMAND...: prints the composed command one argument per line, with
# ./pulsar as this checkout's.
COMMAND=()
resolve() {
  COMMAND=("$@")
  [ "${COMMAND[0]:-}" != ./pulsar ] || COMMAND[0]="$REPO_DIR/pulsar"
}

# One service inventory, reused while it is under a minute old and no Stop or
# Start ran since. A failed capture leaves INVENTORY_ERROR, and the plan says
# what runs is unknown.
INVENTORY="${SHARED:-$WORK/inventory.json}" INVENTORY_AT=$SHARED_AT INVENTORY_ERROR=""
capture_inventory() {
  local now rc=0
  now=$(date +%s)
  if [ -s "$INVENTORY" ] && [ "$INVENTORY_AT" -gt 0 ] && [ $((now - INVENTORY_AT)) -lt 60 ]; then return 0; fi
  spin "Checking running services on every machine…" bash -c '"$@" 2>"$0"' "$WORK/inventory.err" \
    "$REPO_DIR/pulsar" inventory --json >"$INVENTORY.next" || rc=$?
  keep_interrupt "$rc" || return 130
  # A successful partial inventory still names each unobserved machine.
  # A failed collector cannot make a Home plan runnable, even with valid JSON.
  if [[ -z $SERVE_PATH || $rc = 0 ]] && python3 -c \
      'import json,sys; d=json.load(open(sys.argv[1])); assert isinstance(d,dict) and "services" in d' \
      "$INVENTORY.next" 2>/dev/null; then
    mv -f -- "$INVENTORY.next" "$INVENTORY"
    INVENTORY_AT=$now INVENTORY_ERROR=""
  else
    rm -f -- "$INVENTORY.next" "$INVENTORY"
    INVENTORY_AT=0 INVENTORY_ERROR="the service inventory exited $rc without a readable result"
    if [[ -n $SERVE_PATH && $rc != 0 ]]; then INVENTORY_ERROR="the service inventory exited $rc"; fi
  fi
}
forget_inventory() { INVENTORY_AT=0; }
inventory_args() {
  if [ -n "$INVENTORY_ERROR" ]; then printf '%s\n' --inventory-error "$INVENTORY_ERROR"
  else printf '%s\n' --inventory "$INVENTORY"; fi
}

# ---------------------------------------------------------------------------
# 1. The cluster change check
# ---------------------------------------------------------------------------

# entry_check: 0 to go on to the list, 1 to go back, 90 for Home, 130 on Ctrl-C.
entry_check() {
  local state rc=0 choice
  state=$(serve_plan entry) || { keep_interrupt || return 130; state=not-checked; }
  if [ "$state" = discover ]; then
    spin "Checking the cluster for changes…" bash -c '"$@" >/dev/null 2>"$0"' "$WORK/detect.err" \
      "$REPO_DIR/pulsar" topology detect --json || rc=$?
    keep_interrupt "$rc" || return 130
    state=$(serve_plan entry --discovered) || { keep_interrupt || return 130; state=not-checked; }
  fi
  capture_inventory || return $?
  while true; do
    case "$state" in
      unchanged|kept) return 0 ;;
      not-checked)
        echo
        serve_plan entry --explain || { keep_interrupt || return 130; }
        choice=$(PULSAR_CHOOSE_DEFAULT=1 choose_index "$TITLE" "$AS_SAVED" "Back") \
          || { rc=$?; keep_interrupt "$rc" || return 130; return 1; }
        [ "$choice" = 0 ] || return 1
        return 0 ;;
      *)
        rc=0
        # Review can save different members, even when the operator goes Back later.
        DISCARD_CAPTURE=1
        "$REPO_DIR/scripts/cluster-review.sh" "$REVIEW" --stop-review 3>"$WORK/discovery" || rc=$?
        case "$rc" in
          90|130) return "$rc" ;;
          20) return 0 ;;
          # Get a model ready starts nothing, so it never stops a service to save a change.
          21) [ "$MODE" != ready ] || return 1; stop_save_continue; return $? ;;
          0)
            # A save or a kept answer leaves nothing to review; Back leaves the change.
            state=$(serve_plan entry --discovered) || { keep_interrupt || return 130; state=not-checked; }
            case "$state" in unchanged|kept) forget_inventory; capture_inventory || return $?; return 0 ;; esac
            return 1 ;;
          *) return 1 ;;
        esac ;;
    esac
  done
}

# stop_save_continue: Stop every running Pulsar service, save the change and
# record the nodes' SSH identities, each with its own question where it has
# one, then go on to the list, whose plan copies again where needed and starts.
stop_save_continue() {
  local conf name hosts PLAN_CHOICE rc=0 nodes index rows options state discovery
  local -a confs=() names=() refused=() flags=() services=()
  # A partial list or removal option cannot authorize a stop or membership save.
  rows=$("$REPO_DIR/pulsar" models list --json 2>/dev/null | serve_plan running --inventory "$INVENTORY") || rc=$?
  discovery=$(<"$WORK/discovery") || return 1
  if [ "$rc" = 0 ]; then options=$(serve_plan entry --save-flags --reviewed "$discovery") || rc=$?; fi
  keep_interrupt "$rc" || return 130
  if [[ $rc != 0 || ( $options != save && $options != --remove-missing ) ]]; then
    printf '\nThe membership plan could not be read. Nothing was stopped or saved.\n' | text
    wait_continue "Not saved" || return $?
    return 1
  fi
  while IFS=$'\t' read -r conf name hosts; do
    [ -n "$conf" ] || continue
    if [ "$conf" = refused ]; then refused+=("$name"); continue; fi
    if [[ ! $conf =~ ^[a-f0-9]{64}$ || ! $name =~ [^[:space:]] || ! $hosts =~ [^[:space:]] ]]; then
      refused+=("the service list is incomplete")
      break
    fi
    confs+=("$conf"); names+=("$name"); services+=(--service "$name" "$hosts")
  done <<<"$rows"
  if [ "${#refused[@]}" -gt 0 ] || [ "${#confs[@]}" -eq 0 ]; then
    { echo; printf '✗ Pulsar cannot stop what runs from here: %s\n' "${refused[*]:-no running service was identified}"; } | text
    wait_continue "Not saved" || return $?
    return 1
  fi
  [ "$options" = save ] || flags+=("$options")
  local action="Go ahead"
  [ -z "$SERVE_PATH" ] || action="Stop services and save membership"
  review_plan "Stop, save, then continue" 2 "Cancel" "$action" \
    python3 -m scripts.serve_plan save-plan --repo-root "$REPO_DIR" "${services[@]}" "${flags[@]}" \
    || { rc=$?; keep_interrupt "$rc" || return 130; return 1; }
  [ "$PLAN_CHOICE" = 1 ] || return 1
  if [ -n "$SERVE_PATH" ]; then
    reviewed_stop --reference "$INVENTORY" --discovery "$discovery" membership "${confs[@]}" || rc=$?
    forget_inventory
    keep_interrupt "$rc" || return 130
    if [ "$rc" -ne 0 ]; then
      printf '\nThe cluster was not saved. Check the services and review the change again.\n' | text
      wait_continue "Not saved" || return $?
      return 1
    fi
  else
    for index in "${!confs[@]}"; do
      rc=0
      "$REPO_DIR/pulsar" stop "${confs[$index]}" || rc=$?
      forget_inventory
      keep_interrupt "$rc" || return 130
      if [ "$rc" -ne 0 ]; then
        printf '\n✗ %s was not stopped; the reason is above. The cluster was not saved.\n' "${names[$index]}" | text
        wait_continue "Not saved" || return $?
        return 1
      fi
    done
  fi
  rc=0
  # A declined save and a concurrent writer can leave valid membership on disk.
  # Use the same distinct cancellation result as guided setup.
  _PULSAR_SETUP_CONFIGURE=1 "$REPO_DIR/pulsar" topology configure "${flags[@]}" || rc=$?
  if [ "$rc" = 125 ]; then
    printf '\nSave cancelled. Pulsar stopped %s. Review the cluster before serving again.\n' "${names[*]}" | text
    wait_continue "Not saved" || return $?
    return 1
  fi
  if [ "$rc" = 0 ]; then state=$(serve_plan entry --discovered) || rc=$?; fi
  if [ "$rc" = 0 ]; then nodes=$(python3 -m scripts.cluster_status node-count --repo-root "$REPO_DIR") || rc=$?; fi
  keep_interrupt "$rc" || return 130
  if [[ $rc != 0 || ! $state =~ ^(unchanged|kept|not-checked)$ || ! $nodes =~ ^[1-9][0-9]*$ ]]; then
    printf '\nPulsar stopped %s but could not confirm the saved membership. Review the cluster before serving again.\n' \
      "${names[*]}" | text
    wait_continue "Check membership" || return $?
    return 1
  fi
  if [ "$nodes" -gt 1 ]; then
    rc=0
    "$REPO_DIR/pulsar" ssh-trust enroll || rc=$?
    keep_interrupt "$rc" || return 130
    [ "$rc" -eq 0 ] || printf '\n✗ The SSH identities were not recorded; the reason is above.\n' | text
  fi
  printf '\nThe cluster is saved. Choose the model to serve.\n' | text
  capture_inventory || return $?
  return 0
}

# ---------------------------------------------------------------------------
# 2. and 3. The list and the machine question
# ---------------------------------------------------------------------------

# read_cards — read the list's KIND<TAB>TEXT lines into CARD_IDS and
# CARD_OPTIONS, one menu option per recipe; a model's name leads its first
# recipe's option and a gap ends its last one (as the catalog list's cards).
CARD_IDS=() CARD_OPTIONS=()
read_cards() {
  local line kind body heading="" rows rc
  CARD_IDS=() CARD_OPTIONS=() CARD_QUERY="" CARD_COUNTS=()
  rows=$(printf '%s' "$CATALOG" | serve_plan list "$@") || {
    rc=$?
    keep_interrupt "$rc" || return 130
    printf 'The recipe list could not be read. Nothing changed.\n' >&2
    return 1
  }
  while IFS= read -r line; do
    kind=${line%%$'\t'*} body=${line#*$'\t'}
    case "$kind" in
      search) CARD_QUERY=$body ;;
      machines) CARD_COUNTS+=("$body") ;;
      heading) heading=$body ;;
      spec)
        CARD_IDS+=("${body%%$'\t'*}")
        CARD_OPTIONS+=("${heading:+$heading$'\n'}${body#*$'\t'}")
        heading="" ;;
      line) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n'"$body" ;;
      gap) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n' ;;
    esac
  done <<<"$rows"
}

# choose_node SPEC [REQUIRED [CURRENT [--resume]]]: a one-node recipe's machine, as its node_id; a two-node
# recipe's pair of neighbours on a ring, as their node_ids in role order
# (ID,ID); nothing for any other recipe, which serves on the saved machine order.
# A choice too wide continues on "line" rows. Back returns 1, Home 90, Ctrl-C 130.
choose_node() {
  local spec="$1" requested="${2:-}" kind first second title="" default="" start="" index
  local -a ids=() labels=() inventory=() eligibility=()
  # Serve and Switch offer the machines that pass the Docker and cold-start memory checks, else
  # those where a planned Stop could free memory. Switch also keeps the machine of the service it
  # stops, to replace it in place. Get a model ready starts nothing: it also offers machines without
  # the memory to start now, for their files only. Restart asks no machine question: it keeps the
  # node its service runs on, and Start checks memory itself.
  # What runs on each pair, from the capture the list used; nothing when it failed.
  [ -n "$INVENTORY_ERROR" ] || [ ! -s "$INVENTORY" ] || inventory=(--inventory "$INVENTORY")
  local rows probes node rc file
  eligibility=(--eligible --inventory-error "$INVENTORY_ERROR")
  [ -z "$SWITCH_FROM" ] || eligibility+=(--stop "$SWITCH_FROM")
  [ "$MODE" != ready ] || eligibility+=(--ready-only)
  probes=$(printf '%s' "$CATALOG" | serve_plan nodes --spec-id "$spec" --probe-nodes "${inventory[@]}") || return $?
  while IFS=$'\t' read -r kind node; do
    [ "$kind" = probe ] || continue
    file=$(mktemp "$WORK/memory.XXXXXX") || return 1
    rc=0
    spin "Checking cold-start memory on $node…" timeout -k 1 15 "$REPO_DIR/scripts/check-memory.sh" \
      "$spec" --node "$node" --cold-start --json </dev/null >"$file" || rc=$?
    keep_interrupt "$rc" || return 130
    eligibility+=(--memory-check "$node" "$rc" "$file")
  done <<<"$probes"
  rows=$(printf '%s' "$CATALOG" | serve_plan nodes --spec-id "$spec" --pairs "${eligibility[@]}" "${inventory[@]}") || return $?
  while IFS=$'\t' read -r kind first second; do
    case "$kind" in
      unavailable) printf '%s\n' "$first" >&2; wait_continue "Machine selection" >&2 || return $?; return 1 ;;
      title) title=$first ;;
      default) default=$first ;;
      node) ids+=("$first"); labels+=("$second") ;;
      line) [ "${#labels[@]}" -eq 0 ] || labels[-1]+=$'\n'"$first" ;;
    esac
  done <<<"$rows"
  if [ -n "$requested" ]; then
    for node in "${ids[@]}"; do
      if [ "$node" = "$requested" ]; then printf '%s\n' "$node"; return 0; fi
    done
    printf 'The diagnosed placement is no longer available. Check the recipe again.\n' >&2
    wait_continue "Machine selection" >&2 || return $?
    return 1
  fi
  # A change starts on the current placement, including its API role.
  default=${3:-$default}
  for index in "${!ids[@]}"; do [ "${ids[$index]}" != "$default" ] || start=$index; done
  # Back cannot select a new placement or skip directly to a plan.
  if [ "${4:-}" = --resume ]; then [[ ${#ids[@]} -gt 1 && -n $start ]] || return 1; fi
  [ "${#ids[@]}" -gt 0 ] || return 0
  index=$(_UI_MENU_PATH="${SERVE_PATH:+$SERVE_PATH › $title}" PULSAR_CHOOSE_DEFAULT="$start" \
    choose_index "$title" "${labels[@]}" "Back") || return $?
  [ "$index" -lt "${#ids[@]}" ] || return 1
  printf '%s\n' "${ids[$index]}"
}

# ---------------------------------------------------------------------------
# 4. The plan
# ---------------------------------------------------------------------------

# What the operator chose for this recipe: its machine, where missing files
# come from, where they go, and found files Download's plan did not take.
NODE="" SOURCE="" FILES_NODE="" IMAGE_SOURCE=""
NOT_FOUND=()
PLAN="$WORK/plan.json"

preview_title() {
  case "$1" in
    files) echo "Looking for model files on every machine…" ;;
    restore:*) echo "Planning the restore…" ;;
    hf) echo "Checking hf where the files would be downloaded…" ;;
    prepare) echo "Planning the copies…" ;;
    image) echo "Checking the serving image on each machine…" ;;
    start) echo "Running Start's checks without starting…" ;;
    *) echo "Checking…" ;;
  esac
}

# build_plan SPEC: runs the previews that can run now and composes the plan.
PLAN_START="" PLAN_START_RC=0
build_plan() {
  PLAN_START="" PLAN_START_RC=0
  local spec="$1" line name rest rc again=1 file
  local -a args=(--spec-id "$spec") previews=() hf=() command=() inventory=()
  local -a settings=()
  [ -z "$settings_file" ] || settings=(--settings-file "$settings_file")
  [ -z "$NODE" ] || args+=(--node "$NODE")
  [ -z "$SOURCE" ] || args+=(--source "$SOURCE")
  [ -z "$FILES_NODE" ] || args+=(--files-node "$FILES_NODE")
  [ -z "$IMAGE_SOURCE" ] || args+=(--image-source "$IMAGE_SOURCE")
  [ -z "$SWITCH_FROM" ] || args+=(--stop "$SWITCH_FROM")
  [ "$MODE" != restart ] || args+=(--restart)
  # Get a model with a recipe ready to serve…: the same plan without its Stop and Start.
  [ "$MODE" != ready ] || args+=(--ready-only)
  for name in "${NOT_FOUND[@]}"; do args+=(--not-found "$name"); done
  [ ! -e "$WORK/files.json" ] || args+=(--files "$WORK/files.json")
  capture_inventory || return $?
  rm -f -- "$WORK"/preview-*.json "$WORK/hf.json"
  while [ "$again" = 1 ]; do
    again=0
    # The list arrives on descriptor 3 and each preview reads /dev/null: a
    # preview that reads its standard input (ssh to a remote node does) must
    # not take the previews still to run. Gum's spinner keeps the terminal.
    printf '%s' "$CATALOG" | serve_plan previews "${args[@]}" "${settings[@]}" >"$WORK/preview-commands" || {
      rc=$?
      ! keep_interrupt "$rc" || printf 'Preview commands unavailable. Nothing changed.\n' >&2
      return "$rc"
    }
    while IFS= read -r -u 3 line; do
      name=${line%%$'\t'*} rest=${line#*$'\t'}
      IFS=$'\t' read -r -a command <<<"$rest"
      rc=0
      case "$name" in
        files)
          # The sources depend on it: run it, then ask again which previews to run.
          resolve "${command[@]}"
          spin "$(preview_title files)" bash -c '"$@" 2>"$0" </dev/null' "$WORK/files.err" "${COMMAND[@]}" \
            >"$WORK/files.json" || rc=$?
          keep_interrupt "$rc" || return 130
          # Never reuse a partial scan, including after a later Change plan.
          if [[ -n $SERVE_PATH && $rc != 0 ]]; then rm -f -- "$WORK/files.json"; fi
          args+=(--files "$WORK/files.json")
          again=1
          break ;;
        hf)
          spin "$(preview_title hf)" bash -c '"$@" 2>"$0" </dev/null' "$WORK/hf.err" \
            "$REPO_DIR/scripts/node-prerequisites.sh" "${command[0]}" >"$WORK/hf.json" || rc=$?
          keep_interrupt "$rc" || return 130
          hf=()
          if [[ -z $SERVE_PATH || $rc = 0 ]]; then hf=(--hf "$WORK/hf.json"); fi ;;
        *)
          file="$WORK/preview-${name//[^A-Za-z0-9_-]/_}.json"
          resolve "${command[@]}"
          if [[ -n $SERVE_PATH && $name = start ]]; then
            COMMAND=(env _PULSAR_CHECK_BLOCKED_PORTS=1 "${COMMAND[@]}")
          fi
          spin "$(preview_title "$name")" bash -c '"$@" 2>"$0" </dev/null' "$WORK/preview.err" "${COMMAND[@]}" \
            >"$file" || rc=$?
          keep_interrupt "$rc" || return 130
          if [ "$name" = start ]; then PLAN_START=$file PLAN_START_RC=$rc; fi
          previews+=(--preview "$name=$file")
          if [[ -n $SERVE_PATH && $rc != 0 ]]; then previews+=(--failed-preview "$name"); fi ;;
      esac
    done 3<"$WORK/preview-commands"
  done
  mapfile -t inventory < <(inventory_args)
  COMPOSE_ARGS=("${args[@]}" "${previews[@]}" "${hf[@]}" "${inventory[@]}")
  [ -z "$SERVE_PATH" ] || COMPOSE_ARGS+=(--from-home)
  printf '%s' "$CATALOG" | serve_plan compose "${COMPOSE_ARGS[@]}" "${settings[@]}" --out "$PLAN"
}
COMPOSE_ARGS=()

# Keep a draft until Review launch validates all fields together. Cancel
# leaves the plan and its reviewed settings file unchanged.
settings_menu() {
  local draft=$1
  shift
  python3 -m scripts.settings_menu --plan "$PLAN" --repo-root "$REPO_DIR" \
    ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"} "$@" <<<"$draft"
}

edit_launch_settings() {
  local draft=$launch_edits page=main title rows action label header current choice rc value result
  local -a actions=() labels=() headers=() values=()
  rebuild=0
  while true; do
    rows=$(settings_menu "$draft" --page "$page") || return $?
    title=${rows%%$'\n'*}
    actions=() labels=() headers=() values=()
    while IFS=$'\t' read -r action label header current; do
      actions+=("$action")
      labels+=("${label//$'\x1f'/$'\n'}")
      headers+=("$header")
      values+=("$current")
    done <<<"${rows#*$'\n'}"
    choice=$(_UI_MENU_PATH="${1:+$1 › $title}" _UI_KEEP_PARENT=1 PULSAR_CHOOSE_DEFAULT=0 \
      choose_index "$title" "${labels[@]}") || {
        rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
        choice=0
      }
    action=${actions[$choice]}
    case "$action" in
      cancel) return 0 ;;
      back) if [[ $page = advanced || $page = kv_cache ]]; then page=main; else page=advanced; fi ;;
      reset) draft='{}' ;;
      open:*) page=${action#open:} ;;
      review)
        result=$(settings_menu "$draft" --review) || {
          keep_interrupt || return 130
          continue
        }
        launch_edits=$draft settings_file=$result rebuild=1
        return 0 ;;
      *)
        value=""
        if [ -n "${headers[$choice]}" ]; then
          value=$(prompt_input "${headers[$choice]}" "" "${values[$choice]}") || {
            keep_interrupt || return 130
            continue
          }
        fi
        result=$(settings_menu "$draft" --edit "$action" --text="$value") || {
          keep_interrupt || return 130
          continue
        }
        draft=$result
        if [ "$page" = kv_cache ]; then page=main; elif [ "$page" != main ]; then page=advanced; fi ;;
    esac
  done
}

change_menu() {
  local key a b choice rc path="${SERVE_PATH:+$SERVE_PATH › $1 › Change the plan}"
  [ -z "$SELECTED_SPEC" ] || path="$SERVE_PATH › Change the plan"
  local -a labels=() actions=() destinations=() names=()
  local nodes=0 files=0 archive=0 launch=0 source=- image=- copy=0 rows
  rows=$(serve_plan facts --plan "$PLAN") || {
    keep_interrupt || return 130
    printf 'Plan details unavailable. Nothing changed.\n' >&2
    rebuild=0
    return 0
  }
  while IFS=$'\t' read -r key a b; do
    case "$key" in
      image) image=$a copy=$b ;;
      nodes) nodes=$a ;;
      launch) launch=$a ;;
      files) files=$a ;;
      archive) archive=$a ;;
      source) source=$a ;;
      destination) destinations+=("$a"); names+=("$b") ;;
    esac
  done <<<"$rows"
  # Home can reopen the same placement question. Fixed layouts have no NODE.
  if [ -n "$SERVE_PATH" ]; then
    rebuild=0
    if [ -n "$NODE" ]; then labels+=("Serving machines…"); actions+=(node); fi
  elif [[ -n $NODE && $NODE != *,* ]]; then
    labels+=("Serve it on another machine…"); actions+=(node)
  fi
  if [[ $launch = 1 && ( $MODE = serve || $MODE = switch ) ]]; then
    labels+=("Launch settings…"); actions+=(launch)
  fi
  if [ "$files" = 1 ] && [ "$source" = restore ]; then
    labels+=("Download the files instead of restoring them"); actions+=(download)
  elif [ "$files" = 1 ] && [ "$archive" = 1 ]; then
    labels+=("Restore the files from the archive instead"); actions+=(archive)
  fi
  if [ "$files" = 1 ] && [ "${#destinations[@]}" -gt 1 ]; then
    labels+=("Original file location…"); actions+=(destination)
  fi
  # A pull from the registry needs authority of its own, so it is offered by name.
  if [ "$image" = copy ]; then
    labels+=("Pull the serving image from its registry instead"); actions+=(pull)
  elif [ "$copy" = 1 ] && [ "$image" = pull ]; then
    labels+=("Copy the serving image from this machine instead"); actions+=(copy)
  fi
  if [ "${#labels[@]}" -eq 0 ] && [[ "$NODE" == *,* ]]; then
    printf '\nNothing else in this plan can be changed. To serve it on another pair, choose Cancel and the recipe again.\n' | text
    return 0
  elif [ "${#labels[@]}" -eq 0 ]; then
    printf '\nNothing in this plan can be changed: it serves on the saved machine order.\n' | text
    return 0
  fi
  choice=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT=1 choose_index "Change the plan" "${labels[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" -lt "${#actions[@]}" ] || return 0
  case "${actions[$choice]}" in
    node)
      local picked
      picked=$(SERVE_PATH="$path" choose_node "$SPEC" "" "${path:+$NODE}") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      [[ -n $picked && $picked != "$NODE" ]] || return 0
      NODE=$picked
      if [ -n "$path" ]; then
        NOT_FOUND=()
        rm -f -- "$WORK/files.json"
        forget_inventory
      fi ;;
    launch) edit_launch_settings "$path"; return $? ;;
    download) SOURCE=download ;;
    archive) SOURCE=archive ;;
    pull) IMAGE_SOURCE=pull ;;
    copy) IMAGE_SOURCE=${SERVE_PATH:+copy} ;;
    destination)
      choice=$(_UI_MENU_PATH="${path:+$path › Which machine should keep the files?}" _UI_KEEP_PARENT=2 \
        choose_index "Which machine should keep the files?" "${names[@]}" "Back") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      [ "$choice" -lt "${#destinations[@]}" ] || return 0
      FILES_NODE=${destinations[$choice]} ;;
  esac
  rebuild=1
}

# compare_menu: the other recipes as the list's cards, then the canonical
# comparison of the two specs in the pager, as the catalog menu's Compare.
compare_menu() {
  local index rc
  read_cards --leave-out "$SPEC" || { keep_interrupt || return 130; return 0; }
  if [ "${#CARD_IDS[@]}" -eq 0 ]; then
    printf '\nNo other recipe in the catalog can be compared with this one.\n' | text
    return 0
  fi
  index=$(_UI_MENU_PATH="${1:+$1 › Compare with another recipe}" _UI_KEEP_PARENT=2 \
    choose_index "Compare with another recipe" "${CARD_OPTIONS[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$index" -lt "${#CARD_IDS[@]}" ] || return 0
  page_output "" bash -c 'printf "Selected spec: %s\nCompared with: %s\n\n" "$1" "$2"; shift 2; exec "$@"' _ \
    "$SPEC" "${CARD_IDS[$index]}" "$REPO_DIR/pulsar" spec compare --before "$REPO_DIR/releases/$SPEC.json" \
    --after "$REPO_DIR/releases/${CARD_IDS[$index]}.json" || { rc=$?; keep_interrupt "$rc" || return 130; }
}

details_menu() {
  local choice rc start=0 path="${SERVE_PATH:+$SERVE_PATH › $1 › Details}"
  [ -z "$SELECTED_SPEC" ] || path="$SERVE_PATH › Details"
  while true; do
    choice=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT=1 PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Details" "Recipe details" "Published results" "Compare with another recipe" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ -z "$path" ] || start=$choice
    rc=0
    case "$choice" in
      0) page_output "" "$REPO_DIR/pulsar" models show "$SPEC" || rc=$? ;;
      1)
        # A service may have changed since the catalog opened. Keep the
        # scope of these measurements in the report, even without inventory.
        if [ -n "$SERVE_PATH" ]; then
          page_output "" bash -c '
            printf "Published results apply to the selected catalog spec. For a modified recipe, use them for reference only.\n\n" \
              | python3 -m scripts.terminal_format --text || exit $?
            exec "$@"' _ "$REPO_DIR/pulsar" models results "$SPEC" || rc=$?
        else
          page_output "" "$REPO_DIR/pulsar" models results "$SPEC" || rc=$?
        fi ;;
      2) compare_menu "$path" || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# serve_recipe SPEC [FOCUS]: the machine question, then the plan until Cancel or a
# run. RESELECT returns to selection after interrupted preparation.
RAN=4 RESELECT=6
# Plan again reads the saved records again: a step that ran, such as a download, changed them,
# and a plan from the earlier records would list that step a second time.
reload_catalog() {
  local fresh rc=0
  fresh=$("$REPO_DIR/pulsar" models list --json) || {
    keep_interrupt || return 130
    printf '\n✗ The catalog could not be read; the reason is above.\n'
    wait_continue "Catalog error" || rc=$?
    keep_interrupt "$rc" || return 130
    return 1
  }
  CATALOG=$fresh
}

diagnose_plan() {
  local path="$SERVE_PATH" rc=0 model
  if [ -z "$SELECTED_SPEC" ]; then
    model=$(serve_plan model --plan "$PLAN") || return $?
    path+=" › $model"
  fi
  PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/why-not-start.sh" --selected-spec "$SPEC" \
    "$1" "$PLAN" "$NODE" "$PLAN_START" "$PLAN_START_RC" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  if [ "$rc" = 4 ]; then
    # No execution permission survives a correction or a new check.
    DISCARD_CAPTURE=1
    forget_inventory
    NOT_FOUND=()
    rm -f -- "$WORK/files.json"
    reviewed_membership >/dev/null && reload_catalog || return $?
    printf '%s' "$CATALOG" | serve_plan selected --spec-id "$SPEC" || return 1
    return 5
  fi
  return "$rc"
}

serve_recipe() {
  SPEC="$1" NODE="" SOURCE="" FILES_NODE="" IMAGE_SOURCE="" NOT_FOUND=()
  local launch_edits='{}' settings_file=""
  local rc=0 action label PLAN_CHOICE rebuild=1 model="" rows
  local -a actions=() labels=() browse=()
  if [ "$MODE" = restart ]; then
    # The node it runs on, as Running services… saw it; Start uses the saved order otherwise.
    NODE=$REQUESTED_NODE
  else
    # Only the first plan inherits the diagnosis. Change the plan can ask again.
    NODE=$(choose_node "$SPEC" "${SELECTED_SPEC:+$REQUESTED_NODE}" "${2:-}" "${2:+--resume}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  fi
  while true; do
    # Details changes nothing, so the plan already made shows again without
    # its previews. A material change or a run needs a new review.
    if [ "$rebuild" = 1 ]; then
      build_plan "$SPEC" || { rc=$?; keep_interrupt "$rc" || return 130; wait_continue "Plan not made" || return $?; return 0; }
    fi
    rebuild=1
    actions=() labels=() browse=()
    rows=$(serve_plan choices --plan "$PLAN") || {
      keep_interrupt || return 130
      rows=""
    }
    while IFS=$'\t' read -r action label; do
      case "$action" in
        change|details|diagnose) browse+=(--browse "${#actions[@]}") ;;
      esac
      actions+=("$action"); labels+=("$label")
    done <<<"$rows"
    if [ "${actions[0]:-}" != cancel ]; then
      printf 'Plan choices unavailable. Nothing changed.\n' >&2
      return 0
    fi
    _UI_MENU_PATH="$SERVE_PATH" review_plan "$TITLE" "${#labels[@]}" "${labels[@]}" "${browse[@]}" \
      python3 -m scripts.serve_plan render --plan "$PLAN" --repo-root "$REPO_DIR" \
      || { rc=$?; keep_interrupt "$rc" || return 130; return 0; }
    rc=0
    case "${actions[$PLAN_CHOICE]}" in
      go) run_plan || rc=$?; [ "$rc" -eq 5 ] || return "$rc"
        reload_catalog || { rc=$?; keep_interrupt "$rc" || return 130; return 0; }; continue ;;
      ready)
        if [ -n "$SERVE_PATH" ]; then
          # Use exactly the reviewed preparation steps, without planning a stop or Start again.
          serve_plan prepare-only --plan "$PLAN" >"$WORK/ready.json" || rc=$?
        else
          printf '%s' "$CATALOG" | serve_plan compose "${COMPOSE_ARGS[@]}" --ready-only --out "$WORK/ready.json" || rc=$?
        fi
        keep_interrupt "$rc" || return 130
        if [ "$rc" != 0 ]; then
          printf 'The preparation plan could not be read. Nothing changed.\n' >&2
          return 0
        fi
        PLAN="$WORK/ready.json" run_plan || rc=$?
        [ "$rc" -eq 5 ] || return "$rc"
        reload_catalog || { rc=$?; keep_interrupt "$rc" || return 130; return 0; }; continue ;;
      diagnose)
        diagnose_plan --from-plan || rc=$?
        case "$rc" in
          0) rebuild=0 ;;
          5) continue ;;
          90|130) return "$rc" ;;
          *) return 0 ;;
        esac ;;
      change|details)
        if [[ -n $SERVE_PATH && -z $model ]]; then
          model=$(serve_plan model --plan "$PLAN") || return $?
        fi
        if [ "${actions[$PLAN_CHOICE]}" = change ]; then
          change_menu "$model" || rc=$?
        else
          details_menu "$model" || rc=$?
          rebuild=0
        fi
        [[ $rc != 90 && $rc != 130 ]] || return "$rc" ;;
      *) return 0 ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# 5. The run
# ---------------------------------------------------------------------------

# Read the saved order immediately before each step. The command also compares
# the reviewed digest with the manifest it loads to resolve its actual roles.
reviewed_membership() {
  local digest
  digest=$(serve_plan checked-membership --plan "$PLAN") || return $?
  [[ $digest =~ ^[0-9a-f]{64}$ ]] || return 1
  printf '%s\n' "$digest"
}

# A retry can build the same launch plan. Keep its container IDs separate
# from every earlier attempt, including a failed launch of the same recipe.
STARTED_IDS="" START_ATTEMPT=0
STARTED_SPEC="" STARTED_PLAN="${PULSAR_LAUNCH_PLAN_OUT:-$WORK/started.json}"
start_command() {
  if [ -n "$SERVE_PATH" ]; then
    STARTED_SPEC=${COMMAND[2]}
    START_ATTEMPT=$((START_ATTEMPT + 1))
    STARTED_IDS="$WORK/started-$START_ATTEMPT.ids"
    COMMAND=(env "PULSAR_LAUNCH_PLAN_OUT=$STARTED_PLAN" "_PULSAR_START_IDS_OUT=$STARTED_IDS" \
      "PULSAR_SERVICE_RESULT_FILE=$WORK/result.json" "${COMMAND[@]}")
  else
    COMMAND=("$REPO_DIR/scripts/with-connect-card.sh" "${COMMAND[@]}")
  fi
}

started_page() {
  local plan action choice rc launch_ids="" path="$SERVE_PATH › Started"
  local -a actions=(request logs open back)
  plan=$(python3 -c 'import json, sys
with open(sys.argv[1]) as saved:
    plan = json.load(saved)
if plan["selected_spec_id"] == sys.argv[2]:
    print(plan["plan_id"])' "$STARTED_PLAN" "$STARTED_SPEC" 2>/dev/null) || {
    keep_interrupt || return 130
    plan=""
  }
  if [ -s "$STARTED_IDS" ]; then
    launch_ids=$(paste -sd, -- "$STARTED_IDS") || {
      keep_interrupt || return 130
      launch_ids=""
    }
  fi
  if [[ ! $STARTED_SPEC =~ ^[0-9a-f]{64}$ || ! $plan =~ ^[0-9a-f]{64}$ \
        || ! $launch_ids =~ ^[0-9a-f]{64}(,[0-9a-f]{64})*$ ]]; then
    printf '\nLaunch record unavailable. Open Running services to check the service.\n' | text
    _UI_MENU_PATH="$path" choose_index "Started" "Back" >/dev/null \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; }
    return "$RAN"
  fi
  while true; do
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT=3 \
      choose_index "Started" "How to connect" "View logs" "Open running service…" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return "$RAN"; }
    action=${actions[$choice]}
    [ "$action" != back ] || return "$RAN"
    rc=0
    PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/services-menu.sh" \
      --started "$STARTED_SPEC" "$plan" "$action" "$launch_ids" || rc=$?
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ "$rc" = 0 ] || return "$RAN"
  done
}

run_recovery_start() {
  local membership
  start_command
  if [ -n "$SERVE_PATH" ]; then
    membership=$(reviewed_membership) || return $?
    _PULSAR_SERVE_TOPOLOGY="$membership" "${COMMAND[@]}"
  else
    "${COMMAND[@]}"
  fi
}

# Process substitution can pass on a partial command even when the planner
# failed. Check its exit status before accepting any arguments.
read_plan_command() {
  local args
  COMMAND=()
  args=$(serve_plan command --plan "$PLAN" "$@") || return $?
  mapfile -t COMMAND <<<"$args"
  [[ ${COMMAND[0]:-} = ./pulsar && ${#COMMAND[@]} -ge 3 ]]
}

# Reuse neither the original review nor a failed command's partial output.
# The planner checks membership again after the inventory has returned.
recovery_inspection() {
  local title=$1 rc=0
  local -a inputs=()
  shift
  reviewed_membership >/dev/null 2>&1 || rc=$?
  if [ "$rc" = 0 ]; then
    spin "$title" bash -c '"$@" </dev/null 2>/dev/null' _ \
      "$REPO_DIR/pulsar" inventory --json >"$WORK/recovery-inventory.json" || rc=$?
  fi
  if [ "$rc" = 0 ]; then
    inputs+=(--inventory "$WORK/recovery-inventory.json")
    "$REPO_DIR/pulsar" models list --json </dev/null >"$WORK/recovery-catalog.json" 2>/dev/null || rc=$?
    if [ "$rc" = 0 ]; then inputs+=(--catalog "$WORK/recovery-catalog.json"); fi
  fi
  keep_interrupt "$rc" || return 130
  [ -z "$STARTED_IDS" ] || inputs+=(--started-ids "$STARTED_IDS")
  serve_plan recovery --plan "$PLAN" "${inputs[@]}" "$@"
}

recovery_command() {
  local rc=0
  read_plan_command "$@" || rc=$?
  if [ "$rc" != 0 ]; then
    keep_interrupt "$rc" || return 130
    printf '\nThe recovery command could not be read. No further action ran.\n' | text
    wait_continue "$TITLE" || return $?
    return "$RAN"
  fi
  resolve "${COMMAND[@]}"
}

# run_plan: each step's own preview, then its command, in order. Returns RAN
# when it ran (the outcome was shown), 5 to plan again, 130 on Ctrl-C.
run_plan() {
  # Plan again can return through Cancel after a previous step already ran.
  DISCARD_CAPTURE=1
  local index kind preview snapshot sentence verdict reason rc interrupted done=0 total
  local failed="" halted="" choice action label name back="" stopped=0 stop_result="" request
  local STOP_APPLY_STARTED=0 approval stamp question membership="" file_review verify_rc
  local -a targets=()
  local -a indexes=() kinds=() previews=() snapshots=() sentences=() ran=() actions=() labels=()
  local steps checked
  rc=0
  steps=$(serve_plan steps --plan "$PLAN") || rc=$?
  if [[ $rc != 0 || -z $steps ]]; then
    keep_interrupt "$rc" || return 130
    printf '\nThe plan could not be read. No step ran.\n' | text
    wait_continue "$TITLE" || return $?
    return "$RAN"
  fi
  while IFS=$'\t' read -r index kind _ preview snapshot sentence; do
    indexes+=("$index"); kinds+=("$kind"); previews+=("$preview"); snapshots+=("$snapshot")
    sentences+=("$sentence")
  done <<<"$steps"
  total=${#indexes[@]}
  for index in "${indexes[@]}"; do
    kind=${kinds[$index]} rc=0 verdict=same reason="" file_review=""
    if [[ $stopped = 1 && $kind = start && $MODE = restart ]]; then
      # The reviewed Stop succeeded. Wait before reading membership and
      # the reviewed Start command again. Never issue a second Start.
      serve_plan restart-ports --plan "$PLAN" || {
        rc=$? failed=$index halted="the port check after Stop did not finish"
        break
      }
    fi
    if [ -n "$SERVE_PATH" ]; then
      membership=$(reviewed_membership) || {
        rc=$?
        forget_inventory
        failed=$index halted="the reviewed cluster or machine order is no longer confirmed. Review a new plan"
        break
      }
    fi
    # Single-node Start checks memory again. Refresh Docker visibility too.
    if [ "$kind" = start ] && [ -n "$NODE" ] && [[ "$NODE" != *,* ]]; then
      forget_inventory
      capture_inventory || return $?
      if [ -n "$INVENTORY_ERROR" ] || ! python3 -c '
import json, sys
d=json.load(open(sys.argv[1]))
raise SystemExit(not any(n.get("node_id")==sys.argv[2] and n.get("probe_status")=="ok" for n in d["nodes"].values()))
' "$INVENTORY" "$NODE"; then
        failed=$index halted="the selected machine could not be rechecked before start"
        break
      fi
    fi
    # Stop only at its place in the plan. Compare the original inventory
    # with a new one before asking, then again under the lifecycle lock.
    if [[ $kind = stop && -n $SERVE_PATH ]]; then
      if [ "$stopped" = 0 ]; then
        if [ "$MODE" = ready ] || ! request=$(serve_plan stop-request --plan "$PLAN"); then
          stop_result=review
          break
        fi
        mapfile -t targets <<<"$request"
        _PULSAR_SERVE_TOPOLOGY="$membership" reviewed_stop --before-start "$PLAN" \
          --reference "$INVENTORY" "${targets[@]}" || rc=$?
        forget_inventory
        case "$rc" in
          0) stopped=1 ;;
          1) stop_result=declined; break ;;
          3) stop_result=review; break ;;
          130)
            if [ "$STOP_APPLY_STARTED" = 0 ]; then stop_result=declined; else stop_result=inspect; fi
            break ;;
          *) stop_result=inspect; break ;;
        esac
      fi
      # The operation stopped the whole group in plan order.
      done=$((done + 1)) ran+=(--ran-step "$index")
      continue
    fi
    # Its own preview, now that its turn has come.
    if [ "$kind" = stop ]; then
      capture_inventory || return $?
      if [ -n "$INVENTORY_ERROR" ]; then
        verdict=blocked reason="running services could not be checked"
      else
        checked=$(serve_plan check-step --plan "$PLAN" --step "$index" \
          --preview-file "$INVENTORY") || {
          rc=$? failed=$index halted="the plan check did not finish"
          break
        }
        IFS=$'\t' read -r verdict _ reason <<<"$checked"
      fi
    elif [ "${previews[$index]}" = 1 ]; then
      read_plan_command --step "$index" --preview || {
        rc=$? failed=$index halted="the preview command could not be read"
        break
      }
      resolve "${COMMAND[@]}"
      # A registration preview may check existing files but must never fall back to a Hub lookup.
      if [[ -n $SERVE_PATH && $kind = register ]]; then
        COMMAND=(env _PULSAR_STORAGE_REVIEW=reuse:preview "${COMMAND[@]}")
      fi
      spin "Checking step $((index + 1)) of $total before it runs…" bash -c '"$@" 2>"$0"' "$WORK/step.err" \
        "${COMMAND[@]}" >"$WORK/step.json" || rc=$?
      keep_interrupt "$rc" || { failed=$index; rc=130; break; }
      checked=$(serve_plan check-step --plan "$PLAN" --step "$index" \
        --preview-file "$WORK/step.json" --preview-rc "$rc") || {
        rc=$? failed=$index halted="the plan check did not finish"
        break
      }
      IFS=$'\t' read -r verdict file_review reason <<<"$checked"
    fi
    case "$verdict" in
      same) ;;
      skip)
        printf '\n• Step %s of %s needs nothing: %s.\n' $((index + 1)) "$total" "$reason" | text
        done=$((done + 1))
        continue ;;
      *)
        # Found files Download's plan did not take: the next plan skips them.
        [ "$kind" != register ] || NOT_FOUND+=("${snapshots[$index]}")
        failed=$index halted=${reason:-its own check did not confirm the plan}
        break ;;
    esac
    read_plan_command --step "$index" || {
      rc=$? failed=$index halted="the reviewed command could not be read"
      break
    }
    resolve "${COMMAND[@]}"
    if [[ $kind = prepare && " ${COMMAND[*]} " = *" --grant-flare-access "* ]]; then
      if [[ ! $file_review =~ ^[0-9a-f]{64}$ ]]; then
        failed=$index halted="the Flare permissions could not be verified"
        break
      fi
      local PLAN_CHOICE=""
      _UI_MENU_PATH="$SERVE_PATH" review_plan "Review Flare permissions" 2 "Cancel" "Grant read access" \
        python3 -m scripts.serve_plan render --grants --plan "$PLAN" --repo-root "$REPO_DIR" || rc=$?
      if [[ $rc != 0 || $PLAN_CHOICE != 1 ]]; then
        failed=$index halted="Flare access was not approved. Prepare did not run"
        break
      fi
      COMMAND=(env "_PULSAR_STORAGE_REVIEW=$file_review" "${COMMAND[@]}")
    elif [[ -n $SERVE_PATH && $kind =~ ^(prepare|download|restore|register)$ ]]; then
      if [[ ! $file_review =~ ^(reuse:)?[0-9a-f]{64}$ ]]; then
        failed=$index halted="the reviewed files could not be verified"
        break
      fi
      COMMAND=(env "_PULSAR_STORAGE_REVIEW=$file_review" "${COMMAND[@]}")
    elif [[ $kind = image && -n $SERVE_PATH ]]; then
      approval=$(serve_plan stage-review --plan "$PLAN") || {
        rc=$? failed=$index halted="the image staging approval could not be read"
        break
      }
      stamp=${approval%%$'\n'*} question=${approval#*$'\n'}
      if [[ ! $stamp =~ ^[0-9a-f]{64}$ || -z $question || $question = "$approval" || $question = *$'\n'* ]]; then
        failed=$index halted="the image staging approval could not be verified"
        break
      fi
      confirm "$question" no || {
        rc=$? failed=$index halted="image staging cancelled. No image was transferred"
        break
      }
      COMMAND=(env "_PULSAR_IMAGE_REVIEW=$stamp" "${COMMAND[@]}")
    elif [ "$kind" = start ]; then
      # Start records why it refused; only a refusal for nothing but its
      # memory warning offers starting anyway, on the outcome screen.
      : >"$WORK/blockers.jsonl"
      : >"$WORK/checks.jsonl"
      start_command
      [ -z "$SERVE_PATH" ] || COMMAND=(env PULSAR_START_CHECKS_FILE="$WORK/checks.jsonl" "${COMMAND[@]}")
      COMMAND=(env PULSAR_START_BLOCKERS_FILE="$WORK/blockers.jsonl" "${COMMAND[@]}")
    fi
    [ -z "$SERVE_PATH" ] || COMMAND=(env "_PULSAR_SERVE_TOPOLOGY=$membership" "${COMMAND[@]}")
    printf '\n→ Step %s of %s: %s Ctrl-C requests interruption; this menu returns when the command exits.\n' \
      $((index + 1)) "$total" "${sentences[$index]}" | text
    interrupted=0
    trap 'interrupted=1' INT
    set +e
    "${COMMAND[@]}"
    rc=$?
    set -e
    trap - INT
    case "$kind" in stop|start) forget_inventory ;; esac
    [ "$interrupted" = 0 ] || [ "$rc" -gt 128 ] || rc=130
    # A failed command ran too: the outcome names it with the others.
    if [ "$rc" -ne 0 ]; then failed=$index ran+=(--ran-step "$index"); break; fi
    done=$((done + 1)) ran+=(--ran-step "$index")
  done
  local -a result=(--plan "$PLAN" --done "$done" "${ran[@]}")

  if [ -n "$stop_result" ]; then
    result+=(--stop-result "$stop_result")
  elif [ -n "$failed" ]; then
    result+=(--failed "$failed" --rc "$rc")
    [ -z "$halted" ] || result+=(--halted "$halted")
    [ "${kinds[$failed]}" != start ] || [ -n "$halted" ] || result+=(--blockers "$WORK/blockers.jsonl")
  fi
  # Capture once for both the report and its choices. A recovery selection
  # will have to pass the same checks again after the operator responds.
  if [[ -n $SERVE_PATH && ( $stop_result = inspect || ( -n $failed && ${kinds[$failed]} = start ) ) ]]; then
    verify_rc=0
    recovery_inspection "Checking services after this attempt…" >"$WORK/recovery.json" || verify_rc=$?
    if [ "$verify_rc" = 0 ]; then
      result+=(--recovery "$WORK/recovery.json")
    else
      printf '\nCurrent service state unknown. Check Running services before retrying.\n' | text
      keep_interrupt "$verify_rc" || return 130
    fi
  fi
  echo
  serve_plan outcome "${result[@]}" || {
    keep_interrupt || return 130
    printf '\nThe outcome could not be displayed. Check services and model files before retrying.\n' | text
    wait_continue "$TITLE" || return $?
    return "$RAN"
  }
  if [[ -n $SERVE_PATH && -z $failed && -z $stop_result && $done -gt 0 && ${kinds[done-1]} = start ]]; then
    started_page
    return $?
  fi
  if ! keep_interrupt "$rc" && { [ -n "$stop_result" ] || [ -n "$halted" ]; }; then return 130; fi
  # Return to the caller on Enter, even when a refusal offers a memory
  # override or a restart of a service the plan stopped.
  local recovery
  recovery=$(serve_plan outcome "${result[@]}" --choices) || {
    keep_interrupt || return 130
    recovery=""
  }
  while IFS=$'\t' read -r action label; do
    if [ "$action" = back ]; then back=${#actions[@]}; fi
    actions+=("$action")
    labels+=("$label")
  done <<<"$recovery"
  if [ -z "$back" ]; then
    printf 'Recovery choices unavailable. No further action taken.\n' >&2
    return "$RAN"
  fi
  local path="" leave=$RAN
  if [[ -n $SERVE_PATH && -z $SELECTED_SPEC && $MODE = serve && ${actions[0]} = inspect-* ]]; then
    leave=$RESELECT
  fi
  if [ "${actions[0]}" = serve ]; then
    path="$SERVE_PATH › Prepared"
  elif [[ -n $SERVE_PATH && ( -n $failed || -n $stop_result ) ]]; then
    path="$SERVE_PATH › Recovery"
  fi
  choice=$(_UI_MENU_PATH="$path" _UI_KEEP_PARENT=1 PULSAR_CHOOSE_DEFAULT="$back" choose_index "$TITLE" "${labels[@]}") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return "$leave"; }
  local start_rc=${rc:-0}
  rc=0
  action=${actions[$choice]}
  if [[ -n $SERVE_PATH && ( $action = memory || $action = restart:* ) ]]; then
    recovery_inspection "Rechecking the machines and service state…" --require "$action" || rc=$?
    if [ "$rc" -ne 0 ]; then
      keep_interrupt "$rc" || return 130
      wait_continue "Review the service again" || return $?
      return "$RAN"
    fi
  fi
  case "$action" in
    again) return 5 ;;
    diagnose)
      python3 -m scripts.start_reasons failed --checks "$WORK/checks.jsonl" --blockers "$WORK/blockers.jsonl" \
        --launch "$STARTED_PLAN" --containers "$STARTED_IDS" --recovery "$WORK/recovery.json" \
        >"$WORK/attempt.json" || return "$RAN"
      PLAN_START="$WORK/attempt.json" PLAN_START_RC=$start_rc diagnose_plan --from-attempt || rc=$?
      [[ $rc != 5 && $rc != 90 && $rc != 130 ]] || return "$rc" ;;
    serve|files)
      reviewed_membership >/dev/null || rc=$?
      if [ "$rc" != 0 ]; then
        keep_interrupt "$rc" || return 130
        wait_continue "Cluster changed" || return $?
        return "$RAN"
      fi
      if [ "$action" = serve ]; then
        # Open a fresh serving plan. No previous authorization carries over.
        local -a args=(--selected-spec "$SPEC")
        [ -z "$NODE" ] || args+=(--node "$NODE")
        PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/serve-menu.sh" "${args[@]}" || rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
      else
        spin "Checking prepared files…" "$REPO_DIR/pulsar" model files --json >"$WORK/prepared.json" || rc=$?
        keep_interrupt "$rc" || return 130
        if [ "$rc" = 0 ]; then
          page_output "" python3 -m scripts.serve_plan prepared-files --repo-root "$REPO_DIR" \
            --plan "$PLAN" --files "$WORK/prepared.json" || rc=$?
          keep_interrupt "$rc" || return 130
        else
          printf '\nThe prepared files could not be checked. Check the file inventory.\n' | text
        fi
        if [[ $rc != 0 || ${PAGE_OUTPUT_IN_PLACE:-1} = 1 ]]; then wait_continue "Inspect files" || return $?; fi
      fi ;;
    restart:*)
      recovery_command --restart "${actions[$choice]#restart:}" || return $?
      name=${labels[$choice]#Start }
      printf '\n→ Starting %s.\n' "$name" | text
      run_recovery_start || rc=$?
      forget_inventory
      keep_interrupt "$rc" || return 130
      echo
      same_as "$(serve_plan command --plan "$PLAN" --restart "${actions[$choice]#restart:}" --shown)"
      if [[ -n $SERVE_PATH && $rc = 0 ]]; then started_page; return $?; fi
      wait_continue "Start again" || return $? ;;
    memory)
      # Start's own acknowledgement of its memory warning, chosen here by name;
      # it is never part of a plan approved beforehand.
      recovery_command --accept-memory-warning || return $?
      printf '\n→ %s.\n' "${labels[$choice]}" | text
      run_recovery_start || rc=$?
      forget_inventory
      keep_interrupt "$rc" || return 130
      echo
      same_as "$(serve_plan command --plan "$PLAN" --accept-memory-warning --shown)"
      if [[ -n $SERVE_PATH && $rc = 0 ]]; then started_page; return $?; fi
      wait_continue "Start" || return $? ;;
    inspect-files|inspect-image)
      # A check uses the reviewed machines. It cannot inherit transfer or Start arguments.
      local inspection shown
      inspection=$(serve_plan command --plan "$PLAN" --inspect "${action#inspect-}") || rc=$?
      if [ "$rc" != 0 ]; then
        keep_interrupt "$rc" || return 130
        wait_continue "Cluster changed" || return $?
        return "$RAN"
      fi
      mapfile -t COMMAND <<<"$inspection"
      shown="${COMMAND[*]}"
      resolve "${COMMAND[@]}"
      page_output "Checking the selected machines…" env "_PULSAR_SERVE_TOPOLOGY=$membership" "${COMMAND[@]}" || rc=$?
      keep_interrupt "$rc" || return 130
      same_as "$shown"
      wait_continue "${labels[$choice]}" || return $? ;;
    inspect)
      "$REPO_DIR/pulsar" models check "$SPEC" || rc=$?
      keep_interrupt "$rc" || return 130
      echo
      same_as "./pulsar models check $SPEC"
      wait_continue "Files checked" || return $? ;;
    status)
      local -a checked_cluster=()
      if [ -n "$SERVE_PATH" ]; then
        membership=$(reviewed_membership) || {
          rc=$?
          keep_interrupt "$rc" || return 130
          wait_continue "Cluster changed" || return $?
          return "$RAN"
        }
        checked_cluster=(env "_PULSAR_SERVE_TOPOLOGY=$membership")
      fi
      page_output "Checking the service…" "${checked_cluster[@]}" "$REPO_DIR/pulsar" status "$SPEC" || rc=$?
      keep_interrupt "$rc" || return 130 ;;
  esac
  return "$leave"
}

# ---------------------------------------------------------------------------

SPEC=""
# A diagnosis can highlight its recipe. It cannot select or run a plan.
if [[ -n $SERVE_PATH && $MODE = serve ]]; then SPEC=${PULSAR_MENU_FOCUS_SPEC:-}; fi
rc=0
if [ "$MODE" = restart ]; then
  reload_catalog || { keep_interrupt || exit 130; exit 0; }
  serve_recipe "$RESTART_SPEC" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  exit 0
fi
# A catalog shortcut must still be eligible before discovery or live checks.
# Re-read after membership review because the catalog may have changed meanwhile.
selected_recipe() {
  local title="Recipe unavailable"
  local -a check=()
  if [ -n "$DIAGNOSIS_TARGET" ]; then
    check=(--expected "$DIAGNOSIS_TARGET" --node "$REQUESTED_NODE")
    title="Review recipe and machines"
  fi
  reload_catalog || return $?
  printf '%s' "$CATALOG" | serve_plan selected --spec-id "$SELECTED_SPEC" "${check[@]}" || {
    keep_interrupt || return 130
    wait_continue "$title" || return $?
    return 1
  }
}
DISCARD_CAPTURE=0
if [ -n "$SELECTED_SPEC" ]; then selected_recipe || exit $?; fi
entry_check || rc=$?
[[ $rc != 90 && $rc != 130 ]] || exit "$rc"
if [ -n "$SELECTED_SPEC" ]; then
  if [ "$rc" = 0 ]; then selected_recipe && serve_recipe "$SELECTED_SPEC" || rc=$?; fi
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  [ "$DISCARD_CAPTURE" = 0 ] || exit "$RAN"
  exit "$rc"
fi
[ "$rc" -eq 0 ] || exit 0
FILTER_MODEL="" FILTER_MACHINES=0 resume=""
while true; do
  reload_catalog || { keep_interrupt || exit 130; exit 0; }
  capture_inventory || exit $?
  inventory=()
  [ -n "$INVENTORY_ERROR" ] || inventory=(--inventory "$INVENTORY")
  # Editing a filter reuses this capture, even if the operator pauses
  # longer than the normal inventory refresh interval.
  while true; do
    filters=()
    [ -z "$SERVE_PATH" ] || filters=("--search=$FILTER_MODEL" --machines "$FILTER_MACHINES")
    read_cards "${inventory[@]}" "${filters[@]}" || { keep_interrupt || exit 130; exit 0; }
    if [[ ${#CARD_IDS[@]} = 0 && -z $FILTER_MODEL && $FILTER_MACHINES = 0 ]]; then
      printf '\nThe catalog has no recipe this menu can serve.\n'
      wait_continue "Serve a model" || exit $?
      exit 0
    fi
    if [ -z "$SERVE_PATH" ]; then
      index=$(choose_index "$TITLE" "${CARD_OPTIONS[@]}" "Back") \
        || { rc=$?; keep_interrupt "$rc" || exit 130; exit 0; }
    else
      start=$(menu_position "$SPEC" "${CARD_IDS[@]}")
      if [[ -n $resume && ${CARD_IDS[$start]:-} = "$SPEC" ]]; then index=$start; break; fi
      resume=""
      keep_service=0
      [ "$MODE" != switch ] || keep_service=1
      _UI_KEEP_PARENT="$keep_service" choose_recipe_index "$TITLE" "$SERVE_PATH" "$start" "$CARD_QUERY" "${CARD_OPTIONS[@]}" "Back" \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
      [ -n "$RECIPE_INDEX" ] || continue
      index=$RECIPE_INDEX
    fi
    [ "$index" -lt "${#CARD_IDS[@]}" ] || exit 0
    break
  done
  rc=0
  serve_recipe "${CARD_IDS[$index]}" "$resume" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  resume=""
  if [ "$rc" -eq "$RESELECT" ]; then
    # Rebuild the choices from current observations. Keep only the cursor.
    rm -f -- "$WORK/files.json"
    forget_inventory
    reviewed_membership >/dev/null || {
      keep_interrupt || exit 130
      wait_continue "Cluster changed" || exit $?
      exit 0
    }
    resume=$NODE
    continue
  fi
  # After a run, home redraws with what changed; Models and disk space… looks again.
  if [ "$rc" -eq "$RAN" ]; then [ "$MODE" = ready ] && exit "$RAN"; exit 0; fi
done
