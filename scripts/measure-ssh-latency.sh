#!/bin/bash
# Measure what one empty SSH command costs from this computer: cold, with a
# new connection each time, and warm, over a connection that is already open.
#
# Run it on the operator's computer. It needs only what macOS ships: Bash 3.2,
# OpenSSH and Perl. It needs no other file, so it can be copied there alone.
#
#   scripts/measure-ssh-latency.sh [--runs N] [--label lan|tailscale|other] TARGET
#
# TARGET is what you type after ssh: user@host, or a name from ~/.ssh/config.
# On the target it runs only `true`, and once it reads how the connection
# arrived. It opens one shared connection with a control socket in a new
# private directory, and closes that one only. Connections and sockets that
# you already use are neither reused nor closed. It changes no SSH setting and
# accepts no new host key.
#
# An SSH agent that asks you to approve each use of a key adds your own waiting
# time to every cold run. Use a key that does not ask, or the result is wrong.
#
# The output never holds the target, an address, a user or a host name.
set -u
LC_ALL=C
export LC_ALL
umask 077

usage() {
  sed -n 's/^# \{0,1\}//; 2,/^set /{/^set /!p;}' "$0"
}
fail() { printf 'error: %s\n' "$1" >&2; exit 2; }

runs=20
label=other
target=
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --runs) [ $# -ge 2 ] || fail "--runs needs a number"; runs=$2; shift ;;
    --label) [ $# -ge 2 ] || fail "--label needs lan, tailscale or other"; label=$2; shift ;;
    -*) fail "unknown option; see --help" ;;
    *) [ -z "$target" ] || fail "name one target"; target=$1 ;;
  esac
  shift
done
[ -n "$target" ] || fail "name the target: user@host or a name from ~/.ssh/config"
case "$runs" in ''|*[!0-9]*|0*|?????*) fail "--runs must be a whole number from 1 to 9999" ;; esac
case "$label" in lan|tailscale|other) ;; *) fail "--label must be lan, tailscale or other" ;; esac
command -v ssh >/dev/null 2>&1 || fail "ssh is not installed"
perl -MTime::HiRes -e 1 >/dev/null 2>&1 || fail "perl with Time::HiRes is not available"

