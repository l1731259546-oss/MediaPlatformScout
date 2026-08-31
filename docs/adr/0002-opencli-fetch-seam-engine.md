# 0002 — OpenCLI 采集接缝：封装引擎 → 类型化工具

**Status:** `accepted（待编码落实）`
**Supersedes:** `0001-…` 中「opencli skills 接线」一条（改为确定性安装 + 类型化工具接缝）
**Related:** `0001-agent-architecture.md`、`CONTEXT.md`、`.scratch/design-work-fetch/spec.md`

## Context

采集 Agent（Collector Agent）抓取作品项依赖 OpenCLI 驱动登录态浏览器。现状的接缝是：

- 采集 Agent 挂 `ShellToolMiddleware`（Git-bash）+ `skills` 注入 `collector-skills/`，让 LLM 在 bash 会话里手敲 `opencli <site> <command>` 并**自行解析 CLI 文本输出**成作品项 dict。
- `bin/opencli` 是 bash 垫片，写死本机 `node.exe` 路径、npm 全局路径；`GIT_BASH` 写死 Git for Windows 路径——**换机即碎、Windows 专用**。
- 该接缝是「LLM 自造命令 + LLM 解析文本」，**无确定性契约、无测试表面**，真正的坑都藏在"怎么解析"里。

此外，`0001` 与 `spec.md` 原先写「opencli skills 按 subagent `skills` 参数透传、编码预留空对象、待用户手动导入」——与实际实现的确定性安装（`OPENCLI_SKILLS_DIR = "collector-skills"`）已出现脱节。

## Decision

采用方案 **A（OpenCLI 封装引擎 → 类型化工具）**，把采集接缝从「LLM↔bash 文本」深化为一个**可测试的深模块**：

- 新增 `yuanma/opencli_client.py` 作为**唯一经由 OpenCLI 抓取的入口**（深模块）。它内部 subprocess 调用 opencli 的内置/已固化适配器，对外把抓取能力封装成**类型化工具**（如 `search_<platform>(...) -> 结构化 JSON`）。
- **字段映射表关进模块内部**（opencli 输出字段 → 作品项字段），LLM 只负责**选择调用哪个命令/工具**，不再解析 CLI 文本；产物是带类型契约的结构化数据，经现有 `persist_work_item` 落盘。
- 采集 Agent 由「挂 `ShellToolMiddleware` 让 LLM 敲 bash」改为「挂 opencli_client 暴露的类型化工具」，**不再让 LLM 在 bash 手敲 `opencli`**，移除对 bash 垫片的运行时依赖。
- opencli 的安装路径、`GIT_BASH` 等机器相关配置**收进配置/常量**（如 `.env` 或集中配置模块），不再硬编码在 `bin/opencli` 脚本体内。

> 平台扩展点（`register_platform_adapter` / `BUILTIN_PLATFORMS`）与方案 A 正交，仍保留：内置平台（小红书等）由封装引擎直接调用内置适配器；非内置平台按需经 `opencli-adapter-author` 现场适配后固化，再由封装引擎确定性调用（对应方案 C 的生命周期前移，可后续叠加）。

## Considered Options

对三种替代接缝做了对比（详见架构评审报告）：

- **A · 封装引擎 → 类型化工具（采纳）**：把「LLM 解析文本」关进可测试的深模块，接口前移成类型化工具；**落地成本最低**，不依赖 OpenCLI 内部 daemon 契约，与现有 `persist_work_item` 落盘/索引架构正交。
- **B · daemon JSON 客户端**：走 OpenCLI 自带 daemon 的 JSON 信封，彻底去掉 bash 垫片与机器路径、跨机可移植；但需确认 daemon RPC/HTTP 契约公开且稳定，**过度耦合 OpenCLI 内部**。可在 A 的接口后面作为 transport 替换项后续采纳。
- **C · 适配器固化工作流**：把"怎么抓"一次性固化（author once, call many），采集运行时只确定性调用；仍需依赖 bash 垫片（除非叠加 B），作为**生命周期前移**与 A 组和。

选择 A：收益最大（把最痛的解析接缝关进测试面）、风险最低（不依赖 OpenCLI 不稳定内部面）。B/C 留作后续在 A 的深模块接口之后演化。

## Consequences

- **正面**：采集契约确定性、可纯逻辑单测（不必真开浏览器）；解析/映射从 LLM 推理挪进可测试 Python；降低换机耦合；LLM 只选命令、负担下降。
- **代价**：仍受限于 opencli 内置适配器字段；subprocess + `.CMD` 桥接在传输层仍存在（可在其后换 B）；字段映射需维护固定表、勿交 LLM。
- **文档同步**：采集 Agent（Collector Agent）领域定义不变（仍"经浏览器（OpenCLI）抓取作品项、完整信息落盘、只返回极简索引表"）；`spec.md` 与 `issues/03-agents.md` 的采集接线描述改为类型化工具接缝。