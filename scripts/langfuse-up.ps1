# langfuse-up.ps1 — 一键启动/配置自托管 Langfuse 官方 Web UI（本机 localhost:3000）。
#
# 职责：
#   1) 校验 docker 可用；
#   2) 首次生成 `.env.langfuse`（服务端密钥/加密/开箱初始化项目，含 pb/sk）；
#   3) `docker compose --env-file .env.langfuse up -d` 拉起 web+worker+依赖；
#   4) 轮询 http://localhost:3000 健康检查；
#   5) 把 SDK 需要的 LANGFUSE_SECRET_KEY / LANGFUSE_PUBLIC_KEY / LANGFUSE_BASE_URL
#      追加进项目根 `.env`（已存在则不覆盖），供监控接线读取；
#   6) 打印 UI 地址与首次使用提示。
#
# 用法（PowerShell）:
#   .\scripts\langfuse-up.ps1
#   .\scripts\langfuse-up.ps1 -SkipDocker   # 仅生成/补齐 .env.langfuse 与 .env，不起容器
param(
    [switch]$SkipDocker
)

$ErrorActionPreference = 'Stop'

# ---- 定位仓库根（脚本位于 scripts/ 子目录） ----
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Push-Location $repoRoot
try {
    $appDotEnv = Join-Path $repoRoot '.env'          # 项目模型配置 + 追加 LANGFUSE_* SDK 键
    $dockerEnv  = Join-Path $repoRoot '.env.langfuse' # compose 插值用的服务端密钥

    # ---- 1) 校验 docker ----
    if (-not $SkipDocker) {
        docker version --format '{{.Server.Version}}' *> $null
        if ($LASTEXITCODE -ne 0) {
            throw 'Docker 不可用。请先安装/启动 Docker Desktop，或加 -SkipDocker 仅配置环境。'
        }
    }

    # ---- 2) 生成 .env.langfuse（仅缺失时） ----
    if (-not (Test-Path $dockerEnv)) {
        $rand = { param($len) -join ((1..$len) | ForEach-Object { '{0:x}' -f (Get-Random -Max 16) }) }
        $hex = { param($bytes) ([System.BitConverter]::ToString($bytes) -replace '-','').ToLowerInvariant() }
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        $encBuf = New-Object byte[] 32; $rng.GetBytes($encBuf)
        $pk = 'pk-lf-' + (& $rand 32)
        $sk = 'sk-lf-' + (& $rand 32)
        $secret = 'nextauth-' + (& $rand 32)
        $salt = 'salt-' + (& $rand 32)
        @(
            "LANGFUSE_HOST=http://localhost:3000"
            "LANGFUSE_PORT=3000"
            "NEXTAUTH_SECRET=$secret"
            "SALT=$salt"
            "ENCRYPTION_KEY=$(& $hex $encBuf)"
            "LANGFUSE_INIT_USER_EMAIL=demo@example.com"
            "LANGFUSE_INIT_USER_NAME=Demo User"
            "LANGFUSE_INIT_USER_PASSWORD=password"
            "LANGFUSE_INIT_PROJECT_NAME=jingguan-project"
            "LANGFUSE_INIT_PROJECT_PUBLIC_KEY=$pk"
            "LANGFUSE_INIT_PROJECT_SECRET_KEY=$sk"
        ) | Set-Content -Path $dockerEnv -Encoding ascii
        Write-Host "已生成服务端密钥配置: $dockerEnv"
    } else {
        Write-Host "复用已有服务端密钥配置: $dockerEnv"
    }

    # ---- 读取 pb/sk（供写入项目 .env） ----
    $envValues = @{}
    Get-Content $dockerEnv | ForEach-Object {
        if ($_ -match '^([A-Z0-9_]+)=(.*)$') { $envValues[$matches[1]] = $matches[2] }
    }
    $initPk = $envValues['LANGFUSE_INIT_PROJECT_PUBLIC_KEY']
    $initSk = $envValues['LANGFUSE_INIT_PROJECT_SECRET_KEY']

    # ---- 5) 把 SDK 键追加进项目根 .env（不覆盖已存在） ----
    $appContent = if (Test-Path $appDotEnv) { Get-Content $appDotEnv } else { @() }
    $addLine = {
        param($key, $value)
        if (-not ($appContent | Where-Object { $_ -match "^$key=" })) {
            $appContent += "$key=$value"
        }
    }
    & $addLine 'LANGFUSE_BASE_URL' 'http://localhost:3000'
    & $addLine 'LANGFUSE_PUBLIC_KEY'  $initPk
    & $addLine 'LANGFUSE_SECRET_KEY'  $initSk
    $appContent | Set-Content -Path $appDotEnv -Encoding ascii
    Write-Host "`.env 已就绪：LANGFUSE_BASE_URL / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY"

    if ($SkipDocker) {
        Write-Host '已跳过 Docker 启动（-SkipDocker）。服务端密钥配置完成。'
        return
    }

    # ---- 3) 拉起容器 ----
    Write-Host '启动 langfuse-web + langfuse-worker 及依赖（首次会拉镜像，稍候）...'
    docker compose --env-file $dockerEnv up -d
    if ($LASTEXITCODE -ne 0) { throw 'docker compose up 失败。' }

    # ---- 4) 轮询健康 ----
    $health = $envValues['LANGFUSE_HOST']
    Write-Host "等待服务就绪: $health/api/public/health"
    for ($i = 0; $i -lt 60; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "$health/api/public/health" -UseBasicParsing -TimeoutSec 3
            if ($resp.StatusCode -eq 200) {
                Write-Host 'Langfuse 已就绪：'
                Write-Host "  UI: $health   (默认账号 demo@example.com / password)"
                Write-Host "  SDK: base_url=$health  public=$initPk  secret=$initSk"
                return
            }
        } catch { Start-Sleep -Seconds 2 }
    }
    Write-Host "警告: 未能确认健康（$health）。可稍后手动打开 UI。"
}
finally {
    Pop-Location
}