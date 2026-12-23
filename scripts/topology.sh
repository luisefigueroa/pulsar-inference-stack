#!/usr/bin/env bash
# Operator topology boundary; discovery is never a serving action.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"

usage() {
  PYTHONPATH="$REPO_DIR/scripts${PYTHONPATH:+:$PYTHONPATH}" python3 - <<'PYHELP'
from terminal_format import TerminalWriter
writer = TerminalWriter()
writer.emit("Usage: pulsar topology COMMAND [options]", role="command")
for command, description in [
    ("setup [--candidate HOST ...]", "Guided first use: confirm membership, enroll SSH identity, then check readiness. Candidates apply only when no valid membership is saved; setup refuses them otherwise (exit 2)."),
    ("show [--json]", "Read saved membership; no live probes."),
    ("check [--json]", "Check all saved nodes and fabric without saving."),
    ("detect [--json] [--candidate HOST ...]", "Discover without changing membership or SSH trust."),
    ("configure [--candidate HOST ...] [--plan | --yes] [--accept-new-host-keys] [--remove-missing]", "Preview membership with --plan or explicitly save it. --remove-missing saves without confirmed nodes that did not answer; it never leaves out a node that answered."),
    ("forget [--plan] [--yes] [--json]", "Start over: remove saved membership, the generated SSH configuration and the saved observations of the cluster, after a private backup copy. Refused while a Pulsar service runs on a node that answers; model files, archives and records are kept."),
    ("menu", "Open the topology menu without probing; it needs a terminal with Gum."),
]:
    writer.emit(command, initial_indent="  ", subsequent_indent="    ", role="command")
    writer.emit(description, initial_indent="    ", subsequent_indent="    ")
writer.blank()
writer.emit("New SSH trust requires separate authorization. Existing low-level topology utilities remain available with their original arguments.")
PYHELP
}

# An address is input to discovery only. Neither entry point saves or trusts it.
read_candidate() {
  local candidate rc
  while true; do
    candidate=$(prompt_input "Management hostname or IP" "node-b or 192.0.2.20") || { rc=$?; return "$rc"; }
    case "$candidate" in
      ""|-*|*[!A-Za-z0-9._:@%+-]*) echo 'Enter one hostname or IP, without spaces or SSH options.' >&2 ;;
      *) printf '%s\n' "$candidate"; return 0 ;;
    esac
  done
}

# Shared by fresh setup and the menu's explicit membership reconfiguration.
# Candidate addresses live only in this interaction; discovery keeps its normal
# strict SSH policy. A successful preview is not permission to save membership.
review_candidates() {
  REVIEW_CANDIDATES=("$@")
  local detected choice rc candidate i joined
  local path="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Review discovered machines}" focus="" start=""
  local -a labels actions added kept
  local add="Add a machine by hostname or IP" remove="Remove an added address"
  local review="Continue to membership review" help="Machine still missing? SSH help"
  if [ "${_PULSAR_MANAGE_MACHINES:-0}" = 1 ]; then
    add="Look for a machine by address…" remove="Remove an added address…"
    review="Review membership" help="SSH help"
  fi
  while true; do
    # Detect names this review's choices instead of the CLI's next steps.
    # Inside guided setup, discovery also leaves its document for step 3.
    if _PULSAR_SETUP_REVIEW=1 _PULSAR_SETUP_DISCOVERY="${SETUP_DISCOVERY:-}" "$0" detect "${REVIEW_CANDIDATES[@]}"; then
      detected=1
    else
      rc=$?; keep_interrupt "$rc" || return 130
      detected=0
    fi
    while true; do
      # REVIEW_CANDIDATES holds --candidate ADDRESS pairs.
      added=()
      for ((i = 1; i < ${#REVIEW_CANDIDATES[@]}; i += 2)); do added+=("${REVIEW_CANDIDATES[$i]}"); done
      echo
      {
        echo "Check that every machine you intend to use is listed. Added addresses are kept for retries until you leave this review."
        if [ "${#added[@]}" -gt 0 ]; then
          joined=$(printf '%s, ' "${added[@]}")
          printf '\nAdded: %s\n' "${joined%, }"
        fi
      } | python3 "$REPO_DIR/scripts/terminal_format.py"
      labels=("$add")
      actions=(add)
      if [ "${#added[@]}" -gt 0 ]; then
        labels+=("$remove")
        actions+=(remove)
      fi
      labels+=("Retry discovery" "$help" "Back")
      actions+=(retry help back)
      if [ "$detected" = 1 ]; then
        labels=("$review" "${labels[@]}")
        actions=(continue "${actions[@]}")
      elif [ "${_PULSAR_MANAGE_MACHINES:-0}" = 1 ]; then
        # A failed retry must not leave Retry discovery selected.
        focus=back
      fi
      [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
      choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" \
        choose_index "Review discovered machines" "${labels[@]}") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 1; }
      [ -z "$path" ] || focus=${actions[$choice]}
      case "${actions[$choice]}" in
        continue) return 0 ;;
        add)
          if candidate=$(read_candidate); then
            for i in "${added[@]}"; do
              [ "$i" != "$candidate" ] || { echo "$candidate is already added."; continue 2; }
            done
            REVIEW_CANDIDATES+=(--candidate "$candidate")
            break
          else
            rc=$?; keep_interrupt "$rc" || return 130
          fi ;;
        remove)
          # Discovery reruns without the chosen address; the others stay.
          choice=$(_UI_MENU_PATH="${path:+$path › Remove which added address?}" \
            choose_index "Remove which added address?" "${added[@]}" "Back") \
            || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; continue; }
          [ "$choice" -lt "${#added[@]}" ] || continue
          kept=()
          for i in "${!added[@]}"; do
            [ "$i" = "$choice" ] || kept+=(--candidate "${added[$i]}")
          done
          REVIEW_CANDIDATES=("${kept[@]+"${kept[@]}"}")
          break ;;
        retry) break ;;
        help)
          python3 "$REPO_DIR/scripts/terminal_format.py" <<'SSHHELP'
