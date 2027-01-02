# MediaScout

工作台与 CLI 共用通用浏览器操作层。手动填写获准的列表页地址，选择执行器。Collector 根据本次页面观察选择作品和证据。详情见[通用浏览器操作层](../docs/MediaScout通用浏览器操作层调整方案.md)。

## 运行依赖与角色

pyproject.toml 固定 Deep Agents、LangChain、LangChain Core、LangGraph、LangChain OpenAI 和 LangSmith 的版本，uv.lock 固定传递依赖。复现时使用 `uv sync --locked`。升级后检查 `uv lock --check`、`uv pip check` 并回归 B04、B05、C02。

三个业务角色独立配置。框架默认 general-purpose 助手保持可用。技能仅挂载到 OpenCLI Collector，主 Agent 获取清单摘要。规划与审核的可选思考参数见[环境变量说明](环境变量说明.md)。

## 任务状态

`TaskState.create(root, requirement, limit)` 创建独立任务。保存返回的 task_id，后续用 `TaskState.open(root, task_id)` 重新读取。每个任务的 task.sqlite3 保存需求版本、预算变更和首次详情访问。只提供状态读回，不自动恢复浏览器。

- `progress()` 返回当前需求、版本、上限、已用与剩余。预览、重审不调用计数接口。
- `enter_detail(WorkKey(platform, work_id))` 登记实际进入详情。已登记身份重放不扣额。用尽后新增身份抛出 BudgetExhausted。调用方须在实际打开新详情前检查剩余并协调并发。
- `revise(text)` 接收完整的新要求，保留历史和已用额度。相同内容重放不升版。
- `change_budget(delta=50)` 增加 50，或用 `change_budget(limit=100)` 设置绝对上限。降低到已用以下时，剩余为零且保留访问历史。

## 作品与审核历史

`WorkStore(task).save(key, source, metadata=..., missing=..., media=...)` 追加采集快照，返回 Capture。每个 MediaInput 接收用途、MIME 和字节或二进制流。调用方负责关闭输入流。用 captures(key) 查回各来源和媒体引用，用 keys() 按首次保存顺序枚举作品。

迁移时完整复制任务目录。媒体引用采用任务内的 `media/<随机ID>`。未来 Web 服务可在鉴权后用 `with store.open_media(ref) as stream` 读取已登记文件，配合 MediaRef 的大小和类型响应。原始文件路径无需暴露给客户端。数据库只登记成功写完的文件，常规异常会清理本次新文件。进程意外中止可能留下未登记文件，引用接口不提供这些文件。

`record_review(key, version, capture_id=..., decision=..., reason=..., evidence_note=..., trace_id=...)` 记录正常判断。技术异常改传脱敏的 error，避免传递凭据或原始异常堆栈。用 reviews(key, version) 查看指定版本，省略 version 查看全部历史。正常结论或第三次技术失败后禁止追加同版本尝试。审核不会删除采集快照或媒体。

## 脚本查重

`deduplicate(store)` 生成候选分组。交付时使用 `deduplicate(store, version=需求版本号)`，只纳入该版本审核通过的快照。每组由首个匹配的作品代表，成员保留身份、原因和各来源。hints 是疑似重复提示，unavailable 列出未能解码比对的作品。按相同配置从持久化材料重算结果，无需写回额度或审核记录。

默认按身份及完整原始媒体比对。遇到材料缺失、局部重合、相同标题或疑似水印时优先保留。仅当用户要求每项目一件且元数据包含可靠的同平台 project_id 时，才传 `by_project=True`。

单图像素比较使用可选的本地 FFmpeg，仅通过管道读取本地 PNG/JPEG。当前解码限制为 32 MiB、4,194,304 像素、5 秒。未安装或 `compare_images=False` 时仍可按原始媒体哈希查重。可验证的无损裁剪需要保留至少 60% 面积且定位唯一。缩放、重编码和复杂水印可能漏检，风格近似不会单独触发合并。

## MediaScout 0.2.0 Linux 内测包

从 NewWay 的 codex-output 目录构建。需要 Git、Python 3.12、uv 0.14 和可用的依赖缓存或安装网络。发布整个 dist 目录。请用下列构建器加入技能与 Bridge，直接运行 uv build 会缺少这些资源。安装器先比对本地 SHA-256 清单，来源可信性仍需由分发方确认。

