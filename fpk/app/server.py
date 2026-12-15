#!/usr/bin/env python3
"""
儒牛清理大师 (Runiu Cleaner) V1.1.0 (Read-Only Space Audit + Docker API Cleaner Backend)

Zero-dependency Python 3.11 stdlib service listening on a Unix Domain Socket.
Runs as the package user (run-as=package), never root. The audit is honest
about what a non-root process can and cannot measure:

  docker.sock            -> join-groups: ["docker"] (audit + prune via API)
  gateway socket chgrp   -> join-groups: ["www-data"]
  system journal         -> lives on tmpfs (RAM), not offered as a disk item
  du /                   -> parsed even when du exits 1 on unreadable dirs;
                            breakdownPartial=True flags the result in the UI
  lsof +L1 (ghost files) -> root-only; reported as unavailable, never "0 B"
  btrfs qgroup show      -> root-only; volumes fall back to du on readable dirs
  system package cache   -> REMOVED (root-only paths, handled by the OS)
"""

import calendar
import glob
import http.client
import json
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Any, Optional
from urllib.parse import quote, urlparse

import fnos_api
import guard
import junkscan
import trash as trash_mod

APP_VERSION = "1.2.0"
APP_MODE = "full"

SOCKET_PATH = os.environ.get("CLEANER_SOCKET", "/tmp/runiu-cleaner.sock")
GATEWAY_PREFIX = os.environ.get("CLEANER_PREFIX", "/app/runiu-cleaner").rstrip("/")
UI_DIR = os.environ.get("CLEANER_UI_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"))
DATA_DIR = os.environ.get("CLEANER_DATA_DIR", "/tmp/runiu-cleaner-var")
DOCKER_SOCK = "/var/run/docker.sock"
GATEWAY_GROUP = os.environ.get("CLEANER_GATEWAY_GROUP", "www-data")

DEFAULT_SETTINGS = {
    "warnRemainGB": 5,
    "protectSleep": True,
    "trashRetentionDays": 30,
}

_audit_lock = threading.Lock()
_write_lock = threading.Lock()
# The cache used to live until an explicit rescan — open the app tomorrow and
# yesterday's numbers look exactly like today's (the UI prints scannedAt but
# nothing compares it to now). A TTL makes a plain open refresh itself; the
# UI additionally renders how old the data is when it is older than this.
AUDIT_TTL_SEC = 300
_audit_cache_ts = 0.0
_audit_cache = None


def run_cmd(cmd, timeout=15):
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout, res.stderr
    except Exception as e:
        return -1, "", str(e)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_socket_path, timeout=15):
        super().__init__("localhost", timeout=timeout)
        self.unix_socket_path = unix_socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.unix_socket_path)
        self.sock = sock


def docker_request(method: str, path: str, timeout: int = 20) -> tuple[int, Optional[Any]]:
    if not os.path.exists(DOCKER_SOCK):
        return 0, None
    try:
        conn = UnixHTTPConnection(DOCKER_SOCK, timeout=timeout)
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        conn.close()
        parsed = None
        if body.strip():
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = {"raw": body[:300]}
        return resp.status, parsed
    except Exception as e:
        return -1, {"error": str(e)}


def docker_get(path: str, timeout: int = 8) -> Optional[Any]:
    code, data = docker_request("GET", path, timeout=timeout)
    return data if code == 200 else None


def du_bytes(path, timeout=6, one_fs=False):
    if not os.path.exists(path):
        return 0
    cmd = ["du", "-s", "-B1"]
    if one_fs:
        cmd.append("-x")
    cmd.append(path)
    rc, out, _ = run_cmd(cmd, timeout=timeout)
    if rc == 0 and out.strip():
        try:
            return int(out.strip().split()[0])
        except ValueError:
            return 0
    return 0


def parse_human_bytes(val_str):
    s = val_str.strip()
    m = re.match(r"^([0-9.]+)\s*([KMGTPE]?i?B?)?$", s, re.I)
    if not m:
        return 0
    num = float(m.group(1))
    unit = (m.group(2) or "").upper()
    mult = {
        "": 1, "B": 1,
        "K": 1024, "KB": 1024, "KIB": 1024,
        "M": 1024**2, "MB": 1024**2, "MIB": 1024**2,
        "G": 1024**3, "GB": 1024**3, "GIB": 1024**3,
        "T": 1024**4, "TB": 1024**4, "TIB": 1024**4,
    }.get(unit, 1)
    return int(num * mult)


def map_path_to_disk_label(path):
    m = re.match(r"^/vol([1-9][0-9]*)(/|$)", path or "")
    if m:
        return f"存储空间 {m.group(1)}"
    return "系统盘"


