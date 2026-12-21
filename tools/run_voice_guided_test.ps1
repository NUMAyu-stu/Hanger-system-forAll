param(
    [switch]$DiagnosticMode,
    [ValidateSet('p0-tts', 'p0-stt', 'tts-bench', 'cloak', 'home', 'safety', 'noise')]
    [string]$StartFrom = 'p0-tts',
    [string]$PhraseWeight = '1.0',
    [ValidateSet('0', '1')]
    [string]$NoiseGuard = '1',
    [string]$PythonPath = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

function Resolve-PythonPath {
    param([string]$ExplicitPath)

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (Test-Path -LiteralPath $ExplicitPath -PathType Leaf) {
            return (Resolve-Path -LiteralPath $ExplicitPath).Path
        }
        [Console]::Error.WriteLine(('Specified Python executable not found: {0}' -f $ExplicitPath))
        return $null
    }

    if (-not [string]::IsNullOrWhiteSpace($env:VOICE_PYTHON)) {
        if (Test-Path -LiteralPath $env:VOICE_PYTHON -PathType Leaf) {
            return (Resolve-Path -LiteralPath $env:VOICE_PYTHON).Path
        }
        [Console]::Error.WriteLine(('VOICE_PYTHON executable not found: {0}' -f $env:VOICE_PYTHON))
        return $null
    }

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:VIRTUAL_ENV)) {
        $candidates += (Join-Path $env:VIRTUAL_ENV 'Scripts\python.exe')
    }
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $candidates += (Join-Path $repoRoot '.venv\Scripts\python.exe')

    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }

    foreach ($cmdName in @('python', 'py')) {
        $cmd = Get-Command $cmdName -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $cmd -and -not [string]::IsNullOrWhiteSpace($cmd.Source)) {
            return $cmd.Source
        }
    }

    return $null
}

$python = Resolve-PythonPath -ExplicitPath $PythonPath
if ([string]::IsNullOrWhiteSpace($python)) {
    [Console]::Error.WriteLine('Python executable not found. Activate a venv, pass -PythonPath, or set VOICE_PYTHON, then run: python -m pip install -r voice\requirements.txt')
    exit 2
}

& $python -c "import azure.cognitiveservices.speech"
if ($LASTEXITCODE -ne 0) {
    [Console]::Error.WriteLine(('azure-cognitiveservices-speech is not installed in {0}. Run: "{0}" -m pip install -r voice\requirements.txt' -f $python))
    exit 2
}

$scriptAddedKey = $false
$scriptAddedRegion = $false

function Protect-SecretText {
    param([string]$Text)
    if ([string]::IsNullOrEmpty($Text)) {
        return $Text
    }
    $key = $env:AZURE_SPEECH_KEY
    if (-not [string]::IsNullOrEmpty($key)) {
        return $Text.Replace($key, '[REDACTED]')
    }
    return $Text
}

