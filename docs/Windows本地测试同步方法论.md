# Windows 本地测试同步方法论


日期：2027-01-01
适用：MediaPlatformScout，Linux 云电脑（Muse + Codex）与 Windows 本地协作测试

## 1. 背景与问题

- 云电脑出口代理重签证书，移除证书跳过后云端真实站点 TLS 校验失败，真实测试改到 Windows 本地跑。
- 本地测试结果回传麻烦：日志、截图、HTML 分散，手动拼凑效率低。
- 本地回传目录不是阿里云盘同步目录，结果包不会自动上云，云端读不到。

## 2. 目标

人工粘贴运行一条命令回车、点一次开始采集、测完告知 muse一句。其余由 Muse 完成：接管 Windows 本地申请、Windows 本地取包同步云盘、Linux 云电脑读包分析、指挥 Codex 修 bug、推送新代码、给下一轮命令。

## 3. 角色分工

| 角色 | 职责 |
| --- | --- |
| Tang（Windows 本地） | 粘贴启动命令、核对预填参数、点开始、处理登录/人工验证、授权 Muse 接管电脑取包 |
| Muse（云电脑） | 生成每轮命令、接管取 result.zip、上传阿里云盘、读包分析、指挥 Codex、提交推送 GitHub |
| Codex（云电脑） | 编码修复、零模型回归、同步项目文档 |
| 阿里云盘 | 结果包归档：`ForBotWorkSpace/Muse任务文件/Dev_MediaPlatformScout/Windows本地测试result包/` |

## 4. 一轮同步的完整流程

### 4.1 准备（Muse）

1. Codex 修复完成、零模型回归通过后，Muse 提交并推送 NewWay 分支。
2. Muse 生成本轮 PowerShell 命令，包含：`git pull`、新 `MPS_BUDGET_ID`、模型不限（或本轮上限）、后端、回传目录、预填站点地址/需求/浏览上限。

### 4.2 本地测试（Tang）

1. 在仓库根目录粘贴命令回车。
2. 工作台打开，核对预填参数，点「开始采集」。
3. 产品 Chromium 自动浏览审核；Tang 只处理登录、人工验证弹窗。
4. 测试结束（正常、失败、等待超时都算）自动生成脱敏 `result.zip` + `ready.json` 到本地 inbox。
5. Tang 在muse对话说「Windows本地测完了」。

### 4.3 取包与同步云盘（Muse）

1. Tang 授权接管Windows 本地后，Muse 在本地 inbox 找最新 `result.zip`，通过浏览器上传到阿里云盘对应文件夹。
2. 只取 result.zip，不碰 `.env`、终端、其他文件。
3. 文件名带 run-id 前缀，如 `result-69922167.zip`，避免多轮覆盖。
4. 确认上传成功后才算同步完成。

说明：本地 inbox 不是云盘同步目录，包不会自己上云；「同步」这一步由 Muse 接管取包 + 上传完成。若以后本地客户端设好同步文件夹，此步可省。

### 4.4 读包分析（Muse）

解包后按固定口径报告：

- 是否交付 `final.html`（或部分结果标记）
- 已浏览 / 已审 / 通过件数、浏览上限
- 模型实际用量
- 停止阶段与原因、诊断信息
- 证据支持的根因判断；证据不足时明说，不猜
- 建议修复项、仍需 Tang 确认的表现

结果包内容（允许清单，清单外不进包）：

```text
result.zip
├─ manifest.json       # 版本、后端、上限、用量、停止原因、是否交付
├─ summary.md          # 结果摘要与主要错误
├─ logs/events.jsonl   # 脱敏事件
├─ logs/diagnostics.json # 异常类型、阶段、脱敏堆栈
├─ html/final.html     # 或 partial.html 并标记部分结果
└─ screenshots/report.png # 脱敏报告截图
```

脱敏：`.env`、Cookie、令牌、原始请求头、任务数据库、浏览器 profile 永不进包；URL 去参数和凭据；日志路径占位符化。

### 4.5 修 bug 与下一轮（Codex + Muse）

1. Muse 把包内证据写成修复指令给 Codex；Codex 修复 + 零模型回归，不加站点专属规则。
2. Muse 提交推送，生成下一轮命令（新 budget ID、按需换站点/后端/上限）。
3. 回到 4.2，直到完整交付 HTML 或 Tang 叫停。

## 5. 首次配置（只做一次）

- Windows 本地 clone 仓库，`codex-output/.env` 手填模型三角色与 `OPENAI_API_KEY`/`OPENAI_BASE_URL`。
- `uv sync` 装依赖；browser-use 组件装到 `codex-output/tools/browser-use/.venv`；Chromium 就绪；doctor 全 OK。
- 阿里云盘建 `ForBotWorkSpace/Muse任务文件/Dev_MediaPlatformScout/Windows本地测试result包/`（Muse 已建）。
- Tang 授权 Muse 接管电脑取包的范围：只取 inbox 下的 result.zip。

## 6. 异常处理

| 情况 | 处理 |
| --- | --- |
| 启动失败（组件未就绪、预算 ID 冲突） | 也生成脱敏部分报告包，写明卡在哪一步 |
| 测试失败无诊断 | 视为 bug 先修诊断记录，下一轮再定位根因（2027-01-01 已修） |
| 回传/上传失败 | 包留本地，下次启动自动重试；界面显示待发送路径 |
| 云盘读不到包 | 先查本地 inbox 是否有包、是否已上传，不猜同步状态 |
| 登录墙/CAPTCHA | 交 Tang 人工处理；明确拒绝访问则停止，不绕过 |

## 7. 边界

- Muse 只交互阿里云盘 `ForBotWorkSpace/Muse任务文件`，不碰其他文件夹。
- 接管 Windows 只在 Tang 当次授权下，只取结果包；终端、脚本、`.env` 保持屏蔽。
- 每轮真实模型测试经 Tang 同意（点开始即确认）；模型选择权在 Tang。
- 优化项目过程中不加站点专属 JS 预设；保持设计初衷使用开源项目Open CLI、browser use浏览器操作层判断作品。

## 8. 实测记录

- 2027-01-01 首轮：Sketchfab FBX，上限 15，Browser Use。结果 failed，浏览 0/15，Collector 探索约 75 秒失败，包内无诊断。同步路径全程走通：本地取包 → 云盘 `Windows本地测试result包/result-69922167.zip` → 读包 → Codex 修诊断丢失 → 推送 → 下一轮命令。
## 结果包本地位置

运行完 result.zip 放项目内 `interaction/result-inbox/<run-id>/`，与项目统一管理，不放 `C:\Users\Admin1\ForBotWorkSpace`。启动命令 `--result-inbox ".\interaction\result-inbox"`。
