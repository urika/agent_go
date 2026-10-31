# L5 TDD 工作流（测试驱动开发，2026-10-31 落地）

> 定位：**L5＝完整验收测试对 worker 可见**，这是 TDD 的定义形态。
> 纪律边界：L5 只在**开发域**合法；评测域（swe-eval）L5 等于泄漏答案键（gold-TDD 仅作能力上限仪器）。

## 一、一句话用法

Task Spec 顶部声明 `acceptance_tests:` 指向**人写**的验收测试目录 → worker 只读可见 → 实现至测试全绿即完成。

```markdown
# Task Spec: 支持 JWT 登录

acceptance_tests: ./acc          # 人写验收测试目录（相对 spec 文件）
budget: 0.30

## 1. 目标（做什么）*
实现 JWT 登录...
```

目录布局：

```
docs/tasks/jwt-login/
├── task.md          # spec（含 acceptance_tests: ./acc）
└── acc/
    ├── tests/test_jwt.py       # 人写验收测试
    └── commands.txt            # 可选：验收命令（# 开头为注释）
```

## 二、执行链（四步，全部既有机制）

```
1. spec 解析       spec.parse_spec 读出 acceptance_tests（相对路径按 spec 目录解析）
2. 自动启用        cli 设 config.spec_test{enabled:true, provided_dir:<dir>}
3. 冻结            spec_test.freeze_from_provided —— 复制+记录（不调 LLM）
4. 注入            executor 在 worker 启动前 inject_into_worktree：
                   冻结件先行提交进 base（不属于子任务 diff）→ worker 只读可见
```

失败即 fail-open（无冻结 oracle 时降级为现状行为，不阻断任务）。

## 三、与既有约束的关系（ADR-012 四护栏不变）

| 护栏 | 本工作流下的落实 |
|---|---|
| ①冻结先于执行 | 冻结件在 worker 启动前注入并提交进 base；worker 改动在评测时剥除（`replay`） |
| ②验证命令预生成 | `commands.txt/json`（作者提供）优先；未提供则用冻结件内测试路径 |
| ③可执行 oracle 优先 | 测试全绿＝完成判据；语义评估降级 advisory |
| ④出题人≠解题人 | 测试由**需求方/工程师**写（人写），worker 只实现——L5 的合法性来源 |

## 四、与 gen-TDD 的区别（为什么 L5 可行而 gen 判负）

| | gen-TDD（已归档） | **L5 人写 TDD** |
|---|---|---|
| 测试来源 | LLM 从 spec 生成 | **人写（需求方）** |
| 关键缺口 | 生成器无法产出过绿门的测试（0/15） | 人可写出正确断言（绿门天然成立） |
| 产品形态 | ✗ 不可发布 | ✓ 标准 TDD/BDD 实践 |

gen-TDD 失败证明的是「**测试来源不能是生成器**」，不是「测试驱动无效」——L5 换掉来源即可。

## 五、观测与判读

- `meta.acceptance`：冻结件清单（文件/命令/sha256/source=task, review_channel=provided）
- run/task 记录：`spec_test` 注入结果（`injected` 文件数与 commit）
- 验收判据：冻结测试全绿 + 语义评估不违规（advisory）

## 六、边界

- 未声明 `acceptance_tests` ⇒ 行为逐字不变（`spec_test.enabled` 仍按 config 默认 false）
- 目录须含真实测试文件；空的 acc/ 会让冻结失败（fail-open → 降级）
- 测试内容对 worker 可见 = 该任务不测「盲解能力」，只测「实现能力」——引用读数时必须标注
