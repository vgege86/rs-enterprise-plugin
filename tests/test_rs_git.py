"""
Capa Git de red e higiene de secretos (scripts/rs_git.py, 3.33.0).

Que se fija aqui, siempre con repos git reales y servidores locales (sin red externa):
  1. Ninguna orden de red se queda esperando interaccion y su fallo se clasifica:
     sin_credencial (a), credencial_rechazada (b), sin_respuesta (c).
  2. git_sync informa de ahead/behind/divergencia y git_push se niega a empujar si la rama va
     por detras; no existe forma de forzar.
  3. Enmascarado: URLs con token, salida de credential helper y Data Source/User Id/Password en
     diffs de ficheros de configuracion.
  4. Remotos https hacia hosts de RS_GIT_SSH_HOSTS -> aviso con la orden exacta, sin cambiar nada.
  5. Ramas: 'git branch -d' nunca se convierte en -D; la rama remota es un paso aparte.
  6. Revision semantica de .config tras un merge sin conflicto textual.
  7. Diagnostico de autenticacion: si la API acepta el token y Git HTTPS no, la causa es del
     servidor, no 'token caducado'.
"""
import http.server
import importlib.util
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("rs_git_t", _RAIZ / "scripts" / "rs_git.py")
g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(g)

pytestmark = pytest.mark.skipif(subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
                                reason="git no disponible")


@pytest.fixture(autouse=True)
def _git_aislado(monkeypatch, tmp_path):
    """Sin configuracion global/sistema (ni credential helpers de la maquina) y sin proxy para
    los servidores locales."""
    vacio = tmp_path / "gitconfig-vacio"
    vacio.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(vacio))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy",
              "GIT_SSH_COMMAND", "GIT_SSH", "RS_GIT_SSH_HOSTS", "GITLAB_TOKEN", "GITLAB_PRIVATE_TOKEN"):
        monkeypatch.delenv(v, raising=False)


def _git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _commit(repo, nombre, contenido, msg):
    (Path(repo) / nombre).write_text(contenido)
    _git(repo, "add", nombre)
    _git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def remoto_y_clon(tmp_path):
    """Repo bare + clon con un commit publicado en main."""
    bare = tmp_path / "remoto.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    clon = tmp_path / "clon"
    _git(tmp_path, "clone", "-q", str(bare), str(clon))
    _commit(clon, "a.txt", "uno\n", "inicial")
    _git(clon, "push", "-q", "-u", "origin", "main")
    _git(clon, "remote", "set-head", "origin", "--auto")
    return bare, clon


def _otro_clon(tmp_path, bare, nombre="otro"):
    destino = tmp_path / nombre
    _git(tmp_path, "clone", "-q", str(bare), str(destino))
    return destino


# ---------------------------------------------------------------------------------------------
# Enmascarado
# ---------------------------------------------------------------------------------------------
def test_mask_urls_quita_usuario_y_token():
    t = "fatal: unable to access 'https://oauth2:glpat-ABCDEF123@git.ejemplo.invalid/g/p.git/'"
    m = g.mask_urls(t)
    assert "glpat" not in m and "oauth2" not in m
    assert "https://***@git.ejemplo.invalid/g/p.git" in m


def test_mask_credential_output():
    salida = "protocol=https\nhost=git.ejemplo.invalid\nusername=pepe\npassword=glpat-XYZ\n"
    m = g.mask_credential_output(salida)
    assert "pepe" not in m and "glpat-XYZ" not in m
    assert "host=git.ejemplo.invalid" in m


