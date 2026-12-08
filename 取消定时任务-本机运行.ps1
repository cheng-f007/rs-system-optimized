<#
.SYNOPSIS
    取消本机已注册的"定时归档备份 / GitHub 同步"Windows 任务计划。

.DESCRIPTION
    项目转为纯本地项目（G:\rs_system）后，不再需要每日 12:00/16:00 的
    自动归档备份与 GitHub 同步任务（前者会与项目本体同处 G:\rs_system
    造成"自己备份自己"）。本脚本注销以下 4 个遗留任务：
      - RS项目归档备份-1200 / RS项目归档备份-1600
      - RS项目GitHub同步-1200 / RS项目GitHub同步-1600
    不影响项目自带的业务定时任务（检索/下载/指数计算等， those 在
    data/schedules.json 里由程序自身管理，与 Windows 任务计划无关）。

.EXAMPLE
    以管理员身份打开 PowerShell，执行：
    powershell -ExecutionPolicy Bypass -File .\取消定时任务-本机运行.ps1
#>
$ErrorActionPreference = "Stop"

$targets = @(
    "RS项目归档备份-1200",
    "RS项目归档备份-1600",
    "RS项目GitHub同步-1200",
    "RS项目GitHub同步-1600"
)

$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Warning "建议以管理员身份运行，否则可能无法注销任务计划。"
}

$found = 0
foreach ($name in $targets) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "已注销任务: $name" -ForegroundColor Green
        $found++
    } else {
        Write-Host "未找到（跳过）: $name" -ForegroundColor DarkGray
    }
}

# 不按通配符批量注销：可能误删名称相近的无关计划任务；
# 只处理上面 $names 中显式列出的本系统任务。

Write-Host ""
Write-Host "完成。共注销 $found 个任务。" -ForegroundColor Cyan
Write-Host "查看剩余 RS 相关任务：Get-ScheduledTask | Where-Object TaskName -like 'RS*'"
Write-Host "提示：项目 data\schedules.json 中的业务定时任务是程序内建功能，不受本脚本影响，无需删除。"
