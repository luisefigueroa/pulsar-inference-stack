#!/usr/bin/env bash
# Running services… (home menu): what runs, how to reach it, and what to do.
#
# Entering takes one service inventory (./pulsar inventory --json). The last
# one saved on disk is not reused: a Stop or a Start run elsewhere, from
# another menu or the command line, does not change it. Home always opens
# the list, including a sole service. Only that list can stop all services.
# A node that did not answer makes what runs
# there unknown, not absent. Each fact on a service's card says where it came
# from and how old it is (scripts/services_page.py). Its choices:
#   Check it now      ./pulsar status SPEC: its API, key and health
#   Check health      the recorded API's /health endpoint (from Home)
#   Verify running service  ./pulsar observe --service-id ID --json
#   How to connect    the Connect card from that check (a first request)
#   Logs              ./pulsar logs SPEC, in the pager
#   Restart…          Stop then Start of the same recipe on the same nodes,
#                     as a plan that starts on Cancel (serve-menu.sh --restart)
#   Switch to another model…
#                     the Serve list; its plan stops this service directly
#                     before Start (serve-menu.sh --switch-from)
#   Stop service…     check the selected service, confirm, then recheck under lock
#   Stop all services…  same review for all managed containers on the list
# GPU work and containers Pulsar did not start are named read-only and
# offered nothing. A service outside the catalog can be stopped and its logs
# read; it gets no Check it now, Restart or Switch. The capture is reused
# while it is under a minute old, so no choice probes twice in a row; a Stop
# or a Start forgets it, and Check it now's result with it. Nothing here
# passes --replace, --pull-image or --accept-memory-warn.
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
require_gum "Running services…" \
  "./pulsar inventory" "what runs on each node, with its age" \
  "./pulsar status SPEC" "check it now: its API, key and health" \
  "./pulsar logs SPEC" "read its containers' output" \
  "./pulsar observe --service-id ID --json" "verify the recorded recipe, containers and files" \
  "./pulsar stop SPEC" "stop it; model files are kept" \
  "./pulsar start SPEC" "then start it again: Restart" \
  "./pulsar start OTHER --dry-run" "switch: its checks; then stop it and start OTHER" \
  "./pulsar stop --all --yes" "stop every Pulsar service; model files are kept"
ui_keep_styles

WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-services.XXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
# The width is read once, before any capture: a captured stdout hides the terminal.
COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
page() { python3 -m scripts.services_page "$@" --repo-root "$REPO_DIR" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"}; }
text() { python3 -m scripts.terminal_format --text; }
same_as() { python3 -m scripts.terminal_format --same-as "$1"; }
CHANGED=4
SERVICES_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Running services}"

LIST_FOCUS=""
HOME_ARGS=()
STARTED_LAUNCH=()
STARTED_CONTAINERS=""
[ -z "$SERVICES_PATH" ] || HOME_ARGS=(--from-home)

COMMAND=()
COMMAND_SHOWN=""
resolve() {
  COMMAND=("$@")
  [ "${COMMAND[0]:-}" != ./pulsar ] || COMMAND[0]="$REPO_DIR/pulsar"
}

CATALOG=$("$REPO_DIR/pulsar" models list --json) || {
  keep_interrupt || exit 130
  printf '\n✗ The catalog could not be read, so services cannot be named; the reason is above.\n'
  wait_continue "Catalog error" || exit $?
  exit 0
}
view() { page "$@" --inventory "$INVENTORY" <<<"$CATALOG"; }

# Capture the status as well as the rows. A failed reader can print a
# complete-looking selection before it stops.
service_command() {
  local rows
  rows=$(view command --conf "$1" --action "$2") || return $?
  [ -n "$rows" ] || return 1
  COMMAND_SHOWN=$(view command --conf "$1" --action "$2" --shown) || return $?
  [ -n "$COMMAND_SHOWN" ] || return 1
  mapfile -t COMMAND <<<"$rows"
  resolve "${COMMAND[@]}"
}

# ---------------------------------------------------------------------------
# One service inventory
# ---------------------------------------------------------------------------

