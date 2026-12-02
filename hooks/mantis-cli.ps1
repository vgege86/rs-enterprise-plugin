# Cliente REST autónomo de MantisBT (2.x). JSON in/out. Llamado por la skill rs-mantis vía Bash.
# NO usa el MCP rs-workspace (esquiva el FP de CrowdStrike). El token nunca se emite.
param(
    [Parameter(Mandatory = $true)][string]$Command,
    [int]$Id,
    [int]$Project,
    [int]$PageSize = 50,
    [string]$Category,
    [string]$Summary,
    [string]$Description,
    [string]$Priority,
    [string]$Severity,
    [string]$Tags,
    [int]$Handler,
    [string]$Status,
    [string]$To,
    [string]$Chain,
    [string]$HandlerStatus = "assigned",
    [string]$Text,
    [string]$Files,
    [int]$FileId,
    [string]$Out,
    [long]$MaxAttachBytes = 5MB,
    [string]$CredPath = (Join-Path $env:USERPROFILE ".claude\rs-mantis-credentials.json")
)

$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12   # PS 5.1 negocia TLS antiguo por defecto
. (Join-Path $PSScriptRoot "lib-mantis.ps1")

function Emit($obj)   { $obj | ConvertTo-Json -Depth 12 -Compress; }
function Fail($msg)   { Emit @{ success = $false; error = "$msg" }; exit 1 }

# Ejecutor HTTP (toca red; cubierto en verificación con token real, no en Pester).
# -AsBytes: devuelve tambien el cuerpo en bytes (download: un adjunto binario no sobrevive a
# ReadAsStringAsync).
function Invoke-MantisHttp {
    param($Req, [string]$Token, [switch]$AsBytes)
    Add-Type -AssemblyName System.Net.Http -ErrorAction SilentlyContinue
    $client = New-Object System.Net.Http.HttpClient
    try {
        $client.DefaultRequestHeaders.Add("Authorization", $Token)
        $msg = New-Object System.Net.Http.HttpRequestMessage((New-Object System.Net.Http.HttpMethod($Req.Method)), $Req.Url)
        if ($Req.Body) {
            $msg.Content = New-Object System.Net.Http.StringContent($Req.Body, [Text.Encoding]::UTF8, "application/json")
        }
        $resp = $client.SendAsync($msg).GetAwaiter().GetResult()
        if ($AsBytes) {
            $bytes = $resp.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
            return @{ ok = $resp.IsSuccessStatusCode; status = [int]$resp.StatusCode; bytes = $bytes
                      body = [Text.Encoding]::UTF8.GetString($bytes) }
        }
        $body = $resp.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        return @{ ok = $resp.IsSuccessStatusCode; status = [int]$resp.StatusCode; body = $body }
    } catch {
        return @{ ok = $false; status = 0; body = $_.Exception.Message }
    } finally { $client.Dispose() }
}

# PATCH con pausa previa + reintentos. La instancia (soporte.ais-int.net/mantis) devuelve HTTP 500
# ante PATCH consecutivos rápidos al mismo /issues/{id}: uno aislado funciona, dos seguidos fallan.
# Verificado: con ~800ms de pausa + retry pasa toda la cadena new→acknowledged→assigned→confirmed.
# El Start-Sleep va ANTES de cada intento → cubre a la vez la pausa entre PATCH sucesivos y la de
# después del GET inicial de estado (el primer PATCH ya espera). Detalle en references/mantis.md.
function Invoke-MantisPatchRetry {
    param($BaseUrl, [string]$PathAndQuery, $BodyObj, [string]$Token, [int]$Attempts = 3, [int]$DelayMs = 800)
    $r = $null
    $delay = $DelayMs
    for ($i = 1; $i -le $Attempts; $i++) {
        Start-Sleep -Milliseconds $delay
        $r = Invoke-MantisHttp (New-MantisRequest $BaseUrl "PATCH" $PathAndQuery $BodyObj) $Token
        if ($r.ok) { return $r }
        $delay = $delay * 2   # backoff para el siguiente intento (solo si queda alguno)
    }
    return $r
}

# Validar el comando antes de resolver credenciales (guarda pura, sin red ni fichero).
$validCommands = @("projects", "get", "list", "create", "transition", "comment", "attach", "download", "me", "advance", "assign")
if ($validCommands -notcontains $Command.ToLower()) {
    Fail "Comando desconocido: $Command. Válidos: $($validCommands -join ', ')."
}

