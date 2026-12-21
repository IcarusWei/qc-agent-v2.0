# -*- coding: utf-8 -*-
# start_server.ps1 —— 一键启动本地服务（双击或 powershell -File 运行）
# 步骤：进入项目根 → 激活 Python 3.11 虚拟环境 → 设置 PYTHONPATH → 启动 uvicorn
# 诊断：启动过程同时写日志 logs/server_boot.log（排查新窗口启动失败）

Set-Location -Path $PSScriptRoot              # 项目根（脚本所在目录）
New-Item -ItemType Directory -Force -Path "$PSScriptRoot\logs" | Out-Null
$LOG = "$PSScriptRoot\logs\server_boot.log"
"=== boot $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File $LOG -Append -Encoding utf8

# 激活虚拟环境（若执行策略受限则绕过，仅作用于当前进程）
try {
    & "$PSScriptRoot\.venv\Scripts\Activate.ps1" 2>&1 | Out-File $LOG -Append -Encoding utf8
} catch {
    Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
    & "$PSScriptRoot\.venv\Scripts\Activate.ps1" 2>&1 | Out-File $LOG -Append -Encoding utf8
}

$env:PYTHONPATH = "."                          # 让 server/ db/ workflow/ src/ 可导入
Write-Host "=== 电话审核全量质检 Agent V2.1 服务启动 ===" -ForegroundColor Cyan
Write-Host "    访问 http://127.0.0.1:8000 （Ctrl+C 停止）" -ForegroundColor Cyan
# 启动服务（stdout/stderr 同时落日志，窗口保留 -NoExit）
uvicorn server.api:app --host 127.0.0.1 --port 8000 *>&1 | Tee-Object -FilePath $LOG -Append