INVENTORY="$WORK/inventory.json" INVENTORY_AT=0 INVENTORY_ERROR=""
# Keep the last check for this observed launch, even if the inventory ages out.
STATUS_KEY="" STATUS_RC="" STATUS_AT="" STATUS_FILE="$WORK/status.json"
capture_inventory() {
  local now rc=0
  now=$(date +%s)
  if [ -s "$INVENTORY" ] && [ "$INVENTORY_AT" -gt 0 ] && [ $((now - INVENTORY_AT)) -lt 60 ]; then return 0; fi
  spin "Checking running services on every node…" bash -c '"$@" 2>"$0"' "$WORK/inventory.err" \
    "$REPO_DIR/pulsar" inventory --json >"$INVENTORY.next" || rc=$?
  keep_interrupt "$rc" || return 130
  # A node that did not answer still gives a document; the page names that node.
  if [[ -z $SERVICES_PATH || $rc = 0 ]] && page services --inventory "$INVENTORY.next" <<<"$CATALOG" >/dev/null 2>"$WORK/inventory-read.err"; then
    mv -f -- "$INVENTORY.next" "$INVENTORY"
    INVENTORY_AT=$now INVENTORY_ERROR=""
  else
    keep_interrupt || return 130
    rm -f -- "$INVENTORY.next" "$INVENTORY"
    INVENTORY_AT=0 INVENTORY_ERROR="the service inventory exited $rc without a readable result"
    if [[ -n $SERVICES_PATH && $rc != 0 ]]; then INVENTORY_ERROR="the service inventory exited $rc"; fi
  fi
}
# A Stop or a Start makes the capture and the last check stale.
forget() { INVENTORY_AT=0 STATUS_KEY=""; }
status_args() {
  [ "$STATUS_KEY" = "$1" ] || return 0
  printf '%s\n' --status "$STATUS_FILE" --status-rc "$STATUS_RC" --status-at "$STATUS_AT"
}

# ---------------------------------------------------------------------------
# The choices
# ---------------------------------------------------------------------------

# check_now CONF KEY: ./pulsar status, its output shown, its result kept for the card.
check_now() {
  local conf="$1" rc=0
  service_command "$conf" check || return $?
  rm -f -- "$STATUS_FILE"
  page_output "Checking the service now…" env PULSAR_SERVICE_RESULT_FILE="$STATUS_FILE" "${COMMAND[@]}" || rc=$?
  keep_interrupt "$rc" || return 130
  STATUS_KEY=$2 STATUS_RC=$rc STATUS_AT=$(date +%s)
  same_as "$COMMAND_SHOWN"
}

# connect CONF KEY: the Connect card from this page's last check of it, checking first when there is none.
connect() {
  local conf="$1" card="" age
  if [ "$STATUS_KEY" != "$2" ] || [ "$STATUS_RC" != 0 ]; then check_now "$conf" "$2" || return $?; fi
  if [ "$STATUS_RC" = 0 ]; then
    card=$(python3 "$REPO_DIR/scripts/connect_card.py" --result "$STATUS_FILE" 2>/dev/null) || {
      keep_interrupt || return 130
      card=""
    }
  fi
  if [ -n "$card" ]; then
    printf '%s\n' "$card"
    age=$(python3 -c 'import sys; from model_library.catalog import age_text; print(age_text(int(sys.argv[1])))' \
      $(( $(date +%s) - STATUS_AT ))) || return $?
    printf '\nFrom Check it now, %s.\n' "$age" | text || return $?
  else
    printf '\n✗ Check it now did not find its API, so there is no first request to show; the reason is above.\n' | text || return $?
  fi
  wait_continue "How to connect" || return $?
}

# From Home, recheck the exact launch before displaying a request or
# contacting the API. Load any configured key only inside the health process.
service_access() {
  local conf="$1" action="$2" title="How to connect" rc=0
  local -a command=("$REPO_DIR/scripts/service-check.sh" "$action" "$conf" "$INVENTORY")
  if [ "$action" = health ]; then
    title="Check health"
    STATUS_KEY=""
    page_output "Checking the API…" "${command[@]}" "$STATUS_FILE" || rc=$?
    if [ "$rc" = 0 ]; then STATUS_KEY=$3 STATUS_RC=0 STATUS_AT=$(date +%s); fi
  else
    # Gum's pager inserts borders and hard breaks inside the copyable request.
    # Let the terminal wrap it and keep the original lines in scrollback.
    PAGE_OUTPUT_IN_PLACE=1
    spin "Checking the running service…" "${command[@]}" || rc=$?
  fi
  keep_interrupt "$rc" || return 130
  [ "$rc" = 0 ] || forget
  if [ "${PAGE_OUTPUT_IN_PLACE:-1}" = 1 ]; then wait_continue "$title" || return $?; fi
  return 0
}