def test_mask_diff_solo_en_ficheros_de_configuracion():
    diff = (
        "diff --git a/AgendaWeb/Web.config b/AgendaWeb/Web.config\n"
        "-    <add name=\"BD\" connectionString=\"Data Source=SRV01/ORCL;User Id=USU_APP;Password=Secreta1;\" />\n"
        "+    <add name=\"BD\" connectionString=\"Data Source=(DESCRIPTION=(ADDRESS=(HOST=srv02)));User ID=USU2;Password=Otra2\" />\n"
        "+    <add key=\"PasswordServicio\" value=\"clave123\" />\n"
        "diff --git a/Batch/XMLConfig.xml b/Batch/XMLConfig.xml\n"
        "+  <Password>abc</Password><Usuario>yo</Usuario><DataSource>SRV9</DataSource>\n"
        "diff --git a/Batch/Proc.cs b/Batch/Proc.cs\n"
        "+    var password = txtPassword.Text; // Password=nada\n"
    )
    m = g.mask_diff(diff)
    for secreto in ("SRV01", "USU_APP", "Secreta1", "srv02", "USU2", "Otra2", "clave123", ">abc<", ">yo<", "SRV9"):
        assert secreto not in m, secreto
    assert "Data Source=***" in m and "Password=***" in m
    # El codigo C# no se enmascara: el revisor necesita verlo.
    assert "var password = txtPassword.Text; // Password=nada" in m


def test_mask_diff_svn_index():
    diff = "Index: trunk/App.config\n===\n+<add name=\"x\" connectionString=\"User Id=A;Password=B\"/>\n"
    m = g.mask_diff(diff)
    assert "User Id=***" in m and "Password=***" in m


def test_mask_result_recursivo():
    r = g.mask_result({"combined_diff": "diff --git a/Web.config b/Web.config\n+Password=x;\n",
                       "commits": [{"message": "ver https://u:t@h/x"}]})
    assert "Password=***" in r["combined_diff"]
    assert r["commits"][0]["message"] == "ver https://***@h/x"


# ---------------------------------------------------------------------------------------------
# Clasificacion
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("stderr,clase", [
    ("fatal: could not read Username for 'https://h': terminal prompts disabled", "sin_credencial"),
    ("Host key verification failed.", "sin_credencial"),
    ("remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://h/x.git/'", "credencial_rechazada"),
    ("git@h: Permission denied (publickey).", "credencial_rechazada"),
    ("fatal: unable to access 'https://h/': The requested URL returned error: 403", "credencial_rechazada"),
    ("fatal: unable to access 'https://h/': Could not resolve host: h", "sin_respuesta"),
    ("ssh: connect to host h port 22: Connection timed out", "sin_respuesta"),
    ("fatal: unable to access 'https://h/': Failed to connect to h port 443: Connection refused", "sin_respuesta"),
    ("fatal: 'x' does not appear to be a git repository", "otro"),
])
def test_clasificacion(stderr, clase):
    assert g.classify_failure(stderr) == clase


def test_timeout_siempre_es_sin_respuesta():
    assert g.classify_failure("Authentication failed", timed_out=True) == "sin_respuesta"


def test_entorno_de_red_no_interactivo(tmp_path):
    env = g.network_env(str(tmp_path), 20, base_env={"PATH": os.environ.get("PATH", "")})
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
    assert env["GCM_INTERACTIVE"] == "never"
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"] and "ConnectTimeout=" in env["GIT_SSH_COMMAND"]


def test_plink_recibe_batch(tmp_path):
    env = g.network_env(str(tmp_path), 20, base_env={"PATH": os.environ.get("PATH", ""),
                                                     "GIT_SSH": r"C:\Program Files\TortoiseGit\bin\TortoiseGitPlink.exe"})
    assert env["GIT_SSH_COMMAND"].endswith(" -batch")


# ---------------------------------------------------------------------------------------------
# Servidores locales para (a), (b), (c)
# ---------------------------------------------------------------------------------------------
class _Handler(http.server.BaseHTTPRequestHandler):
    rutas = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        auth = self.headers.get("Authorization", "") + "|" + self.headers.get("PRIVATE-TOKEN", "")
        for prefijo, fn in self.rutas.items():
            if self.path.startswith(prefijo):
                status, cuerpo = fn(self.path, auth)
                break
        else:
            status, cuerpo = 401, None
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="GitLab"')
        if cuerpo is not None:
            datos = json.dumps(cuerpo).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(datos)))
            self.end_headers()
            self.wfile.write(datos)
        else:
            self.send_header("Content-Length", "0")
            self.end_headers()


