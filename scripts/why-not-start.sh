#!/usr/bin/env bash
# Why will a model not start? (Help and troubleshooting…): pick a model, run
# Start's checks without starting, and show each blocker with its fix as a
# choice. The model is picked from the Serve list's cards, read from saved
# records only; a one-node recipe asks which machine, as Serve a model… does.
# Each check runs one dry run or uses a captured result. Recovery opens
# existing checks and menus. Only explicit choices can change a machine
# record. Diagnosis cannot approve a replacement, transfer or memory retry.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"
require_gum "Why will a model not start?" \
  "./pulsar models list" "the recipes and their saved state" \
  "./pulsar start SPEC --dry-run" "Start's checks without starting; each blocker names its fix" \
  "./pulsar topology check" "check the cluster's nodes and links" \
  "./pulsar doctor" "diagnostics with every node's prerequisites" \
  "./pulsar inventory" "what runs on the nodes"
ui_keep_styles

WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-why.XXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
serve_plan() { python3 -m scripts.serve_plan "$@" --repo-root "$REPO_DIR" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"}; }
reasons() { python3 -m scripts.start_reasons "$@" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"}; }
text() { python3 -m scripts.terminal_format --text; }
same_as() { python3 -m scripts.terminal_format --same-as "$1"; }
TITLE="Why will a model not start?"
SELECTED_SPEC="" CAPTURE="" CAPTURE_RC=0 FROM_ATTEMPT=0
PLAN_CHECK=() PLAN_OPTIONS=()
if [ "$#" != 0 ]; then
  [[ $1 = --selected-spec && ${2:-} =~ ^[a-f0-9]{64}$ && -n ${PULSAR_MENU_PARENT:-} ]] || exit 2
  SELECTED_SPEC=$2
  shift 2
  if [[ ( ${1:-} = --from-plan || ${1:-} = --from-attempt ) && $# = 5 && $5 =~ ^[0-9]+$ ]]; then
    [ "$1" != --from-attempt ] || FROM_ATTEMPT=1
    PLAN_CHECK=(--from-plan "$2" --node "$3" --diagnosis)
    PLAN_OPTIONS=(--from-plan)
    host=$3 CAPTURE=$4 CAPTURE_RC=$5
    shift 5
  fi
  [ "$#" = 0 ] || exit 2
fi
[ -z "${PULSAR_MENU_PARENT:-}" ] || TITLE="Diagnose startup problems"
WHY_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › $TITLE}"

CATALOG=$("$REPO_DIR/pulsar" models list --json) || {
  keep_interrupt || exit 130
  printf '\n✗ The catalog could not be read; the reason is above.\n'
  wait_continue "Catalog error" || exit $?
  exit 0
}

# The Serve list's cards, as KIND<TAB>TEXT lines (serve_plan.py list).
CARD_IDS=() CARD_OPTIONS=()
read_cards() {
  local line kind body heading=""
  CARD_IDS=() CARD_OPTIONS=() CARD_QUERY="" CARD_COUNTS=()
  while IFS= read -r line; do
    kind=${line%%$'\t'*} body=${line#*$'\t'}
    case "$kind" in
      search) CARD_QUERY=$body ;;
      machines) CARD_COUNTS+=("$body") ;;
      heading) heading=$body ;;
      spec) CARD_IDS+=("${body%%$'\t'*}"); CARD_OPTIONS+=("${heading:+$heading$'\n'}${body#*$'\t'}"); heading="" ;;
      line) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n'"$body" ;;
      gap) [ "${#CARD_OPTIONS[@]}" -eq 0 ] || CARD_OPTIONS[-1]+=$'\n' ;;
    esac
  done
}

