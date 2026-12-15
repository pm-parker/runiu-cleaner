"""fnOS 开放 API 客户端（应用目录授权）。

系统在启动应用包时注入 TRIM_API_SOCKET / TRIM_API_TOKEN，应用经 unix socket 调
/api/v1/trimapp 读取「用户授权给本应用的目录」。协议自 /vol1/@appcenter/cloud189 实机逆向确认：
    POST /api/v1/trimapp   Authorization: Bearer <TRIM_API_TOKEN>
    {"reqId": uuid, "req": "trim.file.xxx", "appName": "<appid>", "data": {...}}
    → {"code": 0, "msg": "ok", "data": {...}}   code != 0 即失败
需要在 config/resource 声明 api-scope（trim.file.userAccess / sharedAccess / path）才会放行。
"""
import json
import os
import socket
import uuid

APP_NAME = "runiu-cleaner"
SOCKET = os.environ.get("TRIM_API_SOCKET", "/var/run/trim_open_gateway_apiscope.socket")
TOKEN = os.environ.get("TRIM_API_TOKEN", "")


class FnOsError(Exception):
    pass


def available():
    return bool(TOKEN) and os.path.exists(SOCKET)


def call(req, data=None, timeout=8.0):
    """返回 response.data；失败抛 FnOsError。"""
    if not available():
        raise FnOsError("fnOS 开放 API 不可用（未注入 TRIM_API_TOKEN 或 socket 不存在）")
    body = json.dumps({"reqId": str(uuid.uuid4()), "req": req,
                       "appName": APP_NAME, "data": data or {}}).encode("utf-8")
    req_raw = ("POST /api/v1/trimapp HTTP/1.1\r\n"
               "Host: fnos\r\n"
               "Content-Type: application/json\r\n"
               "Content-Length: %d\r\n"
               "Authorization: Bearer %s\r\n"
               "Connection: close\r\n\r\n" % (len(body), TOKEN)).encode("utf-8") + body
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCKET)
        s.sendall(req_raw)
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except socket.timeout:
                raise FnOsError("fnOS 开放 API 超时")
            if not b:
                break
            chunks.append(b)
    except OSError as e:
        raise FnOsError("fnOS 开放 API 连接失败：%s" % e)
    finally:
        s.close()
    raw = b"".join(chunks).decode("utf-8", "replace")
    if "\r\n\r\n" not in raw:
        raise FnOsError("fnOS 开放 API 返回格式异常")
    head, _, payload = raw.partition("\r\n\r\n")
    status = int(head.split(" ")[1]) if " " in head else 0
    # 兼容 chunked：JSON 以 { 开头、} 结尾截取
    i, j = payload.find("{"), payload.rfind("}")
    if i < 0 or j < 0:
        raise FnOsError("fnOS 开放 API 返回非 JSON（HTTP %s）" % status)
    try:
        obj = json.loads(payload[i:j + 1])
    except ValueError:
        raise FnOsError("fnOS 开放 API 返回 JSON 解析失败")
    if status != 200 or obj.get("code", 0) != 0:
        raise FnOsError("%s 失败：%s" % (req, obj.get("msg") or ("HTTP %s" % status)))
    d = obj.get("data")
    return d if d is not None else obj


def user_folders(uid):
    """用户在文件管理里「授权应用访问」的目录 → data.paths: list[str]"""
    d = call("trim.file.getUserAccessibleFolders", {"uid": int(uid)})
    return list((d or {}).get("paths") or [])


def shared_folders():
    """管理员「共享授权设置」授权给所有用户的目录 → data.paths: list[str]"""
    d = call("trim.file.getSharedAccessibleFolders", {})
    return list((d or {}).get("paths") or [])


def check_acl(uid, paths):
    """[{path,readable,writable,deletable}]"""
    return call("trim.file.checkUserACL", {"uid": int(uid), "path": list(paths)})


def semantic_paths(paths, language="zh-CN"):
    """内部路径 → 展示路径 map {path: semanticPath}；失败返回空 map 降级用原路径"""
    try:
        d = call("trim.file.convertPath", {"path": list(paths), "language": language})
        out = {}
        # 实测 fnOS 返回 data 直接是 list[{path, semanticPath}]；兼容 {result:[...]} 包装
        items = d if isinstance(d, list) else ((d or {}).get("result") or [])
        for it in items:
            if isinstance(it, dict) and it.get("path"):
                out[it["path"]] = it.get("semanticPath") or it["path"]
        return out
    except FnOsError:
        return {}
