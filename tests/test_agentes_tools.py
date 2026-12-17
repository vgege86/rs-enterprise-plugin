"""
Cada agente declara en su cabecera (`tools:`) todas las tools rs-workspace que su texto le manda
usar.

POR QUE EXISTE. Un subagente solo puede llamar a las tools de su lista `tools:`. Si el cuerpo le
dice "llama a check_batch_config" y la cabecera no la declara, en ejecucion sale
"No such tool available" y el agente improvisa o se para. Asi fallaron rs-actualizador y
rs-instalador (check_batch_config), rs-editor-db-modeler (render_erd) y rs-validacion-bd
(search_model) hasta la 3.35.0.

Se cuentan como uso el nombre completo mcp__plugin_rs-enterprise-agent_rs-workspace__<tool> y la
forma corta `<tool>(` con un nombre que exista en el nucleo (scripts/rs_core.py).
"""
import importlib.util
import re
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_PREFIJO = "mcp__plugin_rs-enterprise-agent_rs-workspace__"

_spec = importlib.util.spec_from_file_location("rs_core_agentes", _RAIZ / "scripts" / "rs_core.py")
_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_core)
_TOOLS = set(_core.TOOLS)


def _agentes():
    for ruta in sorted((_RAIZ / "agents").glob("*.md")):
        partes = ruta.read_text(encoding="utf-8").split("---", 2)
        if len(partes) < 3:
            continue
        m = re.search(r"^tools:\s*(.*)$", partes[1], re.M)
        if m:
            yield ruta.name, {t.strip() for t in m.group(1).split(",")}, partes[2]


@pytest.mark.parametrize("nombre,declaradas,cuerpo", list(_agentes()), ids=lambda v: v if isinstance(v, str) and v.endswith(".md") else "")
def test_tools_usadas_estan_declaradas(nombre, declaradas, cuerpo):
    decl = {t[len(_PREFIJO):] for t in declaradas if t.startswith(_PREFIJO)}
    usadas = set(re.findall(re.escape(_PREFIJO) + r"([a-z_]+)", cuerpo))
    usadas |= {n for n in _TOOLS if re.search(r"(?<![\w/.-])`?" + n + r"\(", cuerpo)}
    faltan = sorted(usadas - decl)
    assert not faltan, f"{nombre} usa tools que no declara en `tools:`: {faltan}"


def test_las_tools_declaradas_existen():
    for nombre, declaradas, _ in _agentes():
        inexistentes = sorted(t[len(_PREFIJO):] for t in declaradas
                              if t.startswith(_PREFIJO) and t[len(_PREFIJO):] not in _TOOLS)
        assert not inexistentes, f"{nombre} declara tools que el nucleo no tiene: {inexistentes}"
