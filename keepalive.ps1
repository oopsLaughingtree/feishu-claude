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

# newapi 本地转发：直接到 1.95 中转机的 8787，再由该机转到 116。
# 仅有本地监听不代表上游可用：每轮检查完整 HTTP 路径，失败时重建隧道。
$endpoint = "http://127.0.0.1:8787/v1/models"
$status = & curl.exe --noproxy '*' -s -o NUL -w '%{http_code}' --max-time 8 $endpoint 2>$null
if ($status -ne '401' -and $status -ne '200') {
    $oldTunnels = Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
        Where-Object { $_.CommandLine -like '*-L 8787:127.0.0.1:18787 115.120.29.0*' }
    foreach ($tunnel in $oldTunnels) {
        Stop-Process -Id $tunnel.ProcessId -Force
    }
    Start-Process -FilePath "ssh" -ArgumentList `
        '-N -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o ExitOnForwardFailure=yes -L 127.0.0.1:8787:127.0.0.1:8787 1.95.122.2' `
        -WindowStyle Hidden
}
