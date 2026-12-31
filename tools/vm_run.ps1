#requires -Version 7
<#
.SYNOPSIS
Runs prompts on competition questions on the Azure VM, then switches the VM off.
.DESCRIPTION
Starts the VM and the model link, runs tools/run_prompts.py there, copies the
results back and always deallocates the VM. If this PC loses power, nothing here
can switch the VM off: do it by hand.
Give names, addresses and folders as parameters or as a JSON object in
-SettingsFile, which must be outside git. -DryRun prints the steps and contacts nothing.
-ScoresOnly brings back summary.json alone and leaves answers and logs on the VM.
-Together runs all prompts at the same time, up to 12 runs, instead of one prompt after another.
-CheckOnly does every step, builds the images and stops before the agent starts, so it spends no attempt.
With the adapter, every session (-CheckOnly too) first asks the model one invented question, using the
entry's own request settings, and stops if there is no answer.
.EXAMPLE
pwsh tools/vm_run.ps1 -SettingsFile D:\private\vm.json -Prompts new.txt -Questions id1,id2 -OutDir D:\runs\1
#>
param(
    [string]$SettingsFile,
    [string]$AzureConfigDir,   # Azure profile folder; never the default one
    [string]$Subscription, [string]$ResourceGroup, [string]$VmName,
    [string]$SshTarget, [string]$SshKey,                     # user@address, and an optional key file
    [string]$KitDir, [string]$TasksDir, [string]$RemoteRoot, # full paths on the VM
    [string]$AdapterDir, [string]$Campaign = 'vm-run',       # copy of tools/copilot_adapter outside this repo
    [string]$EnvFile,                                        # google-cloud/<id> models only: MODEL_PROXY_* and JUDGE_*
    [string]$Model = 'claude-opus-5.5',
    [string[]]$Prompts, [string[]]$Questions, [string]$OutDir,
    [int]$Trials = 1, [int]$Attempts = 1, [double]$MaxHours = 12,
    [switch]$Together, [switch]$AllowHoldouts, [switch]$ScoresOnly, [switch]$CheckOnly, [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repo = Split-Path $PSScriptRoot
$port = 8765

function Get-FullPath([string]$path) { [IO.Path]::GetFullPath($path, $PWD.ProviderPath).TrimEnd('\', '/') }
function Assert-Outside([string]$path, [string]$name) {
    if (("$(Get-FullPath $path)\").StartsWith("$repo\", 'OrdinalIgnoreCase')) {
        throw "$name must be outside this repository"
    }
}
if ($SettingsFile) {
    Assert-Outside $SettingsFile '-SettingsFile'
    foreach ($item in (Get-Content -Raw $SettingsFile | ConvertFrom-Json).PSObject.Properties) {
        if (-not $MyInvocation.MyCommand.Parameters.ContainsKey($item.Name)) { throw "unknown setting $($item.Name)" }
        if (-not $PSBoundParameters.ContainsKey($item.Name)) { Set-Variable $item.Name $item.Value }
    }
}
$google = $Model.StartsWith('google-cloud/')
$needed = 'AzureConfigDir', 'ResourceGroup', 'VmName', 'SshTarget', 'KitDir', 'TasksDir', 'RemoteRoot', 'Prompts', 'Questions', 'OutDir'
foreach ($name in $needed + ($google ? 'EnvFile' : 'AdapterDir')) {
    if (-not (Get-Variable $name -ValueOnly)) { throw "-$name is required" }
}
foreach ($name in 'AzureConfigDir', 'OutDir', 'AdapterDir', 'EnvFile', 'SshKey') {
    if (Get-Variable $name -ValueOnly) { Set-Variable $name (Get-FullPath (Get-Variable $name -ValueOnly)) }
}
if ($AzureConfigDir -eq (Join-Path $HOME '.azure')) { throw '-AzureConfigDir is the default Azure profile, which must not be used' }
if (-not $DryRun -and -not (Test-Path $AzureConfigDir)) { throw '-AzureConfigDir does not exist' }
Assert-Outside $OutDir '-OutDir'
if (Test-Path $OutDir) { throw '-OutDir exists already' }
if (-not $google) { Assert-Outside $AdapterDir '-AdapterDir' }
# These go into commands on the VM, so only plain characters are allowed.
$KitDir, $TasksDir, $RemoteRoot | ForEach-Object { if ($_ -notmatch '^/[\w./-]+$') { throw 'VM folders must be plain full paths' } }
$leaves = @($Prompts | Split-Path -Leaf)
$Questions = @($Questions -split ',' | ForEach-Object Trim)
if (@($leaves + $Questions + $Model) -notmatch '^[\w./-]+$') { throw 'prompt names, question ids and the model may only use letters, digits, . _ / and -' }
if (@($leaves | Sort-Object -Unique).Count -ne $leaves.Count) { throw 'prompt file names must be different' }

$sshOptions = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4')
if ($SshKey) { $sshOptions += '-i', $SshKey, '-o', 'IdentitiesOnly=yes' }
$vm = @('--resource-group', $ResourceGroup, '--name', $VmName) + ($Subscription ? @('--subscription', $Subscription) : @())
$work = "$RemoteRoot/run-$(Get-Date -Format yyyyMMdd-HHmmss)"

# Steps run in this function's scope, so what they set for later is written as $script:name.
function Step([string]$text, [scriptblock]$action) {
    Write-Host "[$(Get-Date -Format HH:mm:ss)] $text"
    if (-not $DryRun) { & $action }
}
function Invoke-Azure { & az @args; if ($LASTEXITCODE) { throw "az $($args[0..1]) failed" } }
function Get-VmState { Invoke-Azure vm show --show-details @vm --query powerState --output tsv }
function Invoke-Vm([string]$script, [switch]$AllowFailure) {
    $code = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(("set -euo pipefail`n$script`n" -replace "`r")))
    & ssh -n @sshOptions $SshTarget "echo $code | base64 -d | bash -l"
    if ($LASTEXITCODE -and -not $AllowFailure) { throw 'a command on the VM failed' }
}
# scp reads "C:" as a host name, so local files are always named from their own folder.
function Copy-Vm([string]$folder, [string]$from, [string]$to) {
    Push-Location $folder
    try { & scp -q -r @sshOptions $from $to; if ($LASTEXITCODE) { throw "copying $from failed" } } finally { Pop-Location }
}
# The VM's side of a dropped tunnel can hold the port for hours, so its process id is kept and ended first.
function Open-Tunnel {
    Invoke-Vm "if [ -f $work/tunnel.pid ]; then kill `$(cat $work/tunnel.pid) 2>/dev/null || true; rm $work/tunnel.pid; sleep 1; fi"
    $command = 'echo $PPID > ' + "$work/tunnel.pid; exec sleep infinity"
    $quoted = $sshOptions | ForEach-Object { $_ -match '\s' ? "`"$_`"" : $_ }
    $script:tunnel = Start-Process ssh -NoNewWindow -PassThru -ArgumentList (@('-n') + $quoted +
        @('-o', 'ExitOnForwardFailure=yes', '-R', "127.0.0.1:${port}:127.0.0.1:$port", $SshTarget, $command))
}

$forwarder = @'
import asyncio, sys
async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.write_eof()
    except (OSError, RuntimeError):
        writer.close()
async def link(reader, writer):
    try:
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", int(sys.argv[2]))
    except OSError:
        return writer.close()
    await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
    up_writer.close()
    writer.close()
async def main():
    await (await asyncio.start_server(link, sys.argv[1], int(sys.argv[2]))).serve_forever()
asyncio.run(main())
'@
$openLink = @"
cat > $work/forward.py <<'EOF'
$forwarder
EOF
bridge=`$(docker network inspect bridge --format '{{range .IPAM.Config}}{{.Gateway}} {{end}}' | cut -d' ' -f1)
setsid nohup python3 $work/forward.py `$bridge $port > $work/forward.log 2>&1 < /dev/null &
echo `$! > $work/forward.pid
cat > $work/probe.py <<'EOF'
import sys, time, urllib.error, urllib.request
for _ in range(15):
    try:
        urllib.request.urlopen("http://host.docker.internal:$port/v1/models", timeout=10)
    except urllib.error.HTTPError as error:
        sys.exit(error.code != 401)
    except OSError:
        time.sleep(2)
sys.exit("a container cannot reach the adapter")
EOF
docker run --rm -i --add-host host.docker.internal:host-gateway python:3.12-slim python3 - < $work/probe.py
"@
# The entry's own request, so a setting that the adapter or the model refuses is found before a run is spent.
$askModel = @"
cat > $work/ask.py <<'EOF'
import json, os, sys, urllib.error, urllib.request
sys.path.insert(0, "/repo")
from harness.model_rules import build_request
tool = {"type": "function", "function": {"name": "add", "description": "Adds two numbers", "parameters": {
    "type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]}}}
body = build_request("$($Model -replace '^openai-compatible/')", [
    {"role": "system", "content": "You are a calculator."}, {"role": "user", "content": "Add 2 and 3."}], [tool], effort="high")
request = urllib.request.Request("http://host.docker.internal:$port/v1/chat/completions", json.dumps(body).encode(), {
    "Content-Type": "application/json", "Authorization": "Bearer " + os.environ["MODEL_API_KEY"].strip("'\"")})
try:
    json.load(urllib.request.urlopen(request, timeout=300))["choices"][0]
except urllib.error.HTTPError as error:
    sys.exit(f"the model link refused a test question: {error.read().decode()[:400]}")
print("check: the model answered a test question, reply limit", body["max_completion_tokens"])
EOF
docker run --rm -i --add-host host.docker.internal:host-gateway --env-file $work/key.env -v $work/repo:/repo:ro python:3.12-slim python3 - < $work/ask.py
"@
$runner = "python3 $work/repo/tools/run_prompts.py $(($leaves | ForEach-Object { "$work/input/$_" }) -join ' ')" +
    " --kit $KitDir --questions $($Questions -join ',') --tasks-dir $TasksDir --model $Model --env-file $work/key.env" +
    " --trials $Trials --attempts $Attempts --out $work/out" +
    ($google ? '' : " --model-base-url http://localhost:$port/v1") + ($AllowHoldouts ? ' --allow-holdouts' : '') + ($Together ? ' --together' : '') +
    ($CheckOnly ? ' --check' : '')

$adapter = $tunnel = $null
$vmTouched = $keySent = $finished = $false
$runCode = 0
$problems = [Collections.Generic.List[string]]::new()
function Add-Problem([string]$text) { $problems.Add($text); Write-Host "FAILED: $text" -ForegroundColor Red }
$oldProfile = $env:AZURE_CONFIG_DIR
try {
    $env:AZURE_CONFIG_DIR = $AzureConfigDir
    Step "Pack the committed entry and $($leaves.Count) prompt(s) into $OutDir\input" {
        $stage = (New-Item -ItemType Directory (Join-Path $OutDir 'input')).FullName
        Copy-Item $Prompts $stage
        & git -C $repo bundle create --quiet (Join-Path $stage 'entry.bundle') HEAD
        if ($LASTEXITCODE) { throw 'packing the entry failed' }
    }
    Step "Azure profile $AzureConfigDir`: start VM $VmName in $ResourceGroup (refused if it is already on)" {
        if ((Get-VmState) -notin 'VM deallocated', 'VM stopped') { throw 'the VM is already on: another run may be using it' }
        $script:vmTouched = $true
        Invoke-Azure vm start @vm --output none
    }
    Step "Wait for SSH on $SshTarget, then check Docker, the kit commit and the question folder; make $work" {
        for ($try = 1; $true; $try++) {
            & ssh -n @sshOptions $SshTarget true
            if (-not $LASTEXITCODE) { break }
            if ($try -ge 20) { throw 'SSH did not answer' }
            Start-Sleep 10
        }
        Invoke-Vm @"
for i in `$(seq 30); do docker info > /dev/null 2>&1 && break; sleep 2; done
docker info > /dev/null
command -v uv > /dev/null || { echo 'uv is not installed' >&2; exit 1; }
for q in $($Questions -join ' '); do test -d $TasksDir/`$q || { echo "no question folder `$q" >&2; exit 1; }; done
if [ ! -e $KitDir ]; then git clone --quiet https://github.com/google-research/ple $KitDir; git -C $KitDir checkout --quiet 40357c9; fi
case `$(git -C $KitDir rev-parse HEAD) in 40357c9*) ;; *) echo 'the kit is not at 40357c9' >&2; exit 1 ;; esac
test -z "`$(git -C $KitDir status --porcelain --untracked-files=no)" || { echo 'the kit has local changes' >&2; exit 1; }
# Docker keeps file modes, and the containers do not run as the owner of these files.
chmod -R go+rX $KitDir $($Questions.ForEach({ "$TasksDir/$_" }) -join ' ')
mkdir -p $RemoteRoot
mkdir -m 700 $work
"@
    }
    if (-not $google) {
        Step "Start the model adapter in $AdapterDir on 127.0.0.1:$port with a new key (campaign $Campaign)" {
            $info = [Diagnostics.ProcessStartInfo]::new('node')
            $info.WorkingDirectory = $AdapterDir
            $info.RedirectStandardInput = $info.RedirectStandardOutput = $true
            # Windows cannot send it a stop signal, so closing its input is the signal to clean up and stop.
            $onClose = "data:text/javascript,process.stdin.on('end',()=>process.emit('SIGTERM')).resume()"
            '--import', $onClose, 'server.mjs', '--campaign', $Campaign, '--model', ($Model -replace '^openai-compatible/'), '--port', "$port" |
                ForEach-Object { $info.ArgumentList.Add($_) }
            $script:adapter = [Diagnostics.Process]::Start($info)
            $script:EnvFile = $null
            do {
                $line = $adapter.StandardOutput.ReadLineAsync()
                if (-not $line.Wait(120000) -or $null -eq $line.Result) { throw 'the adapter did not start' }
                if ($line.Result -match '^Local key file: (.+)$') { $script:EnvFile = $Matches[1] }
            } until ($line.Result -match '^Credits used')
            if (-not $EnvFile) { throw 'the adapter named no key file' }
            $null = $adapter.StandardOutput.ReadToEndAsync() # keep its output pipe from filling up
        }
    }
    Step "Copy the key file to $work/key.env" {
        $script:keySent = $true
        Copy-Vm (Split-Path $EnvFile) (Split-Path $EnvFile -Leaf) "${SshTarget}:$work/key.env"
        # The adapter serves one model, and the kit's default judge has another name.
        $judge = $google ? '' : "echo 'JUDGE_MODEL=$($Model -replace '^openai-compatible/')' >> $work/key.env"
        Invoke-Vm "chmod 600 $work/key.env`n$judge"
    }
    if (-not $google) {
        Step "Open the link: container -> Docker bridge address:$port -> VM 127.0.0.1:$port -> SSH -> this PC; test it from a container" {
            Open-Tunnel
            Invoke-Vm $openLink
        }
    }
    Step "Copy the entry and prompts to $work" {
        Copy-Vm $OutDir input "${SshTarget}:$work/"
        Invoke-Vm "cd $work; git clone --quiet -c advice.detachedHead=false input/entry.bundle repo"
    }
    if (-not $google) {
        Step 'Ask the model one invented question from a container, with the entry''s own request settings' { Invoke-Vm $askModel }
    }
    Step "Start detached on the VM: $runner" {
        Invoke-Vm @"
cd $work
cat > run.sh <<'EOF'
$runner
echo `$? > exit.tmp; mv exit.tmp exit.code
EOF
setsid nohup bash -l run.sh > run.log 2>&1 < /dev/null &
echo `$! > run.pid
"@
    }
    Step "Wait up to $MaxHours hours, reopening the link when it drops" {
        $deadline = (Get-Date).AddHours($MaxHours)
        while (-not $finished -and (Get-Date) -lt $deadline) {
            Start-Sleep 30
            if ($tunnel -and $tunnel.HasExited) {
                Write-Host 'the link dropped; opening it again'
                try { Open-Tunnel } catch { Write-Host "not yet: $_"; continue }
            }
            $state = Invoke-Vm "cd $work; kill -0 `$(cat run.pid) 2>/dev/null && echo running || cat exit.code 2>/dev/null || echo dead" -AllowFailure | Select-Object -Last 1
            if ($LASTEXITCODE -or $state -eq 'running') { continue }
            $script:finished = $true
            $script:runCode = $state -match '^\d+$' ? [int]$state : 1
        }
    }
    if ($CheckOnly) {
        # Only our own lines and error type names: the rest of the log can hold text from the question.
        Step 'Show what the check found, and the free disk' {
            Invoke-Vm "grep -E '^check:|^run_prompts.py: error:' $work/run.log || true; grep -oE '^[A-Za-z_.]+(Error|Exception|Expired)' $work/run.log | sort -u || true; df -h --output=avail,pcent /"
        }
    }
    Step ($ScoresOnly ? "Copy only summary.json to $OutDir; everything else stays on the VM in $work" : "Copy the results to $OutDir\results.tgz and unpack them") {
        if ($ScoresOnly) {
            if (-not $finished) { throw "the run was not finished after $MaxHours hours; what there is stays on the VM in $work" }
            Copy-Vm $OutDir "${SshTarget}:$work/out/summary.json" .
            Get-Content -Raw (Join-Path $OutDir 'summary.json') | Write-Host
            return
        }
        Invoke-Vm "cd $work; tail -n 25 run.log; mkdir -p out; tar czf results.tgz out run.log || test `$? -eq 1 # 1: a file changed while being read"
        Copy-Vm $OutDir "${SshTarget}:$work/results.tgz" .
        Push-Location $OutDir
        try { & tar -xzf results.tgz; if ($LASTEXITCODE) { Write-Warning 'some files could not be unpacked; results.tgz holds them all' } } finally { Pop-Location }
        if (-not $finished) { throw "the run was not finished after $MaxHours hours; the partial results are in $OutDir" }
    }
} catch {
    Add-Problem "$_"
} finally {
    function Clean([string]$text, [scriptblock]$action) {
        try { Step $text $action } catch { Add-Problem "${text}: $_" }
    }
    if ($keySent -or $DryRun) {
        Clean "Delete the key file on the VM and stop the forwarder" {
            Invoke-Vm "rm -f $work/key.env; test ! -e $work/key.env; if [ -f $work/forward.pid ]; then kill `$(cat $work/forward.pid) || true; fi"
        }
    }
    if ($tunnel -or ($DryRun -and -not $google)) {
        Clean 'Close the SSH link' { if (-not $tunnel.HasExited) { Stop-Process -Id $tunnel.Id } }
    }
    if ($adapter -or ($DryRun -and -not $google)) {
        Clean 'Stop the adapter, which deletes its own key file' {
            $adapter.StandardInput.Close()
            if (-not $adapter.WaitForExit(60000)) { $adapter.Kill($true); throw 'it had to be killed; see its README about the lock file' }
        }
    }
    if ($vmTouched -or $DryRun) {
        Clean "Deallocate VM $VmName and confirm it with Azure" {
            for ($try = 1; $true; $try++) {
                try { Invoke-Azure vm deallocate @vm --output none; $state = Get-VmState } catch { $state = "unknown ($_)" }
                if ($state -eq 'VM deallocated') { Write-Host 'Azure says: VM deallocated'; break }
                if ($try -ge 5) { throw "NOT CONFIRMED, Azure says '$state'. THE VM MAY STILL BE COSTING MONEY: deallocate it by hand now" }
                Start-Sleep 20
            }
        }
    }
    $env:AZURE_CONFIG_DIR = $oldProfile
}
if ($problems) { exit 2 }
Write-Host ($DryRun ? 'Dry run: nothing was contacted.' : "Done. Results: $OutDir (run exit code $runCode; 1 means $($CheckOnly ? 'not ready' : 'something was not measured'))")
exit $runCode
