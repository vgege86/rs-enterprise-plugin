# Funciones puras de la integración Mantis (dot-sourceable, sin red).
# Patrón: hooks/lib-dbconfig.ps1. El token NUNCA se emite: usar Protect-MantisToken.

# Cripto de secretos (Unprotect-RsSecret): el token puede venir cifrado con DPAPI (enc:<base64>).
. (Join-Path $PSScriptRoot "lib-crypto.ps1")
# Test-RsScriptDesarrollo: lo de scripts\desarrollo\ no se adjunta a una tarea.
. (Join-Path $PSScriptRoot "lib-entrega.ps1")

function Get-MantisCreds {
    param([string]$Path)
    if (-not (Test-Path $Path)) {
        throw "Credenciales no encontradas: $Path. Crea el fichero con { baseUrl, token } (ver references/mantis.md)."
    }
    try { $c = Get-Content -Raw -Path $Path -Encoding UTF8 | ConvertFrom-Json }
    catch { throw "No se pudo parsear $Path como JSON." }
    $baseUrl = ("$($c.baseUrl)").TrimEnd('/')
    $token   = Unprotect-RsSecret "$($c.token)"
    if (-not $baseUrl -or -not $token) {
        throw "Credenciales incompletas en $Path (se requieren baseUrl, token)."
    }
    return @{ baseUrl = $baseUrl; token = $token }
}

function Protect-MantisToken {
    param([string]$Text, [string]$Token)
    if (-not $Token) { return $Text }
    return $Text.Replace($Token, "***")
}

# Calcula el tramo de la cadena ordenada de estados a recorrer (uno a uno) para ir
# de $Current a $Target, sin saltos. Devuelve SIEMPRE un array (incluso de 0 o 1 elemento).
function Get-MantisAdvancePath {
    param([string[]]$Chain, [string]$Current, [string]$Target)
    $ci = [array]::IndexOf($Chain, $Current)
    $ti = [array]::IndexOf($Chain, $Target)
    if ($ci -lt 0) { throw "Estado actual '$Current' no está en la cadena de transición." }
    if ($ti -lt 0) { throw "Estado destino '$Target' no está en la cadena de transición." }
    if ($ti -lt $ci) { throw "No se puede retroceder de '$Current' a '$Target' (el protocolo solo avanza)." }
    if ($ti -eq $ci) { $result = @() } else { $result = @($Chain[($ci + 1)..$ti]) }
    # ,$result (comma unario) evita que PowerShell "desenrolle" un array de 1 elemento al
    # devolverlo por la pipeline: sin esto, la llamadora recibiría un string suelto, no un array.
    # ⛔ CONTRATO DE CONSUMO: asignar el resultado TAL CUAL (`$path = Get-MantisAdvancePath ...`).
    # NO envolver con @( ) — sobre una función que ya emite el array vía comma unario, @( ) NO
    # aplana: recoge el array como UN solo objeto y lo anida (`@(...).Count` == 1 siempre, incluso
    # para 0 o 3 pasos). En `advance` eso mandaba `status.name` como array y Mantis devolvía HTTP
    # 500, además de saltarse los pasos intermedios. Regresión cubierta en tests/Mantis.Tests.ps1.
    return ,$result
}

function New-MantisRequest {
    param(
        [string]$BaseUrl,
        [string]$Method,
        [string]$PathAndQuery,
        $BodyObj = $null
    )
    $body = $null
    if ($null -ne $BodyObj) { $body = ConvertTo-Json $BodyObj -Depth 8 -Compress }
    return @{
        Method = $Method
        # index.php: el rewrite .htaccess no está activo en la instancia (verificado en vivo);
        # esta forma funciona con y sin rewrite (más portable).
        Url    = "$BaseUrl/api/rest/index.php$PathAndQuery"
        Body   = $body
    }
}

# ---------------------------------------------------------------------------------------------
# Adjuntos (attach / download). Desde la 3.31.2 `attach` sube JSON con el contenido en base64:
# en una instalacion de cliente el multipart con el campo files[] devolvia siempre HTTP 400
# "Files not provided" (code 29), con uno o con varios ficheros, y la via JSON funciona. Esa
# via responde 200 con el cuerpo VACIO, asi que el exito se comprueba leyendo la issue.
# ---------------------------------------------------------------------------------------------

