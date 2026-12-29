"""
Scripts de datos de demo (scripts/demo_sql.py, /rs-demos, 3.36.0).

La garantía que se fija aquí: la limpieza borra ÚNICAMENTE las filas que el lote insertó (las
apuntadas en RS_DEMO_REGISTRO) y nunca un dato preexistente.

  1. Estructura de los scripts de los dos motores: guarda antes de cualquier DELETE, todo DELETE de
     datos condicionado al registro del lote, nada de TRUNCATE/DROP/UPDATE, orden padres -> hijas al
     cargar y el inverso al limpiar, transacción completa.
  2. Validación de la especificación: lo que no se puede generar con seguridad se rechaza.
  3. Semántica, ejecutada de verdad en SQLite con las MISMAS funciones de limpieza y carga (un motor
     de prueba que solo cambia la sintaxis): N ejecuciones dejan los mismos datos de demo y los datos
     preexistentes intactos; una clave preexistente hace saltar la guarda.
"""
import importlib.util
import json
import re
import sqlite3
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("demo_sql_t", _RAIZ / "scripts" / "demo_sql.py")
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)


def _spec_base():
    return {
        "lote": "demo-cobros",
        "descripcion": "Demo de cobros",
        "esquema": {"sqlserver": "dbo", "oracle": ""},
        "tablas": [
            {"nombre": "RRECIBOS", "clave": ["REID"], "depende_de": ["RCLIENTES"],
             "columnas": {"REID": "numero", "CLID": "numero", "REIMPORTE": "numero", "REFECHA": "fecha"},
             "filas": [{"REID": 9100001, "CLID": 9000001, "REIMPORTE": "125.50", "REFECHA": "2026-11-03"},
                       {"REID": 9100002, "CLID": 9000002, "REIMPORTE": 80, "REFECHA": "2026-12-01"}]},
            {"nombre": "RCLIENTES", "clave": ["CLID"], "identity": True,
             "columnas": {"CLID": "numero", "CLNOMBRE": "texto", "CLALTA": "fechahora"},
             "filas": [{"CLID": 9000001, "CLNOMBRE": "Cliente Demo O'Brien", "CLALTA": "2026-01-15 10:00:00"},
                       {"CLID": 9000002, "CLNOMBRE": "Cliente Demo 2", "CLALTA": None}]},
        ],
    }


# ---------------------------------------------------------------------------------------------
# 1. Estructura
# ---------------------------------------------------------------------------------------------
@pytest.fixture(params=["sqlserver", "oracle"])
def motor(request):
    return request.param


def _sentencias_delete(sql):
    return [m.group(0) for m in re.finditer(r"DELETE FROM .*?;", sql, re.S)]


def test_todo_delete_de_datos_va_condicionado_al_registro_del_lote(motor):
    sql = d.render(d.load_spec(_spec_base()), motor)
    deletes = _sentencias_delete(sql)
    assert deletes
    for s in deletes:
        if "RS_DEMO_REGISTRO" in s.split("WHERE")[0]:
            # DELETE del propio registro: siempre acotado al lote y la tabla.
            assert re.search(r"WHERE LOTE = N?'demo-cobros' AND TABLA = N?'R\w+'", s), s
        else:
            assert re.search(r"IN\s*\(SELECT r\.CLAVE FROM \S*RS_DEMO_REGISTRO\S* r WHERE r\.LOTE = N?'demo-cobros' "
                             r"AND r\.TABLA = N?'R\w+'\)", s), s


@pytest.mark.parametrize("solo", [False, True])
def test_nunca_truncate_drop_ni_update(motor, solo):
    sql = d.render(d.load_spec(_spec_base()), motor, solo_limpieza=solo).upper()
    for prohibido in ("TRUNCATE", "DROP ", "UPDATE ", "CASCADE"):
        assert prohibido not in sql


def test_guarda_antes_de_la_limpieza_y_carga_despues(motor):
    sql = d.render(d.load_spec(_spec_base()), motor)
    guarda = sql.index("-- 1. GUARDA")
    limpieza = sql.index("-- 2. LIMPIEZA")
    carga = sql.index("-- 3. INSERTS")
    primer_delete = sql.index("DELETE FROM")
    assert guarda < primer_delete and limpieza < primer_delete < carga
    # Una guarda de claves por tabla, y la de tablas fuera de la especificación.
    marca = "THROW 50002" if motor == "sqlserver" else "RAISE_APPLICATION_ERROR(-20002"
    assert sql.count(marca) == 2
    assert ("THROW 50001" if motor == "sqlserver" else "RAISE_APPLICATION_ERROR(-20001") in sql


