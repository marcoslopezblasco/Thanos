param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,

    [string]$InstanceName = "arbitroly-bot-se",
    [string]$Zone = "europe-north2-a",

    [switch]$SkipCreate,
    [switch]$IncludeEnv,
    [switch]$IncludeData,
    [switch]$KeepBotMode,
    [switch]$UseOpenSsh
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Resolve-Path (Join-Path $ScriptDir "..\..")

function Invoke-Checked {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $FilePath @Arguments
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($LASTEXITCODE -ne 0) {
        throw "$FilePath failed with exit code $LASTEXITCODE"
    }
}

function Get-DotEnvValue {
    param(
        [string]$Path,
        [string]$Name
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        return ""
    }
    $pattern = "^\s*" + [regex]::Escape($Name) + "=(.*)$"
    foreach ($line in Get-Content -LiteralPath $Path) {
        if ($line -match $pattern) {
            return $Matches[1].Trim().Trim('"').Trim("'")
        }
    }
    return ""
}

function Test-WindowsAbsolutePath {
    param([string]$Path)
    return $Path -match "^[A-Za-z]:[\\/]" -or $Path -match "^[\\/]{2}"
}

function Invoke-CheckedOutput {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $output = & $FilePath @Arguments
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($LASTEXITCODE -ne 0) {
        throw "$FilePath failed with exit code $LASTEXITCODE"
    }
    return ($output -join "`n")
}

function Get-OpenSshUser {
    $rawUser = $env:USERNAME
    if (-not $rawUser) {
        $rawUser = "arbitroly"
    }
    $user = ($rawUser -replace "[^A-Za-z0-9_-]", "_").ToLowerInvariant()
    if (-not $user) {
        return "arbitroly"
    }
    return $user
}

function Get-OpenSshTools {
    $ssh = Get-Command ssh.exe -ErrorAction SilentlyContinue
    $scp = Get-Command scp.exe -ErrorAction SilentlyContinue
    $keygen = Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue
    if (-not $ssh -or -not $scp -or -not $keygen) {
        throw "OpenSSH tools were not found. Install Windows OpenSSH Client or use Google Cloud Shell."
    }
    return @{
        Ssh = $ssh.Source
        Scp = $scp.Source
        Keygen = $keygen.Source
    }
}

function Get-OpenSshPaths {
    param([string]$RootPath)
    $sshDir = Join-Path ([System.IO.Path]::GetTempPath()) "arbitroly-gcloud-ssh"
    New-Item -ItemType Directory -Path $sshDir -Force | Out-Null
    return @{
        PrivateKey = Join-Path $sshDir "google_compute_engine"
        PublicKey = Join-Path $sshDir "google_compute_engine.pub"
        KnownHosts = Join-Path $sshDir "known_hosts"
    }
}

function Ensure-OpenSshKey {
    param(
        [hashtable]$Tools,
        [hashtable]$Paths,
        [string]$User
    )
    if (-not (Test-Path -LiteralPath $Paths.PrivateKey)) {
        Invoke-Checked $Tools.Keygen @(
            "-t", "ed25519",
            "-f", $Paths.PrivateKey,
            "-N", '""',
            "-C", "$User@arbitroly"
        )
    }
    if (-not (Test-Path -LiteralPath $Paths.PublicKey)) {
        throw "OpenSSH public key was not created at $($Paths.PublicKey)."
    }
}

function Get-InstanceDescription {
    param(
        [string]$Gcloud,
        [string]$InstanceName,
        [string]$Zone
    )
    $json = Invoke-CheckedOutput $Gcloud @(
        "compute", "instances", "describe", $InstanceName,
        "--zone=$Zone",
        "--format=json"
    )
    return $json | ConvertFrom-Json
}

function Get-InstanceExternalIp {
    param($Instance)
    $natIp = $Instance.networkInterfaces[0].accessConfigs[0].natIP
    if (-not $natIp) {
        throw "Instance does not have an external IP address."
    }
    return $natIp
}