logs() {
  local conf="$1" rc=0
  if [ -n "$SERVICES_PATH" ]; then
    selected_service_logs "$INVENTORY" "$conf" "$STARTED_CONTAINERS" || rc=$?
    [ "$rc" = 0 ] || forget
  else
    service_command "$conf" logs || return $?
    page_output "Reading its logs…" "${COMMAND[@]}" || rc=$?
  fi
  keep_interrupt "$rc" || return 130
  # The public command can also read a replacement under the same spec.
  if [ -z "$SERVICES_PATH" ]; then
    same_as "$COMMAND_SHOWN" || return $?
  fi
  # A failed read is held on screen until Continue.
  [ "$rc" -eq 0 ] || wait_continue "Logs" || return $?
}

# plan_from_here ACTION CONF PATH: Restart… or Switch to another model…, through
# Serve a model…'s plan and run, with this page's capture; with no ACTION,
# Serve a model… itself.
plan_from_here() {
  local action="$1" conf="$2" rc=0 at rows
  local -a arguments=()
  if [ -n "$action" ]; then
    rows=$(view command --conf "$conf" --action "$action") || rc=$?
    keep_interrupt "$rc" || return 130
    if [[ $rc != 0 || -z $rows ]]; then
      printf 'The service plan could not be read. Nothing changed.\n' >&2
      return 0
    fi
    mapfile -t arguments <<<"$rows"
  fi
  rm -f -- "$INVENTORY.at"
  PULSAR_MENU_PARENT="$3" "$REPO_DIR/scripts/serve-menu.sh" "${arguments[@]}" \
    --inventory "$INVENTORY" --inventory-at "$INVENTORY_AT" \
    || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  # 0 when a Stop or a Start ran there: what runs, and the last check, are stale.
  at=$(cat -- "$INVENTORY.at" 2>/dev/null) || at=0
  [[ "$at" =~ ^[0-9]+$ ]] || at=0
  if [ "$at" -eq 0 ]; then
    forget
  else
    INVENTORY_AT=$at
    # Back from an unexecuted plan returns to the service that opened it.
    # service_page checks that it is still present before offering actions.
    if [[ -n $3 && -n $conf && $rc = 0 ]]; then return 0; fi
  fi
  return "$CHANGED"
}

# From Home, a cached row selects a service. Only a fresh preview can
# authorize a stop. Never fall back to an unbounded command on refusal.
stop_from_home() {
  local rc=0
  reviewed_stop "$@" || rc=$?
  case "$rc" in
    1)
      [ "$STOP_REVIEW_CHANGED" = 0 ] || forget
      return 0 ;;
    130) return 130 ;;
  esac
  forget
  wait_continue "Stop" || return $?
  return "$CHANGED"
}

# A detailed inventory can stop a service. Refresh the list on return.
details() {
  local rc=0
  PULSAR_MENU_PARENT="$SERVICES_PATH" "$REPO_DIR/pulsar" inventory menu || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  forget
  return "$CHANGED"
}

# stop_one CONF: today's question, then ./pulsar stop. Returns CHANGED when it ran.
stop_one() {
  local conf="$1" question rc=0 name
  if [ -n "$SERVICES_PATH" ]; then
    # A new launch of the same recipe can have the same confirmation text.
    stop_from_home --reference "$INVENTORY" stop "$conf"
    return $?
  fi
  capture_inventory || return $?
  question=$(view question --conf "$conf" 2>/dev/null) || {
    keep_interrupt || return 130
    printf '\nStop is not offered for it now; the card says why.\n' | text
    return 0
  }
  confirm "$question" no || { rc=$?; echo 'Nothing was stopped.'; keep_interrupt "$rc" || return 130; return 0; }
  service_command "$conf" stop || return $?
  name=$(view command --conf "$conf" --action model) || return $?
  "${COMMAND[@]}" || rc=$?
  forget
  keep_interrupt "$rc" || { page outcome --action stop --rc 130 --name "$name" --shown "$COMMAND_SHOWN"; return 130; }
  echo
  page outcome --action stop --rc "$rc" --name "$name" --shown "$COMMAND_SHOWN" || return $?
  wait_continue "Stop" || return $?
  return "$CHANGED"
}

