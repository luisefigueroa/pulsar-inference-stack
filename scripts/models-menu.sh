#!/usr/bin/env bash
# Models on this cluster… groups files by exact manifest. Storage and the
# standalone page below share the same plans and observations.
# An unfinished download opens the same review from Models on this cluster
# and from Check model files after an interrupted download. Both use only
# the recorded download ID and its machine from the inventory.
# The standalone page shows room on each node, each model on the
# cluster with its size, where it is, and whether it is ready, kept and
# archived; then what to do about them, each answered with a plan.
#
# Check and manage shares the overview's file scan and storage budget. Look
# again and the return from a plan request a new observation. Direct entry
# without the overview reads both commands here. A node that did not answer makes its files and room
# unknown, not absent, and nothing destructive is offered while it does not
# answer (scripts/models_page.py). The choices follow a model's life on the
# cluster, in four groups. Each is here because the page's own words send the
# operator to it. Two operations are reached another way too, each for another
# purpose: Get a model with a recipe ready to serve… is Serve a model… without
# its Start, and a home also moves from Free up space…, where the page offers
# the move that makes room on a node past its reserve:
#   Download a model that has no recipe yet…
#                       model acquire --model-id ORG/NAME --model-commit COMMIT:
#                       it asks the model, the commit and the node, shows the
#                       command's own preview, then runs it with the exact
#                       commit and saves the manifest (scripts/download_page.py).
#                       The command refuses a second copy before it downloads.
#   Get a model with a recipe ready to serve…
#                       Serve a model…'s plan without its Start
#                       (scripts/serve-menu.sh --ready)
#   Move a model to another node…
#                       model move to the node the operator names, at any time
#                       (Free up space… offers a move only off a node past its
#                       reserve): each home nothing depends on, or why it stays
#
#   Keep a model on the cluster…
#                       model pin, or model unpin to stop keeping it
#   Back up a model to the archive…
#                       model archive create, one step per required snapshot
#   Check the archive copies…
#                       model archive verify, one step per archived snapshot
#
#   Free up space…      what can go, largest gain first, each with what it
#                       frees and what it costs to get back, then what cannot
#                       go and why: model purge, model remove, model move
#
#   Record model files found on the nodes…
#                       one plan from the same scan: model acquire (Download's
#                       own reuse; it never downloads) for each home folder
#                       found, then model prepare --adopt-unrecorded for each
#                       recipe's copies no record names (the only choice that
#                       passes that flag), and what neither can record, with why
#   Look again (checks nodes now)
# A choice whose label cannot say what it does has a second line under it
# (scripts/models_page.py HINTS), and a blank line ends each group; on a
# terminal too short for the page and those lines, the labels stand alone.
# A home that no recipe in the catalog uses, as Download a model that has no
# recipe yet… leaves it, is reached by Free up space…, Back up… and Check… with
# the manifest file saved under .pulsar/manifests (--manifest FILE in place of
# a spec); without that file the page says so, names the choice that saves
# it, and offers nothing for it.
# Back up and Check need the archive location; without one the page says where
# it is set instead of offering them. Each plan lists its steps and what each
# changes, starts on Cancel, runs each step's own preview when its turn comes
# and stops when it is blocked or would do what the plan did not say. The
# outcome names the commands that ran. Nothing here unpins on its own, deletes
# an archive, deletes files no record names, or moves a home the operator did
# not choose to move. Storage also offers the detailed file inventory.
set -euo pipefail
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=ui.sh
. "$REPO_DIR/scripts/ui.sh"
# The locations its Python helpers read, as ./pulsar commands read them (.env included).
# shellcheck source=menu-settings.sh
. "$REPO_DIR/scripts/menu-settings.sh"
require_gum "Models and disk space…" \
  "./pulsar model files" "each model on every node: its size and where it is" \
  "./pulsar model budget" "room on each node" \
  "./pulsar model purge SPEC --plan" "free up space: remove a model from its serving nodes; then --yes" \
  "./pulsar model remove SPEC --plan" "after purge: remove it from the cluster; then --yes" \
  "./pulsar model move SPEC --node NODE --plan" "move a model's files to a node with room; then --yes" \
  "./pulsar model pin SPEC --plan" "keep a model ready (model unpin stops keeping it); then --yes" \
  "./pulsar model archive create SPEC --plan" "back up a model; then --yes" \
  "./pulsar model archive verify SPEC" "check a model's archives" \
  "./pulsar model prepare SPEC --plan" "get a model with a recipe ready to serve; then --yes" \
  "./pulsar model acquire SPEC --node NODE --plan" "record model files found on the nodes: a home with no record; then --yes" \
  "./pulsar model acquire --model-id ORG/NAME --model-commit COMMIT --node NODE --plan" "download a model that has no recipe yet; then --manifest-out FILE --yes" \
  "./pulsar model acquire --recover ID --node NODE --plan" "review an unfinished download before resuming it" \
  "./pulsar model acquire --discard-acquisition ID --node NODE --plan" "review cleanup of an unfinished download or its remaining record" \
  "./pulsar model remove --manifest FILE --plan" "remove files no recipe uses (also: model move, model archive create); then --yes" \
  "./pulsar model prepare SPEC --adopt-unrecorded --plan" "record model files found on the nodes: take over a copy no record names; then --yes"
ui_keep_styles

WORK=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-models.XXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
# The width is read once, before any capture: a captured stdout hides the terminal.
COLUMNS_SEEN=$(_ui_terminal_columns) || COLUMNS_SEEN=""
models() { python3 -m scripts.models_page "$@" --repo-root "$REPO_DIR" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"}; }
text() { python3 -m scripts.terminal_format --text; }
CHANGED=4
REVIEW_REMOVAL=5
BACK_TO_DESTINATION=6
REVIEW_DOWNLOAD=7
MODELS_PATH="${PULSAR_MENU_PARENT:+$PULSAR_MENU_PARENT › Models and disk space}"

COMMAND=()
resolve() {
  COMMAND=("$@")
  [ "${COMMAND[0]:-}" != ./pulsar ] || COMMAND[0]="$REPO_DIR/pulsar"
  # Ask the same planner for the destination state during both previews
  # and the final comparison under the archive lock.
  if [[ ${COMMAND[1]:-} = model && ${COMMAND[2]:-} = archive && ${COMMAND[3]:-} = create ]]; then
    COMMAND=(env _PULSAR_MENU_ARCHIVE=1 "${COMMAND[@]}")
  fi
}

# ---------------------------------------------------------------------------
# One files scan and one storage budget
# ---------------------------------------------------------------------------

FILES="$WORK/files.json" BUDGET="$WORK/budget.json" CATALOG="$WORK/catalog.json" FILES_AT=0 FILES_ERROR="" FILES_RC=0
REFRESH=()
READ=(--files "$FILES" --budget "$BUDGET" --catalog "$CATALOG")
read_local_catalog() {
  FILES_ERROR=""
  "$REPO_DIR/pulsar" models list --json >"$CATALOG" || {
    [ "$?" != 130 ] || return 130
    FILES_ERROR="the catalog could not be read; the reason is above"
    return 0
  }
}

capture() {
  local rc=0 after=0
  local -a refresh=("${REFRESH[@]}")
  # After a change, never accept a scan that started before the command
  # finished. Publish the new observation for the return to Storage.
  case "${1:-}" in after-*) after=1; refresh=(--after) ;; esac
  if [[ $after = 0 && $FILES_AT != 0 ]]; then return 0; fi
  if [[ -n ${PULSAR_MENU_SESSION:-} && ${1:-} != after-download ]]; then
    python3 -u "$REPO_DIR/scripts/storage_overview.py" manage "$WORK" "${refresh[@]}" 2>"$WORK/files.err" || rc=$?
    case "$rc" in
      0) FILES_AT=$(date +%s) FILES_ERROR="" FILES_RC=0; return 0 ;;
      10) # A direct result belongs to the direct overview for this visit.
          if [ "$after" = 1 ]; then PULSAR_MENU_SESSION=""; fi
          rc=0 ;;
      130) return 130 ;;
      *) FILES_ERROR=$(<"$WORK/files.err"); FILES_ERROR=${FILES_ERROR:-the storage check failed}; return 0 ;;
    esac
  fi
  read_local_catalog || return $?
  [ -z "$FILES_ERROR" ] || return 0
  spin "Checking model files on every node…" bash -c '"$@" 2>"$0"' "$WORK/files.err" \
    "$REPO_DIR/pulsar" model files --json >"$FILES" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  FILES_RC=$rc
  if [[ $after = 1 && $rc != 0 ]]; then
    FILES_ERROR="the file scan after ${1#after-} exited $rc"
    return 0
  fi
  # A node that did not answer still gives a document; the page names that node.
  if ! python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d=d.get("result",d); assert d["kind"]=="pulsar-model-file-inventory"' \
      "$FILES" 2>/dev/null; then
    FILES_ERROR="the model files scan exited $rc without a readable result"
    return 0
  fi
  # Read-only, but it takes the shared storage lock, so it runs after the scan,
  # as the Model files page does. A failure leaves the room for copies unknown.
  rc=0
  spin "Reading storage budgets…" bash -c '"$@" 2>"$0"' "$WORK/budget.err" \
    "$REPO_DIR/pulsar" model budget --json >"$BUDGET" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  FILES_AT=$(date +%s) FILES_ERROR=""
}
# A plan that ran, or Look again, makes the scan stale.
forget() { FILES_AT=0; REFRESH=(--again); }
view() { models "$@" "${READ[@]}"; }

