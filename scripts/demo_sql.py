"""
demo_sql — scripts SQL de datos de demo (SQL Server y Oracle), ejecutables N veces (3.36.0).

Lo usa la tool generate_demo_sql (scripts/rs_core.py) para /rs-demos. El agente rs-demos DISEÑA los
datos (un JSON de especificación); este módulo GENERA los scripts. La lógica de borrado no la escribe
el modelo: sale siempre de aquí y está fijada en tests/test_demo_sql.py.

Garantía: la limpieza solo borra filas que este mismo lote insertó antes. Cada fila insertada se
apunta en la tabla de control RS_DEMO_REGISTRO (LOTE, TABLA, CLAVE). En cada ejecución:

  1. Guarda (antes de tocar nada). Aborta sin cambios si:
     - el lote tiene filas registradas en tablas que ya no están en la especificación, o
     - alguna clave de la demo existe en la BD y NO está registrada para este lote (un dato
       preexistente con la misma clave: borrarlo sería destruir un dato real).
  2. Limpieza, de hijas a padres: DELETE solo de las filas cuya clave está registrada para el lote.
     Nunca TRUNCATE, nunca DELETE sin la condición del registro, nunca cascada.
  3. Inserts, de padres a hijas, y su registro.

Todo en una transacción (SQL Server: XACT_ABORT + BEGIN TRAN; Oracle: WHENEVER SQLERROR ROLLBACK).
La tabla de control se crea antes, si no existe: en Oracle un CREATE TABLE confirma la transacción en
curso, así que no puede ir dentro.

Formato de la especificación: references/demos.md.
"""

import json
import re
from pathlib import Path

REGISTRO = "RS_DEMO_REGISTRO"
SEP = "|"
TIPOS = ("numero", "texto", "fecha", "fechahora", "binario")
TIPOS_CLAVE = ("numero", "texto")
MAX_FILAS_TABLA = 5000
MAX_TEXTO = 4000
MAX_CLAVE = 400

_RX_LOTE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RX_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]{0,127}$")
_RX_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RX_FECHAHORA = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}$")
_RX_HEX = re.compile(r"^(?:[0-9A-Fa-f]{2})*$")
_RX_ENTERO = re.compile(r"^-?\d+$")
_RX_NUMERO = re.compile(r"^-?\d+(?:\.\d+)?$")


class SpecError(ValueError):
    """La especificación no es válida: no se genera nada."""


# ---------------------------------------------------------------------------------------------
# Validación y normalización
# ---------------------------------------------------------------------------------------------
def _numero(v, entero=False):
    """Devuelve el número como texto canónico, o lanza."""
    if isinstance(v, bool):
        raise ValueError("booleano: usar 0/1")
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if entero and not v.is_integer():
            raise ValueError("no es entero")
        return str(int(v)) if v.is_integer() else repr(v)
    s = str(v).strip()
    if not (_RX_ENTERO if entero else _RX_NUMERO).match(s):
        raise ValueError("no es un número")
    return s


