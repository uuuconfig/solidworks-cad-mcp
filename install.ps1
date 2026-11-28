#Requires -Version 5.1
<#
.SYNOPSIS
    SolidWorks CAD MCP 一键安装（Windows）
.DESCRIPTION
    1) 建仓库内 .venv   2) 装 pywin32   3) 探测 SLDWORKS.exe
    4) 把 MCP 配置合并进客户端配置（自动备份）  5) 跑自检
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -SwExe "D:\SW2023\SLDWORKS.exe"
#>
param(
    [string]$Python = "",
    [string]$SwExe = "",
    [ValidateSet("auto", "workbuddy", "claude", "cursor", "none")]
    [string]$Client = "auto",
    [switch]$NoWrite,
    [switch]$SkipDeps
)

$ErrorActionPreference = "Stop"

# 中文输出：先切控制台代码页到 65001，再把 PS 的输出编码对齐成 UTF-8。
# 只设 [Console]::OutputEncoding 而不改 chcp 的话，在没有 BOM 的 GBK 控制台里
# 中文会显示成乱码（UTF-8 字节被当成 GBK 解）。
try {
    if ($Host.Name -eq "ConsoleHost") { cmd /c "chcp 65001 >nul" 2>$null | Out-Null }
} catch { }
try {
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    $OutputEncoding = [Console]::OutputEncoding
} catch { }

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerPy = Join-Path $RepoRoot "mcp\sw_mcp_server.py"
$VenvDir  = Join-Path $RepoRoot ".venv"
$VenvPy   = Join-Path $VenvDir "Scripts\python.exe"

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "    OK  $msg" -ForegroundColor Green }
function Write-Warn2($msg){ Write-Host "    !!  $msg" -ForegroundColor Yellow }
function Write-Err2($msg) { Write-Host "    XX  $msg" -ForegroundColor Red }

Write-Host ""
Write-Host "SolidWorks CAD MCP - installer" -ForegroundColor White
Write-Host "repo: $RepoRoot"
Write-Host ""

if (-not (Test-Path $ServerPy)) {
    Write-Err2 "找不到服务端文件: $ServerPy"
    Write-Err2 "请在仓库根目录运行本脚本（install.ps1 必须和 mcp\ 同级）。"
    exit 1
}

# ── 1. 找 Python ───────────────────────────────────────────────────────────
Write-Step "1/6 定位 64 位 Python"

function Test-Py64($exe) {
    if (-not $exe) { return $false }
    if (-not (Test-Path $exe)) { return $false }
    try {
        $r = & $exe -c "import struct,sys;print(struct.calcsize('P')*8);print('%d.%d'%sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -ne 0) { return $false }
        $bits = ($r[0] -as [int])
        $ver  = [version]($r[1])
        if ($bits -ne 64) { return $false }
        if ($ver -lt [version]"3.9") { return $false }
        return $true
    } catch { return $false }
}

$cands = New-Object System.Collections.ArrayList
if ($Python) { [void]$cands.Add($Python) }

# py launcher
try {
    $pyExe = (& py -3 -c "import sys;print(sys.executable)" 2>$null)
    if ($pyExe) { [void]$cands.Add($pyExe.Trim()) }
} catch { }

# PATH 里的 python
try {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { [void]$cands.Add($cmd.Source) }
} catch { }

# 常见安装位置
foreach ($v in @("313", "312", "311", "310", "39")) {
    [void]$cands.Add("C:\Users\$env:USERNAME\AppData\Local\Programs\Python\Python$v\python.exe")
    [void]$cands.Add("C:\Python$v\python.exe")
    [void]$cands.Add("C:\Program Files\Python$v\python.exe")
}

$PyExe = $null
foreach ($c in $cands) {
    if (Test-Py64 $c) { $PyExe = (Resolve-Path $c).Path; break }
}

if (-not $PyExe) {
    Write-Err2 "没找到可用的 64 位 Python 3.9+。"
    Write-Warn2 "请先安装 64 位 Python（https://www.python.org/downloads/windows/），"
    Write-Warn2 "或用 -Python 参数指定解释器绝对路径后重试。"
    Write-Warn2 "注意：32 位 Python 连不上 64 位 SolidWorks。"
    exit 2
}
Write-Ok "python = $PyExe"