# Selected recipes pass stable node IDs to both Start and the planner.
# The standalone screen uses its existing one-machine hostname selector.
choose_node() {
  local spec="$1" kind first second title="" default="" start="" index
  local -a machines=() labels=() hosts=() pairs=()
  local rows
  [ -z "$WHY_PATH" ] || pairs=(--pairs)
  rows=$(printf '%s' "$CATALOG" | serve_plan nodes --spec-id "$spec" "${pairs[@]}") || return $?
  while IFS=$'\t' read -r kind first second; do
    case "$kind" in
      title) title=$first ;;
      default) default=$first ;;
      node) machines+=("$first"); labels+=("$second"); hosts+=("${second%% — *}") ;;
      line) [ "${#labels[@]}" -eq 0 ] || labels[-1]+=$'\n'"$first" ;;
    esac
  done <<<"$rows"
  [ "${#machines[@]}" -gt 0 ] || return 0
  for index in "${!machines[@]}"; do [ "${machines[$index]}" != "$default" ] || start=$index; done
  index=$(_UI_MENU_PATH="${WHY_PATH:+$WHY_PATH › $title}" PULSAR_CHOOSE_DEFAULT="$start" \
    choose_index "$title" "${labels[@]}" "Back") || return $?
  [ "$index" -lt "${#machines[@]}" ] || return 1
  if [ -n "$WHY_PATH" ]; then printf '%s\n' "${machines[$index]}"; else printf '%s\n' "${hosts[$index]}"; fi
}

