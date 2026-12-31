#!/usr/bin/env python3
"""WorkBuddy 每日签到 + 成长中心自动领取（无 Cloudflare KV 版）。

业务逻辑从 index.js 的 workbuddy 站点适配器移植，按天跑一轮：
  1. 每日签到（POST /v2/billing/meter/daily-checkin，+100）
  2. 连签兑换（7d / 14d / 28d 档）
  3. 旅行（到站领礼 + 派新行程）
  4. 盲盒 / 抽奖 / 任务奖励

凭据来自 GitHub Secret `WB_CRED`，续期由 wb_common 写回 Secret。
每天 21:00（北京时间）由 .github/workflows/checkin.yml 触发。
"""

import datetime
import json
import os
import sys
import uuid

from wb_common import WBClient, WBAuthError, UNSET, dig

NO_ACCEPT_TASKS = {"wb_wechat_oa_subscribe_task"}
DRAWS_PER_ROUND = 5
OPENS_PER_ROUND = 5
TASKS_PER_ROUND = 3
DEPART_ATTEMPTS = 2
REDEEM_TIERS = [("7d", 7), ("14d", 14), ("28d", 28)]


def num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return int(n) if n == int(n) else n


def code_of(body):
    if isinstance(body, dict) and body.get("code") is not None:
        return num(body.get("code"))
    return None


class Resp:
    def __init__(self, status, payload, text, malformed=False):
        self.status = status
        self.payload = payload
        self.text = text
        self.malformed = malformed


def call(client, method, path, body=UNSET):
    status, text = client.call(method, path, body=body)
    payload, malformed = None, False
    if text:
        try:
            payload = json.loads(text)
        except Exception:
            malformed = True
    return Resp(status, payload, text, malformed)


def is_auth_fail(r):
    return r.status in (401, 403)


def first_credit(payload, item=None):
    pairs = [
        (payload, "credit_amount"), (payload, "credit_granted"), (payload, "reward_credit"),
        (payload, "credit"),
        (item or {}, "credit"),
        ((item or {}).get("instance") or {}, "credit"),
        ((item or {}).get("template") or {}, "credit"),
    ]
    for obj, key in pairs:
        n = num(dig(obj, key))
        if n:
            return n
    return 0


def draw_credit(payload):
    for key in ("credit_amount", "credit", "reward_credit"):
        n = num(dig(payload, key))
        if n:
            return n
    return 0


