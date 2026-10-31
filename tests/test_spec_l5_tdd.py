"""L5 TDD（2026-10-31）：Spec `acceptance_tests:` → 自动启用 spec_test 并设 provided_dir。

链路：spec 解析元数据 → cli 注入 config.spec_test{enabled,provided_dir}
→ freeze_from_provided（复制+记录）→ executor inject_into_worktree（只读可见）。
本测覆盖解析与配置接线两层（不依赖 LLM/网络）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_go.spec import parse_spec  # noqa: E402


_SPEC = """# 任务标题

acceptance_tests: ./acc

## 1. 目标
实现 foo

## 2. 动机
bar

## 3. 范围
只改 foo.py

## 4. 约束
无

## 5. 验收标准
foo 行为正确

## 6. 参考资料
无

## 7. 已知风险
无
"""


class AcceptanceTestsParseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))

    def _write(self, text):
        p = Path(self.tmp) / "task.md"
        p.write_text(text, encoding="utf-8")
        return p

    def test_parsed_from_metadata(self):
        """`acceptance_tests: ./acc` 被解析为字段值。"""
        spec = parse_spec(self._write(_SPEC))
        self.assertEqual(spec.acceptance_tests, "./acc")

    def test_absolute_path_parsed(self):
        spec = parse_spec(self._write(
            _SPEC.replace("./acc", "/abs/path/acc")))
        self.assertEqual(spec.acceptance_tests, "/abs/path/acc")

    def test_inline_comment_stripped(self):
        spec = parse_spec(self._write(
            _SPEC.replace("./acc", "./acc  # 人写验收测试")))
        self.assertEqual(spec.acceptance_tests, "./acc")

    def test_placeholder_empty(self):
        """占位行（仅注释）不启用 TDD。"""
        spec = parse_spec(self._write(
            _SPEC.replace("acceptance_tests: ./acc",
                          "acceptance_tests:  # 可选：人写测试目录")))
        self.assertEqual(spec.acceptance_tests, "")

    def test_absent_empty(self):
        """未声明 ⇒ 空（行为不变）。"""
        spec = parse_spec(self._write(_SPEC.replace("acceptance_tests: ./acc\n", "")))
        self.assertEqual(spec.acceptance_tests, "")


class ProvidedDirFreezeTest(unittest.TestCase):
    """acceptance_tests 指向的目录能被 freeze_from_provided 消费（端到端骨架）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))

    def test_freeze_from_provided_dir(self):
        import logging
        from agent_go import spec_test
        acc = Path(self.tmp) / "acc"
        (acc / "tests").mkdir(parents=True)
        (acc / "tests" / "test_foo.py").write_text(
            "def test_foo():\n    assert True\n", encoding="utf-8")
        (acc / "commands.txt").write_text(
            "# 注释\npython3 -m pytest tests/test_foo.py -q\n", encoding="utf-8")
        task_dir = Path(self.tmp) / "task"
        task_dir.mkdir()
        cfg = {"spec_test": {"enabled": True, "provided_dir": str(acc)}}
        m = spec_test.freeze_from_provided(
            task_dir, cfg, logging.getLogger("t"))
        self.assertIsNotNone(m, "冻结应成功")
        self.assertTrue(any("test_foo.py" in f["path"] for f in m["files"]))
        self.assertEqual(len(m["commands"]), 1, "注释行不得进入命令集")
        self.assertEqual(m["review_channel"], "provided")


if __name__ == "__main__":
    unittest.main()
