# 用 Langfuse 监控基于 LangChain Deep Agents / LangGraph 的 Agent 项目

本文回答四个问题：① Langfuse（LLM 可观测平台）如何追踪一个基于 LangChain Deep Agents / LangGraph 的 Python Agent 项目（主 agent + SubAgent 子代理、virtual filesystem、human-in-the-loop）的 trace 观测；② 在 Langfuse Web UI 里看 trace 时具体要做什么界面操作；③ 有哪几种部署/观测方案（托管云 / 自托管 docker / 本地 / MCP / debug 等）及各自优劣；④ 能否不登录 Langfuse 平台、在本地直接看 trace。所有关键事实均只以 Langfuse / LangChain / LangGraph / langfuse-py 的一手来源为准（官方文档与官方 GitHub），内联注明来源 URL，文末汇总。

> 版本说明：本文以 **Langfuse Python SDK v4**（2026 年重写，基于 OpenTelemetry）与 langfuse 服务端 ≥3.63.0 为口径。SDK v4 要求 Python ≥3.11（来源：SDK overview，https://langfuse.com/docs/observability/sdk/overview.md）。

---

## 1. 如何在 Python 里追踪项目每次运行的每一步（模型调用、工具、子代理、middleware、human-in-the-loop 暂停点）

### 1.1 结论：用官方 `CallbackHandler` 注入即可，不需要自定义 callback

Langfuse 官方为 LangChain/LangGraph 提供现成的回调处理器。在 v4 中从 `langfuse.langchain` 导入（**注意：v3 的路径是 `from langfuse.callback import CallbackHandler`，v4 改到了 `from langfuse.langchain import CallbackHandler`**，来源：v3→v4 迁移指南，https://langfuse.com/docs/observability/sdk/upgrade-path/python-v3-to-v4.md）。

Langfuse 官方 **LangChain Deep Agents（deepagents）示例**明确证实：只要把 `langfuse_handler` 通过 `config={"callbacks": [langfuse_handler]}` 传给 `agent.invoke(...)`，trace 就会自动包含 **sub-agent interactions（子代理交互）**，无需手写任何自定义 callback（来源：https://langfuse.com/integrations/frameworks/langchain-deepagents.md）。官方列出的 trace 内容即覆盖：agent planning（工具调用前的规划）、tool invocations、sub-agent interactions、token usage、latencies、对话历史——正好覆盖"主 agent + SubAgent 子代理 + 工具（virtual filesystem 之类的工具调用）"这一结构。

**最小可运行接入代码（v4）：**

```bash
# .env（SDK 自动读取）
LANGFUSE_SECRET_KEY="sk-lf-..."
LANGFUSE_PUBLIC_KEY="pk-lf-..."
LANGFUSE_BASE_URL="https://cloud.langfuse.com"   # 托管云；自托管则填 http://localhost:3000
```

```python
from langfuse import get_client
from langfuse.langchain import CallbackHandler

langfuse = get_client()
if langfuse.auth_check():
    print("Langfuse client is authenticated and ready!")

langfuse_handler = CallbackHandler()

# 主 agent（deepagents）+ 其内部 subagents 都被自动追踪
result = agent.invoke(
    {"messages": [{"role": "user", "content": "我的问题"}]},
    config={"callbacks": [langfuse_handler]},
)
```

- 身份校验与 `.env`：`get_client()` 从环境变量读取密钥；`auth_check()` 可显式确认连通（来源：https://langfuse.com/docs/observability/sdk/overview.md）。
- 短命脚本（一次运行即退出，如 CLI/批处理）必须在末尾调用 `langfuse.flush()`，否则 SDK 异步后台队列可能因进程退出而丢掉尚未上报的 trace（来源：SDK instrumentation，https://langfuse.com/docs/observability/sdk/instrumentation.md）。长期运行的服务器（如 FastAPI/LangServe）则不必手动 flush。

### 1.2 命名 / 附加 trace 元数据（利于在 UI 中检索）

