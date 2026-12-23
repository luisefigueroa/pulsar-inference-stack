#!/usr/bin/env bash
# Navigate a captured inventory; existing public commands own every operation.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
[ $# -eq 0 ] || { echo 'error: the inventory menu is interactive; use ./pulsar inventory --json' >&2; exit 2; }
. "$REPO_DIR/scripts/ui.sh"
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
require_gum "the inventory menu" "./pulsar inventory" "see what runs on each node" \
  "./pulsar status SPEC" "check one service now" "./pulsar logs SPEC" "read its containers' output" \
  "./pulsar stop SPEC" "stop it; files are kept" "./pulsar stop --all --yes" "stop every Pulsar service; files are kept"
ui_keep_styles
INVENTORY_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Detailed inventory}"
work=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-inventory-menu.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

refresh_inventory() {
  local rc
  if spin "Checking service inventory…" "$REPO_DIR/pulsar" inventory --json >"$work/inventory.json"; then
    return 0
  else
    rc=$?
  fi
  keep_interrupt "$rc" || exit 130
  printf 'Inventory could not be refreshed; no service actions are available.\n' >&2
  return 1
}

inventory_view() {
  python3 "$REPO_DIR/scripts/inventory_menu.py" --repo-root "$REPO_DIR" --inventory "$work/inventory.json" "$@"
}

load_service() {
  local spec="$1" result kind first second
  shift
  result=$(inventory_view --spec-id "$spec" "$@") || return 1
  STATUS_ARGS=() LOGS_ARGS=() STOP_ARGS=() STOP_QUESTION="" SERVICE_MODEL="" CATALOG_CONFLICT=0
  while IFS=$'\t' read -r kind first second; do
    case "$kind" in
      header) printf '%s\n' "$first" ;;
      status) STATUS_ARGS=("$first"); [ "$second" = - ] || STATUS_ARGS+=(--node "$second") ;;
      logs) LOGS_ARGS=("$first") ;;
      model) SERVICE_MODEL="$first" ;;
      conflict) CATALOG_CONFLICT=1 ;;
      stop) STOP_ARGS=("$first"); [ "$second" = - ] || STOP_ARGS+=(--node "$second") ;;
      confirm) STOP_QUESTION="$first" ;;
    esac
  done <<<"$result"
}

