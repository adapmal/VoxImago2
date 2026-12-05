<#
.SYNOPSIS
    Atualização segura do VoxImago em outras máquinas (transição de arquivos
    mutáveis retirados do Git: vocab_cache.csv, diários e backup CSV).
.DESCRIPTION
    1. Exige o aplicativo VoxImago fechado (verifica trava de instância e
       processos ativos vinculados a este diretório).
    2. Faz backup verificado (tamanho + SHA-256) por máquina em
       data\git_migration_backups\<PC>_<timestamp>\.
    3. Executa git checkout apenas dos arquivos rastreados em transição e roda
       git pull; em CASO DE FALHA (ou se a transição ainda não tiver chegado no
       branch remoto), RESTAURA automaticamente todos os arquivos locais
       preservados (incluindo diários e vocabulário) com verificação SHA-256,
       nunca deixando um diário vazio/errado ativo.
    4. Após transição confirmada (arquivos destravados do Git), restaura os
       diários e backup próprios desta máquina e migra config\vocab_cache.csv
       para data\vocab_cache.csv sem sobrescrever um cache novo já existente.
#>
param(
    [string]$RepoRoot = ''
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
Set-Location -LiteralPath $RepoRoot

function Assert-VoxImagoClosed {
    param([string]$RootPath)

    # 1) Verificar trava de instância (se existir e estiver bloqueada por outro processo)
    $lockPath = Join-Path $RootPath 'data\voximago-instance.lock'
    if (Test-Path -LiteralPath $lockPath) {
        try {
            $fs = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
            $fs.Close()
        } catch {
            throw "O VoxImago parece estar aberto (arquivo de trava em uso: $lockPath). Feche o aplicativo completamente antes de atualizar."
        }
    }

    # 2) Verificar processos Python/VoxImago cuja linha de comando aponta para este repositório
    $normRoot = $RootPath.ToLowerInvariant().TrimEnd('\')
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%' OR Name LIKE 'VoxImago%'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            if ($p.ProcessId -eq $PID) { continue }
            $cmd = [string]($p.CommandLine)
            if ([string]::IsNullOrWhiteSpace($cmd)) { continue }
            $cmdLow = $cmd.ToLowerInvariant()
            if ($cmdLow.Contains($normRoot) -and ($cmdLow.Contains('app.py') -or $cmdLow.Contains('voximago'))) {
                throw ("VoxImago em execução detectado (PID={0}): {1}. Feche o aplicativo antes de rodar a atualização." -f $p.ProcessId, $cmd)
            }
        }
    } catch {
        if ($_.Exception.Message -like '*VoxImago em execução detectado*') {
            throw
        }
    }
}

