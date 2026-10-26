# 无效批次归档（2026-10-27 00:5x）

U1 正式锦标赛 zai-decision-1027 首跑止损：ZAI_API_KEY 对应 z.ai API 按量账户 429（code 1113 Insufficient balance）——planner（OpenAI 兼容端点）与 pi 臂（zai-global 同 API 通道）全部打不通，三臂必全灭。
10-22 smoke-b5b6 有效是因 opencode 走 coding plan 订阅通道（不吃 API 余额）。
重跑条件（二选一）：①ZAI API 账户充值；②planner/pi 臂改走 coding plan 通道（anthropic 兼容端点，需确认套餐 key 形态）。
本批唯一产物：pi 臂 20 条全灭记录（10 任务×2，plan 降级后 worker 0 token）。
