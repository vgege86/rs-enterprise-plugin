<#
    Tests Pester de hooks/commit-guard.ps1: en un workspace RS ningun commit lleva atribucion a
    Claude en el mensaje (Co-Authored-By, Generated with Claude Code, enlace de sesion).

    POR QUE EXISTE. El trailer no lo pide el plugin: lo anade Claude Code por defecto al hacer un
    commit. /rs-commit debe commitear exactamente el mensaje que confirmo la persona.

    El workspace RS se fija con $env:RS_WORKSPACE_MATCH (override documentado del hook) para no
    depender de la deteccion por carpetas con '\' en Linux.

    Ejecutar: pwsh -NoProfile -Command "Invoke-Pester tests/CommitGuard.Tests.ps1"
#>

BeforeAll {
    $script:g = Join-Path $PSScriptRoot "../hooks/commit-guard.ps1"
    $script:ws = Join-Path $TestDrive "ws-rs"
    $script:otro = Join-Path $TestDrive "otro-repo"
    New-Item -ItemType Directory -Path $script:ws, $script:otro -Force | Out-Null

    function Invoke-Guarda {
        param([string]$Comando, [string]$Cwd = $script:ws)
        $evento = @{ cwd = $Cwd; tool_input = @{ command = $Comando } } | ConvertTo-Json -Depth 5 -Compress
        $env:RS_WORKSPACE_MATCH = 'ws-rs'
        try { $evento | & pwsh -NoProfile -File $script:g 2>$null | Out-Null; return $LASTEXITCODE }
        finally { Remove-Item Env:RS_WORKSPACE_MATCH -ErrorAction SilentlyContinue }
    }
}

Describe "commit-guard.ps1" {
    It "bloquea git commit -m con Co-Authored-By de Claude (heredoc)" {
        $cmd = "git -C ws commit -m `"`$(cat <<'EOF'`nfix(BusIN): valida longitud`n`nCo-Authored-By: Claude Opus 5 <noreply@anthropic.com>`nEOF`n)`" -- a.cs"
        Invoke-Guarda $cmd | Should -Be 2
    }

    It "bloquea 'Generated with Claude Code' y enlaces de sesion" {
        Invoke-Guarda 'git commit -m "feat: x" -m "Generated with [Claude Code](https://claude.com/claude-code)"' | Should -Be 2
        Invoke-Guarda 'git commit -m "feat: x" -m "Claude-Session: https://claude.ai/code/session_abc"' | Should -Be 2
    }

    It "bloquea svn commit y TortoiseProc /logmsg" {
        Invoke-Guarda 'svn commit --depth empty a.cs -m "fix: x`nCo-Authored-By: Claude <noreply@anthropic.com>"' | Should -Be 2
        Invoke-Guarda '& "C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe" /command:commit /path:"a.cs" /logmsg:"fix Co-Authored-By: Claude"' | Should -Be 2
    }

    It "lee el mensaje del fichero de -F" {
        $f = Join-Path $script:ws "msg.txt"
        "fix: x`n`nCo-Authored-By: Claude Opus 5 <noreply@anthropic.com>" | Set-Content -LiteralPath $f -Encoding UTF8
        Invoke-Guarda "git commit -F msg.txt -- a.cs" | Should -Be 2
        "fix: x" | Set-Content -LiteralPath $f -Encoding UTF8
        Invoke-Guarda "git commit -F msg.txt -- a.cs" | Should -Be 0
    }

    It "deja pasar un commit con el mensaje limpio" {
        Invoke-Guarda 'git -C ws commit -m "fix(BusIN): valida longitud del campo NOMBRE" -- a.cs' | Should -Be 0
        Invoke-Guarda 'svn commit --depth empty a.cs -m "fix: x"' | Should -Be 0
    }

    It "no actua si no es un commit (git log que muestra trailers)" {
        Invoke-Guarda 'git log --grep "Co-Authored-By: Claude"' | Should -Be 0
    }

    It "no actua fuera de un workspace RS" {
        Invoke-Guarda 'git commit -m "x" -m "Co-Authored-By: Claude <noreply@anthropic.com>"' -Cwd $script:otro | Should -Be 0
    }

    It "evento no parseable -> no bloquea" {
        'no es json' | & pwsh -NoProfile -File $script:g 2>$null | Out-Null
        $LASTEXITCODE | Should -Be 0
    }
}
