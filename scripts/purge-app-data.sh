#!/usr/bin/env bash
# Remove what fnOS's uninstall deliberately leaves behind: the package's
# @appconf/@appdata/@apphome/@appmeta directories and its package user/group.
# Needs sudo on the box, so it goes through the paramiko path that already
# feeds the password over stdin (fnos-ssh is key-only and cannot sudo).
#
#   scripts/purge-app-data.sh <appname>       (FNOS_TARGET=fnos-testbox honoured)
#
# Only run this AFTER `fnos_appctl.py uninstall <appname>` reported the app
# gone from the installed list, and only when a truly fresh install is the goal
# (the user's settings/history live in @appdata).
set -euo pipefail
APP="${1:?usage: $0 <appname>}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${FNOS_TARGET:-fnos-heiyu}"

case "$TARGET" in
  fnos-testbox) PASS_FILE="$HOME/.config/fnos/testbox.passwd" ;;
  *)            PASS_FILE="$HOME/.config/fnos/admin.passwd" ;;
esac

# Host/user come from ssh -G so this stays in step with ~/.ssh/config.
# </dev/null + 2>/dev/null: `ssh -G` resolves the ProxyJump chain and each hop
# whines "Pseudo-terminal will not be allocated" on stderr; the values we
# need are on stdout and are correct.
sshg() { ssh -G "$1" </dev/null 2>/dev/null | awk -v k="$2" '$1 == k {print $2; exit}'; }
HOST="$(sshg "$TARGET" hostname)"
USER="$(sshg "$TARGET" user)"
JUMP="$(sshg "$TARGET" proxyjump)"

HOST="$HOST" NASUSER="$USER" JUMP="$JUMP" APP="$APP" \
python3 - "$PASS_FILE" <<'PY'
import os, sys, paramiko

host, user, jump, app = os.environ["HOST"], os.environ["NASUSER"], os.environ["JUMP"], os.environ["APP"]
pwd = open(sys.argv[1]).read().strip()

def connect(h, u, **kw):
    c = paramiko.SSHClient(); c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(h, username=u, timeout=20, **kw); return c

if jump:
    def jg(key: str) -> str:
        return os.popen(f"ssh -G {jump} </dev/null 2>/dev/null | awk -v k={key} '$1 == k {{print $2; exit}}'").read().strip()
    jh, ju, jk = jg("hostname"), jg("user"), jg("identityfile")
    j = connect(jh, ju, key_filename=os.path.expanduser(jk), look_for_keys=False, allow_agent=False)
    ch = j.get_transport().open_channel("direct-tcpip", (host, 22), ("127.0.0.1", 0))
    c = connect(host, user, password=pwd, sock=ch, look_for_keys=False, allow_agent=False)
else:
    c = connect(host, user, password=pwd, look_for_keys=False, allow_agent=False)

i, o, e = c.exec_command("sudo -S -p '' bash -s", timeout=120)
i.write(pwd + "\n" + r"""
APP="__APP__"
echo "-- host: $(hostname)  target: $APP"
# An install that app-center no longer registers (user-installed fpk whose
# metadata was already purged) leaves the server running with no uninstall
# path. Kill it first or userdel fails with "currently used by process" and
# the next install inherits a half-dead state.
pkill -f "/@appcenter/$APP/" 2>/dev/null && { echo "   killed orphaned $APP processes"; sleep 1; } || true
rm -f /var/apps/$APP/target/*.sock /tmp/$APP*.sock 2>/dev/null || true
echo "-- removing @app* data dirs for $APP"
for d in /vol*/@appconf /vol*/@appdata /vol*/@apphome /vol*/@appmeta /vol*/@apptemp /vol*/@appcenter; do
  p="$d/$APP"; [ -e "$p" ] && { rm -rf "$p" && echo "   removed $p"; }
done
# /var/apps/<app> is usually symlinks into @appcenter; remove the stub too so a
# stale manifest cannot masquerade as an install.
rm -rf /var/apps/$APP 2>/dev/null || true
rm -f /usr/trim/etc/nginx/conf.d/*$APP* 2>/dev/null || true
echo "-- removing package user/group (fnOS keeps them; a fresh install re-creates them)"
getent passwd "$APP" >/dev/null && userdel "$APP" 2>&1 | sed 's/^/   /' || echo "   user $APP already gone"
getent group "$APP" >/dev/null && groupdel "$APP" 2>&1 | sed 's/^/   /' || true
echo "-- remaining:"; ls -d /vol*/@app*/"$APP" 2>/dev/null || echo "   (none)"
""".replace("__APP__", app))
i.flush(); i.channel.shutdown_write()
print(o.read().decode("utf-8", "replace").rstrip())
err = e.read().decode("utf-8", "replace").strip()
if err: print("stderr:", err[-300:], file=sys.stderr)
c.close()
PY
