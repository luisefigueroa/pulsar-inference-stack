#!/bin/sh
# Report one program start to the timing trace, then become that program.
# scripts/trace-shims has one directory per traced program with a link to this
# file under that program's name. They come first in PATH while a trace runs,
# and stay there for a program that outlives it.
#
# exec keeps the process ID, parent, process group, descriptors and exit
# status that an untraced run has, so signals, locks and the supervisors that
# check a process ID see no difference. Never replace it with a child process.
name=${0##*/}
detail=
case "$name" in
  ssh)
    # Find the destination: the first word that is not an option or its value.
    # The collector turns it into a number and never writes it down.
    skip=0
    for word in "$@"; do
      if [ "$skip" = 1 ]; then skip=0; continue; fi
      case "$word" in
        --) ;;
        -[BbcDEeFIiJLlmOoPpQRSWw]) skip=1 ;;
        -*) ;;
        *) detail=$word; break ;;
      esac
    done ;;
  docker)
    case "${1-}" in
      image|container|context) detail="$1 ${2-}" ;;
      *) detail=${1-} ;;
    esac ;;
  python3|bash)
    previous=
    for word in "$@"; do
      if [ "$previous" = -m ]; then detail="-m $word"; break; fi
      case "$word" in
        -m) previous=-m ;;
        -c|-) detail=$word; break ;;
        -*) ;;
        *) detail=$word; break ;;
      esac
    done ;;
esac
# One short line, so that lines of parallel programs never mix.
case "$detail" in *[!A-Za-z0-9_.:/@%+\ -]*) detail='?' ;; esac
[ "${#detail}" -le 1000 ] || detail='?'
# Read-write: opening the pipe never waits, even when the collector is gone.
events=${_PULSAR_TRACE_DIR-}/events
if [ -p "$events" ]; then
  { printf 'X %s %s %s %s\n' "$$" "$PPID" "$name" "$detail" 1<>"$events"; } 2>/dev/null || :
fi
old_ifs=$IFS
IFS=:
set -f
for directory in $PATH; do
  # Also the shims of another checkout: two sets would call each other forever.
  case "$directory" in */scripts/trace-shims/*) continue ;; esac
  directory=${directory:-.}
  if [ -f "$directory/$name" ] && [ -x "$directory/$name" ]; then
    IFS=$old_ifs
    set +f
    exec "$directory/$name" "$@"
  fi
done
printf '%s: not found\n' "$name" >&2
exit 127
