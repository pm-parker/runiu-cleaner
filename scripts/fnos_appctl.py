#!/usr/bin/env python3
"""Install / uninstall an fpk on fnOS through the app-center RPC the web UI uses.

Unlike magpie's fnos_deploy.py (upgrade-only: update/task), this handles the
fresh-install path (install/info → install/task → install/status) and the
uninstall path (uninstall/task → uninstall/status). Needed because a changed
`appname` is a brand-new app to fnOS: the old one must be uninstalled first.

  scripts/fnos_appctl.py install   <pkg.fpk>     # FNOS_APP must match manifest appname
  scripts/fnos_appctl.py uninstall <appname>
  scripts/fnos_appctl.py installed

Needs the same tunnel + env as deploy-fnos.sh:
  FNOS_HOST / FNOS_PORT / FNOS_PWD (and FNOS_APP for install).
"""
import importlib.util, json, os, subprocess, sys, time

# magpie-fnos/scripts/fnos_rpc.py is a sibling project, not an installed package.
# Load it by path so type checkers can follow it (same module deploy-fnos.sh uses).
_RPC_PY = os.path.expanduser("~/projects/magpie-fnos/scripts/fnos_rpc.py")
_spec = importlib.util.spec_from_file_location("fnos_rpc", _RPC_PY)
assert _spec and _spec.loader, f"fnos_rpc.py not found at {_RPC_PY}"
_fnos_rpc = importlib.util.module_from_spec(_spec)
sys.modules["fnos_rpc"] = _fnos_rpc
_spec.loader.exec_module(_fnos_rpc)
Client = _fnos_rpc.Client

APP = os.environ.get("FNOS_APP", "runiu-cleaner")
# Volume ids as the app-center numbers them (1 == /vol1 on this NAS; every app
# lives there). Override via env if the box ever gets a second app volume.
INSTALL_VOLUME_ID = int(os.environ.get("FNOS_INSTALL_VOLUME_ID", "1"))
DATA_VOLUME_ID = int(os.environ.get("FNOS_DATA_VOLUME_ID", "1"))


def _show(tag: str, r: dict, n: int = 400) -> None:
    print(f"    {tag}: {json.dumps(r, ensure_ascii=False)[:n]}")


def _installed_list(c: Client) -> list:
    code, r = c.installed()
    return (r.get("data") or {}).get("list") or []


def _find(c: Client, app: str) -> dict | None:
    for a in _installed_list(c):
        if (a.get("appName") or a.get("name")) == app:
            return a
    return None


def _wait_download(c: Client, path: str) -> tuple[str, str]:
    """Register an FPK already on the NAS; wait for status==2. Returns (version, packageType)."""
    task_id = c.download_task_file(path)
    print(f"    download task {task_id}")
    version, package_type = None, "path"
    st: dict = {}
    for _ in range(120):
        st = c.download_status(task_id)
        data = st.get("data") or {}
        if data.get("packageType"):
            package_type = data["packageType"]
        if data.get("version"):
            version = data["version"]
        status = data.get("status")
        if status == 2:
            if not version:
                raise RuntimeError(f"download task gave no version: {json.dumps(st, ensure_ascii=False)[:400]}")
            return version, package_type
        if status not in (None, 0, 1):
            raise RuntimeError(f"download task failed: {json.dumps(st, ensure_ascii=False)[:400]}")
        time.sleep(1)
    raise RuntimeError(f"download task never finished: {json.dumps(st, ensure_ascii=False)[:400]}")


def _stage_on_box(path: str) -> str:
    """download/task with packageSourceType=file takes a path ON THE NAS.
    Registering a laptop-relative path silently asks app-center to read a file
    that does not exist there: the task dies at progress 0.8 with status 3 and
    an empty data block, which looks exactly like a rejected package (that is
    how a run-as experiment got misread). So: a path that exists locally is
    scp'd to the box first and the NAS-side path is returned unchanged.
    """
    if not os.path.exists(path):
        return path          # already a NAS path
    host = os.environ.get("FNOS_TARGET") or "fnos-heiyu"
    remote = f"/tmp/{os.path.basename(path)}"
    r = subprocess.run(["scp", "-q", path, f"{host}:{remote}"], check=False)
    if r.returncode != 0:
        raise RuntimeError(f"scp {path} -> {host}:{remote} failed (rc={r.returncode})")
    return remote


