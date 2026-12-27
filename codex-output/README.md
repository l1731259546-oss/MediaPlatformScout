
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
