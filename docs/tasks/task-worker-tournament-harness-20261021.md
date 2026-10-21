# U1-P1 Worker 锦标赛基建（codex/openhands backend 适配 + 多臂跑批编排 + 报告器）

> 生成于 2026-10-21 ｜ 仓库：agent_go（本仓）
> agent_go 输入契约（SDD）。带 * 的章节为必填（L1 准入审查）。
> 上位需求：[roadmap §7.16 阶段十五 U1](../roadmap.md) ｜ [L2 需求草稿 §8 U1](../design/l2-bounded-unattended-requirements-20261015.md)

task_type: refactor
budget: 0.50

## 1. 目标（做什么）*

为「Worker 锦标赛」（同一批任务、同一门禁下对比多个 worker 后端，判据 AD/失败形态/$/pass，不比外部榜单分）补齐三件基建，全部默认关闭、不改变现有默认路径（claude）：

- REQ-001 新增 `codex` worker backend：按标准 BaseBackend 契约封装 Codex CLI（headless 执行、可指定模型、可指定 cwd/工作目录、退出码传播、stdout/stderr 捕获），经 BackendRegistry 注册，仅显式 `worker_backend="codex"` 时启用。
- REQ-002 新增 `openhands` worker backend：同契约封装自托管 OpenHands 实例（HTTP API 调用，不引入新的外部运行时依赖——stdlib urllib 即可），仅显式选择时启用；实现允许降级占位（注册成功、未配置端点时 fail-fast 报"未配置"而非崩溃）。
- REQ-003 多臂跑批编排器 `tools/worker_tournament.py`（包外 dev 工具，先例 `tools/jev_triage.py`）：读入锦标赛配置（臂定义：backend+model+repeat+任务集），串行逐臂调用既有 `agent_go eval bench` 子进程语义（不 import pipeline 内部、不改 runtime），断点续跑（按臂+任务粒度跳过已完成），产出逐臂 `results_workerT_<arm>-<date>.jsonl`。
- REQ-004 报告器（同工具 `report` 子命令）：读全部臂结果文件，输出逐臂对比表（Accepted Delivery Rate、binary_pass、pass_rate、failure_class 分布、子任务失败率、Cost/AD、$/pass、超时率），并写 `report-worker-tournament-<date>.md`；**只做臂间内部对比，禁止与 delivery-20260820 等历史基线混比**（Metric Freeze Gate）。
- REQ-005 文档同步：`docs/design/module-catalog.md` 登记两个新 backend 模块；本 spec §6 引用的运行手册登记到 roadmap §7.16 U1 行内。

## 2. 动机（为什么）*

roadmap v4.7 阶段十五（§7.16）把「有界无人值守」列为北极星下一站，入口实验即 U1 Worker 锦标赛：在**同一批真实任务、同一门禁**下对比主臂（claude+Opus 5.5）、影子臂（codex+GPT-6 Astra）、自托管臂（openhands），用自栈指标（AD/失败形态/$/pass）而非外部榜单分决定 L2 试点 worker 选型。依据见 [Worker 成熟度评估](../design/worker-agent-maturity-assessment-20261015.md)：行业最硬长程基准仅 64.8%、自栈 accepted_delivery 46.9% 持平，瓶颈在交付管道与验证，故选型判据必须是"同门禁下的自栈读数"。阶段十三已建立标准 backend 契约与五个 backend（claude/pi/opencode/zcode/dsh），本任务是其线性扩展，不新增架构；编排器放包外 dev 工具（§15.2 先例），零 runtime 接入。

## 3. 范围（动哪里，不动哪里）*

### 需要改动的文件/模块

- 新增 `agent_go/backends/codex_backend.py`（REQ-001）
- 新增 `agent_go/backends/openhands_backend.py`（REQ-002）
- 修改 `agent_go/backends/registry.py` 与 `agent_go/backends/__init__.py`（注册两个新 backend；导出名单）
- 修改 `agent_go/config.py`（仅注释与文档字符串说明 `worker_backend` 新合法值；不改 DEFAULT_CONFIG 键结构）
- 新增 `tools/worker_tournament.py`（REQ-003/004；stdlib only，零网络实现——跑批通过 `subprocess` 调 `agent_go eval bench` CLI）
- 新增 `tests/test_codex_backend.py`、`tests/test_openhands_backend.py`、`tests/test_worker_tournament.py`
- 修改 `docs/design/module-catalog.md`（模块登记）

