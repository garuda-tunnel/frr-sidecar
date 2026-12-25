#!/bin/sh
# watchfrr restart hook (installed by image/Dockerfile, wired by entrypoint.py -r).
#
# watchfrr runs this once to start FRR (daemon name "all") and again whenever a
# daemon goes down or stops answering its pings. An in-place restart is never
# right once FRR is up: after a zebra crash it recreated the incident (new
# zebra, old ospfd, 12 routes vs 3, pod still Ready, garuda/frr-sidecar#26),
# and restarting a hung zebra alone reproduces exactly that state. But while
# the daemons are still coming up, watchfrr itself asks for a restart of a
# daemon it has just seen Down, about 5 s after the container starts; ending
# the container on that is a startup race that can loop into
# CrashLoopBackOff on a starved node. So:
#
#   first call, name "all", wins the claim   -> start FRR (upstream)
#   any other call, any name, any reason      -> end the container
#
# The boundary is $V_PATH/garuda-all-up, written once by the liveness checker
# (garuda_frr.liveness) after `show watchfrr` reported every supervised
# daemon Up in one check with no restart running. The restart this hook runs
# is the one `show watchfrr` reports, so the marker cannot appear while a
# hook is running: a hook forked during startup never finds it under it.
# Before it exists, a later call gets upstream's
# in-place restart, exactly as before 0.3.9.
#
# Ending the container: record what happened, then signal the entrypoint at
# the PID it passed in GARUDA_FRR_ENTRYPOINT_PID. Never assume PID 1 is the
# entrypoint: in a pod with shareProcessNamespace (Firezone) PID 1 is `pause`,
# and USR1's default action would tear down the whole sandbox. Without a valid
# PID the hook only writes the sentinel and terminates its own parent
# (watchfrr forks this hook directly, so $PPID is watchfrr); the entrypoint
# then reads the sentinel after watchfrr.wait() and exits 1 anyway.
#
# State files (read by entrypoint.py and garuda_frr.liveness):
#   $V_PATH/garuda-started       created atomically by the one call that starts FRR
#   $V_PATH/garuda-all-up        written by the liveness checker once every daemon was Up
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

# Startup is not complete: watchfrr is retrying a daemon that is still coming
# up, which is exactly what upstream's restart does. Same name it asked for.
# shortcut: a restart forked in the instant between the checker's last
# "all Up, no restart" reply and its marker write still restarts in place
# (one in-place restart at the end of startup; the RIB check backs it up);
# serialize the hook and the marker write with a lock if that is ever seen.
if [ ! -e "$V_PATH/garuda-all-up" ]; then
	echo "frr-sidecar: FRR daemon $1: restart requested during startup; restarting in place" >&2
	exec "$FRR_LIB/watchfrr.sh" restart "$1"
fi

echo "frr-sidecar: startup already claimed (or $V_PATH not writable); not starting FRR again" >&2

# FRR was up and watchfrr wants a restart: end the container.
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
