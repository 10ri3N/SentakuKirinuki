# 選択切り抜き: 初回の準備。Python・部品・AIモデルを公式の配布元から、このフォルダの中だけに取り込む (パネルが見えない窓で動かす)
# 途中で止めても、次は続きから始まる。取り込み先は env と model と dino。PC のほかの場所や設定は変えない
$ErrorActionPreference = 'Stop'
$D = Split-Path -Parent $MyInvocation.MyCommand.Path
$E = Join-Path $D 'env'; $C = Join-Path $D 'cache'; $T = Join-Path $E 'tmp'
$null = New-Item -ItemType Directory -Force $E, $C, $T
$U = New-Object Text.UTF8Encoding $false
$M = New-Object Threading.Mutex $false, ('SelectCutoutSetup_' + ($D.ToLower() -replace '[^a-z0-9]', '_'))
try { if (-not $M.WaitOne(0)) { exit 3 } } catch [Threading.AbandonedMutexException] { }

function Show-Step([string]$s) { try { [IO.File]::WriteAllText("$C\setup.txt", $s, $U) } catch { } }
function Write-Log([string]$s) { [IO.File]::AppendAllText("$C\setup.log", (Get-Date -Format 'MM-dd HH:mm:ss ') + $s + "`r`n", $U) }
function Get-Size([string]$p) { $n = 0; if (Test-Path -LiteralPath $p) { $n = (Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum }; [double]$n }
function Invoke-Tool([string]$exe, [string]$arg, [scriptblock]$tick) { # 見えない窓で動かし、終わるまで様子を知らせる
    $i = New-Object Diagnostics.ProcessStartInfo $exe, $arg
    $i.UseShellExecute = $false; $i.CreateNoWindow = $true; $i.RedirectStandardError = $true; $i.RedirectStandardOutput = $true
    $i.WorkingDirectory = $E
    $p = [Diagnostics.Process]::Start($i); $o = $p.StandardOutput.ReadToEndAsync(); $r = $p.StandardError.ReadToEndAsync()
    while (-not $p.WaitForExit(2000)) { & $tick }
    $p.WaitForExit(); $x = ($r.Result + $o.Result).Trim(); if ($x) { Write-Log $x }
    $p.ExitCode
}
function Get-Part([string]$url, [string]$to, [double]$size, [string]$hash, [string]$name) { # 続きから取り込み、照合できた物だけを置く
    if ((Test-Path -LiteralPath $to) -and (Get-Item -LiteralPath $to).Length -eq $size) { return }
    $null = New-Item -ItemType Directory -Force (Split-Path -Parent $to); $q = "$to.part"
    for ($k = 1; $k -le 5; $k++) {
        if (-not ((Test-Path -LiteralPath $q) -and (Get-Item -LiteralPath $q).Length -eq $size)) {
            $null = Invoke-Tool "$env:SystemRoot\System32\curl.exe" "-sS -f -L --connect-timeout 30 --speed-limit 1000 --speed-time 60 -C - -o `"$q`" `"$url`"" {
                $n = 0; if (Test-Path -LiteralPath $q) { $n = (Get-Item -LiteralPath $q).Length }
                Show-Step ('初回の準備: {0}を取り込んでいます {1:0}%' -f $name, (100 * $n / $size)) }
        }
        if ((Test-Path -LiteralPath $q) -and (Get-Item -LiteralPath $q).Length -ge $size) {
            if ((Get-FileHash -LiteralPath $q -Algorithm SHA256).Hash -eq $hash) { Move-Item -LiteralPath $q $to -Force; return }
            Write-Log "照合できません: $url"; Remove-Item -LiteralPath $q -Force
        }
        Start-Sleep 3
    }
    throw "$($name)を取り込めません。ネットの接続を確かめてください"
}

