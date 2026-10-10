[CmdletBinding()]
param(
    [switch]$BuildImages,
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')]
    [string]$ImageTag,
    [string]$Kubeconfig = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'config.zhangbozhe')
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$chart = Join-Path $PSScriptRoot 'jira-agent'
$valuesFile = Join-Path $chart 'values-historical-existing-model.yaml'
$botRepository = 'reg.sailyond.com/base/jira-agent'
$searchRepository = 'reg.sailyond.com/web/jira-agent/historical-search'

function Invoke-Checked([string]$Command, [string[]]$Arguments) {
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Command failed (exit $LASTEXITCODE). Deployment stopped." }
}

function Read-LiveSecret([string]$Name) {
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([string]$liveSecret.$Name))
}

function Wait-SearchReady {
    Write-Host 'Waiting for initial indexing (no time limit). Ctrl+C stops waiting, not the service.'
    while ($true) {
        $deploymentJson = Invoke-Checked 'kubectl' ($kubeArgs + @('get', 'deployment', 'jira-agent-historical-search', '-o', 'json'))
        $deployment = $deploymentJson | ConvertFrom-Json
        if ($deployment.status.observedGeneration -ge $deployment.metadata.generation -and
            $deployment.status.updatedReplicas -ge $deployment.spec.replicas -and
            $deployment.status.availableReplicas -ge $deployment.spec.replicas) { return }
        Start-Sleep -Seconds 5
    }
}

Get-Command kubectl, helm -ErrorAction Stop | Out-Null
if (-not (Test-Path -LiteralPath $Kubeconfig -PathType Leaf)) { throw 'Kubeconfig file not found.' }
if (-not $ImageTag) {
    if (-not $BuildImages) { throw 'Supply -ImageTag for published images, or use -BuildImages.' }
    $ImageTag = 'historical-search-' + (Get-Date -Format 'yyyyMMddHHmmss')
}
$kubeArgs = @('--kubeconfig', $Kubeconfig, '-n', 'jira-agent')
Invoke-Checked 'kubectl' ($kubeArgs + @('get', 'deployment', 'jira-agent-feishu-worker'))
$previousOutputEncoding = $OutputEncoding
Push-Location $repoRoot
try {
    if ($BuildImages) {
        Get-Command git, docker -ErrorAction Stop | Out-Null
        $engineOs = & docker info --format '{{.OSType}}'
        if ($LASTEXITCODE -ne 0 -or $engineOs -ne 'linux') {
            throw 'Docker Linux engine is not ready. Start Docker Desktop, wait for the engine, then rerun this command.'
        }
        Invoke-Checked 'git' @('lfs', 'pull', 'origin', '--include=jira_agent_revised/models/qwen-encoder/**')
        $weights = Get-Item 'jira_agent_revised/models/qwen-encoder/model.safetensors'
        if ($weights.Length -lt 100000000) { throw 'Full embedding weights were not downloaded.' }
        Invoke-Checked 'docker' @('login', 'reg.sailyond.com')
        Invoke-Checked 'docker' @('build', '-t', "${botRepository}:$ImageTag", '.')
        Invoke-Checked 'docker' @('push', "${botRepository}:$ImageTag")
        Invoke-Checked 'docker' @('build', '-t', "${searchRepository}:$ImageTag", 'jira_agent_revised')
        Invoke-Checked 'docker' @('push', "${searchRepository}:$ImageTag")
    }
    $secretJson = Invoke-Checked 'kubectl' ($kubeArgs + @('get', 'secret', 'jira-agent-secret', '-o', 'json'))
    $liveSecret = ($secretJson | ConvertFrom-Json).data
    $modelKey = Read-LiveSecret 'LLM_API_KEY'
    if ([string]::IsNullOrWhiteSpace($modelKey)) { throw 'Existing LLM_API_KEY is empty.' }
    $searchKey = Read-LiveSecret 'HISTORICAL_SEARCH_API_KEY'
    if ([string]::IsNullOrWhiteSpace($searchKey)) {
        $randomBytes = New-Object byte[] 32
        $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $generator.GetBytes($randomBytes) } finally { $generator.Dispose() }
        $searchKey = [Convert]::ToBase64String($randomBytes)
    }
    if ($searchKey.Length -lt 16) { throw 'Historical search key must contain at least 16 characters.' }
    $privateValues = @{
        agent = @{ llmApiKey = $modelKey; historicalSearchApiKey = $searchKey }
        nextcloud = @{
            username = Read-LiveSecret 'NEXTCLOUD_USERNAME'
            appPassword = Read-LiveSecret 'NEXTCLOUD_APP_PASSWORD'
        }
    }
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $privateValues | ConvertTo-Json -Depth 5 -Compress |
        helm upgrade jira-agent $chart @kubeArgs --reset-then-reuse-values `
            -f $valuesFile -f - `
            --set-string "image.repository=$botRepository" --set-string "image.tag=$ImageTag" `
            --set-string "historicalSearch.image.repository=$searchRepository" `
            --set-string "historicalSearch.image.tag=$ImageTag"
    if ($LASTEXITCODE -ne 0) { throw 'Helm upgrade failed. Check historical-search Pod logs.' }
    Wait-SearchReady
    Invoke-Checked 'kubectl' ($kubeArgs + @('rollout', 'restart', 'deployment/jira-agent-feishu-worker'))
    Invoke-Checked 'kubectl' ($kubeArgs + @('rollout', 'status', 'deployment/jira-agent-feishu-worker', '--timeout=300s'))
    Invoke-Checked 'kubectl' ($kubeArgs + @('get', 'pods,pvc,svc'))
    Write-Host "Deployment ready. Image tag: $ImageTag"
} finally {
    $OutputEncoding = $previousOutputEncoding
    Pop-Location
}
