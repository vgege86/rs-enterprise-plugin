"""
Invariantes de publicación del marketplace (.github/scripts/check_version.py).

POR QUE EXISTE. En la 3.22.0 una fusión resolvió un conflicto en marketplace.json quedándose con
la versión de una rama que no tenía la entrada de rs-validador. El plugin siguió en el repo, pero
dejó de poder instalarse y actualizarse, y la CI no lo vio: solo comprobaba el plugin raíz. Aquí
se fija que la comprobación detecta un plugin de plugins/ que falta en el catálogo, una versión
divergente y una entrada que apunta a una carpeta sin plugin.
"""
import importlib.util
import json
from pathlib import Path

_RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_version", _RAIZ / ".github" / "scripts" / "check_version.py")
cv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cv)


def _repo(tmp_path, entradas, plugins_disco=None, version="1.2.3"):
    """Repo mínimo: plugin raíz en `version`, catálogo con `entradas` y plugins en plugins/<x>/."""
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "raiz", "version": version}), encoding="utf-8")
    (tmp_path / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"plugins": entradas}), encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(f"# Changelog\n\n## {version} — hoy\n", encoding="utf-8")
    for nombre, v in (plugins_disco or {}).items():
        d = tmp_path / "plugins" / nombre / ".claude-plugin"
        d.mkdir(parents=True)
        (d / "plugin.json").write_text(json.dumps({"name": nombre, "version": v}), encoding="utf-8")
    return tmp_path


RAIZ = {"name": "raiz", "source": "./", "version": "1.2.3"}


def test_repo_coherente_no_da_errores(tmp_path):
    repo = _repo(tmp_path, [RAIZ, {"name": "val", "source": "./plugins/val", "version": "1.1.0"}], {"val": "1.1.0"})
    errores, version = cv.comprobar(repo)
    assert errores == [] and version == "1.2.3"


def test_plugin_de_plugins_ausente_del_catalogo_es_error(tmp_path):
    # El caso real de la 3.22.0: la carpeta sigue, la entrada no.
    repo = _repo(tmp_path, [RAIZ], {"val": "1.1.0"})
    errores, _ = cv.comprobar(repo)
    assert any("'val'" in e and "no en marketplace.json" in e for e in errores)


def test_version_divergente_de_un_plugin_es_error(tmp_path):
    repo = _repo(tmp_path, [RAIZ, {"name": "val", "source": "plugins/val/", "version": "1.0.0"}], {"val": "1.1.0"})
    errores, _ = cv.comprobar(repo)
    assert any("versión divergente" in e for e in errores)


def test_entrada_sin_plugin_en_disco_es_error(tmp_path):
    repo = _repo(tmp_path, [RAIZ, {"name": "fantasma", "source": "./plugins/fantasma", "version": "1.0.0"}])
    errores, _ = cv.comprobar(repo)
    assert any("fantasma" in e and "no hay plugin" in e for e in errores)


def test_sin_entrada_raiz_ni_changelog_son_errores(tmp_path):
    repo = _repo(tmp_path, [{"name": "val", "source": "./plugins/val", "version": "1.1.0"}], {"val": "1.1.0"})
    (repo / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    errores, _ = cv.comprobar(repo)
    assert any("plugin raíz" in e for e in errores)
    assert any("CHANGELOG" in e for e in errores)


def test_el_repo_real_publica_todos_sus_plugins():
    errores, _ = cv.comprobar(_RAIZ)
    assert not [e for e in errores if "CHANGELOG" not in e]
