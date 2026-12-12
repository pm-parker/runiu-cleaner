#!/usr/bin/env bash
# Install/upgrade fnos-cleaner on the NAS through the same path the web UI and
# the app store reviewer use (app-center REST API behind the gateway), using the
# magpie project's already-proven RPC client + stdio tunnel.
#
# Why not `appcenter-cli install-fpk`: as non-root it panics on
# /run/trim_app_cgi/rpcbroker (permission denied); as root it refuses to
# upgrade an already-installed app. The web UI path has no such limit.
#
# The admin password is read from a 0600 file, never from argv or env, so it
# never reaches `ps`, shell history or this script.
#
#   scripts/deploy-fnos.sh [package.fpk]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG="${1:-$ROOT/dist/fnos-cleaner.fpk}"
PASS_FILE="${FNOS_PASS_FILE:-$HOME/.config/fnos/admin.passwd}"
DEPLOY_RPC="$HOME/projects/magpie-fnos/scripts/fnos_deploy.py"
TUNNEL="$HOME/projects/magpie-fnos/scripts/fnos-stdio-tunnel"

[ -r "$PKG" ] || { echo "package not found: $PKG (run scripts/build.sh first)" >&2; exit 1; }
[ -r "$PASS_FILE" ] || { echo "admin password file not found: $PASS_FILE" >&2; exit 1; }
python3 "$ROOT/scripts/verify-fpk.py" "$PKG" >/dev/null || { echo "package failed pre-flight verification" >&2; exit 1; }

# The app center refuses a package under /tmp (download status "notfound"), even
# though it runs as root with PrivateTmp=no. A path on the real volume works,
# so the package goes to the account's home directory (REMOTE_TMP, set below).
LOCAL_SUM="$(sha256sum "$PKG" | cut -d' ' -f1)"

echo "== uploading $(basename "$PKG") ($(stat -c %s "$PKG") bytes) via ssh stdio"
REMOTE_TMP="$(fnos-ssh "echo ~/$(basename "$PKG")")"
fnos-ssh "cat > $REMOTE_TMP" < "$PKG"
REMOTE_SUM="$(fnos-ssh "sha256sum $REMOTE_TMP" | cut -d' ' -f1)"
[ "$LOCAL_SUM" = "$REMOTE_SUM" ] || { echo "upload corrupted: local $LOCAL_SUM != remote $REMOTE_SUM" >&2; exit 1; }
echo "== sha256 verified on both ends: ${LOCAL_SUM:0:16}"

# The NAS sshd has AllowTcpForwarding no, so -L is refused; bridge with socat.
# The tunnel prints its local port on ITS fd 3, so give it a dedicated pipe via a
# FIFO (a process substitution would hand it a fresh fd nobody reads -> BrokenPipe).
PORT_FIFO=$(mktemp -u /tmp/fnos-port.XXXXXX)
PORT_OUT=$(mktemp /tmp/fnos-port-out.XXXXXX)
mkfifo "$PORT_FIFO"
TUNNEL_PID=""
cleanup() {
  [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
  rm -f "$PORT_FIFO" "$PORT_OUT"
}
trap cleanup EXIT
# Open the read end FIRST and in the background: opening a FIFO blocks until the
# other end exists, so starting the tunnel first would deadlock both opens.
cat "$PORT_FIFO" >"$PORT_OUT" &
CAT_PID=$!
"$TUNNEL" 5667 0 3>"$PORT_FIFO" &
TUNNEL_PID=$!
for _ in $(seq 1 40); do
  LOCAL_PORT="$(cat "$PORT_OUT" 2>/dev/null || true)"
  [ -n "$LOCAL_PORT" ] && break
  kill -0 "$TUNNEL_PID" 2>/dev/null || break
  sleep 0.5
done
kill "$CAT_PID" 2>/dev/null || true
[ -n "$LOCAL_PORT" ] || { echo "tunnel did not report a local port" >&2; exit 1; }
echo "== tunnel: 127.0.0.1:$LOCAL_PORT -> NAS:5667 (pid $TUNNEL_PID)"

# fnos_deploy.py is the already-proven upgrade flow (an installed app answers
# install/task with 10236, so it goes through update/task; it also handles the
# signature-confirmation fingerprint and reads the failure text on 10900).
export FNOS_HOST=127.0.0.1 FNOS_PORT="$LOCAL_PORT" FNOS_APP=fnos-cleaner
export FNOS_PWD="$(cat "$PASS_FILE")"
python3 "$HOME/projects/magpie-fnos/scripts/fnos_deploy.py" "$REMOTE_TMP"

echo "== deploy finished; verifying on the box via ssh:"
fnos-ssh 'bash -s' <<'EOF'
sleep 2
echo "-- manifest:"; grep -E "^version|^display_name" /var/apps/fnos-cleaner/manifest
echo "-- service process owner (must NOT be root):"
ps -eo user,group,pid,args | grep -E "[f]nos-cleaner.*server.py|[/]target/server.py" | head
echo "-- package user groups (docker / systemd-journal / www-data expected):"; id fnos-cleaner
echo "-- app.sock:"; ls -la /var/apps/fnos-cleaner/target/app.sock 2>&1
EOF