# Do not let an incomplete answer turn the selected machines into a default.
read_target() {
  mapfile -t selection <<<"$1"
  [[ ${#selection[@]} = 4 && ${selection[0]} =~ ^[a-f0-9]{64}$ && ${selection[1]} =~ ^[a-f0-9]{64}$ &&
     ( ${selection[2]} = unavailable || ${selection[2]} =~ ^[a-f0-9]{64}$ ) && -n ${selection[3]} ]]
}

# check SPEC HOST: keep the dry run until Back or an explicit Check again.
check() {
  local spec="$1" host="$2" rc choice action label screen rows back ref
  local path="" model="" check_rc=0 home_rows=0 target="" current fresh verbose=0 width
  local -a placement=() actions=() labels=() previous=() requested=() report=() command=() selection=() mode=()
  [ -z "$host" ] || requested=(--node "$host")
  case "$host" in
    *,*) placement=(--placement-nodes "$host") ;;
    ?*) placement=(--node "$host") ;;
  esac
  # A restart has no earlier dry run. Bind even the first check to the
  # ordered machines confirmed when the operator opened the plan result.
  if [ "${#PLAN_CHECK[@]}" -gt 0 ]; then
    target=$3
    read_target "$target" || return 1
  fi
  if [ -n "$CAPTURE" ]; then
    # Reuse the plan or attempt result until the operator chooses Check again.
    cp -- "$CAPTURE" "$WORK/start.json" || return $?
    check_rc=$CAPTURE_RC
    previous=(--previous)
  fi
  while true; do
    if [ "${#previous[@]}" -eq 0 ]; then
      if [ -n "$WHY_PATH" ]; then
        # A correction may have removed the recipe or changed the machines
        # behind the default placement. Recheck only for a new dry run.
        rc=0
        fresh=$("$REPO_DIR/pulsar" models list --json) || rc=$?
        if [ "$rc" = 0 ]; then
          current=$(printf '%s' "$fresh" | serve_plan selected --diagnosis --spec-id "$spec" "${requested[@]}") || rc=$?
        fi
        keep_interrupt "$rc" || return 130
        if [[ $rc != 0 || ( -n $target && $target != "$current" ) ]] || ! read_target "$current"; then
          printf '\nThe recipe or machines could not be confirmed. Select the recipe again.\n' | text
          DISCARD_CAPTURE=1
          wait_continue "Review selection" || return $?
          return 1
        fi
        CATALOG=$fresh target=$current
        command=(env -u PULSAR_LAUNCH_PLAN_OUT -u PULSAR_START_BLOCKERS_FILE -u PULSAR_START_CHECKS_FILE
          "_PULSAR_SERVE_TOPOLOGY=${selection[0]}")
      fi
      if [ "$verbose" = 1 ]; then
        # Detailed output is a report. It grants no permission and cannot
        # replace the structured evidence from Start or Check again.
        rc=0
        _UI_PAGER_LINES=0 page_output "Checking startup with full diagnostics…" \
          "${command[@]}" "$REPO_DIR/pulsar" start "$spec" "${placement[@]}" --dry-run --verbose || rc=$?
        keep_interrupt "$rc" || return 130
        verbose=0 DISCARD_CAPTURE=1
        previous=(--previous)
        continue
      fi
      check_rc=0
      spin "Running Start's checks without starting…" bash -c '"$@" 2>"$0"' "$WORK/start.err" \
        "${command[@]}" "$REPO_DIR/pulsar" start "$spec" "${placement[@]}" --dry-run --json >"$WORK/start.json" || check_rc=$?
      keep_interrupt "$check_rc" || return 130
      if [ -n "$CAPTURE" ]; then
        if [[ $check_rc != "$CAPTURE_RC" ]]; then
          DISCARD_CAPTURE=1
        else
          reasons same --document "$WORK/start.json" --rc "$check_rc" --capture "$CAPTURE" || {
            keep_interrupt || return 130
            DISCARD_CAPTURE=1
          }
        fi
      fi
    fi
    if [ -n "$target" ]; then report=("--machines=${selection[3]}" --service "${selection[2]}"); fi
    [ "$FROM_ATTEMPT" = 0 ] || report+=(--attempt)
    actions=() labels=() back=""
    rows=$(printf '%s' "$CATALOG" | reasons choices --document "$WORK/start.json" --rc "$check_rc" \
      --spec-id "$spec" --with-selection "${report[@]}" "${PLAN_OPTIONS[@]}") || return $?
    while IFS=$'\t' read -r action label; do
      if [ "$action" = back ]; then back=${#actions[@]}; fi
      actions+=("$action")
      labels+=("$label")
    done <<<"$rows"
    # The report is already rendered when it enters the pager. Reserve
    # its border before wrapping so the pager does not split words again.
    width=$(_ui_terminal_columns) || width=""
    if [[ $width =~ ^[0-9]+$ ]] && ((width > 4)); then width=$((width - 4)); fi
    screen=$(printf '%s' "$CATALOG" | COLUMNS_SEEN="$width" reasons screen --document "$WORK/start.json" --rc "$check_rc" \
      --spec-id "$spec" --with-selection "${report[@]}" "${PLAN_OPTIONS[@]}" "${previous[@]}") || return $?
    IFS=$'\t' read -r ref model <<<"${screen%%$'\n'*}"
    screen=${screen#*$'\n'}
    if [ -n "$WHY_PATH" ]; then path="$WHY_PATH › $model"; home_rows=1; fi
    [ -z "$SELECTED_SPEC" ] || path=$WHY_PATH
    if [ "$FROM_ATTEMPT" = 0 ]; then
      screen+=$'\n\n'$(COLUMNS="$width" same_as "./pulsar start $ref${host:+ ${placement[*]}} --dry-run")
    fi
    # Above its choices when both fit the terminal's rows, as a plan is; else in the pager.
    if rows=$(_ui_terminal_rows) && [ $(($(printf '%s\n' "$screen" | wc -l) + 1 + ${#labels[@]} + home_rows + 5)) -gt "$rows" ]; then
      _UI_PAGER_LINES=0 page_output "" bash -c 'printf "%s\n" "$1"' _ "$screen" || { rc=$?; keep_interrupt "$rc" || return 130; }
    else
      printf '\n%s\n' "$screen"
    fi
    if [ -z "$back" ]; then
      printf 'Recovery choices unavailable. No further action taken.\n' >&2
      return 0
    fi
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$back" choose_index "$TITLE" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    rc=0 action=${actions[$choice]}
    case "$action" in
      prepare|serve)
        if [ -n "$WHY_PATH" ]; then
          mode=()
          [ "$action" != prepare ] || mode=(--ready)
          PULSAR_MENU_PARENT="$path" _PULSAR_DIAGNOSIS_TARGET="$target" \
            "$REPO_DIR/scripts/serve-menu.sh" "${mode[@]}" --selected-spec "$spec" "${requested[@]}" || rc=$?
        else
          "$REPO_DIR/scripts/serve-menu.sh" || rc=$?
        fi ;;
      logs:*)
        [[ $FROM_ATTEMPT = 1 && ${action#logs:} =~ ^[a-f0-9]{64}(,[a-f0-9]{64})*$ ]] || return 1
        _UI_PAGER_LINES=0 page_output "Reading service logs…" env "_PULSAR_LOG_CONTAINERS=${action#logs:}" \
          "_PULSAR_SERVE_TOPOLOGY=${selection[0]}" "$REPO_DIR/pulsar" logs "$spec" || rc=$? ;;
      # Status finds the actual recorded machines, including a service
      # blocking a different placement of this same recipe.
      inspect) _UI_PAGER_LINES=0 page_output "Checking this service…" \
        env "_PULSAR_SERVE_TOPOLOGY=${selection[0]}" "$REPO_DIR/pulsar" status "$spec" || rc=$? ;;
      inventory) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" inventory menu || rc=$? ;;
      services) PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/services-menu.sh" || rc=$? ;;
      cluster|health) PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/cluster-overview.sh" || rc=$? ;;
      machines) PULSAR_MENU_PARENT="$path" _PULSAR_MANAGE_MACHINES=1 "$REPO_DIR/scripts/topology.sh" menu || rc=$? ;;
      network) _UI_PAGER_LINES=0 page_output "Checking machines and network…" "$REPO_DIR/pulsar" topology check || rc=$? ;;
      ssh) _UI_PAGER_LINES=0 page_output "Checking SSH identities…" "$REPO_DIR/pulsar" ssh-trust check || rc=$? ;;
      enroll) PULSAR_MENU_PARENT="$path" "$REPO_DIR/pulsar" ssh-trust enroll || rc=$? ;;
      diagnostics) page_output "Running diagnostics…" "$REPO_DIR/pulsar" doctor || rc=$? ;;
      review)
        [ "$FROM_ATTEMPT" = 0 ] || DISCARD_CAPTURE=1
        return 0 ;;
      verbose) previous=(); verbose=1; continue ;;
      again) previous=(); FROM_ATTEMPT=0; continue ;;
      *) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ -n "$path" ] || return 0
    case "$action" in
      prepare|serve) [ "$rc" = 0 ] || DISCARD_CAPTURE=1 ;;
      services|inventory|cluster|health|machines|enroll) DISCARD_CAPTURE=1 ;;
    esac
    previous=(--previous)
  done
}

