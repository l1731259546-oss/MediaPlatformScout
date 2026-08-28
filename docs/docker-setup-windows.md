# Windows 手动安装 Docker + 本项目 Langfuse 链路

> 目的：在 **Windows 10/11 64 位** 上手动装好 Docker Desktop（WSL2 后端），
> 使项目 `scripts\langfuse-up.ps1` 能拉起自托管 Langfuse（localhost:3000），
> 从而在运行 `uv run python main.py` 时看到可调试的 trace。
>
> 全程需要**管理员**权限，并且**需要重启一次**。请逐节照做，做完到最后一节验证通过即可通知我。

---

## 0. 前置确认（3 项）

1. 你是 Windows 10（22H2 起）或 Windows 11 64 位。
2. 当前账户有管理员权限（装软件需要）。
3. **BIOS/UEFI 已开启虚拟化**：任务管理器 → 性能 → CPU 右下角能看到「虚拟化: 已启用」。
   - 若显示「已禁用」，需重启进 BIOS（F2/Del）找 `Intel VT-x` / `AMD-V / SVM` 打开，保存退出。

---

## 1. 启用 WSL2 所需的两个 Windows 功能

以**管理员**身份打开 **PowerShell**（开始菜单右键 → 「Windows PowerShell(管理员) / 终端(管理员)」），粘贴：

```powershell
dism.exe /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
```

两条命令应分别回显 `操作成功完成。`（若已启用会提示无需操作）。

**立刻重启电脑**，再继续第 2 步。

---

## 2. 安装 WSL2 内核更新包

1. 下载内核更新包：https://wslstorestorage.blob.core.windows.net/wslblob/wsl_update_x64.msi
2. 双击安装，一路默认即可。

回到管理员 PowerShell，验证并设为 2：

```powershell
wsl --set-default-version 2
wsl --status
```

- `wsl --set-default-version 2` 应回显“操作成功完成”。
- `wsl --status`（新版显示可用 `wsl -l -v`）应显示默认版本为 2。

> 可选但不必须：`wsl --install -d Ubuntu` 装一个发行版（Docker Desktop 用自己的
> `docker-desktop` 发行版，不需要你手动装 Ubuntu；装了也互不影响）。

---

## 3. 安装 Docker Desktop

方式 A（推荐，命令行）：

```powershell
winget install -e --id Docker.DockerDesktop
```

方式 B（图形）：到 https://www.docker.com/products/docker-desktop/ 下载并安装（接受协议、默认 `Use WSL 2 instead of Hyper-V`）。

---

## 4. 首次启动并确认引擎

1. 开始菜单打开 **Docker Desktop**（首次可能要接受条款、可能提示 WSL 相关，直接接受）。
2. 等待托盘鲸鱼图标转动变静态（引擎启动，约几十秒）。
3. 打开新 PowerShell（**建议重开一个窗口**，让环境变量生效），确认：

```powershell
docker version
```

- 要求出现 **Client** 和 **Server** 两段；`Server` 段有 `Operating System: Docker Desktop` 与版本号才算引擎就绪。

```powershell
docker run --rm hello-world
```

回显 `Hello from Docker!` 即彻底成功。

> 若 `docker version` 只有 Client 没有 Server：回任务栏右键鲸鱼 → 看是否在启动中；
> 或 Docker Desktop → Settings → General → 勾选 “Use the WSL 2 based engine”。
> 还不行就重启 Docker Desktop 一次。

---

## 5. 回到本项目的验证口令

全部就绪后，告诉我「**装好了**」，我会接着执行：

```powershell
scripts\langfuse-up.ps1          # 生成 .env.langfuse、docker compose up -d、写 .env 三条 Langfuse 密钥
uv run python main.py            # 真实采集（YouTube, n=1, 主题=游轮），Langfuse trace 上报
```

你可自行提前检查的项目目录：`docker-compose.yml`、`scripts/langfuse-up.ps1` 均已就绪，
Langfuse 官方 UI 会起在 `http://localhost:3000`。

---

## 备选（不想装 Docker 时）

装 Docker 前若想先调试，我可以给 `monitoring` 加一个「本地降级 trace」：
不动环境、把主控/子代理逐步过程打到终端并落盘文本。需要时告诉我即可。