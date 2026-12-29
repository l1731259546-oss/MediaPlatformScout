---
name: verify-media-platform-scout
description: 验证 MediaPlatformScout 的 Web 工作台、CLI 任务干预、浏览器人工接管与 HTML 交付。改动采集流程、前端或验收回归时使用，默认离线，交互由 Muse 操作。
---

先读 [验证地图](features/README.md)。在仓库根目录执行。离线入口禁止加载 .env。不得外发原始证据、驱动共享任务或使用个人账号。任何真实模型请求须另获 Tang 本次授权，零模型不接 LangSmith。

## Launch

使用已有 codex-output/.venv 和本仓库 tests、src、fixtures。缺环境由 Muse 在 codex-output 执行 uv sync --locked 后再试。首次运行从空目录开始。

```bash
codex-output/.venv/bin/python -B .cursor/skills/verify-media-platform-scout/scripts/verify.py prove
```

自动打印 Evidence 路径及 READY，完成后退出。复用 tests/web_frontend.py 的离线模型传输和首件图片夹具，HTTP 服务和 CLI 工作进程为项目实现。每次独立播种蓝杯、等待、红杯、再次等待，使用随机回环端口。禁止绑定时仅 prove 允许 pipe-http。此时真实处理器经管道收发 HTTP，没有 TCP、网页渲染或站点访问。

## Doctor

两模式发命令前都执行一次只读检查。GET / 校验当前进程生成的页面令牌和控件，GET /api/state 核对独占数据源、空闲态和无活动任务。doctor.json 记录前端 SHA256。用以下命令核对本地源码指纹，须与本批一致。交互时再核对页面来源含本批目录名。无 READY、版本变化、源不符或已有任务即停止，关闭自有实例后重启。不要试探固定端口上的其他服务。

```bash
sha256sum codex-output/src/dev_platformsearcher/web_frontend.py
```

## Drive

prove 依次通过 /api/command 发送 start、status、budget、export、revise、resume、stop，按 /api/state 的回执和条件推进。Muse 按[交互单](MUSE.md)操作真实 DOM，另核对登录接管。默认 Web 生产入口在 codex-output 下运行 uv run python -m dev_platformsearcher.web_frontend，使用 8765 和 OpenCLI，点开始会调用配置的模型。离线验收只启动本技能入口。

## Evidence

每批 .scratch/tmp/verify-scout/ 下独立目录。保留 doctor.json、逐动作 request/state JSON、reviews.json、guard.json、result.json 及任务目录的 SQLite、图片和 HTML。prove 必须退出 0、PASS、closed=true，核对版本历史、图片字节、阶段页不变、最终页仅红杯。工作进程审计禁止联网和读取 .env，检查 blocked 为空、模拟端点匹配、追踪关闭及 trace_id 全空。首图仅用于验证传输，未验证视觉分类。Muse 另存动作前后截图、可访问性树、文件与判定，不保存请求头、页面源码、令牌或登录信息。

## Cleanup

prove 的 finally 自动停服务、收回 CLI、删除 seed.json。muse 先结束任务，再关闭本次页面和浏览器，服务终端 Ctrl+C。核对 result.json 的 closed 与证据保留。异常时只处理本批 PID，不按进程名清场，不删失败批次。一个实例只跑一个任务，重试另起新批。

## Helpers

唯一可执行脚本 scripts/verify.py。自动命令见 Launch。Muse 在能绑定回环的产品宿主机运行以下命令，保持终端开启，使用 READY 后打印的地址和两条需求。若返回 NOT_VERIFIED，记录缺少 TCP，禁止公开转发。

```bash
codex-output/.venv/bin/python -B .cursor/skills/verify-media-platform-scout/scripts/verify.py muse
```

## P5 · 当前公开站点试点

按 [公开站验证卡](features/public-sites.md) 和 [Muse M5](MUSE.md#m5) 逐站资格检查。优先 Unsplash，其次 Openverse、Wikimedia Commons。每次只测一站一件，停止于首个通过且人工核图一致的站点。先回传检查结果，选站后复用同一站点规则接 Web，再核对 8 次剩余模型硬限额。禁止测试自动升级为模型运行。

## P4 · Pinterest 已归档，停止执行

search-y6krk9ib 确认详情登录阻断。Tang 已决定停止迭代。以下仅作历史记录，由 P5 取代。

仅在 Tang 逐次批准平台范围、需求两版、预算和停止条件，且 [M4 启动检查](MUSE.md#m4) 全部通过后，由 Muse 作为用户操作同机 Web 工作台。判据见 [Pinterest 验证卡](features/pinterest.md)。本段独立于 prove、muse 和 M2，不顺带执行。真实入口使用生产工作台和 OpenCLI，不能将脚本的合成数据、网络拦截、自动 Doctor 或自动清理能力视为生产功能。

- **启动与检查** 按 M4 开独占实例，核实前端版本、源、任务空闲、模型硬限额与隐私边界。未满足即停在点击前。
- **交互** 只用真实控件提交和干预。登录墙、验证码、明确限制优先于任何动作清单。禁止为了补齐覆盖重试站点。
- **取证与关闭** 按 M4 复核事件、交付、用量和 Trace，关本批实例，保留脱敏记录。P4 逐项判定，不自动签收 C11–C13。