# A selected recipe returns directly to its caller. Never substitute another
# catalog entry, including when the selected one was removed or restricted.
if [ -n "$SELECTED_SPEC" ]; then
  plan_target=$(printf '%s' "$CATALOG" | serve_plan selected --spec-id "$SELECTED_SPEC" "${PLAN_CHECK[@]}") || {
    keep_interrupt || exit 130
    reason="Recipe unavailable"
    [ "${#PLAN_CHECK[@]}" = 0 ] || reason="Review recipe and machines"
    wait_continue "$reason" || exit $?
    exit 1
  }
  rc=0
  if [ "${#PLAN_OPTIONS[@]}" = 0 ]; then host=$(choose_node "$SELECTED_SPEC") || rc=$?; fi
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  [ "$rc" = 0 ] || exit 0
  DISCARD_CAPTURE=0
  check "$SELECTED_SPEC" "$host" "$plan_target" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  [ "$DISCARD_CAPTURE" = 0 ] || exit 4
  exit "$rc"
fi

focus="" start=0 FILTER_MODEL="" FILTER_MACHINES=0
while true; do
  filters=()
  [ -z "$WHY_PATH" ] || filters=("--search=$FILTER_MODEL" --machines "$FILTER_MACHINES")
  cards=$(printf '%s' "$CATALOG" | serve_plan list "${filters[@]}") || exit $?
  read_cards <<<"$cards"
  if [[ ${#CARD_IDS[@]} = 0 && -z $FILTER_MODEL && $FILTER_MACHINES = 0 ]]; then
    printf '\nThe catalog has no recipe this Stack can start.\n'
    wait_continue "$TITLE" || exit $?
    exit 0
  fi
  if [ -n "$WHY_PATH" ]; then
    start=$(menu_position "$focus" "${CARD_IDS[@]}")
    choose_recipe_index "$TITLE" "$WHY_PATH" "$start" "$CARD_QUERY" "${CARD_OPTIONS[@]}" "Back" \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
    [ -n "$RECIPE_INDEX" ] || continue
    index=$RECIPE_INDEX
  else
    index=$(choose_index "$TITLE" "${CARD_OPTIONS[@]}" "Back") \
      || { rc=$?; keep_interrupt "$rc" || exit 130; exit 0; }
  fi
  [ "$index" -lt "${#CARD_IDS[@]}" ] || exit 0
  [ -z "$WHY_PATH" ] || focus=${CARD_IDS[$index]}
  rc=0
  host=$(choose_node "${CARD_IDS[$index]}") || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  [ "$rc" -eq 0 ] || continue
  DISCARD_CAPTURE=0
  check "${CARD_IDS[$index]}" "$host" || rc=$?
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
  if [ "$DISCARD_CAPTURE" = 1 ]; then
    CATALOG=$("$REPO_DIR/pulsar" models list --json) || {
      keep_interrupt || exit 130
      wait_continue "Catalog unavailable" || exit $?
      exit 1
    }
  fi
done
