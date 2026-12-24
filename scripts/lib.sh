#!/usr/bin/env bash
# Shared helpers for onboarding scripts. Source only — do not execute.
# shellcheck shell=bash

if [ -n "${_PULSAR_SCRIPTS_LIB:-}" ]; then
  return 0 2>/dev/null || exit 0
fi
_PULSAR_SCRIPTS_LIB=1

_scripts_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$_scripts_dir/.." && pwd)"
cd "$REPO_DIR"

_pulsar_cold_root_process_defined=0
_pulsar_cold_root_process_value=""
if [ -n "${PULSAR_COLD_ROOT+x}" ]; then
  _pulsar_cold_root_process_defined=1
  _pulsar_cold_root_process_value="${PULSAR_COLD_ROOT}"
fi
_pulsar_env_file="$REPO_DIR/.env"
if [ "${PULSAR_SELFTEST:-0}" = 1 ] \
    && [ -n "${PULSAR_COLD_STORAGE_TEST_DOTENV:-}" ]; then
  case "$PULSAR_COLD_STORAGE_TEST_DOTENV" in
    /*) _pulsar_env_file="$PULSAR_COLD_STORAGE_TEST_DOTENV" ;;
    *)
      printf 'error: PULSAR_COLD_STORAGE_TEST_DOTENV must be absolute\n' >&2
      return 1 2>/dev/null || exit 1
      ;;
  esac
fi
if [ -e "$_pulsar_env_file" ] || [ -L "$_pulsar_env_file" ]; then
  if [ -L "$_pulsar_env_file" ]; then
    printf 'error: .env must not be a symlink\n' >&2
    unset _pulsar_cold_root_process_defined _pulsar_cold_root_process_value
    return 1 2>/dev/null || exit 1
  fi
  if [ ! -f "$_pulsar_env_file" ]; then
    printf 'error: .env is not a regular file\n' >&2
    unset _pulsar_cold_root_process_defined _pulsar_cold_root_process_value
    return 1 2>/dev/null || exit 1
  fi
  _pulsar_inherited_inputs=("${PULSAR_SPEC_FILE:-}" "${PULSAR_OVERRIDE_FILE:-}" "${PULSAR_OVERLAY_PATH:-}")
  # A staged default must not mask a site-only overlay or a shell fallback.
  _pulsar_default_overlay=""
  if [[ -n ${PULSAR_OVERLAY_PATH:-} && $PULSAR_OVERLAY_PATH == "${_PULSAR_JOB_STAGED_PULSAR_OVERLAY_PATH:-}" &&
        -z ${_PULSAR_JOB_SOURCE_PULSAR_OVERLAY_PATH:-} ]]; then
    _pulsar_default_overlay=$PULSAR_OVERLAY_PATH
    if [[ -n ${_PULSAR_JOB_SOURCE_PULSAR_OVERLAY_PATH+x} ]]; then
      PULSAR_OVERLAY_PATH=""
    else
      unset PULSAR_OVERLAY_PATH
    fi
  fi
  set -a
  # shellcheck disable=SC1091
  . "$_pulsar_env_file"
  set +a
  if [[ -n $_pulsar_default_overlay && -z ${PULSAR_OVERLAY_PATH:-} ]]; then
    export PULSAR_OVERLAY_PATH=$_pulsar_default_overlay
  fi
  unset _pulsar_default_overlay
  # A site assignment may repeat a detached input's original name. Keep the
  # inherited copy only while it is still selected. A nested command can
  # intentionally replace or unset an input, including a recipe override.
  _pulsar_check_job_inputs() {
    local name inherited flag staged source_name
    for name in PULSAR_SPEC_FILE PULSAR_OVERRIDE_FILE PULSAR_OVERLAY_PATH; do
      inherited=$1
      shift
      [[ ${!name:-} == "$inherited" ]] && continue
      flag="_PULSAR_JOB_FLAG_$name"
      if [[ -n $inherited && $inherited == "${!flag:-}" ]]; then
        # The parent already selected an explicit flag over the site value.
        export "$name=$inherited"
        continue
      fi
      staged="_PULSAR_JOB_STAGED_$name"
      source_name="_PULSAR_JOB_SOURCE_$name"
      [[ -n ${!staged:-} && -n ${!source_name:-} ]] || continue
      if [[ $inherited == "${!staged}" && ${!name:-} == "${!source_name}" ]]; then
        export "$name=$inherited"
      elif [[ $inherited == "${!staged}" || ${!name:-} == "${!source_name}" ]]; then
        printf 'error: .env conflicts with a detached input file\n' >&2
        return 1
      fi
    done
  }
  _pulsar_check_job_inputs "${_pulsar_inherited_inputs[@]}" || return 1
  unset -f _pulsar_check_job_inputs
  unset _pulsar_inherited_inputs
fi
if [ "$_pulsar_cold_root_process_defined" = 1 ]; then
  PULSAR_COLD_ROOT="$_pulsar_cold_root_process_value"
  export PULSAR_COLD_ROOT
fi
# Keep the two non-exported origin markers for long-lived callers such as
# home.sh. They let child configuration commands discard a value that came
# from .env while preserving a genuine process override, including empty.

# shellcheck disable=SC1091
. "$REPO_DIR/cluster/cluster-env.sh"

VLLM_IMAGE_MAINLINE="${VLLM_IMAGE_MAINLINE:-vllm/vllm-openai:v0.26.0}"
HF_CACHE="${HF_CACHE:-$HOME/.cache/huggingface}"

_platform_shell=$(python3 "$REPO_DIR/scripts/platform_reference.py" export-shell) || {
  printf 'error: platform reference is unavailable\n' >&2
  unset _platform_shell
  return 1 2>/dev/null || exit 1
}
eval "$_platform_shell"
unset _platform_shell
[ -n "${PULSAR_PLATFORM_ID:-}" ] \
  && [ -n "${PULSAR_GPU_NAME:-}" ] \
  && [ -n "${PULSAR_PLATFORM_DISPLAY_NAME:-}" ] \
  && [ -n "${PULSAR_ARCHITECTURES:-}" ] \
  && [ -n "${PULSAR_RDMA_VERBS_DEVICE:-}" ] \
  && [ -n "${PULSAR_COLD_START_FOOTPRINT_SLACK:-}" ] \
  || {
    printf 'error: platform reference export is incomplete\n' >&2
    return 1 2>/dev/null || exit 1
  }

# Memory policy defaults from the selected platform; process/.env overrides win.
MIN_OS_BUFFER_GIB="${MIN_OS_BUFFER_GIB:-$PULSAR_MIN_OS_BUFFER_GIB}"
HARD_FLOOR_AVAILABLE_GIB="${HARD_FLOOR_AVAILABLE_GIB:-$PULSAR_HARD_FLOOR_AVAILABLE_GIB}"
LAUNCH_SPIKE_GIB="${LAUNCH_SPIKE_GIB:-$PULSAR_LAUNCH_SPIKE_GIB}"
OVERHEAD_GIB_DEFAULT="${OVERHEAD_GIB_DEFAULT:-$PULSAR_OVERHEAD_GIB_DEFAULT}"
ENGINE_STARTUP_MARGIN_FIRST_RANK_GIB="${ENGINE_STARTUP_MARGIN_FIRST_RANK_GIB:-${PULSAR_ENGINE_STARTUP_MARGIN_FIRST_RANK_GIB:-}}"
ENGINE_STARTUP_MARGIN_OTHER_RANK_GIB="${ENGINE_STARTUP_MARGIN_OTHER_RANK_GIB:-${PULSAR_ENGINE_STARTUP_MARGIN_OTHER_RANK_GIB:-}}"

# Human messages: results and progress on stdout, "warning:" and "error:"
# lines on stderr. The internal script tag is shown only with PULSAR_VERBOSE=1
# (start --verbose); operators never typed those script names.
_message_tag() { [ "${PULSAR_VERBOSE:-0}" != 1 ] || printf '[%s] ' "${SCRIPT_NAME:-pulsar}"; }
log()  { printf '%s%s\n' "$(_message_tag)" "$*"; }
# start_blocker CODE [--node NAME] [--node-id ID] [--rank N] [--detail TEXT] ...
# Prints one BLOCKED line (FAILED after launch) from the catalog in
# scripts/start_blockers.py and, when PULSAR_START_BLOCKERS_FILE is set, records
# it for start --json. Suggested commands name START_BLOCKER_SPEC (default NAME)
# and START_BLOCKER_PLACEMENT (default the placement arguments), and repeat the
# operator's START_BLOCKER_START_FLAGS. The launchers receive only the frozen
# memory estimate; START_BLOCKER_MEMORY_ESTIMATE_FILE and _ID carry the
# operator's estimate arguments into their suggestions. After --replace removed
# the previous service (LAUNCH_AFTER_REPLACE=1), the note says nothing runs now.
start_blocker() {
  local code="$1"; shift
  local -a options=()
  [ "${LAUNCH_AFTER_REPLACE:-0}" != 1 ] || options+=(--after-replace)
  # --option=VALUE keeps a value such as "--dry-run" from reading as an option.
  while [ $# -gt 0 ]; do
    case "$1" in
      --no-command|--after-replace|--removed) options+=("$1") ;;
      --*) options+=("$1=${2-}"); shift ;;
      *) options+=("$1") ;;
    esac
    shift
  done
  python3 "$REPO_DIR/scripts/start_blockers.py" record "$code" --spec="${START_BLOCKER_SPEC:-${NAME:-}}" \
    --placement="${START_BLOCKER_PLACEMENT-${PLACEMENT_ARGS[*]:-}}" \
    --spec-file="${PULSAR_SPEC_FILE:-}" --override-file="${PULSAR_OVERRIDE_FILE:-}" \
    --settings-file="${START_BLOCKER_SETTINGS_FILE:-}" --settings-id="${_PULSAR_SETTINGS_ID:-}" \
    --memory-estimate-file="${START_BLOCKER_MEMORY_ESTIMATE_FILE:-${MEMORY_ESTIMATE_FILE:-}}" \
    --memory-estimate-id="${START_BLOCKER_MEMORY_ESTIMATE_ID:-${MEMORY_ESTIMATE_ID:-}}" \
    --start-flags="${START_BLOCKER_START_FLAGS:-}" --home-node="${START_BLOCKER_HOME_NODE:-}" \
    --state-root="${PULSAR_MODEL_LIBRARY_DIR:-}" ${options[@]+"${options[@]}"}
}
# On a terminal, warning: and error: take the warn and fail styles. Captured
# stderr stays plain even under PULSAR_COLOR=always: callers parse it.
warn() {
  local label="warning:"
  if [ -t 2 ]; then
    _status_style warn 2
    [ -z "$_STATUS_SGR" ] || label=$'\033['"${_STATUS_SGR}m${label}"$'\033[0m'
  fi
  printf '%s%s %s\n' "$(_message_tag)" "$label" "$*" >&2
}
error_line() {
  local label="error:"
  if [ -t 2 ]; then
    _status_style fail 2
    [ -z "$_STATUS_SGR" ] || label=$'\033['"${_STATUS_SGR}m${label}"$'\033[0m'
  fi
  printf '%s%s %s\n' "$(_message_tag)" "$label" "$*" >&2
}

# START_HEALTH_WAIT_SECONDS — how long Start waits by default for a launched
# service to answer /health, one node or several: a first load on a node reads
# every model file and compiles, which can take most of it. A one-node Start
# checks every 5 s (240 checks) and a multi-node Start every 10 s (120
# checks); WAIT_ATTEMPTS and WAIT_SECONDS set the count and the spacing
# instead. A healthy service, or a container that exits, ends the wait early.
START_HEALTH_WAIT_SECONDS=1200
# Run only read-only health probes in a child process group. The launcher
# waits in Bash's interruptible wait builtin throughout the polling loop.
# The parent alone handles interruption, cleanup, and changes to the service.
wait_for_start_health() {
  local rc=0 monitor=0
  HEALTH_WAIT_RESULT=$(mktemp "${TMPDIR:-/tmp}/pulsar-health.XXXXXX") || return 1
  [[ $- != *m* ]] || monitor=1
  set -m
  # Defer a signal across the fork and PID assignment. The trap can then
  # stop the probe group even when cancellation arrives between the two.
  HEALTH_WAIT_STARTING=1
  # Only the launcher holds the pipe open. If it dies during a blocked probe,
  # EOF wakes the guard even when SIGKILL prevented the launcher trap from running.
  coproc HEALTH_PROBE {
    set +m
    trap '' TTOU  # Progress writes to the launcher's terminal with tostop enabled.
    local group=$BASHPID guard
    (
      IFS= read -r _ || :
      rm -f -- "$HEALTH_WAIT_RESULT"
      kill -KILL -- "-$group"
    ) <&0 >/dev/null &
    guard=$!
    trap 'kill "$guard" 2>/dev/null || :; wait "$guard" 2>/dev/null || :' EXIT
    poll_start_health "$@" </dev/null >"$HEALTH_WAIT_RESULT"
  }
  HEALTH_WAIT_PID=$!
  [ "$monitor" = 1 ] || set +m
  HEALTH_WAIT_STARTING=0
  if [ -n "${HEALTH_WAIT_SIGNAL:-}" ]; then "$HEALTH_INTERRUPT_HANDLER" "$HEALTH_WAIT_SIGNAL"; fi
  # Keep the foreground launcher and the read-only probes suspended together.
  local resumed=0
  trap 'kill -STOP -- "-$HEALTH_WAIT_PID" 2>/dev/null || :; kill -STOP "$BASHPID"' TSTP
  trap 'resumed=1; kill -CONT -- "-$HEALTH_WAIT_PID" 2>/dev/null || :' CONT
  while :; do
    resumed=0 rc=0
    wait -f "$HEALTH_WAIT_PID" || rc=$?
    [ "$resumed" = 1 ] && [ "$rc" -gt 128 ] || break
  done
  trap - TSTP CONT
  unset HEALTH_WAIT_PID
  if [ "$rc" = 0 ]; then
    read -r HEALTH_OUTCOME HEALTH_RANK HEALTH_LAST_STATE <"$HEALTH_WAIT_RESULT" || rc=1
  fi
  rm -f -- "$HEALTH_WAIT_RESULT"
  unset HEALTH_WAIT_RESULT
  if [ "$rc" != 0 ] && [ -t 2 ] && [ "${TERM:-dumb}" != dumb ]; then printf '\r\033[K' >&2; fi
  return "$rc"
}

cancel_health_wait() {
  if [ -n "${HEALTH_WAIT_PID:-}" ]; then
    # A suspended group must resume to deliver its pending termination.
    kill -TERM -- "-$HEALTH_WAIT_PID" 2>/dev/null || true
    kill -CONT -- "-$HEALTH_WAIT_PID" 2>/dev/null || true
    wait -f "$HEALTH_WAIT_PID" 2>/dev/null || true
    unset HEALTH_WAIT_PID
  fi
  if [ -n "${HEALTH_WAIT_RESULT:-}" ]; then
    rm -f -- "$HEALTH_WAIT_RESULT"
    unset HEALTH_WAIT_RESULT
    if [ -t 2 ] && [ "${TERM:-dumb}" != dumb ]; then printf '\r\033[K' >&2; fi
  fi
}

poll_start_health() {
  local endpoint=$1 limit=$2 spacing=$3 layout=$4 started=$SECONDS check rank state=unknown text
  shift 4
  local -a hosts=("$@") states=() auth=() client=(curl)
  if [ "${SERVING_ENGINE:-}" = flare ]; then
    # Flare's health route is public. Never send vLLM credentials to it.
    client+=(--disable --noproxy '*')
  else
    api_auth_curl_args auth || return $?
  fi
  for ((check=1; check<=limit; check++)); do
    if "${client[@]}" -fsS --max-time 3 "${auth[@]}" "$endpoint/health" >/dev/null 2>&1; then
      load_progress_end
      printf 'healthy 0 running\n'
      return 0
    fi
    states=()
    for rank in "${!hosts[@]}"; do
      state=$(container_state_exact "$CONTAINER" "${hosts[rank]}") || return 1
      states+=("$state")
      case "$state" in exited|absent)
        load_progress_end
        printf '%s %s %s\n' "$state" "$rank" "$state"
        return 0 ;;
      esac
    done
    if [ "$layout" = single ]; then text="container $(container_state_word "$state")"
    else text=$(rank_states_text "${states[@]}"); fi
    load_progress "$started" "$check" "$limit" "$text" || return 1
    sleep "$spacing" || return 1
  done
  load_progress_end
  printf 'timeout 0 %s\n' "$state"
}

# load_progress STARTED CHECK LIMIT [STATE] — health-wait progress on stderr.
# On a terminal one line is rewritten on every check: elapsed time, which
# health check of the limit, and the observed container state. Otherwise a
# plain line follows about every LOAD_PROGRESS_LOG_SECONDS (default 60), so
# captured output stays line-based. STARTED is a $SECONDS value. The limit is
# a number of checks: each also waits for its probes, so time can't bound it.
LOAD_PROGRESS_SHOWN=0 LOAD_PROGRESS_LOGGED=0
load_progress() {
  local started="$1" check="$2" limit="$3" state="${4:-}" elapsed text size width
  elapsed=$((SECONDS - started))
  printf -v text '%sloading: %d:%02d elapsed · health check %s of %s%s' "$(_message_tag)" \
    $((elapsed / 60)) $((elapsed % 60)) "$check" "$limit" "${state:+ · $state}"
  if [ -t 2 ] && [ "${TERM:-dumb}" != dumb ]; then
    size=$(stty size <&2 2>/dev/null) || size=""
    width=${size##* }
    [[ "$width" =~ ^[1-9][0-9]*$ ]] || width=${COLUMNS:-80}
    [[ "$width" =~ ^[1-9][0-9]*$ ]] || width=80
    # A wrapped line would leave the carriage return one row short.
    [ "${#text}" -lt "$width" ] || text=${text:0:$((width - 1))}
    printf '\r\033[K%s' "$text" >&2
    LOAD_PROGRESS_SHOWN=1
  elif [ $((elapsed - LOAD_PROGRESS_LOGGED)) -ge "${LOAD_PROGRESS_LOG_SECONDS:-60}" ]; then
    LOAD_PROGRESS_LOGGED=$elapsed
    printf '%s\n' "$text" >&2
  fi
}
# load_progress_end — clears the terminal progress line before other output.
load_progress_end() {
  [ "$LOAD_PROGRESS_SHOWN" = 1 ] || return 0
  LOAD_PROGRESS_SHOWN=0
  printf '\r\033[K' >&2
}
# rank_states_text STATE... — "all 3 ranks running", or each rank's state
# when they differ, for load_progress.
rank_states_text() {
  local state same=1 rank=0 text=""
  for state in "$@"; do [ "$state" = "$1" ] || same=0; done
  if [ "$same" = 1 ]; then
    printf 'all %d ranks %s\n' "$#" "$(container_state_word "${1:-}")"
    return 0
  fi
  for state in "$@"; do
    text+="${text:+, }rank $rank $(container_state_word "$state")"
    rank=$((rank + 1))
  done
  printf '%s\n' "$text"
}
# container_state_word STATE — container_state_exact's value for people.
container_state_word() {
  case "${1:-}" in running|exited|absent) printf '%s\n' "$1" ;; *) printf 'not observed\n' ;; esac
}
die()  { error_line "$1"; exit "${2:-1}"; }
# usage_die MESSAGE — a command-line mistake: exit 2, or PULSAR_USAGE_EXIT
# when the public CLI asks for a distinct status so --json can report
# usage_error instead of prerequisite_failed. A check script keeps that status
# only with check_exit_convention keep-usage.
usage_die() { [ "${CHECK_KEEPS_USAGE:-0}" != 1 ] || CHECK_RESULT_EXIT=usage; die "$1" "${PULSAR_USAGE_EXIT:-2}"; }

# Human-facing name for a confirmed node position: its saved hostname. Machine
# data and launcher arguments keep node_id and rank; people read hostnames.
human_node_name() {
  local index="${1:?node position required}" name
  name="${CLUSTER_NODE_HOSTNAMES[$index]:-${CLUSTER_NODE_SSH_HOSTS[$index]:-}}"
  if [ -z "$name" ] && [ "$index" = 0 ]; then
    name=$(hostname -s 2>/dev/null || hostname 2>/dev/null || true)
  fi
  printf '%s\n' "${name:-node $index}"
}

terminal_width() {
  local width="${COLUMNS:-}"
  if ! [[ "$width" =~ ^[0-9]+$ ]] && [ -t 1 ] && command -v tput >/dev/null 2>&1; then
    width=$(tput cols 2>/dev/null || true)
  fi
  [[ "$width" =~ ^[0-9]+$ ]] || width=80
  [ "$width" -ge 32 ] || width=32
  [ "$width" -le 100 ] || width=100
  printf '%s\n' "$width"
}

# Status words in check rows take the shared terminal styles: WARN in the
# warn style, FAIL, FAILED, BLOCKED and INTERRUPTED in the fail style, READY in
# the pass style; PASS, INFO and ok stay plain. scripts/terminal_format.py
# supplies the codes once per script for this stdout.
_STATUS_SGR_FOR=""
_status_style() {  # _status_style WORD [FD]: sets _STATUS_SGR for WORD on FD (stdout)
  local tty=0
  [ -t "${2:-1}" ] && tty=1
  if [ "$_STATUS_SGR_FOR" != "$tty" ]; then
    _SGR_PASS="" _SGR_WARN="" _SGR_FAIL=""
    # Off a terminal, only PULSAR_COLOR=always asks for styles.
    if [ "$tty" = 1 ] || [ "${PULSAR_COLOR:-}" = always ]; then
      eval "$(python3 "$REPO_DIR/scripts/terminal_format.py" --sgr "$tty" 2>/dev/null)" || true
    fi
    _STATUS_SGR_FOR=$tty
  fi
  case "$1" in
    WARN|warn) _STATUS_SGR=$_SGR_WARN ;;
    FAIL|FAILED|BLOCKED|INTERRUPTED|fail) _STATUS_SGR=$_SGR_FAIL ;;
    READY) _STATUS_SGR=$_SGR_PASS ;;
    *) _STATUS_SGR="" ;;
  esac
}

# status_line TEXT: a check row such as "FAIL  port  8000 is in use", with its
# leading status word styled.
status_line() {
  local text="$1" word="${1%% *}"
  _status_style "$word"
  if [ -n "$_STATUS_SGR" ]; then
    printf '\033[%sm%s\033[0m%s\n' "$_STATUS_SGR" "$word" "${text#"$word"}"
  else
    printf '%s\n' "$text"
  fi
}

print_hanging() {
  # print_hanging PREFIX MESSAGE — wrap MESSAGE with PREFIX-width continuation.
  local prefix="$1" message="$2" width content_width first line continuation lead word shown
  width=$(terminal_width)
  content_width=$((width - ${#prefix}))
  [ "$content_width" -ge 8 ] || content_width=8
  printf -v continuation '%*s' "${#prefix}" ''
  # A leading status word, such as FAIL in "FAIL  image  ", takes its style.
  lead="${prefix%%[! ]*}"; word="${prefix#"$lead"}"; word="${word%% *}"
  shown="$prefix"
  if [ -n "$word" ] && _status_style "$word" && [ -n "$_STATUS_SGR" ]; then
    shown="${lead}"$'\033['"${_STATUS_SGR}m${word}"$'\033[0m'"${prefix#"$lead$word"}"
  fi
  first=1
  while IFS= read -r line; do
    line="${line%"${line##*[![:space:]]}"}"
    if [ "$first" = 1 ]; then
      printf '%s%s\n' "$shown" "$line"
      first=0
    else
      printf '%s%s\n' "$continuation" "$line"
    fi
  done < <(printf '%s\n' "$message" | fold -s -w "$content_width")
}


# render_human_section TITLE LABEL VALUE [LABEL VALUE ...]
# Shared semantic section renderer for interactive, width-aware output.
render_human_section() {
  local title="${1:?section title required}"
  shift
  [ $(( $# % 2 )) -eq 0 ] \
    || die "render_human_section requires label/value pairs"
  python3 - "$title" "$@" <<'PY'
import sys

from scripts.terminal_format import TerminalWriter

title = sys.argv[1]
fields = sys.argv[2:]
term = TerminalWriter()
term.emit(title)
for index in range(0, len(fields), 2):
    term.field(fields[index], fields[index + 1])
PY
}

format_storage_gib() {
  local gib="${1:-0}"
  awk -v value="$gib" 'BEGIN {
    if (value + 0 >= 1024) printf "%.1f TiB", (value + 0) / 1024
    else printf "%.0f GiB", value + 0
  }'
}
require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "missing required command: $1 (install it and retry)"
}

# Model-library locks are flock(2) locks on a descriptor this shell opens. Bash
# has no close-on-exec control, so every process started while a lock is held
# inherits the descriptor, including a command the script execs into, and the
# lock stays held until each of them has closed it or exited. Closing only this
# shell's descriptor leaves the lock with a child that still runs; flock -u on
# the descriptor releases it for every holder. To start a process without a
# held lock, close that descriptor in the command's redirections.

# _lock_busy_message LOCK_PATH BUSY — one line naming who holds the lock, where
# BUSY is the start of the sentence, such as "the model library is busy".
# It reads /proc and writes nothing: a process holds the lock when one of its
# descriptors for the file carries it (a waiter's or a released one does not).
# The ./pulsar dispatcher exports PULSAR_COMMAND_LINE and PULSAR_COMMAND_PID, so
# a holder is named by the operator command, or as a process that command left
# behind after it exited.
_lock_busy_message() {
  python3 - "$1" "$2" <<'PY' 2>/dev/null \
    || printf '%s. Wait for the other operation to finish, then retry.\n' "$2"
import os, sys, time

lock_path, busy = sys.argv[1:3]
target = os.stat(lock_path)
lock_id = f"{os.major(target.st_dev):02x}:{os.minor(target.st_dev):02x}:{target.st_ino}"
real = os.path.realpath(lock_path)


def read(path, mode="r"):
    with open(path, mode) as stream:
        return stream.read()


def fields(pid):  # /proc/PID/stat from "state" on: [1] parent, [19] start in clock ticks
    text = read(f"/proc/{pid}/stat")
    return text[text.rindex(")") + 2:].split()


def environ(pid):
    try:
        raw = read(f"/proc/{pid}/environ", "rb")
    except OSError:
        return {}
    return dict(item.decode(errors="replace").split("=", 1) for item in raw.split(b"\0") if b"=" in item)


def command_line(pid):
    args = [arg.decode(errors="replace") for arg in read(f"/proc/{pid}/cmdline", "rb").rstrip(b"\0").split(b"\0")]
    text = " ".join(" ".join(os.path.basename(a) if a.startswith("/") else a for a in args).split())
    return text if len(text) <= 80 else text[:79] + "…"


def holds(pid, fd):
    try:
        info = read(f"/proc/{pid}/fdinfo/{fd}")
    except OSError:
        return False
    return any(line.startswith("lock:") and "->" not in line and line.split()[-3] == lock_id
               for line in info.splitlines())


holders, own = set(), {os.getpid(), os.getppid()}
for entry in os.listdir("/proc"):
    if not entry.isdigit() or int(entry) in own:
        continue
    try:
        descriptors = os.listdir(f"/proc/{entry}/fd")
    except OSError:
        continue
    for fd in descriptors:
        try:
            if os.readlink(f"/proc/{entry}/fd/{fd}") == real and holds(entry, fd):
                holders.add(int(entry))
                break
        except OSError:
            continue


def inherited(pid):  # an ancestor also holds the lock and names this process tree
    for _ in range(64):
        try:
            pid = int(fields(pid)[1])
        except (OSError, ValueError, IndexError):
            return False
        if pid in holders:
            return True
        if pid <= 1:
            return False
    return False


boot = next(int(line.split()[1]) for line in read("/proc/stat").splitlines() if line.startswith("btime "))


def started(pid):
    try:
        seconds = time.time() - boot - int(fields(pid)[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return "at an unknown time"
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return "less than a minute ago"
    if minutes < 120:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    return f"{minutes // 60} hours ago"


# One entry per running command; processes that a finished command left behind are grouped.
described, commands, left_behind = [], set(), {}
for pid in sorted(p for p in holders if not inherited(p)):
    env = environ(pid)
    command, command_pid = env.get("PULSAR_COMMAND_LINE"), env.get("PULSAR_COMMAND_PID", "")
    if command and command_pid.isdigit():
        running = environ(int(command_pid))
        if (running.get("PULSAR_COMMAND_LINE"), running.get("PULSAR_COMMAND_PID")) == (command, command_pid):
            if command_pid not in commands:
                commands.add(command_pid)
                described.append(f"{command} (pid {command_pid}, started {started(int(command_pid))})")
        else:
            left_behind.setdefault(command, []).append(pid)
        continue
    try:
        described.append(f"{command or command_line(pid)} (pid {pid}, started {started(pid)})")
    except OSError:
        continue  # it exited meanwhile
orphans = 0
for command, pids in left_behind.items():
    try:
        what = command_line(pids[0])
    except OSError:
        continue
    label = f"pid {pids[0]}" if len(pids) == 1 else "pids " + ", ".join(map(str, pids[:3]))
    described.append(f"{label} ({what}), left behind by {command}")
    orphans += 1
if not described:
    print(f"{busy}. Wait for the other operation to finish, then retry.")
elif orphans == len(described):
    print(f"{busy}: {'; '.join(described[:3])}. Stop it if it is no longer needed, then retry.")
else:
    print(f"{busy}: {'; '.join(described[:3])}. "
          "Wait for it to finish, or interrupt it in its terminal, then retry.")
PY
}

# release_model_library_locks — unlock and close the lifecycle and hot locks this
# process holds. flock -u releases the lock even where a child still holds an
# inherited copy of the descriptor.
release_model_library_locks() {
  local fd
  if [ -n "${PULSAR_MODEL_LIBRARY_HOT_LOCK_FD:-}" ]; then
    fd="$PULSAR_MODEL_LIBRARY_HOT_LOCK_FD"
    flock -u "$fd" 2>/dev/null || true
    eval "exec $fd>&-"
    unset PULSAR_MODEL_LIBRARY_HOT_LOCK_FD PULSAR_MODEL_LIBRARY_HOT_LOCK_MODE
  fi
  if [ -n "${PULSAR_MODEL_LIBRARY_LOCK_FD:-}" ]; then
    fd="$PULSAR_MODEL_LIBRARY_LOCK_FD"
    flock -u "$fd" 2>/dev/null || true
    eval "exec $fd>&-"
    unset PULSAR_MODEL_LIBRARY_LOCK_FD PULSAR_MODEL_LIBRARY_LOCK_MODE
  fi
}

# The browsing cache is optional. Only a menu creates its change markers.
storage_overview_changed() {
  local marker="$PULSAR_MODEL_LIBRARY_DIR/.storage-overview/$1"
  if [[ -f "$marker" && ! -L "$marker" ]]; then
    touch -c -- "$marker" || warn "the storage menu could not be notified"
  fi
}

# Serialize home changes against preparation and launch.
acquire_model_library_lifecycle_lock() {
  local mode="${1:-shared}" timeout lock_dir lock_path lock_parent lock_fd
  case "$mode" in
    shared|exclusive) ;;
    *) die "model library lifecycle lock mode must be shared or exclusive" ;;
  esac
  if [ -n "${PULSAR_MODEL_LIBRARY_LOCK_FD:-}" ]; then
    [ "${PULSAR_MODEL_LIBRARY_LOCK_MODE:-}" = "$mode" ] \
      || die "model library lifecycle lock is already held in another mode"
    return 0
  fi
  command -v flock >/dev/null 2>&1 \
    || die "flock is required for model library lifecycle safety"
  timeout="${PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS:-30}"
  [[ "$timeout" =~ ^[0-9]+([.][0-9]+)?$ ]] \
    || die "PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS must be numeric"
  lock_dir="$PULSAR_MODEL_LIBRARY_DIR"
  lock_path="${PULSAR_MODEL_LIBRARY_LOCK_FILE:-$lock_dir/lifecycle.lock}"
  lock_parent=$(dirname -- "$lock_path")
  mkdir -p "$lock_parent" \
    || die "cannot create model library lock directory: $lock_parent"
  exec {lock_fd}>"$lock_path" \
    || die "cannot open model library lifecycle lock: $lock_path"
  if [ "$mode" = exclusive ]; then
    flock -x -w "$timeout" "$lock_fd" || {
      exec {lock_fd}>&-
      die "$(_lock_busy_message "$lock_path" "the model library is busy")" "${PULSAR_LOCK_BUSY_EXIT:-1}"
    }
  else
    flock -s -w "$timeout" "$lock_fd" || {
      exec {lock_fd}>&-
      die "$(_lock_busy_message "$lock_path" "the model library is busy")" "${PULSAR_LOCK_BUSY_EXIT:-1}"
    }
  fi
  PULSAR_MODEL_LIBRARY_LOCK_FD="$lock_fd"
  PULSAR_MODEL_LIBRARY_LOCK_MODE="$mode"
}

# Serialize supported hot-tree mutations so each all-rank capacity observation
# remains valid until the matching prepare/pin/purge operation finishes.
# Launch/readiness paths take the shared form; hot writers take exclusive.
acquire_model_library_hot_lock() {
  local mode="${1:-shared}" timeout lock_dir lock_path lock_parent lock_fd
  case "$mode" in
    shared|exclusive) ;;
    *) die "model library hot lock mode must be shared or exclusive" ;;
  esac
  if [ -n "${PULSAR_MODEL_LIBRARY_HOT_LOCK_FD:-}" ]; then
    [ "${PULSAR_MODEL_LIBRARY_HOT_LOCK_MODE:-}" = "$mode" ] \
      || die "model library hot lock is already held in another mode"
    return 0
  fi
  command -v flock >/dev/null 2>&1 \
    || die "flock is required for model library hot-state safety"
  timeout="${PULSAR_MODEL_LIBRARY_HOT_LOCK_TIMEOUT_SECONDS:-${PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS:-30}}"
  [[ "$timeout" =~ ^[0-9]+([.][0-9]+)?$ ]] \
    || die "PULSAR_MODEL_LIBRARY_HOT_LOCK_TIMEOUT_SECONDS must be numeric"
  lock_dir="$PULSAR_MODEL_LIBRARY_DIR"
  lock_path="${PULSAR_MODEL_LIBRARY_HOT_LOCK_FILE:-$lock_dir/hot.lock}"
  lock_parent=$(dirname -- "$lock_path")
  mkdir -p "$lock_parent" \
    || die "cannot create model library hot lock directory: $lock_parent"
  exec {lock_fd}>"$lock_path" \
    || die "cannot open model library hot lock: $lock_path"
  if [ "$mode" = exclusive ]; then
    flock -x -w "$timeout" "$lock_fd" || {
      exec {lock_fd}>&-
      die "$(_lock_busy_message "$lock_path" "the prepared model files are busy")" "${PULSAR_LOCK_BUSY_EXIT:-1}"
    }
  else
    flock -s -w "$timeout" "$lock_fd" || {
      exec {lock_fd}>&-
      die "$(_lock_busy_message "$lock_path" "the prepared model files are busy")" "${PULSAR_LOCK_BUSY_EXIT:-1}"
    }
  fi
  PULSAR_MODEL_LIBRARY_HOT_LOCK_FD="$lock_fd"
  PULSAR_MODEL_LIBRARY_HOT_LOCK_MODE="$mode"
}

_reset_loaded_profile_defaults() {
  SERVING_ENGINE=vllm FLARE_RENDEZVOUS_PORT=""
  MODEL="" SERVED_NAME="" IMAGE="" NOTES="" STATUS="?"
  NODES=1 PORT=8000 GPU_MEM_UTIL=0.80
  ENGINE_ARGS=() CONTAINER_ENV=() SPEC_DECODE_ARGS=()
  WEIGHTS_GIB="" WEIGHTS_RAM_GIB="" KV_GIB="" OVERHEAD_GIB="" MEM_MIN_FREE_GIB=""
  RECOMMENDED_SPEC=0 FIRST_RUN_CANDIDATE=0
  PROFILE_FAMILY="" VARIANT_LABEL="" FAMILY_RECOMMENDED=0 PROFILE_PURPOSE="serving"
  TOPOLOGY_CLASS="" MIN_RAILS_PER_PAIR=""
  CONF_SOURCE=conf
  # shellcheck disable=SC2034  # consumed by model-library.sh and check-weights.sh
  SNAPSHOT_REVISION=""
  SPEC_MANIFEST_ID=""
  SPEC_PLATFORM_ID=""
  OVERLAY_PLACEMENT_NODE_ID=""
  OVERLAY_CACHE_ROOT=""
}

# Effective one-node placement selector for the loaded profile: for a released
# spec, an explicit --node wins, an overlay placement.node_id applies when no
# selector was given, and a conflict between the two fails. Prints the
# selector; callers assign it. Confs pass through unchanged.
# Print the topology rank a node selector names (node id, hostname, ssh
# host, control IP, key, or rank), or fail. The shared resolver runs in a
# subshell so the caller's placement variables are untouched.
single_node_index_for_selector() {
  local selector="${1:?}"
  (
    resolve_single_node_placement "$selector" >/dev/null 2>&1 || exit 1
    printf '%s\n' "$SINGLE_NODE_INDEX"
  )
}

# spec_overlay_node_selector <selector> [policy]
# Fill an empty selector from the overlay placement. A selector that names a
# different node than the overlay is a conflict for serving-side commands;
# under policy "cleanup" it is an explicit historical placement (a previous
# rank after home relocate) and is passed through unchanged.
spec_overlay_node_selector() {
  local selector="${1:-}" policy="${2:-serve}" selector_rank overlay_rank
  if [ "${CONF_SOURCE:-conf}" = spec ] && [ "${NODES:-1}" -eq 1 ]; then
    if [ "$policy" != cleanup ] && [ -n "$selector" ] && [ -n "${OVERLAY_PLACEMENT_NODE_ID:-}" ] \
        && [ "$selector" != "$OVERLAY_PLACEMENT_NODE_ID" ]; then
      # A rank number, hostname, or node id may all name the overlay's
      # node; compare the placement they resolve to, not the spelling.
      if ! selector_rank=$(single_node_index_for_selector "$selector") \
          || ! overlay_rank=$(single_node_index_for_selector "$OVERLAY_PLACEMENT_NODE_ID") \
          || [ "$selector_rank" != "$overlay_rank" ]; then
        usage_die "--node '$selector' differs from overlay placement.node_id '$OVERLAY_PLACEMENT_NODE_ID'"
      fi
    fi
    if [ -z "$selector" ] && [ -n "${OVERLAY_PLACEMENT_NODE_ID:-}" ]; then
      selector="$OVERLAY_PLACEMENT_NODE_ID"
    fi
  fi
  printf '%s\n' "$selector"
}

# Shared schema/platform admission for launch, observation and resource sampling.
# Execution-only requirements belong in require_spec_launch_admission below.
require_spec_platform_admission() {
  local name="${1:-${CONF_NAME:-}}" active="${PULSAR_PLATFORM_ID:-dgx-spark-gb10}"
  [ "${CONF_SOURCE:-conf}" = spec ] || return 0
  python3 -c 'from release_spec.serving import load_spec; import sys; load_spec(sys.argv[1])' "$CONF_PATH" \
    || die "new serving operations require a valid spec using schema 2 or 3; historical services remain inspectable and stoppable"
  [ "${SPEC_PLATFORM_ID:-}" = "$active" ] \
    || die "selected spec $name targets platform '${SPEC_PLATFORM_ID:-?}'; this stack is '$active' (refusing to launch outside the spec's frozen geometry)"
}

# Every launcher calls this immediately after loading its selected spec, before
# staging an image or replacing a service. Read-only commands do not call it.
# A serving guard in the effective recipe, including one an override adds, is
# refused as guard_unsupported by ordinary start; dry-run planning stays read-only.
# Historical schema-1 specs are refused as historical_spec. SPEC_GUARDED is 1
# afterwards when the effective recipe has a serving guard (a dry run only).
require_spec_launch_admission() {
  local name="${1:-${CONF_NAME:-}}" guard
  local -a detail=()
  SPEC_GUARDED=0
  if [ "${CONF_SOURCE:-conf}" = spec ] && python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("schema_version")==1 else 1)' "$CONF_PATH" 2>/dev/null; then
    START_BLOCKER_SPEC="$name" start_blocker historical_spec
    die "spec ${name:0:12} is a historical schema-1 spec; historical services remain inspectable and stoppable"
  fi
  require_spec_platform_admission "$@"
  [ "${CONF_SOURCE:-conf}" = spec ] || return 0
  # Prints "spec" or "override" (where the guard comes from), or nothing.
  guard=$(CONF_PATH="$CONF_PATH" python3 - <<'PY'
import os
from release_spec.serving import load_spec, load_json, apply_overrides
spec=load_spec(os.environ['CONF_PATH'])
source='spec' if 'guard' in spec['recipe']['container'] else ''
if os.environ.get('PULSAR_OVERRIDE_FILE'):
    spec=apply_overrides(spec,load_json(os.environ['PULSAR_OVERRIDE_FILE']))
    if not source and 'guard' in spec['recipe']['container']:
        source='override'
print(source)
PY
  ) || die "cannot read the effective recipe of spec ${name:0:12} to check for a serving guard; nothing was launched"
  [ -n "$guard" ] || return 0
  SPEC_GUARDED=1
  # The public guarded runner reuses read-only prerequisite planning. Ordinary
  # start still cannot execute a guard, even with image/replacement authority.
  [ "${2:-start}" != dry-run ] || return 0
  [ "$guard" != override ] || detail=(--detail "added by --override-file")
  START_BLOCKER_SPEC="$name" start_blocker guard_unsupported ${detail[@]+"${detail[@]}"}
  die "spec ${name:0:12}: guard execution is not supported by ordinary start; nothing was launched"
}

_finalize_loaded_profile() {
  local name="${1:?spec id required}" item recipe_nccl_qps=""
  [ -n "$MODEL" ] || die "$name: MODEL is unset in the loaded spec"
  SERVED_NAME="${SERVED_NAME:-$name}"
  IMAGE="${IMAGE:-$VLLM_IMAGE_MAINLINE}"
  NODES="${NODES:-1}"
  PORT="${PORT:-8000}"
  if [ "$SERVING_ENGINE" = vllm ]; then GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.80}"; fi
  STATUS="${STATUS:-?}"
  OVERHEAD_GIB="${OVERHEAD_GIB:-$OVERHEAD_GIB_DEFAULT}"
  MEM_MIN_FREE_GIB="${MEM_MIN_FREE_GIB:-$MIN_OS_BUFFER_GIB}"
  RECOMMENDED_SPEC="${RECOMMENDED_SPEC:-0}"
  FIRST_RUN_CANDIDATE="${FIRST_RUN_CANDIDATE:-0}"
  PROFILE_FAMILY="${PROFILE_FAMILY:-$SERVED_NAME}"
  VARIANT_LABEL="${VARIANT_LABEL:-${NODES}-node}"
  FAMILY_RECOMMENDED="${FAMILY_RECOMMENDED:-0}"
  PROFILE_PURPOSE="${PROFILE_PURPOSE:-serving}"
  # The verified spec loader owns placement defaults for both engines.
  [ -n "$TOPOLOGY_CLASS" ] && [ -n "$MIN_RAILS_PER_PAIR" ] || die "$name: missing serving requirements"
  CONF_NAME="$name"
  if [ "$NODES" -gt 1 ] && [ "$SERVING_ENGINE" = vllm ]; then
    for item in ${CONTAINER_ENV[@]+"${CONTAINER_ENV[@]}"}; do
      case "$item" in
        NCCL_IB_QPS_PER_CONNECTION=*)
          recipe_nccl_qps="${item#*=}"
          ;;
      esac
    done
    NCCL_IB_QPS_PER_CONNECTION="${recipe_nccl_qps:-4}"
    [[ "$NCCL_IB_QPS_PER_CONNECTION" =~ ^[1-9][0-9]*$ ]] \
      || die "$name: NCCL_IB_QPS_PER_CONNECTION must be a positive integer"
    export NCCL_IB_QPS_PER_CONNECTION
  fi
  [[ "$NODES" =~ ^[1-9][0-9]*$ ]] || die "$name: NODES must be a positive integer"
  validate_profile_contract
}

# Load a catalog spec plus the site overlay into caller shell (no conf).
load_spec_profile() {
  local spec_id="${1:?load_spec_profile: spec_id required}"
  local releases_root="${PULSAR_RELEASES_ROOT:-$REPO_DIR/releases}"
  local overlay="${PULSAR_OVERLAY_PATH:-$REPO_DIR/.pulsar-overlay.json}"
  local image_repo="${VLLM_IMAGE_MAINLINE:-vllm/vllm-openai}"
  local output err
  local -a export_args
  # Keep a registry port: drop @digest, then only a :tag after the last slash.
  image_repo="${image_repo%%@*}"
  case "${image_repo##*/}" in
    *:*) image_repo="${image_repo%:*}" ;;
  esac
  [ -n "$image_repo" ] || image_repo=vllm/vllm-openai
  export_args=(
    shell-values "$spec_id"
    --repo-root "$REPO_DIR"
    --overlay "$overlay"
    --image-repo "$image_repo"
  )
  if [ -n "${PULSAR_RELEASES_ROOT:-}" ]; then
    export_args+=(--releases-root "$PULSAR_RELEASES_ROOT")
  fi
  # Lab path: a measured spec file (validate/baseline-v1.sh --spec) is the
  # profile before catalog publication; the file's spec_id must equal the profile.
  if [ -n "${PULSAR_SPEC_FILE:-}" ]; then
    export_args+=(--spec-file "$PULSAR_SPEC_FILE")
  fi
  err=$(mktemp "${TMPDIR:-/tmp}/pulsar-shell-values.XXXXXX")
  if ! output=$(python3 "$REPO_DIR/scripts/release_consumer.py" \
      "${export_args[@]}" 2>"$err"); then
    output=$(tr -d '\r' <"$err" | sed 's/^error: //')
    rm -f "$err"
    die "$output"
  fi
  rm -f "$err"
  # shellcheck disable=SC1090
  eval "$output"
  export PULSAR_EFFECTIVE_SPEC_ID
  if [ -n "${_PULSAR_MODE_REVIEW:-}" ]; then export _PULSAR_MODE_REVIEW; fi
  if [ -n "${_PULSAR_SETTINGS_JSON:-}" ]; then export _PULSAR_SETTINGS_PROFILE; fi
  CONF_SOURCE=spec
  CONF_PATH="${PULSAR_SPEC_FILE:-$releases_root/${spec_id}.json}"
  _finalize_loaded_profile "$spec_id"
}