```bash
python3 tools/build_release.py
python3 dist/install_release.py "$HOME/.local/opt/mediascout/0.2.0"
python3 dist/install_release.py --verify "$HOME/.local/opt/mediascout/0.2.0"
export PATH="$HOME/.local/opt/mediascout/0.2.0/bin:$PATH"
mediascout doctor
mediascout demo
```

首次安装由 uv 按发行目录中的 uv.lock 联网补齐主环境依赖，再装 wheel、检查依赖、自动运行 doctor 并校验安装文件。完整 dist 可复制到仓库外运行。安装器仅接受新目录，已安装环境用 --verify 复核。验装自动使用指定目录内的解释器、临时用户数据和离线替身，依次运行 package_check 与工作台七动作。安装和验装都可加 --port 指定 doctor 检查的空闲端口。浏览器后端及 Chromium 仍按下方说明独立准备。

doctor 显示开发或发行模式、安装元数据版本、声明版本、解释器、安装和加载目录。版本不一致时告警并返回非零。开发环境请用 uv sync --locked 更新元数据，发行环境请核对 PATH 或直接使用目标 bin/mediascout。验装不应直接通过源码解释器运行 tests/package_check.py。

进入 http://127.0.0.1:8765/，保留默认蓝色茶杯需求和上限 3。蓝杯出现后点预算 +1，导出阶段页，改为“只保留红色茶杯”，待蓝杯复审为不通过后点检查并继续。出现红杯后点终止并打开最终交付。刷新后可看历史交付。演示只识别这两种颜色，任务使用合成插图和固定响应，浏览器只需打开工作台。退出服务用 Ctrl+C。可用 --port 调整端口。doctor 的 NOT_VERIFIED 表示需在目标主机复核。

### 数据与升级

- 默认配置在 ~/.config/mediascout/config.toml。复制发行目录的 config.example.toml 到此处，权限 0600。进程环境优先，demo 不加载该文件。
- 默认数据在 ~/.local/share/mediascout/，子目录 tasks、demo、tools 分别存放正式任务、演示任务和独立浏览器工具。登录态沿用 ~/.mediaplatformscout/profiles/<配置名>。可在环境中设置 MPS_HOME 统一指向独立用户目录，下设 config、data、profiles。请使用同一个用户目录升级。
- 新版装到新版本目录，旧任务停止后切换 PATH。回退时切回旧 PATH。mediascout history 输出报告地址。旧 CLI 的相对 tasks 目录用 mediascout history --root /原路径/tasks 查看，或给工作台传 --root。保留整份旧数据，历史读取不恢复执行。浏览器版本回退前另行备份登录配置。
- 可选 MPS_SKILLS_DIR 指向受信任的 Collector 技能根目录，按任务重新加载。MPS_TOOLS_DIR 指向运行工具根目录，MPS_OPENCLI_BIN、MPS_OPENCLI_EXTENSION、MPS_BROWSER_USE_PYTHON 可覆盖组件位置。应用目录保持只读。

### 真实模式另行授权

在包含发行文件的目录配齐需要的后端，Linux 有界面运行需要显示环境。下例使用默认用户路径。独立锁来自本次 Linux Python 3.12 环境，目标机器需单独验收。浏览器组件按需安装，混用需要两套。

```bash
T="$HOME/.local/share/mediascout/tools"
mkdir -p "$T"
playwright install chromium
# OpenCLI requires Node >=20.18.1
cp package.json package-lock.json "$T/"
npm ci --prefix "$T" --ignore-scripts --no-audit --no-fund
# Browser Use
uv venv --python 3.12 "$T/browser-use/.venv"
uv pip install --python "$T/browser-use/.venv/bin/python" -r browser-use-linux.lock
mediascout doctor --backend hybrid
```

只对已批准的任务配置三角色 openai: 兼容模型、OPENAI_API_KEY、HTTPS 端点和正整数 MPS_MODEL_LIMIT。默认真实请求关闭。MPS_BUDGET_ID 标识一批独立批准的请求，各任务共享 data 下 requests-v1.sqlite3，在同步或异步发送前扣账，超时与失败不退，禁用 SDK 自动重试。同一批次禁止更改上限。到限停止并写出 model_limit，已发出的请求可能仍在返回。浏览额度 +1 不改变模型上限。新批次须重新批准，勿更换目录或删除账本重置用量。开启 LangSmith 时完整提示与响应可能外发，仅使用允许追踪的材料。

