# WorkBuddy 每日签到

WorkBuddy 每日自动签到与成长中心任务（GitHub Actions 版，**不依赖 Cloudflare**）。

## 做什么

- **每天 21:00**（北京时间）签到 + 成长中心：连签兑换、旅行、盲盒、抽奖、任务奖励
- **每天 00:20** 检查活跃地图：未点亮时用一条极短免费模型对话点亮；每次运行结果写入看板「自动点亮留痕」
- **每 10 分钟** 抓取限免模型每日额度并上报看板（额度无变化时不重复写 `data.json`，最多每小时刷一次时间戳）
- **漏跑守卫**：超过 40 小时没有成功运行就推飞书

签到结束后把积分 / 到期 / 限免额度写入 [`adgykun/credits-dashboard`](https://github.com/adgykun/credits-dashboard) 的 `data.json`。

## 架构（2026-12-31 起）

原先是 Cloudflare Worker + Cloudflare KV 存凭据和日志，搬到 GitHub Actions 后仍通过 KV REST API 读写，
属于历史遗留。现已彻底移除：

| 能力 | 现在怎么做 |
|---|---|
| 凭据存储 | GitHub Secret `WB_CRED`（JSON：accessToken / refreshToken / uid / expiresAt） |
| Token 自动续期 | `wb_common.py` 到期前 7 天用 refreshToken 换新票，再用 `WB_ADMIN_TOKEN` 调 GitHub API 写回 `WB_CRED` |
| 并发保护 | 三个工作流共用 `concurrency: group: workbuddy-account`，避免 refreshToken 并发轮换 |
| 运行日志 | Actions 日志 + `GITHUB_STEP_SUMMARY`；看板领取记录由 `report_credits.py` 对比积分包生成 |

不再有 KV、Worker、Wrangler、签到台管理面板。

## Secrets

| Secret | 用途 |
|---|---|
| `WB_CRED` | WorkBuddy 凭据 JSON：`{"accessToken":"eyJ...","refreshToken":"...","uid":"...","expiresAt":0}` |
| `WB_ADMIN_TOKEN` | 有 `repo` 权限的 PAT，用于续期后回写 `WB_CRED` |
| `CREDITS_DASHBOARD_TOKEN` | 读写 credits-dashboard 的 PAT（拉取 `report_credits.py`、写 `data.json`、活跃地图运行留痕） |
| `FEISHU_WEBHOOK` | 失败通知（可选） |
| `HEALTHCHECKS_URL` | 心跳上报（可选） |

## 文件

| 文件 | 说明 |
|---|---|
| `wb_common.py` | 凭据读写 / 自动续期 / 写回 GitHub Secret / 带续期重试的 API 客户端 |
| `wb_daily.py` | 每日签到 + 连签兑换 + 旅行 + 盲盒 + 抽奖 + 任务 |
| `wb_activity.py` | 活跃地图点亮（真会话单轮对话，结束即 stop） |
| `daily_guard.py` | 漏跑守卫 |
| `notify.sh` / `notify-daily.sh` | 工作流失败通知（每日一次） |

## 初始化 / 更换登录态

登录态失效时（refreshToken 过期或被吊销），重新登录 WorkBuddy 后把新的 `accessToken` / `refreshToken` / `uid`
写成 JSON 更新到 Secret `WB_CRED` 即可。下次运行会从新凭据继续自动续期。

本地调试可用 `WB_SKIP_SECRET_WRITE=1` 跳过 Secret 写回；`WB_API_BASE` / `WB_WEB_BASE` 可指向模拟服务。
