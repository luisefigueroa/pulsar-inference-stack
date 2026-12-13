#!/usr/bin/env bash
# Review what changed… (Cluster menu): saved membership against what the last
# discovery saw (scripts/cluster_status.py review), then one question:
#   Save the cluster as it is now          ./pulsar topology configure
#   Save the cluster without NODE          ./pulsar topology configure --remove-missing
#   Keep NODE; it is only down             saved beside the changes; asked again
#                                          only when a later check sees others
# A save asks its own question before it writes; this menu's choice leads
# there and is not a second question. After a save, recording the nodes' SSH
# identities keeps its own confirmation with the fingerprints
# (./pulsar ssh-trust enroll). Nothing here probes a node until a choice runs.
#
# --serve is the screen Serve a model… shows when its change check found a
# change. It adds two choices, which return to Serve a model…:
#   Serve on the cluster as saved                  exits 20
#   Stop MODEL, save the change, then continue     exits 21; shown when a
#                                                  running service refuses the save
# --ready is that screen for Get a model with a recipe ready to serve…, which starts
# nothing: Get it ready on the cluster as saved exits 20, and the Stop is not
# offered, since nothing would start after it.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
SERVE=()
case "${1:-}" in
  --serve) SERVE=(--serve) ;;
  --ready) SERVE=(--ready) ;;
esac
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"
require_gum "the review of cluster changes" \
  "./pulsar topology detect" "see what changed; saves nothing" \
  "./pulsar topology configure" "save the cluster as it is now; asks first" \
  "./pulsar topology configure --remove-missing" "save it without a node that did not answer; asks first" \
  "./pulsar ssh-trust enroll" "then record the nodes' SSH identities; asks first"
ui_keep_styles

status() { python3 -m scripts.cluster_status "$@" --repo-root "$REPO_DIR"; }

# saved_id: the saved membership's topology_id, or nothing.
saved_id() { python3 -m scripts.cluster_status saved-id --repo-root "$REPO_DIR" 2>/dev/null || true; }

# save ARGS...: configure asks its own question; identities follow a save.
save() {
  local before after rc=0 nodes
  before=$(saved_id)
  "$REPO_DIR/pulsar" topology configure "$@" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  after=$(saved_id)
  if [ "$rc" -ne 0 ]; then
    printf '\n✗ The cluster was not saved; the reason is above. Nothing changed.\n'
    wait_continue "Cluster not saved" || return
    return 0
  fi
  if [ -z "$after" ] || [ "$before" = "$after" ]; then
    printf '\nNothing was saved; the cluster is unchanged.\n'
    return 0
  fi
  nodes=$(python3 -m scripts.cluster_status node-count --repo-root "$REPO_DIR" 2>/dev/null || echo 0)
  if [ "$nodes" -gt 1 ]; then
    printf '\nThe cluster is saved. Next, Pulsar records each node'"'"'s SSH identity; it shows the fingerprints and asks first.\n'
    rc=0
    "$REPO_DIR/pulsar" ssh-trust enroll || rc=$?
    [ "$rc" -ne 130 ] || return 130
    if [ "$rc" -ne 0 ]; then
      printf '\n✗ The SSH identities were not recorded; the reason is above. Choose Check the cluster now to see what is left.\n'
    fi
  fi
  python3 -m scripts.terminal_format --text <<'SAVED'

Models prepared before this save keep their files. When one is next prepared, Prepare takes over each copy that still verifies on the same node, and nothing is copied again.
SAVED
  wait_continue "Cluster saved" || return
}

# Back and Esc from a review inside a check return to the existing report.
review_path="" back_status=0 home_rows=0
if [[ -n ${PULSAR_MENU_PARENT:-} && ${#SERVE[@]} = 0 ]]; then
  review_path="$PULSAR_MENU_PARENT › Review what changed"
  [[ $PULSAR_MENU_PARENT != "Home › "*" › "* ]] || home_rows=1
  [ "${_PULSAR_REVIEW_FROM_CHECK:-0}" != 1 ] || back_status=11
fi

labels=() actions=() back=""
while IFS=$'\t' read -r action label; do
  [ -n "$action" ] || continue
  if [ "$action" = back ]; then back=${#actions[@]}; fi
  actions+=("$action"); labels+=("$label")
done < <(status review --choices "${SERVE[@]}")
# The screen prints above its choices when both fit the terminal's rows, as
# the recipe frame does (a blank line, the screen, then Gum's choices and its
# five rows); otherwise it opens in the pager, rendered at the pager's width.
# The width is read before the capture: a captured stdout hides the terminal.
columns=$(_ui_terminal_columns) || columns=""
rc=0
screen=$(status review ${columns:+--width "$columns"}) || rc=$?
[ "$rc" -eq 0 ] || { printf '✗ The review could not be shown; review the error above.\n'; exit 1; }
lines=$(printf '%s\n' "$screen" | wc -l)
if rows=$(_ui_terminal_rows) && [ $((lines + 1 + ${#labels[@]} + home_rows + 5)) -gt "$rows" ]; then
  page_output "" python3 -m scripts.cluster_status review --repo-root "$REPO_DIR" || rc=$?
  [ "$rc" -ne 130 ] || exit 130
  [ "$rc" -eq 0 ] || { printf '✗ The review could not be shown; review the error above.\n'; exit 1; }
else
  printf '\n%s\n' "$screen"
fi
if [ -z "$back" ]; then
  printf 'Recovery choices unavailable. No further action taken.\n' >&2
  exit 1
fi
choice=$(_UI_MENU_PATH="$review_path" PULSAR_CHOOSE_DEFAULT="$back" \
  choose_index "Review what changed" "${labels[@]}") \
  || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit "$back_status"; }
case "${actions[$choice]}" in
  save) save ;;
  drop) save --remove-missing ;;
  keep)
    if python3 -m scripts.saved_observations keep-cluster-changes --repo-root "$REPO_DIR"; then
      printf '\nKept as a member. It stays under Attention until it answers, and Pulsar asks again only when a later check sees different changes.\n' \
        | python3 -m scripts.terminal_format --text
    fi ;;
  serve) exit 20 ;;
  stop-save) exit 21 ;;
  check)
    # Inside the check, the check runs again there; elsewhere it runs here.
    [ "${_PULSAR_REVIEW_FROM_CHECK:-0}" != 1 ] || exit 10
    [ -n "$review_path" ] || exec "$REPO_DIR/scripts/cluster-overview.sh"
    before=$(saved_id)
    PULSAR_MENU_PARENT="$review_path" "$REPO_DIR/scripts/cluster-overview.sh" || exit $?
    # Show the latest review only while it belongs to this membership.
    [[ -n $before && $before = "$(saved_id)" ]] || exit 0
    exec "$REPO_DIR/scripts/cluster-review.sh" ;;
  *) exit "$back_status" ;;
esac
