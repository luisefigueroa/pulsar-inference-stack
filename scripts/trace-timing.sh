# shellcheck shell=bash
# Sourced by ./pulsar when PULSAR_TRACE_TIMING is set: start the timing trace
# (scripts/trace_timing.py) for this command. A command that a traced command
# runs joins the trace that is already open.
if [ -z "${_PULSAR_TRACE_DIR:-}" ] || [ ! -p "$_PULSAR_TRACE_DIR/events" ]; then
  _PULSAR_TRACE_DIR=$(python3 "$REPO_DIR/scripts/trace_timing.py" collect --pid "$$" -- "$@") || exit 2
  # Two lines: the directory of the trace's pipe, and the shims for PATH.
  PATH="${_PULSAR_TRACE_DIR#*$'\n'}:$PATH"
  _PULSAR_TRACE_DIR=${_PULSAR_TRACE_DIR%%$'\n'*}
  export _PULSAR_TRACE_DIR PATH
  # The measured time starts here, after the trace's own start.
  { printf 'R %s\n' "$$" 1<>"$_PULSAR_TRACE_DIR/events"; } 2>/dev/null || :
fi
