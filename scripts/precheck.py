import ast, json, os, re, shutil, stat, subprocess, sys, tempfile
fails = []
os.chdir(sys.argv[1] if len(sys.argv) > 1 else "fpk")
def ck(cond, msg):
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond: fails.append(msg)

print("== [A] 审核项1：品牌词")
brand = []
for root, _, files in os.walk("."):
    for fn in files:
        p = os.path.join(root, fn)
        try: txt = open(p, "rb").read().decode("utf-8", "ignore")
        except Exception: continue
        if fn.endswith(".png"): continue
        for i, line in enumerate(txt.splitlines(), 1):
            if re.search(r"飞牛|飞牛OS", line): brand.append(f"{p}:{i}")
ck(not brand, f"包内无中文品牌词「飞牛」 {brand}")

m = dict(l.split("=", 1) for l in open("manifest", encoding="utf-8").read().splitlines() if "=" in l)
m = {k.strip(): v.strip() for k, v in m.items()}
# app/server.py and app/ui/index.html are checked for existence in [C] below;
# here a missing file must FAIL the check, not crash the checker with a traceback.
def _read(p: str) -> str:
    try:
        return open(p, encoding="utf-8").read()
    except OSError:
        return ""
server_version = (re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', _read("app/server.py"), re.M) or [None, "?"])[1]
ck(m["appname"] == "runiu-cleaner", f"appname = {m['appname']}")
ck(m["desktop_applaunchname"] == "runiu-cleaner.main", f"desktop_applaunchname = {m['desktop_applaunchname']}")
ck(m["display_name"] == "儒牛清理大师", f"display_name = {m['display_name']}")
# The store listing must not promise what the package cannot do. 1.1.3's desc
# said "安全空间清理" / "白名单安全清理"; the only thing this app deletes is
# Docker objects, and the fnOS permission model (user-level trim_acl) makes
# shared-directory cleaning impossible for a package-user app. These literals
# are the exact phrases that shipped and misled.
_desc = m.get("desc", "")
for _bad in ("安全空间清理", "白名单安全清理", "空间清理与透明账单"):
    ck(_bad not in _desc, f"desc 不含虚假承诺「{_bad}」")
# 1.2.0 起授权模型上线，诚实定位的措辞升级为「不清理未授权目录中的个人文件」
ck("Docker" in _desc and ("不清理个人文件" in _desc or "不清理未授权目录中的个人文件" in _desc),
   "desc 说明能清 Docker、不能清个人文件（诚实定位）：" + _desc[:80])
# Store-listing completeness: every third-party app on the box ships these; a
# package without them reads as a hobbyist build in the app center.
ck(bool(m.get("distributor")) and bool(m.get("distributor_url")),
   f"distributor = {m.get('distributor', '(缺)')} · {m.get('distributor_url', '(缺 url)')}")
# Icons must be the brand mark, not the fnpack placeholder (placeholder
# circles are ~1.2KB; scripts/make_icons.py writes 256x256 ≥2KB).
for _icon in ("ICON.PNG", "ICON_256.PNG"):      # cwd is fpk/ (chdir'd at top)
    try:
        _isz = os.path.getsize(_icon)
    except OSError:
        _isz = 0
    ck(_isz >= 2048, f"{_icon} = {_isz}B（品牌图标，非占位图）")
# Version must agree across the three places it is written: manifest (what
# app-center installs), server.py APP_VERSION (what /api/health reports) and
# the UI fallback (what 关于 shows before the first audit). A hard-coded
# expected version here would itself drift on every bump, so the manifest is
# the source of truth and the other two are checked against it.
ck(m["version"] == server_version, f"manifest version = server.py APP_VERSION ({m['version']} vs {server_version})")
_ui_html = _read("app/ui/index.html")
ck(f"|| '{m['version']}';" in _ui_html, f"index.html 版本回退值 = {m['version']}")
ck("飞牛" not in m["desc"], "desc 无品牌词")
ck("飞牛" not in m["changelog"], "changelog 无品牌词")
ck(m["maintainer_url"].endswith("/runiu-cleaner"), f"maintainer_url 指向新仓库名 {m['maintainer_url']}")

ui = json.load(open("app/ui/config", encoding="utf-8"))
ent = ui[".url"]["runiu-cleaner.main"]
ck(ent["title"] == "儒牛清理大师", f"入口 title = {ent['title']}")
ck(ent["gatewayPrefix"] == "/app/runiu-cleaner" and ent["url"] == "/app/runiu-cleaner/", f"入口 gatewayPrefix/url 与 appname 一致 {ent['gatewayPrefix']} {ent['url']}")
ck(ent.get("allUsers") is False, "入口 allUsers=false（仅管理员可见）")
ck(ent.get("control", {}).get("accessPerm") == "readonly", "control.accessPerm=readonly")
html = open("app/ui/index.html", encoding="utf-8").read()
ck(re.search(r"<title>\s*儒牛清理大师\s*</title>", html), "<title> = 儒牛清理大师")
ck("飞牛" not in html, "index.html 无品牌词")
ck("fnOS Cleaner" not in html, "index.html 无 'fnOS Cleaner' 署名")
ck("fnos-cleaner" not in html, "index.html 无旧包标识 fnos-cleaner")
ck("'X-Requested-With': 'runiu-cleaner'" in html, "UI CSRF 头与新包标识一致")
ck("V1.0.2" not in html and "'1.0.2'" not in html, "index.html 无旧版本号 1.0.2")

print("== [B] 审核项2：非 root 运行")
pv = json.load(open("config/privilege", encoding="utf-8"))
ck(pv["defaults"]["run-as"] in ("package", "user"), f"privilege run-as = {pv['defaults']['run-as']}（非 root；user = 以打开应用的登录用户运行，见 #29）")
ck("root" not in json.dumps(pv), "privilege 不含 root")
ck(pv.get("username") == "runiu-cleaner" and pv.get("groupname") == "runiu-cleaner", "username/groupname = runiu-cleaner")
jg = pv.get("join-groups", [])
ck(set(jg) == {"docker", "www-data"}, f"join-groups = {jg}（真机已确认两组均存在；journal 在 tmpfs 且无清理路径，已移除 systemd-journal）")

src = open("app/server.py", encoding="utf-8").read()
for bad, why in [
    ("JOURNAL_DROPIN", "不再写 /etc/systemd/journald.conf.d"),
    ("apply_journal_dropin", "不再 restart systemd-journald"),
    ("systemctl", "不调用 systemctl"),
    ("apt-get", "不执行 apt-get clean"),
    ("safe_clean_dir_files", "不再遍历删 /var/log 文件"),
    ("appcenter-downloads", "不再触碰应用中心下载目录"),
    ("pkg-cache", "安装包缓存项已移除"),
    ("journalMaxMB", "journald 上限设置已移除"),
    ("sys-log", "journal 不再作为磁盘清理项（在 tmpfs 上，非 root 也无法 vacuum）"),
    ("setuid", "不提权"), ("os.seteuid", "不切 uid"), ("subprocess.*sudo", "不 sudo"),
]:
    ck(bad not in src, f"server.py 不含 {bad}（{why}）")
ck("os.chown(SOCKET_PATH, 0" not in src, "不 chown 给 root")
ck('os.chown(SOCKET_PATH, -1, gid)' in src, "socket 仅 chgrp 给网关组（不改 uid）")
ck("X-Trim-Isadmin" in src, "写操作有管理员校验")
ck('X-Requested-With") != "runiu-cleaner"' in src, "写操作有自定义头校验（CSRF 防护）")
ck("fnos-cleaner" not in src, "server.py 无旧包标识 fnos-cleaner")
ck('"id": "sys-log"' not in src, "journal 不再作为磁盘清理项")
ck('"reason": "noperm"' in src, "docker 无权限时给出明确原因")
ck("breakdownPartial" in src, "du 非 root 部分结果时标记 breakdownPartial")
ck('run_cmd(["lsof", "+L1"' not in src or src.index('run_cmd(["lsof", "+L1"') > src.index("if os.getuid() == 0:"), "lsof +L1 仅在 root 分支调用（非 root 不作为清理路径）")
ck("\"available\": False" in src and "noperm" in src, "root-only 功能标记为 available=False 并给出 noperm 原因")
ck(src.count("os.unlink(") == 2 and all("SOCKET_PATH" in l for l in src.splitlines() if "os.unlink(" in l), "os.unlink 仅用于自身 socket")

for f in os.listdir("cmd"):
    t = open(f"cmd/{f}", encoding="utf-8").read()
    ck("/etc/" not in t and "systemctl" not in t, f"cmd/{f} 不动 /etc、不调 systemctl")
    ck(not re.search(r"\bsu\b|\bsudo\b|setpriv|runuser|chmod u\+s", t), f"cmd/{f} 不提权/不切用户")
main = open("cmd/main", encoding="utf-8").read()
ck("/usr/bin/python3" in main, "cmd/main 以 python3 启动服务（不自行提权）")
ck('GATEWAY_PREFIX="/app/runiu-cleaner"' in main, "cmd/main GATEWAY_PREFIX 与 appname 一致")

print("== [C] 打包规范性（10238/10900 预防）")
bad_perm = []
for root, dirs, files in os.walk("."):
    for d in dirs:
        p = os.path.join(root, d)
        if stat.S_IMODE(os.stat(p).st_mode) != 0o755: bad_perm.append(f"{p} dir={oct(stat.S_IMODE(os.stat(p).st_mode))}")
    for fn in files:
        p = os.path.join(root, fn)
        if stat.S_IMODE(os.stat(p).st_mode) != 0o644: bad_perm.append(f"{p} {oct(stat.S_IMODE(os.stat(p).st_mode))}")
ck(not bad_perm, f"文件全部 644 / 目录全部 755 {bad_perm}")
ck(not os.path.exists("app/__pycache__"), "无 __pycache__")
for req in ["manifest", "config/privilege", "config/resource", "cmd/main", "cmd/install_init", "cmd/install_callback", "cmd/uninstall_init", "cmd/uninstall_callback", "cmd/upgrade_init", "cmd/upgrade_callback", "app/server.py", "app/ui/config", "app/ui/index.html", "ICON.PNG", "ICON_256.PNG"]:
    ck(os.path.isfile(req), f"存在 {req}")
try:
    ast.parse(open("app/server.py", encoding="utf-8").read()); ok = True
except SyntaxError as e:
    ok = False; print("   ", e)
ck(ok, "server.py 语法正确（ast 解析，不产生 .pyc）")

print("== [D] UI 内联脚本语法（node --check）")
# A SyntaxError anywhere in the inline <script> kills the whole block: the
# browser runs none of it, so the static "正在读取本机真实存储数据..." screen
# never gets replaced and the app looks hung forever. 1.1.1 shipped exactly
# that (a leftover ` : '...'` branch from the ext4 detailReason edit) and
# nothing caught it because every check until now was API-level, never a
# browser or a parser. node --check is the cheapest gate that would have.
_js = re.search(r"<script>(.*?)</script>", html, re.S)
_node = shutil.which("node") or shutil.which("nodejs")
if not _js:
    ck(False, "index.html 含内联 <script> 块")
elif not _node:
    print("  SKIP  未找到 node/nodejs，跳过 UI 脚本语法检查（不要在发布前跳过）")
else:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as _f:
        _f.write(_js.group(1)); _tmp = _f.name
    try:
        _r = subprocess.run([_node, "--check", _tmp], capture_output=True, text=True)
    finally:
        os.unlink(_tmp)
    ck(_r.returncode == 0, "index.html 内联脚本语法正确" + ("" if _r.returncode == 0 else f"\n      {_r.stderr.strip()[:400]}"))

print("== [E] UI 渲染门禁（tests/render_gate.mjs，真载荷跑 loadAudit/render）")
# Syntax alone is not enough: render() throwing on a missing field, or a
# mis-prefixed fetch under /app/<name>/, leaves the SAME stuck loading screen.
# The gate evaluates the inline script in a vm with a DOM stub, feeds it a real
# /api/audit payload and asserts the loading text is gone and the views rendered.
if not _node:
    print("  SKIP  无 node，跳过渲染门禁")
else:
    # cwd is the fpk/ dir (chdir'd at the top); tests/ lives one level up.
    _root = os.path.abspath(os.path.join(os.getcwd(), ".."))
    _gate = os.path.join(_root, "tests", "render_gate.mjs")
    _fix = os.path.join(_root, "tests", "fixtures", "audit-prod.json")
    if not (os.path.exists(_gate) and os.path.exists(_fix)):
        ck(False, "渲染门禁脚本/fixture 缺失：" + _gate)
    else:
        _r = subprocess.run([_node, _gate, _fix], capture_output=True, text=True, cwd=_root)
        _fails = [l for l in _r.stdout.splitlines() if l.startswith("  ✗")]
        _detail = ("\n      " + "\n      ".join(_fails)) if _fails else (_r.stderr.strip()[:400] if _r.returncode else "")
        ck(_r.returncode == 0, "渲染门禁通过（加载屏消失、无运行时错误、网关前缀正确、卷逐个勾选）" + _detail)

print("\n" + ("ALL PASS — 可打包" if not fails else f"{len(fails)} FAIL:\n  " + "\n  ".join(fails)))
sys.exit(1 if fails else 0)
