"""Spec-Anchored 第一刀：不可变快照与规范指针（REQ-005/019）。

对应需求 v1.4 §3.3、§5 AC-009（开跑前半段）/ AC-018。
第二刀的门语义（spec_hash_verified）不在本文件断言。
"""

import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.spec import (
    SpecSnapshotError,
    canonical_snapshot_relpath,
    load_spec_snapshot,
    spec_bytes_hash,
    write_spec_snapshot,
)


def _meta(spec_hash: str, pointer: str) -> dict:
    return {"spec_hash": spec_hash, "spec_snapshot": pointer}


def test_snapshot_and_verified_field(tmp_path):
    """AC-009（开跑前半段）：快照按原始字节寻址；字节与哈希不一致时事实层失败。"""
    data = "# Spec\n\n内容一\r\n".encode("utf-8")
    spec_hash, relpath = write_spec_snapshot(tmp_path, data)

    assert spec_hash == hashlib.sha256(data).hexdigest()
    assert relpath == f"spec_snapshots/{spec_hash}.md"
    assert (tmp_path / relpath).read_bytes() == data
    assert spec_bytes_hash(data) == spec_hash

    ok = load_spec_snapshot(tmp_path, _meta(spec_hash, relpath))
    assert ok["ok"] is True and ok["data"] == data

    # 字节被改写（模拟快照污染）=> 失败，而非静默采用
    (tmp_path / relpath).write_bytes(b"tampered")
    bad = load_spec_snapshot(tmp_path, _meta(spec_hash, relpath))
    assert bad["ok"] is False
    assert "哈希" in bad["reason"]


def test_snapshot_write_is_idempotent_and_immutable(tmp_path):
    """同哈希已存在则不得改写：一致即命中，不一致抛错。"""
    data = b"same bytes"
    spec_hash, relpath = write_spec_snapshot(tmp_path, data)
    again = write_spec_snapshot(tmp_path, data)
    assert again == (spec_hash, relpath)

    # 人为把该文件改成另一种字节（哈希不再匹配文件名）=> 拒绝覆盖
    (tmp_path / relpath).write_bytes(b"different")
    with pytest.raises(SpecSnapshotError):
        write_spec_snapshot(tmp_path, data)


def test_snapshot_pointer_must_be_canonical(tmp_path):
    """AC-018：指针不是规范相对路径、或指向符号链接时事实层失败。"""
    data = b"# Spec\n"
    spec_hash, relpath = write_spec_snapshot(tmp_path, data)

    # 1) 非规范指针（历史单文件副本）
    legacy = tmp_path / "spec_snapshot.md"
    legacy.write_bytes(data)
    assert load_spec_snapshot(tmp_path, _meta(spec_hash, "spec_snapshot.md"))["ok"] is False

    # 2) 绝对路径 / 相对穿越
    assert load_spec_snapshot(
        tmp_path, _meta(spec_hash, str(tmp_path / relpath)))["ok"] is False
    assert load_spec_snapshot(
        tmp_path, _meta(spec_hash, f"../{relpath}"))["ok"] is False

    # 3) 符号链接（把权威文件名指向别处）
    real = tmp_path / relpath
    real.unlink()
    outside = tmp_path / "outside.md"
    outside.write_bytes(data)
    real.symlink_to(outside)
    result = load_spec_snapshot(tmp_path, _meta(spec_hash, relpath))
    assert result["ok"] is False
    assert "符号链接" in result["reason"]


def test_snapshot_hash_must_be_hex64(tmp_path):
    """spec_hash 非 64 位小写十六进制即失败（不信任 meta 自由填写）。"""
    assert load_spec_snapshot(tmp_path, _meta("", ""))["ok"] is False
    assert load_spec_snapshot(tmp_path, _meta("ABC", "spec_snapshots/abc.md"))["ok"] is False
    with pytest.raises(ValueError):
        canonical_snapshot_relpath("../escape")
