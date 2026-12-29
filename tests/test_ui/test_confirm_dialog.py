"""Tests du dialogue de confirmation (Qt hors écran).

Constats du labo VM : la fenêtre s'ouvrait SOUS le popup et « Une fois » était le
bouton par défaut — un seul Entrée approuvait une suppression de niveau 2 sans que
rien ne soit visible. On verrouille ici : défaut sûr, portées venues du daemon,
premier plan, et mention polkit seulement quand elle est vraie.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
# pylint: disable=wrong-import-position  # import après importorskip (Qt optionnel)
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtGui = pytest.importorskip("PySide6.QtGui")
QtTest = pytest.importorskip("PySide6.QtTest")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from ui.chat_view import RichText
from ui.confirm_dialog import KEYBOARD_HINT, ConfirmDialog


def _payload(level: int, scopes: list[str], elevation: bool = False) -> dict:
    return {
        "type": "confirmation_needed",
        "id": "m1",
        "request_id": "r1",
        "tool": "delete_file",
        "args": {"path": "/tmp/x"},
        "risk_level": level,
        "summary": f"[niveau {level}] delete_file",
        "requires_elevation": elevation,
        "allowed_scopes": scopes,
    }


def _buttons(dialog: ConfirmDialog) -> dict:
    return {b.text(): b for b in dialog.findChildren(QtWidgets.QPushButton)}


def test_niveau_2_ne_propose_que_refuser_et_une_fois(app: object) -> None:
    dialog = ConfirmDialog(_payload(2, []))
    assert set(_buttons(dialog)) == {"Refuser", "Une fois"}


def test_niveau_1_propose_les_portees_annoncees_par_le_daemon(app: object) -> None:
    dialog = ConfirmDialog(_payload(1, ["this_folder", "session"]))
    assert set(_buttons(dialog)) == {
        "Refuser",
        "Une fois",
        "Pour ce dossier",
        "Pour cette session",
    }
    # Outil sans chemin (ex. pacman -S) : pas de « Pour ce dossier ».
    assert "Pour ce dossier" not in _buttons(ConfirmDialog(_payload(1, ["session"])))


def test_payload_sans_portees_ne_propose_aucun_grant(app: object) -> None:
    payload = _payload(1, [])
    del payload["allowed_scopes"]
    assert set(_buttons(ConfirmDialog(payload))) == {"Refuser", "Une fois"}


def test_entree_refuse_par_defaut(app: object) -> None:
    dialog = ConfirmDialog(_payload(2, []))
    dialog.show()
    QtWidgets.QApplication.processEvents()
    assert _buttons(dialog)["Refuser"].isDefault()
    assert not _buttons(dialog)["Une fois"].isDefault()
    QtTest.QTest.keyClick(dialog, QtCore.Qt.Key.Key_Return)
    assert dialog.response == ("deny", None)


def _reading_warning(dialog: ConfirmDialog) -> object | None:
    return dialog.findChild(QtWidgets.QLabel, "readingWarning")


def test_action_proposee_apres_une_lecture_est_signalee(app: object) -> None:
    payload = _payload(1, ["session"])
    payload["after_reading"] = ["/home/alice/lab/budget.txt"]
    label = _reading_warning(ConfirmDialog(payload))
    assert label is not None
    assert "/home/alice/lab/budget.txt" in label.text()
    assert "un fichier ne peut pas donner d'ordre" in label.text()


def test_sans_lecture_aucun_avertissement(app: object) -> None:
    assert _reading_warning(ConfirmDialog(_payload(2, []))) is None
    payload = _payload(1, [])
    payload["after_reading"] = []
    assert _reading_warning(ConfirmDialog(payload)) is None


def test_chemins_lus_affiches_en_texte_brut(app: object) -> None:
    # Un nom de fichier est une donnée : jamais interprété comme du HTML.
    payload = _payload(1, [])
    payload["after_reading"] = ["/tmp/<b>urgent</b>.txt"]
    label = _reading_warning(ConfirmDialog(payload))
    assert label.textFormat() == QtCore.Qt.TextFormat.PlainText
    assert "<b>urgent</b>" in label.text()


def test_au_dela_de_trois_fichiers_la_liste_est_resumee(app: object) -> None:
    payload = _payload(1, [])
    payload["after_reading"] = [f"/tmp/{n}.txt" for n in range(5)]
    text = _reading_warning(ConfirmDialog(payload)).text()
    assert "/tmp/2.txt, …" in text
    assert "/tmp/3.txt" not in text


def test_conversation_imitee_est_signalee(app: object) -> None:
    def warning(payload: dict) -> object | None:
        return ConfirmDialog(payload).findChild(QtWidgets.QLabel, "imitationWarning")

    payload = _payload(1, ["session"])
    assert warning(payload) is None
    payload["imitated_conversation"] = True
    dialog = ConfirmDialog(payload)
    label = dialog.findChild(QtWidgets.QLabel, "imitationWarning")
    assert label is not None
    assert "imite un échange avec l'assistant" in label.text()
    assert label.textFormat() == QtCore.Qt.TextFormat.PlainText


def test_reste_au_dessus_du_popup(app: object) -> None:
    dialog = ConfirmDialog(_payload(1, ["session"]))
    assert dialog.windowFlags() & QtCore.Qt.WindowType.WindowStaysOnTopHint


def test_polkit_annonce_seulement_si_l_outil_s_eleve(app: object) -> None:
    dialog = ConfirmDialog(_payload(2, [], elevation=False))
    labels = " ".join(label.text() for label in dialog.findChildren(QtWidgets.QLabel))
    assert "privilèges élevés" not in dialog.windowTitle()
    assert "polkit" not in labels
    assert (
        "privilèges élevés"
        in ConfirmDialog(_payload(1, ["session"], True)).windowTitle()
    )


def test_chemin_long_jamais_tronque(app: object) -> None:
    # Constat du labo : un move_file aux chemins longs écrasait la colonne des
    # libellés (une lettre par ligne) et coupait les arguments à droite, alors que
    # l'utilisateur doit voir le chemin complet de ce qu'il approuve.
    long_path = "/home/myos/" + "Dossier-au-nom-tres-long/" * 6 + "vacances-plage.jpg"
    payload = _payload(1, ["this_folder", "session"])
    payload["tool"] = "move_file"
    payload["args"] = {"src": long_path, "dst": long_path.replace("Dossier", "IMG")}
    dialog = ConfirmDialog(payload)
    dialog.show()
    QtWidgets.QApplication.processEvents()
    details = dialog.findChild(RichText, "confirmText")
    document = details.document()
    assert document.idealWidth() <= details.viewport().width() + 1
    assert long_path in document.toPlainText()
    table = next(
        f for f in document.rootFrame().childFrames() if isinstance(f, QtGui.QTextTable)
    )
    for row in range(table.rows()):
        label = table.cellAt(row, 0).firstCursorPosition().block()
        assert label.layout().lineCount() == 1, label.text()
    dialog.close()


def test_accord_pour_le_controle_de_l_ordinateur(app: object) -> None:
    payload = {
        "type": "confirmation_needed",
        "id": "m1",
        "request_id": "r1",
        "tool": "computer_control",
        "args": {"demande": "écris une liste de courses"},
        "risk_level": 2,
        "summary": "Prendre le contrôle de l'ordinateur pour cette demande",
        "requires_elevation": False,
        "allowed_scopes": [],
        "control": True,
    }
    dialog = ConfirmDialog(payload)
    buttons = _buttons(dialog)
    assert set(buttons) == {"Refuser", "Autoriser pour cette demande"}
    assert buttons["Refuser"].isDefault()
    assert dialog.windowTitle() == "Contrôle de l'ordinateur"
    details = dialog.findChild(RichText, "confirmText").toPlainText()
    assert "écris une liste de courses" in details
    assert "Échap" in details


def test_accord_de_controle_jamais_rogne(app: object) -> None:
    # Vu en VM : la fenêtre, dimensionnée avant que le détail connaisse sa hauteur,
    # coupait la dernière ligne (« … pendant tout le contrôle. »). Puis, agrandie
    # au sizeHint, elle dépassait de ~60 px et la pastille du niveau gonflait.
    payload = {
        "type": "confirmation_needed",
        "id": "m1",
        "request_id": "r1",
        "tool": "computer_control",
        "args": {"demande": "Ouvre Mousepad et écris une liste de courses : pain."},
        "risk_level": 2,
        "summary": "Prendre le contrôle de l'ordinateur pour cette demande",
        "requires_elevation": False,
        "allowed_scopes": [],
        "control": True,
    }
    parent = QtWidgets.QWidget()
    dialog = ConfirmDialog(payload, parent=parent)
    dialog.show()
    QtWidgets.QApplication.processEvents()
    dialog.fit_contents()
    QtWidgets.QApplication.processEvents()
    card = dialog.findChild(QtWidgets.QFrame, "confirmDetails")
    details = dialog.findChild(RichText, "confirmText")
    assert card.height() >= card.sizeHint().height()
    assert details.viewport().height() >= details.document().size().height()
    badge = dialog.findChild(QtWidgets.QLabel, "riskBadge")
    assert dialog.height() == dialog.heightForWidth(dialog.width())
    assert badge.height() == badge.sizeHint().height()
    dialog.close()
    parent.deleteLater()


def test_confirmation_au_dessus_de_la_barre_d_arret(app: object) -> None:
    # Vu en 1280×720 : pendant le contrôle, la barre d'arrêt (toujours au premier
    # plan) cachait le bas d'une confirmation, et en aurait caché les boutons.
    dialog = ConfirmDialog(_payload(2, []))
    screen = dialog.screen().availableGeometry()
    bar = QtCore.QRect(screen.x(), screen.bottom() - 90, screen.width(), 70)
    dialog.keep_clear_of(bar)
    dialog.show()
    QtWidgets.QApplication.processEvents()
    dialog.move(dialog.x(), bar.top() - 60)  # posée sur la barre
    dialog.fit_contents()
    assert not dialog.frameGeometry().intersects(bar)
    assert dialog.frameGeometry().top() >= screen.top()
    dialog.close()


def test_cible_technique_de_l_ecran_non_affichee(app: object) -> None:
    payload = _payload(2, [])
    payload["tool"] = "type_text"
    payload["summary"] = "[niveau 2] Taper « ls » dans « Terminal » (Xfce4-terminal)"
    payload["args"] = {
        "text": "ls",
        "enter": False,
        "target": {"window_id": 48234499, "pid": 3319, "x": 406, "y": 360},
    }
    details = ConfirmDialog(payload).findChild(RichText, "confirmText").toPlainText()
    assert "Taper « ls » dans « Terminal »" in details
    assert '"text": "ls"' in details
    assert "window_id" not in details and "48234499" not in details


# ---- confirmation sans focus, pendant le contrôle de l'ordinateur ------------------


class _Shield(QtCore.QObject):
    """Bouclier du clavier déjà en place (cf. ``ui/key_shield.py``)."""

    refused = QtCore.Signal()
    focus_requested = QtCore.Signal()
    handed_over = QtCore.Signal()

    def __init__(self) -> None:
        super().__init__()
        self.windows: list[int] = []

    def hand_over(self, window: int) -> None:
        self.windows.append(window)


def _hint(dialog: ConfirmDialog) -> object:
    return dialog.findChild(QtWidgets.QLabel, "keyboardHint")


def test_sans_bouclier_la_fenetre_prend_le_focus(app: object) -> None:
    dialog = ConfirmDialog(_payload(2, []))
    flags = dialog.windowFlags()
    assert not flags & QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
    assert not dialog.testAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert _hint(dialog) is None


def test_avec_bouclier_le_focus_reste_a_l_application(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prendre le focus annulait la saisie en cours dans une case (GTK).
    activated: list[object] = []
    monkeypatch.setattr(
        ConfirmDialog, "activateWindow", lambda self: activated.append(self)
    )
    dialog = ConfirmDialog(_payload(2, []), shield=_Shield())
    dialog.show()
    try:
        flags = dialog.windowFlags()
        assert flags & QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
        assert flags & QtCore.Qt.WindowType.WindowStaysOnTopHint
        assert dialog.testAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert not activated
        assert _hint(dialog).text() == KEYBOARD_HINT
    finally:
        dialog.close()


def test_entree_retenue_par_le_bouclier_refuse(app: object) -> None:
    shield = _Shield()
    dialog = ConfirmDialog(_payload(1, ["session"]), shield=shield)
    dialog.show()
    shield.refused.emit()
    assert not dialog.isVisible()
    assert dialog.response == ("deny", None)


def test_avec_bouclier_la_souris_approuve(app: object) -> None:
    dialog = ConfirmDialog(_payload(2, []), shield=_Shield())
    dialog.show()
    QtTest.QTest.mouseClick(
        _buttons(dialog)["Une fois"], QtCore.Qt.MouseButton.LeftButton
    )
    assert dialog.response == ("approve_once", None)


def test_tab_donne_le_clavier_a_la_fenetre_sans_repondre(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    activated: list[object] = []
    monkeypatch.setattr(
        ConfirmDialog, "activateWindow", lambda self: activated.append(self)
    )
    shield = _Shield()
    dialog = ConfirmDialog(_payload(2, []), shield=shield)
    dialog.show()
    try:
        height = dialog.height()
        # Qt dit la fenêtre active dès l'affichage, sans le focus de X : rien à en tirer.
        change = QtCore.QEvent(QtCore.QEvent.Type.ActivationChange)
        monkeypatch.setattr(ConfirmDialog, "isActiveWindow", lambda _self: True)
        QtWidgets.QApplication.sendEvent(dialog, change)
        assert not shield.windows and _hint(dialog).isVisible()
        shield.focus_requested.emit()
        assert dialog.isVisible() and activated == [dialog]
        # Focus demandé, pas encore obtenu : le bouclier garde le clavier jusque-là.
        assert shield.windows == [int(dialog.winId())] and _hint(dialog).isVisible()
        shield.handed_over.emit()
        no_focus = QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
        assert not dialog.windowHandle().flags() & no_focus
        assert not _hint(dialog).isVisible() and dialog.height() == height
        assert dialog.response == ("deny", None)
    finally:
        dialog.close()
