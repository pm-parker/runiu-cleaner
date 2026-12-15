#!/usr/bin/env python3
"""Real-box test for the 1.1.4 Docker deep-clean: stopped containers + unused networks.

Runs ON the box over the app's unix socket, bypassing the gateway (so we set the
gateway-injected admin header ourselves — the socket is root/package-user only
and the gateway never forwards a client-supplied copy of this header).

Expectations are derived from the audit the app itself produced, not from a
hard-coded list, so the test stays honest if the fixture drifts. Fixture (made
out of band, names all prefixed rc_test_):
  - container rc_test_exited   (alpine, ran and exited)
  - container rc_test_created  (alpine, created, never started)
  - network   rc_test_net      (standalone bridge)
  - network   rc_test_default  (labelled com.docker.compose.network)

  ssh fnos-testbox 'python3 -' < tests/docker_deletion_test.py
"""
import http.client
import json
import socket
import sys

SOCK = "/var/apps/runiu-cleaner/target/app.sock"
H = {"Content-Type": "application/json", "X-Trim-Isadmin": "true", "X-Requested-With": "runiu-cleaner"}


class _UnixSocket(socket.socket):
    def __init__(self):
        super().__init__(socket.AF_UNIX, socket.SOCK_STREAM)
        self.settimeout(120)


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=120)

    def connect(self):
        self.sock = _UnixSocket()
        self.sock.connect(SOCK)


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    conn = _UnixConnection()
    payload = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, body=payload, headers=H)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    parsed: dict = {"raw": raw.decode(errors="replace")[:300]}
    try:
        parsed = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        pass
    return resp.status, parsed


fails = 0


def ck(ok, label, extra=""):
    global fails
    print(f"  {'✓' if ok else '✗'} {label}" + (f"\n      {extra}" if extra else ""))
    if not ok:
        fails += 1


print("== setup state (from the app's own audit)")
_, a = call("GET", "/api/audit")
dk = a["docker"]
stopped = {c["name"]: c for c in dk.get("stoppedContainers") or []}
nets = {n["name"]: n for n in dk.get("unusedNetworks") or []}
ck("rc_test_exited" in stopped, "fixture container rc_test_exited is seen as stopped", str(list(stopped)))
ck("rc_test_created" in stopped, "fixture container rc_test_created (never started) is seen as stopped")
ck("rc_test_net" in nets and nets["rc_test_net"]["compose"] is False, "fixture network rc_test_net is seen as unused")
ck("rc_test_default" in nets and nets["rc_test_default"]["compose"] is True, "compose network rc_test_default flagged compose=true")

print("== 1. delete the exited container + the standalone network (the ones the user agreed to)")
code, r = call("POST", "/api/clean-docker", {
    "containerIds": [stopped["rc_test_exited"]["id"]],
    "networkIds": [nets["rc_test_net"]["id"]],
})
ck(code == 200, "clean-docker 200", json.dumps(r, ensure_ascii=False)[:300])
rec = r.get("record") or {}
names = str(rec.get("items") or "")
ck("已停止容器 ×1" in names, "record names the container", names)
ck("未用网络 ×1" in names, "record names the network", names)

print("== 2. what was NOT selected must survive")
_, a = call("GET", "/api/audit")
stopped2 = {c["name"] for c in a["docker"].get("stoppedContainers") or []}
nets2 = {n["name"] for n in a["docker"].get("unusedNetworks") or []}
ck("rc_test_created" in stopped2, "rc_test_created (NOT selected) still exists")
ck("rc_test_default" in nets2, "rc_test_default (NOT selected) still exists")
ck("rc_test_exited" not in stopped2, "rc_test_exited is gone from the stopped list")
ck("rc_test_net" not in nets2, "rc_test_net is gone from the unused list")

print("== 3. a RUNNING container's id passed as containerIds must be skipped, not deleted")
# `containers` in the audit is the writable-layer watch list and carries no id,
# so take a running id straight from Docker (as the package user, which is in
# the docker group — the ssh login user is not).
running_id = ""
try:
    import subprocess
    out = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=20).stdout.split()
    running_id = out[0] if out else ""
except Exception as e:  # noqa: BLE001 - diagnostics only
    print(f"  ~ could not list running containers: {e}")
if running_id:
    code, r = call("POST", "/api/clean-docker", {"containerIds": [running_id], "networkIds": [nets["rc_test_default"]["id"]]})
    rec = r.get("record") or {}
    names = str(rec.get("items") or "")
    ck(code == 200, "clean-docker 200 (network only)", json.dumps(r, ensure_ascii=False)[:200])
    ck("已停止容器" not in names, "running container was NOT deleted", names)
    ck("个容器因已重新运行或不存在而跳过" in (rec.get("note") or ""), "note explains the skip", str(rec.get("note")))
    import subprocess
    still = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=20).stdout.split()
    ck(running_id in still, "running container still alive in Docker")
    _, a = call("GET", "/api/audit")
    ck("rc_test_default" not in {n["name"] for n in a["docker"].get("unusedNetworks") or []}, "rc_test_default WAS deleted (it was selected)")
else:
    print("  ~ no running container visible to this user; skipping running-skip check")

print("== 4. the never-started container: delete it too (user explicitly selected it)")
code, r = call("POST", "/api/clean-docker", {"containerIds": [stopped["rc_test_created"]["id"]]})
names = str((r.get("record") or {}).get("items") or "")
ck(code == 200 and "已停止容器 ×1" in names, "rc_test_created deleted on explicit selection", json.dumps(r, ensure_ascii=False)[:200])

print("== 5. anonymous volumes of the removed containers surface as dangling (never auto-deleted)")
_, a = call("GET", "/api/audit")
dv = a["docker"].get("danglingVolumes") or []
print(f"  ~ dangling volumes now: {[v['name'] for v in dv]}")
print("    (they appear here and need a separate explicit volume selection to be removed)")

print("\nFAIL" if fails else "\nPASS")
sys.exit(1 if fails else 0)