try {
    Write-Log '準備を始めます'; Show-Step '初回の準備を始めています'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    # GPU 用の部品は、NVIDIA の GTX 16 / RTX 20 以降だけが対象。使えない PC では、何も取り込まずに知らせる
    $smi = "$env:SystemRoot\System32\nvidia-smi.exe"; $gpu = $false; $old = $false; $q = @()
    if (Test-Path $smi) { $q = @(& $smi --query-gpu=compute_cap,driver_version --format=csv,noheader) }
    Write-Log ('GPU: ' + ($q -join ' / '))
    foreach ($l in $q) {
        if ($l -match '^\s*(\d+\.\d+)\s*,\s*(\d+)' -and [double]::Parse($Matches[1], [Globalization.CultureInfo]::InvariantCulture) -ge 7.5) {
            if ([int]$Matches[2] -ge 580) { $gpu = $true } else { $old = $true } }
    }
    if (-not $gpu) {
        if ($old) { throw 'NVIDIA のドライバーが古いため、使えません。580 以降に更新してください' }
        Show-Step 'このPCでは使えません。NVIDIA製GPU（GTX 16 / RTX 20 以降）が必要です'; Write-Log '対象の GPU がありません'; exit 2
    }
    $need = 9
    $have = (Get-Size $E) + (Get-Size "$D\model") + (Get-Size "$D\dino")
    $free = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($D))).AvailableFreeSpace
    if (($free + $have) / 1GB -lt $need) { throw ('空き容量が足りません。{0} に約{1}GB の空きが要ります' -f [IO.Path]::GetPathRoot($D), $need) }

    # Python と部品 (uv という取り込み用の道具を使う)
    $zip = "$T\uv.zip"; $uv = "$E\uv\uv.exe"
    if (-not (Test-Path $uv)) {
        Get-Part 'https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip' $zip 15809813 '4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f' '取り込み用の道具'
        Expand-Archive -LiteralPath $zip "$E\uv" -Force
    }
    $env:UV_PYTHON_INSTALL_DIR = "$E\python"; $env:UV_CACHE_DIR = "$E\uvcache"; $env:UV_NO_CONFIG = '1'; $env:UV_PYTHON_INSTALL_REGISTRY = '0'; $env:UV_PYTHON_INSTALL_BIN = '0'
    $env:UV_PYTHON_PREFERENCE = 'only-managed'; $env:UV_HTTP_TIMEOUT = '300'; $env:PYTHONUTF8 = '1'; $env:PYTHONPATH = ''; $env:PYTHONHOME = ''; $env:VIRTUAL_ENV = ''
    $py = "$E\venv\Scripts\python.exe"
    if (-not (Test-Path $py)) {
        $z = Invoke-Tool $uv "venv --allow-existing --python 3.13 `"$E\venv`"" { Show-Step '初回の準備: Python を取り込んでいます' }
        if ($z -ne 0) { throw 'Python を取り込めません。ネットの接続を確かめてください' }
    }
    $req = 'requirements_gpu.txt'; $size = 1862084212
    $list = [IO.File]::ReadAllText("$D\$req")      # いちばん大きい部品は、続きから取り込めるように別に取り込む
    if ($list -notmatch '(?m)^torch @ (\S+/([^/\s]+\.whl))#sha256=([0-9a-f]+)') { throw "$($req)を読めません" }
    $url = $Matches[1]; $hash = $Matches[3]; $whl = Join-Path $T ([Uri]::UnescapeDataString($Matches[2])); $line = $Matches[0]
    Get-Part $url $whl $size $hash ('計算用の部品 (約{0:0.0}GB) ' -f ($size / 1e9))
    [IO.File]::WriteAllText("$T\req.txt", $list.Replace($line, 'torch @ ' + ([Uri]$whl).AbsoluteUri.Replace('+', '%2B')), $U); $t0 = Get-Date
    for ($k = 1; $k -le 3; $k++) {
        $z = Invoke-Tool $uv "pip sync --python `"$py`" --link-mode hardlink `"$T\req.txt`"" {
            Show-Step ('初回の準備: 残りの部品を入れています (数分かかります。{0:0}分経過。外付けのディスクでは長くかかります)' -f ((Get-Date) - $t0).TotalMinutes) }
        if ($z -eq 0) { break }
    }
    if ($z -ne 0) { throw '部品を取り込めません。ネットの接続を確かめてください' }

    # AIモデル
    $h = 'https://huggingface.co/facebook/sam2.1-hiera-large/resolve/665f8e2ad61cf5f53d65644ff27c8ee525124610/'
    foreach ($f in @(
        @('config.json', 5705, '00446988cf4d617118d2d347eabe2c46aebed744628facdd540508be30b69ec3'),
        @('preprocessor_config.json', 683, '6ebf229ee259368ce4a8d4f2fe893a72b053023710853e257253939e601f583d'),
        @('processor_config.json', 95, 'f8a68e865cfad115c1c2763f3d93eca7b1c622da06da2a9273eb437fb2389b6d'),
        @('video_preprocessor_config.json', 705, '9fccfe5f464ec38c2f236d0e6a68e95511c80c22132fc2fa4b9f7b65f24fad95'),
        @('model.safetensors', 897897416, 'dc407dce21301fd94abb395c5099b4f2c455fdc8a8f261ac3d0ea6d4cd197230'))) {
        Get-Part ($h + $f[0]) "$D\model\$($f[0])" $f[1] $f[2] '切り抜きのAI (約0.9GB) ' }
    $h = 'https://huggingface.co/IDEA-Research/grounding-dino-tiny/resolve/a2bb814dd30d776dcf7e30523b00659f4f141c71/'
    Get-Part ($h + 'vocab.txt') "$D\dino\vocab.txt" 231508 '07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3' '物を見つけるAI '
    Get-Part ($h + 'model.safetensors') "$D\dino\model.safetensors" 689359096 '1a2412ef99bd74bcd3c2a246fa1e48581f8889a1300c9051974741314fc042f3' '物を見つけるAI (約0.7GB) '

    $z = Invoke-Tool $py "-c `"import torch, torchvision, transformers, cv2, av, fastapi, uvicorn; print(torch.__version__, torch.cuda.is_available())`"" { Show-Step '初回の準備: 動くか確かめています' }
    if ($z -ne 0) { throw '取り込んだ部品が動きません。SelectCutout\cache\setup.log を確かめてください' }
    [IO.File]::WriteAllText("$E\ok.txt", $req, $U); Show-Step ''; Write-Log '準備ができました'
    # ここからは後片付けだけ。もう使える
    foreach ($x in 'lib\*.lib', 'include') { Remove-Item "$E\venv\Lib\site-packages\torch\$x" -Recurse -Force -ErrorAction SilentlyContinue }      # 開発用で、動かすのには使わない
    foreach ($x in $T, "$E\uvcache") { Remove-Item -LiteralPath $x -Recurse -Force -ErrorAction SilentlyContinue }
    exit 0
} catch {
    Write-Log ($_ | Out-String); Show-Step ('準備できませんでした: ' + $_.Exception.Message); exit 1
}
