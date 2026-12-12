# ONEDRAMA exe 构建脚本
#
# 用法（在项目根目录）：
#   powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1
#
# 产物：dist/ONEDRAMA/ONEDRAMA.exe
#   首次运行会在 exe 同级生成 config/ 与 work/，模型区路径改 config/zones.toml

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

$python = Join-Path $PWD ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "找不到 .venv\Scripts\python.exe。先执行：python -m venv .venv && .venv\Scripts\pip install -r requirements.txt"
}

Write-Host "[1/3] 检查 PyInstaller" -ForegroundColor Cyan
& $python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "  未安装，正在安装 pyinstaller…"
    & $python -m pip install -q pyinstaller
}

Write-Host "[2/3] 清理旧产物" -ForegroundColor Cyan
foreach ($p in @("build", "dist")) {
    if (Test-Path $p) { Remove-Item -Recurse -Force $p }
}

Write-Host "[3/3] 打包（约 1~3 分钟）" -ForegroundColor Cyan
& $python -m PyInstaller --noconfirm --clean onedrama.spec
if ($LASTEXITCODE -ne 0) { Write-Error "打包失败，看上面日志" }

$exe = Join-Path $PWD "dist\ONEDRAMA\ONEDRAMA.exe"
if (Test-Path $exe) {
    $size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
    Write-Host ""
    Write-Host "完成：$exe ($size MB 启动器 + 同目录依赖)" -ForegroundColor Green
    Write-Host "双击运行即可，会自动打开 http://127.0.0.1:8765"
} else {
    Write-Error "未生成 exe，检查 PyInstaller 输出"
}