A missing machine can mean an address, network, SSH login or host-key problem. Discovery cannot reliably tell these apart.

Check its management hostname or IP and normal key-based SSH access with: ssh -o StrictHostKeyChecking=ask HOST

If OpenSSH presents a new host key, compare its fingerprint with an independently trusted source, such as the machine's console or its administrator, before accepting it. A changed key needs the same independent verification; do not bypass the warning.

Then return here and choose Retry discovery. Pulsar asks separately before it records SSH identities. This confirmation does not establish initial OpenSSH trust.
SSHHELP
          ;;
        back) return 1 ;;
      esac
    done
  done
}

# with_effect LABEL EFFECT: "LABEL (EFFECT)" where the whole choice fits the
# menu's width, else LABEL, so Gum never cuts the effect in half. The recipe
# menu follows the same rule.
with_effect() {
  local columns text="$1 ($2)"
  columns=$(_ui_terminal_columns) || columns=84
  if [ "${#text}" -le "$((columns - 2))" ]; then printf '%s\n' "$text"; else printf '%s\n' "$1"; fi
}

# Change membership…: every action here asks before it saves anything.
change_membership() {
  local choice rc selected="" path="${TOPOLOGY_PATH:+$TOPOLOGY_PATH › Change membership}"
  while true; do
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" \
      choose_index "Change membership" "$(with_effect "First-use setup" "asks before saving")" \
      "$(with_effect "Configure membership or add a machine" "asks before saving")" \
      "$(with_effect "Enroll SSH trust" "asks before saving")" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    rc=0
    case "$choice" in
      0) PULSAR_MENU_PARENT="${path:+$path › First-use setup}" "$0" setup || rc=$? ;;
      1)
        if PULSAR_MENU_PARENT="$path" review_candidates; then
          # Configure can be cancelled. Enrollment stays a separate choice.
          "$0" configure "${REVIEW_CANDIDATES[@]}" || rc=$?
        else
          rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"
          rc=0
        fi ;;
      2) "$REPO_DIR/scripts/topology-ssh-trust.sh" enroll || rc=$? ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ -n "$path" ] || return "$rc"
    selected=$choice
  done
}

