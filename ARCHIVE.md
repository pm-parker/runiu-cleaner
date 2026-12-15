# 儒牛清理大师（runiu-cleaner）

fnOS（飞牛OS）存储空间清理应用。fpk 独立包，**非 root 运行**：只读审计 + Docker API 清理，绝不碰用户文件。

- **GitHub 为主仓库**（代码托管与版本维护唯一权威源）：`https://github.com/pm-parker/runiu-cleaner`
- Gitea（懒猫自建）仅作镜像备份，不作为开发依据。

## 版本史（里程碑）

| Tag | 版本 | 主题 |
|---|---|---|
| v1.0.0 | 1.0.0 | 首版：飞牛空间清理（root 运行、品牌名「飞牛清理」） |
| v1.0.1 | 1.0.1 | 审核整改前基线 |
| v1.0.2 | 1.0.2 | 审核整改：去品牌词 + 去 root 运行 |
| v1.1.0 | 1.1.0 | 非 root 诚实化大改：删 ghost-files/journalMaxMB 死功能；系统盘分目录统计修正；Docker dangling volumes 可选清理 |
| v1.1.1 | 1.1.1 | ext4 卷「无法按目录细分」说明；修 UI 语法错误 |
| v1.1.2 | 1.1.2 | 未挂载 Docker 卷逐个勾选确认 |
| v1.1.3 | 1.1.3 | 「测不到 ≠ 0」三态渲染（无法测量/不支持/0） |
| v1.1.4 | 1.1.4 | Docker 清理深化：已停止容器、未用网络；定位诚实化（不碰个人文件） |
| v1.1.5 | 1.1.5 | 树图按真实体积排布；清理进度态；数据新鲜度标注；删休眠盘开关 |
| v1.1.6 | 1.1.6 | 首屏降噪（标题/按钮/终端风改普通文案） |
| v1.1.7 | 1.1.7 | 树图 flex 比例 bug 修复 |
| v1.1.8 | 1.1.8 | 侧栏去自绘品牌块；主题开关进设置；修抽屉抖动（off-screen focus） |
| v1.1.9 | 1.1.9 | 用户语言清理：全站去开发者黑话（statvfs/句柄/白名单/docker组等），无权限处改为「结果+动作」表述 |

详细 changelog 见 `fpk/manifest` 的 `changelog` 字段（应用中心「更新日志」直接展示）。

## 架构速览

```
fpk/
├── manifest            # 版本号 + changelog（应用中心展示源）
├── app/
│   ├── server.py       # 唯一后端：只读审计 + Docker API（/var/run/docker.sock 只读挂载）+ 清理执行
│   └── ui/index.html   # 单文件前端（内联 CSS/JS），无构建步骤
└── icon.png
scripts/
├── build.sh            # 打 fpk
├── verify-fpk.py       # 包结构校验
├── render_gate.mjs     # 渲染门禁（tests/render_gate.mjs）：真实 DOM 渲染 + 14 节断言（114 项）
├── fnos_appctl.py      # 远程安装/卸载/状态（经 fnos-rpc-tunnel.sh）
├── fnos-rpc-tunnel.sh  # SSH 隧道到目标 fnOS
└── deploy-fnos.sh      # 部署脚本（FNOS_TARGET=fnos-testbox 切测试机，默认生产 NAS）
tests/render_gate.mjs   # 同 scripts（历史路径）
```

## 开发流程（每次改动必经）

1. 改代码（`fpk/app/server.py` + `fpk/app/ui/index.html`）
2. `node tests/render_gate.mjs` —— 必须 PASS（含品牌词禁令、机制词禁令、数学断言、无障碍、焦点管理）
3. `scripts/build.sh` 打包，版本号三处一致（manifest / server.py APP_VERSION / index.html 回退值）
4. `FNOS_TARGET=fnos-testbox scripts/fnos_appctl.py install <fpk>` 测试机验证
5. commit + push GitHub（主仓库）；打 tag 里程碑
6. 生产 NAS 部署单独确认后才执行

## 硬约束（审核红线 + 设计原则）

- **不出现品牌词**：飞牛/fnOS/trim 等字样不得出现在用户可见文案（门禁第 1 节强制）
- **不说开发语言**：statvfs/qgroup/lsof/句柄/白名单/docker 组/@app 等机制词不得出现在用户可见文案（门禁第 14 节强制）；只说「结果 + 动作」
- **测不到 ≠ 0**：无权限/不支持时明确说「无法测量」，绝不显示成 0 B（门禁强制）
- **绝不自动删个人文件**：只清理 Docker 未使用对象、回收站引导、明确勾选确认的项
- **非 root**：不 sudo / 不提权 / 不读他人目录；无权限的功能诚实标注而不是隐藏

## 部署目标

| 目标 | 用途 | 切换 |
|---|---|---|
| 生产 NAS 192.168.11.147 | 用户实际使用 | 默认（不设 FNOS_TARGET） |
| 测试机 192.168.11.127 (trim-91f5) | 试验田，随便折腾 | `FNOS_TARGET=fnos-testbox` |

密码文件：`~/.config/fnos/admin.passwd`（生产）/ `~/.config/fnos/testbox.passwd`（测试机），均 0600。
