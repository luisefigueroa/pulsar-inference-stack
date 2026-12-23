#!/bin/sh
# Report one program start to the timing trace, then become that program.
# scripts/trace_timing.py links this file under each traced program's name in
# a private directory that is first in PATH while a trace runs.
#
# exec keeps the process ID, parent, process group, descriptors and exit
# status that an untraced run has, so signals, locks and the supervisors that
# check a process ID see no difference. Never replace it with a child process.
name=${0##*/}
own=${0%/*}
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
if [ -p "$own/../events" ]; then
  { printf 'X %s %s %s %s\n' "$$" "$PPID" "$name" "$detail" 1<>"$own/../events"; } 2>/dev/null || :
fi
old_ifs=$IFS
IFS=:
set -f
for directory in $PATH; do
  [ "$directory" != "$own" ] || continue
  directory=${directory:-.}
  if [ -f "$directory/$name" ] && [ -x "$directory/$name" ]; then
    IFS=$old_ifs
    set +f
    exec "$directory/$name" "$@"
  fi
done
printf '%s: not found\n' "$name" >&2
exit 127