try {
    if ([string]::IsNullOrWhiteSpace($env:AZURE_SPEECH_KEY)) {
        $secureKey = $null
        $plainKey = $null
        try {
            $secureKey = Read-Host -Prompt 'Azure Speech Key を入力してください（入力は非表示）' -AsSecureString
            $plainKey = [System.Net.NetworkCredential]::new('', $secureKey).Password
            if ($null -ne $plainKey) {
                $plainKey = $plainKey.Trim()
            }
            if ([string]::IsNullOrWhiteSpace($plainKey)) {
                throw 'Azure Speech Key が空です。試験を中止します。'
            }
            $env:AZURE_SPEECH_KEY = $plainKey
            $scriptAddedKey = $true
        }
        finally {
            if ($null -ne $secureKey) {
                $secureKey.Dispose()
            }
            $plainKey = $null
            Clear-Variable -Name secureKey, plainKey -ErrorAction SilentlyContinue
        }
    }

    if ([string]::IsNullOrWhiteSpace($env:AZURE_SPEECH_REGION)) {
        $regionInput = Read-Host 'Azure Speech Region を入力してください [既定: japaneast]'
        if ([string]::IsNullOrWhiteSpace($regionInput)) {
            $env:AZURE_SPEECH_REGION = 'japaneast'
        }
        else {
            $env:AZURE_SPEECH_REGION = $regionInput.Trim()
        }
        $scriptAddedRegion = $true
    }

    if ([string]::IsNullOrWhiteSpace($env:AZURE_SPEECH_PHRASE_WEIGHT)) {
        $env:AZURE_SPEECH_PHRASE_WEIGHT = $PhraseWeight
    }
    $env:VOICE_NOISE_GUARD = $NoiseGuard

    $env:VOICE_DIAGNOSTICS = '1'
    if ($DiagnosticMode) {
        $env:VOICE_DIAGNOSTIC_MODE = '1'
        $env:VOICE_TIMEOUT_SEC = '60'
    }
    else {
        Remove-Item Env:VOICE_DIAGNOSTIC_MODE -ErrorAction SilentlyContinue
        $env:VOICE_TIMEOUT_SEC = '15'
    }

    $logDir = Join-Path $env:TEMP 'pbl-voice-live-logs'
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $timestamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $logPath = Join-Path $logDir ("live_test_{0}.log" -f $timestamp)

    $header = @(
        "=== Azure Speech SDK Guided Live Test ($timestamp) ==="
        ("Region: {0} | PhraseWeight: {1} | NoiseGuard: {2} | Timeout: {3}s" -f $env:AZURE_SPEECH_REGION, $env:AZURE_SPEECH_PHRASE_WEIGHT, $env:VOICE_NOISE_GUARD, $env:VOICE_TIMEOUT_SEC)
        'AZURE_SPEECH_KEY: [REDACTED]'
    )
    $header | ForEach-Object {
        Write-Host $_
        Add-Content -LiteralPath $logPath -Value $_ -Encoding UTF8
    }

    $steps = @(
        @{
            Mode = 'p0-tts'
            Title = '1/7 [p0-tts] 日本語音声合成 単体確認'
            Instruction = '発話不要です。スピーカーから日本語案内が途切れず最後まで聞こえるか確認してください。'
        },
        @{
            Mode = 'p0-stt'
            Title = '2/7 [p0-stt] 日本語音声認識 単体確認'
            Instruction = '「テスト発話をどうぞ。」の再生後に「【発話タイミング】」が出たら、「テストです」または「預けたい」と発話してください。'
        },
        @{
            Mode = 'tts-bench'
            Title = '3/7 [tts-bench] 連続5回TTS再生（初回 vs 2〜5回目）'
            Instruction = '発話不要です。5文連続再生を聞き、初回と2〜5回目平均の所要時間を確認してください。'
        },
        @{
            Mode = 'cloak'
            Title = '4/7 [cloak] クローク対話（預入/返却/名前訂正/取消）'
            Instruction = '案内後の【発話タイミング】ごとに、例: ①「預けたい」→②「はい」→③名前→④「いいえ」(訂正)または「はい」と発話してください。'
        },
        @{
            Mode = 'home'
            Title = '5/7 [home] 家庭モード対話（実機駆動なし）'
            Instruction = '【発話タイミング】ごとに、①「掛ける」（または「服を掛けたいです」）→②「エスサイズ」または「エムサイズ」→③「動かしてください」（または「やめる」）と発話してください。'
        },
        @{
            Mode = 'safety'
            Title = '6/7 [safety] 安全制御（否定・曖昧・無音15秒・復帰）'
            Instruction = '【発話タイミング】ごとに、①「Sじゃない」または「たぶんM」→②「動かさない」→③無音待機(15秒以内終了確認)→④復帰確認「はい」と発話してください。'
        },
        @{
            Mode = 'noise'
            Title = '7/7 [noise] 耐騒音性（周囲会話・無言監視・復帰）'
            Instruction = '①「はい」と発話 → ②本人は無言（周囲で会話/音声ありで誤起動しないか確認） → ③復帰確認「はい」と発話してください。'
        }
    )

    $started = $false
    $summary = @()
    $liveScript = Join-Path $PSScriptRoot 'voice_live_test.py'

    Push-Location $PSScriptRoot
    try {
        foreach ($step in $steps) {
            if (-not $started) {
                if ($step.Mode -eq $StartFrom) {
                    $started = $true
                }
                else {
                    continue
                }
            }

            Write-Host ''
            Write-Host '------------------------------------------------------------'
            Write-Host $step.Title
            Write-Host ('発話指示: {0}' -f $step.Instruction)
            $choice = Read-Host 'Enter で開始 / s でスキップ / q で終了'
            if ($choice -eq 'q') {
                $summary += [pscustomobject]@{
                    Mode = $step.Mode
                    Status = 'ABORTED'
                    ExitCode = '-'
                    Seconds = '-'
                }
                break
            }
            if ($choice -eq 's') {
                $summary += [pscustomobject]@{
                    Mode = $step.Mode
                    Status = 'SKIPPED'
                    ExitCode = '-'
                    Seconds = '-'
                }
                Add-Content -LiteralPath $logPath -Value ("`n--- {0}: SKIPPED ---" -f $step.Mode) -Encoding UTF8
                continue
            }

            Add-Content -LiteralPath $logPath -Value ("`n--- {0} START ---" -f $step.Mode) -Encoding UTF8
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $prevErrPref = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & $python -B $liveScript --mode $step.Mode 2>&1 | ForEach-Object {
                    $safeLine = Protect-SecretText ([string]$_)
                    Write-Host $safeLine
                    Add-Content -LiteralPath $logPath -Value $safeLine -Encoding UTF8
                }
                $exitCode = $LASTEXITCODE
            }
            finally {
                $ErrorActionPreference = $prevErrPref
            }
            $sw.Stop()
            $elapsedSec = '{0:N2}' -f $sw.Elapsed.TotalSeconds
            $status = if ($exitCode -eq 0) { 'PASS' } else { 'FAIL' }

            $footerLine = ("--- {0} END: status={1} exit={2} elapsed={3}s ---" -f $step.Mode, $status, $exitCode, $elapsedSec)
            Write-Host $footerLine
            Add-Content -LiteralPath $logPath -Value $footerLine -Encoding UTF8

            $summary += [pscustomobject]@{
                Mode = $step.Mode
                Status = $status
                ExitCode = $exitCode
                Seconds = $elapsedSec
            }
        }
    }
    finally {
        Pop-Location
    }

    Write-Host ''
    Write-Host '=== 試験サマリ ==='
    $summaryText = ($summary | Format-Table -AutoSize | Out-String).TrimEnd()
    Write-Host $summaryText
    Add-Content -LiteralPath $logPath -Value ("`n=== SUMMARY ===`n{0}" -f $summaryText) -Encoding UTF8
    Write-Host ('ログ保存先: {0}' -f $logPath)
}
finally {
    if ($scriptAddedKey) {
        Remove-Item Env:AZURE_SPEECH_KEY -ErrorAction SilentlyContinue
        Write-Host '一時設定した AZURE_SPEECH_KEY を環境変数から消去しました。'
    }
    if ($scriptAddedRegion) {
        Remove-Item Env:AZURE_SPEECH_REGION -ErrorAction SilentlyContinue
    }
}
