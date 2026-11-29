<#
  安装 微信公众号推文雷达 skill 到本机。
  用法：
    powershell -ExecutionPolicy Bypass -File install.ps1
    powershell -ExecutionPolicy Bypass -File install.ps1 -Autostart    # 顺便装后台看门狗 + 桌面按钮
    powershell -ExecutionPolicy Bypass -File install.ps1 -Dest "$HOME\.claude\skills"   # 装给别的 agent
    powershell -ExecutionPolicy Bypass -File install.ps1 -SkipDoctor
  默认**不会**开机自启、不会常驻后台：只放文件，用的时候才跑。要它自己跑就加 -Autostart。
#>
param(
    [string]$Dest = (Join-Path $HOME ".dsh\skills"),
    [switch]$SkipDoctor,
    [switch]$SkipSelftest,
    [switch]$Autostart
)

$ErrorActionPreference = "Stop"
$src = $PSScriptRoot
$name = "wechat-mp-radar"
$target = Join-Path $Dest $name

Write-Host "源目录：$src"
Write-Host "安装到：$target"

# 1) 找 Python
$py = $null
foreach ($cand in @("py", "python", "python3")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if ($cmd) {
        $argList = if ($cand -eq "py") { @("-3", "-c", "import sys;print(sys.version_info[0])") } else { @("-c", "import sys;print(sys.version_info[0])") }
        try {
            $v = & $cmd.Source @argList 2>$null
            if ($v -and [int]$v -ge 3) { $py = @($cmd.Source) + $argList[0..($argList.Length-2)]; $pyName = $cand; break }
        } catch { }
    }
}
if (-not $py) { throw "没找到可用的 Python 3。先装 Python 3.8+（winget install Python.Python.3.12），再重跑本脚本。" }
$pyExe = $py[0]
$pyPre = @()
if ($pyName -eq "py") { $pyPre = @("-3") }
Write-Host "Python：$pyExe $($pyPre -join ' ')" -ForegroundColor DarkGray

# 2) 备份旧版本（并保住用户自己的 config.json，升级不该把号和数据源冲掉）
$keepCfg = ""
$keepData = ""
if (Test-Path $target) {
    $oldCfg = Join-Path $target "config.json"
    if (Test-Path $oldCfg) {
        $keepCfg = Join-Path $env:TEMP ("wxradar-keep-" + (Get-Date -Format "HHmmss") + ".json")
        Copy-Item $oldCfg $keepCfg -Force
    }
    # 抓到的历史（store.json / feed.json / 日志）也不能丢，否则升级后旧推文又被当成「新」
    $oldData = Join-Path $target "data"
    if (Test-Path $oldData) {
        $keepData = Join-Path $env:TEMP ("wxradar-data-" + (Get-Date -Format "HHmmss"))
        Copy-Item $oldData $keepData -Recurse -Force
    }
    $bak = "$target.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss")
    Write-Host "已有旧版本，备份到 $bak" -ForegroundColor Yellow
    Move-Item $target $bak
}

# 3) 复制（排除自检临时目录和 pyc）
New-Item -ItemType Directory -Force -Path $target | Out-Null
$exclude = @(".selftest-tmp", "__pycache__", ".e2e-data")
Get-ChildItem -Path $src -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
    Copy-Item $_.FullName -Destination $target -Recurse -Force
}
# 开发期用的临时脚本（tests\_*.py）不随包走
Get-ChildItem -Path (Join-Path $target "tests") -Filter "_*.py" -ErrorAction SilentlyContinue | Remove-Item -Force
# 缓存与临时数据不进安装目录
Get-ChildItem -Path $target -Recurse -Directory -Force -ErrorAction SilentlyContinue |
    Where-Object { @("__pycache__", ".e2e-data", ".selftest-tmp") -contains $_.Name } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 3.5) 找回用户原来的 config.json（号、cookie、数据源都在这儿）
if ($keepCfg -and (Test-Path $keepCfg)) {
    Copy-Item $keepCfg (Join-Path $target "config.json") -Force
    Remove-Item $keepCfg -Force -ErrorAction SilentlyContinue
    Write-Host "保留了原来的 config.json（号和数据源没动）" -ForegroundColor DarkGray
}

# 3.6) 找回抓过的历史（store.json / feed.json / 看板 / 日志）
if ($keepData -and (Test-Path $keepData)) {
    $newData = Join-Path $target "data"
    if (Test-Path $newData) { Remove-Item $newData -Recurse -Force -ErrorAction SilentlyContinue }
    Copy-Item $keepData $newData -Recurse -Force
    Remove-Item $keepData -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "保留了抓过的历史（不会把旧推文当新推文再报一遍）" -ForegroundColor DarkGray
}

# 4) 自检
$script = Join-Path $target "scripts\wxradar.py"
if (-not $SkipSelftest) {
    Write-Host "`n== 离线自检 ==" -ForegroundColor Cyan
    & $pyExe @pyPre $script selftest
    if ($LASTEXITCODE -ne 0) { throw "自检没过，见上面的输出。代码没坏的话可能是文件被截断了。" }
}

# 5) 体检（会联网，失败不算安装失败）
if (-not $SkipDoctor) {
    Write-Host "`n== 数据源体检（联网）==" -ForegroundColor Cyan
    try { & $pyExe @pyPre $script doctor } catch { Write-Host "体检没跑通（多半是没网/代理没开），不影响安装。" -ForegroundColor Yellow }
}

# 6) 可选：后台看门狗 + 桌面按钮（默认不装，装了才会常驻）
if ($Autostart) {
    Write-Host "`n== 装后台看门狗（微信/agent 一开就抓一轮）==" -ForegroundColor Cyan
    & $pyExe @pyPre (Join-Path $target "scripts\wechat_autopilot.py") --install-autostart
    & $pyExe @pyPre (Join-Path $target "scripts\open_radar.py") --install-button
    Write-Host "现在就在后台跑起来（不占你等）：" -ForegroundColor DarkGray
    $pyw = $pyExe
    $cand = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($pyExe), "pythonw.exe")
    if (Test-Path $cand) { $pyw = $cand }
    Start-Process -FilePath $pyw -ArgumentList "`"$(Join-Path $target 'scripts\wechat_autopilot.py')`"" -WindowStyle Hidden
    Write-Host "  关掉常驻：py -3 `"$(Join-Path $target 'scripts\wechat_autopilot.py')`" --remove-autostart" -ForegroundColor DarkGray
} else {
    Write-Host "`n没有装后台常驻（默认）。要它微信/agent 一开就自动抓：" -ForegroundColor DarkGray
    Write-Host "  powershell -ExecutionPolicy Bypass -File install.ps1 -Autostart" -ForegroundColor DarkGray
    Write-Host "  或者随时手动跑一轮：py -3 `"$script`" fetch ; py -3 `"$script`" digest" -ForegroundColor DarkGray
}

Write-Host "`n装好了。" -ForegroundColor Green
Write-Host "常用命令："
Write-Host "  $pyExe $($pyPre -join ' ') `"$script`" fetch"
Write-Host "  $pyExe $($pyPre -join ' ') `"$script`" digest"
Write-Host "  $pyExe $($pyPre -join ' ') `"$script`" serve --port 8799"
Write-Host "配置文件：$(Join-Path $target 'config.json')"
# doctor 在全挂时返回 1，那是"诊断结果"不是"安装失败"，别让它污染退出码
exit 0
