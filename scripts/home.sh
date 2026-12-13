#!/usr/bin/env bash
# The Pulsar menu: what the operator came to do, not a list of tools.
# Local files decide whether cluster setup is complete. Entering the menu runs
# no SSH, Docker, GPU or Hugging Face probes: the status block reads only
# saved records, each with its age (scripts/cluster_status.py home).
#
# Models… opens a local menu for catalog browsing and model management.
# Storage… opens the storage overview, with the same management controls.
# Before setup, the first row follows saved membership and SSH identities.
# Guided setup uses saved membership when only SSH setup remains. Invalid
# membership goes to the Forget preview. Before SSH setup, saved membership
# opens directly from Home. Browsing stays read-only.
# After setup, Help and troubleshooting… holds Advanced: single operations…,
# including the existing Model files page.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
if [ ! -t 0 ] && [ "${PULSAR_FORCE_MENU:-0}" != 1 ]; then exec "$REPO_DIR/pulsar" help; fi
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"

review_catalog_error() {
  printf '\n✗ The catalog could not be displayed; review the error above.\n  exit %s\n' "$1"
  wait_continue "Catalog error"
}

# catalog_menu ARGS...: the catalog menu, held on screen when it fails.
catalog_menu() {
  local rc=0
  "$REPO_DIR/pulsar" models menu "$@" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  [ "$rc" -eq 0 ] || review_catalog_error "$rc" || return $?
}

# Advanced holds the configured menus under Help after setup.
advanced_menu() {
  local choice rc selected=0 path="Home › Help and troubleshooting › Advanced"
  while true; do
    rc=0
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" choose_index "Advanced: single operations" "Catalog and storage" \
      "Model files and disk space (checks nodes now)" "Live service inventory" "Cluster topology" \
      "Archive storage configuration" "Back") || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    selected=$choice
    case "$choice" in
      0) PULSAR_MENU_PARENT="$path" catalog_menu || rc=$? ;;
      1) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" models files || rc=$? ;;
      2) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" inventory menu || rc=$? ;;
      3) PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/topology.sh" menu || rc=$? ;;
      4) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" configure archive-root menu || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# Help and troubleshooting…: after setup, Why will a model not start?
# (scripts/why-not-start.sh); then diagnostics, the guides and the command
# reference, each opening in the pager and returning here. Advanced is
# available after setup. Back or Esc returns home.
help_menu() {
  local choice rc selected=0 path="Home › Help and troubleshooting"
  local -a labels=() actions=()
  if [ "$complete" = 1 ]; then labels+=("Why will a model not start?"); actions+=(why); fi
  labels+=("Run diagnostics (checks nodes now)" "What the words mean" "What the labels mean" "How serving works"
    "Command reference")
  actions+=(doctor terms labels workflow reference)
  if [ "$complete" = 1 ]; then labels+=("Advanced: single operations…"); actions+=(advanced); fi
  labels+=("Back")
  actions+=(back)
  while true; do
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" choose_index "Help and troubleshooting" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    selected=$choice
    rc=0
    case "${actions[$choice]}" in
      why) PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/why-not-start.sh" || rc=$? ;;
      # Long output opens in the pager, so this menu cannot bury it.
      doctor) page_output "Running diagnostics…" "$REPO_DIR/pulsar" doctor || rc=$? ;;
      terms) page_output "" "$REPO_DIR/pulsar" help terms || rc=$? ;;
      labels) page_output "" "$REPO_DIR/pulsar" help labels || rc=$? ;;
      workflow) page_output "" "$REPO_DIR/pulsar" help workflow || rc=$? ;;
      reference) page_output "" "$REPO_DIR/pulsar" help || rc=$? ;;
      advanced) advanced_menu || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# Only an explicit request for models on this cluster opens the file scan.
# Browsing uses saved observations until an explicit operation asks for more.
models_menu() {
  local choice rc selected=0
  local -a actions=(browse local_models back)
  local -a labels=("Browse catalog…" $'Models on this cluster…\n  Checks files and disk space\n' "Back")
  while true; do
    choice=$(PULSAR_CHOOSE_DEFAULT=$selected choose_index "Home › Models" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    selected=$choice
    rc=0
    case "${actions[$choice]}" in
      browse) PULSAR_MENU_PARENT="Home › Models" PULSAR_CATALOG_BROWSE=1 catalog_menu || rc=$? ;;
      local_models) PULSAR_MENU_PARENT="Home › Models" "$REPO_DIR/scripts/models-menu.sh" || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

# The interactive overview returns 10 to open management. Without a menu
# session, management reads the files and storage budget directly.
storage_menu() {
  local rc=0
  if [[ -z ${PULSAR_MENU_SESSION:-} ]]; then
    "$REPO_DIR/scripts/models-menu.sh"
    return $?
  fi
  while true; do
    rc=0
    python3 "$REPO_DIR/scripts/storage_overview.py" view || rc=$?
    [ "$rc" -eq 10 ] || return "$rc"
    "$REPO_DIR/scripts/models-menu.sh" || return $?
  done
}

