param(
  [string]$OutFile = "",
  [string]$ProcessName = "Weixin",
  [int]$DelayMs = 300,
  [int]$ClickX = -1,
  [int]$ClickY = -1,
  [int]$ClickWaitMs = 900,
  [int]$Scroll = 0,
  [int]$ScrollX = -1,
  [int]$ScrollY = -1,
  [int]$Scale = 2,
  [switch]$Restore
)

# 微信客户端（Qt 窗口，UIA 读不到内容）→ 截图 + Windows.Media.Ocr 出文字行。
# 输出 JSON: {"ok":true,"width":..,"height":..,"png":"..","lines":[{"text","x","y","w","h"}]}
$ErrorActionPreference = "Stop"
if (-not $OutFile) { $OutFile = Join-Path $PSScriptRoot "..\.weixin-ocr.json" }
$OutFile = [System.IO.Path]::GetFullPath($OutFile)

function Write-Result($obj) {
  $json = $obj | ConvertTo-Json -Depth 8 -Compress
  [System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding $false))
  Write-Output $json
}

$cands = @(Get-Process -Name $ProcessName -ErrorAction SilentlyContinue |
        Where-Object { $_.MainWindowHandle -ne 0 })
if ($cands.Count -eq 0) { Write-Result @{ ok = $false; reason = "no-wechat" }; exit 0 }

Add-Type -AssemblyName System.Drawing -ErrorAction SilentlyContinue
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class WxWin {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L; public int T; public int R; public int B; }
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, int d, int extra);
}
"@ -ErrorAction SilentlyContinue

[WxWin]::SetProcessDPIAware() | Out-Null   # 拿到物理像素，否则 150% 缩放下右半屏会被裁掉

# 微信 4.x 会同时挂着主窗和「进入微信」登录确认窗，挑面积最大的那个才是主界面
$hwnd = [IntPtr]::Zero
$bestArea = 0
foreach ($c in $cands) {
  $r0 = New-Object WxWin+RECT
  [WxWin]::GetWindowRect($c.MainWindowHandle, [ref]$r0) | Out-Null
  $a = ($r0.R - $r0.L) * ($r0.B - $r0.T)
  if ($a -gt $bestArea) { $bestArea = $a; $hwnd = $c.MainWindowHandle }
}
if ($hwnd -eq [IntPtr]::Zero) { Write-Result @{ ok = $false; reason = "bad-window-rect" }; exit 0 }

# 默认不抢焦点、不还原窗口：PrintWindow 对后台窗口同样有效，用户察觉不到
if ([WxWin]::IsIconic($hwnd)) {
  if (-not $Restore) { Write-Result @{ ok = $false; reason = "minimized" }; exit 0 }
  [WxWin]::ShowWindow($hwnd, 9) | Out-Null
}
if ($Restore) { [WxWin]::SetForegroundWindow($hwnd) | Out-Null }
Start-Sleep -Milliseconds $DelayMs

$rect = New-Object WxWin+RECT
[WxWin]::GetWindowRect($hwnd, [ref]$rect) | Out-Null
$w = $rect.R - $rect.L
$h = $rect.B - $rect.T
if ($w -le 50 -or $h -le 50) { Write-Result @{ ok = $false; reason = "bad-window-rect" }; exit 0 }

# 可选：按窗口内坐标点一下（用来点开「常看的号」里的某个号）
if ($ClickX -ge 0 -and $ClickY -ge 0) {
  [WxWin]::SetCursorPos(($rect.L + $ClickX), ($rect.T + $ClickY)) | Out-Null
  Start-Sleep -Milliseconds 120
  [WxWin]::mouse_event(0x0002, 0, 0, 0, 0)   # MOUSEEVENTF_LEFTDOWN
  [WxWin]::mouse_event(0x0004, 0, 0, 0, 0)   # MOUSEEVENTF_LEFTUP
  Start-Sleep -Milliseconds $ClickWaitMs
}

