#!/usr/bin/env python3
"""儒牛清理大师 · 隔离区（回收站）后端。

模型（对齐 runiu-security quarantine）：
  $TRIM_PKGVAR/trash/<id>/          每次删除一个条目目录
     payload                        原文件内容
     meta.json                      {origPath, deletedAt, sizeBytes, fromScan}
整个目录只属于本应用的包用户，系统其它组件不触碰。

守卫红线：离开隔离区的所有文件系统删除都先过 guard.assert_deletable；
隔离区本身在数据卷上，启动时 guard.enforce 已确保非系统盘。
"""
import json
import os
import re
import shutil
import time
import uuid

import guard

_ENTRY_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_ORIG_ALLOW_RE = re.compile(r"^/vol\d+/")


class TrashError(Exception):
    pass


def _trash_root():
    return guard.trash_root()


def _meta_dir(entry_id):
    if not _ENTRY_ID_RE.match(entry_id or ""):
        raise TrashError("非法条目 ID")
    d = os.path.join(_trash_root(), entry_id)
    if not os.path.isdir(d):
        raise TrashError("条目不存在：" + entry_id)
    return d


def _ensure_root():
    root = _trash_root()
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as e:
        raise TrashError("隔离区目录创建失败：%s" % e)
    return root


def _safe_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def trash_file(path, from_scan=False):
    """把一个文件移入隔离区。返回条目 dict。原文件必须可移走（同目录写权限由 OSError 兜底）。"""
    real = os.path.realpath(path)
    if not os.path.isfile(real) and not os.path.islink(real):
        raise TrashError("只支持移动单个普通文件：" + path)
    root = _ensure_root()
    entry_id = uuid.uuid4().hex[:12]
    entry_dir = os.path.join(root, entry_id)
    payload = os.path.join(entry_dir, "payload")
    try:
        os.makedirs(entry_dir)
        shutil.move(real, payload)
    except OSError as e:
        shutil.rmtree(entry_dir, ignore_errors=True)
        raise TrashError("无法移动原文件（权限不足？）：%s" % e)
    meta = {
        "origPath": real,
        "deletedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "deletedAtTs": int(time.time()),
        "sizeBytes": _safe_size(payload),
        "fromScan": bool(from_scan),
    }
    try:
        with open(os.path.join(entry_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except OSError as e:
        # payload 已移入但元数据写失败：回滚，把文件放回原位
        try:
            shutil.move(payload, real)
        except OSError:
            pass
        shutil.rmtree(entry_dir, ignore_errors=True)
        raise TrashError("隔离条目元数据写入失败：%s" % e)
    meta["id"] = entry_id
    return meta


def list_entries():
    """[{id, origPath, deletedAt, sizeBytes, fromScan}]，按时间倒序。"""
    root = _trash_root()
    out = []
    if not os.path.isdir(root):
        return out
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        if not _ENTRY_ID_RE.match(name):
            continue
        mp = os.path.join(root, name, "meta.json")
        try:
            with open(mp, encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        m["id"] = name
        m["sizeBytes"] = _safe_size(os.path.join(root, name, "payload"))
        out.append(m)
    out.sort(key=lambda m: int(m.get("deletedAtTs", 0) or 0), reverse=True)
    return out


def total_bytes():
    return sum(int(e.get("sizeBytes", 0) or 0) for e in list_entries())


def restore_entry(entry_id):
    """恢复到原位置；原位置已被占用/不可写时报错不覆盖。"""
    d = _meta_dir(entry_id)
    meta_p = os.path.join(d, "meta.json")
    payload = os.path.join(d, "payload")
    try:
        with open(meta_p, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        raise TrashError("条目元数据缺失或损坏")
    orig = meta.get("origPath") or ""
    # 真机上原路径必须仍在数据卷上（隔离区只收 /vol* 文件）；dev 冒烟测试例外
    if not guard.dev_mode() and not _ORIG_ALLOW_RE.match(orig):
        raise TrashError("原路径不在数据卷上，拒绝恢复：" + orig)
    parent = os.path.dirname(orig)
    if not os.path.isdir(parent):
        raise TrashError("原目录已不存在：" + parent)
    if os.path.exists(orig):
        raise TrashError("原位置已有同名文件，未覆盖：" + orig)
    try:
        shutil.move(payload, orig)
    except OSError as e:
        raise TrashError("恢复失败（原目录无写权限？）：%s" % e)
    try:
        shutil.rmtree(d)
    except OSError:
        pass  # 条目已恢复成功；残留目录不影响正确性，下次 purge_expired 会清
    return meta


def purge_entry(entry_id):
    """彻底删除一个隔离条目（守卫：路径必须位于隔离区内，防遍历）。"""
    d = _meta_dir(entry_id)
    guard.assert_deletable(d)  # 越界/遍历攻击在此被拒
    try:
        shutil.rmtree(d)
    except OSError as e:
        raise TrashError("彻底删除失败：%s" % e)


def purge_expired(days):
    """清理超过 N 天的条目；返回删除数。"""
    cutoff = time.time() - int(days) * 86400
    n = 0
    for e in list_entries():
        if int(e.get("deletedAtTs", 0) or 0) < cutoff:
            try:
                purge_entry(e["id"])
                n += 1
            except (TrashError, guard.GuardError):
                continue
    return n
