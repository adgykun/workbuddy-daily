#!/usr/bin/env python3
"""WorkBuddy 活跃地图点亮（GitHub Secrets 版）。

每天凌晨（北京时间 00:20）检查成长中心活跃地图：
  - 今日活跃分 > 2 → 已点亮，直接跳过
  - 否则读取模型目录：优先用还有免费额度的限免模型；免费额度用尽时按 credits 倍率
    （模型卡片上的 x0.xx）从低到高选付费模型，走 www.workbuddy.cn 的
    /console/webchat/conversations 真会话发一条极短对话，结束即 stop（失败 delete），
    再回读热力图确认
  - 最多试 2 个模型；遇到 11140（账号受限）立即停止，不重试
  - 每次运行结果（成功/跳过/失败、运行前分数、模型、时间、Actions 日志链接）
    都会追加写入看板 data.json 的 wbActivity，留痕方便事后核对
凭据来自 Secret `WB_CRED`，401/403 由 wb_common 自动续期并写回。
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from wb_common import WBClient, WBAuthError, UNSET, ensure_cred

BASE = os.environ.get("WB_WEB_BASE", "https://www.workbuddy.cn").rstrip("/")
UA = "WorkBuddy/5.12.3 WorkBuddy/5.12.3 CLI/2.181.0"
PROMPT = "你好，请只用一句话回答我。"
FREE_MODELS_PATH = "/v2/enterprises/personal/models"
RATE_LIMIT_PATH = "/v2/chat/rate-limit/progress"
# 限免额度用完/查不到时兜底用这些模型发一条（单条消耗极小，不为省这点而放弃点亮）
FALLBACK_MODELS = ["glm-5.3-flash", "deepseek-v4.1-flash", "deepseek-v4-flash", "glm-5.2"]
MAX_MODEL_TRIES = 2
RISK_MARKERS = ("11140", "账号受限", "unapproved channel", "illegal api invocation")
# 活跃分不是实时刷新：实测发完对话 20 秒内仍是旧值，几分钟后才入账。
# 发送成功后轮询回读，最多等约 8 分钟。
POLL_ATTEMPTS = 16
POLL_INTERVAL = 30

# WB_ACTIVITY_FORCE=1 时忽略“今日已点亮跳过”，强制发一条短对话用于人工验证活跃分是否增长。
FORCE = (os.environ.get("WB_ACTIVITY_FORCE") or "").strip().lower() in ("1", "true", "yes", "on")

# WB_ACTIVITY_RECHECK=1：复查模式——不发对话，若今日活跃分已点亮且看板最近一条
# 是今天的 unconfirmed，就把它改成 lit（延迟确认），不再新增留痕。
RECHECK = (os.environ.get("WB_ACTIVITY_RECHECK") or "").strip().lower() in ("1", "true", "yes", "on")
# 对话发出 8 分钟未确认时，再等这么久做一次延迟复查（活跃分入账可能远慢于 8 分钟）
LATE_RECHECK_WAIT_SEC = 25 * 60


def call(client, method, path, body=UNSET, stream=False, timeout=45):
    headers = {
        "Accept": "text/event-stream" if stream else "application/json, text/plain, */*",
        "Origin": BASE,
        "Referer": BASE + "/profile/growth-center",
        "User-Agent": UA,
    }
    return client.call(method, path, body=body, headers=headers, timeout=timeout, base=BASE)


def is_risk(text):
    low = (text or "").lower()
    return any(m.lower() in low for m in RISK_MARKERS)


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


def parse_credits(value):
    """解析目录里的 credits 倍率：'x0.03 credits' / 'x0.00' → 0.03 / 0.0。"""
    s = str(value or "").strip().lower()
    if not s.startswith("x"):
        return None
    head = s[1:].split(" ")[0]
    try:
        return float(head)
    except ValueError:
        return None


def model_catalog(client):
    """一次读取模型目录与限免进度。

    返回 (free, credits, pairs)：
      free    = [(freeId, remain_percent)] 仍有免费额度的限免模型（按倍率、剩余排序）
      credits = {model_id: 倍率}（目录里的 credits 字段，即模型卡片上的 x0.xx）
      pairs   = [(freeId, paidId, 限免倍率, 付费倍率)] 限免与同类付费模型对应关系
    """
    free, credits, pairs = [], {}, []
    try:
        st, raw = call(client, "GET", FREE_MODELS_PATH)
        if not (200 <= st < 300):
            print("[activity] 读取模型目录失败 HTTP %s %s" % (st, raw[:160]))
            return free, credits, pairs
        data = json.loads(raw).get("data") or {}
        for m in data.get("models") or []:
            if isinstance(m, dict) and m.get("id"):
                c = parse_credits(m.get("credits"))
                if c is not None:
                    credits[str(m["id"])] = c
        pfc = data.get("productFeaturesConfig") or {}
        cap = pfc.get("ModelRateLimitCap") or pfc.get("modelRateLimitCap") or {}
        lines = [x for x in (cap.get("lines") or [])
                 if isinstance(x, dict) and x.get("freeId")]
        ids = [str(x["freeId"]) for x in lines]
        for x in lines:
            fid = str(x["freeId"])
            pid = str(x.get("paidId") or "")
            pairs.append((fid, pid, credits.get(fid), credits.get(pid)))
        if not ids:
            return free, credits, pairs
        st, raw = call(client, "POST", RATE_LIMIT_PATH, {"models": ids})
        if not (200 <= st < 300):
            print("[activity] 读取限免额度失败 HTTP %s %s" % (st, raw[:160]))
            return free, credits, pairs
        rows = (json.loads(raw).get("data") or {}).get("models") or []
        recs = {str(x.get("model")): x for x in rows
                if isinstance(x, dict) and x.get("model")}
        for mid in ids:
            rec = recs.get(mid) or {}
            status = str(rec.get("status") or "")
            if status in ("exhausted", "pending_auth"):
                continue
            pct = rec.get("percent")
            try:
                used = float(pct)
            except (TypeError, ValueError):
                used = 0.0 if status == "authorized" else None
            if used is None:
                continue
            remain = 100.0 - max(0.0, min(100.0, used))
            if remain > 0:
                free.append((mid, round(remain, 2)))
        free.sort(key=lambda x: (credits.get(x[0], 9.9), -x[1]))
    except Exception as exc:
        print("[activity] 解析模型目录失败：%s" % str(exc)[:160])
    return free, credits, pairs


def candidate_models(free, credits, pairs):
    """候选模型顺序：余量中的限免模型 → 同类付费模型按倍率升序 → 写死的兜底；最多取 MAX_MODEL_TRIES 个。"""
    candidates = [m for m, _ in free]
    paid = sorted([(p, credits.get(p, 9.9)) for _, p, _, _ in pairs if p],
                  key=lambda x: (x[1], x[0]))
    for p, _ in paid:
        if p not in candidates:
            candidates.append(p)
    for m in FALLBACK_MODELS:
        if m not in candidates:
            candidates.append(m)
    return candidates[:MAX_MODEL_TRIES]


def cleanup(client, conv_id, ok):
    """会话收尾：成功 stop、失败 delete。已完成会话服务端可能直接 404（视为已结束）。"""
    if not conv_id:
        return
    action = "stop" if ok else "delete"
    st, _ = call(client, "POST",
                 "/console/webchat/conversations/%s/%s" % (urllib.parse.quote(conv_id, safe=""), action),
                 {})
    if st == 404:
        print("[activity] 会话 %s 已结束（%s 返回 404，无需处理）" % (conv_id[:8], action))
    else:
        print("[activity] 会话收尾 %s -> HTTP %s" % (action, st))


def prune_active(client):
    st, raw = call(client, "GET", "/console/webchat/conversations?page=1&pageSize=50")
    if not (200 <= st < 300):
        return 0
    try:
        rows = ((json.loads(raw).get("data") or {}).get("conversations") or [])
    except Exception:
        return 0
    active = [x for x in rows if str(x.get("status") or "").lower() in ("working", "creating", "pending")]
    active.sort(key=lambda x: str(x.get("createdAt") or ""))
    n = max(0, len(active) - 8)
    for x in active[:n]:
        conv_id = str(x.get("conversationId") or x.get("id") or "")
        if not conv_id:
            continue
        call(client, "POST",
             "/console/webchat/conversations/%s/stop" % urllib.parse.quote(conv_id, safe=""), {})
    print("[activity] 清理旧活跃会话 %d 条（共 %d）" % (n, len(active)))
    return n


def send_one(client, model):
    """发一条真实短对话。返回 'ok' / 'risk' / 'fail'。"""
    st, raw = call(client, "POST", "/console/webchat/conversations",
                   {"name": "activity-" + uuid.uuid4().hex[:8]})
    if not (200 <= st < 300):
        print("[activity] 建会话失败 HTTP %s %s" % (st, raw[:200]))
        if "10105" in raw or st == 429:
            prune_active(client)
        return "risk" if is_risk(raw) else "fail"
    try:
        conv_id = ((json.loads(raw).get("data") or {}).get("conversationId") or "")
    except Exception:
        conv_id = ""
    if not conv_id:
        print("[activity] 建会话未返回 conversationId: %s" % raw[:200])
        return "fail"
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
    if is_risk(raw):
        print("[activity] 响应命中风控标记，停止（不重试）")
        return "risk"
    return "ok" if ok else "fail"


def now_bj():
    return datetime.now(timezone(timedelta(hours=8)))


def recheck_today_unconfirmed(client, score):
    """复查模式：把看板里今天那条 unconfirmed 留痕改成 lit（延迟确认）。

    返回 True 表示已改写；False 表示没有可改写的条目或未点亮。
    """
    if score is None or score <= 2:
        print("[activity] 复查：当前活跃分 %s，尚未点亮，无需改写留痕" % score)
        return False
    token = (os.environ.get("CREDITS_DASHBOARD_TOKEN") or "").strip()
    if not token:
        print("[activity] 未配置 CREDITS_DASHBOARD_TOKEN，无法复查留痕")
        return False
    repo = os.environ.get("CREDITS_DASHBOARD_REPO", "adgykun/credits-dashboard")
    url = "https://api.github.com/repos/%s/contents/data.json" % repo
    hdr = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "workbuddy-activity",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    today = now_bj().strftime("%Y-%m-%d")
    for attempt in range(4):
        try:
            req = urllib.request.Request(url + "?ref=main", headers=hdr)
            with urllib.request.urlopen(req, timeout=25) as r:
                obj = json.loads(r.read().decode("utf-8"))
            data = json.loads(base64.b64decode(obj["content"]).decode("utf-8"))
            rows = data.get("wbActivity") or []
            hit = None
            for row in rows:
                if row.get("date") == today and row.get("status") == "unconfirmed":
                    hit = row
                    break
            if hit is None:
                print("[activity] 复查：今天没有 unconfirmed 留痕，无需改写")
                return False
            hit["status"] = "lit"
            hit["scoreAfter"] = score
            hit["note"] = "延迟复查确认：对话后活跃分延迟入账，当前 %s 分，点亮成功" % score
            data["wbActivityAt"] = now_bj().isoformat(timespec="seconds")
            body = json.dumps({
                "message": "chore: activity recheck confirms lit (%s)" % today,
                "content": base64.b64encode(
                    json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                ).decode("ascii"),
                "sha": obj["sha"],
                "branch": "main",
            }).encode("utf-8")
            req = urllib.request.Request(
                url, data=body, method="PUT",
                headers={**hdr, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=25) as r:
                r.read()
            print("[activity] 复查完成：今日 unconfirmed 已改写为 lit（当前 %s 分）" % score)
            return True
        except urllib.error.HTTPError as e:
            if e.code in (409, 422, 502) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            print("[activity] 复查改写失败：HTTP %s" % e.code)
            return False
        except Exception as exc:  # noqa: BLE001
            print("[activity] 复查改写异常：%s" % str(exc)[:120])
            return False
    return False


def record_trace(trace):
    """把本次运行留痕追加到看板 data.json 的 wbActivity（最新在前，最多 30 条）。"""
    token = (os.environ.get("CREDITS_DASHBOARD_TOKEN") or "").strip()
    if not token:
        print("[activity] 未配置 CREDITS_DASHBOARD_TOKEN，跳过留痕")
        return False
    repo = os.environ.get("CREDITS_DASHBOARD_REPO", "adgykun/credits-dashboard")
    url = "https://api.github.com/repos/%s/contents/data.json" % repo
    hdr = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "workbuddy-activity",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for attempt in range(4):
        try:
            req = urllib.request.Request(url + "?ref=main", headers=hdr)
            with urllib.request.urlopen(req, timeout=25) as r:
                obj = json.loads(r.read().decode("utf-8"))
            data = json.loads(base64.b64decode(obj["content"]).decode("utf-8"))
            rows = data.get("wbActivity")
            if not isinstance(rows, list):
                rows = []
            rows.insert(0, trace)
            data["wbActivity"] = rows[:30]
            data["wbActivityAt"] = trace.get("at")
            body = json.dumps({
                "message": "chore: activity trace %s" % (trace.get("status") or "?"),
                "content": base64.b64encode(
                    json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                ).decode("ascii"),
                "sha": obj["sha"],
                "branch": "main",
            }).encode("utf-8")
            req = urllib.request.Request(
                url, data=body, method="PUT",
                headers={**hdr, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=25) as r:
                r.read()
            print("[activity] 已写入看板留痕：%s（运行前 %s 分 → 运行后 %s 分）" % (
                trace.get("status"), trace.get("scoreBefore"), trace.get("scoreAfter")))
            return True
        except urllib.error.HTTPError as e:
            if e.code == 409 and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            print("[activity] 写入留痕失败 HTTP %s（不影响主流程）" % e.code)
            return False
        except Exception as exc:
            print("[activity] 写入留痕失败：%s（不影响主流程）" % str(exc)[:120])
            return False
    return False


def run_once(trace):
    cred = ensure_cred()
    client = WBClient(cred=cred, base=BASE)
    st, score, note = heat_score(client)
    if st in (401, 403):
        trace["status"] = "auth_error"
        trace["note"] = "heatmap HTTP %s（登录态失效）" % st
        print("[activity] LOGIN_EXPIRED: heatmap HTTP %s（登录态失效）" % st)
        return 1
    if score is None:
        trace["status"] = "error"
        trace["note"] = "读取活跃分失败 HTTP %s %s" % (st, note[:80])
        print("[activity] 读取活跃分失败 HTTP %s %s" % (st, note))
        return 1
    trace["scoreBefore"] = score
    trace["scoreAfter"] = score
    days = streak_days(client)
    trace["streakDays"] = days
    print("[activity] 今日活跃分 %s，活跃连登 %s 天" % (score, days))
    if score > 2 and not FORCE:
        trace["status"] = "skip"
        trace["note"] = "运行前今日已点亮（可能已手动使用），跳过对话"
        print("[activity] 今日已点亮，跳过对话")
        return 0
    if score > 2:
        print("[activity] FORCE：今日已点亮（%s 分），仍强制发送一条短对话" % score)

    free, credits, pairs = model_catalog(client)
    print("[activity] 限免可用：%s" % (", ".join(
        "%s 剩%s%%(x%.2f)" % (m, r, credits.get(m, 0.0)) for m, r in free) or "无"))
    candidates = candidate_models(free, credits, pairs)
    print("[activity] 候选模型（按倍率从低到高）：%s" % ", ".join(
        "%s(x%s)" % (m, ("%.2f" % credits[m]) if m in credits else "?") for m in candidates))
    if not free:
        print("[activity] 限免额度暂时用尽/查不到，直接用低倍率模型发一条（消耗极小）")

    tried = []
    result = ""
    for model in candidates:
        tried.append(model)
        trace["model"] = model
        result = send_one(client, model)
        if result == "ok":
            break
        if result == "risk":
            trace["status"] = "risk"
            trace["tried"] = tried
            trace["note"] = "命中风控/账号受限，立即结束"
            print("[activity] 命中风控/账号受限，立即结束本轮")
            return 1
        print("[activity] 模型 %s 未成功，换下一个模型（最多 %d 次）" % (model, MAX_MODEL_TRIES))
    trace["tried"] = tried
    if result != "ok":
        trace["status"] = "fail"
        trace["note"] = "候选模型都未成功回复"
        print("[activity] 所有候选模型都未发出成功回复，请查看日志")
        return 1

    # 对话已成功，但活跃分延迟入账；轮询热力图确认，避免误报失败。
    score2 = score
    for attempt in range(POLL_ATTEMPTS):
        time.sleep(POLL_INTERVAL if attempt else 15)
        st, score2, _ = heat_score(client)
        if FORCE:
            if score2 is not None and score2 > score:
                break
        elif score2 is not None and score2 > 2:
            break
    days2 = streak_days(client)
    trace["scoreAfter"] = score2
    trace["streakDays"] = days2 if days2 is not None else trace.get("streakDays")
    print("[activity] 点亮后活跃分 %s，活跃连登 %s 天" % (score2, days2))
    if FORCE:
        if score2 is not None and score2 > score:
            trace["status"] = "lit"
            trace["note"] = "FORCE 短对话后活跃分 %s → %s（增长）" % (score, score2)
            print("[activity] FORCE OK: 强制短对话后活跃分 %s → %s" % (score, score2))
            return 0
        trace["status"] = "unconfirmed"
        trace["note"] = "FORCE 短对话后 8 分钟内活跃分未变化（%s → %s）" % (score, score2)
        print("[activity] FORCE：短对话后 8 分钟内活跃分未变化（%s → %s）" % (score, score2))
        return 0
    if score2 is not None and score2 > 2:
        trace["status"] = "lit"
        trace["note"] = "自动发送短对话点亮成功"
        print("[activity] OK: 活跃地图已点亮")
        return 0
    # 8 分钟未确认：活跃分可能延迟入账。原地再等 25 分钟复查一次，
    # 若点亮成功则直接记 lit，不再留下“待确认”的悬案。
    print("[activity] 8 分钟未确认，原地等待 %d 分钟后复查一次……" % (LATE_RECHECK_WAIT_SEC // 60))
    time.sleep(LATE_RECHECK_WAIT_SEC)
    st3, score3, _ = heat_score(client)
    trace["scoreAfter"] = score3
    days3 = streak_days(client)
    trace["streakDays"] = days3 if days3 is not None else trace.get("streakDays")
    if st3 == "ok" and score3 is not None and score3 > 2:
        trace["status"] = "lit"
        trace["note"] = "延迟确认：对话后活跃分延迟入账（8 分钟时 %s → 复查 %s 分）" % (score2, score3)
        print("[activity] 延迟复查 OK：活跃分 %s → %s，点亮成功" % (score2, score3))
        return 0
    trace["status"] = "unconfirmed"
    trace["note"] = ("对话已成功发送，但 8 分钟与 %d 分钟复查时活跃分仍未超过 2（当前 %s）；"
                     "不告警，留痕待人工核对" % (LATE_RECHECK_WAIT_SEC // 60, score3))
    print("[activity] 延迟复查仍未点亮（当前 %s），留痕 unconfirmed 不告警" % score3)
    return 0


def run_recheck(client):
    """复查模式入口：改写今日 unconfirmed 留痕。不新增留痕，也不触发告警。"""
    st, score, _ = heat_score(client)
    print("[activity] 复查模式：当前活跃分 %s（HTTP %s）" % (score, st))
    if score is None:
        print("[activity] 复查：读取活跃分失败（HTTP %s），留痕保持原样" % st)
        return 0
    recheck_today_unconfirmed(client, score)
    return 0


def main():
    now = now_bj()
    trace = {
        "at": now.isoformat(timespec="seconds"),
        "date": now.strftime("%Y-%m-%d"),
        "status": "error",
        "scoreBefore": None,
        "scoreAfter": None,
        "streakDays": None,
        "model": None,
        "tried": [],
        "note": "",
    }
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    rid = os.environ.get("GITHUB_RUN_ID") or ""
    if repo and rid:
        trace["run"] = "https://github.com/%s/actions/runs/%s" % (repo, rid)
    if RECHECK:
        try:
            cred = ensure_cred() if "ensure_cred" in globals() else None
            client = WBClient(cred=cred, base=BASE) if cred is not None else None
        except Exception as exc:  # noqa: BLE001
            client = None
            print("[activity] 复查模式初始化失败：%s" % str(exc)[:120])
        if client is None:
            print("[activity] 复查模式需要可用的凭据，未能构建 client")
            return 1
        try:
            return run_recheck(client)
        except Exception as exc:  # noqa: BLE001
            print("[activity] 复查异常：%s" % str(exc)[:160])
            return 1
    try:
        code = run_once(trace)
    except WBAuthError as exc:
        trace["status"] = "auth_error"
        trace["note"] = str(exc)[:160]
        print("[activity] 凭据错误：%s" % exc, file=sys.stderr)
        code = 1
    except Exception as exc:
        trace["status"] = "error"
        trace["note"] = ("异常：%s" % str(exc))[:160]
        print("[activity] 运行异常：%s" % str(exc)[:200], file=sys.stderr)
        code = 1
    try:
        record_trace(trace)
    except Exception as exc:
        print("[activity] 留痕异常（忽略）：%s" % str(exc)[:120])
    return code


if __name__ == "__main__":
    sys.exit(main())
