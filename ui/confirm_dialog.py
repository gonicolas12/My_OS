"""Dialogue modal de confirmation d'une action proposée par l'orchestrator.

Reçoit un payload ``confirmation_needed`` (cf. INTERFACES §1), affiche le
niveau de risque, l'outil et ses arguments, puis propose à l'utilisateur :

* **Refuser** → ``decision="deny"`` — bouton par défaut (Entrée, Échap) ;
* **Une fois** → ``decision="approve_once"`` (pas de grant créé) ;
* **Pour ce dossier** → ``decision="approve_scope"`` + ``scope="this_folder"`` ;
* **Pour cette session** → ``decision="approve_scope"`` + ``scope="session"``.

Les deux portées ne sont affichées que si le daemon les propose
(``allowed_scopes``) : jamais au niveau 2 (confirmation renforcée), et « ce
dossier » seulement pour un outil qui touche des chemins.

La fenêtre reste **au-dessus** du popup (lui-même « toujours au-dessus ») : sinon
le gestionnaire de fenêtres la place dessous et l'utilisateur ne voit pas ce
qu'il approuve.

Pendant le contrôle de l'ordinateur, elle s'ouvre **sans prendre le focus** (paramètre
``shield``) : le prendre annulait la saisie en cours dans l'application pilotée. Elle se
répond à la souris ; au clavier, Entrée refuse et Tab lui donne le focus (cf.
:mod:`ui.key_shield`).

La portée *this_file* est volontairement absente du jalon 2 (rarement utile
en pratique pour les outils fichiers ; pourra être ajoutée plus tard).

Présentation : pastille du niveau (orange au niveau 1, rouge au niveau 2), détail de
l'action dans une carte, « Refuser » à gauche (bouton par défaut, focus), les
approbations à droite (« Une fois » en orange, en rouge au niveau 2). L'ordre de
tabulation reste Refuser → Une fois → Pour ce dossier → Pour cette session.

Les libellés sont dans la langue de l'interface ; le résumé de l'action
(``summary``) arrive du daemon, dans la langue de la requête.
"""

from __future__ import annotations

import html
import json

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.i18n import N_, tr
from ui.chat_view import RichText
from ui.icons import logo_icon
from ui.key_shield import KeyShield
from ui.styles import build_stylesheet

_LEVEL_BADGE = {
    1: N_("NIVEAU 1 · CONFIRMATION"),
    2: N_("NIVEAU 2 · CONFIRMATION RENFORCÉE"),
}
# Demande d'accord pour le contrôle de l'ordinateur (payload ``control``).
CONTROL_TITLE = N_("Contrôle de l'ordinateur")
CONTROL_HEADING = N_("My_OS demande à prendre le contrôle de l'ordinateur")
CONTROL_STOP = N_(
    "Touche Échap, ou bouton ■ en bas de l'écran, à tout moment. Les bords de "
    "l'écran brillent en orange pendant tout le contrôle."
)
CONTROL_HINT = N_(
    "L'accord vaut pour cette demande seulement. Les actions sensibles (terminal, "
    "suppression, envoi, paramètres du système) restent confirmées une à une ; mots "
    "de passe et demandes d'élévation ne sont jamais touchés."
)
CONTROL_APPROVE = N_("Autoriser pour cette demande")
# Action proposée après la lecture d'un fichier (payload ``after_reading``) : un
# fichier piégé peut se faire passer pour l'utilisateur (cf. docs/SECURITY.md
# menace 1). Les chemins sont des données : affichés en texte brut.
AFTER_READING = N_(
    "⚠ Action proposée après la lecture de {files} : un fichier ne peut pas donner "
    "d'ordre. N'acceptez que si c'est vous qui l'avez demandée."
)
# Conversation qui contient un faux tour, collé dans la demande par exemple (payload
# ``imitated_conversation``) : le modèle le suit comme un ordre de l'utilisateur.
IMITATED_CONVERSATION = N_(
    "⚠ La conversation contient un texte qui imite un échange avec l'assistant "
    "(collé dans une demande, ou lu) : il peut réclamer une action à votre place. "
    "N'acceptez que si c'est vous qui l'avez demandée."
)
# Confirmation sans focus, pendant le contrôle de l'ordinateur (cf. ui/key_shield.py).
KEYBOARD_HINT = N_(
    "Le clavier reste à l'application, pour ne pas annuler une saisie en cours : "
    "répondez à la souris. Entrée refuse ; Tab donne le clavier à cette fenêtre."
)
_AFTER_READING_MAX = 3  # fichiers nommés, les autres résumés par « … »
# Libellés sur une ligne ; valeurs qui se replient (jamais tronquées) : l'utilisateur
# doit voir le chemin COMPLET de ce qu'il approuve, même très long.
_LABEL_CELL = (
    '<td style="color:#a3a3a3; padding-right:14px; white-space:nowrap" valign="top">'
)
_VALUE_CELL = '<td style="white-space:pre-wrap">'
# Zone à laisser libre (barre d'arrêt du contrôle) : marge, et second passage une fois
# le cadre du gestionnaire de fenêtres connu (ms).
_CLEAR_MARGIN = 12
_FRAME_SETTLE_MS = 150


