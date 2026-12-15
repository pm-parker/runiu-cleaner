#!/usr/bin/env python3
"""儒牛清理大师 · 跨系统垃圾文件扫描（fnOS 开放 API 路径）。

范围 = 用户在系统「文件管理 → 授权应用访问」里授权的目录
      + 管理员「共享授权设置」授权的目录（由 fnOS rpcbroker 代为读取，
        本应用不需要、也拿不到任何文件系统直读权限）。

垃圾判定（只识别、不删除——删除 = 移入隔离区，由用户逐项确认）：
  Windows 系统残留:  Thumbs.db / desktop.ini / Desktop.ini
  macOS 系统残留:    .DS_Store / ._*
  临时/编辑器残留:   *~ / *.tmp / *.swp / *.swo / .~lock.* (# LibreOffice)
规则全部文件名精确匹配或后缀匹配，绝不碰目录、绝不做内容判断。
"""
import os
import re

import fnos_api
import guard
import trash as trash_mod

IGNORE_DIR_NAMES = {".git", "node_modules", ".venv", "__pycache__", "#recycle", "@Recycle", ".Trash-1000"}
MAX_DEPTH = 8
MAX_FILES = 20000          # 扫描文件名总数上限（防巨目录拖死）
MAX_LIST = 2000            # 结果清单上限（UI 渲染上限，超出截断计数）

# (kind, 描述) —— 文件名规则
_RULES = [
    ("windows", "Thumbs.db"),
    ("windows", "desktop.ini"),
    ("windows", "Desktop.ini"),
    ("macos", ".DS_Store"),
    ("tmp", "~"),                       # *~ 后缀
    ("tmp", ".tmp"),                    # *.tmp 后缀
    ("tmp", ".swp"),                    # vim
    ("tmp", ".swo"),
    ("lock", ".~lock."),                # LibreOffice 锁文件（前缀）
]
_TMP_SUFFIX_RE = re.compile(r"\.(tmp|swp|swo|temp)$|~$")


def _classify(name):
    if name in ("Thumbs.db", "desktop.ini", "Desktop.ini"):
        return "windows"
    if name == ".DS_Store" or name.startswith("._"):
        return "macos"
    if name.startswith(".~lock."):
        return "lock"
    if _TMP_SUFFIX_RE.search(name):
        return "tmp"
    return None


def accessible_roots():
    """[(path, source)] source ∈ user/shared；API 不可用时返回 []。"""
    roots = []
    if not fnos_api.available():
        return roots
    for p in fnos_api.user_folders(_runtime_uid()):
        roots.append((p, "user"))
    for p in fnos_api.shared_folders():
        roots.append((p, "shared"))
    return roots


def _runtime_uid():
    return os.environ.get("TRIM_RUN_UID") or str(os.getuid())


def semantic(path_map):
    return fnos_api.semantic_paths(list(path_map)) if path_map else {}


def scan(roots=None):
    """遍历授权目录找垃圾文件。返回 dict：
    {available, roots:[{path,source,semanticPath}], items:[...], totalBytes,
     truncated, scannedFiles, byKind:{kind:{count,bytes}}}
    roots 为空时自动取授权目录。"""
    if roots is None:
        roots = accessible_roots()
    if not roots:
        return {"available": fnos_api.available(), "roots": [], "items": [],
                "totalBytes": 0, "truncated": False, "scannedFiles": 0, "byKind": {}}

    roots_meta = []
    sem = semantic({p for p, _ in roots})
    for p, src in roots:
        roots_meta.append({"path": p, "source": src, "semanticPath": sem.get(p, p)})

    items = []
    scanned = 0
    truncated = False
    by_kind = {}

    for root_path, _src in roots:
        root_real = os.path.realpath(root_path)
        base_depth = root_real.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root_real):
            if truncated:
                break
            depth = dirpath.rstrip("/").count("/") - base_depth
            if depth >= MAX_DEPTH:
                dirnames[:] = []
            dirnames[:] = [d for d in sorted(dirnames) if d not in IGNORE_DIR_NAMES and not d.startswith(".")]
            for name in sorted(filenames):
                scanned += 1
                if scanned > MAX_FILES or len(items) >= MAX_LIST:
                    truncated = True
                    break
                kind = _classify(name)
                if not kind:
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full, follow_symlinks=False)
                    size = st.st_size
                except OSError:
                    size = 0
                items.append({"path": full, "name": name, "kind": kind,
                              "sizeBytes": size, "root": root_path,
                              "displayPath": sem.get(root_path, root_path) + full[len(root_real):]})
                k = by_kind.setdefault(kind, {"count": 0, "bytes": 0})
                k["count"] += 1
                k["bytes"] += size
            if truncated:
                break

    items.sort(key=lambda it: -it["sizeBytes"])
    return {"available": True, "roots": roots_meta, "items": items,
            "totalBytes": sum(i["sizeBytes"] for i in items),
            "truncated": truncated, "scannedFiles": scanned, "byKind": by_kind}


def trash_paths(paths):
    """把勾选的垃圾文件移入隔离区。三重校验，任一不过即拒：
    1. 路径必须位于本次扫描的授权根目录之下（防越权：不能借本接口删任意文件）；
    2. 文件名必须命中垃圾规则（防误删：只收垃圾，不收个人文件）；
    3. trash_mod 内部再校验原文件存在且可移动。
    返回 {moved:[{path,id,sizeBytes}], failed:[{path,error}], freedBytes}。
    """
    current = _junk_scan_cache_get()
    roots = [os.path.realpath(r["path"]) for r in ((current or {}).get("roots") or [])]
    moved, failed = [], []
    freed = 0
    for p in paths:
        if not isinstance(p, str) or not p:
            failed.append({"path": str(p), "error": "非法路径"})
            continue
        real = os.path.realpath(p)
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            failed.append({"path": p, "error": "不在已授权的扫描范围内，拒绝删除"})
            continue
        if not _classify(os.path.basename(real)):
            failed.append({"path": p, "error": "不是可识别的垃圾文件，拒绝删除"})
            continue
        try:
            meta = trash_mod.trash_file(real, from_scan=True)
            moved.append({"path": real, "id": meta["id"], "sizeBytes": meta.get("sizeBytes", 0)})
            freed += int(meta.get("sizeBytes", 0) or 0)
        except (trash_mod.TrashError, guard.GuardError) as e:
            failed.append({"path": p, "error": str(e)})
    return {"moved": moved, "failed": failed, "freedBytes": freed}


def _junk_scan_cache_get():
    """取 server 侧缓存。server.py 以 `python3 server.py` 启动时是 __main__，
    以 import server 方式加载时才叫 server —— 两个名字都要查。"""
    import sys
    for name in ("__main__", "server"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "_junk_cache"):
            return getattr(mod, "_junk_cache")
    return None
