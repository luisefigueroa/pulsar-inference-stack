# Shared Ctrl-C status for menus and operator commands. Source only.
# shellcheck shell=bash

if [ -n "${_PULSAR_SCRIPTS_INTERRUPT:-}" ]; then
  return 0 2>/dev/null || exit 0
fi
_PULSAR_SCRIPTS_INTERRUPT=1

# keep_interrupt [STATUS]
# Succeed unless STATUS (default: $?) is Ctrl-C (130). Call immediately after a
# command that can be interrupted:
#   cmd || { keep_interrupt || return 130; handle_other_failure; }
#   cmd || rc=$?
#   keep_interrupt "$rc" || return 130
keep_interrupt() {
  [ "${1-$?}" -ne 130 ]
}
