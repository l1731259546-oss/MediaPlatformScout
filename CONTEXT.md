# JingGuan Searcher 领域词汇表

本词汇表只收录本项目领域特有的概念与统一用语。架构/技术决策见 `docs/adr/0001-agent-architecture.md`。

## 核心实体

**作品项（Work Item）**:
从设计平台单次抓取到的一条内容项，是检索、Review、HTML 展示的基本单位。
_Avoid_: 帖子、图片、pin、笔记（这些是各平台原语，容易把"一个作品项"和"一次展示载体"混为一谈）

**作品项字段**:
唯一标识（平台+平台内 ID）、平台与链接、主视觉图、作者、标题/文案摘录、抓取时间戳、原始抓取详情（raw）、筛选状态。
_注意_: 不采集互动数（各平台格式不一致，难对齐）。

## 状态

**筛选状态（Review Status）**:
作品项在 Review 阶段的标记，取值 **未筛选 / 合格 / 不合格**。
_Avoid_: 通过态、打标

**不合格理由（Rejection Reason）**:
不合格作品项被拒绝的具体原因；按**逐项 AND 判定**，每个未满足的条件各对应一条不合格理由。

## 输入

**抓取参数（Fetch Parameters）**:
CLI 问卷收集的抓取输入：平台（必填）、抓取数量 N（必填，各平台合计）、作者、主题、风格、色调、实体（画面可识别物体）、发布时间段。其中 N 在平台间共享，各平台份额由主控 Agent（Orchestrator Agent）自行分配。
_Avoid_: 搜索词、query、筛选条件

**补充筛选条件（Supplemental Filters）**:
评审门控选择「进行」后、单次全量判定前用户追加的筛选条件；与抓取参数并列为本轮条件集，供**本次**判定使用（评审每次对话至多一次全量判定，不再多轮、不跨轮累积）。
_Avoid_: 追加条件（仅在强调跨轮累积语义时避免）

## 代理交互

**主控 Agent（Orchestrator Agent）**:
协调全局、派发任务、汇总并输出的顶层 Agent。
_Avoid_: 主 Agent

**采集 Agent（Collector Agent）**:
负责经浏览器（OpenCLI）从设计平台抓取作品项、把完整信息落盘、只向主控 Agent 返回极简索引表的 SubAgent。
_Avoid_: 检索抓取 Agent、抓取 Agent

**评审 Agent（Reviewer Agent）**:
负责对已抓取作品项做逐项 AND 筛选并产出不合格理由的 SubAgent。
_Avoid_: Review Agent

**极简索引表（Minimal Index Table）**:
采集 Agent（Collector Agent）返回给主控 Agent（Orchestrator Agent）的轻量摘要：每个作品项一行（id/平台/作者/标题/链接）。完整信息留在落地目录，主控 Agent（Orchestrator Agent）可自主决定是否读取、读哪几条的完整信息。
_Avoid_: 索引、JSON dump

**视觉属性**:
画面可识别、需 VLM 提取/判断的维度：风格、色调、实体。
_实现时_: 只在 Review 阶段按需分析，抓取阶段不预提取。