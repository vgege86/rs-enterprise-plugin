# Git en el plugin — red, divergencias, secretos y ramas

> Desde la 3.33.0. Implementación: `scripts/rs_git.py`, expuesta como tools en `scripts/rs_core.py`
> (`git_sync`, `git_push`, `git_diff`, `git_remote_check`, `git_auth_diagnose`, `git_branch_cleanup`,
> `config_semantic_check`). La consumen `rs-commit`, `rs-actualizador`, `rs-review`, `rs-validar-entorno`,
> `rs-diff` y el pipeline (`skills/rs-enterprise-agent`).

## 1. Órdenes de red: nunca colgadas, siempre clasificadas

Toda orden Git que habla con el servidor (fetch, push, borrar rama remota, ls-remote) pasa por
`rs_git.run_git(..., network=True)`:

| Medida | Para qué |
|---|---|
| `GIT_TERMINAL_PROMPT=0` | git no pide usuario/contraseña por terminal |
| `GIT_ASKPASS=""`, `SSH_ASKPASS=""`, `-c core.askPass=` | ningún programa askpass configurado abre un diálogo |
| `GCM_INTERACTIVE=never`, `-c credential.interactive=never` | el Git Credential Manager no abre la ventana de login |
| `GIT_SSH_COMMAND` + `-o BatchMode=yes -o ConnectTimeout=N` (OpenSSH) o `-batch` (plink/TortoiseGitPlink) | ssh no pregunta passphrase ni acepta host keys nuevas. Respeta el ssh que tengas configurado |
| `GIT_HTTP_LOW_SPEED_LIMIT/TIME` | corta transferencias HTTP paradas |
| Timeout duro con muerte del **árbol** de procesos | ni `git-remote-https` ni `ssh` ni el credential helper sobreviven al timeout |
| `LC_ALL=C` | mensajes en inglés: la clasificación lee stderr |

El fallo se clasifica en `clase`:

| Clase | Significa | Señales típicas |
|---|---|---|
| `sin_credencial` (a) | No hay credencial y no se puede pedir | `terminal prompts disabled`, `could not read Username`, `Host key verification failed` |
| `credencial_rechazada` (b) | El servidor rechaza la credencial presentada | `Authentication failed`, `HTTP Basic: Access denied`, 401/403, `Permission denied (publickey)` |
| `sin_respuesta` (c) | El servidor no responde | timeout, `Could not resolve host`, `Connection refused/timed out`, `Failed to connect` |
| `otro` | Resto: se muestra el detalle (enmascarado) | `does not appear to be a git repository`… |

⛔ No lanzar `git fetch/pull/push/ls-remote` por Bash: fuera de estas tools no hay timeout ni entorno
no interactivo, y un credential helper puede quedarse esperando un diálogo que nadie ve.

## 2. Fallo de autenticación: diagnosticar antes de concluir

⛔ No diagnosticar «token caducado» por defecto. `git_auth_diagnose(workspace)` recorre:

1. `git ls-remote` sin interacción. OK → no hay nada que diagnosticar. `sin_respuesta` → es red, no credenciales.
2. API `/api/v4/user` (equivale a `glab api user`). 401/403 → **este** es el caso de token caducado/revocado/mal copiado.
3. `/api/v4/personal_access_tokens/self` → scopes (`read_repository`, `write_repository` o `api`) y `expires_at`.
4. `/api/v4/projects/<ruta>` → `access_level` (20 lee, 30 push).
5. `curl` directo a `<repo>.git/info/refs?service=git-upload-pack` con **usuario+PAT**, **oauth2+PAT**,
   **Bearer** y **PRIVATE-TOKEN**.
6. Lo mismo contra **otro repo** del mismo servidor.

Si la API acepta el token, scopes y permisos son correctos y Git por HTTPS falla de todas las formas y en
más de un repo → `conclusion.causa = servidor`: la causa está en el servidor, no en el token. Se usa SSH.

Token: `GITLAB_TOKEN` / `GITLAB_PRIVATE_TOKEN` o `glab config get token --host <host>`. Viaja en cabeceras,
nunca en la línea de órdenes, y nunca aparece en la salida.

Procedimiento manual equivalente (sin el plugin), con el token en una variable y nunca en el historial:

```bash
glab api user --hostname <host>
glab api personal_access_tokens/self --hostname <host>
curl -s -o /dev/null -w '%{http_code}\n' -H "PRIVATE-TOKEN: $TOKEN" "https://<host>/<grupo>/<proyecto>.git/info/refs?service=git-upload-pack"
```

## 3. Protocolo del remoto (`/rs-env`)

