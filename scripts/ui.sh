#!/usr/bin/env bash
# Shared Gum menu and prompt helpers for home, catalog, topology and archive
# menus. Source only.
# shellcheck shell=bash

if [ -n "${_PULSAR_SCRIPTS_UI:-}" ]; then
  return 0 2>/dev/null || exit 0
fi
_PULSAR_SCRIPTS_UI=1

# Locate this file with bash builtins. Tests source ui.sh with PATH containing
# only bash and uname, so dirname is unavailable.
_ui_source="${BASH_SOURCE[0]}"
_ui_dir="${_ui_source%/*}"
[ "$_ui_dir" != "$_ui_source" ] || _ui_dir=.
_ui_dir="$(cd "$_ui_dir" && pwd)"
unset _ui_source
# Expect REPO_DIR from caller (lib.sh or home/wizard bootstrap).
if [ -z "${REPO_DIR:-}" ]; then
  REPO_DIR="$(cd "$_ui_dir/.." && pwd)"
fi
# shellcheck source=interrupt.sh
. "$_ui_dir/interrupt.sh"
unset _ui_dir

# ---------------------------------------------------------------------------
# One renderer: Gum. Every menu action is also a command.
# ---------------------------------------------------------------------------
# Menus and prompts draw only with Gum. Gum runs when stdin and stderr are
# terminals (PULSAR_FORCE_GUM=1 skips that check for tests), TERM is set and
# not dumb, and an executable is found: GUM_BIN, the vendored build on
# aarch64 Linux, or gum on PATH. Otherwise a menu entry's require_gum names
# the equivalent commands and exits 2; there is no plain-text copy of any
# menu.
#
# Color: never rely on Gum defaults (Charm pink/purple). With color, every
# call passes the full blue palette:
#   PULSAR_ACCENT (default bright blue 12) — choose cursor/header/selected
#     and confirm prompt
#   confirm selected button — blue bg 4 + bright fg 15
#   Ordinary list items: no colored backgrounds.
# NO_COLOR or PULSAR_COLOR=never passes no color flags and runs Gum with
# NO_COLOR=1, so its defaults draw no color either. page_output runs the
# command it captures with PULSAR_COLOR=always (unless never), so a page keeps
# the styles scripts/terminal_format.py gives a terminal.

PULSAR_ACCENT="${PULSAR_ACCENT:-12}"
_PULSAR_CONFIRM_SELECTED_FG="${PULSAR_CONFIRM_SELECTED_FG:-15}"
_PULSAR_CONFIRM_SELECTED_BG="${PULSAR_CONFIRM_SELECTED_BG:-4}"

pulsar_color_enabled() {
  if [ -n "${NO_COLOR:-}" ]; then
    return 1
  fi
  case "${PULSAR_COLOR:-}" in
    never|0|no|off|false) return 1 ;;
  esac
  return 0
}

# ---------------------------------------------------------------------------
# Gum discovery (interactive terminal; then GUM_BIN / vendored / system)
# ---------------------------------------------------------------------------
VENDORED_GUM="${VENDORED_GUM:-$REPO_DIR/third_party/gum/linux-arm64/gum}"
GUM_CMD=""
have_gum=0

_ui_resolve_gum() {
  GUM_CMD=""
  have_gum=0
  case "${TERM:-}" in
    dumb|"") return 0 ;;
  esac
  # Gum draws on stderr and reads keys from stdin. Without both terminals a
  # hidden prompt would wait for keystrokes, so no menu opens at all.
  if [ "${PULSAR_FORCE_GUM:-0}" != 1 ]; then
    if ! [ -t 0 ] || ! [ -t 2 ]; then
      return 0
    fi
  fi
  if [ -n "${GUM_BIN:-}" ]; then
    if [ -x "$GUM_BIN" ]; then
      GUM_CMD="$GUM_BIN"
    else
      printf 'warning: GUM_BIN is not executable: %s\n' "$GUM_BIN" >&2
    fi
  elif [ "$(uname -s)" = Linux ] && [ "$(uname -m)" = aarch64 ] \
      && [ -x "$VENDORED_GUM" ]; then
    GUM_CMD="$VENDORED_GUM"
  elif command -v gum >/dev/null 2>&1; then
    GUM_CMD=$(command -v gum)
  fi
  [ -z "$GUM_CMD" ] || have_gum=1
}

_ui_resolve_gum

# gum_available: whether menus and prompts can draw here.
gum_available() {
  [ "$have_gum" = 1 ]
}

# elapsed_text SECONDS — a duration for an outcome line, such as "2m 5s".
elapsed_text() {
  local seconds="$1"
  if [ "$seconds" -ge 3600 ]; then printf '%dh %dm' $((seconds / 3600)) $((seconds % 3600 / 60))
  elif [ "$seconds" -ge 60 ]; then printf '%dm %ds' $((seconds / 60)) $((seconds % 60))
  else printf '%ds' "$seconds"; fi
}

# report_outcome ACTION LABEL SUBJECT STATUS ELAPSED [--preview|--recorded]
# Prints an operation's outcome worded by what its exit status means, so a
# "no" (1) and "couldn't tell" (3) read differently. Callers report
# interruptions themselves.
report_outcome() {
  PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m scripts.menu_outcome \
    --repo-root "$REPO_DIR" --action "$1" --label "$2" --subject "$3" --status "$4" --elapsed "$5" "${@:6}"
}

