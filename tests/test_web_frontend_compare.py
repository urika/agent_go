"""任务对比视图（sub-1）前端标记测试。

只断言 _SPA_HTML 内联 <script>/HTML/CSS 中的关键标记与回归项（searchInput、成本总览）。
"""
import re

from agent_go.web_frontend import _SPA_HTML


def _script():
    m = re.search(r"<script>(.*)</script>", _SPA_HTML, re.S)
    assert m, "inline <script> block missing"
    return m.group(1)


class TestCompareMarkers:
    def test_compare_check_checkbox(self):
        assert "compare-check" in _SPA_HTML
        assert re.search(r'type="checkbox"[^>]*class="compare-check"', _SPA_HTML)

    def test_compare_bar_and_btn(self):
        assert re.search(r'id="compareBar"', _SPA_HTML)
        assert re.search(r'id="compareBtn"', _SPA_HTML)
        js = _script()
        assert "compareBtn" in js and "compareBar" in js

    def test_compare_card_render_functions(self):
        js = _script()
        assert re.search(r"function\s+renderCompareCard\s*\(", js)
        assert re.search(r"function\s+renderComparePair\s*\(", js)
        assert re.search(r"function\s+enterCompareView\s*\(", js)

    def test_diff_marker_warning(self):
        js = _script()
        assert "⚠" in js
        assert "cmp-diff" in js
        assert re.search(r"cmpField\s*\([^)]*diff", js)

    def test_over_select_limit_warns(self):
        js = _script()
        assert "console.warn" in js
        assert re.search(r"compareSelected\.length\s*>\s*2", js)
        # 只取最先选中的两个
        assert "compareSelected.slice(0, 2)" in js

    def test_subtask_dot_colors(self):
        js = _script()
        assert re.search(r"function\s+cmpDotColor", js)
        for color in ("green", "red", "yellow", "gray"):
            assert "dot-" + color in _SPA_HTML

    def test_uncheck_toggles_off(self):
        js = _script()
        assert "compareSelected.filter" in js
        assert "cb.checked" in js


class TestCompareRegression:
    def test_search_input_kept(self):
        assert 'id="searchInput"' in _SPA_HTML
        assert "getElementById('searchInput')" in _script()

    def test_cost_overview_kept(self):
        assert "全局成本总览" in _SPA_HTML
        assert "loadCost" in _script()
