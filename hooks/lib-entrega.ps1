<#
.SYNOPSIS
    Reglas de lo que NO puede salir hacia una tarea (Mantis/Jira) ni hacia una entrega al cliente.
    Libreria: dot-sourcear, no se invoca sola.

.DESCRIPTION
    C:\AIS\<proyecto>\scripts\desarrollo\ guarda utilidades de la BD de DESARROLLO, como los
    GRANT que necesita el usuario de consulta para ver una tabla nueva (los genera
    rs-editor-db-modeler). En el cliente los permisos los gestiona su DBA y ese usuario no existe.
    Si uno de esos ficheros se adjunta a la tarea, /rs-actualizador lo descarga con el resto de
    scripts de la tarea y se ejecuta contra produccion. La regla esta escrita en los agentes,
    pero aqui se aplica en codigo: los hooks que adjuntan rechazan esos ficheros.

    C:\AIS\<proyecto>\scripts\demos\ (3.36.0, /rs-demos) guarda los scripts de DATOS DE DEMO: crean
    la tabla de control RS_DEMO_REGISTRO e insertan datos sinteticos. Tampoco son entregables: misma regla.
#>

function Test-RsScriptDesarrollo {
    <#
    .SYNOPSIS
        Indica si una ruta cuelga de scripts\desarrollo\ o scripts\demos\ (cualquier separador y caja).
    .PARAMETER Ruta
        Ruta del fichero, absoluta o relativa.
    .OUTPUTS
        $true si no puede adjuntarse ni entregarse.
    #>
    param([string]$Ruta)
    return ("$Ruta" -match '(?i)(^|[\\/])scripts[\\/](desarrollo|demos)([\\/]|$)')
}
