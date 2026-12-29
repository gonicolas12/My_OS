"""Clavier retenu pendant une confirmation sans focus (``ui/key_shield.py``).

La confirmation laisse le focus à l'application pilotée : sans bouclier, l'Entrée d'un
utilisateur qui veut refuser validerait le formulaire en question. On verrouille ici ce
qui est retenu, ce que fait chaque touche, et l'échec sûr (la fenêtre prend le focus).
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
# pylint: disable=wrong-import-position  # import après importorskip (Qt optionnel)
from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtGui = pytest.importorskip("PySide6.QtGui")
pytest.importorskip("Xlib")

from Xlib import XK, X, error

from ui.key_shield import KeyShield

APPLICATION, DIALOG = 0x1400003, 0x1C00007
SHIFT, ESCAPE, TAB, LETTER, RETURN, SPACE, KP_ENTER = 50, 9, 23, 38, 36, 65, 104
_SYMS = {
    "Return": RETURN,
    "KP_Enter": KP_ENTER,
    "space": SPACE,
    "Escape": ESCAPE,
    "Tab": TAB,
}


class FakeDisplay:
    """Serveur X réduit aux prises de touches. ``taken`` : combinaisons d'un autre."""

    def __init__(self, taken: set[tuple[int, int]] | None = None) -> None:
        self.taken = taken or set()
        self.grabs: set[tuple[int, int]] = set()
        self.events: list[object] = []
        self.held: set[int] = set()
        self.journal: list[str] = []
        self.focus: object = SimpleNamespace(id=APPLICATION)
        self.display = SimpleNamespace(
            info=SimpleNamespace(min_keycode=8, max_keycode=110)
        )
        self._sockets = socket.socketpair()

    def screen(self) -> object:
        return SimpleNamespace(root=self)

    def fileno(self) -> int:
        return self._sockets[0].fileno()

    def keysym_to_keycodes(self, keysym: int) -> list[tuple[int, int]]:
        codes = {XK.string_to_keysym(name): code for name, code in _SYMS.items()}
        return [(codes[keysym], 0)] if keysym in codes else []

    def get_modifier_mapping(self) -> list[list[int]]:
        return [[SHIFT, 0]] + [[0, 0]] * 7

    def grab_key(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        key: int,
        modifiers: int,
        owner_events: bool,
        pointer_mode: int,
        keyboard_mode: int,
        onerror: object,
    ) -> None:
        assert keyboard_mode == X.GrabModeAsync and not owner_events
        conflict = (
            any(code == key for code, _mask in self.taken)
            if modifiers == X.AnyModifier
            else (key, modifiers) in self.taken
        )
        if conflict:
            onerror(error.BadAccess.__new__(error.BadAccess), None)
        else:
            self.grabs.add((key, modifiers))

    def ungrab_key(self, key: int, modifiers: int) -> None:
        assert (key, modifiers) == (X.AnyKey, X.AnyModifier)
        self.grabs.clear()
        self.journal.append("touches rendues")

    def ungrab_keyboard(self, _time: int) -> None:
        self.journal.append("clavier rendu")

    def sync(self) -> None:
        self.journal.append("sync")

    def close(self) -> None:
        self.journal.append("fermé")
        for end in self._sockets:
            end.close()

    def pending_events(self) -> int:
        return len(self.events)

    def next_event(self) -> object:
        return self.events.pop(0)

    def get_input_focus(self) -> object:
        return SimpleNamespace(focus=self.focus)

    def query_keymap(self) -> list[int]:
        return [
            sum(1 << bit for bit in range(8) if index * 8 + bit in self.held)
            for index in range(32)
        ]


