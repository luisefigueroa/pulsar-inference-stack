#!/usr/bin/env bash
# Configure an existing operator-selected archive directory; no storage administration.
set -euo pipefail
STACK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$STACK_ROOT"
CONFIG_ROOT="${PULSAR_SETUP_ROOT:-$STACK_ROOT}"
export PYTHONPATH="$STACK_ROOT${PYTHONPATH:+:$PYTHONPATH}"
command_name="${1:-show}"
case "$command_name" in
  -h|--help|help)
    python3 "$STACK_ROOT/scripts/terminal_format.py" <<'HELP'
usage: pulsar configure archive-root [show] [--json]
       pulsar configure archive-root set PATH --yes [--json]
       pulsar configure archive-root disable --yes [--json]
       pulsar configure archive-root menu

Select the existing directory that holds archives, saved as PULSAR_COLD_ROOT in this checkout's .env.

  show            Show the archive location, its source and observed access (the default)
  set PATH --yes  Save an existing absolute directory; Pulsar never creates or mounts it
  disable --yes   Save an empty location, which disables archives; no archive is deleted
  menu            Choose in a menu; it needs an interactive terminal with Gum
  --json          Print the resulting configuration as JSON

A PULSAR_COLD_ROOT process value, including empty, takes precedence over the saved one.
HELP
    exit 0 ;;
esac
if [ "$command_name" != menu ]; then
  if [ "$#" -eq 0 ]; then set -- show; fi
  exec python3 -m model_library.configuration --repo-root "$CONFIG_ROOT" "$@"
fi
if [ "$#" -gt 1 ]; then
  echo "error: the archive storage menu is interactive; use ./pulsar configure archive-root show --json" >&2
  exit 2
fi
# shellcheck source=ui.sh
. "${PULSAR_HOME_UI:-$STACK_ROOT/scripts/ui.sh}"
require_gum "the archive storage menu" \
  "./pulsar configure archive-root show" "show the archive location" \
  "./pulsar configure archive-root set PATH --yes" "save an existing directory as the location" \
  "./pulsar configure archive-root disable --yes" "turn archives off; no archive is deleted"
ui_keep_styles

archive_cli() {
  # Read the selected configuration in place. Only confirmed changes need
  # the controller's request reservation and change log.
  case "$1" in
    show) python3 -m model_library.configuration --repo-root "$CONFIG_ROOT" "$@" ;;
    set|disable) "$STACK_ROOT/pulsar" configure archive-root "$@" ;;
  esac
}

set_archive_location() {
  local path output rc
  while true; do
    path=$(prompt_input "Existing absolute directory:" "/existing/absolute/directory") || return $?
    if [ ! -d "$path" ]; then
      printf '%s\n' "$path is not an existing directory. Pulsar does not create archive storage." | emit_error
      confirm "Try another path?" no || return $?
      continue
    fi
    confirm "Save this archive location? $path" no || return $?
    if output=$(archive_cli set "$path" --yes 2>&1); then
      printf '%s\n' "$output"
      return 0
    else
      rc=$?
      printf '%s\n' "$output" | emit_error
      [ "$rc" -ne 130 ] || return 130
      confirm "Try another path?" no || return $?
    fi
  done
}

archive_path="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Archive storage}" selected=0

# Every completed or declined action returns to this menu. Only Back/Esc
# leaves it normally; Ctrl-C keeps its interrupt status all the way home.
while true; do
  # An unreadable setting prints why and the menu stays open.
  archive_cli show || { rc=$?; [ "$rc" -ne 130 ] || exit 130; }
  choice=$(_UI_MENU_PATH="$archive_path" PULSAR_CHOOSE_DEFAULT="$selected" \
    choose_index "Archive storage" "Set archive location" "Disable archives" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
  [ -z "$archive_path" ] || selected=$choice
  case "$choice" in
    0) set_archive_location || { rc=$?; [ "$rc" -ne 130 ] || exit 130; } ;;
    1)
      # A process value, including empty, takes precedence over the saved one,
      # so disabling then changes only .env.
      if [ -n "${PULSAR_COLD_ROOT+x}" ]; then
        explanation="PULSAR_COLD_ROOT is set in this process and takes precedence, so this saves an empty location in .env only; archives stay as shown above until it is unset. Existing archives stay on disk."
        question="Disable the saved archive location?"
      else
        explanation="Existing archives stay on disk. **Restore**, **Create archive** and **Verify archive** are left out of the catalog menu until a location is set again."
        question="Disable archives?"
      fi
      printf '%s\n' "$explanation" | python3 "$STACK_ROOT/scripts/terminal_format.py" --text
      if confirm "$question" no; then
        archive_cli disable --yes || { rc=$?; [ "$rc" -ne 130 ] || exit 130; }
      else
        rc=$?; [ "$rc" -ne 130 ] || exit 130
      fi
      ;;
    *) exit 0 ;;
  esac
done