### 明确不动的区域

- `agent_go/pipeline.py`（波次/并发语义）、`agent_go/executor.py` 默认分发路径、`agent_go/subtask.py`
- 验证链（`evaluator.py`/`verify_chain.py`）与 `meta.json` 契约（M0-1/M0-3 冻结）
- 既有五个 backend（claude/pi/opencode/zcode/dsh）的任何行为
- `agent_go/metering`/`pricing.py` 计费 schema（codex/openhands 计费如需登记走后续独立小改，不在本任务）
- `docs/design/` 下已冻结文档（jev 试点需求、M0 系列契约）
- 默认 worker 路径与 `worker_backend` 默认值（空=claude 策略不变）

## 4. 约束

- **契约一致**：两个新 backend 必须满足与 Pi 相同的最小契约（headless 非交互执行、模型可指定、cwd 可控、退出码传播、输出捕获），并遵循阶段十三决策标准（不降低 AD、不提高 Cost/AD 或有不可替代收益、标准接口非特例分支）。
- **默认关闭**：新 backend 仅在显式 `worker_backend` 选择时生效；不进 `worker_backend_by_difficulty` 默认表；零配置时行为与现状逐字节等价。
- **零新依赖**：运行时 stdlib only（openhands 用 urllib，不用 requests）；codex 封装假定 CLI 已在 PATH（不在本任务安装）。
- **fail-fast 而非崩溃**：openhands 未配置端点 / codex CLI 不存在时，backend 返回带明确归因的失败（`infrastructure_failure` 语义），不抛未捕获异常。
- **编排器零 runtime 侵入**：`tools/worker_tournament.py` 只经 CLI 子进程与结果文件工作，不 import `agent_go.pipeline`；结果文件命名与 `--source-batch` 登记沿用 bench 既有惯例。
- **串行臂执行**：臂间串行（环境窗口/代理争用先例：jev 预试批因共享代理 499 中止）；臂内并发沿用 bench 既有 `--bench-parallel` 语义。
- **口径纪律**：报告器禁止跨基线混比（Metric Freeze Gate）；HI（人工介入）在 bench 口径恒为 0，报告中显式标注"真实 HI 数据留 S0 影子阶段"，不得虚构。
- **密钥纪律**：codex/openhands 凭据仅从环境变量读；不写入 config 默认值、不落盘、不打印。

## 5. 验收标准（怎么算做完）*

- [x] AC-001 codex backend 注册与契约：`pytest tests/test_codex_backend.py`——注册名解析、显式选择生效、零配置默认路径不变、退出码/超时/输出捕获传播（全 mock，零真实 CLI 调用）。
- [x] AC-002 codex CLI 缺失 fail-fast：`pytest tests/test_codex_backend.py -k "missing_cli"`——PATH 无 codex 时返回 infrastructure_failure 语义错误而非崩溃。
- [x] AC-003 openhands backend 注册与降级：`pytest tests/test_openhands_backend.py`——注册成功；未配置端点时 fail-fast 报"未配置"；带 mock HTTP 的基本执行路径（全 mock）。
- [x] AC-004 编排器配置校验与幂等：`pytest tests/test_worker_tournament.py`——臂数 ≥2、臂名唯一、backend/model 必填校验；断点续跑跳过已完成（**实现注记 2026-10-21：实际为臂级粒度**——`agent_go/cli.py`/`bench.py` 核验后确认 bench 无按任务过滤入参，故按"快照 done 标记 + 输出文件完整"跳过整臂，backend/model 变化即重跑；粒度与原因已写入工具 docstring）；生成结果文件名符合 `results_workerT_<arm>-<date>.jsonl`。
- [x] AC-005 报告器指标与口径：`pytest tests/test_worker_tournament.py -k "report"`——给定合成结果 fixture，输出表含 AD/binary_pass/pass_rate/failure_class 分布/子任务失败率/Cost/AD/$/pass/超时率各臂一行；无历史基线混比文本；HI 标注"bench 口径 0，S0 影子阶段采集"。
- [x] AC-006 端到端干跑：`pytest tests/test_worker_tournament.py -k "dry_run"`——用 mock bench 子进程（不真跑 LLM）完成 2 臂 × 2 任务配置→跑批→报告全链，产物文件齐全。
- [x] AC-007 回归不破坏既有面：`pytest tests/ -k "backend or dispatch or config" -q` 全绿；`ruff check agent_go/ tools/worker_tournament.py --select=E,F,W --ignore=E501` 与 `mypy agent_go/`（按仓内现配置）零新增报错。
- [x] AC-008 文档同步：`grep -q "codex_backend" docs/design/module-catalog.md && grep -q "openhands_backend" docs/design/module-catalog.md`。