@pytest.fixture
def servidor():
    """Servidor HTTP local; las rutas se configuran en cada test."""
    handler = type("H", (_Handler,), {"rutas": {}})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    yield srv, handler
    srv.shutdown()


def _repo_con_remoto(tmp_path, url):
    repo = tmp_path / "ws"
    _git(tmp_path, "init", "-q", str(repo))
    _commit(repo, "a.txt", "x\n", "c")
    _git(repo, "remote", "add", "origin", url)
    return repo


def test_a_sin_credencial_no_se_cuelga(tmp_path, servidor):
    srv, _ = servidor
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{srv.server_port}/g/p.git")
    t0 = time.time()
    r = g.run_git(["ls-remote", "origin"], str(repo), timeout=20, network=True)
    assert not r["ok"] and r["clase"] == "sin_credencial", r
    assert time.time() - t0 < 15


def test_b_credencial_rechazada_y_salida_enmascarada(tmp_path, servidor):
    srv, _ = servidor
    repo = _repo_con_remoto(tmp_path, f"http://usuario:glpat-SECRETO99@127.0.0.1:{srv.server_port}/g/p.git")
    r = g.run_git(["ls-remote", "origin"], str(repo), timeout=20, network=True)
    assert not r["ok"] and r["clase"] == "credencial_rechazada", r
    assert "glpat-SECRETO99" not in r["stderr"]


