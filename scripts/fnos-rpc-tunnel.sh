#!/usr/bin/env bash
# Open the app-center RPC tunnel to the fnOS NAS and run a command with the
# FNOS_* env the magpie fnos_rpc.Client expects. Shared by deploy-fnos.sh
# (upgrade flow) and fnos_appctl.py (fresh install / uninstall), so neither
# has to know how the tunnel is built.
#
#   scripts/fnos-rpc-tunnel.sh <cmd> [args...]
#     → cmd runs with FNOS_HOST=127.0.0.1 FNOS_PORT=<local> FNOS_PWD=<admin pwd>
#       plus whatever FNOS_APP / FNOS_USER the caller already exported.
#
# NAS sshd has AllowTcpForwarding no, so -L is refused; magpie's
# fnos-stdio-tunnel bridges with socat over the ssh stdio instead (it shells
# out to `fnos-ssh`, which honours FNOS_TARGET). It prints its local port on
# ITS fd 3, so that fd gets a dedicated pipe via a FIFO (a process
# substitution would hand it a fresh fd nobody reads -> BrokenPipe).
#
# NOTE both boxes serve 5667 over HTTPS (nginx TLS); fnos_rpc.Client always
# speaks https/wss and skips cert verification, so no scheme switch is needed.
#
# The admin password is read from a 0600 file, never from argv, so it never
# reaches `ps` or shell history.
set -euo pipefail

# Target box: FNOS_TARGET=fnos-testbox (192.168.11.127 — all real-device testing
# goes there) or unset for the prod NAS. The password file follows the
# target so the two boxes never get each other's credentials.
TARGET="${FNOS_TARGET:-fnos-heiyu}"
case "$TARGET" in
  fnos-testbox) PASS_FILE="${FNOS_PASS_FILE:-$HOME/.config/fnos/testbox.passwd}" ;;
  *)           PASS_FILE="${FNOS_PASS_FILE:-$HOME/.config/fnos/admin.passwd}" ;;
esac
TUNNEL="${FNOS_TUNNEL:-$HOME/projects/magpie-fnos/scripts/fnos-stdio-tunnel}"
export FNOS_TARGET="$TARGET"

[ -r "$PASS_FILE" ] || { echo "admin password file not found: $PASS_FILE" >&2; exit 1; }
[ -x "$TUNNEL" ] || { echo "tunnel helper not executable: $TUNNEL" >&2; exit 1; }
[ $# -ge 1 ] || { echo "usage: $0 <cmd> [args...]" >&2; exit 1; }

PORT_FIFO=$(mktemp -u /tmp/fnos-port.XXXXXX)
PORT_OUT=$(mktemp /tmp/fnos-port-out.XXXXXX)
mkfifo "$PORT_FIFO"
TUNNEL_PID=""
CAT_PID=""
cleanup() {
  [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
  [ -n "$CAT_PID" ] && kill "$CAT_PID" 2>/dev/null || true
  rm -f "$PORT_FIFO" "$PORT_OUT"
}
trap cleanup EXIT

# Open the read end FIRST and in the background: opening a FIFO blocks until the
# other end exists, so starting the tunnel first would deadlock both opens.
cat "$PORT_FIFO" >"$PORT_OUT" &
CAT_PID=$!
"$TUNNEL" 5667 0 3>"$PORT_FIFO" &
TUNNEL_PID=$!

LOCAL_PORT=""
for _ in $(seq 1 40); do
  LOCAL_PORT="$(cat "$PORT_OUT" 2>/dev/null || true)"
  [ -n "$LOCAL_PORT" ] && break
  kill -0 "$TUNNEL_PID" 2>/dev/null || break
  sleep 0.5
done
[ -n "$LOCAL_PORT" ] || { echo "tunnel did not report a local port" >&2; exit 1; }
echo "== tunnel: 127.0.0.1:$LOCAL_PORT -> NAS:5667 (pid $TUNNEL_PID)" >&2

FNOS_PWD="$(cat "$PASS_FILE")"
export FNOS_HOST=127.0.0.1 FNOS_PORT="$LOCAL_PORT" FNOS_PWD
"$@"