# Load an exact catalog or explicitly selected candidate spec.
load_conf() {
  local name="${1:?load_conf: model name required}"
  case "$name" in
    *[!A-Za-z0-9._-]*|"")
      die "invalid model id '$name' (use letters, numbers, dot, underscore, or hyphen)"
      ;;
  esac
  _reset_loaded_profile_defaults
  if [[ "$name" =~ ^[0-9a-f]{64}$ ]]; then
    load_spec_profile "$name"
    return
  fi
  die "no spec named '$name': select a spec id from ./pulsar models list --json, or supply --spec-file for a candidate"
}

engine_arg_value() {
  local wanted="${1:?flag required}" fallback="${2:-}" i
  for ((i = 0; i < ${#ENGINE_ARGS[@]}; i++)); do
    case "${ENGINE_ARGS[$i]}" in
      "$wanted")
        [ $((i + 1)) -lt "${#ENGINE_ARGS[@]}" ] \
          || die "$CONF_NAME: $wanted requires a value"
        printf '%s\n' "${ENGINE_ARGS[$((i + 1))]}"
        return 0
        ;;
      "$wanted"=*)
        printf '%s\n' "${ENGINE_ARGS[$i]#*=}"
        return 0
        ;;
    esac
  done
  printf '%s\n' "$fallback"
}

validate_profile_contract() {
  local tp pp world
  case "$PROFILE_PURPOSE" in
    serving|diagnostic) ;;
    *) die "$CONF_NAME: PROFILE_PURPOSE must be serving or diagnostic" ;;
  esac
  if [ "$SERVING_ENGINE" = flare ]; then
    # The serving compiler already checked the typed TP4 geometry.
    [[ "$NODES" = 4 && "$TOPOLOGY_CLASS" = roce-ring && "$MIN_RAILS_PER_PAIR" = 2 ]] \
      || die "Flare requires the complete four-node ring"
    return
  fi
  tp=$(engine_arg_value --tensor-parallel-size 1)
  pp=$(engine_arg_value --pipeline-parallel-size 1)
  [[ "$tp" =~ ^[1-9][0-9]*$ ]] \
    || die "$CONF_NAME: tensor parallel size must be positive"
  [[ "$pp" =~ ^[1-9][0-9]*$ ]] \
    || die "$CONF_NAME: pipeline parallel size must be positive"
  world=$((tp * pp))
  if [ "$world" -ne "$NODES" ]; then
    die "$CONF_NAME: exact spec mismatch: TP=$tp × PP=$pp = $world, but NODES=$NODES"
  fi
  if [ "$NODES" -gt 1 ]; then
    if recipe_ring_pattern; then
      [ "$TOPOLOGY_CLASS" = roce-ring ] \
        || die "$CONF_NAME: a multi-node spec whose container_env sets NCCL_ALGO=Ring requires TOPOLOGY_CLASS=roce-ring"
    else
      [ "$TOPOLOGY_CLASS" = roce-full-mesh ] \
        || die "$CONF_NAME: multi-node spec requires TOPOLOGY_CLASS=roce-full-mesh"
    fi
    [[ "$MIN_RAILS_PER_PAIR" =~ ^[1-9][0-9]*$ ]] \
      || die "$CONF_NAME: MIN_RAILS_PER_PAIR must be positive"
    [ "$(engine_arg_value --distributed-executor-backend "")" = mp ] \
      || die "$CONF_NAME: multi-node specs require --distributed-executor-backend mp"
  elif [ "$TOPOLOGY_CLASS" != single ]; then
    die "$CONF_NAME: single-node spec requires TOPOLOGY_CLASS=single"
  fi
}

