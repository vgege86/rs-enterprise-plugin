"""
rs_git — capa Git de red y de higiene de secretos del plugin (3.33.0).

La usa scripts/rs_core.py (tools git_sync, git_push, git_diff, git_remote_check,
git_auth_diagnose, git_branch_cleanup, config_semantic_check y el enmascarado de los diffs).
Solo libreria estandar: tiene que funcionar desde la CLI aunque el servidor MCP no arranque.

Por que en Python y no en un hook PowerShell: lo critico aqui es el timeout duro con muerte del
arbol de procesos (git -> git-remote-https / ssh / credential helper) y eso subprocess lo hace
igual en Windows y en Linux; ademas se prueba con pytest contra repos git reales en CI.

Reglas que este modulo garantiza (references/git.md):
  - Ninguna orden de red puede quedarse esperando interaccion: sin prompt de terminal, sin
    askpass, sin dialogos del Git Credential Manager, ssh en BatchMode, timeout duro.
  - Todo fallo de red se clasifica: sin_credencial (a), credencial_rechazada (b),
    sin_respuesta (c) u otro.
  - Nunca force-push, nunca -D, nunca se construye un remoto con el token en la URL.
  - Toda salida pasa por el enmascarado de URLs con credenciales.
"""

import base64
import json
import os
import re
import signal
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------------------------------------
# Enmascarado de secretos
# ---------------------------------------------------------------------------------------------
MASK = "***"

# userinfo de una URL (https://usuario:token@host, https://token@host). Se enmascara entero:
# el usuario de un PAT de GitLab suele ser 'oauth2' o el propio login, y el token puede ir en
# cualquiera de las dos posiciones.
_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/\s@]+)@")

# Lineas clave=valor de un credential helper (git credential fill / get / cmdkey).
_CRED_LINE_RE = re.compile(
    r"(?im)^(\s*(?:username|password|oauth_refresh_token|credential|authtype|User|Usuario|Password|Contrase\S*)\s*[=:]\s*)(.+)$")

# Claves de cadena de conexion (.NET/Oracle/SQL Server) que no deben verse en un diff.
_CONN_KEY = r"(?:data\s+source|user\s+id|userid|uid|password|pwd)"
_CONN_PAIR_RE = re.compile(r"(?i)\b(" + _CONN_KEY + r")(\s*=\s*)((?:\([^;\"'<]*\))+|[^;\"'<]*)")

# Nombre de elemento/atributo/clave de appSettings que guarda un secreto de configuracion.
_SECRET_NAME = r"(?:data[_\-]?source|datasource|user[_\-]?id|userid|uid|usuario|user|password|passwd|pwd|contrase\S*?|clave|token|secret)"
_XML_ELEM_RE = re.compile(r"(?i)(<(" + _SECRET_NAME + r")\b[^>]*>)([^<]*)(</\2\s*>)")
_XML_ATTR_RE = re.compile(r"(?i)(\b" + _SECRET_NAME + r"\s*=\s*)(\"[^\"]*\"|'[^']*')")
_APPSETTING_RE = re.compile(
    r"(?i)(<add\b[^>]*\bkey\s*=\s*[\"'][^\"']*" + _SECRET_NAME + r"[^\"']*[\"'][^>]*\bvalue\s*=\s*)(\"[^\"]*\"|'[^']*')")

# Ficheros de configuracion cuyo diff se enmascara (Web.config, App.config, *.exe.config,
# XMLConfig.xml y cualquier *.config).
CONFIG_FILE_RE = re.compile(r"(?i)(\.config|xmlconfig\.xml)$")

# Cabeceras de fichero en un diff Git o SVN.
_DIFF_FILE_RES = (
    re.compile(r"^diff --git a/(.+?) b/(.+)$"),
    re.compile(r"^Index:\s+(.+)$"),
    re.compile(r"^\+\+\+ (?:b/)?(.+?)(?:\t.*)?$"),
)


def mask_urls(text):
    """Enmascara el userinfo de cualquier URL del texto (usuario y token)."""
    if not text:
        return text
    return _URL_USERINFO_RE.sub(lambda m: m.group(1) + MASK + "@", text)


def mask_credential_output(text):
    """Enmascara la salida de un credential helper: valores de username/password y URLs."""
    if not text:
        return text
    return mask_urls(_CRED_LINE_RE.sub(lambda m: m.group(1) + MASK, text))


def mask_config_text(text):
    """Enmascara Data Source, User Id y Password (y equivalentes) en texto de configuracion:
    cadenas de conexion, elementos/atributos XML con nombre de secreto y appSettings cuya
    clave nombra un secreto."""
    if not text:
        return text
    out = _APPSETTING_RE.sub(lambda m: m.group(1) + m.group(2)[0] + MASK + m.group(2)[0], text)
    out = _CONN_PAIR_RE.sub(lambda m: m.group(1) + m.group(2) + (MASK if m.group(3).strip() else m.group(3)), out)
    out = _XML_ELEM_RE.sub(lambda m: m.group(1) + (MASK if m.group(3).strip() else m.group(3)) + m.group(4), out)
    out = _XML_ATTR_RE.sub(lambda m: m.group(1) + m.group(2)[0] + MASK + m.group(2)[0], out)
    return mask_urls(out)


def mask_diff(diff_text):
    """Enmascara un diff Git/SVN: secretos de configuracion en los ficheros de configuracion y
    URLs con credenciales en todo el diff. El codigo C# no se toca (enmascarar 'password = x'
    en codigo dejaria al revisor sin contexto)."""
    if not diff_text:
        return diff_text
    salida, en_config = [], False
    for linea in diff_text.splitlines(keepends=True):
        cabecera = linea.rstrip("\r\n")
        for rx in _DIFF_FILE_RES:
            m = rx.match(cabecera)
            if m:
                en_config = bool(CONFIG_FILE_RE.search(m.group(m.lastindex).strip()))
                break
        salida.append(mask_config_text(linea) if en_config else mask_urls(linea))
    return "".join(salida)