SETUP_PY="${PULSAR_SETUP_STATUS_PY:-$REPO_DIR/scripts/setup_status.py}"
status_json=$(python3 "$SETUP_PY" --repo-root "$REPO_DIR" --format json)
read -r complete topology_state setup_label < <(printf '%s' "$status_json" | python3 -c 'import json,sys
d=json.load(sys.stdin)
print("1" if d["complete"] else "0", d["topology"]["status"], d.get("next_label", ""))')
setup_step=${setup_label%…}
# Without Gum the menu does not open; name the commands behind its choices.
if [ "$complete" = 1 ]; then
  require_gum "the Pulsar menu" "./pulsar models list" "serve a model: each recipe and its saved state" \
    "./pulsar start SPEC --dry-run" "what Start would check; then ./pulsar start SPEC" \
    "./pulsar models menu" "single operations: the catalog and each recipe's operations" \
    "./pulsar inventory" "running services; then ./pulsar status SPEC, logs SPEC or stop SPEC" \
    "./pulsar inventory menu" "single operations: one service's status, logs and stop" \
    "./pulsar model files" "models and disk space on every node; then model purge, pin or archive create" \
    "./pulsar models files" "single operations: the Model files page" \
    "./pulsar topology check" "check the cluster: saved nodes and fabric" \
    "./pulsar topology detect" "look for changes to the cluster; saves nothing" \
    "./pulsar doctor" "diagnostics with every node's prerequisites" \
    "./pulsar start SPEC --dry-run" "why a model will not start: Start's checks, each blocker with its fix" \
    "./pulsar configure archive-root" "archive location setting" \
    "./pulsar help" "commands and guides (help terms, help labels, help workflow)"
elif [ "$topology_state" = invalid ]; then
  require_gum "the Pulsar menu" "./pulsar topology forget" "${setup_step,} (next step)" \
    "./pulsar models list" "browse the catalog" "./pulsar doctor" "diagnostics" \
    "./pulsar help" "commands and guides (help terms, help labels, help workflow)"
else
  saved_commands=()
  if [ "$topology_state" = confirmed ]; then
    saved_commands+=("./pulsar topology show" "saved cluster membership")
  fi
  require_gum "the Pulsar menu" "./pulsar topology setup" "${setup_step,} (next step)" \
    "./pulsar models list" "browse the catalog" "./pulsar models show SPEC" "one spec's saved details" \
    "${saved_commands[@]}" "./pulsar doctor" "diagnostics" \
    "./pulsar help" "commands and guides (help terms, help labels, help workflow)"
fi
ui_keep_styles
# The status is captured before it prints, so Python can't see the terminal;
# it gets the width ui.sh reads from it, as the catalog menu does.
columns=$(_ui_terminal_columns) || columns=""
with_width() {
  if [ -n "$columns" ]; then COLUMNS=$columns "$@"; else "$@"; fi
}

# Build each row with its action so neither its position nor its wording
# determines which command runs. Help and Exit belong to both menus.
home_actions=()
home_labels=()
home_groups=()
home_extra=0
home_default=${PULSAR_CHOOSE_DEFAULT-}
home_choice() {
  local label="$2" breaks
  # Reselect the caller by its action only if it still has a row.
  if [ "$1" = "${PULSAR_HOME_FOCUS-}" ]; then home_default=${#home_actions[@]}; fi
  home_actions+=("$1")
  if [[ -n $columns ]] && ((${#label} > columns - 2)); then
    label=$(_ui_wrap "$((columns - 2))" "$label")
    label=${label//$'\n'/$'\n  '}
    breaks=${label//[!$'\n']/}
    home_extra=$((home_extra + ${#breaks}))
  fi
  home_labels+=("$label")
}
end_group() { home_groups+=("$((${#home_labels[@]} - 1))"); }

if [ "$complete" = 1 ]; then
  home_choice serve "Serve a model…"
  home_choice services "Running services…"
  end_group
  home_choice models "Models…"
  home_choice storage "Storage…"
  end_group
  home_choice cluster "Cluster…"
else
  if [ "$topology_state" = invalid ]; then
    home_choice forget "$setup_label"
  else
    home_choice setup "$setup_label"
  fi
  end_group
  home_choice browse "Browse catalog (read-only)…"
  if [ "$topology_state" = confirmed ]; then
    home_choice saved_cluster "View saved cluster information"
  fi
fi
end_group
home_choice help "Help and troubleshooting…"
end_group
home_choice exit "Exit"
unset PULSAR_HOME_FOCUS

# Leave a separator and five rows for Gum's padding and two header lines.
# On a short terminal, keep the three primary observations and page the choices.
rows=$(_ui_terminal_rows) || rows=24
available=$((rows - 6 - ${#home_labels[@]} - home_extra))
summary_lines=$available
# Count a failed setup result as part of this visit's summary, including
# any continuation line on a narrow screen.
setup_failure=""
if [ "${PULSAR_HOME_SETUP_FAILED-}" = 1 ]; then
  setup_failure=$(printf '✗ Setup step did not complete; details above\n' | with_width python3 -m scripts.terminal_format)
  setup_failure+=$'\n'
  breaks=${setup_failure//[!$'\n']/}
  summary_lines=$((summary_lines - ${#breaks}))
fi
unset PULSAR_HOME_SETUP_FAILED
if ((summary_lines < 3)); then summary_lines=3; fi

# Recompute ages even if no record changed. A catalog that cannot be read
# leaves services by their served names. Serve a model… reports the error.
if [ "$complete" = 1 ]; then
  catalog_json=$("$REPO_DIR/pulsar" models list --json 2>/dev/null) || {
    [ "$?" -ne 130 ] || exit 130
    catalog_json='{"entries": []}'
  }
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  status_text=$(printf '%s' "$catalog_json" | with_width python3 -m scripts.cluster_status home \
    --now "$now" --repo-root "$REPO_DIR" --max-lines "$summary_lines") || {
    [ "$?" -ne 130 ] || exit 130
    status_text="Saved summary unavailable"
  }
else
  # Render the same snapshot that selected the first row. Keep the outcome
  # of an unsuccessful setup step above the summary, even on a short screen.
  status_text=$(printf '%s' "$status_json" | with_width python3 -c 'import json,sys
from scripts.setup_status import render_text
render_text(json.load(sys.stdin))')
  breaks=${status_text//[!$'\n']/}
  if ((${#breaks} >= summary_lines)) || [ -n "$setup_failure" ]; then
    case "$topology_state" in
      confirmed) status_text="Membership saved · SSH setup incomplete" ;;
      invalid) status_text="Saved cluster membership is invalid" ;;
      *) status_text="No saved cluster membership" ;;
    esac
    status_text=$(printf '%s\n' "$status_text" | with_width python3 -m scripts.terminal_format)
  fi
fi
status_text="$setup_failure$status_text"
printf '\n%s\n' "$status_text"
breaks=${status_text//[!$'\n']/}
# Group related choices with a blank line only if every choice still fits.
if ((${#breaks} + 1 + ${#home_groups[@]} <= available)); then
  for index in "${home_groups[@]}"; do home_labels[index]+=$'\n'; done
fi
choice=$(_UI_CHOOSE_ABOVE=$((${#breaks} + 1)) PULSAR_CHOOSE_ESC="exit" PULSAR_CHOOSE_DEFAULT="$home_default" \
  choose_index "Pulsar Inference Stack" "${home_labels[@]}") \
  || { rc=$?; [ "$rc" -ne 130 ] || exit 130; exit 0; }
action=${home_actions[$choice]}
rc=0
case "$action" in
  serve) PULSAR_MENU_PARENT=Home "$REPO_DIR/scripts/serve-menu.sh" || rc=$? ;;
  services) PULSAR_MENU_PARENT=Home "$REPO_DIR/scripts/services-menu.sh" || rc=$? ;;
  models) models_menu || rc=$? ;;
  storage) PULSAR_MENU_PARENT="Home › Storage" storage_menu || rc=$? ;;
  cluster) PULSAR_MENU_PARENT=Home "$REPO_DIR/scripts/cluster-menu.sh" || rc=$? ;;
  forget) "$REPO_DIR/pulsar" topology forget || rc=$? ;;
  setup) PULSAR_MENU_PARENT="Home › $setup_step" "$REPO_DIR/pulsar" topology setup || rc=$? ;;
  browse) PULSAR_MENU_PARENT=Home catalog_menu --read-only || rc=$? ;;
  saved_cluster)
    # Even one machine can scroll out of view above Home on a short terminal.
    _UI_PAGER_LINES=0 page_output "" "$REPO_DIR/pulsar" topology show || rc=$? ;;
  help) help_menu || rc=$? ;;
  exit) exit 0 ;;
esac
[ "$rc" -ne 130 ] || exit 130
if [[ $rc -ne 0 && $rc -ne 90 && ( $action = setup || $action = forget ) ]]; then
  export PULSAR_HOME_SETUP_FAILED=1
fi
# A submenu may have changed the saved setup state. Let a setup step
# choose the next primary action. Otherwise return to the same destination.
if [[ $action != setup && $action != forget ]]; then export PULSAR_HOME_FOCUS="$action"; fi
exec "$REPO_DIR/scripts/home.sh"
