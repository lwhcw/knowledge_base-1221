param(
    [Parameter(Mandatory = $true)][string]$Html,   # 源 HTML 路径
    [Parameter(Mandatory = $true)][string]$Jpg,    # 输出 JPG 路径
    [int]$Width = 1400,                            # 视口宽（与 SVG viewBox 宽一致）
    [int]$Height = 900,                            # 视口高（与页面内容总高一致）
    [int]$Scale = 2,                               # 设备像素比，2 = 高清
    [int]$Quality = 92                             # JPG 质量
)
# 用法：powershell -ExecutionPolicy Bypass -File render.ps1 -Html src\xxx.html -Jpg xxx.jpg -Width 1400 -Height 900
$ErrorActionPreference = 'Stop'
$edge = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
$htmlFull = (Resolve-Path $Html).Path
$jpgFull = [System.IO.Path]::GetFullPath($Jpg)
$tmpDir = Join-Path $env:TEMP ("diag-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force $tmpDir | Out-Null
$png = Join-Path $tmpDir "shot.png"
$uri = "file:///" + ($htmlFull -replace '\\', '/')
$args = @("--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=$Scale",
    "--window-size=$Width,$Height", "--user-data-dir=$tmpDir\profile", "--virtual-time-budget=3000",
    "--screenshot=$png", $uri)
$p = Start-Process -FilePath $edge -ArgumentList $args -PassThru -WindowStyle Hidden
$p.WaitForExit(60000) | Out-Null
if (-not (Test-Path $png)) { throw "截图失败：$Html" }
Add-Type -AssemblyName System.Drawing
$img = [System.Drawing.Image]::FromFile($png)
$bmp = New-Object System.Drawing.Bitmap $img.Width, $img.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.Clear([System.Drawing.Color]::White)
$g.DrawImage($img, 0, 0, $img.Width, $img.Height)
$codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
$ep = New-Object System.Drawing.Imaging.EncoderParameters 1
$ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter ([System.Drawing.Imaging.Encoder]::Quality), ([long]$Quality)
$bmp.Save($jpgFull, $codec, $ep)
$g.Dispose(); $bmp.Dispose(); $img.Dispose()
Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
Write-Output "OK $jpgFull ($($Width*$Scale)x$($Height*$Scale))"
