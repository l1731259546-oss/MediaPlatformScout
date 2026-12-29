# 终止与隔离

用户可撤销终止操作，确认后获得已审核结果。

## Sub-features

- cancel 取消确认
- stop 停止并落盘
- reset 新批隔离

## How to get to it (user POV)

Web 终止按钮和浏览器确认框。CLI 输入 stop 会直接终止。

## Driving it with HTTP + Muse

Preconditions: 按验证地图启动独占批次，Doctor 通过，沿交互单顺序执行。

- 在再次确认时点 [data-act=stop]，先取消，#controls 仍可操作，ID 不变。
- 再次点击并确认，等待 #controls 隐藏、#start 可用、最终交付出现，检查 #counts 与报告一致。
- 新开 muse 批次应空闲且无前批卡片。

## Gotchas

自动 prove 只覆盖确认后的命令。不要用 Ctrl+C 代替产品终止，结束后先取证再关闭服务。
