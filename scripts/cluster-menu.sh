#!/usr/bin/env bash
# Cluster… (home menu): the cluster's one place. A frame from saved records
# only (scripts/cluster_status.py frame): the nodes, when they last answered,
# and the changes noticed with their age. Opening it probes nothing. Choices:
#   Check cluster health               scripts/cluster-overview.sh: one report
#   Run diagnostics                    ./pulsar doctor
#   Manage machines…                   scripts/topology.sh menu
#   Review detected changes…               scripts/cluster-review.sh; shown when the
#                                      saved changes hold something to review
#   Settings…                          archive location, and where an API key is set
#   Forget this cluster…   ./pulsar topology forget: its plan, then a
#                                      question that starts on No
# Each choice runs as a child and returns here; Back returns home. After a
# forget, or when membership is no longer valid, the menu returns home, which
# then offers setup again.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"
require_gum "the Cluster menu" \
  "./pulsar topology show" "saved membership; no probes" \
  "./pulsar topology detect" "discover the machines and save the changes noticed" \
  "./pulsar topology check" "check saved nodes and fabric" \
  "./pulsar ssh-trust check" "check the nodes' recorded SSH identities" \
  "./pulsar doctor" "diagnostics with every node's prerequisites" \
  "./pulsar topology configure" "save a change to the cluster; asks first" \
  "./pulsar configure archive-root" "archive location" \
  "./pulsar topology forget" "start over: forget this cluster; asks first"
ui_keep_styles

# with_effect LABEL EFFECT: "LABEL (EFFECT)" where the whole choice fits the
# menu's width, else LABEL, so Gum never cuts the effect in half.
with_effect() {
  local columns text="$1 ($2)"
  columns=$(_ui_terminal_columns) || columns=84
  if [ "${#text}" -le "$((columns - 2))" ]; then printf '%s\n' "$text"; else printf '%s\n' "$1"; fi
}

# status COMMAND...: a cluster_status screen fitted to the terminal; the frame's
# border and padding take four more columns (FRAME_MARGIN). The width is read
# once, before any capture: a captured stderr hides the terminal.
COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
status() {
  local width=""
  [ -z "$COLUMNS_SEEN" ] || width=$((COLUMNS_SEEN > 36 ? COLUMNS_SEEN - ${FRAME_MARGIN:-0} : 32))
  if [ -n "$width" ]; then
    python3 -m scripts.cluster_status "$@" --repo-root "$REPO_DIR" --width "$width"
  else
    python3 -m scripts.cluster_status "$@" --repo-root "$REPO_DIR"
  fi
}

CLUSTER_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Cluster}"

settings_menu() {
  local choice rc selected=0 path="${CLUSTER_PATH:+$CLUSTER_PATH › Settings}"
  while true; do
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" \
      choose_index "Settings" "Archive location…" "API key information" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ -z "$path" ] || selected=$choice
    rc=0
    case "$choice" in
      0) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" configure archive-root menu || rc=$? ;;
      1)
        echo
        _UI_PAGER_LINES=0 page_output "" python3 -m scripts.cluster_status api-key --repo-root "$REPO_DIR" || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

shown="" focus="" start=0
while true; do
  # Membership forgotten or no longer readable: home offers setup instead.
  output=$(FRAME_MARGIN=4 status frame 2>/dev/null) || { keep_interrupt || exit 130; exit 0; }
  header=${output%%$'\n'*}
  key=${header#key$'\t'}; review=${key#*$'\t'}; key=${key%%$'\t'*}
  if [ "$key" != "$shown" ]; then
    # The frame is drawn on entry and again only when a record changed, so it
    # never buries what a choice printed.
    printf '%s\n' "${output#*$'\n'}" | emit_frame
    shown=$key
  fi
  if [ -n "$CLUSTER_PATH" ]; then
    labels=("Check cluster health" "Run diagnostics") actions=(check doctor)
    if [ "$review" = review ]; then labels+=("Review detected changes…"); actions+=(review); fi
    labels+=("Manage machines…" "Settings…")
    rows=$(_ui_terminal_rows) || rows=0
    if ((rows >= 18)); then labels[-1]+=$'\n'; fi
    labels+=("Forget this cluster…" "Back")
    actions+=(machines settings forget back)
  else
    labels=("Check cluster health") actions=(check)
    if [ "$review" = review ]; then labels+=("Review detected changes…"); actions+=(review); fi
    labels+=("$(with_effect "Settings…" "archive location, API key")" "Forget this cluster…" "Back")
    actions+=(settings forget back)
  fi
  [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
  choice=$(_UI_MENU_PATH="$CLUSTER_PATH" PULSAR_CHOOSE_DEFAULT="$start" choose_index "Cluster" "${labels[@]}") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
  [ -z "$CLUSTER_PATH" ] || focus=${actions[$choice]}
  rc=0
  case "${actions[$choice]}" in
    check) PULSAR_MENU_PARENT="$CLUSTER_PATH" "$REPO_DIR/scripts/cluster-overview.sh" || rc=$? ;;
    review) PULSAR_MENU_PARENT="$CLUSTER_PATH" "$REPO_DIR/scripts/cluster-review.sh" || rc=$? ;;
    machines) PULSAR_MENU_PARENT="$CLUSTER_PATH" _PULSAR_MANAGE_MACHINES=1 "$REPO_DIR/scripts/topology.sh" menu || rc=$? ;;
    doctor) page_output "Running diagnostics…" "$REPO_DIR/pulsar" doctor || rc=$? ;;
    settings) settings_menu || rc=$? ;;
    forget) _PULSAR_MENU_FORGET=1 "$REPO_DIR/pulsar" topology forget || rc=$? ;;
    *) exit 0 ;;
  esac
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
done