# stop_every: stop --all's question, naming each service it removes, then the command.
stop_every() {
  local question rc=0
  if [ -n "$SERVICES_PATH" ]; then stop_from_home stop-all; return $?; fi
  capture_inventory || return $?
  question=$(view question --all 2>/dev/null) || {
    keep_interrupt || return 130
    printf '\nStop every service is unavailable. Nothing was stopped. Check the service inventory.\n' | text
    return 0
  }
  confirm "$question" no || { rc=$?; echo 'Nothing was stopped.'; keep_interrupt "$rc" || return 130; return 0; }
  "$REPO_DIR/pulsar" stop --all --yes || rc=$?
  forget
  keep_interrupt "$rc" || return 130
  echo
  page outcome --action stop-all --rc "$rc" --shown "./pulsar stop --all --yes" || return $?
  wait_continue "Stop every service" || return $?
  return "$CHANGED"
}

# ---------------------------------------------------------------------------
# The screens
# ---------------------------------------------------------------------------

# service_page CONF [SELECTION]: one service until Back (0), a change
# that makes the page look again (CHANGED), Home (90) or Ctrl-C (130).
service_page() {
  local conf="$1" selected="${2:-}" observed key choice rc action label model path="" focus="" start=0
  local -a actions=() labels=() status=()
  local report="$WORK/service.txt" rows summary above choices
  while true; do
    # Reading the catalog can outlast the cache. Only an operation invalidates the return to this card.
    if [[ $focus != catalog || $INVENTORY_AT = 0 ]]; then capture_inventory || return $?; fi
    check_started_launch || return $?
    [ -z "$INVENTORY_ERROR" ] || return "$CHANGED"
    observed=$(view services "${HOME_ARGS[@]}" | awk -F'\t' -v conf="$conf" 'index($0, conf "\t") == 1 {print $2}') || return $?
    if [ -z "$observed" ]; then
      printf '\nThat service was not seen just now.\n' | text
      return "$CHANGED"
    fi
    key=$conf
    if [ -n "$SERVICES_PATH" ]; then
      key=$observed
      if [[ -n $selected && $observed != "$selected" ]]; then
        printf '\nThe service changed. Select it again from the refreshed list.\n' | text
        return "$CHANGED"
      fi
      selected=$observed
      model=$(view command --conf "$conf" --action model) || return $?
      path="$SERVICES_PATH › $model"
    fi
    mapfile -t status < <(status_args "$key")
    COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
    view screen "${HOME_ARGS[@]}" --conf "$conf" "${status[@]}" >"$report" || return $?
    actions=() labels=()
    choices=$(view choices "${HOME_ARGS[@]}" --conf "$conf" "${status[@]}") || return $?
    [ -n "$choices" ] || return 1
    while IFS=$'\t' read -r action label; do actions+=("$action"); labels+=("$label"); done <<<"$choices"
    echo
    above="" start=0
    if [[ -n $path ]] && rows=$(_ui_terminal_rows) && (( $(wc -l <"$report") + ${#labels[@]} + 6 > rows )); then
      summary=$(view screen --from-home --summary --conf "$conf" "${status[@]}") || return $?
      printf '%s\n' "$summary"
      above=$(wc -l <<<"$summary")
      actions=(report "${actions[@]}") labels=("Show report again" "${labels[@]}")
      start=1
    else
      cat "$report"
    fi
    [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
    # Reopen the captured report without refreshing an older inventory.
    while true; do
      choice=$(_UI_MENU_PATH="$path" _UI_CHOOSE_ABOVE="$above" PULSAR_CHOOSE_DEFAULT="$start" \
        choose_index "Running services" "${labels[@]}") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      [ "${actions[$choice]}" = report ] || break
      _UI_PAGER_LINES=0 page_output "" cat "$report" || return $?
      start=$choice
    done
    [ -z "$path" ] || focus=${actions[$choice]}
    rc=0
    case "${actions[$choice]}" in
      health|request) service_access "$conf" "${actions[$choice]}" "$key" || rc=$? ;;
      check) check_now "$conf" "$key" || rc=$? ;;
      connect) connect "$conf" "$key" || rc=$? ;;
      logs) logs "$conf" || rc=$? ;;
      verify)
        page_output "Verifying the recorded launch on every serving machine…" \
          "$REPO_DIR/scripts/service-check.sh" verify "$conf" "$INVENTORY" || rc=$?
        keep_interrupt "$rc" || return 130
        [ "$rc" = 0 ] || forget
        if [ "${PAGE_OUTPUT_IN_PLACE:-1}" = 1 ]; then wait_continue "Verify running service" || rc=$?; fi ;;
      catalog)
        PULSAR_MENU_PARENT="$path" PULSAR_CATALOG_BROWSE=1 PULSAR_CATALOG_OPEN_SPEC="$conf" \
          PULSAR_CATALOG_INVENTORY="$INVENTORY" "$REPO_DIR/pulsar" models menu || rc=$?
        if [ "$rc" = "$CHANGED" ]; then forget; rc=0; fi ;;
      again) INVENTORY_AT=0 ;;
      restart) plan_from_here restart "$conf" "$path" || rc=$? ;;
      switch) plan_from_here switch "$conf" "$path" || rc=$? ;;
      stop) stop_one "$conf" || rc=$? ;;
      stop-all) [ -z "$SERVICES_PATH" ] || return 1; stop_every || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ "$rc" -ne "$CHANGED" ] || return "$CHANGED"
  done
}