def mask_result(obj):
    """Aplica mask_diff a los campos de diff de un resultado de hook (combined_diff,
    diff_content) y mask_urls al resto de cadenas, recursivamente."""
    if isinstance(obj, dict):
        return {k: (mask_diff(v) if isinstance(v, str) and k in ("combined_diff", "diff_content", "diff")
                    else mask_result(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_result(v) for v in obj]
    if isinstance(obj, str):
        return mask_urls(obj)
    return obj


# ---------------------------------------------------------------------------------------------
# Ejecucion de git sin interaccion y con timeout duro
# ---------------------------------------------------------------------------------------------
DEFAULT_TIMEOUT = 30
LOCAL_TIMEOUT = 60

# Clasificacion de fallos de red. El orden importa: (a) antes que (b), porque un 401 sin
# credencial termina en 'could not read Username', y (b) antes que (c).
_CLASE_A = re.compile(
    r"(?i)terminal prompts disabled|could not read (username|password)|no credential|"
    r"host key verification failed|unable to get password|askpass|"
    r"cannot prompt|interactive.*(disabled|never)")
_CLASE_B = re.compile(
    r"(?i)authentication failed|http basic: access denied|access denied|"
    r"returned error: 40[13]|\b40[13]\b.*(unauthori[sz]ed|forbidden)|"
    r"permission denied \(publickey|invalid (username or password|credentials)|"
    r"bad credentials|unauthori[sz]ed")
_CLASE_C = re.compile(
    r"(?i)could not resolve host|could not resolve hostname|connection timed out|"
    r"operation timed out|timed out|failed to connect|connection refused|"
    r"network is unreachable|no route to host|couldn't connect|connection reset|"
    r"unable to access .*: (recv|send) failure|ssl_connect|early eof")

CLASES = {
    "sin_credencial": "(a) No hay credencial para este remoto y no se puede pedir sin interaccion.",
    "credencial_rechazada": "(b) El servidor ha rechazado la credencial presentada.",
    "sin_respuesta": "(c) El servidor no responde (red, DNS, VPN, cortafuegos o timeout).",
    "otro": "Fallo no clasificado: ver detalle.",
}


def classify_failure(stderr, timed_out=False):
    """Clase del fallo de una orden git de red: sin_credencial | credencial_rechazada |
    sin_respuesta | otro."""
    if timed_out:
        return "sin_respuesta"
    texto = stderr or ""
    if _CLASE_A.search(texto):
        return "sin_credencial"
    if _CLASE_B.search(texto):
        return "credencial_rechazada"
    if _CLASE_C.search(texto):
        return "sin_respuesta"
    return "otro"


def _ssh_command(cwd, base_env, connect_timeout):
    """GIT_SSH_COMMAND que respeta el ssh configurado (GIT_SSH_COMMAND, core.sshCommand o
    GIT_SSH) y le anade el modo no interactivo: BatchMode/ConnectTimeout para OpenSSH,
    -batch para plink/TortoiseGitPlink (que si no abre un dialogo)."""
    base = base_env.get("GIT_SSH_COMMAND", "").strip()
    if not base:
        try:
            r = subprocess.run(["git", "config", "--get", "core.sshCommand"], cwd=cwd, capture_output=True,
                               text=True, timeout=10, stdin=subprocess.DEVNULL, env=base_env)
            base = (r.stdout or "").strip()
        except (OSError, subprocess.TimeoutExpired):
            base = ""
    if not base and base_env.get("GIT_SSH"):
        base = '"' + base_env["GIT_SSH"] + '"'
    if not base:
        base = "ssh"
    if "plink" in base.lower():
        return base if " -batch" in base else base + " -batch"
    return base + f" -o BatchMode=yes -o ConnectTimeout={int(connect_timeout)}"


def network_env(cwd, timeout=DEFAULT_TIMEOUT, base_env=None):
    """Entorno de una orden git de red: nada puede pedir interaccion y los mensajes salen en
    ingles (la clasificacion lee stderr)."""
    env = dict(os.environ if base_env is None else base_env)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "SSH_ASKPASS_REQUIRE": "never",
        "GCM_INTERACTIVE": "never",
        "GCM_MODAL_PROMPT": "false",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
        "GIT_HTTP_LOW_SPEED_TIME": str(max(5, int(timeout))),
        "LC_ALL": "C",
        "LANG": "C",
        "LANGUAGE": "C",
    })
    env["GIT_SSH_COMMAND"] = _ssh_command(cwd, env, min(10, max(3, int(timeout))))
    return env


# -c que neutralizan los askpass/dialogos configurados en .gitconfig.
_NET_CONFIG = ["-c", "core.askPass=", "-c", "credential.interactive=never", "-c", "credential.guiPrompt=false"]