def test_orden_padres_hijas_al_cargar_e_inverso_al_limpiar(motor):
    sql = d.render(d.load_spec(_spec_base()), motor)
    limpieza = sql[sql.index("-- 2. LIMPIEZA"):sql.index("-- 3. INSERTS")]
    carga = sql[sql.index("-- 3. INSERTS"):]
    assert limpieza.index("RRECIBOS") < limpieza.index("RCLIENTES")
    assert carga.index("INSERT INTO " + ("[dbo].[RCLIENTES]" if motor == "sqlserver" else "RCLIENTES")) < \
        carga.index("INSERT INTO " + ("[dbo].[RRECIBOS]" if motor == "sqlserver" else "RRECIBOS"))


def test_transaccion_completa(motor):
    sql = d.render(d.load_spec(_spec_base()), motor)
    if motor == "sqlserver":
        assert "SET XACT_ABORT ON;" in sql
        assert sql.index("BEGIN TRAN;") < sql.index("-- 1. GUARDA") and sql.rstrip().endswith("GO")
        assert sql.index("COMMIT;") > sql.index("-- 3. INSERTS")
        # La tabla de control se crea en su propio lote, antes de la transacción.
        assert sql.index("CREATE TABLE") < sql.index("BEGIN TRAN;")
    else:
        assert "WHENEVER SQLERROR EXIT FAILURE ROLLBACK" in sql
        assert "SET DEFINE OFF" in sql
        assert sql.index("EXECUTE IMMEDIATE 'CREATE TABLE") < sql.index("-- 1. GUARDA")
        assert sql.index("COMMIT;") > sql.index("-- 3. INSERTS")


def test_script_de_limpieza_no_inserta_datos(motor):
    sql = d.render(d.load_spec(_spec_base()), motor, solo_limpieza=True)
    assert "-- 3. INSERTS" not in sql
    assert not re.search(r"INSERT INTO \S*R(CLIENTES|RECIBOS)", sql)
    assert "-20002" not in sql and "50002" not in sql   # solo la guarda de tablas fuera de la especificación


def test_literales_por_motor():
    spec = d.load_spec(_spec_base())
    ss = d.render(spec, "sqlserver")
    ora = d.render(spec, "oracle")
    assert "N'Cliente Demo O''Brien'" in ss and "'Cliente Demo O''Brien'" in ora
    assert "CONVERT(DATE, '2026-11-03', 23)" in ss and "TO_DATE('2026-11-03', 'YYYY-MM-DD')" in ora
    assert "CONVERT(DATETIME, '2026-01-15T10:00:00', 126)" in ss
    assert "TO_DATE('2026-01-15 10:00:00', 'YYYY-MM-DD HH24:MI:SS')" in ora
    assert "125.50" in ss and "125.50" in ora
    assert "SET IDENTITY_INSERT [dbo].[RCLIENTES] ON;" in ss and "IDENTITY_INSERT" not in ora


def test_clave_compuesta_y_texto():
    spec = d.load_spec({"lote": "x1", "tablas": [{
        "nombre": "RREL", "clave": ["A", "B"], "columnas": {"A": "numero", "B": "texto"},
        "filas": [{"A": 1, "B": "X1"}]}]})
    ss = d.render(spec, "sqlserver")
    ora = d.render(spec, "oracle")
    assert "CONVERT(NVARCHAR(400), CONVERT(BIGINT, [RREL].[A])) + N'|' + RTRIM(CONVERT(NVARCHAR(400), [RREL].[B]))" in ss
    assert "TO_CHAR(RREL.A) || '|' || RTRIM(RREL.B)" in ora
    assert "N'1|X1' AS CLAVE" in ss


# ---------------------------------------------------------------------------------------------
# 2. Validación
# ---------------------------------------------------------------------------------------------
def _mod(**cambios):
    s = _spec_base()
    t = s["tablas"][1]
    for k, v in cambios.items():
        if k == "lote":
            s["lote"] = v
        else:
            t[k] = v
    return s


@pytest.mark.parametrize("spec,motivo", [
    (_mod(lote="demo cobros"), "lote"),
    (_mod(lote=""), "lote"),
    (_mod(nombre="RS_DEMO_REGISTRO"), "tabla de control"),
    (_mod(clave=["CLALTA"]), "numero \\(entero\\) o texto"),
    (_mod(clave=["NOEXISTE"]), "no está en columnas"),
    (_mod(filas=[{"CLID": 1}, {"CLID": 1}]), "clave repetida"),
    (_mod(filas=[{"CLID": 1, "OTRA": 2}]), "no declarada"),
    (_mod(filas=[{"CLNOMBRE": "sin clave"}]), "falta la clave"),
    (_mod(filas=[{"CLID": 1.5}]), "entero"),
    (_mod(filas=[{"CLID": 1, "CLALTA": "15/01/2026"}]), "formato"),
    (_mod(depende_de=["RRECIBOS"]), "circular"),
    (_mod(depende_de=["RPROVINCIAS"]), "preexistentes"),
    (_mod(columnas={"CLID": "numero", "X": "varchar"}), "tipo"),
])
def test_especificaciones_invalidas(spec, motivo):
    with pytest.raises(d.SpecError, match=motivo):
        d.load_spec(spec)