# ── 2. venv ───────────────────────────────────────────────────────────────
Write-Step "2/6 准备虚拟环境 .venv（仓库内，不动系统环境）"
if (-not (Test-Path $VenvPy)) {
    & $PyExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) {
        Write-Err2 "创建 venv 失败。若 Python 来自 Microsoft Store，请换官网版 Python。"
        exit 3
    }
    Write-Ok "已创建 $VenvDir"
} else {
    Write-Ok "复用已有 $VenvDir"
}

# ── 3. 依赖 ───────────────────────────────────────────────────────────────
Write-Step "3/6 安装依赖 pywin32"
if ($SkipDeps) {
    Write-Warn2 "已按 -SkipDeps 跳过"
} else {
    & $VenvPy -m pip install --upgrade pip --quiet --disable-pip-version-check
    & $VenvPy -m pip install pywin32 --quiet --disable-pip-version-check
    $chk = & $VenvPy -c "import win32com.client, win32api; print('ok')" 2>&1
    if ("$chk".Trim() -ne "ok") {
        Write-Err2 "pywin32 装完仍不可用：$chk"
        exit 4
    }
    Write-Ok "pywin32 ok"
}

# ── 4. SolidWorks 路径 ────────────────────────────────────────────────────
Write-Step "4/6 探测 SolidWorks"
$swFound = ""
if ($SwExe) {
    if (Test-Path $SwExe) { $swFound = (Resolve-Path $SwExe).Path }
    else { Write-Warn2 "指定的 -SwExe 不存在: $SwExe" }
}

if (-not $swFound) {
    # 4.1 注册表
    foreach ($k in @(
        "HKLM:\SOFTWARE\SolidWorks\Setup",
        "HKLM:\SOFTWARE\WOW6432Node\SolidWorks\Setup"
    )) {
        try {
            $p = Get-ItemProperty -Path $k -ErrorAction SilentlyContinue
            if ($p -and $p."SolidWorks Folder") {
                $c = Join-Path $p."SolidWorks Folder" "SLDWORKS.exe"
                if (Test-Path $c) { $swFound = $c; break }
            }
        } catch { }
    }
}
if (-not $swFound) {
    # 4.2 扫描 Program Files
    foreach ($base in @("C:\Program Files\SOLIDWORKS Corp", "C:\Program Files\SolidWorks Corp", "D:\Program Files\SOLIDWORKS Corp")) {
        if (Test-Path $base) {
            $hit = Get-ChildItem -Path $base -Recurse -Filter "SLDWORKS.exe" -ErrorAction SilentlyContinue |
                   Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if ($hit) { $swFound = $hit.FullName; break }
        }
    }
}

if ($swFound) {
    Write-Ok "SLDWORKS.exe = $swFound"
    $env:SW_EXE = $swFound
} else {
    Write-Warn2 "没探测到 SLDWORKS.exe（MCP 每次启动时会自行再找一遍，通常也没问题）"
    Write-Warn2 "若之后 sw_launch 报找不到，用 -SwExe 指定路径重跑，或设环境变量 SW_EXE。"
}

# ── 5. 写客户端配置 ───────────────────────────────────────────────────────
Write-Step "5/6 写入 MCP 客户端配置"

$entry = [ordered]@{
    command = $VenvPy
    args    = @($ServerPy)
    env     = [ordered]@{
        PYTHONUTF8       = "1"
        PYTHONIOENCODING = "utf-8"
        SW_STATE_DIR     = (Join-Path $RepoRoot ".state")
        SW_OUT_DIR       = (Join-Path $RepoRoot "output")
    }
}
if ($swFound) { $entry.env["SW_EXE"] = $swFound }

$targets = @(
    @{ Name = "workbuddy"; Path = (Join-Path $env:USERPROFILE ".workbuddy\mcp.json") },
    @{ Name = "claude";    Path = (Join-Path $env:APPDATA "Claude\claude_desktop_config.json") },
    @{ Name = "cursor";    Path = (Join-Path $env:USERPROFILE ".cursor\mcp.json") }
)

