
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
mediascout web --preset unsplash --backend opencli
mediascout web --browser-url "$AUTHORIZED_URL" --backend browser-use
mediascout web --browser-url "$AUTHORIZED_URL" --backend hybrid --hybrid-first opencli
mediascout cli --help
```

unsplash 预设固定为 red-castle 搜索页。web 一次一个任务。doctor 检查组件文件和版本，不能代替真实接管。TLS 始终校验目标证书，MPS_PROXY_CA_FILE 仅用于 HTTPS 上游代理连接。若代理重签目标证书，需单独在目标浏览器信任库安装获批准的 CA，证书错误时停止。
