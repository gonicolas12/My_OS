"""Tests du chargement de configuration et de la fusion config.yaml + local."""

# pylint: disable=missing-function-docstring
from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from core import config as config_module
from core.config import (
    DEFAULT_HOTKEY,
    _deep_merge,
    default_audit_db_path,
    load_config,
    save_cloud_choice,
    user_config_path,
)


def test_deep_merge_surcharge_les_cles_simples() -> None:
    base = {"a": 1, "b": 2}
    assert _deep_merge(base, {"b": 3}) == {"a": 1, "b": 3}


def test_deep_merge_fusionne_les_sous_dicts() -> None:
    base = {"model": {"backend": "stub", "name": "x"}}
    override = {"model": {"backend": "ollama"}}
    # backend surchargé, name conservé.
    assert _deep_merge(base, override) == {"model": {"backend": "ollama", "name": "x"}}


def test_deep_merge_ne_mute_pas_la_base() -> None:
    base = {"model": {"backend": "stub"}}
    _deep_merge(base, {"model": {"backend": "ollama"}})
    assert base == {"model": {"backend": "stub"}}


def test_load_config_defauts_si_fichier_absent(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "absent.yaml")
    assert cfg.hotkey == DEFAULT_HOTKEY
    assert cfg.model.backend == "stub"
    assert cfg.ui.theme == "dark"


def test_taille_du_popup_au_premier_lancement(tmp_path: Path) -> None:
    # En 720×540, l'accueil masquait son logo : la taille de départ est celle des
    # visuels du README, et le config.yaml versionné dit la même chose.
    defaults = load_config(tmp_path / "absent.yaml").ui
    assert (defaults.width, defaults.height) == (960, 680)
    shipped = load_config(Path(__file__).resolve().parents[2] / "config.yaml").ui
    assert (shipped.width, shipped.height) == (defaults.width, defaults.height)