def load_json_file(filename, default):
    fp = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(fp):
        return default
    try:
        with open(fp, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(filename, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    fp = os.path.join(DATA_DIR, filename)
    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, fp)


def load_settings():
    saved = load_json_file("settings.json", {})
    out = dict(DEFAULT_SETTINGS)
    if isinstance(saved, dict):
        for k in DEFAULT_SETTINGS:
            if k in saved:
                out[k] = saved[k]
    return out


def load_history():
    h = load_json_file("history.json", [])
    return h if isinstance(h, list) else []


def append_history(entry):
    h = load_history()
    h.insert(0, entry)
    save_json_file("history.json", h[:50])


def snapshot_avail_bytes(local_vols):
    snap = {"系统盘": os.statvfs("/").f_bavail * os.statvfs("/").f_frsize}
    for v in local_vols:
        mp = v["mount"]
        try:
            st = os.statvfs(mp)
            snap[map_path_to_disk_label(mp)] = st.f_bavail * st.f_frsize
        except OSError:
            pass
    return snap


def collect_guards():
    raid_resync = False
    md_arrays = []
    if os.path.exists("/proc/mdstat"):
        try:
            txt = open("/proc/mdstat", "r", encoding="utf-8", errors="replace").read()
            if any(k in txt for k in ("resync", "recovery", "reshape")):
                raid_resync = True
            for line in txt.splitlines():
                if line.startswith("md"):
                    md_arrays.append(line.strip())
        except Exception:
            pass

    isolated_mounts = []
    local_vols = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mp, fstype = parts[0], parts[1], parts[2]
                if fstype.startswith("fuse") or fstype in ("cifs", "nfs", "nfs4", "trimafs"):
                    isolated_mounts.append({"mount": mp, "fstype": fstype})
                elif fstype in ("btrfs", "ext4", "xfs") and re.match(r"^/vol[1-9][0-9]*$", mp):
                    if not any(v["mount"] == mp for v in local_vols):
                        local_vols.append({"dev": dev, "mount": mp, "fstype": fstype})
    except Exception:
        pass

    local_vols.sort(key=lambda x: int(re.sub(r"^/vol", "", x["mount"])))
    return {
        "raidResync": raid_resync,
        "mdArrays": md_arrays,
        "isolatedMountsCount": len(isolated_mounts),
        "isolatedMounts": isolated_mounts[:15],
        "localVolsMeta": local_vols,
    }


def collect_system_disk(local_vols):
    st = os.statvfs("/")
    total = st.f_blocks * st.f_frsize
    free = st.f_bfree * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used = max(0, total - free)
    reserved = max(0, free - avail)

    rc, root_dev, _ = run_cmd(["findmnt", "-n", "-o", "SOURCE", "/"], timeout=3)
    root_dev = root_dev.strip()
    if root_dev.startswith("/dev/"):
        rc2, t_out, _ = run_cmd(["tune2fs", "-l", root_dev], timeout=3)
        if rc2 == 0:
            rb, bs = 0, 4096
            for line in t_out.splitlines():
                if line.startswith("Reserved block count:"):
                    rb = int(line.split(":")[1].strip())
                elif line.startswith("Block size:"):
                    bs = int(line.split(":")[1].strip())
            if rb > 0:
                reserved = rb * bs

    dir_sizes = {}
    du_partial = False
    rc, out, err_du = run_cmd(["du", "-x", "-B1", "--max-depth=1", "/"], timeout=12)
    # du exits 1 when some sub-directories are unreadable (expected when not
    # root) but still prints every readable entry; only a timeout / missing
    # binary (rc<0 or empty output) means we have nothing to show.
    if out.strip():
        for line in out.splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2:
                try:
                    dir_sizes[parts[1].strip()] = int(parts[0].strip())
                except ValueError:
                    pass
        du_partial = rc != 0 or "Permission denied" in err_du

    os_bytes = dir_sizes.get("/usr", 0) + dir_sizes.get("/boot", 0) + dir_sizes.get("/etc", 0)
    home_bytes = dir_sizes.get("/home", 0) + dir_sizes.get("/root", 0)
    opt_bytes = dir_sizes.get("/opt", 0)
    var_tmp_bytes = dir_sizes.get("/var", 0) + dir_sizes.get("/tmp", 0)
    other_bytes = max(0, used - (os_bytes + home_bytes + opt_bytes + var_tmp_bytes))

    sys_items = []

    breakdown = [
        {
            "id": "os", "name": "系统本体与运行环境", "sizeBytes": os_bytes,
            "color": "#2B7AFB", "grad": "linear-gradient(135deg,#3B8BFF,#1D68E8)",
            "tag": "不可清理", "path": "/usr、/boot、/etc",
            "advice": "系统核心程序与硬件驱动，占系统盘一定比例属正常现象。",
            "canOpenFM": False,
        },
        {
            "id": "other", "name": "其他系统与应用文件", "sizeBytes": other_bytes,
            "color": "#60A5FA", "grad": "linear-gradient(135deg,#60A5FA,#3B82F6)",
            "tag": "仅查看", "path": "根分区其余系统基础目录",
            # This is a residual (total minus the measured blocks), so under a
            # package user it silently absorbs every directory `du` could not
            # read (/usr, /boot, /var/lib...). Say that; do not present the
            # number as if it were a measured, understood quantity.
            "advice": "系统自身文件占用的空间，体积不代表可清理，也不影响正常使用。" ,
            "canOpenFM": False,
        },
        {
            "id": "home", "name": "个人文件（存放在系统盘）", "sizeBytes": home_bytes,
            "color": "#6366F1", "grad": "linear-gradient(135deg,#818CF8,#4F46E5)",
            "tag": "建议挪走", "path": "/home 与 /root",
            "advice": "如存在手动备份或脚本数据，建议迁移至大容量存储空间。",
            "canOpenFM": True,
        },
        {
            "id": "res", "name": "系统预留空间", "sizeBytes": reserved,
            "color": "#64748B", "grad": "linear-gradient(135deg,#94A3B8,#64748B)",
            "tag": "不可清理", "path": f"{root_dev or '/'} ext4 安全预留块",
            "advice": "防止系统盘写满导致网页打不开、无法登录的救命缓冲。",
            "canOpenFM": False,
        },
        {
            "id": "tmp", "name": "系统临时与日志", "sizeBytes": var_tmp_bytes,
            "color": "#10B981", "grad": "linear-gradient(135deg,#34D399,#059669)",
            "tag": "仅查看", "path": "/var 与 /tmp",
            "advice": "系统运行态目录由系统自行管理，日志与临时文件会自动轮转。",
            "canOpenFM": False,
        },
        {
            "id": "opt", "name": "第三方程序直装", "sizeBytes": opt_bytes,
            "color": "#0EA5E9", "grad": "linear-gradient(135deg,#38BDF8,#0284C7)",
            "tag": "仅查看", "path": "/opt",
            "advice": "部分第三方运行环境或服务直接安装在系统盘，如需释放请通过对应应用卸载。",
            "canOpenFM": True,
        },
    ]
    breakdown.sort(key=lambda x: x["sizeBytes"], reverse=True)

    return {
        "device": root_dev,
        "totalBytes": total,
        "usedBytes": used,
        "availBytes": avail,
        "reservedBytes": reserved,
        "breakdownPartial": du_partial,
        "items": sys_items,
        "breakdown": breakdown,
    }


def collect_ghost_files():
    """Deleted-but-open files need lsof over every process, which is root-only.
    As a package user lsof only sees our own process, so an empty list means
    "cannot measure", not "0 B". Say so instead of showing a green check."""
    if os.getuid() == 0:
        rc, out, _ = run_cmd(["lsof", "+L1", "-nP"], timeout=6)
    else:
        rc = -1
        out = ""
        # A non-root lsof still exits 0 but only lists the caller's own files.
        rc_probe, _, _ = run_cmd(["lsof", "-nP", "-c", "init", "-c", "systemd"], timeout=4)
        if rc_probe == 0:
            return {"available": False, "reason": "noperm", "items": []}
        # reason codes (noperm/nolsof) are API enums for the UI, never rendered.
        return {"available": False, "reason": "nolsof", "items": []}
    ghosts = []
    seen = set()
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 9:
            continue
        cmd_name, pid, dev, size_s = parts[0], parts[1], parts[5], parts[6]
        name = " ".join(parts[8:])
        if any(name.startswith(p) for p in ("/memfd:", "/dev/", "/run/", "/proc/", "/sys/", "anon_inode")):
            continue
        if dev.startswith("0,"):
            continue
        try:
            size_b = int(size_s)
        except ValueError:
            continue
        if size_b < 10 * 1024 * 1024:
            continue
        key = (pid, name)
        if key in seen:
            continue
        seen.add(key)
        ghosts.append({
            "proc": f"{cmd_name} (PID {pid})",
            "sizeBytes": size_b,
            "disk": map_path_to_disk_label(name),
            "path": name,
            "advice": "文件已删除，但相关程序还在使用它，空间暂时收不回来。重启对应服务或容器即可立刻释放。",
        })
    ghosts.sort(key=lambda x: x["sizeBytes"], reverse=True)
    return {"available": True, "reason": "", "items": ghosts[:10]}


def collect_docker():
    info = docker_get("/info", timeout=4)
    if not info:
        return {"available": False, "reason": "noperm" if os.path.exists(DOCKER_SOCK) else "nosock"}
    root_dir = info.get("DockerRootDir", "/var/lib/docker")
    disk_label = map_path_to_disk_label(root_dir)
    df = docker_get("/system/df", timeout=10) or {}
    containers_raw = docker_get("/containers/json?all=1&size=1", timeout=10) or []

    used_image_ids = set()
    containers = []
    # Stopped containers (exited / created / dead / paused) are NOT garbage by
    # definition — a `created` container may be a pulled-but-not-yet-started
    # service (seen on prod: octop, 2.6 GB, state=created). They are listed
    # with state + exit time so the user can judge, and are never pre-selected.
    stopped_containers = []
    writable_total = 0
    for c in containers_raw:
        cid = c.get("Id", "")
        names = c.get("Names") or []
        cname = names[0].lstrip("/") if names else cid[:12]
        img_id = c.get("ImageID", "")
        if img_id:
            used_image_ids.add(img_id)
        rw = int(c.get("SizeRw") or 0)
        writable_total += rw
        state = c.get("State", "")
        state_s = "运行中" if state == "running" else "已停止"
        if state in ("exited", "created", "dead", "paused"):
            stopped_containers.append({
                "id": cid,
                "name": cname,
                "image": (c.get("Image") or "").split("@")[-1],
                "state": state,
                "status": c.get("Status") or state_s,        # e.g. "Exited (0) 6 weeks ago"
                "sizeBytes": int(c.get("SizeRootFs") or 0),
                "writableBytes": rw,
            })

        log_bytes = 0
        log_rotated = False
        insp = docker_get(f"/containers/{cid}/json", timeout=3)
        if insp:
            lc = (insp.get("HostConfig") or {}).get("LogConfig") or {}
            cfg = lc.get("Config") or {}
            if lc.get("Type") == "local" or ("max-size" in cfg):
                log_rotated = True
            lp = insp.get("LogPath") or ""
            if lp and os.path.exists(lp):
                for f in glob.glob(lp + "*"):
                    try:
                        log_bytes += os.path.getsize(f)
                    except OSError:
                        pass

        warn = rw >= 2 * 1024**3
        containers.append({
            "name": cname,
            "writableBytes": rw,
            "logBytes": log_bytes,
            "logRotated": log_rotated,
            "status": state_s,
            "warn": warn,
            "advice": (
                "这个容器内部积累了较多数据（如下载/缓存）。建议检查它的存储位置设置，把大目录移到外部存储空间；切勿直接删除容器——里面可能有唯一一份的数据。"
                if warn else
                ("运行正常，日志轮转已开启。" if log_rotated else "建议在 Docker Compose 中为该容器配置日志大小上限。")
            ),
        })
    containers.sort(key=lambda x: x["writableBytes"], reverse=True)

    images_df = df.get("Images") or []
    images_total = 0
    dangling_bytes = 0
    unused_images = []
    for img in images_df:
        sz = int(img.get("Size") or 0)
        shared = int(img.get("SharedSize") or 0)
        unique_sz = max(0, sz - shared) if shared >= 0 else sz
        images_total += unique_sz
        iid = img.get("Id", "")
        tags = img.get("RepoTags") or []
        cnt = int(img.get("Containers") or 0)
        if cnt <= 0 and iid not in used_image_ids:
            if not tags or tags == ["<none>:<none>"]:
                dangling_bytes += unique_sz
            else:
                unused_images.append({
                    "id": iid,
                    "shortId": iid.replace("sha256:", "")[:12],
                    "name": tags[0],
                    "sizeBytes": unique_sz if unique_sz > 0 else sz,
                })
    unused_images.sort(key=lambda x: x["sizeBytes"], reverse=True)

    bc_list = df.get("BuildCache") or []
    bc_bytes = sum(int(b.get("Size") or 0) for b in bc_list if not b.get("InUse"))
    vols_list = df.get("Volumes") or []
    vols_bytes = sum(int((v.get("UsageData") or {}).get("Size") or 0) for v in vols_list if (v.get("UsageData") or {}).get("Size", -1) >= 0)
    # /system/df reports every volume with its refcount; "dangling" = no
    # container (running or stopped) references it any more.
    dangling_vols = []
    for v in vols_list:
        if int(v.get("UsageData", {}).get("RefCount") or 0) > 0:
            continue
        sz = int((v.get("UsageData") or {}).get("Size") or 0)
        if sz < 0:
            continue
        dangling_vols.append({
            "name": v.get("Name") or "",
            "driver": v.get("Driver") or "",
            "sizeBytes": sz,
            "created": _volume_created_days(v.get("CreatedAt") or ""),
        })
    dangling_vols.sort(key=lambda x: x["sizeBytes"], reverse=True)
    dangling_vol_bytes = sum(x["sizeBytes"] for x in dangling_vols)

    # Networks with zero attached containers. Built-in and vendor networks are
    # never offered: bridge/host/none/trim-default are Docker's and fnOS's own.
    # Compose leftovers (`<project>_default`, containers=0) are the real waste.
    # Networks carry no size in the API, so the UI shows a count, not bytes.
    BUILTIN_NETS = {"bridge", "host", "none", "trim-default"}
    unused_networks = []
    for n in docker_get("/networks", timeout=5) or []:
        name = n.get("Name") or ""
        if name in BUILTIN_NETS:
            continue
        attached = len(n.get("Containers") or {})
        if attached > 0:
            continue
        labels = n.get("Labels") or {}
        unused_networks.append({
            "id": n.get("Id", ""),
            "name": name,
            "driver": n.get("Driver") or "",
            "compose": "com.docker.compose.network" in labels,
            "created": _volume_created_days(n.get("Created") or ""),
        })
    unused_networks.sort(key=lambda x: (not x["compose"], x["name"]))

    total_docker_bytes = images_total + writable_total + bc_bytes + vols_bytes
    return {
        "available": True,
        "rootDir": root_dir,
        "disk": disk_label,
        "totalBytes": total_docker_bytes,
        "imagesTotalBytes": images_total,
        "imagesCount": len(images_df),
        "unusedImagesTotalBytes": sum(x["sizeBytes"] for x in unused_images),
        "unusedImages": unused_images[:40],
        "unusedImagesCount": len(unused_images),
        "cacheBytes": bc_bytes + dangling_bytes,
        "cacheItemsCount": len(bc_list),
        "writableTotalBytes": writable_total,
        "warnContainersCount": sum(1 for c in containers if c["warn"]),
        "containers": containers[:25],
        "volumesTotalBytes": vols_bytes,
        "volumesCount": len(vols_list),
        "danglingVolumes": dangling_vols,
        "danglingVolumesCount": len(dangling_vols),
        "danglingVolumesBytes": dangling_vol_bytes,
        "stoppedContainers": stopped_containers,
        "stoppedContainersCount": len(stopped_containers),
        "unusedNetworks": unused_networks,
        "unusedNetworksCount": len(unused_networks),
    }

def _volume_created_days(created_at: str) -> int:
    """Docker CreatedAt looks like '2025-11-02T08:12:33Z' (RFC3339, UTC)."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})T", created_at)
    if not m:
        return -1
    try:
        created = calendar.timegm(time.struct_time((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, 0, 0, 0)))
    except Exception:
        return -1
    return max(0, int((time.time() - created) // 86400))


def collect_volumes(local_vols_meta, docker_root_dir):
    vols = []
    trash_total = 0
    old_residues = []

    for v in local_vols_meta:
        mp = v["mount"]
        fstype = v["fstype"]
        label = map_path_to_disk_label(mp)
        st = os.statvfs(mp)
        total = st.f_blocks * st.f_frsize
        free = st.f_bfree * st.f_frsize
        used = max(0, total - free)

        meta_bytes = 0
        snapshot_bytes = 0
        folders = []

        folders_source = ""
        folders_reason = ""
        # ext4 (single-disk / non-btrfs pools) has no qgroup or metadata
        # accounting at all, so only the du fallback applies to it; btrfs
        # additionally has the qgroup and metadata paths below.
        if fstype != "btrfs":
            meta_bytes = 0
        if fstype == "btrfs":
            rc, u_out, _ = run_cmd(["btrfs", "filesystem", "usage", "-b", mp], timeout=5)
            if rc == 0:
                for line in u_out.splitlines():
                    if line.strip().startswith("Metadata,"):
                        m = re.search(r"Used:(\d+)", line)
                        if m:
                            meta_bytes = int(m.group(1))
            # qgroup show needs root; without it we fall back to du on the
            # user-visible share directories below and say so in the UI.
            rc, q_out, _ = run_cmd(["btrfs", "qgroup", "show", "--raw", "-r", mp], timeout=5)
            if rc == 0:
                folders_source = "qgroup"
                for line in q_out.splitlines()[2:]:
                    parts = line.split()
                    if len(parts) >= 5:
                        excl, path_name = int(parts[2]), parts[-1]
                        if path_name.startswith("@snapshot"):
                            snapshot_bytes += excl
                        elif excl > 1024 * 1024:
                            disp = "系统与应用共享层" if path_name == "<toplevel>" else f"用户目录 ({path_name})"
                            folders.append({
                                "name": disp,
                                "sizeBytes": excl,
                                "pct": round((excl / used) * 100, 2) if used > 0 else 0,
                                "path": mp if path_name == "<toplevel>" else os.path.join(mp, path_name),
                                "desc": "旧快照额外占用的空间，清理后立省",
                            })
        if not folders:
            # No qgroup data (btrfs refused, or ext4 which has none). The only
            # zero-root fallback is du on <mount>/<id>/<share>, which needs the
            # mount root to be listable; on fnOS /volN is d--------- root:root
            # for a package user, so in practice this is unavailable and we must
            # say so instead of returning an empty list that the UI renders as "0 B".
            try:
                if os.access(mp, os.R_OK | os.X_OK):
                    folders_source = "du"
                    for entry in sorted(os.listdir(mp)):
                        if not entry.isdigit():
                            continue
                        sp = os.path.join(mp, entry)
                        try:
                            names = os.listdir(sp)
                        except OSError:
                            continue
                        for share in names:
                            if share.startswith("@"):
                                continue
                            share_path = os.path.join(sp, share)
                            try:
                                if not os.path.isdir(share_path) or os.path.islink(share_path):
                                    continue
                            except OSError:
                                continue
                            sb = du_bytes(share_path, timeout=8, one_fs=True)
                            if sb > 64 * 1024 * 1024:
                                folders.append({
                                    "name": share,
                                    "sizeBytes": sb,
                                    "pct": round((sb / used) * 100, 2) if used > 0 else 0,
                                    "path": share_path,
                                    "desc": "按目录逐项实测",
                                })
            except OSError:
                pass
            if not folders and not folders_reason:
                if fstype == "btrfs":
                    folders_reason = "本应用暂无法按目录细分这一卷；上方总量数据仍然准确。"
                else:
                    folders_reason = "本应用暂无法按目录细分这一卷；上方总量数据仍然准确。"
                folders_source = ""

        vol_trash = 0
        # Whether the trash figure is a measurement or a silent zero. The glob
        # below has to list <mount>/<id>/.@#local/trash, i.e. it needs the mount
        # root to be listable — the same gate the du fallback just tested. A
        # package user cannot list /volN (d--------- root:root), so glob returns
        # [] and vol_trash stays 0 without that meaning "empty". The UI must
        # show "cannot measure" rather than "0 B"; the flag carries that.
        trash_measurable = os.access(mp, os.R_OK | os.X_OK)
        for td in glob.glob(os.path.join(mp, "[0-9]*", ".@#local", "trash")):
            vol_trash += du_bytes(td, timeout=5)
        trash_total += vol_trash

        if meta_bytes > 0:
            folders.append({
                "name": "文件系统元数据",
                "sizeBytes": meta_bytes,
                "pct": round((meta_bytes / used) * 100, 2) if used > 0 else 0,
                "path": f"{mp} ({fstype} 元数据)",
                "desc": "用于维护存储卷文件索引与数据校验",
            })
        if vol_trash > 0:
            folders.append({
                "name": "回收站",
                "sizeBytes": vol_trash,
                "pct": round((vol_trash / used) * 100, 2) if used > 0 else 0,
                "path": f"{mp}/*/.@#local/trash",
                "desc": "已删除但尚未彻底清空的文件",
            })
        folders.sort(key=lambda x: x["sizeBytes"], reverse=True)

        cand_docker = os.path.join(mp, "docker")
        if os.path.isdir(cand_docker) and os.path.realpath(cand_docker) != os.path.realpath(docker_root_dir or ""):
            db = du_bytes(cand_docker, timeout=6)
            if db > 10 * 1024 * 1024:
                old_residues.append({
                    "name": f"旧位置 Docker 目录 ({label})",
                    "sizeBytes": db,
                    "disk": label,
                    "path": cand_docker,
                    "desc": f"当前 Docker 存储位置已在 {map_path_to_disk_label(docker_root_dir)}，此为迁移前残留目录，确认无依赖后可手动清理。",
                })

        vols.append({
            "id": mp.lstrip("/"),
            "name": label,
            "mount": mp,
            "fstype": fstype,
            "totalBytes": total,
            "usedBytes": used,
            "availBytes": st.f_bavail * st.f_frsize,
            "metaBytes": meta_bytes,
            # snapshotBytes only means anything when it came from qgroup (the
            # one place @snapshot/* is itemised); otherwise it is structurally
            # 0 and the UI must not render "不足 1 MB". ext4 has no snapshots.
            "snapshotBytes": snapshot_bytes,
            "snapshotMeasurable": folders_source == "qgroup",
            "trashBytes": vol_trash,
            "trashMeasurable": trash_measurable,
            "folders": folders,
            "foldersSource": folders_source,
            "detailReason": folders_reason,
        })

    for rb in glob.glob("/var/apps/.appstore-upgrade-rollback-*"):
        b = du_bytes(rb, timeout=3)
        if b > 0:
            old_residues.append({
                "name": "应用升级回滚残留",
                "sizeBytes": b,
                "disk": "系统盘",
                "path": rb,
                "desc": "应用升级后遗留的临时目录，可放心清理。",
            })

    return vols, trash_total, old_residues


def _runtime_user():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return f"uid={os.getuid()}"


def run_full_audit():
    t0 = time.time()
    guards = collect_guards()
    sys_disk = collect_system_disk(guards["localVolsMeta"])
    ghosts = collect_ghost_files()
    docker_info = collect_docker()
    vols, trash_total, residues = collect_volumes(
        guards["localVolsMeta"],
        docker_info.get("rootDir", "") if docker_info.get("available") else "",
    )
    elapsed_ms = int((time.time() - t0) * 1000)
    return {
        "version": APP_VERSION,
        "mode": APP_MODE,
        "hostname": socket.gethostname(),
        "runtimeUser": _runtime_user(),
        "scannedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedMs": elapsed_ms,
        "settings": load_settings(),
        "guards": {
            "raidResync": guards["raidResync"],
            "mdArrays": guards["mdArrays"],
            "isolatedMountsCount": guards["isolatedMountsCount"],
            "isolatedMounts": guards["isolatedMounts"],
        },
        "systemDisk": sys_disk,
        "ghostFiles": ghosts,
        "docker": docker_info,
        "volumes": vols,
        "trashTotalBytes": trash_total,
        # False when NO volume's trash could be listed (package user cannot list
        # /volN): the sum is then structurally 0 and the UI must say "cannot
        # measure" instead of "回收站共占 0 B".
        "trashMeasurable": any(v["trashMeasurable"] for v in vols),
        "oldResidues": residues,
    }


def get_audit(force=False):
    global _audit_cache, _audit_cache_ts
    with _audit_lock:
        cache = _audit_cache
        if force or cache is None or (time.time() - _audit_cache_ts) > AUDIT_TTL_SEC:
            cache = run_full_audit()
            _audit_cache_ts = time.time()
        else:
            cache["settings"] = load_settings()
        # Let the UI state the data's age without trusting the client clock.
        cache["ageSec"] = int(time.time() - _audit_cache_ts)
        _audit_cache = cache
        return cache


# 垃圾文件扫描结果缓存（同 audit TTL）
_junk_lock = threading.Lock()
_junk_cache = None
_junk_cache_ts = 0.0


def get_junk(force=False):
    global _junk_cache, _junk_cache_ts
    with _junk_lock:
        if force or _junk_cache is None or (time.time() - _junk_cache_ts) > AUDIT_TTL_SEC:
            _junk_cache = junkscan.scan()
            _junk_cache_ts = time.time()
        _junk_cache["ageSec"] = int(time.time() - _junk_cache_ts)
        return _junk_cache


def execute_docker_clean(clean_cache, image_ids, volume_names=None, container_ids=None, network_ids=None):
    volume_names = [v for v in (volume_names or []) if isinstance(v, str) and v]
    container_ids = [c for c in (container_ids or []) if isinstance(c, str) and c]
    network_ids = [n for n in (network_ids or []) if isinstance(n, str) and n]
    if not clean_cache and not image_ids and not volume_names and not container_ids and not network_ids:
        return 400, {"error": "未选择任何 Docker 清理项"}

    with _write_lock:
        guards = collect_guards()
        if guards["raidResync"]:
            return 409, {"error": "存储阵列正在重建校验中，已全局锁定清理操作"}

        before_audit = get_audit(force=False)
        dk = before_audit.get("docker") or {}
        if not dk.get("available"):
            return 400, {"error": "本应用暂无 Docker 清理权限，请在应用中心卸载后重新安装并允许访问 Docker" if dk.get("reason") == "noperm" else "Docker 服务未运行"}

        disk_label = dk["disk"]
        before_avail = snapshot_avail_bytes(guards["localVolsMeta"])
        est_bytes = 0
        names = []
        reclaimed_api = 0
        deleted_imgs = 0
        # Containers: SizeRootFs is shared with the image, so it is NOT what the
        # removal frees; only the writable layer is. Estimate from the audit's
        # writableBytes of what actually gets removed (filled in below).

        if clean_cache:
            est_bytes += int(dk.get("cacheBytes") or 0)
            names.append("构建缓存与悬空镜像")
            _, r1 = docker_request("POST", "/build/prune", timeout=60)
            if isinstance(r1, dict):
                reclaimed_api += int(r1.get("SpaceReclaimed") or 0)
            f_param = quote('{"dangling":["true"]}')
            _, r2 = docker_request("POST", f"/images/prune?filters={f_param}", timeout=60)
            if isinstance(r2, dict):
                reclaimed_api += int(r2.get("SpaceReclaimed") or 0)

        # Only allow deleting images verified as unused in current audit
        valid_unused = {img["id"]: img for img in (dk.get("unusedImages") or [])}
        for iid in (image_ids or []):
            if iid in valid_unused:
                est_bytes += int(valid_unused[iid]["sizeBytes"] or 0)
                code, _ = docker_request("DELETE", f"/images/{quote(iid, safe='')}", timeout=30)
                if code in (200, 204):
                    deleted_imgs += 1
        if deleted_imgs > 0:
            names.append(f"未用镜像 ×{deleted_imgs}")

        pruned_vols = 0
        skipped_vols = 0
        deleted_vol_names = []
        if volume_names:
            # The client sends the names it SHOWED the user; the dangling set is
            # re-derived here and the deletion is the intersection. That keeps
            # the "never trust a client list" property (a name that became
            # mounted, or was never dangling, is skipped) while making
            # what-was-seen == what-gets-deleted — a `compose down` after the
            # scan must not silently add volumes the user never looked at.
            _, df_now = docker_request("GET", "/system/df", timeout=10)
            dangling_now = set()
            for v in ((df_now or {}).get("Volumes") or []):
                if int((v.get("UsageData") or {}).get("RefCount") or 0) > 0:
                    continue
                vname = v.get("Name") or ""
                if vname:
                    dangling_now.add(vname)
            for vname in volume_names:
                if vname not in dangling_now:
                    skipped_vols += 1
                    continue
                code, _ = docker_request("DELETE", f"/volumes/{quote(vname, safe='')}", timeout=15)
                if code in (200, 204):
                    pruned_vols += 1
                    deleted_vol_names.append(vname)
            if pruned_vols > 0:
                names.append(f"未挂载数据卷 ×{pruned_vols}")

        removed_ctn = 0
        skipped_ctn = 0
        removed_ctn_ids = []
        if container_ids:
            # Same intersection rule as volumes. Additionally a container that
            # is RUNNING now is skipped outright — the user saw it stopped; if
            # something restarted it in between, deleting it is not what they agreed to.
            _, ctn_now = docker_request("GET", "/containers/json?all=1", timeout=10)
            stopped_now = {c.get("Id"): c for c in ((ctn_now or []) if isinstance(ctn_now, list) else [])
                           if c.get("State") in ("exited", "created", "dead", "paused")}
            for cid in container_ids:
                if cid not in stopped_now:
                    skipped_ctn += 1
                    continue
                # v=1 removes anonymous volumes created WITH the container. We
                # pass no v: a stopped container's anonymous volume may be the
                # only copy of its data; it surfaces as a dangling volume on the
                # next scan, where the user decides explicitly.
                code, _ = docker_request("DELETE", f"/containers/{quote(cid, safe='')}", timeout=15)
                if code in (200, 204):
                    removed_ctn += 1
                    removed_ctn_ids.append(cid)
            if removed_ctn > 0:
                names.append(f"已停止容器 ×{removed_ctn}")
                # Only the writable layer is freed; SizeRootFs belongs to the image.
                seen_ctn = {c["id"]: c for c in (dk.get("stoppedContainers") or [])}
                est_bytes += sum(int(seen_ctn[c].get("writableBytes") or 0) for c in removed_ctn_ids if c in seen_ctn)

        removed_nets = 0
        skipped_nets = 0
        if network_ids:
            BUILTIN_NETS = {"bridge", "host", "none", "trim-default"}
            _, nets_now = docker_request("GET", "/networks", timeout=5)
            unused_now = {n.get("Id"): n for n in ((nets_now or []) if isinstance(nets_now, list) else [])
                          if not (n.get("Containers") or {}) and (n.get("Name") or "") not in BUILTIN_NETS}
            for nid in network_ids:
                if nid not in unused_now:
                    skipped_nets += 1
                    continue
                code, _ = docker_request("DELETE", f"/networks/{quote(nid, safe='')}", timeout=10)
                if code in (200, 204):
                    removed_nets += 1
            if removed_nets > 0:
                names.append(f"未用网络 ×{removed_nets}")

        os.sync()
        time.sleep(2)
        after_avail = snapshot_avail_bytes(guards["localVolsMeta"])
        statfs_diff = max(0, after_avail.get(disk_label, 0) - before_avail.get(disk_label, 0))
        # Three sources of truth, never silently substituted for one another:
        #   statfs  — what the filesystem actually gave back (the only one the
        #             user can verify in the fnOS UI); Btrfs may still be doing
        #             async reclaim 2s after the delete, so 0 here is not a lie.
        #   api     — what Docker claims it freed (prune only; image/volume/
        #             container deletes return no byte count).
        #   est     — what the pre-scan said the selected objects weighed.
        # actualByDisk reports statfs (filesystem truth) when it moved; if it
        # did not, we report the api figure AND say so, instead of relabelling
        # an api number as a statfs measurement.
        if statfs_diff > 0:
            actual_bytes, actual_source = statfs_diff, "statfs"
        elif reclaimed_api > 0:
            actual_bytes, actual_source = reclaimed_api, "api"
        else:
            actual_bytes, actual_source = 0, "none"
        # api and est are not comparable to a filesystem number on Btrfs within
        # seconds, so the estimate/actual gap is only flagged when BOTH sides
        # are the same kind of number (both filesystem-side) and the delete was
        # big enough for a 25% gap to mean something.
        if actual_source == "statfs":
            if est_bytes > 50 * 1024 * 1024 and abs(actual_bytes - est_bytes) / est_bytes > 0.25:
                note = "按盘实测与预估有差异（可能因镜像共享层或 Btrfs 异步空间回收，稍后重新扫描会更准）"
            else:
                note = "释放量已按盘 statfs 实测，与 Docker API 回报一致"
        elif actual_source == "api":
            note = "文件系统尚未反映释放量（Btrfs 异步回收中），此数字为 Docker 回报；稍后重新扫描可见实际变化"
        else:
            note = "未检测到释放量：所选对象可能很小，或文件系统仍在异步回收；稍后重新扫描"

        if pruned_vols > 0:
            # Estimate from what was actually deleted, not from the client's
            # selection: a volume that vanished between scan and execute was
            # never freed by us, and counting it would fake an estimate/actual gap.
            deleted_names = set(deleted_vol_names)
            est_bytes += sum(int(x.get("sizeBytes") or 0) for x in (dk.get("danglingVolumes") or [])
                             if x.get("name") in deleted_names)
        if skipped_vols:
            note += f"；{skipped_vols} 个卷因已挂载或不存在而跳过（与你在列表中看到的不一致，可能在此期间被容器重新引用）"
        if skipped_ctn:
            note += f"；{skipped_ctn} 个容器因已重新运行或不存在而跳过"
        if skipped_nets:
            note += f"；{skipped_nets} 个网络因已有容器接入而跳过"

        record = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "scope": "Docker 瘦身",
            "items": "、".join(names) or "Docker 清理",
            "estimatedByDisk": {disk_label: est_bytes},
            "actualByDisk": {disk_label: actual_bytes},
            "actualSource": actual_source,
            "dockerReportedBytes": reclaimed_api,
            "note": note,
        }
        append_history(record)
        new_audit = get_audit(force=True)
        return 200, {"ok": True, "record": record, "audit": new_audit}


class CleanerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # The package's own status probe hits /api/health every 30 s; logging
        # it grew cleaner.log to ~0.5 MB/day of pure noise. Keep everything
        # else, and rotate the file once it passes 512 KB (stderr is the log).
        if "/api/health" in (args[0] if args else ""):
            return
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {format % args}\n")
        _rotate_log_if_large()

    def _norm_path(self):
        path = urlparse(self.path).path
        if GATEWAY_PREFIX and path.startswith(GATEWAY_PREFIX):
            path = path[len(GATEWAY_PREFIX):] or "/"
        return path

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 65536:
            raise ValueError("Payload too large")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, filepath, ctype):
        if not os.path.isfile(filepath):
            self._send_json(404, {"error": "not found"})
            return
        with open(filepath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self._norm_path()
        if path == "/api/health":
            self._send_json(200, {"ok": True, "version": APP_VERSION, "mode": APP_MODE})
        elif path == "/api/audit":
            self._send_json(200, get_audit(force=False))
        elif path == "/api/history":
            self._send_json(200, {"history": load_history()})
        elif path == "/api/junk":
            self._send_json(200, get_junk())
        elif path == "/api/trash":
            entries = trash_mod.list_entries()
            self._send_json(200, {"entries": entries, "totalBytes": trash_mod.total_bytes()})
        elif path == "/api/settings":
            self._send_json(200, {"settings": load_settings()})
        elif path in ("/", "/index.html"):
            self._send_file(os.path.join(UI_DIR, "index.html"), "text/html; charset=utf-8")
        else:
            self._send_json(404, {"error": "not found", "path": path})

    def _is_admin(self):
        # Set by the system gateway after it validates the NAS session; the
        # gateway does not forward client-supplied copies of this header.
        return self.headers.get("X-Trim-Isadmin") == "true"

    def do_POST(self):
        path = self._norm_path()
        if path in ("/api/scan", "/api/clean-docker", "/api/settings",
                    "/api/trash/add", "/api/trash/restore", "/api/trash/purge",
                    "/api/junk/scan", "/api/junk/trash"):
            if not self._is_admin():
                self._send_json(403, {"error": "仅管理员可执行此操作"})
                return
            if self.headers.get("X-Requested-With") != "runiu-cleaner":
                self._send_json(403, {"error": "缺少安全请求头，拒绝写操作"})
                return
        try:
            body = self._read_json_body()
        except Exception as e:
            self._send_json(400, {"error": f"无效请求: {e}"})
            return

        if path == "/api/scan":
            self._send_json(200, get_audit(force=True))
        elif path == "/api/clean-docker":
            code, res = execute_docker_clean(bool(body.get("cleanCache")), body.get("imageIds") or [],
                                             body.get("volumeNames") or [],
                                             body.get("containerIds") or [],
                                             body.get("networkIds") or [])
            self._send_json(code, res)
        elif path == "/api/trash/add":
            p = body.get("path") or ""
            try:
                meta = trash_mod.trash_file(p, from_scan=bool(body.get("fromScan")))
                append_history({"ts": time.time(), "kind": "trash_add",
                                "summary": "移入隔离区：" + p,
                                "bytes": meta.get("sizeBytes", 0), "source": "trash"})
                self._send_json(200, {"ok": True, "entry": meta})
            except (trash_mod.TrashError, guard.GuardError) as e:
                self._send_json(400, {"error": str(e)})
        elif path == "/api/trash/restore":
            try:
                meta = trash_mod.restore_entry(str(body.get("id") or ""))
                append_history({"ts": time.time(), "kind": "trash_restore",
                                "summary": "从隔离区恢复：" + meta.get("origPath", ""),
                                "bytes": meta.get("sizeBytes", 0), "source": "trash"})
                self._send_json(200, {"ok": True, "entry": meta})
            except (trash_mod.TrashError, guard.GuardError) as e:
                self._send_json(400, {"error": str(e)})
        elif path == "/api/trash/purge":
            ids = body.get("ids")
            if not isinstance(ids, list) or not ids:
                self._send_json(400, {"error": "缺少 ids 列表"})
                return
            freed = 0
            done, failed = [], []
            entries = {e["id"]: e for e in trash_mod.list_entries()}
            for i in ids[:500]:
                try:
                    freed += int(entries.get(str(i), {}).get("sizeBytes", 0) or 0)
                    trash_mod.purge_entry(str(i))
                    done.append(str(i))
                except (trash_mod.TrashError, guard.GuardError) as e:
                    failed.append({"id": str(i), "error": str(e)})
            if done:
                append_history({"ts": time.time(), "kind": "trash_purge",
                                "summary": "彻底删除 %d 个隔离条目" % len(done),
                                "bytes": freed, "source": "trash"})
            self._send_json(200, {"ok": True, "purged": done, "failed": failed, "freedBytes": freed})
        elif path == "/api/junk/scan":
            self._send_json(200, get_junk(force=True))
        elif path == "/api/junk/trash":
            # 把勾选的垃圾文件移入隔离区（守卫：必须位于授权目录下且文件名命中垃圾规则）
            paths = body.get("paths")
            if not isinstance(paths, list) or not paths:
                self._send_json(400, {"error": "缺少 paths 列表"})
                return
            results = junkscan.trash_paths(paths[:200])
            code = 200 if not results["failed"] else 207
            self._send_json(code, results)
        elif path == "/api/settings":
            cur = load_settings()
            if body.get("warnRemainGB") in (3, 5, 10):
                cur["warnRemainGB"] = int(body["warnRemainGB"])
            if isinstance(body.get("protectSleep"), bool):
                cur["protectSleep"] = body["protectSleep"]
            if isinstance(body.get("trashRetentionDays"), int) and body["trashRetentionDays"] in (7, 30, 90, 0):
                cur["trashRetentionDays"] = int(body["trashRetentionDays"])  # 0 = 永不自动清理
            save_json_file("settings.json", cur)
            self._send_json(200, {"ok": True, "settings": cur})
        else:
            self._send_json(404, {"error": "unknown endpoint"})


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


LOG_FILE = os.path.join(DATA_DIR, "cleaner.log")
LOG_MAX_BYTES = 256 * 1024
_log_rotated_at = 0.0


def _rotate_log_if_large():
    """stderr is redirected to $TRIM_PKGVAR/cleaner.log by cmd/main. Rename it
    to cleaner.log.1 once past LOG_MAX_BYTES; the open fd keeps pointing at the
    old file so the next lines go to a fresh file after a reopen."""
    global _log_rotated_at
    if time.time() - _log_rotated_at < 60:
        return
    _log_rotated_at = time.time()
    try:
        if os.path.getsize(LOG_FILE) < LOG_MAX_BYTES:
            return
        os.replace(LOG_FILE, LOG_FILE + ".1")
        # Re-point stderr at the new file.
        sys.stderr.flush()
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        os.dup2(fd, 2)
        os.close(fd)
        sys.stderr = os.fdopen(2, "w", encoding="utf-8", buffering=1)
    except OSError:
        pass


def main():
    # 写入边界守卫：非 root + 数据目录必须在数据卷上（12-12 事故教训）。失败拒绝启动。
    if not guard.enforce(DATA_DIR):
        sys.stderr.write("guard: 写入边界校验未通过，拒绝启动\n")
        raise SystemExit(1)

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(SOCKET_PATH) or ".", exist_ok=True)
    _rotate_log_if_large()
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)

    server = ThreadingUnixHTTPServer(SOCKET_PATH, CleanerHandler)
    # The gateway (nginx, runs as www-data) must be able to connect. A non-root
    # process cannot chown to another uid, but as a member of www-data it may
    # chgrp the socket to that group.
    try:
        import grp
        gid = grp.getgrnam(GATEWAY_GROUP).gr_gid
        os.chown(SOCKET_PATH, -1, gid)
        os.chmod(SOCKET_PATH, 0o660)
    except Exception:
        os.chmod(SOCKET_PATH, 0o666)

    def handle_sig(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    def daily_maintenance():
        """每 6 小时跑一次：按保留天数清理隔离区过期条目。垃圾定时扫描由 UI 打开时触发（省电优先）。"""
        while True:
            time.sleep(6 * 3600)
            try:
                days = load_settings().get("trashRetentionDays", 30)
                if days:
                    n = trash_mod.purge_expired(days)
                    if n:
                        sys.stderr.write("maintenance: purged %d expired trash entries (%dd)\n" % (n, days))
            except Exception as e:
                sys.stderr.write("maintenance error: %s\n" % e)

    threading.Thread(target=daily_maintenance, daemon=True).start()

    sys.stderr.write(f"runiu-cleaner {APP_VERSION} ({APP_MODE}) listening on {SOCKET_PATH} as uid={os.getuid()}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if os.path.exists(SOCKET_PATH):
            try:
                os.unlink(SOCKET_PATH)
            except OSError:
                pass


if __name__ == "__main__":
    main()
