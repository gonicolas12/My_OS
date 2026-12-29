"""Tests du bouton « modèle et effort » du mode cloud (Qt hors écran)."""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
# pylint: disable=wrong-import-position
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtTest = pytest.importorskip("PySide6.QtTest")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from core.i18n import use_language
from models.cloud_models import CLOUD_MODELS, EFFORT_LEVELS
from ui.model_menu import CloudModelButton


@pytest.fixture
def button(app: object) -> CloudModelButton:
    widget = CloudModelButton()
    widget.set_choice("claude-sonnet-5-6", "medium")
    yield widget
    widget.deleteLater()


def _choices(button: CloudModelButton) -> list[tuple[str, object]]:
    seen: list[tuple[str, object]] = []
    button.choice_changed.connect(lambda model, effort: seen.append((model, effort)))
    return seen


def _checked(actions: dict) -> list[str]:
    return [key for key, action in actions.items() if action.isChecked()]


def test_montre_le_choix_et_propose_tout(button: CloudModelButton) -> None:
    assert button.text().startswith("Sonnet 5.6 · Moyen")
    assert list(button.model_actions) == [model.id for model in CLOUD_MODELS]
    assert tuple(button.effort_actions) == EFFORT_LEVELS
    assert _checked(button.model_actions) == ["claude-sonnet-5-6"]
    assert _checked(button.effort_actions) == ["medium"]
    # Dans le menu : le titre, les modèles, un trait, le titre, les efforts.
    texts = [action.text() for action in button.menu().actions()]
    assert texts[0] == "Modèle" and texts[1] == "Haiku 5.5\tprix ÷ 20"
    assert texts[6:9] == ["Effort de réflexion", "Faible", "Moyen\tconseillé"]


def test_changer_de_modele_garde_l_effort(button: CloudModelButton) -> None:
    button.set_choice("claude-sonnet-5-6", "low")
    seen = _choices(button)
    button.model_actions["claude-opus-5-6"].trigger()
    assert seen == [("claude-opus-5-6", "low")]


def test_changer_d_effort_garde_le_modele(button: CloudModelButton) -> None:
    seen = _choices(button)
    button.effort_actions["xhigh"].trigger()
    button.effort_actions["medium"].trigger()  # déjà en place : rien à signaler
    assert seen == [("claude-sonnet-5-6", "xhigh")]


def test_choix_applique_pendant_le_clic(button: CloudModelButton) -> None:
    # Le popup rappelle set_choice pendant le signal : le menu ne doit pas être détruit.
    button.choice_changed.connect(button.set_choice)
    for model in ("claude-opus-5-6", "claude-fable-5-2", "claude-haiku-5-5"):
        button.model_actions[model].trigger()
        assert _checked(button.model_actions) == [model]
    button.effort_actions["max"].trigger()
    assert button.text().startswith("Haiku 5.5 · Maximal")


def test_effort_conseille_suit_le_modele(button: CloudModelButton) -> None:
    button.set_choice("claude-fable-5-2", "medium")
    assert button.effort_actions["high"].text() == "Élevé\tconseillé"
    assert button.effort_actions["medium"].text() == "Moyen"


def test_modele_de_la_configuration_reste_au_menu(button: CloudModelButton) -> None:
    button.set_choice("claude-sonnet-5-5", None)
    assert button.text().startswith("Sonnet 5.5  ")  # effort laissé à l'API
    assert _checked(button.effort_actions) == []
    seen = _choices(button)
    button.choice_changed.connect(button.set_choice)
    button.model_actions["claude-fable-5-2"].trigger()
    assert seen == [("claude-fable-5-2", "high")]  # pas d'effort choisi : le conseillé
    assert button.model_actions["claude-sonnet-5-5"].text() == (
        "Sonnet 5.5\tconfiguration"
    )


def test_en_anglais(button: CloudModelButton) -> None:
    with use_language("en"):
        button.retranslate()
    assert button.text().startswith("Sonnet 5.6 · Medium")
    assert button.model_actions["claude-opus-5-6"].text() == "Opus 5.6\tprice × 2"
    assert button.effort_actions["medium"].text() == "Medium\trecommended"
    assert "Thinking effort" in [a.text() for a in button.menu().actions()]


def test_au_clavier(button: CloudModelButton) -> None:
    # Tab atteint le bouton ; Espace ouvre le menu ; flèches et Entrée choisissent.
    assert button.focusPolicy() & QtCore.Qt.FocusPolicy.TabFocus
    seen = _choices(button)
    button.show()
    button.setFocus()
    key = QtCore.Qt.Key

    def choose() -> None:
        menu = button.menu()
        menu.setActiveAction(button.model_actions["claude-sonnet-5-6"])
        QtTest.QTest.keyClick(menu, key.Key_Down)
        QtTest.QTest.keyClick(menu, key.Key_Return)

    # Selon la version de Qt, l'ouverture du menu rend la main tout de suite ou attend
    # sa fermeture : le choix se fait dans la boucle d'événements, dans les deux cas.
    QtCore.QTimer.singleShot(50, choose)
    QtCore.QTimer.singleShot(3000, button.menu().close)  # jamais bloqué
    QtTest.QTest.keyClick(button, key.Key_Space)
    for _ in range(100):
        if seen:
            break
        QtTest.QTest.qWait(20)
    assert seen == [("claude-opus-5-6", "medium")]
