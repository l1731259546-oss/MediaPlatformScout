# 抓图后喂给视觉模型的图像预处理与 token 成本

本文回答四个问题：① OpenCLI 实际如何从真实浏览器抓取/获取图像；② 拿到截图后、喂给视觉模型（VLM）前的常用预处理方案；③ 主流 VLM 供应商（OpenAI / Anthropic / Gemini）如何对图像 token 计费；④ 哪种方案最省 token 且仍足以理解 UI。全文数字均内联注明来源。

---

## 1. OpenCLI 是如何抓取/获取图像的

OpenCLI（github.com/jackwener/OpenCLI）的真实抓图路径如下，基于 README 与源码综合得出：

- **架构**：OpenCLI 通过一个 Browser Bridge Chrome 扩展 + 本地 daemon，经 **CDP（Chrome DevTools Protocol，WebSocket）** 连接到一个真实的 Chrome 实例。它默认启动本地浏览器，也支持通过 `OPENCLI_CDP_ENDPOINT` 环境变量指定远程浏览器 / Electron 的 CDP 端点（来源：仓库 README，https://github.com/jackwener/OpenCLI）。
- **截图实现**：`src/browser/cdp.ts` 中的 `screenshot(options)` 方法通过 CDP 的 `Page.captureScreenshot` 命令取图。源码示意如下（来源：https://raw.githubusercontent.com/jackwener/OpenCLI/main/src/browser/cdp.ts）：

  ```typescript
  async screenshot(options: ScreenshotOptions = {}): Promise<string> {
    const fullPage = options.fullPage === true;
    const result = await this.bridge.send('Page.captureScreenshot', {
      format: options.format ?? 'png',                       // 默认 PNG
      quality: options.format === 'jpeg' ? (options.quality ?? 80) : undefined,
      captureBeyondViewport: !needsOverride && fullPage,     // 全页截图
    });
    const base64 = ...result.data...;                        // 输出 base64
    if (options.path) await saveBase64ToFile(base64, options.path); // 或写文件
    return base64;
  }
  ```

  即：默认抓 **viewport（可视窗口）PNG**，返回 base64 字符串；也可用 `--fullPage` 抓整页（`captureBeyondViewport`），以及通过 `Emulation.setDeviceMetricsOverride` 覆盖宽高。CDP 连接流程是 `Page.enable` → `Page.addScriptToEvaluateOnNewDocument`（注入 stealth/反检测 JS）→ 解析出 `CDPPage`（来源：同上 cdp.ts）。

- **CLI 行为**：`opencli browser screenshot [path]` ——不传路径时把 PNG 的 base64 输出到 stdout；传路径则写文件；`--annotate` 会在截图可见区域叠加 `[N]` 标签（visual reference map）。来源：仓库内 skill 文档 `.trae/skills/opencli-browser/SKILL.md`（screenshot 命令说明）。
- **关键设计取向（对后文 Q4 至关重要）**：OpenCLI 官方明确主张 **agent 场景优先用结构化 DOM 快照，而非截图**——
  - "Read page content via structured DOM snapshots (not screenshots)"
  - "Screenshots are for humans, not for agents. Use `state` + `find` unless the page is genuinely visual (captcha, chart). Screenshots burn tokens…"
  - `browser state` 返回带 `[N]` 引用的 DOM 快照；`state --source ax` 使用 **accessibility-tree** 快照；cost guide 里 `screenshot` 被标为 "large"，仅当页面是视觉性内容（CAPTCHA、图表）时才用它。
  - 来源：仓库 README + `.trae/skills/opencli-browser/SKILL.md`。

> 结论 Q1：OpenCLI 经 CDP `Page.captureScreenshot` 从真实浏览器抓 viewport/fullpage 的 PNG/JPEG，网上数据在 CDP 协议层始终以 base64 传输（见 1.1），官方立场倾向于用 DOM/accessibility 结构快照代替截图供 agent 使用。

### 1.1 读取图片信息的可用方案（base64 不是唯一出口）

本节根据仓库源码 `src/browser/cdp.ts` 的 `screenshot()` 方法逐行核对（来源：https://raw.githubusercontent.com/jackwener/OpenCLI/main/src/browser/cdp.ts），把"能不能拿到图片"拆成**三个层面**，避免"只能 base64"的误读：

