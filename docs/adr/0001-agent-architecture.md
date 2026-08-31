# 0001 — 深 Agent 抓取+Review 架构

本项目用 LangChain Deep Agents（多 Agent + SubAgent Dictionary-based）实现"浏览器抓取设计平台作品并按条件筛选汇总"。以下是围绕抓取、Review、输出整体架构的收敛决策。

**Context.** PRD 要求主控 Agent（Orchestrator Agent）下有两个子代理（采集 Agent（Collector Agent）、评审 Agent（Reviewer Agent）），多 Agent 协作需防上下文膨胀与无效飞轮，并以 HTML 汇总输出。

**Decision.**
- **代理结构**：主控 Agent（Orchestrator Agent）协调全局；**采集 Agent（Collector Agent）** 负责从 Pinterest/小红书等平台抓取，**评审 Agent（Reviewer Agent）** 负责对已抓取作品项筛选。两者均使用 Deep Agents SubAgent（Dictionary-based）同步子代理。
- **存储后端**：作品项的完整信息与主图落到 **FilesystemBackend 真实工作目录**（非仅内存/状态），使抓取、评审、HTML 三处都能读真实文件。
- **信息交接（索引协议）**：采集 Agent（Collector Agent）把**完整抓取信息**落盘，只向主控 Agent（Orchestrator Agent）返回**极简索引表**（每作一行：id/平台/作者/标题/链接）；主控 Agent（Orchestrator Agent）保留自主读取 VFS 完整信息的决策权，防止过量大上下文污染推理。
- **视觉分析时机**：抓取阶段**不做 VLM 富化**；仅评审阶段按需读取作品项完整信息并对主图做视觉分析（风格/色调/实体），token 优化遵循 `docs/image-preprocessing-for-vlm.md`。
- **评审门控与判定**：评审作用于已抓取全集、经 Human-in-the-loop 在**评审前**征得用户同意（进行/跳过）——用户可选**零次或一次**评审，**每次对话至多进行一次全量判定**（不再多轮）；补充筛选条件在本次判定前追加（仅"抓取参数+本次补充条件"）；判定为**逐项 AND + 逐条不合格理由**；因收敛为单次全量判定，评审不再设多轮 Loop 刹车。
- **任务级多轮（进程内循环）**：一次运行（`main.py` 进程）是一个交互会话，可执行**多轮任务**。**一轮任务 = 问卷 → 采集（含抓取 Loop 刹车）→ 评审（HITL，本轮内至多一次全量判定）→ 输出 HTML 交付用户**；**HTML 交付后进程不退出**，等待用户决定是否开始新一轮任务；新一轮**重新走问卷**（用户可在新一轮中确认/调整参数）。**进程内各轮共享同一落地目录与去重守卫**（`InRunDedupGuard` 记忆整个会话内已抓取唯一标识，后轮命中即跳过，避免与前轮重复抓取浪费 tokens）；**进程（跨运行）之间才隔离**，符合"重新运行仅校验不拦截"。此决策与"评审级单次"不冲突：评审至多一次全量判定是**单轮任务内**的约束，任务级多轮是**进程级**的循环约束，二者正交。
- **抓取 Loop 刹车**：目标 N 闸 + 单轮无新增守卫 + 最大派发轮次上限，并追加**去重/进度守卫**（按唯一标识+内容指纹计真实增量，仅单次运行内有效）与 **token/预算闸**。
- **重复抓取防护（唯一标识落盘）**：每个作品项的唯一标识（平台 + 平台内 ID）落盘，抓取前校验。
  - **单次运行内多轮（请以提示词注入实现不要硬编码）**：记忆各轮已抓取的唯一标识，每次抓取前校验，命中则跳过该作品项，避免重复抓取浪费 tokens。
  - **跨运行（re-run）**：仅校验并报告已存在的唯一标识，**不拦截抓取执行**。
- **模型与提示词**：所有提示词集中于同一代码模块，不同Agent的提示词会分别注入给对应的Agent；统一用一个多模态模型承担文本推理与视觉判别，模型配置全部从 `.env` 读取（用户自填）。
- **输出**：单页自包含 HTML，平台分节；主图落盘到输出目录 `assets/` 以相对路径引用；不合格作品展示多条理由。
- **监控**：复用自托管 Langfuse Docker Compose 官方 Web UI（`localhost:3000`）看 trace；项目只提供一键启动/配置脚本。
- **opencli skills**：按 Deep Agents 的 subagent `skills` 参数透传，编码中预留空的对象，等待用户手动导入 skill 文件夹。

**Considered Options.** 存储曾考虑 `StateBackend` 纯状态与 `Filesystem+Store` 混合，最终因 HTML 与外部环节需读真实文件而选 FilesystemBackend；视觉分析曾考虑抓取阶段批量富化与混合+缓存，最终决定Review 检查一条作品需读该条作品的完整信息。