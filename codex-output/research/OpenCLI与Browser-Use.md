# PlatformSearcher 的浏览器交互选型

2026-12-24 · [第六轮决策与权重](../../interaction/grilling-第六轮-十候选调研.md) · 官方文档与源码静态调研。链接指向滚动分支，试点应记录版本。Browser Use 按 README 的 1.0 接口讨论，[0.x 迁移说明](https://github.com/browser-use/browser-use/blob/main/MIGRATING.md)另列。

**建议 Q47 默认给 Collector 一次搜索、一页结果或一次详情读取这样的工具，遇到未知页面才逐步观察、操作和复核。Q48 建议按访问方式审批只读适配器。** 首个试点用 Pinterest 检验这一选择。保留 Deep Agents 的调度权，先分别测试两种后端，避免同时控制一个标签页。

## 谁决定下一步

| 入口 | 一轮执行 | 对 Collector 的影响 |
|---|---|---|
| [OpenCLI 站点命令](https://github.com/jackwener/OpenCLI#for-humans) | 外部 Agent 选命令，适配器执行预写流程并返回字段 | 稳定路径可减少逐步决策，站点接口变化需维护适配器 |
| [OpenCLI browser](https://github.com/jackwener/OpenCLI#how-it-works) | 外部 Agent 读取 DOM 快照，选择点击、输入、等待或提取网络响应，再观察 | 可逐步排查，需外层处理停滞、重试和终止 |
| [Browser Use CLI / MCP](https://github.com/browser-use/browser-use#readme) | 外部 Agent 写 Python，通过持久解释器调用浏览器辅助函数或 Chrome DevTools Protocol，MCP 暴露 browser_exec | 一次可组合多个动作，变量可跨轮复用，必须管理执行权限和残留状态 |
| [Browser Use Python Agent](https://github.com/browser-use/browser-use/blob/main/browser_use/__init__.py) | [Agent(task).run_sync()](https://github.com/browser-use/browser-use#readme) 把任务交给内部模型循环，模型根据代码输出继续行动 | 可委派整个子任务，需额外约束模型调用、超时及中断，单独统计内外两层成本 |

### 用同一条 Pinterest 搜索检验差异

[第五轮 Q48](../../interaction/grilling-第五轮问题.md) 提出首版避开 Pinterest 私有接口，这一点仍待决定。[适配器公共代码](https://github.com/jackwener/OpenCLI/blob/main/clis/pinterest/utils.js) 通过站点内部 `/resource/` 接口请求数据。只读描述的是操作效果，不能据此推断访问方式获得许可。若采纳第五轮提案，优先试 OpenCLI browser 的页面操作，对照 Browser Use 本地页面操作。仅在平台许可且项目接受内部接口依赖时，才把站点命令纳入试点。

[search-pins.js](https://raw.githubusercontent.com/jackwener/OpenCLI/main/clis/pinterest/search-pins.js) 将搜索声明为只读，使用 COOKIE 策略，必填 query，默认 25 条，上限 100 条。示例 `opencli pinterest search-pins "ceramic lamp" --limit 10`。先保存 pinId、标题、描述、发布者、画板、imageUrl 和来源 url。**imageUrl 只能证明拿到了地址**，图片下载、视频、字幕和页面证据要分别验收。空结果异常应保留诊断信息，复核登录状态与页面后再判断是否确实无结果。

用 [Browser Use 的 Python / CDP 执行方式](https://github.com/browser-use/browser-use#readme) 对照时，保持同一查询和目标字段，依次读取搜索页、滚动、按 Pin ID 去重，达到 10 条或连续两轮无新增就停止。记录缺字段和停止原因。这个流程是拟议测试，尚未验证实际页面。

## 会话、登录与权限

- [OpenCLI 连接](https://github.com/jackwener/OpenCLI#2-install-the-browser-bridge-extension)使用 Chrome 扩展和本地守护进程。按[标签页回收规则](https://github.com/jackwener/OpenCLI#close-temporary-browser-tabs-after-use)，多步任务复用命名会话，结束显式关闭。自建页可关闭，绑定的已有页保留。会话名称不能隔离账号。将扩展装在专属配置内，仅允许经过审核的命令和参数，禁用任意 run-code 与写操作。
- [Browser Use 登录与安全说明](https://github.com/browser-use/browser-use#readme)区分当前 Chrome、配置副本与持久目录。优先验证本地 `Browser('chromium', user_data_dir='~/bu-profile')`，显式配置有界面运行，首次人工登录并重启复验。默认云浏览器不符合本地要求。共享机器上的本地调试端口存在其他用户接入风险。
- [Browser Use 信任模型](https://github.com/browser-use/browser-use/blob/main/MIGRATING.md)下，域名限制与敏感值遮蔽无法隔离模型生成的 Python。执行环境应隔离文件、凭据与网络权限。两条路径都应把网页文字当作数据。遇到登录挑战时暂停 Collector，进入 `WAITING_FOR_USER`，Reviewer 继续消费已保存记录。恢复时重查页面身份和最后一个 Pin ID。

## 按第六轮权重验收

以下为同机对照计划，暂无跑分。固定专属浏览器环境、查询集和保存策略，分开记录冷启动与热会话。

| 维度 | 权重 | 比较方法 |
|---|---:|---|
| 操作可靠性 | 25% | 重复搜索、滚动、详情返回及人工接管，统计完成率、重复率、恢复失败与活动标签峰值，超过两页单列 |
| 执行效率 | 20% | 每十条有效结果统计耗时、模型轮数、输入输出 token、峰值上下文，计入内部 Agent |
| 信息获取 | 20% | 人工抽样核验字段与来源，分别统计图片、视频、字幕、截图的实际可读文件，元数据始终落盘，媒体按 Orchestrator 指令保存 |
| Deep Agents 集成 | 15% | 比较异步子进程封装与 Python 调用，测试取消、异常传递、跨任务状态泄露和 Reviewer 是否继续 |
| 本地浏览器 | 10% | 验证可见窗口、首次登录、重启保留、专属目录、手动接管与恢复 |
| 工程可持续性 | 10% | 记录扩展与守护进程部署、Python 版本锁定、站点改版修复工时，核对 [OpenCLI 许可证](https://github.com/jackwener/OpenCLI/blob/main/LICENSE)和 [Browser Use 许可证](https://github.com/browser-use/browser-use/blob/main/LICENSE) |

若适配器漏掉关键字段，先用可见页面核查，再决定补充详情工具或切换通用流程。若内部 Agent 的恢复成功率没有改善，优先保留单层调度，减少重复决策。