def _kill_tree(proc):
    """Mata el proceso y sus hijos (git-remote-https, ssh, credential helper)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           timeout=15, stdin=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_git(args, cwd, timeout=LOCAL_TIMEOUT, network=False, base_env=None):
    """Ejecuta git. network=True aplica el entorno no interactivo y clasifica el fallo.
    Devuelve {ok, exit_code, stdout, stderr, timed_out[, clase, clase_detalle]}; stderr siempre
    enmascarado."""
    env = network_env(cwd, timeout, base_env) if network else dict(os.environ if base_env is None else base_env)
    cmd = ["git"] + (_NET_CONFIG if network else []) + list(args)
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **kwargs)
    except OSError as exc:
        return {"ok": False, "exit_code": None, "stdout": "", "stderr": f"no se pudo lanzar git: {exc}",
                "timed_out": False, "clase": "otro" if network else None}
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    stdout = (out or b"").decode("utf-8", errors="replace")
    stderr = mask_credential_output((err or b"").decode("utf-8", errors="replace")).strip()
    res = {"ok": (not timed_out) and proc.returncode == 0, "exit_code": None if timed_out else proc.returncode,
           "stdout": stdout, "stderr": stderr, "timed_out": timed_out}
    if timed_out:
        res["stderr"] = (stderr + f"\n[rs] timeout tras {timeout}s: proceso git terminado").strip()
    if network and not res["ok"]:
        res["clase"] = classify_failure(res["stderr"], timed_out)
        res["clase_detalle"] = CLASES[res["clase"]]
    return res


def _git_out(args, cwd):
    """stdout de una orden git local o None si falla."""
    r = run_git(args, cwd)
    return r["stdout"].strip() if r["ok"] else None


# ---------------------------------------------------------------------------------------------
# Rutas reales y worktrees (unidades mapeadas / subst en Windows)
# ---------------------------------------------------------------------------------------------
def real_path(p):
    """Ruta real normalizada. En Windows realpath resuelve subst y unidades mapeadas
    (N:\\... -> C:\\Desarrollo\\GIT\\... o \\\\servidor\\recurso\\...)."""
    return os.path.normcase(os.path.realpath(p)) if p else p


def repo_root(workspace):
    """Raiz del repo Git que contiene workspace, o None."""
    return _git_out(["rev-parse", "--show-toplevel"], workspace)


def worktree_info(workspace):
    """git-dir y git-common-dir absolutos, comparados DESPUES de resolver rutas reales.
    is_worktree solo es True si de verdad apuntan a carpetas distintas (con una unidad mapeada
    pueden diferir solo en la letra)."""
    git_dir = _git_out(["rev-parse", "--path-format=absolute", "--git-dir"], workspace)
    common = _git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], workspace)
    if git_dir is None or common is None:
        # git < 2.31 no tiene --path-format: rutas relativas al cwd.
        git_dir = _git_out(["rev-parse", "--git-dir"], workspace)
        common = _git_out(["rev-parse", "--git-common-dir"], workspace)
        if git_dir is None or common is None:
            return {}
        git_dir = os.path.join(workspace, git_dir) if not os.path.isabs(git_dir) else git_dir
        common = os.path.join(workspace, common) if not os.path.isabs(common) else common
    top = repo_root(workspace)
    return {
        "real_root": real_path(top) if top else None,
        "git_dir": real_path(git_dir),
        "git_common_dir": real_path(common),
        "is_worktree": real_path(git_dir) != real_path(common),
        "workspace_real": real_path(workspace),
    }


# ---------------------------------------------------------------------------------------------
# Remotos
# ---------------------------------------------------------------------------------------------
_SCP_RE = re.compile(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[^:/\s]+):(?P<path>(?!//).+)$")


def parse_remote_url(url):
    """{protocolo, host, puerto, path, usuario, tiene_password, credenciales_embebidas}.
    protocolo: https | http | ssh | git | file | local."""
    url = (url or "").strip()
    info = {"protocolo": "local", "host": None, "puerto": None, "path": url, "usuario": None,
            "credenciales_embebidas": False}
    if re.match(r"(?i)^[a-z][a-z0-9+.\-]*://", url):
        p = urllib.parse.urlsplit(url)
        proto = p.scheme.lower()
        proto = "ssh" if proto in ("ssh", "git+ssh", "ssh+git") else proto
        info.update(protocolo=proto, host=p.hostname, puerto=p.port, path=p.path.lstrip("/"), usuario=p.username)
        if proto in ("http", "https") and (p.password or (p.username and _parece_token(p.username))):
            info["credenciales_embebidas"] = True
        return info
    if re.match(r"^[A-Za-z]:[\\/]", url) or url.startswith(("\\\\", "/", ".")):
        return info
    m = _SCP_RE.match(url)
    if m:
        info.update(protocolo="ssh", host=m.group("host"), path=m.group("path"), usuario=m.group("user"))
    return info


def _parece_token(usuario):
    """Un 'usuario' de URL que en realidad es un token (glpat-..., ghp_..., 20+ caracteres)."""
    return bool(re.match(r"(?i)^(glpat-|gloas-|ghp_|github_pat_|gho_)", usuario)) or (
        len(usuario) >= 20 and re.fullmatch(r"[A-Za-z0-9_\-]+", usuario) is not None)


def ssh_only_hosts(env=None):
    """Hosts configurados como 'solo SSH' en RS_GIT_SSH_HOSTS ('host' o 'host:puerto_ssh',
    separados por ';' o ','). Configuracion por maquina: el plugin no lleva hosts de cliente."""
    raw = (env if env is not None else os.environ).get("RS_GIT_SSH_HOSTS", "")
    hosts = {}
    for item in re.split(r"[;,\s]+", raw):
        if not item:
            continue
        host, _, port = item.partition(":")
        hosts[host.lower()] = int(port) if port.isdigit() else None
    return hosts


def ssh_url_for(info, ssh_port=None, ssh_user="git"):
    """URL SSH equivalente a un remoto https (nunca con credenciales)."""
    path = info["path"].strip("/")
    if not path.endswith(".git"):
        path += ".git"
    if ssh_port and ssh_port != 22:
        return f"ssh://{ssh_user}@{info['host']}:{ssh_port}/{path}"
    return f"{ssh_user}@{info['host']}:{path}"


def remote_check(workspace, env=None):
    """Protocolo de cada remoto, credenciales embebidas y recomendacion de SSH para los hosts
    de RS_GIT_SSH_HOSTS. Nunca cambia nada: devuelve las ordenes exactas."""
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    out = _git_out(["remote", "-v"], root) or ""
    solo_ssh = ssh_only_hosts(env)
    remotos, avisos, ordenes = {}, [], []
    estado = "OK"
    for linea in out.splitlines():
        partes = linea.split()
        if len(partes) < 2:
            continue
        nombre, url = partes[0], partes[1]
        uso = partes[2].strip("()") if len(partes) > 2 else "fetch"
        info = parse_remote_url(url)
        r = remotos.setdefault(nombre, {"nombre": nombre, "urls": {}})
        r["urls"][uso] = mask_urls(url)
        r.update({k: info[k] for k in ("protocolo", "host", "puerto")})
        r["path"] = info["path"]
        if info["credenciales_embebidas"]:
            estado = "FAIL"
            limpia = mask_urls(url).replace(MASK + "@", "")
            avisos.append(f"El remoto '{nombre}' ({uso}) lleva credenciales embebidas en la URL: el token queda "
                          f"en .git/config en claro. Quitarlo y usar el credential helper o SSH.")
            ordenes.append(f'git -C "{root}" remote set-url {"--push " if uso == "push" else ""}{nombre} {limpia}')
        if info["protocolo"] in ("https", "http") and info["host"] and info["host"].lower() in solo_ssh:
            if estado == "OK":
                estado = "WARN"
            nueva = ssh_url_for(info, solo_ssh[info["host"].lower()])
            avisos.append(f"El remoto '{nombre}' apunta a {info['protocolo']}:// en {info['host']}, que esta "
                          f"configurado como solo SSH (RS_GIT_SSH_HOSTS): Git por HTTPS no funcionara. "
                          f"No se cambia automaticamente.")
            orden = f'git -C "{root}" remote set-url {"--push " if uso == "push" else ""}{nombre} {nueva}'
            if orden not in ordenes:
                ordenes.append(orden)
    return {
        "workspace": workspace,
        "root": root,
        "estado": estado,
        "remotos": list(remotos.values()),
        "hosts_solo_ssh": sorted(solo_ssh),
        "avisos": avisos,
        "ordenes": ordenes,
        "nota": "Ninguna orden se ha ejecutado: cambiar un remoto es decision humana." if ordenes else "",
    }


# ---------------------------------------------------------------------------------------------
# Sincronizacion con el remoto (fetch + ahead/behind)
# ---------------------------------------------------------------------------------------------
def _commits(root, rango, limite=20):
    out = _git_out(["log", "--date=short", "--format=%h%x1f%an%x1f%ad%x1f%s", f"-n{limite}", rango], root) or ""
    res = []
    for linea in out.splitlines():
        p = linea.split("\x1f")
        if len(p) == 4:
            res.append({"rev": p[0], "autor": p[1], "fecha": p[2], "mensaje": mask_urls(p[3])})
    return res


def _upstream(root):
    """(remoto, rama_remota, ref) del upstream de la rama actual, o (None, None, None)."""
    ref = _git_out(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], root)
    if not ref:
        return None, None, None
    rama = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], root) or ""
    remoto = _git_out(["config", "--get", f"branch.{rama}.remote"], root)
    merge = _git_out(["config", "--get", f"branch.{rama}.merge"], root) or ""
    return remoto, merge.replace("refs/heads/", "", 1) or None, ref


def sync_status(workspace, remote="origin", fetch=True, timeout=DEFAULT_TIMEOUT):
    """fetch (nunca pull) + posicion de la rama actual respecto a su upstream. Si el fetch
    falla, ahead/behind se calculan contra la copia local del remoto y datos_obsoletos=True."""
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    rama = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], root)
    res = {"workspace": workspace, "root": root, "rama": rama, "detached": rama == "HEAD"}
    up_remote, up_branch, up_ref = _upstream(root)
    remoto = up_remote or remote
    res["remoto"] = remoto

    if fetch:
        f = run_git(["fetch", "--no-tags", remoto], root, timeout=timeout, network=True)
        res["fetch"] = {"ok": f["ok"]}
        if not f["ok"]:
            res["fetch"].update(clase=f["clase"], clase_detalle=f["clase_detalle"], detalle=f["stderr"][-1500:])
    else:
        res["fetch"] = {"ok": None, "nota": "fetch=False: posicion respecto a la ultima copia local del remoto"}
    res["datos_obsoletos"] = res["fetch"]["ok"] is not True

    if not up_ref and rama and rama != "HEAD":
        candidato = f"{remoto}/{rama}"
        if _git_out(["rev-parse", "--verify", "--quiet", candidato], root):
            up_ref = candidato
            res["upstream_inferido"] = True
    res["upstream"] = up_ref

    if res["detached"]:
        res["estado"] = "detached"
    elif not up_ref:
        res["estado"] = "sin_upstream"
        res["ahead"] = int(_git_out(["rev-list", "--count", "HEAD", "--not", "--remotes"], root) or 0)
        res["behind"] = 0
        res["commits_por_delante"] = _commits(root, "HEAD --not --remotes") if res["ahead"] else []
    else:
        cuenta = (_git_out(["rev-list", "--left-right", "--count", f"HEAD...{up_ref}"], root) or "0 0").split()
        ahead, behind = int(cuenta[0]), int(cuenta[1])
        res.update(ahead=ahead, behind=behind)
        res["commits_por_delante"] = _commits(root, f"{up_ref}..HEAD") if ahead else []
        res["commits_por_detras"] = _commits(root, f"HEAD..{up_ref}") if behind else []
        res["estado"] = ("divergente" if ahead and behind else "por_detras" if behind
                         else "por_delante" if ahead else "al_dia")

    padres = (_git_out(["rev-list", "--parents", "-n1", "HEAD"], root) or "").split()
    res["head_es_merge"] = len(padres) > 2
    if res["head_es_merge"]:
        res["merge"] = {"commit": padres[0][:10], "padres": [p[:10] for p in padres[1:]]}
    rango_local = f"{up_ref}..HEAD" if up_ref else "HEAD --not --remotes"
    merges = _git_out(["rev-list", "--merges", "-n20", *rango_local.split()], root) or ""
    res["merges_sin_publicar"] = [m[:10] for m in merges.split()]
    res["integracion_pendiente_de_revision"] = bool(res["head_es_merge"] or res["merges_sin_publicar"])

    res["puede_hacer_push"] = bool(res["fetch"]["ok"] and not res["detached"] and res.get("behind", 0) == 0
                                   and res.get("ahead", 0) > 0)
    if res["estado"] in ("divergente", "por_detras"):
        res["accion"] = ("PARAR: la rama local y el remoto han avanzado por separado (o el remoto va por "
                         "delante). Mostrar los commits de cada lado y dejar que la persona decida "
                         "(git pull --rebase o git merge). Nunca resolverlo solo y nunca force-push.")
    return res


def push(workspace, set_upstream=False, remote="origin", timeout=60):
    """Push seguro: repite el fetch, se niega si la rama va por detras o diverge, si el fetch
    falla o si HEAD esta separado. No hay forma de forzar."""
    st = sync_status(workspace, remote=remote, fetch=True, timeout=min(timeout, DEFAULT_TIMEOUT))
    if "error" in st:
        return st
    base = {"workspace": workspace, "rama": st["rama"], "estado_sync": st["estado"],
            "ahead": st.get("ahead"), "behind": st.get("behind")}
    if not st["fetch"]["ok"]:
        return {**base, "success": False, "pushed": False, "fetch": st["fetch"],
                "error": "No se puede confirmar el estado del remoto (fetch fallido): no se hace push."}
    if st["detached"]:
        return {**base, "success": False, "pushed": False, "error": "HEAD separado (detached): no hay rama que empujar."}
    if st.get("behind", 0) > 0:
        return {**base, "success": False, "pushed": False,
                "commits_por_delante": st.get("commits_por_delante", []),
                "commits_por_detras": st.get("commits_por_detras", []),
                "error": "La rama va por detras del remoto o ha divergido: push rechazado. " + st.get("accion", "")}
    root = st["root"]
    rama = st["rama"]
    if st["estado"] == "sin_upstream" or st.get("upstream_inferido"):
        if not set_upstream:
            return {**base, "success": False, "pushed": False,
                    "error": f"La rama '{rama}' no tiene upstream. Repetir con set_upstream=True (crea "
                             f"{remote}/{rama}) solo si la persona lo ha confirmado."}
        args = ["push", "-u", remote, f"refs/heads/{rama}:refs/heads/{rama}"]
    else:
        if st.get("ahead", 0) == 0:
            return {**base, "success": True, "pushed": False, "nota": "Nada que publicar: la rama esta al dia."}
        up_remote, up_branch, _ = _upstream(root)
        args = ["push", up_remote or remote, f"HEAD:refs/heads/{up_branch or rama}"]
    r = run_git(args, root, timeout=timeout, network=True)
    out = {**base, "success": r["ok"], "pushed": r["ok"], "orden": "git " + " ".join(args),
           "salida": (r["stderr"] or r["stdout"])[-1500:]}
    if not r["ok"]:
        out.update(clase=r["clase"], clase_detalle=r["clase_detalle"])
        if r["clase"] in ("sin_credencial", "credencial_rechazada"):
            out["siguiente_paso"] = "git_auth_diagnose: no concluir 'token caducado' sin ese diagnostico."
    return out


# ---------------------------------------------------------------------------------------------
# Diff del working tree por lista explicita
# ---------------------------------------------------------------------------------------------
def _resolver_ficheros(root, files):
    """Rutas relativas a root de una lista explicita 'a;b;c'. Error en vacio, '.', la raiz,
    comodines o rutas fuera del repo."""
    lista = [f.strip().strip('"') for f in (files or "").split(";") if f.strip()]
    if not lista:
        return None, "files es obligatorio: lista explicita de ficheros separados por ';'"
    rel, root_real = [], real_path(root)
    for f in lista:
        if any(c in f for c in "*?[") or f in (".", "./", ".\\"):
            return None, f"ruta no permitida (comodin o raiz): {f}"
        absoluta = f if os.path.isabs(f) else os.path.join(root, f)
        r = real_path(absoluta)
        if r == root_real:
            return None, f"la raiz del repo no es un fichero: {f}"
        if not r.startswith(root_real + os.sep):
            return None, f"fuera del repo: {f}"
        rel.append(os.path.relpath(os.path.realpath(absoluta), os.path.realpath(root)).replace("\\", "/"))
    return rel, None


def diff_files(workspace, files, staged=False, max_diff_chars=15000):
    """git diff (o --staged) de una lista explicita de ficheros, enmascarado."""
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    rel, err = _resolver_ficheros(root, files)
    if err:
        return {"error": err, "workspace": workspace}
    args = ["diff", "--no-color", "--no-ext-diff"] + (["--staged"] if staged else []) + ["--"] + rel
    r = run_git(args, root)
    if not r["ok"]:
        return {"error": "git diff fallo: " + r["stderr"], "workspace": workspace}
    diff = mask_diff(r["stdout"])
    truncado = len(diff) > max_diff_chars
    return {"workspace": workspace, "staged": staged, "files": rel, "diff": diff[:max_diff_chars],
            "truncado": truncado, "enmascarado": "Data Source/User Id/Password en ficheros .config y XMLConfig.xml; "
                                                  "credenciales en URLs"}


# ---------------------------------------------------------------------------------------------
# Ciclo de vida de ramas
# ---------------------------------------------------------------------------------------------
_PROTEGIDAS = {"main", "master", "trunk", "develop", "development"}


def branch_cleanup(workspace, branch, remote=False, remote_name="origin", timeout=DEFAULT_TIMEOUT):
    """remote=False: borra la rama LOCAL solo con 'git branch -d' (si git dice que no esta
    fusionada, se informa y no se fuerza). remote=True: borra SOLO la rama remota, paso aparte
    que exige confirmacion humana explicita, y solo si esta contenida en la rama por defecto."""
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    branch = (branch or "").strip()
    if not branch or branch.startswith("-") or any(c in branch for c in " ~^:?*[\\"):
        return {"success": False, "error": f"nombre de rama no valido: '{branch}'"}
    actual = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], root)
    defecto = (_git_out(["symbolic-ref", "--short", f"refs/remotes/{remote_name}/HEAD"], root) or "")
    defecto_rama = defecto.split("/", 1)[1] if "/" in defecto else None
    if branch == actual:
        return {"success": False, "error": f"'{branch}' es la rama actual: cambiar de rama antes de borrarla."}
    if branch in _PROTEGIDAS or branch == defecto_rama:
        return {"success": False, "error": f"'{branch}' es una rama protegida (principal/por defecto): no se borra."}

    if not remote:
        if not _git_out(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], root):
            return {"success": False, "error": f"No existe la rama local '{branch}'."}
        r = run_git(["branch", "-d", branch], root)
        if r["ok"]:
            return {"success": True, "borrada": "local", "rama": branch, "salida": r["stdout"].strip(),
                    "siguiente_paso": f"La rama remota {remote_name}/{branch} sigue existiendo. Borrarla es un paso "
                                      f"aparte: solo con confirmacion explicita (remote=True)."}
        return {"success": False, "borrada": None, "rama": branch, "no_fusionada": "not fully merged" in r["stderr"],
                "error": r["stderr"],
                "nota": "git branch -d se niega porque la rama tiene commits que no estan integrados. "
                        "No se usa -D: decidir a mano si esos commits se pueden perder."}

    f = run_git(["fetch", "--no-tags", remote_name], root, timeout=timeout, network=True)
    if not f["ok"]:
        return {"success": False, "error": "fetch fallido: no se puede comprobar la rama remota.",
                "clase": f["clase"], "clase_detalle": f["clase_detalle"], "detalle": f["stderr"][-800:]}
    ref = f"refs/remotes/{remote_name}/{branch}"
    if not _git_out(["rev-parse", "--verify", "--quiet", ref], root):
        return {"success": False, "error": f"No existe la rama remota {remote_name}/{branch}."}
    if not defecto_rama:
        return {"success": False, "error": f"No se conoce la rama por defecto de {remote_name} "
                                           f"(git remote set-head {remote_name} --auto): no se puede comprobar que "
                                           f"la rama este integrada."}
    integrada = run_git(["merge-base", "--is-ancestor", ref, f"refs/remotes/{defecto}"], root)["ok"]
    if not integrada:
        return {"success": False, "error": f"{remote_name}/{branch} no esta integrada en {defecto}: no se borra."}
    r = run_git(["push", remote_name, "--delete", branch], root, timeout=timeout, network=True)
    out = {"success": r["ok"], "borrada": "remota" if r["ok"] else None, "rama": f"{remote_name}/{branch}",
           "salida": (r["stderr"] or r["stdout"])[-800:]}
    if not r["ok"]:
        out.update(clase=r["clase"], clase_detalle=r["clase_detalle"])
    return out


# ---------------------------------------------------------------------------------------------
# Diagnostico de autenticacion (GitLab)
# ---------------------------------------------------------------------------------------------
def _http(url, headers, timeout):
    """(status, json_o_None, error). Sin seguir redirecciones a login: un 302 a /users/sign_in
    es un rechazo."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(url, headers={"User-Agent": "rs-plugin-git-diag", **headers})
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(200000)
            try:
                return resp.status, json.loads(body.decode("utf-8", errors="replace")), None
            except ValueError:
                return resp.status, None, None
    except urllib.error.HTTPError as e:
        return e.code, None, None
    except (urllib.error.URLError, OSError, ssl.SSLError) as e:
        return None, None, f"{e.__class__.__name__}: {getattr(e, 'reason', e)}"