function Add-OpenSshMetadata {
    param(
        [string]$Gcloud,
        [string]$InstanceName,
        [string]$Zone,
        [object]$Instance,
        [string]$User,
        [string]$PublicKeyPath
    )
    $publicKey = (Get-Content -LiteralPath $PublicKeyPath -Raw).Trim()
    $sshEntry = "${User}:$publicKey"

    $existing = ""
    foreach ($item in @($Instance.metadata.items)) {
        if ($item.key -eq "ssh-keys") {
            $existing = $item.value
            break
        }
    }

    $lines = @()
    if ($existing) {
        $lines = @($existing -split "\r?\n" | Where-Object { $_.Trim() })
    }

    $userKeyPattern = "^" + [regex]::Escape($User) + ":ssh-"
    $lines = @($lines | Where-Object { $_ -notmatch $userKeyPattern })
    $lines += $sshEntry

    $metadataFile = Join-Path ([System.IO.Path]::GetTempPath()) ("arbitroly-ssh-keys-" + [System.Guid]::NewGuid().ToString("N"))
    try {
        Set-Content -LiteralPath $metadataFile -Value ($lines -join "`n") -NoNewline -Encoding ascii
        Invoke-Checked $Gcloud @(
            "compute", "instances", "add-metadata", $InstanceName,
            "--zone=$Zone",
            "--metadata-from-file=ssh-keys=$metadataFile"
        )
    }
    finally {
        if (Test-Path -LiteralPath $metadataFile) {
            Remove-Item -LiteralPath $metadataFile -Force
        }
    }
}

function Get-OpenSshBaseArgs {
    param(
        [hashtable]$Paths,
        [int]$ConnectTimeoutSeconds = 20
    )
    if (-not (Test-Path -LiteralPath $Paths.KnownHosts)) {
        New-Item -ItemType File -Path $Paths.KnownHosts -Force | Out-Null
    }
    return @(
        "-i", $Paths.PrivateKey,
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=$($Paths.KnownHosts)",
        "-o", "ConnectTimeout=$ConnectTimeoutSeconds"
    )
}

function Wait-OpenSsh {
    param(
        [hashtable]$Tools,
        [hashtable]$Paths,
        [string]$User,
        [string]$RemoteHost
    )
    $baseArgs = Get-OpenSshBaseArgs -Paths $Paths -ConnectTimeoutSeconds 10
    for ($i = 1; $i -le 24; $i++) {
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            & $Tools.Ssh @baseArgs "$User@$RemoteHost" "true" *> $null
        }
        finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($LASTEXITCODE -eq 0) {
            $global:LASTEXITCODE = 0
            return
        }
        $global:LASTEXITCODE = 0
        Start-Sleep -Seconds 5
    }
    throw "SSH did not become ready for $User@$RemoteHost."
}

function Copy-WithOpenSsh {
    param(
        [hashtable]$Tools,
        [hashtable]$Paths,
        [string]$User,
        [string]$RemoteHost,
        [string]$Source,
        [string]$Destination
    )
    $baseArgs = Get-OpenSshBaseArgs -Paths $Paths
    Invoke-Checked $Tools.Scp ($baseArgs + @($Source, "${User}@${RemoteHost}:$Destination"))
}

function Invoke-WithOpenSsh {
    param(
        [hashtable]$Tools,
        [hashtable]$Paths,
        [string]$User,
        [string]$RemoteHost,
        [string]$Command
    )
    $baseArgs = Get-OpenSshBaseArgs -Paths $Paths
    Invoke-Checked $Tools.Ssh ($baseArgs + @("${User}@${RemoteHost}", $Command))
}

function Invoke-OpenSshDeploy {
    param(
        [string]$Gcloud,
        [string]$InstanceName,
        [string]$Zone,
        [string]$RootPath,
        [string]$Archive,
        [string]$RemoteCommand
    )
    $tools = Get-OpenSshTools
    $user = Get-OpenSshUser
    $paths = Get-OpenSshPaths -RootPath $RootPath
    Ensure-OpenSshKey -Tools $tools -Paths $paths -User $user

    $instance = Get-InstanceDescription -Gcloud $Gcloud -InstanceName $InstanceName -Zone $Zone
    $remoteHost = Get-InstanceExternalIp -Instance $instance
    Add-OpenSshMetadata -Gcloud $Gcloud -InstanceName $InstanceName -Zone $Zone -Instance $instance -User $user -PublicKeyPath $paths.PublicKey

    Write-Host "Waiting for SSH on $user@$remoteHost..."
    Wait-OpenSsh -Tools $tools -Paths $paths -User $user -RemoteHost $remoteHost
    Copy-WithOpenSsh -Tools $tools -Paths $paths -User $user -RemoteHost $remoteHost -Source $Archive -Destination "~/arbitroly-src.tar.gz"
    Invoke-WithOpenSsh -Tools $tools -Paths $paths -User $user -RemoteHost $remoteHost -Command $RemoteCommand
}

