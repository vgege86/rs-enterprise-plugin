<#
.SYNOPSIS
    Parsea una solución (.sln o .slnx) y devuelve scope, tipo y metadata como JSON.
    Elimina la necesidad de que el LLM lea y parsee el .sln manualmente.

.PARAMETER SlnPath
    Ruta completa a la solución (.sln de texto o .slnx XML). Los proyectos se leen con
    hooks\lib-sln.ps1, común a todos los hooks.

.EXAMPLE
    .\parse-sln.ps1 "C:\SVN\RS\<Proyecto>\trunk\Batch\Soluciones\RSProcIN.sln"
#>
param(
    [Parameter(Mandatory=$true)][string]$SlnPath
)


$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = "Stop"

if (-not (Test-Path $SlnPath)) {
    @{ error = "Archivo no encontrado: $SlnPath" } | ConvertTo-Json
    exit 1
}

$slnFile  = Get-Item $SlnPath
$slnDir   = $slnFile.DirectoryName
$slnName  = $slnFile.BaseName   # sin .sln / .slnx

. (Join-Path $PSScriptRoot "lib-sln.ps1")
try {
    $entradas = @(Get-RsSolucionEntradas -SlnPath $SlnPath)
} catch {
    @{ error = "No se pudo leer la solución ${SlnPath}: $($_.Exception.Message)" } | ConvertTo-Json
    exit 1
}

# Detectar proyecto instalador (Visual Studio Setup Project .vdproj). Un .sln que empaqueta un
# instalador es una solución "Servicio" (ej. servicio Windows con su instalador), no Batch/Online.
# El .vdproj NO lo compila MSBuild → el build lo hace con devenv (ver agents/rs-editor-build.md).
$installerVdproj = $null
$vdproj = @($entradas | Where-Object { $_.ext -eq '.vdproj' }) | Select-Object -First 1
if ($vdproj) { $installerVdproj = $vdproj.path }

# Inferir tipo desde nombre y ruta. 'Servicio' = solución instalable (lleva .vdproj), típicamente
# un servicio Windows .NET Framework construido con MSBuild (código) + devenv (instalador).
$tipo = if ($slnName -match '^RSProc') { 'Batch' }
        elseif ($SlnPath -match '\\OnLine\\') { 'Online' }
        elseif ($SlnPath -match '\\Batch\\') { 'Batch' }
        elseif ($installerVdproj) { 'Servicio' }
        else { 'Unknown' }

# Extraer rutas de .csproj
$projectDirs = @()
$projects    = @()

# Rutas ya absolutas y normalizadas por lib-sln.ps1 (GetFullPath resuelve los "..\").
foreach ($e in @($entradas | Where-Object { $_.ext -eq '.csproj' })) {
    $projDir      = Split-Path $e.path -Parent
    $projectDirs += $projDir
    $projects    += @{ name = $e.name; csproj = $e.path; dir = $projDir }
}

# Inferir workspace (dos niveles arriba de la .sln si está en Batch\Soluciones\ o OnLine\Soluciones\)
$workspace = $slnDir
if ($SlnPath -match '\\(Batch|OnLine)\\Soluciones\\') {
    $workspace = (Get-Item $slnDir).Parent.Parent.FullName
}
# ServiceManager y sus módulos viven bajo OnLine\AISServiceManager\... (no en Soluciones\).
# El workspace (trunk) es la carpeta anterior a \OnLine\.
elseif ($SlnPath -match '\\OnLine\\AISServiceManager\\') {
    $workspace = $SlnPath.Substring(0, $SlnPath.IndexOf('\OnLine\'))
}
# Soluciones fuera de Batch\Soluciones\ / OnLine\ (ej. RecBatch2014\, RSManager\, Servicios\...):
# en el layout RS todo cuelga de <Proyecto>\trunk\ — el workspace es ese trunk, no la carpeta del
# .sln. Sin esta regla, docs\.rs-databases.json y el modelo BD resuelven contra la carpeta del .sln.
elseif ($SlnPath -match '(?i)\\trunk\\') {
    $idx = $SlnPath.ToLower().IndexOf('\trunk\')
    $workspace = $SlnPath.Substring(0, $idx + 6)   # incluye "\trunk"
}

@{
    solution   = $slnName
    sln_path   = $SlnPath
    sln_dir    = $slnDir
    sln_format = $(if ($slnFile.Extension -ieq '.slnx') { 'slnx' } else { 'sln' })
    tipo       = $tipo
    workspace  = $workspace
    scope_dirs = $projectDirs
    projects   = $projects
    project_count = $projects.Count
    installer_vdproj = $installerVdproj
} | ConvertTo-Json -Depth 4
