#!/usr/bin/env bash
# Build runiu-cleaner.fpk with the packaging rules that are known to install
# cleanly on fnOS. Every rule below was learned from a real install failure,
# so do not "simplify" them away:
#
#  * cmd/* and every other file must be 644 (directories 755). fnOS adds the
#    executable bit itself; a 755 script inside the package trips its
#    "perm execute" check and the web UI shows 10238.
#  * Entries must be owned by uid 0. fnpack tars whatever uid the files have,
#    so it runs inside a user namespace (unshare -r: no real root, no
#    fakeroot). A package owned by a non-zero uid fails with
#    "fork/exec .../cmd/install_init: permission denied" (10238).
#  * Fix permissions BEFORE packing. Rewriting the archive afterwards changes
#    app.tgz's bytes under the signature and the app center rejects it with
#    "app.tgz: checksum mismatch" (10900).
#  * __pycache__ must not ship: a stale .pyc shadows server.py on upgrade.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG="$ROOT/fpk"
DIST="$ROOT/dist"
OUT="$DIST/runiu-cleaner.fpk"

command -v fnpack >/dev/null || { echo "fnpack is not on PATH (https://developer.fnnas.com/docs/cli/fnpack)" >&2; exit 1; }

rm -rf "$PKG/app/__pycache__"
find "$PKG" -type d -exec chmod 755 {} +
find "$PKG" -type f -exec chmod 644 {} +

python3 "$ROOT/scripts/precheck.py" "$PKG"

mkdir -p "$DIST"
rm -f "$DIST"/*.fpk

PACK=(fnpack build --directory "$PKG")
# Ask fnpack itself whether a certificate is imported. Guessing the path once
# made this script silently fall back to --nosign, which is not submittable.
if fnpack cert status >/dev/null 2>&1; then
  MODE="signed"
else
  echo "WARNING: no developer certificate (fnpack cert status failed): building an UNSIGNED package, only good for local debugging." >&2
  MODE="unsigned"
  PACK+=(--nosign)
fi

if unshare -r --map-root-user true 2>/dev/null; then
  (cd "$PKG" && unshare -r --map-root-user "${PACK[@]}" >/dev/null)
else
  echo "unshare -r unavailable: entries will carry uid $(id -u); install may fail with 10238" >&2
  (cd "$PKG" && "${PACK[@]}" >/dev/null)
fi
mv -f "$PKG"/*.fpk "$OUT"

echo "== package: $OUT ($MODE, $(stat -c %s "$OUT") bytes)"

# The signature only covers the bytes as built. Verify exactly what will be
# uploaded: checksums, signature presence, modes and owners inside app.tgz too.
python3 "$ROOT/scripts/verify-fpk.py" "$OUT"
echo "== archive entry modes/owners (expect 644 root / 755 root for dirs):"
if tar -tvf "$OUT" 2>/dev/null | head -40; then :; else python3 - "$OUT" <<'EOF'
import sys, tarfile
with tarfile.open(sys.argv[1]) as t:
    for m in t.getmembers()[:40]:
        print(f"  {oct(m.mode):>6} {m.uid}:{m.gid} {m.name}")
EOF
fi