# choose_service_row START COUNT ID... LABEL...
# Diagnostics do not refresh the inventory. Return to the same choices
# even if the report stayed open longer than the inventory's usual age.
choose_service_row() {
  local start="$1" count="$2" rc
  shift 2
  local -a row_ids=("${@:1:count}")
  shift "$count"
  while true; do
    LIST_ROW=$(_UI_MENU_PATH="$SERVICES_PATH" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Running services" "$@") || return $?
    [ "${row_ids[$LIST_ROW]}" = doctor ] || return 0
    start=$LIST_ROW rc=0
    _UI_PAGER_LINES=0 page_output "Running diagnostics…" "$REPO_DIR/pulsar" doctor || rc=$?
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# list_page: restore only the same launch or action after a refresh.
list_page() {
  local choice rc action label conf key body start=0 records choices
  local -a confs=() keys=() options=() actions=()
  while true; do
    capture_inventory || return $?
    [ -z "$INVENTORY_ERROR" ] || return "$CHANGED"
    confs=() keys=() options=() actions=()
    records=$(view names "${HOME_ARGS[@]}") || return $?
    while IFS=$'\t' read -r conf key body; do
      [ -n "$conf" ] || continue
      if [ -z "$SERVICES_PATH" ]; then body=$key; key=$conf; fi
      confs+=("$conf"); keys+=("$key"); options+=("${body//$'\x1f'/$'\n'}")
    done <<<"$records"
    [[ -n $SERVICES_PATH || ${#confs[@]} -gt 1 ]] || return "$CHANGED"
    choices=$(view choices "${HOME_ARGS[@]}") || return $?
    [ -n "$choices" ] || return 1
    while IFS=$'\t' read -r action label; do actions+=("$action"); options+=("$label"); done <<<"$choices"
    echo
    view screen "${HOME_ARGS[@]}" || return $?
    [ -z "$LIST_FOCUS" ] || start=$(menu_position --or-back "$LIST_FOCUS" "${keys[@]}" "${actions[@]}")
    choose_service_row "$start" "${#options[@]}" "${keys[@]}" "${actions[@]}" "${options[@]}" \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    choice=$LIST_ROW rc=0
    if [ "$choice" -lt "${#confs[@]}" ]; then
      [ -z "$SERVICES_PATH" ] || LIST_FOCUS=${keys[$choice]}
      service_page "${confs[$choice]}" "$LIST_FOCUS" || rc=$?
    else
      action=${actions[$((choice - ${#confs[@]}))]}
      [ -z "$SERVICES_PATH" ] || LIST_FOCUS=$action
      case "$action" in
        serve) plan_from_here "" "" "$SERVICES_PATH" || rc=$? ;;
        again) INVENTORY_AT=0; return "$CHANGED" ;;
        inventory) details || rc=$? ;;
        stop-all) stop_every || rc=$? ;;
        *) return 0 ;;
      esac
    fi
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ "$rc" -ne "$CHANGED" ] || return "$CHANGED"
  done
}

# none_page: nothing seen running, said only as far as every node answered.
none_page() {
  local choice rc action label choices
  local -a actions=() labels=()
  echo
  view screen || return $?
  choices=$(view choices) || return $?
  [ -n "$choices" ] || return 1
  while IFS=$'\t' read -r action label; do actions+=("$action"); labels+=("$label"); done <<<"$choices"
  choice=$(_UI_MENU_PATH="$SERVICES_PATH" choose_index "Running services" "${labels[@]}") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  case "${actions[$choice]}" in
    serve) plan_from_here "" "" "$SERVICES_PATH" ;;
    again) forget; return "$CHANGED" ;;
    *) return 0 ;;
  esac
}

# Check the same capture the service page will show, including after a refresh
# or a return from a plan. A replacement can share both the spec and plan ID.
check_started_launch() {
  [ "${#STARTED_LAUNCH[@]}" -gt 0 ] || return 0
  local rc=0
  if [ -n "$INVENTORY_ERROR" ]; then
    printf '\nThe running service could not be checked. Open Running services to refresh it.\n' | text
    rc=1
  else
    python3 -m scripts.service_verification --repo-root "$REPO_DIR" started \
      --input "$INVENTORY" "${STARTED_LAUNCH[@]}" || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    keep_interrupt "$rc" || return 130
    wait_continue "Service unavailable" || return $?
    return "$CHANGED"
  fi
}

# The service page takes its own capture. Direct actions need one here.
if [ "${1:-}" = --started ]; then
  [[ $# = 5 && -n $SERVICES_PATH && $2 =~ ^[0-9a-f]{64}$ && $3 =~ ^[0-9a-f]{64}$ ]] || exit 2
  SERVICES_PATH=$PULSAR_MENU_PARENT
  STARTED_CONTAINERS=$5
  STARTED_LAUNCH=(--conf "$2" --plan "$3" --containers "$STARTED_CONTAINERS")
  case "$4" in
    open) service_page "$2"; exit $? ;;
    request|logs) capture_inventory || exit $?; check_started_launch || exit $? ;;
    *) exit 2 ;;
  esac
  if [ "$4" = request ]; then service_access "$2" request; else logs "$2"; fi
  exit 0