$GcloudCommand = Get-Command gcloud.cmd -ErrorAction SilentlyContinue
if (-not $GcloudCommand) {
    $GcloudCommand = Get-Command gcloud -ErrorAction SilentlyContinue
}
if (-not $GcloudCommand) {
    throw "gcloud CLI was not found. Install Google Cloud CLI from https://cloud.google.com/sdk/docs/install, then run: gcloud auth login"
}
$Gcloud = $GcloudCommand.Source

if (-not (Get-Command tar -ErrorAction SilentlyContinue)) {
    throw "tar was not found. Windows 10/11 normally includes it; install bsdtar or run from Cloud Shell."
}

$EnvPath = Join-Path $Root.Path ".env"
if ($IncludeEnv -and -not (Test-Path -LiteralPath $EnvPath)) {
    throw "-IncludeEnv was set, but $EnvPath does not exist."
}

$KalshiKeyRelativePath = ""
if ($IncludeEnv) {
    $kalshiKeyPath = Get-DotEnvValue -Path $EnvPath -Name "KALSHI_PRIVATE_KEY_PATH"
    if ($kalshiKeyPath) {
        if (Test-WindowsAbsolutePath $kalshiKeyPath) {
            throw "KALSHI_PRIVATE_KEY_PATH points to a Windows absolute path. Use a repo-relative path such as secrets/kalshi_private_key.pem, or place the key on the VM and set a Linux path like /etc/arbitroly/kalshi-private-key.pem."
        }
        elseif ($kalshiKeyPath.StartsWith("/") -or $kalshiKeyPath.StartsWith("\")) {
            $repoRelativeKalshiKey = $kalshiKeyPath.TrimStart("/", "\")
            $localKalshiKey = Join-Path $Root.Path $repoRelativeKalshiKey
            if (Test-Path -LiteralPath $localKalshiKey) {
                $KalshiKeyRelativePath = $repoRelativeKalshiKey
            }
            else {
                Write-Warning "KALSHI_PRIVATE_KEY_PATH is an absolute Linux path and no matching repo file was found; deploy.ps1 will not copy that key file. Confirm it exists on the VM before enabling live mode."
            }
        }
        else {
            $localKalshiKey = Join-Path $Root.Path $kalshiKeyPath
            if (-not (Test-Path -LiteralPath $localKalshiKey)) {
                throw "KALSHI_PRIVATE_KEY_PATH is set to '$kalshiKeyPath', but that file was not found under the repo root."
            }
            $KalshiKeyRelativePath = $kalshiKeyPath
        }
    }
}

if ($IncludeData) {
    $legacyDb = Join-Path $Root.Path "data\thanos.sqlite3"
    $defaultDb = Join-Path $Root.Path "data\arbitroly.sqlite3"
    if (-not (Test-Path -LiteralPath $legacyDb) -and -not (Test-Path -LiteralPath $defaultDb)) {
        throw "-IncludeData was set, but neither data\thanos.sqlite3 nor data\arbitroly.sqlite3 exists."
    }
}

$Stage = Join-Path ([System.IO.Path]::GetTempPath()) ("arbitroly-gcp-stage-" + [System.Guid]::NewGuid().ToString("N"))
$Archive = Join-Path ([System.IO.Path]::GetTempPath()) ("arbitroly-gcp-stage-" + [System.Guid]::NewGuid().ToString("N") + ".tar.gz")

New-Item -ItemType Directory -Path $Stage | Out-Null

try {
    Invoke-Checked $Gcloud @("config", "set", "project", $ProjectId)
    Invoke-Checked $Gcloud @("services", "enable", "compute.googleapis.com")

    if (-not $SkipCreate) {
        $exists = $true
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = "SilentlyContinue"
            & $Gcloud compute instances describe $InstanceName "--zone=$Zone" *> $null
            $describeExitCode = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($describeExitCode -ne 0) {
            $exists = $false
            $global:LASTEXITCODE = 0
        }

        if (-not $exists) {
            Invoke-Checked $Gcloud @(
                "compute", "instances", "create", $InstanceName,
                "--zone=$Zone",
                "--machine-type=e2-micro",
                "--image-family=debian-12",
                "--image-project=debian-cloud",
                "--boot-disk-size=30GB",
                "--boot-disk-type=pd-standard",
                "--provisioning-model=STANDARD",
                "--maintenance-policy=MIGRATE"
            )
        }
    }

    $excludeDirs = @(
        ".git",
        ".venv",
        ".agents",
        ".codex",
        ".gcloud-cli",
        ".gcloud-config",
        ".gcloud-ssh",
        ".gcloud-sdk-local",
        "node_modules",
        "dist",
        "__pycache__",
        ".pytest_cache",
        "secrets"
    )
    if (-not $IncludeData) {
        $excludeDirs += "data"
    }
    $excludeFiles = @("*.pyc", "*.pyo", "*.log", "*.bak", "*.tsbuildinfo")
    if (-not $IncludeEnv) {
        $excludeFiles += ".env"
    }

    $robocopyArgs = @($Root.Path, $Stage, "/MIR", "/XD") + $excludeDirs + @("/XF") + $excludeFiles
    & robocopy @robocopyArgs | Out-Host
    if ($LASTEXITCODE -gt 7) {
        throw "robocopy failed with exit code $LASTEXITCODE"
    }
    $global:LASTEXITCODE = 0

    if ($KalshiKeyRelativePath) {
        $sourceKey = Join-Path $Root.Path $KalshiKeyRelativePath
        $targetKey = Join-Path $Stage $KalshiKeyRelativePath
        New-Item -ItemType Directory -Path (Split-Path -Parent $targetKey) -Force | Out-Null
        Copy-Item -LiteralPath $sourceKey -Destination $targetKey -Force
    }

    Invoke-Checked tar @("-czf", $Archive, "-C", $Stage, ".")

    $safeMode = if ($KeepBotMode) { "0" } else { "1" }
    $stopBackendCommand = "if sudo systemctl is-active --quiet arbitroly-backend || sudo systemctl is-enabled --quiet arbitroly-backend; then sudo systemctl stop arbitroly-backend || true; fi"
    $normalizeShellScriptsCommand = "find ~/arbitroly-src -type f -name '*.sh' -exec sed -i 's/\r$//' {} +"
    $remoteCommand = "rm -rf ~/arbitroly-src && mkdir -p ~/arbitroly-src && tar -xzf ~/arbitroly-src.tar.gz -C ~/arbitroly-src && $normalizeShellScriptsCommand && $stopBackendCommand && sudo mkdir -p /opt/arbitroly && sudo cp -a ~/arbitroly-src/. /opt/arbitroly/ && sudo env SAFE_MODE_ON_PROVISION=$safeMode bash /opt/arbitroly/deploy/google-cloud/provision.sh"
    if ($UseOpenSsh) {
        Invoke-OpenSshDeploy -Gcloud $Gcloud -InstanceName $InstanceName -Zone $Zone -RootPath $Root.Path -Archive $Archive -RemoteCommand $remoteCommand
    }
    else {
        try {
            Invoke-Checked $Gcloud @("compute", "scp", $Archive, "${InstanceName}:~/arbitroly-src.tar.gz", "--zone=$Zone")
            Invoke-Checked $Gcloud @("compute", "ssh", $InstanceName, "--zone=$Zone", "--command=$remoteCommand")
        }
        catch {
            Write-Warning "gcloud compute ssh/scp failed; retrying with Windows OpenSSH. $($_.Exception.Message)"
            Invoke-OpenSshDeploy -Gcloud $Gcloud -InstanceName $InstanceName -Zone $Zone -RootPath $Root.Path -Archive $Archive -RemoteCommand $remoteCommand
        }
    }

    Write-Host ""
    Write-Host "Deployed. Open a local tunnel with:"
    Write-Host "gcloud compute ssh $InstanceName --zone=$Zone -- -L 8080:127.0.0.1:80"
    Write-Host "Then browse http://127.0.0.1:8080"
}
finally {
    if (Test-Path $Stage) {
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
    if (Test-Path $Archive) {
        Remove-Item -LiteralPath $Archive -Force
    }
}
