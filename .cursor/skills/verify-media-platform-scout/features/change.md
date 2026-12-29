# 运行中干预与复审

用户扩充浏览额度并修改筛选条件，历史作品只重审。

## Sub-features

- budget 增额
- revise 版本切换
- history 不重扣

## How to get to it (user POV)

Web 预算 +1、改需求、提交变更。CLI 输入 budget +1 及 revise 后接完整 JSON。

## Driving it with HTTP + Muse

Preconditions: 按验证地图启动独占批次，Doctor 通过，沿交互单顺序执行。

- 在第一次等待点选 [data-act=budget]，核对 1 / 3，随后先按交付页指引导出蓝杯阶段页。
- 点 #edit，#revision 填终端第二条完整需求，点 #change button。CLI 等价结构为 revise {"requirement":"改为红色茶杯","history":"all"}，夹具只用终端原文。
- 核对 #current 版本 2，蓝杯不通过且有理由，仍为 1 / 3。对照 reviews.json 同一作品两版本。

## Gotchas

不要把“不通过”误读成“通过”。等待新版本卡片出现再继续，未导出时无法验证快照。
