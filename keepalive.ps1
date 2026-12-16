# bot.py 进程保活：进程不在（崩溃/看门狗自杀/断网后）就拉起
# 由 Windows 计划任务 FeishuClaudeKeepAlive 每 5 分钟调用一次。
# 卸载：schtasks /delete /tn FeishuClaudeKeepAlive /f
$py = "D:\work\feishu-claude\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { exit 1 }
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*bot.py*" }
if (-not $running) {
    # -Reason keepalive：启动通知据此报"自愈恢复"而非"手动重启"
    # （bot 进程不在=崩溃/看门狗自杀/断网，这次启动是保活拉起不是人手动）
    & powershell -NoProfile -ExecutionPolicy Bypass -File "D:\work\feishu-claude\restart.ps1" -Reason keepalive
}

# ---- newapi 隧道保活（12-16）：127.0.0.1:8787 →115 的 18787（systemd 三跳隧道）→ 116 newapi ----
# 本地 ssh 转发进程死了（重启/断网/宿主会话退出）= newapi-tuner组内 群全调不通，
# 12-15、12-16 两次同因。8787 无人监听时拉起，已监听则跳过。
$tunnelUp = Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue
if (-not $tunnelUp) {
    $logs = "D:\work\feishu-claude\logs"
    Start-Process -FilePath "ssh" -ArgumentList `
        '-N -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o ExitOnForwardFailure=yes -L 8787:127.0.0.1:18787 115.120.29.0' `
        -WindowStyle Hidden `
        -RedirectStandardOutput "$logs\tunnel_console.log" -RedirectStandardError "$logs\tunnel_err.log"
}
