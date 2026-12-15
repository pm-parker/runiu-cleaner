#!/usr/bin/env python3
"""儒牛清理大师 · 写入边界守卫。

规则（继承 runiu-security 12-12 事故教训）：应用只能写 $TRIM_PKGVAR
（系统给每个应用的持久目录，在数据卷上）。启动时校验；任何落点命中
系统盘路径 → 拒绝启动并给出可读原因。

运行期部分：所有「删除」操作必须先过 assert_deletable()——
只允许删除两处：
  1. Docker API 自身管理的对象（不经文件系统，天然隔离）；
  2. 本应用隔离区目录（trash）内的文件——用户主动删进来的。
凡是要直接 unlink 文件系统的其它任何路径，一律拒绝。
"""
import os
import re
import sys

# 绝对不允许写入的前缀（系统盘 + 系统配置 + 第三方安装位置）
FORBIDDEN_PREFIXES = (
    "/tmp", "/var/tmp", "/dev/shm", "/run",
    "/etc", "/opt", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/root", "/proc", "/sys",
    "/var/lib", "/var/log", "/var/cache", "/var/run",
    "/home", "/srv",
)


def _norm(p):
    p = os.path.realpath(p)
    return p if p.endswith("/") else p + "/"


def check_writable_root(root):
    """校验数据目录是否落在允许的位置。返回 (ok, reason)。"""
    if not root:
        return False, "数据目录未设置（应使用 $TRIM_PKGVAR）"
    real = _norm(root)
    for pre in FORBIDDEN_PREFIXES:
        if real.startswith(pre + "/"):
            return False, f"数据目录 {root} 位于系统路径 {pre}（历史事故根因），拒绝启动。请通过系统应用中心启动本应用。"
    if not re.match(r"^/vol\d+/", real) and not real.startswith("/vol"):
        return False, f"数据目录 {root} 不在数据卷 /vol* 上，拒绝启动"
    return True, ""


def check_not_root():
    """按系统开发者规范：Web/后台进程不得以 root 运行。返回 (ok, reason)。"""
    if os.geteuid() == 0:
        return False, "本应用必须以包用户运行（privilege run-as=package），检测到 euid=0，拒绝启动"
    return True, ""


def dev_mode():
    """本地冒烟测试开关：仅当 CLEANER_DEV=1 且不在真机（无 /usr/trim）时生效，生产环境永远 False。"""
    return os.environ.get("CLEANER_DEV") == "1" and not os.path.exists("/usr/trim")


def enforce(data_dir, extra_paths=()):
    """启动期一键校验：非 root + 数据目录在数据卷。失败返回 False 并打印原因到 stderr；dev 模式放行。"""
    problems = []
    ok, why = check_not_root()
    if not ok:
        problems.append(why)
    ok, why = check_writable_root(data_dir)
    if not ok:
        problems.append(why)
    for p in extra_paths:
        ok, why = check_writable_root(p)
        if not ok:
            problems.append("extra: " + why)
    if problems and dev_mode():
        print("guard: [DEV] 跳过校验：" + " | ".join(problems), file=sys.stderr)
        return True
    if problems:
        for p in problems:
            print("guard: " + p, file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------- 运行期删除守卫

def trash_root(data_dir=None):
    """隔离区根目录：$TRIM_PKGVAR/trash（数据卷上，启动时已被 enforce 校验）。"""
    base = data_dir or DATA_DIR_OR_FALLBACK()
    return os.path.join(base, "trash")


def DATA_DIR_OR_FALLBACK():
    return os.environ.get("CLEANER_DATA_DIR", "/tmp/runiu-cleaner-var")


def assert_deletable(path, data_dir=None):
    """运行期删除守卫：只允许删隔离区内的路径。非法 → 抛 GuardError。

    Docker 对象（镜像/容器/卷/网络/构建缓存）不经过本函数——它们走 Docker API，
    由 Docker 自己按对象 ID 定位，没有文件系统路径可被误删。
    """
    root = _norm(trash_root(data_dir))
    real = _norm(path)
    if not real.startswith(root):
        raise GuardError(
            "拒绝删除：%s 不在本应用隔离区内（%s）。文件系统删除仅允许隔离区路径；"
            "共享目录与个人文件请使用系统文件管理。" % (path, root.rstrip('/')))
    if real == root:
        raise GuardError("拒绝删除隔离区根目录本身")


class GuardError(Exception):
    pass