# require_gum WHAT [COMMAND WHAT_IT_DOES]...
# A menu or guided flow opens only with Gum. Otherwise print the equivalent
# commands, one complete ./pulsar command per line with what it does as a
# shell comment, so any line can be pasted as it is, and exit 2 instead of
# opening a degraded copy.
require_gum() {
  ! gum_available || return 0
  local what="$1" width=0 i
  shift
  local -a steps=("$@")
  printf 'error: %s needs an interactive terminal with Gum. Run the same steps as commands:\n' "$what" >&2
  for ((i = 0; i < ${#steps[@]}; i += 2)); do [ "${#steps[$i]}" -le "$width" ] || width=${#steps[$i]}; done
  while [ $# -ge 2 ]; do
    printf '  %-*s  # %s\n' "$width" "$1" "$2" >&2
    shift 2
  done
  exit 2
}

# A menu shows output it captured on this terminal: the home status, a page,
# a preview. Its commands style that output as for a terminal
# (PULSAR_COLOR=always, scripts/terminal_format.py) unless the operator turned
# styles off; NO_COLOR still removes the colors. Call after require_gum.
ui_keep_styles() {
  [ -t 1 ] || return 0
  case "${PULSAR_COLOR:-}" in
    never|0|no|off|false) ;;
    *) export PULSAR_COLOR=always ;;
  esac
}

# Every primitive below draws with Gum only. Menu entries call require_gum
# first; this refusal only stops a prompt that would otherwise wait unseen.
_ui_require_gum() {
  ! gum_available || return 0
  printf 'error: this prompt needs an interactive terminal with Gum\n' >&2
  return 2
}

# _ui_gum ARGS... runs Gum; without color it runs with NO_COLOR=1.
_ui_gum() {
  if [ "$1" = choose ] && [ -n "${_UI_DECISION_SIZE:-}" ]; then
    local -a gum=("$GUM_CMD")
    if ! pulsar_color_enabled; then gum=(env NO_COLOR=1 "$GUM_CMD"); fi
    _ui_gum_at_size "$_UI_DECISION_SIZE" "${gum[@]}" "$@"
  elif pulsar_color_enabled; then
    "$GUM_CMD" "$@"
  else
    NO_COLOR=1 "$GUM_CMD" "$@"
  fi
}

# _ui_gum_esc_line LINE: removes the line Gum printed on stderr after Esc.
# Gum 0.17 ends a choose or input left with Esc by printing "nothing
# selected" or "not submitted" on stderr, after it has cleared its menu, and
# exits 1. The menu is drawn on stderr too, so the line cannot be filtered
# without losing the terminal (colors and width), and Gum has no setting to
# leave it out. Call this only after that exit with nothing chosen: it moves
# up one line and clears it, and only where the line is known to be there:
# stderr is a terminal at least as wide as LINE, so it took one line, and
# Gum is a 0.17 release, whose Esc line was observed. Other Gum releases,
# output off a terminal and every other Gum message are left as they are.
_ui_gum_esc_line() {
  local line="$1" version columns
  [ -t 2 ] || return 0
  version=$("$GUM_CMD" --version 2>/dev/null) || return 0
  [[ "$version" =~ ^gum\ version\ v0\.17\. ]] || return 0
  if columns=$(_ui_terminal_columns) && [ "$columns" -le "${#line}" ]; then
    return 0
  fi
  printf '\033[1A\r\033[2K' >&2
}

# Style flags: layout always; color only when color is enabled, and then the
# complete palette.
_ui_gum_choose_style_args() {
  GUM_CHOOSE_STYLE_ARGS=()
  if pulsar_color_enabled; then
    GUM_CHOOSE_STYLE_ARGS+=(
      --cursor.foreground="$PULSAR_ACCENT"
      --header.foreground="$PULSAR_ACCENT"
      --selected.foreground="$PULSAR_ACCENT"
    )
  fi
  GUM_CHOOSE_STYLE_ARGS+=(--padding "${1:-1 0}")
}

# Without colour Gum's confirm marks the selected answer with nothing at all
# (under NO_COLOR it drops every attribute), so plain mode clears every colour
# Gum would use, runs it without NO_COLOR, and marks the selected answer bold
# and underlined. Gum's own key hint is coloured, so it is hidden there and
# confirm says the keys under the question instead (_UI_CONFIRM_HINT).
_UI_CONFIRM_HINT="←/→ move · enter choose · y yes · n no"
_ui_gum_confirm_style_args() {
  GUM_CONFIRM_STYLE_ARGS=()
  if pulsar_color_enabled; then
    GUM_CONFIRM_STYLE_ARGS+=(
      --prompt.foreground="$PULSAR_ACCENT"
      --selected.foreground="$_PULSAR_CONFIRM_SELECTED_FG"
      --selected.background="$_PULSAR_CONFIRM_SELECTED_BG"
    )
  else
    GUM_CONFIRM_STYLE_ARGS+=(
      --prompt.foreground= --selected.foreground= --selected.background=
      --unselected.foreground= --unselected.background=
      --selected.bold --selected.underline
    )
  fi
  GUM_CONFIRM_STYLE_ARGS+=(--padding "${1:-1 0}")
  if [ "${2:-}" != native ]; then GUM_CONFIRM_STYLE_ARGS+=(--no-show-help); fi
}

_ui_gum_style_frame_args() {
  GUM_STYLE_FRAME_ARGS=(--border rounded)
  if pulsar_color_enabled; then
    GUM_STYLE_FRAME_ARGS+=(--border-foreground "$PULSAR_ACCENT")
  fi
  GUM_STYLE_FRAME_ARGS+=(--padding "0 1" --margin "1 0")
}

# The pager draws its own border; search matches use the accent palette.
_ui_gum_pager_style_args() {
  GUM_PAGER_STYLE_ARGS=(--show-line-numbers=false)
  if pulsar_color_enabled; then
    GUM_PAGER_STYLE_ARGS+=(
      --match.foreground="$PULSAR_ACCENT"
      --match-highlight.foreground="$_PULSAR_CONFIRM_SELECTED_FG"
      --match-highlight.background="$_PULSAR_CONFIRM_SELECTED_BG"
    )
  fi
}

# Without colour Gum draws an input's placeholder exactly like typed text and
# its cursor not at all (under NO_COLOR it drops every attribute). So plain
# mode clears every colour Gum would use and runs it without NO_COLOR: the
# cursor is then a reverse-video block, the placeholder moves to the header as
# "Example: …", and Gum's coloured key hint is hidden for _UI_INPUT_HINT.
_UI_INPUT_HINT="enter submit · esc cancel"
_ui_gum_input_style_args() {
  GUM_INPUT_STYLE_ARGS=()
  if pulsar_color_enabled; then
    GUM_INPUT_STYLE_ARGS+=(
      --prompt.foreground="$PULSAR_ACCENT"
      --header.foreground="$PULSAR_ACCENT"
      --placeholder.foreground="8"
    )
  else
    GUM_INPUT_STYLE_ARGS+=(
      --prompt.foreground= --header.foreground= --placeholder.foreground= --cursor.foreground=
      --cursor.mode=static --no-show-help
    )
  fi
  GUM_INPUT_STYLE_ARGS+=(--padding "1 0")
}

# emit_frame
# Reads stdin and prints it in a rounded border (accent-colored with color).
emit_frame() {
  _ui_require_gum || return
  _ui_gum_style_frame_args
  _ui_gum style "${GUM_STYLE_FRAME_ARGS[@]}"
}

# emit_error
# Reads stdin and prints it in bold on stderr (red with color).
emit_error() {
  _ui_require_gum || return
  local -a style=(--bold)
  if pulsar_color_enabled; then
    style=(--foreground 1 --bold)
  fi
  echo >&2
  _ui_gum style "${style[@]}" >&2
}

# prompt_input HEADER [PLACEHOLDER [CURRENT]]
# With CURRENT, edit that value and let the form validate an empty submission.
# Without it, empty input cancels. Esc returns 1 and Ctrl-C returns 130.
prompt_input() {
  local header="$1" placeholder="${2:-}" out rc columns
  local -a gum=(_ui_gum) value=()
  local hint=$_UI_INPUT_HINT
  if [ "$#" -ge 3 ]; then
    value=(--value="$3")
    hint="enter submit · esc ${PULSAR_INPUT_ESC:-cancel}"
  fi
  _ui_require_gum || return
  if ! pulsar_color_enabled; then
    # Plain mode (see _ui_gum_input_style_args): the example is said above the
    # field, never drawn in it, so it cannot be read as typed text.
    [ -z "$placeholder" ] || header+=$'\n'"Example: $placeholder"
    header+=$'\n'"$hint"
    placeholder=""
    gum=(env -u NO_COLOR "$GUM_CMD")
  elif [ "$#" -ge 3 ]; then
    header+=$'\n'"$hint"
    value+=(--no-show-help)
  fi
  # Gum cuts a header line wider than the terminal: it wraps between words.
  if columns=$(_ui_terminal_columns); then
    header=$(_ui_wrap "$columns" "$header")
  fi
  _ui_gum_input_style_args
  set +e
  out=$("${gum[@]}" input \
    "${GUM_INPUT_STYLE_ARGS[@]}" "${value[@]}" \
    --header "$header" \
    --placeholder "$placeholder")
  rc=$?
  set -e
  if ! keep_interrupt "$rc"; then
    return 130
  fi
  # Esc: Gum's "not submitted" line goes, so the screen keeps what was there.
  [ "$rc" -ne 1 ] || [ -n "${out:-}" ] || _ui_gum_esc_line "not submitted"
  if [[ $rc != 0 || ( -z $out && $# -lt 3 ) ]]; then
    return 1
  fi
  printf '%s\n' "$out"
}

# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------
# _ui_terminal_rows
# Prints the terminal's height. Gum draws on stderr while callers capture
# stdout, so the size is read from stderr; $LINES is the fallback.
_ui_terminal_rows() {
  local size rows
  size=$(stty size <&2 2>/dev/null) || size=""
  rows=${size%% *}
  [[ "$rows" =~ ^[1-9][0-9]*$ ]] || rows=${LINES:-}
  [[ "$rows" =~ ^[1-9][0-9]*$ ]] || return 1
  printf '%s\n' "$rows"
}

# _ui_terminal_columns
# Prints the terminal's width, read like its height; $COLUMNS is the fallback.
_ui_terminal_columns() {
  local size columns
  size=$(stty size <&2 2>/dev/null) || size=""
  columns=${size##* }
  [[ "$columns" =~ ^[1-9][0-9]*$ ]] || columns=${COLUMNS:-}
  [[ "$columns" =~ ^[1-9][0-9]*$ ]] || return 1
  printf '%s\n' "$columns"
}

# _ui_card_page ROWS OPTION... — how many options of a card menu one page
# shows. Gum's --height counts options, not lines, and pages in fixed blocks
# (page 2 holds options N+1 to 2N), so every block of N options must fit: in
# ROWS - 5 lines (padding and the two-line header) when one page holds them
# all, else in ROWS - 6, since Gum then adds a blank line and the page dots.
# Gum cuts a taller view from the top, padding and title first; the limits
# were measured with the bundled Gum (tests/test_ui_confirm.py checks them).
# A page must also not start with a model's later spec, whose model name would
# be on the page before: given after the gutter strip, only such an option
# starts with a space. Of the sizes that fit and keep groups whole, the one
# with the fewest pages and then the fewest options per page wins, so pages
# come out even and a last page rarely holds one option alone. When no size
# keeps every group whole, as for a model taller than a page, the largest
# size that fits wins.
_ui_card_page() {
  local rows="$1" option newlines total=0 size start end sum i fits whole pages
  local largest=1 best=0 fewest=0
  shift
  local -a heights=() later=()
  for option in "$@"; do
    newlines=${option//[!$'\n']/}
    heights+=($((${#newlines} + 1)))
    total=$((total + ${#newlines} + 1))
    if [[ "$option" == " "* ]]; then later+=(1); else later+=(0); fi
  done
  if [ "$total" -le $((rows - 5)) ]; then
    printf '%s\n' "$#"
    return 0
  fi
  for ((size = 1; size <= $#; size++)); do
    fits=1 whole=1
    for ((start = 0; start < $# && fits; start += size)); do
      sum=0 end=$((start + size < $# ? start + size : $#))
      for ((i = start; i < end; i++)); do sum=$((sum + heights[i])); done
      [ "$sum" -le $((rows - 6)) ] || fits=0
      [ "$start" -eq 0 ] || [ "${later[start]}" = 0 ] || whole=0
    done
    [ "$fits" = 1 ] || continue
    largest=$size
    [ "$whole" = 1 ] || continue
    pages=$((($# + size - 1) / size))
    if [ "$best" = 0 ] || [ "$pages" -lt "$fewest" ]; then
      best=$size fewest=$pages
    fi
  done
  printf '%s\n' "$((best > 0 ? best : largest))"
}

# _ui_wrap WIDTH TEXT [choice]
# TEXT with each of its lines wrapped between words to WIDTH columns. A word
# wider than WIDTH, such as a long unbroken name, gets a row of its own and is
# not split there, so the words around it stay whole. For a plain menu
# choice, also split an overlong word so Gum cannot hide its distinguishing
# end. Characters are counted, not their display width.
_ui_wrap() {
  local width="$1" text="$2" part word row out=""
  local -a words
  while IFS= read -r part || [ -n "$part" ]; do
    read -r -a words <<<"$part"
    row=""
    for word in "${words[@]}"; do
      if [ -z "$row" ]; then
        row=$word
      elif [ $((${#row} + 1 + ${#word})) -le "$width" ]; then
        row+=" $word"
      else
        out+="${out:+$'\n'}$row"
        row=$word
      fi
      if [[ ${3:-} = choice ]]; then
        while ((width > 0 && ${#row} > width)); do
          out+="${out:+$'\n'}${row:0:width}"
          row=${row:width}
        done
      fi
    done
    out+="${out:+$'\n'}$row"
  done <<<"$text"
  printf '%s\n' "$out"
}

# menu_position [--or-back] KEY KEYS... restores an ordinary menu item by identity.
# On a refreshed object list use Back when the selected object disappears.
# Confirmations and recovery screens always set their own safe default.
menu_position() {
  local back=0 fallback=0
  if [ "$1" = --or-back ]; then back=1; shift; fi
  local key="$1" value position=0
  shift
  for value in "$@"; do
    if [ "$key" = "$value" ]; then printf '%s\n' "$position"; return 0; fi
    if [[ $back = 1 && $value = back ]]; then fallback=$position; fi
    position=$((position + 1))
  done
  printf '%s\n' "$fallback"
}

# choose_recipe_index TITLE PATH DEFAULT QUERY LABEL...
# Both recipe lists render the same local filters. Their read_cards functions
# supply the printable query and distinct counts. An empty RECIPE_INDEX asks
# the caller to redraw from its catalog. No inventory or plan runs here.
choose_recipe_index() {
  local title="$1" path="$2" start="$3" query="$4" choice rc count answer selected=0
  local location="$path" search="Search by model name…" machines="Filter by machine count…" clear="Clear filters" rows
  local -a counts=(0) labels=("Any machine count")
  shift 4
  RECIPE_INDEX=""
  [ -z "$query" ] || search+=" ($query)"
  [ "$FILTER_MACHINES" = 0 ] || machines+=" ($FILTER_MACHINES)"
  if [ "${#CARD_IDS[@]}" = 0 ]; then
    clear+=" — no matching recipes"
    start=2
  else
    start=$((start + 3))
  fi
  # Short pages may put the controls above the first visible recipe.
  if rows=$(_ui_terminal_rows) && ((rows <= 14 && start >= 3)); then
    location+=" · ↑ to filters"
  fi
  choice=$(_UI_MENU_PATH="$location" PULSAR_CHOOSE_DEFAULT="$start" \
    choose_index "$title" "$search" "$machines" "$clear" "$@") || return $?
  case "$choice" in
    0)
      answer=$(prompt_input "Search by model name" "org/model") \
        || { rc=$?; keep_interrupt "$rc" || return 130; return 0; }
      FILTER_MODEL=$answer ;;
    1)
      for count in "${CARD_COUNTS[@]}"; do
        if [ "$count" = "$FILTER_MACHINES" ]; then selected=${#counts[@]}; fi
        counts+=("$count")
        if [ "$count" = 1 ]; then labels+=("1 machine"); else labels+=("$count machines"); fi
      done
      choice=$(_UI_MENU_PATH="$path › Filter by machine count" PULSAR_CHOOSE_DEFAULT="$selected" \
        choose_index "Filter by machine count" "${labels[@]}" "Back") \
        || { rc=$?; [[ $rc != 90 && $rc != 130 ]] || return "$rc"; return 0; }
      [ "$choice" -lt "${#counts[@]}" ] || return 0
      FILTER_MACHINES=${counts[$choice]} ;;
    2) FILTER_MODEL="" FILTER_MACHINES=0 ;;
    *) RECIPE_INDEX=$((choice - 3)) ;;
  esac
}

# choose_index HEADER OPTION...
# Prints the selected zero-based option index. Gum shows each label and
# returns its hidden index, so a label's whole row is available to its text.
# Gum maps each label to one value, so a repeated label gets a " (2)" suffix
# and stays selectable. The list is as tall as its options and the terminal
# allow, so no option waits on a second page.
# An option with several lines, a card such as a spec under its model's name
# in the catalog list, is one cursor stop. Card lines come at their screen
# columns and may carry styles; a menu with cards pages so its title stays on
# screen and each page starts with a model's name or a single-line choice
# where it can (see _ui_card_page). Long plain labels become cards too.
# PULSAR_CHOOSE_DEFAULT=N starts the cursor on option N.
# _UI_CHOOSE_ABOVE reserves rows for a summary above this menu.
# _UI_OPTIONAL_GAPS counts trailing newlines added to group single-line actions.
# Ordinary submenus can pass their path in _UI_MENU_PATH. From the third
# submenu on, Home follows Back and returns 90 through each caller. A
# standalone command, confirmation, input or report has no menu path.
# _UI_KEEP_PARENT is the number of ancestors to retain for the selected
# object, including any intervening group menus.
# Returns 1 on Esc or cancel and 130 on Ctrl-C, so a nested menu can
# step back on Esc and leave entirely on Ctrl-C.
choose_index() {
  local header="$1" home="" path="${_UI_MENU_PATH:-}"
  shift
  if [ "$#" -eq 0 ]; then
    return 1
  fi
  _ui_require_gum || return
  local entries=() labels=() option label candidate suffix out rc selected rows gap input=""
  local index=1 height=$# default="${PULSAR_CHOOSE_DEFAULT:-}" cards=0
  local -a initial=() card_args=()
  local -A seen=()
  local columns formatted=0 limit=0
  local -a parts=()
  columns=$(_ui_terminal_columns) || columns=""
  if [[ $path == "Home › "* ]]; then
    # Decisions can show the path. Only ordinary menus get a Home action.
    if [[ ! -v _UI_DECISION_SIZE && $path == "Home › "*" › "*" › "* ]]; then
      set -- "$@" "Home"
      home=$#
      height=$#
    fi
    header=$path
    # Drop ancestors first. Keep the last title, including its object,
    # intact even if the title itself must wrap.
    while ((columns > 0 && ${#header} > columns)) && [[ $path == *" › "* ]]; do
      case "${_UI_KEEP_PARENT:-}" in
        1) [[ $path == *" › "*" › "* ]] || break ;;
        2) [[ $path == *" › "*" › "*" › "* ]] || break ;;
        3) [[ $path == *" › "*" › "*" › "*" › "* ]] || break ;;
      esac
      path=${path#*" › "}
      header="… › $path"
    done
  fi
  # Gum's own key hint names neither Esc nor what it does, so it is replaced by
  # Pulsar's under the title. PULSAR_CHOOSE_ESC says what Esc does (default back).
  local hint="↑/↓ move · enter choose · esc ${PULSAR_CHOOSE_ESC:-back}" title=$header extra=0
  # Gum cuts a header line wider than the terminal at its edge, so the title
  # wraps between words to the terminal's width; each row it adds takes one
  # row from the list. The hint stays one line.
  if [ -n "$columns" ]; then
    if ((${#hint} > columns)); then hint="↑↓ move · enter · esc ${PULSAR_CHOOSE_ESC:-back}"; fi
    if [ -n "$path" ]; then
      title=$(_ui_wrap "$columns" "$header" choice)
    else
      title=$(_ui_wrap "$columns" "$header")
    fi
    extra=$(($(printf '%s\n' "$title" | wc -l) - 1))
  fi
  if rows=$(_ui_terminal_rows); then
    rows=$((rows - extra))
    if [[ ${_UI_CHOOSE_ABOVE:-} =~ ^[1-9][0-9]*$ ]]; then rows=$((rows - _UI_CHOOSE_ABOVE)); fi
    limit=$((rows - 6))
    # Drop optional separators before paging. Only now do we know the
    # height of the wrapped title and whether the list includes Home.
    if [[ ${_UI_OPTIONAL_GAPS:-} =~ ^[1-9][0-9]*$ ]] && (( $# + _UI_OPTIONAL_GAPS + 5 > rows )); then
      set -- "${@%$'\n'}"
    fi
  fi
  for option in "$@"; do
    [[ "$option" != *$'\n'* ]] || formatted=1
  done
  cards=$formatted
  for option in "$@"; do
    label=${option//$'\t'/ } gap=""
    if [ "$formatted" = 1 ]; then
      # Gum draws its two-column cursor gutter before an option's first line
      # only and prints later lines as given, so a first line given at screen
      # columns gives its two leading spaces to the gutter.
      [[ "$label" != "  "* ]] || label=${label:2}
      # A card that ends a group ends with a newline, a blank line on screen;
      # a " (2)" suffix goes on its last line of text.
      [[ "$label" != *$'\n' ]] || { gap=$'\n'; label=${label%$'\n'}; }
    fi
    candidate=$label suffix=2
    while true; do
      # Compare displayed labels, including suffixes. Leave wrapping and
      # styles to the caller for cards that already have their own layout.
      if ((columns > 2 && ${#candidate} > columns - 2)) && [[ "$candidate" != *$'\n'* && "$candidate" != *$'\e'* ]]; then
        candidate=$(_ui_wrap "$((columns - 2))" "$candidate" choice)
        # An individual choice can exceed even a page of its own. Keep its
        # beginning and end, including any distinguishing suffix.
        local room=$((limit - ${#gap}))
        if ((room >= 3)) && [[ ! -v _UI_DECISION_SUMMARY ]]; then
          mapfile -t parts <<<"$candidate"
          if ((${#parts[@]} > room)); then
            printf -v candidate '%s\n' "${parts[@]:0:room/2}" "…" "${parts[@]: -((room-1)/2)}"
            candidate=${candidate%$'\n'}
          fi
        fi
        candidate=${candidate//$'\n'/$'\n  '}
        cards=1
      fi
      [ -n "${seen["x$candidate"]+x}" ] || break
      candidate="$label ($suffix)"
      suffix=$((suffix + 1))
    done
    seen["x$candidate"]=1
    labels+=("$candidate$gap")
    entries+=("$candidate$gap"$'\t'"$index")
    index=$((index + 1))
  done
  if [[ "$default" =~ ^[0-9]+$ ]] && [ "$default" -lt "$#" ]; then
    # Gum splits --selected at commas; a backslash keeps one in the label.
    initial=(--selected="${labels[$default]//,/\\,}")
  fi
  if [ "$cards" = 1 ]; then
    # Options are separated by the record separator, so they may hold
    # newlines; a trailing separator would be an empty option, which Gum
    # rejects. Gum strips styles from options unless told not to.
    card_args=(--input-delimiter=$'\x1e')
    # Wrapping a plain label must not turn on styles for the rest of the menu.
    if [ "$formatted" = 1 ]; then card_args+=(--no-strip-ansi); fi
    for option in "${entries[@]}"; do input+="${input:+$'\x1e'}$option"; done
  fi
  if [ -n "$rows" ]; then
    if [[ $cards = 1 || -n ${_UI_CHOOSE_ABOVE:-} ]]; then
      # Include page dots in the layout when a summary must stay visible.
      height=$(_ui_card_page "$rows" "${labels[@]}")
    elif [ $((rows - 5)) -ge 3 ] && [ "$height" -gt $((rows - 5)) ]; then
      height=$((rows - 5))
    fi
  fi
  local padding="1 0"
  hint=$'\n'"$hint"
  if [[ -v _UI_DECISION_SUMMARY ]]; then
    # Never page the approval away from its scope. Drop the key hint and
    # padding before refusing approval (76). Include all wrapped choices.
    local lines required
    required=$(PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m scripts.terminal_format \
      --screen-rows "${columns:-80}" <<<"$_UI_DECISION_SUMMARY") || return "$?"
    for option in "${labels[@]}"; do
      lines=${option//[!$'\n']/}
      required=$((required + ${#lines} + 1))
    done
    if [ -n "$rows" ] && ((required + 5 > rows)); then
      padding="0 0" hint=""
      ((required + 2 <= rows)) || return 76
    fi
    [ -n "$_UI_DECISION_SUMMARY" ] || return 76
    printf '\n%s\n' "$_UI_DECISION_SUMMARY" >&2
    height=$#
  fi
  _ui_gum_choose_style_args "$padding"
  set +e
  # Capture the selection on stdout only. Do NOT redirect Gum stderr: the
  # interactive TUI is drawn on stderr; silencing it makes the menu invisible.
  out=$(if [ "$cards" = 1 ]; then printf '%s' "$input"; else printf '%s\n' "${entries[@]}"; fi | _ui_gum choose \
    "${GUM_CHOOSE_STYLE_ARGS[@]}" "${initial[@]}" "${card_args[@]}" \
    --label-delimiter=$'\t' --height="$height" --no-show-help --header "$title$hint")
  rc=$?
  set -e
  if ! keep_interrupt "$rc"; then
    return 130
  fi
  if [ "$rc" = 75 ] && [ -n "${_UI_DECISION_SIZE:-}" ]; then return 75; fi
  # Esc: Gum's "nothing selected" line goes, so the screen keeps what was there.
  [ "$rc" -ne 1 ] || [ -n "${out:-}" ] || _ui_gum_esc_line "nothing selected"
  if [ "$rc" -ne 0 ] || [ -z "${out:-}" ]; then
    return 1
  fi
  # Gum prints the index alone; a test double may echo the whole entry.
  selected=${out##*$'\t'}
  if ! [[ "$selected" =~ ^[0-9]+$ ]] \
      || [ "$selected" -lt 1 ] || [ "$selected" -gt "$#" ]; then
    return 1
  fi
  [ "$selected" != "$home" ] || return 90
  printf '%s\n' "$((selected - 1))"
}

# Run only the Gum process that reads a decision at SIZE. A terminal resize
# invalidates even an answer already moving through the input queue. Wait for
# Gum to restore the terminal before the caller redraws with the safe default.
# The subshell keeps its signal handler out of the surrounding menu.
_ui_gum_at_size() (
  local size="$1" pid rc=0 resized=0
  shift
  if [ -z "$size" ]; then exec "$@"; fi
  trap 'resized=1' WINCH
  [ "$size" = "$(stty size <&2)" ] || return 75
  # Enter typed before Gum switches to raw input can arrive as a Down
  # keystroke and move No to Yes. Ignore input queued for an earlier view.
  python3 -c 'import termios; termios.tcflush(2, termios.TCIFLUSH)' || return "$?"
  # An explicit stdin keeps the keyboard (confirm) or label pipe (choose)
  # open for the background command. A foreground wait defers the trap.
  "$@" <&0 &
  pid=$!
  if [ "$resized" = 0 ]; then wait "$pid" || rc=$?; fi
  trap '' WINCH
  if [ "$resized" = 1 ]; then
    if kill -TERM "$pid" 2>/dev/null; then
      wait "$pid" || rc=$?
    fi
    keep_interrupt "$rc" || return 130
    return 75
  fi
  keep_interrupt "$rc" || return 130
  [ "$size" = "$(stty size <&2)" ] || return 75
  # Only this helper may request a redraw.
  [ "$rc" -ne 75 ] || return 1
  return "$rc"
)

# The summary is plain text. Render it at the actual width of this prompt,
# even if the caller's COLUMNS still describes a previous window.
_ui_question() {
  PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m scripts.terminal_format --question "$1" <<<"$2"
}

_ui_no_room() {
  local columns
  columns=$(_ui_terminal_columns) || columns=80
  _ui_wrap "$columns" 'Approval unavailable. Enlarge the terminal to see the whole decision.' >&2
}

# Read both dimensions together. A real prompt needs a known window.
_ui_decision_size() {
  local size
  [ -t 2 ] || return 0  # noninteractive test double
  if size=$(stty size <&2) && [[ "$size" =~ ^[1-9][0-9]*\ [1-9][0-9]*$ ]]; then
    printf '%s\n' "$size"
  else
    _ui_no_room
    return 1
  fi
}

# confirm MSG [yes|no]
# Returns 0 if affirmed, 1 if declined or the decision cannot fit, 130 on Ctrl-C.
confirm() {
  local question="$1" default=false msg hint rc size columns rows breaks padding help
  _ui_require_gum || return
  if [ "${2:-no}" = yes ]; then default=true; fi
  while true; do
    size=$(_ui_decision_size) || return "$?"
    if [ -n "$size" ]; then
      rows=${size%% *} columns=${size##* }
    else
      columns=$(_ui_terminal_columns) || columns=80
      rows=$(_ui_terminal_rows) || rows=""
    fi
    # Gum draws one column in. The buttons and padding use four more rows.
    if ((columns < 25)); then _ui_no_room; return 1; fi
    msg=$(_ui_question "$((columns - 2))" "$question") || return "$?"
    breaks=${msg//[!$'\n']/}
    padding="1 0" help=""
    local -a gum=("$GUM_CMD")
    if ! pulsar_color_enabled; then
      # Keep bold and underline for the selected answer in plain mode.
      gum=(env -u NO_COLOR "$GUM_CMD")
    fi
    hint=$_UI_CONFIRM_HINT
    if ((${#hint} > columns - 2)); then hint="←/→ move · y yes · n no"; fi
    if pulsar_color_enabled && ((columns >= 40)) && { [[ -z "$rows" ]] || ((${#breaks} + 7 <= rows)); }; then
      # The native hint takes a line and a blank row in color.
      help=native
    elif [[ -z "$rows" ]] || ((${#breaks} + 6 <= rows)); then
      msg+=$'\n'"$hint"
    elif ((${#breaks} + 5 > rows)); then
      if ((${#breaks} + 3 > rows)); then _ui_no_room; return 1; fi
      padding="0 0"
    fi
    _ui_gum_confirm_style_args "$padding" "$help"
    rc=0
    _ui_gum_at_size "$size" "${gum[@]}" confirm "${GUM_CONFIRM_STYLE_ARGS[@]}" \
      --default="$default" "$msg" || rc=$?
    [ "$rc" = 75 ] || return "$rc"
    default=false
  done
}

# Finish Start's read-only checks after approval and before Stop takes its
# exclusive lock. A running service can block the dry run before file checks.
check_start_before_stop() {
  local -a check=(python3 -m scripts.serve_plan before-stop --repo-root "$REPO_DIR" --plan "$1") request
  local rows preview verdict rc=0 base=1
  rows=$("${check[@]}") || return $?
  mapfile -t request <<<"$rows"
  [[ ${request[0]:-} =~ ^[a-f0-9]{64}$ ]] || return 1
  # File checks take only the selected recipe and placement. Start must
  # also recheck the complete settings pair from the reviewed plan.
  if [[ ${request[1]:-} = --node || ${request[1]:-} = --placement-nodes ]]; then
    [[ -n ${request[2]:-} ]] || return 1
    base=3
  fi
  if (( ${#request[@]} != base )); then
    (( ${#request[@]} == base + 4 )) || return 1
    [[ ${request[base]} = --settings-file && ${request[base+1]} = /* &&
       ${request[base+2]} = --settings-id && ${request[base+3]} =~ ^[a-f0-9]{64}$ ]] || return 1
  fi
  preview=$(spin "Rechecking the serving requirements before Stop…" \
    bash -c 'unset PULSAR_LAUNCH_PLAN_OUT; exec "$@" </dev/null 2>/dev/null' _ \
    env _PULSAR_CHECK_BLOCKED_PORTS=1 "$REPO_DIR/pulsar" start "${request[@]}" --dry-run --json) || rc=$?
  keep_interrupt "$rc" || return 130
  verdict=$("${check[@]}" --preview-rc "$rc" <<<"$preview") || return $?
  case "$verdict" in
    ready) return 0 ;;
    verify-flare)
      local observed launch
      observed=$(spin "Verifying all Flare containers and files before Stop…" \
        "$REPO_DIR/pulsar" observe "${request[0]}" --full --json) || return $?
      launch=$("${check[@]}" --observation <<<"$observed") || return $?
      [[ $launch =~ ^[a-f0-9]{64}$ ]] || return 1
      spin "Checking the Flare installation before Stop…" bash "$REPO_DIR/scripts/flare-preflight.sh" \
        "${PULSAR_MODEL_LIBRARY_DIR:-$REPO_DIR/.model-library}/service-plans/$launch.json" before-stop || return $?
      "${check[@]}" >/dev/null || return $? ;;
    weights)
      spin "Checking the prepared files before Stop…" bash -c 'exec "$@" </dev/null >/dev/null 2>&1' _ \
        "$REPO_DIR/scripts/check-weights.sh" "${request[@]:0:base}" || {
          keep_interrupt || return 130
          python3 -m scripts.terminal_format --status fail "✗" \
            "The prepared files could not be verified. Review the plan again." >&2
          return 1
        } ;;
    *) return 1 ;;
  esac
}

# A single recipe can run independently on more than one machine. The
# preview contains one complete question and one approval per machine.
choose_stop_machine() {
  local header node host digest question extra choice rc
  local -a nodes=() hosts=() approvals=() questions=()
  IFS= read -r header || return 3
  [[ $header =~ ^machines$'\t'([a-f0-9]{12,64})$ ]] || return 3
  local title="Stop service [${BASH_REMATCH[1]}] on which machine?" columns
  while IFS=$'\t' read -r digest node host question extra; do
    [[ $digest =~ ^[a-f0-9]{64}$ && -n $node && -n $host && -n $question && -z $extra ]] || return 3
    nodes+=("$node")
    hosts+=("$host")
    approvals+=("$digest")
    questions+=("$question")
  done
  [ "${#hosts[@]}" -gt 1 ] || return 3
  # Split a long spec ID so Gum cannot clip the digits that distinguish it.
  if columns=$(_ui_terminal_columns); then title=$(_ui_wrap "$columns" "$title" choice); fi
  choice=$(PULSAR_CHOOSE_DEFAULT="${#hosts[@]}" choose_index "$title" "${hosts[@]}" "Back") \
    || { rc=$?; keep_interrupt "$rc" || return 130; return 1; }
  [[ $choice =~ ^[0-9]+$ ]] && [ "$choice" -lt "${#hosts[@]}" ] || return 1
  printf '%s\n%s\n%s\n' "${nodes[$choice]}" "${approvals[$choice]}" "${questions[$choice]}"
}

# reviewed_stop [--before-start PLAN] [--reference INVENTORY | --blocked-plan FILE] ACTION [SPEC...]
# Never run the equivalent CLI command if the reviewed operation refuses the scope.
# 0 stopped, 1 declined, 2 inspect, 3 review a new plan, 130 interrupted.
reviewed_stop() {
  local runner="$REPO_DIR/scripts/stop-reviewed.sh" preview approval question rc before="" selected_node
  if [ "${1:-}" = --before-start ]; then
    [[ -n ${2:-} && ${3:-} = --reference ]] || return 3
    before=$2
    shift 2
  fi
  # A declined second review also invalidates the caller's service list.
  STOP_REVIEW_CHANGED=0
  while true; do
    # An interrupted preview or question has not dispatched any removal.
    STOP_APPLY_STARTED=0 selected_node=""
    rc=0
    preview=$(spin "Checking the services and machines…" "$runner" preview "$@") || rc=$?
    if [[ $rc = 0 && $preview = machines$'\t'* ]]; then
      preview=$(choose_stop_machine <<<"$preview") || rc=$?
      if [ "$rc" = 1 ]; then echo 'Nothing was stopped.'; return 1; fi
      selected_node=${preview%%$'\n'*}
      preview=${preview#*$'\n'}
    fi
    keep_interrupt "$rc" || return 130
    approval=${preview%%$'\n'*}
    question=${preview#*$'\n'}
    if [[ $rc != 0 || ! $approval =~ ^[a-f0-9]{64}$ || -z $question || $question = "$preview" ]]; then
      printf '\nThe stop could not be reviewed. Nothing was stopped.\n'
      return 3
    fi
    confirm "$question" no || { rc=$?; echo 'Nothing was stopped.'; keep_interrupt "$rc" || return 130; return 1; }
    if [ -n "$before" ]; then
      check_start_before_stop "$before" || rc=$?
      keep_interrupt "$rc" || return 130
      [ "$rc" = 0 ] || return 3
    fi
    STOP_APPLY_STARTED=1
    "$runner" apply "$approval" "$@" || rc=$?
    case "$rc" in
      0)
        # Catalog supplies a local variable for the machine it can report.
        if [[ -v STOP_REVIEW_NODE ]]; then STOP_REVIEW_NODE=$selected_node; fi
        return 0 ;;
      75)
        STOP_APPLY_STARTED=0
        # The runner already printed the specific lock refusal and recovery.
        printf '\nNothing was stopped.\n'
        return 3 ;;
      3)
        STOP_REVIEW_CHANGED=1
        # A service can be reviewed again only against its original
        # selection. An enclosing plan must be rebuilt before retrying.
        if [[ $1 = --blocked-plan || ( $1 = --reference && ${3:-} != stop ) ]]; then return 3; fi
        printf '\nReview the current services and machines again.\n' ;;
      130) printf '\nStop interrupted. Check the services before retrying.\n'; return 130 ;;
      *) return 2 ;;
    esac
  done
}

# spin TITLE CMD...
# Shows a spinner while a short, silent step runs, then replays CMD's stdout
# (capturable by the caller) and stderr and returns CMD's status. Output is
# saved inside the spinner so no Gum version can drop it. Do not wrap commands
# that report progress themselves.
spin() {
  local title="$1" out err rc=0
  shift
  _ui_require_gum || return
  local -a style=()
  if pulsar_color_enabled; then
    style=(--spinner.foreground="$PULSAR_ACCENT" --title.foreground="$PULSAR_ACCENT")
  fi
  out=$(mktemp) || return 1
  err=$(mktemp) || { rm -f "$out"; return 1; }
  _ui_gum spin "${style[@]}" --title "$title" -- \
    bash -c 'out="$1" err="$2"; shift 2; "$@" >"$out" 2>"$err"' _ "$out" "$err" "$@" || rc=$?
  cat "$out"
  cat "$err" >&2
  rm -f "$out" "$err"
  return "$rc"
}

# ---------------------------------------------------------------------------
# Output the next menu must not bury
# ---------------------------------------------------------------------------
# Output longer than this opens in the pager; shorter output prints in place,
# where it stays readable above the next menu.
_UI_PAGER_LINES=8

# page_output TITLE COMMAND...
# Shows what a read-only command printed, its errors kept in order with its
# output. Up to _UI_PAGER_LINES lines print in place; longer output opens in
# Gum's pager (↑/↓ scroll, / searches, q or Esc returns). A nonempty TITLE
# shows a spinner while a slow command runs. COMMAND must be an executable,
# not a shell function: it runs with COLUMNS set to the pager's text width.
# Returns the command's status, or 130 after Ctrl-C while it runs or in the
# pager. An optional PAGE_OUTPUT_HINT appears above the content only inside the
# pager. Each call sets PAGE_OUTPUT_IN_PLACE to 1 when the output printed in
# place and stays on screen (short output, or a pager that could not open),
# and to 0 when the pager showed it and closed; it stays empty when nothing
# was shown. A caller can then print what must stay readable under a closed
# pager without repeating what is already on screen.
page_output() {
  local title="$1" out columns rc=0 pager_rc=0
  shift
  PAGE_OUTPUT_IN_PLACE=""
  _ui_require_gum || return
  local -a command=("$@") page_env=()
  # The pager's border and padding take four columns.
  if columns=$(_ui_terminal_columns) && [ "$columns" -gt 4 ]; then
    page_env+=(COLUMNS=$((columns - 4)))
  fi
  # The captured output is shown on this terminal, so it keeps a terminal's
  # styles (PULSAR_COLOR=always) unless the operator turned them off.
  # NO_COLOR still removes the colors.
  if [ -t 1 ]; then
    case "${PULSAR_COLOR:-}" in
      never|0|no|off|false) ;;
      *) page_env+=(PULSAR_COLOR=always) ;;
    esac
  fi
  [ "${#page_env[@]}" -eq 0 ] || command=(env "${page_env[@]}" "$@")
  out=$(mktemp) || return 1
  if [ -n "$title" ]; then
    spin "$title" bash -c '"$@" 2>&1' _ "${command[@]}" >"$out" || rc=$?
  else
    "${command[@]}" >"$out" 2>&1 || rc=$?
  fi
  if ! keep_interrupt "$rc"; then
    rm -f -- "$out"
    return 130
  fi
  if [ "$(wc -l <"$out")" -le "$_UI_PAGER_LINES" ]; then
    cat -- "$out"
    PAGE_OUTPUT_IN_PLACE=1
  else
    _ui_gum_pager_style_args
    _ui_gum pager "${GUM_PAGER_STYLE_ARGS[@]}" < <(
      if [ -n "${PAGE_OUTPUT_HINT:-}" ]; then printf '%s\n' "$PAGE_OUTPUT_HINT"; fi
      cat -- "$out"
    ) || pager_rc=$?
    PAGE_OUTPUT_IN_PLACE=0
    # A pager that could not open must not hide the output.
    if [ "$pager_rc" -ne 0 ] && keep_interrupt "$pager_rc"; then
      cat -- "$out"
      PAGE_OUTPUT_IN_PLACE=1
    fi
  fi
  rm -f -- "$out"
  keep_interrupt "$pager_rc" || return 130
  return "$rc"
}

# Both service views keep even a short log visible until the operator returns.
selected_service_logs() {
  local inventory="$1" spec="$2" ids="${3:-}"
  if [ -z "$ids" ]; then
    ids=$(python3 -m scripts.inventory_menu --inventory "$inventory" --spec-id "$spec" --log-containers) || return $?
  fi
  [[ $ids =~ ^[0-9a-f]{64}(,[0-9a-f]{64})*$ ]] || return 2
  local _UI_PAGER_LINES=0
  page_output "Reading service logs…" env "_PULSAR_LOG_CONTAINERS=$ids" "$REPO_DIR/pulsar" logs "$spec"
}

# wait_continue [HEADER]
# Holds the screen until the operator chooses Continue, so an operation's
# output and outcome stay readable before a menu redraws. Esc also continues;
# Ctrl-C returns 130.
wait_continue() {
  local rc=0
  choose_index "${1:-Review the output above}" "Continue" >/dev/null || rc=$?
  keep_interrupt "$rc" || return 130
  return 0
}

# review_plan TITLE COUNT LABEL... [--browse INDEX]... RENDERER...
# Only choices named by --browse may accompany Cancel and the full viewer
# when the decision cannot fit. These indices must never run a plan.
# The caller pairs the labels with actions, with Cancel first. Set PLAN_CHOICE
# to the selected index. RENDERER reads the same plan on each visit. It also
# accepts --brief for the summary under a closed pager. Never rerun a check
# in order to show the plan or redraw it at the new width.
review_plan() {
  local title="$1" count="$2" size columns screen rc shown=0
  local -a labels=("${@:3:count}")
  shift $((count + 2))
  local -a safe=("${labels[0]}") indices=(0)
  while [ "${1:-}" = --browse ]; do
    [[ "$2" =~ ^[1-9][0-9]*$ ]] && (( $2 < count )) || return 1
    safe+=("${labels[$2]}"); indices+=("$2")
    shift 2
  done
  safe+=("Show full plan"); indices+=("$count")
  while true; do
    size=$(_ui_decision_size) || return "$?"
    columns=$(_ui_terminal_columns) || columns=80
    # The plan renderers have a minimum width of 32 columns.
    rc=76
    if ((columns >= 32)); then
      screen=$(COLUMNS="$columns" "$@") || return "$?"
      rc=0
      PLAN_CHOICE=$(_UI_DECISION_SIZE="$size" _UI_DECISION_SUMMARY="$screen" PULSAR_CHOOSE_DEFAULT=0 \
        choose_index "$title" "${labels[@]}") || rc=$?
    fi
    case "$rc" in
      75) continue ;;
      76) ;; # Not enough room for the full plan and every choice.
      *) return "$rc" ;;
    esac
    if [ "$shown" = 1 ]; then
      if ((columns >= 32)); then
        screen=$(COLUMNS="$columns" "$@" --brief) || return "$?"
        rc=0
        PLAN_CHOICE=$(_UI_DECISION_SIZE="$size" _UI_DECISION_SUMMARY="$screen" PULSAR_CHOOSE_DEFAULT=0 \
          choose_index "$title" "${labels[@]}" "Show full plan") || rc=$?
      fi
      if [ "$rc" = 76 ]; then
        # Never map a visible index back to a hidden action.
        (( ${#safe[@]} == count + 1 )) || _ui_no_room
        rc=0
        PLAN_CHOICE=$(_UI_DECISION_SIZE="$size" PULSAR_CHOOSE_DEFAULT=0 \
          choose_index "$title" "${safe[@]}") || rc=$?
        if [ "$rc" = 0 ]; then PLAN_CHOICE=${indices[$PLAN_CHOICE]}; fi
      fi
      [ "$rc" != 75 ] || continue
      [ "$rc" = 0 ] || return "$rc"
      [ "$PLAN_CHOICE" = "$count" ] || return 0
    fi
    _UI_PAGER_LINES=0 page_output "" "$@" || return "$?"
    shown=1
  done
}

# confirm_or_review QUESTION ACTION_LABEL PREVIEW_COMMAND...
# Redraw the full decision after the preview or a resize. Return 0 only for
# a visible, explicit Yes, 1 for No or Esc and 130 for Ctrl-C.
confirm_or_review() {
  local question="$1" action="$2" choice rc size columns summary full="Show full preview"
  [[ ${PULSAR_MENU_PARENT:-} != "Home › "* ]] || full="Show full plan"
  shift 2
  _ui_require_gum || return
  while true; do
    size=$(_ui_decision_size) || return "$?"
    columns=$(_ui_terminal_columns) || columns=80
    rc=0
    if ((columns < 25)); then _ui_no_room; return 1; fi
    summary=$(_ui_question "$columns" "$question") || return "$?"
    choice=$(_UI_DECISION_SIZE="$size" _UI_DECISION_SUMMARY="$summary" PULSAR_CHOOSE_DEFAULT=2 \
      choose_index "$action" "Yes, ${action,,}" "$full" "No, change nothing") || rc=$?
    if [ "$rc" = 76 ]; then
      _ui_no_room
      rc=0
      choice=$(_UI_DECISION_SIZE="$size" PULSAR_CHOOSE_DEFAULT=1 \
        choose_index "$action" "$full" "No, change nothing") || rc=$?
      [ "$rc" -ne 0 ] || choice=$((choice + 1))
    fi
    [ "$rc" -ne 75 ] || continue
    [ "$rc" -eq 0 ] || return "$rc"
    case "$choice" in
      0) return 0 ;;
      1) page_output "" "$@" || { rc=$?; keep_interrupt "$rc" || return 130; } ;;
      *) return 1 ;;
    esac
  done
}
