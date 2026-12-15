# 1.2.0 发布验证（2026-12-15）

## 新功能
- **垃圾文件**：扫描「授权目录」里的 Windows/macOS 残留（Thumbs.db/.DS_Store/desktop.ini/._*）与临时文件（*~/*.tmp/*.swp/.~lock.*），逐个勾选
- **隔离区**：删除先进隔离区（可恢复），确认后彻底删除；保留 7/30/90 天或永不（设置 trashRetentionDays，默认 30）；6 小时一次过期清理
- **写入边界守卫 guard.py**：启动期强制非 root + 数据目录在 /vol*；运行期文件系统删除仅限隔离区

## 技术要点（真机验证结论）
- fnOS 开放 API：config/resource 声明 api-scope → 安装时注入 TRIM_API_TOKEN + 加入 TrimApiUsers 组（生产 GID 936 / 测试 992）
- rpcbroker 白名单只有 Get/Check/CheckUserACL/Del/ConvertPath —— **应用无法自助授权**（200005 Not Found），授权必须用户在 UI 完成
- 授权数据在 appcenter 库 `app_user_authorization_path`（app_id/uid/path/perm 位掩码）；管理员 UI 的 POST /v2/config/app/authorization-path 从 5667 管理会话调用恒 10030
- **Trim-ACL 与 POSIX 权限是两回事**：trimacl 加 ACE 不改 mode 位，POSIX rename 仍按 mode 拒绝；但 fnOS 文件管理/Samba 走 trimacl 判定所以 UI 里显示可删。包用户直删需要目录 mode 给 w+x（或所有权）
- E2E 全链路真机通过：扫描识别 4 类垃圾 → 三重校验拒越权(/etc/passwd)与非垃圾(.fpk) → 移入 → 恢复 → 再移入 → 彻底删除 → 历史记录
- junkscan 缓存坑：server.py 以 `python3 server.py` 跑是 `__main__`，`import server` 拿到的是第二份模块（缓存永远 None）→ `_junk_scan_cache_get()` 按 `__main__`→`server` 双名查

## 部署
- 测试机 trim-91f5：1.2.0 升级部署 ×3（final 84595B）
- 生产 fnos-heiyu：1.2.0 升级成功（uid 916，TrimApiUsers 936），/api/junk 诚实降级、/api/trash 空
- deploy-fnos.sh prod 确认改读 fd3（fnos-ssh/ssh 会吞管道 stdin）
- 提交 3cb847e + cf6cb73 推 GitHub+Gitea

## UI/门禁
- 新增隔离区/垃圾文件两页，switchNav 统一带数据加载；render() 全部走 DOMParser 惰性渲染（render_gate DOM stub 同步升级 replaceChildren/outerHTML）
- 门禁第 15 节 11 断言（无全选、逐个勾选、未授权诚实降级、删除必走隔离区 API）；precheck desc 规则升级为「不清理未授权目录中的个人文件」
