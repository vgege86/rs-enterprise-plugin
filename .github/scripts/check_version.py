#!/usr/bin/env python
"""Verifica invariantes de publicación del marketplace (referencia: docs/plugin-architecture.md §10):

1. La versión de .claude-plugin/plugin.json y la de su entrada en .claude-plugin/marketplace.json
   (la de source "./") coinciden.
2. CHANGELOG.md tiene una entrada '## <version>' para esa versión.
3. Cada plugin de plugins/<x>/ con .claude-plugin/plugin.json tiene su entrada en el catálogo,
   con source "./plugins/<x>" y la MISMA versión. Y no hay entradas que apunten a carpetas sin
   plugin.

El punto 3 existe porque en la 3.22.0 una fusión resolvió un conflicto en marketplace.json
quedándose con la versión de una rama que no tenía la entrada de rs-validador: el plugin siguió en
el repo, pero dejó de poder instalarse y actualizarse durante meses, y nada lo detectó.

Sale con código != 0 si algo falla, listando todos los problemas. Ejecutable en local:
    python .github/scripts/check_version.py
"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(path: pathlib.Path) -> dict:
    # utf-8-sig: los JSON del plugin pueden llevar BOM (los escriben hooks PowerShell).
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _normalizar_source(source: str) -> str:
    """'./plugins/x/' y 'plugins/x' son el mismo origen."""
    s = str(source or "").replace("\\", "/").strip()
    if s.startswith("./"):
        s = s[2:]
    return s.strip("/") or "."


def comprobar(root: pathlib.Path) -> tuple[list[str], str]:
    """(errores, versión del plugin raíz) de un repo de marketplace."""
    errores = []

    plugin = _load(root / ".claude-plugin" / "plugin.json")
    market = _load(root / ".claude-plugin" / "marketplace.json")
    entradas = [e for e in (market.get("plugins") or []) if isinstance(e, dict)]
    por_source = {_normalizar_source(e.get("source")): e for e in entradas}

    # --- 1 y 2: plugin raíz ---
    pv = str(plugin.get("version", ""))
    raiz = por_source.get(".")
    mv = str((raiz or {}).get("version", ""))
    if not pv:
        errores.append("plugin.json no declara 'version'")
    if raiz is None:
        errores.append("marketplace.json no tiene la entrada del plugin raíz (source \"./\")")
    elif not mv:
        errores.append("marketplace.json no declara la versión del plugin raíz")
    if pv and mv and pv != mv:
        errores.append(f"versiones divergentes: plugin.json={pv} vs marketplace.json={mv}")

    if pv:
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        # Cabecera de entrada: '## <version>' (permite sufijo como ' — fecha').
        if not re.search(rf"^##\s+{re.escape(pv)}\b", changelog, re.MULTILINE):
            errores.append(f"CHANGELOG.md sin entrada '## {pv}'")

    # --- 3: plugins de plugins/<x>/ ---
    carpeta = root / "plugins"
    en_disco = {}
    if carpeta.is_dir():
        for manifiesto in sorted(carpeta.glob("*/.claude-plugin/plugin.json")):
            en_disco[f"plugins/{manifiesto.parent.parent.name}"] = _load(manifiesto)

    for source, manifiesto in en_disco.items():
        nombre = manifiesto.get("name") or source
        entrada = por_source.get(source)
        if entrada is None:
            errores.append(f"'{nombre}' está en {source}/ pero no en marketplace.json: no se puede instalar")
            continue
        v_disco = str(manifiesto.get("version", ""))
        v_cat = str(entrada.get("version", ""))
        if v_disco != v_cat:
            errores.append(f"'{nombre}': versión divergente {source}/.claude-plugin/plugin.json={v_disco} "
                           f"vs marketplace.json={v_cat}")

    for source, entrada in por_source.items():
        if source != "." and source not in en_disco:
            errores.append(f"marketplace.json declara '{entrada.get('name')}' en {source} y ahí no hay plugin")

    return errores, pv


def main() -> int:
    errores, pv = comprobar(ROOT)
    if errores:
        for e in errores:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(f"OK: version {pv} consistente (plugin.json == marketplace.json) y con entrada en CHANGELOG.md; "
          f"todos los plugins de plugins/ publicados con su versión")
    return 0


if __name__ == "__main__":
    sys.exit(main())