def load_spec(spec):
    """Valida la especificación (dict o ruta a JSON) y la devuelve normalizada:
    tablas en orden de inserción (padres antes que hijas), nombres en mayúsculas."""
    if isinstance(spec, (str, Path)):
        try:
            spec = json.loads(Path(spec).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise SpecError(f"no se pudo leer la especificación: {e}") from e
    if not isinstance(spec, dict):
        raise SpecError("la especificación debe ser un objeto JSON")

    lote = str(spec.get("lote", "")).strip()
    if not _RX_LOTE.match(lote):
        raise SpecError("lote obligatorio: letras, dígitos, '-' y '_', hasta 64 caracteres")
    esquema = spec.get("esquema") or {}
    esq = {}
    for motor in ("sqlserver", "oracle"):
        e = str(esquema.get(motor, "") or "").strip()
        if e and not _RX_IDENT.match(e):
            raise SpecError(f"esquema {motor} no válido: {e}")
        esq[motor] = e.upper() if motor == "oracle" else e

    tablas_in = spec.get("tablas")
    if not isinstance(tablas_in, list) or not tablas_in:
        raise SpecError("tablas: lista obligatoria y no vacía")

    tablas = {}
    for t in tablas_in:
        nombre = str(t.get("nombre", "")).strip().upper()
        if not _RX_IDENT.match(nombre):
            raise SpecError(f"nombre de tabla no válido: '{t.get('nombre')}'")
        if nombre == REGISTRO:
            raise SpecError(f"{REGISTRO} es la tabla de control: no puede llevar datos de demo")
        if nombre in tablas:
            raise SpecError(f"tabla repetida: {nombre}")
        cols_in = t.get("columnas") or {}
        if not isinstance(cols_in, dict) or not cols_in:
            raise SpecError(f"{nombre}: columnas obligatorias ({{COLUMNA: tipo}})")
        cols = {}
        for c, tipo in cols_in.items():
            cu = str(c).strip().upper()
            if not _RX_IDENT.match(cu):
                raise SpecError(f"{nombre}: columna no válida '{c}'")
            if tipo not in TIPOS:
                raise SpecError(f"{nombre}.{cu}: tipo '{tipo}' no válido ({', '.join(TIPOS)})")
            cols[cu] = tipo
        clave = [str(c).strip().upper() for c in (t.get("clave") or [])]
        if not clave:
            raise SpecError(f"{nombre}: clave obligatoria (columnas de la PK)")
        for c in clave:
            if c not in cols:
                raise SpecError(f"{nombre}: la clave {c} no está en columnas")
            if cols[c] not in TIPOS_CLAVE:
                raise SpecError(f"{nombre}.{c}: una columna de clave debe ser numero (entero) o texto")
        filas_in = t.get("filas") or []
        if not isinstance(filas_in, list) or not filas_in:
            raise SpecError(f"{nombre}: filas obligatorias")
        if len(filas_in) > MAX_FILAS_TABLA:
            raise SpecError(f"{nombre}: más de {MAX_FILAS_TABLA} filas")
        filas, vistas = [], set()
        for i, f in enumerate(filas_in, 1):
            if not isinstance(f, dict):
                raise SpecError(f"{nombre} fila {i}: debe ser un objeto")
            fila = {}
            for c, v in f.items():
                cu = str(c).strip().upper()
                if cu not in cols:
                    raise SpecError(f"{nombre} fila {i}: columna {cu} no declarada en columnas")
                fila[cu] = _normalizar_valor(v, cols[cu], f"{nombre} fila {i} {cu}", cu in clave)
            for c in clave:
                if fila.get(c) is None:
                    raise SpecError(f"{nombre} fila {i}: falta la clave {c}")
            k = clave_texto(fila, clave)
            if len(k) > MAX_CLAVE:
                raise SpecError(f"{nombre} fila {i}: clave de más de {MAX_CLAVE} caracteres")
            if k in vistas:
                raise SpecError(f"{nombre}: clave repetida {k}")
            vistas.add(k)
            filas.append(fila)
        dep = [str(d).strip().upper() for d in (t.get("depende_de") or [])]
        tablas[nombre] = {"nombre": nombre, "columnas": cols, "clave": clave, "filas": filas,
                          "identity": bool(t.get("identity")), "depende_de": dep}

    for t in tablas.values():
        for d in t["depende_de"]:
            if d not in tablas:
                raise SpecError(f"{t['nombre']}: depende_de {d}, que no está en la especificación "
                                f"(las tablas preexistentes no se declaran: no se tocan)")
    return {"lote": lote, "descripcion": str(spec.get("descripcion", "")).strip(),
            "esquema": esq, "tablas": _orden(tablas)}


def _normalizar_valor(v, tipo, donde, es_clave):
    if v is None:
        if es_clave:
            raise SpecError(f"{donde}: la clave no puede ser NULL")
        return None
    try:
        if tipo == "numero":
            return _numero(v, entero=es_clave)
        s = str(v)
        if tipo == "texto":
            if len(s) > MAX_TEXTO:
                raise ValueError(f"texto de más de {MAX_TEXTO} caracteres")
            if es_clave and SEP in s:
                raise ValueError(f"una clave de texto no puede contener '{SEP}'")
            if es_clave and (not s or s != s.strip()):
                raise ValueError("una clave de texto no puede estar vacía ni empezar o acabar en espacio")
            return s
        if tipo == "fecha" and _RX_FECHA.match(s):
            return s
        if tipo == "fechahora" and _RX_FECHAHORA.match(s):
            return s.replace("T", " ")
        if tipo == "binario" and _RX_HEX.match(s):
            return s.upper()
        raise ValueError(f"formato no válido para {tipo}")
    except ValueError as e:
        raise SpecError(f"{donde}: {e} ({v!r})") from None


def _orden(tablas):
    """Orden de inserción: cada tabla después de las que declara en depende_de."""
    orden, estado = [], {}

    def visitar(n, camino):
        if estado.get(n) == 2:
            return
        if estado.get(n) == 1:
            raise SpecError("dependencia circular: " + " -> ".join(camino + [n]))
        estado[n] = 1
        for d in tablas[n]["depende_de"]:
            visitar(d, camino + [n])
        estado[n] = 2
        orden.append(tablas[n])

    for n in tablas:
        visitar(n, [])
    return orden


def clave_texto(fila, clave):
    """Clave tal como se guarda en RS_DEMO_REGISTRO.CLAVE: valores unidos por '|'."""
    return SEP.join(str(fila[c]) for c in clave)


# ---------------------------------------------------------------------------------------------
# SQL por motor
# ---------------------------------------------------------------------------------------------
class _Motor:
    def __init__(self, nombre, esquema):
        self.nombre = nombre
        self.esquema = esquema
        self.ss = nombre == "sqlserver"

    def ident(self, n):
        return f"[{n}]" if self.ss else n

    def tabla(self, n):
        return f"{self.ident(self.esquema)}.{self.ident(n)}" if self.esquema else self.ident(n)

    def texto(self, s):
        return ("N'" if self.ss else "'") + s.replace("'", "''") + "'"

    def literal(self, v, tipo):
        if v is None:
            return "NULL"
        if tipo == "numero":
            return v
        if tipo == "texto":
            return self.texto(v)
        if tipo == "fecha":
            return f"CONVERT(DATE, '{v}', 23)" if self.ss else f"TO_DATE('{v}', 'YYYY-MM-DD')"
        if tipo == "fechahora":
            return (f"CONVERT(DATETIME, '{v.replace(' ', 'T')}', 126)" if self.ss
                    else f"TO_DATE('{v}', 'YYYY-MM-DD HH24:MI:SS')")
        if tipo == "binario":
            return f"0x{v}" if self.ss else f"HEXTORAW('{v}')"
        raise SpecError(f"tipo {tipo}")

    def clave_expr(self, alias, t):
        """Expresión SQL que construye CLAVE a partir de las columnas de una fila existente."""
        partes = []
        # Mismo texto que clave_texto(): enteros sin decimales (una columna NUMERIC(10,2) daría
        # '900001.00') y textos sin el relleno de CHAR(n). Si no casara, la fila no se borraría y el
        # INSERT siguiente chocaría: falla cerrado, nunca borra de más.
        for c in t["clave"]:
            col = f"{alias}.{self.ident(c)}"
            numero = t["columnas"][c] == "numero"
            if self.ss:
                partes.append(f"CONVERT(NVARCHAR({MAX_CLAVE}), CONVERT(BIGINT, {col}))" if numero
                              else f"RTRIM(CONVERT(NVARCHAR({MAX_CLAVE}), {col}))")
            else:
                partes.append(f"TO_CHAR({col})" if numero else f"RTRIM({col})")
        sep = f" + N'{SEP}' + " if self.ss else f" || '{SEP}' || "
        return sep.join(partes)

    def claves_select(self, t):
        """Subconsulta con una fila por clave de la demo: columnas de la clave + CLAVE."""
        lineas = []
        for f in t["filas"]:
            cols = ", ".join(f"{self.literal(f[c], t['columnas'][c])} AS {self.ident(c)}" for c in t["clave"])
            lineas.append(f"SELECT {cols}, {self.texto(clave_texto(f, t['clave']))} AS CLAVE"
                          + ("" if self.ss else " FROM dual"))
        return "\n        UNION ALL ".join(lineas)

    def lista_tablas(self, spec):
        return ", ".join(self.texto(t["nombre"]) for t in spec["tablas"])


def _cabecera(spec, motor, tipo_script):
    c = "--"
    lineas = [
        f"{c} ============================================================================",
        f"{c} DATOS DE DEMO — lote '{spec['lote']}' — {motor.nombre.upper()} — {tipo_script}",
        f"{c} Generado por /rs-demos (rs-enterprise-agent). Datos SINTÉTICOS para demostraciones.",
    ]
    if spec["descripcion"]:
        lineas.append(f"{c} {spec['descripcion']}")
    lineas += [
        f"{c}",
        f"{c} Se puede ejecutar las veces que haga falta. La limpieza borra SOLO las filas que este",
        f"{c} lote insertó y apuntó en {REGISTRO}. Si una clave de la demo ya existe en la BD",
        f"{c} y no es de este lote, el script ABORTA antes de tocar nada.",
        f"{c} Todo va en una transacción: o se aplica entero o no se aplica nada.",
        f"{c} ⛔ No incluir en entregas ni instaladores de cliente.",
        f"{c} ============================================================================",
        "",
    ]
    return lineas


def _ddl_registro(m):
    reg = m.tabla(REGISTRO)
    if m.ss:
        objeto = f"{m.esquema}.{REGISTRO}" if m.esquema else REGISTRO
        return [
            f"IF OBJECT_ID(N'{objeto}', N'U') IS NULL",
            f"    CREATE TABLE {reg} (",
            f"        LOTE       NVARCHAR(64)  NOT NULL,",
            f"        TABLA      NVARCHAR(128) NOT NULL,",
            f"        CLAVE      NVARCHAR({MAX_CLAVE}) NOT NULL,",
            f"        FECHA_ALTA DATETIME      NOT NULL CONSTRAINT DF_{REGISTRO}_FECHA DEFAULT GETDATE(),",
            f"        CONSTRAINT PK_{REGISTRO} PRIMARY KEY (LOTE, TABLA, CLAVE)",
            f"    );",
            "GO",
            "",
        ]
    owner = f"'{m.esquema}'" if m.esquema else "USER"
    ddl = (f"CREATE TABLE {reg} (LOTE VARCHAR2(64 CHAR) NOT NULL, TABLA VARCHAR2(128 CHAR) NOT NULL, "
           f"CLAVE VARCHAR2({MAX_CLAVE} CHAR) NOT NULL, FECHA_ALTA DATE DEFAULT SYSDATE NOT NULL, "
           f"CONSTRAINT PK_{REGISTRO} PRIMARY KEY (LOTE, TABLA, CLAVE))")
    return [
        "-- Tabla de control (fuera de la transacción: en Oracle un CREATE TABLE confirma lo pendiente).",
        "DECLARE",
        "    n NUMBER;",
        "BEGIN",
        f"    SELECT COUNT(*) INTO n FROM ALL_TABLES WHERE OWNER = {owner} AND TABLE_NAME = '{REGISTRO}';",
        "    IF n = 0 THEN",
        f"        EXECUTE IMMEDIATE '{ddl.replace(chr(39), chr(39) * 2)}';",
        "    END IF;",
        "END;",
        "/",
        "",
    ]


def _guardas(spec, m, con_claves):
    """Comprobaciones previas. con_claves=False en el script de solo limpieza (borra solo lo
    registrado: una clave preexistente no registrada no se toca, así que no hace falta)."""
    reg = m.tabla(REGISTRO)
    lote = m.texto(spec["lote"])
    msg_fuera = (f"El lote {spec['lote']} tiene filas registradas en tablas que no están en esta "
                 f"especificación. Ejecute antes la limpieza de la versión anterior del lote. No se ha tocado nada.")
    sal = ["-- 1. GUARDA: nada se toca si algo no cuadra.", ""]
    if m.ss:
        sal += [f"IF EXISTS (SELECT 1 FROM {reg} r WHERE r.LOTE = {lote} AND r.TABLA NOT IN ({m.lista_tablas(spec)}))",
                f"    THROW 50001, {m.texto(msg_fuera)}, 1;", ""]
        if con_claves:
            for t in spec["tablas"]:
                on = " AND ".join(f"t.{m.ident(c)} = k.{m.ident(c)}" for c in t["clave"])
                msg = (f"Tabla {t['nombre']}: hay filas con claves de la demo que NO son de este lote "
                       f"(datos preexistentes). Cambie las claves de la demo. No se ha tocado nada.")
                sal += [f"IF EXISTS (SELECT 1 FROM (",
                        f"        {m.claves_select(t)}",
                        f"    ) AS k",
                        f"    JOIN {m.tabla(t['nombre'])} t ON {on}",
                        f"    WHERE NOT EXISTS (SELECT 1 FROM {reg} r WHERE r.LOTE = {lote} "
                        f"AND r.TABLA = {m.texto(t['nombre'])} AND r.CLAVE = k.CLAVE))",
                        f"    THROW 50002, {m.texto(msg)}, 1;", ""]
        return sal
    sal += ["DECLARE", "    n NUMBER;", "BEGIN",
            f"    SELECT COUNT(*) INTO n FROM {reg} r WHERE r.LOTE = {lote} AND r.TABLA NOT IN ({m.lista_tablas(spec)});",
            f"    IF n > 0 THEN RAISE_APPLICATION_ERROR(-20001, {m.texto(msg_fuera)}); END IF;"]
    if con_claves:
        for t in spec["tablas"]:
            on = " AND ".join(f"t.{c} = k.{c}" for c in t["clave"])
            msg = (f"Tabla {t['nombre']}: hay filas con claves de la demo que NO son de este lote "
                   f"(datos preexistentes). Cambie las claves de la demo. No se ha tocado nada.")
            sal += [f"    SELECT COUNT(*) INTO n FROM (",
                    f"        {m.claves_select(t)}",
                    f"    ) k",
                    f"    JOIN {m.tabla(t['nombre'])} t ON {on}",
                    f"    WHERE NOT EXISTS (SELECT 1 FROM {reg} r WHERE r.LOTE = {lote} "
                    f"AND r.TABLA = {m.texto(t['nombre'])} AND r.CLAVE = k.CLAVE);",
                    f"    IF n > 0 THEN RAISE_APPLICATION_ERROR(-20002, {m.texto(msg)}); END IF;"]
    sal += ["END;", "/", ""]
    return sal


def _limpieza(spec, m):
    reg = m.tabla(REGISTRO)
    lote = m.texto(spec["lote"])
    sal = ["-- 2. LIMPIEZA (hijas -> padres): SOLO filas registradas por este lote.", ""]
    for t in reversed(spec["tablas"]):
        nom = m.texto(t["nombre"])
        sal += [f"DELETE FROM {m.tabla(t['nombre'])}",
                f"    WHERE {m.clave_expr(m.tabla(t['nombre']), t)} IN",
                f"          (SELECT r.CLAVE FROM {reg} r WHERE r.LOTE = {lote} AND r.TABLA = {nom});",
                f"DELETE FROM {reg} WHERE LOTE = {lote} AND TABLA = {nom};", ""]
    return sal


def _inserts(spec, m):
    reg = m.tabla(REGISTRO)
    lote = m.texto(spec["lote"])
    sal = ["-- 3. INSERTS (padres -> hijas) y su registro.", ""]
    for t in spec["tablas"]:
        tabla = m.tabla(t["nombre"])
        cols = list(t["columnas"])
        sal.append(f"-- {t['nombre']}: {len(t['filas'])} fila(s)")
        if m.ss and t["identity"]:
            sal.append(f"SET IDENTITY_INSERT {tabla} ON;")
        for f in t["filas"]:
            usadas = [c for c in cols if c in f]
            sal.append(f"INSERT INTO {tabla} ({', '.join(m.ident(c) for c in usadas)}) VALUES "
                       f"({', '.join(m.literal(f[c], t['columnas'][c]) for c in usadas)});")
        if m.ss and t["identity"]:
            sal.append(f"SET IDENTITY_INSERT {tabla} OFF;")
        sal += [f"INSERT INTO {reg} (LOTE, TABLA, CLAVE)",
                f"    SELECT {lote}, {m.texto(t['nombre'])}, k.CLAVE FROM (",
                f"        {m.claves_select(t)}",
                f"    ) {'AS ' if m.ss else ''}k;", ""]
    return sal


def render(spec, motor, solo_limpieza=False):
    """Script completo de un motor ('sqlserver' | 'oracle'). spec ya validada (load_spec)."""
    m = _Motor(motor, spec["esquema"][motor])
    sal = _cabecera(spec, m, "SOLO LIMPIEZA" if solo_limpieza else "LIMPIEZA + CARGA")
    if m.ss:
        sal += ["SET NOCOUNT ON;", "SET XACT_ABORT ON;", "GO", ""]
    else:
        sal += ["SET DEFINE OFF", "SET SERVEROUTPUT ON", "WHENEVER SQLERROR EXIT FAILURE ROLLBACK", ""]
    sal += _ddl_registro(m)
    if m.ss:
        sal += ["BEGIN TRAN;", ""]
    sal += _guardas(spec, m, con_claves=not solo_limpieza)
    sal += _limpieza(spec, m)
    if not solo_limpieza:
        sal += _inserts(spec, m)
    total = sum(len(t["filas"]) for t in spec["tablas"])
    fin = (f"Lote {spec['lote']}: limpieza hecha" if solo_limpieza
           else f"Lote {spec['lote']}: {total} fila(s) de demo cargadas")
    if m.ss:
        sal += ["COMMIT;", f"PRINT {m.texto(fin)};", "GO", ""]
    else:
        sal += ["COMMIT;", f"PROMPT {fin}", ""]
    return "\n".join(sal)


def _readme(spec):
    lote = spec["lote"]
    filas = "\n".join(f"| {t['nombre']} | {len(t['filas'])} | {', '.join(t['clave'])} |" for t in spec["tablas"])
    return f"""# Datos de demo — lote `{lote}`

{spec['descripcion']}

Datos **sintéticos** para demostraciones. ⛔ No incluir en entregas ni instaladores de cliente.

## Ficheros

| Fichero | Para qué |
|---|---|
| `cargar-{lote}-sqlserver.sql` / `cargar-{lote}-oracle.sql` | Limpieza del lote + carga. Se puede ejecutar N veces. |
| `limpiar-{lote}-sqlserver.sql` / `limpiar-{lote}-oracle.sql` | Solo limpieza: retira la demo. |
| `{lote}.json` | Especificación de la que salen los scripts (para regenerar o ampliar). |

## Ejecución

- SQL Server: `sqlcmd -S <servidor> -d <bd> -b -i cargar-{lote}-sqlserver.sql` (o SSMS).
- Oracle: `sqlplus <usuario>@<tns> @cargar-{lote}-oracle.sql`.

## Qué toca

| Tabla | Filas | Clave |
|---|---|---|
{filas}

Además crea, si no existe, la tabla de control `{REGISTRO}` (LOTE, TABLA, CLAVE): es lo que permite
borrar solo lo que el lote insertó.

## Si falla

- **"hay filas con claves de la demo que NO son de este lote"**: la BD ya tiene datos con esas claves.
  No se ha tocado nada; hay que regenerar la demo con otras claves.
- **"tablas que no están en esta especificación"**: el lote se cargó con una versión anterior que
  tenía más tablas. Ejecute antes el `limpiar-*.sql` de esa versión.
- **Error de clave ajena al limpiar**: durante la demo se crearon filas que cuelgan de los datos de
  demo. El script hace rollback y no las borra: hay que retirarlas a mano o dejarlas.
"""


def generate(spec_path, out_dir):
    """Valida la especificación y escribe los scripts de los dos motores, la copia normalizada de la
    especificación y el README en out_dir. Devuelve el resumen."""
    spec = load_spec(spec_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    lote = spec["lote"]
    ficheros = []
    for motor in ("sqlserver", "oracle"):
        for solo, prefijo in ((False, "cargar"), (True, "limpiar")):
            p = out / f"{prefijo}-{lote}-{motor}.sql"
            p.write_text(render(spec, motor, solo_limpieza=solo), encoding="utf-8")
            ficheros.append(str(p))
    copia = {"lote": lote, "descripcion": spec["descripcion"], "esquema": spec["esquema"],
             "tablas": [{"nombre": t["nombre"], "clave": t["clave"], "identity": t["identity"],
                         "depende_de": t["depende_de"], "columnas": t["columnas"], "filas": t["filas"]}
                        for t in spec["tablas"]]}
    pj = out / f"{lote}.json"
    pj.write_text(json.dumps(copia, ensure_ascii=False, indent=2), encoding="utf-8")
    pr = out / "README.md"
    pr.write_text(_readme(spec), encoding="utf-8")
    ficheros += [str(pj), str(pr)]
    return {"success": True, "lote": lote, "out_dir": str(out), "ficheros": ficheros,
            "orden_insercion": [t["nombre"] for t in spec["tablas"]],
            "tablas": [{"nombre": t["nombre"], "filas": len(t["filas"])} for t in spec["tablas"]],
            "total_filas": sum(len(t["filas"]) for t in spec["tablas"]),
            "registro": REGISTRO}