function Copy-VerifiedFile {
    param([string]$Source, [string]$Destination)
    $parent = Split-Path -Parent $Destination
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    Copy-Item -LiteralPath $Source -Destination $Destination -Force
    $srcHash = (Get-FileHash -LiteralPath $Source -Algorithm SHA256).Hash
    $dstHash = (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash
    if ($srcHash -ne $dstHash) {
        throw "Verificação SHA-256 falhou ao copiar $Source -> $Destination"
    }
    return $srcHash
}

function Test-GitTracked {
    param([string]$RelPath)
    $gitRel = $RelPath.Replace('\', '/')
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $null = & git ls-files --error-unmatch -- $gitRel 2>$null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Restore-AllPreserved {
    param([hashtable]$PreservedMap, [string]$BackupRoot, [string]$TargetRoot)
    foreach ($rel in $PreservedMap.Keys) {
        $srcBak = Join-Path $BackupRoot $rel
        $dstLive = Join-Path $TargetRoot $rel
        $hash = Copy-VerifiedFile -Source $srcBak -Destination $dstLive
        if ($hash -ne $PreservedMap[$rel]) {
            throw "Hash restaurado diverge do backup original para $rel"
        }
        Write-Host "[ROLLBACK/RESTORE] Restaurado intacto: $rel"
    }
}

# Passo 1: Garantir aplicativo fechado antes de qualquer operação
Assert-VoxImagoClosed -RootPath $RepoRoot

$pc = $env:COMPUTERNAME
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$backupDir = Join-Path $RepoRoot ("data\git_migration_backups\{0}_{1}" -f $pc, $stamp)
New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

$trackedToMigrate = @(
    'config\vocab_cache.csv',
    'config\backups\metadata_backup_real.csv',
    'data\insync_suffix_repair\pending_temp.json',
    'data\passo2_journal\pilot_journal.json'
)

$newVocabPath = Join-Path $RepoRoot 'data\vocab_cache.csv'
$hadNewVocabBefore = (Test-Path -LiteralPath $newVocabPath) -and ((Get-Item -LiteralPath $newVocabPath).Length -gt 0)

# Passo 2: Backup verificado (SHA-256) de todos os arquivos mutáveis existentes
$preservedHashes = @{}
foreach ($rel in $trackedToMigrate) {
    $src = Join-Path $RepoRoot $rel
    if (Test-Path -LiteralPath $src) {
        $dst = Join-Path $backupDir $rel
        $h = Copy-VerifiedFile -Source $src -Destination $dst
        $preservedHashes[$rel] = $h
        Write-Host "[OK] Backup verificado (SHA-256): $rel"
    }
}

# Passo 3: Identificar quais desses arquivos ainda estão rastreados no HEAD local
$trackedBefore = @()
foreach ($rel in $trackedToMigrate) {
    if (Test-GitTracked -RelPath $rel) {
        $trackedBefore += $rel
    }
}

# Passo 4: Reset controlado + git pull com rollback garantido em qualquer erro
$pullSucceeded = $false
$pullErrorMsg = ''
try {
    foreach ($rel in $trackedBefore) {
        $gitRel = $rel.Replace('\', '/')
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & git checkout -- $gitRel
            $rc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevPref
        }
        if ($rc -ne 0) {
            throw "Falha em git checkout -- $gitRel (exit=$rc)"
        }
    }

    Write-Host "[INFO] Executando git pull..."
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & git pull
        $pullExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($pullExit -ne 0) {
        throw "git pull retornou código $pullExit"
    }
    $pullSucceeded = $true
} catch {
    $pullErrorMsg = $_.Exception.Message
    Write-Warning "[ERRO] Atualização interrompida: $pullErrorMsg"
    Write-Host "[INFO] Restaurando estado local original desta máquina..."
    Restore-AllPreserved -PreservedMap $preservedHashes -BackupRoot $backupDir -TargetRoot $RepoRoot
    throw "Falha na atualização ($pullErrorMsg). O estado local original desta máquina (incluindo diários e vocabulário) foi restaurado e também segue preservado em: $backupDir"
}

# Passo 5: Verificar se a transição (remoção do rastreamento Git) realmente ocorreu
$stillTrackedAfter = @()
foreach ($rel in $trackedToMigrate) {
    if (Test-GitTracked -RelPath $rel) {
        $stillTrackedAfter += $rel
    }
}

if ($stillTrackedAfter.Count -gt 0) {
    Write-Warning ("Atenção: os arquivos a seguir continuam rastreados no Git após o pull: {0}" -f ($stillTrackedAfter -join ', '))
    Write-Host "[INFO] Restaurando os arquivos locais desta máquina para não perder pendências nem edições..."
    Restore-AllPreserved -PreservedMap $preservedHashes -BackupRoot $backupDir -TargetRoot $RepoRoot
    Write-Warning "Transição ainda não concluída neste branch remoto; estado local preservado intacto (backup em: $backupDir)."
    exit 2
}

# Passo 6: Transição confirmada! Restaurar diários/backup próprios desta máquina e migrar vocabulário
foreach ($rel in @('config\backups\metadata_backup_real.csv', 'data\insync_suffix_repair\pending_temp.json', 'data\passo2_journal\pilot_journal.json')) {
    if ($preservedHashes.ContainsKey($rel)) {
        $srcBak = Join-Path $backupDir $rel
        $dstLive = Join-Path $RepoRoot $rel
        $h = Copy-VerifiedFile -Source $srcBak -Destination $dstLive
        if ($h -ne $preservedHashes[$rel]) {
            throw "Falha ao confirmar restauração de $rel"
        }
        Write-Host "[OK] Estado local desta máquina restaurado e verificado: $rel"
    }
}

if ($preservedHashes.ContainsKey('config\vocab_cache.csv')) {
    if (-not $hadNewVocabBefore) {
        $srcVocabBak = Join-Path $backupDir 'config\vocab_cache.csv'
        $null = Copy-VerifiedFile -Source $srcVocabBak -Destination $newVocabPath
        Write-Host "[OK] Vocabulário local migrado para data\vocab_cache.csv"
    } else {
        Write-Host "[OK] data\vocab_cache.csv já existia e foi mantido sem sobrescrever."
    }
}

$defaultVocab = Join-Path $RepoRoot 'config\vocab_default.csv'
if (-not (Test-Path -LiteralPath $defaultVocab)) {
    Write-Warning "Aviso: config\vocab_default.csv não encontrado após o pull."
}

Write-Host ""
Write-Host "Atualização e transição concluídas com sucesso! Backups preservados em: $backupDir"
exit 0