1. **CDP 协议层：必然是 base64**。`Page.captureScreenshot` 的返回 `result.data` 本身就携带着 base64 编码的 PNG/JPEG 字节，这是 Chrome DevTools Protocol 的协议规范，任何基于 CDP 的封装都绕不开。OpenCLI 的 `screenshot()` 也确实是 `const base64 = result.data` 然后返回（或写盘）。
2. **OpenCLI 消费层：两种取图方式，不限于"在终端拿 base64 字符串"**：
   - 不带路径调用 → 返回 base64 字符串（CLI 输出到 stdout）；
   - 带路径调用（源码 `options.path`）→ 内部 `saveBase64ToFile(base64, path)` 把 base64 **解码直接写成 PNG/JPEG 文件**，你拿到的是真实图片文件，不必自己处理 base64。
   - 另有 `network` 抓包能力：`Network.getResponseBody` 也能直接取回网络层图片/接口的响应体（含 `base64Encoded` 标记，见 cdp.ts 的 `startNetworkCapture`/`readNetworkCapture`），是不同于截图的"图片信息"来源。
3. **官方取向：优先不取像素图**。OpenCLI 明确建议 agent 用 `browser state`（带 `[N]` 引用的 DOM 快照）或 `state --source ax`（accessibility-tree）替代截图，"Screenshots are for humans, not for agents"（来源：仓库 README + `skills/opencli-browser/SKILL.md`）。

**所以准确表述是**：从浏览器抓图时 CDP 层只有 base64，但 OpenCLI 给了你"**直接落盘成文件**"的出口；而拿到图片后**喂给模型是否必须用 base64，取决于所选模型的 API**——多数 JSON REST API 要求 base64 内联，但支持 URL / 本地文件路径 / 文件引用（如 Gemini File API）的模型则完全不必走 base64（详见第 2 节）。"必须 base64"与"OpenCLI - 模型"链路无关，是模型供应商决定的。

---

## 2. 截图的预处理方案（喂给 VLM 之前）

拿到截图后，常见预处理管线如下，按 token 消耗从高到低大致排序：

- **(a) 原分辨率整图直发**：把原始 viewport/全页截图（往往是 1080p–4K，甚至全页数百到数千像素高）原样以 base64 发给 VLM。最忠实于像素内容，但 token 最贵，且很多供应商会先在服务端降采样（如 Anthropic 对 >1568px 自动缩放，来源：https://docs.anthropic.com/ja/docs/build-with-claude/vision）。适合需要看像素级细节的场景。
- **(b) 降采样控制分辨率**：发送前用 Pillow/Sharp 等把长边压到档位（如 768 / 1024），给出"桌面 / 平板 / 移动"档位。能显著减少 token（三家 tile 算法见 Q3）。如 resizing 到 768px 边可省 80–95% 的视觉 token（来源：https://ai-tldr.dev/learn/multimodal-ai/vision-models/image-token-cost/）。
- **(c) 高分辨率截图切 tiles/区域**：把超长/超高截图切成若干 512px 或 768px 的 tile 分批发送，或只发送 agent 当前关注的裁剪区域。一次性发送全页的 tile 总和通常比发送一张同分辨率的完整图更贵（tile 数直接翻倍/triple），但其价值在于**可裁剪只发送相关区域**或让模型逐区聚焦。来源：OpenAI 512px tile 机制 https://www.morfless.com/blog/openai-vision-costs-detail-low-client-side-resizing，Gemini 768px tile https://ai.google.dev/gemini-api/docs/tokens。
- **(d) OCR 转文本，避免视觉编码**：用 OCR/`page accessibility` 等把屏幕文字提取成文本，再用纯文本模型处理。每千字符约花费 ~250–500 token，比一张图的 258–1600+ token 便宜且可检索。代价：丢失布局/颜色/图形信息。适用于文本密集页。
- **(e) 元素/对象检测 + accessibility-tree / HTML 文本化**：直接把 DOM / accessibility-tree / 元素的 bounding-box 与可访问名文本喂给模型，用文本描述区域位置与内容，完全不经过视觉编码（如 OpenCLI 的 `state` / `state --source ax`）。token 通常远低于截图，且**可被模型直接"点击/操作"**。代价：对图形/视觉异常页面（图表、CAPTCHA、Canvas）无效（来源：`.trae/skills/opencli-browser/SKILL.md` 的 pitfall 与 opencli-browser 技能；OpenCLI 官方位置）。
- **(f) 先摘要再发送**：对高分辨率截图先"结算"描述/结构化提取，把摘要发给下游做推理。虽然摘要本身可能仍需一次视觉调用，但避免每次都在完整图上做推理；若摘要用低 token 档位生成一次、缓存结果，多次查询可复用。来源：领域通用做法（实践中配合各供应商 token 计费算法，如 Q3）。