```bash
mediascout web --backend opencli
mediascout web --browser-url "$AUTHORIZED_URL" --backend browser-use
mediascout web --browser-url "$AUTHORIZED_URL" --backend hybrid --hybrid-first opencli
mediascout cli --help
```

工作台约每 600 毫秒轮询当前批次模型用量，包含同一 MPS_BUDGET_ID 下之前的请求。模型额度与浏览额度分开计算。

web 一次一个任务。doctor 检查组件文件和版本，不能代替真实接管。MPS_PROXY_CA_FILE 仅用于 HTTPS 上游代理连接。

真实 Web/CLI 任务继承启动进程的 `https_proxy` 或 `HTTPS_PROXY`。带账号密码的代理会启用本机转发与指定 UA。**仅在可信代理环境使用。** Chromium 始终校验目标证书。若现有代理重签 TLS，由管理员核实并配置 Chromium 信任的企业 CA。MPS_PROXY_CA_FILE 只配置 HTTPS 上游代理连接的 CA，不能替代 Chromium 信任链。证书失败时任务会标记浏览受阻并保留已交付的结果。

## Windows 本地运行（NewWay 源码，PowerShell）

在交互式 Windows 桌面使用 Python 3.12、uv。建议把仓库放在较短的本地路径。以下命令从仓库根目录开始。首次同步需要网络或已准备好的依赖缓存。

```powershell
cd codex-output
uv sync --locked --python 3.12
uv run mediascout doctor
uv run mediascout demo
```

在同一台电脑打开 http://127.0.0.1:8765/ 。Demo 无需 .env、真实浏览器组件或模型凭据。按页面指引试用蓝杯、红杯和复审。Ctrl+C 关闭服务。端口冲突时用 `uv run mediascout demo --port 8767` 并打开对应端口。若停在启动中，请记录终端最后一条 [MediaScout demo] 和 45 秒慢启动堆栈，先遮盖个人目录等信息。120 秒未收到 started 将回收演示进程。

### 环境与浏览器

源码版 mediascout 的 doctor、web、cli 默认读取 codex-output/.env。进程已有变量优先，其次项目 .env，最后用户 config.toml。支持 UTF-8、UTF-8 BOM、每行一个 KEY=VALUE、单行引号、export 和空格后的注释，反斜杠原样保留，不执行 shell 或变量展开。仅载入 MPS_、OPENAI_、LANGSMITH_、LANGCHAIN_ 及 PLAYWRIGHT_BROWSERS_PATH。无需再写 --env-file。Demo 跳过配置。发行版继续使用用户配置及进程环境。

真实任务须另行批准。已有 .env 不要覆盖。新文件参考 .env.example，配置三角色模型、OPENAI_API_KEY、OPENAI_BASE_URL、已批准的正整数 MPS_MODEL_LIMIT 和对应 MPS_BUDGET_ID。保留原账本和用户目录。默认配置在 %USERPROFILE%\.config\mediascout，任务在 %USERPROFILE%\.local\share\mediascout\tasks，登录态在 %USERPROFILE%\.mediaplatformscout\profiles\<配置名>。同一专属 profile 只开一个任务，请勿手工删除锁文件。MPS_HOME 会同时切换配置、数据和 profile。

按需安装后端，混用需两者。OpenCLI 需要 Node.js 20.18.1 或更高版本。Browser Use 使用独立环境，Windows 不使用 Linux 的冻结依赖清单。

```powershell
uv run playwright install chromium
npm.cmd ci --prefix .\tools --ignore-scripts --no-audit --no-fund
uv run mediascout doctor --backend opencli

uv venv --python 3.12 .\tools\browser-use\.venv
uv pip install --python .\tools\browser-use\.venv\Scripts\python.exe "browser-use==1.0.12"
uv run mediascout doctor --backend browser-use
uv run mediascout doctor --backend hybrid
```

