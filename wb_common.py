#!/usr/bin/env python3
"""WorkBuddy 凭据与 API 公共层（GitHub Secrets 版）。

历史版本把凭据和运行日志放在 Cloudflare KV（通过 REST API 读写）。
现在彻底去掉 Cloudflare 依赖：

  - 凭据放在仓库 Secret `WB_CRED`（JSON：accessToken / refreshToken / uid / expiresAt）
  - 续期成功后用 `WB_ADMIN_TOKEN`（有 repo 权限的 PAT）调用 GitHub API 写回 `WB_CRED`
  - 同一轮 workflow 内通过 /tmp/wb_cred.json 缓存最新值，避免后续步骤读到旧 Secret

命令行：
  python3 wb_common.py --ensure     快过期就续期（会写回 Secret）
  python3 wb_common.py --emit-env   把最新 accessToken / uid 输出成 GITHUB_ENV 行
  python3 wb_common.py --show       只显示凭据状态（不打印 token 明文）
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
DEFAULT_API_BASE = "https://copilot.tencent.com"
REFRESH_AHEAD_SEC = 7 * 86400
CACHE_PATH = os.environ.get("WB_CRED_CACHE", "/tmp/wb_cred.json")
UNSET = object()


class WBAuthError(RuntimeError):
    """凭据缺失 / 续期失败 / 写回 Secret 失败，需要人工处理。"""


def dig(node, key, depth=0):
    """按 index.js 的 dig 语义，在常见包装层里找字段。"""
    if not isinstance(node, dict) or depth > 4:
        return None
    if key in node and node[key] is not None:
        return node[key]
    for wrap in ("data", "result", "resp", "response"):
        if isinstance(node.get(wrap), dict):
            found = dig(node[wrap], key, depth + 1)
            if found is not None:
                return found
    return None


def jwt_exp(token):
    """解析 JWT 的 exp（秒）；不是 JWT 或解析失败返回 None。"""
    try:
        seg = str(token).split(".")[1]
        seg += "=" * (-len(seg) % 4)
        obj = json.loads(base64.urlsafe_b64decode(seg))
        exp = int(obj.get("exp") or 0)
        return exp if exp > 0 else None
    except Exception:
        return None


def _http(method, url, headers, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore") if e.fp else ""
        return e.code, body
    except urllib.error.URLError as e:
        raise RuntimeError("网络错误：%s %s" % (method, url)) from e


def _normalize_cred(raw):
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("{"):
            raw = json.loads(raw)
        elif raw.startswith("eyJ"):
            # 只给了 accessToken 的极简格式
            return {"accessToken": raw, "refreshToken": "", "uid": "", "expiresAt": 0}
        else:
            raise WBAuthError("WB_CRED 不是合法 JSON")
    if not isinstance(raw, dict):
        raise WBAuthError("WB_CRED 不是对象")
    cred = {
        "accessToken": str(raw.get("accessToken") or raw.get("access_token") or "").strip(),
        "refreshToken": str(raw.get("refreshToken") or raw.get("refresh_token") or "").strip(),
        "uid": str(raw.get("uid") or raw.get("userId") or "").strip(),
        "expiresAt": int(raw.get("expiresAt") or raw.get("expires_at") or 0),
    }
    if not cred["accessToken"]:
        raise WBAuthError("WB_CRED 缺少 accessToken")
    if not cred["expiresAt"]:
        cred["expiresAt"] = jwt_exp(cred["accessToken"]) or 0
    if not cred["uid"]:
        sub = dig(_jwt_payload(cred["accessToken"]), "sub")
        if sub:
            cred["uid"] = str(sub)
    if not cred["uid"]:
        raise WBAuthError("WB_CRED 缺少 uid（也无法从 accessToken 的 sub 解析）")
    return cred


def _jwt_payload(token):
    try:
        seg = str(token).split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception:
        return {}


def load_cred():
    """本次运行的最新凭据：优先同轮缓存（可能刚续期过），再读 Secret 环境变量。"""
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                return _normalize_cred(json.load(f))
        except Exception:
            pass
    raw = os.environ.get("WB_CRED", "").strip()
    if not raw:
        raise WBAuthError("缺少 Secret：WB_CRED（WorkBuddy 登录凭据 JSON）")
    return _normalize_cred(raw)


def refresh_cred(cred):
    """用 refreshToken 换新令牌。refreshToken 可能轮换，返回完整新 cred。"""
    rt = str(cred.get("refreshToken") or "").strip()
    if not rt:
        raise WBAuthError("没有 refreshToken，无法自动续期，请重新登录后更新 WB_CRED")
    status, text = _http(
        "POST",
        REFRESH_URL,
        {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "WorkBuddy",
            "X-Refresh-Token": rt,
            "X-Auth-Refresh-Source": "plugin",
        },
        data=b"{}",
        timeout=30,
    )
    if not (200 <= status < 300):
        preview = text[:200].replace("\n", " ")
        raise WBAuthError("refreshToken 续期失败 HTTP %s：%s" % (status, preview))
    try:
        body = json.loads(text)
    except Exception:
        raise WBAuthError("续期响应不是 JSON")
    at = dig(body, "access_token") or dig(body, "accessToken")
    new_rt = dig(body, "refresh_token") or dig(body, "refreshToken")
    if not isinstance(at, str) or not at.strip():
        raise WBAuthError("续期响应里没有 access_token")
    exp = int(dig(body, "expires_in") or 0)
    at = at.strip()
    new = {
        "accessToken": at,
        "refreshToken": (new_rt.strip() if isinstance(new_rt, str) and new_rt.strip() else rt),
        "uid": cred.get("uid") or str(dig(_jwt_payload(at), "sub") or ""),
        "expiresAt": int(time.time()) + exp if exp else (jwt_exp(at) or int(time.time()) + 7 * 86400),
    }
    if not new["uid"]:
        raise WBAuthError("续期后的令牌里解析不出 uid")
    return new


def _gh_api(method, url, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    status, text = _http(
        method,
        url,
        {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            **(  {"User-Agent": "workbuddy-daily"} ),
        },
        data=data,
        timeout=30,
    )
    return status, text


def update_github_secret(name, value, retries=3):
    """用 GitHub API 更新仓库 Secret（libsodium sealed box）。"""
    token = os.environ.get("WB_ADMIN_TOKEN", "").strip()
    repo = os.environ.get("WB_REPOSITORY") or os.environ.get("GITHUB_REPOSITORY", "")
    if not token:
        raise WBAuthError("缺少 Secret：WB_ADMIN_TOKEN，无法写回 WB_CRED")
    if not repo:
        raise WBAuthError("缺少 GITHUB_REPOSITORY，无法写回 WB_CRED")
    try:
        from nacl import encoding, public as nacl_public
    except ImportError:
        raise WBAuthError("缺少 PyNaCl，请先 pip install pynacl")

    api = "https://api.github.com/repos/%s/actions/secrets" % repo
    last = ""
    for attempt in range(retries):
        try:
            st, key_text = _gh_api("GET", api + "/public-key", token)
            if st != 200:
                raise WBAuthError("读取 public-key 失败 HTTP %s：%s" % (st, key_text[:200]))
            j = json.loads(key_text)
            pub = nacl_public.PublicKey(j["key"].encode("utf-8"), encoding.Base64Encoder())
            sealed = nacl_public.SealedBox(pub).encrypt(value.encode("utf-8"))
            payload = {
                "encrypted_value": base64.b64encode(sealed).decode("ascii"),
                "key_id": j["key_id"],
            }
            st, text = _gh_api("PUT", "%s/%s" % (api, urllib.parse.quote(name, safe="")), token, payload)
            if st in (200, 201, 204):
                return
            last = "HTTP %s %s" % (st, text[:200])
        except WBAuthError:
            raise
        except Exception as exc:
            last = str(exc)[:200]
        time.sleep(1.5 * (attempt + 1))
    raise WBAuthError("写回 Secret %s 失败：%s" % (name, last))


def save_cred(cred):
    """写本地缓存 + 写回 GitHub Secret（必须成功，否则下一轮会拿旧 refreshToken 失败）。"""
    payload = json.dumps(
        {
            "accessToken": cred["accessToken"],
            "refreshToken": cred.get("refreshToken") or "",
            "uid": cred["uid"],
            "expiresAt": int(cred.get("expiresAt") or 0),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        fd = os.open(CACHE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
    except Exception:
        pass
    if os.environ.get("WB_SKIP_SECRET_WRITE") == "1":
        print("[cred] WB_SKIP_SECRET_WRITE=1，跳过写回 GitHub Secret（仅本地调试）")
        return
    update_github_secret("WB_CRED", payload)


def ensure_cred(force=False):
    """必要时续期，返回可用 cred。"""
    cred = load_cred()
    exp = int(cred.get("expiresAt") or 0)
    if force or not exp or exp - time.time() < REFRESH_AHEAD_SEC:
        new = refresh_cred(cred)
        save_cred(new)
        print("[cred] 已用 refreshToken 续期并写回 WB_CRED（新到期 %s）" % time.strftime("%Y-%m-%d %H:%M", time.localtime(new["expiresAt"])))
        return new
    print("[cred] accessToken 有效至 %s（距到期 %d 天，无需续期）" % (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)), max(0, int((exp - time.time()) // 86400))))
    return cred


def _should_refresh(status, text):
    """401 一律续期；403 只有非风控/非渠道拒绝类才续期。"""
    if status == 401:
        return True
    if status != 403:
        return False
    low = (text or "").lower()
    if any(k in low for k in ("11140", "unapproved channel", "illegal api invocation", "账号受限")):
        return False
    return True


class WBClient:
    """带自动续期重试的 WorkBuddy API 客户端。"""

    def __init__(self, cred=None, base=None):
        self.cred = cred or load_cred()
        self.base = (base or os.environ.get("WB_API_BASE") or DEFAULT_API_BASE).rstrip("/")

    def call(self, method, path, body=UNSET, headers=None, timeout=30, allow_refresh=True, base=None):
        """返回 (status, text)；401/403 时自动续期并重试一次。调用方自行解析 JSON。"""
        base = (base or self.base).rstrip("/")
        url = base + path
        tried_refresh = False
        while True:
            h = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "WorkBuddy",
                "Authorization": "Bearer " + self.cred["accessToken"],
                "X-User-Id": self.cred["uid"],
            }
            if headers:
                h.update(headers)
            data = None if body is UNSET else json.dumps(body).encode("utf-8")
            status, text = _http(method, url, h, data=data, timeout=timeout)
            if allow_refresh and not tried_refresh and _should_refresh(status, text):
                tried_refresh = True
                new = refresh_cred(self.cred)
                save_cred(new)
                self.cred = new
                print("[cred] 接口返回 HTTP %s，已续期并重试" % status)
                continue
            return status, text

    def json_call(self, method, path, body=UNSET, **kw):
        status, text = self.call(method, path, body=body, **kw)
        try:
            return status, (json.loads(text) if text else None), text
        except Exception:
            return status, None, text


def emit_env():
    cred = load_cred()
    print("WB_ACCESS_TOKEN=" + cred["accessToken"])
    print("WB_UID=" + cred["uid"])


def main(argv):
    if "--ensure" in argv:
        ensure_cred()
    elif "--force-refresh" in argv:
        ensure_cred(force=True)
    elif "--emit-env" in argv:
        emit_env()
    elif "--show" in argv:
        cred = load_cred()
        exp = int(cred.get("expiresAt") or 0)
        print("uid=%s exp=%s hasRefresh=%s" % (
            cred["uid"], time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "?",
            bool(cred.get("refreshToken"))))
    else:
        print(__doc__)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except WBAuthError as exc:
        print("[cred] 错误：%s" % exc, file=sys.stderr)
        sys.exit(1)
