# Spec-Anchored 真实任务验收证据（AC-017）

本目录存放 **脱敏** 的真实锚定任务验收摘要，对应需求 v1.4 §5 的 AC-017（human-check）。
摘要不是判定本身，判定仍由任务工件与 `spec_anchor_gate` 决定。

## 文件命名

```text
AC-017-<task-id>.md
```

每个任务一份，不覆盖；任务重跑请用新 task-id。

## 必填字段

```text
Task:            <task-id>
Spec-Mode:       anchored
Spec-Hash:       <当前规格哈希>
Spec-Revisions:  <旧哈希 → 新哈希，或 none>
Delivery:        <PR URL 或 merge commit>
Delivery-Commit: <冻结的任务侧 SHA>
Base-Commit:     <任务基线 SHA>
Verification:    <通过/失败的命令数量，与是否全部为当前哈希下的证据>
Scope:           <pass / violation / unknown；越界路径数量>
Revision-Check:  <修订后是否重新通过；旧快照是否仍可读>
Result:          <通过 / 阻断原因>
```

## 人工验收步骤

1. 任务以 `--spec-mode anchored` 开跑，且 `meta.spec_mode=anchored`。
2. 验证失败的任务没有被写成成功（检查 `status` 与 `accepted_delivery`）。
3. 验证通过但越界时，交付前产生 `architecture_deviation` 且门阻断。
4. 修订规格后：`spec_revisions` 有新记录，旧快照仍可按哈希读回，旧证据失效，
   重验通过后 `spec_hash_verified` 才更新。
5. 原始工件留在用户任务目录：`$AGENT_GO_DIR/<task-id>/`（缺省 `~/.agent_go/<task-id>/`），
   至少包含 `meta.json`、`spec_snapshots/<hash>.md`、`deviation.jsonl`、
   `ac_evidence/` 与交付 commit 标识。

## 禁止内容

- 任何密钥、token、订阅凭据。
- 完整运行日志或完整 diff（只写结论与路径）。
- 其他用户的私有数据。

摘要只记录本任务的事实；不得把其他任务或评测数据混入。
