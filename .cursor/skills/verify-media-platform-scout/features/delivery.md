# 作品信息流和 HTML 交付

用户核查每件作品的图、理由和提示，按版本查看通过项。

## Sub-features

- card 审核详情
- stage 阶段快照
- final 最终结果

## How to get to it (user POV)

Web 作品信息流、导出阶段页、实时结果、最新阶段页、最终交付。CLI 输入 export，再打开任务目录 HTML。

## Driving it with HTTP + Muse

Preconditions: 按验证地图启动独占批次，Doctor 通过，沿交互单顺序执行。

- 首件通过时检查 #feed article img 加载且有理由。点 [data-act=export]，打开 #reports a 的最新阶段页和实时结果，保存蓝杯截图。
- 复审后检查蓝杯仍可见且拒绝，红杯通过并提示缺评论。终止后打开最终交付，只有红杯。重新打开 stage-*.html 仍是蓝杯。
- 断网打开任务目录 final.html，对照审核记录和媒体相对路径。

## Gotchas

红杯无图为夹具设计，蓝杯图片是合成传输样本。无图不代表拒绝。不要点击 example.invalid 外链。
