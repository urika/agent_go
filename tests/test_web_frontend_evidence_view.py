# -*- coding: utf-8 -*-
"""交付证据前端只读视图测试（ADR-025 Spec-Anchored 交付门投影，H-A API 的 UI 缺口）。

覆盖 _SPA_HTML 内嵌标记与渲染函数关键结构：
  - gate_ok 徽标（ev-badge ev-ok / ev-bad）；
  - AC 进度（declarations 对 evidence 比，ev-ac / ev-ac-fill）；
  - 交付证据明细行（delivery_commit / recorded_at，ev-table）；
  - gate_failures 逐条红色（ev-fail）；
  - 任务列表/详情页入口（仅锚定任务显示，spec_anchored 门控）；
  - 纯前端约束：无新后端端点（不新增 /api/ 路由）。

测试相互独立、可重复。
"""
import re

from agent_go.web_frontend import _SPA_HTML


def _script():
    m = re.search(r"<script>(.*)</script>", _SPA_HTML, re.S)
    assert m, "inline <script> block missing"
    return m.group(1)


# ---------------------------------------------------------------------------
# 1) 渲染函数存在性与关键标记
# ---------------------------------------------------------------------------

class TestRenderFunctionMarkers:
    def test_render_evidence_panel_exists(self):
        js = _script()
        assert re.search(r"function\s+renderEvidencePanel\s*\(", js)

    def test_gate_ok_badge_markers(self):
        js = _script()
        # gate_ok 徽标：通过/未通过两态
        assert "交付门通过" in js
        assert "交付门未通过" in js
        # ev-ok / ev-bad 两态 class
        assert "ev-ok" in js and "ev-bad" in js

    def test_ac_progress_markers(self):
        js = _script()
        # AC 进度：declarations 对 evidence 比
        assert "ev-ac" in js
        assert "ac_declarations" in js and "ac_evidence" in js
        # 进度条填充
        assert "ev-ac-fill" in js

    def test_scope_change_count_marker(self):
        js = _script()
        assert "scope_changed_paths" in js
        assert "scope_status" in js

    def test_delivery_evidence_detail_rows(self):
        js = _script()
        # 交付证据明细：commit / 时间
        assert "delivery_commit" in js
        assert "recorded_at" in js
        assert "ev-table" in js

    def test_gate_failures_red_list(self):
        js = _script()
        # gate_failures 逐条红色
        assert "gate_failures" in js
        assert "ev-fail" in js
        # 红色 class 在 CSS 中定义
        assert ".ev-fail" in _SPA_HTML
        assert "var(--red)" in _SPA_HTML

    def test_load_and_toggle_functions(self):
        js = _script()
        assert re.search(r"function\s+loadEvidencePanel\s*\(", js)
        assert re.search(r"function\s+toggleEvidencePanel\s*\(", js)
        assert re.search(r"function\s+openEvidencePanel\s*\(", js)

    def test_api_endpoint_used(self):
        js = _script()
        # 复用既有只读端点，不新增后端
        assert "/delivery-evidence" in js


# ---------------------------------------------------------------------------
# 2) 入口链接（仅锚定任务显示）
# ---------------------------------------------------------------------------

class TestEntryLinks:
    def test_task_list_entry_gated_by_spec_anchored(self):
        js = _script()
        # 任务列表入口：仅 spec_anchored 任务显示
        assert "spec_anchored" in js
        assert "📦 证据" in js
        # 入口调用 openEvidencePanel
        assert "openEvidencePanel" in js

    def test_task_detail_entry_gated(self):
        js = _script()
        # 详情页入口：仅锚定任务显示
        assert "evEntry" in js or "toggleEvidencePanel" in js
        assert "交付证据" in js

    def test_ev_panel_container_exists(self):
        # 详情展开区含 evPanel 容器
        assert 'id="evPanel"' in _SPA_HTML


# ---------------------------------------------------------------------------
# 3) 纯前端约束：无新后端端点
# ---------------------------------------------------------------------------

class TestNoNewBackend:
    def test_no_new_api_route_in_handler(self):
        # 交付证据端点复用既有 web_ops.api_delivery_evidence，
        # web_handler 不新增 /api/ 路由（纯前端视图）
        import agent_go.web_handler as wh
        src = open(wh.__file__, encoding="utf-8").read()
        # 既有端点存在
        assert "delivery-evidence" in src
        # 不新增额外 delivery-evidence 路由（仅 1 处）
        assert src.count("delivery-evidence") == 1


# ---------------------------------------------------------------------------
# 4) 回归：既有 SPA 标记未被破坏
# ---------------------------------------------------------------------------

class TestRegression:
    def test_search_input_kept(self):
        assert 'id="searchInput"' in _SPA_HTML

    def test_task_row_render_kept(self):
        js = _script()
        assert re.search(r"function\s+renderTasks\s*\(", js)
        assert "task-row" in js

    def test_toggle_task_kept(self):
        js = _script()
        assert re.search(r"function\s+toggleTask\s*\(", js)

    def test_review_panel_kept(self):
        assert 'id="reviewPanel"' in _SPA_HTML
