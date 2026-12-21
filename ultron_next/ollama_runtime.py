"""Collect Windows listener and enrollment evidence without contacting a model."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
import subprocess

from .inference_privacy import RuntimeId, TRUST_FILENAME, TrustRecord, parse_trust, strict_json


# The command is fixed. Enrollment contents are read separately, never executed.
_INSPECT = r"""
$ErrorActionPreference = 'Stop'
function Get-Sha256([string]$path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($path)
        try { [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
        finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}
$listener = @(Get-NetTCPConnection -LocalPort 11434 -State Listen)
if ($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1') { throw 'listener' }
$daemon = Get-Process -Id $listener[0].OwningProcess
if ($daemon.ProcessName -ne 'ollama' -or !$daemon.Path) { throw 'process' }
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$processInfo = Get-CimInstance Win32_Process -Filter ("ProcessId = " + $daemon.Id)
if ((Invoke-CimMethod -InputObject $processInfo -MethodName GetOwnerSid).Sid -ne $owner) { throw 'owner' }

$dir = Join-Path $env:LOCALAPPDATA 'ULTRON_NEXT\private'
$file = Join-Path $dir 'inference-trust.local.json'
foreach ($path in @($dir, $file)) {
    $item = Get-Item -LiteralPath $path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'link' }
    if ($item.PSIsContainer) { $acl = [IO.Directory]::GetAccessControl($path) }
    else { $acl = [IO.File]::GetAccessControl($path) }
    $rules = @($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $owner -or
        $rules.Count -ne 2 -or ($path -eq $dir -and !$acl.AreAccessRulesProtected)) { throw 'acl' }
    foreach ($sid in @($owner,'S-1-5-18')) {
        $matches = @($rules | Where-Object {
            $_.IdentityReference.Value -eq $sid -and $_.AccessControlType -eq 'Allow' -and
            $_.FileSystemRights -eq 'FullControl'
        })
        if ($matches.Count -ne 1) { throw 'acl' }
    }
}
[pscustomobject]@{
    pid=$daemon.Id
    started=$daemon.StartTime.ToFileTimeUtc()
    hash=(Get-Sha256 $daemon.Path)
    trustHash=(Get-Sha256 $file)
} | ConvertTo-Json -Compress
"""


@dataclass(frozen=True)
class Enrollment:
    runtime: RuntimeId
    trust: TrustRecord
    trust_digest: str
    model_root: Path


def _plain(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Unexpected enrollment path")
    return info


def inspect_enrollment():
    if os.name != "nt":
        raise ValueError("Windows Ollama enrollment is required")
    local = Path(os.environ["LOCALAPPDATA"])
    trust = local / "ULTRON_NEXT" / "private" / TRUST_FILENAME
    if not local.is_absolute() or trust.resolve(strict=True) != trust:
        raise ValueError("Unexpected enrollment path")
    for path in (trust.parent.parent, trust.parent, trust):
        _plain(path)
    with trust.open("rb") as source:
        raw = source.read(16_385)
    if len(raw) > 16_384:
        raise ValueError("Invalid enrollment")
    record = parse_trust(raw)
    digest = hashlib.sha256(raw).hexdigest()
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _INSPECT],
        capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise ValueError("Runtime or enrollment unavailable")
    probe = strict_json(result.stdout.strip())
    if probe["trustHash"] != digest or probe["hash"] != record.executable_sha256:
        raise ValueError("Enrollment changed")
    root = Path.home() / ".ollama" / "models"
    if root.resolve(strict=True) != root:
        raise ValueError("Unexpected Ollama model store")
    return Enrollment(RuntimeId(probe["pid"], probe["started"] * 100, probe["hash"]),
                      record, digest, root)