def install(path: str) -> int:
    c = Client()
    c.login()
    print(f"    login ok (admin={c.admin})")
    if _find(c, APP):
        print(f"    {APP} is already installed — upgrade via scripts/deploy-fnos.sh (update flow), or uninstall first")
        return 3
    path = _stage_on_box(path)
    version, package_type = _wait_download(c, path)
    print(f"    package received: version={version} packageType={package_type}")

    info = c.install_info(APP, version, package_type)
    _show("install/info", info)
    data = info.get("data") or {}
    if info.get("code") not in (0, None):
        return 1
    # Same signature-confirmation dance as the update flow: an untrusted
    # developer certificate must be carried as a fingerprint or the task dies
    # with 10900 and an empty outputText.
    pv = data.get("packageVerification") or {}
    fp = pv.get("fingerprint") or ""
    print(f"    verification={pv.get('status')}/{pv.get('reason')} "
          f"fingerprint={'yes' if fp else 'none'} confirmation={'required' if pv.get('requiresConfirmation') else 'no'}")
    if pv.get("requiresConfirmation") and not fp:
        raise RuntimeError("install/info asks for a signature confirmation but gives no fingerprint")

    params = {"agreedToProtocol": True, "immediateStart": True,
              # Fresh install MUST name the volumes: a missing installVolumeID /
              # dataVolumeId is rejected at once with 10030 (ErrCodeParameterException)
              # and the task never gets a status. The update flow inherits them,
              # which is why deploy-fnos.sh never needed them.
              "installVolumeID": INSTALL_VOLUME_ID, "dataVolumeId": DATA_VOLUME_ID}
    if fp:
        params["signatureConfirmation"] = fp
    r = c.install_task(APP, version, package_type, **params)
    _show("install/task", r)
    if r.get("http") != 200 or r.get("code") not in (0, None):
        return 1
    task_id = (r.get("data") or {}).get("taskId") or ""

    last = None
    final: dict = {}
    for _ in range(300):
        # install/status is keyed by taskId; by appName/version it answers 10030
        # (= no such task) forever, so never poll it that way.
        code, s = c.http("POST", "/v1/install/status", body={"taskId": task_id})
        d = s.get("data") or {}
        snap = (s.get("http"), s.get("code"), d.get("status"), d.get("outputText"))
        if snap != last:
            _show("install/status", s, 600)
            last = snap
        final = s
        # status: 1 running, 2 done, 3/4/5 failed. Non-zero codes are NOT a
        # terminal signal on their own: 10030 showed up right after the task
        # was accepted and the install then continued (or failed later with
        # 10900 + outputText). Only the task status ends the loop.
        if d.get("status") in (2, 3, 4, 5):
            break
        time.sleep(0.5)
    _show("install/status final", final, 1200)

    a = _find(c, APP)
    if a:
        print(f"    installed now: {APP} {a.get('version')} status={a.get('status')}")
        return 0 if a.get("version") == version else 2
    print(f"    {APP} not in installed list")
    return 2


def uninstall(app: str, delete_data: bool = True) -> int:
    c = Client()
    c.login()
    print(f"    login ok (admin={c.admin})")
    a = _find(c, app)
    if not a:
        print(f"    {app} not installed — nothing to do")
        return 0
    print(f"    uninstalling {app} {a.get('version')} status={a.get('status')}")
    # Endpoint is uninstall/start. Verified against fnOS 1.2.1010: NO parameter
    # makes it delete @appconf/@appdata/@apphome/@appmeta — neither the web
    # UI-shaped customParameters=[{name,value}], nor
    # systemParameters={deleteAppData:true} (that one is at least accepted,
    # code 0, where customParameters gives 10030), nor a top-level flag (10300
    # = bad shape). The program dir + package user always survive; if the data
    # must go too, rm -rf the @app* dirs as root after the uninstall task
    # finishes (see scripts/purge-app-data.sh).
    code, r = c.http("POST", "/v1/uninstall/start",
                     body={"appName": app, "systemParameters": {"deleteAppData": True}})
    _show("uninstall/start", r)
    if code != 200 or r.get("code") not in (0, None):
        return 1
    # No uninstall/status endpoint exists on this fnOS build (404); the task
    # runs async, so poll the installed list instead.
    for _ in range(60):
        if not _find(c, app):
            print(f"    {app} removed")
            return 0
        time.sleep(1)
    print(f"    {app} still installed after 60s")
    return 2


def installed() -> int:
    c = Client()
    c.login()
    for a in _installed_list(c):
        print(f"    {a.get('appName') or a.get('name')}  {a.get('version')}  status={a.get('status')}")
    return 0


if __name__ == "__main__":
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    cmd = argv[0] if argv else ""
    arg = argv[1] if len(argv) > 1 else ""
    # An unknown verb must fail LOUDLY. It used to fall through to `return 2`
    # with nothing printed, which reads as success in a pipeline: `upgrade`
    # (never a verb here) "succeeded" for a whole deploy and left the old
    # build on the box while the run reported 1.1.4 running.
    if cmd not in ("install", "uninstall", "installed"):
        print(f"unknown verb {cmd!r}; use: install <fpk> | uninstall <app> [--keep-data] | installed", file=sys.stderr)
        print("to upgrade an installed app use scripts/deploy-fnos.sh (update flow, inherits volumes)", file=sys.stderr)
        sys.exit(64)
    sys.exit({"install": lambda: install(arg), "uninstall": lambda: uninstall(arg),
              "installed": installed}[cmd]())