def parse_window_end(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        return dt.timestamp()
    except Exception:
        return None


def streak_days(client):
    r = call(client, "GET", "/v2/activity/growth/streak")
    if r.status >= 400:
        return None
    return num(dig(dig(r.payload, "streak"), "days"))


# ---------------------------------------------------------------------------
# 1. 每日签到
# ---------------------------------------------------------------------------
def judge_claim(r):
    if is_auth_fail(r):
        return {"status": "login_required", "message": "领取被拒（HTTP %s）" % r.status, "credits": 0}
    body = r.payload
    code = code_of(body)
    msg = str((body or {}).get("msg") or (body or {}).get("message") or "")
    already = body is None or code == 10001 or "已签" in msg
    if already and r.status >= 400 and code is None:
        return {"status": "error", "message": "领取失败：HTTP %s %s" % (r.status, msg), "credits": 0}
    if already:
        return {"status": "already", "message": msg or "今日已签到（服务端判定已领）", "credits": 0}
    credit = num(dig(body, "credit"))
    if credit is not None:
        return {"status": "claimed", "message": msg or "签到成功", "credits": credit}
    if code is not None and code != 0:
        return {"status": "error", "message": msg or "签到返回 code=%s" % code, "credits": 0}
    return {"status": "error", "message": "签到响应里没有 credit 字段", "credits": 0}


def step_checkin(client):
    r = call(client, "POST", "/v2/billing/meter/daily-checkin")
    verdict = judge_claim(r)
    if verdict["status"] == "claimed":
        days = streak_days(client)
        verdict["message"] = "签到 +%s%s" % (
            verdict["credits"], "，连续 %s 天" % days if days is not None else "")
    elif verdict["status"] == "already":
        days = streak_days(client)
        if days is not None:
            verdict["message"] = (verdict["message"] + "，连续 %s 天" % days)
    return verdict["status"], verdict["message"], verdict["credits"]


# ---------------------------------------------------------------------------
# 2. 连签兑换
# ---------------------------------------------------------------------------
def step_redeem(client):
    days = streak_days(client) or 0
    unlocked = [(t, d) for t, d in REDEEM_TIERS if days >= d]
    if not unlocked:
        return "ok", "连续使用 %s 天，还没到任何兑换档" % days, 0
    credits, redeemed, notes = 0, 0, []
    for tier, _ in unlocked:
        r = call(client, "POST", "/v2/activity/growth/redeem",
                 {"tier": tier, "client_token": "redeem-" + uuid.uuid4().hex})
        if r.status in (409, 403):
            notes.append("%s 已兑或不够" % tier)
            continue
        if r.status >= 400 or code_of(r.payload) not in (0, None):
            notes.append("%s 失败" % tier)
            continue
        granted = first_credit(r.payload)
        credits += granted
        redeemed += 1
        notes.append("%s +%s" % (tier, granted))
    return ("claimed" if redeemed else "ok"), "%s 档兑换：%s" % (redeemed, "、".join(notes)), credits


# ---------------------------------------------------------------------------
# 3. 旅行
# ---------------------------------------------------------------------------
def depart_next(client):
    cfg = call(client, "GET", "/v2/activity/growth/buddy/travel/config")
    locations = dig(cfg.payload, "locations") or []
    if not locations:
        return {"error": "旅行配置里没有可选地点"}
    rejected = []
    for place in locations[:DEPART_ATTEMPTS]:
        if not isinstance(place, dict):
            continue
        r = call(client, "POST", "/v2/activity/growth/buddy/travel/depart",
                 {"location_id": place.get("id")})
        if r.status < 400:
            loc = dig(r.payload, "location") or {}
            name = (loc.get("name") if isinstance(loc.get("name"), str) and loc.get("name", "").strip() else None) \
                or place.get("name") or place.get("id")
            hours = num(dig(r.payload, "duration_hours"))
            if hours is None:
                hours = num(loc.get("duration_hours"))
            return {"place": name, "hours": hours}
        msg = str((r.payload or {}).get("msg") or (r.payload or {}).get("message") or r.text or "")
        if r.status == 429 or "daily limit" in msg.lower():
            return {"limit": True}
        if "already traveling" in msg.lower():
            return {"inflight": True}
        if "location not available" in msg.lower():
            rejected.append(str(place.get("name") or place.get("id")))
            continue
        return {"error": "派新行程失败：HTTP %s %s" % (r.status, msg[:100])}
    return {"error": "派新行程失败：%s 都不可用" % "、".join(rejected)}


def travel_finish(departed, prefix, reward=0):
    if departed.get("error"):
        return "error", ("%s，但%s" % (prefix, departed["error"]) if prefix else departed["error"]), reward
    if departed.get("limit"):
        return "inactive", ("%s，今日旅行次数已用尽" % prefix if prefix else "今日旅行次数已用尽"), reward
    if departed.get("inflight"):
        return "claimed", ("%s，已在旅途中" % prefix if prefix else "已在旅途中，到站礼物明天再领"), reward
    note = "新行程已派 → %s%s" % (
        departed.get("place") or "?",
        "（%s 小时后回）" % departed["hours"] if departed.get("hours") else "")
    return "claimed", ("%s，%s" % (prefix, note) if prefix else note), reward


def step_travel(client):
    r = call(client, "GET", "/v2/activity/growth/buddy/travel/status")
    if is_auth_fail(r):
        return "login_required", "旅行状态被拒", 0
    state = dig(r.payload, "state")
    if state == "arrived":
        claimed = call(client, "POST", "/v2/activity/growth/buddy/travel/claim", {})
        reward = num(dig(claimed.payload, "reward_credit"))
        if claimed.status >= 400 or reward is None:
            return "error", "到站礼物领取失败（HTTP %s），本次不派新行程" % claimed.status, 0
        departed = depart_next(client)
        return travel_finish(departed, "到站礼物 +%s" % reward, reward)
    if state == "traveling":
        return "claimed", "旅行在途中，到站礼物明天再领", 0
    if dig(r.payload, "daily_limit_reached"):
        return "inactive", "今日旅行次数已用尽", 0
    departed = depart_next(client)
    return travel_finish(departed, "", 0)


# ---------------------------------------------------------------------------
# 4. 盲盒
# ---------------------------------------------------------------------------
def step_blindbox(client):
    r = call(client, "GET", "/v2/activity/growth/buddy/quota")
    if is_auth_fail(r):
        return "login_required", "盲盒额度查询被拒", 0
    affordable = num(dig(r.payload, "affordable")) or 0
    if affordable == 0:
        return "ok", "能量不够开盲盒", 0
    cap = num(dig(r.payload, "max_open_count")) or OPENS_PER_ROUND
    want = int(min(affordable, cap, OPENS_PER_ROUND))
    opened, credits, labels = 0, 0, []
    for _ in range(want):
        o = call(client, "POST", "/v2/activity/growth/buddy/open", {"count": 1})
        if o.status >= 400 or code_of(o.payload) not in (0, None):
            break
        items = dig(o.payload, "results") or []
        if isinstance(items, list):
            credits += sum(first_credit(o.payload, it if isinstance(it, dict) else {}) for it in items)
            for it in items:
                if not isinstance(it, dict):
                    continue
                inst = it.get("instance") or {}
                tpl = it.get("template") or {}
                name = inst.get("name") or tpl.get("name")
                if isinstance(name, str) and name.strip():
                    rarity = inst.get("rarity") or tpl.get("rarity")
                    labels.append("%s(%s)" % (name.strip(), rarity) if rarity else name.strip())
        opened += 1
    if opened == 0:
        return "error", "有 %s 个额度但第一发就没成（响应异常）" % affordable, 0
    left = affordable - opened
    msg = "开 %s 个 +%s%s%s" % (
        opened, credits, "：" + "、".join(labels) if labels else "",
        "，还能开 %s 个下一轮再开" % left if left > 0 else "")
    return ("partial" if left > 0 else "claimed"), msg, credits


# ---------------------------------------------------------------------------
# 5. 抽奖
# ---------------------------------------------------------------------------
def step_lottery(client):
    r = call(client, "GET", "/v2/activity/growth/lottery/chances")
    if is_auth_fail(r):
        return "login_required", "抽奖次数查询被拒", 0
    balance = num(dig(r.payload, "balance")) or 0
    if balance == 0:
        return "ok", "没有抽奖机会", 0
    want = int(min(balance, DRAWS_PER_ROUND))
    drew, credits, named, blank = 0, 0, [], 0
    for _ in range(want):
        d = call(client, "POST", "/v2/activity/growth/lottery/draw",
                 {"client_token": "draw-" + uuid.uuid4().hex})
        code = code_of(d.payload)
        if d.status >= 400 or (code is not None and code != 0):
            break
        granted = draw_credit(d.payload)
        if granted:
            credits += granted
        else:
            name = dig(d.payload, "prize_name") or dig(d.payload, "name")
            if isinstance(name, str) and name.strip():
                named.append(name.strip())
            else:
                blank += 1
        drew += 1
    if drew == 0:
        return "error", "有 %s 次机会但第一发就没成（响应异常）" % balance, 0
    left = balance - drew
    bits = []
    if named:
        bits.append("上游只回奖名：%s" % "、".join(named))
    if blank:
        bits.append("%s 次上游没回结果" % blank)
    note = "（%s）" % "；".join(bits) if bits else ""
    msg = "抽 %s 次%s%s%s" % (
        drew, " +%s" % credits if credits else "", note,
        "，还剩 %s 次下一轮抽" % left if left > 0 else "")
    return ("partial" if left > 0 else "claimed"), msg, credits


# ---------------------------------------------------------------------------
# 6. 任务
# ---------------------------------------------------------------------------
def step_tasks(client):
    r = call(client, "GET", "/v2/activity/growth/tasks")
    if is_auth_fail(r):
        return "login_required", "任务列表被拒", 0
    tasks = [t for t in (dig(r.payload, "tasks") or []) if isinstance(t, dict)]
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    blocked, usable = [], []
    for t in tasks:
        if t.get("locked") is True:
            blocked.append("%s（未到上线时间）" % t.get("task_code"))
            continue
        ends = parse_window_end(t.get("valid_end"))
        if ends is not None and ends < now:
            blocked.append("%s（已过期）" % t.get("task_code"))
            continue
        usable.append(t)
    ready = [t for t in usable if t.get("accept_status") == "completed" and t.get("has_reward")]
    not_accepted = [t for t in usable if t.get("accept_status") == "not_accepted" and t.get("has_reward")]
    pending = [t for t in not_accepted if t.get("task_code") not in NO_ACCEPT_TASKS]

    accepted_note = ""
    if pending:
        batch = pending[:TASKS_PER_ROUND]
        a = call(client, "POST", "/activity/growth/tasks/accept",
                 {"task_codes": [t.get("task_code") for t in batch]})
        if a.status >= 400:
            accepted_note = "，接领失败 HTTP %s" % a.status
        else:
            per_item = dig(a.payload, "results")
            if isinstance(per_item, list):
                ok_n = sum(
                    1 for row in per_item
                    if isinstance(row, dict) and (
                        row.get("status") == "ok" or row.get("result") == "ok"
                        or num(dig(row, "code")) == 0))
                if ok_n < len(per_item):
                    accepted_note = "，接领 %s/%s 个成功" % (ok_n, len(per_item))
                else:
                    accepted_note = "，已接领 %s 个新任务（等完成后才能领）" % ok_n
            else:
                accepted_note = ""

    if not ready:
        msg = "没有待领的任务奖励%s%s" % (
            "，跳过 %s 个不可领的任务：%s" % (len(blocked), "、".join(blocked)) if blocked else "",
            accepted_note)
        return "ok", msg, 0

    batch = ready[:TASKS_PER_ROUND]
    claimed_n, credits, failed = 0, 0, []
    for t in batch:
        code_str = str(t.get("task_code") or "")
        c = call(client, "POST", "/activity/growth/tasks/%s/claim" % code_str)
        if c.status >= 400:
            failed.append("%s HTTP %s" % (code_str, c.status))
            continue
        if dig(c.payload, "already_claimed") is True:
            failed.append("%s 上游报已领过" % code_str)
            continue
        claimed_n += 1
        credits += num(dig(c.payload, "credit")) or 0
    if claimed_n == 0:
        return "error", "%s 个任务领取全部失败%s" % (
            len(batch), "：" + "；".join(failed) if failed else ""), 0
    left = len(ready) - claimed_n
    msg = "领到 %s 个任务奖励 +%s%s%s" % (
        claimed_n, credits, "，失败：" + "；".join(failed) if failed else "",
        "，还有 %s 个下一轮领" % left if left > 0 else "")
    return ("partial" if left > 0 else "claimed"), msg, credits


STEPS = [
    ("checkin", "每日签到", step_checkin),
    ("redeem", "连签兑换", step_redeem),
    ("travel", "旅行", step_travel),
    ("blindbox", "盲盒", step_blindbox),
    ("lottery", "抽奖", step_lottery),
    ("tasks", "任务", step_tasks),
]


def main():
    client = WBClient()
    results = []
    severe = False
    for key, label, fn in STEPS:
        try:
            status, message, credits = fn(client)
        except WBAuthError:
            raise
        except Exception as exc:
            status, message, credits = "error", "异常：%s" % str(exc)[:200], 0
        results.append({"key": key, "label": label, "status": status,
                        "message": message, "credits": credits})
        print("[%s] %s: %s" % (key, status, message))
        if key == "checkin" and status in ("error", "login_required"):
            severe = True

    total = sum(int(r["credits"] or 0) for r in results)
    lines = ["## WorkBuddy 每日签到", "", "| 步骤 | 状态 | 说明 | 积分 |", "| --- | --- | --- | --- |"]
    for r in results:
        lines.append("| %s | %s | %s | %s |" % (
            r["label"], r["status"], str(r["message"]).replace("|", "/"), r["credits"]))
    lines += ["", "本轮合计 +%s 积分" % total, "", "时间：%s" % datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S %Z")]
    summary = "\n".join(lines)
    print("\n" + summary)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(summary + "\n")
        except Exception:
            pass
    try:
        with open("/tmp/wb_daily_result.json", "w", encoding="utf-8") as f:
            json.dump({"steps": results, "total": total}, f, ensure_ascii=False)
    except Exception:
        pass
    return 1 if severe else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except WBAuthError as exc:
        print("[wb_daily] 凭据错误：%s" % exc, file=sys.stderr)
        sys.exit(1)
