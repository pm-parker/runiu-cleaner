#!/usr/bin/env python3
"""Verify a built .fpk the way the fnOS app center will, before it is uploaded.

Checks (each one mirrors a real rejection seen on a device):

  1. every entry in META-INF/checksums.json matches the bytes in the archive
     (a mismatch is "app.tgz: checksum mismatch", code 10900 — this is what
     happens when the archive is edited after signing);
  2. the package carries a signature (an unsigned --nosign package cannot be
     submitted for review);
  3. every file is 644 and every directory 755, owned by uid 0 — inside
     app.tgz as well, since it is covered by the signature;
  4. no __pycache__ / *.pyc ships (a stale .pyc shadows server.py on upgrade).

This script exists to face malformed packages, so every read is guarded: a
corrupt archive must produce a readable failure line, never a traceback.
Exit status is non-zero on any failure, so build.sh can gate on it.
"""
import hashlib
import io
import json
import sys
import tarfile
from typing import Optional


def digest(fileobj, algo: str = "sha256") -> str:
    h = hashlib.new(algo)
    for chunk in iter(lambda: fileobj.read(1 << 16), b""):
        h.update(chunk)
    return h.hexdigest()


def read_bytes(t: tarfile.TarFile, name: str) -> Optional[bytes]:
    """Return a member's bytes, or None when the member is absent/unreadable."""
    try:
        f = t.extractfile(name)
        return f.read() if f is not None else None
    except (KeyError, OSError, tarfile.TarError):
        return None


def bad_mode(m: tarfile.TarInfo) -> bool:
    if m.isdir():
        return (m.mode & 0o777) != 0o755 or m.uid != 0
    if m.isfile():
        return (m.mode & 0o777) != 0o644 or m.uid != 0
    return False


def verify(path: str, fails: list) -> None:
    with tarfile.open(path) as t:
        members = {m.name: m for m in t.getmembers()}

        if "META-INF/signature.json" not in members or "META-INF/checksums.json" not in members:
            fails.append("no META-INF/signature.json: the package is UNSIGNED (--nosign) and cannot be submitted")

        raw = read_bytes(t, "META-INF/checksums.json")
        if raw is None:
            fails.append("META-INF/checksums.json is missing or unreadable")
        else:
            try:
                cks = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                cks = None
                fails.append(f"checksums.json is not valid JSON: {e}")
            if isinstance(cks, dict):
                algo = str(cks.get("hash") or "sha256").lower()
                listed = set()
                for f in cks.get("files") or []:
                    if not isinstance(f, dict) or "path" not in f:
                        fails.append(f"malformed checksums entry: {f!r}")
                        continue
                    p = str(f["path"])
                    want = f.get(algo) or f.get("sha256")
                    listed.add(p)
                    if p not in members:
                        fails.append(f"checksums.json lists missing file {p}")
                        continue
                    body = read_bytes(t, p)
                    if body is None:
                        fails.append(f"cannot read {p} to hash it")
                    elif hashlib.new(algo, body).hexdigest() != want:
                        fails.append(f"checksum mismatch for {p} (archive edited after signing?)")
                # checksums.json lists files only; directories are not hashed.
                unlisted = sorted(
                    n for n, m in members.items()
                    if m.isfile() and not n.startswith("META-INF/") and n not in listed
                )
                if unlisted:
                    fails.append(f"files not covered by checksums.json: {unlisted}")

        outer_bad = [f"{m.name} {oct(m.mode & 0o777)} uid={m.uid}" for m in members.values() if bad_mode(m)]
        if outer_bad:
            fails.append("outer archive mode/owner violations: " + "; ".join(outer_bad))

        tgz = read_bytes(t, "app.tgz")
        if tgz is None:
            fails.append("app.tgz is missing or unreadable")
            return
        try:
            inner = tarfile.open(fileobj=io.BytesIO(tgz))
            ims = inner.getmembers()
        except tarfile.TarError as e:
            fails.append(f"app.tgz cannot be opened: {e}")
            return
        inner_bad = [f"{m.name} {oct(m.mode & 0o777)} uid={m.uid}" for m in ims if bad_mode(m)]
        if inner_bad:
            fails.append("app.tgz mode/owner violations: " + "; ".join(inner_bad))
        stale = [m.name for m in ims if "__pycache__" in m.name or m.name.endswith((".pyc", ".pyo"))]
        if stale:
            fails.append(f"stale bytecode shipped in app.tgz: {stale}")
        # app.tgz is extracted into the app's target directory with no leading
        # "app/" — its entries are server.py, ui/, config/ at the top level.
        names = {m.name.lstrip("./") for m in ims}
        for need in ("server.py", "ui/config", "ui/index.html"):
            if need not in names:
                fails.append(f"app.tgz is missing {need}")


def main(path: str) -> int:
    fails: list = []
    try:
        verify(path, fails)
    except (OSError, tarfile.TarError, EOFError) as e:
        fails.append(f"cannot verify {path}: {type(e).__name__}: {e}")
    if fails:
        print("VERIFY FAILED:")
        for f in fails:
            print("  -", f)
        return 1
    print("VERIFY OK: signed, checksums consistent, modes 644/755, owner uid 0, no stale bytecode")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: verify-fpk.py <package.fpk>", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