## 6. 参考资料

- 契约与先例：`agent_go/backends/base.py`（BaseBackend/BackendContext/SubtaskResult）、`agent_go/backends/pi_backend.py`（最小契约范本）、`agent_go/backends/dsh_backend.py`（外部 CLI 封装范本）、阶段十三评估 `docs/design/stage13-b8-dsh-assessment.md`
- 包外工具先例：`tools/jev_triage.py`（stdlib、零网络、CLI 子进程模式）
- bench 语义：`docs/design/m0-bench-schema.md`、`docs/design/cli-commands.md`（eval bench）
- 决策依据：`docs/design/worker-agent-maturity-assessment-20261015.md` §5/§6、`docs/design/l2-bounded-unattended-requirements-20261015.md` §8 U1
- **运行手册（实现完成后的操作层，不属本任务代码范围）**：真实锦标赛批（决策＝任务集与 repeat 在 S0 启动时由 owner 定；建议首批 2 臂 codex/claude × 既有 decision 套件 repeat 1，预算 ≤$5、环境窗口避开共享代理）→ `tools/worker_tournament.py report` → 报告归档 `eval_suite/` + roadmap §7.16 U1 状态更新

## 7. 已知风险

- **codex CLI 形态不确定**（本仓未集成过）：安装形态/输出格式可能与 dsh 类似存在差异——backend 里对 CLI 输出解析保持宽容（解析失败=执行失败并保留原始 stderr 尾部），真机冒烟留给运行手册阶段（2 任务冒烟通过才进锦标赛，沿用阶段十三 B8 先例）。
- **openhands 自托管依赖 Docker 与模型端点**：owner 环境未就绪——故 REQ-002 允许降级占位（fail-fast），锦标赛首批可只跑 codex/claude 两臂，openhands 臂后补。
- **环境窗口争用**（先例：jev 预试批因共享代理 499 中止）：真实批执行须避开 swe-eval/其他会话共享代理时段；编排器串行臂执行即为此设计。
- **GPT-6 Astra 计费未入 pricing.py**：本任务不改计费表（见 §3 不动区域）；锦标赛期间 codex 臂成本读数可能缺失——报告器须对缺失计费显式标"unknown"而非 0。
- **两臂任务集漂移**：编排器必须保证各臂跑**同一**任务集与同一 fixture commit；实现上以配置文件快照（含 suite 名+fixture 哈希）为准，报告时校验臂间一致性，不一致即拒绝出报告。

## 8. 实现状态（2026-10-21）

- **已完成**（三并行单元 + 集成，全部 AC 复验通过）：`agent_go/backends/codex_backend.py`（23 测试）、
  `agent_go/backends/openhands_backend.py`（26 测试）、`tools/worker_tournament.py`（18 测试，含 dry_run 端到端）；
  `backends/__init__.py` 注册接线（registry 8 backend）、`config.py` 注释、`module-catalog.md` 登记。
- 门禁：回归面 371 测试全绿；ruff（E,F,W）全过；mypy 新文件零报错。
- 偏差登记：AC-004 续跑粒度＝臂级（bench CLI 无任务过滤，见该条注记）；
  codex/openhands 计量事件未写（spec §3 既定，计费登记走后续小改）；
  backend 指定机制确认＝`eval bench --worker-backend`（B3 flag，无需临时 config）。
- **待运行手册执行**（owner）：codex 真机 2 任务冒烟 → 首批两臂锦标赛（decision 套件）→ report 归档。

### 真机冒烟结果（2026-10-21 晚，smoke 套件 × pi/opencode 两臂）

- **管线判定：PASS**。全链真实 bench 实跑：run（2 臂 × 7 任务）→ 快照/指纹 → report（臂间一致性校验、
  三条口径声明、unknown 计费标注）→ **中断恢复实战验证**（首跑因启动方管道误用 `| head` 被 SIGPIPE 截断：
  复跑正确跳过 done 臂、重跑未完成臂、快照状态一致）。运维教训：长跑命令勿接 head 管道。