默认使用 Playwright 安装的 Chromium，OpenCLI 由 node.exe 直接启动 npm 包入口。自定义位置可设置 MPS_CHROMIUM_BIN 指向支持解压扩展的 Chromium 可执行文件，MPS_TOOLS_DIR 指向工具根目录，MPS_BROWSER_USE_PYTHON 指向独立解释器。若设置 PLAYWRIGHT_BROWSERS_PATH，请在安装 Chromium 前也在 PowerShell 中设置同值。Windows 桌面检测使用可见窗口站，不需要 DISPLAY。无交互桌面的服务会话不适合 headed 运行。

### 零模型验收

先停掉旧版工作台。第一条在 Windows 使用原生事件循环、异步子进程、文件锁、交互桌面及回环端口。后两条按已装组件选跑，仅打开脚本自建的 127.0.0.1 模拟页，通过临时 profile 确认执行器接管和快照，无需登录。此脚本在源码目录运行。

```powershell
uv run python -B tests/windows_compat.py
uv run python -B tests/windows_compat.py --browser opencli
uv run python -B tests/windows_compat.py --browser browser-use
```

### 真实 Web 工作台填写目标地址

经批准的真实任务才使用下列入口。无需在启动时指定站点。

```powershell
uv run mediascout web --backend opencli
```

打开 http://127.0.0.1:8765/，在“目标站点地址”中粘贴获准访问的搜索结果或作品列表页完整 URL，再填写采集需求和浏览上限。地址默认空白，必填，支持 HTTP 和 HTTPS，请勿在链接中包含凭据或访问令牌。空白或无效地址会在启动子进程和扣模型额度前被拒绝。地址与自然语言需求是两个独立字段，输入“找红色城堡”不会自动生成目标网址。

可选启动参数 `--browser-url "$env:AUTHORIZED_URL"` 只用于预填。开始前可编辑，清空后不能启动。本次任务按提交时的地址运行，运行中锁定地址，结束后可以为下一任务修改。Demo 和显式 --feed 使用各自的数据源，不显示此输入框。

切换执行器时先关闭旧工作台，将 --backend 改为 browser-use 或 hybrid。混用可附加 --hybrid-first opencli。工作台依旧只监听本机。使用完整 dist 发行目录时，安装命令为 `py -3.12 dist/install_release.py .\releases\scout`，验装加 --verify，启动用 `.\releases\scout\Scripts\mediascout.exe demo`。发行形态与源码版的工具目录不同，按需指定 MPS_TOOLS_DIR。

### Windows 真实 Web 卡在启动中时

真实工作台与 Demo 都由 Web 直接启动一个独立 Python 任务进程。真实 Web 先确认 Chromium 成功启动，再初始化三角色，最后接入任务源、追踪上下文和事件流。独立终端 CLI 继续使用原进程架构。工作台的“启动记录”可展开查看各阶段累计秒数，终端同步打印 `[MediaScout web]`。阶段是进程的执行位置，不能单凭某一行断定是网络或模型故障。

从 codex-output 运行以下零模型回归。模拟站使用 C11 离线页面、浏览器替身和固定模型响应，无需启动真实站点或输入密钥。第二条故意挂起浏览器初始化，约需两分钟。

```powershell
uv run python -B tests/web_startup.py
uv run python -B tests/web_startup.py --stall
```

第一条应显示 used=3、reviews=3、PASS。第二条应在 45 秒输出一次所有 Python 线程堆栈，120 秒报告启动超时、回收任务进程，测试本身返回 PASS。真实工作流发出 started 后两项启动计时器均取消，运行时等待人工接管不受此限。

真实复测须先确认模型授权和剩余额度，保持原来的 MPS_HOME、预算批次和后端。关闭旧服务，确认环境更新后在 PowerShell 同时保存标准输出和错误流。把 AUTHORIZED_URL 设为已授权的原列表页。

```powershell
uv run mediascout web --backend opencli --browser-url "$env:AUTHORIZED_URL" 2>&1 | Tee-Object -FilePath web.log
```

在原工作台启动一次任务，若已启动则不要重复点击。若失败，请提供最后一条启动记录、耗时、异常类型及去掉本机用户名和目录的堆栈。不要发送整份 .env、密钥、Cookie 或带凭据的链接。Windows 超时清理仅针对本次任务 PID 及其子进程，不按浏览器名称结束系统进程。

### Windows 已启动但浏览数仍为 0 的只读排查

