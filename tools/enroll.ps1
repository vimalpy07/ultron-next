# Records which Ollama program and which models ULTRON NEXT may use on this computer.
# Run it once after installing Ollama, and again after Ollama or a model is updated.
# It approves what is installed now. It does not prove who published it.
param(
    [string[]]$Models = @('qwen3.5:9b', 'qwen3.5:4b'),
    [switch]$Replace,
    [switch]$Yes
)
$ErrorActionPreference = 'Stop'

$listener = @(Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue)
if ($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1') {
    throw 'Start Ollama first. It must listen on 127.0.0.1:11434 only.'
}
$daemon = Get-Process -Id $listener[0].OwningProcess
if ($daemon.ProcessName -ne 'ollama' -or !$daemon.Path) { throw 'Port 11434 does not belong to Ollama.' }

$status = Invoke-RestMethod 'http://127.0.0.1:11434/api/status' -TimeoutSec 5
if ($status.cloud.disabled -ne $true) { throw 'Turn off Ollama cloud first. See docs/INSTALL.md.' }

$installed = @((Invoke-RestMethod 'http://127.0.0.1:11434/api/tags' -TimeoutSec 5).models)
$approved = @(foreach ($name in $Models) {
    $match = @($installed | Where-Object { $_.name -eq $name })
    if ($match.Count -ne 1) { throw "Model $name is not installed. Run: ollama pull $name" }
    if ($match[0].remote_host -or $match[0].remote_model) { throw "Model $name does not run on this computer." }
    [ordered]@{ name = $name; digest = $match[0].digest }
})
$hash = (Get-FileHash -LiteralPath $daemon.Path -Algorithm SHA256).Hash.ToLowerInvariant()

$directory = Join-Path $env:LOCALAPPDATA 'ULTRON_NEXT\private'
$file = Join-Path $directory 'inference-trust.local.json'
if ((Test-Path -LiteralPath $file) -and !$Replace) { throw 'Already set up. Add -Replace to approve the current versions instead.' }

Write-Host "Ollama: $($daemon.Path)`n        $hash"
$approved | ForEach-Object { Write-Host "Model:  $($_.name)`n        $($_.digest)" }
if (!$Yes -and (Read-Host 'Approve these for ULTRON NEXT? (y/n)') -ne 'y') { Write-Host 'Nothing changed.'; return }

# Only this Windows account and the system may read or change the approval.
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User
$system = New-Object Security.Principal.SecurityIdentifier 'S-1-5-18'
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetOwner($me)
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in @($me, $system)) {
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
        $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
}
[IO.Directory]::SetAccessControl($directory, $acl)

$json = [ordered]@{ version = 1; executable_sha256 = $hash; models = @($approved) } | ConvertTo-Json -Depth 4
if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
[IO.File]::WriteAllText($file, $json, (New-Object Text.UTF8Encoding $false))
$fileAcl = [IO.File]::GetAccessControl($file)
$fileAcl.SetOwner($me)
[IO.File]::SetAccessControl($file, $fileAcl)
Write-Host 'Done. ULTRON NEXT can now use these models.'