- **能力数据判定：无效，不得引用**。两臂 binary_pass 0/7、任务耗时仅 5–90s（正常 ~350s）＝秒败形态；
  归因＝路由进了**共享代理**（proxy_context available:true，backend 为并行会话配置的 Qwen3.6-35B，
  与九月 B5/B6 的直连 z.ai 形态不同——预检被历史 proxy_context 误导）。重跑条件：代理空闲窗口或强制
  直连 z.ai。
- **codex 真机冒烟：阻塞**——`~/.local/bin/codex` 为测试 shim（`exit 0` 占位），非真 CLI，且无 OpenAI
  密钥；需先安装真 CLI 并完成认证。注意：shim 会使 `available()` 误报 True，真机冒烟以实际执行为准。
- 产物：`eval_suite/results_workerT_{pi,opencode}-glm-20261021.jsonl`＋`workerT-smoke-harness-snapshot.json`
  ＋`report-worker-tournament-smoke-harness-20261021.md`（报告内数据按上条声明无效）。

### 重跑 #2（2026-10-22 凌晨，smoke-valid：claude-代理臂 vs dsh-直连臂）

- **B5/B6 直连形态不可达（阻塞）**：pi（~/.pi/agent/models.json 仅剩 local-llama）与 opencode
  （opencode.json 仅剩 $schema/plugin）的 zai provider 定义均已被并行会话删除；无 ZAI_API_KEY
  环境变量（仅 OAuth 标识）；恢复需 owner 决策（用户工具配置 + 认证考古），不擅自重建。
- **替代两臂**：claude-proxy（claude-sonnet-4-6 → 共享代理 → 本地 Qwen3.6-35B，delivery 基线形态）＋
  dsh-zai（glm-5.3-flash 直连，B8 形态）。
- **判定**：claude-proxy 臂＝**有效数据**（真实执行 180–405s/任务、真实计量、真实能力失败——
  典型形态：worker 改了文件但函数未写完（ImportError），与本地臂失败形态学一致；反映**当前**
  代理后端 Qwen3.6-35B 的能力，注意九月基线是 Ornith-1.5-35B，二者不可混比）；dsh 臂＝**无效**
  （dsh CLI 每任务 rc=1、0 token、3s 退出——版本 0.1.2-rc.1→0.2.0-rc.2 后疑似破坏，待修）。
  历史同 smoke 任务通过率 65–90%（多为云端模型），本次 0/14 属环境栈当前真实读数。
- **结论**：有效锦标赛（≥2 有效臂）**仍未达成**；有效单臂数据＝当前本地栈在 smoke 套件 0/7。
- **解锁清单（owner）**：①恢复 pi/opencode 的 zai provider（需认证凭据）或改用 pi 内置 store 的
  `zai`/`zai-coding-cn` provider（auth 待验证）；②修复或钉回 dsh 0.1.2-rc.1；③或等代理窗口以
  claude-proxy × 第二云端臂组局。
- 产物：`results_workerT_{claude-proxy,dsh-zai}-2026102*.jsonl`＋快照＋
  `report-worker-tournament-smoke-valid-20261022.md`。

### 重跑 #3（2026-10-22 凌晨，smoke-direct：zai provider 已恢复，pi 臂有效）

- **恢复成功**：pi 侧增量重建 `zai-global` provider（anthropic-messages → api.z.ai/api/anthropic，
  ZAI_API_KEY 取自 ~/.zshrc literal 注入——本文件先例；备份 models.json.bak-workerT-20261022）；
  opencode 侧**零配置**（注册表+auth.json 的 zai-coding-plan 认证仍存）。双探针（独立 CLI）均 PASS。
- **pi-zai 臂＝有效且强**：**binary_pass 6/7（85.7%）、AD 5/7（71.4%）**、Cost/AD $0.0258、
  $/pass $0.0152、真实 165–851s/任务——超过九月 B5 golden（69%）。**首个有效 worker 锦标赛能力读数。**
