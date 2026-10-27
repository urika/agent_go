#!/usr/bin/env python3
"""pi agent 的 z.ai 直连（zai-global provider）配置守护工具。

背景（2026-10-22，spec §8 重跑 #3）：pi 的 zai-global provider 曾被并行会话从
~/.pi/agent/models.json 删除，导致 pi 臂秒败（provider 不存在）。本工具把该配置
变成**可复现、可校验、可修复**的资产：

  check    校验 ~/.pi/agent/models.json 的 zai-global 条目（形状/密钥/模型/上限）
  repair   幂等重建该条目（密钥取 ${ZAI_API_KEY}：环境变量 → ~/.zshrc；先备份）
  probe    真机端到端探针（跑一次 `pi -p --model zai-global/glm-5.3-flash`，人工触发用）

用法：
  python3 tools/pi_zai_setup.py check
  python3 tools/pi_zai_setup.py repair [--models-json <path>]
  python3 tools/pi_zai_setup.py probe

设计约束：stdlib only；repair 不删除既有 provider（增量）；密钥不打印。
z.ai 硬限：maxTokens ≤ 131072（超出 → 400 code=1210，dsh 侧已实测）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MODELS_JSON = Path("~/.pi/agent/models.json").expanduser()
PROVIDER_ID = "zai-global"
BASE_URL = "https://api.z.ai/api/anthropic"
ZHIPUAI_BASE_URL = "https://open.bigmodel.cn/api/anthropic"  # 国内 Coding Plan（bigmodel.cn）
ZHIPUAI_KEY_ENV = "ZHIPUAI_API_KEY"
MODEL_ID = "glm-5.3-flash"
ZAI_MAX_TOKENS = 131072          # z.ai 硬限（超出 400 code=1210）
CONTEXT_WINDOW = 131072
KEY_ENV = "ZAI_API_KEY"
ZSHRC = Path("~/.zshrc").expanduser()

REQUIRED_FIELDS = {
    "api": "anthropic-messages",
    "baseUrl": BASE_URL,
    "authHeader": True,
}


def load_models_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def save_models_json(path: Path, data: Dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def resolve_api_key(env: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
    """取 ZAI_API_KEY：环境变量优先，回退 ~/.zshrc 的 export 行。返回 (key, 来源)。"""
    env = env if env is not None else dict(os.environ)
    key = env.get(KEY_ENV, "").strip()
    if key:
        return key, "env"
    if ZSHRC.is_file():
        m = re.search(rf"^export {KEY_ENV}=(.+)$", ZSHRC.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip().strip('"').strip("'"), "~/.zshrc"
    return "", ""


def check_provider(data: Dict[str, Any]) -> List[str]:
    """校验 zai-global 条目；返回问题列表（空=通过）。纯函数，供测试。"""
    problems: List[str] = []
    provs = data.get("providers")
    if not isinstance(provs, dict):
        return [f"models.json 缺 providers 对象（现类型 {type(provs).__name__}）"]
    entry = provs.get(PROVIDER_ID)
    if not isinstance(entry, dict):
        return [f"缺 provider {PROVIDER_ID!r}（pi 臂会因未知模型秒败）"]
    for field, want in REQUIRED_FIELDS.items():
        got = entry.get(field)
        if got != want:
            problems.append(f"{PROVIDER_ID}.{field} = {got!r}，应为 {want!r}")
    api_key = entry.get("apiKey", "")
    if not isinstance(api_key, str) or not api_key.strip():
        problems.append(f"{PROVIDER_ID}.apiKey 缺失（repair 可从 ${KEY_ENV} 重建）")
    models = entry.get("models")
    if not isinstance(models, list) or not models:
        problems.append(f"{PROVIDER_ID}.models 为空")
    else:
        glm = next((m for m in models if isinstance(m, dict) and m.get("id") == MODEL_ID), None)
        if glm is None:
            problems.append(f"{PROVIDER_ID}.models 缺 {MODEL_ID}")
        else:
            mt = glm.get("maxTokens")
            if isinstance(mt, int) and mt > ZAI_MAX_TOKENS:
                problems.append(
                    f"{MODEL_ID}.maxTokens={mt} 超 z.ai 硬限 {ZAI_MAX_TOKENS}（会 400 code=1210）")
            if not isinstance(mt, int) or mt < 1:
                problems.append(f"{MODEL_ID}.maxTokens 非法：{mt!r}")
    return problems


def build_entry(api_key: str, source_models: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """构造规范 zai-global 条目；模型规格优先从 pi 自带 models-store 抄（保持官方字段）。"""
    model_def: Dict[str, Any] = {
        "id": MODEL_ID, "name": "GLM 5.3 Flash (z.ai direct)",
        "contextWindow": CONTEXT_WINDOW, "maxTokens": ZAI_MAX_TOKENS,
    }
    store = Path("~/.pi/agent/models-store.json").expanduser()
    if source_models is None and store.is_file():
        try:
            sdata = json.loads(store.read_text(encoding="utf-8"))
            source_models = (sdata.get("zai") or {}).get("models")
        except (json.JSONDecodeError, OSError):
            source_models = None
    if source_models:
        glm = next((m for m in source_models if isinstance(m, dict) and m.get("id") == MODEL_ID), None)
        if glm:
            model_def = dict(glm)
            model_def["id"] = MODEL_ID
            model_def["maxTokens"] = min(int(glm.get("maxTokens") or ZAI_MAX_TOKENS), ZAI_MAX_TOKENS)
    return {
        "api": REQUIRED_FIELDS["api"],
        "apiKey": api_key,
        "authHeader": True,
        "baseUrl": BASE_URL,
        "models": [model_def],
    }


def build_zhipuai_entry(api_key: str) -> Dict[str, Any]:
    """构造 zhipuai-coding（bigmodel.cn 国内）条目。"""
    return {
        "api": "anthropic-messages",
        "apiKey": api_key,
        "authHeader": True,
        "baseUrl": ZHIPUAI_BASE_URL,
        "models": [{
            "id": MODEL_ID,
            "name": "GLM 5.3 Flash (bigmodel.cn)",
            "contextWindow": CONTEXT_WINDOW,
            "maxTokens": ZAI_MAX_TOKENS,
        }],
    }


def repair(path: Path = DEFAULT_MODELS_JSON, env: Optional[Dict[str, str]] = None,
           now: Optional[str] = None) -> List[str]:
    """幂等重建 zai-global（不触碰其他 provider）；返回执行的动作日志。"""
    actions: List[str] = []
    key, src = resolve_api_key(env)
    if not key:
        return [f"abort: 找不到 {KEY_ENV}（环境变量与 ~/.zshrc 均无）"]
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        save_models_json(path, {"providers": {PROVIDER_ID: build_entry(key)}})
        return [f"created {path}", f"added provider {PROVIDER_ID} (key from {src})"]
    data = load_models_json(path)
    provs = data.setdefault("providers", {})
    if PROVIDER_ID in provs:
        stamp = (now or time.strftime("%Y%m%d-%H%M%S"))
        backup = path.with_name(path.name + f".bak-workerT-{stamp}")
        shutil.copy2(path, backup)
        actions.append(f"backup -> {backup.name}")
    provs[PROVIDER_ID] = build_entry(key)
    # 国内通道（zhipuai-coding）：有 ZHIPUAI_API_KEY 时一并写入
    zkey, zsrc = resolve_api_key(
        {**(env or {}), KEY_ENV: ""})  # 屏蔽 ZAI key，查 ZHIPUAI key
    zhipuai_env = {"ZHIPUAI_API_KEY": (env or {}).get("ZHIPUAI_API_KEY", "")} if env else {}
    zkey2, zsrc2 = resolve_api_key(zhipuai_env) if zhipuai_env else ("", "")
    # 直接从环境取
    zkey2 = (env or {}).get(ZHIPUAI_KEY_ENV, "") if env else ""
    if not zkey2:
        import re as _re
        if ZSHRC.is_file():
            m = _re.search(rf"^export {ZHIPUAI_KEY_ENV}=(.+)$",
                          ZSHRC.read_text(encoding="utf-8"), _re.M)
            if m:
                zkey2 = m.group(1).strip().strip('"').strip("'")
    if zkey2:
        provs["zhipuai-coding"] = build_zhipuai_entry(zkey2)
        actions.append(f"wrote provider zhipuai-coding (bigmodel.cn, key from {ZHIPUAI_KEY_ENV})")
    save_models_json(path, data)
    actions.append(f"wrote provider {PROVIDER_ID} (key from {src})")
    return actions


def probe(timeout: int = 90) -> int:
    """真机端到端探针：pi 一次直连调用应答 OK（需本机 pi CLI，人工触发）。"""
    pi = shutil.which("pi")
    if not pi:
        print("probe: pi CLI 未安装", file=sys.stderr)
        return 2
    cmd = [pi, "-p", "--model", f"{PROVIDER_ID}/{MODEL_ID}", "Reply with exactly: OK"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    except subprocess.TimeoutExpired:
        print(f"probe: 超时（{timeout}s）", file=sys.stderr)
        return 124
    out = (proc.stdout or "").strip()
    ok = proc.returncode == 0 and "OK" in out
    print(f"probe: {'PASS' if ok else 'FAIL'} (rc={proc.returncode}, 输出尾部: {out[-80:]!r})")
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["check", "repair", "probe"])
    ap.add_argument("--models-json", default=str(DEFAULT_MODELS_JSON))
    args = ap.parse_args(argv)
    path = Path(args.models_json).expanduser()

    if args.cmd == "probe":
        return probe()

    if args.cmd == "repair":
        for line in repair(path=path):
            print(f"[repair] {line}")
        # repair 后立即复检
    if not path.is_file():
        print(f"[check] {path} 不存在（先跑 repair）")
        return 1
    problems = check_provider(load_models_json(path))
    for p in problems:
        print(f"[check] ✗ {p}")
    if not problems:
        print(f"[check] ✓ zai-global 配置有效（{MODEL_ID} 直连就绪）")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