Hay servidores GitLab donde Git sobre HTTPS no funciona (401 con cualquier forma de credencial, aunque la
API responda 200) y SSH sí. Esos hosts se declaran **por máquina**, nunca en el plugin:

```
RS_GIT_SSH_HOSTS=<host1>;<host2>:<puerto_ssh>
```

`git_remote_check` (y la fila «Remoto Git» de `check_env`) avisa (WARN) si un remoto de uno de esos hosts
usa `https://`, con la orden exacta: `git -C "<root>" remote set-url origin git@<host>:<grupo>/<proyecto>.git`
(o `ssh://git@<host>:<puerto>/...` si se declaró puerto). ⛔ No se cambia ningún remoto automáticamente.

## 4. Antes de publicar o entregar: fetch y ahead/behind

- `rs-commit`: `git_sync` **antes de proponer el push**; el push va por `git_push`, que repite el fetch.
- `rs-actualizador`: `git_sync` **antes de calcular el delta** de entrega; solo sigue con `al_dia`.
- Divergencia o rama por detrás → **parar y mostrar** los commits de cada lado. ⛔ Nunca resolverla por
  cuenta propia (ni pull, ni merge, ni rebase) y ⛔ nunca force-push: `git_push` no tiene forma de forzar.

## 5. Después de integrar

`git_sync(fetch=false)` → `integracion_pendiente_de_revision` (HEAD es un merge o hay merges sin publicar).
Entonces:

- `rs-review` entra en **modo post-integración**: `compile_check` + `run_tests` sobre el árbol integrado y
  `config_semantic_check` sobre `Web.config`, `XMLConfig.xml` y `*.config`.
- El pipeline aplica la red de seguridad «Integración»: `tester` aunque no esté en `STAGES` y
  `config_semantic_check` antes de `build`.

`config_semantic_check` detecta marcadores de conflicto olvidados, XML no válido, claves duplicadas
(`add key`, `connectionStrings name`, `id`) y, en un merge, `cambios_divergentes`: la misma clave cambiada de
forma distinta en cada rama respecto a la base. Git puede haberla fusionado sin conflicto textual (cada lado
añadió la clave en otra línea) y .NET usará una y descartará la otra en silencio. ⛔ Elegir el valor bueno es
una decisión humana.

## 6. Secretos

- ⛔ Nunca construir un remoto con el token embebido en la URL (`https://usuario:token@host/...`): queda en
  claro en `.git/config`. `git_remote_check` lo marca como FAIL.
- Toda salida de las tools Git pasa por `mask_urls` (el userinfo de las URLs sale como `***@`).
- Salida de un credential helper (`git credential fill`, `cmdkey /list`): `username`/`password` enmascarados.
- Diffs de `Web.config`, `XMLConfig.xml` y `*.config` (`git_diff`, `git_diff_revision`, `svn_diff_revision`):
  `Data Source`, `User Id`, `Password` (y `Uid`, `Pwd`, elementos/atributos con nombre de secreto, `add key`
  que nombra un secreto) salen como `***`. El código C# no se enmascara: el revisor necesita verlo.

## 7. Trampas de Windows y Git Bash

- **MSYS convierte argumentos que empiezan por `/` en rutas.** Al llamar a ejecutables de Windows desde Bash
  (`cmdkey /list`, `TortoiseProc.exe /command:...`): `MSYS2_ARG_CONV_EXCL='*' cmdkey /list`.
- **Unidades mapeadas / `subst`** (p. ej. `N:` → `C:\Desarrollo\GIT`): `git rev-parse --git-dir` y
  `--git-common-dir` pueden salir con letras distintas para la misma carpeta. `detect_vcs` resuelve las rutas
  reales antes de decidir `is_worktree`; ⛔ no concluir «es un worktree» comparando las cadenas sin resolver.
- **AgendaWeb.csproj** (WebForms, .NET Framework) necesita el MSBuild de Visual Studio y `vstest.console.exe`:
  ya lo cubren `compile_check` y `run_tests`, que autodetectan el compilador y el runner
  (`hooks/lib-msbuild.ps1`, desde la 3.21.0). No compilar con `dotnet build`.

## 8. Ciclo de vida de las ramas

Tras integrar una rama:

1. Local: `git_branch_cleanup(workspace, branch)` → `git branch -d`. Si git dice que no está fusionada, se
   informa. ⛔ Nunca `-D` por iniciativa propia.
2. Remota: paso **aparte**, con su propia confirmación humana explícita →
   `git_branch_cleanup(workspace, branch, remote=true)`. Solo si está contenida en la rama por defecto del remoto.

Nunca la rama actual, main/master/trunk/develop ni la rama por defecto.
