"""
rs_core — implementacion UNICA de las herramientas rs-workspace.

La usan los dos frontales, que no llevan logica propia:
  - mcp/rs-workspace-server.py  servidor MCP (FastMCP) para los agentes de Claude Code.
  - scripts/rs.py               CLI para personas, CI y como via de respaldo cuando el MCP
                                no responde. No necesita el paquete `mcp`.

Cada herramienta se declara con @tool(description=...) y queda en TOOLS. La firma (nombres,
tipos y valores por defecto) es el contrato de los dos frontales: el MCP la expone como schema
y la CLI la convierte en opciones. Cambiarla cambia la API de los agentes.

Las tools que llaman a un hook PowerShell devuelven el JSON del hook; el resto (modelo BD,
db_query, ping) se resuelven aqui. Hasta la 3.29.0 todo esto vivia dentro del servidor MCP y
hooks/db-query.ps1 duplicaba la consulta (guarda de solo lectura incluida).
"""

import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated

try:
    # Solo aporta metadatos al schema MCP (alias "path" y descripcion de `workspace`). La CLI no
    # lo necesita: sin pydantic, Workspace es un str normal y todo funciona igual.
    from pydantic import AliasChoices, Field
except ImportError:  # pragma: no cover - depende del entorno
    AliasChoices = Field = None

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = PLUGIN_ROOT / "mcp" / "rs-workspace-server.py"
HOOKS_DIR  = PLUGIN_ROOT / "hooks"
CACHE_DIR  = Path.home() / ".claude" / "cache" / "rs-models"

# Separadores de la respuesta de TODA tool. La salida de una tool no la lee una persona: la lee
# el modelo, y ahí la indentación son tokens que no dicen nada. Medido sobre un resultado típico
# de find_symbol (40 matches con ruta absoluta): 7901 caracteres con indent=2 contra 6213
# compactos, un 21% menos en cada respuesta. Se paga en cada llamada de cada etapa del pipeline.
# ⛔ No aplicar a lo que se escribe en disco: el modelo BD lo formatea scripts/_modeljson.py
# (§7.1 de docs/plugin-architecture.md), y la caché de _load_model ya iba sin indentar.
_JSON_SEP = (",", ":")


def _plugin_version() -> str:
    """Versión del plugin al que pertenece ESTE server. Permite detectar que se está
    ejecutando una copia obsoleta vendorizada en vez del plugin instalado."""
    try:
        manifest = PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
        return json.loads(manifest.read_text(encoding="utf-8-sig")).get("version", "?")
    except Exception:
        return "?"

class Tool:
    """Herramienta registrada: nombre, descripcion (la que ve el agente) y funcion."""
    __slots__ = ("name", "description", "fn")

    def __init__(self, name, description, fn):
        self.name, self.description, self.fn = name, description, fn


# Registro en orden de declaracion: el MCP las expone en este orden y `rs.py list` tambien.
TOOLS: dict[str, Tool] = {}


def tool(description: str):
    """Registra la funcion decorada como herramienta. Sustituye a @mcp.tool del servidor."""
    def registrar(fn):
        TOOLS[fn.__name__] = Tool(fn.__name__, description, fn)
        return fn
    return registrar


# Tipo compartido para el primer parámetro de casi todas las tools. El nombre canónico es
# "workspace"; se acepta también "path" como alias de entrada porque el modelo a veces lo llama
# así (tools VCS/log leídas como "opera sobre un path") → evita el error de validación y el
# reintento. "workspace" va primero en AliasChoices para que el schema expuesto conserve ese
# nombre. Es Annotated[str] → en runtime es un str normal (helpers no afectados). Ver CHANGELOG 2.15.10.
Workspace = Annotated[str, Field(
    validation_alias=AliasChoices("workspace", "path"),
    description="Ruta absoluta raíz del workspace uCollect/RS (trunk). Acepta también 'path'.")] if Field else str

_model_cache:  dict[str, tuple[float, dict]] = {}  # path → (mtime, model) — en proceso
_config_cache: dict[str, tuple[float, dict]] = {}  # workspace → (mtime, config) — en proceso
_scope_cache:  dict[str, tuple[float, dict]] = {}  # sln_path → (mtime, scope) — en proceso
_svn_cli: bool | None = None                        # None = no comprobado aún
_git_cli: bool | None = None                        # None = no comprobado aún


def _resolve_workspace(ws: Path) -> Path:
    """Equivalente Python de Resolve-RsWorkspace (hooks/lib-dbconfig.ps1): si la ruta apunta a
    una subcarpeta del trunk, sube al trunk."""
    if ws.name in ("docs", "BD", "Batch", "OnLine"):
        return ws.parent
    return ws


def _get_config(workspace: Workspace) -> dict:
    """get-config.ps1 con cache mtime — igual patrón que _get_scope/_load_model.
    Nunca cachea errores: si el workspace no está migrado (o el JSON es inválido), cada
    llamada vuelve a intentarlo — necesario para que convert-config.ps1 se note sin
    reiniciar el proceso MCP. Se invalida si docs\\.rs-databases.json cambia de mtime,
    para que una edición manual (ej. añadir una conexión) se recoja en la siguiente llamada."""
    cfg_path = _resolve_workspace(Path(workspace)) / "docs" / ".rs-databases.json"
    try:
        mtime = cfg_path.stat().st_mtime
    except OSError:
        mtime = None

    cached = _config_cache.get(workspace)
    if cached and mtime is not None and cached[0] == mtime:
        return cached[1]

    result = _run_ps("get-config.ps1", workspace)
    if "error" not in result and mtime is not None:
        _config_cache[workspace] = (mtime, result)
    return result


def _get_scope(sln_path: str) -> dict:
    """parse-sln.ps1 con cache mtime — el .sln no cambia durante una sesión."""
    try:
        mtime = Path(sln_path).stat().st_mtime
    except OSError:
        mtime = 0.0
    cached = _scope_cache.get(sln_path)
    if cached and cached[0] == mtime:
        return cached[1]
    result = _run_ps("parse-sln.ps1", sln_path)
    _scope_cache[sln_path] = (mtime, result)
    return result


def _load_model(model_path: Path) -> dict | None:
    """Carga model.json con cache en disco (mtime) — sobrevive reinicios del MCP server."""
    try:
        mtime = model_path.stat().st_mtime
    except FileNotFoundError:
        return None

    # 1. Cache en proceso (más rápido)
    cached = _model_cache.get(str(model_path))
    if cached and cached[0] == mtime:
        return cached[1]

    # 2. Cache en disco
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_key  = hashlib.md5(str(model_path).encode()).hexdigest()
    cache_file = CACHE_DIR / f"{cache_key}.json"
    if cache_file.exists():
        try:
            with open(cache_file, encoding="utf-8") as f:
                disk = json.load(f)
            if disk.get("mtime") == mtime:
                model = disk["model"]
                _model_cache[str(model_path)] = (mtime, model)
                return model
        except Exception:
            pass

    # 3. Leer model.json original y escribir cache
    # utf-8-sig: los hooks PowerShell (PS5.1) escriben model.json con Set-Content -Encoding
    # UTF8, que SIEMPRE antepone BOM — utf-8-sig lo tolera (y funciona igual sin BOM).
    with open(model_path, encoding="utf-8-sig") as f:
        model = json.load(f)
    _model_cache[str(model_path)] = (mtime, model)
    try:
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({"mtime": mtime, "model": model}, f, ensure_ascii=False)
    except Exception:
        pass  # fallo de escritura no es fatal
    return model


def _powershell() -> str | None:
    """Windows PowerShell 5.1 si esta (los hooks se escriben para el); si no, PowerShell 7."""
    return shutil.which("powershell") or shutil.which("pwsh")


def _run_ps(script: str, *args: str, timeout: int = 1200) -> dict:
    ps_path = HOOKS_DIR / script
    exe = _powershell()
    if exe is None:
        return {"error": "no se encuentra powershell ni pwsh en el PATH", "script": script}
    cmd = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps_path), *args]
    # ⛔ stdin=DEVNULL es OBLIGATORIO. Sin él, el powershell hijo hereda el pipe stdin JSON-RPC del
    # servidor MCP (que nunca recibe EOF) y bloquea en el arranque hasta un timeout interno (~3 min
    # POR LLAMADA) → rs-init y el pipeline tardaban 20+ min aunque el script suelto corre en ~1s.
    # DEVNULL da EOF inmediato y powershell arranca al instante. El `timeout` es solo una red de
    # seguridad para procesos realmente colgados (ej. conexión BD que no responde); holgado a
    # propósito (20 min) para NO matar operaciones largas legítimas (sync-from-db, compile-check,
    # test-runner). Los callers pueden subirlo con timeout=.
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": f"timeout tras {timeout}s ejecutando {script}", "script": script, "timeout": True}
    output = (result.stdout or "").strip()
    if not output:
        stderr = (result.stderr or "").strip()
        return {
            "error": stderr or f"No output from {script}",
            "exit_code": result.returncode,
            "script": script,
        }
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return {"raw": output, "exit_code": result.returncode, "script": script}


def _proyecto(workspace: Workspace) -> str:
    """Infiere nombre de proyecto desde ruta workspace (carpeta anterior a trunk/)."""
    return Path(workspace).parent.name


