param(
    [Parameter(Mandatory)] [string]$CandidateFile,
    [Parameter(Mandatory)] [string]$ExpectedSHA256,
    [Parameter(Mandatory)] [string]$ExpectedIndexSHA256,
    [string]$EvidencePath,
    [switch]$SkipAccessibility
)

$ErrorActionPreference = 'Stop'
if ((Get-FileHash -LiteralPath $CandidateFile).Hash -ne $ExpectedSHA256) {
    throw 'The candidate does not match its verified build.'
}

$testRoot = Join-Path ([IO.Path]::GetTempPath()) ('MBPK-first-run-' + [guid]::NewGuid().ToString('N'))
$programDir = Join-Path $testRoot 'program'
$localDir = Join-Path $testRoot 'local'
$roamingDir = Join-Path $testRoot 'roaming'
$tempDir = Join-Path $testRoot 'scratch'
foreach ($folder in @($programDir, $localDir, $roamingDir, $tempDir)) {
    [void](New-Item -ItemType Directory -Path $folder -Force)
}
$testExe = Join-Path $programDir 'ManageBac-packer.exe'
Copy-Item -LiteralPath $CandidateFile -Destination $testExe
if ((Get-ChildItem -LiteralPath $programDir).Count -ne 1) {
    throw 'The isolated program folder should only contain the EXE.'
}

$startup = [Diagnostics.ProcessStartInfo]::new()
$startup.FileName = $testExe
$startup.WorkingDirectory = $programDir
$startup.UseShellExecute = $false
foreach ($key in @($startup.Environment.Keys)) {
    if ($key -match '^(?:PYTHON|VIRTUAL_ENV|MBPK_|MB_BASE_URL)') {
        [void]$startup.Environment.Remove($key)
    }
}
$startup.Environment['Path'] = "$env:SystemRoot\System32;$env:SystemRoot"
$startup.Environment['LOCALAPPDATA'] = $localDir
$startup.Environment['APPDATA'] = $roamingDir
$startup.Environment['TMP'] = $tempDir
$startup.Environment['TEMP'] = $tempDir
$preferredPortBusy = [bool](Get-NetTCPConnection -LocalPort 42001 -State Listen -ErrorAction SilentlyContinue)
$boot = Get-Date
[void][Diagnostics.Process]::Start($startup)
$logFile = Join-Path $programDir 'logs\widget.log'

function Find-TestProcesses {
    Get-Process -Name ManageBac-packer -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $testExe }
}

try {
    $deadline = (Get-Date).AddSeconds(20)
    do {
        if (Test-Path -LiteralPath $logFile) {
            $service = Select-String -LiteralPath $logFile '本地服务已就绪：http://127\.0\.0\.1:(\d+)/' |
                Select-Object -Last 1
            $frontend = Select-String -LiteralPath $logFile '界面已就绪（前端首次请求数据）' |
                Select-Object -Last 1
        }
        if ($service -and $frontend -and (Select-String -LiteralPath $logFile -Quiet -SimpleMatch '成绩统计初始化：等待首次选择')) {
            $waitingForChoice = $true
            break
        }
        Start-Sleep -Milliseconds 280
    } while ((Get-Date) -lt $deadline)
    if (!$service -or !$frontend -or !$waitingForChoice) { throw "First-run grade selection did not initialize. See $logFile" }

    [int]$port = $service.Matches[0].Groups[1].Value
    if ($preferredPortBusy -and $port -eq 42001) { throw 'The test instance reused an already occupied port.' }
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.UseProxy = $false
    $http = [Net.Http.HttpClient]::new($handler)
    $http.Timeout = [TimeSpan]::FromSeconds(2)
    try {
        $bytes = $http.GetByteArrayAsync("http://127.0.0.1:$port/index.html").GetAwaiter().GetResult()
        $sha = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
        if ($sha -ne $ExpectedIndexSHA256) { throw 'The isolated instance served a different build.' }
        foreach ($asset in @('grade_view.js', 'app.js', 'app.css', 'vendor/klinecharts.min.js')) {
            $reference = Join-Path (Split-Path -Parent $PSScriptRoot) ('web/' + $asset)
            $body = $http.GetByteArrayAsync("http://127.0.0.1:$port/$asset").GetAwaiter().GetResult()
            if ([Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($body)) -ne (Get-FileHash -LiteralPath $reference).Hash) {
                throw "Wrong asset served by the isolated instance: $asset"
            }
        }
    }
    finally { $http.Dispose() }

    $window = Find-TestProcesses | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero } | Select-Object -First 1
    if (!$window -or !$window.Responding) { throw 'The isolated application window did not respond.' }
    $found = [ordered]@{}
    if (!$SkipAccessibility) {
        Add-Type -AssemblyName UIAutomationClient
        Add-Type -AssemblyName UIAutomationTypes
        $automation = [Windows.Automation.AutomationElement]::FromHandle($window.MainWindowHandle)
        $scope = [Windows.Automation.TreeScope]::Descendants
        $id = [Windows.Automation.AutomationElement]::AutomationIdProperty
        $labels = [ordered]@{gradeModeTitle = '选择成绩统计方式'; gradeModeConfirm = '确认选择'}
        $deadline = (Get-Date).AddSeconds(5)
        do {
            foreach ($key in $labels.Keys) {
                $element = $automation.FindFirst($scope, [Windows.Automation.PropertyCondition]::new($id, $key))
                if ($element -and !$element.Current.IsOffscreen -and $element.Current.Name -eq $labels[$key]) {
                    $found[$key] = $element.Current.Name
                }
            }
            if ($found.Count -eq $labels.Count) { break }
            Start-Sleep -Milliseconds 150
        } while ((Get-Date) -lt $deadline)
        if ($found.Count -ne $labels.Count) { throw 'Grade mode dialog was not visible.' }
    }
    if (Test-Path -LiteralPath (Join-Path $programDir 'credentials.json')) {
        throw 'Credentials unexpectedly created during first-run selection.'
    }

    $receipt = [ordered]@{
        RecordedAt = (Get-Date -Format o)
        BinarySHA256 = $ExpectedSHA256
        EmptyIsolatedDataAndAppData = $true
        ChildPathRestrictedToWindows = $true
        PackagedFrontendIdentical = $true
        PreferredPortAlreadyInUse = $preferredPortBusy
        ActualPort = $port
        GradeChoiceInitialized = $waitingForChoice
        FirstRunFields = $found
        FrontendAndWindowReady = $true
        ElapsedSeconds = [math]::Round(((Get-Date) - $boot).TotalSeconds, 3)
        MouseInput = $false
        HostWindowsRuntime = $true
    }
}
finally {
    $testProcesses = @(Find-TestProcesses)
    foreach ($process in $testProcesses) {
        if ($process.MainWindowHandle -ne [IntPtr]::Zero) { [void]$process.CloseMainWindow() }
    }
    $closeTimedOut = $false
    foreach ($process in $testProcesses) {
        if (!$process.WaitForExit(10000)) {
            Stop-Process -InputObject $process -ErrorAction SilentlyContinue
            $closeTimedOut = $true
        }
    }
    if ($closeTimedOut) { throw 'The isolated window had to be stopped after its normal close request timed out.' }
}
$receipt.IsolatedRunClosed = $true
$json = $receipt | ConvertTo-Json -Depth 5
if ($EvidencePath) { Set-Content -LiteralPath $EvidencePath -Value $json -Encoding utf8 }
$json
