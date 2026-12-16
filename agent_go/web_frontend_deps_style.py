# -*- coding: utf-8 -*-
"""依赖图 CSS 样式模块（ISSUE 拆分切面：样式与渲染分离）。

提供 DEPS_GRAPH_CSS 常量：依赖图容器、分层行、节点卡片、状态徽标与
依赖缩进/箭头符号的纯 CSS 文本。类名约定与渲染模块一致：
容器 .deps-graph、层 .deps-level、节点 .deps-node、状态 .deps-status-*。
"""

DEPS_GRAPH_CSS: str = """
/* 依赖图容器 */
.deps-graph {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
  font-family: -apple-system, "Segoe UI", sans-serif;
  font-size: 14px;
}

/* 每层一行 */
.deps-level {
  display: flex;
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 0;
  border-bottom: 1px dashed #d0d7de;
}
.deps-level:last-child {
  border-bottom: none;
}
.deps-level-label {
  min-width: 96px;
  font-weight: 600;
  color: #57606a;
}

/* 节点卡片 */
.deps-node {
  display: inline-flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 12px;
  border: 1px solid #d0d7de;
  border-radius: 6px;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.deps-node-id {
  font-weight: 600;
  color: #24292f;
}

/* 状态徽标 */
.deps-status {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.6;
}
.deps-status-completed {
  background: #dafbe1;
  color: #1a7f37;
}
.deps-status-running {
  background: #ddf4ff;
  color: #0969da;
}
.deps-status-failed {
  background: #ffebe9;
  color: #cf222e;
}
.deps-status-pending {
  background: #eaeef2;
  color: #57606a;
}

/* 依赖缩进与箭头符号 */
.deps-deps {
  margin: 0;
  padding-left: 16px;
  list-style: none;
  color: #57606a;
}
.deps-deps li {
  position: relative;
  padding-left: 18px;
}
.deps-deps li::before {
  content: "->";
  position: absolute;
  left: 0;
  color: #8c959f;
}
"""
