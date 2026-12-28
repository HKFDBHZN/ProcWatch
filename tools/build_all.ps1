<#
.SYNOPSIS
  ProcWatch 一键构建脚本（onedir -> portable.zip -> Portable.exe -> Setup.exe）

.DESCRIPTION
  产出（全部落在 .\dist\）：
    dist\ProcWatch\                        onedir 绿色目录（可直接运行 ProcWatch.exe）
    dist\ProcWatch-<Version>-portable.zip   上面目录的压缩包（安装程序的 payload）
    dist\ProcWatch-Portable.exe             单文件便携版
    dist\ProcWatch-Setup-<Version>.exe      安装程序（内嵌上面的 zip）

  构建顺序不能变：Setup 的 spec 里 datas 引用了 dist\ProcWatch-<Version>-portable.zip。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\tools\build_all.ps1
  powershell -ExecutionPolicy Bypass -File .\tools\build_all.ps1 -SkipOnedir   # 只重打 exe
#>
param(
    [string]$Python = 'python',
    [string]$Version = '1.0.0',
    [switch]$SkipOnedir,
    [switch]$SkipPortable,
    [switch]$SkipSetup
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location (Split-Path -Parent $PSScriptRoot)
$root = (Get-Location).Path
Write-Host ('== ProcWatch 构建，工作目录: ' + $root) -ForegroundColor Cyan

# ---------- 前置检查 ----------
if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) { throw ('找不到 Python: ' + $Python) }
if (-not (Test-Path 'build\procwatch.ico')) { throw '缺少 build\procwatch.ico' }
if (-not (Test-Path 'build\version_info.txt')) { throw '缺少 build\version_info.txt' }
& $Python -c 'import PyInstaller, sys; print(PyInstaller.__version__)'
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 未安装：' + $Python + ' -m pip install pyinstaller' }
New-Item -ItemType Directory -Path 'dist' -Force | Out-Null

# ---------- 1. onedir ----------
if (-not $SkipOnedir) {
    Write-Host '-- [1/4] onedir (ProcWatch.spec)' -ForegroundColor Yellow
    & $Python -m PyInstaller --noconfirm --clean --distpath dist --workpath build\work ProcWatch.spec
    if ($LASTEXITCODE -ne 0) { throw 'onedir 构建失败' }

    # 组装：文档 + 插件模板一起进目录（宿主只扫 plugins\ 下非 _ 开头目录，_template 不会加载）
    Write-Host '-- [2/4] 组装 dist\ProcWatch' -ForegroundColor Yellow
    $app = Join-Path $root 'dist\ProcWatch'
    if (Test-Path '使用说明.txt') { Copy-Item '使用说明.txt' $app -Force }
    $pd = Join-Path $app 'plugins'
    New-Item -ItemType Directory -Path $pd -Force | Out-Null
    Copy-Item 'plugins\_template' $pd -Recurse -Force
    Copy-Item 'plugins\README.md' $pd -Force
    $dd = Join-Path $app 'docs'
    New-Item -ItemType Directory -Path $dd -Force | Out-Null
    if (Test-Path 'docs\PLUGIN-SPEC.md') { Copy-Item 'docs\PLUGIN-SPEC.md' $dd -Force }
    # 清掉运行期残留，避免把采样库/日志/凭据打进发布包
    foreach ($junk in @('data', 'logs', 'config.json')) {
        $p = Join-Path $app $junk
        if (Test-Path $p) { Remove-Item $p -Recurse -Force }
    }
    Get-ChildItem $app -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force

    Write-Host '-- [3/4] 打 portable.zip' -ForegroundColor Yellow
    $zip = Join-Path $root ('dist\ProcWatch-' + $Version + '-portable.zip')
    if (Test-Path $zip) { Remove-Item $zip -Force }
    Compress-Archive -Path 'dist\ProcWatch\*' -DestinationPath $zip -CompressionLevel Optimal
    Write-Host ('   zip = ' + (Get-Item $zip).Length + ' B')
}

# ---------- 2. 单文件便携版 ----------
if (-not $SkipPortable) {
    Write-Host '-- [4/4] onefile (ProcWatch-Portable.spec)' -ForegroundColor Yellow
    & $Python -m PyInstaller --noconfirm --clean --distpath dist --workpath build\work1 ProcWatch-Portable.spec
    if ($LASTEXITCODE -ne 0) { throw 'onefile 构建失败' }
}

# ---------- 3. 安装程序 ----------
if (-not $SkipSetup) {
    $zip = Join-Path $root ('dist\ProcWatch-' + $Version + '-portable.zip')
    if (-not (Test-Path $zip)) { throw ('缺少 ' + $zip + '，先构建 onedir 与 zip') }
    Write-Host '-- [5/5] setup (ProcWatch-Setup-' + $Version + '.spec)' -ForegroundColor Yellow
    & $Python -m PyInstaller --noconfirm --clean --distpath dist --workpath build\work2 ('ProcWatch-Setup-' + $Version + '.spec')
    if ($LASTEXITCODE -ne 0) { throw '安装程序构建失败' }
}

# ---------- 汇总 ----------
Write-Host ''
Write-Host '== 产物 ==' -ForegroundColor Cyan
foreach ($f in @('dist\ProcWatch-Portable.exe', ('dist\ProcWatch-' + $Version + '-portable.zip'), ('dist\ProcWatch-Setup-' + $Version + '.exe'))) {
    if (Test-Path $f) {
        $i = Get-Item $f
        $h = (Get-FileHash $f -Algorithm SHA256).Hash
        Write-Host ('  ' + $i.Name)
        Write-Host ('    ' + $i.Length + ' B   SHA256 ' + $h)
    }
}
Write-Host 'BUILD_OK' -ForegroundColor Green
