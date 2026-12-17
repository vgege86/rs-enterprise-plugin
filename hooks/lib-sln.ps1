<#
.SYNOPSIS
    Lectura ÚNICA de los proyectos de una solución, en sus dos formatos: .sln (texto clásico) y
    .slnx (XML, Visual Studio 2022 17.13+ / SDK de .NET 9.0.200+). Librería: dot-sourcear, no se
    invoca sola.

.DESCRIPTION
    ⛔ POR QUÉ EXISTE. Cada hook que necesitaba los proyectos de una solución tenía su propia
    expresión regular sobre las líneas `Project("{...}") = "Nombre", "ruta.csproj", ...` del .sln
    de texto. Un .slnx es XML (`<Solution><Project Path="ruta.csproj" /></Solution>`): con esas
    regex salían 0 proyectos, el scope del pipeline quedaba vacío y compile_check/run_tests no
    sabían qué compilador usar. Ahora todos leen de aquí.

    Consumidores: parse-sln.ps1, lib-msbuild.ps1 (Get-RsProyectosSln), test-runner-check.ps1,
    scan-aspx.ps1, map-dependencies.ps1.

    Soporte de .slnx por herramienta (Test-RsSlnxSoportado): MSBuild 17.13 o superior y SDK de
    .NET 9.0.200 o superior. Por debajo, el build no lo abre: es un problema de entorno, no del código.
#>

$script:RsSlnExtensiones = @('.sln', '.slnx')

# ¿Es una ruta de solución (.sln o .slnx)?
function Test-RsRutaSolucion {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    return $script:RsSlnExtensiones -contains ([System.IO.Path]::GetExtension($Path).ToLowerInvariant())
}

# ¿Es un .slnx?
function Test-RsSlnx {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    return ([System.IO.Path]::GetExtension($Path).ToLowerInvariant() -eq '.slnx')
}

