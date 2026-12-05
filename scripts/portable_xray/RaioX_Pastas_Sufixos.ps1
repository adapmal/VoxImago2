<#
.SYNOPSIS
  Raio-X portatil (100% SOMENTE LEITURA) do inventario COMPLETO de pastas e arquivos.

.DESCRIPTION
  Funciona em qualquer PC Windows (InSync ou Google Drive Desktop) sem instalar Python,
  sem credenciais do Google Drive e SEM abrir conteudo de nenhum arquivo (nao dispara
  download de arquivos somente-online).

  Grava um arquivo compactado (.jsonl.gz) contendo:
    - Cabecalho com PC, usuario, rotulo, pasta raiz e horario UTC de inicio
    - Todas as pastas (caminho relativo e contagem de arquivos)
    - TODOS os arquivos (caminho relativo, nome, tamanho, online_only, mtime_utc)
    - Todos os erros de leitura (se houver)
    - Resumo final com totais de pastas, arquivos, somente-online, 0 bytes e sufixos (n)
#>
[CmdletBinding()]
param(
    [string]$RootPath = "",
    [string]$Label = "",
    [string]$OutputPath = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Escape-JsonString {
    param([string]$Text)
    if ($null -eq $Text) { return "" }
    $sb = New-Object System.Text.StringBuilder($Text.Length + 8)
    for ($i = 0; $i -lt $Text.Length; $i++) {
        $ch = $Text[$i]
        $code = [int]$ch
        switch ($ch) {
            '"'  { [void]$sb.Append('\"') }
            '\'  { [void]$sb.Append('\\') }
            "`b" { [void]$sb.Append('\b') }
            "`f" { [void]$sb.Append('\f') }
            "`n" { [void]$sb.Append('\n') }
            "`r" { [void]$sb.Append('\r') }
            "`t" { [void]$sb.Append('\t') }
            default {
                if ($code -lt 32) {
                    [void]$sb.Append(('\u{0:x4}' -f $code))
                } else {
                    [void]$sb.Append($ch)
                }
            }
        }
    }
    return $sb.ToString()
}

function Test-HasCopySuffix {
    param([string]$Name, [bool]$IsFolder = $false)
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    $stem = if ($IsFolder) { $Name } else { [System.IO.Path]::GetFileNameWithoutExtension($Name) }
    $m = [regex]::Match($stem, '^(.*?)(\s*\((\d+)\))$')
    if (-not $m.Success) { return $false }
    $baseStem = $m.Groups[1].Value.TrimEnd()
    $num = 0
    if (-not [int]::TryParse($m.Groups[3].Value, [ref]$num)) { return $false }
    return (-not [string]::IsNullOrEmpty($baseStem) -and $num -gt 0 -and -not ($num -ge 1900 -and $num -le 2100))
}

function Find-CandidateRoots {
    $found = New-Object System.Collections.Generic.List[string]
    $subpaths = @(
        "Drives Compartilhados\Banco de Imagens",
        "Drives compartilhados\Banco de Imagens",
        "Shared drives\Banco de Imagens",
        "Banco de Imagens"
    )
    $drives = [System.IO.DriveInfo]::GetDrives() | Where-Object { $_.IsReady }
    foreach ($drv in $drives) {
        $letter = $drv.Name
        foreach ($sub in $subpaths) {
            $cand = Join-Path $letter $sub
            if ([System.IO.Directory]::Exists($cand)) {
                $norm = [System.IO.Path]::GetFullPath($cand).TrimEnd('\')
                if (-not ($found | Where-Object { $_.Equals($norm, [System.StringComparison]::OrdinalIgnoreCase) })) {
                    $found.Add($norm)
                }
            }
        }
    }
    return $found
}

Write-Host "===================================================================" -ForegroundColor Cyan
Write-Host "  VoxImago - Raio-X Portatil (Inventario Completo)" -ForegroundColor Cyan
Write-Host "  Modo: 100% SOMENTE LEITURA (nao altera arquivos nem faz downloads)" -ForegroundColor Green
Write-Host "===================================================================" -ForegroundColor Cyan
Write-Host ""

if ([string]::IsNullOrWhiteSpace($RootPath)) {
    $candidates = Find-CandidateRoots
    if ($candidates.Count -gt 0) {
        Write-Host "Pastas 'Banco de Imagens' encontradas neste PC:" -ForegroundColor Yellow
        for ($i = 0; $i -lt $candidates.Count; $i++) {
            Write-Host ("  [{0}] {1}" -f ($i + 1), $candidates[$i])
        }
        Write-Host "  [0] Digitar outro caminho manualmente"
        Write-Host ""
        $choice = Read-Host "Escolha o numero da pasta (ex.: 1)"
        $idx = -1
        if ([int]::TryParse($choice, [ref]$idx) -and $idx -ge 1 -and $idx -le $candidates.Count) {
            $RootPath = $candidates[$idx - 1]
        } else {
            $RootPath = Read-Host "Cole o caminho completo da pasta 'Banco de Imagens'"
        }
    } else {
        $RootPath = Read-Host "Cole o caminho completo da pasta 'Banco de Imagens' (ex.: G:\Drives compartilhados\Banco de Imagens)"
    }
}

$RootPath = $RootPath.Trim().Trim('"').TrimEnd('\')
if (-not [System.IO.Directory]::Exists($RootPath)) {
    Write-Host "ERRO: Pasta nao encontrada: $RootPath" -ForegroundColor Red
    exit 1
}

if ([string]::IsNullOrWhiteSpace($Label)) {
    $defaultLabel = "$($env:COMPUTERNAME)"
    $typed = Read-Host "Identificacao curta deste PC (ex.: PC1-InSync, PC2-InSync, PC3-DriveDesktop) [Enter = $defaultLabel]"
    $Label = if ([string]::IsNullOrWhiteSpace($typed)) { $defaultLabel } else { $typed.Trim() }
}

$safeLabel = [regex]::Replace($Label, '[^A-Za-z0-9_\-]+', '_')
$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"

if ([string]::IsNullOrWhiteSpace($OutputPath)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
    $candDir = [System.IO.Path]::GetFullPath($scriptDir).TrimEnd('\')
    $rootNorm = [System.IO.Path]::GetFullPath($RootPath).TrimEnd('\')
    # Nunca gravar o relatorio dentro da propria arvore inventariada
    if ($candDir.Equals($rootNorm, [System.StringComparison]::OrdinalIgnoreCase) -or
        $candDir.StartsWith($rootNorm + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        $candDir = [Environment]::GetFolderPath("Desktop")
        Write-Host "Aviso: script localizado dentro da arvore inventariada; salvando relatorio na Area de Trabalho." -ForegroundColor Yellow
    }
    $OutputPath = Join-Path $candDir ("raiox_{0}_{1}.jsonl.gz" -f $safeLabel, $timestamp)
}

# Prepara stream compactado (.jsonl.gz) com fallback para Desktop se a pasta do script for somente leitura
$finalOutPath = [System.IO.Path]::GetFullPath($OutputPath)
$fs = $null
try {
    $outDir = [System.IO.Path]::GetDirectoryName($finalOutPath)
    if ($outDir -and -not [System.IO.Directory]::Exists($outDir)) {
        [void][System.IO.Directory]::CreateDirectory($outDir)
    }
    $fs = [System.IO.File]::Create($finalOutPath)
} catch {
    $finalOutPath = Join-Path ([Environment]::GetFolderPath("Desktop")) ("raiox_{0}_{1}.jsonl.gz" -f $safeLabel, $timestamp)
    $fs = [System.IO.File]::Create($finalOutPath)
}

Write-Host ""
Write-Host "Pasta alvo   : $RootPath"
Write-Host "Rotulo       : $Label"
Write-Host "Saida (.gz)  : $finalOutPath"
Write-Host ""
Write-Host "Varrendo metadados de diretorios (sem abrir arquivos)..." -ForegroundColor Yellow

$startedUtc = (Get-Date).ToUniversalTime().ToString("o")
$sw = [System.Diagnostics.Stopwatch]::StartNew()

$ONLINE_MASK = 0x1000 -bor 0x40000 -bor 0x400000
$rootFull = [System.IO.Path]::GetFullPath($RootPath).TrimEnd('\')
$rootPrefixLen = $rootFull.Length

$totalFolders = 0
$totalFiles = 0
$onlineOnlyFiles = 0
$zeroByteFiles = 0
$parenFilesCount = 0
$parenFoldersCount = 0
$accessErrorsCount = 0

$gz = New-Object System.IO.Compression.GZipStream($fs, [System.IO.Compression.CompressionLevel]::Fastest)
$writer = New-Object System.IO.StreamWriter($gz, (New-Object System.Text.UTF8Encoding($false)))

try {
    $headerLine = '{"type":"header","schema_version":2,"computer_name":"' + (Escape-JsonString $env:COMPUTERNAME) +
        '","user_name":"' + (Escape-JsonString $env:USERNAME) +
        '","label":"' + (Escape-JsonString $Label) +
        '","root_path":"' + (Escape-JsonString $rootFull) +
        '","started_at_utc":"' + (Escape-JsonString $startedUtc) + '"}'
    $writer.WriteLine($headerLine)

    $stack = New-Object 'System.Collections.Generic.Stack[object]'
    $stack.Push(@{ path = $rootFull; depth = 0 })

    while ($stack.Count -gt 0) {
        $cur = $stack.Pop()
        $dirPath = $cur.path
        $depth = $cur.depth

        if ($depth -gt 35) {
            $accessErrorsCount++
            $errLine = '{"type":"error","path":"' + (Escape-JsonString $dirPath) + '","error":"Profundidade maxima (35) excedida."}'
            $writer.WriteLine($errLine)
            continue
        }

        $relFolder = if ($dirPath.Length -le $rootPrefixLen) {
            ""
        } else {
            $dirPath.Substring($rootPrefixLen).TrimStart('\')
        }
        $relFolderEsc = Escape-JsonString $relFolder
        $dirName = if ($relFolder -eq "") { "" } else { [System.IO.Path]::GetFileName($dirPath) }

        $totalFolders++
        if ($dirName -ne "" -and (Test-HasCopySuffix $dirName $true)) {
            $parenFoldersCount++
        }

        $dirInfo = New-Object System.IO.DirectoryInfo($dirPath)
        $filesHere = 0
        $dirIncomplete = $false
        try {
            foreach ($fi in $dirInfo.EnumerateFiles()) {
                $attrs = [int]$fi.Attributes
                $isOnline = (($attrs -band $ONLINE_MASK) -ne 0)
                $sz = $fi.Length
                $fname = $fi.Name
                $hasParen = Test-HasCopySuffix $fname $false
                $mtime = $fi.LastWriteTimeUtc.ToString("yyyy-MM-ddTHH:mm:ssZ")
                $onlineJson = if ($isOnline) { "true" } else { "false" }
                $fileLine = '{"type":"file","rel_folder":"' + $relFolderEsc +
                    '","name":"' + (Escape-JsonString $fname) +
                    '","size":' + $sz +
                    ',"online_only":' + $onlineJson +
                    ',"mtime_utc":"' + $mtime + '"}'
                $writer.WriteLine($fileLine)
                $filesHere++
                $totalFiles++
                if ($isOnline) { $onlineOnlyFiles++ }
                if ($sz -eq 0) { $zeroByteFiles++ }
                if ($hasParen) { $parenFilesCount++ }
            }
        } catch {
            $dirIncomplete = $true
            $accessErrorsCount++
            $errLine = '{"type":"error","path":"' + $relFolderEsc + '","error":"' + (Escape-JsonString $_.Exception.Message) + '"}'
            $writer.WriteLine($errLine)
        }

        $incJson = if ($dirIncomplete) { "true" } else { "false" }
        $dirLine = '{"type":"dir","rel":"' + $relFolderEsc + '","name":"' + (Escape-JsonString $dirName) + '","file_count":' + $filesHere + ',"incomplete":' + $incJson + '}'
        $writer.WriteLine($dirLine)
        if ($dirIncomplete) {
            continue
        }

        try {
            $subs = @($dirInfo.EnumerateDirectories())
            for ($i = $subs.Count - 1; $i -ge 0; $i--) {
                $sub = $subs[$i]
                $isReparse = (([int]$sub.Attributes -band [int][System.IO.FileAttributes]::ReparsePoint) -ne 0)
                if ($isReparse -and $sub.LinkTarget) {
                    continue
                }
                $stack.Push(@{ path = $sub.FullName; depth = ($depth + 1) })
            }
        } catch {
            $accessErrorsCount++
            $errLine = '{"type":"error","path":"' + $relFolderEsc + '","error":"' + (Escape-JsonString $_.Exception.Message) + '"}'
            $writer.WriteLine($errLine)
        }

        if (($totalFolders % 150) -eq 0) {
            Write-Host ("  Progresso: {0:N0} pastas | {1:N0} arquivos | {2:N0} com (n)..." -f $totalFolders, $totalFiles, $parenFilesCount)
        }
    }

    $sw.Stop()
    $finishedUtc = (Get-Date).ToUniversalTime().ToString("o")
    $durStr = ([math]::Round($sw.Elapsed.TotalSeconds, 2)).ToString([System.Globalization.CultureInfo]::InvariantCulture)
    $summaryLine = '{"type":"summary","finished_at_utc":"' + (Escape-JsonString $finishedUtc) +
        '","duration_sec":' + $durStr +
        ',"totals":{"total_folders":' + $totalFolders +
        ',"total_files":' + $totalFiles +
        ',"online_only":' + $onlineOnlyFiles +
        ',"zero_byte_files":' + $zeroByteFiles +
        ',"paren_files":' + $parenFilesCount +
        ',"paren_folders":' + $parenFoldersCount +
        ',"access_errors":' + $accessErrorsCount + '}}'
    $writer.WriteLine($summaryLine)
} finally {
    $writer.Dispose()
    $gz.Dispose()
    $fs.Dispose()
}

$outSizeMb = [math]::Round((Get-Item $finalOutPath).Length / 1MB, 2)
Write-Host ""
Write-Host "================ RAIO-X CONCLUIDO ================" -ForegroundColor Green
Write-Host ("  Pastas varridas     : {0:N0}" -f $totalFolders)
Write-Host ("  Arquivos totais     : {0:N0}" -f $totalFiles)
Write-Host ("  Somente online      : {0:N0}" -f $onlineOnlyFiles)
Write-Host ("  Arquivos 0 bytes    : {0:N0}" -f $zeroByteFiles)
Write-Host ("  Arquivos com (n)    : {0:N0}" -f $parenFilesCount)
Write-Host ("  Pastas com (n)      : {0:N0}" -f $parenFoldersCount)
Write-Host ("  Erros de leitura    : {0:N0}" -f $accessErrorsCount)
Write-Host ("  Tempo               : {0:N1}s" -f $sw.Elapsed.TotalSeconds)
Write-Host ("  Tamanho do relatorio: {0:N2} MB" -f $outSizeMb)
Write-Host ("  Salvo em            : {0}" -f $finalOutPath) -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Green