LangGraph 官方 cookbook 演示用 `propagate_attributes()` 给整条 trace 命名、打 tag、绑定 user/session/metadata（来源：https://langfuse.com/integrations/frameworks/langgraph.md）：

```python
from langfuse import propagate_attributes
from langfuse.langchain import CallbackHandler

langfuse_handler = CallbackHandler()

with propagate_attributes(
    trace_name="LangGraph Simple Chatbot",   # UI 里的 Trace Name 列即显示此值
    user_id="user-123",
    session_id="session-abc",
    tags=["langgraph", "cookbook", "simple-chatbot"],
    metadata={"example": "simple-chatbot", "framework": "langgraph"},
):
    for s in graph.stream(
        {"messages": [{"role": "user", "content": "..."}]},
        config={"callbacks": [langfuse_handler], "run_name": "handle-chatbot-message"},
    ):
        print(s)
```

其中 graph 的 `run_name`（例如 `handle-chatbot-message`）会成为 trace 表中的 **Name 列** 内容，用来横向区分同名的多次 graph 调用（来源：https://langfuse.com/integrations/frameworks/langgraph.md）。

### 1.3 手动标记 middleware / human-in-the-loop 暂停点等非 LangChain 步骤

CallbackHandler 只覆盖走 LangChain/LangGraph callback 机制的调用。对于自研 middlewares、human-in-the-loop（HITL）暂停点、虚拟文件系统读写作这类不是模型的步骤，有两种官方方式手动打点：

**(a) `@observe()` 装饰器包裹，并用 `propagate_attributes()` 归一到同一条 trace**（官方 documented interoperability 示例，来源：https://langfuse.com/docs/observability/sdk/instrumentation.md）：

```python
from langfuse import observe, propagate_attributes
from langfuse.langchain import CallbackHandler

@observe()
def process_user_query(user_input: str):
    with propagate_attributes(
        trace_name="user-query-processing", session_id="session-1234", user_id="user-5678"
    ):
        langfuse_handler = CallbackHandler()
        # 嵌套在 @observe 的 observation 下的 LangChain 调用会并入同一条 trace
        result = chain.invoke({"input": user_input}, config={"callbacks": [langfuse_handler]})
    return result.content
```

**(b) 手动观测（span/generation）**：在想要标记的位置显式开启一个 observation（来源：https://langfuse.com/docs/observability/sdk/instrumentation.md）：

```python
from langfuse import get_client
langfuse = get_client()

with langfuse.start_as_current_observation(as_type="span", name="interaction-step") as span:
    span.update(input={"user_query": "..."})     # 记录输入
    # ... 这里可以是 HITL 暂停、middleware 逻辑、调用 LLM ...
    span.update(output={"final_answer": "..."})  # 记录输出
langfuse.flush()
```

`start_as_current_observation(as_type="span" | "generation")` 是 v4 中替代 v3 `start_span()/start_generation()` 的 API；v3 的 `update_current_trace()` 在 v4 被拆分为 `propagate_attributes()` 等（来源：迁移指南 https://langfuse.com/docs/observability/sdk/upgrade-path/python-v3-to-v4.md）。

> **结论 Q1**：主 agent + subagents 的每一步（模型、工具、子代理、token、latency）无需自定义 callback，直接注入官方 `CallbackHandler` 即可；middleware 与 human-in-the-loop 暂停点等非 LangChain 步骤，用 `@observe()` / `propagate_attributes()` / `start_as_current_observation` 手动标记并入同一 trace。

---

## 2. 在 Langfuse Web UI 看 trace 时要做的界面操作

以下均为 Langfuse 官方 Trace/Observations UI 文档描述（来源：https://langfuse.com/docs/observability/overview.md、数据模型 https://langfuse.com/docs/observability/data-model.md、Agent Graphs https://langfuse.com/docs/observability/features/agent-graphs.md）。

