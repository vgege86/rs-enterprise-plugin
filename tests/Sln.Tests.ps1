<#
    Tests Pester de hooks/lib-sln.ps1 y de los hooks que la usan: soluciones .sln (texto) y
    .slnx (XML, Visual Studio 2022 17.13+).

    POR QUE EXISTE ESTA SUITE. Cada hook leia los proyectos de la solucion con su propia regex
    sobre las lineas Project("{...}") = "...", "x.csproj" del .sln de texto. Con un .slnx salian
    0 proyectos: scope vacio en el pipeline y compile_check/run_tests sin saber que compilador
    usar. Y el disparador del orquestador (skill-trigger.ps1) buscaba '\.sln\b', que no casa con
    'X.slnx'. Aqui se fija que los dos formatos dan el mismo resultado.

    Ejecutar: pwsh -NoProfile -Command "Invoke-Pester tests/Sln.Tests.ps1"
#>

BeforeAll {
    . (Join-Path $PSScriptRoot "../hooks/lib-msbuild.ps1")   # carga tambien lib-sln.ps1
    $script:hooks = Join-Path $PSScriptRoot "../hooks"

    function New-TempDir {
        $d = Join-Path ([IO.Path]::GetTempPath()) ("rssln_" + [Guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        return $d
    }

    function New-CsprojSdk {
        param([string]$Dir, [string]$Nombre, [string]$Tfm = "net8.0")
        New-Item -ItemType Directory -Path $Dir -Force | Out-Null
        $ruta = Join-Path $Dir "$Nombre.csproj"
        "<Project Sdk=`"Microsoft.NET.Sdk`"><PropertyGroup><TargetFramework>$Tfm</TargetFramework></PropertyGroup></Project>" |
            Set-Content -LiteralPath $ruta -Encoding UTF8
        return $ruta
    }

    function New-CsprojLegacy {
        param([string]$Dir, [string]$Nombre)
        New-Item -ItemType Directory -Path $Dir -Force | Out-Null
        $ruta = Join-Path $Dir "$Nombre.csproj"
        "<Project ToolsVersion=`"15.0`" xmlns=`"http://schemas.microsoft.com/developer/msbuild/2003`"><PropertyGroup><TargetFrameworkVersion>v4.8</TargetFrameworkVersion></PropertyGroup></Project>" |
            Set-Content -LiteralPath $ruta -Encoding UTF8
        return $ruta
    }

    # .slnx con carpetas de solucion, como lo genera Visual Studio / `dotnet sln migrate`.
    function New-Slnx {
        param([string]$Dir, [string]$Nombre, [string[]]$Relativos, [string]$Vdproj = "")
        $ruta = Join-Path $Dir "$Nombre.slnx"
        $lineas = @("<Solution>", "  <Folder Name=`"/Negocio/`">")
        foreach ($rel in $Relativos) { $lineas += "    <Project Path=`"$rel`" />" }
        $lineas += "  </Folder>"
        if ($Vdproj) { $lineas += "  <Project Path=`"$Vdproj`" Type=`"{54435603-DBB4-11D2-8724-00A0C9A8B90C}`" />" }
        $lineas += "</Solution>"
        $lineas | Set-Content -LiteralPath $ruta -Encoding UTF8
        return $ruta
    }

    # .sln de texto equivalente, con una carpeta de solucion (que no es un proyecto).
    function New-Sln {
        param([string]$Dir, [string]$Nombre, [string[]]$Relativos)
        $ruta = Join-Path $Dir "$Nombre.sln"
        $lineas = @("Microsoft Visual Studio Solution File, Format Version 12.00")
        $lineas += "Project(`"{2150E333-8FDC-42A3-9474-1A3956D46DE8}`") = `"Negocio`", `"Negocio`", `"{$([Guid]::NewGuid())}`""
        $lineas += "EndProject"
        foreach ($rel in $Relativos) {
            $nom = [IO.Path]::GetFileNameWithoutExtension($rel)
            $lineas += "Project(`"{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}`") = `"$nom`", `"$rel`", `"{$([Guid]::NewGuid())}`""
            $lineas += "EndProject"
        }
        $lineas | Set-Content -LiteralPath $ruta -Encoding UTF8
        return $ruta
    }
}

Describe "Test-RsRutaSolucion / Test-RsSlnx" {
    It "reconoce .sln y .slnx (sin distinguir mayusculas) y nada mas" {
        Test-RsRutaSolucion "C:\ws\Batch\Soluciones\RSProcIN.sln"  | Should -BeTrue
        Test-RsRutaSolucion "C:\ws\Batch\Soluciones\RSProcIN.SLNX" | Should -BeTrue
        Test-RsRutaSolucion "C:\ws\x.slnf"   | Should -BeFalse
        Test-RsRutaSolucion "C:\ws\x.csproj" | Should -BeFalse
        Test-RsSlnx "a.slnx" | Should -BeTrue
        Test-RsSlnx "a.sln"  | Should -BeFalse
    }
}

Describe "Get-RsSolucionEntradas" {

    It ".sln y .slnx con los mismos proyectos dan las mismas rutas" {
        $d = New-TempDir
        try {
            New-CsprojSdk -Dir (Join-Path $d "Negocio") -Nombre "Negocio" | Out-Null
            New-CsprojSdk -Dir (Join-Path $d "Datos")   -Nombre "Datos"   | Out-Null
            $rels = @("Negocio/Negocio.csproj", "Datos/Datos.csproj")
            $sln  = @(Get-RsSolucionEntradas -SlnPath (New-Sln  -Dir $d -Nombre "App" -Relativos $rels))
            $slnx = @(Get-RsSolucionEntradas -SlnPath (New-Slnx -Dir $d -Nombre "App" -Relativos $rels))

            $sln.Count  | Should -Be 2    # la carpeta de solucion no cuenta
            $slnx.Count | Should -Be 2
            ($slnx | ForEach-Object { $_.path }) | Should -Be ($sln | ForEach-Object { $_.path })
            $slnx[0].name | Should -Be "Negocio"
            $slnx[0].ext  | Should -Be ".csproj"
            Test-Path -LiteralPath $slnx[0].path | Should -BeTrue
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It ".slnx: usa DisplayName si lo hay y resuelve rutas con '..'" {
        $d = New-TempDir
        try {
            $sol = Join-Path $d "Soluciones"; New-Item -ItemType Directory -Path $sol -Force | Out-Null
            New-CsprojSdk -Dir (Join-Path $d "Comun") -Nombre "Comun" | Out-Null
            $ruta = Join-Path $sol "App.slnx"
            "<Solution><Project Path=`"../Comun/Comun.csproj`" DisplayName=`"Libreria comun`" /></Solution>" |
                Set-Content -LiteralPath $ruta -Encoding UTF8
            $e = @(Get-RsSolucionEntradas -SlnPath $ruta)
            $e.Count   | Should -Be 1
            $e[0].name | Should -Be "Libreria comun"
            $e[0].path | Should -Not -Match '\.\.'
            Test-Path -LiteralPath $e[0].path | Should -BeTrue
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It ".slnx que no es XML valido lanza (quien llama decide)" {
        $d = New-TempDir
        try {
            $ruta = Join-Path $d "Rota.slnx"
            "<Solution><Project Path=`"a.csproj`">" | Set-Content -LiteralPath $ruta -Encoding UTF8
            { Get-RsSolucionEntradas -SlnPath $ruta } | Should -Throw
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

Describe "Test-RsSlnxSoportado" {
    It "MSBuild 17.13 o superior" {
        Test-RsSlnxSoportado -Herramienta msbuild -Version "17.13.19.40301" | Should -BeTrue
        Test-RsSlnxSoportado -Herramienta msbuild -Version "18.0.5"         | Should -BeTrue
        Test-RsSlnxSoportado -Herramienta msbuild -Version "17.12.6"        | Should -BeFalse
        Test-RsSlnxSoportado -Herramienta msbuild -Version "16.11.2"        | Should -BeFalse
    }
    It "SDK de .NET 9.0.200 o superior" {
        Test-RsSlnxSoportado -Herramienta dotnet -Version "9.0.200"  | Should -BeTrue
        Test-RsSlnxSoportado -Herramienta dotnet -Version "10.0.100" | Should -BeTrue
        Test-RsSlnxSoportado -Herramienta dotnet -Version "9.0.100"  | Should -BeFalse
        Test-RsSlnxSoportado -Herramienta dotnet -Version "8.0.401"  | Should -BeFalse
    }
    It "una version ilegible no bloquea (que el build de el error real)" {
        Test-RsSlnxSoportado -Herramienta dotnet -Version "" | Should -BeTrue
    }
}

Describe "lib-msbuild con .slnx" {
    It "Get-RsProyectosSln lee los proyectos de un .slnx (antes salian 0)" {
        $d = New-TempDir
        try {
            New-CsprojLegacy -Dir (Join-Path $d "Proceso") -Nombre "Proceso" | Out-Null
            $p = @(Get-RsProyectosSln -SlnPath (New-Slnx -Dir $d -Nombre "Batch" -Relativos @("Proceso/Proceso.csproj")))
            $p.Count     | Should -Be 1
            $p[0].exists | Should -BeTrue
            $p[0].legacy | Should -BeTrue
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "Get-RsBuildToolchain decide igual con .slnx e informa sln_format" {
        $d = New-TempDir
        try {
            New-CsprojLegacy -Dir (Join-Path $d "Proceso") -Nombre "Proceso" | Out-Null
            $t = Get-RsBuildToolchain -SlnPath (New-Slnx -Dir $d -Nombre "Batch" -Relativos @("Proceso/Proceso.csproj"))
            $t.sln_format       | Should -Be "slnx"
            $t.requires_msbuild | Should -BeTrue
            $t.builder          | Should -Be "msbuild"
            $t.reason           | Should -Match "Proceso"
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "un .slnx ilegible no tumba el detector" {
        $d = New-TempDir
        try {
            $ruta = Join-Path $d "Rota.slnx"
            "no es xml" | Set-Content -LiteralPath $ruta -Encoding UTF8
            $t = Get-RsBuildToolchain -SlnPath $ruta
            @($t.projects).Count | Should -Be 0
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

Describe "parse-sln.ps1 con .slnx" {
    It "devuelve scope, proyectos, sln_format e instalador .vdproj" {
        $d = New-TempDir
        try {
            New-CsprojSdk -Dir (Join-Path $d "Servicio") -Nombre "Servicio" -Tfm "net48" | Out-Null
            $slnx = New-Slnx -Dir $d -Nombre "RSServicio" -Relativos @("Servicio/Servicio.csproj") -Vdproj "Setup/Setup.vdproj"
            $r = & pwsh -NoProfile -File (Join-Path $script:hooks "parse-sln.ps1") $slnx | ConvertFrom-Json
            $r.solution      | Should -Be "RSServicio"
            $r.sln_format    | Should -Be "slnx"
            $r.project_count | Should -Be 1
            @($r.scope_dirs).Count | Should -Be 1
            $r.installer_vdproj | Should -Match 'Setup\.vdproj$'
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "con .sln de texto sigue igual (sln_format = sln)" {
        $d = New-TempDir
        try {
            New-CsprojSdk -Dir (Join-Path $d "Negocio") -Nombre "Negocio" | Out-Null
            $sln = New-Sln -Dir $d -Nombre "App" -Relativos @("Negocio/Negocio.csproj")
            $r = & pwsh -NoProfile -File (Join-Path $script:hooks "parse-sln.ps1") $sln | ConvertFrom-Json
            $r.sln_format    | Should -Be "sln"
            $r.project_count | Should -Be 1
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

Describe "Resolve-RsSolucion / Find-RsSolucionEnCarpeta (hooks de entrega)" {
    It "encuentra la .sln, la .slnx o la indicada con extension" {
        $d = New-TempDir
        try {
            "x" | Set-Content (Join-Path $d "RSProcIN.sln")
            "<Solution/>" | Set-Content (Join-Path $d "RSProcOUT.slnx")
            (Resolve-RsSolucion -Carpeta $d -Nombre "RSProcIN").path  | Should -Match 'RSProcIN\.sln$'
            (Resolve-RsSolucion -Carpeta $d -Nombre "RSProcOUT").path | Should -Match 'RSProcOUT\.slnx$'
            (Resolve-RsSolucion -Carpeta $d -Nombre "RSProcOUT.slnx").error | Should -BeNullOrEmpty
            (Resolve-RsSolucion -Carpeta $d -Nombre "RSProcIN.slnx").error  | Should -Match 'no encontrada'
            (Resolve-RsSolucion -Carpeta $d -Nombre "NoExiste").error       | Should -Match 'no encontrada'
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "con .sln y .slnx gemelas no elige: error que nombra las dos" {
        $d = New-TempDir
        try {
            "x" | Set-Content (Join-Path $d "RSProcIN.sln")
            "<Solution/>" | Set-Content (Join-Path $d "RSProcIN.slnx")
            $r = Resolve-RsSolucion -Carpeta $d -Nombre "RSProcIN"
            $r.path  | Should -BeNullOrEmpty
            $r.error | Should -Match 'dos soluciones'
            (Resolve-RsSolucion -Carpeta $d -Nombre "RSProcIN.slnx").path | Should -Match 'RSProcIN\.slnx$'
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "Find-RsSolucionEnCarpeta encuentra una .slnx en subcarpeta y rechaza gemelas" {
        $d = New-TempDir
        try {
            $sub = Join-Path $d "src"; New-Item -ItemType Directory -Path $sub -Force | Out-Null
            "<Solution/>" | Set-Content (Join-Path $sub "RSModulo.slnx")
            (Find-RsSolucionEnCarpeta -Carpeta $d).path | Should -Match 'RSModulo\.slnx$'
            "x" | Set-Content (Join-Path $sub "RSModulo.sln")
            (Find-RsSolucionEnCarpeta -Carpeta $d).error | Should -Match 'dos soluciones'
            $vacia = New-TempDir
            (Find-RsSolucionEnCarpeta -Carpeta $vacia).error | Should -Match 'no hay'
            Remove-Item $vacia -Recurse -Force -ErrorAction SilentlyContinue
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "Get-RsSolucionCsproj da los mismos .csproj existentes en .sln y .slnx" {
        $d = New-TempDir
        try {
            New-CsprojSdk -Dir (Join-Path $d "Proceso") -Nombre "Proceso" | Out-Null
            $rels = @("Proceso/Proceso.csproj", "Falta/Falta.csproj")
            $a = @(Get-RsSolucionCsproj -SlnPath (New-Sln  -Dir $d -Nombre "B" -Relativos $rels))
            $b = @(Get-RsSolucionCsproj -SlnPath (New-Slnx -Dir $d -Nombre "B" -Relativos $rels))
            $a.Count | Should -Be 1     # el que no existe en disco no se devuelve
            $b       | Should -Be $a
        }
        finally { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It "Get-RsErrorSlnx: solo con .slnx y herramienta antigua" {
        Get-RsErrorSlnx -SlnPath "C:\x\A.sln"  -Herramienta msbuild -Version "16.11.0" | Should -BeNullOrEmpty
        Get-RsErrorSlnx -SlnPath "C:\x\A.slnx" -Herramienta msbuild -Version "17.14.8" | Should -BeNullOrEmpty
        Get-RsErrorSlnx -SlnPath "C:\x\A.slnx" -Herramienta msbuild -Version "17.8.3"  | Should -Match '17\.13'
        Get-RsErrorSlnx -SlnPath "C:\x\A.slnx" -Herramienta dotnet  -Version "8.0.404" | Should -Match '9\.0\.200'
    }
}

Describe "skill-trigger.ps1 (disparador del orquestador)" {
    BeforeAll {
        $script:trigger = Join-Path $script:hooks "skill-trigger.ps1"
        function Invoke-Trigger([string]$Prompt) {
            $payload = @{ prompt = $Prompt; cwd = [IO.Path]::GetTempPath() } | ConvertTo-Json -Compress
            $env:RS_WORKSPACE_MATCH = '.'
            try { return ($payload | & pwsh -NoProfile -File $script:trigger) -join "`n" }
            finally { Remove-Item Env:RS_WORKSPACE_MATCH -ErrorAction SilentlyContinue }
        }
    }

    It "se dispara con .slnx" {
        Invoke-Trigger "RSServicio.slnx - corrige la validacion" | Should -Match "rs-enterprise-agent"
    }
    It "se sigue disparando con .sln" {
        Invoke-Trigger "AgendaWeb.sln - cambia la carga" | Should -Match "rs-enterprise-agent"
    }
    It "no se dispara sin solucion ni con otras extensiones parecidas" {
        Invoke-Trigger "revisa el fichero filtro.slnf y el README" | Should -BeNullOrEmpty
        Invoke-Trigger "hola, que tal" | Should -BeNullOrEmpty
    }
}