# 可选：滚轮（正数往下翻，负数往上翻）。用来把「公众号」信息流往下拖，找更多号的卡片
if ($Scroll -ne 0) {
  $sx = if ($ScrollX -ge 0) { $ScrollX } else { [int]($w * 0.62) }
  $sy = if ($ScrollY -ge 0) { $ScrollY } else { [int]($h * 0.55) }
  [WxWin]::SetCursorPos(($rect.L + $sx), ($rect.T + $sy)) | Out-Null
  Start-Sleep -Milliseconds 100
  $notch = if ($Scroll -gt 0) { -120 } else { 120 }
  for ($i = 0; $i -lt [Math]::Abs($Scroll); $i++) {
    [WxWin]::mouse_event(0x0800, 0, 0, $notch, 0)   # MOUSEEVENTF_WHEEL
    Start-Sleep -Milliseconds 120
  }
  Start-Sleep -Milliseconds 500
}

$png = [System.IO.Path]::ChangeExtension($OutFile, ".png")
$bmp = New-Object System.Drawing.Bitmap $w, $h
$g = [System.Drawing.Graphics]::FromImage($bmp)
$hdc = $g.GetHdc()
# 2 = PW_RENDERFULLCONTENT，能拿到 DWM 合成后的内容（Qt 窗口需要）
$printed = [WxWin]::PrintWindow($hwnd, $hdc, 2)
$g.ReleaseHdc($hdc)
$g.Dispose()
$bmp.Save($png, [System.Drawing.Imaging.ImageFormat]::Png)
$bmp.Dispose()
if (-not $printed) { Write-Result @{ ok = $false; reason = "printwindow-failed"; png = $png }; exit 0 }

# 放大再 OCR：中文小字（标题、相对时间）在 1:1 下错字很多，2 倍双三次插值能明显改善
$ocrPng = $png
$sc = [Math]::Max(1, [Math]::Min(4, $Scale))
if ($sc -gt 1) {
  $big = New-Object System.Drawing.Bitmap ($w * $sc), ($h * $sc)
  $gb = [System.Drawing.Graphics]::FromImage($big)
  $gb.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
  $gb.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
  $src = [System.Drawing.Image]::FromFile($png)
  $gb.DrawImage($src, 0, 0, $w * $sc, $h * $sc)
  $src.Dispose(); $gb.Dispose()
  $ocrPng = [System.IO.Path]::ChangeExtension($OutFile, ".ocr.png")
  $big.Save($ocrPng, [System.Drawing.Imaging.ImageFormat]::Png)
  $big.Dispose()
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime -ErrorAction SilentlyContinue
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType = WindowsRuntime]

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) {
  $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op))
  $task.Wait(-1) | Out-Null
  return $task.Result
}

$engine = $null
foreach ($lang in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
  if ($lang.LanguageTag -like 'zh*') { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang); break }
}
if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $engine) { Write-Result @{ ok = $false; reason = "no-ocr-engine"; png = $png }; exit 0 }

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ocrPng)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$sbmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$res = Await ($engine.RecognizeAsync($sbmp)) ([Windows.Media.Ocr.OcrResult])
$stream.Dispose()

$lines = New-Object System.Collections.ArrayList
foreach ($ln in $res.Lines) {
  $minX = [double]::MaxValue; $minY = [double]::MaxValue
  $maxX = 0.0; $maxY = 0.0
  foreach ($wd in $ln.Words) {
    $r = $wd.BoundingRect
    if ($r.X -lt $minX) { $minX = $r.X }
    if ($r.Y -lt $minY) { $minY = $r.Y }
    if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
    if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
  }
  if ($minX -eq [double]::MaxValue) { continue }
  [void]$lines.Add([ordered]@{
      text = $ln.Text
      x    = [int][math]::Round($minX / $sc)
      y    = [int][math]::Round($minY / $sc)
      w    = [int][math]::Round(($maxX - $minX) / $sc)
      h    = [int][math]::Round(($maxY - $minY) / $sc)
    })
}

Write-Result @{ ok = $true; width = $w; height = $h; png = $png; ocr_png = $ocrPng; scale = $sc; lang = $engine.RecognizerLanguage.LanguageTag; lines = $lines }