def test_load_config_lit_un_fichier_explicite(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "hotkey: '<ctrl>+<alt>+m'\nmodel:\n  backend: ollama\n  name: qwen3.5:2b\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.hotkey == "<ctrl>+<alt>+m"
    assert cfg.model.backend == "ollama"
    assert cfg.model.name == "qwen3.5:2b"


def test_load_config_fenetre_de_contexte(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("model:\n  backend: ollama\n  num_ctx: 8192\n", encoding="utf-8")
    assert load_config(path).model.num_ctx == 8192
    assert load_config(tmp_path / "absent.yaml").model.num_ctx == 16384


def test_load_config_duree_de_chargement_du_modele(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("model:\n  keep_alive: 30m\n", encoding="utf-8")
    assert load_config(path).model.keep_alive == "30m"
    path.write_text("model:\n  keep_alive: -1\n", encoding="utf-8")
    assert load_config(path).model.keep_alive == -1
    assert load_config(tmp_path / "absent.yaml").model.keep_alive == "1h"


def test_load_config_ignore_les_cles_inconnues(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("model:\n  backend: ollama\n  inconnu: 42\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg.model.backend == "ollama"


def test_load_config_controle_de_l_ordinateur(tmp_path: Path) -> None:
    defaults = load_config(tmp_path / "absent.yaml").computer
    assert (defaults.enabled, defaults.vision, defaults.ocr) == (True, "auto", "auto")
    path = tmp_path / "config.yaml"
    # YAML lit « on » / « off » comme des booléens : ramenés aux mots attendus.
    path.write_text(
        "computer:\n  enabled: false\n  vision: on\n  ocr: off\n  inconnu: 1\n",
        encoding="utf-8",
    )
    computer = load_config(path).computer
    assert (computer.enabled, computer.vision, computer.ocr) == (False, "on", "off")


def test_load_config_langue(tmp_path: Path) -> None:
    assert load_config(tmp_path / "absent.yaml").language == "auto"
    path = tmp_path / "config.yaml"
    for value, expected in (
        ("en", "en"),
        ("FR", "fr"),
        ("fr_CA.UTF-8", "fr"),
        ("auto", "auto"),
        ("de", "auto"),  # langue non prise en charge : celle du système
    ):
        path.write_text(f"language: {value}\n", encoding="utf-8")
        assert load_config(path).language == expected, value


def test_socket_path_jamais_pris_du_fichier(tmp_path: Path) -> None:
    # Même si le fichier tente d'imposer un socket_path, il est recalculé.
    path = tmp_path / "config.yaml"
    path.write_text("socket_path: /tmp/pirate.sock\n", encoding="utf-8")
    cfg = load_config(path)
    assert "pirate" not in str(cfg.socket_path)


def test_audit_db_dans_xdg_data_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert default_audit_db_path() == tmp_path / "data" / "my_os" / "audit.db"


def test_audit_db_hors_du_dossier_du_code(monkeypatch) -> None:
    # Installé (ex. /opt/my_os), le dossier du code n'est pas inscriptible par
    # l'utilisateur du daemon : l'audit ne doit jamais y être écrit.
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    project_root = Path(config_module.__file__).resolve().parent.parent
    path = default_audit_db_path()
    assert path == Path.home() / ".local" / "share" / "my_os" / "audit.db"
    assert project_root not in path.parents


# ---------- modèle et effort choisis dans le popup ----------


@pytest.fixture
def fichiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``config.yaml`` et ``config.local.yaml`` propres au test ; rend le second."""
    base, local = tmp_path / "config.yaml", tmp_path / "config.local.yaml"
    base.write_text("model:\n  cloud_model: claude-sonnet-5-6\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "_DEFAULT_CONFIG_PATH", base)
    monkeypatch.setattr(config_module, "_LOCAL_CONFIG_PATH", local)
    return local


def test_fichier_du_popup_a_cote_de_popup_conf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert user_config_path() == tmp_path / "xdg" / "my_os" / "config.yaml"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert user_config_path() == tmp_path / ".config" / "my_os" / "config.yaml"


def test_choix_enregistre_puis_relu(fichiers: Path) -> None:
    assert load_config().model.cloud_effort is None
    fichiers.write_text(
        "model:\n  backend: ollama\n  cloud_model: claude-sonnet-5-5\n",
        encoding="utf-8",
    )
    path = save_cloud_choice("claude-opus-5-6", "high")

    assert path == user_config_path()
    model = load_config().model
    # Le choix du popup l'emporte ; le reste de config.local.yaml est gardé.
    assert (model.cloud_model, model.cloud_effort) == ("claude-opus-5-6", "high")
    assert model.backend == "ollama"
    # Aucun fichier temporaire ne reste, et les fichiers du dépôt ne bougent pas.
    assert [entry.name for entry in path.parent.iterdir()] == ["config.yaml"]
    assert "claude-sonnet-5-5" in fichiers.read_text(encoding="utf-8")


def test_choix_sans_effort_efface_l_ancien(fichiers: Path) -> None:
    save_cloud_choice("claude-opus-5-6", "high")
    path = save_cloud_choice("claude-sonnet-5-5", None)
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "model": {"cloud_model": "claude-sonnet-5-5"}
    }


def test_autres_cles_du_fichier_gardees_mais_pas_lues(fichiers: Path) -> None:
    # Fichier du HOME : il ne doit pas pouvoir, par exemple, détourner le modèle local.
    path = user_config_path()
    path.parent.mkdir(parents=True)
    path.write_text(
        "hotkey: <f1>\nmodel:\n  host: http://ailleurs:1\n  cloud_effort: low\n",
        encoding="utf-8",
    )
    config = load_config()
    assert config.model.cloud_effort == "low"
    assert config.model.host is None
    assert config.hotkey == DEFAULT_HOTKEY

    save_cloud_choice("claude-opus-5-6", "max")
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert written["hotkey"] == "<f1>"
    assert written["model"]["host"] == "http://ailleurs:1"
    assert written["model"]["cloud_effort"] == "max"


@pytest.mark.parametrize(
    "content",
    ["model: [", "- a\n- b\n", "model: texte\n", "model:\n  cloud_model: 12\n", ""],
)
def test_fichier_du_popup_inutilisable_ignore(fichiers: Path, content: str) -> None:
    path = user_config_path()
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert load_config().model.cloud_model == "claude-sonnet-5-6"


def test_fichier_illisible_jamais_ecrase(fichiers: Path) -> None:
    path = user_config_path()
    path.parent.mkdir(parents=True)
    path.write_text("model: [", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        save_cloud_choice("claude-opus-5-6", "high")
    assert path.read_text(encoding="utf-8") == "model: ["


def test_ecriture_en_echec_garde_l_ancien_choix(
    fichiers: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = save_cloud_choice("claude-opus-5-6", "high")

    def refuse(_source: object, _target: object) -> None:
        raise OSError("disque plein")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        with pytest.raises(OSError, match="disque plein"):
            save_cloud_choice("claude-haiku-5-5", "low")
    assert load_config().model.cloud_model == "claude-opus-5-6"
    assert [entry.name for entry in path.parent.iterdir()] == ["config.yaml"]


@pytest.mark.skipif(os.name != "posix", reason="liens symboliques")
def test_fichier_range_derriere_un_lien(fichiers: Path, tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "my_os.yaml"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    path = user_config_path()
    path.parent.mkdir(parents=True)
    path.symlink_to(real)
    save_cloud_choice("claude-opus-5-6", "high")
    assert path.is_symlink()
    assert "claude-opus-5-6" in real.read_text(encoding="utf-8")