service_actions() {
  # KIND is service for a catalog spec, other for a Pulsar service outside the catalog.
  local spec="$1" kind="${2:-service}" index choice rc title="Selected catalog service"
  local path="" focus="" start="" logs_label="Service logs" catalog_label="Open in catalog"
  if [ -n "$INVENTORY_PATH" ]; then logs_label="View logs"; catalog_label="Open in catalog…"; fi
  local -a actions=() options=() STATUS_ARGS=() LOGS_ARGS=() STOP_ARGS=()
  local STOP_QUESTION="" SERVICE_MODEL="" CATALOG_CONFLICT started subject
  [ "$kind" = service ] || title="Selected service outside the catalog"
  local -a selection=()
  if [ -n "$INVENTORY_PATH" ]; then
    [[ ${3:-} =~ ^[0-9a-f]{64}$ ]] || return 1
    selection=(--selected "$3")
  fi
  while load_service "$spec" "${selection[@]}"; do
    subject="${SERVICE_MODEL:+$SERVICE_MODEL }[${spec:0:12}]"
    # Detailed status needs a catalog spec; the view leaves it out otherwise.
    options=() actions=()
    if [[ -n $INVENTORY_PATH && $CATALOG_CONFLICT = 1 ]]; then
      printf '%s\n' "The selected spec conflicts with the inventory. Refresh inventory." | python3 -m scripts.terminal_format --text
      STATUS_ARGS=() LOGS_ARGS=() STOP_ARGS=()
    fi
    if [ "${#STATUS_ARGS[@]}" -ne 0 ]; then options+=("Detailed status"); actions+=(status); fi
    if [ "${#LOGS_ARGS[@]}" -ne 0 ]; then options+=("$logs_label"); actions+=(logs); fi
    if [[ -z $INVENTORY_PATH && ${#STOP_ARGS[@]} != 0 ]]; then options+=("Stop service"); actions+=(stop); fi
    if [[ $kind = service && ( -z $INVENTORY_PATH || $CATALOG_CONFLICT = 0 ) ]]; then
      options+=("$catalog_label"); actions+=(catalog)
    fi
    options+=("Refresh inventory"); actions+=(refresh)
    if [[ -n $INVENTORY_PATH && ${#STOP_ARGS[@]} != 0 ]]; then
      options[-1]+=$'\n'
      options+=("Stop service"); actions+=(stop)
    fi
    options+=("Back"); actions+=(back)
    if [ -n "$INVENTORY_PATH" ]; then
      path="$INVENTORY_PATH › $subject"
      start=$(menu_position "$focus" "${actions[@]}")
    fi
    index=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" choose_index "$title" "${options[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    choice="${actions[$index]}"
    focus=$choice
    case "$choice" in
      status)
        rc=0 started=$SECONDS
        page_output "Checking service status…" "$REPO_DIR/scripts/with-connect-card.sh" "$REPO_DIR/pulsar" status "${STATUS_ARGS[@]}" || rc=$?
        keep_interrupt "$rc" || return 130
        # Not running (1) and not observable (3) need different next steps.
        [ "$rc" -eq 0 ] || report_outcome status "Detailed status" "$subject" "$rc" \
          "$(elapsed_text $((SECONDS - started)))" --command "$REPO_DIR/pulsar" status "${STATUS_ARGS[@]}"
        ;;
      logs)
        # Read-only; a failed read is held on screen until Continue.
        rc=0
        if [ -n "$INVENTORY_PATH" ]; then
          selected_service_logs "$work/inventory.json" "$spec" || rc=$?
        else
          page_output "Reading service logs…" "$REPO_DIR/pulsar" logs "${LOGS_ARGS[@]}" || rc=$?
        fi
        keep_interrupt "$rc" || return 130
        [ "$rc" -eq 0 ] || wait_continue || return $?
        ;;
      stop)
        if [ -n "$INVENTORY_PATH" ]; then
          rc=0
          reviewed_stop --reference "$work/inventory.json" stop "$spec" || rc=$?
          keep_interrupt "$rc" || return 130
          [ "$rc" -ne 1 ] || continue
          wait_continue || return $?
          refresh_inventory || return 0
          continue
        fi
        # Show fresh scope and ownership before asking for stop approval.
        refresh_inventory || return 0
        load_service "$spec" || return 0
        [ "${#STOP_ARGS[@]}" -gt 0 ] || continue
        confirm "$STOP_QUESTION" no \
          || { rc=$?; echo 'Nothing was stopped.'; keep_interrupt "$rc" || return 130; continue; }
        rc=0 started=$SECONDS
        "$REPO_DIR/pulsar" stop "${STOP_ARGS[@]}" || rc=$?
        keep_interrupt "$rc" || return 130
        # The same outcome line as the catalog menu's operations, held on
        # screen until Continue.
        report_outcome stop Stop "$subject" "$rc" "$(elapsed_text $((SECONDS - started)))" \
          --command "$REPO_DIR/pulsar" stop "${STOP_ARGS[@]}"
        wait_continue || return $?
        ;;
      catalog)
        # A local Browse visit returns to this captured service. A command
        # in the recipe marks the capture stale and requires a fresh view.
        rc=0
        PULSAR_MENU_PARENT="$path" PULSAR_CATALOG_BROWSE="${path:+1}" \
          PULSAR_CATALOG_OPEN_SPEC="$spec" PULSAR_CATALOG_INVENTORY="$work/inventory.json" \
          "$REPO_DIR/pulsar" models menu || rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
        if [[ -n $path && $rc = 0 ]]; then continue; fi
        ;;
      refresh) ;;
      *) return 0 ;;
    esac
    refresh_inventory || return 0
  done
  return 0
}

# stop --all with --yes, after a fresh inventory names what it would remove.
stop_every_service() {
  local result kind first second question="" rc started
  refresh_inventory || return 0
  result=$(inventory_view) || return 0
  while IFS=$'\t' read -r kind first second; do
    if [ "$kind" = incomplete ]; then
      printf 'Inventory incomplete. Nothing was stopped. Refresh the inventory.\n' | python3 -m scripts.terminal_format --text
      return 0
    fi
    [ "$kind" != stopall ] || question="$first"
  done <<<"$result"
  if [ -z "$question" ]; then
    printf 'No Pulsar service was observed just now; nothing was stopped.\n'
    return 0
  fi
  confirm "$question" no || { rc=$?; echo 'Nothing was stopped.'; keep_interrupt "$rc" || return 130; return 0; }
  rc=0 started=$SECONDS
  "$REPO_DIR/pulsar" stop --all --yes || rc=$?
  keep_interrupt "$rc" || return 130
  report_outcome stop Stop "every Pulsar service" "$rc" \
    "$(elapsed_text $((SECONDS - started)))" --command "$REPO_DIR/pulsar" stop --all --yes
  wait_continue
}

focus="" start=""
home_args=()
[ -z "$INVENTORY_PATH" ] || home_args=(--from-home)
while true; do
  ids=() kinds=() labels=() keys=() stop_all=0 incomplete=0
  if refresh_inventory && result=$(inventory_view "${home_args[@]}"); then
    while IFS=$'\t' read -r kind first second selection; do
      case "$kind" in
        header) printf '%s\n' "$first" ;;
        # Catalog services first, then Pulsar services outside the catalog.
        service|other) ids+=("$first"); kinds+=("$kind"); labels+=("$second"); keys+=("service:${selection:-$first}") ;;
        incomplete) incomplete=1 ;;
        stopall) stop_all=1 ;;
      esac
    done <<<"$result"
  fi
  labels+=("Refresh inventory" "Show full inventory"); keys+=(refresh full)
  if [[ $stop_all = 1 && $incomplete = 0 && -z $INVENTORY_PATH ]]; then labels+=("Stop every Pulsar service…"); keys+=(stop_all); fi
  labels+=("Back"); keys+=(back)
  if [[ -n $INVENTORY_PATH && -n $focus ]]; then
    start=$(menu_position --or-back "$focus" "${keys[@]}")
  fi
  index=$(_UI_MENU_PATH="$INVENTORY_PATH" PULSAR_CHOOSE_DEFAULT="$start" \
    choose_index "Select a service" "${labels[@]}") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
  focus=${keys[$index]}
  if [ "$index" -lt "${#ids[@]}" ]; then
    service_actions "${ids[$index]}" "${kinds[$index]}" "${focus#service:}" \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; }
    continue
  fi
  case "$focus" in
    refresh) ;;
    full)
      rc=0
      page_output "Checking service inventory…" "$REPO_DIR/pulsar" inventory || rc=$?
      keep_interrupt "$rc" || exit 130
      ;;
    stop_all)
      rc=0
      stop_every_service || rc=$?
      keep_interrupt "$rc" || exit 130
      ;;
    *) exit 0 ;;
  esac
done