# recipe_ring_pattern: whether the loaded CONTAINER_ENV declares that the
# recipe's ranks pass data around a loop: exactly one NCCL_ALGO entry whose
# whole value is Ring, in any case. The same rule as ring_pattern in
# release_spec/serving_requirements.py. This checks the loaded shell values.
recipe_ring_pattern() {
  local item count=0 value=""
  for item in ${CONTAINER_ENV[@]+"${CONTAINER_ENV[@]}"}; do
    case "$item" in
      NCCL_ALGO=*) count=$((count + 1)); value="${item#NCCL_ALGO=}" ;;
    esac
  done
  [ "$count" = 1 ] && [ "${value,,}" = ring ]
}

model_source_kind() {
  # hf | nfs
  case "${MODEL:-}" in
    /*) echo nfs ;;
    *)  echo hf ;;
  esac
}

hf_hub_dirname() {
  # org/name -> models--org--name
  local m="${1:-$MODEL}"
  echo "models--${m//\//--}"
}

hf_hub_cache_root() {
  echo "${HF_CACHE}/hub"
}

hf_hub_path() {
  echo "$(hf_hub_cache_root)/$(hf_hub_dirname "${1:-$MODEL}")"
}

# Compatibility location produced when `hf download --cache-dir "$HF_CACHE"`
# is used even though HF_CACHE is Pulsar's Hugging Face home directory.
hf_legacy_hub_path() {
  echo "${HF_CACHE}/$(hf_hub_dirname "${1:-$MODEL}")"
}

has_spec_args() {
  [ "${#SPEC_DECODE_ARGS[@]}" -gt 0 ]
}

# Set a caller-owned speculative-decode mode while rejecting contradictory
# overrides. Valid modes are auto (profile policy), on, and off.
set_spec_decode_mode() {
  local var_name="${1:?set_spec_decode_mode: variable name required}"
  local requested="${2:?set_spec_decode_mode: requested mode required}"
  local -n mode_ref="$var_name"
  case "$requested" in
    on|off) ;;
    *) usage_die "invalid speculative-decode mode: $requested" ;;
  esac
  if [ "$mode_ref" != "auto" ] && [ "$mode_ref" != "$requested" ]; then
    usage_die "--spec-decode and --no-spec-decode are mutually exclusive"
  fi
  mode_ref="$requested"
}

# Resolve profile policy plus an explicit CLI override. Call after load_conf.
# RECOMMENDED_SPEC is executable policy: 1 means the validated fast path is the
# default. SPEC_DECODE_ENABLED and SPEC_DECODE_SOURCE are set for the caller.
resolve_spec_decode() {
  [ "${1:-auto}" = auto ] || usage_die "recipe variants require a new candidate spec"
  SPEC_DECODE_ENABLED=0
  SPEC_DECODE_SOURCE=profile-default
}

# Descriptive classifier only. A blocked/do-not-use label warns about recorded
# evidence; it is not launch authorization.
status_is_blocked() {
  case "${STATUS}" in
    blocked*|BLOCKED*|do-not-use|DO-NOT-USE*) return 0 ;;
    *) return 1 ;;
  esac
}

# Compatibility helpers retained for callers that sourced older versions of
# lib.sh. Validation status is advisory, so every parsed profile is launchable
# with respect to status and no status requires --force. Operational checks
# (identity, recipe, topology, capacity, lifecycle, and security) still fail
# closed in their owning code paths.
status_is_launchable() {
  return 0
}

status_requires_force() {
  return 1
}

mem_available_gib_local() {
  # PULSAR_MEMINFO_FILE is a deterministic-test override for /proc/meminfo.
  local meminfo="${PULSAR_MEMINFO_FILE:-/proc/meminfo}"
  if [ -r "$meminfo" ]; then
    local kb
    kb=$(awk '/MemAvailable:/ {print $2}' "$meminfo" 2>/dev/null || echo 0)
    awk -v kb="${kb:-0}" 'BEGIN { printf "%.2f", kb / 1048576 }'
    return
  fi
  # macOS authoring host — not a serve target; report high so dry-runs can proceed
  if command -v vm_stat >/dev/null 2>&1; then
    python3 - <<'PY' 2>/dev/null || echo "64.00"
import subprocess, re
out = subprocess.check_output(["vm_stat"], text=True)
page = 4096
m = re.search(r"page size of (\d+)", out)
if m:
    page = int(m.group(1))
free = speculative = inactive = 0
for line in out.splitlines():
    if line.startswith("Pages free"):
        free = int(line.split(":")[1].strip().rstrip("."))
    elif line.startswith("Pages speculative"):
        speculative = int(line.split(":")[1].strip().rstrip("."))
    elif line.startswith("Pages inactive"):
        inactive = int(line.split(":")[1].strip().rstrip("."))
# rough available ≈ free+speculative+inactive
print(f"{(free+speculative+inactive)*page/1073741824:.2f}")
PY
    return
  fi
  echo "0"
}


# mem_total_gib_local — MemTotal in GiB, or nothing where /proc/meminfo
# (or PULSAR_MEMINFO_FILE) cannot be read: the total is then unknown.
mem_total_gib_local() {
  local meminfo="${PULSAR_MEMINFO_FILE:-/proc/meminfo}" kb
  [ -r "$meminfo" ] || return 0
  kb=$(awk '/MemTotal:/ {print $2}' "$meminfo" 2>/dev/null)
  [ -z "$kb" ] || awk -v kb="$kb" 'BEGIN { printf "%.2f", kb / 1048576 }'
}

# mem_total_gib_remote HOST — MemTotal in GiB; fails like mem_available_gib_remote.
mem_total_gib_remote() {
  local host="${1:?}" out
  out=$(ssh_management "$host" \
    "awk '/MemTotal:/ {printf \"%.2f\", \$2/1048576}' /proc/meminfo" 2>/dev/null </dev/null) || return 1
  [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

# mem_available_gib_remote HOST — MemAvailable in GiB. Fails, printing nothing,
# when the node cannot be read; an unreadable node is not a node with 0 GiB.
mem_available_gib_remote() {
  local host="${1:?}" out
  out=$(ssh_management "$host" \
    "awk '/MemAvailable:/ {printf \"%.2f\", \$2/1048576}' /proc/meminfo" 2>/dev/null) || return 1
  [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

disk_free_gib() {
  local path="${1:-$HF_CACHE}"
  df -BG "$path" 2>/dev/null | awk 'NR==2 {gsub(/G/,""); print $4}' || echo 0
}

# A busy port may be deferred only for the recorded service being replaced.
# A plan and labels do not prove socket ownership. Always probe again after removal.
reviewed_replacement_uses_port() {
  local host="$1" port="$2" meta id field=port
  local -a replacement_nodes
  if [ "$NODES" -eq 1 ]; then
    replacement_nodes=("$SINGLE_NODE_ID")
  else
    replacement_nodes=("${SERVING_NODE_IDS[@]}")
    [ "$port" = "$PORT" ] || field=master_port
  fi
  if [ -n "$host" ]; then
    meta=$(container_ownership_inspect_remote "$host" "$CONTAINER") || return 1
  else
    meta=$(container_ownership_inspect_local "$CONTAINER") || return 1
  fi
  id=$(python3 -m scripts.launch_review replacement-owner "$PULSAR_MODEL_LIBRARY_DIR" "$CONF_NAME" \
    "$CLUSTER_TOPOLOGY_ID" "$port" "$field" "${replacement_nodes[@]}" <<<"$meta" 2>/dev/null) || return 1
  [[ $id =~ ^[0-9a-f]{64}$ ]] && [ "$(container_state_exact "$id" "$host")" = running ]
}

check_reviewed_replacement_ports() {
  local host="$1" port rc
  shift
  for port in "$@"; do
    rc=0
    port_free "$port" ${host:+"$host"} || rc=$?
    [ "$rc" != 0 ] || continue
    if [ "$rc" = 1 ] && reviewed_replacement_uses_port "$host" "$port"; then continue; fi
    die "cannot confirm port $port is free before replacement. No service was removed."
  done
}

parse_kv_cache_bytes() {
  local i=0
  while [ $i -lt ${#ENGINE_ARGS[@]} ]; do
    case "${ENGINE_ARGS[$i]//_/-}" in
      --kv-cache-memory-bytes)
        i=$((i + 1))
        echo "${ENGINE_ARGS[$i]}"
        return 0
        ;;
      --kv-cache-memory-bytes=*)
        echo "${ENGINE_ARGS[$i]#*=}"
        return 0
        ;;
    esac
    i=$((i + 1))
  done
  echo ""
}

parse_max_model_len() {
  local i=0
  while [ $i -lt ${#ENGINE_ARGS[@]} ]; do
    case "${ENGINE_ARGS[$i]//_/-}" in
      --max-model-len)
        i=$((i + 1))
        echo "${ENGINE_ARGS[$i]}"
        return 0
        ;;
      --max-model-len=*)
        echo "${ENGINE_ARGS[$i]#*=}"
        return 0
        ;;
    esac
    i=$((i + 1))
  done
  echo ""
}

bytes_to_gib() {
  awk -v b="${1:-0}" 'BEGIN { printf "%.2f", b / 1073741824 }'
}

# Best-effort directory size in GiB (du -sb or -sk).
dir_size_gib() {
  local p="$1"
  [ -e "$p" ] || { echo 0; return; }
  if du -sb "$p" >/dev/null 2>&1; then
    awk -v b="$(du -sb "$p" 2>/dev/null | awk '{print $1}')" 'BEGIN{printf "%.2f", b/1073741824}'
  else
    awk -v k="$(du -sk "$p" 2>/dev/null | awk '{print $1}')" 'BEGIN{printf "%.2f", k/1048576}'
  fi
}

estimate_weights_gib() {
  # Disk footprint for the loaded profile (WEIGHTS_GIB, else local tree size).
  if [ -n "${WEIGHTS_GIB}" ]; then
    echo "$WEIGHTS_GIB"
    return
  fi
  local kind sz
  kind=$(model_source_kind)
  if [ "$kind" = nfs ]; then
    sz=$(dir_size_gib "$MODEL")
  else
    sz=$(dir_size_gib "$(hf_hub_path)")
  fi
  if awk -v s="$sz" 'BEGIN{exit !(s>0.1)}'; then
    echo "$sz"
  else
    echo "5"
  fi
}

# Unified-memory weight footprint for check-memory (full model GiB).
# Prefer WEIGHTS_RAM_GIB when disk ≠ resident RAM (quantized / MoE).
estimate_weights_ram_gib() {
  if [ -n "${WEIGHTS_RAM_GIB:-}" ]; then
    echo "$WEIGHTS_RAM_GIB"
    return
  fi
  estimate_weights_gib
}

# Freeze a selected estimate into a readonly process value. Child admission
# commands receive it explicitly as one argv item; they never reread its source.
select_memory_estimate() {
  local file="${1:-}" frozen="${2:-}" expected="${3:-}" error_code="${4:-2}" value
  local -a args=(--spec-file "$CONF_PATH"
    --effective-spec-id "${PULSAR_EFFECTIVE_SPEC_ID:-$CONF_NAME}")
  if [ -n "$file" ] && [ -n "$frozen" ]; then
    die "select only one memory estimate input" "$error_code"
  fi
  if [ -n "$file" ]; then args+=(--file "$file")
  elif [ -n "$frozen" ]; then args+=(--frozen-json "$frozen")
  else die "memory estimate ID requires an estimate input" "$error_code"
  fi
  [ -z "${PULSAR_OVERRIDE_FILE:-}" ] || args+=(--override-file "$PULSAR_OVERRIDE_FILE")
  [ -z "$expected" ] || args+=(--estimate-id "$expected")
  value=$(python3 "$REPO_DIR/scripts/memory_estimate.py" "${args[@]}") \
    || die "memory estimate is invalid for the effective spec" "$error_code"
  declare -gr PULSAR_MEMORY_ESTIMATE_JSON="$value"
  export PULSAR_MEMORY_ESTIMATE_JSON
}

estimate_kv_gib() {
  if [ -n "${KV_GIB}" ]; then
    echo "$KV_GIB"
    return
  fi
  local b
  b=$(parse_kv_cache_bytes)
  if [ -n "$b" ]; then
    bytes_to_gib "$b"
    return
  fi
  # No fixed KV — modest default; confs should set KV_GIB when known
  if [ -n "${WEIGHTS_GIB}" ] && awk -v w="$WEIGHTS_GIB" 'BEGIN{exit !(w+0 < 10)}'; then
    echo "2"
  else
    echo "6"
  fi
}

json_escape() {
  python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()[:-1] if False else sys.argv[1]))' "$1" 2>/dev/null \
    || printf '"%s"' "${1//\"/\\\"}"
}

# Extract several fields from one JSON object with a single python3 start.
# Paths are dotted (home.rank). One line per path: scalars as text, null or
# missing as empty, booleans as true/false, objects and arrays as compact
# sorted JSON. Consume with: mapfile -t vals < <(json_fields "$json" a b.c)
json_fields() {
  local json="$1"
  shift
  printf '%s' "$json" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
for path in sys.argv[1:]:
    value = doc
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if value is None:
        print("")
    elif isinstance(value, bool):
        print("true" if value else "false")
    elif isinstance(value, (dict, list)):
        print(json.dumps(value, sort_keys=True, separators=(",", ":")))
    else:
        print(value)
' "$@"
}

# One JSON field (stringified) from a JSON object string.
json_field() {
  json_fields "$1" "$2"
}

# Validate the stable inventory JSON boundary before callers make lifecycle
# decisions from it. Empty, malformed, or structurally incomplete output is an
# observability failure, never an empty-machine state.
inventory_json_is_valid() {
  local payload="${1:-}"
  [ -n "$payload" ] || return 1
  printf '%s' "$payload" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
ok = (
    isinstance(d, dict)
    and d.get("schema_version") == 1
    and isinstance(d.get("services"), list)
    and isinstance(d.get("worker"), dict)
    and isinstance(d.get("nodes"), dict)
    and isinstance(d["nodes"].get("head"), dict)
)
raise SystemExit(0 if ok else 1)
' >/dev/null 2>&1
}

# Validate both check-memory's JSON contract and its three documented statuses.
# This prevents crashes, signals, and malformed helper output from becoming an
# implicit PASS.
memory_preflight_json_is_valid() {
  local payload="${1:-}" rc="${2:-}"
  [ -n "$payload" ] || return 1
  case "$rc" in
    0|1|2) ;;
    *) return 1 ;;
  esac
  printf '%s' "$payload" | RC="$rc" python3 -c '
import json, os, sys
try:
    d = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
expected = {"0": "pass", "1": "fail", "2": "warn"}[os.environ["RC"]]
required = ("result", "mode", "footprint_gib", "need_start_gib", "head_available_gib")
ok = (
    isinstance(d, dict)
    and all(k in d for k in required)
    and d.get("result") == expected
    and d.get("mode") in ("cold-start", "already-loaded")
)
raise SystemExit(0 if ok else 1)
' >/dev/null 2>&1
}

pulsar_api_key() {
  printf '%s' "${VLLM_API_KEY:-${API_KEY:-}}"
}

# Fill a caller-owned argv array with the OpenAI-compatible Authorization
# header when API auth is configured. Keeping the header as two argv elements
# avoids shell re-parsing and command injection.
api_auth_curl_args() {
  local destination="${1:?auth argv destination required}"
  local key
  key=$(pulsar_api_key)
  local -n destination_ref="$destination"
  destination_ref=()
  if [ -n "$key" ]; then
    destination_ref=(-H "Authorization: Bearer $key")
  fi
}

# Serialize argv for an SSH remote command without reinterpreting it locally.
shell_join_q() {
  local out="" arg
  for arg in "$@"; do
    out+="$(printf '%q' "$arg") "
  done
  printf '%s' "${out% }"
}

# Render diagnostic/dry-run argv without disclosing credentials. Execution
# paths must continue to use the original arrays.
shell_join_q_redacted() {
  local out="" arg shown redact_next=0
  for arg in "$@"; do
    shown="$arg"
    if [ "$redact_next" = 1 ]; then
      shown="<redacted>"
      redact_next=0
    else
      case "$arg" in
        --api-key)
          redact_next=1
          ;;
        HF_TOKEN=*|VLLM_API_KEY=*|API_KEY=*)
          shown="${arg%%=*}=<redacted>"
          ;;
      esac
    fi
    out+="$(printf '%q' "$shown") "
  done
  printf '%s' "${out% }"
}

print_shell_command_redacted() {
  shell_join_q_redacted "$@"
  printf '\n'
}

# Injectable docker/ssh for deterministic tests. Production leaves these default.
PULSAR_DOCKER="${PULSAR_DOCKER:-docker}"
PULSAR_SSH="${PULSAR_SSH:-ssh}"

# ADR 0006: the model library is the only weight-distribution mechanism.
WEIGHT_MODE_FLAG_REMOVED_MESSAGE='--weight-source/--weight-mode were removed (ADR 0006): the model library is the only weight mechanism, so there is no mode to select. Drop the flag. Live NFS serving is retired (ADR 0005).'

refuse_removed_weight_mode_flag() {
  usage_die "$WEIGHT_MODE_FLAG_REMOVED_MESSAGE"
}

# ADR 0008: deprecated public no-ops and aliases fail without fallback with a
# named replacement. Parsers still recognize the token so operators do not
# get a generic "unknown arg".
REMOVED_FORCE_MESSAGE='--force was removed (ADR 0008): status labels never block serving. Drop the flag.'
REMOVED_ALLOW_UNVALIDATED_MESSAGE='--allow-unvalidated was removed (ADR 0008): drop the flag. Lab expected-identity files are not a live product (ADR 0012).'
REMOVED_LIST_VALIDATED_MESSAGE='--validated was removed (ADR 0008): profiles are catalog specs whose review.status is display-only (./pulsar models list). It does not mean ADR 0004 Validated.'
REMOVED_CATALOG_VALIDATED_MESSAGE='--validated was removed (ADR 0008): drop the flag. --reviewed-identity is retired (ADR 0012). It does not mean ADR 0004 Validated.'
REMOVED_ACTIVATE_MESSAGE='activate was removed (ADR 0008): use prepare.'
refuse_removed_force_flag() {
  usage_die "$REMOVED_FORCE_MESSAGE"
}

PULSAR_MODEL_LIBRARY_DIR="${PULSAR_MODEL_LIBRARY_DIR:-${MODEL_LIBRARY_DIR:-$REPO_DIR/.model-library}}"
# shellcheck disable=SC2034  # consumed by model-library.sh and check-weights.sh
PULSAR_HOT_ROOT_EXPLICIT=0
[ -z "${PULSAR_HOT_ROOT+x}" ] || PULSAR_HOT_ROOT_EXPLICIT=1
PULSAR_HOT_ROOT="${PULSAR_HOT_ROOT:-$HOME/.cache/pulsar-inference-stack/views}"
PULSAR_SSH_CONNECT_TIMEOUT="${PULSAR_SSH_CONNECT_TIMEOUT:-8}"
# Make per-call transport explicit, including when the operator normally
# shares connections. Discovery and every rsync hop use this fresh policy.
PULSAR_SSH_FRESH=(-o ControlMaster=no -o ControlPath=none -o ControlPersist=no)
PULSAR_SSH_BASE=(
  -o BatchMode=yes
  -o "ConnectTimeout=${PULSAR_SSH_CONNECT_TIMEOUT}"
  -o ConnectionAttempts=1
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=2
)
PULSAR_SSH_OPTS=("${PULSAR_SSH_BASE[@]}")
PULSAR_SSH_BASE+=(-o ForwardAgent=no)
PULSAR_SSH_FRESH_OPTS=("${PULSAR_SSH_FRESH[@]}" "${PULSAR_SSH_BASE[@]}")
PULSAR_TOPOLOGY_SSH_CONFIGURED=0

# Called by load_cluster_topology after schema/config validation. Schema 1 keeps
# the existing OpenSSH trust path; enrolled schema 2 pins aliases to exact
# control endpoints and keys for every shared SSH caller.
_pulsar_configure_topology_ssh() {
  [ "${CLUSTER_TOPOLOGY_SSH_TRUSTED:-0}" = 1 ] || return 0
  [ "$PULSAR_TOPOLOGY_SSH_CONFIGURED" = 0 ] || return 0
  PULSAR_SSH_BASE+=(
    -F "$CLUSTER_SSH_CONFIG_FILE"
    -o AddressFamily=inet
    -o CanonicalizeHostname=no
    -o CheckHostIP=no
    -o ProxyCommand=none
    -o ProxyJump=none
    -o StrictHostKeyChecking=yes
    -o UpdateHostKeys=no
    -o VerifyHostKeyDNS=no
  )
  PULSAR_SSH_FRESH_OPTS=("${PULSAR_SSH_FRESH[@]}" "${PULSAR_SSH_BASE[@]}")
  # The transfer adapter requires enrollment before it constructs a route.
  PULSAR_SSH_OPTS=("${PULSAR_SSH_FRESH_OPTS[@]}")
  PULSAR_TOPOLOGY_SSH_CONFIGURED=1
}

# Build the remote-shell command consumed by rsync from the same injectable
# SSH binary and confirmed-topology options used by direct SSH callers.
pulsar_rsync_remote_shell() {
  shell_join_q "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}"
}

# Probe a known control address with its saved alias for identity and host keys.
# Command-line options take precedence over aliases that may resolve elsewhere.
# ssh_refused_host_key FILE: whether OpenSSH's messages in FILE say the machine
# answered with a host key that SSH on this machine does not trust.
ssh_refused_host_key() {
  grep -qE 'Host key verification failed|host key is known|REMOTE HOST IDENTIFICATION HAS CHANGED' \
    "$1" 2>/dev/null
}

ssh_control_endpoint() {
  local host="$1" control="$2"; shift 2
  "$PULSAR_SSH" -o "HostName=$control" -o "HostKeyAlias=$host" \
    -o StrictHostKeyChecking=yes -o UpdateHostKeys=no \
    -o CanonicalizeHostname=no -o ProxyCommand=none -o ProxyJump=none \
    "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" "$@"
}

# Only a confirmed management endpoint can reuse a connection. Keep this
# argument order in sync with scripts/ssh_control.py:management_argv.
ssh_management_command() {
  local host="${1:?management host required}" binary="${2:-$PULSAR_SSH}" control="${3:-}" rank socket
  local -a options=() policy=("${PULSAR_SSH_FRESH[@]}")
  if [ -n "$control" ]; then
    options+=(-o "HostName=$control" -o "HostKeyAlias=$host" -o StrictHostKeyChecking=yes
      -o UpdateHostKeys=no -o CanonicalizeHostname=no -o ProxyCommand=none -o ProxyJump=none)
  fi
  options+=("${PULSAR_SSH_BASE[@]}")
  if [ "$PULSAR_TOPOLOGY_SSH_CONFIGURED" = 1 ] && [ "$CLUSTER_TOPOLOGY_SSH_TRUSTED" = 1 ]; then
    options+=(-o ClearAllForwardings=yes -o ForwardX11=no)
    if [[ ${PULSAR_SSH_REUSE:-1} == 1 && ( $binary == ssh || $binary == /usr/bin/ssh || $binary == /bin/ssh ) ]]; then
      for ((rank=1; rank<CLUSTER_TOPOLOGY_COUNT; rank++)); do
        [ "${CLUSTER_NODE_SSH_HOSTS[$rank]}" = "$host" ] || continue
        [[ -z $control || $control == "${CLUSTER_NODE_CONTROL_IPS[$rank]}" ]] || break
        socket=$(python3 "$REPO_DIR/scripts/ssh_control.py" "$CLUSTER_TOPOLOGY_ID" \
          "$CLUSTER_TOPOLOGY_FILE" "$CLUSTER_SSH_CONFIG_FILE" "${CLUSTER_NODE_CONTROL_IPS[$rank]}" \
          "$binary" "${options[@]}" -- "$host" </dev/null) || return $?
        if [ -n "$socket" ]; then
          policy=(-o ControlMaster=auto -o ControlPersist=60s -o "ControlPath=$socket")
        fi
        break
      done
    fi
  fi
  SSH_NODE_COMMAND=("$binary" "${policy[@]}" "${options[@]}" -- "$host")
}

# Direct calls preserve the caller's stdin, redirections and exit status.
ssh_management() {
  local host="$1"; shift
  local -a SSH_NODE_COMMAND=()
  ssh_management_command "$host" || return $?
  "${SSH_NODE_COMMAND[@]}" "$@"
}

ssh_node_command() {
  local rank="${1:?rank required}"
  [ "$rank" -gt 0 ] 2>/dev/null || die "ssh_node requires a remote rank (>0)"
  require_cluster_nodes "$((rank + 1))" \
    || die "rank $rank is not present in the confirmed topology"
  local host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
  ssh_management_command "$host"
}

# Standard input stays with the caller. OpenSSH would read it, and a caller
# that still needs those bytes loses them. PULSAR_SSH_NODE_STDIN=1 sends it.
ssh_node() {
  local rank="${1:?rank required}"; shift
  local -a SSH_NODE_COMMAND=()
  ssh_node_command "$rank" || return $?
  if [ -n "${PULSAR_SSH_NODE_STDIN:-}" ]; then
    "${SSH_NODE_COMMAND[@]}" "$@"
  else
    "${SSH_NODE_COMMAND[@]}" "$@" </dev/null
  fi
}

# Resolve a physical target for a one-node profile. The selector is intentionally
# stable across topology reordering: callers should pass a topology node_id (the
# wizard does), although an exact hostname, SSH endpoint, control IP, or role key
# is also accepted for operator convenience. An empty selector preserves the
# historical local-node behavior.
#
# Sets:
#   SINGLE_NODE_INDEX       zero-based topology position
#   SINGLE_NODE_KEY         head|worker|rank-N inventory key
#   SINGLE_NODE_ID          stable topology node_id (may be empty standalone)
#   SINGLE_NODE_HOSTNAME    human-facing hostname
#   SINGLE_NODE_SSH_HOST    local or BatchMode SSH endpoint
#   SINGLE_NODE_CONTROL_IP  API/control address when known
#   SINGLE_NODE_REMOTE      0 local, 1 remote
#   SINGLE_NODE_TOPOLOGY_ID confirmed topology identity when known
single_node_key_for_index() {
  local index="${1:?node index required}"
  case "$index" in
    0) printf 'head\n' ;;
    1) printf 'worker\n' ;;
    *[!0-9]*|"") return 1 ;;
    *) printf 'rank-%s\n' "$index" ;;
  esac
}

single_node_index_for_key() {
  local key="${1:?node key required}" index
  case "$key" in
    head) printf '0\n' ;;
    worker) printf '1\n' ;;
    rank-*)
      index="${key#rank-}"
      [[ "$index" =~ ^[0-9]+$ ]] || return 1
      printf '%s\n' "$index"
      ;;
    *) return 1 ;;
  esac
}

# resolve_serving_placement NODE LIST [defer-fabric] — SERVING_NODE_INDEXES and
# SERVING_NODE_IDS for a one-node spec on NODE or a multi-node spec on LIST
# (--placement-nodes; the default order without it). Named nodes must be cabled
# as the spec needs (require_profile_topology); with defer-fabric that check is
# left to the caller, which reports it as one of its own checks (Start).
resolve_serving_placement() {
  local single="${1:-}" selection="${2:-}" defer="${3:-}" selector index seen="" slot
  local -a selectors=()
  require_cluster_nodes "$NODES" >/dev/null || return 1
  SERVING_NODE_INDEXES=() SERVING_NODE_IDS=()
  if [ "$NODES" = 1 ]; then
    [ -z "$selection" ] || usage_die "--placement-nodes is only valid for multi-node specs; use --node"
    resolve_single_node_placement "$single" || return 1
    SERVING_NODE_INDEXES=("$SINGLE_NODE_INDEX")
  else
    [ -z "$single" ] || usage_die "--node is only valid for one-node specs"
    if [ -z "$selection" ]; then
      for ((slot=0;slot<NODES;slot++)); do SERVING_NODE_INDEXES+=("$slot"); done
    else
      case "$selection" in ,*|*,|*,,*) usage_die "--placement-nodes requires an ordered comma-separated node list" ;; esac
      IFS=, read -r -a selectors <<<"$selection"
      [ "${#selectors[@]}" = "$NODES" ] || usage_die "--placement-nodes must select exactly $NODES confirmed nodes"
      for selector in "${selectors[@]}"; do
        index=$(resolve_single_node_placement "$selector" >/dev/null && printf '%s' "$SINGLE_NODE_INDEX") \
          || usage_die "placement node '$selector' does not select exactly one confirmed node"
        case " $seen " in *" $index "*) usage_die "--placement-nodes contains a duplicate physical node" ;; esac
        seen+=" $index"
        SERVING_NODE_INDEXES+=("$index")
      done
    fi
  fi
  for index in "${SERVING_NODE_INDEXES[@]}"; do SERVING_NODE_IDS+=("${CLUSTER_NODE_IDS[$index]}"); done
  if [ "${SERVING_ENGINE:-}" = flare ]; then
    for ((slot=0;slot<NODES;slot++)); do
      [ "${SERVING_NODE_INDEXES[$slot]}" = "$slot" ] ||
        usage_die "Flare requires all four nodes in the saved ring order. Select the original order."
    done
    python3 -c '
import sys
from release_spec import serving
from scripts.flare_plan import checked_placement
try:
    checked_placement(serving.load_json(sys.argv[1]), sys.argv[3:], sys.argv[2])
except (OSError, ValueError) as exc:
    raise SystemExit(str(exc)) from exc
' "$CLUSTER_TOPOLOGY_FILE" "$CLUSTER_TOPOLOGY_ID" "${SERVING_NODE_IDS[@]}" || return 1
  fi
  if [ -n "$selection" ] && [ "$NODES" -gt 1 ] && [ "$defer" != defer-fabric ]; then
    require_profile_topology "$NODES" "$TOPOLOGY_CLASS" "$MIN_RAILS_PER_PAIR" || return 1
  fi
}

resolve_single_node_placement() {
  local selector="${1:-}" index=-1 rank local_host
  load_cluster_topology || return 1

  if [ "$CLUSTER_TOPOLOGY_COUNT" -le 0 ]; then
    case "$selector" in
      ""|local|this-node|head) ;;
      *)
        warn "node '$selector' is not present: no confirmed topology is loaded"
        return 1
        ;;
    esac
    local_host=$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo localhost)
    SINGLE_NODE_INDEX=0
    SINGLE_NODE_KEY=head
    SINGLE_NODE_ID=""
    SINGLE_NODE_HOSTNAME="$local_host"
    SINGLE_NODE_SSH_HOST=local
    SINGLE_NODE_CONTROL_IP=127.0.0.1
    SINGLE_NODE_REMOTE=0
    SINGLE_NODE_TOPOLOGY_ID=""
    return 0
  fi

  case "$selector" in
    ""|local|this-node|head)
      index=0
      ;;
    *)
      for ((rank = 0; rank < CLUSTER_TOPOLOGY_COUNT; rank++)); do
        if [ "$selector" = "${CLUSTER_NODE_IDS[$rank]:-}" ] \
            || [ "$selector" = "${CLUSTER_NODE_HOSTNAMES[$rank]:-}" ] \
            || [ "$selector" = "${CLUSTER_NODE_SSH_HOSTS[$rank]:-}" ] \
            || [ "$selector" = "${CLUSTER_NODE_CONTROL_IPS[$rank]:-}" ] \
            || [ "$selector" = "$(single_node_key_for_index "$rank")" ]; then
          { [ "$index" -eq -1 ] || [ "$index" -eq "$rank" ]; } || {
            warn "node selector '$selector' is ambiguous in the confirmed topology"
            return 1
          }
          index="$rank"
        fi
      done
      if [[ "$selector" =~ ^[0-9]+$ ]] \
          && [ "${#selector}" -le "${#CLUSTER_TOPOLOGY_COUNT}" ] \
          && [ "$selector" -lt "$CLUSTER_TOPOLOGY_COUNT" ]; then
        { [ "$index" -eq -1 ] || [ "$index" -eq "$selector" ]; } || {
          warn "node selector '$selector' is ambiguous in the confirmed topology"
          return 1
        }
        index="$selector"
      fi
      ;;
  esac

  if [ "$index" -lt 0 ] || [ "$index" -ge "$CLUSTER_TOPOLOGY_COUNT" ]; then
    warn "node '$selector' is not present in the confirmed topology"
    return 1
  fi

  SINGLE_NODE_INDEX="$index"
  SINGLE_NODE_KEY=$(single_node_key_for_index "$index") || return 1
  SINGLE_NODE_ID="${CLUSTER_NODE_IDS[$index]:-}"
  SINGLE_NODE_HOSTNAME="${CLUSTER_NODE_HOSTNAMES[$index]:-${CLUSTER_NODE_SSH_HOSTS[$index]:-unknown}}"
  SINGLE_NODE_SSH_HOST="${CLUSTER_NODE_SSH_HOSTS[$index]:-}"
  SINGLE_NODE_CONTROL_IP="${CLUSTER_NODE_CONTROL_IPS[$index]:-}"
  SINGLE_NODE_TOPOLOGY_ID="${CLUSTER_TOPOLOGY_ID:-}"
  if [ "$index" -eq 0 ]; then
    SINGLE_NODE_REMOTE=0
    [ -n "$SINGLE_NODE_SSH_HOST" ] || SINGLE_NODE_SSH_HOST=local
    [ -n "$SINGLE_NODE_CONTROL_IP" ] || SINGLE_NODE_CONTROL_IP=127.0.0.1
  else
    SINGLE_NODE_REMOTE=1
    [ -n "$SINGLE_NODE_ID" ] || {
      warn "$(human_node_name "$index") has no stable node_id"
      return 1
    }
    [ -n "$SINGLE_NODE_SSH_HOST" ] \
      && [ "$SINGLE_NODE_SSH_HOST" != local ] || {
      warn "$(human_node_name "$index") has no remote SSH endpoint"
      return 1
    }
  fi
}

single_node_display() {
  local suffix=""
  [ "${SINGLE_NODE_REMOTE:-0}" = 0 ] && suffix=" (this node)"
  printf '%s%s\n' "${SINGLE_NODE_HOSTNAME:-unknown}" "$suffix"
}

# url_host HOST — HOST as a URL authority: an IPv6 literal gets brackets.
url_host() {
  local host="${1:?host required}"
  if [[ "$host" == *:* ]] && [[ "$host" != \[*\] ]]; then
    host="[$host]"
  fi
  printf '%s\n' "$host"
}

single_node_api_host() {
  local host="${SINGLE_NODE_CONTROL_IP:-}"
  [ -n "$host" ] || host="${SINGLE_NODE_SSH_HOST:-127.0.0.1}"
  url_host "${host#*@}"
}

single_node_api_base_url() {
  local port="${1:?port required}"
  if [ "${SINGLE_NODE_REMOTE:-0}" = 0 ]; then
    printf 'http://127.0.0.1:%s\n' "$port"
  else
    printf 'http://%s:%s\n' "$(single_node_api_host)" "$port"
  fi
}

PULSAR_MANAGED_LABEL="io.pulsar.gb10.managed"
PULSAR_CONF_LABEL="io.pulsar.gb10.conf"
PULSAR_RANK_LABEL="io.pulsar.gb10.rank"
PULSAR_WORLD_SIZE_LABEL="io.pulsar.gb10.world-size"
PULSAR_TOPOLOGY_LABEL="io.pulsar.gb10.topology"
PULSAR_NODE_ID_LABEL="io.pulsar.gb10.node-id"
PULSAR_WEIGHT_SOURCE_LABEL="io.pulsar.gb10.weight-source"
PULSAR_WEIGHT_OWNER_LABEL="io.pulsar.gb10.weight-owner"
PULSAR_WEIGHT_CONFIG_LABEL="io.pulsar.gb10.weight-config"
PULSAR_MODEL_REVISION_LABEL="io.pulsar.gb10.model-revision"
PULSAR_MODEL_SEAL_LABEL="io.pulsar.gb10.model-seal"
PULSAR_VALIDATION_BUNDLE_LABEL="io.pulsar.gb10.validation-bundle"
PULSAR_MODEL_IDENTITY_STATUS_LABEL="io.pulsar.gb10.model-identity-status"
PULSAR_LAUNCH_CONTRACT_LABEL="io.pulsar.gb10.launch-contract"
PULSAR_SPEC_DECODE_LABEL="io.pulsar.gb10.spec-decode"




# Print find-hot JSON for the selected rank. Return 0 on success, 255 when
# that rank is SSH-unreachable, 2 when a found view fails verification, and
# 1 when no ready instance is present. Requires load_conf plus confirmed
# topology (or a resolved one-node topology id).
library_hot_info_for_profile() {
  local profile="${1:?spec required}"
  local -a args=(info "$profile" --json --for-launch --spec-file "$CONF_PATH")
  [ "${PULSAR_OBSERVE_FULL:-0}" != 1 ] || args+=(--full)
  [ -z "${PULSAR_OBSERVE_VERIFICATION_JOBS:-}" ] || args+=(--verification-jobs "$PULSAR_OBSERVE_VERIFICATION_JOBS")
  if [ "${NODES:-1}" = 1 ] && [ -n "${SINGLE_NODE_ID:-}" ]; then
    args+=(--node "$SINGLE_NODE_ID")
  elif [ -n "${PLACEMENT_NODES:-}" ]; then
    args+=(--placement-nodes "$PLACEMENT_NODES")
  fi
  "$REPO_DIR/scripts/model-library.sh" "${args[@]}"
}

resolve_library_hot_for_profile() {
  local profile="${1:?spec required}" info output rc=0
  info=$(library_hot_info_for_profile "$profile") || rc=$?
  [ "$rc" = 0 ] || die "model files cannot be verified on every serving rank (exit=$rc)" "$rc"
  output=$(printf '%s' "$info" | python3 "$REPO_DIR/scripts/runtime_binding.py" prepared-shell \
    --spec "$CONF_PATH" --topology-id "${CLUSTER_TOPOLOGY_ID:-${SINGLE_NODE_TOPOLOGY_ID:-}}") \
    || die "prepared model records do not match the selected spec"
  eval "$output"
  PULSAR_PREPARED_SET_JSON="$info"
}

json_encode_strings() {
  python3 -c 'import json,sys; print(json.dumps(sys.argv[3:], ensure_ascii=False))' _ -- "$@"
}

# Flags probe-node.py needs so remote stdin runs do not import this repo.
append_probe_node_platform_args() {
  local -n _pulsar_probe_args="$1"
  local arch
  _pulsar_probe_args+=(--expected-gpu "$PULSAR_GPU_NAME")
  _pulsar_probe_args+=(--min-active-rdma "$PULSAR_RDMA_MIN_ACTIVE_LINKS")
  # shellcheck disable=SC2086 # architectures are safe identifier tokens
  for arch in $PULSAR_ARCHITECTURES; do
    [ -n "$arch" ] || continue
    _pulsar_probe_args+=(--expected-arch "$arch")
  done
}

# probe_node_remote_python_command HOST [PROBE_FLAG...]: extra flags such as
# --prerequisites-only follow the platform flags.
probe_node_remote_python_command() {
  local ssh_host="${1:?ssh host required}"
  shift
  local -a flags=()
  local flag
  append_probe_node_platform_args flags
  printf 'python3 - --ssh-host %q' "$ssh_host"
  for flag in "${flags[@]}" "$@"; do
    printf ' %q' "$flag"
  done
  printf '\n'
}

# Run probe-node.py on a confirmed rank. Rank 0 is local; other ranks receive
# the probe over SSH stdin so the remote host does not need a repo checkout.
# probe_node_json_for_rank RANK [--prerequisites-only]: only doctor and guided setup ask for
# the prerequisites, a separate answer that never decides membership.
probe_node_json_for_rank() {
  local rank="${1:?rank required}"
  shift
  local host
  local -a flags=()
  append_probe_node_platform_args flags
  if [ "$rank" = 0 ]; then
    python3 "$REPO_DIR/scripts/probe-node.py" --local --ssh-host local \
      "${flags[@]}" "$@"
    return
  fi
  require_cluster_nodes "$((rank + 1))" \
    || die "rank $rank is not present in the confirmed topology"
  host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
  ssh_management "$host" \
    "$(probe_node_remote_python_command "$host" "$@")" \
    <"$REPO_DIR/scripts/probe-node.py"
}

# Load docker run argv from a validated launch plan into a caller array.
# Secrets are applied from the current environment, not from the plan file.
load_docker_argv_from_plan() {
  local plan_file="${1:?plan file required}"
  local rank="${2:?rank required}"
  local dest="${3:?destination array name required}"
  local detach="${4:-0}"
  local json
  local -a argv_flags=(docker-argv "$plan_file" --rank "$rank")
  [ "$detach" = 1 ] && argv_flags+=(--detach)
  [ "${5:-0}" = 1 ] && argv_flags+=(--preview)
  json=$(python3 "$REPO_DIR/scripts/launch_plan.py" "${argv_flags[@]}") \
    || die "launch-plan: docker argv failed for rank $rank"
  local -n dest_ref="$dest"
  dest_ref=()
  while IFS= read -r -d '' line; do
    dest_ref+=("$line")
  done < <(printf '%s' "$json" | python3 -c \
    'import json,sys; sys.stdout.write("".join(x+"\0" for x in json.load(sys.stdin)))')
  [ "${#dest_ref[@]}" -gt 0 ] || die "launch-plan: empty docker argv for rank $rank"
}

# Build a validated launch-plan JSON file from the currently loaded profile,
# confirmed topology, and resolved model-library instance. Not a permit.
write_launch_plan_file() {
  local dest="${1:?destination required}" action="${2:-start}" ranks_json index
  [ -n "${CONF_PATH:-}" ] || die "launch plan requires a selected spec"
  [ -n "${CLUSTER_TOPOLOGY_ID:-}" ] || die "launch plan requires confirmed topology"
  [ -z "${VLLM_EXTRA_ARGS:-}" ] && [ -z "${EXTRA_ENV:-}" ] \
    || die "use an explicit --override-file for execution changes"
  ranks_json=$(
    if [ "$NODES" -eq 1 ]; then
      python3 -c 'import json,sys; print(json.dumps([{
        "rank": 0,
        "node_id": sys.argv[1],
        "hostname": sys.argv[2],
        "ssh_host": sys.argv[3],
        "control_ip": sys.argv[4],
        "control_if": sys.argv[5],
        "hcas": sys.argv[6],
      }]))' \
        "${SINGLE_NODE_ID:-${SINGLE_NODE_HOSTNAME:-standalone}}" \
        "${SINGLE_NODE_HOSTNAME:-localhost}" \
        "${SINGLE_NODE_SSH_HOST:-local}" \
        "${SINGLE_NODE_CONTROL_IP:-127.0.0.1}" \
        "${CLUSTER_NODE_CONTROL_IFS[${SINGLE_NODE_INDEX:-0}]:-lan0}" \
        "${CLUSTER_PROFILE_HCAS[${SINGLE_NODE_INDEX:-0}]:-}"
    else
      for ((rank = 0; rank < NODES; rank++)); do
        index="${SERVING_NODE_INDEXES[$rank]:-$rank}"
        printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
          "$rank" \
          "${CLUSTER_NODE_IDS[$index]}" \
          "${CLUSTER_NODE_HOSTNAMES[$index]}" \
          "${CLUSTER_NODE_SSH_HOSTS[$index]}" \
          "${CLUSTER_NODE_CONTROL_IPS[$index]}" \
          "${CLUSTER_NODE_CONTROL_IFS[$index]}" \
          "${CLUSTER_PROFILE_HCAS[$index]}"
      done | python3 -c '
import json,sys
ranks=[]
for line in sys.stdin:
    rank, node_id, hostname, ssh_host, ip, iface, hcas = line.rstrip("\n").split("\t")
    ranks.append({
        "rank": int(rank),
        "node_id": node_id,
        "hostname": hostname,
        "ssh_host": ssh_host,
        "control_ip": ip,
        "control_if": iface,
        "hcas": hcas,
    })
print(json.dumps(ranks))
'
    fi
  )
  # The verified model records travel on file descriptor 3 through a pipe:
  # with per-file verification they exceed what Linux accepts in one
  # environment entry (128 KiB). Standard input carries the program.
  printf '%s' "$PULSAR_PREPARED_SET_JSON" |
  PULSAR_PLAN_ACTION="$action" PULSAR_PLAN_RANKS_JSON="$ranks_json" \
  CONF_PATH="$CONF_PATH" CONF_NAME="$CONF_NAME" PORT="$PORT" SERVED_NAME="$SERVED_NAME" \
  CLUSTER_TOPOLOGY_ID="$CLUSTER_TOPOLOGY_ID" \
  MASTER_PORT="${FLARE_RENDEZVOUS_PORT:-${MASTER_PORT:-29500}}" PULSAR_FLARE_DIR="${PULSAR_FLARE_DIR:-}" \
  python3 - "$dest" 3<&0 <<'PYCODE'
import json, os, pathlib, sys
from release_spec.serving import load_spec, load_json, apply_overrides
from scripts.container_runtime import build_plan, launch_binding
try:
    with os.fdopen(3, encoding='utf-8') as stream:
        prepared=json.load(stream)
except (OSError, ValueError) as exc:
    raise SystemExit(f'verified model records could not be read for the launch plan: {exc}')
spec=load_spec(os.environ['CONF_PATH'])
selected_document=spec
selected=spec['spec_id']
if selected != os.environ['CONF_NAME']:
    raise SystemExit('selected spec changed before launch')
override=os.environ.get('PULSAR_OVERRIDE_FILE')
settings=os.environ.get('_PULSAR_SETTINGS_JSON')
if settings:
    from release_spec.launch_settings import resolve
    spec,_=resolve(spec,json.loads(settings))
elif override:
    spec=apply_overrides(spec,load_json(override))
expected=os.environ.get('PULSAR_EFFECTIVE_SPEC_ID')
if expected and expected != spec['spec_id']:
    raise SystemExit('effective recipe changed after selection; review the override again')
facts=dict(lifecycle_action=os.environ['PULSAR_PLAN_ACTION'],port=int(os.environ['PORT']),
           master_port=int(os.environ.get('MASTER_PORT') or '29500'),served_name=os.environ['SERVED_NAME'],
           topology_id=os.environ['CLUSTER_TOPOLOGY_ID'],ranks=json.loads(os.environ['PULSAR_PLAN_RANKS_JSON']))
if settings:
    from scripts.launch_review import reviewed_environment
    reviewed_environment(selected_document, facts['topology_id'], [r['node_id'] for r in facts['ranks']],
                         facts['port'], facts['served_name'], facts['master_port'])
if 'engine' in spec['recipe'] and os.environ.get('PULSAR_FLARE_DIR'):
    facts['flare_dir']=os.environ['PULSAR_FLARE_DIR']
if os.environ.get('PULSAR_MEMORY_ESTIMATE_JSON'):
    from release_spec.memory_estimate import parse, validate_frozen
    facts['memory_estimate']=validate_frozen(parse(os.environ['PULSAR_MEMORY_ESTIMATE_JSON'].encode()),spec)
plan=build_plan(spec,selected,facts,launch_binding(selected_document,prepared,facts['topology_id']),
               selected_spec=selected_document)
if plan.get('mode_review_sha256') != os.environ.get('_PULSAR_MODE_REVIEW'):
    raise SystemExit('speculative decoding review changed. Repeat the launch review.')
pathlib.Path(sys.argv[1]).write_text(json.dumps(plan,sort_keys=True,indent=2)+'\n')
result_path=os.environ.get('PULSAR_LAUNCH_RESULT_FILE')
if result_path:
    result=dict(service_id=plan['service_id'],
        selected_spec_id=selected,spec_id=plan['spec_id'],matches_selected_spec=plan['matches_selected_spec'],
        effective_spec=plan['spec'],lifecycle_action=plan['lifecycle_action'])
    if 'engine' in plan['spec']['recipe']:
        result['api_port']=plan['port']
    if 'mode_review_sha256' in plan:
        result['mode_review_sha256']=plan['mode_review_sha256']
    if 'memory_estimate' in plan:
        result['memory_estimate_id']=plan['memory_estimate']['estimate_id']
    pathlib.Path(result_path).write_text(json.dumps(result))
PYCODE
}

persist_launch_plan_file() {
  python3 "$REPO_DIR/scripts/service_state.py" save --state-root "$PULSAR_MODEL_LIBRARY_DIR" --plan "$1"
}

# launch_plan_service_id PLAN_FILE — the service ID a launch plan names, or
# nothing when the plan cannot be read.
launch_plan_service_id() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["service_id"])' "$1" 2>/dev/null || true
}

retire_stopped_service_indexes() {
  local target="${1:?stopped spec or --all required}" selector="${2:-}" node
  local -a args=(retire --state-root "$PULSAR_MODEL_LIBRARY_DIR" --topology-id "$CLUSTER_TOPOLOGY_ID")
  [ "$target" = --all ] || args+=(--selected-spec-id "$target")
  if [ -n "$selector" ]; then
    resolve_single_node_placement "$selector" || return 1
    args+=(--node-id "$SINGLE_NODE_ID")
  else
    for node in "${CLUSTER_NODE_IDS[@]}"; do args+=(--node-id "$node"); done
  fi
  python3 "$REPO_DIR/scripts/service_state.py" "${args[@]}" >/dev/null
}

runtime_context_for_rank() {
  local index="${1:?physical rank required}"
  if [ "$index" = 0 ]; then
    python3 "$REPO_DIR/scripts/runtime-context.py"
  else
    PULSAR_SSH_NODE_STDIN=1 ssh_node "$index" python3 - <"$REPO_DIR/scripts/runtime-context.py"
  fi
}


# Keep a menu interruption distinct from a failed prerequisite. In
# particular, an interrupted SSH check must not start enrollment.
# Without an error message the read is optional unless interrupted.
topology_review_failure() {
  if [[ $1 = 130 && ( ${PULSAR_MENU_PARENT:-} = Home || ${PULSAR_MENU_PARENT:-} = "Home › "* ) ]]; then
    exit 130
  fi
  [ "$#" = 1 ] || die "$2"
}

# require_topology_rewrite_idle MANIFEST [UNANSWERED_NODE_ID...]
# Every node of MANIFEST must answer a Docker query and run no Pulsar
# service. The only exception is a node named after MANIFEST: a confirmed
# node that did not answer discovery, which `topology configure
# --remove-missing` leaves out. It is still asked; it may fail to answer, but
# if it answers now the rewrite is refused, so a node that answers is never
# left out without being checked by discovery again.
require_topology_rewrite_idle() {
  local manifest="${1:?topology manifest required}"
  shift
  local -a unanswered=("$@")
  local rows kind rank node_id hostname ssh_host control_ip control_if hcas rdma_ifs
  local running remote_query skip item identity answered_id count=0 expected=""
  local identity_error identity_rc reason

  rows=$(python3 "$REPO_DIR/scripts/topology_manifest.py" rows "$manifest") || {
    [ "$?" != 130 ] || return 130
    warn "cannot validate topology membership before rewrite: $manifest"
    return 1
  }
  while IFS=$'\t' read -r -u 3 kind rank node_id hostname ssh_host \
      control_ip control_if hcas rdma_ifs; do
    if [ "$kind" = META ]; then
      expected=$rank
      continue
    fi
    [ "$kind" = NODE ] || continue
    if [ "$rank" != "$count" ]; then
      warn "cannot confirm the machine order before saving"
      return 1
    fi
    count=$((count + 1))
    running=""
    skip=0
    for item in "${unanswered[@]}"; do
      [ "$item" != "$node_id" ] || skip=1
    done
    if [ "$skip" = 1 ] && [ "$rank" != 0 ]; then
      # Ask who answers at its saved address. No answer: it is left out.
      # The same machine ID: it answers now, so it is not left out. Another
      # machine (a reinstall, which Pulsar sees as a new node): that machine
      # is checked for running services like any node.
      # A machine that answers but cannot be identified is not left out: Pulsar
      # could not ask it whether a service runs there.
      identity_error=$(mktemp) || return 1
      if identity=$(ssh_control_endpoint "$ssh_host" "$control_ip" \
          "python3 - --ssh-host $(printf '%q' "$ssh_host") --identity-only" \
          <"$REPO_DIR/scripts/probe-node.py" 2>"$identity_error"); then
        rm -f -- "$identity_error"
        answered_id=$(printf '%s' "$identity" \
          | python3 -c 'import json,sys; print(json.load(sys.stdin)["node_id"])' 2>/dev/null) || answered_id=""
        if [ -z "$answered_id" ] || [ "$answered_id" = "$node_id" ]; then
          warn "$hostname answers now; run discovery again before leaving it out of membership"
          return 1
        fi
      else
        identity_rc=$?
        reason=""
        if [ "$identity_rc" = 130 ]; then
          rm -f -- "$identity_error"
          return 130
        elif [ "$identity_rc" != 255 ]; then
          reason="its identity check failed there (exit $identity_rc)"
        elif ssh_refused_host_key "$identity_error"; then
          reason="SSH on this machine does not trust its host key"
        elif grep -qE 'Permission denied \([^)]*\)' "$identity_error" 2>/dev/null; then
          # The server's refusal names the methods it accepts; a local failure
          # (an unreadable key, a blocked socket) prints the words without them.
          reason="it refused SSH access from this machine"
        fi
        rm -f -- "$identity_error"
        if [ -n "$reason" ]; then
          warn "$hostname answers, but $reason, so Pulsar cannot check it for running services; fix SSH access to it or run discovery again before leaving it out of membership"
          return 1
        fi
        continue
      fi
    fi
    if [ "$rank" = 0 ]; then
      running=$("$PULSAR_DOCKER" ps -q \
          --filter "label=${PULSAR_MANAGED_LABEL}=true" 2>/dev/null) || {
        [ "$?" != 130 ] || return 130
        warn "cannot query rank 0 Docker before topology rewrite"
        return 1
      }
    else
      printf -v remote_query 'docker ps -q --filter %q' \
        "label=${PULSAR_MANAGED_LABEL}=true"
      running=$(ssh_control_endpoint "$ssh_host" "$control_ip" \
          "$remote_query" </dev/null 2>/dev/null) || {
        [ "$?" != 130 ] || return 130
        warn "cannot query rank $rank Docker on $ssh_host before topology rewrite"
        return 1
      }
    fi
    if [ -n "$running" ]; then
      warn "rank $rank ($hostname) has running stack-managed containers"
      return 1
    fi
  done 3<<<"$rows" </dev/null
  if [[ $count = 0 || $count != "$expected" ]]; then
    warn "cannot check every machine before saving"
    return 1
  fi
}

# Inspect / list probe codes (not remove codes):
#   0 = present / success (payload on stdout)
#   1 = operational error (SSH/Docker unreachable or failed)
#   3 = absent (healthy daemon, object not found)
# Remove codes: 0 ok, 1 operational error, 2 ownership refusal.

container_name_for() {
  local name="$1" nodes="${2:-1}"
  if [ "${SERVING_ENGINE:-}" = flare ] && [ "$nodes" = 4 ]; then
    echo "flare-cluster-${name}"
  elif [ "$nodes" -gt 1 ] 2>/dev/null; then
    echo "vllm-cluster-${name}"
  else
    echo "vllm-${name}"
  fi
}

# Expected rank label for a conf on a placement node (head|worker|rank).
expected_rank_for_nodes() {
  local nodes="${1:?}" placement="${2:-head}"
  if [ "$nodes" -gt 1 ] 2>/dev/null; then
    case "$placement" in
      head|0) echo 0 ;;
      worker) echo 1 ;;
      *[!0-9]*|"") die "expected_rank_for_nodes: bad placement $placement" ;;
      *)
        [ "$placement" -lt "$nodes" ] \
          || die "expected_rank_for_nodes: rank $placement outside NODES=$nodes"
        echo "$placement"
        ;;
    esac
  else
    echo single
  fi
}

# Node count of a profile, read from the catalog spec's geometry without
# loading it (a profile is a spec id, ADR 0017 Stage 4). Fails for anything
# else, including a conf name.
profile_nodes_for_conf() {
  local conf="${1:?}"
  [[ "$conf" =~ ^[0-9a-f]{64}$ ]] || return 1
  local path="${PULSAR_RELEASES_ROOT:-$REPO_DIR/releases}/${conf}.json"
  [ -f "$path" ] || return 1
  local nodes
  nodes=$(python3 - "$path" <<'PY'
import json
import sys

try:
    document = json.load(open(sys.argv[1], encoding="utf-8"))
    nodes = int((document["recipe"] if document.get("schema_version") in (2, 3) else document["identity"])["geometry"]["nodes"])
except (OSError, ValueError, KeyError, TypeError):
    raise SystemExit(1)
if nodes < 1:
    raise SystemExit(1)
print(nodes)
PY
  ) || return 1
  printf '%s' "$nodes"
}

# True when conf exists and rank is valid for head, any worker, or a rank.
placement_rank_allowed() {
  local conf="${1:?}" rank="${2:?}" placement="${3:?}"
  local nodes
  nodes=$(profile_nodes_for_conf "$conf") || return 1
  if [ "$nodes" -eq 1 ]; then
    [ "$rank" = single ] || return 1
    placement_index_for_role "$placement" >/dev/null
    return
  fi
  case "$placement" in
    head) [ "$rank" = 0 ] ;;
    worker)
      [[ "$rank" =~ ^[1-9][0-9]*$ ]] \
        && [ "$rank" -lt "$nodes" ]
      ;;
    rank-*)
      local index
      index=$(placement_index_for_role "$placement") || return 1
      [ "$rank" = "$index" ] && [ "$index" -lt "$nodes" ]
      ;;
    *[!0-9]*|"") return 1 ;;
    *)
      [ "$rank" = "$placement" ] \
        && [ "$rank" -lt "$nodes" ]
      ;;
  esac
}

# docker-inspect --format payload for lifecycle ownership checks (id + labels only).
container_ownership_inspect_format() {
  printf '%s' \
    '{"id":{{json .Id}},"name":{{json .Name}},"labels":{{json .Config.Labels}}}'
}

# Parse ownership inspect JSON → tab fields: id, name, managed, conf, rank
# name has leading '/' stripped. Empty fields when labels missing.
container_ownership_fields() {
  local metadata="${1:?}"
  printf '%s' "$metadata" | python3 -c '
import json, sys
meta = json.load(sys.stdin)
labels = meta.get("labels") or {}
if labels is None:
    labels = {}
cid = str(meta.get("id") or "")
name = str(meta.get("name") or "").lstrip("/")
managed = str(labels.get(sys.argv[1], "") or "")
conf = str(labels.get(sys.argv[2], "") or "")
rank = str(labels.get(sys.argv[3], "") or "")
print("\t".join([cid, name, managed, conf, rank]))
' "$PULSAR_MANAGED_LABEL" "$PULSAR_CONF_LABEL" "$PULSAR_RANK_LABEL"
}

# Declared world size from ownership metadata (multi-node launches only).
container_world_size_field() {
  local metadata="${1:?}"
  printf '%s' "$metadata" | python3 -c '
import json, sys
labels = json.load(sys.stdin).get("labels") or {}
print(str(labels.get(sys.argv[1], "") or ""))
' "$PULSAR_WORLD_SIZE_LABEL"
}

# Return the declared model-weight source from ownership metadata. The value
# is provenance, not a mode: current managed launches write local-files.
# Containers labeled replicated or unlabeled are historical observations.
# Malformed JSON is an observation failure.
container_weight_source_field() {
  local metadata="${1:?}"
  printf '%s' "$metadata" | python3 -c '
import json, sys
labels = json.load(sys.stdin).get("labels") or {}
value = str(labels.get(sys.argv[1], "") or "")
print(value or "replicated")
' "$PULSAR_WEIGHT_SOURCE_LABEL"
}

# Exactly managed="true" (launchers/inventory); never 1/yes/TRUE.
container_managed_label_is_true() {
  local managed="${1:-}"
  [ "$managed" = "true" ]
}

# Prints TOPOLOGY<tab>NODE_ID from the container labels; either may be empty.
# Readers split on the tab: IFS=$'\t' read would merge an empty topology
# field and read the node ID as the topology.
container_placement_identity_fields() {
  local metadata="${1:?}"
  printf '%s' "$metadata" | python3 -c '
import json, sys
labels = json.load(sys.stdin).get("labels") or {}
print("\t".join([
    str(labels.get(sys.argv[1], "") or ""),
    str(labels.get(sys.argv[2], "") or ""),
]))
' "$PULSAR_TOPOLOGY_LABEL" "$PULSAR_NODE_ID_LABEL"
}

placement_index_for_role() {
  local placement="${1:?}" index
  case "$placement" in
    head) printf '0\n' ;;
    worker) printf '1\n' ;;
    rank-*)
      index="${placement#rank-}"
      [[ "$index" =~ ^[0-9]+$ ]] || return 1
      printf '%s\n' "$index"
      ;;
    *[!0-9]*|"") return 1 ;;
    *) printf '%s\n' "$placement" ;;
  esac
}

# New remote one-node containers must prove the physical topology node where
# they were observed. Missing identity remains a compatibility path only for
# historical local one-node containers.
container_single_node_identity_is_proven() {
  local metadata="${1:?}" placement="${2:?}" index expected_id have_topology have_id fields
  index=$(placement_index_for_role "$placement") || return 1
  load_cluster_topology || return 1
  fields=$(container_placement_identity_fields "$metadata") || fields=""
  have_topology=${fields%%$'\t'*} have_id=${fields#*$'\t'}

  if [ -z "$have_id" ]; then
    [ "$index" -eq 0 ]
    return
  fi
  [ "$index" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  expected_id="${CLUSTER_NODE_IDS[$index]:-}"
  [ -n "$expected_id" ] && [ "$have_id" = "$expected_id" ] || return 1
  if [ -n "$have_topology" ] && [ -n "${CLUSTER_TOPOLOGY_ID:-}" ]; then
    [ "$have_topology" = "$CLUSTER_TOPOLOGY_ID" ] || return 1
  fi
  return 0
}

container_single_node_identity_refuse_reason() {
  local metadata="${1:?}" placement="${2:?}" index expected_id have_topology have_id fields
  index=$(placement_index_for_role "$placement" 2>/dev/null || echo "?")
  fields=$(container_placement_identity_fields "$metadata") || fields=""
  have_topology=${fields%%$'\t'*} have_id=${fields#*$'\t'}
  if [ -z "$have_id" ]; then
    if [ "$index" = 0 ]; then
      echo "local legacy single-node container has no node-id"
    else
      echo "remote single-node container has no ${PULSAR_NODE_ID_LABEL}"
    fi
    return
  fi
  load_cluster_topology >/dev/null 2>&1 || {
    echo "confirmed topology is unavailable"
    return
  }
  expected_id="${CLUSTER_NODE_IDS[$index]:-}"
  if [ -z "$expected_id" ] || [ "$have_id" != "$expected_id" ]; then
    echo "node-id mismatch (have='${have_id}' expected='${expected_id:-unknown}')"
    return
  fi
  if [ -n "$have_topology" ] && [ -n "${CLUSTER_TOPOLOGY_ID:-}" ] \
      && [ "$have_topology" != "$CLUSTER_TOPOLOGY_ID" ]; then
    echo "topology label mismatch"
    return
  fi
  echo "physical node identity not proven"
}

container_removal_is_proven() {
  local metadata="${1:?}" want_conf="${2:-}" want_rank="${3:-}" placement="${4:-}"
  container_ownership_is_proven "$metadata" "$want_conf" "$want_rank" || return 1
  if [ -n "$placement" ]; then
    container_single_node_identity_is_proven "$metadata" "$placement" || return 1
  fi
}

container_removal_refuse_reason() {
  local metadata="${1:?}" want_conf="${2:-}" want_rank="${3:-}" placement="${4:-}"
  if ! container_ownership_is_proven "$metadata" "$want_conf" "$want_rank"; then
    container_ownership_refuse_reason "$metadata" "$want_conf" "$want_rank"
  elif [ -n "$placement" ] \
      && ! container_single_node_identity_is_proven "$metadata" "$placement"; then
    container_single_node_identity_refuse_reason "$metadata" "$placement"
  else
    echo "ownership not proven"
  fi
}

# True when labels prove stack management for want_conf/want_rank.
# want_conf / want_rank empty means "not constrained by caller" for that field
# (still requires non-empty conf/rank and managed=true). Used by named stops.
# Lifecycle removal never accepts unlabeled/legacy argv fallbacks.
container_ownership_is_proven() {
  local metadata="${1:?}" want_conf="${2:-}" want_rank="${3:-}"
  local id name managed conf rank
  IFS=$'\t' read -r id name managed conf rank < <(container_ownership_fields "$metadata")
  [ -n "$id" ] || return 1
  container_managed_label_is_true "$managed" || return 1
  [ -n "$conf" ] || return 1
  [ -n "$rank" ] || return 1
  if [ -n "$want_conf" ] && [ "$conf" != "$want_conf" ]; then
    return 1
  fi
  if [ -n "$want_rank" ] && [ "$rank" != "$want_rank" ]; then
    return 1
  fi
  return 0
}

# recorded_service_ownership METADATA PLACEMENT — the ownership test for a
# Flare container or one recorded off the default order
# (scripts/service_state.py recorded_ownership), on the node at
# PLACEMENT. Prints "none" when no such record names it, and the caller judges
# it by saved position; otherwise "owned" or "refused<TAB>REASON". Records that
# cannot be read refuse.
recorded_service_ownership() {
  local metadata="${1:?}" placement="${2:?}" index node verdict
  local -a members=()
  case "$metadata" in
    *'flare-cluster-'*|*'"io.pulsar.gb10.engine"'*) ;; # Flare always requires a record.
    *'"io.pulsar.gb10.launch-plan"'*) ;;
    *) printf 'none\n'; return 0 ;;
  esac
  # With no service recorded, none can name it.
  if [[ "$metadata" != *flare-cluster-* && "$metadata" != *'"io.pulsar.gb10.engine"'* ]] &&
      ! compgen -G "$PULSAR_MODEL_LIBRARY_DIR/services/*.json" >/dev/null; then
    printf 'none\n'
    return 0
  fi
  index=$(placement_index_for_role "$placement") \
    || { printf 'refused\tthe node it was observed on has no saved rank\n'; return 0; }
  load_cluster_topology >/dev/null 2>&1 \
    || { printf 'refused\tconfirmed topology is unavailable\n'; return 0; }
  for node in "${CLUSTER_NODE_IDS[@]}"; do members+=(--node-id "$node"); done
  verdict=$(printf '%s' "$metadata" | python3 "$REPO_DIR/scripts/service_state.py" ownership \
      --state-root "$PULSAR_MODEL_LIBRARY_DIR" --topology-id "${CLUSTER_TOPOLOGY_ID:-}" --position "$index" \
      "${members[@]}" 2>/dev/null) \
    || { [ "$?" != 130 ] || return 130; verdict=$'refused\tthe saved service records cannot be read'; }
  printf '%s\n' "$verdict"
}

# True when a managed container may be stopped. Labels prove ownership.
# A live conf file is extra geometry when present; a missing conf still
# stops from labels (world-size / single-node identity). A container of an
# ordinary service recorded off the default node order is judged against its
# record instead of its saved position (recorded_service_ownership).
container_all_candidate_is_safe() {
  local metadata="${1:?}" placement="${2:?}"
  local id name managed conf rank fields verdict
  fields=$(container_ownership_fields "$metadata") || return $?
  IFS=$'\t' read -r id name managed conf rank <<<"$fields"
  [ -n "$id" ] || return 1
  container_managed_label_is_true "$managed" || return 1
  [ -n "$conf" ] || return 1
  [ -n "$rank" ] || return 1
  verdict=$(recorded_service_ownership "$metadata" "$placement") || return $?
  case "$verdict" in
    owned) return 0 ;;
    none) ;;
    *) return 1 ;;
  esac
  local nodes
  if ! profile_nodes_for_conf "$conf" >/dev/null 2>&1; then
    # Retired profile (no catalog spec under releases/, or a conf name from
    # before ADR 0017 Stage 4): ownership is still proven by labels, so the
    # container must remain stoppable. Geometry comes from its own labels.
    if [ "$rank" = single ]; then
      placement_index_for_role "$placement" >/dev/null || return 1
      container_single_node_identity_is_proven "$metadata" "$placement"
      return
    fi
    nodes=$(container_world_size_field "$metadata")
    [[ "$nodes" =~ ^[1-9][0-9]*$ ]] && [ "$nodes" -ge 2 ] || return 1
    [[ "$rank" =~ ^[0-9]+$ ]] && [ "$rank" -lt "$nodes" ] || return 1
    load_cluster_topology || return 1
    [ "$nodes" -le "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
    [ "$rank" = "$(placement_index_for_role "$placement")" ] || return 1
    container_single_node_identity_is_proven "$metadata" "$placement" || return 1
    return 0
  fi
  placement_rank_allowed "$conf" "$rank" "$placement" || return 1
  nodes=$(profile_nodes_for_conf "$conf") || return 1
  if [ "$nodes" -eq 1 ]; then
    container_single_node_identity_is_proven "$metadata" "$placement"
  else
    # A multi-node rank may only be removed when every rank of its profile is
    # a confirmed, probeable member; otherwise --all could strand live remote
    # ranks (e.g. clusters launched before topology confirmation).
    load_cluster_topology || return 1
    [ "$nodes" -le "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
    container_single_node_identity_is_proven "$metadata" "$placement" || return 1
  fi
}

# Describe why ownership failed (for refuse messages). Never claims safe to remove.
container_ownership_refuse_reason() {
  local metadata="${1:?}" want_conf="${2:-}" want_rank="${3:-}"
  local id name managed conf rank
  IFS=$'\t' read -r id name managed conf rank < <(container_ownership_fields "$metadata")
  if [ -z "$id" ]; then
    echo "missing container id"
    return
  fi
  if ! container_managed_label_is_true "$managed"; then
    if [ -z "$managed" ] && [ -z "$conf" ] && [ -z "$rank" ]; then
      echo "unlabeled/legacy container (no ${PULSAR_MANAGED_LABEL})"
    else
      echo "not stack-managed (managed='${managed}'; require exactly 'true')"
    fi
    return
  fi
  if [ -z "$conf" ] || [ -z "$rank" ]; then
    echo "managed label set but the conf/rank labels are incomplete (conf label='${conf}' rank label='${rank}')"
    return
  fi
  if [ -n "$want_conf" ] && [ "$conf" != "$want_conf" ]; then
    echo "conf label mismatch (have='${conf}' want='${want_conf}')"
    return
  fi
  if [ -n "$want_rank" ] && [ "$rank" != "$want_rank" ]; then
    echo "rank label mismatch (have='${rank}' want='${want_rank}')"
    return
  fi
  echo "ownership not proven"
}

container_all_refuse_reason() {
  local metadata="${1:?}" placement="${2:?}"
  local id name managed conf rank nodes fields
  fields=$(container_ownership_fields "$metadata") || {
    [ "$?" != 130 ] || return 130
    printf 'ownership unavailable\n'
    return 0
  }
  IFS=$'\t' read -r id name managed conf rank <<<"$fields"
  if ! container_managed_label_is_true "$managed"; then
    container_ownership_refuse_reason "$metadata" "" ""
    return
  fi
  if [ -z "$conf" ] || [ -z "$rank" ]; then
    echo "managed label set but the conf/rank labels are incomplete (conf label='${conf}' rank label='${rank}')"
    return
  fi
  local verdict
  verdict=$(recorded_service_ownership "$metadata" "$placement") || return $?
  if [ "${verdict%%$'\t'*}" = refused ]; then
    printf '%s\n' "${verdict#*$'\t'}"
    return
  fi
  if ! profile_nodes_for_conf "$conf" >/dev/null 2>&1; then
    if [ "$rank" = single ]; then
      container_single_node_identity_refuse_reason "$metadata" "$placement"
      return
    fi
    nodes=$(container_world_size_field "$metadata")
    if ! [[ "$nodes" =~ ^[1-9][0-9]*$ ]] || [ "$nodes" -lt 2 ]; then
      echo "retired $(conf_label_display "$conf") with no usable world-size label"
      return
    fi
    load_cluster_topology >/dev/null 2>&1 || true
    if [ "$nodes" -gt "${CLUSTER_TOPOLOGY_COUNT:-0}" ]; then
      echo "retired $(conf_label_display "$conf") spans ${nodes} nodes but only ${CLUSTER_TOPOLOGY_COUNT:-0} confirmed — confirm topology before cleanup"
      return
    fi
    echo "ownership not proven for retired $(conf_label_display "$conf")"
    return
  fi
  if ! nodes=$(profile_nodes_for_conf "$conf"); then
    echo "cannot read NODES for $(conf_label_display "$conf")"
    return
  fi
  if ! placement_rank_allowed "$conf" "$rank" "$placement"; then
    echo "placement mismatch on ${placement}: $(conf_label_display "$conf") nodes=${nodes} rank=${rank}"
    return
  fi
  if [ "$nodes" -eq 1 ] \
      && ! container_single_node_identity_is_proven "$metadata" "$placement"; then
    container_single_node_identity_refuse_reason "$metadata" "$placement"
    return
  fi
  if [ "$nodes" -gt 1 ]; then
    load_cluster_topology >/dev/null 2>&1 || true
    if [ "$nodes" -gt "${CLUSTER_TOPOLOGY_COUNT:-0}" ]; then
      echo "$(conf_label_display "$conf") spans ${nodes} nodes but only ${CLUSTER_TOPOLOGY_COUNT:-0} confirmed — confirm topology before cleanup"
      return
    fi
  fi
  echo "ownership not proven"
}

# conf_label_display VALUE — a container conf label for people: "spec <prefix>"
# for a spec ID, or the full name of a pre-spec legacy configuration.
conf_label_display() {
  if [[ "$1" =~ ^[0-9a-f]{64}$ ]]; then printf 'spec %s' "${1:0:12}"; else printf "legacy configuration '%s'" "$1"; fi
}

# Validate docker run -d stdout: exactly one 64-hex id (optional trailing newline).
# Prints normalized id on success; returns 1 on garbage/extra stdout.
parse_docker_run_container_id() {
  local raw="${1-}"
  local id
  id=$(printf '%s' "$raw")
  id="${id%"${id##*[![:space:]]}"}"
  id="${id#"${id%%[![:space:]]*}"}"
  case "$id" in
    *$'\n'*|*$'\r'*|*' '*) return 1 ;;
  esac
  [[ "$id" =~ ^[0-9a-fA-F]{64}$ ]] || return 1
  printf '%s' "$id"
}

# A menu Start needs the exact containers Docker created, in role order.
# This private receipt never replaces a file or changes the launch outcome.
record_started_containers() {
  local raw id
  local -a receipt_ids=()
  for raw in "$@"; do
    if ! id=$(parse_docker_run_container_id "$raw"); then
      warn "Could not confirm the container IDs. Open Running services after Start."
      return 0
    fi
    receipt_ids+=("$id")
  done
  (set -C; printf '%s\n' "${receipt_ids[@]}" >"$_PULSAR_START_IDS_OUT") \
    || warn "Could not save the container IDs. Open Running services after Start."
}

# Merge lifecycle remove exit codes. Severity: 1 (operational) > 2 (refuse) > 0.
# Used so a later refusal never masks an earlier operational error.
lifecycle_merge_rc() {
  local cur="${1:-0}" new="${2:-0}"
  if [ "$new" -eq 0 ]; then
    printf '%s' "$cur"
    return 0
  fi
  if [ "$cur" -eq 1 ] || [ "$new" -eq 1 ]; then
    printf '%s' 1
    return 0
  fi
  if [ "$cur" -eq 2 ] || [ "$new" -eq 2 ]; then
    printf '%s' 2
    return 0
  fi
  printf '%s' "$new"
}

# When docker run appears to succeed but stdout is not a valid container id,
# refuse arbitrary cleanup. Optionally read-only inspect exact name; if labels
# prove ownership for conf/rank, mention the short id — never remove it.
# Prints guidance: scripts/inventory.sh then scripts/down.sh <conf>.
# Usage: report_untracked_launch_container <role> <conf> <rank> <cname> [host]
# role is local|remote; head|worker remain compatibility aliases.
report_untracked_launch_container() {
  local role="${1:?}" conf="${2:?}" rank="${3:?}" cname="${4:?}" host="${5:-}"
  local meta rc=0 id short where

  case "$role" in
    head|local) where="local rank $rank" ;;
    worker|remote) where="rank $rank (${host:-?})" ;;
    *) where="$role" ;;
  esac

  warn "docker run on ${where} returned invalid container id output — refusing arbitrary cleanup"
  warn "a managed container for $(conf_label_display "$conf") may have been created and was deliberately left untouched"
  warn "safe remediation: ./pulsar inventory   then   ./pulsar stop ${conf}"

  meta=""
  if [ -n "$host" ]; then
    meta=$(container_ownership_inspect_remote "$host" "$cname") || rc=$?
  else
    meta=$(container_ownership_inspect_local "$cname") || rc=$?
  fi
  if [ "$rc" -eq 0 ] && container_ownership_is_proven "$meta" "$conf" "$rank"; then
    IFS=$'\t' read -r id _ < <(container_ownership_fields "$meta")
    short="${id:0:12}"
    warn "read-only inspect: exact name ${cname} on ${where} has proven labels id=${short} (not removed)"
  fi
  return 0
}

# Local inspect: 0 present (JSON stdout), 3 absent, 1 Docker error, 130 interrupted.
# A listed ID may still exist after a failed inspect. Check stopped containers too.
container_ownership_inspect_local() {
  local ref="${1:?}"
  local format meta ids
  format=$(container_ownership_inspect_format)
  if meta=$("$PULSAR_DOCKER" inspect --format "$format" "$ref" 2>/dev/null); then
    [ -n "$meta" ] || return 1
    printf '%s' "$meta"
    return 0
  else
    [ "$?" != 130 ] || return 130
  fi
  if [[ "$ref" =~ ^[0-9a-f]{12,64}$ ]]; then
    ids=$("$PULSAR_DOCKER" container ls -aq --no-trunc --filter "id=$ref" 2>/dev/null) \
      || { [ "$?" != 130 ] || return 130; return 1; }
    [ -z "$ids" ] || return 1
  elif ! "$PULSAR_DOCKER" info >/dev/null 2>&1; then
    return 1
  fi
  return 3
}

# Remote inspect with explicit error-vs-absent. Never masks SSH/Docker failure
# as absence. 0 present, 3 absent, 1 unreachable/error, 130 interrupted.
container_ownership_inspect_remote() {
  local host="${1:?}" ref="${2:?}"
  local format remote_cmd out status meta
  format=$(container_ownership_inspect_format)
  # A successful probe reports PRESENT with JSON or ABSENT.
  remote_cmd="docker info >/dev/null 2>&1 || exit \$?; "
  remote_cmd+="if meta=\$(docker inspect --format $(printf '%q' "$format") $(printf '%q' "$ref") 2>/dev/null); then "
  remote_cmd+="printf 'PRESENT\\n%s\\n' \"\$meta\"; exit 0; else [ \"\$?\" != 130 ] || exit 130; fi; "
  if [[ "$ref" =~ ^[0-9a-f]{12,64}$ ]]; then
    remote_cmd+="ids=\$(docker container ls -aq --no-trunc --filter id=$ref 2>/dev/null) || exit \$?; "
    remote_cmd+="[ -z \"\$ids\" ] || exit 1; "
  fi
  remote_cmd+="printf '%s\\n' ABSENT; exit 0"

  # A probe reads nothing; without the redirect SSH would take a caller's loop input.
  out=$(ssh_management "$host" "$remote_cmd" 2>/dev/null </dev/null) \
    || { [ "$?" != 130 ] || return 130; return 1; }
  status=$(printf '%s\n' "$out" | head -n1 | tr -d '\r')
  case "$status" in
    PRESENT)
      meta=$(printf '%s\n' "$out" | tail -n +2)
      # Drop a single trailing newline from the body for JSON parse stability.
      meta="${meta%"${meta##*[![:space:]]}"}"
      [ -n "$meta" ] || return 1
      printf '%s' "$meta"
      return 0
      ;;
    ABSENT)
      return 3
      ;;
    *)
      return 1
      ;;
  esac
}

# Verify immutable id is gone. 0 absent, 1 still present or probe error, 130 interrupted.
container_id_absent_local() {
  local id="${1:?}" rc=0
  container_ownership_inspect_local "$id" >/dev/null 2>&1 && return 1
  rc=$?
  [ "$rc" != 130 ] || return 130
  [ "$rc" -eq 3 ]
}

container_id_absent_remote() {
  local host="${1:?}" id="${2:?}" rc=0
  container_ownership_inspect_remote "$host" "$id" >/dev/null 2>&1 && return 1
  rc=$?
  [ "$rc" != 130 ] || return 130
  [ "$rc" -eq 3 ]
}

# Remove one local container by exact name only if labels prove ownership.
# Exit 0: removed or absent. Exit 2: present but refused. Exit 1: operational error.
remove_stack_owned_container_local() {
  local name="${1:?}" want_conf="${2:-}" want_rank="${3:-}" placement="${4:-}"
  local meta id name_have managed conf rank meta2 id2 reason short rc

  rc=0
  meta=$(container_ownership_inspect_local "$name") || rc=$?
  if [ "$rc" -eq 3 ]; then
    log "no container named $name"
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    warn "local docker error while inspecting $name"
    return 1
  fi

  IFS=$'\t' read -r id name_have managed conf rank < <(container_ownership_fields "$meta")
  if ! container_removal_is_proven "$meta" "$want_conf" "$want_rank" "$placement"; then
    reason=$(container_removal_refuse_reason "$meta" "$want_conf" "$want_rank" "$placement")
    warn "refusing to remove $name: $reason"
    return 2
  fi

  short="${id:0:12}"
  rc=0
  meta2=$(container_ownership_inspect_local "$id") || rc=$?
  if [ "$rc" -eq 3 ]; then
    log "container $name ($short) already gone before remove"
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    warn "local docker error during revalidation of $name id=$short"
    return 1
  fi
  IFS=$'\t' read -r id2 _ < <(container_ownership_fields "$meta2")
  if [ "$id2" != "$id" ] \
      || ! container_removal_is_proven "$meta2" "$want_conf" "$want_rank" "$placement"; then
    reason=$(container_removal_refuse_reason "$meta2" "$want_conf" "$want_rank" "$placement")
    warn "refusing to remove $name: ownership revalidation failed ($reason)"
    return 2
  fi

  log "removing $name id=$short (managed $(conf_label_display "$conf") rank=${rank})"
  if ! "$PULSAR_DOCKER" rm -f "$id" >/dev/null; then
    warn "docker rm -f failed for $name id=$short"
    return 1
  fi
  if ! container_id_absent_local "$id"; then
    warn "container id=$short still present or unverifiable after docker rm -f"
    return 1
  fi
  return 0
}

# Same as local, via SSH to host. Remote docker binary is always "docker".
remove_stack_owned_container_remote() {
  local host="${1:?}" name="${2:?}" want_conf="${3:-}" want_rank="${4:-}" placement="${5:-}"
  local meta id name_have managed conf rank meta2 id2 reason short remote_rm rc

  rc=0
  meta=$(container_ownership_inspect_remote "$host" "$name") || rc=$?
  if [ "$rc" -eq 3 ]; then
    log "no container named $name on $host"
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    warn "remote host unreachable or Docker error inspecting $name on $host"
    return 1
  fi

  IFS=$'\t' read -r id name_have managed conf rank < <(container_ownership_fields "$meta")
  if ! container_removal_is_proven "$meta" "$want_conf" "$want_rank" "$placement"; then
    reason=$(container_removal_refuse_reason "$meta" "$want_conf" "$want_rank" "$placement")
    warn "refusing to remove $name on $host: $reason"
    return 2
  fi

  short="${id:0:12}"
  rc=0
  meta2=$(container_ownership_inspect_remote "$host" "$id") || rc=$?
  if [ "$rc" -eq 3 ]; then
    log "container $name ($short) on $host already gone before remove"
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    warn "remote host unreachable during revalidation of $name id=$short on $host"
    return 1
  fi
  IFS=$'\t' read -r id2 _ < <(container_ownership_fields "$meta2")
  if [ "$id2" != "$id" ] \
      || ! container_removal_is_proven "$meta2" "$want_conf" "$want_rank" "$placement"; then
    reason=$(container_removal_refuse_reason "$meta2" "$want_conf" "$want_rank" "$placement")
    warn "refusing to remove $name on $host: ownership revalidation failed ($reason)"
    return 2
  fi

  log "removing $name on $host id=$short (managed $(conf_label_display "$conf") rank=${rank})"
  remote_rm="docker rm -f $(printf '%q' "$id") >/dev/null"
  if ! "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" "$remote_rm"; then
    warn "docker rm -f failed for $name id=$short on $host"
    return 1
  fi
  if ! container_id_absent_remote "$host" "$id"; then
    warn "container id=$short still present or unverifiable on $host after docker rm -f"
    return 1
  fi
  return 0
}

# Inspect an exact container reference on a topology node. Exit codes preserve
# the ownership probe contract: 0 present, 3 absent, 1 operational failure, 130 interrupted.
container_ownership_inspect_on_node() {
  local index="${1:?node index required}" ref="${2:?container ref required}"
  load_cluster_topology || return 1
  if [ "$index" -eq 0 ]; then
    container_ownership_inspect_local "$ref"
    return
  fi
  [ "$index" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  container_ownership_inspect_remote "${CLUSTER_NODE_SSH_HOSTS[$index]}" "$ref"
}

# Discover the unique physical node holding a one-node profile. Every confirmed
# node is probed before returning, so an SSH/Docker failure is never interpreted
# as absence. A conflicting exact name or duplicate managed copy is refused.
# Exit: 0 unique index on stdout; 3 absent everywhere; 2 refused; 1 probe error.
discover_single_node_index_for_conf() {
  local conf="${1:?conf required}" cname count index meta rc role found=-1
  local reason
  cname=$(container_name_for "$conf" 1)
  load_cluster_topology || return 1
  count="$CLUSTER_TOPOLOGY_COUNT"
  [ "$count" -gt 0 ] || count=1

  for ((index = 0; index < count; index++)); do
    rc=0
    meta=$(container_ownership_inspect_on_node "$index" "$cname") || rc=$?
    case "$rc" in
      3) continue ;;
      0) ;;
      *)
        warn "cannot inspect $cname on $(human_node_name "$index")"
        return 1
        ;;
    esac
    role=$(single_node_key_for_index "$index") || return 1
    if ! container_removal_is_proven "$meta" "$conf" single "$role"; then
      reason=$(container_removal_refuse_reason "$meta" "$conf" single "$role")
      warn "refusing $cname on $(human_node_name "$index"): $reason"
      return 2
    fi
    if [ "$found" -ge 0 ]; then
      warn "refusing ambiguous placement: $cname exists on $(human_node_name "$found") and $(human_node_name "$index")"
      return 2
    fi
    found="$index"
  done

  [ "$found" -ge 0 ] || return 3
  printf '%s\n' "$found"
}

# Remove a one-node profile at an explicitly resolved physical placement.
# The underlying helper captures the immutable ID and revalidates ownership,
# rank, and node identity immediately before removal.
remove_stack_owned_single_at_resolved_node() {
  local conf="${1:?conf required}" cname role
  cname=$(container_name_for "$conf" 1)
  role="${SINGLE_NODE_KEY:-head}"
  if [ "${SINGLE_NODE_REMOTE:-0}" = 1 ]; then
    remove_stack_owned_container_remote "$SINGLE_NODE_SSH_HOST" \
      "$cname" "$conf" single "$role"
  else
    remove_stack_owned_container_local "$cname" "$conf" single "$role"
  fi
}

# Best-effort remove by immutable ID only (current-launch cleanup). Never by name.
# Only accepts a validated 64-hex id — never arbitrary docker run stdout.
remove_container_id_local() {
  local id="${1:-}" normalized
  [ -n "$id" ] || return 0
  if ! normalized=$(parse_docker_run_container_id "$id"); then
    warn "refusing id cleanup: invalid container id"
    return 0
  fi
  "$PULSAR_DOCKER" rm -f "$normalized" >/dev/null 2>&1 || true
}

remove_container_id_remote() {
  local host="${1:-}" id="${2:-}" normalized
  [ -n "$host" ] && [ -n "$id" ] || return 0
  if ! normalized=$(parse_docker_run_container_id "$id"); then
    warn "refusing remote id cleanup: invalid container id"
    return 0
  fi
  "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" \
    "docker rm -f $(printf '%q' "$normalized") >/dev/null 2>&1 || true" 2>/dev/null || true
}

# List IDs of containers with managed=true.
# 0 success (stdout may be empty), 1 operational error, 130 interrupted.
list_managed_container_ids_local() {
  "$PULSAR_DOCKER" info >/dev/null 2>&1 &&
    "$PULSAR_DOCKER" ps -aq --filter "label=${PULSAR_MANAGED_LABEL}=true" 2>/dev/null \
    || { [ "$?" != 130 ] || return 130; return 1; }
}

list_managed_container_ids_remote() {
  local host="${1:?}" out status
  local remote_cmd filter_q
  filter_q=$(printf '%q' "label=${PULSAR_MANAGED_LABEL}=true")
  # Never print OK before a successful docker ps, even if it printed some IDs.
  remote_cmd="docker info >/dev/null 2>&1 || exit \$?; "
  remote_cmd+="ids=\$(docker ps -aq --filter ${filter_q}) || exit \$?; "
  remote_cmd+="printf '%s\\n' OK; "
  remote_cmd+="if [ -n \"\$ids\" ]; then printf '%s\\n' \"\$ids\"; fi"

  # A probe reads nothing; without the redirect SSH would take a caller's loop input.
  out=$(ssh_management "$host" "$remote_cmd" 2>/dev/null </dev/null) \
    || { [ "$?" != 130 ] || return 130; return 1; }
  status=$(printf '%s\n' "$out" | head -n1 | tr -d '\r')
  [ "$status" = OK ] || return 1
  printf '%s\n' "$out" | tail -n +2
}

list_managed_container_ids_on_node() {
  local index="${1:?node index required}"
  if [ "$index" -eq 0 ]; then
    list_managed_container_ids_local
    return
  fi
  load_cluster_topology || return 1
  [ "$index" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || return 1
  list_managed_container_ids_remote "${CLUSTER_NODE_SSH_HOSTS[$index]}"
}

# Revalidate then remove one managed id on the node where it was observed.
# Uses the same stoppability predicate as --all. With "required", a
# reviewed stop refuses a missing or replaced container.
# Exit: 0 removed or already gone; 2 refused; 1 operational error; 130 interrupted.
remove_safe_managed_id_on_node() {
  local index="${1:?node index required}" id="${2:?container id required}"
  local placement meta probe=0 reason conf rank short host
  placement=$(single_node_key_for_index "$index") || return 1
  meta=$(container_ownership_inspect_on_node "$index" "$id") || probe=$?
  [ "$probe" != 130 ] || return 130
  if [ "$probe" -eq 3 ]; then
    [ "${3:-}" != required ] || return 2
    log "container id=${id:0:12} already gone on $(human_node_name "$index")"
    return 0
  fi
  if [ "$probe" -ne 0 ]; then
    warn "$(human_node_name "$index") is unobservable during revalidation"
    return 1
  fi
  local observed fields
  fields=$(container_ownership_fields "$meta") || { [ "$?" != 130 ] || return 130; return 2; }
  IFS=$'\t' read -r observed _ _ conf rank <<<"$fields"
  [[ ${3:-} != required || $observed = "$id" ]] || return 2
  container_all_candidate_is_safe "$meta" "$placement" || {
    [ "$?" != 130 ] || return 130
    reason=$(container_all_refuse_reason "$meta" "$placement") || return $?
    warn "refusing id=${id:0:12} on $(human_node_name "$index"): $reason"
    return 2
  }
  short="${id:0:12}"
  log "removing stack-managed id=$short $(conf_label_display "$conf") rank=$rank on $(human_node_name "$index")"
  if [ "$index" -eq 0 ]; then
    "$PULSAR_DOCKER" rm -f "$id" >/dev/null || {
      [ "$?" != 130 ] || return 130
      warn "docker rm -f failed for id=$short"
      return 1
    }
    container_id_absent_local "$id" || {
      [ "$?" != 130 ] || return 130
      warn "container id=$short still present or unverifiable after docker rm -f"
      return 1
    }
    return 0
  fi
  host="${CLUSTER_NODE_SSH_HOSTS[$index]}"
  "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" \
      "docker rm -f $(printf '%q' "$id") >/dev/null" || {
    [ "$?" != 130 ] || return 130
    warn "docker rm -f failed for id=$short on $(human_node_name "$index")"
    return 1
  }
  container_id_absent_remote "$host" "$id" || {
    [ "$?" != 130 ] || return 130
    warn "container id=$short still present or unverifiable on $(human_node_name "$index") after docker rm -f"
    return 1
  }
  return 0
}

# guarded_controller_holds_lock LOCK_PATH — whether a running guarded controller
# (guarded-serving.sh) has the lifecycle lock open. Other holders, such as a
# batch supervisor still shutting down after its controller exited, are waited
# for through the ordinary lock instead.
guarded_controller_holds_lock() {
  python3 -c '
import os, sys
lock = os.path.realpath(sys.argv[1])
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        descriptors = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        continue
    for fd in descriptors:
        try:
            if os.readlink(f"/proc/{pid}/fd/{fd}") != lock:
                continue
            command = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if any(part.endswith(b"guarded-serving.sh") for part in command):
            raise SystemExit(0)
raise SystemExit(1)
' "$1"
}

# recorded_node_still INDEX NODE_ID TOPOLOGY_ID — whether confirmed
# membership is unchanged and position INDEX still holds the recorded node.
# Reloaded before every probe and removal so a changed topology never sends an
# operation to a different machine.
recorded_node_still() {
  reload_cluster_topology >/dev/null 2>&1 || return 1
  [ "$CLUSTER_TOPOLOGY_ID" = "$3" ] && [ "${CLUSTER_NODE_IDS[$1]:-}" = "$2" ]
}

# docker_on_node INDEX ARGS... — run one docker command on a confirmed node:
# locally for index 0, over the node's management SSH otherwise.
docker_on_node() {
  local index="$1"; shift
  if [ "$index" = 0 ]; then
    "$PULSAR_DOCKER" "$@"
  elif [ "$1" = rm ]; then
    # A direct connection preserves OpenSSH's disconnect diagnostic during
    # removal. A shared connection can lose that reason with its master.
    PULSAR_SSH_REUSE=0 ssh_node "$index" "$(shell_join_q docker "$@")" </dev/null
  else
    ssh_node "$index" "$(shell_join_q docker "$@")" </dev/null
  fi
}

# recorded_service_containers INDEX FILTERS — the IDs of the containers
# matching every '|'-separated docker filter on one confirmed node.
recorded_service_containers() {
  local index="$1" part
  local -a parts=() filters=()
  IFS='|' read -r -a parts <<<"$2"
  for part in "${parts[@]}"; do filters+=(--filter "$part"); done
  docker_on_node "$index" container ls -aq --no-trunc "${filters[@]}"
}

# container_launch_plan_field METADATA — the launch-plan label of ownership
# inspect JSON, or nothing.
container_launch_plan_field() {
  printf '%s' "${1:?}" | python3 -c '
import json, sys
print(str((json.load(sys.stdin).get("labels") or {}).get("io.pulsar.gb10.launch-plan") or ""))
'
}

# retire_recorded_plan PLAN_ID — retire the active record of that launch plan
# (service_state.retire_plan) and print what happened: "retired"; "gone" when
# no record of its service was left to retire; "other" when the record of its
# service now names another launch plan, which is kept.
retire_recorded_plan() {
  python3 -c '
import sys
from model_library.state import Store
from scripts.service_state import retire_plan
store = Store(sys.argv[1])
plan = store.get("service-plans", sys.argv[2])
if retire_plan(store, plan):
    print("retired")
else:
    print("gone" if store.get("services", plan["service_id"]) is None else "other")
' "$PULSAR_MODEL_LIBRARY_DIR" "$1"
}

# retired_words OUTCOME [ADJECTIVE] — what retire_recorded_plan did, as the end
# of a sentence: "retired its [stale ]service record".
retired_words() {
  local record="${2:+$2 }service record"
  case "$1" in
    retired) printf 'retired its %s' "$record" ;;
    gone) printf 'its %s was already retired' "$record" ;;
    *) printf 'its service record now names another launch plan, so it was kept' ;;
  esac
}

# stop_earlier_cluster_record SPEC PLAN_ID NAME [RUN] — a service record saved
# under an earlier saved cluster: an ordinary service's, or with RUN a guarded
# trial's (the caller holds the exclusive lifecycle lock, so no guarded
# controller is running). Its containers' labels name that cluster, so Pulsar
# cannot prove they are its own and never removes them. Every node of the
# current cluster is asked for a container named NAME with that launch plan
# (and that guard-run): none anywhere retires the record; one found refuses,
# says how to clear it and returns 3; a node that cannot be observed changes
# nothing and returns 1. A record that names a machine no longer in the saved
# cluster, one-node or multi-node, is retired the same way when no node of
# this cluster has its container, with a warning that names that machine
# (EARLIER_UNCHECKED=1). RERUN is the command the operator reruns after
# removing a container found (default: ./pulsar stop SPEC).
stop_earlier_cluster_record() {
  local spec="$1" plan_id="$2" name="$3" run="${4:--}" rerun="${5:-}" index ids id prefix ref filters subject
  local -a found=()
  prefix="${PULSAR_MANAGED_LABEL%managed}"
  ref=$(spec_reference "$spec")
  [ -n "$rerun" ] || rerun="./pulsar stop $ref"
  filters="name=^/$name\$|label=${prefix}launch-plan=$plan_id"
  subject="spec ${spec:0:12}'s service"
  if [ "$run" != - ]; then
    filters+="|label=${prefix}guard-run=$run"
    subject="guarded trial ${run:0:12} of spec ${spec:0:12}"
  fi
  if [ "$CLUSTER_TOPOLOGY_COUNT" -gt 1 ] && ! require_topology_ssh_trust >/dev/null 2>&1; then
    error_line "reaching the other nodes needs confirmed SSH trust; nothing was changed. Next: ./pulsar ssh-trust check"
    return 1
  fi
  for ((index = 0; index < CLUSTER_TOPOLOGY_COUNT; index++)); do
    ids=$(recorded_service_containers "$index" "$filters") \
      || { [ "$?" != 130 ] || return 130; stop_unobservable_error "$index" "$spec"; return 1; }
    while IFS= read -r id; do
      [ -z "$id" ] || found+=("${id:0:12} on $(human_node_name "$index")")
    done <<<"$ids"
  done
  if [ "${#found[@]}" -gt 0 ]; then
    # The sweep of stop --all then names no second time the container named here.
    EARLIER_REPORTED_IDS="${EARLIER_REPORTED_IDS:-} ${found[0]%% on *}"
    error_line "$subject was recorded under an earlier saved cluster, and its container ${found[0]} is still there. Pulsar does not remove containers of an earlier saved cluster, so nothing was removed and the record is kept. Next: remove that container with Docker on its node (docker rm -f ${found[0]%% on *}), then rerun $rerun"
    return 3
  fi
  # Machines the record names that are no longer in the saved cluster (left
  # out, or reinstalled with a new identity) were not looked at.
  local outside
  outside=$(python3 -c '
import sys
from model_library.state import Store
plan = Store(sys.argv[1]).get("service-plans", sys.argv[2]) or {}
members = set(sys.argv[3:])
names = [rank.get("hostname") or rank["node_id"] for rank in plan.get("ranks") or [] if rank["node_id"] not in members]
print(", ".join(dict.fromkeys(names)))
' "$PULSAR_MODEL_LIBRARY_DIR" "$plan_id" "${CLUSTER_NODE_IDS[@]}") || outside="the machines it names"
  local retired
  retired=$(retire_recorded_plan "$plan_id") || {
    if [ "$run" != - ]; then
      error_line "the guarded trial's service record could not be retired. Next: ./pulsar inventory"
    else
      error_line "the service record of spec ${spec:0:12} could not be retired. Next: ./pulsar inventory"
    fi
    return 1
  }
  local subject_lead="Spec ${spec:0:12}'s service" tail=""
  [ "$run" = - ] || subject_lead="Guarded trial ${run:0:12} of spec ${spec:0:12}" tail=" The trial's run directory keeps its own result."
  log "$subject_lead was recorded under an earlier saved cluster and has no container on any node of this one; $(retired_words "$retired" stale).$tail"
  if [ -n "$outside" ]; then
    # Read by stop --all's closing line, which then speaks for the saved cluster only.
    EARLIER_UNCHECKED=1
    warn "the record also names $outside, which $( [[ "$outside" == *,* ]] && echo are || echo is ) not in the saved cluster, so Pulsar did not check $( [[ "$outside" == *,* ]] && echo them || echo it ); a container of this service left there is not removed by Pulsar. Next: remove it with Docker on that machine"
  fi
}

# stop_recorded_service SPEC PLAN_ID — stop a service on the rank-to-node
# bindings its launch plan records: a guarded trial whose controller has
# exited, or an ordinary multi-node service recorded off the default node
# order. The caller holds the exclusive lifecycle lock; a running guarded
# controller holds it shared for its whole life, so holding it proves the
# controller is gone.
#
# A guarded trial's container is its recorded name with its guard-run,
# launch-plan, spec and rank labels, as the trial's own cleanup requires. An
# ordinary service's is the container with its recorded name on each recorded
# node, inspected by ID and removed only when it passes the ownership test
# (recorded_service_ownership); one with that name but another launch plan is
# not this service's, so it is left and named. Every recorded node is probed
# before anything is removed: an unobservable node, a changed membership,
# more than one match on a node, or a container of this plan that fails the
# ownership test removes nothing. Removal is by container ID; absence is then
# confirmed on every recorded node, and only this plan's service record is
# retired. Sets RECORDED_SERVICE_STOPPED=1 when it removed a container, and
# also ORDINARY_RECORDED_STOPPED=1 when that was an ordinary service. A record
# of an earlier saved cluster goes to stop_earlier_cluster_record, with RERUN
# (the third argument) and its return status. For a reviewed Flare stop,
# argument four lists full IDs in rank order, with empty slots for absent ranks.
stop_recorded_service() {
  local spec="${1:?spec required}" plan_id="${2:?launch plan required}" rerun="${3:-}" rows prefix
  local rank label node_id host name run plan spec_label topology index i ids removed=0 where trial_run=""
  local trial_topology="" changed subject meta probe verdict observed_plan flare=0 planned
  local -a indexes=() hosts=() filters_of=() absent_of=() found=() node_ids=() left=()
  prefix="${PULSAR_MANAGED_LABEL%managed}"
  rows=$(python3 -c '
import sys
from model_library.state import Store
from scripts.container_runtime import validate_plan
plan = validate_plan(Store(sys.argv[1]).get("service-plans", sys.argv[2]))
single = len(plan["ranks"]) == 1
for row in plan["ranks"]:
    # "-" marks a plan without a guarded run; a tab-separated read would drop an empty field.
    print("\t".join([str(row["rank"]), "single" if single else str(row["rank"]), row["node_id"],
                     row.get("hostname") or row["node_id"], plan["container_name"], plan.get("guard_run_id") or "-",
                     plan["plan_id"], plan["spec_id"], plan["topology_id"]]))
' "$PULSAR_MODEL_LIBRARY_DIR" "$plan_id") \
    || {
      [ "$?" != 130 ] || return 130
      error_line "cannot read the saved launch plan of spec ${spec:0:12}; nothing was removed"
      return 1
    }
  IFS=$'\t' read -r _ _ _ _ name run _ _ topology <<<"${rows%%$'\n'*}"
  # The loop's final read clears its fields. Preserve the recorded policy.
  if [[ "$name" = flare-cluster-* ]]; then flare=1; fi
  if [[ $# -ge 4 && ( $flare != 1 || $topology != "$CLUSTER_TOPOLOGY_ID" || -z $4 ) ]]; then
    error_line "The reviewed Flare service changed. Review it again."
    return 1
  fi
  if [ "$CLUSTER_TOPOLOGY_ID" != "$topology" ]; then
    if [ "$flare" = 1 ]; then
      error_line "Cannot verify the recorded Flare ring. The service record is kept. Check ./pulsar topology show"
      return 1
    fi
    stop_earlier_cluster_record "$spec" "$plan_id" "$name" "$run" "$rerun"
    return
  fi
  while IFS=$'\t' read -r rank label node_id host name run plan spec_label topology; do
    trial_run="$run"
    if [ "$run" != - ]; then subject="guarded trial ${run:0:12}"; else subject="spec ${spec:0:12}'s service"; fi
    index=""
    for i in "${!CLUSTER_NODE_IDS[@]}"; do [ "${CLUSTER_NODE_IDS[$i]}" != "$node_id" ] || index="$i"; done
    if [ -z "$index" ]; then
      error_line "$subject recorded rank $rank on $host, which is not in the confirmed membership; nothing was removed. Next: ./pulsar topology show"
      return 1
    fi
    indexes+=("$index"); hosts+=("$host (rank $rank)"); node_ids+=("$node_id")
    trial_topology="$topology"
    if [ "$run" != - ]; then
      filters_of+=("name=^/$name\$|label=${prefix}guard-run=$run|label=${prefix}launch-plan=$plan|label=${prefix}spec-id=$spec_label|label=${prefix}rank=$label")
      absent_of+=("${filters_of[-1]}")
    elif [ "$flare" = 1 ]; then
      filters_of+=("name=^/$name\$")
      absent_of+=("label=${prefix}launch-plan=$plan")
    else
      filters_of+=("name=^/$name\$")
      absent_of+=("name=^/$name\$|label=${prefix}launch-plan=$plan")
    fi
  done <<<"$rows"
  changed="confirmed membership changed while stop was running; the service record is kept. Next: ./pulsar topology show, then rerun ./pulsar stop $(spec_reference "$spec")"
  for i in "${!indexes[@]}"; do
    if [ "${indexes[$i]}" != 0 ] && ! require_topology_ssh_trust >/dev/null 2>&1; then
      error_line "reaching ${hosts[$i]} needs confirmed SSH trust; nothing was removed. Next: ./pulsar ssh-trust check"
      return 1
    fi
  done
  # Probe every recorded node before removing anything.
  for i in "${!indexes[@]}"; do
    recorded_node_still "${indexes[$i]}" "${node_ids[$i]}" "$trial_topology" \
      || { error_line "nothing was removed: $changed"; return 1; }
    ids=$(recorded_service_containers "${indexes[$i]}" "${filters_of[$i]}") \
      || { [ "$?" != 130 ] || return 130; stop_unobservable_error "${indexes[$i]}" "$spec"; return 1; }
    if [ "$flare" = 1 ]; then
      planned=$(recorded_service_containers "${indexes[$i]}" "${absent_of[$i]}") \
        || { [ "$?" != 130 ] || return 130; stop_unobservable_error "${indexes[$i]}" "$spec"; return 1; }
      if [ "$planned" != "$ids" ]; then
        error_line "Flare on ${hosts[$i]} has a different name or launch plan. No containers were removed."
        return 1
      fi
    fi
    if [ "$(printf '%s\n' "$ids" | grep -c .)" -gt 1 ]; then
      if [ "$trial_run" != - ]; then
        error_line "more than one container matches the guarded trial on ${hosts[$i]}; nothing was removed. Next: ./pulsar inventory"
      else
        error_line "more than one container matches $subject on ${hosts[$i]}; nothing was removed. Next: ./pulsar inventory"
      fi
      return 1
    fi
    if [ "$trial_run" = - ] && [ -n "$ids" ]; then
      probe=0
      meta=$(container_ownership_inspect_on_node "${indexes[$i]}" "$ids") || probe=$?
      [ "$probe" != 130 ] || return 130
      if [ "$probe" -eq 3 ]; then
        ids=""
      elif [ "$probe" -ne 0 ]; then
        stop_unobservable_error "${indexes[$i]}" "$spec"
        return 1
      else
        observed_plan=$(container_launch_plan_field "$meta") || {
          [ "$?" != 130 ] || return 130
          error_line "cannot read the launch plan label of container ${ids:0:12}; nothing was removed"
          return 1
        }
        if [ "$observed_plan" != "$plan_id" ]; then
          if [ "$flare" = 1 ]; then
            error_line "Flare on ${hosts[$i]} has a different launch plan. No containers were removed."
            return 1
          fi
          left+=("${ids:0:12} on ${hosts[$i]%% (*}")
          ids=""
        else
          verdict=$(recorded_service_ownership "$meta" "${indexes[$i]}") || return $?
          [ "$verdict" != none ] || verdict=$'refused\tis not judged by its record any more'
          if [ "$verdict" != owned ]; then
            error_line "container ${ids:0:12} on ${hosts[$i]%% (*} carries the launch plan of $subject, but it ${verdict#*$'\t'}; nothing was removed. Next: ./pulsar inventory"
            return 1
          fi
        fi
      fi
    fi
    found+=("$ids")
  done
  if [[ $# -ge 4 && $(IFS=,; printf '%s' "${found[*]}") != "$4" ]]; then
    error_line "The reviewed Flare containers changed. Review the service again."
    return 1
  fi
  for i in "${!indexes[@]}"; do
    [ -n "${found[$i]}" ] || continue
    recorded_node_still "${indexes[$i]}" "${node_ids[$i]}" "$trial_topology" \
      || { error_line "removed $removed container(s) before $changed"; return 1; }
    if [ "$flare" = 1 ]; then
      # Stop rank zero first. A peer may already have exited when its turn comes.
      docker_on_node "${indexes[$i]}" stop --time 60 "${found[$i]}" >/dev/null &&
          docker_on_node "${indexes[$i]}" rm "${found[$i]}" >/dev/null || {
        [ "$?" != 130 ] || return 130
        error_line "Flare shutdown failed on ${hosts[$i]}. The record is kept. Check inventory and retry stop."
        return 1
      }
    else
      docker_on_node "${indexes[$i]}" rm -f "${found[$i]}" >/dev/null || {
        [ "$?" != 130 ] || return 130
        error_line "removing container ${found[$i]:0:12} on ${hosts[$i]} failed; the service record is kept. Next: ./pulsar inventory, then rerun ./pulsar stop $(spec_reference "$spec")"
        return 1
      }
    fi
    removed=$((removed + 1))
  done
  # Confirm absence on every recorded node before retiring the service record.
  for i in "${!indexes[@]}"; do
    recorded_node_still "${indexes[$i]}" "${node_ids[$i]}" "$trial_topology" \
      || { error_line "removed $removed container(s) before $changed"; return 1; }
    probe=0
    ids=$(recorded_service_containers "${indexes[$i]}" "${absent_of[$i]}") || probe=$?
    if [[ $flare = 1 && $probe = 0 && -z $ids ]]; then
      ids=$(recorded_service_containers "${indexes[$i]}" "${filters_of[$i]}") || probe=$?
    fi
    [ "$probe" != 130 ] || return 130
    if [ "$probe" != 0 ] || [ -n "$ids" ]; then
      if [ "$trial_run" != - ]; then
        error_line "the guarded trial container on ${hosts[$i]} could not be confirmed absent; the service record is kept. Next: ./pulsar inventory, then rerun ./pulsar stop $(spec_reference "$spec")"
      else
        error_line "the container of $subject on ${hosts[$i]} could not be confirmed absent; the service record is kept. Next: ./pulsar inventory, then rerun ./pulsar stop $(spec_reference "$spec")"
      fi
      return 1
    fi
  done
  local retired
  retired=$(retire_recorded_plan "$plan_id") || {
    [ "$?" != 130 ] || return 130
    if [ "$trial_run" != - ]; then
      error_line "the guarded trial's service record could not be retired; its containers are stopped. Next: ./pulsar status $(spec_reference "$spec")"
    else
      error_line "the service record of spec ${spec:0:12} could not be retired; its containers are stopped. Next: ./pulsar status $(spec_reference "$spec")"
    fi
    return 1
  }
  if [[ $# -ge 4 && $retired = other ]]; then
    error_line "The Flare launch record changed. Check the service before retrying."
    return 1
  fi
  where=$(printf '%s, ' "${hosts[@]}"); where="${where%, }"
  if [ "$removed" -gt 0 ]; then
    RECORDED_SERVICE_STOPPED=1
    if [ "$trial_run" != - ]; then
      log "Stopped guarded trial ${trial_run:0:12} of spec ${spec:0:12} on $where: removed $removed container(s) and $(retired_words "$retired"). The trial's run directory keeps its own result."
    else
      ORDINARY_RECORDED_STOPPED=1
      log "Stopped spec ${spec:0:12} on $where: removed $removed container(s) and $(retired_words "$retired")."
    fi
  elif [ "$trial_run" != - ]; then
    log "Guarded trial ${trial_run:0:12} of spec ${spec:0:12} had no container left on $where; $(retired_words "$retired" stale). The trial's run directory keeps its own result."
  else
    log "Spec ${spec:0:12} had no container left on $where; $(retired_words "$retired" stale)."
  fi
  for i in "${!left[@]}"; do
    warn "left container ${left[$i]}: it has the name of spec ${spec:0:12}'s service but another launch plan, so it is not that service's. Next: ./pulsar inventory"
  done
}

# spec_reference SPEC_ID — how a suggested command names a spec: its 12-character
# prefix when that selects exactly one catalog spec, otherwise the complete ID
# (a candidate is not in the catalog, so a prefix would not resolve).
spec_reference() {
  local spec="$1" releases="${PULSAR_RELEASES_ROOT:-$REPO_DIR/releases}" matches
  if [[ "$spec" =~ ^[0-9a-f]{64}$ ]] && [ -f "$releases/$spec.json" ]; then
    matches=$(find "$releases" -maxdepth 1 -name "${spec:0:12}*.json" | wc -l)
    # return 0, not a bare return: called from an EXIT trap, a bare return
    # gives the status the shell is exiting with, and set -e ends the trap.
    [ "$matches" != 1 ] || { printf '%s\n' "${spec:0:12}"; return 0; }
  fi
  printf '%s\n' "$spec"
}

# stop_unobservable_error INDEX CONF [NODE_SELECTOR] — stop found a node it
# cannot observe before removing anything; say so, why, and what to run next.
# The retry keeps the operator's --node so it never widens the stop's scope.
stop_unobservable_error() {
  local index="$1" conf="$2" node_selector="${3:-}" selector
  selector=$(spec_reference "$conf")
  [ -z "$node_selector" ] || selector+=" --node $node_selector"
  error_line "stop did not run: $(human_node_name "$index") cannot be observed, so no container of $(conf_label_display "$conf") was removed. Stopping only the reachable nodes could strand a live rank. Next: ./pulsar topology check, then rerun ./pulsar stop $selector"
}

# Named stop by proven labels. Conf file is extra geometry when present.
# Every confirmed Docker endpoint is probed before mutation. An unobservable
# node blocks removal (a live rank could be stranded).
# Exit: 0 stopped or absent; 2 refused; 1 unobservable/operational; 130 interrupted.
# Sets STOP_NAMED_NOTHING_FOUND=1 when no matching service was running.
stop_named_service_by_labels() {
  local conf="${1:?conf required}" node_selector="${2:-}"
  local count index ids id meta probe=0 placement reason rank have_conf fields
  local -a found_indices=() found_ids=() found_ranks=()
  local filtered_indices=() filtered_ids=() i
  STOP_NAMED_NOTHING_FOUND=0
  load_cluster_topology || return 1
  count="$CLUSTER_TOPOLOGY_COUNT"
  [ "$count" -gt 0 ] || count=1

  for ((index = 0; index < count; index++)); do
    list_managed_container_ids_on_node "$index" >/dev/null || {
      [ "$?" != 130 ] || return 130
      stop_unobservable_error "$index" "$conf" "$node_selector"
      return 1
    }
  done

  for ((index = 0; index < count; index++)); do
    placement=$(single_node_key_for_index "$index") || return 1
    ids=$(list_managed_container_ids_on_node "$index") || {
      [ "$?" != 130 ] || return 130
      stop_unobservable_error "$index" "$conf" "$node_selector"
      return 1
    }
    for id in $ids; do
      [ -n "$id" ] || continue
      probe=0
      meta=$(container_ownership_inspect_on_node "$index" "$id") || probe=$?
      [ "$probe" != 130 ] || return 130
      if [ "$probe" -eq 3 ]; then
        continue
      fi
      if [ "$probe" -ne 0 ]; then
        stop_unobservable_error "$index" "$conf" "$node_selector"
        return 1
      fi
      fields=$(container_ownership_fields "$meta") || {
        [ "$?" != 130 ] || return 130
        warn "cannot read ownership of id=${id:0:12} on $(human_node_name "$index")"
        return 1
      }
      IFS=$'\t' read -r _ _ _ have_conf rank <<<"$fields"
      [ "$have_conf" = "$conf" ] || continue
      container_all_candidate_is_safe "$meta" "$placement" || {
        [ "$?" != 130 ] || return 130
        reason=$(container_all_refuse_reason "$meta" "$placement") || return $?
        warn "refusing $(conf_label_display "$conf") id=${id:0:12} on $(human_node_name "$index"): $reason"
        report_refused_leftover "$meta" "$(human_node_name "$index")"
        return 2
      }
      found_indices+=("$index")
      found_ids+=("$id")
      found_ranks+=("$rank")
    done
  done

  if [ -n "$node_selector" ]; then
    if [ "${#found_ranks[@]}" -gt 0 ]; then
      for rank in "${found_ranks[@]}"; do
        if [[ "$rank" =~ ^[0-9]+$ ]]; then
          warn "--node is only valid for one-node services"
          return 2
        fi
      done
    fi
    resolve_single_node_placement "$node_selector" || return 1
    if [ "${#found_indices[@]}" -gt 0 ]; then
      for i in "${!found_indices[@]}"; do
        if [ "${found_indices[$i]}" = "$SINGLE_NODE_INDEX" ]; then
          filtered_indices+=("${found_indices[$i]}")
          filtered_ids+=("${found_ids[$i]}")
        fi
      done
    fi
    found_indices=("${filtered_indices[@]+"${filtered_indices[@]}"}")
    found_ids=("${filtered_ids[@]+"${filtered_ids[@]}"}")
  fi

  if [ "${#found_ids[@]}" -eq 0 ]; then
    # After an ordinary service was stopped on its recorded nodes
    # (stop_recorded_service), nothing else is left; a guarded trial's stop
    # keeps this line, as it always printed it.
    [ "${ORDINARY_RECORDED_STOPPED:-0}" = 1 ] \
      || log "no stack-managed service is running for spec $conf; nothing to stop"
    STOP_NAMED_NOTHING_FOUND=1
    return 0
  fi

  for i in "${!found_ids[@]}"; do
    remove_safe_managed_id_on_node "${found_indices[$i]}" "${found_ids[$i]}" \
      || return
  done
  log "done"
  return 0
}

# earlier_cluster_leftover METADATA NODE — when ownership inspect METADATA is
# a Stack-managed container whose labels name an earlier saved cluster, say
# so, in the words of scripts/service_state.py, and return 0; otherwise print
# nothing and return 1.
earlier_cluster_leftover() {
  python3 -c '
import json, sys
from scripts.service_state import earlier_cluster_note, left_from_earlier_cluster
meta = json.loads(sys.argv[1])
if not left_from_earlier_cluster(meta.get("labels"), sys.argv[3]):
    raise SystemExit(1)
cid = str(meta.get("id") or "")
print("container", cid[:12], "on", sys.argv[2], "is", earlier_cluster_note(cid))
' "$1" "$2" "${CLUSTER_TOPOLOGY_ID:-}" 2>/dev/null
}

# report_refused_leftover METADATA NODE — after the sweep refused a container:
# one more warning when it is left from an earlier saved cluster, unless the
# record pass already named it (EARLIER_REPORTED_IDS). Counts such refusals in
# SWEEP_EARLIER_REFUSED and the others in SWEEP_OTHER_REFUSED.
report_refused_leftover() {
  local words id
  if words=$(earlier_cluster_leftover "$1" "$2"); then
    SWEEP_EARLIER_REFUSED=$((${SWEEP_EARLIER_REFUSED:-0} + 1))
    id=$(printf '%s' "$1" | python3 -c 'import json,sys; print(str(json.load(sys.stdin).get("id") or "")[:12])')
    case " ${EARLIER_REPORTED_IDS:-} " in *" $id "*) ;; *) warn "$words" ;; esac
  else
    SWEEP_OTHER_REFUSED=$((${SWEEP_OTHER_REFUSED:-0} + 1))
  fi
}

# Remove local --all candidates that are safe for head placement.
# Exit 0 all ok; 1 operational error; 2 refused candidate left intact; 130 interrupted.
# Operational error (1) is sticky: later refusals must not overwrite it.
remove_all_stack_managed_local() {
  local ids id meta conf rank reason rc=0 short probe fields
  ids=$(list_managed_container_ids_local) || {
    [ "$?" != 130 ] || return 130
    warn "local docker error listing managed containers"
    return 1
  }
  if [ -z "${ids//[$' \t\r\n']/}" ]; then
    log "no stack-managed containers on $(human_node_name 0)"
    return 0
  fi
  for id in $ids; do
    [ -n "$id" ] || continue
    probe=0
    meta=$(container_ownership_inspect_local "$id") || probe=$?
    [ "$probe" != 130 ] || return 130
    if [ "$probe" -eq 3 ]; then
      continue
    fi
    if [ "$probe" -ne 0 ]; then
      warn "local docker error inspecting managed id=${id:0:12}"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    fi
    fields=$(container_ownership_fields "$meta") || {
      [ "$?" != 130 ] || return 130
      warn "cannot read ownership of id=${id:0:12} on $(human_node_name 0)"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    }
    IFS=$'\t' read -r _ _ _ conf rank <<<"$fields"
    container_all_candidate_is_safe "$meta" "head" || {
      [ "$?" != 130 ] || return 130
      reason=$(container_all_refuse_reason "$meta" "head") || return $?
      warn "refusing managed candidate id=${id:0:12} on $(human_node_name 0): $reason"
      report_refused_leftover "$meta" "$(human_node_name 0)"
      rc=$(lifecycle_merge_rc "$rc" 2)
      continue
    }
    short="${id:0:12}"
    probe=0
    meta=$(container_ownership_inspect_local "$id") || probe=$?
    [ "$probe" != 130 ] || return 130
    if [ "$probe" -eq 3 ]; then
      continue
    fi
    if [ "$probe" -ne 0 ]; then
      warn "local docker error revalidating id=$short"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    fi
    container_all_candidate_is_safe "$meta" "head" || {
      [ "$?" != 130 ] || return 130
      reason=$(container_all_refuse_reason "$meta" "head") || return $?
      warn "refusing id=$short on $(human_node_name 0) after revalidation: $reason"
      report_refused_leftover "$meta" "$(human_node_name 0)"
      rc=$(lifecycle_merge_rc "$rc" 2)
      continue
    }
    log "removing stack-managed id=$short $(conf_label_display "$conf") rank=$rank on $(human_node_name 0)"
    "$PULSAR_DOCKER" rm -f "$id" >/dev/null || {
      [ "$?" != 130 ] || return 130
      warn "docker rm -f failed for id=$short"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    }
    container_id_absent_local "$id" || {
      [ "$?" != 130 ] || return 130
      warn "container id=$short still present or unverifiable after docker rm -f"
      rc=$(lifecycle_merge_rc "$rc" 1)
    }
  done
  return "$rc"
}

remove_all_stack_managed_remote() {
  local host="${1:?}" placement="${2:-worker}"
  local ids id meta conf rank reason rc=0 short remote_rm probe node fields
  # People read the node's hostname; SSH takes its address.
  node=$(human_node_name "$(placement_index_for_role "$placement" || echo 1)")
  ids=$(list_managed_container_ids_remote "$host") || {
    [ "$?" != 130 ] || return 130
    warn "remote host unreachable or Docker error listing managed containers on $node"
    return 1
  }
  if [ -z "${ids//[$' \t\r\n']/}" ]; then
    log "no stack-managed containers on $node"
    return 0
  fi
  for id in $ids; do
    [ -n "$id" ] || continue
    probe=0
    meta=$(container_ownership_inspect_remote "$host" "$id") || probe=$?
    [ "$probe" != 130 ] || return 130
    if [ "$probe" -eq 3 ]; then
      continue
    fi
    if [ "$probe" -ne 0 ]; then
      warn "Docker or SSH error inspecting managed id=${id:0:12} on $node"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    fi
    fields=$(container_ownership_fields "$meta") || {
      [ "$?" != 130 ] || return 130
      warn "cannot read ownership of id=${id:0:12} on $node"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    }
    IFS=$'\t' read -r _ _ _ conf rank <<<"$fields"
    container_all_candidate_is_safe "$meta" "$placement" || {
      [ "$?" != 130 ] || return 130
      reason=$(container_all_refuse_reason "$meta" "$placement") || return $?
      warn "refusing managed candidate id=${id:0:12} on $node: $reason"
      report_refused_leftover "$meta" "$node"
      rc=$(lifecycle_merge_rc "$rc" 2)
      continue
    }
    short="${id:0:12}"
    probe=0
    meta=$(container_ownership_inspect_remote "$host" "$id") || probe=$?
    [ "$probe" != 130 ] || return 130
    if [ "$probe" -eq 3 ]; then
      continue
    fi
    if [ "$probe" -ne 0 ]; then
      warn "Docker or SSH error revalidating id=$short on $node"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    fi
    container_all_candidate_is_safe "$meta" "$placement" || {
      [ "$?" != 130 ] || return 130
      reason=$(container_all_refuse_reason "$meta" "$placement") || return $?
      warn "refusing id=$short on $node after revalidation: $reason"
      report_refused_leftover "$meta" "$node"
      rc=$(lifecycle_merge_rc "$rc" 2)
      continue
    }
    log "removing stack-managed on $node id=$short $(conf_label_display "$conf") rank=$rank"
    remote_rm="docker rm -f $(printf '%q' "$id") >/dev/null"
    "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" "$remote_rm" || {
      [ "$?" != 130 ] || return 130
      warn "docker rm -f failed for id=$short on $node"
      rc=$(lifecycle_merge_rc "$rc" 1)
      continue
    }
    container_id_absent_remote "$host" "$id" || {
      [ "$?" != 130 ] || return 130
      warn "container id=$short still present or unverifiable on $node after docker rm -f"
      rc=$(lifecycle_merge_rc "$rc" 1)
    }
  done
  return "$rc"
}

# N-rank stale/replacement transaction. Probe and prove every existing rank,
# revalidate every immutable ID, then remove workers high-to-low and rank 0
# last. No mutation occurs after an unreachable/ambiguous initial probe.
# Exit 0 removed/absent; 1 operational error; 2 ownership/race refusal.
remove_stack_owned_cluster() {
  local conf="${1:?conf required}" cname="${2:?container required}"
  local nodes="${3:?node count required}"
  [ "$nodes" -gt 1 ] 2>/dev/null || {
    warn "remove_stack_owned_cluster requires NODES>1"
    return 2
  }
  require_cluster_nodes "$nodes" || return 1

  local -A ids=()
  local rank host meta rc reason present=0 container_id

  # Remote probes first: an unavailable rank must never permit head mutation.
  for ((rank = 1; rank < nodes; rank++)); do
    host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
    rc=0
    meta=$(container_ownership_inspect_remote "$host" "$cname") || rc=$?
    if [ "$rc" -eq 1 ]; then
      warn "rank $rank unreachable or Docker error on $host — not removing any rank"
      return 1
    fi
    if [ "$rc" -eq 0 ]; then
      if ! container_removal_is_proven "$meta" "$conf" "$rank" "$rank"; then
        reason=$(container_ownership_refuse_reason "$meta" "$conf" "$rank")
        warn "rank $rank ownership not proven for $cname on $host: $reason"
        return 2
      fi
      IFS=$'\t' read -r container_id _ < <(container_ownership_fields "$meta")
      ids["$rank"]="$container_id"
      present=$((present + 1))
    fi
  done

  rc=0
  meta=$(container_ownership_inspect_local "$cname") || rc=$?
  if [ "$rc" -eq 1 ]; then
    warn "local Docker error inspecting $cname — not removing any rank"
    return 1
  fi
  if [ "$rc" -eq 0 ]; then
    if ! container_removal_is_proven "$meta" "$conf" 0 0; then
      reason=$(container_ownership_refuse_reason "$meta" "$conf" 0)
      warn "rank 0 ownership not proven for $cname: $reason"
      return 2
    fi
    IFS=$'\t' read -r container_id _ < <(container_ownership_fields "$meta")
    ids[0]="$container_id"
    present=$((present + 1))
  fi

  if [ "$present" -eq 0 ]; then
    log "no existing cluster containers named $cname across $nodes ranks"
    return 0
  fi

  # Revalidate every ID before the first rm. Any disappearance/replacement is a
  # race and therefore an ownership refusal, not permission to continue.
  for ((rank = 1; rank < nodes; rank++)); do
    [ -n "${ids[$rank]:-}" ] || continue
    host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
    rc=0
    meta=$(container_ownership_inspect_remote "$host" "${ids[$rank]}") || rc=$?
    if [ "$rc" -eq 1 ]; then
      warn "rank $rank error revalidating $cname on $host"
      return 1
    fi
    if [ "$rc" -ne 0 ] \
        || ! container_removal_is_proven "$meta" "$conf" "$rank" "$rank"; then
      warn "rank $rank ownership changed while revalidating $cname"
      return 2
    fi
  done
  if [ -n "${ids[0]:-}" ]; then
    rc=0
    meta=$(container_ownership_inspect_local "${ids[0]}") || rc=$?
    if [ "$rc" -eq 1 ]; then
      warn "local Docker error revalidating rank 0 for $cname"
      return 1
    fi
    if [ "$rc" -ne 0 ] || ! container_removal_is_proven "$meta" "$conf" 0 0; then
      warn "rank 0 ownership changed while revalidating $cname"
      return 2
    fi
  fi

  for ((rank = nodes - 1; rank >= 1; rank--)); do
    [ -n "${ids[$rank]:-}" ] || continue
    host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
    log "removing rank $rank $cname id=${ids[$rank]:0:12} on $host"
    if ! "$PULSAR_SSH" "${PULSAR_SSH_FRESH_OPTS[@]}" -- "$host" \
      "docker rm -f $(printf '%q' "${ids[$rank]}") >/dev/null"; then
      warn "failed to remove rank $rank id=${ids[$rank]:0:12}"
      return 1
    fi
    if ! container_id_absent_remote "$host" "${ids[$rank]}"; then
      warn "rank $rank id=${ids[$rank]:0:12} remains after rm; rank 0 left intact"
      return 1
    fi
  done

  if [ -n "${ids[0]:-}" ]; then
    log "removing rank 0 $cname id=${ids[0]:0:12}"
    if ! "$PULSAR_DOCKER" rm -f "${ids[0]}" >/dev/null; then
      warn "failed to remove rank 0 id=${ids[0]:0:12}"
      return 1
    fi
    if ! container_id_absent_local "${ids[0]}"; then
      warn "rank 0 id=${ids[0]:0:12} remains after rm"
      return 1
    fi
  fi
  return 0
}

# Append VLLM_EXTRA_ARGS onto a named bash array using shlex (handles
# spaces/quotes). Bare word-split of VLLM_EXTRA_ARGS is intentionally avoided.
# Usage: append_vllm_extra_args DEST_ARRAY_NAME
#   VLLM_EXTRA_ARGS='--foo "bar baz"' append_vllm_extra_args CMD
append_vllm_extra_args() {
  local dest="${1:?append_vllm_extra_args: array name required}"
  [ -n "${VLLM_EXTRA_ARGS:-}" ] || return 0
  local line
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    eval "$dest+=(\"\$line\")"
  done < <(VLLM_EXTRA_ARGS="$VLLM_EXTRA_ARGS" python3 - <<'PY'
import os, shlex
for a in shlex.split(os.environ.get("VLLM_EXTRA_ARGS", "")):
    print(a)
PY
)
}

# Exact container name match (Docker --filter name= is substring — unsafe for
# conf prefixes like qwen3-1.7b vs qwen3-1.7b-2node).
# Usage: echo "$names_one_per_line" | filter_exact_container_name "$want"
filter_exact_container_name() {
  local want="$1"
  local n
  while IFS= read -r n; do
    [ -z "$n" ] && continue
    if [ "$n" = "$want" ]; then
      printf '%s\n' "$n"
    fi
  done
}

# True if a running container has this exact name (local docker).
container_running_exact() {
  local want="$1"
  "$PULSAR_DOCKER" ps --format '{{.Names}}' 2>/dev/null \
    | filter_exact_container_name "$want" | grep -q .
}
container_running_exact_remote() {
  local host="${1:?}" want="${2:?}"
  ssh_management "$host" \
    "docker ps --format '{{.Names}}'" 2>/dev/null \
    | filter_exact_container_name "$want" | grep -q .
}


# Validate targeted docker-inspect metadata without exposing container env.
# Labeled containers are authoritative. Unlabeled containers are accepted only
# as a transition path when their exact vLLM argv matches the selected profile.
container_metadata_matches_profile() {
  local metadata="$1" conf="$2" model="$3" served="$4" rank="${5:-}"
  printf '%s' "$metadata" | python3 -c '
import json
import sys

conf, model, served, rank, managed_key, conf_key, rank_key = sys.argv[1:]
meta = json.load(sys.stdin)
if not meta.get("running"):
    raise SystemExit(1)

labels = meta.get("labels") or {}
if str(labels.get(managed_key, "")).lower() == "true":
    ok = labels.get(conf_key) == conf
    if rank:
        ok = ok and labels.get(rank_key) == rank
    raise SystemExit(0 if ok else 1)

cmd = meta.get("cmd") or []
def value(flag):
    try:
        return cmd[cmd.index(flag) + 1]
    except (ValueError, IndexError):
        return None

ok = value("--model") == model and value("--served-model-name") == served
if rank:
    ok = ok and value("--node-rank") == rank
raise SystemExit(0 if ok else 1)
' "$conf" "$model" "$served" "$rank" \
    "$PULSAR_MANAGED_LABEL" "$PULSAR_CONF_LABEL" "$PULSAR_RANK_LABEL"
}

container_profile_owned_local() {
  local name="$1" conf="$2" model="$3" served="$4" rank="${5:-}"
  local format metadata
  format='{"running":{{json .State.Running}},"labels":{{json .Config.Labels}},"cmd":{{json .Config.Cmd}}}'
  metadata=$(docker inspect --format "$format" "$name" 2>/dev/null) || return 1
  container_metadata_matches_profile "$metadata" "$conf" "$model" "$served" "$rank"
}

container_profile_owned_remote() {
  local host="$1" name="$2" conf="$3" model="$4" served="$5" rank="${6:-}"
  local format metadata remote_cmd
  format='{"running":{{json .State.Running}},"labels":{{json .Config.Labels}},"cmd":{{json .Config.Cmd}}}'
  remote_cmd="docker inspect --format $(printf '%q' "$format") $(printf '%q' "$name")"
  metadata=$(ssh_management "$host" "$remote_cmd" 2>/dev/null) \
    || return 1
  container_metadata_matches_profile "$metadata" "$conf" "$model" "$served" "$rank"
}

container_profile_owned_worker() {
  local name="$1" conf="$2" model="$3" served="$4" rank="${5:-}"
  require_cluster_nodes 2 || return 1
  container_profile_owned_remote "${CLUSTER_NODE_SSH_HOSTS[1]}" \
    "$name" "$conf" "$model" "$served" "$rank"
}

# True only when every active rank of the selected exact profile is owned.
profile_service_is_stack_owned() {
  local conf="$1" selector="${2:-}" cname rank host
  cname=$(container_name_for "$conf" "$NODES")
  if [ "$NODES" -gt 1 ]; then
    require_cluster_nodes "$NODES" || return 1
    container_profile_owned_local "$cname" "$conf" "$MODEL" "$SERVED_NAME" 0 \
      || return 1
    for ((rank = 1; rank < NODES; rank++)); do
      host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
      container_profile_owned_remote "$host" "$cname" "$conf" \
        "$MODEL" "$SERVED_NAME" "$rank" || return 1
    done
    return 0
  fi
  profile_service_is_proven_running "$conf" "$selector"
}

# Strict loaded-state proof for memory exemptions. Unlike the transition
# classifier above, this accepts labels only; argv resemblance is insufficient.
profile_service_is_proven_running() {
  local conf="$1" selector="${2:-}" cname head_meta remote_meta rank_meta host role
  local head_rc=0 remote_rc=0 rank index
  cname=$(container_name_for "$conf" "$NODES")

  if [ "$NODES" -gt 1 ]; then
    require_cluster_nodes "$NODES" || return 1
    for ((rank = 0; rank < NODES; rank++)); do
      # Logical ranks follow the selected placement, which can have a remote
      # head or a local worker. An identical service elsewhere is not loaded
      # capacity on these nodes.
      index="${SERVING_NODE_INDEXES[$rank]:-$rank}"
      if [ "$index" -eq 0 ]; then
        container_running_exact "$cname" || return 1
      else
        host="${CLUSTER_NODE_SSH_HOSTS[$index]}"
        container_running_exact_remote "$host" "$cname" || return 1
      fi
      rank_meta=$(container_ownership_inspect_on_node "$index" "$cname") || return 1
      container_removal_is_proven "$rank_meta" "$conf" "$rank" "$index" || return 1
    done
    return 0
  fi

  resolve_single_node_placement "$selector" || return 1
  role="$SINGLE_NODE_KEY"
  if [ "$SINGLE_NODE_REMOTE" = 1 ]; then
    container_running_exact_remote "$SINGLE_NODE_SSH_HOST" "$cname" || return 1
    remote_rc=0
    remote_meta=$(container_ownership_inspect_remote "$SINGLE_NODE_SSH_HOST" "$cname") \
      || remote_rc=$?
    [ "$remote_rc" -eq 0 ] || return 1
    container_removal_is_proven "$remote_meta" "$conf" single "$role"
  else
    container_running_exact "$cname" || return 1
    head_meta=$(container_ownership_inspect_local "$cname") || head_rc=$?
    [ "$head_rc" -eq 0 ] || return 1
    container_removal_is_proven "$head_meta" "$conf" single "$role"
  fi
}

container_exists_exact() {
  local want="$1"
  docker ps -a --format '{{.Names}}' 2>/dev/null | filter_exact_container_name "$want" | grep -q .
}

# The check scripts share one exit convention: 0 pass, 1 the condition failed,
# 2 memory warning (memory check only), 3 the check could not run. The public
# image and model checks pass keep-usage, so their usage mistakes keep
# usage_die's status; in the memory check 2 is a warning, so its usage mistakes
# stay 3. A check script ends with check_result; any other
# failing exit, such as a die in a shared helper, is reported as 3, so a caller
# never reads a broken check as a missing image or a memory warning.
_check_exit() {
  local status=$?
  # An interrupt keeps its 128+signal status, even when a child caught the
  # signal and exited with it instead of being killed by it.
  if [ "$status" -gt 128 ] && [ "$status" -le 160 ]; then return; fi
  [ "$status" = 0 ] || [ -n "$CHECK_RESULT_EXIT" ] || exit 3
}
check_exit_convention() {
  CHECK_RESULT_EXIT="" CHECK_KEEPS_USAGE=0
  [ "${1:-}" != keep-usage ] || CHECK_KEEPS_USAGE=1
  trap _check_exit EXIT
}
check_result() { CHECK_RESULT_EXIT="$1"; exit "$1"; }

# engine_memory_refusal WHERE LOG_FILE — when a failed rank's container log
# (read before clean-up removed the container) holds the engine's own refusal
# for free GPU memory at its startup, as vLLM words it ("Free memory on device
# ... on startup is less than desired GPU memory utilization"), quote that line
# once with WHERE (the node and rank) and say what it means, on stderr. Start's
# own memory check is separate and unchanged. Returns 1 when the log has no
# such line.
# How many of a failed rank's last log lines Start reads for it: more than it
# shows, since the engine's error sits above the API server's own traceback.
ENGINE_LOG_LINES="${ENGINE_LOG_LINES:-400}"
engine_memory_refusal() {
  local where="$1" line
  line=$(grep -m1 -E 'Free memory on device .* on startup is less than desired GPU memory utilization' "$2" 2>/dev/null \
    | tr -d '\r') || return 1
  [ -n "$line" ] || return 1
  # From the exception's name when the line has one, without the log's prefix.
  case "$line" in *ValueError:*) line="ValueError:${line#*ValueError:}" ;; *) line="Free memory on device${line#*Free memory on device}" ;; esac
  printf 'engine on %s: %s\n' "$where" "$line" >&2
  printf '  The engine measures free GPU memory when it starts, and that reading varies from one start to the next, so a retry can pass.\n' >&2
}

# controller_holds_pinned_image — whether this machine's Docker holds the
# spec's pinned image (IMAGE) as the image check verifies it: its identity,
# the pinned repository@digest reference and arm64. Only then can image stage
# copy it from here without --pull. Read-only; any failure answers no.
controller_holds_pinned_image() {
  local raw
  raw=$("$PULSAR_DOCKER" image inspect --format '{{json .}}' "$IMAGE" 2>/dev/null) || return 1
  printf '%s' "$raw" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    raise SystemExit(1)
if isinstance(data, list) and len(data) == 1:
    data = data[0]
held = (isinstance(data, dict) and bool(data.get("Id")) and sys.argv[1] in (data.get("RepoDigests") or [])
        and data.get("Architecture") == "arm64")
raise SystemExit(0 if held else 1)
' "$IMAGE"
}

# Launch scripts recheck under their own locks just before launch. The image
# recheck runs first; with --replace the old service is removed before the
# memory recheck, which cannot count memory that service still holds.
require_launch_image_check() {
  local -a placement=()
  if [ "$NODES" = 1 ] && [ -n "${SINGLE_NODE_ID:-}" ]; then placement=(--node "$SINGLE_NODE_ID"); fi
  # A multi-node launch on named nodes rechecks those nodes.
  if [ "$NODES" -gt 1 ] && [ -n "${PLACEMENT_NODES:-}" ]; then placement=(--placement-nodes "$PLACEMENT_NODES"); fi
  "$REPO_DIR/scripts/check-image.sh" "$CONF_NAME" "${placement[@]}" || die "image verification failed before launch"
}

# LAUNCH_AFTER_REPLACE=1 marks a launch that already removed the previous
# service, so a refusal from here on says that nothing is running now.
# scripts/start_blockers.py adds the same sentence to blocker notes.
AFTER_REPLACE_NOTE="The previous service was already removed, so nothing is running for this spec now."
refuse_launch() {
  if [ "${LAUNCH_AFTER_REPLACE:-0}" = 1 ]; then die "$1. $AFTER_REPLACE_NOTE"; fi
  die "$1"
}

require_launch_memory_check() {
  local rc=0
  local -a placement=() memory_args=(--cold-start)
  if [ "$NODES" = 1 ] && [ -n "${SINGLE_NODE_ID:-}" ]; then placement=(--node "$SINGLE_NODE_ID"); fi
  if [ "$NODES" -gt 1 ] && [ -n "${PLACEMENT_NODES:-}" ]; then placement=(--placement-nodes "$PLACEMENT_NODES"); fi
  if [ -n "${PULSAR_MEMORY_ESTIMATE_JSON:-}" ]; then
    memory_args+=(--memory-estimate-frozen "$PULSAR_MEMORY_ESTIMATE_JSON")
  fi
  "$REPO_DIR/scripts/check-memory.sh" "$CONF_NAME" "${placement[@]}" "${memory_args[@]}" || rc=$?
  case "$rc" in
    0) ;;
    1)
      START_BLOCKER_SPEC="$CONF_NAME" start_blocker memory_insufficient
      refuse_launch "memory verification failed before launch" ;;
    2)
      if [ "${PULSAR_ACCEPT_MEMORY_WARN:-0}" != 1 ]; then
        START_BLOCKER_SPEC="$CONF_NAME" start_blocker memory_warning
        refuse_launch "memory warning requires --accept-memory-warn"
      fi ;;
    *)
      START_BLOCKER_SPEC="$CONF_NAME" start_blocker memory_check_failed
      refuse_launch "the memory check could not complete before launch" ;;
  esac
  resolve_library_hot_for_profile "$CONF_NAME"
}

# port_free PORT [SSH_HOST] — whether the service could bind PORT on the
# node: 0 free, 1 in use, 2 not checked (SSH or the probe failed; unknown is
# not in use). The probe binds as the engine and its API server do, with
# SO_REUSEADDR: a port whose last connections are only closing (TIME_WAIT,
# for about a minute after a Stop) is free, as it is for them; a live
# listener still holds it on Linux. Local and remote probes are the same.
port_free() {
  local port="${1:?}" host="${2:-}" rc=0
  local probe='import errno,socket,sys
s=socket.socket()
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
try:
    s.bind(("0.0.0.0",int(sys.argv[1])))
except OSError as error:
    sys.exit(10 if error.errno==errno.EADDRINUSE else 3)
s.close()'
  if [ -n "$host" ]; then
    ssh_management "$host" \
      "python3 -c $(printf '%q' "$probe") $(printf '%q' "$port")" >/dev/null 2>&1 || rc=$?
  else
    python3 -c "$probe" "$port" >/dev/null 2>&1 || rc=$?
  fi
  # Only the probe's own 10 means in use: Python's uncaught errors exit 1 and
  # SSH's own failures 255, and neither says anything about the port.
  case "$rc" in
    0) return 0 ;;
    10) return 1 ;;
    *) return 2 ;;
  esac
}

# container_state_exact NAME [SSH_HOST] — prints running, exited, absent, or
# unknown when the node or Docker cannot be observed.
container_state_exact() {
  local ref="${1:?}" host="${2:-}" out remote
  if [ -z "$host" ]; then
    if out=$("$PULSAR_DOCKER" inspect --type container --format '{{.State.Running}}' "$ref" 2>/dev/null); then
      [ "$out" = true ] && echo running || echo exited
    elif "$PULSAR_DOCKER" info >/dev/null 2>&1; then
      echo absent
    else
      echo unknown
    fi
    return 0
  fi
  remote="if out=\$(docker inspect --type container --format '{{.State.Running}}' $(printf '%q' "$ref") 2>/dev/null); then "
  remote+="printf '%s\\n' \"\$out\"; elif docker info >/dev/null 2>&1; then printf '%s\\n' ABSENT; "
  remote+="else printf '%s\\n' DOCKER_ERROR; fi"
  out=$(ssh_management "$host" "$remote" 2>/dev/null | head -n1 | tr -d '\r') || out=""
  case "$out" in
    true) echo running ;;
    false) echo exited ;;
    ABSENT) echo absent ;;
    *) echo unknown ;;
  esac
}
