#!/bin/sh
# watchfrr restart hook (installed by image/Dockerfile, wired by entrypoint.py -r).
#
# watchfrr runs this once to start FRR (daemon name "all") and again whenever a
# daemon goes down or stops answering its pings. An in-place restart is never
# right in this container: after a zebra crash it recreated the incident (new
# zebra, old ospfd, 12 routes vs 3, pod still Ready, garuda/frr-sidecar#26),
# and restarting a hung zebra alone reproduces exactly that state. So:
#
#   first call, name "all", wins the claim   -> start FRR (upstream)
#   any other call, any name, any reason      -> end the container
#
# Ending the container: record what happened, then signal the entrypoint at
# the PID it passed in GARUDA_FRR_ENTRYPOINT_PID. Never assume PID 1 is the
# entrypoint: in a pod with shareProcessNamespace (Firezone) PID 1 is `pause`,
# and USR1's default action would tear down the whole sandbox. Without a valid
# PID the hook only writes the sentinel and terminates its own parent
# (watchfrr forks this hook directly, so $PPID is watchfrr); the entrypoint
# then reads the sentinel after watchfrr.wait() and exits 1 anyway.
#
# State files (read by entrypoint.py):
#   $V_PATH/garuda-started       created atomically by the one call that starts FRR
#   $V_PATH/garuda-daemon-lost   "<daemon>: <reason>" written by any later call
set +u

FRR_LIB=${GARUDA_FRR_LIB:-/usr/lib/frr}
. "$FRR_LIB/frrcommon.sh"
[ -n "$V_PATH" ] || V_PATH=/var/run/frr

# Only the initial "all" may start FRR, and only one such call wins the
# claim; every other call ends the container. The claim is the shell's
# noclobber redirect (open(O_CREAT|O_EXCL)), not mkdir: mkdir(1) from Rust
# coreutils is not exclusive under contention.
if [ "$1" = all ] && (set -C; : >"$V_PATH/garuda-started") 2>/dev/null; then
	exec "$FRR_LIB/watchfrr.sh" restart all
fi
echo "frr-sidecar: startup already claimed (or $V_PATH not writable); not starting FRR again" >&2

# Not the first call: FRR is up (or was), and watchfrr wants a restart.
reason="watchfrr restart request"
pid=""
[ -r "$V_PATH/$1.pid" ] && pid=$(cat "$V_PATH/$1.pid" 2>/dev/null)
[ -n "$pid" ] && reason="$reason (pid file: $pid)"
echo "$1: $reason" >"$V_PATH/garuda-daemon-lost" 2>/dev/null \
	|| echo "garuda-frr-restart: cannot write $V_PATH/garuda-daemon-lost" >&2
echo "frr-sidecar: FRR daemon $1: $reason; ending the container instead of restarting in place" >&2
# /bin/kill, not the shell builtin: the builtin shadows any PATH stub, which
# makes the hook untestable; the binary exists in the FRR image (busybox).
GARUDA_KILL=${GARUDA_KILL:-/bin/kill}
ep=${GARUDA_FRR_ENTRYPOINT_PID:-}
case "$ep" in
'' | *[!0-9]* | 0*)
	echo "garuda-frr-restart: GARUDA_FRR_ENTRYPOINT_PID='${ep}' is not a pid; not signalling, terminating watchfrr (pid $PPID) instead" >&2
	"$GARUDA_KILL" -TERM "$PPID" || echo "garuda-frr-restart: kill -TERM $PPID failed" >&2
	;;
*) "$GARUDA_KILL" -USR1 "$ep" || echo "garuda-frr-restart: kill -USR1 $ep failed" >&2 ;;
esac
