# 等待、恢复和访问受限

用户在原浏览器处理登录，遇到明确限制则停止对应访问。

## Sub-features

- wait 等待
- resume 恢复
- restrict 停止访问

## How to get to it (user POV)

Web 检查并继续，CLI 输入 resume。真实登录操作发生在产品已打开的采集标签页。

## Driving it with HTTP + Muse

Preconditions: 按验证地图启动独占批次，Doctor 通过，沿交互单顺序执行。

- 红杯需求已生效时点 [data-act=resume]，等 #wait 出现再次确认，计数 2 / 3，最新红杯通过。
- 按 Muse 交互单的独立浏览器段操作 /start 和 /restricted，核对登录前后任务与预算以及限制后的访问记录。

## Gotchas

真实 Pinterest 改按 [P4](pinterest.md) 执行。没有安全接管渠道时停在等待点，不套用模拟登录流程。

JSON 等待无登录校验。若丢失登录前置、控制不到原目标或没有授权，不能签接管通过。不要绕过限制。
