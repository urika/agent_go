"""定价快照导出模块（契约冻结用）。

从 agent_go/pricing.py 的 MODEL_PRICES 价目表导出标准化快照，供
eval_suite/contracts/ 冻结契约与下游消费（成本核算、路由校验等）。

单价形态说明：pricing.py 的 MODEL_PRICES 以「USD / 百万 tokens」计价
（字段 prompt / completion），本模块导出时统一换算为每百万 token 美元
（input_per_mtok / output_per_mtok）；若未来上游改为每 token 或每千
token 计价，需同步调整 _to_per_mtok 的换算系数。

重新导出方法（re-export）：
    当 pricing.py 价目表变更后，运行：

        python -m agent_go.pricing_contracts

    该 __main__ 入口会将最新快照写入
    eval_suite/contracts/pricing-snapshot.json，随后提交冻结契约文件
    （git add + commit）。快照内容除 generated_at 外均为确定性输出；
    测试时可用 export_pricing_snapshot(now=...) 注入时间参数。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_go.pricing import MODEL_PRICES

__all__ = ["export_pricing_snapshot", "SNAPSHOT_VERSION", "CONTRACT_PATH"]

# 契约结构版本：字段语义变更时递增
SNAPSHOT_VERSION = 1

# 冻结契约文件路径（相对仓库根）
CONTRACT_PATH = Path(__file__).resolve().parent.parent / "eval_suite" / "contracts" / "pricing-snapshot.json"


def _to_per_mtok(value: Any) -> Optional[float]:
    """将单个价目字段换算为每百万 token 美元。

    pricing.py 当前以 USD/百万 tokens 计价，故直接透传；仅接受非负
    有限数值，其余（缺失、None、非数字、NaN/inf、负数）返回 None，
    由调用方登记 excluded。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 子类，显式排除
        return None
    if not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
        return None
    if f < 0:
        return None
    return f


def export_pricing_snapshot(now: Optional[datetime] = None) -> Dict[str, Any]:
    """导出定价快照（纯函数，不修改 pricing.py）。

    Args:
        now: 生成时间（UTC）；缺省取当前时间。测试可注入固定时间。

    Returns:
        {
          "version": int,            # 契约结构版本
          "generated_at": str,       # ISO-8601 UTC 时间戳
          "models": {model_name: {"input_per_mtok": float,
                                  "output_per_mtok": float}},
          "excluded": [{"model": str, "reason": str}, ...],  # 容错跳过登记
        }

    缺失或无法解析的字段容错跳过：单字段缺失只跳过该字段方向；
    两个方向都不可用的模型整体进入 excluded（含模型名与原因）。
    """
    if now is None:
        now = datetime.now(timezone.utc)
    models: Dict[str, Dict[str, float]] = {}
    excluded: List[Dict[str, str]] = []

    for name, prices in MODEL_PRICES.items():
        if not isinstance(prices, dict):
            excluded.append({"model": name, "reason": "价目条目不是 dict"})
            continue
        reasons: List[str] = []
        entry: Dict[str, float] = {}
        in_price = _to_per_mtok(prices.get("prompt"))
        out_price = _to_per_mtok(prices.get("completion"))
        if in_price is None:
            reasons.append("prompt 缺失或无法解析")
        else:
            entry["input_per_mtok"] = in_price
        if out_price is None:
            reasons.append("completion 缺失或无法解析")
        else:
            entry["output_per_mtok"] = out_price
        if not entry:  # 两个方向都不可用 → 整体排除
            excluded.append({"model": name, "reason": "；".join(reasons)})
        else:
            models[name] = entry

    return {
        "version": SNAPSHOT_VERSION,
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "models": models,
        "excluded": excluded,
    }


def main() -> int:
    """__main__ 入口：将快照写入冻结契约文件。"""
    snapshot = export_pricing_snapshot()
    CONTRACT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONTRACT_PATH, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(f"已写入 {CONTRACT_PATH}（{len(snapshot['models'])} 个模型，"
          f"excluded {len(snapshot['excluded'])} 个）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