$writeList = @()
if ($NoWrite -or $Client -eq "none") {
    Write-Warn2 "已跳过写配置（-NoWrite / -Client none）"
} elseif ($Client -eq "auto") {
    foreach ($t in $targets) {
        $dir = Split-Path -Parent $t.Path
        if ((Test-Path $t.Path) -or (Test-Path $dir)) { $writeList += $t }
    }
    if ($writeList.Count -eq 0) {
        $ptr = $targets | Where-Object { $_.Name -eq "workbuddy" }
        $writeList += $ptr
        Write-Warn2 "没检测到任何客户端配置目录，默认写 WorkBuddy"
    }
} else {
    $writeList += ($targets | Where-Object { $_.Name -eq $Client })
}

$written = @()
foreach ($t in $writeList) {
    $path = $t.Path
    $dir  = Split-Path -Parent $path
    try {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

        $cfg = $null
        if (Test-Path $path) {
            $raw = Get-Content -Raw -Encoding UTF8 $path
            if ($raw -and $raw.Trim().Length -gt 0) {
                try { $cfg = $raw | ConvertFrom-Json } catch {
                    $bak0 = "$path.broken-$(Get-Date -Format yyyyMMddHHmmss)"
                    Copy-Item $path $bak0 -Force
                    Write-Warn2 "$($t.Name) 配置不是合法 JSON，已备份到 $bak0，将重建"
                    $cfg = $null
                }
            }
            if ($cfg) {
                $bak = "$path.bak-$(Get-Date -Format yyyyMMddHHmmss)"
                Copy-Item $path $bak -Force
                Write-Ok "原文件已备份: $bak"
            }
        }
        if (-not $cfg) { $cfg = New-Object psobject }

        if (-not ($cfg.PSObject.Properties.Name -contains "mcpServers")) {
            $cfg | Add-Member -NotePropertyName "mcpServers" -NotePropertyValue (New-Object psobject) -Force
        }
        $srv = [pscustomobject]$entry
        $cfg.mcpServers | Add-Member -NotePropertyName "solidworks-cad" -NotePropertyValue $srv -Force

        $json = $cfg | ConvertTo-Json -Depth 32
        [IO.File]::WriteAllText($path, $json, (New-Object Text.UTF8Encoding($false)))
        Write-Ok "$($t.Name): $path"
        $written += $path
    } catch {
        Write-Err2 "$($t.Name) 写入失败: $($_.Exception.Message)"
    }
}

# ── 6. 自检 ───────────────────────────────────────────────────────────────
Write-Step "6/6 自检（协议 + 工具清单，不需要 SolidWorks）"
$selfTest = Join-Path $RepoRoot "scripts\selftest.py"
if (Test-Path $selfTest) {
    & $VenvPy $selfTest --quick
    if ($LASTEXITCODE -ne 0) { Write-Warn2 "自检未通过，看上面输出" }
} else {
    Write-Warn2 "缺少 scripts\selftest.py，跳过"
}

Write-Host ""
Write-Host "----------------------------------------" -ForegroundColor White
if ($written.Count -gt 0) {
    Write-Host "已写入配置：" -ForegroundColor Green
    foreach ($w in $written) { Write-Host "  $w" }
    Write-Host ""
    Write-Host "下一步：**重启客户端**（MCP 只在启动时读配置），" -ForegroundColor Yellow
    Write-Host "然后在对话里让它调 sw_status 验证连通。" -ForegroundColor Yellow
} else {
    Write-Host "未写任何配置。手动把下面这段合并进客户端配置文件：" -ForegroundColor Yellow
    Write-Host ""
    $one = [pscustomobject]@{ mcpServers = [pscustomobject]@{ "solidworks-cad" = $entry } }
    Write-Host ($one | ConvertTo-Json -Depth 32)
}
Write-Host ""
Write-Host "手动启动验证：" -ForegroundColor White
Write-Host "  `"$VenvPy`" `"$ServerPy`""
Write-Host "----------------------------------------" -ForegroundColor White
exit 0