---

## 3. 主要 VLM 的视觉 token 计费（官方口径）

### 3.1 OpenAI（GPT-4o / o 系列等）

计费分 `detail: high` / `detail: low` 两档（来源：https://www.morfless.com/blog/openai-vision-costs-detail-low-client-side-resizing；图像按 token 计费官方确认见 https://developers.openai.com/api/docs/guides/images-vision）：

- **high（默认）** 服务端算法：
  1. 先把图像等比缩到 **2048×2048 边界框** 内；
  2. 再缩放到最短边 **768px**；
  3. 切成 **512×512 px 的 tile**；
  4. 每 tile 计 **170 token**，另加固定基础 **85 token**。
- 示例：**1024×1024** → 缩到 768×768 → 2×2=4 tile → `4×170 + 85 = 765 token`。一张宽幅手机图（4032×3024）会形成最多 12 tile → **2125 token/图**（来源：同上 morfless）。
- **low**：跳过 tiling，按 **512×512 合成小图**计费，**固定 85 token/图**，与原始分辨率无关（来源：morfless，同上）。
- 注意：`detail: low` 只降 token 计费，仍会传输原始文件字节 → 影响带宽/时延但不影响计费；要真正省网络与延迟应在客户端先行降采样到 512px 边界并显式传 `detail: "low"`（来源：morfless，同上）。
- o 系列 / 更新的 "high input fidelity"：部分模型（o 系列）对高保真图像另计额外 token，方形约 **+4160 token**、竖/横约 **+6240 token**（来源：https://developers.openai.com/api/docs/guides/images-vision 及该页"high input fidelity"说明）。

### 3.2 Anthropic Claude

Claude 把图像切成 **28×28 px 的 patch** 来计算视觉 token（来源：https://platform.claude.com/docs/en/build-with-claude/vision）：

- 估算公式（无需缩放时）：`token数 ≈ ⌈宽/28⌉ × ⌈高/28⌉`（来源：Anthropic vision 文档 https://platform.claude.com/docs/en/build-with-claude/vision）。
- 更便捷的经验估算：`token ≈ (W×H)/750`（来源：https://docs.anthropic.com/ja/docs/build-with-claude/vision）。
- 具体数值（来源：同上 Anthropic vision 文档）：
  - **200×200 px**（0.04 MP）≈ 54 token；
  - **1000×1000 px**（1 MP）≈ 1334 token；
  - **1092×1092 px**（1.19 MP）≈ 1590 token。
- 服务端限制/缩放：长边超过 **1568 px**（或约 **1600 token/图**）时会被等比缩小；建议上传前把图像压到 **≤1.15 兆像素** 且两维 ≤1568px。文中的表（1:1=1092×1092、16:9=819×1456 等）即为各比例下的最大接收尺寸（来源：https://docs.anthropic.com/ja/docs/build-with-claude/vision）。
- 合规边界：单图 >8000×8000 拒绝；单请求 >20 图时边界降到 2000×2000（来源：同上）。
- 演进提示：较旧的 `/750` 估算已被新的 28px-patch 计费取代；并且 **Claude Opus 4.7+** 显著提高了单图视觉 token 上限（最长边 2576px、约 **4784 token/图**）（来源：pxpipe 相关 issue 记录，聚合于 https://ai-tldr.dev/learn/multimodal-ai/vision-models/image-token-cost/）。

### 3.3 Google Gemini

Gemini 的图像 token 规则（来源：https://ai.google.dev/gemini-api/docs/tokens）：

- **≤384×384 px（两维都 ≤384）**：整图计 **258 token**。
- **更大图像**：切成 **768×768 px 的 tile**，每个 tile 计 **258 token**。
  - 示例（来源：同上，以及 https://ai.google.dev/gemini-api/docs/tokens 的关系）：1024×1024 ≈ 2×2=4 tiles → 4×258 = **1032 token**；一个 1920×1080 的宽图 ≈ 3×2=6 tiles → 6×258 = **1548 token**。
