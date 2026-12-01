<#
.SYNOPSIS
    Compila una solucion Batch (Debug y Release) con el MSBuild de Visual Studio y copia los
    binarios de Release a C:\ais\<Proyecto>\Procesos\Exes.

.DESCRIPTION
    Hasta la 3.31.0 compilaba con `dotnet build`, en contra de la regla del resto de hooks de
    Batch (installer-batch, actualizador-build): el CLI dotnet no compila los proyectos .NET
    Framework en formato antiguo. Y no miraba el codigo de salida, asi que si la compilacion
    fallaba copiaba a AIS los binarios ANTERIORES y decia "OK".

    Ahora el compilador es el de lib-msbuild.ps1 (Resolve-RsVsMsBuildOrExit: la instancia de
    Visual Studio mas nueva con su VisualStudioVersion; $env:RS_VS_VERSION fija otra) y cualquier
    fallo de compilacion termina el script con exit != 0 SIN copiar nada.

.PARAMETER solution
    Nombre de la solucion, sin .sln (Batch\Soluciones\<solution>.sln).

.PARAMETER workspace
    Raiz del workspace (trunk).

.NOTES
    $env:RS_MSBUILD = ruta a un msbuild.exe concreto: se usa ese y no se pasa VisualStudioVersion
    (cada MSBuild trae la suya por defecto).
#>
param(
    [string]$solution,
    [string]$workspace
)

$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "lib-msbuild.ps1")

$solutionPath = Join-Path (Join-Path (Join-Path $workspace "Batch") "Soluciones") "$solution.sln"
if (-not (Test-Path -LiteralPath $solutionPath)) {
    Write-Host "ERROR: no se encuentra la solucion $solutionPath"
    exit 1
}

if ($env:RS_MSBUILD) {
    $msbuild = $env:RS_MSBUILD
    $vsArgs  = @()
    Write-Host "msbuild (RS_MSBUILD): $msbuild"
} else {
    $vs      = Resolve-RsVsMsBuildOrExit
    $msbuild = $vs.msbuild
    $vsArgs  = @("-p:VisualStudioVersion=$($vs.visual_studio_version)")
}

Write-Host "Building Batch solution..."

# -restore + RestorePackagesConfig: sustituye la restauracion implicita de dotnet build, incluidos
# los proyectos que aun usan packages.config.
foreach ($configuracion in @('Debug', 'Release')) {
    & $msbuild $solutionPath -restore -p:RestorePackagesConfig=true "-p:Configuration=$configuracion" @vsArgs -m -nologo -v:minimal
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: la compilacion $configuracion de $solution fallo (exit $LASTEXITCODE): no se copia nada a AIS"
        exit $LASTEXITCODE
    }
}

# Localizar bin\Release — probar rutas más comunes
$candidatos = @(
    "$workspace\Batch\$solution\bin\Release",
    "$workspace\Batch\Soluciones\$solution\bin\Release",
    "$workspace\Batch\Soluciones\$solution\$solution\bin\Release"
)
$exePath = $candidatos | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $exePath) {
    # Buscar cualquier bin\Release bajo Batch que contenga EXE con el nombre de la solución
    $found = Get-ChildItem "$workspace\Batch" -Recurse -Filter "*.exe" -ErrorAction SilentlyContinue |
             Where-Object { $_.DirectoryName -match "bin.Release" } |
             Select-Object -First 1
    if ($found) { $exePath = $found.DirectoryName }
}

if (-not $exePath) {
    Write-Error "No se encontró bin\Release para $solution bajo $workspace\Batch"
    exit 1
}

Write-Host "Binaries en: $exePath"

# obtener proyecto AIS (carpeta anterior a trunk)
$project = Split-Path (Split-Path $workspace -Parent) -Leaf
$aisPath = "C:\ais\$project\Procesos\Exes"

Write-Host "Copiando a $aisPath"

if (!(Test-Path $aisPath)) {
    New-Item -ItemType Directory -Path $aisPath -Force | Out-Null
}

# Borrar SOLO los ficheros que se van a copiar (no limpiar destino completo)
Get-ChildItem "$exePath" -File -Recurse | ForEach-Object {
    $rel = $_.FullName.Substring($exePath.Length).TrimStart('\')
    $dst = Join-Path $aisPath $rel
    if (Test-Path $dst) { Remove-Item $dst -Force }
}

Copy-Item "$exePath\*" $aisPath -Recurse -Force
Write-Host "OK — binarios copiados a $aisPath"