**总体数据模型（先理解 UI 里的层级）**：一个 request = 一条 **trace**（共享同一 `trace_id` 的逻辑分组，对应你项目的一次 agent 运行）；trace 内是嵌套的 **observations**（observations，即每个实际步骤：span 表示调用/操作、generation 表示 LLM 生成），可任意嵌套、形成一个"调用树/DAG"。这是 observations-first 的 v4 模型——trace 级属性（user_id/session_id/tags/metadata）会拷贝到每个 observation（来源：数据模型文档）。所以 UI 看 trace 的核心就是展开这棵 observations 树。

**具体操作链路：**

1. **进 Trace 列表页**：左侧 Trace 表有 **Trace Name** 列与 **Name** 列。官方用语是 "Use the **Trace Name** column to find X and the **Name** column to find `handle-chatbot-message`"——即按 trace 名（=上面 `trace_name`）筛选整次运行，按 Name（=上面 graph `run_name`）区分同名 graph 的多次调用（来源：https://langfuse.com/integrations/frameworks/langgraph.md）。可用列过滤器、关键词搜索、时间范围（默认 last 24h）收敛到目标 trace。
2. **点进某条 Trace 的详情页**：呈现该 `trace_id` 的完整嵌套调用树（run/tree 层级）。每一个 observation 是一个可展开节点；展开后能看到：
   - **输入 / 输出**：该步的 input 与 output（LLM 的 prompt/completion、工具入参/返回值等）；
   - **元数据与属性**：`input`, `output`, `model`, **usage（token 用量）**, 以及拷贝下来的 trace 级 user/session/tags/metadata；
   - **Latency / 时延**：每步耗时与整条 trace 耗时；
   - **成本**：基于 usage × 模型计价的 **Cost** 估算；
   - **时间线**：Trace 详情页提供 span 的时间轴视图，方便看各步先后与耗时（来源：数据模型 + 观测概览文档）。
3. **Graphs（Agent Graphs）视图**：针对图式 agent（LangGraph / deepagents）有专门的 **Agent Graphs** 页，两种视图（来源：https://langfuse.com/docs/observability/features/agent-graphs.md）：
   - **Aggregated**：按步骤名合并相同节点并显示计数器（如某个 tool 被调用 N 次），适合看整体结构；
   - **Expanded**：把每次调用逐条展开成"as-it-ran"的 DAG，适合逐次核对执行顺序。
   - 子代理交互在图中会以独立的 sub-agent 子树节点呈现，可追击点开看内部步骤。
4. **过滤与检索**：Trace 上方可按 trace 名/observation 名/模型/标签(tags)/user/session 等过滤；进入任一 observation 又可继续递归进入其嵌套子 observation（human-in-the-loop 暂停段若被标记为 span，也会作为一颗子树出现在这里）。

> **结论 Q2**：核心操作是「Trace 列表按 Trace Name / Name 过滤 → 点进 trace 详情 → 展开嵌套 observations 树的每一步看 input/output/model/usage/cost/latency/时间线」；对图式 agent 另用 Agent Graphs 的 Aggregated（合并统计）或 Expanded（逐次 DAG）视图看执行结构，sub-agent 交互会作为独立子树出现。

---

## 3. 部署/观测方案对比（托管云 / 自托管 / 本地 / MCP / 其它）

Langfuse 官方提供多种使用形态（来源：自托管总览 https://langfuse.com/self-hosting.md、Docker Compose https://langfuse.com/self-hosting/deployment/docker-compose.md、CLI/MCP https://langfuse.com/docs/api-and-data-platform/features/cli.md、https://langfuse.com/docs/api-and-data-platform/features/mcp-server.md）：

