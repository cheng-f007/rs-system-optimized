<#
.SYNOPSIS
    一键部署/迁移遥感系统到 G:\rs_system（纯本地项目）。

.DESCRIPTION
    把项目包部署到 G:\rs_system，使项目根目录即为 G:\rs_system，
    所有数据落在 G:\rs_system\data\...（路径可移植，无需改配置）。
    同时：
      1. 注销旧的每日定时归档备份 / GitHub 同步任务（避免自己备份自己）；
      2. 若检测到旧目录 G:\rs_system\rs-system-optimized，自动迁移其 data/
         凭据与任务数据到新根目录，不丢失任何数据；
      3. 部署完成后提示双击 G:\rs_system\run.bat 启动。

    前置：把交付包 rs-system-完整交付包-*.zip 放到本脚本同目录。

.EXAMPLE
    右键"以管理员身份运行"本脚本，或：
    powershell -ExecutionPolicy Bypass -File .\部署到G盘-本机运行.ps1
#>
$ErrorActionPreference = "Stop"

$Target = "G:\rs_system"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "========================================" -ForegroundColor Cyan
Write-Host " 遥感系统 · 本地部署到 $Target" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# ---------- 0. 管理员权限（注销任务计划需要）----------
$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Warning "未以管理员运行。部署文件不受影响，但注销旧定时任务会失败。建议右键以管理员身份运行。"
}

# ---------- 1. 找到项目包 ----------
$pkg = Get-ChildItem -Path $scriptDir -Filter "rs-system-完整交付包-*.zip" -File |
       Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $pkg) {
    Write-Error "未在本脚本同目录找到 rs-system-完整交付包-*.zip。请把最新交付包放这里再运行。"
    exit 1
}
Write-Host "使用项目包: $($pkg.Name)" -ForegroundColor Green

# ---------- 2. 备份旧 data（若 G:\rs_system 已有项目在跑）----------
$bak = ""   # 首次部署不存在旧 data 时，第 93 行 Test-Path $bak 需要已定义
$oldData = Join-Path $Target "data"
if (Test-Path $oldData) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $bak = Join-Path $Target "data-迁移前备份-$stamp"
    Write-Host "检测到已有 data/，先备份到: $bak" -ForegroundColor Yellow
    Copy-Item $oldData $bak -Recurse -Force
    Write-Host "旧数据已备份（不删除）。" -ForegroundColor Yellow
}

# ---------- 3. 若存在旧子目录 rs-system-optimized，迁移其 data ----------
$legacy = Join-Path $Target "rs-system-optimized"
$legacyData = Join-Path $legacy "data"
$needRestoreData = $false
if (Test-Path $legacyData) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $hold = Join-Path $env:TEMP "rs_legacy_data_$stamp"
    Write-Host "检测到旧目录 data/（凭据/任务数据），暂存到: $hold" -ForegroundColor Yellow
    Copy-Item $legacyData $hold -Recurse -Force
    $needRestoreData = $true
}

# ---------- 4. 解压到临时目录再落地到 G:\rs_system ----------
Write-Host "解压项目包..." -ForegroundColor Green
$tmp = Join-Path $env:TEMP "rs_deploy_$(Get-Date -Format yyyyMMdd_HHmmss)"
New-Item -ItemType Directory -Path $tmp -Force | Out-Null
Expand-Archive -Path $pkg.FullName -DestinationPath $tmp -Force

# 交付包顶层是 rs-system-optimized\ 目录；落地时把其内容铺到 G:\rs_system 根
$payload = Join-Path $tmp "rs-system-optimized"
if (-not (Test-Path $payload)) { $payload = $tmp }
Write-Host "部署到: $Target" -ForegroundColor Green
New-Item -ItemType Directory -Path $Target -Force | Out-Null
Copy-Item (Join-Path $payload "*") $Target -Recurse -Force

# ---------- 5. 恢复旧 data（凭据/任务数据优先保留）----------
if ($needRestoreData) {
    Write-Host "恢复旧 data/ 中的凭据与任务数据..." -ForegroundColor Green
    # 只覆盖关键的持久化文件，避免旧缓存污染
    foreach ($item in @("credentials.json", ".cred_key", ".local_token",
                        "tasks.sqlite3", "history.json", "scenes.json",
                        "checksum_audit.jsonl", "app_settings.json")) {
        $src = Join-Path $hold $item
        if (Test-Path $src) {
            Copy-Item $src (Join-Path $Target "data") -Force
            Write-Host "  恢复: $item" -ForegroundColor DarkGray
        }
    }
}
if ($bak -and (Test-Path $bak)) {
    Write-Host "提示：迁移前 data 完整备份保留在 $bak，确认无误后可手动删除。" -ForegroundColor Yellow
}

# ---------- 6. 注销旧定时任务 ----------
Write-Host "注销旧的定时归档/GitHub同步任务..." -ForegroundColor Green
$targets = @("RS项目归档备份-1200","RS项目归档备份-1600",
             "RS项目GitHub同步-1200","RS项目GitHub同步-1600")
foreach ($name in $targets) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "  已注销: $name" -ForegroundColor DarkGray
    }
}
# 不再按通配符批量注销：可能误删名称相近的无关计划任务（报告 P1）。
# 需要清理其他任务请用「取消定时任务-本机运行.ps1」的显式任务名列表。

# ---------- 7. 清理临时目录 ----------
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue

# ---------- 8. 完成 ----------
Write-Host ""
Write-Host "========================================" -ForegroundColor Cyan
Write-Host " 部署完成！" -ForegroundColor Green
Write-Host " 项目根目录: $Target" -ForegroundColor Cyan
Write-Host " 数据目录:   $Target\data" -ForegroundColor Cyan
Write-Host "----------------------------------------" -ForegroundColor Cyan
Write-Host " 启动方式: 双击 $Target\run.bat" -ForegroundColor Green
Write-Host " 访问地址: http://127.0.0.1:8000" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "说明：项目 data\schedules.json 中的业务定时任务是程序内建功能，与已注销的 Windows 计划任务无关，保持正常。"
