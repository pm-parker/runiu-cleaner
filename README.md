# 儒牛清理大师（Runiu Cleaner）

面向飞牛 NAS（fnOS）用户的原生 `.fpk` **Docker 瘦身与存储空间透视**工具，Mole 仪器级视觉设计，零外部依赖（飞牛 Debian 12 内置 Python 3.11 标准库，`platform = all` 通吃 x86 / ARM）。
**当前版本 V1.1.4** · 以独立包用户运行，不提权、不 sudo。

> **它不清理个人文件与共享目录。** 这不是未实现，是 fnOS 的权限模型：「可访问文件」授权是**用户级**的（xattr `system.trim_acl` 白名单只认用户），而 fpk 应用永远以独立包用户运行（`run-as: user` 在 fnOS 1.2.1010 上实测语义等于 `package`）。所以本应用能删的只有 Docker 对象，其余全部只读。对此的设计态度是：能清的清到极致，测不到的明说测不到。

## 核心特性

- **Docker 瘦身（唯一的删除能力）**：构建缓存 / 未用镜像 / 已停止容器 / 未用网络 / 未挂载数据卷，**全部逐个勾选、默认不选**。执行时服务端重新核对「客户端名单 ∩ 此刻仍符合条件」再删：已重新运行的容器、已被重新引用的卷会被跳过并在结果里说明。确认框列出的就是实际删除的，不是缓存里的旧数。
- **空间透视（只读）**：各盘容量账单 100% 闭合（已用 + 系统预留 + 可用 = 总容量），系统盘矩形树图与排行列表；分目录大小来自 `du`，非 root 下不可读的目录标记 `breakdownPartial`，不伪装成 0。
- **诚实的权限边界**：**测不到 ≠ 没有**。快照、回收站、分目录配额在无权限时明说「无法测量」并给原因，绝不显示成 `0 B` / 「不足 1 MB」；Docker 无权限时说明是本应用未加入 docker 组，**不是 Docker 故障**，不把用户支去重启。
  - journald 运行日志在 tmpfs（内存）上，不占磁盘，不作为清理项；
  - 已删未释放的幽灵文件：非 root 的 `lsof` 只能看到自身进程，标「需要 root，不可用」；
  - Btrfs 快照 / 配额：`btrfs qgroup show` 非 root 被拒；ext4 卷无快照概念，标「不适用」；
  - 首页明确提示：Docker 所在盘与系统盘不同时，「清理不会释放系统盘」。
- **安全边界**：
  - 走飞牛原生 `trim_nginx` + Unix Socket（`app.sock`），零独立 TCP 端口，仅管理员可见（`allUsers: false`）；
  - 写操作强制校验管理员头 + `X-Requested-With`（防 CSRF）+ 只接受 Docker 对象 ID，不接受任何路径；
  - 自动隔离 `/fs` 与 `/vol02` 远程网盘挂载；`/proc/mdstat` 阵列重建期间拒绝清理；
  - 删容器不带 `v=1`：停止容器的匿名卷可能是数据唯一副本，它会在下一次扫描中以「未挂载数据卷」出现，由用户单独决定。
- **发布门禁**：`precheck.py` 不只查语法 —— `tests/render_gate.mjs` 把内联脚本放进 node vm + DOM stub，用真载荷跑 `loadAudit()/render()`，断言加载屏消失、无运行时错误、网关前缀正确；盲载荷（无权限 / ext4）不得出现假 0，可测载荷不得出现「无法测量」。1.1.1 那个让页面永远停在加载屏的语法错误，就是这么被下一版拦住的。

## 权限模型

```json
// fpk/config/privilege
{
  "defaults": { "run-as": "package" },
  "username": "runiu-cleaner",
  "groupname": "runiu-cleaner",
  "join-groups": ["docker", "www-data"]
}
```

| 能力 | 实现方式 |
| --- | --- |
| Docker 审计 / 清理 | `docker` 组 → `/var/run/docker.sock` API |
| 网关反代 | `www-data` 组 → socket 文件 `chgrp` |
| 系统盘总量 / 已用 / 预留 | `os.statvfs('/')`（任何用户可读） |
| 系统盘分目录 | `du -x /`（可读部分；不可读标记 partial） |
| 存储空间 | `findmnt` + `statvfs` + 可读目录 `du` |
| 保护状态 | `/proc/mdstat`、`/var/lib/dpkg/lock-frontend` |

## 目录结构

```text
runiu-cleaner/
├── docs/PRD-V1.0-MVP.md        # 产品方案文档（历史设计记录，当前口径以本文为准）
├── demo/runiu-cleaner-demo.html # 可独立打开的交互原型
├── scripts/
│   ├── precheck.py             # 打包前合规自检（权限 / 品牌 / 禁用 API）
│   ├── build.sh                # 按真机踩坑规则打包（uid 0、644/755、无 __pycache__）
│   ├── verify-fpk.py           # 校验 fpk 内部结构与签名
│   └── deploy-fnos.sh          # 部署到 NAS 真机
└── fpk/                        # 原生 FPK 打包源码
    ├── manifest
    ├── ICON.PNG / ICON_256.PNG
    ├── config/                 # privilege (run-as: package) & resource
    ├── cmd/                    # main & 生命周期脚本（不提权、不动 /etc）
    └── app/
        ├── server.py           # 零依赖后端服务（只读审计 + Docker 对象清理）
        └── ui/                 # 飞牛网关入口配置与前端界面
```

## 构建与安装

```bash
# 合规自检（必须在仓库根目录运行，脚本自行 chdir 到 fpk/）
python3 scripts/precheck.py

# 本地打包（按真机踩坑规则：uid 0 / 644 / 无 pycache）
scripts/build.sh

# 校验产物
python3 scripts/verify-fpk.py dist/runiu-cleaner.fpk
```

在飞牛 NAS 应用中心点击「手动安装」上传 `dist/runiu-cleaner.fpk`，或通过 SSH 安装：

```bash
sudo appcenter-cli install-fpk runiu-cleaner.fpk -v 1
sudo appcenter-cli start runiu-cleaner
```

> **从旧版「空间清理」（包标识 `fnos-cleaner`，≤ V1.0.4）升级**：V1.1.0 起包标识改为 `runiu-cleaner`，飞牛会视为一个全新的应用。请先在应用中心**卸载旧版**，再安装本版；旧版只有日志与两项设置，无需要迁移的数据。