# Cluster's machine tasks share the discovery review, configuration and
# fingerprint review used by guided setup. The standalone menu stays separate.
manage_machines() {
  local path="$PULSAR_MENU_PARENT › Manage machines" choice rc candidate selected=0
  local -a candidates=()
  while true; do
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" \
      choose_index "Manage machines" "Show saved machines" "Check machines and network" \
        "Discover machines…" "Look for a machine by address…" "Review membership changes…" \
        "Check SSH identities" "Record SSH identities…" "Run guided setup…" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    selected=$choice rc=0
    case "$choice" in
      # Even one machine can scroll out of view when the menu returns.
      0) _UI_PAGER_LINES=0 page_output "" "$0" show || rc=$? ;;
      1) _UI_PAGER_LINES=0 page_output "Checking machines and network…" "$0" check || rc=$? ;;
      2|3)
        candidates=()
        if [ "$choice" = 3 ]; then
          candidate=$(read_candidate) || { rc=$?; keep_interrupt "$rc" || return 130; continue; }
          candidates=(--candidate "$candidate")
        fi
        # A declined save returns to the same candidate list. Only a
        # completed save returns to Home to reread membership and trust.
        while true; do
          PULSAR_MENU_PARENT="$path" review_candidates "${candidates[@]}" || { rc=$?; break; }
          rc=0
          _PULSAR_SETUP_CONFIGURE=1 "$0" configure "${REVIEW_CANDIDATES[@]}" || rc=$?
          [ "$rc" -ne 0 ] || return 90
          [ "$rc" = 125 ] || break
          candidates=("${REVIEW_CANDIDATES[@]}")
        done ;;
      4)
        # Configure shows a fresh proposal and asks before it saves.
        _PULSAR_SETUP_CONFIGURE=1 "$0" configure || rc=$?
        [ "$rc" -ne 0 ] || return 90 ;;
      5) _UI_PAGER_LINES=0 page_output "Checking SSH identities…" "$REPO_DIR/scripts/topology-ssh-trust.sh" check || rc=$? ;;
      6) "$REPO_DIR/scripts/topology-ssh-trust.sh" enroll || rc=$? ;;
      7)
        PULSAR_MENU_PARENT="$path › Run guided setup" "$0" setup || rc=$?
        keep_interrupt "$rc" || return 130
        return 90 ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

