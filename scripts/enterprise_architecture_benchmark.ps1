param(
    [Parameter(Mandatory)] [string]$ServiceImage,
    [Parameter(Mandatory)] [string]$StudioImage,
    [Parameter(Mandatory)] [string]$PeerImage,
    [Parameter(Mandatory)] [ValidatePattern('^[a-z][a-z0-9-]{0,30}$')] [string]$Label,
    [Parameter(Mandatory)] [ValidatePattern('^[a-z][a-z0-9_]{0,62}$')] [string]$SeedDatabase,
    [string]$Python = '.venv/Scripts/python.exe',
    [int[]]$ArrivalRates = @(20, 25, 30, 35),
    [int]$ClosedSeconds = 90,
    [int]$OpenSeconds = 60,
    [ValidateRange(1, 4)] [int]$ApiReplicas = 1,
    [ValidateRange(1, 4)] [int]$WorkerReplicas = 1,
    [string[]]$AdditionalOverride = @()
)

$env:SYNDRA_STUDIO_PORT = '17980'
$env:SYNDRA_ENTERPRISE_PROFILE = '0'
$env:SYNDRA_ARCHITECTURE_SERVICE = $ServiceImage
$env:SYNDRA_ARCHITECTURE_STUDIO = $StudioImage
$env:SYNDRA_ARCHITECTURE_PEER = $PeerImage
$compose = @('compose', '-p', 'syndra-enterprise-load', '--env-file', 'deploy/compose/.env',
    '-f', 'deploy/compose/compose.yaml', '-f', 'deploy/compose/mixed-load.override.yaml',
    '-f', 'deploy/compose/architecture-load.override.yaml')
foreach ($override in $AdditionalOverride) {
    $compose += @('-f', (Resolve-Path -LiteralPath $override).Path)
}
$loadOverrides = @('deploy/compose/architecture-load.override.yaml') + @($AdditionalOverride)
$env:SYNDRA_ENTERPRISE_LOAD_OVERRIDES = ConvertTo-Json -Compress -InputObject $loadOverrides
$compose += @('--profile', 'telemetry')
$directory = ".tmp/architecture-bench/$Label"
if (Test-Path -LiteralPath $directory) { throw "Output already exists at $directory" }
New-Item -ItemType Directory -Force -Path $directory | Out-Null
$status = "$directory/status.txt"
$runId = Get-Date -Format 'MMddHHmmssfff'
$held = $false
$exitStatus = 0

function Write-Status($message) {
    "$(Get-Date -Format o) $message" | Add-Content -LiteralPath $status
}
function Assert-Previous($condition, $message) {
    if (-not $condition) { throw $message }
}
function Wait-ForIngress {
    $deadline = (Get-Date).AddSeconds(30)
    do {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:17980/readyz' -TimeoutSec 3
            if ($response.StatusCode -eq 200) { return }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    } while ((Get-Date) -lt $deadline)
    throw 'The benchmark gateway did not become ready on loopback'
}
function Read-WalPosition($database) {
    $value = docker @compose exec -T db psql -U syndra_preview_admin -d $database -X -qAt -c 'SELECT pg_current_wal_insert_lsn();'
    Assert-Previous ($LASTEXITCODE -eq 0 -and $value -match '^[\dA-F]+/[\dA-F]+$') 'Cannot read PostgreSQL WAL position'
    return $value
}

$awakeSource = @'
using System.Runtime.InteropServices;
public static class ArchitectureBenchPower {
    [DllImport("kernel32.dll")]
    public static extern uint SetThreadExecutionState(uint flags);
}
'@
Add-Type -TypeDefinition $awakeSource
[void][ArchitectureBenchPower]::SetThreadExecutionState(2147483649)