# ---------------------------------------------------------------------------------------------------
# Proyectos declarados en la solución → [pscustomobject]@{ name; path (absoluta, normalizada); rel; ext }
# ext = '.csproj' | '.vbproj' | '.vdproj' | otra. Las carpetas de solución no son proyectos.
# Lanza si un .slnx no es XML válido: quien llama decide si eso es error o "sin proyectos".
# Se devuelve SIN la coma unaria: los llamantes recogen con @(...). Con `return ,@(...)` + `@(...)`
# el resultado queda anidado (un array cuyo único elemento es el array de entradas) y los
# Where-Object posteriores comparan arrays en vez de entradas.
# ---------------------------------------------------------------------------------------------------
function Get-RsSolucionEntradas {
    param([Parameter(Mandatory=$true)][string]$SlnPath)

    $slnDir   = Split-Path -Parent $SlnPath
    $entradas = @()

    if (Test-RsSlnx $SlnPath) {
        $texto = Get-Content -LiteralPath $SlnPath -Encoding UTF8 -Raw
        $xml = New-Object System.Xml.XmlDocument
        $xml.LoadXml($texto)
        foreach ($nodo in @($xml.SelectNodes('//*[local-name()="Project"]'))) {
            $rel = "$($nodo.GetAttribute('Path'))".Trim()
            if (-not $rel) { continue }
            $nombre = "$($nodo.GetAttribute('DisplayName'))".Trim()
            if (-not $nombre) { $nombre = [System.IO.Path]::GetFileNameWithoutExtension($rel) }
            $entradas += [pscustomobject]@{ name = $nombre; rel = $rel.Replace('/', '\'); ext = [System.IO.Path]::GetExtension($rel).ToLowerInvariant() }
        }
    }
    else {
        foreach ($linea in (Get-Content -LiteralPath $SlnPath -Encoding UTF8)) {
            if ($linea -notmatch 'Project\([^)]+\)\s*=\s*"([^"]+)",\s*"([^"]+)"') { continue }
            $rel = $Matches[2].Trim()
            $ext = [System.IO.Path]::GetExtension($rel).ToLowerInvariant()
            # Las carpetas de solución usan el nombre como "ruta" (sin extensión de proyecto).
            if (-not $ext) { continue }
            $entradas += [pscustomobject]@{ name = $Matches[1].Trim(); rel = $rel.Replace('/', '\'); ext = $ext }
        }
    }

    foreach ($e in $entradas) {
        # GetFullPath normaliza los "..\" — Join-Path solo concatena y dejaría rutas sin resolver.
        $e | Add-Member -NotePropertyName path -NotePropertyValue ([System.IO.Path]::GetFullPath((Join-Path $slnDir $e.rel)))
    }
    return $entradas
}

# ---------------------------------------------------------------------------------------------------
# ¿Puede esta herramienta abrir un .slnx? Pura: se prueba sin Visual Studio.
#   Herramienta 'msbuild' → versión de MSBuild.exe (FileVersion), mínimo 17.13.
#   Herramienta 'dotnet'  → salida de `dotnet --version`, mínimo 9.0.200.
# Versión ilegible → $true (no se bloquea por no saber leerla; que el build dé el error real).
# ---------------------------------------------------------------------------------------------------
function Test-RsSlnxSoportado {
    param(
        [Parameter(Mandatory=$true)][ValidateSet('msbuild','dotnet')][string]$Herramienta,
        [string]$Version
    )
    $limpia = "$Version" -replace '[^\d\.].*$', ''
    try { $v = [version]$limpia } catch { return $true }
    if ($Herramienta -eq 'msbuild') { return $v -ge [version]'17.13' }
    return $v -ge [version]'9.0.200'
}

# ---------------------------------------------------------------------------------------------------
# Hooks de entrega (3.35.0): localizar la solución por nombre y comprobar la herramienta.
# Devuelven [pscustomobject]@{ path; error }: el hook decide cómo informar y si sigue.
# ---------------------------------------------------------------------------------------------------

# <Nombre>.sln o <Nombre>.slnx dentro de $Carpeta. Si $Nombre ya trae extensión, solo esa. Si existen
# las DOS, error: una entrega no elige sola qué solución compila (pueden declarar proyectos distintos).
function Resolve-RsSolucion {
    param([Parameter(Mandatory=$true)][string]$Carpeta, [Parameter(Mandatory=$true)][string]$Nombre)

    if (Test-RsRutaSolucion $Nombre) {
        $ruta = Join-Path $Carpeta $Nombre
        if (Test-Path -LiteralPath $ruta) { return [pscustomobject]@{ path = $ruta; error = $null } }
        return [pscustomobject]@{ path = $null; error = "solución no encontrada: $ruta" }
    }
    $candidatas = @($script:RsSlnExtensiones | ForEach-Object { Join-Path $Carpeta "$Nombre$_" } |
                    Where-Object { Test-Path -LiteralPath $_ })
    if ($candidatas.Count -eq 1) { return [pscustomobject]@{ path = $candidatas[0]; error = $null } }
    if ($candidatas.Count -gt 1) {
        return [pscustomobject]@{ path = $null; error = "hay dos soluciones con el mismo nombre ($($candidatas -join ' y ')): " +
            "indica cuál con la extensión ('$Nombre.sln' o '$Nombre.slnx') o retira la que ya no se usa" }
    }
    return [pscustomobject]@{ path = $null; error = "solución no encontrada: $(Join-Path $Carpeta "$Nombre.sln") (ni .slnx)" }
}

# Primera solución (.sln o .slnx) bajo $Carpeta, recursivo (carpetas de módulos del ServiceManager,
# donde la solución puede llamarse distinto que la carpeta). Mismo error si la elegida tiene gemela.
function Find-RsSolucionEnCarpeta {
    param([Parameter(Mandatory=$true)][string]$Carpeta)

    $primera = Get-ChildItem -LiteralPath $Carpeta -Filter '*.sln*' -File -Recurse -ErrorAction SilentlyContinue |
               Where-Object { Test-RsRutaSolucion $_.FullName } | Select-Object -First 1
    if (-not $primera) { return [pscustomobject]@{ path = $null; error = "no hay .sln ni .slnx en $Carpeta" } }
    return Resolve-RsSolucion -Carpeta $primera.DirectoryName -Nombre $primera.BaseName
}

# .csproj de la solución que existen en disco, sin repetir (rutas absolutas).
function Get-RsSolucionCsproj {
    param([Parameter(Mandatory=$true)][string]$SlnPath)
    $salida = @()
    foreach ($e in @(Get-RsSolucionEntradas -SlnPath $SlnPath)) {
        if ($e.ext -eq '.csproj' -and (Test-Path -LiteralPath $e.path) -and ($salida -notcontains $e.path)) { $salida += $e.path }
    }
    return $salida
}

# Mensaje de error si $SlnPath es .slnx y la herramienta no lo abre; $null si se puede seguir.
# $Ruta = MSBuild.exe (se lee su FileVersion) o el ejecutable dotnet (se ejecuta --version).
function Get-RsErrorSlnx {
    param(
        [Parameter(Mandatory=$true)][string]$SlnPath,
        [Parameter(Mandatory=$true)][ValidateSet('msbuild','dotnet')][string]$Herramienta,
        [string]$Ruta = 'dotnet',
        [string]$Version
    )
    if (-not (Test-RsSlnx $SlnPath)) { return $null }
    if (-not $Version) {
        try {
            if ($Herramienta -eq 'msbuild') { $Version = (Get-Item -LiteralPath $Ruta).VersionInfo.FileVersion }
            else { $Version = (& $Ruta --version 2>$null | Select-Object -First 1) }
        } catch { $Version = $null }
    }
    if (-not $Version -or (Test-RsSlnxSoportado -Herramienta $Herramienta -Version $Version)) { return $null }
    $minimo = if ($Herramienta -eq 'msbuild') { 'MSBuild 17.13 (Visual Studio 2022 17.13)' } else { 'SDK de .NET 9.0.200' }
    return "$SlnPath es .slnx y $Herramienta $Version no sabe abrirla: hace falta $minimo o superior. " +
           "Actualiza Visual Studio / el SDK o usa la .sln equivalente. No se ha compilado nada."
}