function Get-MantisAttachPlan {
    <#
    .SYNOPSIS
        Valida la lista de ficheros de `attach` y su tamano total antes de tocar la red.
    .PARAMETER Files
        Rutas separadas por ',' (se acepta ';').
    .PARAMETER MaxBytes
        Maximo de bytes entre todos los ficheros (antes de codificar en base64, que infla ~33%).
    .OUTPUTS
        @{ ok; error; files = @(@{ path; name; bytes }); total }
    #>
    param([string]$Files, [long]$MaxBytes)
    $lista = @("$Files" -split '[,;]' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($lista.Count -eq 0) { return @{ ok = $false; error = "Falta -Files."; files = @(); total = 0 } }

    $ficheros = @(); $total = [long]0
    foreach ($p in $lista) {
        if (Test-RsScriptDesarrollo $p) {
            return @{ ok = $false; files = @(); total = 0
                      error = "No se adjunta nada de scripts\desarrollo\ ni scripts\demos\ (desarrollo / datos de demo, NO entregable): $p" }
        }
        if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
            return @{ ok = $false; error = "Fichero no encontrado: $p"; files = @(); total = 0 }
        }
        $item = Get-Item -LiteralPath $p
        $ficheros += @{ path = $item.FullName; name = $item.Name; bytes = [long]$item.Length }
        $total += $item.Length
    }
    if ($total -gt $MaxBytes) {
        $detalle = ($ficheros | ForEach-Object { "$($_.name) ($($_.bytes) bytes)" }) -join ", "
        return @{ ok = $false; files = $ficheros; total = $total
                  error = "Los ficheros suman $total bytes y el maximo por llamada es $MaxBytes (en base64 crecen ~33%): $detalle. Subirlos en varias llamadas o ajustar -MaxAttachBytes." }
    }
    return @{ ok = $true; error = $null; files = $ficheros; total = $total }
}

function New-MantisAttachBody {
    <#
    .SYNOPSIS
        Cuerpo JSON de POST /issues/{id}/files: {"files":[{"name":..., "content":<base64>}]}.
    .PARAMETER Files
        Los `files` de Get-MantisAttachPlan.
    .OUTPUTS
        Cadena JSON.
    #>
    param($Files)
    $lista = @($Files | ForEach-Object {
        @{ name = $_.name; content = [Convert]::ToBase64String([IO.File]::ReadAllBytes($_.path)) }
    })
    return (ConvertTo-Json -InputObject @{ files = $lista } -Depth 4 -Compress)
}

function Compare-MantisAttachments {
    <#
    .SYNOPSIS
        Que ficheros enviados aparecen de verdad en la issue tras el POST.
    .DESCRIPTION
        Solo cuentan los adjuntos NUEVOS (id que no estaba antes): si la issue ya tenia un
        fichero con el mismo nombre, compararlo solo por nombre daria por subido uno que no ha
        entrado. Cada adjunto nuevo casa con un unico fichero enviado.
    .PARAMETER Sent
        Nombres de los ficheros enviados.
    .PARAMETER Before
        `attachments` de la issue antes del POST.
    .PARAMETER After
        `attachments` de la issue despues del POST.
    .OUTPUTS
        @{ attached = @(nombres confirmados); missing = @(nombres que no aparecen) }
    #>
    param([string[]]$Sent, $Before, $After)
    $idsAntes = @($Before | Where-Object { $_ } | ForEach-Object { "$($_.id)" })
    $nuevos = [System.Collections.ArrayList]@($After | Where-Object { $_ -and ($idsAntes -notcontains "$($_.id)") })
    $attached = @(); $missing = @()
    foreach ($nombre in $Sent) {
        $hit = $nuevos | Where-Object { "$($_.filename)" -ieq $nombre } | Select-Object -First 1
        if ($hit) { $attached += $nombre; $nuevos.Remove($hit) } else { $missing += $nombre }
    }
    return @{ attached = $attached; missing = $missing }
}

function ConvertFrom-MantisDownload {
    <#
    .SYNOPSIS
        Bytes del fichero a partir de la respuesta de GET /issues/{id}/files/{file_id}.
    .DESCRIPTION
        La API REST de MantisBT devuelve un JSON con files[].content en base64. Hasta la
        3.31.1 `download` escribia ese JSON tal cual, como texto, en el fichero de destino. Si la
        respuesta no tiene esa forma se devuelven los bytes recibidos sin tocar.
    .PARAMETER Bytes
        Cuerpo de la respuesta, en bytes.
    .OUTPUTS
        @{ bytes; filename; decoded = $true si venia en base64 }
    #>
    param([byte[]]$Bytes)
    try {
        $texto = [Text.Encoding]::UTF8.GetString($Bytes).TrimStart([char]0xFEFF)
        if ($texto.TrimStart().StartsWith('{')) {
            $json = $texto | ConvertFrom-Json
            $f = @($json.files)[0]
            if ($f -and $f.content) {
                return @{ bytes = [Convert]::FromBase64String("$($f.content)"); filename = "$($f.filename)"; decoded = $true }
            }
        }
    } catch { }
    return @{ bytes = $Bytes; filename = $null; decoded = $false }
}