# show CHOICE_ROWS ARGS...: the screen scripts/models_page.py ARGS prints, above
# its choices (CHOICE_ROWS lines) when both fit the terminal's rows (a blank
# line, the screen, Gum's choices and its five rows), else in the pager. The
# pager runs an executable and renders at its own width.
show() {
  local count="$1" screen
  shift
  screen=$(models "$@") || return $?
  show_screen "$count" "$screen" "$@"
}
# show_screen CHOICE_ROWS SCREEN ARGS...: SCREEN, which ARGS printed, shown as show does.
show_screen() {
  local count="$1" screen="$2" lines rows rc=0
  shift 2
  lines=$(printf '%s\n' "$screen" | wc -l)
  if rows=$(_ui_terminal_rows) && [ $((lines + 1 + count + 5)) -gt "$rows" ]; then
    page_output "" python3 -m scripts.models_page "$@" --repo-root "$REPO_DIR" || rc=$?
    return "$rc"
  fi
  printf '\n%s\n' "$screen"
}
# choice_rows LABEL...: how many rows the choices take, a card's lines counted.
choice_rows() { printf '%s\n' "$@" | wc -l; }

# ---------------------------------------------------------------------------
# A plan and its run
# ---------------------------------------------------------------------------

PLAN="$WORK/plan.json"

# Neither registration preview may look up a download if the files disappear.
resolve_preview() {
  local operation=$1
  shift
  resolve "$@"
  if [[ ( $operation = find:* || $operation = register ) && ${COMMAND[2]:-} = acquire ]]; then
    COMMAND=(env _PULSAR_STORAGE_REVIEW=reuse:preview "${COMMAND[@]}")
  fi
}

# build_plan TARGET [--archive-first]: the previews that can run now, then the plan.
build_plan() {
  local target="$1" line index rest rc
  shift
  local -a extra=("$@") previews=() command=()
  rm -f -- "$WORK"/preview-*.json
  # The list arrives on descriptor 3 and each preview reads /dev/null: a
  # preview that reads its standard input (ssh to a remote node does) must
  # not take the previews still to run. Gum's spinner keeps the terminal.
  view previews --target "$target" "${extra[@]}" >"$WORK/preview-commands" || {
    rc=$?
    [ "$rc" = 130 ] || printf 'Preview commands unavailable. No further steps ran.\n' >&2
    return "$rc"
  }
  while IFS= read -r -u 3 line; do
    index=${line%%$'\t'*} rest=${line#*$'\t'}
    IFS=$'\t' read -r -a command <<<"$rest"
    resolve_preview "$target" "${command[@]}"
    rc=0
    spin "Checking what step $((index + 1)) would do…" bash -c '"$@" 2>"$0" </dev/null' "$WORK/preview.err" \
      "${COMMAND[@]}" >"$WORK/preview-$index.json" || rc=$?
    [ "$rc" -ne 130 ] || return 130
    previews+=(--preview "$index=$WORK/preview-$index.json" --preview-rc "$index=$rc")
  done 3<"$WORK/preview-commands"
  view compose --target "$target" "${extra[@]}" "${previews[@]}" --out "$PLAN"
}

# Process substitution can pass on a partial command even when the planner
# failed. Check its exit status before accepting any arguments.
read_plan_command() {
  local args
  COMMAND=()
  args=$(models command --plan "$PLAN" "$@") || return $?
  mapfile -t COMMAND <<<"$args"
  [[ ${COMMAND[0]:-} = ./pulsar && ${#COMMAND[@]} -ge 3 ]]
}

# run_plan TITLE: each step's own preview, then its command, in order; the
# outcome names the commands that ran. Returns CHANGED, REVIEW_REMOVAL or 130.
run_plan() {
  local title="$1" index kind preview sentence verdict reason rc=0 interrupted done=0 total failed="" halted=""
  local review
  local -a indexes=() kinds=() previews=() sentences=() ran=()
  local steps checked
  rc=0
  steps=$(models steps --plan "$PLAN") || rc=$?
  if [[ $rc != 0 || -z $steps ]]; then
    [ "$rc" != 130 ] || return 130
    printf '\nThe plan could not be read. No step ran.\n' | text
    wait_continue "$title" || return $?
    return "$CHANGED"
  fi
  while IFS=$'\t' read -r index kind preview sentence; do
    indexes+=("$index"); kinds+=("$kind"); previews+=("$preview"); sentences+=("$sentence")
  done <<<"$steps"
  total=${#indexes[@]}
  for index in "${indexes[@]}"; do
    rc=0 verdict=same reason="" review=""
    if (( index > 0 )) && [[ ${kinds[$((index - 1))]} = archive && ${kinds[$index]} != archive ]]; then
      forget
      capture after-backup || rc=$?
      if [ "$rc" -ne 0 ] || [ -n "$FILES_ERROR" ]; then
        failed=$index halted="the files could not be checked after backup"
        break
      fi
      reason=$(view after-backup --plan "$PLAN") || {
        rc=$? failed=$index halted="the removal plan could not be rebuilt"
        break
      }
      case "$reason" in
        same) ;;
        changed)
          printf '\nBackups verified. No removal ran. The files or their use changed. Review the new removal plan.\n' | text
          return "$REVIEW_REMOVAL" ;;
        *) failed=$index halted=${reason:-the backups could not be confirmed}; break ;;
      esac
      reason=""
    fi
    if [ "${previews[$index]}" = 1 ]; then
      read_plan_command --step "$index" --preview || {
        rc=$? failed=$index halted="the preview command could not be read"
        break
      }
      resolve_preview "${kinds[$index]}" "${COMMAND[@]}"
      spin "Checking step $((index + 1)) of $total before it runs…" bash -c '"$@" 2>"$0"' "$WORK/step.err" \
        "${COMMAND[@]}" >"$WORK/step.json" || rc=$?
      [ "$rc" -ne 130 ] || { failed=$index halted="the preview was interrupted"; break; }
      checked=$(models check-step --plan "$PLAN" --step "$index" \
        --preview-file "$WORK/step.json" --preview-rc "$rc") || {
        rc=$? failed=$index halted="the plan check did not finish"
        break
      }
      IFS=$'\t' read -r verdict review reason <<<"$checked"
      rc=0
    fi
    case "${kinds[$index]}:$verdict" in
      register:same)
        [[ $review =~ ^reuse:[0-9a-f]{64}$ ]] || { failed=$index halted="the files could not be identified"; break; } ;;
      pin:same|unpin:same|purge:same|remove:same|archive:same|restore:same|move:same|adopt:same)
        [[ $review =~ ^[0-9a-f]{64}$ ]] || { failed=$index halted="its review could not be checked"; break; } ;;
      *) review="" ;;
    esac
    case "$verdict" in
      same) ;;
      skip)
        printf '\n• Step %s of %s needs nothing: %s.\n' $((index + 1)) "$total" "$reason" | text
        done=$((done + 1))
        continue ;;
      *) failed=$index halted=${reason:-its own check did not confirm the plan}; break ;;
    esac
    read_plan_command --step "$index" || {
      rc=$? failed=$index halted="the reviewed command could not be read"
      break
    }
    resolve "${COMMAND[@]}"
    printf '\n→ Step %s of %s: %s Ctrl-C requests interruption; this menu returns when the command exits.\n' \
      $((index + 1)) "$total" "${sentences[$index]}" | text
    interrupted=0
    trap 'interrupted=1' INT
    set +e
    _PULSAR_STORAGE_REVIEW="$review" "${COMMAND[@]}"
    rc=$?
    set -e
    trap - INT
    [ "$interrupted" = 0 ] || [ "$rc" -gt 128 ] || rc=130
    # A failed command ran too: the outcome names it with the others.
    if [ "$rc" -ne 0 ]; then failed=$index ran+=(--ran-step "$index"); break; fi
    done=$((done + 1)) ran+=(--ran-step "$index")
  done
  local -a result=(--plan "$PLAN" --done "$done" "${ran[@]}")
  if [ -n "$failed" ]; then
    result+=(--failed "$failed" --rc "$rc")
    [ -z "$halted" ] || result+=(--halted "$halted")
  fi
  # Whatever ran, or whatever a step's own check saw, the page looks again.
  forget
  echo
  models outcome "${result[@]}" || {
    [ "$?" != 130 ] || return 130
    printf '\nThe outcome could not be displayed. Check model files before retrying.\n' | text
    wait_continue "$title" || return $?
    return "$CHANGED"
  }
  if [[ -n $halted && $rc = 130 ]]; then return 130; fi
  if [[ -n $failed && ${#ran[@]} -gt 0 && ${2:-} = restore:* && $MODELS_PATH = "Home › "* ]]; then
    inspect_restore || return $?
  elif [[ -z $failed && ${#ran[@]} -gt 0 && $MODELS_PATH = "Home › "* ]]; then
    case "${2:-}" in
      find:*) review_registered || return $? ;;
      restore:*) completed_storage "Restore complete" restore || return $? ;;
      backup:*|backup-files:*) completed_storage "Backup complete" backup || return $? ;;
      move:*|move-files:*) completed_storage "Move complete" move || return $? ;;
      *) wait_continue "$title" || return $? ;;
    esac
  else
    wait_continue "$title" || return $?
  fi
  return "$CHANGED"
}