def test_c_puerto_cerrado(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{puerto}/g/p.git")
    r = g.run_git(["ls-remote", "origin"], str(repo), timeout=20, network=True)
    assert not r["ok"] and r["clase"] == "sin_respuesta", r


def test_c_servidor_mudo_se_corta_por_timeout(tmp_path):
    """Acepta la conexion y nunca contesta: sin timeout duro git se quedaria colgado."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    conexiones = []
    parar = threading.Event()

    def aceptar():
        s.settimeout(0.5)
        while not parar.is_set():
            try:
                conexiones.append(s.accept()[0])
            except OSError:
                pass

    threading.Thread(target=aceptar, daemon=True).start()
    try:
        repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{s.getsockname()[1]}/g/p.git")
        t0 = time.time()
        r = g.run_git(["ls-remote", "origin"], str(repo), timeout=3, network=True)
        assert r["timed_out"] and r["clase"] == "sin_respuesta"
        assert time.time() - t0 < 20
    finally:
        parar.set()
        for c in conexiones:
            c.close()
        s.close()


# ---------------------------------------------------------------------------------------------
# Sincronizacion y push
# ---------------------------------------------------------------------------------------------
def test_sync_al_dia(remoto_y_clon):
    _, clon = remoto_y_clon
    st = g.sync_status(str(clon))
    assert st["fetch"]["ok"] and st["estado"] == "al_dia" and st["ahead"] == 0 and st["behind"] == 0


def test_sync_divergente_y_push_rechazado(tmp_path, remoto_y_clon):
    bare, clon = remoto_y_clon
    otro = _otro_clon(tmp_path, bare)
    _commit(otro, "b.txt", "de otro\n", "remoto avanza")
    _git(otro, "push", "-q")
    _commit(clon, "c.txt", "mio\n", "local avanza")
    st = g.sync_status(str(clon))
    assert st["estado"] == "divergente" and st["ahead"] == 1 and st["behind"] == 1
    assert st["commits_por_detras"][0]["mensaje"] == "remoto avanza"
    assert "PARAR" in st["accion"] and not st["puede_hacer_push"]
    p = g.push(str(clon))
    assert p["success"] is False and p["pushed"] is False
    # El remoto sigue sin el commit local: nada se ha forzado.
    assert "local avanza" not in _git(bare, "log", "--format=%s", "main")


def test_push_por_delante(remoto_y_clon):
    bare, clon = remoto_y_clon
    _commit(clon, "d.txt", "x\n", "nuevo")
    st = g.sync_status(str(clon))
    assert st["estado"] == "por_delante" and st["puede_hacer_push"]
    p = g.push(str(clon))
    assert p["success"] and p["pushed"], p
    assert "nuevo" in _git(bare, "log", "--format=%s", "main")


def test_push_sin_upstream_exige_set_upstream(remoto_y_clon):
    bare, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "tarea-1")
    _commit(clon, "e.txt", "x\n", "en rama")
    p = g.push(str(clon))
    assert p["success"] is False and "set_upstream" in p["error"]
    p = g.push(str(clon), set_upstream=True)
    assert p["success"], p
    assert _git(bare, "branch", "--list", "tarea-1")


def test_push_con_fetch_fallido_no_empuja(tmp_path, remoto_y_clon):
    _, clon = remoto_y_clon
    _commit(clon, "f.txt", "x\n", "nuevo")
    _git(clon, "remote", "set-url", "origin", str(tmp_path / "no-existe.git"))
    p = g.push(str(clon))
    assert p["success"] is False and p["fetch"]["ok"] is False


def test_sync_detecta_merge_sin_publicar(tmp_path, remoto_y_clon):
    bare, clon = remoto_y_clon
    otro = _otro_clon(tmp_path, bare)
    _commit(otro, "b.txt", "de otro\n", "remoto avanza")
    _git(otro, "push", "-q")
    _commit(clon, "c.txt", "mio\n", "local avanza")
    _git(clon, "pull", "-q", "--no-rebase", "--no-edit")
    st = g.sync_status(str(clon))
    assert st["head_es_merge"] and st["merges_sin_publicar"] and st["integracion_pendiente_de_revision"]


# ---------------------------------------------------------------------------------------------
# Remotos y SSH
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url,proto,host,path", [
    ("https://git.ejemplo.invalid/g/p.git", "https", "git.ejemplo.invalid", "g/p.git"),
    ("git@git.ejemplo.invalid:g/p.git", "ssh", "git.ejemplo.invalid", "g/p.git"),
    ("ssh://git@git.ejemplo.invalid:2222/g/p.git", "ssh", "git.ejemplo.invalid", "g/p.git"),
    (r"C:\Desarrollo\GIT\repo", "local", None, r"C:\Desarrollo\GIT\repo"),
])
def test_parse_remote_url(url, proto, host, path):
    i = g.parse_remote_url(url)
    assert (i["protocolo"], i["host"], i["path"]) == (proto, host, path)


def test_remote_check_https_a_host_solo_ssh(tmp_path):
    repo = _repo_con_remoto(tmp_path, "https://git.ejemplo.invalid/grupo/proyecto")
    rc = g.remote_check(str(repo), env={"RS_GIT_SSH_HOSTS": "git.ejemplo.invalid"})
    assert rc["estado"] == "WARN"
    assert any(o.endswith("remote set-url origin git@git.ejemplo.invalid:grupo/proyecto.git") for o in rc["ordenes"])
    # No ha cambiado nada.
    assert _git(repo, "remote", "get-url", "origin") == "https://git.ejemplo.invalid/grupo/proyecto"


def test_remote_check_puerto_ssh_no_estandar(tmp_path):
    repo = _repo_con_remoto(tmp_path, "https://git.ejemplo.invalid/g/p.git")
    rc = g.remote_check(str(repo), env={"RS_GIT_SSH_HOSTS": "otro.invalid;git.ejemplo.invalid:2222"})
    assert any("ssh://git@git.ejemplo.invalid:2222/g/p.git" in o for o in rc["ordenes"])


def test_remote_check_token_embebido_es_fail_y_no_se_muestra(tmp_path):
    repo = _repo_con_remoto(tmp_path, "https://oauth2:glpat-TOKEN123@git.ejemplo.invalid/g/p.git")
    rc = g.remote_check(str(repo), env={})
    assert rc["estado"] == "FAIL"
    assert "glpat-TOKEN123" not in json.dumps(rc)
    assert any(o.endswith("origin https://git.ejemplo.invalid/g/p.git") for o in rc["ordenes"])


def test_remote_check_ssh_ok(tmp_path):
    repo = _repo_con_remoto(tmp_path, "git@git.ejemplo.invalid:g/p.git")
    rc = g.remote_check(str(repo), env={"RS_GIT_SSH_HOSTS": "git.ejemplo.invalid"})
    assert rc["estado"] == "OK" and not rc["ordenes"]


# ---------------------------------------------------------------------------------------------
# Diff enmascarado por lista explicita
# ---------------------------------------------------------------------------------------------
def test_diff_files_enmascara_y_exige_lista(remoto_y_clon):
    _, clon = remoto_y_clon
    _commit(clon, "Web.config", '<configuration><connectionStrings><add name="BD" connectionString="Data Source=X;User Id=U;Password=P"/></connectionStrings></configuration>\n', "cfg")
    (Path(clon) / "Web.config").write_text('<configuration><connectionStrings><add name="BD" connectionString="Data Source=Y;User Id=U2;Password=P2"/></connectionStrings></configuration>\n')
    d = g.diff_files(str(clon), "Web.config")
    assert "Password=***" in d["diff"] and "P2" not in d["diff"] and "U2" not in d["diff"]
    for malo in ("", ".", "*.config", str(clon), "../fuera.txt"):
        assert "error" in g.diff_files(str(clon), malo), malo


# ---------------------------------------------------------------------------------------------
# Ramas
# ---------------------------------------------------------------------------------------------
def test_branch_d_nunca_fuerza(remoto_y_clon):
    _, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "sin-integrar")
    _commit(clon, "g.txt", "x\n", "sin integrar")
    _git(clon, "checkout", "-q", "main")
    r = g.branch_cleanup(str(clon), "sin-integrar")
    assert r["success"] is False and r["no_fusionada"]
    assert _git(clon, "branch", "--list", "sin-integrar")


def test_branch_local_integrada_y_remota_aparte(remoto_y_clon):
    bare, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "tarea-2")
    _commit(clon, "h.txt", "x\n", "tarea 2")
    _git(clon, "push", "-q", "-u", "origin", "tarea-2")
    _git(clon, "checkout", "-q", "main")
    _git(clon, "merge", "-q", "--ff-only", "tarea-2")
    _git(clon, "push", "-q")
    r = g.branch_cleanup(str(clon), "tarea-2")
    assert r["success"] and r["borrada"] == "local" and "remote=True" in r["siguiente_paso"]
    # La remota sigue ahi hasta el paso explicito.
    assert _git(bare, "branch", "--list", "tarea-2")
    r = g.branch_cleanup(str(clon), "tarea-2", remote=True)
    assert r["success"] and r["borrada"] == "remota", r
    assert not _git(bare, "branch", "--list", "tarea-2")


def test_branch_remota_no_integrada_no_se_borra(remoto_y_clon):
    bare, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "tarea-3")
    _commit(clon, "i.txt", "x\n", "tarea 3")
    _git(clon, "push", "-q", "-u", "origin", "tarea-3")
    _git(clon, "checkout", "-q", "main")
    r = g.branch_cleanup(str(clon), "tarea-3", remote=True)
    assert r["success"] is False and "no esta integrada" in r["error"]
    assert _git(bare, "branch", "--list", "tarea-3")


@pytest.mark.parametrize("rama", ["main", "master", "develop"])
def test_branch_protegidas(remoto_y_clon, rama):
    _, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "otra")
    assert g.branch_cleanup(str(clon), rama)["success"] is False


def test_branch_actual_no(remoto_y_clon):
    _, clon = remoto_y_clon
    _git(clon, "checkout", "-q", "-b", "actual")
    assert "rama actual" in g.branch_cleanup(str(clon), "actual")["error"]


# ---------------------------------------------------------------------------------------------
# Revision semantica de configuracion
# ---------------------------------------------------------------------------------------------
_CFG_BASE = """<?xml version="1.0"?>
<configuration>
  <appSettings>
    <add key="A" value="1" />


    <add key="B" value="2" />


    <add key="C" value="3" />
  </appSettings>
</configuration>
"""


def test_config_merge_limpio_con_claves_divergentes(remoto_y_clon):
    _, clon = remoto_y_clon
    _commit(clon, "Web.config", _CFG_BASE, "cfg base")
    _git(clon, "checkout", "-q", "-b", "rama1")
    _commit(clon, "Web.config", _CFG_BASE.replace('<add key="A" value="1" />',
                                                  '<add key="A" value="1" />\n    <add key="Timeout" value="30" />'), "r1")
    _git(clon, "checkout", "-q", "main")
    _commit(clon, "Web.config", _CFG_BASE.replace('<add key="C" value="3" />',
                                                  '<add key="C" value="3" />\n    <add key="Timeout" value="60" />'), "r2")
    _git(clon, "merge", "-q", "--no-edit", "rama1")  # sin conflicto textual
    r = g.config_semantic_check(str(clon), "HEAD")
    assert r["es_merge"] and r["estado"] in ("WARN", "FAIL")
    f = r["ficheros"][0]
    assert f["file"] == "Web.config" and f["xml_valido"]
    assert any("Timeout" in d for d in f["duplicados"])
    assert any("Timeout" in d["clave"] for d in f["cambios_divergentes"])


def test_config_marcadores_de_conflicto_en_working_tree(remoto_y_clon):
    _, clon = remoto_y_clon
    _commit(clon, "XMLConfig.xml", "<cfg><Ruta>a</Ruta></cfg>\n", "x")
    (Path(clon) / "XMLConfig.xml").write_text("<cfg>\n<<<<<<< HEAD\n<Ruta>a</Ruta>\n=======\n<Ruta>b</Ruta>\n>>>>>>> rama\n</cfg>\n")
    r = g.config_semantic_check(str(clon), "")
    assert r["estado"] == "FAIL"
    assert r["ficheros"][0]["marcadores_conflicto"] == [2, 4, 6]


def test_config_valores_secretos_enmascarados(remoto_y_clon):
    _, clon = remoto_y_clon
    base = '<configuration><connectionStrings>\n<add name="BD" connectionString="Data Source=S0;Password=P0"/>\n\n\n<add name="Z" connectionString="x"/>\n</connectionStrings></configuration>\n'
    _commit(clon, "App.config", base, "base")
    _git(clon, "checkout", "-q", "-b", "r1")
    _commit(clon, "App.config", base.replace("P0", "P1"), "r1")
    _git(clon, "checkout", "-q", "main")
    _commit(clon, "App.config", base.replace("S0", "S2"), "r2")
    # Misma linea en los dos lados: conflicto textual, resuelto a mano combinando ambos.
    subprocess.run(["git", "merge", "-q", "--no-edit", "r1"], cwd=clon, capture_output=True)
    (Path(clon) / "App.config").write_text(base.replace("S0", "S2").replace("P0", "P1"))
    _git(clon, "add", "App.config")
    _git(clon, "commit", "-q", "--no-edit")
    r = g.config_semantic_check(str(clon), "HEAD")
    assert r["ficheros"][0]["cambios_divergentes"]
    texto = json.dumps(r)
    for s in ("S0", "P0", "P1", "S2"):
        assert s not in texto


# ---------------------------------------------------------------------------------------------
# Worktrees y rutas reales
# ---------------------------------------------------------------------------------------------
def test_worktree_info(tmp_path, remoto_y_clon):
    _, clon = remoto_y_clon
    principal = g.worktree_info(str(clon))
    assert principal["is_worktree"] is False
    wt = tmp_path / "wt"
    _git(clon, "worktree", "add", "-q", str(wt), "-b", "wt-rama")
    info = g.worktree_info(str(wt))
    assert info["is_worktree"] is True
    assert info["git_common_dir"] == principal["git_common_dir"]


def test_worktree_info_por_enlace_no_es_worktree(tmp_path, remoto_y_clon):
    """Equivalente Linux de una unidad mapeada: la misma carpeta por otra ruta no es un worktree."""
    _, clon = remoto_y_clon
    enlace = tmp_path / "unidad_N"
    enlace.symlink_to(clon, target_is_directory=True)
    info = g.worktree_info(str(enlace))
    assert info["is_worktree"] is False
    assert info["real_root"] == g.real_path(str(clon))


# ---------------------------------------------------------------------------------------------
# Diagnostico de autenticacion
# ---------------------------------------------------------------------------------------------
_TOKEN = "glpat-DIAGTOKEN000"


def _gitlab_falso(handler, info_refs_ok=()):
    """API acepta el token; info/refs solo devuelve 200 con las formas de info_refs_ok."""
    def api_ok(path, auth):
        return (200, None) if _TOKEN in auth or "Basic" in auth else (401, None)

    def user(path, auth):
        return (200, {"username": "dev1"}) if _TOKEN in auth else (401, None)

    def pat(path, auth):
        return (200, {"scopes": ["read_repository", "write_repository"], "expires_at": "2027-12-31", "active": True})

    def proyectos(path, auth):
        if "membership" in path:
            return 200, [{"path_with_namespace": "g/p"}, {"path_with_namespace": "g/q"}]
        return 200, {"permissions": {"project_access": {"access_level": 30}}}

    def info_refs(path, auth):
        import base64 as b64
        formas = set()
        if "Bearer" in auth:
            formas.add("Bearer")
        if auth.endswith(_TOKEN):
            formas.add("PRIVATE-TOKEN")
        if "Basic " in auth:
            u = b64.b64decode(auth.split("Basic ")[1].split("|")[0]).decode().split(":")[0]
            formas.add("oauth2+PAT" if u == "oauth2" else "usuario+PAT")
        return (200, None) if formas & set(info_refs_ok) else (401, None)

    handler.rutas.update({"/api/v4/user": user, "/api/v4/personal_access_tokens/self": pat,
                          "/api/v4/projects": proyectos, "/g/": info_refs})


def test_diagnostico_causa_servidor(tmp_path, servidor):
    srv, handler = servidor
    _gitlab_falso(handler)
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{srv.server_port}/g/p.git")
    r = g.auth_diagnose(str(repo), env={"GITLAB_TOKEN": _TOKEN}, timeout=5)
    assert r["conclusion"]["causa"] == "servidor", r
    assert "caducad" not in r["conclusion"]["explicacion"].lower()
    assert "orden_ssh" in r["conclusion"]
    assert _TOKEN not in json.dumps(r)
    nombres = [p["paso"] for p in r["pasos"]]
    assert nombres[0] == "git ls-remote" and any("otro repo" in n for n in nombres)


def test_diagnostico_credencial_local(tmp_path, servidor):
    srv, handler = servidor
    _gitlab_falso(handler, info_refs_ok=("oauth2+PAT",))
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{srv.server_port}/g/p.git")
    r = g.auth_diagnose(str(repo), env={"GITLAB_TOKEN": _TOKEN}, timeout=5)
    assert r["conclusion"]["causa"] == "credencial_local"
    assert r["conclusion"]["formas_validas"] == ["oauth2+PAT"]


def test_diagnostico_token_rechazado_por_api(tmp_path, servidor):
    srv, handler = servidor
    _gitlab_falso(handler)
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{srv.server_port}/g/p.git")
    r = g.auth_diagnose(str(repo), env={"GITLAB_TOKEN": "glpat-OTRO"}, timeout=5)
    assert r["conclusion"]["causa"] == "token_rechazado_por_api"


def test_diagnostico_sin_token_no_concluye_caducidad(tmp_path, servidor, monkeypatch):
    srv, handler = servidor
    _gitlab_falso(handler)
    monkeypatch.setattr(g, "_token_desde_glab", lambda host, t: None)
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{srv.server_port}/g/p.git")
    r = g.auth_diagnose(str(repo), env={}, timeout=5)
    assert r["conclusion"]["causa"] == "sin_token_para_diagnostico"


def test_diagnostico_red(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()
    repo = _repo_con_remoto(tmp_path, f"http://127.0.0.1:{puerto}/g/p.git")
    r = g.auth_diagnose(str(repo), env={"GITLAB_TOKEN": _TOKEN}, timeout=5)
    assert r["conclusion"]["causa"] == "red"