def _token_desde_glab(host, timeout):
    """Token de glab para el host (glab config get token --host). Nunca se devuelve en la salida."""
    for args in (["glab", "config", "get", "token", "--host", host], ["glab", "auth", "token", "--hostname", host]):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return None
        tok = (r.stdout or "").strip()
        if r.returncode == 0 and tok and " " not in tok:
            return tok
    return None


def auth_diagnose(workspace, remote="origin", timeout=10, token=None, env=None):
    """Arbol de decision para un fallo de autenticacion Git contra GitLab. No concluye 'token
    caducado' salvo que la API lo diga. El token se lee de GITLAB_TOKEN / GITLAB_PRIVATE_TOKEN o
    de glab, y nunca aparece en la salida."""
    env = os.environ if env is None else env
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    url = _git_out(["remote", "get-url", remote], root)
    if not url:
        return {"error": f"No existe el remoto '{remote}'", "workspace": workspace}
    info = parse_remote_url(url)
    if not info["host"]:
        return {"error": "El remoto no es una URL de servidor", "remoto": mask_urls(url)}
    esquema = info["protocolo"] if info["protocolo"] in ("http", "https") else "https"
    puerto = f":{info['puerto']}" if info["puerto"] and esquema in ("http", "https") and info["protocolo"] == esquema else ""
    base = f"{esquema}://{info['host']}{puerto}"
    proyecto = info["path"].strip("/")
    proyecto = proyecto[:-4] if proyecto.endswith(".git") else proyecto
    pasos, conclusion = [], {}
    res = {"workspace": workspace, "remoto": mask_urls(url), "protocolo": info["protocolo"], "host": info["host"],
           "proyecto": proyecto, "pasos": pasos}

    # Paso 0: la orden git real, sin interaccion.
    g = run_git(["ls-remote", "--heads", remote], root, timeout=max(timeout, 15), network=True)
    pasos.append({"paso": "git ls-remote", "ok": g["ok"], **({} if g["ok"] else
                  {"clase": g["clase"], "detalle": g["stderr"][-600:]})})
    if g["ok"]:
        res["conclusion"] = {"causa": "ninguna", "explicacion": "Git contra este remoto funciona ahora mismo: no hay "
                                                                "fallo de autenticacion que diagnosticar."}
        return res
    if g["clase"] == "sin_respuesta":
        res["conclusion"] = {"causa": "red", "explicacion": "El servidor no responde (DNS, VPN, cortafuegos o "
                                                            "timeout). No es un problema de credenciales."}
        return res

    token = token or env.get("GITLAB_TOKEN") or env.get("GITLAB_PRIVATE_TOKEN") or _token_desde_glab(info["host"], timeout)
    if not token:
        pasos.append({"paso": "token", "ok": False, "detalle": "Sin token: definir GITLAB_TOKEN o 'glab auth login'."})
        res["conclusion"] = {"causa": "sin_token_para_diagnostico",
                             "explicacion": "No hay token con el que probar la API: el diagnostico no puede seguir. "
                                            "No se concluye nada sobre la caducidad."}
        return res
    api = f"{base}/api/v4"
    h_tok = {"PRIVATE-TOKEN": token}

    # Paso 1: glab api user
    st, user, err = _http(f"{api}/user", h_tok, timeout)
    login = (user or {}).get("username") if isinstance(user, dict) else None
    pasos.append({"paso": "api /user (glab api user)", "http": st, "ok": st == 200, "usuario": login, "error": err})
    if st is None:
        res["conclusion"] = {"causa": "red", "explicacion": f"La API de {info['host']} no responde: {err}"}
        return res
    if st in (401, 403):
        # Paso 2 igualmente: a veces dice por que (expirado / revocado).
        st2, tok, _ = _http(f"{api}/personal_access_tokens/self", h_tok, timeout)
        pasos.append({"paso": "api /personal_access_tokens/self", "http": st2})
        res["conclusion"] = {"causa": "token_rechazado_por_api",
                             "explicacion": "La propia API rechaza el token (401/403): token caducado, revocado o "
                                            "mal copiado. Generar uno nuevo con scope read_repository/write_repository."}
        return res

    # Paso 2: scopes y caducidad
    st, tok, _ = _http(f"{api}/personal_access_tokens/self", h_tok, timeout)
    scopes = (tok or {}).get("scopes", []) if isinstance(tok, dict) else []
    paso2 = {"paso": "api /personal_access_tokens/self", "http": st, "scopes": scopes,
             "expira": (tok or {}).get("expires_at") if isinstance(tok, dict) else None,
             "activo": (tok or {}).get("active") if isinstance(tok, dict) else None}
    pasos.append(paso2)
    falta_scope = st == 200 and not ({"read_repository", "write_repository", "api"} & set(scopes))

    # Paso 3: access_level en el proyecto
    st, proj, _ = _http(f"{api}/projects/{urllib.parse.quote(proyecto, safe='')}", h_tok, timeout)
    nivel = None
    if isinstance(proj, dict):
        perms = proj.get("permissions") or {}
        nivel = max([(perms.get(k) or {}).get("access_level") or 0 for k in ("project_access", "group_access")] or [0])
    pasos.append({"paso": "api /projects/:id (access_level)", "http": st, "access_level": nivel,
                  "nota": "10 guest, 20 reporter (lee), 30 developer (push), 40 maintainer"})

    # Paso 4: info/refs con las cuatro formas de presentar el PAT
    def _formas(usuario):
        b = lambda u: "Basic " + base64.b64encode(f"{u}:{token}".encode()).decode()
        formas = []
        if usuario:
            formas.append(("usuario+PAT", {"Authorization": b(usuario)}))
        formas += [("oauth2+PAT", {"Authorization": b("oauth2")}), ("Bearer", {"Authorization": f"Bearer {token}"}),
                   ("PRIVATE-TOKEN", {"PRIVATE-TOKEN": token})]
        return formas

    def _info_refs(path):
        resultados = {}
        for nombre, h in _formas(login):
            s, _, e = _http(f"{base}/{path}.git/info/refs?service=git-upload-pack", h, timeout)
            resultados[nombre] = s if s is not None else e
        return resultados

    refs = _info_refs(proyecto)
    pasos.append({"paso": "info/refs del repo (curl directo)", "resultados": refs})
    ok_forma = [k for k, v in refs.items() if v == 200]

    # Paso 5: otro repo del mismo servidor
    otro_ok = None
    st, lista, _ = _http(f"{api}/projects?membership=true&simple=true&per_page=10&order_by=last_activity_at", h_tok, timeout)
    otro = next((p.get("path_with_namespace") for p in (lista or []) if isinstance(p, dict)
                 and p.get("path_with_namespace") and p.get("path_with_namespace") != proyecto), None)
    if otro:
        refs2 = _info_refs(otro)
        otro_ok = [k for k, v in refs2.items() if v == 200]
        pasos.append({"paso": "info/refs de otro repo del servidor", "repo": otro, "resultados": refs2})
    else:
        pasos.append({"paso": "info/refs de otro repo del servidor", "omitido": "no hay otro proyecto visible"})

    if falta_scope:
        conclusion = {"causa": "scope_insuficiente",
                      "explicacion": f"El token es valido pero sus scopes ({', '.join(scopes) or 'ninguno'}) no "
                                     f"permiten Git: hace falta read_repository (y write_repository para push)."}
    elif nivel is not None and nivel < 20:
        conclusion = {"causa": "permiso_en_proyecto",
                      "explicacion": f"access_level {nivel} en {proyecto}: no alcanza para leer el repo por Git."}
    elif ok_forma:
        conclusion = {"causa": "credencial_local",
                      "explicacion": f"El servidor acepta el token por Git con la forma {ok_forma[0]}: lo que falla "
                                     f"es la credencial guardada en esta maquina (usuario o token antiguos en el "
                                     f"credential helper). Corregirla ahi; nunca meter el token en la URL del remoto.",
                      "formas_validas": ok_forma}
    elif otro_ok:
        conclusion = {"causa": "repositorio",
                      "explicacion": f"Con el mismo token Git funciona en {otro} pero no en {proyecto}: revisar "
                                     f"permisos o restricciones de ese proyecto."}
    else:
        conclusion = {"causa": "servidor",
                      "explicacion": "La API acepta el token (scopes y permisos correctos) pero Git sobre HTTPS lo "
                                     "rechaza con las cuatro formas y en mas de un repo: la causa esta en el servidor, "
                                     "no en el token. Usar SSH para este host (ver git_remote_check / RS_GIT_SSH_HOSTS)."}
        if info["protocolo"] in ("http", "https"):
            conclusion["orden_ssh"] = f'git -C "{root}" remote set-url {remote} {ssh_url_for(info)}'
            conclusion["nota"] = "No se cambia el remoto automaticamente."
    res["conclusion"] = conclusion
    return json.loads(mask_credential_output(json.dumps(res, ensure_ascii=False)).replace(token, MASK))