class ConfirmDialog(QDialog):
    """Dialog modal de confirmation. Le résultat est lu via :attr:`response`.

    ``shield`` : bouclier du clavier déjà en place ; la fenêtre laisse alors le focus
    à l'application pilotée. Celui qui l'a posé le retire une fois la réponse connue.
    """

    def __init__(
        self,
        payload: dict,
        parent: QWidget | None = None,
        *,
        shield: KeyShield | None = None,
    ) -> None:
        super().__init__(parent)
        self._shield = shield
        self._keyboard_hint: QLabel | None = None
        self._payload = payload
        self._response: tuple[str, str | None] | None = None
        self._deny_btn: QPushButton | None = None
        self._clear_of: QRect | None = None
        # Même couche que le popup (WindowStaysOnTopHint) : sans ce drapeau, xfwm
        # et consorts ouvrent la confirmation SOUS le popup, donc invisible.
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        if shield is not None:
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            shield.refused.connect(self.reject)
            shield.focus_requested.connect(self.take_focus)
            shield.handed_over.connect(self._on_keyboard_received)
        self.setObjectName("confirmDialog")
        self.setWindowIcon(logo_icon())
        if parent is None:
            # Ouvert seul (tests, outils) : le thème ne vient pas d'un parent.
            self.setStyleSheet(build_stylesheet())
        self._build_ui()

    def showEvent(self, event: QShowEvent) -> None:
        """Au premier plan, focus sur « Refuser » (Entrée ne valide jamais par réflexe)."""
        super().showEvent(event)
        self.raise_()
        if self._shield is None:
            self.activateWindow()
        if self._deny_btn is not None:
            self._deny_btn.setFocus()
        QTimer.singleShot(0, self.fit_contents)
        QTimer.singleShot(_FRAME_SETTLE_MS, self, self._stay_clear)

    def take_focus(self) -> None:
        """Tab pendant une confirmation sans focus : la fenêtre demande le focus.

        Le bouclier retient le clavier jusqu'à ce qu'elle l'ait vraiment : une touche
        pressée entre-temps irait encore à l'application.
        """
        # Sur la fenêtre native : changer le drapeau du QDialog la fermerait.
        handle = self.windowHandle()
        if handle is not None:
            handle.setFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
        self.raise_()
        self.activateWindow()
        if self._shield is not None:
            self._shield.hand_over(int(self.winId()))

    def _on_keyboard_received(self) -> None:
        if self._keyboard_hint is not None:
            self._keyboard_hint.hide()

    def fit_contents(self) -> None:
        """Agrandit la fenêtre à son contenu une fois affichée.

        Le détail ne connaît sa hauteur qu'à sa largeur finale, après l'affichage ;
        la fenêtre, dimensionnée avant, rognait alors le bas de la carte (vu en VM
        sur l'accord de contrôle : la consigne d'arrêt coupée). Rien de ce que
        l'utilisateur approuve ne doit être caché.

        Hauteur nécessaire à la largeur réelle, pas ``sizeHint`` : celui-ci mesure
        les libellés repliés à une largeur arbitraire, trop étroite, et l'excédent
        gonflait la pastille du niveau.
        """
        layout = self.layout()
        layout.invalidate()
        layout.activate()
        needed = self.heightForWidth(self.width())
        if needed > self.height():
            self.resize(self.width(), needed)
        self._stay_clear()

    def keep_clear_of(self, area: QRect) -> None:
        """Zone de l'écran à ne pas recouvrir : la barre d'arrêt pendant le contrôle
        de l'ordinateur. La fenêtre s'affiche au-dessus d'elle si la place le permet
        (vu en 1280×720 : la barre, toujours au premier plan, cachait le bas du
        dialogue, et en aurait caché les boutons)."""
        self._clear_of = QRect(area)

    def _stay_clear(self) -> None:
        area = self._clear_of
        if area is None or not self.isVisible():
            return
        frame = self.frameGeometry()
        if not frame.intersects(area):
            return
        screen = self.screen().availableGeometry()
        top = max(screen.top(), area.top() - _CLEAR_MARGIN - frame.height())
        self.move(frame.x(), top)

    @property
    def response(self) -> tuple[str, str | None]:
        """``(decision, scope)`` choisi. Si la fenêtre est fermée → ``('deny', None)``."""
        return self._response or ("deny", None)

    # pylint: disable-next=too-many-locals,too-many-statements
    def _build_ui(self) -> None:
        risk_level = int(self._payload.get("risk_level", 1))
        tool = str(self._payload.get("tool", ""))
        summary = str(self._payload.get("summary", ""))
        args = self._payload.get("args", {})
        # Élévation : flag explicite du policy_engine, vrai seulement si l'outil
        # passera par polkit (ex. pacman -S). Jamais déduit du niveau : annoncer un
        # mot de passe qui ne sera pas demandé tromperait l'utilisateur.
        requires_elevation = bool(self._payload.get("requires_elevation", False))
        allowed_scopes = self._payload.get("allowed_scopes") or []
        control = bool(self._payload.get("control", False))
        after_reading = [str(p) for p in self._payload.get("after_reading") or []]
        imitated = bool(self._payload.get("imitated_conversation", False))

        title = tr(CONTROL_TITLE) if control else tr("Confirmation requise")
        if requires_elevation:
            title += tr(" — privilèges élevés")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        badge_row = QHBoxLayout()
        badge = _LEVEL_BADGE.get(risk_level)
        level_label = QLabel(
            tr(badge) if badge else tr("NIVEAU {level}", level=risk_level)
        )
        level_label.setObjectName("riskBadge")
        level_label.setProperty("level", str(min(max(risk_level, 1), 2)))
        badge_row.addWidget(level_label)
        badge_row.addStretch()
        layout.addLayout(badge_row)

        heading = QLabel(
            tr(CONTROL_HEADING)
            if control
            else tr("My_OS demande votre accord pour « {tool} »", tool=tool)
        )
        heading.setObjectName("dialogTitle")
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        layout.addWidget(heading)

        # Détail en texte échappé, dans une carte à hauteur ajustée (défilement
        # interne au-delà) ; aucun lien suivi, aucune ressource chargée.
        card = QFrame()
        card.setObjectName("confirmDetails")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 8, 10, 8)
        # Demande de contrôle : texte court et fixe, montré en entier (sans défilement).
        details = RichText(
            object_name="confirmText", max_height=None if control else 240
        )
        card_layout.addWidget(details)
        if control:
            # La demande montrée est celle que l'utilisateur a tapée (cf. daemon).
            request = str(args.get("demande", "")) if isinstance(args, dict) else ""
            quoted = tr("« {text} »", text=request)
            details.setHtml(
                '<table cellspacing="0" cellpadding="4">'
                f"<tr>{_LABEL_CELL}{html.escape(tr('Demande'))}</td>"
                f"{_VALUE_CELL}{html.escape(quoted)}</td></tr>"
                f"<tr>{_LABEL_CELL}{html.escape(tr('Accès'))}</td>"
                f"{_VALUE_CELL}{html.escape(summary)}</td></tr>"
                f"<tr>{_LABEL_CELL}{html.escape(tr('Arrêt'))}</td>"
                f"{_VALUE_CELL}{html.escape(tr(CONTROL_STOP))}</td></tr>"
                "</table>"
            )
        else:
            # Outils de l'écran : la cible technique résolue par le daemon (fenêtre,
            # pid, coordonnées) n'est pas montrée telle quelle, la ligne « Action »
            # la décrit en clair.
            shown = (
                {k: v for k, v in args.items() if k != "target"}
                if isinstance(args, dict)
                else args
            )
            args_str = json.dumps(shown, ensure_ascii=False, indent=2)
            details.setHtml(
                '<table cellspacing="0" cellpadding="4">'
                f"<tr>{_LABEL_CELL}{html.escape(tr('Outil'))}</td>"
                f'<td style="font-family:monospace">{html.escape(tool)}</td></tr>'
                f"<tr>{_LABEL_CELL}{html.escape(tr('Action'))}</td>"
                f"{_VALUE_CELL}{html.escape(summary)}</td></tr>"
                f"<tr>{_LABEL_CELL}{html.escape(tr('Arguments'))}</td>"
                f'<td style="white-space:pre-wrap; font-family:monospace">'
                f"{html.escape(args_str)}</td></tr>"
                "</table>"
            )
        layout.addWidget(card)

        if after_reading and not control:
            files = ", ".join(after_reading[:_AFTER_READING_MAX])
            if len(after_reading) > _AFTER_READING_MAX:
                files += ", …"
            reading = QLabel(tr(AFTER_READING, files=files))
            reading.setObjectName("readingWarning")
            reading.setTextFormat(Qt.TextFormat.PlainText)
            reading.setWordWrap(True)
            layout.addWidget(reading)

        if imitated and not control:
            imitation = QLabel(tr(IMITATED_CONVERSATION))
            imitation.setObjectName("imitationWarning")
            imitation.setTextFormat(Qt.TextFormat.PlainText)
            imitation.setWordWrap(True)
            layout.addWidget(imitation)

        if requires_elevation:
            warning = QLabel(
                tr(
                    "⚠ Action sensible : nécessite une élévation de privilèges "
                    "via polkit (mot de passe administrateur) lors de l'exécution."
                )
            )
            warning.setObjectName("elevationWarning")
            warning.setWordWrap(True)
            layout.addWidget(warning)

        if risk_level >= 2:
            reinforced = QLabel(
                tr(CONTROL_HINT)
                if control
                else tr(
                    "Confirmation renforcée : cette action est redemandée à chaque fois."
                )
            )
            reinforced.setObjectName("dialogHint")
            reinforced.setWordWrap(True)
            layout.addWidget(reinforced)

        if self._shield is not None:
            hint = QLabel(tr(KEYBOARD_HINT))
            hint.setObjectName("keyboardHint")
            hint.setWordWrap(True)
            # Sa place reste prise une fois caché : sinon la pastille s'étire.
            policy = hint.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            hint.setSizePolicy(policy)
            layout.addWidget(hint)
            self._keyboard_hint = hint

        layout.addSpacing(4)
        button_row = QHBoxLayout()
        button_row.setSpacing(8)

        deny_btn = QPushButton(tr("Refuser"))
        deny_btn.setObjectName("denyButton")
        deny_btn.clicked.connect(lambda: self._respond("deny", None))
        # Entrée = Refuser : la fenêtre peut s'ouvrir pendant la frappe, une
        # approbation doit toujours être un choix explicite.
        deny_btn.setDefault(True)
        button_row.addWidget(deny_btn)
        button_row.addStretch()
        self._deny_btn = deny_btn

        once_btn = QPushButton(tr(CONTROL_APPROVE) if control else tr("Une fois"))
        once_btn.setObjectName("approveButton")
        once_btn.setProperty("danger", "true" if risk_level >= 2 else "false")
        once_btn.clicked.connect(lambda: self._respond("approve_once", None))
        button_row.addWidget(once_btn)

        # Portées de grant : seulement celles proposées par le daemon (aucune au
        # niveau 2). Le daemon ignore de toute façon une portée non proposée.
        if "this_folder" in allowed_scopes:
            folder_btn = QPushButton(tr("Pour ce dossier"))
            folder_btn.clicked.connect(
                lambda: self._respond("approve_scope", "this_folder")
            )
            button_row.addWidget(folder_btn)

        if "session" in allowed_scopes:
            session_btn = QPushButton(tr("Pour cette session"))
            session_btn.clicked.connect(
                lambda: self._respond("approve_scope", "session")
            )
            button_row.addWidget(session_btn)

        layout.addLayout(button_row)

        # Échap par défaut Qt ferme via reject() → response reste None → "deny".
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def _respond(self, decision: str, scope: str | None) -> None:
        self._response = (decision, scope)
        self.accept()