action="${1:---help}"; [ $# = 0 ] || shift
case "$action" in
  --help|-h|help) usage; exit 0 ;;
  setup)
    setup_detect_flags=()
    setup_configure_flags=()
    while [ $# -gt 0 ]; do
      case "$1" in
        --candidate)
          [ -n "${2:-}" ] || { usage >&2; exit 2; }
          setup_detect_flags+=("$1" "$2")
          shift
          ;;
        --accept-new-host-keys) setup_configure_flags+=("$1") ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
      esac
      shift
    done
    # Setup reuses valid saved membership and never adds a machine to it. An
    # explicit address would be ignored by a successful run, so it is refused
    # before anything runs, with or without a terminal.
    if [ "${#setup_detect_flags[@]}" -gt 0 ]; then
      . "$REPO_DIR/scripts/lib.sh"
      if [ -e "$CLUSTER_TOPOLOGY_FILE" ] && "$0" show >/dev/null 2>&1; then
        rejected=()
        for ((i = 1; i < ${#setup_detect_flags[@]}; i += 2)); do rejected+=("${setup_detect_flags[$i]}"); done
        hosts=$(printf '%s, ' "${rejected[@]}"); hosts=${hosts%, }
        candidate_args=$(printf -- '--candidate %s ' "${rejected[@]}"); candidate_args=${candidate_args% }
        {
          verb=was; [ "${#rejected[@]}" -eq 1 ] || verb=were
          printf "error: setup doesn't add machines to saved membership; %s %s not added.\n" "$hosts" "$verb"
          printf '  To add a machine, run ./pulsar topology configure %s\n' "$candidate_args"
          printf '  or choose Cluster… → Manage machines… → Look for a machine by address…\n'
          printf '  To discover without saving, run ./pulsar topology detect %s\n' "$candidate_args"
        } >&2
        exit 2
      fi
    fi
    # Its confirmations draw with Gum; without it, run the steps separately.
    . "$REPO_DIR/scripts/ui.sh"
    require_gum "guided setup" "./pulsar topology detect" "review the machines found; saves nothing" \
      "./pulsar topology configure --yes" "then save the membership you reviewed" \
      "./pulsar ssh-trust enroll --yes" "then enroll SSH trust for it"
    ui_keep_styles
    . "$REPO_DIR/scripts/lib.sh"
    STEPS_TOOL="$REPO_DIR/scripts/setup_steps.py"
    SETUP_WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-setup.XXXXXX")
    trap 'rm -rf -- "$SETUP_WORK"' EXIT
    FINDINGS="$SETUP_WORK/findings"
    : >"$FINDINGS"
    setup_from_home=0
    if [[ ${PULSAR_MENU_PARENT:-} = "Home › "* ]]; then
      setup_from_home=1
      _PULSAR_MANAGE_MACHINES=1
    fi
    step() {
      local title="$2"
      if [ "$setup_from_home" = 1 ]; then
        case "$1" in
          1) title="Identify this machine" ;;
          2) title="Discover and review machines" ;;
          3) title="Check machine requirements" ;;
          4) title="Review and save membership" ;;
          5) title="Review and record SSH identities" ;;
        esac
      fi
      python3 "$STEPS_TOOL" step "$1" "$title"
    }
    # Step 1: this machine's platform (Docker, GPU, RoCE links) and its
    # prerequisites, each with its fix. A missing prerequisite never blocks.
    this_machine() {
      probe_node_json_for_rank 0 >"$SETUP_WORK/local.json" 2>/dev/null \
        || { keep_interrupt || return 130; rm -f "$SETUP_WORK/local.json"; }
      probe_node_json_for_rank 0 --prerequisites-only >"$SETUP_WORK/local-prerequisites.json" 2>/dev/null \
        || { keep_interrupt || return 130; rm -f "$SETUP_WORK/local-prerequisites.json"; }
      # The probe names this machine as discovery does; the shell's name is the fallback.
      python3 "$STEPS_TOOL" machine "$(hostname -s 2>/dev/null || hostname)" --this-machine \
        --probe "$SETUP_WORK/local.json" --prerequisites "$SETUP_WORK/local-prerequisites.json" --findings "$FINDINGS"
    }
    # Step 3: each machine discovery found, with discovery's strict SSH
    # policy. Discovery verified its Docker, GPU and links; this asks for its
    # prerequisites, which never decide whether it can be a member.
    each_machine() {
      local discovery="$1" ssh_host name answer rows
      : >"$FINDINGS.machines"
      # Read the complete list before checking a machine. An interrupted
      # list must not appear to have passed all prerequisite checks.
      rows=$(python3 "$STEPS_TOOL" machines "$discovery") || return $?
      while IFS=$'\t' read -r ssh_host name; do
        [ -n "$ssh_host" ] || continue
        answer="$SETUP_WORK/prerequisites-$ssh_host.json"
        "$PULSAR_SSH" -o StrictHostKeyChecking=yes -o UpdateHostKeys=no "${PULSAR_SSH_OPTS[@]}" -- "$ssh_host" \
          "$(probe_node_remote_python_command "$ssh_host" --prerequisites-only)" \
          <"$REPO_DIR/scripts/probe-node.py" >"$answer" 2>/dev/null \
          || { keep_interrupt || return 130; rm -f "$answer"; }
        python3 "$STEPS_TOOL" machine "$name" --discovered --prerequisites "$answer" --findings "$FINDINGS.machines"
      done <<<"$rows"
      [ -s "$FINDINGS.machines" ] || echo '  Every other machine has its prerequisites.'
    }
    setup_complete() {
      local path="$PULSAR_MENU_PARENT › Setup complete" selected=1 choice rc
      while true; do
        choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$selected" \
          choose_index "Setup complete" "Archive location… (optional)" "Back") \
          || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
        [ "$choice" = 0 ] || return 0
        selected=$choice rc=0
        # Do not turn a value read from .env into a process override.
        (
          [ "${_pulsar_cold_root_process_defined:-0}" = 1 ] || unset PULSAR_COLD_ROOT
          PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" configure archive-root menu
        ) || rc=$?
        [[ $rc != 90 && $rc != 130 ]] || return "$rc"
      done
    }
    finish() {
      local rc="$1"
      cat "$FINDINGS.machines" >>"$FINDINGS" 2>/dev/null || true
      echo
      if [[ $setup_from_home = 1 && $rc = 0 ]]; then
        page_output "" python3 "$STEPS_TOOL" summary --findings "$FINDINGS" || exit $?
        setup_complete || exit $?
      else
        python3 "$STEPS_TOOL" summary --findings "$FINDINGS"
      fi
      exit "$rc"
    }
    python3 "$REPO_DIR/scripts/terminal_format.py" --text <<'INTRO'
