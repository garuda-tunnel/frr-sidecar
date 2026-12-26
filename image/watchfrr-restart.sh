#!/bin/sh
# watchfrr restart hook: every call means an FRR daemon was lost.
# Contract: image/README.md, "FRR lifecycle". Installed by image/Dockerfile and
# wired by garuda_frr/entrypoint.py as `watchfrr -r '<this hook> %s <sentinel>'`.
#
# $1  daemon name from watchfrr ("all" for zebra: its global restart)
# $2  sentinel path; the entrypoint reads the daemon name from it
#
# The sentinel is the channel: the entrypoint polls for it. SIGUSR1 to the
# entrypoint pid from GARUDA_FRR_ENTRYPOINT_PID only wakes it early; the hook
# never signals PID 1 (`pause` in a pod with shareProcessNamespace) or any pid
# it cannot verify. Exits non-zero when the write or the signal fails.
daemon=$1
sentinel=$2
rc=0

if ! printf '%s\n' "$daemon" >"$sentinel" 2>/dev/null; then
	echo "garuda-frr-restart: cannot write $sentinel" >&2
	rc=1
fi
echo "frr-sidecar: FRR daemon $daemon lost (watchfrr restart request); ending the container" >&2

ep=${GARUDA_FRR_ENTRYPOINT_PID:-}
case "$ep" in
'' | *[!0-9]* | 0*)
	echo "garuda-frr-restart: GARUDA_FRR_ENTRYPOINT_PID='${ep}' is not a pid; nothing signalled" >&2
	exit 1
	;;
esac
# shortcut: when the sentinel write and the signal both fail, nothing reports
# the loss (an unwritable run dir means FRR itself is broken); add a backstop,
# such as ending watchfrr, if a loss is ever seen unreported.
# `env kill` runs the kill binary found in PATH, not the shell builtin.
if ! env kill -USR1 "$ep"; then
	echo "garuda-frr-restart: kill -USR1 $ep failed" >&2
	rc=1
fi
exit $rc
