# 定价快照契约（pricing-snapshot.json）

## 用途

`eval_suite/contracts/pricing-snapshot.json` 是机器可读的定价契约，由 `agent_go/pricing_contracts.py` 从 `agent_go/pricing.py` 的 `MODEL_PRICES` 导出，供下游消费（成本核算、路由校验、eval 门禁等）。单价统一为「USD / 百万 tokens」，字段为 `input_per_mtok` / `output_per_mtok`。

## 何时重新导出

`pricing.py` 价目表变更后必须重新导出，否则守卫测试会因契约漂移而失败。

## 重新导出命令

```bash
python -m agent_go.pricing_contracts
```

该 `__main__` 入口将最新快照写入 `eval_suite/contracts/pricing-snapshot.json`，随后提交冻结契约文件（`git add` + `git commit`）。

## 提交规范

- 契约文件与 `pricing.py` 变更在同一提交或紧随其后提交，保证不漂移。
- 快照除 `generated_at` 外均为确定性输出；测试时可用 `export_pricing_snapshot(now=...)` 注入固定时间。
- 契约结构字段语义变更时递增 `version`（`SNAPSHOT_VERSION`）。

## excluded 的含义

`excluded` 登记容错跳过的模型：价目条目非 dict，或 `prompt`/`completion` 两方向均缺失/无法解析（缺失、None、非数字、NaN/inf、负数）的模型整体进入 `excluded`（含模型名与原因）。单字段缺失只跳过该字段方向。

## 守卫测试防漂移

守卫测试（防漂移机制）比对 `MODEL_PRICES` 实时导出结果与冻结契约文件：价目变更未重新导出 → 测试失败，强制开发者走重新导出流程；契约文件缺失 → 测试跳过（沿用仓内 skip-if-missing 先例）。
