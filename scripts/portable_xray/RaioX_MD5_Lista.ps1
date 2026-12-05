<#
.SYNOPSIS
  Calcula MD5 (100% SOMENTE LEITURA) para uma lista explicita de caminhos relativos dentro de Banco de Imagens.

.DESCRIPTION
  Ferramenta portatil em PowerShell puro (sem Python, sem credenciais do Drive) para apurar
  por conteudo (MD5 + tamanho) se arquivos extras locais de um PC tem correspondencia no
  inventario da nuvem ou se exigem preservacao e investigacao.

  Seguranca:
    - 100% somente leitura: nunca altera, move, renomeia ou exclui arquivos.
    - Trabalha apenas sobre a lista explicita fornecida e bloqueia caminhos fora da raiz.
    - Pula arquivos somente-online por padrao (Offline / RecallOnOpen / RecallOnDataAccess / ReparsePoint).
    - Confere tamanho e data de modificacao ANTES e DEPOIS da leitura, rejeitando arquivos que mudaram.
    - Exibe progresso, suporta cancelamento (Ctrl+C) preservando relatorio parcial fora da pasta sincronizada.
#>
[CmdletBinding()]
param(
    [string]$RootPath = "",
    [string]$ListPath = "",
    [string]$OutputPath = "",
    [string]$Label = ""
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

function Test-IsOnlineOnlyOrReparse {
    param([System.IO.FileAttributes]$Attrs)
    $raw = [int]$Attrs
    # ReparsePoint (0x400), Offline (0x1000), RecallOnOpen (0x40000), RecallOnDataAccess (0x400000)
    return (($raw -band 0x400) -ne 0) -or (($raw -band 0x1000) -ne 0) -or (($raw -band 0x40000) -ne 0) -or (($raw -band 0x400000) -ne 0)
}

function Get-FileMd5Hex {
    param([string]$FilePath)
    $md5 = [System.Security.Cryptography.MD5]::Create()
    $fs = $null
    try {
        $fs = New-Object System.IO.FileStream(
            $FilePath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite,
            1048576
        )
        $hashBytes = $md5.ComputeHash($fs)
        $sb = New-Object System.Text.StringBuilder(32)
        foreach ($b in $hashBytes) {
            [void]$sb.Append($b.ToString("x2"))
        }
        return $sb.ToString()
    } finally {
        if ($null -ne $fs) { $fs.Dispose() }
        if ($null -ne $md5) { $md5.Dispose() }
    }
}

Write-Host "===================================================================" -ForegroundColor Cyan
Write-Host "  VoxImago - Conferencia Portatil de MD5 (Lista Explicita)" -ForegroundColor Cyan
Write-Host "  Modo: 100% SOMENTE LEITURA | Pressione Ctrl+C para interromper" -ForegroundColor Cyan
Write-Host "===================================================================" -ForegroundColor Cyan
Write-Host ""

if ([string]::IsNullOrWhiteSpace($ListPath)) {
    $ListPath = Join-Path $PSScriptRoot "lista_extras_2010_PCPP_Estudio.txt"
}
if (-not [System.IO.File]::Exists($ListPath)) {
    throw "Lista de arquivos nao encontrada: $ListPath"
}

if ([string]::IsNullOrWhiteSpace($RootPath)) {
    $candidates = @(
        "E:\Drives compartilhados\Banco de Imagens",
        "L:\Drives compartilhados\Banco de Imagens",
        "G:\Drives compartilhados\Banco de Imagens"
    )
    foreach ($cand in $candidates) {
        if ([System.IO.Directory]::Exists($cand)) {
            $RootPath = $cand
            break
        }
    }
    if ([string]::IsNullOrWhiteSpace($RootPath)) {
        $RootPath = Read-Host "Informe o caminho completo da pasta 'Banco de Imagens' neste PC"
    }
}

$RootPath = [System.IO.Path]::GetFullPath($RootPath.Trim().Trim('"')).TrimEnd('\')
if (-not [System.IO.Directory]::Exists($RootPath)) {
    throw "Pasta raiz nao encontrada: $RootPath"
}
$rootPrefix = $RootPath + "\"

$computerName = $env:COMPUTERNAME
if ([string]::IsNullOrWhiteSpace($Label)) {
    $Label = $computerName
}
$safeLabel = [regex]::Replace($Label, '[^A-Za-z0-9_\-]', '_')
$stamp = (Get-Date).ToString("yyyyMMdd_HHmmss")

if ([string]::IsNullOrWhiteSpace($OutputPath)) {
    $desktop = [Environment]::GetFolderPath("Desktop")
    if ([string]::IsNullOrWhiteSpace($desktop) -or -not [System.IO.Directory]::Exists($desktop)) {
        $desktop = $env:TEMP
    }
    $OutputPath = Join-Path $desktop ("raiox_md5_{0}_{1}.jsonl.gz" -f $safeLabel, $stamp)
}
$OutputPath = [System.IO.Path]::GetFullPath($OutputPath)
if ($OutputPath.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Por seguranca, o arquivo de saida nao pode ficar dentro da pasta sincronizada ($RootPath)."
}

$outDir = Split-Path -Parent $OutputPath
if (-not [System.IO.Directory]::Exists($outDir)) {
    [void][System.IO.Directory]::CreateDirectory($outDir)
}

$rawLines = [System.IO.File]::ReadAllLines($ListPath, [System.Text.Encoding]::UTF8)
$relPaths = New-Object System.Collections.Generic.List[string]
foreach ($ln in $rawLines) {
    $trimmed = $ln.Trim()
    if (-not [string]::IsNullOrWhiteSpace($trimmed)) {
        [void]$relPaths.Add($trimmed)
    }
}

Write-Host ("Pasta raiz   : {0}" -f $RootPath)
Write-Host ("Lista        : {0} ({1:N0} caminhos)" -f $ListPath, $relPaths.Count)
Write-Host ("Saida (.gz)  : {0}" -f $OutputPath)
Write-Host ""

$startedUtc = [DateTime]::UtcNow.ToString("o")
$sw = [System.Diagnostics.Stopwatch]::StartNew()

$countProcessed = 0
$countHashed = 0
$countMissing = 0
$countOnlineOnly = 0
$countChanged = 0
$countErrors = 0
[Int64]$totalBytes = 0
$completedAll = $false

$tmpPath = $OutputPath + ".tmp"
$fileStream = $null
$gzipStream = $null
$writer = $null

try {
    $fileStream = [System.IO.File]::Create($tmpPath)
    $gzipStream = New-Object System.IO.Compression.GZipStream($fileStream, [System.IO.Compression.CompressionLevel]::Optimal)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $writer = New-Object System.IO.StreamWriter($gzipStream, $utf8NoBom, 65536)

    $hdr = '{{"type":"header","schema_version":1,"computer_name":"{0}","user_name":"{1}","label":"{2}","root_path":"{3}","list_count":{4},"started_at_utc":"{5}"}}' -f `
        (Escape-JsonString $computerName), `
        (Escape-JsonString $env:USERNAME), `
        (Escape-JsonString $Label), `
        (Escape-JsonString $RootPath), `
        $relPaths.Count, `
        (Escape-JsonString $startedUtc)
    $writer.WriteLine($hdr)
    $writer.Flush()

    foreach ($rel in $relPaths) {
        $countProcessed++
        if (($countProcessed % 100) -eq 0 -or $countProcessed -eq $relPaths.Count) {
            Write-Host ("  Progresso: {0:N0}/{1:N0} | MD5={2:N0} | ausentes={3:N0} | online={4:N0} | alterados={5:N0} | erros={6:N0}" -f `
                $countProcessed, $relPaths.Count, $countHashed, $countMissing, $countOnlineOnly, $countChanged, $countErrors)
            $writer.Flush()
        }

        try {
            if ([System.IO.Path]::IsPathRooted($rel)) {
                throw "Caminho absoluto nao permitido na lista."
            }
            $full = [System.IO.Path]::GetFullPath((Join-Path $RootPath $rel))
            if (-not $full.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw "Caminho fora da pasta raiz."
            }

            if (-not [System.IO.File]::Exists($full)) {
                $countMissing++
                $line = '{{"type":"missing","rel_path":"{0}"}}' -f (Escape-JsonString $rel)
                $writer.WriteLine($line)
                continue
            }

            # Snapshot de metadados ANTES da leitura
            $fiBefore = New-Object System.IO.FileInfo($full)
            if (Test-IsOnlineOnlyOrReparse $fiBefore.Attributes) {
                $countOnlineOnly++
                $line = '{{"type":"online_only","rel_path":"{0}","size":{1}}}' -f (Escape-JsonString $rel), $fiBefore.Length
                $writer.WriteLine($line)
                continue
            }
            $sizeBefore = $fiBefore.Length
            $mtimeBeforeTicks = $fiBefore.LastWriteTimeUtc.Ticks
            $mtimeBeforeIso = $fiBefore.LastWriteTimeUtc.ToString("o")

            $md5Hex = Get-FileMd5Hex $full

            # Conferencia de estabilidade DEPOIS da leitura (rejeita se o arquivo mudou durante o calculo)
            if (-not [System.IO.File]::Exists($full)) {
                $countChanged++
                $line = '{{"type":"changed_during_read","rel_path":"{0}","size_before":{1},"size_after":-1}}' -f `
                    (Escape-JsonString $rel), $sizeBefore
                $writer.WriteLine($line)
                continue
            }
            $fiAfter = New-Object System.IO.FileInfo($full)
            if ($fiAfter.Length -ne $sizeBefore -or $fiAfter.LastWriteTimeUtc.Ticks -ne $mtimeBeforeTicks) {
                $countChanged++
                $line = '{{"type":"changed_during_read","rel_path":"{0}","size_before":{1},"size_after":{2},"mtime_before_utc":"{3}","mtime_after_utc":"{4}"}}' -f `
                    (Escape-JsonString $rel), `
                    $sizeBefore, `
                    $fiAfter.Length, `
                    (Escape-JsonString $mtimeBeforeIso), `
                    (Escape-JsonString $fiAfter.LastWriteTimeUtc.ToString("o"))
                $writer.WriteLine($line)
                continue
            }

            $countHashed++
            $totalBytes += $sizeBefore

            $line = '{{"type":"file","rel_path":"{0}","size":{1},"mtime_utc":"{2}","md5":"{3}"}}' -f `
                (Escape-JsonString $rel), `
                $sizeBefore, `
                (Escape-JsonString $mtimeBeforeIso), `
                $md5Hex
            $writer.WriteLine($line)
        } catch {
            $countErrors++
            $msg = $_.Exception.Message
            $line = '{{"type":"error","rel_path":"{0}","message":"{1}"}}' -f (Escape-JsonString $rel), (Escape-JsonString $msg)
            $writer.WriteLine($line)
        }
    }

    $completedAll = $true
} finally {
    $sw.Stop()
    if ($null -ne $writer) {
        try {
            $finishedUtc = [DateTime]::UtcNow.ToString("o")
            $durStr = [Math]::Round($sw.Elapsed.TotalSeconds, 2).ToString([System.Globalization.CultureInfo]::InvariantCulture)
            $cancelledJson = if ($completedAll) { "false" } else { "true" }
            $summary = '{{"type":"summary","cancelled":{0},"finished_at_utc":"{1}","duration_sec":{2},"totals":{{"listed":{3},"processed":{4},"hashed":{5},"missing":{6},"online_only":{7},"changed_during_read":{8},"errors":{9},"total_bytes":{10}}}}}' -f `
                $cancelledJson, `
                (Escape-JsonString $finishedUtc), `
                $durStr, `
                $relPaths.Count, `
                $countProcessed, `
                $countHashed, `
                $countMissing, `
                $countOnlineOnly, `
                $countChanged, `
                $countErrors, `
                $totalBytes
            $writer.WriteLine($summary)
            $writer.Flush()
        } catch {}
        $writer.Dispose()
    }
    if ($null -ne $gzipStream) { $gzipStream.Dispose() }
    if ($null -ne $fileStream) { $fileStream.Dispose() }

    if ([System.IO.File]::Exists($tmpPath)) {
        $finalOut = $OutputPath
        if (-not $completedAll) {
            $finalOut = [regex]::Replace($OutputPath, '\.jsonl\.gz$', '_PARCIAL.jsonl.gz')
        }
        if ([System.IO.File]::Exists($finalOut)) {
            [System.IO.File]::Delete($finalOut)
        }
        [System.IO.File]::Move($tmpPath, $finalOut)
        $script:SavedFinalPath = $finalOut
    }
}

$outSizeKb = [Math]::Round(([System.IO.FileInfo]$script:SavedFinalPath).Length / 1KB, 1)
Write-Host ""
if ($completedAll) {
    Write-Host "================ CONFERENCIA MD5 CONCLUIDA ================" -ForegroundColor Green
} else {
    Write-Host "=========== CONFERENCIA MD5 INTERROMPIDA (PARCIAL) =========" -ForegroundColor Yellow
}
Write-Host ("  Caminhos na lista     : {0:N0} (processados: {1:N0})" -f $relPaths.Count, $countProcessed)
Write-Host ("  MD5 calculados        : {0:N0} ({1:N1} MB lidos)" -f $countHashed, ($totalBytes / 1MB))
Write-Host ("  Ausentes no disco     : {0:N0}" -f $countMissing)
Write-Host ("  Somente online/pulados: {0:N0}" -f $countOnlineOnly)
Write-Host ("  Alterados na leitura  : {0:N0}" -f $countChanged)
Write-Host ("  Erros de leitura      : {0:N0}" -f $countErrors)
Write-Host ("  Tempo                 : {0:N1}s" -f $sw.Elapsed.TotalSeconds)
Write-Host ("  Relatorio salvo em    : {0} ({1} KB)" -f $script:SavedFinalPath, $outSizeKb)
Write-Host "===========================================================" -ForegroundColor Green
Write-Host "Envie este arquivo .jsonl.gz (ou copie para _TestesBanco\Ferramenta\Coleta) para cruzarmos com a nuvem."