- 视频 263 token/秒、音频 32 token/秒（来源：同上）。
- 注意事项：Gemini API 与 Vertex AI 后端的字符/token 计数可能存在不一致（例如同一 700×1003 图像在两端分别报 258 与 1806 token），上线前建议用 `count_tokens` 实测（来源：googleapis/python-genai 相关 issue #1907，聚合于 https://ai-tldr.dev/learn/multimodal-ai/vision-models/image-token-cost/）。

### 3.4 三家横向对照（约数）

| 供应商 | 单图基线 | 典型高分辨率整图 | 机制 |
|---|---|---|---|
| OpenAI | low=85；high=每 tile 170 + 基础 85 | 1024×1024→765；4032×3024→2125 | 512px tile + 2048→768 缩放 |
| Anthropic | ≈(W×H)/750 | 1000×1000→≈1334；上限 ≈1600（Opus 4.7+ 4784） | 28px patch |
| Gemini | ≤384px=258；每 768 tile=258 | 1024×1024→1032；1920×1080→1548 | 768px tile |

来源汇总见文末 `## 来源`。

---

## 4. 最省 token 且仍足够理解 UI 的推荐方案

**结论：以文本化结构替代像素是首选；像素仅保留给真正视觉性的场景。** 具体战术组合（与 OpenCLI 官方立场一致）：

1. **首选 (e)：DOM / accessibility-tree 文本化为主。** 对绝大多数网页 UI，直接用 `browser state --source ax` / HTML 结构快照（元素角色 + 可访问名 + bounding-box）即可让模型理解布局并执行操作，token 远低于任何一档截图。这是 OpenCLI 官方推荐的 agent 路径（"Screenshots are for humans, not for agents"，来源：`.trae/skills/opencli-browser/SKILL.md`、OpenCLI README）。
2. **对确有文本/动态/Canvas 的页面，用 (d) OCR/文本提取，而非整图视觉。** 把屏幕文本变成可检索文本，比投入视觉 token 便宜且可定位。
3. **当确需看像素（图表、CAPTCHA、Canvas、视觉回归）时才截图，并配合 (b) 降采样 + 最高效计费档：**
   - OpenAI：客户端先缩到 512px 边界再传 `detail: "low"` → 固定 **85 token/图**；
   - Anthropic：压到 ≤1.15MP 且长边 ≤1568px；
   - Gemini：把它压进 ≤384px 一小档（258 token）或用 768px tile。
   - 这可比直发原图省约 **80–95%** 视觉 token（来源：https://ai-tldr.dev/learn/multimodal-ai/vision-models/image-token-cost/）。
4. **(c)/(f) 按需裁剪与摘要，避免一次发送整张全页图。** 只发送当前关注的区域（一次缩放后 tile），或对整页先做一次结构/摘要结果并缓存复用。

一句话：**"少发像素、多发结构"**；把 DOM/accessibility 作为默认输入，OCR 用于文本，真正视觉的场景才降采样后发给最小必要分辨率的视觉模型。

---

## 来源

- OpenCLI 仓库 README：https://github.com/jackwener/OpenCLI
- OpenCLI `src/browser/cdp.ts` 源码：https://raw.githubusercontent.com/jackwener/OpenCLI/main/src/browser/cdp.ts
- 本仓库 skill 文档 `.trae/skills/opencli-browser/SKILL.md`（screenshot / state / --source ax / pitfall）
- OpenAI 官方图像与视觉指南：https://developers.openai.com/api/docs/guides/images-vision
- OpenAI 视觉成本优化详解（2048→768 缩放、512px tile、170+85、765 token 等）：https://www.morfless.com/blog/openai-vision-costs-detail-low-client-side-resizing
- Anthropic 视觉文档（28px patch 公式）：https://platform.claude.com/docs/en/build-with-claude/vision
- Anthropic 视觉文档（日文，含 W×H/750 估算、1568px/1600 token 上限、≤1.15MP 建议、各表）：https://docs.anthropic.com/ja/docs/build-with-claude/vision
- Gemini Tokens 文档（图像 258 token / 768px tile）：https://ai.google.dev/gemini-api/docs/tokens
- Firebase AI-Logic 文档（同一定价规则）：https://firebase.google.com/docs/ai-logic/count-tokens
- Gemini API vs Vertex 计数差异（python-genai #1907）：https://github.com/googleapis/python-genai/issues/1907
- 三大供应商图像 token 计费横向对照与 768px 降采样省 80–95% 的说明：https://ai-tldr.dev/learn/multimodal-ai/vision-models/image-token-cost/