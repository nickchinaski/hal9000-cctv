# Daily backup of the CCTV (Raspberry Pi) to a Windows PC: enrolled faces, family photos, diary.
# Meant for Task Scheduler (daily task with "Run task as soon as possible after a scheduled start is missed"):
#   powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File backup-cctv.ps1 -Pi cctv@192.168.1.100
# Keeps the latest -Keep backups in the -Dest folder (default: .\backup next to this script).
param(
    [string]$Pi = 'cctv@cctv.local',                                   # user@address of the Raspberry Pi
    [string]$Key = (Join-Path $env:USERPROFILE '.ssh\id_ed25519_cctv'), # SSH key
    [string]$Dest = (Join-Path $PSScriptRoot 'backup'),
    [int]$Keep = 30
)
$ErrorActionPreference = 'Stop'
$log = Join-Path $Dest 'backup.log'
New-Item -ItemType Directory -Force $Dest | Out-Null
$name = "cctv-volti-$(Get-Date -Format 'yyyyMMdd').tar.gz"
try {
    # tar on the Pi + scp: in PowerShell 5.1 the '>' redirect would corrupt a binary stream
    & ssh.exe -i $Key -o BatchMode=yes -o ConnectTimeout=20 $Pi "cd ~/cctv-ai && tar czf /tmp/$name faces_db.pkl known_faces diary 2>/dev/null; ls -l /tmp/$name" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "ssh: exit code $LASTEXITCODE" }
    & scp.exe -q -i $Key -o BatchMode=yes -o ConnectTimeout=20 "${Pi}:/tmp/$name" (Join-Path $Dest $name)
    if ($LASTEXITCODE -ne 0) { throw "scp: exit code $LASTEXITCODE" }
    & ssh.exe -i $Key -o BatchMode=yes $Pi "rm -f /tmp/$name" | Out-Null
    $size = [math]::Round((Get-Item (Join-Path $Dest $name)).Length / 1KB)
    Get-ChildItem $Dest -Filter 'cctv-volti-*.tar.gz' | Sort-Object Name -Descending | Select-Object -Skip $Keep | Remove-Item -Force
    Add-Content -Path $log -Encoding utf8 -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm') OK $name ($size KB)"
} catch {
    Add-Content -Path $log -Encoding utf8 -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm') ERROR $($_.Exception.Message)"
    exit 1
}