| 方案 | 部署方 | 起步费用 | 能看完整子代理内部步骤 | 说明 / 优缺点（来源见后文） |
|---|---|---|---|---|
| **Langfuse Cloud（托管云）** | Langfuse 官方 | 免费起步（社区版有限制） | ✅ 能（与自托管观测能力一致） | 开箱即用、官方 SLA、自动升级。分区域：EU `https://cloud.langfuse.com`、US `https://us.cloud.langfuse.com`、Japan、HIPAA（来源：SDK overview 中的 base URL 与 Cloud 区域说明）。缺点：数据出本地上云、需治理敏感 Agent 数据。 |
| **自托管 - Docker Compose** | 你 | 仅服务器费用 | ✅ 能 | 官方 docker compose 一键起 `langfuse-web` + `langfuse-worker`，`docker compose up` 后访问 `http://localhost:3000`。适合本地/低规模；官方明确"非 HA，不提供横向扩展/长期备份"，生产需加 HA/监控/备份（来源：docker-compose 文档）。 |
| **自托管 - Kubernetes / Terraform / Helm** | 你 | 基础设施费用 | ✅ 能 | 生产级、可横向扩展、支持备份与资源限制，官方提供部署文档（来源：https://langfuse.com/self-hosting.md 中列出的 Kubernetes/Terraform 部署路径）。复杂度最高。 |
| **Langfuse MCP server** | 随任意后端（云或自托管） | 复用已有后端的 API key | ✅ 能（经其查询接口取完整 trace） | 在 `https://your-domain.com/api/public/mcp` 暴露 MCP 端点（Basic Auth + streamableHttp），可用任意 MCP 客户端远程查询 traces/observations、分析指标（来源：https://langfuse.com/docs/api-and-data-platform/features/mcp-server.md）。适合让 agent 自身消费观测数据。 |
| **Langfuse CLI** | 本机工具 | 免费 | ✅ 能 | `npx langfuse-cli api <resource> <action>` 直接在终端查 trace/observation/score 等（来源：https://langfuse.com/docs/api-and-data-platform/features/cli.md）。无需打开 Web UI。 |
| **只用 Public API / SDK** | 随意 | 免费 | ✅ 能 | `web/public/*` REST API 与各语言 SDK（如 `langfuse.get_client()` → 查询客户端）可直接拉轨迹（来源：https://langfuse.com/docs/observability/sdk/overview.md）。 |

自托管的容器与存储（来源：https://langfuse.com/self-hosting/deployment/infrastructure/postgres.md、自托管总览）：`langfuse-web`（Web/API）与 `langfuse-worker`（后台）两个容器；依赖 PostgreSQL（事务数据：users/orgs/projects/datasets/加密的 API keys/settings）、ClickHouse（OLAP：traces/observations/scores）、Redis/Valkey（缓存/队列）、S3/MinIO（原始事件与多模态附件）。因此**自托管方案的观测能力上限取决于是否保留了原始 traces/observations 数据**——只要数据入库，子代理内部步骤即完整可查。

> **结论 Q3**：方案按「需要多大规模与是否介意数据出域」取舍——想零运维就 **托管 Cloud**；想数据留在本地、个人/小团队就用自托管 **Docker Compose**（`http://localhost:3000`）；要生产级高可用就 **Kubernetes/Terraform/Helm**；不想开 Web UI 就用 **MCP / CLI / Public API** 消费。四种方案只要数据已上报，都能看到子代理内部步骤。

---

## 4. 能否不登录 Langfuse 平台、在本地直接看 trace

**结论 Q4：可以本地离线看，但"登录"分两种情况——若指不需要任何外部云账号，则可以；若指完全不输入任何凭据，则初始仍需本地创建一次账号项目以取得 API key。**

分点说明（均为官口径）：

1. **自托管无需联网**：Langfuse 官方 Networking 文档明确 "Langfuse does not require internet access"（仅 LLM Playground / Evals 等功能需要访问 LLM API，来源：https://langfuse.com/self-hosting/security/networking.md）。即离线环境也能自托管并本地看 trace。
2. **自托管后仍需"本地登录"一次**：Docker Compose 起后访问 `http://localhost:3000`，首次需在本地创建账号、组织、项目，才能获得该项目的 **public/secret key** 填入 SDK（来源：docker-compose 文档与 onboarding 流程）。这是本地数据库里的一次性注册，**不是外部云账号**，也不需要联网。
3. **trace 数据存本地哪里**：traces/observations/scores 落入 **ClickHouse**（OLAP 存储）；PostgreSQL 存放事务数据与项目配置。因此数据完全在本机（来源：postgres 文档 + 自托管总览）。
4. **不依赖 Web UI 的本地查看方式**（可完全不带 UI）：
   - **Langfuse CLI**：`npx langfuse-cli api trace get <id>` / `list` 等在终端查 trace（来源：https://langfuse.com/docs/api-and-data-platform/features/cli.md）。
   - **MCP**：连 `http://localhost:3000/api/public/mcp`，用任意 MCP 客户端/agent 查询（来源：https://langfuse.com/docs/api-and-data-platform/features/mcp-server.md）。
   - **Public API**：直接调 `web/public/**` 取 trace。
   - **SDK 查询客户端**：`get_client()` 提供查询方法（来源：https://langfuse.com/docs/observability/sdk/overview.md）。
   - **直接 SQL**：数据就在你自托管的 ClickHouse / PostgreSQL 里，可绕过平台直接查询原始表。