# Validar args obligatorios por comando (guarda pura, antes de credenciales/red).
switch ($Command.ToLower()) {
    "get"    { if (-not $Id)      { Fail "Falta -Id." } }
    "list"   { if (-not $Project) { Fail "Falta -Project." } }
    "create" {
        if (-not $Project)     { Fail "Falta -Project." }
        if (-not $Summary)     { Fail "Falta -Summary (resumen de la issue)." }
        if (-not $Description) { Fail "Falta -Description." }
        if (-not $Category)    { Fail "Falta -Category." }
    }
    "transition" {
        if (-not $Id)     { Fail "Falta -Id." }
        if (-not $Status) { Fail "Falta -Status (nombre del estado destino)." }
    }
    "comment" {
        if (-not $Id)   { Fail "Falta -Id." }
        if (-not $Text) { Fail "Falta -Text (texto del comentario)." }
    }
    "attach" {
        if (-not $Id)    { Fail "Falta -Id." }
        if (-not $Files) { Fail "Falta -Files." }
        # Existencia y tamano total ANTES de la red: un exceso daba un 400 opaco del servidor.
        $attachPlan = Get-MantisAttachPlan -Files $Files -MaxBytes $MaxAttachBytes
        if (-not $attachPlan.ok) { Fail $attachPlan.error }
    }
    "download" {
        if (-not $Id)     { Fail "Falta -Id." }
        if (-not $FileId) { Fail "Falta -FileId." }
        if (-not $Out)    { Fail "Falta -Out (ruta destino)." }
    }
    "advance" {
        if (-not $Id)    { Fail "Falta -Id." }
        if (-not $To)    { Fail "Falta -To (estado destino)." }
        if (-not $Chain) { Fail "Falta -Chain (cadena ordenada de estados, coma-separada)." }
    }
    "assign" {
        if (-not $Id)      { Fail "Falta -Id." }
        if (-not $Handler) { Fail "Falta -Handler (id del usuario al que asignar)." }
    }
}

# Resolver credenciales (falla limpio antes de tocar red).
try { $cred = Get-MantisCreds $CredPath } catch { Fail $_.Exception.Message }

function Get-Json($req) {
    $r = Invoke-MantisHttp $req $cred.token
    if (-not $r.ok) { Fail (Protect-MantisToken "HTTP $($r.status). $($r.body)" $cred.token) }
    if ([string]::IsNullOrWhiteSpace($r.body)) { return $null }
    try { return ($r.body | ConvertFrom-Json) } catch { return $r.body }
}