# /tmp, not TMPDIR: macOS limits a socket path to 103 characters, and its
# TMPDIR leaves too few for the name that ssh adds while it connects.
work=$(mktemp -d /tmp/pulsar-ssh.XXXXXX) || fail "a private directory in /tmp could not be created"
socket=$work/s
opened=0
cleanup() {
  trap - EXIT HUP INT TERM
  # Ask only the connection behind our own socket to close.
  if [ "$opened" = 1 ] && [ -S "$socket" ]; then
    ssh -S "$socket" -o ControlMaster=no -o ProxyCommand=false -O exit "$target" >/dev/null 2>&1
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# The same for cold and warm. Nothing here may wait for a person, and nothing
# from ~/.ssh/config may add a command, a terminal or a forwarding.
common=(-T -o BatchMode=yes -o ConnectTimeout=10 -o ConnectionAttempts=1 -o StrictHostKeyChecking=yes
  -o UpdateHostKeys=no -o ClearAllForwardings=yes -o ForwardAgent=no -o ForwardX11=no
  -o PermitLocalCommand=no -o RemoteCommand=none -o RequestTTY=no)
cold=(ssh "${common[@]}" -o ControlMaster=no -o ControlPath=none)
# ssh connects anew without a word when the shared connection is gone. With
# this ProxyCommand such an attempt fails, so it cannot pass for a warm one.
warm=(ssh "${common[@]}" -o ControlMaster=no -o "ControlPath=$socket" -o ProxyCommand=false)

# timed COMMAND...: print its milliseconds; fail when it fails. Perl reads
# the clock right before the start and right after the end of the command.
timed() {
  perl -MTime::HiRes=time -e '
    open STDIN, "<", "/dev/null"; open my $out, ">&", \*STDOUT;
    open STDOUT, ">", "/dev/null"; open STDERR, ">", "/dev/null";
    my $start = time; my $pid = fork; exit 1 unless defined $pid;
    if (!$pid) { exec { $ARGV[0] } @ARGV; exit 127 }
    waitpid $pid, 0; my $end = time; my $failed = $?;
    exit 1 if $failed;
    printf $out "%.1f\n", ($end - $start) * 1000;' "$@"
}

# summary NAME FILE FAILURES: median, quartiles and range of the numbers in FILE.
summary() {
  perl -e '
    my ($name, $file, $failed) = @ARGV; open my $in, "<", $file or exit 1;
    my @all = sort { $a <=> $b } map { 0 + $_ } <$in>;
    if (!@all) { printf "%-28s no complete run, %d failed\n", $name, $failed; exit 0 }
    sub at { my $place = $_[0] * $#all; my $low = int $place;
      my $high = $low < $#all ? $low + 1 : $low;
      return $all[$low] + ($place - $low) * ($all[$high] - $all[$low]) }
    printf "%-28s median %.1f ms, middle half %.1f to %.1f, all %.1f to %.1f, %d runs, %d failed\n",
      $name, at(.5), at(.25), at(.75), $all[0], $all[-1], scalar @all, $failed;' "$1" "$2" "$3"
}

"${cold[@]}" "$target" true </dev/null >/dev/null 2>&1 \
  || fail "ssh could not run a command on the target without asking; make sure that ssh TARGET true works by hand first"
# How the connection arrives there. Only the kind of address leaves this line.
# shellcheck disable=SC2016 # The target's shell expands it.
path=$("${cold[@]}" "$target" 'printf "%s\n" "$SSH_CONNECTION"' </dev/null 2>/dev/null)
path=${path##*$'\n'}
address=$(printf '%s\n' "$path" | awk '{print $3}')
case "$address" in
  100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*|[fF][dD]7[aA]:115[cC]:[aA]1[eE]0:*) path=tailscale ;;
  '') path=unknown ;;
  *) path=other ;;
esac

: >"$work/cold"; : >"$work/warm"; : >"$work/client"
# ControlPersist ends it after a minute without use, should this script be killed.
opened=1
master=$(timed ssh "${common[@]}" -M -S "$socket" -o ControlPersist=60 -N -f "$target")
if [ -z "$master" ] || [ ! -S "$socket" ]; then fail "the shared connection could not be opened"; fi
timed "${warm[@]}" "$target" true >/dev/null || fail "a command over the shared connection did not run"

cold_failed=0 warm_failed=0 run=0
# One of each in turn, so that a change of the network falls on both.
while [ "$run" -lt "$runs" ]; do
  run=$((run + 1))
  timed "${cold[@]}" "$target" true >>"$work/cold" || cold_failed=$((cold_failed + 1))
  timed "${warm[@]}" "$target" true >>"$work/warm" || warm_failed=$((warm_failed + 1))
  timed ssh -V >>"$work/client" || :
  printf '\r%d of %d' "$run" "$runs" >&2
done
printf '\n' >&2

printf 'SSH latency of an empty command\n'
printf 'path: %s (from the address the target saw: %s)\n' "$label" "$path"
printf 'client: %s %s, %s\n' "$(uname -s)" "$(uname -r)" "$(ssh -V 2>&1 | awk -F, 'NR == 1 {print $1}')"
printf 'date: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
summary "cold, new connection" "$work/cold" "$cold_failed"
summary "warm, shared connection" "$work/warm" "$warm_failed"
summary "ssh program alone (ssh -V)" "$work/client" 0
printf '%-28s %s ms, once\n' "opening the shared one" "$master"
if [ "$label" != other ] && [ "$path" != unknown ]; then
  case "$label:$path" in
    lan:tailscale|tailscale:other)
      printf 'warning: the label does not match the address the target saw; check which path this measured\n' ;;
  esac
fi
[ "$cold_failed" = 0 ] && [ "$warm_failed" = 0 ]