5. **关于"Debug 模式/本地日志"**：Langfuse 本身是集中式后端而非注入式 debug 工具；若只想脚本内快速自检 trace 有没有生成，可用客户端 `auth_check()` + `langfuse.flush()` 并打印 SDK 日志（关闭 `silent`），但没有官方"纯本地文件导出"的离线 UI 之外的 debug 输出模式。

> **结论 Q4（一句话）**：可本地离线看 trace——自托管把 traces 存进本机 ClickHouse + Postgres，不依赖外部云账号且无需联网；首次仍需一次**本地**账号创建以取得 API key。之后可用 CLI / MCP / Public API / SDK 查询，甚至直接 SQL，不必登录任何平台门户。

---

## 来源

- Langfuse SDK Overview（v4、`get_client`/`auth_check`、Python ≥3.11、Cloud 区域 base URL）：https://langfuse.com/docs/observability/sdk/overview.md
- Langfuse SDK Instrumentation（@observe、propagate_attributes、start_as_current_observation、flush 说明）：https://langfuse.com/docs/observability/sdk/instrumentation.md
- Langfuse SDK v3 → v4 迁移指南（CallbackHandler 新路径、start_observation、update_current_trace 拆分、CallbackHandler(update_trace) 移除）：https://langfuse.com/docs/observability/sdk/upgrade-path/python-v3-to-v4.md
- LangChain/LangGraph 官方集成页（CallbackHandler 用法）：https://langfuse.com/integrations/frameworks/langchain.md
- LangGraph cookbook（propagate_attributes、run_name、Trace Name / Name 列）：https://langfuse.com/integrations/frameworks/langgraph.md
- LangChain Deep Agents cookbook（子代理交互自动入 trace、无需自定义 callback）：https://langfuse.com/integrations/frameworks/langchain-deepagents.md
- Langfuse 观测概览（trace/observation 概念）：https://langfuse.com/docs/observability/overview.md
- Langfuse 数据模型（trace id、嵌套 observations、observations-first 拷贝）：https://langfuse.com/docs/observability/data-model.md
- Agent Graphs（Aggregated vs Expanded 两种视图）：https://langfuse.com/docs/observability/features/agent-graphs.md
- 自托管总览（Web+Worker、Postgres/ClickHouse/Redis/S3、K8s/Terraform）：https://langfuse.com/self-hosting.md
- 自托管 Docker Compose（docker compose up、localhost:3000、非 HA 说明）：https://langfuse.com/self-hosting/deployment/docker-compose.md
- 自托管基础设施 Postgres（事务数据与轨迹/评分的存储分工）：https://langfuse.com/self-hosting/deployment/infrastructure/postgres.md
- Networking（离线能力 "does not require internet access"）：https://langfuse.com/self-hosting/security/networking.md
- MCP server（`/api/public/mcp`、Basic Auth、streamableHttp）：https://langfuse.com/docs/api-and-data-platform/features/mcp-server.md
- CLI（`npx langfuse-cli api <resource> <action>`）：https://langfuse.com/docs/api-and-data-platform/features/cli.md
- langfuse-python SDK 仓库：https://github.com/langfuse/langfuse-python
- Langfuse 文档机器可读索引（定位 v4 文档结构）：https://langfuse.com/llms.txt