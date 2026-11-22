"""卡片 Spec 的 L1 预检（ADR-026 §3.6 / RI-REQ-016）。

唯一目的：让「同一份 Spec 走哪条执行路径」得到同一个结论。

背景：`run --spec` 遇到 L1 error 会直接 `sys.exit(EX_ERROR)`。因此派发/批跑前必须先做
确定性预判：
  - 通过 → 传 `--spec`（结构化需求真正进入 Plan 与准入）；
  - 不通过 → 按卡片描述派发（保持旧行为），并留一条告警说明该修哪里——不静默降级。

此前 `web_kanban._usable_card_spec` 做了预检，而 `batch_runner.run_batch` 只判
`Path(spec_path).is_file()` 就传 `--spec`，同一份坏 Spec 在两条路径上一个降级成功、
一个 `exit(EX_ERROR)`。本模块是该判定的**唯一实现**，两个调用方共用。

边界：纯函数 + 只读（读 Spec 文件、可选读仓库文件清单），不写任何状态、不调模型。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


def usable_spec_path(
    spec_path: Any,
    repo: Any = None,
    *,
    label: str = "",
    log: Optional[logging.Logger] = None,
) -> str:
    """Spec 能否直接进 `run --spec`：存在、可解析、L1 无 error 才返回原路径。

    不合格一律返回空串（调用方按描述派发），并记一条 warning 说明原因；
    预检过程本身异常也返回空串——**预检失败不得阻断派发**。

    Args:
        spec_path: 卡片关联的 Spec 路径（可为空）
        repo: 目标仓库路径（用于 L1 的路径存在性校验；空则不校验路径）
        label: 日志定位标识（通常是 card_id）
        log: 注入的 logger（默认模块级）
    """
    _log = log or logger
    raw = str(spec_path or "").strip()
    if not raw:
        return ""
    path = Path(raw)
    if not path.is_file():
        _log.warning("[spec_gate] %s 的 spec_path 不存在: %s", label, raw)
        return ""
    try:
        from .spec import parse_spec, validate_spec_l1

        spec = parse_spec(path)
        if spec is None:
            _log.warning("[spec_gate] %s 的 Spec 解析失败: %s", label, raw)
            return ""
        repo_path = Path(repo) if repo else None
        violations = validate_spec_l1(
            spec, repo_path, anchored=(spec.spec_mode == "anchored"))
        errors = [v for v in violations if v.severity != "warning"]
        if errors:
            _log.warning(
                "[spec_gate] %s 的 Spec 未过 L1（%d 项），本次按描述派发: %s",
                label, len(errors), "; ".join(f"{v.check}:{v.message}" for v in errors[:3]),
            )
            return ""
        return str(path)
    except Exception as exc:  # noqa: BLE001 - 预检失败不得阻断派发
        _log.warning("[spec_gate] %s 的 Spec 预检异常（按描述派发）: %s", label, exc)
        return ""
