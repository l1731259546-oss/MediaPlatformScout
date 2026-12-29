# Muse 人工交互验收单

交互执行、观察、截图和逐项判读由 Muse 负责。Tang 只需决定额外模型或平台授权及最终验收。先做 M1，再复核 M3 的存量材料。M2 按前置独立执行，不让外部站点阻塞工作台验收。
本轮只执行 [M5 公开站筛选](#m5)，M4 已归档，保留历史证据。

## M1 · 亲自操作工作台，零模型

在产品宿主机仓库根目录开终端 A，运行以下命令。仅使用本次打印的回环地址。云浏览器拒绝本机地址，不能通过公开 Space、远程存储或公开 VNC 转发。

```bash
codex-output/.venv/bin/python -B .cursor/skills/verify-media-platform-scout/scripts/verify.py muse
```

在同机私有桌面用新浏览器上下文操作，或在同机终端 B 用下面的交互方式。后者每次由 Muse 发出一个动作，打开截图看结果后再发下一个。无图形桌面时该方式能验渲染与操作，无法证明桌面焦点。浏览器不可用时记录 NOT_VERIFIED，不改用 HTTP 代签。

```bash
codex-output/.venv/bin/python -B -i
```

向 Python 交互终端分段粘贴，三个输入依次填 A 打印的地址、蓝杯原文、红杯原文。先在终端 A 对照 doctor.json 和页面来源批次。每次截图写入本批目录。

```python
from pathlib import Path
from playwright.sync_api import sync_playwright
import re
url=input("URL ").strip()
assert re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/",url)
blue=input("蓝杯原文 ")
red=input("红杯原文 ")
pw=sync_playwright().start()
browser=pw.chromium.launch(headless=True)
ctx=browser.new_context(viewport={"width":1280,"height":960})
ctx.route("**/*",lambda r:r.continue_() if r.request.url.startswith(url) else r.abort())
p=ctx.new_page()
p.goto(url)
p.wait_for_selector("#start:enabled")
out=Path(p.locator("#source").inner_text().split(" · ")[1]).parent
assert out.parent.resolve()==Path(".scratch/tmp/verify-scout").resolve() and (out/"doctor.json").is_file()
def shot(name,page=p):
    page.screenshot(path=out/(name+".png"),full_page=True)
    (out/(name+".txt")).write_text(page.locator("body").aria_snapshot(),encoding="utf8")

shot("00-idle")
```

逐行执行。每次等相应条件成立后查看图片，若界面卡住、状态错误、错图或有未预期外部请求，截图并停止。动作前后记下批次、按钮和变化，勿保存原始 HTTP 头。

|步骤|Muse 输入|检查|
|---|---|---|
|提交| `p.fill("#req",blue); p.fill("#limit","2"); shot("01-form"); p.click("#start")` |等待人工验证，三角色有活动，浏览 1/2，蓝杯通过，图片可见|
|状态| `shot("02-blue"); p.click("[data-act=status]")` |回执出现，刷新仍为相同任务|
|预算| `shot("03-status"); p.click("[data-act=budget]")` |1/3，已用不变|
|导出| `shot("04-budget"); p.click("[data-act=export]")` |打开最新阶段页并留证，蓝杯通过|
|改需求| `p.click("#edit"); p.fill("#revision",red); shot("05-change"); p.click("#change button")` |版本 2，蓝杯不通过，有理由，仍 1/3|
|恢复| `shot("06-recheck"); p.click("[data-act=resume]")` |再次确认，2/3，红杯通过，缺评论提示，蓝杯拒绝|
|取消终止| `shot("07-red"); p.once("dialog",lambda d:d.dismiss()); p.click("[data-act=stop]")` |任务仍可控，ID 不变|
|确认终止| `shot("08-cancel"); p.once("dialog",lambda d:d.accept()); p.click("[data-act=stop]")` |完成后 `shot("09-stop")`，最终交付仅红杯，阶段页仍蓝杯|

打开报告时执行以下交互块。导出后先用“最新阶段页”，恢复后改“实时结果”，终止后改“最终交付”并重新看“最新阶段页”，截图名称分别使用 1 至 4。

```python
label=input("链接名 ")
with p.expect_popup() as pop:
    p.get_by_role("link",name=label,exact=True).click()

tab=pop.value
tab.wait_for_load_state("domcontentloaded")
shot("report-"+input("序号 "),tab)
tab.close()
```

收尾执行 `ctx.close(); browser.close(); pw.stop(); exit()`，终端 A 按 Ctrl+C，检查 closed=true、guard.json 的 blocked 为空、tracing 为 false、endpoint 为 true。人工批次始终标 MUSE_REVIEW_REQUIRED，Muse 单独写判断。清理失败或缺证据不得判通过。

## M2 · 采集浏览器接管，独立取证

先在 codex-output 运行 `.venv/bin/python -B tests/c13.py --browser` 复核模拟组。真实交互需私有桌面、可操作的产品 Chromium、OpenCLI Bridge 和独占空 profile。以下生产工作台会使用真实模型，仅限 Tang 明确授权本轮、明确调用上限并有计数控制后执行，否则停在此前。不要启动真实平台。

在 codex-output 的独立终端运行 `.venv/bin/python -B fixtures/manual/server.py`。8766 或 8765 占用就停，不接管他人实例。另一终端执行以下命令，确保当前目录有受保护的本机配置。

```bash
run=$(mktemp -d ../.scratch/tmp/muse-XXXXXX)
export MPS_BROWSER_PROFILE="muse-$(date +%s)"
uv run --no-sync --env-file .env python -m dev_platformsearcher.web_frontend --port 8765 --root "$run" --platform fixture --browser-url http://127.0.0.1:8766/start
```

- 在同机私有浏览器打开 http://127.0.0.1:8765/，需求填“在 fixture 收集全部非推广作品，按标题判断”，上限 6。观察采集窗口和工作台。进入“请登录”后，先确认 Collector 等待、已有审核可以继续，记录已用额度。在原采集标签点“模拟登录完成”，回工作台点“检查并继续”。核对并记录同一任务继续、a01 新增、a04 不重复扣额。重启同 profile 直接访问 /list 应复用模拟登录，换空 profile 应再次等待。全程不填真实凭据。
- 停掉自有工作台，另建空目录和新 profile，将上述地址末段 start 改成 restricted。观察进入 /blocked 后停止对应访问，核对模拟站请求记录无 /unexpected 和限制后重试。若服务无请求日志，须另用原标签网络面板保留路径与时序。缺访问证据保留未验证。
- 记录窗口是否抢焦点、关闭后是否残留标签。桌面不可达时不得推断焦点行为。结束只关闭本次实例，保留脱敏证据。Pinterest 及代理可达性不在此验收范围。

## M3 · 对照历史产物，避免重复消耗

从项目管理.md 定位原批次，按任务 ID 对齐 .scratch/tmp/c13/ 的事件、任务目录、HTML 和既有用量记录。没有文件就标缺证据，不补跑模型。

|行|Muse 要检查的事实|
|---|---|
|T01 / T10|用 M2 原窗口证据分别核对登录复用、焦点和等待恢复、访问限制|
|T03|逐类打开图片、视频与链接，完整文件缺失须有提示，不能报已保存|
|T05 / T08|分别对照需求、样本、判定及理由，缺评论只提示，核对既有复核对应的版本|
|T06 / T13|抽查阶段页当时版本与最终版本，带相对媒体目录断网打开本地 HTML，检查图片、链接和结果集合|
|T09|从原事件对齐五个注入标记、重试次数、耗尽处理及原始材料留存|
|T14|对齐队列峰值 13、尾审约 22.8 秒和原 25 次请求记录，核查无遗漏和错归属|

每项回传一行 **用例 / 批次与入口 / 实际动作 / 预期与观察 / 截图和产物相对路径 / PASS、FAIL 或 NOT_VERIFIED / 阻塞原因**。禁止贴密钥、cookie、代理值、真实登录截图。未执行不作通过，发现差异附最短复现步骤。

<a id="m4"></a>

## M4 · 历史 Pinterest 试点，已停用，不执行

**本次 Muse 回传 Tang 已批准试点上限 10 次模型请求，优先于下表旧建议。** Muse 先前观察到产品 Chromium 首页与搜索页 HTTP 200、有登录墙和 Pin 链接。此证据仅说明可达。Tang 无法操作本机工作台和产品 Chromium。执行者为 Muse，在产品宿主机用独立浏览器上下文操作工作台，可逐步使用 Playwright 点击和查看截图。采集窗口归 OpenCLI 管理，不能用控制台浏览器替它访问作品。

### 1. 请 Tang 逐项选择并记录本轮授权

|决定|建议值，均未批准|理由|
|---|---|---|
|平台及数据范围|一次，仅公开可访问且获准处理的 Pinterest 搜索页 red castle 及其同站 Pin，默认未登录。单独确认允许的图片保存、向模型与 LangSmith 传递的内容和保留期限|限制对账号和真实内容的接触。若平台或数据权限不清，先停|
|两版需求|V1「在当前 Pinterest 搜索结果中收集画面有城堡的图片，排除外部推广，保留来源和图片。」V2「仅保留画面中城堡主体为红色的图片，排除外部推广，保留来源和图片。」|同一搜索范围，V2 收窄条件，便于核查复审。Tang 可换题，须同时确认匹配的起始 URL|
|浏览额度|初始 3，运行中仅一次 +1，绝对上限 4。也可固定 3 并将加额记未覆盖|给复审留窗口，限制详情访问。预览不计，首次进入详情计一次|
|模型额度|本轮最多 10 个实际出站模型请求，含失败、重试、重规划和复审，不自动追加|多版本审核可能提前用尽预算。前次试点已有消耗，执行前重查账本，禁止为补齐覆盖超支|
|停止条件|先到即停。建议总计 5 分钟、登录等待最多 60 秒且无安全接管渠道立即终止。见到首件完成复审并取得阶段页后在运行中主动终止。额度用尽、自然结束不重开|避免为覆盖而延长访问。访问限制、CAPTCHA、隐私或计数风险立即停，零重试|

每次试跑、补测都要重新获得 Tang 同意。记录批准时间、批次、允许的模型与追踪范围、上限和操作者。旧 500 次总批复不代替单次许可。批准前不发探测请求。

### 2. 启动前关口

1. 核对 M1 基线、当前前端源码哈希、OpenCLI 与 Bridge、独占桌面及任务目录。关闭并发试验。不得接管已有 8765 服务。M1 脚本会使用假模型与 JSON，不能用于 M4。
2. **硬限额** 确认有覆盖全部角色和 SDK 重试的逐请求计量与拒绝机制。每次发送前原子预扣一笔，达到批准上限或项目剩余额度即拒绝下一笔，失败不退。核对本批独占计数器、起始值与阻断验证记录。现有 Web 表单只有浏览额度，C11–C13 脚本限额不覆盖该入口。没有可证实的拦截机制就记 NOT_VERIFIED，停在启动前。手动看 Trace 和点终止不能保证硬上限。
3. **隐私** 确认当前代理与 TLS 配置适用于获准数据。若仍启用 ignore_https_errors，不进行凭据输入或使用已登录 profile。确认模型和完整提示/响应追踪不会携带凭据、Cookie、账户私密内容或未经授权的媒体。无法确认则不启动。只由运行环境注入配置，不显示 .env 或代理值。
4. **启动模板** 仅适用于批准上述示例后的新匿名批次。在 codex-output 下执行，使用受保护配置和获批的计量环境。平台条件变化需重新核对。登录复用例外见下文。

```bash
umask 077
mkdir -p ../.scratch/tmp/verify-scout
run=$(mktemp -d ../.scratch/tmp/verify-scout/pinterest-XXXXXXXX) || exit 1
export MPS_BROWSER_PROFILE="$(basename "$run")"
printf '本批目录 %s\n' "$run"
uv run --no-sync --env-file .env python -m dev_platformsearcher.web_frontend \
  --port 8765 --root "$run/tasks" --platform Pinterest \
  --browser-url 'https://www.pinterest.com/search/pins/?q=red%20castle'
```

5. 同机私有浏览器打开 http://127.0.0.1:8765/ 。核实监听 PID 属本次启动，页面 #source 为 OpenCLI 和所批 URL，GET /api/state 的 phase=idle、busy=false、task_id 为空。只核对必要字段。若非本批、页面断连或已启动，退出，不点击。禁止公开转发。

### 3. Muse 操作顺序

按 [判定卡](features/pinterest.md) 记录动作前后。用真实界面，禁止直接 POST 代替用户。每次等上一动作回执，若任务先结束则停止，未做项标未验证。

1. 在 #req 填获批 V1、#limit 设初始额度，截取表单区域，点击 #start 一次。记录任务 ID、开始时间。观察 #agents 三角色及 #counts，点“状态”核对回执。看产品窗口是否进入批准的搜索页，若出现登录或限制立即转第 4 节。
2. 本轮批准加额时，任务仍运行即点一次“预算 +1”，核对上限和已用。待 #feed article 出现，检查来源、图像对应性、判定、理由和证据提示。用当前已显示的作品对照，不另开站点链接。点“导出阶段页”，打开“最新阶段页”和“实时结果”，记录版本和阶段文件名。
3. 点“改需求”，#revision 填完整 V2，点“提交变更”。观察 #current 生效、同一作品复审及新审核理由。历史数据不应重访扣额。浏览源固定，修改条件不会重搜。若仍产生新作品，单独核查应用 V2。没有新作品不能宣称验证了新探索。
4. 仍运行时点“终止”并确认，等完成回执，核对“最终交付”。若已自然结束，记录真实结束原因，主动终止未验证。若未形成阶段页或最终页，按发生时的任务状态判定。不要补开第二轮。

### 4. 登录、等待与限制优先处理

- **登录弹窗** 先观察产品按 E1a 正常关闭可选提示，记下关闭动作及 Pin 是否可见可点。未出现提示不能证明关闭分支。强制登录、验证码不试关。若确实阻断内容，记录时间、已用额度和工作台 WAITING_FOR_USER。仅截工作台等待区。Collector 必须停访，已排队的 Reviewer 可继续。若没有待审件，该并发行为未验证。肉眼已见阻断而系统仍采集，立即终止，记录识别失败。不得人为移除遮罩、修改 DOM、操作隐藏链接或继续探测。
- **接管边界** Muse 可看非敏感状态、通知需要授权、等待及终止。不得索取、接收、代填或记录 Tang 的密码、验证码、二维码、Cookie、令牌或会话文件。不得脚本登录、搬运登录态、使用云浏览器登录替代。仅获授权的账号持有人可以在安全私有通道、原产品窗口手动登录，期间暂停截图和录屏。当前 Tang 无此通道，默认在此终止并记录 LOGIN_BLOCKED，不能让 Tang 在聊天中传凭据。
- **恢复与复用** 仅在另获授权、传输安全、持有人已在原窗口完成正常登录并确认可继续后，Muse 点一次“检查并继续”。同一任务、profile、已用额度连续且恢复采集才算通过。仍受阻就终止。若未来批准持久化，记录非敏感 profile 别名，下轮独占同一个 MPS_BROWSER_PROFILE，替代上方随机新建设置，核对正常登录态是否复用；不导出存储，不共用个人默认配置，不为验证复用擅自再跑。
- **CAPTCHA 或明确限制** 遇到验证码、访问受限页、403/429/451 等，立即停止对应访问，禁止重试、刷新、点恢复、更换身份或线路。记录首次信号和后续是否有新访问。区分产品自行停访和 Muse 紧急终止，后者不能证明自动保护生效。普通超时、代理错误单列，结束本批。

### 5. 证据、对账与清理

- 私有批次目录记录批准摘要、版本、任务 ID、UTC 时间、动作与前后状态。按 01 表单、02 角色、03 预算、04 卡片、05 阶段、06 复审、07 等待或恢复、08 结束编号。限定控件截图，遮除头像、账户、查询敏感参数与未获许可图片。禁止录制登录、全页源码、HAR、网络头、浏览器存储或环境变量。
- 在本机只读核对本批 tasks/任务ID/task.sqlite3 的 workflow_events，按 seq 和 time_ns 对照动作、角色、版本、预算、结束原因。以 visits、captures、review_attempts 交叉检查首次访问、复审和落盘。核对 live.html、stage-*.html、final.html 和 media/，记录文件相对路径及摘要。原始库和材料仅按授权本地保存，不整包回传。访问限制只保留必要时间、状态码和脱敏路径类别，不为对账再请求。
- 从 started 事件关联 trace_id，用 task_id 与时间窗在获准 LangSmith 项目核对根任务、角色子运行、错误、重试、Token 和时长。按模型叶子运行去重，避免父子汇总重复相加。与出站账本逐笔对应，特别列出 SDK 重试、失败或无 Trace 的请求。差异未解释前观测项未验证，按实际预扣保守记账。不得复制原始 Prompt、响应、凭据或私有 URL。回查失败不重跑业务。
- 等终止完成，检查不再新增导航和模型请求，关闭本批工作台标签、采集上下文和自有服务，核查代理、端口已释放。只清理本次临时 profile，获准保留的专属 profile 由持有人管理。清理前先核对所属，不动共享实例。记录剩余额度，失败证据同样保留，按获批期限清理。
- 回传 M3 的逐项格式，另附授权范围、出站计数、剩余额度、脱敏 Trace ID、清理结果和未覆盖原因。不得凭登录墙截图代验采集、审核和交付。

<a id="m5"></a>

## M5 · 改测无需登录的图片站

在有 OpenCLI Bridge 和 Chromium 的宿主机执行。关闭前一批产品浏览器，保留其证据。每站新建临时匿名 profile，无企业或个人登录态。只测试允许访问、取图和处理的公开作品。第一轮在仓库根目录执行以下命令，不加载 .env。

```bash
cd codex-output
xvfb-run -a uv run --no-sync --no-env-file python -B tests/public_sites.py --site unsplash
```

仅当前站未通过时，换为 `--site openverse`，再考虑 `--site commons`。不并发、不在同站反复尝试。若 Bridge、代理、显示服务等共同前置失败，停下修复环境。遇到限制、登录或验证码，结束该站测试，不绕过。首个合格站即停。

读取终端 evidence 指向的私有目录。核对 report.json、feed.png、detail.png 和落盘媒体。确认搜索卡片与主图是同一公开作品，内容能看清，非广告、头像或推荐图。无须预先确保满足红色城堡的审核条件。若报告为 visible_crop，只能证明屏幕可见区域可取，不等于原图可读。回传站点、阶段、原因、搜索及详情 HTTP 状态、卡片数、图片方式、核图结果和相对路径。不要回传登录材料或未授权图片。

**本次停点** 先交回上述结果，不能直接点工作台开始。Unsplash 已与正式入口共用卡片和主图识别，其他站仍须接线。选站后需接入胜出站点规则、验证当前站来源和作品 ID、媒体匹配、最多 3 件及正式入口的请求拦截。下阶段由 Muse 操作 Web，按 [P5](features/public-sites.md) 逐项验收。