# A partial restore does not authorize preparation or another restore.
inspect_restore() {
  local choice rc=0
  choice=$(_UI_MENU_PATH="$MODELS_PATH › Restore inspection" PULSAR_CHOOSE_DEFAULT=1 \
    choose_index "Restore inspection" "Inspect files" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" = 0 ] || return 0
  capture after-restore || return $?
  if [ -n "$FILES_ERROR" ]; then
    printf '\nThe file scan failed. Refresh storage information before retrying.\n' | text
    wait_continue "Inspect files" || return $?
    return 0
  fi
  page_output "" python3 -m scripts.models_page completed --inspect-restore --plan "$PLAN" \
    "${READ[@]}" --repo-root "$REPO_DIR" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  if [[ $rc != 0 || ${PAGE_OUTPUT_IN_PLACE:-1} = 1 ]]; then wait_continue "Inspect files" || return $?; fi
}

# Refresh the completed operation before offering any new task.
completed_storage() {
  local title="$1" rc=0 menu action key label choice position
  local -a actions=() keys=() labels=()
  local MODELS_PATH="$MODELS_PATH › $title"
  capture "after-$2" || return $?
  if [ -z "$FILES_ERROR" ]; then
    menu=$(view completed --plan "$PLAN") || { [ "$?" != 130 ] || return 130; menu=""; }
    while IFS=$'\t' read -r action key label; do
      [ -n "$action" ] || continue
      actions+=("$action"); keys+=("$key"); labels+=("$label")
    done <<<"$menu"
  fi
  if (( ${#actions[@]} == 0 )); then
    printf '\nThe refreshed scan could not confirm the files. Check model information before continuing.\n' | text
    wait_continue "$title" || return $?
    return 0
  fi
  position=${#actions[@]}
  choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT="$position" \
    choose_index "$title" "${labels[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  (( choice < position )) || return 0
  key=${keys[$choice]}
  case "${actions[$choice]}" in
    info) show_model_files "$key" "${labels[$choice]%…}" || rc=$? ;;
    manage) selected_model "$key" || rc=$? ;;
    ready)
      PULSAR_MENU_PARENT="$MODELS_PATH" "$REPO_DIR/scripts/serve-menu.sh" --ready --selected-spec "$key" || rc=$?
      [ "$rc" -ne "$CHANGED" ] || forget ;;
    check) plan_page "Verify backup" "$key" || rc=$? ;;
  esac
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  return 0
}

# plan_page TITLE TARGET: the plan, Cancel first, until Cancel or a run.
plan_page() {
  local title="$1" target="$2" PLAN_CHOICE action label rc cancelled=0 rows
  local -a extra=() actions=() labels=() origin=()
  [[ $MODELS_PATH != "Home › "* ]] || origin=(--from-home)
  while true; do
    build_plan "$target" "${extra[@]}" \
      || { rc=$?; [ "$rc" -ne 130 ] || return 130; wait_continue "Plan not made" || return $?; return "$cancelled"; }
    actions=() labels=()
    rows=$(models choices-of --plan "$PLAN" "${origin[@]}") || {
      [ "$?" != 130 ] || return 130
      rows=""
    }
    while IFS=$'\t' read -r action label; do actions+=("$action"); labels+=("$label"); done <<<"$rows"
    if [ "${actions[0]:-}" != cancel ]; then
      printf 'Plan choices unavailable. No further steps ran.\n' >&2
      return "$cancelled"
    fi
    review_plan "$title" "${#labels[@]}" "${labels[@]}" \
      python3 -m scripts.models_page render --plan "$PLAN" --repo-root "$REPO_DIR" \
      || { rc=$?; [ "$rc" -ne 130 ] || return 130; return "$cancelled"; }
    case "${actions[$PLAN_CHOICE]}" in
      go)
        rc=0
        run_plan "$title" "$target" || rc=$?
        [ "$rc" = "$REVIEW_REMOVAL" ] || return "$rc"
        extra=()
        cancelled=$CHANGED ;;
      archive-first)
        extra=(--archive-first)
        if (( ${#origin[@]} )); then
          archive_ready "$MODELS_PATH › $title" || {
            rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return "$cancelled"
          }
          # The editor changes settings only. Check the same selection on a
          # new scan and rebuild the plan with Cancel selected.
          forget
          capture after-configuration || return $?
          if [ -n "$FILES_ERROR" ]; then
            printf '\nCould not check model files after archive setup. No backup or removal ran.\n' | text
            wait_continue "$title" || return $?
            return "$CHANGED"
          fi
          extra+=(--selected-removal "$PLAN")
        fi ;;
      *) return "$cancelled" ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# The intents
# ---------------------------------------------------------------------------

# Ask for the recipe only when several choices fit this destination.
# Return 1 for Back to the destination picker, 0 for a closed plan.
move_recipe_page() {
  local title="$1" target="$2" path="$3" entry label choice=0 rc rows
  local -a recipes=() labels=()
  if [[ $target = move-files:* ]]; then plan_page "$title" "$target"; return $?; fi
  rows=$(view move-recipes --target "$target") || return $?
  while IFS=$'\t' read -r entry label; do
    [ -n "$entry" ] || continue
    recipes+=("$entry"); labels+=("${label//$'\x1f'/$'\n'}")
  done <<<"$rows"
  if (( ${#recipes[@]} == 0 )); then
    printf '\nNo recipe can move those files there. Check the files again.\n' | text
    return 0
  fi
  while true; do
    if (( ${#recipes[@]} > 1 )); then
      choice=$(_UI_MENU_PATH="${path:+$path › Select a recipe}" PULSAR_CHOOSE_DEFAULT="$choice" \
        choose_index "Which recipe should move the files?" "${labels[@]}" "Back") || return $?
      (( choice < ${#recipes[@]} )) || return 1
    fi
    rc=0
    plan_page "$title" "${recipes[$choice]}" || rc=$?
    [ "$rc" = 0 ] && (( ${#recipes[@]} > 1 )) || return "$rc"
  done
}

move_page() {
  local title="$1" manifest="$2" path="$3" target label choice=0 rc rows
  local -a places=() hosts=()
  rows=$(view destinations --manifest "$manifest") || return $?
  while IFS=$'\t' read -r target label; do
    [ -n "$target" ] || continue
    places+=("$target"); hosts+=("${label//$'\x1f'/$'\n'}")
  done <<<"$rows"
  (( ${#places[@]} > 0 )) || return 0
  while true; do
    choice=$(_UI_MENU_PATH="${path:+$path › Which machine should keep the files?}" PULSAR_CHOOSE_DEFAULT="$choice" \
      choose_index "Which machine should keep the files?" "${hosts[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    (( choice < ${#places[@]} )) || return 0
    rc=0
    move_recipe_page "$title" "${places[$choice]}" "${path:+$path › Which machine should keep the files?}" || rc=$?
    [ "$rc" = 1 ] || return "$rc"
  done
}

# intent_page INTENT TITLE: its screen and choices until Back; a plan that ran
# returns CHANGED, so the page looks again.
intent_page() {
  local intent="$1" title="$2" choice rc target label rows
  local path="${MODELS_PATH:+$MODELS_PATH › $2}" focus="" start=0
  local -a targets=() labels=()
  while true; do
    capture || return $?
    [ -z "$FILES_ERROR" ] || return "$CHANGED"
    targets=() labels=()
    # A label too long for the row is a card of lines at their screen columns.
    rows=$(view options "$intent") || return $?
    while IFS=$'\t' read -r target label; do
      [ -n "$target" ] || continue
      targets+=("$target"); labels+=("${label//$'\x1f'/$'\n'}")
    done <<<"$rows"
    (( ${#targets[@]} )) || return 1
    show "$(choice_rows "${labels[@]}")" screen "$intent" "${READ[@]}" || { rc=$?; [ "$rc" -ne 130 ] || return 130; }
    [ -z "$focus" ] || start=$(menu_position "$focus" "${targets[@]}")
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" choose_index "$title" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ "${targets[$choice]}" != back ] || return 0
    target=${targets[$choice]}
    [ -z "$path" ] || focus=$target
    rc=0
    case "$target" in
      pick:*) move_page "$title" "${target#pick:}" "$path" || rc=$? ;;
      move:*) move_recipe_page "$title" "$target" "$path" || rc=$? ;;
      *) plan_page "$title" "$target" || rc=$? ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    [ "$rc" -ne "$CHANGED" ] || return "$CHANGED"
  done
}

# ---------------------------------------------------------------------------
# Download a model that has no recipe yet
# ---------------------------------------------------------------------------

# The page's own options go before the arguments: outcome takes the command
# that ran after "--", and nothing after that is an option.
download() {
  local verb="$1"
  shift
  python3 -m scripts.download_page "$verb" --repo-root "$REPO_DIR" ${COLUMNS_SEEN:+--width "$COLUMNS_SEEN"} "$@"
}

# Keep labels separate from command arguments. A hostname can be a role
# such as head, or belong to more than one machine.
download_destinations() {
  local node selector label rows
  rows=$(download nodes --files "$FILES") || return $?
  hosts=() destination_ids=() selectors=()
  while IFS=$'\t' read -r node selector label; do
    [[ -n $node && -n $selector && -n $label ]] || continue
    destination_ids+=("$node"); selectors+=("$selector"); hosts+=("$label")
  done <<<"$rows"
}

# download_page: the model, the commit and the node, then the command's own
# preview with the cursor on Cancel, then the command. Returns CHANGED after a
# run, 130 on Ctrl-C, else 0.
download_page() {
  local title="Download a model" model ref host choice rc=0
  local -a hosts=() destination_ids=() selectors=()
  model=$(prompt_input "Which model on Hugging Face?" "ORG/NAME") || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
  if ! [[ "$model" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf '\n✗ That is not a model name. Write it as on Hugging Face: the organization, a slash, the model.\n' | text
    wait_continue "$title" || return $?
    return 0
  fi
  ref=$(prompt_input "Which commit, branch or tag of $model?" "main") || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
  if ! [[ "$ref" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]]; then
    printf '\n✗ That is not a commit, a branch or a tag.\n' | text
    wait_continue "$title" || return $?
    return 0
  fi
  download_destinations || return $?
  if [ "${#hosts[@]}" -eq 0 ]; then
    printf '\n✗ No machine answered the check, so there is nowhere to download to. Look again first.\n' | text
    wait_continue "$title" || return $?
    return 0
  fi
  choice=$(_UI_MENU_PATH="${MODELS_PATH:+$MODELS_PATH › Download $model › Which machine should keep the files?}" \
    _UI_KEEP_PARENT=1 choose_index "Which machine should keep the files?" "${hosts[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" -lt "${#hosts[@]}" ] || return 0
  host=${hosts[$choice]}
  review_download "$model" "$ref" "$host" "${destination_ids[$choice]}" "${selectors[$choice]}"
}

# Keep fields in this call only. Each visit to step four takes a fresh preview.
download_form() {
  local MODELS_PATH="$MODELS_PATH › Download a model without a recipe"
  local model="" ref="" host="" model_text="" ref_text="" value step=1 choice rc start=0
  local node destination
  local -a hosts=() destination_ids=() selectors=()
  download_destinations || return $?
  if (( ${#hosts[@]} == 0 )); then
    printf '\nNo machine answered. Refresh model information before downloading.\n' | text
    wait_continue "Download a model" || return $?
    return 0
  fi
  while true; do
    rc=0
    case "$step" in
      1)
        value=$(prompt_input "Step 1 of 4 · Model identifier on Hugging Face" "organization/model" "$model_text") \
          || { rc=$?; [ "$rc" != 130 ] || return 130; return 0; }
        model_text=$value
        if ! [[ $model_text =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
          printf '\nEnter the organization and model name, separated by a slash.\n' | text
          continue
        fi
        if [ "$model_text" != "$model" ]; then ref="" ref_text="" host="" start=0; fi
        model=$model_text step=2 ;;
      2)
        value=$(PULSAR_INPUT_ESC=back prompt_input "Step 2 of 4 · Revision of $model (commit, branch or tag)" "main" "$ref_text") \
          || { rc=$?; [ "$rc" != 130 ] || return 130; step=1; continue; }
        ref_text=$value
        if ! [[ $ref_text =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]]; then
          printf '\nEnter a commit, branch or tag. Start with a letter or number.\n' | text
          continue
        fi
        if [ "$ref_text" != "$ref" ]; then host="" start=0; fi
        ref=$ref_text step=3 ;;
      3)
        [ -z "$host" ] || start=$(menu_position "$host" "${hosts[@]}")
        choice=$(_UI_MENU_PATH="$MODELS_PATH › Step 3 of 4 · Destination machine for $model at $ref" \
          PULSAR_CHOOSE_DEFAULT="$start" choose_index "Destination machine" "${hosts[@]}" "Cancel" "Back") \
          || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; step=2; continue; }
        if (( choice == ${#hosts[@]} )); then return 0; fi
        if (( choice > ${#hosts[@]} )); then step=2; continue; fi
        host=${hosts[$choice]} node=${destination_ids[$choice]} destination=${selectors[$choice]} step=4 ;;
      4)
        review_download "$model" "$ref" "$host" "$node" "$destination" form || rc=$?
        case "$rc" in
          "$BACK_TO_DESTINATION") step=3 ;;
          "$REVIEW_DOWNLOAD")
            # The branch or tag may have moved. Keep the commit that ran.
            IFS=$'\x1f' read -r _ ref _ <"$WORK/download.facts"
            ref_text=$ref
            download_destinations || return $? ;;
          *) return "$rc" ;;
        esac ;;
    esac
  done
}

# A first download or recovery can create .pulsar before the job runner
# opens it. Keep each new directory private regardless of the caller's umask.
prepare_manifest_directory() {
  python3 - "$REPO_DIR" "$1" <<'PY_MANIFEST'
from pathlib import Path
import sys
from model_library.integrity import StorageError
from model_library.state import ensure_directory
from scripts.job_store import UnsafeControllerDirectory, check_controller_directory
from scripts.terminal_format import error_line

try:
    checkout = Path(sys.argv[1])
    # The manifest writer rejects links anywhere in the supplied path.
    # Refuse before the work starts, without changing the reviewed location.
    if checkout.resolve(strict=True) != checkout:
        raise StorageError('Open the checkout at its physical path to save a manifest.')
    check_controller_directory(checkout/'.pulsar', create=True)
    ensure_directory(Path(sys.argv[2]).parent)
except (OSError, StorageError, UnsafeControllerDirectory) as exc:
    error_line(f'Cannot prepare the manifest directory. {exc}', tag='models')
    raise SystemExit(1)
PY_MANIFEST
}

review_download() {
  local model="$1" ref="$2" host="$3" selected="$4" destination="$5" mode="${6:-}"
  local title="Download a model" rc=0 interrupted
  local action commit manifest save label screen PLAN_CHOICE review node expected back=0
  local -a selector=() ran=() manifest_args=() plan_args=() choices=()
  selector=(model acquire --model-id "$model" --model-commit "$ref" --node "$destination")
  rc=0
  spin "Checking what the download would do…" bash -c '"$@" 2>"$0" </dev/null' "$WORK/download.err" \
    "$REPO_DIR/pulsar" "${selector[@]}" --plan --json >"$WORK/download-preview.json" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  plan_args=(--model "$model" --ref "$ref" --host "$host" --node-id "$selected" --files "$FILES"
             --preview "$WORK/download-preview.json" --preview-rc "$rc")
  if [ "$mode" = form ]; then
    title="Step 4 of 4 · Review download"
    plan_args+=(--form)
    back=$BACK_TO_DESTINATION
  fi
  screen=$(download plan "${plan_args[@]}" --out "$WORK/download.facts") \
    || { rc=$?; [ "$rc" -ne 130 ] || return 130; wait_continue "$title" || return $?; return "$back"; }
  IFS=$'\x1f' read -r action commit manifest save label review _ node expected <"$WORK/download.facts"
  if [ "$action" = blocked ]; then
    printf '\n%s\n' "$screen"
    wait_continue "$title" || return $?
    return "$back"
  fi
  if [ "$mode" = form ]; then
    choices=(3 "Cancel" "Back" "$label" --browse 1)
  else
    choices=(2 "Cancel" "$label")
  fi
  review_plan "$title" "${choices[@]}" python3 -m scripts.download_page plan --repo-root "$REPO_DIR" \
    "${plan_args[@]}" --review "$WORK/download.facts" \
    || { rc=$?; [ "$rc" -ne 130 ] || return 130; return "$back"; }
  [ "$PLAN_CHOICE" != 0 ] || return 0
  if [ "$mode" = form ] && [ "$PLAN_CHOICE" = 1 ]; then return "$back"; fi
  (( PLAN_CHOICE == choices[0] - 1 )) || return 0
  # The command's own preview again, now with the exact commit: the run goes
  # ahead only when it still does what was approved. Files that were to be
  # kept and are gone since would otherwise become a download nobody approved.
  rc=0
  spin "Checking that the plan still holds…" bash -c '"$@" 2>"$0" </dev/null' "$WORK/download.err" \
    "$REPO_DIR/pulsar" model acquire --model-id "$model" --model-commit "$commit" --node "$destination" --plan --json \
    >"$WORK/download-check.json" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  if download plan --model "$model" --ref "$commit" --host "$host" --node-id "$selected" --files "$FILES" \
      --preview "$WORK/download-check.json" --preview-rc "$rc" --review "$WORK/download.facts" >/dev/null; then
    rc=0
  else
    rc=$?
    [ "$rc" -ne 130 ] || return 130
    printf '\n✗ Nothing ran: what the command would do changed after the plan was shown. Choose this again to see the plan as it is now.\n' | text
    # Something changed on the nodes, so the page looks again.
    forget
    wait_continue "$title" || return $?
    return "$CHANGED"
  fi
  if ! [[ $review =~ ^[0-9a-f]{64}$ ]]; then
    printf '\nThe download review could not be checked. Nothing was downloaded.\n' | text
    wait_continue "$title" || return $?
    return 0
  fi
  # The run names the exact commit the preview printed, never the branch or tag.
  ran=(./pulsar model acquire --model-id "$model" --model-commit "$commit" --node "$destination")
  manifest_args=(--manifest "$manifest")
  if [ "$save" = 1 ]; then
    prepare_manifest_directory "$manifest" || return 1
    ran+=(--manifest-out "$manifest")
  else
    manifest_args+=(--kept)
  fi
  ran+=(--yes)
  resolve "${ran[@]}"
  printf '\n→ %s Ctrl-C requests interruption; this menu returns when the command exits.\n' \
    "Putting $model on $host." | text
  interrupted=0 rc=0
  trap 'interrupted=1' INT
  set +e
  _PULSAR_STORAGE_REVIEW="$review" "${COMMAND[@]}"
  rc=$?
  set -e
  trap - INT
  [ "$interrupted" = 0 ] || [ "$rc" -gt 128 ] || rc=130
  forget
  echo
  [ "$mode" != form ] || manifest_args+=(--form)
  download outcome --model "$model" --commit "$commit" --host "$host" --action "$action" --rc "$rc" \
    "${manifest_args[@]}" -- "${ran[@]}"
  if [[ $mode = form && $rc = 0 ]]; then
    download_result "$model" "$commit" "$host" "$manifest" "$node" "$expected" || return $?
  elif [ "$mode" = form ]; then
    download_recovery "$model" "$commit" "$host" "$manifest" "$node" "$expected" || return $?
  else
    wait_continue "$title" || return $?
  fi
  return "$CHANGED"
}

# Never infer the result from the exit code. Inspection does not run a plan.
# Only a matching recorded download can open the resume or discard review.
download_recovery() {
  local model="$1" commit="$2" host="$3" manifest="$4" node="$5" expected="$6" choice selected="" rc label
  local path="$MODELS_PATH › $model on $host"
  choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT=1 choose_index "Download recovery" "Check model files" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" = 0 ] || return 0
  capture after-download || return $?
  rc=0
  if [ -z "$FILES_ERROR" ]; then
    selected=$(download locate --recover --files "$FILES" --model "$model" \
      --commit "$commit" --host "$host" --manifest "$manifest" --node-id "$node" \
      --expected-manifest "$expected") || rc=$?
    [ "$rc" -ne 130 ] || return 130
  fi
  if [[ -n $FILES_ERROR || $rc != 0 || -z $selected ]]; then
    printf '\nThe file check could not confirm the destination or file state. Refresh model information.\n' | text
    wait_continue "Check model files" || return $?
    return 0
  fi
  if [[ $selected = download:* ]]; then
    unfinished_download "$selected"
    return $?
  fi
  if [ "$selected" = review ]; then
    printf '\nNo matching registered files and saved manifest were confirmed on %s. A new plan checks what can be reused at commit %s.\n' "$host" "$commit" | text
    label="Review download again…"
  else
    printf '\nThe registered files and saved manifest match %s at commit %s on %s.\n' "$model" "$commit" "$host" | text
    label="Manage downloaded model…"
  fi
  choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT=1 choose_index "Download recovery" "$label" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" = 0 ] || return 0
  [ "$selected" != review ] || return "$REVIEW_DOWNLOAD"
  selected_model "$selected"
}

unfinished_download() {
  local key="$1" identity model commit node path choice action title label rc=0 PLAN_CHOICE
  local token manifest expected screen host interrupted=0 selection="${1#download:}"
  local -a command=() check=() choices=() actions=()
  title="Discard unfinished download" label="Permanently discard files"
  case "$selection" in
    record_only:*)
      selection=${selection#record_only:}
      title="Finish cleanup" label="Remove acquisition record" ;;
    discard:*)
      selection=${selection#discard:}
      title="Continue discard" ;;
    *) choices+=("Resume download…"); actions+=(recover) ;;
  esac
  IFS=: read -r identity model commit node <<<"$selection"
  path="$MODELS_PATH › $model @ ${commit:0:8} › Unfinished download"
  choices+=("$title…")
  actions+=(discard)
  choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="${#choices[@]}" choose_index "Download recovery" \
    "${choices[@]}" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  (( choice < ${#choices[@]} )) || return 0
  action=${actions[$choice]}
  if [[ $action = recover ]]; then
    title="Resume download" label="Resume download"
    command=(model acquire --recover "$identity" --node "$node")
  else
    command=(model acquire --discard-acquisition "$identity" --node "$node")
  fi
  spin "Checking the unfinished download…" bash -c '"$@" 2>"$0" </dev/null' "$WORK/recovery.err" \
    "$REPO_DIR/pulsar" "${command[@]}" --plan --json >"$WORK/recovery.json" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  check=(--files "$FILES" --selected "$key" --action "$action" --preview "$WORK/recovery.json" --preview-rc "$rc")
  if screen=$(download recovery "${check[@]}" --out "$WORK/recovery.facts"); then
    rc=0
  else
    rc=$?
    [ "$rc" -ne 130 ] || return 130
    printf '\n%s\n' "${screen:-The download plan could not be read. Refresh model information.}" | text
    forget
    wait_continue "$title"
    return $?
  fi
  check+=(--review "$WORK/recovery.facts")
  review_plan "$title" 2 "Cancel" "$label" python3 -m scripts.download_page recovery --repo-root "$REPO_DIR" \
    "${check[@]}" || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
  [ "$PLAN_CHOICE" = 1 ] || return 0
  # Recheck the local manifest and selection. The command rechecks the files
  # and the reviewed action on the selected machine under its own lock.
  download recovery "${check[@]}" >/dev/null || rc=$?
  [ "$rc" -ne 130 ] || return 130
  if [[ $rc != 0 ]] || ! IFS=$'\x1f' read -r token manifest expected host <"$WORK/recovery.facts" \
      || ! [[ $token =~ ^[0-9a-f]{64}$ ]]; then
    printf '\nThe review changed. Nothing ran. Refresh model information.\n' | text
    forget
    wait_continue "$title"
    return $?
  fi
  if [[ $action = recover && -z $expected ]]; then
    prepare_manifest_directory "$manifest" || return 1
    command+=(--manifest-out "$manifest")
  fi
  printf '\n→ %s. Ctrl-C requests interruption.\n' "$title" | text
  trap 'interrupted=1' INT
  "$REPO_DIR/pulsar" "${command[@]}" --review-token "$token" --yes || rc=$?
  trap - INT
  [ "$interrupted" = 0 ] || rc=130
  forget
  if (( rc != 0 )); then
    printf '\nThe operation did not finish. Its outcome is not confirmed. Check model files before trying again.\n' | text
  fi
  capture after-download || return $?
  if [ -n "$FILES_ERROR" ]; then
    printf '\nThe new file state could not be confirmed. Refresh model information.\n' | text
  elif [[ $action = recover && $rc = 0 ]]; then
    download_result "$model" "$commit" "$host" "$manifest" "$node" "$expected" refreshed
    return $?
  fi
  wait_continue "$title"
}

download_result() {
  local model="$1" commit="$2" host="$3" manifest="$4" node="$5" expected="$6" choice selected rc
  choice=$(_UI_MENU_PATH="$MODELS_PATH › $model on $host" \
    choose_index "Download complete" "Manage downloaded model…" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" = 0 ] || return 0
  if [ "${7:-}" != refreshed ]; then capture after-download || return $?; fi
  if [ -z "$FILES_ERROR" ] && selected=$(download locate --files "$FILES" --model "$model" \
      --commit "$commit" --host "$host" --manifest "$manifest" --node-id "$node" \
      --expected-manifest "$expected"); then
    selected_model "$selected" || return $?
  else
    printf '\nThe files and their manifest could not be confirmed on %s. Refresh model information. If the manifest is missing, download the same revision to the same machine to reuse verified files.\n' "$host" | text
    wait_continue "Manage downloaded model" || return $?
  fi
}

# ---------------------------------------------------------------------------

# Storage shares the models page's plans and the session's collection lock.
# A returned action names its intent, independently of its row or label.
show_model_files() {
  local rc=0
  page_output "" python3 -m scripts.models_page local --selected "$1" --info \
    "${READ[@]}" --repo-root "$REPO_DIR" || rc=$?
  [ "$rc" -ne 130 ] || return 130
  if [[ $rc != 0 || -n ${PAGE_OUTPUT_IN_PLACE:-} ]]; then wait_continue "$2" || return $?; fi
}

open_model_recipe() {
  PULSAR_MENU_PARENT="$1" PULSAR_CATALOG_BROWSE=1 PULSAR_CATALOG_OPEN_SPEC="$2" \
    _PULSAR_CATALOG_PICKER="${3:-0}" "$REPO_DIR/pulsar" models menu
}

# Choose among recipes or ways to free space without changing the selected files.
# TARGET is a complete plan key, a manifest, or a catalog spec ID. Labels never select it.
model_operation() {
  local action="$1" title="$2" path="$3" selected="$4" menu="$5" kind key target label choice=0 rc=0
  local candidate
  local -a targets=() options=() planner_args=()
  while IFS=$'\t' read -r kind key target label; do
    [[ $kind = target && $key = "$action" ]] || continue
    targets+=("$target"); options+=("$label")
  done <<<"$menu"
  (( ${#targets[@]} )) || return 1
  if (( ${#targets[@]} > 1 )) || [ "$action" = free ]; then
    if [ "$action" = free ]; then title="Free up space"; else title="Select a recipe"; fi
    path="$path › $title"
    local start="${PULSAR_CHOOSE_DEFAULT:-}"
    while true; do
      choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" choose_index "$title" "${options[@]}" "Back") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      (( choice < ${#targets[@]} )) || return 0
      [ "$action" = catalog ] || break
      # Inspection keeps this exact list. After an operation, rebuild the model instead.
      open_model_recipe "$path" "${targets[$choice]}" 1 || rc=$?
      case "$rc" in
        0) start=$choice ;;
        1) read_local_catalog; return $? ;;
        90|130) return "$rc" ;;
        "$CHANGED") capture after-catalog; return $? ;;
        *) FILES_AT=0; return 0 ;;
      esac
    done
  fi
  target=${targets[$choice]}
  case "$action" in
    info) show_model_files "$selected" "$title" || return $? ;;
    catalog)
      open_model_recipe "$path" "$target" || rc=$?
      if [ "$rc" = 1 ]; then read_local_catalog; return $?; fi
      # The catalog can run storage commands. Rejoin a shared capture on return.
      FILES_AT=0 ;;
    serve|ready)
      [ "$action" = serve ] || planner_args=(--ready)
      PULSAR_MENU_PARENT="$path" "$REPO_DIR/scripts/serve-menu.sh" "${planner_args[@]}" --selected-spec "$target" || rc=$?
      [ "$rc" -ne "$CHANGED" ] || forget ;;
    move) move_page "$title" "$target" "$path" || rc=$? ;;
    backup|check)
      archive_ready "$path" || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      # Configuration may have changed the available plans or the model itself.
      capture || return $?
      if [ -n "$FILES_ERROR" ]; then
        printf '\nModel files are unknown because %s.\n' "$FILES_ERROR" | text
        printf 'Refresh model information before continuing. No backup or verification ran.\n' | text
      elif menu=$(view local --selected "$selected"); then
        while IFS=$'\t' read -r kind key candidate label; do
          if [[ $kind = target && $key = "$action" && $candidate = "$target" ]]; then
            plan_page "$title" "$target" || rc=$?
            [[ $rc != 90 && $rc != 130 ]] || return "$rc"
            return 0
          fi
        done <<<"$menu"
        printf '\nThe model or backup choices changed. Refresh model information before continuing.\n' | text
      else
        [ "$?" != 130 ] || return 130
        printf '\nCould not recheck the model or backup choices.\n' | text
        printf 'Refresh model information before continuing. No backup or verification ran.\n' | text
      fi
      wait_continue "$title" || return $? ;;
    keep|unkeep|free) plan_page "$title" "$target" || rc=$? ;;
  esac
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  return 0
}

selected_model() {
  local selected="$1" menu path kind key label title="" start=0 focus="" rc choice
  local -a actions=() labels=()
  while true; do
    capture || return $?
    [ -z "$FILES_ERROR" ] || return 0
    menu=$(view local --selected "$selected") || { [ "$?" != 130 ] || return 130; return 0; }
    labels=() actions=()
    while IFS=$'\t' read -r kind key label; do
      case "$kind" in
        title) title=$key ;;
        note) printf '%s\n' "$key" | text ;;
        option) actions+=("$key"); labels+=("$label") ;;
      esac
    done <<<"$menu"
    (( ${#actions[@]} )) || return 0
    path="$MODELS_PATH › $title"
    [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Manage model" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    (( choice < ${#actions[@]} )) || return 0
    focus=${actions[$choice]}
    model_operation "$focus" "${labels[$choice]%…}" "$path" "$selected" "$menu" || return $?
  done
}

local_models() {
  local MODELS_PATH="${PULSAR_MENU_PARENT:-Home › Models} › Models on this cluster"
  local menu kind key label start=0 focus="" rc choice
  local -a models_found=() labels=()
  while true; do
    capture || return $?
    models_found=() labels=()
    if [ -n "$FILES_ERROR" ]; then
      printf '\nModel files are unknown. %s\n' "$FILES_ERROR" | text
    else
      menu=$(view local) || { [ "$?" != 130 ] || return 130; menu=""; }
      while IFS=$'\t' read -r kind key label; do
        case "$kind" in
          note) printf '%s\n' "$key" | text ;;
          model)
            if [[ $key = download:* && $FILES_RC != 0 ]]; then
              printf '\nThe file check failed. Refresh model information to review unfinished downloads.\n' | text
              continue
            fi
            models_found+=("$key"); labels+=("${label//$'\x1f'/$'\n'}") ;;
        esac
      done <<<"$menu"
    fi
    models_found+=(again back)
    labels+=("Refresh model information" "Back")
    if (( ${#models_found[@]} == 2 )); then start=1
    elif [ -n "$focus" ]; then start=$(menu_position --or-back "$focus" "${models_found[@]}")
    else start=0; fi
    choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Models on this cluster" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    focus=${models_found[$choice]}
    case "$focus" in
      again) forget ;;
      back) return 0 ;;
      download:*) unfinished_download "$focus" || return $? ;;
      *) selected_model "$focus" || return $? ;;
    esac
  done
}

# Registration from Storage and Models uses the same scan and the same review.
registration_page() {
  local title="$1" MODELS_PATH="$MODELS_PATH › $1" spec label menu choice=0 rc
  local -a specs=() labels=()
  menu=$(view registration) || return $?
  while IFS=$'\t' read -r spec label; do
    [ -n "$spec" ] || continue
    specs+=("$spec"); labels+=("$label")
  done <<<"$menu"
  if (( ${#specs[@]} > 1 )); then
    choice=$(_UI_MENU_PATH="$MODELS_PATH › Select a recipe" \
      choose_index "Register files for which recipe?" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    (( choice < ${#specs[@]} )) || return 0
  fi
  plan_page "$title" "find:${specs[$choice]:-report}"
}

review_registered() {
  local choice rc menu key label
  local -a keys=() labels=()
  choice=$(_UI_MENU_PATH="$MODELS_PATH › Registration complete" \
    choose_index "Registration complete" "Review registered files…" "Back") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
  [ "$choice" = 0 ] || return 0
  capture after-registration || return $?
  if [ -z "$FILES_ERROR" ]; then
    menu=$(view registration --plan "$PLAN") || { [ "$?" != 130 ] || return 130; menu=""; }
    while IFS=$'\t' read -r key label; do
      [ -n "$key" ] || continue
      keys+=("$key"); labels+=("${label//$'\x1f'/$'\n'}")
    done <<<"$menu"
  fi
  if (( ${#keys[@]} == 0 )); then
    printf '\nPulsar could not confirm the registered files. Refresh model information.\n' | text
    wait_continue "Review registered files" || return $?
    return 0
  fi
  if (( ${#keys[@]} > 1 )); then
    choice=$(_UI_MENU_PATH="$MODELS_PATH › Review registered files" \
      choose_index "Review registered files" "${labels[@]}" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    (( choice < ${#keys[@]} )) || return 0
  fi
  selected_model "${keys[$choice]}"
}

# Enter the selected task directly. The standalone page below keeps its existing choices.
model_task() {
  local MODELS_PATH="${PULSAR_MENU_PARENT:-Home › Models}" rc=0
  case "$1" in
    --local|--refresh)
      [ "$1" = --local ] || forget
      local_models
      return $? ;;
  esac
  capture || return $?
  if [ -n "$FILES_ERROR" ]; then
    printf '\nModel files are unknown. %s\n' "$FILES_ERROR" | text
    wait_continue "Model information" || return $?
    return 0
  fi
  case "$1" in
    --download) download_form || rc=$? ;;
    --register) registration_page "Register existing model files" || rc=$? ;;
  esac
  [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  return 0
}

# Use the same editor as Cluster settings. A return from it invalidates
# the file scan and any choices based on the previous archive location.
archive_editor() {
  local rc=0
  PULSAR_MENU_PARENT="$1" "$REPO_DIR/pulsar" configure archive-root menu || rc=$?
  forget
  return "$rc"
}

# Keep Back selected until the effective location is available. A process
# override can keep the saved setting from taking effect.
archive_ready() {
  local path="$1" setting choice rc
  while true; do
    rc=0
    setting=$(models archive-status) || rc=$?
    [ "$rc" != 130 ] || return 130
    if [ "$rc" = 0 ]; then
      printf '\n%s\n' "$setting"
      return 0
    fi
    printf '\n%s\n' "$setting"
    printf 'Archives need an existing, readable directory. Setting a location does not change model files.\n' | text
    choice=$(_UI_MENU_PATH="$path" PULSAR_CHOOSE_DEFAULT=1 \
      choose_index "Set archive location" "Set archive location…" "Back") || return $?
    [ "$choice" = 0 ] || return 1
    archive_editor "$path" || return $?
  done
}

# Choose a recipe, one or more matching archives and a confirmed destination.
# Return to the previous selector on Back. Reread manifests on every visit.
restore_page() {
  local MODELS_PATH="$MODELS_PATH › Restore a model" rc choice menu kind key label title path start
  local step=0 spec="" selection="" model=""
  local -a keys=() labels=() selections=("" "" "") selectors=()
  while true; do
    capture || return $?
    [ -z "$FILES_ERROR" ] || return "$CHANGED"
    selectors=()
    path=$MODELS_PATH
    if (( step > 0 )); then selectors+=(--spec "$spec"); path+=" › $model"; fi
    if (( step > 1 )); then selectors+=(--selection "$selection"); fi
    case "$step" in
      0) title="Select a catalog recipe" ;;
      1) title="Select archived files" ;;
      2) title="Select a destination machine" ;;
    esac
    menu=$(view restore-options "${selectors[@]}") || {
      rc=$?
      [ "$rc" != 130 ] || return 130
      # A failed read can leave partial output. Keep only Back on this step.
      menu=""
      printf '\nCould not load the restore choices. Go back to choose again or refresh storage information.\n' | text
    }
    keys=() labels=()
    while IFS=$'\t' read -r kind key label; do
      case "$kind" in
        note) printf '%s\n' "$label" | text ;;
        option) keys+=("$key"); labels+=("$label") ;;
      esac
    done <<<"$menu"
    start=0
    if [ -n "${selections[$step]}" ]; then
      start=$(menu_position "${selections[$step]}" "${keys[@]}")
      if [ "${keys[$start]:-}" != "${selections[$step]}" ]; then
        printf '\nThe previous selection is no longer available. Choose again or go back.\n' | text
        start=${#keys[@]}
      fi
    fi
    rc=0
    choice=$(_UI_MENU_PATH="$path › $title" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "$title" "${labels[@]}" "Back") || rc=$?
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    if [[ $rc != 0 ]] || (( choice >= ${#keys[@]} )); then
      (( step > 0 )) || return 0
      step=$((step - 1))
      continue
    fi
    key=${keys[$choice]}
    if [ "$key" != "${selections[$step]}" ] && (( step < 2 )); then
      selections[2]=""
      [ "$step" != 0 ] || selections[1]=""
    fi
    selections[$step]=$key
    case "$step" in
      0) spec=$key model=${labels[$choice]} step=1 ;;
      1) selection=$key step=2 ;;
      2)
        plan_page "Review restore" "restore:$spec:$selection:$key" || rc=$?
        [ "$rc" = 0 ] || return "$rc" ;;
    esac
  done
}

storage_archives() {
  local MODELS_PATH="$MODELS_PATH › Archives" choice rc start=0 focus=""
  local -a actions=(backup restore check location back)
  local -a labels=("Back up a model…" "Restore a model…" "Verify backups…" "Archive location…" "Back")
  while true; do
    archive_ready "$MODELS_PATH" || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
    choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT="$start" \
      choose_index "Archives" "${labels[@]}") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
    focus=${actions[$choice]} rc=0
    case "$focus" in
      backup) intent_page backup "Back up a model" || rc=$? ;;
      restore) restore_page || rc=$? ;;
      check) intent_page check "Verify backups" || rc=$? ;;
      location) archive_editor "$MODELS_PATH" || rc=$? ;;
      back) return 0 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
    if [ -n "$FILES_ERROR" ]; then return "$CHANGED"; fi
  done
}

storage_page() {
  local MODELS_PATH="Home › Storage" mode=view action=disk rc choice
  local PULSAR_MENU_SESSION="${PULSAR_MENU_SESSION:-}"
  if [ -z "${PULSAR_MENU_SESSION:-}" ]; then mode=direct; fi
  while true; do
    rc=0
    if [ -n "$FILES_ERROR" ]; then
      printf '\n✗ Model files are unknown. %s\n' "$FILES_ERROR" | text
      choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT=1 \
        choose_index "Storage" "Refresh storage information" "Back") \
        || { rc=$?; [ "$rc" -ne 130 ] || return 130; return 0; }
      [ "$choice" = 0 ] || return 0
      FILES_ERROR=""
      forget
    fi
    if [[ $mode = direct || ${#REFRESH[@]} != 0 ]]; then
      capture || return $?
      [ -z "$FILES_ERROR" ] || continue
      REFRESH=()
    fi
    if [ -z "$PULSAR_MENU_SESSION" ]; then mode=direct; fi
    python3 "$REPO_DIR/scripts/storage_overview.py" "$mode" "$WORK" "$action" || rc=$?
    case "$rc" in
      0) return 0 ;;
      10) mode=direct; PULSAR_MENU_SESSION=""; FILES_AT=0; continue ;;
      20) action=$(<"$WORK/selection") ;;
      *) return "$rc" ;;
    esac
    # A different session may have invalidated the private copy while this page
    # was open. Rejoin the shared check before opening any plan.
    if [ "$mode" = view ]; then FILES_AT=0; fi
    rc=0
    case "$action" in
      files) PULSAR_MENU_PARENT="$MODELS_PATH" "$REPO_DIR/pulsar" models files || rc=$?
             FILES_AT=0 ;;
      free) intent_page free "Free up space" || rc=$? ;;
      move) intent_page move "Move model files" || rc=$? ;;
      archives) storage_archives || rc=$? ;;
      find)
        capture || return $?
        [ -z "$FILES_ERROR" ] || continue
        registration_page "Review unregistered files" || rc=$? ;;
      again) forget ;;
      *) return 1 ;;
    esac
    [[ $rc != 90 && $rc != 130 ]] || return "$rc"
  done
}

case "${1:-}" in
  --storage) READ+=(--caller storage); storage_page; exit $? ;;
  --local|--refresh|--download|--register) READ+=(--caller models); model_task "$1"; exit $? ;;
esac

focus="" start=0
while true; do
  rc=0
  capture || rc=$?
  [ "$rc" -ne 130 ] || exit 130
  if [ -n "$FILES_ERROR" ]; then
    printf '\n✗ Models and disk space could not be checked: %s. What is on the nodes is unknown, not absent.\n' \
      "$FILES_ERROR" | text
    choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT=1 choose_index "Models and disk space" "Look again" "Back") \
      || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
    [ "$choice" = 0 ] || exit 0
    forget
    continue
  fi
  # Each choice is a card: its label, a second line where the label cannot say what it does, and
  # a blank line after the last choice of a group. When the page and the cards do not fit the
  # terminal's rows together but the page and the labels alone do, the labels alone are shown,
  # so the page stays on screen above its choices.
  actions=() labels=() cards=()
  menu_rows=$(view choices) || exit $?
  [ -n "$menu_rows" ] || exit 1
  while IFS=$'\t' read -r action label card; do
    actions+=("$action"); labels+=("$label"); cards+=("${card//$'\x1f'/$'\n'}")
  done <<<"$menu_rows"
  screen=$(view page) || { [ "$?" != 130 ] || exit 130; screen=""; }
  lines=$(printf '%s\n' "$screen" | wc -l)
  card_rows=$(choice_rows "${cards[@]}")
  if ! rows=$(_ui_terminal_rows) || [ $((lines + 1 + card_rows + 5)) -le "$rows" ] \
      || [ $((lines + 1 + ${#labels[@]} + 5)) -gt "$rows" ]; then
    labels=("${cards[@]}")
  fi
  [ -z "$screen" ] || PAGE_OUTPUT_HINT='↑/↓ scroll · q storage actions' \
    show_screen "$(choice_rows "${labels[@]}")" "$screen" page "${READ[@]}" \
    || { rc=$?; [ "$rc" -ne 130 ] || exit 130; }
  [ -z "$focus" ] || start=$(menu_position "$focus" "${actions[@]}")
  choice=$(_UI_MENU_PATH="$MODELS_PATH" PULSAR_CHOOSE_DEFAULT="$start" \
    choose_index "Models and disk space" "${labels[@]}") \
    || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || exit "$rc"; exit 0; }
  [ -z "$MODELS_PATH" ] || focus=${actions[$choice]}
  rc=0
  case "${actions[$choice]}" in
    free) intent_page free "Free up space" || rc=$? ;;
    keep) intent_page keep "Keep a model on the cluster" || rc=$? ;;
    move) intent_page move "Move a model to another node" || rc=$? ;;
    backup) intent_page backup "Back up a model to the archive" || rc=$? ;;
    check) intent_page check "Check the archive copies" || rc=$? ;;
    # One plan from the page's scan: what it can record, then what it cannot.
    find) plan_page "Record model files" find || rc=$? ;;
    download)
      download_page || rc=$?
      [[ $rc = 90 || $rc = 130 ]] || rc=0 ;;
    ready)
      # Serve a model…'s list and plan, without Start. It exits 4 when its plan
      # ran; then the page looks again, and otherwise reuses its scan.
      PULSAR_MENU_PARENT="$MODELS_PATH" "$REPO_DIR/scripts/serve-menu.sh" --ready || rc=$?
      [ "$rc" -ne 4 ] || forget
      [[ $rc = 90 || $rc = 130 ]] || rc=0 ;;
    again) forget ;;
    *) exit 0 ;;
  esac
  [[ $rc != 90 && $rc != 130 ]] || exit "$rc"
done