try {
    $active = docker @compose ps --status running --quiet
    Assert-Previous ($LASTEXITCODE -eq 0 -and -not $active) 'The dedicated benchmark project must be idle'
    docker info --format '{{json .}}' | ConvertFrom-Json |
        Select-Object NCPU,MemTotal,OSType,ServerVersion | ConvertTo-Json | Set-Content "$directory/hardware.json"
    docker @compose up -d --no-build --wait db *> "$directory/database.log"
    Assert-Previous ($LASTEXITCODE -eq 0) 'Cannot start the disposable PostgreSQL fixture'
    $held = $true

    $trials = @(@{name='closed-1'; duration=$ClosedSeconds; rate=0})
    foreach ($rate in $ArrivalRates) {
        $trials += @{name="open-$rate"; duration=$OpenSeconds; rate=$rate}
    }
    $trials += @{name='closed-2'; duration=$ClosedSeconds; rate=0}
    $number = 0
    foreach ($trial in $trials) {
        $number += 1
        $case = "$directory/$($trial.name)"
        $database = "arch_${runId}_$number"
        Write-Status "provision $($trial.name) $database"
        docker @compose exec -T db createdb -U syndra_preview_admin -T $SeedDatabase $database *> "$case-clone.log"
        Assert-Previous ($LASTEXITCODE -eq 0) "Cannot create $database from $SeedDatabase"
        $env:SYNDRA_ENTERPRISE_LOAD_DATABASE = $database
        docker @compose up -d --no-build --wait --scale "api=$ApiReplicas" --scale "worker=$WorkerReplicas" db migrate api studio worker telemetry *> "$case-up.log"
        Assert-Previous ($LASTEXITCODE -eq 0) "Cannot start services for $($trial.name)"
        Wait-ForIngress
        docker @compose exec -T db psql -U syndra_preview_admin -d $database -X -v ON_ERROR_STOP=1 -c 'SELECT pg_stat_statements_reset();' *> "$case-stats-reset.log"
        Assert-Previous ($LASTEXITCODE -eq 0) 'Cannot reset statement diagnostics'
        $before = Read-WalPosition $database
        $driver = @('-m','scripts.enterprise_mixed_load','--clients','100','--seconds',"$($trial.duration)",
                    '--think-ms','250','--profile','mixed','--output',"$case.json")
        if ($trial.rate -gt 0) { $driver += @('--arrival-rate', "$($trial.rate)") }
        Write-Status "start $($trial.name)"
        & $Python @driver *> "$case-driver.log"
        Assert-Previous ($LASTEXITCODE -eq 0) "Workload failed for $($trial.name)"
        $after = Read-WalPosition $database
        $wal = docker @compose exec -T db psql -U syndra_preview_admin -d $database -X -qAt -c "SELECT pg_wal_lsn_diff('$after','$before');"
        Assert-Previous ($LASTEXITCODE -eq 0 -and $wal -match '^\d+$') 'Cannot calculate WAL growth'
        @{database=$database; seed_database=$SeedDatabase; wal_bytes=[long]$wal; api_replicas=$ApiReplicas; worker_replicas=$WorkerReplicas} |
            ConvertTo-Json | Set-Content "$case-wal.json"
        docker @compose exec -T db psql -U syndra_preview_admin -d $database -X --csv -v ON_ERROR_STOP=1 -c "SELECT calls,round(total_exec_time::numeric,2) AS total_ms, round(mean_exec_time::numeric,3) AS mean_ms,shared_blks_hit,shared_blks_read,query FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database()) AND userid=(SELECT oid FROM pg_roles WHERE rolname='syndra_enterprise_service') ORDER BY total_exec_time DESC LIMIT 24;" *> "$case-statements.csv"
        Assert-Previous ($LASTEXITCODE -eq 0) 'Cannot export statement diagnostics'
        Write-Status "complete $($trial.name)"
    }
    Write-Status 'campaign complete'
} catch {
    Write-Status $_.Exception.Message
    $exitStatus = 1
} finally {
    if ($held) { docker @compose stop studio api worker load-east load-west telemetry db *> "$directory/stop.log" }
    [void][ArchitectureBenchPower]::SetThreadExecutionState(2147483648)
}
$exitStatus | Set-Content -LiteralPath "$directory/exit.txt"
exit $exitStatus
