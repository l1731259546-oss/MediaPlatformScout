# Scout 用户路径验证地图

以本目录维护验收范围。按 [技能入口](../SKILL.md) 启动。自动与 Muse 各用一个空批次，禁止共用 profile、端口或旧数据。每次只运行所需层，修复后先复现失败路径再回归相邻路径。

|层级|触发与入口|判据与责任|
|---|---|---|
|P0 每次核心变更|prove 跑 Web HTTP → CLI → SQLite/HTML|七动作及副作用全过。改接口另跑 codex-output 下 .venv/bin/python -B tests/web_frontend.py，检查 403、409、404|
|P1 用户交互|Muse 在同机浏览器按交互单逐步点击|真实 DOM、按钮可用性、拒绝理由、图像、终止取消、交付可打开，各自留图|
|P2 浏览器变更|Muse 在 codex-output 下运行 .venv/bin/python -B tests/c13.py --browser，独立核对 OpenCLI 接管|T01/T02/T03/T10 模拟站，区分自动恢复和人手操作。代理另查 tests/browser_proxy.py 的离线项|
|P3 语义和压力|Muse 先复核已存 C11–C13 批次，缺失再申请|C12 v3 等质 0/6、启动 0/12 达标，速度优势未证实。禁止凭短夹具推断生产性能或追加 live|
|P5 当前公开站试点|[Muse M5](../MUSE.md#m5) 与 [逐项判据](public-sites.md)|通用协议、本地模拟站、双后端独立运行，每端浏览上限 15，模型总预算 100 含既有消耗|
|P4 Pinterest 已归档，停止执行|[Muse 操作单](../MUSE.md#m4)＋[逐项判据](pinterest.md)，Tang 单次授权后独立执行|真实 Web + OpenCLI，记录登录阻塞、真实作品、干预与交付，不能用首页 200 或模拟站代验|

## 用户路径

1. [建任务与观察进度](start.md)
2. [运行中干预与复审](change.md)
3. [等待接管与访问受限](takeover.md)
4. [作品、阶段页与交付](delivery.md)
5. [取消终止、确认终止与隔离](stop.md)
6. [已归档的 Pinterest 试点](pinterest.md)
7. [公开站筛选及正式试点](public-sites.md)

HTTP、Web 点击、独立 CLI、OpenCLI 浏览器分别标记 PASS / FAIL / NOT_VERIFIED。缺前置或不可达记录命令、阻塞及未覆盖入口。夹具缺少约定等待点、图片或审核历史属于该旅程 FAIL，保留现场。预期与实测冲突立即停止该路径。每项关联批次、操作、状态与第二证据。不得跨入口代验。

上次 C13 基线通过 T02/T04/T07/T11/T12，另九项见 [Muse 交互单](../MUSE.md)。本技能不自动改验收框。前端改变时同步控件和入口，新增场景需写前置、可观察结果与失败条件。
