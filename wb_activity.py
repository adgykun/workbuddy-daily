#!/usr/bin/env python3
"""WorkBuddy 活跃地图点亮（无 Cloudflare KV 版）。

每天 03:30（北京时间）检查成长中心活跃地图：
  - 今日活跃分 > 2 → 已点亮，直接跳过
  - 否则走 www.workbuddy.cn 的 /console/webchat/conversations 真会话发一条
    极短免费模型对话，结束即 stop（失败 delete），再回读热力图确认
凭据来自 Secret `WB_CRED`，401/403 由 wb_common 自动续期并写回。
"""

import json
import os
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

from wb_common import WBClient, WBAuthError, UNSET, dig, ensure_cred

BASE = os.environ.get("WB_WEB_BASE", "https://www.workbuddy.cn").rstrip("/")
UA = "WorkBuddy/5.12.3 WorkBuddy/5.12.3 CLI/2.181.0"
MODELS = ["glm-5.3-flash", "deepseek-v4.1-flash", "glm-5.2", "deepseek-v4-flash"]
PROMPT = "你好，请只用一句话回答我。"


def call(client, method, path, body=UNSET, stream=False, timeout=45):
    headers = {
        "Accept": "text/event-stream" if stream else "application/json, text/plain, */*",
        "Origin": BASE,
        "Referer": BASE + "/profile/growth-center",
        "User-Agent": UA,
    }
    return client.call(method, path, body=body, headers=headers, timeout=timeout, base=BASE)


def http_json(client, method, path, body=UNSET, headers=None, timeout=45):
    st, text = call(client, method, path, body=body, headers=headers, timeout=timeout)
    try:
        return st, (json.loads(text) if text else None)
    except Exception:
        return st, None


def heat_score(client):
    st, text = call(client, "GET", "/v2/activity/growth/heatmap")
    if not (200 <= st < 300):
        return st, None, text[:300]
    try:
        body = json.loads(text)
    except Exception:
        return st, None, "heatmap 响应不是 JSON"
    data = body.get("data") or {}
    today = data.get("today")
    day = (today.get("date") if isinstance(today, dict) else str(today or ""))[:10]
    if not day:
        day = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    for c in data.get("cells") or []:
        if isinstance(c, dict) and str(c.get("date") or "")[:10] == day:
            s = c.get("score")
            if isinstance(s, (int, float)):
                return st, int(s), ""
    if isinstance(today, dict) and isinstance(today.get("score"), (int, float)):
        return st, int(today["score"]), ""
    return st, 0, ""


def streak_days(client):
    st, raw = call(client, "GET", "/v2/activity/growth/streak")
    if not (200 <= st < 300):
        return None
    try:
        d = json.loads(raw).get("data") or {}
        return (d.get("streak") or {}).get("days")
    except Exception:
        return None


def cleanup(client, conv_id, ok):
    if not conv_id:
        return
    action = "stop" if ok else "delete"
    st, _ = call(client, "POST",
                 "/console/webchat/conversations/%s/%s" % (urllib.parse.quote(conv_id, safe=""), action),
                 {})
    print("[activity] 会话收尾 %s -> HTTP %s" % (action, st))


def prune_active(client):
    st, raw = call(client, "GET", "/console/webchat/conversations?page=1&pageSize=50")
    if not (200 <= st < 300):
        return
    try:
        rows = ((json.loads(raw).get("data") or {}).get("conversations") or [])
    except Exception:
        return
    active = [x for x in rows if str(x.get("status") or "").lower() in ("working", "creating", "pending")]
    active.sort(key=lambda x: str(x.get("createdAt") or ""))
    n = max(0, len(active) - 8)
    for x in active[:n]:
        call(client, "POST",
             "/console/webchat/conversations/%s/stop" % urllib.parse.quote(str(x.get("id")), safe=""), {})
    print("[activity] 清理旧活跃会话 %d 条（共 %d）" % (n, len(active)))


def send_one(client, model):
    st, raw = call(client, "POST", "/console/webchat/conversations",
                   {"name": "activity-" + uuid.uuid4().hex[:8]})
    if not (200 <= st < 300):
        print("[activity] 建会话失败 HTTP %s %s" % (st, raw[:200]))
        if st == 429 or "10105" in raw:
            prune_active(client)
        return False
    try:
        conv_id = ((json.loads(raw).get("data") or {}).get("conversationId") or "")
    except Exception:
        conv_id = ""
    if not conv_id:
        print("[activity] 建会话未返回 conversationId: %s" % raw[:200])
        return False
    payload = {"messages": [{"role": "user", "content": PROMPT}], "model": model,
               "stream": True, "conversationId": conv_id, "max_tokens": 64}
    st, raw = call(client, "POST", "/console/chat/completions", payload, stream=True, timeout=90)
    reply = ""
    if 200 <= st < 300:
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            d = line[5:].strip()
            if d in ("[DONE]", "[完成]", "[✅完成]"):
                break
            try:
                j = json.loads(d)
                for c in j.get("choices", []):
                    reply += ((c.get("delta") or {}).get("content") or "")
            except Exception:
                pass
    elif st in (401, 403):
        print("[activity] 对话被拒 HTTP %s，停止" % st)
    else:
        print("[activity] 对话失败 HTTP %s %s" % (st, raw[:180]))
    ok = bool(reply.strip())
    print("[activity] 模型 %s 回复 %d 字" % (model, len(reply.strip())))
    cleanup(client, conv_id, ok)
    return ok


def main():
    cred = ensure_cred()
    client = WBClient(cred=cred, base=BASE)
    st, score, note = heat_score(client)
    if st in (401, 403):
        print("[activity] LOGIN_EXPIRED: heatmap HTTP %s（登录态失效）" % st)
        return 1
    if score is None:
        print("[activity] 读取活跃分失败 HTTP %s %s" % (st, note))
        return 1
    days = streak_days(client)
    print("[activity] 今日活跃分 %s，活跃连登 %s 天" % (score, days))
    if score > 2:
        print("[activity] 今日已点亮，跳过对话")
        return 0

    for model in MODELS:
        if send_one(client, model):
            break
    else:
        print("[activity] 所有模型都没发出成功回复，请查看日志")
        return 1

    time.sleep(4)
    st, score2, _ = heat_score(client)
    days2 = streak_days(client)
    print("[activity] 点亮后活跃分 %s，活跃连登 %s 天" % (score2, days2))
    if score2 is not None and score2 > 2:
        print("[activity] OK: 活跃地图已点亮")
        return 0
    print("[activity] 仍未确认点亮（score=%s）" % score2)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except WBAuthError as exc:
        print("[activity] 凭据错误：%s" % exc, file=sys.stderr)
        sys.exit(1)