def test_clave_texto_con_separador_o_espacios():
    base = {"lote": "x", "tablas": [{"nombre": "T", "clave": ["C"], "columnas": {"C": "texto"}, "filas": []}]}
    for malo in ("A|B", " A", "A ", ""):
        base["tablas"][0]["filas"] = [{"C": malo}]
        with pytest.raises(d.SpecError):
            d.load_spec(base)


def test_orden_de_insercion_por_dependencias():
    assert [t["nombre"] for t in d.load_spec(_spec_base())["tablas"]] == ["RCLIENTES", "RRECIBOS"]


# ---------------------------------------------------------------------------------------------
# 3. Semántica en SQLite (mismas funciones de limpieza y carga, sintaxis de SQLite)
# ---------------------------------------------------------------------------------------------
class _MotorSqlite(d._Motor):
    def __init__(self):
        super().__init__("sqlite", "")
        self.ss = False

    def ident(self, n):
        return f'"{n}"'

    def literal(self, v, tipo):
        if v is None:
            return "NULL"
        return v if tipo == "numero" else "'" + str(v).replace("'", "''") + "'"

    def clave_expr(self, alias, t):
        partes = [f"CAST(CAST({alias}.{self.ident(c)} AS INTEGER) AS TEXT)" if t["columnas"][c] == "numero"
                  else f"RTRIM({alias}.{self.ident(c)})" for c in t["clave"]]
        return " || '|' || ".join(partes)

    def claves_select(self, t):
        lineas = []
        for f in t["filas"]:
            cols = ", ".join(f"{self.literal(f[c], t['columnas'][c])} AS {self.ident(c)}" for c in t["clave"])
            lineas.append(f"SELECT {cols}, {self.texto(d.clave_texto(f, t['clave']))} AS CLAVE")
        return " UNION ALL ".join(lineas)