Set up this cluster: 1. this machine, 2. find the machines, 3. check each machine, 4. save, 5. identities. Pulsar checks every prerequisite and says how to fix it; it installs nothing.
INTRO
    if [ ! -e "$CLUSTER_TOPOLOGY_FILE" ]; then
      step 1 "This machine"
      this_machine
      while true; do
        step 2 "Find the machines"
        echo 'No saved membership. Detecting candidates without saving first.'
        # Leaving the review ends setup without membership, which is not success.
        rm -f "$SETUP_WORK/discovery.json"
        SETUP_DISCOVERY="$SETUP_WORK/discovery.json" review_candidates "${setup_detect_flags[@]}" || {
          rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
          echo 'Setup stopped before saving cluster membership.'
          exit 1
        }
        setup_detect_flags=("${REVIEW_CANDIDATES[@]}")
        step 3 "Check each machine"
        each_machine "$SETUP_WORK/discovery.json"
        step 4 "Save"
        # Standalone configure keeps exit 0 for a declined save. The menus
        # request a distinct cancellation result because file existence
        # cannot tell a save from a concurrent writer after a declined prompt.
        if _PULSAR_SETUP_CONFIGURE=1 "$0" configure \
            "${setup_detect_flags[@]}" "${setup_configure_flags[@]}"; then
          break
        else
          rc=$?
          keep_interrupt "$rc" || exit 130
          if [ "$rc" != 125 ]; then
            echo 'Configuration did not complete. Review the error above before retrying.'
          fi
        fi
      done
    elif "$0" show >/dev/null 2>&1; then
      step 1 "This machine"
      this_machine
      : >"$FINDINGS.machines"
      python3 "$REPO_DIR/scripts/terminal_format.py" --text <<'SAVED'

Steps 2 to 4: membership is already saved, so setup uses it and adds no machine. Check cluster health, under Cluster…, checks every node's prerequisites.
SAVED
    else
      rc=$?; keep_interrupt "$rc" || exit 130
      "$0" show || { rc=$?; keep_interrupt "$rc" || exit 130; }
      echo 'Saved membership is invalid. Running diagnostic discovery without replacing it.'
      "$0" detect "${setup_detect_flags[@]}" || { rc=$?; keep_interrupt "$rc" || exit 130; }
      echo 'Saved membership was not changed. To start over, run ./pulsar topology forget; it keeps a private backup copy.'
      exit 1
    fi
    # A cancelled configuration, invalid membership or failed enrollment cannot
    # fall through to a success message or trigger a model operation.
    step 5 "Identities"
    "$0" show || exit $?
    if "$REPO_DIR/scripts/topology-ssh-trust.sh" check; then
      :
    else
      rc=$?; keep_interrupt "$rc" || exit 130
      echo 'SSH enrollment is missing or needs attention. Review the identities before confirming enrollment.'
      "$REPO_DIR/scripts/topology-ssh-trust.sh" enroll || exit $?
      "$REPO_DIR/scripts/topology-ssh-trust.sh" check || exit $?
    fi
    if "$0" check; then
      finish 0
    else
      rc=$?; keep_interrupt "$rc" || exit 130
    fi
    echo 'Saved membership is not ready. Running diagnostic discovery without saving.'
    "$0" detect "${setup_detect_flags[@]}" || { rc=$?; keep_interrupt "$rc" || exit 130; }
    echo 'Saved membership was not changed. Review discovery before explicit topology configure.'
    exit 1 ;;
  menu)
    [ $# = 0 ] || { echo "error: the topology menu is interactive; use ./pulsar topology show --json" >&2; exit 2; }
    . "$REPO_DIR/scripts/ui.sh"
    require_gum "the topology menu" "./pulsar topology show" "saved cluster membership" \
      "./pulsar topology check" "check saved nodes and fabric" "./pulsar topology setup" "guided setup" \
      "./pulsar topology detect" "discover machines; saves nothing" "./pulsar topology configure" "save membership"
    ui_keep_styles
    if [[ ${_PULSAR_MANAGE_MACHINES:-0} = 1 && -n ${PULSAR_MENU_PARENT:-} ]]; then
      manage_machines
      exit $?
    fi
    # Each action runs as a child and returns here; Back leaves this menu.
    # Saved membership and the check's report open in the pager when long.
    # Each choice says what it does to the nodes: reads saved records, checks
    # the nodes now, or asks before saving; the saving ones are grouped under
    # Change membership…. The frame shows saved membership (no probes) on
    # entry and again only when an action changed it, so it never buries an
    # action's output. The saved document decides that, not the frame's text,
    # whose ages change on their own.
    TOPOLOGY_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Cluster topology}"
    shown_saved="" selected=""
    while true; do
      saved=$("$0" show --json 2>/dev/null) || true
      if [ -n "$saved" ] && [ "$saved" != "$shown_saved" ]; then
        columns=$(_ui_terminal_columns) || columns=84
        frame=$(printf '%s\n' "$saved" | COLUMNS=$((columns > 36 ? columns - 4 : 32)) \
          python3 "$REPO_DIR/scripts/topology_actions.py" summary - 2>/dev/null) || frame=""
        if [ -n "$frame" ]; then
          printf '%s\n' "$frame" | emit_frame
          shown_saved=$saved
        fi
      fi
      choice=$(_UI_MENU_PATH="$TOPOLOGY_PATH" PULSAR_CHOOSE_DEFAULT="$selected" \
        choose_index "Cluster topology" "$(with_effect "Show saved membership" "saved, no probes")" \
        "$(with_effect "Check saved nodes and fabric" "checks nodes now")" \
        "$(with_effect "Check SSH trust" "checks nodes now")" \
        "$(with_effect "Detect cluster candidates" "checks nodes now")" "Change membership…" "Back") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
      [ -z "$TOPOLOGY_PATH" ] || selected=$choice
      set +e
      case "$choice" in
        0) page_output "" "$0" show ;;
        1) page_output "Checking saved nodes and fabric…" "$0" check ;;
        2) "$REPO_DIR/scripts/topology-ssh-trust.sh" check ;;
        3) "$0" detect ;;
        4) change_membership ;;
        *) exit 0 ;;
      esac
      rc=$?
      set -e
      [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
      echo
    done ;;
  detect|configure)
    flags=()
    while [ $# -gt 0 ]; do
      case "$1" in
        --candidate) [ -n "${2:-}" ] || { usage >&2; exit 2; }; flags+=("$1" "$2"); shift ;;
        --json) [ "$action" = detect ] || { usage >&2; exit 2; }; flags+=("$1") ;;
        --plan|--yes|-y|--accept-new-host-keys|--remove-missing) [ "$action" = configure ] || { usage >&2; exit 2; }; flags+=("$1") ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
      esac
      shift
    done
    [ "$action" != configure ] || flags+=(--write-topology)
    exec "$REPO_DIR/scripts/detect-fabric.sh" "${flags[@]}" ;;
  forget) exec "$REPO_DIR/scripts/topology-forget.sh" "$@" ;;
  show|check) ;;
  *) exec python3 "$REPO_DIR/scripts/topology_manifest.py" "$action" "$@" ;;