# ---------------------------------------------------------------------------------------------
# Revision semantica de ficheros de configuracion tras integrar
# ---------------------------------------------------------------------------------------------
_CONFLICT_RE = re.compile(r"^(<<<<<<<|=======|>>>>>>>)( |$)", re.M)
_ID_ATTRS = ("key", "name", "id")


def _clave_elem(elem):
    tag = elem.tag.split("}", 1)[-1]
    for a in _ID_ATTRS:
        if a in elem.attrib:
            return f"{tag}[@{a}='{elem.attrib[a]}']"
    return tag


def _valor_elem(elem):
    attrs = {k: v for k, v in elem.attrib.items() if k not in _ID_ATTRS}
    texto = (elem.text or "").strip()
    if not attrs and (not texto or len(elem)):
        return None
    partes = [f"{k}={attrs[k]}" for k in sorted(attrs)]
    if texto and not len(elem):
        partes.append(texto)
    return " ".join(partes)


def config_map(text):
    """(mapa ruta->valor, duplicados[], error). Ruta = cadena de elementos con su atributo
    identificador (key/name/id). Un elemento sin identificador repetido entre hermanos no es
    duplicado (listas legitimas); uno CON identificador repetido si."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        raiz = ET.fromstring(text)
    except ET.ParseError as e:
        return {}, [], f"XML no valido: {e}"
    mapa, dups = {}, []

    def visitar(elem, ruta):
        vistos = {}
        for hijo in elem:
            if not isinstance(hijo.tag, str):
                continue
            clave = _clave_elem(hijo)
            con_id = any(a in hijo.attrib for a in _ID_ATTRS)
            n = vistos.get(clave, 0)
            vistos[clave] = n + 1
            if n and con_id:
                dups.append(f"{ruta}/{clave}")
            sub = f"{ruta}/{clave}" + (f"[{n + 1}]" if n and not con_id else "")
            v = _valor_elem(hijo)
            if v is not None and sub not in mapa:
                mapa[sub] = v
            visitar(hijo, sub)

    visitar(raiz, _clave_elem(raiz))
    return mapa, sorted(set(dups)), None


def _mascara_valor(clave, valor):
    if valor is None:
        return None
    if re.search(r"(?i)" + _SECRET_NAME, clave):
        return MASK
    return mask_config_text(valor)


def _show(root, rev, path):
    r = run_git(["show", f"{rev}:{path}"], root)
    return r["stdout"] if r["ok"] else None


def config_semantic_check(workspace, rev="HEAD", files=""):
    """Revisa los ficheros de configuracion (.config, XMLConfig.xml) tras integrar: marcadores
    de conflicto, XML valido, claves duplicadas y, si rev es un merge, claves cambiadas de forma
    distinta en cada lado respecto a la base. rev='' revisa el working tree. Valores enmascarados."""
    root = repo_root(workspace)
    if root is None:
        return {"error": "No es un repositorio Git", "workspace": workspace}
    padres = []
    if rev:
        linea = _git_out(["rev-list", "--parents", "-n1", rev], root)
        if linea is None:
            return {"error": f"revision no encontrada: {rev}"}
        padres = linea.split()[1:]
    if files:
        lista, err = _resolver_ficheros(root, files)
        if err:
            return {"error": err}
    elif rev:
        nombres = set()
        for p in padres or []:
            nombres.update((_git_out(["diff", "--name-only", p, rev], root) or "").splitlines())
        if not padres:
            nombres.update((_git_out(["show", "--name-only", "--format=", rev], root) or "").splitlines())
        lista = sorted(n for n in nombres if CONFIG_FILE_RE.search(n))
    else:
        cambiados = (_git_out(["diff", "--name-only", "HEAD"], root) or "").splitlines()
        lista = sorted(n for n in cambiados if CONFIG_FILE_RE.search(n))
    es_merge = len(padres) > 1
    base = _git_out(["merge-base", padres[0], padres[1]], root) if es_merge else None
    informes, estado = [], "OK"
    for path in lista:
        if rev:
            texto = _show(root, rev, path)
        else:
            try:
                with open(os.path.join(root, path), encoding="utf-8-sig", errors="replace") as fh:
                    texto = fh.read()
            except OSError:
                texto = None
        if texto is None:
            informes.append({"file": path, "eliminado": True})
            continue
        inf = {"file": path}
        marcas = [i + 1 for i, l in enumerate(texto.splitlines()) if _CONFLICT_RE.match(l)]
        if marcas:
            inf["marcadores_conflicto"] = marcas
            estado = "FAIL"
        mapa, dups, err = config_map(texto)
        inf["xml_valido"] = err is None
        if err:
            inf["error_xml"] = err
            estado = "FAIL"
        if dups:
            inf["duplicados"] = dups
            estado = "FAIL" if estado == "FAIL" else "WARN"
        if es_merge and err is None:
            m_base = config_map(_show(root, base, path) or "<x/>")[0] if base else {}
            m_ours = config_map(_show(root, padres[0], path) or "<x/>")[0]
            m_theirs = config_map(_show(root, padres[1], path) or "<x/>")[0]
            divergentes = []
            for k in sorted(set(m_ours) | set(m_theirs)):
                b, o, t = m_base.get(k), m_ours.get(k), m_theirs.get(k)
                if o != b and t != b and o != t:
                    divergentes.append({"clave": k, "base": _mascara_valor(k, b), "ours": _mascara_valor(k, o),
                                        "theirs": _mascara_valor(k, t), "final": _mascara_valor(k, mapa.get(k)),
                                        "final_es_uno_de_los_lados": mapa.get(k) in (o, t)})
            if divergentes:
                inf["cambios_divergentes"] = divergentes
                if estado == "OK":
                    estado = "WARN"
        informes.append(inf)
    return {"workspace": workspace, "rev": rev or "WORKTREE", "es_merge": es_merge,
            "padres": [p[:10] for p in padres], "base": base[:10] if base else None,
            "estado": estado, "ficheros": informes,
            "nota": ("cambios_divergentes = la misma clave cambiada de forma distinta en cada rama: git puede "
                     "haberla fusionado sin conflicto textual y aun asi el valor final ser incorrecto. Revisar "
                     "cada una con la persona.") if es_merge else ""}