@pytest.fixture
def x11(app: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(QtGui.QGuiApplication, "platformName", lambda: "xcb")
    yield


def _installed(display: FakeDisplay) -> tuple[KeyShield, list[str]]:
    shield = KeyShield(open_display=lambda: display)
    answers: list[str] = []
    shield.refused.connect(lambda: answers.append("refus"))
    shield.focus_requested.connect(lambda: answers.append("focus"))
    assert shield.install() and shield.active
    return shield, answers


def _event(kind: int, code: int) -> object:
    return SimpleNamespace(type=kind, detail=code)


def test_hors_de_x11_rien_n_est_retenu(app: object) -> None:
    opened: list[bool] = []
    shield = KeyShield(open_display=lambda: opened.append(True))
    assert not shield.install()
    assert not opened and not shield.active


def test_serveur_injoignable(x11: None) -> None:
    def broken() -> object:
        raise OSError("pas d'écran")

    shield = KeyShield(open_display=broken)
    assert not shield.install() and not shield.active


def test_retient_toutes_les_touches_sauf_les_modificateurs(x11: None) -> None:
    display = FakeDisplay()
    shield, _answers = _installed(display)
    for code in (RETURN, KP_ENTER, SPACE, ESCAPE, TAB, LETTER):
        assert (code, X.AnyModifier) in display.grabs
    # Maj seule ne fait rien : la retenir ferait perdre la saisie pour rien.
    assert (SHIFT, X.AnyModifier) not in display.grabs
    shield.release()


def test_raccourci_du_bureau_laisse_au_bureau(x11: None) -> None:
    # Alt+Tab et Ctrl+Alt+Espace sont déjà pris : le reste de la touche l'est ici.
    display = FakeDisplay(taken={(TAB, 8), (SPACE, 12)})
    shield, _answers = _installed(display)
    assert (TAB, 8) not in display.grabs and (SPACE, 12) not in display.grabs
    assert (TAB, 0) in display.grabs
    assert all((SPACE, mask) in display.grabs for mask in (0, 1, 2, 4, 16, 18))
    shield.release()


@pytest.mark.parametrize("taken", [(RETURN, 0), (SPACE, 16), (KP_ENTER, 18)])
def test_touche_de_refus_deja_prise_rien_n_est_retenu(
    x11: None, taken: tuple[int, int]
) -> None:
    # L'Entrée de l'utilisateur irait ailleurs : la fenêtre doit prendre le focus.
    display = FakeDisplay(taken={taken})
    shield = KeyShield(open_display=lambda: display)
    assert not shield.install() and not shield.active
    assert display.journal.count("sync") == 3  # deux essais complets, puis rendu
    assert not display.grabs and display.journal[-1] == "fermé"


@pytest.mark.parametrize("code", [RETURN, KP_ENTER, SPACE, ESCAPE])
def test_entree_espace_et_echap_refusent_une_fois_relaches(
    x11: None, code: int
) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)
    display.held = {code}
    # Touche tenue : X répète relâchement et appui, la touche est toujours enfoncée.
    display.events = [_event(X.KeyPress, code), _event(X.KeyRelease, code)]
    shield._read()
    assert not answers
    display.held = set()
    display.events = [_event(X.KeyRelease, code)]
    shield._read()
    assert answers == ["refus"]
    shield.release()


def test_tab_demande_le_focus_et_les_lettres_ne_font_rien(x11: None) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)
    display.events = [
        _event(kind, code)
        for code in (LETTER, TAB)
        for kind in (X.KeyPress, X.KeyRelease)
    ]
    shield._read()
    assert answers == ["focus"]
    shield.release()


def test_tab_clavier_retenu_jusqu_au_focus_reel(x11: None) -> None:
    # Rendu dès la demande, le clavier laissait passer l'Entrée suivante à l'application.
    display = FakeDisplay()
    shield, answers = _installed(display)
    shield.handed_over.connect(lambda: answers.append("rendu"))
    shield.hand_over(DIALOG)
    for focus in (SimpleNamespace(id=APPLICATION), X.PointerRoot, X.NONE):
        display.focus = focus
        shield._check_focus()
        assert shield.active and not answers
    display.focus = SimpleNamespace(id=DIALOG)
    shield._check_focus()
    assert answers == ["rendu"] and not shield.active and not display.grabs
    assert not shield._poll.isActive()


def test_entree_frappee_pendant_l_attente_du_focus_refuse(x11: None) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)
    shield.refused.connect(shield.release)  # la réponse ferme la question
    shield.handed_over.connect(lambda: answers.append("rendu"))
    shield.hand_over(DIALOG)
    display.focus = SimpleNamespace(id=DIALOG)
    display.events = [_event(X.KeyPress, RETURN), _event(X.KeyRelease, RETURN)]
    shield._check_focus()
    assert answers == ["refus"]


def test_focus_jamais_obtenu_les_touches_restent_retenues(x11: None) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)
    shield.hand_over(DIALOG)
    while shield._poll.isActive():
        shield._check_focus()
    assert shield.active and display.grabs and not answers
    shield.release()
    shield.hand_over(DIALOG)  # question déjà close : rien à attendre
    assert not shield._poll.isActive()


def test_serveur_perdu_pendant_l_attente_du_focus_refuse(x11: None) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)

    def lost() -> object:
        raise ConnectionError("serveur X parti")

    display.get_input_focus = lost
    shield.hand_over(DIALOG)
    shield._check_focus()
    assert answers == ["refus"] and not shield._poll.isActive()
    shield.release()


def test_clavier_rendu_avant_de_rendre_la_main(x11: None) -> None:
    display = FakeDisplay()
    shield, _answers = _installed(display)
    display.journal.clear()
    shield.release()
    shield.release()  # sans effet
    assert display.journal == ["touches rendues", "clavier rendu", "sync", "fermé"]
    assert not shield.active


def test_connexion_perdue_refuse(x11: None) -> None:
    display = FakeDisplay()
    shield, answers = _installed(display)

    def lost() -> int:
        raise ConnectionError("serveur X parti")

    display.pending_events = lost
    shield._read()
    assert answers == ["refus"]
    shield.release()