fi

while true; do
  rc=0
  capture_inventory || rc=$?
  keep_interrupt "$rc" || exit 130
  if [ -n "$INVENTORY_ERROR" ]; then
    printf '\n✗ Running services could not be checked: %s. What runs is unknown, not absent.\n' \
      "$INVENTORY_ERROR" | text
    actions=(again back) labels=("Look again" "Back")
    if [ -n "$SERVICES_PATH" ]; then
      actions=(again inventory doctor back)
      labels=("Refresh services" "Detailed inventory…" "Run diagnostics" "Back")
    fi
    choose_service_row "$((${#labels[@]} - 1))" "${#labels[@]}" "${actions[@]}" "${labels[@]}" \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
    case "${actions[$LIST_ROW]}" in
      inventory) details || rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc" ;;
      again) ;;
      *) exit 0 ;;
    esac
    forget
    continue
  fi
  if [ -n "$SERVICES_PATH" ]; then
    list_page || rc=$?
  else
    records=$(view services | cut -f1) || exit $?
    found=()
    if [ -n "$records" ]; then mapfile -t found <<<"$records"; fi
    case "${#found[@]}" in
      0) none_page || rc=$? ;;
      1) service_page "${found[0]}" || rc=$? ;;
      *) list_page || rc=$? ;;
    esac
  fi
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  [ "$rc" -eq "$CHANGED" ] || exit 0
done
