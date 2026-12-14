# 儒牛清理大师（Runiu Cleaner）

面向飞牛 NAS（fnOS）用户的原生 `.fpk` 空间审计与安全清理工具，Mole 仪器级视觉设计，零外部依赖（飞牛 Debian 12 内置 Python 3.11 标准库，`platform = all` 通吃 x86 / ARM）。

**当前版本 V1.1.0** · 以独立包用户运行，不提权、不 sudo。

## 核心特性

- **智能清理**：环形系统盘容量仪 + 白名单安全清理项（Docker 构建缓存与悬空镜像、逐项确认的未用 Docker 镜像、逐项确认的悬空数据卷），清理后延迟 2 秒通过 `statvfs` 按盘回报真实释放量。
- **空间透视**：系统盘交互式矩形树图（Treemap）与排行列表切换，账面 100% 闭合（已用 + 系统预留 + 可用 = 总容量）；分项目录大小来自 `du`，非 root 下不可读的目录会被标记 `breakdownPartial`，不伪装成 0。
- **Docker 瘦身**：通过 Docker API（`join-groups: docker`，不直连 root 专属路径）精准扣除镜像共享层（`Size - SharedSize`），置顶预警内部写入异常偏大的运行中容器。
- **诚实的权限边界**：root-only 能力明确标为「不可用」并说明原因，绝不把「测不到」显示成「未发现」：
  - 系统旧日志：journald 运行日志在 tmpfs（内存）上，且非 root 无法 `journalctl --vacuum`，因此不作为磁盘清理项；
  - 已删未释放的幽灵文件：非 root 的 `lsof` 只能看到自身进程，UI 显示「需要 root，不可用」；
  - Btrfs 卷分目录配额：`btrfs qgroup show` 非 root 被拒，退回 `du` 可读目录；
  - 安装包缓存、`tune2fs`、`hdparm`：已移除，交给系统自身管理。
- **存储守卫与安全边界**：
  - 走飞牛原生 `trim_nginx` + Unix Socket（`app.sock`），零独立 TCP 端口，仅管理员可见（`allUsers: false`）；
  - 写操作强制校验管理员头 + `X-Requested-With`（防 CSRF）+ 白名单动作 ID（绝不接前端路径）+ `/proc/mdstat` 阵列重建锁与 `dpkg` 升级锁；
  - 自动隔离 `/fs` 与 `/vol02` 远程网盘挂载；Docker 清理仅走 API，不触碰数据卷（悬空卷需逐项勾选确认）。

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
        ├── server.py           # 零依赖后端服务（只读审计 + 白名单 Docker 清理）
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