switch ($Command.ToLower()) {
    "projects" {
        $data = Get-Json (New-MantisRequest $cred.baseUrl "GET" "/projects")
        Emit @{ success = $true; projects = $data.projects }
    }
    "me" {
        $data = Get-Json (New-MantisRequest $cred.baseUrl "GET" "/users/me")
        Emit @{ success = $true; id = $data.id; name = $data.name; real_name = $data.real_name }
    }
    "get" {
        $data = Get-Json (New-MantisRequest $cred.baseUrl "GET" "/issues/$Id")
        Emit @{ success = $true; issue = $data.issues[0] }
    }
    "list" {
        $data = Get-Json (New-MantisRequest $cred.baseUrl "GET" "/issues?project_id=$Project&page_size=$PageSize")
        # Proyecta a lo mínimo que la skill usa para elegir (id — resumen (estado)). Las issues
        # completas (historial, custom_fields, notas, relaciones) inflan el contexto ~10x sin uso.
        $slim = @($data.issues | ForEach-Object { @{ id = $_.id; summary = $_.summary; status = $_.status } })
        Emit @{ success = $true; issues = $slim }
    }
    "create" {
        $bodyObj = @{
            summary     = $Summary
            description = $Description
            project     = @{ id = $Project }
            category    = @{ name = $Category }
        }
        # Valores por defecto del proyecto (defaults de .mantis-dev-config.json). Aditivos: sin
        # estos flags el body es exactamente el de antes, y Mantis aplica los suyos.
        if ($Priority) { $bodyObj.priority = @{ name = $Priority } }
        if ($Severity) { $bodyObj.severity = @{ name = $Severity } }
        if ($Tags) {
            $lista = @($Tags -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ } |
                       ForEach-Object { @{ name = $_ } })
            if ($lista.Count -gt 0) { $bodyObj.tags = $lista }
        }
        # Alta SIN handler: Mantis puede rechazar un handler en estado 'new'. El handler se fija
        # después con un PATCH (verificado 200 sobre issue existente), reutilizando pausa+retry.
        $data  = Get-Json (New-MantisRequest $cred.baseUrl "POST" "/issues" $bodyObj)
        $newId = $data.issue.id
        if ($Handler) {
            $r = Invoke-MantisPatchRetry $cred.baseUrl "/issues/$newId" @{ handler = @{ id = $Handler } } $cred.token
            if (-not $r.ok) {
                Fail (Protect-MantisToken "issue #$newId creada pero no se pudo asignar el handler (HTTP $($r.status)) tras reintentos. $($r.body)" $cred.token)
            }
        }
        # No se hace eco de la issue completa: la skill solo usa el id (y el handler ya resuelto).
        Emit @{ success = $true; id = $newId; handler = $Handler }
    }
    "transition" {
        $data = Get-Json (New-MantisRequest $cred.baseUrl "PATCH" "/issues/$Id" @{ status = @{ name = $Status } })
        Emit @{ success = $true; id = $Id; status = $Status }
    }
    "comment" {
        $null = Get-Json (New-MantisRequest $cred.baseUrl "POST" "/issues/$Id/notes" @{ text = $Text })
        Emit @{ success = $true; id = $Id }
    }
    "attach" {
        # JSON + base64 (lib-mantis.ps1). La respuesta es 200 con cuerpo VACIO: no confirma nada,
        # asi que se compara la issue antes y despues y solo cuentan los adjuntos NUEVOS.
        $antes = Get-Json (New-MantisRequest $cred.baseUrl "GET" "/issues/$Id")
        $adjuntosAntes = @($antes.issues[0].attachments)

        $req = @{ Method = "POST"; Url = "$($cred.baseUrl)/api/rest/index.php/issues/$Id/files"
                  Body = (New-MantisAttachBody $attachPlan.files) }
        $r = Invoke-MantisHttp $req $cred.token
        if (-not $r.ok) { Fail (Protect-MantisToken "HTTP $($r.status). $($r.body)" $cred.token) }

        $v = Invoke-MantisHttp (New-MantisRequest $cred.baseUrl "GET" "/issues/$Id") $cred.token
        if (-not $v.ok) {
            Fail (Protect-MantisToken "subida enviada (HTTP $($r.status)) pero no se pudo comprobar la issue (HTTP $($v.status)): revisar los adjuntos a mano. $($v.body)" $cred.token)
        }
        $despues = $v.body | ConvertFrom-Json
        $enviados = @($attachPlan.files | ForEach-Object { $_.name })
        $cmp = Compare-MantisAttachments -Sent $enviados -Before $adjuntosAntes -After @($despues.issues[0].attachments)
        if ($cmp.missing.Count -gt 0) {
            Emit @{ success = $false; id = $Id; attached = @($cmp.attached); count = $cmp.attached.Count
                    missing = @($cmp.missing)
                    error = "Mantis respondio HTTP $($r.status) pero estos ficheros no aparecen en la issue: $($cmp.missing -join ', ')" }
            exit 1
        }
        Emit @{ success = $true; id = $Id; attached = @($cmp.attached); count = $cmp.attached.Count }
    }
    "download" {
        $r = Invoke-MantisHttp (New-MantisRequest $cred.baseUrl "GET" "/issues/$Id/files/$FileId") $cred.token -AsBytes
        if (-not $r.ok) { Fail (Protect-MantisToken "HTTP $($r.status). $($r.body)" $cred.token) }
        # El JSON de Mantis trae el fichero en base64 (files[].content); antes se escribia el JSON.
        $d = ConvertFrom-MantisDownload -Bytes $r.bytes
        $destino = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Out)
        [IO.File]::WriteAllBytes($destino, $d.bytes)
        Emit @{ success = $true; id = $Id; file = $destino; bytes = $d.bytes.Length; decoded = $d.decoded }
    }
    "advance" {
        $cur = (Get-Json (New-MantisRequest $cred.baseUrl "GET" "/issues/$Id")).issues[0].status.name
        $chainArr = @($Chain -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        # ⛔ SIN @( ): Get-MantisAdvancePath ya devuelve array (comma unario). Envolverlo colapsa el
        # tramo entero en UN elemento anidado → un solo PATCH con status.name como array → HTTP 500.
        try { $path = Get-MantisAdvancePath $chainArr $cur $To } catch { Fail (Protect-MantisToken $_.Exception.Message $cred.token) }
        if ($path.Count -eq 0) {
            Emit @{ success = $true; id = $Id; from = $cur; applied = @(); to = $cur; note = "ya en el estado destino" }
        } else {
            $applied = @()
            foreach ($step in $path) {
                $body = @{ status = @{ name = $step } }
                if ($Handler -and $step -eq $HandlerStatus) { $body.handler = @{ id = $Handler } }
                # Pausa (~800ms) + retry: la instancia da 500 ante PATCH rápidos seguidos al mismo
                # issue. El Start-Sleep del helper aplica también tras el GET inicial de estado.
                $r = Invoke-MantisPatchRetry $cred.baseUrl "/issues/$Id" $body $cred.token
                if (-not $r.ok) { Fail (Protect-MantisToken "advance: paso a '$step' falló (HTTP $($r.status)) tras reintentos. Aplicados: $($applied -join ', '). $($r.body)" $cred.token) }
                $applied += $step
            }
            Emit @{ success = $true; id = $Id; from = $cur; applied = $applied; to = $To }
        }
    }
    "assign" {
        # Fija el handler de una issue existente (PATCH {handler:{id}}) con pausa+retry.
        $r = Invoke-MantisPatchRetry $cred.baseUrl "/issues/$Id" @{ handler = @{ id = $Handler } } $cred.token
        if (-not $r.ok) { Fail (Protect-MantisToken "assign: no se pudo asignar el handler (HTTP $($r.status)) tras reintentos. $($r.body)" $cred.token) }
        Emit @{ success = $true; id = $Id; handler = $Handler }
    }
    default { Fail "Comando aún no implementado: $Command." }
}
exit 0