def _unprotect_secret(value: str) -> str:
    """Descifra un valor 'enc:<base64>' con DPAPI (CurrentUser, Windows). Un valor SIN el prefijo
    'enc:' se devuelve tal cual (texto plano legacy) → retrocompatibilidad. Cadena vacía → "".
    ⛔ PARIDAD con Unprotect-RsSecret (hooks/lib-crypto.ps1) y con _unprotect_secret de
    scripts/installer-inserts.py: mismo formato enc:<base64 del blob DPAPI> (CryptProtectData sobre
    bytes UTF-8). ⛔ Windows-only: fuera de Windows un valor cifrado no se puede descifrar → OSError."""
    if not value or not value.startswith("enc:"):
        return value
    import base64
    import ctypes
    from ctypes import wintypes
    if not hasattr(ctypes, "windll"):
        raise OSError("DPAPI (descifrado de secretos) solo está disponible en Windows")

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    raw = base64.b64decode(value[len("enc:"):])
    buf_in = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DataBlob(len(raw), ctypes.cast(buf_in, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise OSError("CryptUnprotectData falló (¿secreto cifrado por otro usuario/máquina?)")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


_PII_MASK = PLUGIN_ROOT / "scripts" / "pii_mask.py"
try:
    _spec_pii = importlib.util.spec_from_file_location("pii_mask", _PII_MASK)
    _pii_mask = importlib.util.module_from_spec(_spec_pii)
    _spec_pii.loader.exec_module(_pii_mask)
    _pii_mask_error = None
except Exception as _exc_pii:  # noqa: BLE001
    # Contener el radio de la explosion. Fallar cerrado ante un motor PII roto es correcto,
    # pero a nivel de modulo tumbaba el servidor ENTERO -- las ~50 tools, ninguna de las
    # cuales toca datos personales -- por un fichero de scripts/ que solo usa db_query. El
    # fallo se guarda y solo lo hace fallar a ella, que es la unica que tiene datos que
    # proteger; el resto del servidor sigue arrancando.
    _pii_mask = None
    _pii_mask_error = f"{_exc_pii.__class__.__name__}: {_exc_pii}"

# Capa Git de red e higiene de secretos (3.33.0): scripts/rs_git.py. Solo libreria estandar;
# se carga por ruta igual que pii_mask (scripts/ no es un paquete).
_RS_GIT = PLUGIN_ROOT / "scripts" / "rs_git.py"
_spec_git = importlib.util.spec_from_file_location("rs_git", _RS_GIT)
_git = importlib.util.module_from_spec(_spec_git)
_spec_git.loader.exec_module(_git)

# Scripts de datos de demo (3.36.0): scripts/demo_sql.py, solo libreria estandar.
_spec_demo = importlib.util.spec_from_file_location("demo_sql", PLUGIN_ROOT / "scripts" / "demo_sql.py")
_demo = importlib.util.module_from_spec(_spec_demo)
_spec_demo.loader.exec_module(_demo)

# Lineas de diagnostico de sqlplus/sqlcmd, ANCLADAS al principio de linea. Sin anclar, el
# patron casa con el CONTENIDO de las filas.
_RX_DIAG = re.compile(r"^\s*(?:ORA-\d{3,6}\b|SP2-\d{3,6}\b|PLS-\d{3,6}\b|Sqlcmd:|Msg \d+\b)")
_MAX_DIAG_LINEAS = 10
_MAX_DIAG_CHARS = 300


def _diagnostico(stdout: str, stderr: str, exit_code: int) -> str:
    """Mensaje de error de un cliente SQL que ha fallado. NUNCA la salida entera.

    sqlplus emite las filas CSV segun las va trayendo, asi que un error a mitad de fetch
    (ORA-01555, ORA-29275, un error de conversion por fila) deja filas de datos ya emitidas
    en lo capturado. La rama de error NO pasa por mask_resultset, asi que volcar la salida
    como diagnostico mete en el contexto justo las filas que el enmascarado nunca ve. Si no
    hay ninguna linea reconocible se devuelve un mensaje fijo con el codigo de salida.
    """
    salida = ((stdout or "") + "\n" + (stderr or "")).splitlines()
    diag = [l.strip()[:_MAX_DIAG_CHARS] for l in salida if _RX_DIAG.search(l)][:_MAX_DIAG_LINEAS]
    if diag:
        return "; ".join(diag)
    return (f"la consulta fallo (exit {exit_code}) sin lineas de diagnostico reconocibles; "
            "la salida capturada no se devuelve porque puede contener filas de datos")


_AYUDA_MODELO = ("Genera el modelo con /rs-init (workspace nuevo) o sincronizalo desde la BD "
                 "con /rs-erd. Mientras tanto db_query no devuelve filas: sin modelo no se "
                 "puede aplicar la politica de datos personales del workspace.")


def _cargar_modelo(config: dict) -> tuple[dict, str | None]:
    """(modelo, error) a partir de config["model_path"] — el mismo model_path que ya
    resuelve _get_config()/get-config.ps1 (incluye el Resolve-RsWorkspace de subcarpeta)
    y que usan get_table_schema/search_model/get_model_index. Reusar ese camino en vez
    de buscar el fichero por nuestra cuenta evita que db_query vea un modelo BD distinto
    al del resto de tools, y comparte la cache mtime de _load_model en vez de releer y
    reparsear el JSON en cada llamada.

    Tres situaciones, las MISMAS que distingue scripts/pii_cli.py._modelo() en el camino
    del hook (⛔ PARIDAD: si cambia una, cambia la otra):

    1. Sin ruta, o ruta derivada del CONVENIO (BD/<proyecto>-model.json) cuyo fichero no
       existe: workspace que nunca declaro politica. ({}, None) -> mode=off, datos en
       claro. Es el caso ordinario y lo que garantiza que un workspace que actualiza no
       cambie de comportamiento.
    2. Ruta DECLARADA en .rs-databases.json cuyo fichero no existe: workspace ROTO.
       Alguien declaro una politica y no se esta aplicando. Tratarlo como el caso 1
       devolvia TODAS las filas en claro etiquetadas mode=off, indistinguible de un
       workspace sin politica: la fuga silenciosa que esta funcion existe para evitar.
       El hook ya fallaba cerrado aqui; el MCP, que es el camino principal, no.
    3. El fichero existe pero no se puede usar (ilegible, JSON invalido, o su raiz no es
       un objeto): workspace roto igual — un modelo a medio escribir apagaria el
       enmascarado sin aviso. Error tambien, venga de donde venga la ruta.

    config["model_declarado"] lo publica get-config.ps1 (Test-RsModelDeclarado). Si
    falta, se asume DECLARADO: la imprecision tiene que degradar hacia mas enmascarado,
    nunca hacia menos.

    El error nunca incluye el contenido del fichero, solo su nombre y el motivo — un
    modelo corrupto puede contener datos.
    """
    model_path = config.get("model_path", "")
    if not model_path:
        return {}, None
    declarado = bool(config.get("model_declarado", True))
    nombre = Path(model_path).name
    try:
        modelo = _load_model(Path(model_path))
    except Exception as exc:
        return {}, f"Modelo BD ilegible ({nombre}): {exc.__class__.__name__}. {_AYUDA_MODELO}"
    if modelo is None:
        if declarado:
            return {}, (f"Modelo BD declarado en docs/.rs-databases.json pero no encontrado: "
                        f"{nombre}. {_AYUDA_MODELO}")
        return {}, None
    if not isinstance(modelo, dict):
        return {}, (f"Modelo BD invalido ({nombre}): la raiz del JSON no es un objeto. "
                    f"{_AYUDA_MODELO}")
    return modelo, None


def _get_db_password(workspace: Workspace, conexion_id: str = "") -> str:
    """Lee password directo de docs/.rs-databases.json — NUNCA pasar por _get_config()/get-config.ps1,
    cuyo dict se devuelve tal cual por la tool get_db_config (no debe filtrar el password al agente).
    conexion_id vacío → conexión principal (conexiones[0]).
    Normaliza el workspace igual que Resolve-RsWorkspace (PowerShell): si apunta a una
    subcarpeta docs/BD/Batch/OnLine, sube al trunk — si no, la password sale vacía aunque
    motor/datasource/schema/user ya vengan correctos vía _get_config()/get-config.ps1."""
    cfg_path = _resolve_workspace(Path(workspace)) / "docs" / ".rs-databases.json"
    if not cfg_path.exists():
        return ""
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        conexiones = cfg.get("conexiones") or []
        if not conexiones:
            return ""
        sel = None
        if conexion_id:
            sel = next((c for c in conexiones if str(c.get("id", "")).lower() == conexion_id.lower()), None)
        if sel is None:
            # Con conexion_id no vacío que no matchea ninguna conexión, este fallback es
            # inalcanzable hoy: el único caller (db_query) ya valida el id y devuelve error
            # antes de llegar a llamar a esta función, así que sel siempre matchea cuando
            # conexion_id no está vacío. Se mantiene por robustez si aparece otro caller.
            sel = conexiones[0]
        for part in str(sel.get("cadena", "")).split(";"):
            part = part.strip()
            if part.lower().startswith("password="):
                # El valor puede venir cifrado (enc:<base64>) o en texto plano (legacy).
                return _unprotect_secret(part.split("=", 1)[1].strip())
        return ""
    except Exception:
        return ""


def _check_workspace(workspace: Workspace) -> dict | None:
    """Devuelve dict de error si el workspace no existe, None si es válido."""
    if not Path(workspace).exists():
        return {"error": f"Workspace no encontrado: {workspace}", "success": False}
    return None


def _check_svn_cli() -> bool:
    global _svn_cli
    if _svn_cli is not None:
        return _svn_cli
    try:
        r = subprocess.run(["svn", "--version", "--quiet"], capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
        _svn_cli = r.returncode == 0
        return _svn_cli
    except FileNotFoundError:
        _svn_cli = False          # ausencia real del binario → cachear
        return False
    except subprocess.TimeoutExpired:
        # Timeout transitorio (p.ej. congestión del arranque en frío bajo el FP de CrowdStrike):
        # NO cachear — dejar _svn_cli=None para reintentar en la próxima llamada. Cachear False
        # aquí desactivaría svn toda la sesión por un solo hipo de arranque.
        return False


def _check_git_cli() -> bool:
    global _git_cli
    if _git_cli is not None:
        return _git_cli
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
        _git_cli = r.returncode == 0
        return _git_cli
    except FileNotFoundError:
        _git_cli = False          # ausencia real del binario → cachear
        return False
    except subprocess.TimeoutExpired:
        # Timeout transitorio → NO cachear (ver _check_svn_cli): un hipo de arranque no debe
        # desactivar git el resto de la sesión.
        return False


@tool(description="Parsea la solución (.sln o .slnx) → scope_dirs, sln_format, tipo (Batch/Online/Servicio/Unknown), workspace, installer_vdproj. 'Servicio' = solución instalable con .vdproj (ej. servicio Windows). Usar al inicio de cada tarea (paso 1b). Resultado cacheado en proceso.")
def get_scope(sln_path: str) -> str:
    return json.dumps(_get_scope(sln_path), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Confirma que la solución (.sln o .slnx) existe y es accesible. Usar en paso 2 del pipeline antes de parse-sln.")
def validate_solution(sln_path: str) -> str:
    return json.dumps(_run_ps("validate-solution.ps1", sln_path), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Detecta qué VCS hay bajo el workspace subiendo por las carpetas: 'svn', 'git' o 'none'. Llamar antes de cualquier tool svn_*/git_* para saber cuál usar — no hay forma de saberlo sin esto.")
def detect_vcs(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    res = _run_ps("detect-vcs.ps1", workspace)
    if res.get("vcs") == "git" and _check_git_cli():
        # Rutas reales (unidad mapeada / subst) y worktree, comparados tras resolver: ver references/git.md.
        res.update(_git.worktree_info(workspace))
    return json.dumps(res, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Lee .rs-databases.json → motor, datasource, schema, model_path de la conexión principal, más conexiones[] y motores[]. Usar antes de operaciones BD.")
def get_db_config(workspace: Workspace) -> str:
    return json.dumps(_get_config(workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Localiza clase/método/propiedad/interfaz/enum en scope_dirs. symbol_type: class|method|property|interface|enum|any. max_results limita matches (default 50).")
def find_symbol(symbol: str, scope_dirs: str, symbol_type: str = "any", max_results: int = 50) -> str:
    result = _run_ps("find-symbol.ps1", symbol, scope_dirs, "-Type", symbol_type)
    if isinstance(result.get("matches"), list) and len(result["matches"]) > max_results:
        result["matches_total"] = len(result["matches"])
        result["matches"] = result["matches"][:max_results]
        result["matches_truncated"] = True
    return json.dumps(result, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Build real → errors[], warnings[], success. El compilador se AUTODETECTA leyendo los .csproj de la solución: MSBuild de Visual Studio si hay proyectos .NET Framework/web/COM, CLI dotnet si todos son SDK-style modernos — devuelve `builder` y `builder_reason`. ⛔ `builder_error` = el compilador que hacía falta no está instalado (o, con una .slnx, es anterior a MSBuild 17.13 / SDK 9.0.200): la compilación NO se ha verificado, NO es un fallo del código (no reportarlo como error de compilación). no_restore=True omite NuGet restore. builder: auto|dotnet|msbuild fuerza el compilador. max_errors limita lista de errores en contexto (default 20).")
def compile_check(sln_path: str, no_restore: bool = True, max_errors: int = 20, builder: str = "auto") -> str:
    args = [sln_path]
    if no_restore:
        args.append("-NoRestore")
    if builder and builder != "auto":
        args.extend(["-Builder", builder])
    result = _run_ps("compile-check.ps1", *args)
    if isinstance(result.get("errors"), list) and len(result["errors"]) > max_errors:
        result["errors_total"] = len(result["errors"])
        result["errors"] = result["errors"][:max_errors]
        result["errors_truncated"] = True
    return json.dumps(result, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Ejecuta los tests → has_test_project (bool: existe proyecto de test), total/passed/failed/skipped, failures[], source (trx|console|none: de dónde salen las cifras). El runner se AUTODETECTA igual que compile_check: `dotnet test` en soluciones SDK-style modernas, MSBuild + vstest.console.exe si hay proyectos .NET Framework (campo `runner`). Si no hay proyecto de test → solo has_test_project=false (sin success/passed). ⛔ success=false con parse_failed=true (no se pudo leer el resultado) o no_tests_ran=true (0 pruebas ejecutadas) NO es 'tests en verde': es ausencia de evidencia, tratar como fallo. ⛔ `runner_error` = el runner no está instalado: los tests NO se han ejecutado, no son tests en rojo. max_failures limita detalles de fallo en contexto (default 10).")
def run_tests(sln_path: str, no_build: bool = True, max_failures: int = 10) -> str:
    args = [sln_path]
    if no_build:
        args.append("-NoBuild")
    result = _run_ps("test-runner-check.ps1", *args)
    if isinstance(result.get("failures"), list) and len(result["failures"]) > max_failures:
        result["failures_total"] = len(result["failures"])
        result["failures"] = result["failures"][:max_failures]
        result["failures_truncated"] = True
    return json.dumps(result, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Estado SVN del workspace: modificados, añadidos, eliminados, ? sin versionar. Usar para commit/diff.")
def svn_status(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("svn-diff.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Estado Git del workspace: modificados, staged, sin trackear (??), conflictos (U). Equivalente Git de svn_status — usar detect_vcs primero para saber cuál llamar.")
def git_status(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    if not _check_git_cli():
        return json.dumps({"error": "git CLI no disponible en PATH", "workspace": workspace}, ensure_ascii=False)
    return json.dumps(_run_ps("git-status.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Crea proyecto de test y lo añade a la .sln. framework: xunit|mstest|nunit. Usar cuando run_tests devuelve has_test_project=false.")
def create_test_project(sln_path: str, framework: str = "xunit", project_name: str = "") -> str:
    args = [sln_path, "-Framework", framework]
    if project_name:
        args += ["-ProjectName", project_name]
    return json.dumps(_run_ps("create-test-project.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


_SEP_SQLSERVER = "|~|"   # separador de columnas para sqlcmd: improbable dentro de un valor real


def _parse_resultset(stdout: str, motor: str) -> tuple[list, list, int]:
    """Salida del cliente SQL → (columns, rows, total). rows son listas de valores en el orden de
    columns — los nombres van una sola vez, no repetidos por fila.
    Oracle llega como CSV entrecomillado (SET MARKUP CSV); SQL Server, separado por _SEP_SQLSERVER."""
    lineas = [l for l in (stdout or "").splitlines() if l.strip()]
    if not lineas:
        return [], [], 0

    if motor == "ORACLE":
        campos = list(csv.reader(io.StringIO("\n".join(lineas))))
    else:
        campos = [l.split(_SEP_SQLSERVER) for l in lineas]
        # sqlcmd separa cabecera de datos con una fila de guiones — no es un dato
        campos = [f for f in campos
                  if not all(c.strip() and set(c.strip()) == {"-"} for c in f)]

    if not campos:
        return [], [], 0

    columns = [c.strip() for c in campos[0]]
    rows    = [[v.strip() for v in f] for f in campos[1:]]
    return columns, rows, len(rows)


def _strip_sql_comments(sql: str) -> str:
    """Quita comentarios SQL (-- de línea y /* */ de bloque) que estén FUERA de literales de string.
    Un -- o /* dentro de '...' es dato, no comentario. Se usa antes de validar la guarda read-only:
    evita que un ; o un verbo de escritura escondido en un comentario engañe a la validación, y evita
    el falso positivo de bloquear una query legítima por un ; comentado."""
    out = []
    i, n = 0, len(sql)
    in_str = False
    while i < n:
        ch = sql[i]
        if in_str:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":   # '' escapada dentro del literal
                    out.append(sql[i + 1])
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            out.append(" ")
            if j == -1:
                break
            i = j
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            out.append(" ")
            if j == -1:
                break
            i = j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_readonly_sql(sql: str) -> tuple[bool, str]:
    """Valida que sql es de SOLO lectura (SELECT o CTE WITH...SELECT), sin multi-statement ni verbo de
    escritura. Devuelve (True, "") si es seguro; (False, motivo) si no. Fuente única de la guarda
    read-only: la usan la tool MCP, la CLI y hooks/db-query.ps1 (que delega en la CLI)."""
    stripped = _strip_sql_comments(sql).strip()
    upper = stripped.upper()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        return False, "Solo se permiten consultas SELECT o CTE (WITH ... SELECT)"
    # Un CTE puede colgar un verbo de escritura tras el bloque: "WITH x AS (...) DELETE FROM ...".
    if upper.startswith("WITH") and re.search(r'\b(INSERT|UPDATE|DELETE|MERGE)\b', upper):
        return False, "CTE con verbo de escritura no permitido"
    # Multi-statement ("SELECT 1; DROP TABLE x"): quita el ; final y cuenta ; fuera de literales.
    norm = stripped.rstrip(";")
    in_str, semi = False, 0
    for ch in norm:
        if ch == "'":
            in_str = not in_str
        elif ch == ";" and not in_str:
            semi += 1
    if semi > 0:
        return False, "Multi-statement SQL no permitido"
    return True, ""


@tool(description="SELECT directo a una BD de .rs-databases.json (SQL Server u Oracle). SOLO lectura: SELECT o CTE (WITH ... SELECT). conexion = id de conexión; si se omite, la principal. Devuelve columns[] (nombres, una vez) y rows[] (listas de valores en ese mismo orden). max_rows limita filas devueltas en contexto (default 200).")
def db_query(workspace: Workspace, sql: str, max_rows: int = 200, conexion: str = "") -> str:
    # Guarda de solo-lectura (fuente única: _is_readonly_sql).
    ok, motivo = _is_readonly_sql(sql)
    if not ok:
        return json.dumps({"success": False, "error": motivo}, ensure_ascii=False)
    # SQL para ejecución: se conserva el original (los comentarios son inocuos para el cliente BD),
    # solo se quita el ; final habitual. La validación read-only ya la hizo _is_readonly_sql.
    sql_norm = sql.strip().rstrip(";")

    config = _get_config(workspace)
    if "error" in config:
        return json.dumps(config, ensure_ascii=False)

    conexiones = config.get("conexiones") or []
    if conexion:
        sel = next((c for c in conexiones if str(c.get("id", "")).lower() == conexion.lower()), None)
        if sel is None:
            validas = ", ".join(str(c.get("id", "")) for c in conexiones)
            return json.dumps({"success": False, "error": f"Conexión '{conexion}' no existe. Válidas: {validas}"}, ensure_ascii=False)
    else:
        sel = conexiones[0] if conexiones else config

    motor      = sel.get("motor", "")
    datasource = sel.get("datasource", "")
    schema     = sel.get("schema", "")
    user       = sel.get("user", "")
    password   = _get_db_password(workspace, str(sel.get("id", "")))

    # Modelo de la conexion SELECCIONADA. config["model_path"] es SIEMPRE el de conexiones[0]
    # (get-config.ps1 publica los campos planos de la principal), pero el modelo lleva la
    # politica PII entera: con conexion="PROD" sobre un conexiones[0] sin politica, los datos
    # de produccion salian en claro y etiquetados pii.mode = "off". get-config.ps1 publica
    # model_path por conexion dentro de conexiones[], asi que aqui se usa el de sel.
    #
    # Se carga ANTES de tocar la BD: si la politica declarada no se puede aplicar, la
    # consulta no llega a ejecutarse y no hay ninguna fila que pueda escaparse por una
    # rama de error. Ver _cargar_modelo para las tres situaciones que distingue.
    cfg_modelo = sel if sel.get("model_path") else config
    modelo, error_modelo = _cargar_modelo(cfg_modelo)
    if error_modelo:
        return json.dumps({
            "success": False,
            "error": error_modelo,
            "columns": [], "rows": [], "row_count": 0, "rows_truncated": False,
            "pii": {"mode": "error", "error": error_modelo, "model_error": error_modelo},
        }, ensure_ascii=False, separators=_JSON_SEP)

    if motor == "SQLSERVER":
        # -s con separador improbable: sqlcmd no entrecomilla, así que un valor que contenga el
        # separador partiría la fila en silencio. Sin -h -1 para que emita la cabecera: es la única
        # forma de saber los nombres reales de las columnas.
        # SET NOCOUNT ON: sin esto sqlcmd añade un pie "(N rows affected)" que no lleva separador y
        # se colaba como una fila más — en un escalar de 1 columna encaja en longitud y pasaba
        # desapercibido, inflando row_count igual que hacía la cabecera repetida en Oracle.
        cmd = ["sqlcmd", "-S", datasource, "-d", schema, "-Q", f"SET NOCOUNT ON; {sql_norm}",
               "-W", "-s", _SEP_SQLSERVER]
        entorno = None
        if password:
            # Password por variable de entorno, no en argv: -P queda visible en la lista de procesos
            # durante toda la ejecución. Misma razón por la que la rama Oracle usa fichero temporal.
            cmd += ["-U", user]
            entorno = {**os.environ, "SQLCMDPASSWORD": password}
        try:
            # stdin=DEVNULL: mismo motivo que en _run_ps — sqlcmd heredaría el pipe JSON-RPC del
            # server (sin EOF) y bloquearía. timeout=300 evita colgar si la BD no responde.
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", env=entorno, stdin=subprocess.DEVNULL, timeout=300)
        except subprocess.TimeoutExpired:
            return json.dumps({"success": False, "error": "timeout (300s) ejecutando sqlcmd — ¿BD inaccesible o consulta demasiado lenta?"}, ensure_ascii=False)
    elif motor == "ORACLE":
        # Credenciales en fichero SQL, no en línea de comando (no exponer en lista de procesos)
        if password:
            connect_line = f"CONNECT {user}/{password}@{datasource}\n"
            sqlplus_conn = "/nolog"
        else:
            connect_line = ""
            sqlplus_conn = f"{user}/@{datasource}"
        # El usuario de conexión puede no ser el owner de las tablas (ej. usuario de solo-consulta
        # cross-schema) — fijar el schema por default de la sesión para que SELECTs sin calificar
        # (ej. "SELECT * FROM RIDIOMA") resuelvan contra el owner real, no contra $user.
        schema_line = f"ALTER SESSION SET CURRENT_SCHEMA = {schema};\n" if schema and schema != user else ""
        # MARKUP CSV (sqlplus 12.2+) en vez de salida tabular: con la tabular sqlplus trunca la
        # cabecera al ancho del campo (una columna IDIOMA con valores 'ES' se anunciaba como 'ID')
        # y repite la cabecera cada PAGESIZE filas, que acababan contadas como datos.
        # WHENEVER SQLERROR: sin esto sqlplus sale con código 0 ante un ORA-, y un error de consulta
        # se devolvía como success=true con 0 filas — indistinguible de "la tabla está vacía".
        script = (f"SET MARKUP CSV ON DELIMITER , QUOTE ON\nSET PAGESIZE 0\nSET FEEDBACK OFF\n"
                  f"WHENEVER SQLERROR EXIT SQL.SQLCODE\n"
                  f"{connect_line}{schema_line}{sql_norm};\nEXIT;\n")
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".sql", delete=False, encoding="utf-8")
        tmp.write(script); tmp.close()
        cmd = ["sqlplus", "-S", sqlplus_conn, f"@{tmp.name}"]
        try:
            # stdin=DEVNULL crítico: sqlplus es interactivo — sin EOF en stdin se queda esperando
            # input y cuelga. timeout=300 = red de seguridad si la BD no responde.
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", stdin=subprocess.DEVNULL, timeout=300)
        except subprocess.TimeoutExpired:
            return json.dumps({"success": False, "error": "timeout (300s) ejecutando sqlplus — ¿BD inaccesible o consulta demasiado lenta?"}, ensure_ascii=False)
        finally:
            os.unlink(tmp.name)
    else:
        return json.dumps({"success": False, "error": f"Motor no soportado: {motor}"}, ensure_ascii=False)

    ok = result.returncode == 0
    if ok:
        columns, rows, total = _parse_resultset(result.stdout, motor)
        error = None
    else:
        # sqlplus escribe los ORA-/SP2- en stdout, no en stderr; sqlcmd usa stderr. Mirar ambos.
        columns, rows, total = [], [], 0
        error = _diagnostico(result.stdout, result.stderr, result.returncode)

    # --- Enmascarado PII ---
    # Se aplica DESPUES de recortar a max_rows: enmascarar filas que no se devuelven
    # solo gastaria CPU. Y ANTES de json.dumps: es el ultimo punto antes del contexto.
    visibles = rows[:max_rows]
    if _pii_mask is None:
        # Motor PII no importable: fallar CERRADO, y solo en esta tool (ver el try/except
        # del import). Devolver filas sin filtrar seria devolverlas en claro.
        return json.dumps({
            "success": False,
            "error": f"politica PII no aplicable (scripts/pii_mask.py no importable): {_pii_mask_error}",
            "columns": [], "rows": [], "row_count": 0, "rows_truncated": False,
            "pii": {"mode": "error", "error": "motor de enmascarado no disponible - no se devuelven filas"},
        }, ensure_ascii=False, separators=_JSON_SEP)

    try:
        columns, visibles, pii = _pii_mask.mask_resultset(columns, visibles, sql_norm, modelo)
    except Exception as exc:  # noqa: BLE001
        # Igual que arriba: si la politica no se pudo aplicar, no se devuelven filas.
        return json.dumps({
            "success": False,
            "error": f"politica PII no aplicable: {exc.__class__.__name__}",
            "columns": [], "rows": [], "row_count": 0, "rows_truncated": False,
            "pii": {"mode": "error", "error": "fallo al enmascarar - no se devuelven filas"},
        }, ensure_ascii=False, separators=_JSON_SEP)

    return json.dumps({
        "success": ok,
        "motor": motor,
        "columns": columns,
        "rows": visibles,
        "row_count": min(total, max_rows),
        "rows_truncated": total > max_rows,
        "error": error,
        "pii": pii,
    }, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Compara model.json con esquema real BD → tablas nuevas/eliminadas, columnas añadidas/eliminadas y columnas con tipo o nullable distinto (modified_columns). Usar para detectar drift completo. conexion = id de conexión; si se omite, la principal. ⛔ 'tabla eliminada' con una cuenta que solo ve por GRANT puede ser una tabla que existe y no se ve: contrastar con sync_from_db (cobertura) antes de borrar nada del modelo.")
def compare_model(workspace: Workspace, conexion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace]
    if conexion:
        args += ["-Conexion", conexion]
    return json.dumps(_run_ps("compare-model.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Extrae controles AIS de .aspx con textos para registrar en RIDIOMA y RCONTROLES.")
def scan_aspx(sln_path: str) -> str:
    return json.dumps(_run_ps("scan-aspx.ps1", "-SlnPath", sln_path), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Registra ejecución del pipeline en executions/history/<desarrollador>.json (un fichero por desarrollador para que no choquen en SVN). status: success|fail|partial. developer: déjalo vacío salvo que el usuario lo diga — por defecto RS_DEVELOPER o el usuario de Windows. Llamar al final del pipeline.")
def log_execution(workspace: Workspace, solution: str, task: str, status: str = "success", agents: str = "", developer: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, solution, task, "-Status", status, "-Agents", agents]
    if developer:
        args += ["-Developer", developer]
    return json.dumps(_run_ps("log-execution.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Scripts SQL migración desde drift modelo→BD: CREATE TABLE+PK+FK+INDEX (tablas nuevas), ALTER TABLE ADD (columnas nuevas), ALTER TABLE MODIFY (tipo/nullable distinto), DROP COLUMN comentado (columnas en BD no en modelo).")
def generate_migration(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("generate-migration.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Historial commits SVN → revisión, autor, fecha, mensaje. solution filtra por texto en mensaje.")
def svn_log(workspace: Workspace, solution: str = "", limit: int = 10) -> str:
    if not _check_svn_cli():
        return json.dumps({
            "error": "svn CLI no disponible en PATH",
            "fallback": "Ver historial en TortoiseSVN → clic derecho en workspace → Show Log",
            "workspace": workspace,
        }, ensure_ascii=False)
    args = [workspace]
    if solution:
        args += ["-Solution", solution]
    args += ["-Limit", str(limit)]
    return json.dumps(_run_ps("svn-log.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Historial commits Git → revision (hash corto), autor, fecha, mensaje. solution filtra por texto en mensaje. Equivalente Git de svn_log.")
def git_log(workspace: Workspace, solution: str = "", limit: int = 10) -> str:
    if not _check_git_cli():
        return json.dumps({"error": "git CLI no disponible en PATH", "workspace": workspace}, ensure_ascii=False)
    args = [workspace]
    if solution:
        args += ["-Solution", solution]
    args += ["-Limit", str(limit)]
    return json.dumps(_run_ps("git-log.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Delta de commits entre dos fechas (SVN o Git, autodetectado) → commits (rev, autor, fecha, mensaje, tareas Mantis/Jira citadas), ficheros tocados con su acción y lista única de tareas. ruta limita el delta a una subruta del workspace (ej. Batch\\Soluciones\\RSProcIN); hasta vacío = ahora. Base de /rs-actualizador: qué ha cambiado desde la última entrega.")
def vcs_delta(workspace: Workspace, desde: str, hasta: str = "", ruta: str = "", limit: int = 500) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, "-Desde", desde]
    if hasta:
        args += ["-Hasta", hasta]
    if ruta:
        args += ["-Ruta", ruta]
    args += ["-Limit", str(limit)]
    return json.dumps(_run_ps("vcs-delta.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Busca en docs funcionales secciones relacionadas con keyword → archivo, heading, línea, fragmento.")
def find_doc_section(workspace: Workspace, keyword: str) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("find-doc-section.ps1", workspace, keyword), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Parsea un log de errores web (NLog/log4net, ELMAH XML, rs-cerrores —el formato propio de la AgendaWeb: 'Error: (dd/MM/yyyy H:mm) - Codigo error: ... Descripción error: ...'— y volcado de stack .NET) y agrupa las ocurrencias por FIRMA (excepción, o el código ORA-xxxxx / 'Codigo error' cuando el formato lo trae, + frame de código propio + mensaje normalizado) → [{hash,exception,origin,pantalla,message,count,first_seen,last_seen,files,samples}] ordenado por count; pantalla = la .aspx.cs más cercana del stack ('' si no hay). Devuelve solo el agregado, nunca el log completo, y format_detected dice qué formato se reconoció. path = fichero o carpeta. PII redactada en mensajes y muestras, incluidos los literales SQL.")
def parse_web_log(path: str, glob: str = "*.log", desde: str = "", niveles: str = "ERROR,FATAL",
                  max_signatures: int = 30, samples: int = 2) -> str:
    args = [
        "-Path", path,
        "-Glob", glob,
        "-Niveles", niveles,
        "-MaxSignatures", str(max_signatures),
        "-Samples", str(samples),
    ]
    if desde:
        args += ["-Desde", desde]
    return json.dumps(_run_ps("parse-weblog.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


# Firma de miembro C# en una línea añadida del diff — captura el nombre del símbolo (método/clase).
_DIFF_SYMBOL_RE = re.compile(
    r'(?:public|private|protected|internal)\s+(?:static\s+)?(?:override\s+)?(?:async\s+)?(?:\w+\s+)+(\w+)\s*[\(\{]')


def _diff_summary(diff_text: str, revisions: str, file_header_re: str) -> str:
    """Post-proceso común de svn_diff_revision/git_diff_revision: resumen estructurado sin código
    (~500 tokens en vez de ~4K). Las dos VCS difieren SOLO en el marcador de fichero del diff
    (SVN 'Index: <file>' vs Git 'diff --git a/<file> b/<file>'), que llega como file_header_re."""
    header_re = re.compile(file_header_re)
    file_stats: dict = {}
    current_file = None
    for line in (diff_text or "").splitlines():
        m = header_re.match(line)
        if m:
            current_file = m.group(1).strip()
            file_stats.setdefault(current_file, {"added": 0, "removed": 0, "op": "M", "symbols": []})
            continue
        if current_file is None:
            continue
        if line.startswith('+') and not line.startswith('+++'):
            file_stats[current_file]["added"] += 1
            sym = _DIFF_SYMBOL_RE.search(line)
            if sym and sym.group(1) not in file_stats[current_file]["symbols"]:
                file_stats[current_file]["symbols"].append(sym.group(1))
        elif line.startswith('-') and not line.startswith('---'):
            file_stats[current_file]["removed"] += 1

    summary = [
        {"file": f, "op": s["op"], "+lines": s["added"], "-lines": s["removed"], "symbols": s["symbols"][:10]}
        for f, s in file_stats.items()
    ]
    return json.dumps({
        "revisions": revisions,
        "files_changed": len(summary),
        "summary": summary,
        "note": "summary_only=True — usar summary_only=False para obtener código completo",
    }, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Diff de revisiones SVN (coma-separadas). summary_only=True → [{file, op, +lines, -lines, symbols[]}] sin código (~500 tokens). summary_only=False → combined_diff completo (~4K tokens). Usar full para rs-validar-req, summary para planificación/historial.")
def svn_diff_revision(workspace: Workspace, revisions: str, max_diff_chars: int = 15000, summary_only: bool = False) -> str:
    if not _check_svn_cli():
        return json.dumps({
            "error": "svn CLI no disponible en PATH",
            "fallback": "Ver diff en TortoiseSVN → Show Log → seleccionar revisión → Show Changes",
            "revisions": revisions,
            "workspace": workspace,
        }, ensure_ascii=False)
    raw = _git.mask_result(_run_ps("svn-diff-revision.ps1", workspace, revisions, "-MaxDiffChars", str(max_diff_chars)))
    if not summary_only:
        return json.dumps(raw, ensure_ascii=False, separators=_JSON_SEP)
    # SVN marca cada fichero del diff con 'Index: <file>'.
    return _diff_summary(raw.get("combined_diff") or "", revisions, r'^Index:\s+(.+)')


@tool(description="Diff de commits Git (hashes coma-separados). summary_only=True → [{file, op, +lines, -lines, symbols[]}] sin código (~500 tokens). summary_only=False → combined_diff completo (~4K tokens). Equivalente Git de svn_diff_revision — usar full para rs-validar-req, summary para planificación/historial.")
def git_diff_revision(workspace: Workspace, revisions: str, max_diff_chars: int = 15000, summary_only: bool = False) -> str:
    if not _check_git_cli():
        return json.dumps({"error": "git CLI no disponible en PATH", "revisions": revisions, "workspace": workspace}, ensure_ascii=False)
    raw = _git.mask_result(_run_ps("git-diff-revision.ps1", workspace, revisions, "-MaxDiffChars", str(max_diff_chars)))
    if not summary_only:
        return json.dumps(raw, ensure_ascii=False, separators=_JSON_SEP)
    # Git marca cada fichero del diff con 'diff --git a/<file> b/<file>'.
    return _diff_summary(raw.get("combined_diff") or "", revisions, r'^diff --git a/.+ b/(.+)')


@tool(description="Añade a SVN una lista EXPLÍCITA de ficheros sin versionar (?): CLI → TortoiseProc → instrucciones manuales. files = rutas separadas por ';' (absolutas o relativas al workspace), OBLIGATORIO: vacío, '.', la raíz del workspace, rutas fuera de él o comodines → error, nunca 'añadir todo'. Una carpeta se añade con su contenido solo si en total no pasa de max_files ficheros (default 50); si pasa, no se añade nada y se devuelve el desglose. added = lo que quedó REALMENTE en estado A (incluido lo que arrastró cada carpeta, en expanded); lo ya versionado sale en skipped.")
def svn_add(workspace: Workspace, files: str, max_files: int = 50) -> str:
    args = [workspace, "-Files", files, "-MaxFiles", str(max_files)]
    return json.dumps(_run_ps("svn-add.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Añade a Git una lista EXPLÍCITA de ficheros sin trackear (??): CLI → TortoiseGitProc → instrucciones manuales. files = rutas separadas por ';' (absolutas o relativas al workspace), OBLIGATORIO: vacío, '.', la raíz, rutas fuera del repo o comodines → error, nunca 'añadir todo'. Una carpeta se añade solo si lo que arrastra (git ls-files --others --exclude-standard) no pasa de max_files ficheros (default 50). added = lo que quedó REALMENTE en el índice como nuevo. Equivalente Git de svn_add.")
def git_add(workspace: Workspace, files: str, max_files: int = 50) -> str:
    args = [workspace, "-Files", files, "-MaxFiles", str(max_files)]
    return json.dumps(_run_ps("git-add.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


def _git_tool(workspace, fn, *args, **kw) -> str:
    """Envoltorio comun de las tools de rs_git: workspace existente y git en el PATH."""
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    if not _check_git_cli():
        return json.dumps({"error": "git CLI no disponible en PATH", "workspace": workspace}, ensure_ascii=False)
    return json.dumps(fn(workspace, *args, **kw), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Git: fetch del remoto (NUNCA pull ni merge) y posición de la rama actual → estado al_dia|por_delante|por_detras|divergente|sin_upstream|detached, ahead/behind, commits de cada lado, head_es_merge, merges_sin_publicar e integracion_pendiente_de_revision. Orden de red sin interacción (sin prompts, askpass ni diálogos; ssh BatchMode) y con timeout duro: si falla, fetch.clase = sin_credencial (a) | credencial_rechazada (b) | sin_respuesta (c) | otro, y datos_obsoletos=true. Llamar ANTES de proponer un push o de calcular un delta de entrega. ⛔ Divergencia o por_detras → parar y mostrarla; nunca resolverla.")
def git_sync(workspace: Workspace, remote: str = "origin", fetch: bool = True, timeout_s: int = 30) -> str:
    return _git_tool(workspace, _git.sync_status, remote=remote, fetch=fetch, timeout=timeout_s)


@tool(description="Git: push SEGURO de la rama actual. Repite el fetch y se NIEGA si va por detrás o ha divergido, si el fetch falla, si HEAD está separado o si no hay upstream (set_upstream=True lo crea, solo tras confirmación humana). No existe forma de forzar (⛔ nunca force-push). Sin interacción y con timeout; si falla, clase = sin_credencial | credencial_rechazada | sin_respuesta | otro → con fallo de credenciales, siguiente paso git_auth_diagnose, no 'token caducado'.")
def git_push(workspace: Workspace, set_upstream: bool = False, remote: str = "origin", timeout_s: int = 60) -> str:
    return _git_tool(workspace, _git.push, set_upstream=set_upstream, remote=remote, timeout=timeout_s)


@tool(description="Git: diff del working tree (staged=True → índice) de una lista EXPLÍCITA de ficheros (';'), ENMASCARADO: Data Source/User Id/Password en .config y XMLConfig.xml y credenciales en URLs. Vacío, '.', la raíz, comodines o rutas fuera del repo → error. Usar en vez de 'git diff' por Bash.")
def git_diff(workspace: Workspace, files: str, staged: bool = False, max_diff_chars: int = 15000) -> str:
    return _git_tool(workspace, _git.diff_files, files, staged=staged, max_diff_chars=max_diff_chars)


@tool(description="Git: protocolo de cada remoto (https|ssh|...), host y avisos → estado OK|WARN|FAIL. FAIL si una URL lleva credenciales embebidas (se muestran enmascaradas). WARN si un remoto https apunta a un host configurado como solo SSH en RS_GIT_SSH_HOSTS ('host' o 'host:puerto', ';'), con la orden EXACTA de cambio en ordenes[]. ⛔ No cambia ningún remoto: las órdenes las ejecuta la persona.")
def git_remote_check(workspace: Workspace) -> str:
    return _git_tool(workspace, _git.remote_check)


@tool(description="Git: diagnóstico de un fallo de autenticación contra GitLab SIN suponer 'token caducado'. Árbol: git ls-remote sin interacción → API /user (equivale a glab api user) → /personal_access_tokens/self (scopes, caducidad) → access_level del proyecto → info/refs del repo con usuario+PAT, oauth2+PAT, Bearer y PRIVATE-TOKEN → otro repo del mismo servidor. conclusion.causa = ninguna|red|token_rechazado_por_api|scope_insuficiente|permiso_en_proyecto|credencial_local|repositorio|servidor (API acepta el token y Git HTTPS no → causa del servidor, usar SSH). Token de GITLAB_TOKEN/GITLAB_PRIVATE_TOKEN o glab; ⛔ nunca aparece en la salida.")
def git_auth_diagnose(workspace: Workspace, remote: str = "origin", timeout_s: int = 10) -> str:
    return _git_tool(workspace, _git.auth_diagnose, remote=remote, timeout=timeout_s)


@tool(description="Git: ciclo de vida de una rama ya integrada. remote=False → borra la rama LOCAL solo con 'git branch -d' (si no está fusionada, se informa y ⛔ nunca -D). remote=True → borra SOLO la rama remota, paso APARTE que exige confirmación humana explícita, y solo si está contenida en la rama por defecto del remoto. Se niega con la rama actual y con main/master/trunk/develop o la rama por defecto.")
def git_branch_cleanup(workspace: Workspace, branch: str, remote: bool = False, remote_name: str = "origin") -> str:
    return _git_tool(workspace, _git.branch_cleanup, branch, remote=remote, remote_name=remote_name)


@tool(description="Revisión semántica de ficheros de configuración (.config, Web.config, XMLConfig.xml) tras integrar: marcadores de conflicto olvidados, XML no válido, claves duplicadas (add key / connectionStrings name / id) y, si rev es un merge, cambios_divergentes = la misma clave cambiada de forma distinta en cada rama respecto a la base (git puede haberla fusionado sin conflicto textual). rev='' revisa el working tree; files (';') limita los ficheros, si no los toma del commit. Estado OK|WARN|FAIL; valores enmascarados.")
def config_semantic_check(workspace: Workspace, rev: str = "HEAD", files: str = "") -> str:
    return _git_tool(workspace, _git.config_semantic_check, rev=rev, files=files)


@tool(description="Revierte una lista EXPLÍCITA de ficheros a su estado versionado (SVN o Git), o los elimina si son nuevos/sin versionar. Autodetecta el motor. files = rutas de FICHEROS separadas por ';' (absolutas o relativas a la raíz del repo); una carpeta, '.' o la raíz se rechazan (en Git revertirían el árbol entero). dry_run=True devuelve el plan sin ejecutar. ⛔ Solo toca los ficheros indicados — pensado para deshacer los cambios pendientes del último cambio del pipeline (rs-deshacer), previa confirmación humana.")
def vcs_revert(workspace: Workspace, files: str, dry_run: bool = False) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, "-Files", files]
    if dry_run:
        args.append("-DryRun")
    return json.dumps(_run_ps("vcs-revert.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Escanea código → SQL injection, credenciales hardcodeadas, XSS, input sin validar. Findings con severidad y archivo:línea. Los conteos por severidad (critical/high/medium/low/total_findings) siempre vienen completos; max_findings limita el detalle en contexto (default 50).")
def security_scan(sln_path: str, max_findings: int = 50) -> str:
    result = _run_ps("security-scan.ps1", sln_path)
    if isinstance(result.get("findings"), list) and len(result["findings"]) > max_findings:
        result["findings_truncated"] = len(result["findings"])
        result["findings"] = result["findings"][:max_findings]
    return json.dumps(result, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Actualiza tablas específicas de model.json desde BD real. Llamar post-migración. tables = coma-separadas. conexion = id de conexión; si se omite, la principal. ⛔ not_in_db[] son las tablas que no se leyeron: con una cuenta sin GRANT eso puede ser 'no existe' o 'no la veo'. No se toca ninguna de ellas.")
def sync_model_tables(workspace: Workspace, tables: str, conexion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, tables]
    if conexion:
        args += ["-Conexion", conexion]
    return json.dumps(_run_ps("sync-model-tables.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Mapa dependencias entre soluciones: proyectos compartidos (impacto), conflictos versión NuGet.")
def map_dependencies(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("map-dependencies.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Valida el entorno de trabajo: .rs-databases.json, ruta AIS, dotnet SDK, SVN, modelo BD, docs agentic y, en workspaces Git, el protocolo de los remotos (fila 'Remoto Git': https hacia un host de RS_GIT_SSH_HOSTS o token embebido en la URL, con la orden exacta de cambio; nunca cambia nada). Devuelve checks[] con status OK/WARN/FAIL.")
def check_env(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    res = _run_ps("check-env.ps1", workspace, _proyecto(workspace))
    if isinstance(res.get("checks"), list) and _check_git_cli() and _git.repo_root(workspace):
        rc = _git.remote_check(workspace)
        if "error" not in rc:
            detalle = " | ".join(rc["avisos"] + [f"Orden: {o}" for o in rc["ordenes"]]) or ", ".join(
                f"{r['nombre']}: {r['protocolo']}" + (f" ({r['host']})" if r.get("host") else "") for r in rc["remotos"]) or "Sin remotos"
            res["checks"].append({"Check": "Remoto Git", "Status": rc["estado"], "Detail": detalle})
            if rc["estado"] == "FAIL":
                res["overall"] = "BLOQUEANTE"
            elif rc["estado"] == "WARN" and res.get("overall") == "LISTO":
                res["overall"] = "ATENCION"
    return json.dumps(res, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Informa de si la configuración de los batch .NET Framework del workspace está CENTRALIZADA (Batch\\App.Batch.config + Batch\\Directory.Build.targets) o sigue con un app.config por proyecto. SOLO LECTURA. Clasifica cada proyecto en centralizable | excepcion (lleva probing privatePath o loadFromRemoteSources: MSBuild no puede autogenerarlos, no se tocan) | revisar (secciones propias que se perderían), y resuelve los HintPath de las dependencias ODP.NET. Devuelve status OK|NEEDS_ACTION|BLOCKED. ⛔ La centralización efectiva NO se expone como tool: la aplica hooks/batch-centralizar.ps1 -Aplicar, que escribe en el workspace y exige confirmación humana. Convención: references/batch-config.md.")
def check_batch_config(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("batch-centralizar.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Genera los scripts de DATOS DE DEMO (/rs-demos) desde una especificación JSON (spec_path; formato en references/demos.md) → para SQL Server y Oracle: cargar-<lote>-<motor>.sql (guarda + limpieza + inserts, ejecutable N veces, en una transacción) y limpiar-<lote>-<motor>.sql (solo limpieza), más la copia de la especificación y un README. La limpieza borra SOLO filas que el lote insertó, apuntadas en la tabla de control RS_DEMO_REGISTRO; si una clave de la demo ya existe y no es del lote, el script aborta sin tocar nada. out_dir vacío → C:\\AIS\\<proyecto>\\scripts\\demos\\<lote>\\ (raíz con RS_AIS_ROOT). No ejecuta nada contra la BD. Error de especificación → success=false con el motivo.")
def generate_demo_sql(workspace: Workspace, spec_path: str, out_dir: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    try:
        spec = _demo.load_spec(spec_path)
        if not out_dir:
            raiz = os.environ.get("RS_AIS_ROOT") or "C:\\AIS"
            out_dir = str(Path(raiz) / _proyecto(workspace).lower() / "scripts" / "demos" / spec["lote"])
        return json.dumps(_demo.generate(spec_path, out_dir), ensure_ascii=False, separators=_JSON_SEP)
    except _demo.SpecError as e:
        return json.dumps({"success": False, "error": str(e), "spec_path": spec_path}, ensure_ascii=False)


@tool(description="Genera DDL SQL desde el modelo BD → escribe C:\\AIS\\<proyecto>\\scripts\\<proyecto>-ddl-<motor>.sql. Con motor vacío usa motores[] de .rs-databases.json: si hay más de uno, genera un fichero por motor y devuelve {motores, resultados[]}; si el resultado es único (un motor), devuelve el objeto {path, motor, line_count} sin envolver. El SQL no entra en contexto.")
def generate_sql(workspace: Workspace, motor: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    proyecto = _proyecto(workspace)

    if motor:
        motores = [motor]
    else:
        config = _get_config(workspace)
        if "error" in config:
            return json.dumps(config, ensure_ascii=False)
        motores = config.get("motores") or []
        if not motores:
            return json.dumps({"error": "Sin motores declarados en .rs-databases.json"}, ensure_ascii=False)

    resultados = [
        _run_ps("generate-sql.ps1", workspace, "-Proyecto", proyecto, "-Motor", m)
        for m in motores
    ]
    if len(resultados) == 1:
        return json.dumps(resultados[0], ensure_ascii=False, separators=_JSON_SEP)
    return json.dumps({"motores": motores, "resultados": resultados}, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Exporta modelo BD a Oracle Data Modeler (.dmd) → escribe BD/<proyecto>.dmd. Devuelve ruta y nº tablas — el XML no entra en contexto.")
def export_dmd(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("export-dmd.ps1", workspace, "-Proyecto", _proyecto(workspace)), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Sincroniza tablas y columnas del modelo BD desde el esquema real de la BD. No toca relaciones. conexion = id de conexión; si se omite, la principal. ⛔ Una tabla del modelo que no salga en la lectura NO se borra: se conserva y se marca visible=false, porque con una cuenta que solo ve por GRANT 'no lo veo' es indistinguible de 'no existe'. Devuelve table_count, tablas_leidas, no_visibles[] y el bloque cobertura (conteo del diccionario vs capturado); parcial=true cuando queda hueco.")
def sync_from_db(workspace: Workspace, conexion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, _proyecto(workspace)]
    if conexion:
        args += ["-Conexion", conexion]
    return json.dumps(_run_ps("sync-from-db.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Sincroniza índices Oracle (ALL_INDEXES) al modelo BD JSON. Reemplaza source='db', preserva source='manual'. Solo Oracle. conexion = id de conexión; si se omite, la principal. ⛔ Solo toca las tablas que la lectura ve: una tabla sin GRANT conserva sus índices en vez de quedarse a 0. Devuelve index_count, table_count, tablas_intactas y cobertura; parcial=true cuando queda hueco.")
def sync_indexes(workspace: Workspace, conexion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, _proyecto(workspace)]
    if conexion:
        args += ["-Conexion", conexion]
    return json.dumps(_run_ps("sync-indexes.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Infiere relaciones entre tablas analizando código DALC (JOINs, WHERE cruzados). Actualiza el modelo JSON. sln_path opcional para limitar scope.")
def analyze_dalc(workspace: Workspace, sln_path: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, _proyecto(workspace)]
    if sln_path:
        args += ["-SolutionPath", sln_path]
    return json.dumps(_run_ps("analyze-dalc.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Genera ERD HTML del modelo BD y lo abre en el navegador. Devuelve ruta y nº de tablas — no carga el modelo en contexto.")
def render_erd(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("render-erd.ps1", workspace, "-Proyecto", _proyecto(workspace)), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Genera un dashboard HTML de estadísticas del pipeline (executions/history/*.json + el history.json antiguo: total, tasa de éxito, top soluciones, por desarrollador, agentes, tendencia 7 días) y lo abre en el navegador. Devuelve la ruta — no carga el HTML en contexto.")
def render_dashboard(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("render-dashboard.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Cifra en reposo (DPAPI, cuenta de Windows) los secretos en texto plano: el Password de docs/.rs-databases.json (si se da workspace) y los tokens de ~/.claude/rs-jira-credentials.json y rs-mantis-credentials.json. Idempotente, no imprime secretos. Los lectores descifran al vuelo; los valores sin cifrar siguen funcionando (retrocompatible). Para /rs-cifrar.")
def secure_credentials(workspace: Workspace = "", skip_jira: bool = False, skip_mantis: bool = False) -> str:
    # workspace vacío → el hook no toca la config BD (solo los tokens de ~/.claude).
    ps_args = ["-Workspace", workspace] if workspace else []
    if skip_jira:
        ps_args.append("-SkipJira")
    if skip_mantis:
        ps_args.append("-SkipMantis")
    return json.dumps(_run_ps("secure-credentials.ps1", *ps_args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Renderiza la guía de usuario del plugin (README.md) a un HTML autónomo (tema claro/oscuro, sin dependencias) y lo abre en el navegador. Fuente = README del plugin, no el workspace. Devuelve la ruta — no carga el HTML en contexto.")
def render_help(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(_run_ps("render-help.ps1", workspace), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Convierte ficheros Markdown del agentic_manual a un Word .docx aplicando una plantilla .dotx del workspace (portada, historial de cambios, índice y estilos de la plantilla). sources = ficheros y/o carpetas separados por ';' (una carpeta aporta sus *.md ordenados); el orden es el orden de los capítulos. Si no se pasa template se autodetecta el primer *.dotx de <workspace>\\docs. strip_marks retira las marcas de procedencia de los runbooks. Requiere Microsoft Word (COM) — no hay fallback pandoc/python-docx. Devuelve ruta, páginas y tablas — no carga el documento en contexto.")
def render_word(workspace: Workspace, sources: str, template: str = "", output: str = "",
                title: str = "", objeto: str = "", autor: str = "", version: str = "1.0",
                strip_marks: bool = False, open_file: bool = False) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, "-Sources", sources]
    for flag, value in (("-Template", template), ("-Output", output), ("-Title", title),
                        ("-Objeto", objeto), ("-Autor", autor)):
        if value:
            args += [flag, value]
    if version and version != "1.0":
        args += ["-Version", version]
    if strip_marks:
        args.append("-StripMarks")
    if open_file:
        args.append("-Open")
    return json.dumps(_run_ps("render-word.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Esquema completo (columnas con tipo/nullable/pk, relaciones, índices) de tablas específicas del modelo BD. Evita cargar model.json completo (~180K tokens). tables = coma-separadas.")
def get_table_schema(workspace: Workspace, tables: str) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    config = _get_config(workspace)
    if "error" in config: return json.dumps(config, ensure_ascii=False)

    model_path = Path(config.get("model_path", ""))
    table_list = [t.strip().upper() for t in tables.split(",") if t.strip()]

    model = _load_model(model_path)
    if model is None:
        return json.dumps({"error": f"Modelo BD no encontrado: {model_path}"}, ensure_ascii=False)

    raw = model.get("tables", {})
    if isinstance(raw, dict):
        index = {k.upper(): v for k, v in raw.items()}
    else:
        index = {(t.get("name") or t.get("tableName", "?")).upper(): t for t in raw}

    result: dict = {}
    not_found: list = []
    for tname in table_list:
        tdef = index.get(tname)
        if not tdef:
            not_found.append(tname)
            continue
        cols = tdef.get("columns", {})
        if isinstance(cols, dict):
            col_list = [{"name": k, **v} for k, v in cols.items()]
        else:
            col_list = list(cols)
        result[tname] = {
            "description": tdef.get("description", ""),
            "columns": col_list,
            "relations": tdef.get("relations", []),
            "indexes": tdef.get("indexes", []),
        }

    return json.dumps({
        "workspace": workspace,
        "motor": config.get("motor"),
        "schema": config.get("schema"),
        "tables": result,
        "not_found": not_found,
    }, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Localiza N símbolos en una sola llamada (equivale a N×find_symbol). symbols = coma-separados. Usar en impact analysis y refactor para evitar N round-trips.")
def batch_find_symbols(symbols: str, scope_dirs: str, symbol_type: str = "any", max_per_symbol: int = 20) -> str:
    symbol_list = [s.strip() for s in symbols.split(",") if s.strip()]
    if not symbol_list:
        return json.dumps({"symbols": {}, "total_symbols": 0}, ensure_ascii=False, separators=_JSON_SEP)

    # UNA llamada al hook con todos los símbolos. Antes esto era un bucle que lanzaba un proceso
    # PowerShell POR símbolo, y cada uno recorría el scope entero de nuevo: con 10 símbolos, 10
    # arranques de powershell y 10 recorridos del árbol para leer los mismos ficheros. El hook
    # acepta -Symbols y resuelve los N en una sola pasada (ver hooks/find-symbol.ps1).
    r = _run_ps("find-symbol.ps1", "-Symbols", ",".join(symbol_list),
                "-ScopeDirs", scope_dirs, "-Type", symbol_type)
    if "error" in r:
        return json.dumps(r, ensure_ascii=False, separators=_JSON_SEP)

    encontrados = r.get("symbols", {}) or {}
    out: dict = {}
    for sym in symbol_list:
        datos = encontrados.get(sym) or {}
        matches = datos.get("matches", []) or []
        # El truncado se sigue aplicando aquí, no en el hook: es protección de CONTEXTO, y quien
        # sabe cuánto cabe es el lado que responde al modelo.
        if len(matches) > max_per_symbol:
            matches = matches[:max_per_symbol]
        out[sym] = {"found": len(matches) > 0, "count": len(matches), "matches": matches}
    return json.dumps({"symbols": out, "total_symbols": len(symbol_list)}, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Busca patrón regex en archivos del scope de una solución. Reemplaza 3-8× Grep con garantía de scope_dirs. Devuelve [{file,line,match,context}].")
def search_code(workspace: Workspace, sln_path: str, pattern: str, file_glob: str = "*.cs", context_lines: int = 2, max_results: int = 50) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    return json.dumps(
        _run_ps("search-code.ps1", workspace, sln_path, pattern, "-Glob", file_glob, "-Context", str(context_lines), "-MaxResults", str(max_results)),
        ensure_ascii=False, separators=_JSON_SEP
    )


@tool(description="Compara solo tablas específicas del modelo con BD real. Usar post-migración cuando se conocen las tablas modificadas. Evita comparar el esquema completo. tables = coma-separadas. conexion = id de conexión; si se omite, la principal.")
def compare_model_tables(workspace: Workspace, tables: str, conexion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    args = [workspace, "-Tables", tables]
    if conexion:
        args += ["-Conexion", conexion]
    return json.dumps(_run_ps("compare-model.ps1", *args), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Índice ligero del modelo BD: {TABLA: [COL1, COL2, ...]}. ~15K tokens vs 180K del modelo completo. Usar para impact analysis, búsqueda de columnas, verificar qué tablas existen.")
def get_model_index(workspace: Workspace) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    config = _get_config(workspace)
    if "error" in config: return json.dumps(config, ensure_ascii=False)

    model = _load_model(Path(config.get("model_path", "")))
    if model is None:
        return json.dumps({"error": "Modelo BD no encontrado"}, ensure_ascii=False)

    raw = model.get("tables", {})
    items = raw.items() if isinstance(raw, dict) else \
            [(t.get("name", t.get("tableName", "?")), t) for t in raw]

    index = {}
    for name, tdef in items:
        cols = tdef.get("columns", {})
        col_names = list(cols.keys()) if isinstance(cols, dict) else \
                    [c.get("name", c.get("columnName", "?")) for c in cols]
        index[name] = col_names

    return json.dumps({
        "workspace": workspace,
        "table_count": len(index),
        "index": index,
    }, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Objetos de BD del modelo (vistas, procedimientos, paquetes, funciones, triggers, sinonimos, secuencias). Sin `tabla`, devuelve el inventario por seccion. Con `tabla`, SOLO los objetos que la usan — es el analisis de impacto de una columna sin salir del modelo. Guarda ficha y firma, NUNCA el cuerpo: para el cuerpo hay que ir a la BD.")
def get_db_objects(workspace: Workspace, tabla: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    config = _get_config(workspace)
    if "error" in config: return json.dumps(config, ensure_ascii=False)

    model = _load_model(Path(config.get("model_path", "")))
    if model is None:
        return json.dumps({"error": "Modelo BD no encontrado"}, ensure_ascii=False)

    objetos = model.get("objetos") or {}
    if not objetos:
        # Distinguir "no hay inventario" de "no hay objetos" importa: lo primero es que nadie
        # ha ejecutado el sync, y quien pregunte debe saber que la respuesta vacia no significa
        # que la BD no tenga vistas ni procedimientos.
        return json.dumps({
            "workspace": workspace,
            "inventario": False,
            "aviso": ("El modelo no tiene inventario de objetos. Se rellena con "
                      "hooks\\sync-model-objects.ps1. Una respuesta vacia aqui NO significa "
                      "que la BD no tenga vistas o procedimientos."),
        }, ensure_ascii=False, indent=2)

    # Las claves con '_' son metadatos del inventario (_firma, _nota), no objetos.
    secciones = {k: v for k, v in objetos.items()
                 if not k.startswith("_") and isinstance(v, dict)}

    if not tabla:
        return json.dumps({
            "workspace": workspace,
            "inventario": True,
            "conteo": {k: len([n for n in v if not n.startswith("_")]) for k, v in secciones.items()},
            "objetos": {k: sorted(n for n in v if not n.startswith("_")) for k, v in secciones.items()},
        }, ensure_ascii=False, indent=2)

    diana = tabla.strip().upper()
    usan = {}
    for sec, entradas in secciones.items():
        hits = [n for n, d in entradas.items()
                if not n.startswith("_") and isinstance(d, dict)
                and diana in [t.upper() for t in (d.get("tablas_usadas") or [])]]
        if hits:
            usan[sec] = sorted(hits)

    return json.dumps({
        "workspace": workspace,
        "inventario": True,
        "tabla": diana,
        "total": sum(len(v) for v in usan.values()),
        "usan": usan,
        "nota": ("`tablas_usadas` se deriva por coincidencia de texto con las tablas del modelo, "
                 "no del diccionario de dependencias: un nombre dentro de un comentario cuenta "
                 "igual. Falso positivo se descarta de un vistazo; falso negativo duele."),
    }, ensure_ascii=False, indent=2)


@tool(description="DDL de UN objeto de BD (vista, procedimiento, paquete, funcion, trigger, sinonimo, secuencia) leido de la BD viva. El modelo guarda ficha y firma, NUNCA el cuerpo: esta es la forma de leer el codigo que vive en la BD y que ningun Grep del repo puede encontrar. Avisa si la firma de la BD no coincide con la del modelo (alguien lo toco tras el ultimo sync). `seccion` acota la busqueda; sin ella se usa el inventario, y si el objeto no esta en el se barren los siete tipos (mas lento).")
def get_object_ddl(workspace: Workspace, objeto: str, seccion: str = "") -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    if not objeto.strip():
        return json.dumps({"error": "Falta el nombre del objeto"}, ensure_ascii=False)
    args = [workspace, objeto.strip()]
    if seccion.strip():
        args += ["-Seccion", seccion.strip().lower()]
    # La salida es el DDL en crudo, no JSON: _run_ps lo devuelve bajo "raw", que es justo lo que
    # hay que leer. Se conecta a la BD, asi que hereda el timeout holgado del resto.
    return json.dumps(_run_ps("ddl-objeto.ps1", *args), ensure_ascii=False, indent=2)


@tool(description="Busca keyword en nombres de tablas, columnas y descripciones del modelo BD. Alternativa a cargar model.json completo cuando se busca dónde vive un concepto. Devuelve tablas/columnas que hacen match. max_results limita tablas devueltas en contexto (default 100).")
def search_model(workspace: Workspace, keyword: str, max_results: int = 100) -> str:
    if err := _check_workspace(workspace): return json.dumps(err, ensure_ascii=False)
    config = _get_config(workspace)
    if "error" in config: return json.dumps(config, ensure_ascii=False)

    model = _load_model(Path(config.get("model_path", "")))
    if model is None:
        return json.dumps({"error": "Modelo BD no encontrado"}, ensure_ascii=False)

    kw = keyword.upper()
    raw = model.get("tables", {})
    items = raw.items() if isinstance(raw, dict) else \
            [(t.get("name", t.get("tableName", "?")), t) for t in raw]

    results = []
    for tname, tdef in items:
        matching_cols = []
        cols = tdef.get("columns", {})
        col_items = cols.items() if isinstance(cols, dict) else \
                    [(c.get("name", "?"), c) for c in cols]
        for cname, cdef in col_items:
            if kw in cname.upper() or kw in (cdef.get("description") or "").upper():
                matching_cols.append({"name": cname, "type": cdef.get("type", "")})

        hit_table = kw in tname.upper() or kw in (tdef.get("description") or "").upper()
        if hit_table or matching_cols:
            results.append({
                "table":            tname,
                "match_table_name": kw in tname.upper(),
                "description":      tdef.get("description", ""),
                "matching_columns": matching_cols,
            })

    total = len(results)
    return json.dumps({
        "keyword":          keyword,
        "tables_matched":   total,
        "results":          results[:max_results],
        "results_truncated": total > max_results,
    }, ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Adjunta ficheros (ej. scripts .sql) a una issue de Jira Cloud. Cubre el hueco del MCP Atlassian Rovo (no expone attachment). Lee credenciales de ~/.claude/rs-jira-credentials.json. files = rutas coma-separadas. Usado por la skill rs-jira (Fase 4).")
def jira_attach(issue_key: str, files: str) -> str:
    return json.dumps(_run_ps("jira-attach.ps1", "-IssueKey", issue_key, "-Files", files), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Descarga un adjunto de una issue de Jira Cloud a la ruta 'out'. Cubre el hueco del MCP Atlassian Rovo (no expone descarga). Lee credenciales de ~/.claude/rs-jira-credentials.json. file_id = id numérico de fields.attachment[].id. Usado por la skill rs-jira (Fase 1 / subrutina descargar).")
def jira_download(issue_key: str, file_id: str, out: str) -> str:
    return json.dumps(_run_ps("jira-download.ps1", "-IssueKey", issue_key, "-FileId", file_id, "-Out", out), ensure_ascii=False, separators=_JSON_SEP)


@tool(description="Health check: verifica que el servidor MCP está activo y devuelve hooks_dir, nº hooks disponibles y versión Python. NO spawnea subprocesos: svn_cli/git_cli reflejan solo lo ya comprobado (null = aún no comprobado; se resuelve perezosamente al usar una tool VCS).")
def ping() -> str:
    import sys as _sys
    hooks = list(HOOKS_DIR.glob("*.ps1")) if HOOKS_DIR.exists() else []
    # Sin subprocesos aquí: un health check debe responder en ms. Reportar solo el estado ya
    # cacheado de los CLIs (None = aún no comprobado); los checks reales son perezosos, en las
    # tools VCS que los necesitan. Antes ping spawneaba svn+git y heredaba el cuelgue de arranque
    # en frío bajo el FP de CrowdStrike (ver docs/crowdstrike-fp-justification.md).
    return json.dumps({
        "ok": True,
        "version": _plugin_version(),
        "server_path": str(SERVER_PATH),
        "hooks_dir": str(HOOKS_DIR),
        "hooks_found": len(hooks),
        "svn_cli": _svn_cli,
        "git_cli": _git_cli,
        "python": _sys.version.split()[0],
    }, ensure_ascii=False, separators=_JSON_SEP)

