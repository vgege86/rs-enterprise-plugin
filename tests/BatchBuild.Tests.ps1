<#
    Tests Pester de hooks/batch-build.ps1.

    POR QUE EXISTE. Hasta la 3.31.0 el script compilaba con `dotnet build` (en contra de la regla
    de compilar Batch con el MSBuild de Visual Studio) y no miraba el codigo de salida: si la
    compilacion fallaba, copiaba a C:\ais\<Proyecto>\Procesos\Exes los binarios ANTERIORES y
    decia "OK". Aqui se fija que:
      - no llama a dotnet;
      - compila Debug y Release con MSBuild, con -restore;
      - cualquier fallo (sin .sln, sin MSBuild, compilacion rota) sale con exit != 0 sin copiar.

    Sin Visual Studio en la CI, MSBuild es un ejecutable falso (RS_MSBUILD) que registra sus
    argumentos y FALLA en Release: asi se ven los argumentos de las dos pasadas y el script nunca
    llega a escribir en C:\ais.

    ⛔ Las condiciones de -Skip van escritas en cada It: Pester 5 las evalua al DESCUBRIR los
    tests, antes de BeforeAll.

    Ejecutar: Invoke-Pester tests/BatchBuild.Tests.ps1
#>

BeforeAll {
    $script:hook = Join-Path $PSScriptRoot "../hooks/batch-build.ps1"

    function New-RsWsBatch {
        <#
        .SYNOPSIS
            Workspace con Batch\Soluciones\<Sol>.sln y un bin\Release con un .exe ya compilado
            (lo que el script copiaria si no parase).
        .PARAMETER Sol
            Nombre de la solucion.
        .OUTPUTS
            Ruta del workspace (Proyecto\trunk).
        #>
        param([string]$Sol = "RSProcTest")
        $ws = Join-Path (Join-Path $TestDrive ("p_" + [Guid]::NewGuid().ToString("N"))) "trunk"
        # Ojo: PowerShell no distingue mayusculas en las variables; $carpetaSln, no $sol, que
        # pisaria el parametro $Sol.
        $carpetaSln = Join-Path (Join-Path $ws "Batch") "Soluciones"
        New-Item -ItemType Directory -Path $carpetaSln -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $carpetaSln "$Sol.sln") -Value "sln"
        $bin = Join-Path (Join-Path (Join-Path (Join-Path $ws "Batch") $Sol) "bin") "Release"
        New-Item -ItemType Directory -Path $bin -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $bin "$Sol.exe") -Value "binario viejo"
        return $ws
    }

    function New-RsMsBuildFalso {
        <#
        .SYNOPSIS
            Ejecutable que hace de MSBuild: apunta sus argumentos en un fichero y sale con 1 si
            le piden Release.
        .OUTPUTS
            @{ exe = ruta del ejecutable; log = fichero con una linea por invocacion }
        #>
        $dir = Join-Path $TestDrive ("msb_" + [Guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $log = Join-Path $dir "llamadas.txt"
        if ($IsLinux -or $IsMacOS) {
            $exe = Join-Path $dir "msbuild"
            [IO.File]::WriteAllText($exe, "#!/bin/sh`necho `"`$*`" >> '$log'`ncase `"`$*`" in *Release*) exit 1;; esac`nexit 0`n")
            & chmod +x $exe
        } else {
            $exe = Join-Path $dir "msbuild.cmd"
            [IO.File]::WriteAllText($exe, "@echo %* >> `"$log`"`r`n@echo %* | findstr /C:Release >nul && exit /b 1`r`n@exit /b 0`r`n")
        }
        return @{ exe = $exe; log = $log }
    }

    function Invoke-RsBatchBuild {
        <#
        .SYNOPSIS
            Ejecuta el hook y devuelve su salida completa (todos los flujos) y su codigo.
        .PARAMETER Ws
            Workspace.
        .PARAMETER MsBuild
            Valor de RS_MSBUILD; vacio = sin override.
        #>
        param([string]$Ws, [string]$MsBuild = "")
        $antes = $env:RS_MSBUILD
        try {
            $env:RS_MSBUILD = $MsBuild
            $salida = & $script:hook -solution "RSProcTest" -workspace $Ws *>&1 | Out-String
            $codigo = $LASTEXITCODE
        }
        finally { $env:RS_MSBUILD = $antes }
        return @{ salida = $salida; codigo = $codigo }
    }
}

Describe "batch-build.ps1" {

    It "no llama a dotnet en ninguna linea de codigo" {
        $codigo = Get-Content -LiteralPath $script:hook | Where-Object { $_ -notmatch '^\s*#' }
        ($codigo -join "`n") | Should -Not -Match '(?m)^\s*(&\s*)?dotnet\b'
    }

    It "sin la .sln sale con error y no copia" {
        $ws = New-RsWsBatch
        Remove-Item -LiteralPath (Join-Path $ws "Batch/Soluciones/RSProcTest.sln")
        $r = Invoke-RsBatchBuild -Ws $ws
        $r.codigo | Should -Not -Be 0
        $r.salida | Should -Match "no se encuentra la solucion"
        $r.salida | Should -Not -Match "Copiando"
    }

    It "sin MSBuild de Visual Studio sale con error y no cae a dotnet" -Skip:(-not ($IsLinux -or $IsMacOS)) {
        $ws = New-RsWsBatch
        $r = Invoke-RsBatchBuild -Ws $ws
        $r.codigo | Should -Not -Be 0
        $r.salida | Should -Match "msbuild de Visual Studio no encontrado"
        $r.salida | Should -Not -Match "Copiando"
    }

    It "compila Debug con -restore y, si Release falla, sale con error sin copiar a AIS" {
        $ws  = New-RsWsBatch
        $msb = New-RsMsBuildFalso
        $r = Invoke-RsBatchBuild -Ws $ws -MsBuild $msb.exe

        $r.codigo | Should -Not -Be 0
        $r.salida | Should -Match "Release de RSProcTest fallo"
        $r.salida | Should -Match "no se copia nada a AIS"
        $r.salida | Should -Not -Match "Copiando"

        $llamadas = @(Get-Content -LiteralPath $msb.log)
        $llamadas.Count | Should -Be 2
        $llamadas[0] | Should -Match "RSProcTest\.sln"
        $llamadas[0] | Should -Match "-restore"
        $llamadas[0] | Should -Match "Configuration=Debug"
        $llamadas[1] | Should -Match "Configuration=Release"
    }
}
