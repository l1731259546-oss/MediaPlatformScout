# 建任务与观察进度

用户提交一次需求，看到任务身份、额度和三个角色的活动。

## Sub-features

- start-form 输入和提交
- start-state 状态和任务隔离

## How to get to it (user POV)

Web 首页输入需求与上限，点开始采集、状态。独立 CLI 用 --feed 或 --browser-url 创建，运行中输入 status。

## Driving it with HTTP + Muse

Preconditions: 按验证地图启动独占批次，Doctor 通过，沿交互单顺序执行。

- 填入终端首条蓝杯需求到 #req，#limit 填 2，点 #start。核对 #source 的任务 ID、#agents 三角色、#counts 为 1 / 2。
- 点 [data-act=status]，核对 #msg 回执和首件通过。刷新后应保持同 ID，运行中禁止二次开始。
- 独立 CLI 在 codex-output 执行 .venv/bin/python -B tests/c06.py --offline，检查进程回执与退出码。

## Gotchas

冷启动时等待页面就绪，90 秒内未到首个等待点记失败。生产 Web 的 --feed 也可能调模型。