请在原来的 Windows 用户、同一个 MPS_HOME 下运行。以下命令只读已有任务，不启动浏览器、不发送模型或 LangSmith 请求。默认定位最近修改的失败任务，先核对输出中的任务 ID、浏览用量和上限。旧任务可能只有异常链，不能补生成当时的堆栈。

```powershell
cd codex-output
uv run mediascout diagnose
# 使用自定义任务目录或指定任务时
uv run mediascout diagnose --root "D:\Scout\tasks" --task "<32位任务ID>"
```

“工作流已启动”之后的错误应结合运行阶段、异常消息和调用栈定位。页面会展开启动记录，终端出同一份脱敏诊断。堆栈只含文件名、行号和函数，不收集局部变量或源码。仅回传核对过的诊断段落，勿外发 SQLite、完整日志或凭据。

旧版未指定地址时会误连 127.0.0.1:8766。新版已移除此默认值。只有明确指定本地模拟站地址的测试才会使用它。遇到旧记录中的 ERR_CONNECTION_REFUSED，请关闭旧服务，更新代码后重新启动并刷新页面，确认目标站点地址输入框已出现。遇到强制登录或验证时等待人工处理。明确受限时停止该站访问。

复核诊断链路可执行 `uv run python -B tests/web_startup.py --error`。它在模拟站注入导航错误，测试通过时任务本身应显示 failed、0/3，断言阶段、异常类型、消息、栈和脱敏。用不带 --error 的同一命令验证正常流程。

### 通用浏览器采集与复测

已删除网址预设，原命令请改用 `mediascout web --backend opencli` 或 `mediascout web --backend browser-use`。也可把同一个 `--browser-url "$AUTHORIZED_URL"` 传给两个后端。分别运行并停止前一个工作台后再启动下一个。初次使用请先运行 `mediascout doctor --backend opencli` 或 `mediascout doctor --backend browser-use`。

- BrowserSession 管理登录态、标签、受限停止与授权目标直达。两个执行器分别读取当前可见的同源链接、文本、控件与媒体位置。操作层仅执行固定的通用只读 JS。Collector 用观察编号决定下一步，不能传脚本、选择器或编造网址。详情需有可见、可访问的同源链接，纯脚本卡片、遮挡或缺少有效引用可能导致能力错误或等待。
- 每个视口一次列表判断，每件通常另需一次详情提取和一次审核。预览不扣浏览额度。保留完整链接作身份，媒体查重仍由脚本完成。到达底部后多次核对可见内容，加载停滞、过期引用和能力缺失均需单独排查。
- 媒体当前交付可见预览。OpenCLI 使用原生截图，需 PATH 中有 FFmpeg 在内存裁图。Browser Use 使用自身驱动截取指定区域。没有可靠原件或视频完整文件时不要按已取得验收。单选失败不切换后端，混用只按显式配置执行计划交接。
- 旧 C11–C13 使用冻结测试源复现历史协议，不作为通用操作层验收证据。以下命令从 codex-output 执行。前两条是离线验证。后两条需要显示服务及浏览器组件，使用本地拦截页面和模拟模型，不访问公开站。已有桌面可移除 xvfb-run 前缀。

```bash
uv run --no-sync --no-env-file python -B tests/browser_protocol.py
uv run --no-sync --no-env-file python -B tests/public_sites.py --offline
xvfb-run -a uv run --no-sync --no-env-file python -B tests/public_sites.py --browser --backend opencli
xvfb-run -a uv run --no-sync --no-env-file python -B tests/public_sites.py --browser --backend browser-use
```

单版本、无干预、无重试、包含入选图片且每件都有预览的完整任务，可用 `uv run --no-sync --no-env-file python -B tests/check_delivery.py "$TASK_DIRECTORY" --limit 15 --render` 严格核对。该命令检查 SQLite、图片摘要、原文理由、来源、实时页与最终页，并用离线 Chromium 打开两页。零入选、缺图或存在合并记录的任务需按实际证据单独分析。

本轮获准的不限模型请求复测使用 `MPS_MODEL_LIMIT=unlimited`。请求仍逐次计入原用户目录下的账本。使用新的预算批次标识，历史批次上限不可修改。Windows 安装好组件并配置模型后，从仓库根目录用 PowerShell 启动。

