#!/usr/bin/env bash
# Review detected changes… (Cluster menu): saved membership against what the last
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
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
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

# A partial read cannot establish that this review saved new membership.
saved_id() {
  local id
  id=$(status saved-id) || return $?
  [ -n "$id" ] || return 1
  printf '%s\n' "$id"
}

unconfirmed_save() {
  keep_interrupt "$1" || return 130
  printf '\nThe save could not be verified. Check membership before recording SSH identities.\n'
  wait_continue "Check membership" || return $?
  return 1
}

# save ARGS...: configure asks its own question; identities follow a save.
save() {
  local before after rc=0 nodes
  before=$(saved_id) || {
    keep_interrupt || return 130
    printf '\nSaved membership is unavailable. No change was requested.\n'
    wait_continue "Check membership" || return $?
    return 1
  }
  _PULSAR_SETUP_CONFIGURE=1 "$REPO_DIR/pulsar" topology configure "$@" || rc=$?
  keep_interrupt "$rc" || return 130
  if [ "$rc" = 125 ]; then
    # A different writer may have changed the file while the prompt was open.
    printf '\nSave cancelled.\n'
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    printf '\n✗ The cluster was not saved; the reason is above. Nothing changed.\n'
    wait_continue "Cluster not saved" || return
    return 0
  fi
  after=$(saved_id) || { unconfirmed_save "$?"; return $?; }
  if [ "$before" = "$after" ]; then
    printf '\nNothing was saved; the cluster is unchanged.\n'
    return 0
  fi
  nodes=$(status node-count) || { unconfirmed_save "$?"; return $?; }
  [[ $nodes =~ ^[1-9][0-9]*$ ]] || { unconfirmed_save 1; return $?; }
  if [ "$nodes" -gt 1 ]; then
    printf '\nThe cluster is saved. Next, Pulsar records each node'"'"'s SSH identity; it shows the fingerprints and asks first.\n'
    rc=0
    "$REPO_DIR/pulsar" ssh-trust enroll || rc=$?
    keep_interrupt "$rc" || return 130
    if [ "$rc" -ne 0 ]; then
      printf '\n✗ The SSH identities were not recorded; the reason is above. Choose Check cluster health to see what is left.\n'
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
  review_path="$PULSAR_MENU_PARENT › Review detected changes"
  [[ $PULSAR_MENU_PARENT != "Home › "*" › "* ]] || home_rows=1
  [ "${_PULSAR_REVIEW_FROM_CHECK:-0}" != 1 ] || back_status=11
fi

choices=$(status review --choices --with-key "${SERVE[@]}") || {
  keep_interrupt || exit 130
  printf 'Recovery choices unavailable. No further action taken.\n' >&2
  exit 1
}
reviewed=${choices%%$'\n'*}
if [[ ! $reviewed =~ ^[a-f0-9]{64}$ ]]; then
  printf 'The discovery could not be identified. Review the machines again.\n' >&2
  exit 1
fi
choices=${choices#*$'\n'}
labels=() actions=() back=""
while IFS=$'\t' read -r action label; do
  [ -n "$action" ] || continue
  if [ "$action" = back ]; then back=${#actions[@]}; fi
  actions+=("$action"); labels+=("$label")
done <<<"$choices"
# The screen prints above its choices when both fit the terminal's rows, as
# the recipe frame does (a blank line, the screen, then Gum's choices and its
# five rows); otherwise it opens in the pager, rendered at the pager's width.
# The width is read before the capture: a captured stdout hides the terminal.
columns=$(_ui_terminal_columns) || columns=""
rc=0
screen=$(status review --reviewed "$reviewed" "${SERVE[@]}" ${columns:+--width "$columns"}) || rc=$?
keep_interrupt "$rc" || exit 130
[ "$rc" -eq 0 ] || { printf '✗ The review could not be shown; review the error above.\n'; exit 1; }
lines=$(printf '%s\n' "$screen" | wc -l)
if rows=$(_ui_terminal_rows) && [ $((lines + 1 + ${#labels[@]} + home_rows + 5)) -gt "$rows" ]; then
  page_output "" python3 -m scripts.cluster_status review --reviewed "$reviewed" "${SERVE[@]}" --repo-root "$REPO_DIR" || rc=$?
  keep_interrupt "$rc" || exit 130
  [ "$rc" -eq 0 ] || { printf '✗ The review could not be shown; review the error above.\n'; exit 1; }
else
  printf '\n%s\n' "$screen"
fi
if [ -z "$back" ]; then
  printf 'Recovery choices unavailable. No further action taken.\n' >&2
  exit 1
fi
choice=$(_UI_MENU_PATH="$review_path" PULSAR_CHOOSE_DEFAULT="$back" \
  choose_index "Review detected changes" "${labels[@]}") \
  || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit "$back_status"; }
case "${actions[$choice]}" in
  save) save ;;
  drop) save --remove-missing ;;
  keep)
    # Recheck current membership, then compare the discovery under the record lock.
    status review --choices --reviewed "$reviewed" "${SERVE[@]}" >/dev/null || exit $?
    if python3 -m scripts.saved_observations keep-cluster-changes --reviewed "$reviewed" --repo-root "$REPO_DIR"; then
      printf '\nKept as a member. It stays under Attention until it answers, and Pulsar asks again only when a later check sees different changes.\n' \
        | python3 -m scripts.terminal_format --text
    else
      exit "$?"
    fi ;;
  serve) exit 20 ;;
  stop-save)
    # Serve reads the exact discovery behind these choices on descriptor 3.
    if [ "${2:-}" = --stop-review ]; then printf '%s\n' "$reviewed" >&3; fi
    exit 21 ;;
  check)
    # Inside the check, the check runs again there; elsewhere it runs here.
    [ "${_PULSAR_REVIEW_FROM_CHECK:-0}" != 1 ] || exit 10
    [ -n "$review_path" ] || exec "$REPO_DIR/scripts/cluster-overview.sh"
    before=$(saved_id) || exit $?
    PULSAR_MENU_PARENT="$review_path" "$REPO_DIR/scripts/cluster-overview.sh" || exit $?
    # Show the latest review only while it belongs to this membership.
    after=$(saved_id) || exit $?
    [ "$before" = "$after" ] || exit 0
    exec "$REPO_DIR/scripts/cluster-review.sh" ;;
  *) exit "$back_status" ;;
esac
