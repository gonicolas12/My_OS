"""Tests du popup avec un faux client IPC (Qt hors écran, sans daemon).

On vérifie le routage des messages du daemon vers LA réponse concernée, la
suspension de l'envoi pendant une réponse, la perte de connexion, la nouvelle
conversation, le refus d'office d'une confirmation orpheline et la mémoire de la
taille et de la position.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument
# pylint: disable=wrong-import-position,protected-access
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PySide6.QtCore")
QtGui = pytest.importorskip("PySide6.QtGui")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from core.config import Config, ModelConfig, load_config, user_config_path
from ui.chat_view import AssistantMessage, Notice, UserMessage
from ui.confirm_dialog import ConfirmDialog
from ui.popup import (
    MESSAGE_CONNECTION_LOST,
    MESSAGE_OFFLINE,
    STATUS_CONTROLLING,
    Popup,
)


class FakeClient(QtCore.QObject):
    """Double de IPCClient : mêmes signaux, envois enregistrés."""

    show_requested = QtCore.Signal()
    message_received = QtCore.Signal(dict)
    connection_changed = QtCore.Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict] = []
        self.connected = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def wait(self, _ms: int = 0) -> bool:
        return True

    def send(self, message: dict) -> bool:
        if not self.connected:
            return False
        self.sent.append(message)
        return True

    def connect_daemon(self) -> None:
        self.connected = True
        self.connection_changed.emit(True)

    def drop(self) -> None:
        self.connected = False
        self.connection_changed.emit(False)


@pytest.fixture
def settings(tmp_path: Path) -> object:
    return QtCore.QSettings(
        str(tmp_path / "popup.conf"), QtCore.QSettings.Format.IniFormat
    )


@pytest.fixture
def popup(app: object, settings: object) -> Popup:
    widget = Popup(Config(), session_type="x11", client=FakeClient(), settings=settings)
    yield widget
    widget.hide()
    widget.deleteLater()


def _client(popup: Popup) -> FakeClient:
    return popup._client  # type: ignore[return-value]


def _send(popup: Popup, text: str) -> str:
    popup.composer.set_text(text)
    popup.composer.submit()
    return _client(popup).sent[-1]["id"]


def _last_turn(popup: Popup) -> AssistantMessage:
    return [w for w in popup.chat.message_widgets() if isinstance(w, AssistantMessage)][
        -1
    ]


def test_envoi_hors_ligne_signale_l_erreur_sans_rien_envoyer(popup: Popup) -> None:
    popup.composer.set_text("bonjour")
    popup.composer.submit()
    turn = _last_turn(popup)
    notices = [p for p in turn.parts if isinstance(p, Notice)]
    assert notices and notices[0].text() == MESSAGE_OFFLINE
    assert turn.finished and not popup.composer.is_busy()
    assert _client(popup).sent == []
    assert "Hors ligne" in popup.title_bar.mode_pill.text()


def test_message_envoye_puis_reponse_routee(popup: Popup) -> None:
    _client(popup).connect_daemon()
    assert "Local" in popup.title_bar.mode_pill.text()
    request_id = _send(popup, "quels processus ?")
    sent = _client(popup).sent[-1]
    assert sent["type"] == "user_message" and sent["use_cloud"] is False
    assert sent["content"] == "quels processus ?"
    assert popup.composer.is_busy()

    receive = _client(popup).message_received.emit
    receive({"type": "token", "id": request_id, "text": "Je regarde."})
    receive({"type": "token", "id": "autre", "text": "INTRUS"})  # ignoré
    receive(
        {
            "type": "tool_result",
            "id": request_id,
            "tool": "list_processes",
            "status": "ok",
            "text": "1 python",
        }
    )
    receive({"type": "notice", "id": request_id, "level": "info", "text": "☁ cloud"})
    receive({"type": "done", "id": request_id})

    turn = _last_turn(popup)
    kinds = [type(p).__name__ for p in turn.parts]
    assert kinds == ["MarkdownView", "ToolCard", "Notice"]
    assert "INTRUS" not in turn.text
    assert turn.finished and not popup.composer.is_busy()
    widgets = popup.chat.message_widgets()
    assert (
        isinstance(widgets[0], UserMessage) and widgets[0].text == "quels processus ?"
    )


def test_erreur_du_daemon_termine_la_reponse(popup: Popup) -> None:
    _client(popup).connect_daemon()
    request_id = _send(popup, "boum")
    _client(popup).message_received.emit(
        {"type": "error", "id": request_id, "message": "échec du modèle"}
    )
    turn = _last_turn(popup)
    assert turn.finished and not popup.composer.is_busy()
    assert any(
        "échec du modèle" in p.text() for p in turn.parts if isinstance(p, Notice)
    )


def test_perte_de_connexion_interrompt_la_reponse(popup: Popup) -> None:
    _client(popup).connect_daemon()
    _send(popup, "longue question")
    _client(popup).drop()
    turn = _last_turn(popup)
    assert turn.finished and not popup.composer.is_busy()
    assert [p.text() for p in turn.parts if isinstance(p, Notice)] == [
        MESSAGE_CONNECTION_LOST
    ]


def test_nouvelle_conversation_oublie_la_requete_en_cours(popup: Popup) -> None:
    client = _client(popup)
    client.connect_daemon()
    request_id = _send(popup, "question")
    popup.new_conversation()
    assert client.sent[-1] == {"type": "reset"}
    assert popup.chat.is_empty() and not popup.composer.is_busy()
    client.message_received.emit({"type": "token", "id": request_id, "text": "tard"})
    assert popup.chat.is_empty()  # fragment d'une requête oubliée : ignoré


def test_confirmation_orpheline_refusee_d_office(popup: Popup) -> None:
    client = _client(popup)
    client.connect_daemon()
    client.message_received.emit(
        {
            "type": "confirmation_needed",
            "id": "requete-oubliee",
            "request_id": "r1",
            "tool": "delete_file",
            "args": {"path": "/tmp/x"},
            "risk_level": 2,
            "summary": "[niveau 2] delete_file",
            "allowed_scopes": [],
        }
    )
    assert client.sent[-1] == {
        "type": "confirmation_response",
        "request_id": "r1",
        "decision": "deny",
    }


def test_cloud_sans_cle_annule_reste_en_local(
    popup: Popup, monkeypatch: object
) -> None:
    monkeypatch.setattr("ui.popup.secrets.has_api_key", lambda: False)
    monkeypatch.setattr(Popup, "_prompt_api_key", lambda self: False)
    _client(popup).connect_daemon()
    popup.composer.cloud_toggle.click()
    assert not popup.composer.cloud_toggle.isChecked()
    assert popup._cloud_banner.isHidden()
    _send(popup, "q")
    assert _client(popup).sent[-1]["use_cloud"] is False


def test_cloud_avec_cle_affiche_bandeau_et_pastille(
    popup: Popup, monkeypatch: object
) -> None:
    monkeypatch.setattr("ui.popup.secrets.has_api_key", lambda: True)
    _client(popup).connect_daemon()
    popup.composer.cloud_toggle.click()
    assert not popup._cloud_banner.isHidden()
    assert popup.title_bar.mode_pill.property("mode") == "cloud"
    _send(popup, "q")
    assert _client(popup).sent[-1]["use_cloud"] is True


def _cloud_on(popup: Popup, monkeypatch: object) -> None:
    monkeypatch.setattr("ui.popup.secrets.has_api_key", lambda: True)
    _client(popup).connect_daemon()
    popup.composer.cloud_toggle.click()


def test_modele_choisi_affiche_envoye_et_enregistre(
    popup: Popup, monkeypatch: object
) -> None:
    client = _client(popup)
    _cloud_on(popup, monkeypatch)
    assert "Claude Sonnet 5.6" in popup._cloud_banner.text()
    assert not user_config_path().exists()  # rien n'est écrit sans un choix

    popup.composer.model_button.model_actions["claude-opus-5-6"].trigger()
    popup.composer.model_button.effort_actions["high"].trigger()

    assert "Claude Opus 5.6" in popup._cloud_banner.text()
    assert "claude-opus-5-6" in popup.title_bar.mode_pill.toolTip()
    _send(popup, "q")
    sent = client.sent[-1]
    assert (sent["cloud_model"], sent["cloud_effort"]) == ("claude-opus-5-6", "high")
    # Retrouvé au prochain démarrage, du popup comme du daemon.
    model = load_config().model
    assert (model.cloud_model, model.cloud_effort) == ("claude-opus-5-6", "high")


def test_modele_absent_d_une_requete_locale(popup: Popup) -> None:
    _client(popup).connect_daemon()
    _send(popup, "q")
    assert not {"cloud_model", "cloud_effort"} & _client(popup).sent[-1].keys()


def test_modele_de_la_configuration_repris(app: object, settings: object) -> None:
    config = Config(model=ModelConfig(cloud_model="claude-sonnet-5-5"))
    widget = Popup(config, session_type="x11", client=FakeClient(), settings=settings)
    try:
        choice = widget.composer.model_button
        assert (choice.model, choice.effort) == ("claude-sonnet-5-5", None)
        assert "Claude Sonnet 5.5" in widget._cloud_banner.text()
    finally:
        widget.deleteLater()


def test_effort_inconnu_en_configuration(app: object, settings: object) -> None:
    config = Config(model=ModelConfig(cloud_effort="extreme"))
    widget = Popup(config, session_type="x11", client=FakeClient(), settings=settings)
    try:
        assert widget.composer.model_button.effort == "medium"
    finally:
        widget.deleteLater()


def test_choix_non_enregistre_signale_mais_actif(
    popup: Popup, monkeypatch: object
) -> None:
    def refuse(_model: str, _effort: str | None) -> None:
        raise OSError("disque plein")

    warnings: list[str] = []
    monkeypatch.setattr("ui.popup.save_cloud_choice", refuse)
    monkeypatch.setattr(Popup, "_warn", lambda self, title, text: warnings.append(text))
    _cloud_on(popup, monkeypatch)
    popup.composer.model_button.model_actions["claude-opus-5-6"].trigger()
    assert len(warnings) == 1 and "disque plein" in warnings[0]
    _send(popup, "q")
    assert _client(popup).sent[-1]["cloud_model"] == "claude-opus-5-6"


def test_saisie_de_cle_au_dessus_du_popup(popup: Popup, monkeypatch: object) -> None:
    # Vu en VM (ISO v1.2, xfwm4) : sans le drapeau, la saisie de la clé, modale,
    # s'ouvrait SOUS le popup « toujours au-dessus » et le bloquait sans être visible.
    flags: list[object] = []

    class Saisie(QtWidgets.QInputDialog):
        def exec(self) -> int:
            flags.append(self.windowFlags())
            return 0  # Annuler

    monkeypatch.setattr("ui.popup.QInputDialog", Saisie)
    assert popup._prompt_api_key() is False
    assert flags[0] & QtCore.Qt.WindowType.WindowStaysOnTopHint


def test_echec_d_enregistrement_signale_au_dessus_du_popup(
    popup: Popup, monkeypatch: object
) -> None:
    flags: list[object] = []

    class Saisie(QtWidgets.QInputDialog):
        def exec(self) -> int:
            self.setTextValue("sk-ant-test")
            return 1  # Enregistrer

    class Alerte(QtWidgets.QMessageBox):
        def exec(self) -> int:
            flags.append(self.windowFlags())
            return 0

        @staticmethod
        def warning(*_args: object) -> object:
            # Raccourci statique : aucun drapeau réglable, l'alerte s'ouvrirait sous le
            # popup (et bloquerait ce test, faute de clic). Noté sans drapeau.
            flags.append(QtCore.Qt.WindowType.Widget)
            return QtWidgets.QMessageBox.StandardButton.Ok

    def trousseau_absent(_key: str) -> None:
        raise RuntimeError("aucun trousseau")

    monkeypatch.setattr("ui.popup.QInputDialog", Saisie)
    monkeypatch.setattr("ui.popup.QMessageBox", Alerte)
    monkeypatch.setattr("ui.popup.secrets.set_api_key", trousseau_absent)
    assert popup._prompt_api_key() is False
    assert flags[0] & QtCore.Qt.WindowType.WindowStaysOnTopHint


def _shortcut(popup: Popup, key: object) -> object:
    wanted = QtGui.QKeySequence(key)
    return next(s for s in popup.findChildren(QtGui.QShortcut) if s.key() == wanted)


def test_echap_ferme_le_popup(popup: Popup) -> None:
    popup.present()
    assert popup.isVisible()
    # La plateforme hors écran n'active pas les fenêtres : on déclenche le raccourci.
    _shortcut(popup, QtCore.Qt.Key.Key_Escape).activated.emit()
    assert not popup.isVisible()


def test_f11_bascule_le_plein_ecran(popup: Popup) -> None:
    popup.present()
    _shortcut(popup, QtCore.Qt.Key.Key_F11).activated.emit()
    assert popup.windowState() & QtCore.Qt.WindowState.WindowFullScreen
    _shortcut(popup, QtCore.Qt.Key.Key_F11).activated.emit()
    assert not popup.windowState() & QtCore.Qt.WindowState.WindowFullScreen


def test_plein_ecran_retrouve_a_la_reouverture(popup: Popup) -> None:
    popup.present()
    popup.setGeometry(100, 100, 700, 500)
    popup.toggle_fullscreen()
    popup.hide()
    # Comme xfwm4 : l'état d'une fenêtre masquée est effacé par le gestionnaire.
    popup.setWindowState(QtCore.Qt.WindowState.WindowNoState)
    popup.present()
    assert popup.windowState() & QtCore.Qt.WindowState.WindowFullScreen
    popup.toggle_fullscreen()
    assert not popup.windowState() & QtCore.Qt.WindowState.WindowFullScreen


def test_raccourci_sur_popup_ouvert_ne_change_pas_son_etat(popup: Popup) -> None:
    popup.present()
    popup.toggle_maximized()
    popup.hide()  # mémorise « agrandi »
    popup.present()
    popup.toggle_maximized()  # l'utilisateur restaure la fenêtre
    popup.present()  # nouvel appui sur le raccourci, popup déjà ouvert
    assert not popup.windowState() & QtCore.Qt.WindowState.WindowMaximized


def test_agrandi_retrouve_a_la_reouverture(popup: Popup) -> None:
    popup.present()
    popup.toggle_maximized()
    popup.hide()
    popup.setWindowState(QtCore.Qt.WindowState.WindowNoState)
    popup.present()
    assert popup.windowState() & QtCore.Qt.WindowState.WindowMaximized


def test_suggestion_remplit_la_saisie(popup: Popup) -> None:
    popup.chat.empty_state.buttons[2].click()
    assert popup.composer.text() == "Baisse le volume à 30 %"


@pytest.mark.parametrize("lines", [1, 3, 6, 9])
def test_longue_demande_n_ecrase_pas_l_accueil(popup: Popup, lines: int) -> None:
    # Démo du contrôle en 1280x720 : une demande de trois lignes écrasait les
    # suggestions de l'accueil (bas du texte coupé). Même dans la fenêtre minimale.
    request = "\n".join(["Dans Firefox, remplis le formulaire"] * lines)
    for size in ((720, 540), (380, 320)):
        popup.resize(*size)
        popup.show()
        popup.composer.set_text(request)
        QtWidgets.QApplication.processEvents()
        for button in popup.chat.empty_state.buttons:
            assert button.height() >= button.sizeHint().height(), (size, lines)


def test_logo_de_l_accueil_a_la_taille_de_depart(popup: Popup) -> None:
    # En 720×540 (taille de départ jusqu'à la v1.8), l'accueil masquait son logo faute
    # de hauteur : à la taille de départ, il doit se voir, dans les deux langues.
    ui = Config().ui
    popup.resize(ui.width, ui.height)
    popup.show()
    for language in ("fr", "en"):
        popup.set_language(language)
        QtWidgets.QApplication.processEvents()
        assert not popup.chat.empty_state.logo.isHidden(), language


def test_taille_et_position_memorisees(app: object, settings: object) -> None:
    first = Popup(Config(), session_type="x11", client=FakeClient(), settings=settings)
    first.present()
    first.setGeometry(40, 50, 640, 480)
    QtWidgets.QApplication.processEvents()
    first.hide()  # mémorise
    assert settings.value("geometry") is not None

    second = Popup(Config(), session_type="x11", client=FakeClient(), settings=settings)
    second.present()
    QtWidgets.QApplication.processEvents()
    assert (second.width(), second.height()) == (640, 480)
    first.deleteLater()
    second.hide()
    second.deleteLater()


# ---- contrôle de l'ordinateur ---------------------------------------------------


def _start_control(popup: Popup) -> str:
    _client(popup).connect_daemon()
    request_id = _send(popup, "écris une liste de courses")
    popup.present()
    _client(popup).message_received.emit(
        {"type": "control_state", "id": request_id, "active": True}
    )
    return request_id


def _stop_overlay(popup: Popup) -> None:
    if popup._overlay is not None:
        popup._overlay._destroy()


def test_controle_cache_le_popup_et_allume_l_indicateur(popup: Popup) -> None:
    request_id = _start_control(popup)
    try:
        assert not popup.isVisible()
        assert popup._overlay is not None and popup._overlay.showing
        ready = _client(popup).sent[-1]
        assert ready["type"] == "control_ready" and ready["id"] == request_id
        stop = QtCore.QRect(*ready["stop_rect"])
        bar = QtCore.QRect(*ready["bar_rect"])
        assert stop.width() > 0 and bar.contains(stop)
        assert _last_turn(popup).status_text() == STATUS_CONTROLLING
    finally:
        _stop_overlay(popup)


def test_controle_d_une_requete_oubliee_ignore(popup: Popup) -> None:
    _client(popup).connect_daemon()
    _client(popup).message_received.emit(
        {"type": "control_state", "id": "inconnue", "active": True}
    )
    assert popup._overlay is None
    assert all(m["type"] != "control_ready" for m in _client(popup).sent)


def test_fin_du_controle_eteint_l_indicateur_et_rouvre_le_popup(popup: Popup) -> None:
    request_id = _start_control(popup)
    try:
        _client(popup).message_received.emit(
            {"type": "control_state", "id": request_id, "active": False}
        )
        assert not popup._overlay.showing
        assert popup.isVisible()
    finally:
        _stop_overlay(popup)


def test_bouton_stop_demande_l_arret_au_daemon(popup: Popup) -> None:
    _start_control(popup)
    try:
        popup._overlay.stop_clicked.emit()
        assert _client(popup).sent[-1] == {"type": "stop_control"}
    finally:
        _stop_overlay(popup)


def _ask(popup: Popup, request_id: str) -> None:
    _client(popup).message_received.emit(
        {
            "type": "confirmation_needed",
            "id": request_id,
            "request_id": "c1",
            "tool": "type_text",
            "args": {"text": "Mail"},
            "risk_level": 2,
            "summary": "[niveau 2] Taper « Mail »",
            "allowed_scopes": [],
        }
    )


def _shield_class(journal: list[str], *, held: bool) -> type:
    class Shield(QtCore.QObject):
        refused = QtCore.Signal()
        focus_requested = QtCore.Signal()
        handed_over = QtCore.Signal()

        def install(self) -> bool:
            journal.append("pris")
            return held

        def release(self) -> None:
            journal.append("rendu")

    return Shield


@pytest.mark.parametrize("held", [True, False])
def test_confirmation_pendant_le_controle_laisse_le_focus(
    popup: Popup, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    # Prendre le focus annulait la saisie en cours dans l'application pilotée. Si le
    # clavier ne peut pas être retenu, la fenêtre prend le focus, comme ailleurs.
    request_id = _start_control(popup)
    journal: list[str] = []

    class Confirmation(ConfirmDialog):
        def exec(self) -> int:
            no_focus = QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
            journal.append(
                "sans focus" if self.windowFlags() & no_focus else "avec focus"
            )
            self._respond("approve_once", None)
            return 1

    send = _client(popup).send

    def noted(message: dict) -> object:
        journal.append(str(message["type"]))
        return send(message)

    monkeypatch.setattr("ui.popup.ConfirmDialog", Confirmation)
    monkeypatch.setattr("ui.popup.KeyShield", _shield_class(journal, held=held))
    monkeypatch.setattr(_client(popup), "send", noted)
    try:
        _ask(popup, request_id)
    finally:
        _stop_overlay(popup)
    # Clavier rendu AVANT la réponse : l'action approuvée peut taper aussitôt.
    focus = "sans focus" if held else "avec focus"
    assert journal == ["pris", focus, "rendu", "confirmation_response"]


def test_confirmation_hors_controle_ne_retient_pas_le_clavier(
    popup: Popup, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client(popup).connect_daemon()
    request_id = _send(popup, "supprime a.txt")
    journal: list[str] = []
    monkeypatch.setattr("ui.popup.KeyShield", _shield_class(journal, held=True))
    monkeypatch.setattr(ConfirmDialog, "exec", lambda _self: 0)
    _ask(popup, request_id)
    assert not journal
    assert _client(popup).sent[-1]["decision"] == "deny"


def test_confirmation_pendant_le_controle_jamais_sous_la_barre(
    popup: Popup, monkeypatch: object
) -> None:
    # Vu en 1280×720 : la barre d'arrêt, remontée toutes les 700 ms, cachait le bas
    # d'une confirmation renforcée (et en aurait caché les boutons).
    request_id = _start_control(popup)
    seen: dict = {}

    class Confirmation(ConfirmDialog):
        def exec(self) -> int:
            seen["clear_of"] = self._clear_of
            seen["raising"] = popup._overlay._raise_timer.isActive()
            return 0  # fermée : refus

    monkeypatch.setattr("ui.popup.ConfirmDialog", Confirmation)
    try:
        _client(popup).message_received.emit(
            {
                "type": "confirmation_needed",
                "id": request_id,
                "request_id": "c1",
                "tool": "click",
                "args": {"element": 3},
                "risk_level": 2,
                "summary": "[niveau 2] Cliquer sur [3] bouton « Envoyer »",
                "allowed_scopes": [],
            }
        )
        assert seen["clear_of"] == popup._overlay.bar_rect()
        assert seen["raising"] is False  # pendant la question
        assert popup._overlay._raise_timer.isActive()  # reprise ensuite
        assert _client(popup).sent[-1]["decision"] == "deny"
    finally:
        _stop_overlay(popup)


def test_action_du_modele_affichee_dans_la_barre(popup: Popup) -> None:
    request_id = _start_control(popup)
    try:
        _client(popup).message_received.emit(
            {
                "type": "tool_result",
                "id": request_id,
                "tool": "click",
                "status": "ok",
                "text": "Clic sur [3] « Enregistrer ».\n\nContenu de l'écran…",
            }
        )
        bar = popup._overlay._bar
        assert bar.status.text().startswith("Clique · Clic sur [3]")
    finally:
        _stop_overlay(popup)


def test_daemon_perdu_arrete_l_indicateur(popup: Popup) -> None:
    _start_control(popup)
    try:
        _client(popup).drop()
        assert not popup._overlay.showing
    finally:
        _stop_overlay(popup)