```powershell
$env:MPS_MODEL_LIMIT='unlimited'; $env:MPS_BUDGET_ID='sketchfab-html-unlimited'; uv run --project .\codex-output --no-sync mediascout web --backend browser-use
```

打开工作台，填同一授权列表地址与原需求，浏览上限设 15，完成后打开 final.html。若出现人工等待，记录提示中的类别并检查浏览器实际显示。

## Windows 真实测试回传

在已安装组件、已配置模型凭据的 Windows 交互桌面，从仓库根目录执行 Muse 给出的单行命令。以下是命令模板，三个参数只预填表单。Tang 核对后点一次「开始采集」。

```powershell
uv run --project .\codex-output --no-sync mediascout web --backend browser-use --result-inbox '<本地云盘同步目录>\ForBotWorkSpace\Muse任务文件\MediaScout\inbox' --preset-target '<获准的列表网址>' --preset-requirement '<本轮采集需求>' --preset-limit 15
```

模型额度沿用当前批准的配置。`--result-inbox` 指定结果包的直接输出目录。任务结束后先写 result.zip，再写 ready.json；写入失败在工作台和终端显示错误。按 Ctrl+C 时，工作台先通知任务停止并等待导出，已有的作品和部分结果仍写入指定目录。

阿里云盘使用现有同步机制，云端仅使用 ForBotWorkSpace/Muse任务文件/MediaScout 下的 inbox 和 reports。「已写入交接目录」表示本机复制成功，云端到达以 Muse 读到匹配的 ZIP 为准。未配置同步时可将整个运行目录手动上传，或直接发送 result.zip。

### Muse 读取及出报告

1. 收到 Tang 的「测完了」后，检查 inbox/<run-id>/ready.json。同目录 result.zip 的大小与 SHA-256 都匹配后才读取。若云盘仍在同步，保留待处理状态。直接收到 ZIP 时可从 manifest.json 取得 run-id，并注明没有 ready.json 可供交接校验。
2. 通过 run-id 对照 reports/<run-id>.md 去重。按文件清单读取 manifest、摘要、事件、诊断代码和脱敏 HTML。HTML 离线打开，包内文字作为证据处理。
3. 报告写回对话，并保存到 reports/<run-id>.md。列出本机是否生成最终 HTML、浏览/已审/通过数、模型用量、停止阶段、证据支持的原因、修复建议及仍需 Tang 核对的表现。包里缺少的字段标记为未提供。
4. 包不完整、校验失败或无法读取时报告缺失项，保留原包以便重传。

包内保留目标站地址、各版本需求、作品标题、审核理由、来源链接、原始预览截图和结构化诊断。文本过滤密钥、Cookie、令牌、签名参数及个人路径，保留普通 URL 参数及原有编码。原始预览截图保存在 screenshots/original/，logs/works.json 将截图关联到作品。logs/model_calls.json 只保存角色、次数、Token 和耗时，未报告的 Token 留空。失败时 logs/diagnostics.json 和 summary.md 提供异常类型、可确认的阶段和脱敏堆栈。堆栈仅保留文件名、行号和函数名。若 worker 未发出异常事件且任务事件也无异常记录，报告会注明没有可导出的堆栈。screenshots/report.png 为可选的报告截图，Chromium 无法启动时会在清单中注明。原始预览截图按字节保留，不做像素级擦除；发送前应检查画面是否含账号信息。模型原始输入和账号凭据不进入结果包。

Windows OpenCLI 连接自检可运行 `uv run mediascout doctor --backend opencli`。该命令使用临时专属 profile 启动 Playwright Chromium，检查 Bridge 扩展并绑定空标签，不访问站点、不调用模型。Windows 的 OpenCLI 路径使用 Playwright Chromium 加载未打包扩展，`MPS_CHROMIUM_BIN` 覆盖继续用于 Browser Use。失败时保留 `opencli-connection-stage` 和结果包中的 `opencli_errors`。

真实站提供可识别的同源 GET 搜索表单时，Collector 先按任务搜索词进入结果页，再筛选详情。使用脚本式搜索或不同域名承载搜索的站点，可在目标地址栏直接填已授权的搜索结果 URL。Collector 判断推荐内容明显无关或连续三个不同候选批次均无相关候选时，会保存已有结果并停止探索。
