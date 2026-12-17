<#
.SYNOPSIS
    Guarda PreToolUse sobre Bash: en un workspace uCollect/RS, ningún commit (git, svn,
    TortoiseProc/TortoiseGitProc) puede llevar atribución a Claude en el mensaje.

.DESCRIPTION
    ⛔ POR QUÉ EXISTE. El plugin no pide nunca el trailer `Co-Authored-By: Claude ...`: lo añade
    Claude Code por su cuenta cuando el modelo hace un commit (su atribución por defecto, ajuste
    `attribution.commit`). En los repositorios de cliente el mensaje de commit es el que confirmó la
    persona en /rs-commit y nada más. La regla está escrita en agents/rs-commit.md; esta guarda la
    hace cumplir aunque el agente la olvide.

    Bloquea si el mensaje contiene:
      - Co-Authored-By: Claude ...      - ...@anthropic.com (noreply)
      - Generated with [Claude Code]    - Claude-Session: / enlace claude.ai/code/session_
    El mensaje se lee del propio comando (-m, --message, heredoc, /logmsg) y del fichero de -F/--file.

    Solo actúa en workspaces RS (misma detección que skill-trigger.ps1; override con
    $env:RS_WORKSPACE_MATCH). Fuera de ellos no toca nada: la atribución en otros repos es
    decisión de cada uno (ajuste `attribution` de Claude Code).

    GUARDARRAIL, NO CONTROL DE SEGURIDAD: se elude con un script intermedio. Frena el descuido.
    Salida 2 = bloquear (el motivo va por stderr al modelo), 0 = permitir.
#>
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
# Solo por Repair-RsTextoUtf8/Read-RsStdinUtf8 (lectura del evento igual que pii-guard-bash.ps1).
. (Join-Path $PSScriptRoot "lib-pii.ps1")

try {
    $textoEvento = Repair-RsTextoUtf8 ([string]::Join("`n", @($input)))
    if (-not $textoEvento) { $textoEvento = Read-RsStdinUtf8 }
    $evento  = $textoEvento | ConvertFrom-Json
    $comando = "$($evento.tool_input.command)"
    $cwd     = "$($evento.cwd)"
} catch {
    exit 0   # Sin evento parseable no hay nada que bloquear.
}
if (-not $comando) { exit 0 }

# ¿Es un commit? git commit (con opciones globales delante: git -C <ruta> commit), svn commit/ci,
# y el diálogo de commit de TortoiseSVN / TortoiseGit.
$esCommit = ($comando -match '(?i)\bgit(\.exe)?\b[^|;&\r\n]*\bcommit\b') -or
            ($comando -match '(?i)\bsvn(\.exe)?\s+(commit|ci)\b') -or
            ($comando -match '(?i)Tortoise(Git)?Proc(\.exe)?[^|;&\r\n]*/command:commit')
if (-not $esCommit) { exit 0 }

# Solo en workspaces RS (detección estructural, como skill-trigger.ps1).
$esWorkspaceRS = $false
if ($env:RS_WORKSPACE_MATCH) {
    $esWorkspaceRS = $cwd -match $env:RS_WORKSPACE_MATCH
} elseif ($cwd -and (Test-Path -LiteralPath $cwd -ErrorAction SilentlyContinue)) {
    foreach ($marcador in @("Batch\Soluciones", "OnLine\Soluciones", "OnLine\AISServiceManager", "docs\.rs-databases.json")) {
        if (Test-Path -LiteralPath (Join-Path $cwd $marcador) -ErrorAction SilentlyContinue) { $esWorkspaceRS = $true; break }
    }
}
if (-not $esWorkspaceRS) { exit 0 }

# Texto del mensaje: el propio comando más el contenido de los ficheros de -F / --file.
$texto = $comando
foreach ($m in [regex]::Matches($comando, '(?:^|\s)(?:-F|--file)(?:=|\s+)(?:"([^"]+)"|''([^'']+)''|(\S+))')) {
    $ruta = @($m.Groups[1].Value, $m.Groups[2].Value, $m.Groups[3].Value) | Where-Object { $_ } | Select-Object -First 1
    if (-not $ruta -or $ruta -eq '-') { continue }
    if (-not [System.IO.Path]::IsPathRooted($ruta) -and $cwd) { $ruta = Join-Path $cwd $ruta }
    if (Test-Path -LiteralPath $ruta -PathType Leaf -ErrorAction SilentlyContinue) {
        try { $texto += "`n" + (Get-Content -LiteralPath $ruta -Raw -Encoding UTF8 -ErrorAction Stop) } catch { }
    }
}

$patrones = [ordered]@{
    'Co-Authored-By: Claude'   = '(?im)co-authored-by:\s*claude'
    'correo @anthropic.com'    = '(?i)[\w.+-]+@anthropic\.com'
    'Generated with Claude Code' = '(?i)generated\s+with\s+\[?claude\s+code'
    'enlace de sesión de Claude' = '(?i)claude-session:|claude\.ai/code/session_'
}
$hallados = @($patrones.Keys | Where-Object { $texto -match $patrones[$_] })
if ($hallados.Count -eq 0) { exit 0 }

Write-Error @"
BLOQUEADO: el mensaje de commit lleva atribución a Claude ($($hallados -join ', ')).

En este workspace el mensaje de commit es EXACTAMENTE el que la persona confirmó en /rs-commit,
sin líneas añadidas. Repite el commit con ese mensaje y sin trailers (ni Co-Authored-By, ni
'Generated with Claude Code', ni enlaces de sesión). Ver agents/rs-commit.md.
"@
exit 2