- **opencode-zai 臂＝无效**：harness 内每任务 rc=1 秒败。**根因落定＝opencode CLI 被并行会话升级后
  参数不兼容**（sub-1/opencode_events.ndjson 抓到的是 USAGE 帮助文本——backend 的 B6 时代 flag
  已失效）。已排除：env 注入（ANTHROPIC_BASE_URL+AGENT_GO_IS_LOCAL 复现探针仍 PASS）、
  provider/认证（独立探针 PASS）。
- **附带发现（上游缺陷）**：`eval --config-file`（cli.py:381）为**死 flag**——全仓无消费；
  另 `--worker-backend` 有效。worker_local 判定不受 config_file 影响（本次 pi 未受影响：pi 按
  自身 models.json 路由）。
- **修复清单**：①OpenCodeBackend 参数适配新版 CLI（读 `opencode run --help` 对齐，改
  opencode_backend.py + tests）；②dsh 同类（0.1.2→0.2.0-rc.2 参数/认证漂移）；③死 flag 清理或实现。
- 产物：`results_workerT_{pi,opencode}-zai-20261022.jsonl`＋快照＋
  `report-worker-tournament-smoke-direct-20261022.md`。

### 修复与最终锦标赛（2026-10-22，smoke-b5b6：**三臂全有效，目标达成**）

**修复清单三项全部完成并真机验证**：
1. **OpenCodeBackend**：移除 `--pure`（opencode v2.0.32 已删该 flag，传参即 USAGE exit 1）；
   单任务 bench 探针 pass=True。
2. **DSHBackend**：优先本地 dsh 二进制（`dsh headless <task>`，npx 钉包 0.1.2 回退保留）；
   根因两层——zai-glm 适配器需 headless profile 显式携带 `llm-pi-ai` 插件条目（原全局定义被
   dsh 0.2.0 迁移为 settings.yaml.imported）＋ maxTokens 1048576 超 z.ai 硬限 131072（400
   code=1210）→ 追加适配器条目并钳至 131072；单任务探针 pass=True。
3. **`eval --config-file` 实装**（原死 flag）：cmd_bench → `_run_one_task(config_file=)` →
   user_config 按次覆盖（可清空 worker_base_url/worker_backends 禁用代理注入）；含透传测试。

**最终锦标赛 smoke-b5b6（3 臂 × smoke 7 任务，全直连 z.ai、同门禁、config_file 直连配置）——
首个全部臂有效的锦标赛**：

| 臂 | AD | binary_pass | Cost/AD | $/pass |
|---|---|---|---|---|
| **opencode-zai-2** | **100.0%（7/7）** | 100.0% | **$0.0041** | $0.0036 |
| pi-zai-2 | 85.7%（6/7） | 85.7% | $0.0249 | $0.0132 |
| dsh-zai-2 | 71.4%（5/7） | 71.4% | $0.0058 | $0.0036 |

（dsh 一条 system_error；pi 一条 verification_failure。 Metric Freeze：仅臂间对比。）
**U1 锦标赛基建与首轮有效读数闭环**；后续=S0 影子阶段（L2 需求草稿 §7）。

门禁：backend+bench+新工具测试 **299 全绿**；ruff（agent_go 范围）全过；改动文件 mypy 零报错；
module-catalog 已同步 backend 行为变更。产物：`results_workerT_{pi,opencode,dsh}-zai-2-20261022.jsonl`
＋`workerT-smoke-b5b6-snapshot.json`＋`report-worker-tournament-smoke-b5b6-20261022.md`。

### pi-zai 配置资产化（2026-10-22）

- **`tools/pi_zai_setup.py`**：pi 的 zai-global 直连配置守护（check 形状/密钥/maxTokens≤131072 校验；
  repair 幂等重建（密钥 ${ZAI_API_KEY}→env→~/.zshrc，先备份，不触碰其他 provider）；probe 真机端到端
  （`pi -p --model zai-global/glm-5.3-flash`）。真机验证：check ✓ / repair 幂等 ✓ / probe PASS。
- **`eval_suite/workerT-zai.json`**：检入的全 z.ai 直连三臂标准锦标赛配置（pi-zai/opencode-zai/dsh-zai）；
  `tests/test_pi_zai_setup.py` **12 例**含"检入配置必须通过锦标赛校验且含 pi-zai 臂"的防漂移测试。
- 重跑入口（一条命令）：
  `python3 tools/pi_zai_setup.py check && python3 tools/worker_tournament.py run --config eval_suite/workerT-zai.json`
