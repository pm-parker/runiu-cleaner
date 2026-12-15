#!/usr/bin/env bash
# Install/upgrade runiu-cleaner (儒牛清理大师) on the NAS through the same path the web UI and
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
#   FNOS_TARGET=fnos-testbox scripts/deploy-fnos.sh   (default — all testing goes to the test box)
#   FNOS_TARGET=fnos-heiyu   scripts/deploy-fnos.sh   (prod NAS: needs the password file to exist, see below)
#
# Default target is the TEST box on purpose: the prod NAS is a real user's data
# and must never be the first place a build lands. Prod deploys need the target
# spelled out AND a one-shot confirm, so a stray Enter cannot ship to it.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG="${1:-$ROOT/dist/runiu-cleaner.fpk}"
# Target MUST be named. Defaulting to the test box made a prod deploy silently
# land on the test box once: the script printed "deploy finished" with the new
# version, and only reading server.py on the real NAS showed it was still the
# old one. Refuse to guess.
if [ -z "${FNOS_TARGET:-}" ]; then
  echo "FNOS_TARGET is not set. Use fnos-testbox (default for all testing) or fnos-heiyu (prod NAS)." >&2
  exit 2
fi
case "$FNOS_TARGET" in
  fnos-testbox) PASS_FILE="${FNOS_PASS_FILE:-$HOME/.config/fnos/testbox.passwd}" ;;
  *)            PASS_FILE="${FNOS_PASS_FILE:-$HOME/.config/fnos/admin.passwd}" ;;
esac
HOST_LABEL="$(fnos-ssh 'hostname' 2>/dev/null)"
echo "== target: $FNOS_TARGET (${HOST_LABEL:-hostname unknown})" >&2
if [ "$FNOS_TARGET" != fnos-testbox ]; then
  printf '\n!! PROD NAS (%s): this build will be what the user sees tonight. Type '\''prod'\'' to continue: ' "$FNOS_TARGET" >&2
  # fd3 instead of stdin: fnos-ssh (ssh) drains stdin even with a
  # command, eating the piped confirmation. fd3 keeps them separate.
  read -r -u 3 _ans
  [ "$_ans" = prod ] || { echo "aborted" >&2; exit 1; }
fi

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

# fnos-rpc-tunnel.sh builds the app-center tunnel (NAS sshd forbids -L; magpie's
# stdio bridge is used instead) and hands the command the FNOS_* env it needs.
# Here that command is magpie's fnos_deploy.py — the already-proven upgrade flow
# (an installed app answers install/task with 10236, so it goes through
# update/task; it also handles the signature-confirmation fingerprint).
# For a fresh install or an uninstall use scripts/fnos_appctl.py instead.
export FNOS_APP=runiu-cleaner
"$ROOT/scripts/fnos-rpc-tunnel.sh" python3 -u "$HOME/projects/magpie-fnos/scripts/fnos_deploy.py" "$REMOTE_TMP"

echo "== deploy finished; verifying on the box via ssh:"
fnos-ssh 'bash -s' <<'EOF'
# The service is restarted by the upgrade and needs a few seconds to come up
# (status=starting right after update/task); a fixed sleep gave false
# "app.sock missing" results, so poll for the socket + a 200 on /api/health.
SOCK=/var/apps/runiu-cleaner/target/app.sock
for _ in $(seq 1 30); do
  [ -S "$SOCK" ] && curl -s -o /dev/null --unix-socket "$SOCK" http://localhost/api/health && break
  sleep 1
done
echo "-- manifest:"; grep -E "^version|^display_name" /var/apps/runiu-cleaner/manifest
echo "-- service process owner (must NOT be root):"
ps -eo user,group,pid,args | grep -E "runiu-cleaner.*server.py|[/]target/server.py" | grep -v grep | head
echo "-- package user groups (docker / systemd-journal / www-data expected):"; id runiu-cleaner
echo "-- app.sock:"; ls -la "$SOCK" 2>&1
echo "-- /api/health:"; curl -s --unix-socket "$SOCK" http://localhost/api/health || echo "no answer from app.sock"; echo
EOF
