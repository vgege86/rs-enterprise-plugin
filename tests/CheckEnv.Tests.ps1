<#
    Tests Pester de dos comprobaciones de hooks/check-env.ps1 (/rs-env), desde 3.32.0.

    POR QUE EXISTEN. Desde la 3.27.0 el historial va en executions\history\<desarrollador>.json, y
    aun asi en una instalacion de cliente seguia apareciendo el history.json comun con conflictos
    de SVN. El plugin actual no lo escribe: lo escribe una copia antigua. La del perfil ya la
    detectaba /rs-env; la que deja install-to-project.ps1 DENTRO del trunk (.claude\rs-skill-full,
    agentes/comandos rs-*, .mcp.json) no, y si esta versionada la usa todo el equipo.

    ⛔ Las condiciones de -Skip van escritas en cada It: Pester 5 las evalua al descubrir los tests.

    Ejecutar: Invoke-Pester tests/CheckEnv.Tests.ps1
#>

BeforeAll {
    $script:hook = Join-Path $PSScriptRoot "../hooks/check-env.ps1"

    function Get-RsCheck {
        <#
        .SYNOPSIS
            Ejecuta check-env sobre un workspace y devuelve la comprobacion pedida.
        .PARAMETER Ws
            Workspace.
        .PARAMETER Nombre
            Nombre de la comprobacion (campo Check).
        #>
        param([string]$Ws, [string]$Nombre)
        $out = & $script:hook $Ws "ProyectoPrueba" | ConvertFrom-Json
        return @($out.checks | Where-Object { $_.Check -eq $Nombre })[0]
    }

    function New-RsWsGit {
        <#
        .SYNOPSIS
            Workspace Git con executions\history.json (y opcionalmente dashboard.html) commiteados.
        .PARAMETER ConDashboard
            Versionar tambien executions\dashboard.html.
        .OUTPUTS
            Ruta del workspace.
        #>
        param([switch]$ConDashboard)
        $ws = Join-Path $TestDrive ("ws_" + [Guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path (Join-Path $ws "executions") -Force | Out-Null
        & git -C $ws init -q
        & git -C $ws config user.email "t@t"
        & git -C $ws config user.name "t"
        Set-Content -LiteralPath (Join-Path $ws "executions/history.json") -Value "[]"
        if ($ConDashboard) { Set-Content -LiteralPath (Join-Path $ws "executions/dashboard.html") -Value "<html/>" }
        & git -C $ws add -A
        & git -C $ws commit -q -m init
        return $ws
    }
}

Describe "check-env.ps1 copia del plugin en el workspace" {

    It "un workspace limpio da OK" {
        $ws = Join-Path $TestDrive "limpio"
        New-Item -ItemType Directory -Path $ws -Force | Out-Null
        (Get-RsCheck $ws "Copia del plugin en el workspace").Status | Should -Be "OK"
    }

    It "detecta .claude\rs-skill-full, agentes rs-* y un .mcp.json con rs-workspace" {
        $ws = Join-Path $TestDrive "con-copia"
        New-Item -ItemType Directory -Path (Join-Path $ws ".claude/rs-skill-full") -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $ws ".claude/agents") -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $ws ".claude/agents/rs-editor-core.md") -Value "viejo"
        '{ "mcpServers": { "rs-workspace": { "command": "python", "args": ["x"] } } }' |
            Set-Content -LiteralPath (Join-Path $ws ".mcp.json")
        $c = Get-RsCheck $ws "Copia del plugin en el workspace"
        $c.Status | Should -Be "FAIL"
        $c.Detail | Should -Match "rs-skill-full"
        $c.Detail | Should -Match "agents rs-\*\.md"
        $c.Detail | Should -Match "\.mcp\.json registra 'rs-workspace'"
    }
}

Describe "check-env.ps1 historial compartido" {

    It "history.json versionado pero sin tocar: WARN con los pasos para retirarlo" -Skip:(-not (Get-Command git -ErrorAction SilentlyContinue)) {
        $ws = New-RsWsGit
        $c = Get-RsCheck $ws "Historial compartido"
        $c.Status | Should -Be "WARN"
        $c.Detail | Should -Match "svn delete --keep-local"
    }

    It "history.json MODIFICADO en este equipo: FAIL, aqui corre una copia antigua" -Skip:(-not (Get-Command git -ErrorAction SilentlyContinue)) {
        $ws = New-RsWsGit
        Set-Content -LiteralPath (Join-Path $ws "executions/history.json") -Value '[{"id":"x"}]'
        $c = Get-RsCheck $ws "Historial compartido"
        $c.Status | Should -Be "FAIL"
        $c.Detail | Should -Match "MODIFICADO en este equipo"
    }

    It "dashboard.html versionado tambien se avisa" -Skip:(-not (Get-Command git -ErrorAction SilentlyContinue)) {
        $ws = New-RsWsGit -ConDashboard
        (Get-RsCheck $ws "Historial compartido").Detail | Should -Match "dashboard\.html esta versionado"
    }

    It "sin history.json comun ni HTML versionado: OK" {
        $ws = Join-Path $TestDrive "sin-historial"
        New-Item -ItemType Directory -Path (Join-Path $ws "executions/history") -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $ws "executions/history/ana.json") -Value "[]"
        (Get-RsCheck $ws "Historial compartido").Status | Should -Be "OK"
    }
}
