# Troubleshooting

---

# ❌ Problemas comunes

---

## Ninguna tool MCP responde tras instalar el plugin (Python / paquete `mcp`)

Síntoma: los comandos `/rs-*` existen y despachan, los hooks corren, pero cualquier tool
`mcp__plugin_rs-enterprise-agent_rs-workspace__*` falla o no aparece. `/rs-help` no abre nada.

Causa: `.mcp.json` arranca el servidor con `python <plugin>/mcp/rs-workspace-server.py`. Ni el
plugin ni Claude Code instalan Python ni el paquete `mcp` — es el paso 1 del README, manual y previo.
Saltárselo no da ningún error visible: el plugin **parece** instalado.

Diagnóstico (desde 3.24.0 sale solo al arrancar la sesión, y a demanda con `/rs-env`):

```
powershell -NoProfile -ExecutionPolicy Bypass -File "<plugin_root>\scripts\check-requisitos.ps1"
```

Cuatro causas, con arreglo distinto cada una:

| Lo que dice | Arreglo |
|---|---|
| `no hay ningún 'python' en el PATH` | Instalar Python 3.11+ marcando *Add python.exe to PATH* |
| `resuelve al marcador de la Microsoft Store` | Ídem: ese `...\WindowsApps\python.exe` existe pero no ejecuta nada — abre la tienda. ⚠️ Por eso `where python` responder **no** prueba que haya Python |
| `Python está instalado pero 'python' no lo resuelve en el PATH` | Añadir su carpeta al PATH del usuario. `.mcp.json` invoca literalmente `python`: el lanzador `py` no vale |
| `el paquete 'mcp' no está instalado` / `no expone mcp.server.fastmcp` | `pip install "mcp>=1.2.0,<2"` **en ese mismo Python**. El tope `<2` es obligatorio: `mcp` 2.0.0 eliminó ese submódulo. `/rs-env` lo ofrece e instala previa confirmación (`-Reparar`) |

Después, **reiniciar Claude Code**: los servidores MCP se resuelven al arrancar. Comprobación:
`/rs-help` responde.

Mientras tanto, si Python está pero falla solo el paquete `mcp`, las mismas tools funcionan por
la CLI (desde 3.30.0), que no lo necesita:

```
python "<plugin_root>\scripts\rs.py" ping
python "<plugin_root>\scripts\rs.py" list
```

⛔ Sin Python no hay ni MCP ni CLI, y `db_query` por el hook `db-query.ps1` tampoco devuelve
filas: falla cerrado en vez de devolver datos sin enmascarar.

---

## Build falla

Causas:

- referencias incorrectas
- tipos incompatibles

---

Solución:

- revisar validator
- corregir errores antes de build

---

## Runtime falla

Causas:

- DLL faltantes
- bin incompleto

---

Solución:

- copiar TODO el bin\Release
- evitar solo copiar .exe

---

## Error de BD

Causas:

- tipo incorrecto
- longitud incorrecta

---

Solución:

- validar con bd.md
- usar CHAR_LENGTH en Oracle

---

## executions\history.json sigue cambiando y da conflictos de SVN

Desde la 3.27.0 el historial va en `executions\history\<desarrollador>.json` y el `history.json`
común solo se lee. Si sigue cambiando, lo escribe **una copia antigua del plugin**:

- Una copia **dentro del workspace** (`.claude\rs-skill-full`, agentes/comandos `rs-*` en
  `.claude\`, `.mcp.json` con `rs-workspace`), de `scripts\install-to-project.ps1`. Tiene prioridad
  sobre el plugin instalado, no se actualiza nunca y, si está versionada, la usa todo el equipo.
- Una copia en el perfil (`~\.claude\rs-skill-full`), de `scripts\install-hooks.ps1`.
- Un compañero que no ha actualizado: basta con uno para que haya conflictos.

---

Solución:

- `/rs-env` → comprobaciones "Copia del plugin en el workspace", "Coherencia instalación" e
  "Historial compartido". Si dice que `history.json` está **modificado en este equipo**, la copia
  antigua está en este equipo.
- `svn log -l 10 executions/history.json` dice quién lo sigue modificando.
- Quitar las copias (en el workspace: `svn delete` y borrar del disco) y que todos actualicen
  (`/plugin marketplace update` + reiniciar Claude Code).
- Cuando todos estén en 3.27.0 o posterior, **una** persona:
  `svn delete --keep-local executions/history.json` y
  `svn propset svn:ignore "history.json" executions` (añadiendo `dashboard.html` y `rs-help.html`,
  que también se regeneran y dan conflicto).

---

## Tabla nueva no aparece en ALL_TABLES/ALL_OBJECTS (Oracle)

Causas:

- **falta el GRANT al usuario de consulta**: `db_query` da ORA-00942 sobre una tabla que SÍ existe. Para tablas nuevas, `rs-editor-db-modeler` genera `C:\AIS\<proyecto>\scripts\desarrollo\<AAAAMMDD>_grants_desarrollo.sql` (ejecutarlo como el owner del esquema; ⛔ NO adjuntarlo a la tarea)
- dictionary cache de la sesión/pool no refrescado tras un CREATE TABLE reciente
- ALL_TABLES/ALL_OBJECTS/ALL_TAB_COLUMNS quedan desactualizadas mientras la sesión persiste, aunque la tabla ya sea consultable

---

Solución:

- no repetir la consulta a vistas catálogo en bucle (máx 1 intento)
- confirmar con SELECT directo a la tabla (`SELECT * FROM <TABLA> WHERE ROWNUM=1`) — funciona aunque el catálogo no la vea
- tratar `sync_model_tables`/`get_table_schema` como autoritativos; caer a SELECT directo solo si niegan la existencia de una tabla que el usuario confirma que existe

---

## db_query falla: "Modelo BD declarado en docs/.rs-databases.json pero no encontrado"

Causas:

- la conexión de `docs/.rs-databases.json` **declara** su modelo (campo `"model"`) y ese fichero no existe
- o el fichero existe pero no se puede usar: ilegible, JSON inválido, o su raíz no es un objeto (aquí da igual si la ruta es declarada o del convenio)
- nuevo en **3.1.0**: antes la consulta devolvía todas las filas **en claro** etiquetadas `pii.mode = "off"`, indistinguible de un workspace que nunca configuró política. Ahora falla cerrado — `success: false`, cero filas — y en la tool MCP el modelo se carga **antes** de tocar la BD, así que la consulta ni se ejecuta
- ⚠️ no es este caso si la ruta sale del **convenio** (`BD\<proyecto>-model.json`, sin campo `"model"`) y el fichero no está: eso es un workspace que nunca declaró política y sigue corriendo con `pii.mode = "off"`

---

Solución:

- generar el modelo: `/rs-init` en un workspace nuevo, `/rs-erd` para sincronizarlo desde la BD
- si el modelo existe pero en otra ruta, corregir el campo `"model"` de esa conexión en `docs/.rs-databases.json`
- ⛔ no quitar el campo `"model"` para "que deje de fallar": eso devuelve el workspace al comportamiento en claro sin política, que es justo lo que el error existe para evitar

---

## /rs-pii enforce dice que las guardas están registradas, pero los bypass siguen funcionando

Causas:

- Claude Code captura la configuración de hooks **al arrancar**: lo que se escribe en `~/.claude/settings.json` a mitad de sesión no entra en vigor hasta reiniciar
- `check_env` comprueba el **fichero**, no la sesión en curso — `pii.guards_registered = true` significa "escritas", no "vivas" (por eso devuelve además `guards_note`)

---

Solución:

- **reiniciar Claude Code**. Hasta entonces `enforce` solo enmascara lo que pasa por `db_query`: el bypass por `Bash` (`sqlplus`/`sqlcmd` directos) y por `Write`/`Edit` sigue abierto
- no apoyarse en la protección ni reportarla como activa en la misma sesión en que se registraron las guardas
- si las dos guardas ya estaban registradas de antes, no hace falta reinicio: venían cargadas del arranque

---

## Las guardas están registradas pero no bloquean nada en este workspace

Causas:

- **es el comportamiento normal en `off`**. Desde 3.3.0 las guardas siguen a `pii_policy.mode` del workspace de cada operación: en `off` no actúan. `check_env` lo publica por separado — `pii.guards_registered` (están en `settings.json`) y `pii.guards_active` (bloquean **aquí**)
- la operación no cae dentro de un workspace uCollect/RS: subiendo desde la ruta no aparece `docs/.rs-databases.json`. Fuera de un workspace el plugin no bloquea nada, a propósito
- en la guarda de escritura manda el workspace **del fichero**, no el de la sesión: escribiendo en un workspace en `off` desde una sesión abierta en uno en `enforce`, no bloquea

---

Solución:

- si ese workspace tiene datos reales en su BD, activarlo ahí: `/rs-pii audit` o `/rs-pii enforce`. La decisión es **por workspace**, que es justo el objetivo
- si esperabas bloqueo y el modo ya es `audit`/`enforce`, comprobar `pii.mode_mismatch` en `check_env`: significa que la lectura rápida que hacen las guardas no entiende el bloque `pii_policy` del modelo

---

## check_env dice guards_stale: una guarda declarada que no protege

Causas:

- la entrada existe y está bien formada, pero el `.ps1` al que apunta **no está en esa ruta**. Claude Code lanza el hook, `powershell` sale con error — y ese código **no es 2**, el único que bloquea —, así que el bypass queda abierto sin que nada lo delate
- si viene del **plugin** (`guards_source` = `plugin`): la instalación está incompleta, falta alguno de los dos `.ps1`. Reinstalar el plugin
- si viene de un **resto manual** en `~/.claude/settings.json` (`guards_legacy` no vacío): es la forma antigua de registrarlas, anterior a 3.4.0. Ahí la ruta iba **cableada en absoluto** —`${CLAUDE_PLUGIN_ROOT}` solo se expande en `.claude-plugin/plugin.json` y `.mcp.json`— y la ruta del caché de plugins lleva la **versión** dentro, así que cada actualización del plugin la dejaba muerta

---

Solución:

- desde 3.4.0 **no hay que registrar nada a mano**: las guardas las declara el plugin y se actualizan con él. Los restos los retira `scripts/cleanup-preplugin.ps1` al arrancar una sesión nueva, con copia previa en `~/.claude/_backup-preplugin-<fecha>/`
- se avisa en **cualquier modo**, también en `off`: `guards_stale` describe la instalación, no si bloquea aquí (eso es `guards_active`). Con `enforce` sale además como `pii.ok = false`
- `guards_foreign` es distinto y **no** es un fallo: la guarda protege, pero desde otra copia del plugin que no se actualiza con `/plugin marketplace update`

---

## Los valores llegan como pii:xxxxxxxxxxxx y se esperaban datos reales

Causas:

- comportamiento normal de `pii_policy.mode = "enforce"`: la columna está clasificada como dato personal y sale como seudónimo
- o clasificación equivocada — para distinguirlo hay que mirar el bloque `pii` de la respuesta de la consulta, no adivinar

---

Solución:

- `pii.mode = "enforce"` y la columna en `pii.masked` → política aplicada. `/rs-pii status` lista las columnas que salen **en claro**; para el veredicto y el **motivo** de una ya enmascarada (`marca_columna`, `patron_nombre`, `parametrica`, `tipo`, `texto`), el clasificador con `--todo`: `python scripts/pii_cli.py --clasificar <model_path> --tablas <TABLA> --todo` — mismas reglas que aplica `db_query`
- la columna en `pii.suspect` → salía en claro y son sus **valores** los que tienen forma de dato personal (ver la entrada siguiente)
- si la clasificación es errónea, la corrección es marcar `"safe": true` en esa columna del modelo BD (`references/json-schema.md` → "Política PII"); si el patrón de nombre sobra para todo el workspace, `pii_policy.patterns_remove`
- si la columna sí es dato personal y aun así se necesita el valor real, la vía no es el agente: consultarla con el cliente de BD, fuera de la conversación
- ⛔ nunca rodear el filtro (`sqlplus`/`sqlcmd` directo, volcado a fichero). Es lo que bloquean las guardas `PreToolUse`, y `docs/proteccion-pii-consultas-bd.md` §5.2b lo describe como guardarraíl, no como frontera de seguridad

---

## Una columna marcada "safe": true sigue saliendo enmascarada

Causas:

- red de seguridad por **forma de valor**: toda columna que iba a salir en claro —incluidas las marcadas `"safe": true`— se reescanea sobre sus valores reales, y si tienen forma de dato personal se enmascara igualmente. Es lo único que revierte una marca explícita, y solo en la dirección segura
- basta **un** valor que case para las formas fuertes: DNI (8 dígitos + letra), NIE, IBAN, correo
- hacen falta **al menos el 50%** de los valores no vacíos para las débiles, que son solo dígitos: teléfono (9 dígitos empezando por 6/7/8/9, `+34` opcional), tarjeta (13-19 dígitos), DNI sin letra (8 dígitos)
- los valores vacíos y los `NULL` no cuentan ni a favor ni en contra

---

Solución:

- primero, **comprobar el contenido real de la columna**: que salte aquí significa que contiene valores con forma de dato personal, y lo probable es que la marca `"safe"` esté mal puesta
- si tras comprobarlo es un falso positivo real (un identificador interno de 8 dígitos, una referencia con forma de IBAN): no devolver esa columna en bruto —proyectar solo lo necesario o agregarla— o asumir el enmascarado
- ⛔ **no existe una marca de "en claro pase lo que pase"**, y es deliberado: el modelo BD lo mantienen personas y una marca equivocada no debe poder abrir un agujero permanente
- la columna aparece en `pii.suspect` de la respuesta; en `audit` se reporta igual, pero los datos siguen saliendo en claro

---

## NullReferenceException

Causas:

- falta de validación

---

Solución:

- añadir null checks
- validar inputs

---

## Resultado incorrecto

Causas:

- lógica incorrecta
- validación incompleta

---

Solución:

- revisar analyzer
- validar flujo principal

---

## MSB4019 en build/test Online (WebForms) vía CLI dotnet

✅ **Resuelto en 3.21.0 para las tools del plugin.** `compile_check` y `run_tests` autodetectan el toolchain (`hooks/lib-msbuild.ps1`) y ya usan `msbuild.exe`/`vstest.console.exe` cuando toca. Esta sección sigue aplicando a `dotnet build`/`dotnet test` invocados a mano por Bash.

Causas:

- `dotnet build`/`dotnet test` fallan con `MSB4019` (falta `Microsoft.WebApplication.targets`, que el SDK de `dotnet` no trae) en cuanto el build toque el proyecto WebForms — pasa incluso solo restaurando/compilando un proyecto de test con `ProjectReference` al `.csproj` web
- Hasta 3.21.0, `compile-check.ps1` llamaba siempre a `dotnet` y solo parseaba diagnósticos `CS####`: el `MSB####` real quedaba invisible (`error_count=0` con `exit_code=1`) y el validator reportaba "compilación no verificada" de forma crónica
- No es fallo del código: es una limitación del SDK `dotnet` con proyectos .NET Framework WebForms

---

Solución:

- Con las tools del plugin: nada que hacer, `compile_check`/`run_tests` eligen el compilador solos. Si devuelven `builder_error`/`runner_error`, falta Visual Studio o Build Tools en la máquina — instalarlos; **no** es un error del código y no hay que mandarlo al fixer
- A mano: `msbuild.exe` real de Visual Studio (localizar con `vswhere.exe`, no asumir en PATH)
- Para ejecutar tests a mano: `vstest.console.exe` directo sobre el `.dll` de test ya compilado, no `dotnet test`

---

## MSB4226 en publish/rebuild de entrega con VS 2026 instalado

✅ **Resuelto en 3.26.2.**

Síntoma: `online-publish`, `installer-agendaweb`, `installer-batch` o `actualizador-build` fallan con `MSB4226` porque no encuentran `MSBuild\Microsoft\VisualStudio\v17.0\WebApplications\Microsoft.WebApplication.targets`, en una máquina con VS 2026 (18.x) junto a VS 2022.

Causa: los hooks cogían el MSBuild con `vswhere -latest` —el de VS 18— y le pasaban `/p:VisualStudioVersion=17.0` fijo. En VS 18 los targets están en `v18.0`.

---

Solución:

- Desde 3.26.2 los hooks derivan `VisualStudioVersion` (`<major>.0`) del `installationVersion` de la misma instancia cuyo MSBuild ejecutan (`Find-RsVsMsBuild` en `hooks/lib-msbuild.ps1`); la línea `Visual Studio: ... -> /p:VisualStudioVersion=18.0` del output lo muestra
- Para fijar una versión concreta: `$env:RS_VS_VERSION = "[17.0,18.0)"` (sintaxis de rango de `vswhere -version`). Si no hay ninguna instancia en el rango, se usa la más nueva y se avisa
- Los hooks web prefieren una instancia que traiga `Microsoft.WebApplication.targets`; si ninguna lo trae, sale `AVISO:` → instalar la carga de trabajo de desarrollo web (ASP.NET) en Visual Studio / Build Tools

---

## Git: push/fetch falla con 401 o "Authentication failed" (o se queda colgado)

Síntomas: `fatal: Authentication failed`, `HTTP Basic: Access denied`, `could not read Username`,
o una orden de red que no termina nunca.

- Las tools Git del plugin (`git_sync`, `git_push`, `git_branch_cleanup`) nunca se cuelgan: sin
  prompts, sin askpass, sin diálogos del Credential Manager, ssh en BatchMode y timeout duro. El
  resultado trae `clase`: `sin_credencial` (a), `credencial_rechazada` (b) o `sin_respuesta` (c).
- ⛔ No concluir «token caducado» de entrada: `git_auth_diagnose(workspace)` prueba la API, los
  scopes, el access_level y `info/refs` con cuatro formas de presentar el PAT, en dos repos. Si la
  API acepta el token y Git sobre HTTPS no, la causa es del servidor: usar SSH.
- Hosts donde Git solo funciona por SSH: declararlos en `RS_GIT_SSH_HOSTS` (por máquina). `/rs-env`
  avisa de los remotos `https://` hacia ellos con la orden exacta de `git remote set-url`.
- ⛔ Nunca meter el token en la URL del remoto para «arreglarlo»: queda en claro en `.git/config`.
- Desde Git Bash, `cmdkey /list` necesita `MSYS2_ARG_CONV_EXCL='*'`; su salida lleva credenciales:
  no pegarla sin enmascarar.

Detalle: `references/git.md`.

---

## Un hook falla con error de sintaxis en una línea que está bien escrita

Síntomas: `Token '$(' inesperado en la expresión o la instrucción`, `Falta la cadena en el
terminador: "`, `Falta el nombre de tipo después de '['`. El error señala varias líneas seguidas y
la primera de ellas, leída en el editor, es correcta.

Causas:

- El `.ps1` está guardado en **UTF-8 sin BOM** y contiene caracteres no-ASCII (guion largo `—`,
  tildes, `€`). Windows PowerShell 5.1 —el intérprete de `plugin.json` y `runner/runner.ps1`— sin
  BOM decodifica con la codepage ANSI: `—` se lee como `â€"` y esa comilla doble cierra la cadena en
  curso, así que el fichero **ni siquiera parsea**
- Los errores posteriores son arrastre del mismo string abierto, no fallos independientes
- Si el hook roto es una librería (`lib-*.ps1`), el fallo aparece en **quien la dot-sourcea**: la
  tool que revienta no es la que tiene el problema (así se manifestó en `log_execution` →
  `log-execution.ps1` → `lib-pii.ps1`, CHANGELOG 3.4.6)
- No se reproduce con `pwsh` (PowerShell Core sí lee UTF-8 sin BOM): comprobar siempre con
  `powershell` 5.1

---

Solución:

- Localizar los ficheros afectados y reescribirlos en **UTF-8 con BOM** (`EF BB BF`), sin tocar el
  contenido. Antes de añadir el BOM, verificar que el fichero es UTF-8 estricto válido: si fuese
  realmente ANSI, el BOM lo declararía UTF-8 y corrompería el texto
- Verificar con `Invoke-Pester tests/Encoding.Tests.ps1` (comprueba BOM + UTF-8 + parseo de todos
  los `.ps1` del repo). Ver `hooks/README.md` § Convención de codificación

---

# ⚠️ Reglas clave

- nunca ignorar errores del validator
- no forzar build con errores
- no confiar en datos sin validar
- no repetir consultas de confirmación (BD o tools) ya respondidas por el usuario o por una llamada previa