def _bd():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE RCLIENTES (CLID INTEGER PRIMARY KEY, CLNOMBRE TEXT, CLALTA TEXT);
        CREATE TABLE RRECIBOS (REID INTEGER PRIMARY KEY, CLID INTEGER REFERENCES RCLIENTES(CLID),
                               REIMPORTE NUMERIC, REFECHA TEXT);
        CREATE TABLE RS_DEMO_REGISTRO (LOTE TEXT, TABLA TEXT, CLAVE TEXT, FECHA_ALTA TEXT,
                                       PRIMARY KEY (LOTE, TABLA, CLAVE));
        INSERT INTO RCLIENTES VALUES (1, 'Cliente real', '2020-01-01');
        INSERT INTO RRECIBOS VALUES (1, 1, 10, '2020-02-01');
    """)
    con.execute("PRAGMA foreign_keys = ON")
    return con


def _guarda_falla(con, spec, m):
    """Equivalente de la guarda de claves: filas con clave de la demo no registradas para el lote."""
    for t in spec["tablas"]:
        on = " AND ".join(f"t.{m.ident(c)} = k.{m.ident(c)}" for c in t["clave"])
        n = con.execute(f"SELECT COUNT(*) FROM ({m.claves_select(t)}) k JOIN {m.tabla(t['nombre'])} t ON {on} "
                        f"WHERE NOT EXISTS (SELECT 1 FROM RS_DEMO_REGISTRO r WHERE r.LOTE = '{spec['lote']}' "
                        f"AND r.TABLA = '{t['nombre']}' AND r.CLAVE = k.CLAVE)").fetchone()[0]
        if n:
            return t["nombre"]
    return None


def _ejecutar(con, spec, solo_limpieza=False):
    m = _MotorSqlite()
    if _guarda_falla(con, spec, m):
        raise RuntimeError("guarda")
    sql = "\n".join(d._limpieza(spec, m) + ([] if solo_limpieza else d._inserts(spec, m)))
    sql = sql.replace("INSERT INTO \"RS_DEMO_REGISTRO\"", "INSERT INTO RS_DEMO_REGISTRO")
    con.executescript("BEGIN;\n" + sql + "\nCOMMIT;")


def _estado(con):
    return (con.execute("SELECT * FROM RCLIENTES ORDER BY CLID").fetchall(),
            con.execute("SELECT * FROM RRECIBOS ORDER BY REID").fetchall(),
            con.execute("SELECT LOTE, TABLA, CLAVE FROM RS_DEMO_REGISTRO ORDER BY 1, 2, 3").fetchall())


def test_n_ejecuciones_mismo_resultado_y_datos_reales_intactos():
    con = _bd()
    spec = d.load_spec(_spec_base())
    _ejecutar(con, spec)
    primera = _estado(con)
    for _ in range(3):
        _ejecutar(con, spec)
    assert _estado(con) == primera
    clientes, recibos, registro = primera
    assert (1, "Cliente real", "2020-01-01") in clientes and (1, 1, 10, "2020-02-01") in recibos
    assert len(clientes) == 3 and len(recibos) == 3 and len(registro) == 4


def test_la_limpieza_retira_la_demo_y_solo_la_demo():
    con = _bd()
    spec = d.load_spec(_spec_base())
    _ejecutar(con, spec)
    _ejecutar(con, spec, solo_limpieza=True)
    clientes, recibos, registro = _estado(con)
    assert clientes == [(1, "Cliente real", "2020-01-01")]
    assert recibos == [(1, 1, 10, "2020-02-01")]
    assert registro == []


def test_clave_preexistente_hace_saltar_la_guarda_sin_tocar_nada():
    con = _bd()
    con.execute("INSERT INTO RCLIENTES VALUES (9000002, 'Dato real con la misma clave', NULL)")
    antes = _estado(con)
    with pytest.raises(RuntimeError, match="guarda"):
        _ejecutar(con, d.load_spec(_spec_base()))
    assert _estado(con) == antes


def test_una_version_nueva_del_lote_retira_las_filas_de_la_anterior():
    con = _bd()
    _ejecutar(con, d.load_spec(_spec_base()))
    nueva = _spec_base()
    nueva["tablas"][0]["filas"] = nueva["tablas"][0]["filas"][:1]                 # un recibo menos
    nueva["tablas"][1]["filas"].append({"CLID": 9000003, "CLNOMBRE": "Cliente Demo 3", "CLALTA": None})
    _ejecutar(con, d.load_spec(nueva))
    clientes, recibos, _ = _estado(con)
    assert [c[0] for c in clientes] == [1, 9000001, 9000002, 9000003]
    assert [r[0] for r in recibos] == [1, 9100001]


def test_filas_creadas_durante_la_demo_bloquean_la_limpieza_y_no_se_borran():
    con = _bd()
    spec = d.load_spec(_spec_base())
    _ejecutar(con, spec)
    con.execute("INSERT INTO RRECIBOS VALUES (5, 9000001, 1, '2026-12-24')")   # lo creó un usuario en la demo
    con.commit()
    with pytest.raises(sqlite3.IntegrityError):
        _ejecutar(con, spec)
    con.rollback()
    assert (5, 9000001, 1, "2026-12-24") in _estado(con)[1]


# ---------------------------------------------------------------------------------------------
# Ficheros
# ---------------------------------------------------------------------------------------------
def test_generate_escribe_los_seis_ficheros(tmp_path):
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(_spec_base()), encoding="utf-8")
    r = d.generate(p, tmp_path / "out")
    nombres = sorted(Path(f).name for f in r["ficheros"])
    assert nombres == sorted(["cargar-demo-cobros-sqlserver.sql", "cargar-demo-cobros-oracle.sql",
                              "limpiar-demo-cobros-sqlserver.sql", "limpiar-demo-cobros-oracle.sql",
                              "demo-cobros.json", "README.md"])
    assert r["total_filas"] == 4 and r["orden_insercion"] == ["RCLIENTES", "RRECIBOS"]
    # La copia normalizada vuelve a ser una especificación válida.
    assert d.load_spec(tmp_path / "out" / "demo-cobros.json")["lote"] == "demo-cobros"


def test_tool_generate_demo_sql_y_error_de_especificacion(tmp_path, monkeypatch):
    spec_core = importlib.util.spec_from_file_location("rs_core_demo", _RAIZ / "scripts" / "rs_core.py")
    core = importlib.util.module_from_spec(spec_core)
    spec_core.loader.exec_module(core)
    ws = tmp_path / "Proyecto" / "trunk"
    ws.mkdir(parents=True)
    monkeypatch.setenv("RS_AIS_ROOT", str(tmp_path / "ais"))
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(_spec_base()), encoding="utf-8")
    r = json.loads(core.generate_demo_sql(str(ws), str(p)))
    assert r["success"] and Path(r["out_dir"]) == tmp_path / "ais" / "proyecto" / "scripts" / "demos" / "demo-cobros"
    malo = _spec_base()
    malo["lote"] = "con espacios"
    p.write_text(json.dumps(malo), encoding="utf-8")
    r = json.loads(core.generate_demo_sql(str(ws), str(p)))
    assert r["success"] is False and "lote" in r["error"]
