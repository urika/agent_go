# ADR-016 身份与多用户（ENT-1：不引依赖的企业 SSO 路径）

> 状态：**Accepted**（2026-10-27；2026-10-26 Proposed，owner 会话内授权评审签署）
> **实现状态**：P0 切片已落地（2026-10-27，`33416db`）——`rbac.py`（四角色权限矩阵+trusted_header 身份解析，`web.identity_mode` 默认 token 回归不变）、`audit_export.py`+`agent_go audit-export`（四类记录时间窗导出）；决策 3 的 `web_audit.actor`/`confirmer` 细化亦已落地（`web_data._audit` 增 actor、`put_config_field` confirmer 按请求身份细化，旧值按系统身份读取不迁移）。
> 依据：`docs/architecture.md` §三平面「问责平面两缺」——身份层缺失（无 SSO/RBAC → HI 不可归属）；
> 解耦原则落位注明"唯一的新增横切面是身份层（ENT-1，须 ADR）"
> 相关：[ADR-017 责任注册表](ADR-017-responsibility-registry.md)（身份的登记消费方）、
> `docs/design/runtime-design-decisions.md`（Web 台双 token）、`docs/architecture.md` §数据持久化（`~/.agent_go` 单租户）

## 背景

当前代码建立在**单用户假设**上（`docs/architecture.md` 结构性发现 1）：config 单人、`~/.agent_go` 单租户。
问责平面的骨架已经立起——`web_audit.jsonl`（`web_data.py` 写操作审计行）、
`decision_log.jsonl` 的 `confirmer` 字段（`decision_log.py`：确认者 cli / web:admin / token 哈希前缀）、
三个人类例外点（plan 确认 / merge 终审 / 失败审查）——但 `confirmer` 只能记到
"哪个 token 角色"，记不到"哪个人"：`web:admin` 在 10 人共用一个 admin_token 的部门里**不可归属到人**。
这直接阻断谦逊层的 HI（humility insight）归属与 trust 指标（#49）进入多场景。

企业路径的标准答案是 OIDC/SAML SSO，但本仓库有一条硬约束：**运行时零外部依赖**（纯 stdlib，
`docs/architecture.md` §零外部依赖）。OIDC/SAML 的最小实现也需要 OAuth/JWT/JWKS 库（签名验签、
discovery、token 刷新），这不是 stdlib 能诚实覆盖的面——引入即违反约束，且依赖面会随 IdP 生态漂移。
**这是本 ADR 必须诚实面对的核心张力，不存在两全的本地实现。**

## 决策

1. **按部署形态分层，而不是按"功能有无"分层**：
   - **本地/单机（现状保持）**：双 token 鉴权不变（`web --admin-token` admin 全操作 /
     `--viewer-token` viewer 只读 GET、写操作 403，见 `web_server.py serve_web`）。单人场景下
     "admin_token == 本人"是充分的身份归属，不为此引入任何新机制。
   - **企业路径（本 ADR 主体）**：**反向代理（nginx / caddy / 内网网关）终结 SSO**——OIDC/SAML 的
     全部密码学、redirect、token 校验都发生在代理层；agent_go 侧只做两件事：
     **(a) 信任来自代理的受信身份头**（如 `X-Forwarded-User` / `X-Remote-User`），
     **(b) 身份 → RBAC 角色映射**。两者均为纯 stdlib 可实现（读 header + 查映射表），**不引入任何依赖**。
   - **native OIDC = 未来"依赖豁免"选项**：若确有无法部署代理的场景，走显式依赖豁免流程
     （讨论 → 评估 → 新增可选 extras，如 `agent_go[oidc]`），而不是静默破坏零依赖约束。本 ADR 只预留
     该选项，不批准引入。
2. **RBAC 四角色**（映射表落在 `~/.agent_go/rbac_map.json` 或 config，默认仅 admin/viewer 生效，
   与现状兼容）：
   | 角色 | 权限 | 对接点 |
   |---|---|---|
   | admin | 全部操作 + 角色映射管理 | 现有 `--admin-token` 语义 |
   | operator | 发起/恢复任务、看板派发（写操作，不含终审） | web 写操作面（`web_ops.py`） |
   | approver | 三个例外点的人闸门：plan 确认 / merge 终审 / 失败审查 | `decision_log` 记录面 |
   | viewer | 只读 GET | 现有 `--viewer-token` 语义（写 403） |
   默认关闭（红线 ④）：未配置映射时四角色退化为现双 token 行为，可独立禁用。
3. **身份贯通点（两处落账，格式向后兼容）**：
   - `web_audit.jsonl`：每写操作行增 `actor` 字段（受信身份头解析结果；无代理时为 `token:<hash8>`）。
   - `decision_log.confirmer`：从 `cli` / `web:admin` 细化为 `<role>:<identity>`（如 `approver:zhang.san`）；
     **旧值按"系统身份"读取，不迁移不返工**。
4. **受信身份头的信任边界是部署前提，不是代码职责**：启用身份头模式的唯一安全形态是
   agent_go 只监听回环/内网（默认 `127.0.0.1`）、身份头只可能来自代理。配置开启时文档与
   `web` 启动横幅必须提示：直连暴露 = 身份可伪造。这是诚实标注，不假装代码能防。
5. **多用户不等于多租户**：`~/.agent_go` 仍是单目录单实例；多用户共享的是**入口与账本**
   （web 台 + web_audit/decision_log），不是用户数据隔离。数据隔离明确为非目标。
6. **实现形态遵守 NFR-8 与 S10 增强模块模式**：身份头解析 + RBAC 映射落**新模块**
   （不动 `executor.py` ~3.5K 行 / `web_server.py` 组合层），动态 import + enabled 开关 + try/except
   容错；`web_handler` 鉴权点只加一个可禁用的钩子。

## 后果

- **正面**：企业 SSO 能力以零运行时依赖达成（密码学全部留在代理层）；`confirmer`/`web_audit.actor`
  从"token 角色"升级为"可归属到人"，HI 归属与 trust 门（#49）有了人维度；四角色与三个例外点
  一一对齐，审批权不再与 admin 权捆绑。
- **代价**：多一类部署形态要维护文档（代理配置示例）；受信身份头的安全性依赖部署正确性
  （配置错误 = 身份伪造），代码层只能提示不能兜底；RBAC 映射表成为新的漂移面
  （需与 `config.example.json` 同步规则挂钩）。
- **非目标**：不做本地 OIDC 实现（除非走依赖豁免）；不做 `~/.agent_go` 多租户隔离；
  不做细粒度 per-repo 授权；不做 IM 侧身份（ENT-4 范围）。
- **与 ADR-017 的关系**：本 ADR 是**身份供给方**，ADR-017 责任注册表是**登记消费方**——
  registry 的 `initiator` 先记系统身份（`cli` / `web:admin`），身份层落地后自动细化，登记侧不返工。

## 引用

- 现状依据：`agent_go/web_server.py`（serve_web 双 token）、`agent_go/web_handler.py`（鉴权/403）、
  `agent_go/web_data.py`（web_audit.jsonl 写入）、`agent_go/decision_log.py`（confirmer 语义）
- 部署承载：`deploy/README.md`（部门级画像：反向代理位置）、`deploy/agent_go.service`
- 关联：[ADR-017](ADR-017-responsibility-registry.md)、`docs/architecture.md` §演进落位（红线 ①④）