esac

json=()
case "$*" in
  "") ;;
  --json) json=(--json) ;;
  --help|-h) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac
. "$REPO_DIR/scripts/lib.sh"
tool="$REPO_DIR/scripts/topology_actions.py"
if [ "$action" = show ]; then
  exec python3 "$tool" show "$CLUSTER_TOPOLOGY_FILE" "${json[@]}"
fi
# Validate before any probes. Missing and invalid state produce structured output.
if ! python3 "$tool" show "$CLUSTER_TOPOLOGY_FILE" --json >/dev/null; then
  exec python3 "$tool" show "$CLUSTER_TOPOLOGY_FILE" "${json[@]}"
fi
. "$REPO_DIR/scripts/topology-probes.sh"
temporary=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-topology-check.XXXXXX")
trap 'rm -rf -- "$temporary"' EXIT
if load_cluster_topology; then
  for ((rank=0; rank<CLUSTER_TOPOLOGY_COUNT; rank++)); do
    if [ "$rank" = 0 ]; then
      probe_node_json_for_rank "$rank" >"$temporary/rank-$rank.json" 2>/dev/null || rm -f "$temporary/rank-$rank.json"
    else
      host="${CLUSTER_NODE_SSH_HOSTS[$rank]}"
      topology_control_ssh "$host" "${CLUSTER_NODE_CONTROL_IPS[$rank]}" \
        "$(probe_node_remote_python_command "$host")" <"$REPO_DIR/scripts/probe-node.py" \
        >"$temporary/rank-$rank.json" 2>/dev/null || rm -f "$temporary/rank-$rank.json"
    fi
  done
  topology_check_fabric "$CLUSTER_TOPOLOGY_FILE" "$temporary/fabric-failures" || touch "$temporary/fabric-failed"
  touch "$temporary/fabric-checked"
else
  touch "$temporary/configuration-error"
fi
python3 "$tool" check "$CLUSTER_TOPOLOGY_FILE" --observations "$temporary" "${json[@]}"
