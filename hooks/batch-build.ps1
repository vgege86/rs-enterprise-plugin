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

    Y la copia a AIS se VERIFICA (3.32.0): cada fichero de bin\Release se compara por hash con su
    copia en Exes. Con %TEMP% saturado el build llego a terminar con exit 0 sin haber copiado los
    binarios; los agentes lo detectaron comparando hashes a mano. Ahora un fichero que falta o no
    coincide da exit != 0.

.PARAMETER solution
    Nombre de la solucion, sin extension (Batch\Soluciones\<solution>.sln o .slnx). Con extension,
    se usa esa; si existen las dos, el hook se niega (no elige solo).

.PARAMETER workspace
    Raiz del workspace (trunk).

.PARAMETER LimpiarTemp
    Si %TEMP% pasa del umbral, borra lo que tenga mas de 7 dias (nunca la carpeta 'claude', donde
    viven los ficheros de trabajo de las sesiones) y dice cuanto ha liberado. Sin el, solo avisa.

.NOTES
    $env:RS_MSBUILD = ruta a un msbuild.exe concreto: se usa ese y no se pasa VisualStudioVersion
    (cada MSBuild trae la suya por defecto).
    $env:RS_TEMP_MAX_GB = umbral de aviso de %TEMP% (defecto 2).
    $env:RS_AIS_ROOT = raiz de AIS (defecto C:\ais).
#>
param(
    [string]$solution,
    [string]$workspace,
    [switch]$LimpiarTemp
)

$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot "lib-msbuild.ps1")

$resSln = Resolve-RsSolucion -Carpeta (Join-Path (Join-Path $workspace "Batch") "Soluciones") -Nombre $solution
if ($resSln.error) {
    # "no se encuentra la solucion" se mantiene: lo buscan quienes leen la salida (tests, agentes).
    Write-Host "ERROR: no se encuentra la solucion — $($resSln.error)"
    exit 1
}
$solutionPath = $resSln.path

if ($env:RS_MSBUILD) {
    $msbuild = $env:RS_MSBUILD
    $vsArgs  = @()
    Write-Host "msbuild (RS_MSBUILD): $msbuild"
} else {
    $vs      = Resolve-RsVsMsBuildOrExit
    $msbuild = $vs.msbuild
    $vsArgs  = @("-p:VisualStudioVersion=$($vs.visual_studio_version)")
}
# .slnx: solo lo abre MSBuild 17.13+. Antes de compilar, no a mitad de la copia.
$errSlnx = Get-RsErrorSlnx -SlnPath $solutionPath -Herramienta msbuild -Ruta $msbuild
if ($errSlnx) { Write-Host "ERROR: $errSlnx"; exit 1 }

# --- %TEMP% saturado: con el, MSBuild ha fallado sin dar error. Se avisa; limpiar solo si se pide.
$tempDir = if ($env:TEMP) { $env:TEMP } else { [IO.Path]::GetTempPath() }
$umbralGB = if ($env:RS_TEMP_MAX_GB) { [double]$env:RS_TEMP_MAX_GB } else { 2 }
$tempGB = [double](Get-ChildItem -LiteralPath $tempDir -Force -Recurse -File -ErrorAction SilentlyContinue |
                   Measure-Object Length -Sum).Sum / 1GB
if ($tempGB -gt $umbralGB) {
    Write-Host ("AVISO: {0} ocupa {1:N2} GB (umbral {2} GB): con %TEMP% saturado MSBuild ha llegado a fallar sin dar error." -f $tempDir, $tempGB, $umbralGB)
    if ($LimpiarTemp) {
        # 'claude' fuera siempre: ahi estan los ficheros de trabajo de las sesiones en curso.
        $viejos = @(Get-ChildItem -LiteralPath $tempDir -Force -ErrorAction SilentlyContinue |
                    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-7) -and $_.Name -ne 'claude' })
        $viejos | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        $despuesGB = [double](Get-ChildItem -LiteralPath $tempDir -Force -Recurse -File -ErrorAction SilentlyContinue |
                              Measure-Object Length -Sum).Sum / 1GB
        Write-Host ("AVISO: -LimpiarTemp: {0} entradas de mas de 7 dias borradas; {1:N2} GB -> {2:N2} GB (lo que estaba en uso se queda)." -f $viejos.Count, $tempGB, $despuesGB)
    } else {
        Write-Host "AVISO: para borrar lo de mas de 7 dias (excepto la carpeta 'claude'), relanzar con -LimpiarTemp."
    }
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
$batchDir = Join-Path $workspace "Batch"
$candidatos = @(
    (Join-Path (Join-Path (Join-Path $batchDir $solution) "bin") "Release"),
    (Join-Path (Join-Path (Join-Path (Join-Path $batchDir "Soluciones") $solution) "bin") "Release"),
    (Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $batchDir "Soluciones") $solution) $solution) "bin") "Release")
)
$exePath = $candidatos | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $exePath) {
    # Buscar cualquier bin\Release bajo Batch que contenga EXE con el nombre de la solución
    $found = Get-ChildItem $batchDir -Recurse -Filter "*.exe" -ErrorAction SilentlyContinue |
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
$aisRoot = if ($env:RS_AIS_ROOT) { $env:RS_AIS_ROOT } else { "C:\ais" }
$aisPath = Join-Path (Join-Path (Join-Path $aisRoot $project) "Procesos") "Exes"

Write-Host "Copiando a $aisPath"

if (!(Test-Path $aisPath)) {
    New-Item -ItemType Directory -Path $aisPath -Force | Out-Null
}

# Lo que hay que copiar, con su ruta relativa: es tambien la lista que se verifica despues.
$esperados = @(Get-ChildItem -LiteralPath $exePath -File -Recurse | ForEach-Object {
    @{ origen = $_.FullName; rel = $_.FullName.Substring($exePath.Length).TrimStart('\', '/') }
})

# Borrar SOLO los ficheros que se van a copiar (no limpiar destino completo)
foreach ($e in $esperados) {
    $dst = Join-Path $aisPath $e.rel
    if (Test-Path -LiteralPath $dst) {
        try { Remove-Item -LiteralPath $dst -Force -ErrorAction Stop }
        catch { Write-Host "ERROR: no se pudo borrar $dst antes de copiar: $($_.Exception.Message)" }
    }
}

# try/catch: segun la plataforma, un acceso denegado en Copy-Item corta el script aunque se le pida
# Continue, y entonces no se llegaria a la verificacion. El error se informa y decide el hash.
try { Copy-Item (Join-Path $exePath "*") $aisPath -Recurse -Force -ErrorAction Stop }
catch { Write-Host "ERROR: la copia a $aisPath fallo: $($_.Exception.Message)" }

# El codigo de salida de Copy-Item no lo dice todo: se compara cada fichero por hash.
$fallos = @()
foreach ($e in $esperados) {
    $dst = Join-Path $aisPath $e.rel
    if (-not (Test-Path -LiteralPath $dst)) { $fallos += "NO COPIADO: $dst"; continue }
    if ((Get-FileHash -LiteralPath $e.origen).Hash -ne (Get-FileHash -LiteralPath $dst).Hash) { $fallos += "HASH DISTINTO: $dst" }
}
if ($fallos.Count -gt 0) {
    $fallos | ForEach-Object { Write-Host "ERROR: $_" }
    Write-Host "ERROR: la copia a $aisPath no se completo ($($fallos.Count) de $($esperados.Count) ficheros): el despliegue NO es valido"
    exit 1
}
Write-Host "OK — $($esperados.Count) ficheros copiados a $aisPath y verificados por hash"
