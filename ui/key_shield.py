"""Clavier retenu pendant une confirmation qui laisse le focus à l'application pilotée.

Pendant le contrôle de l'ordinateur, une confirmation qui prenait le focus annulait la
saisie en cours dans l'application : GTK abandonne l'édition d'une case de liste ou de
tableau dès que sa fenêtre perd le focus, et le texte approuvé n'allait plus nulle part
(vu en VM : renommer un espace de travail d'Xfce). La confirmation s'ouvre donc **sans
prendre le focus** (cf. :class:`ui.confirm_dialog.ConfirmDialog`) et se répond à la souris.

Le focus restant à l'application, une touche pressée par l'utilisateur irait à elle : son
Entrée, qui refuse dans toute confirmation, y validerait le formulaire en question.
Le bouclier retient donc les touches (``XGrabKey``) tant que la question est posée :

* **Entrée**, **Espace**, **Échap** : refus, comme sur « Refuser » ;
* **Tab** : la fenêtre prend le focus et se répond au clavier (la saisie en cours est
  alors perdue, comme avant). Les touches restent retenues jusqu'à ce que le serveur X
  confirme ce focus : Qt dit la fenêtre active dès son affichage, même sans lui ;
* les autres touches ne vont nulle part.

Une prise passive ne dérange l'application que si une touche est vraiment pressée. Les
raccourcis déjà pris par le bureau (Alt+Tab…) lui restent. Si les touches de refus ne
peuvent pas être retenues, :meth:`KeyShield.install` renvoie ``False`` et la confirmation
prend le focus.

X11 seulement : le contrôle de l'ordinateur n'existe pas sous Wayland.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QSocketNotifier, QTimer, Signal
from PySide6.QtGui import QGuiApplication

from core.logger import get_logger

_log = get_logger("popup.shield")

_DENY_KEYS = ("Return", "KP_Enter", "space", "Escape")
_FOCUS_KEYS = ("Tab", "ISO_Left_Tab")
# Touche dont le bureau a déjà pris une combinaison : les autres sont prises une à une
# (les huit modificateurs de X : Maj, Verr. maj., Ctrl, Mod1 à Mod5).
_ALL_MODIFIERS = range(256)
# Verr. maj. (2) et Verr. num. (16, Mod2) ne changent pas le sens d'une touche.
_PLAIN = (0, 2, 16, 18)
# Attente du focus demandé par Tab : intervalle (ms) et nombre d'essais. Au-delà, les
# touches restent retenues ; Tab le redemande.
_FOCUS_POLL_MS = 15
_FOCUS_TRIES = 200


def _open_display() -> Any:
    from Xlib import display  # pylint: disable=import-outside-toplevel

    return display.Display()


class KeyShield(QObject):
    """Retient le clavier, le temps d'une confirmation sans focus."""

    refused = Signal()
    focus_requested = Signal()
    handed_over = Signal()  # la fenêtre a le focus, le clavier lui est rendu

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        open_display: Callable[[], Any] = _open_display,
    ) -> None:
        super().__init__(parent)
        self._open_display = open_display
        self._disp: Any = None
        self._notifier: QSocketNotifier | None = None
        self._deny: set[int] = set()
        self._focus: set[int] = set()
        self._window = 0
        self._tries = 0
        self._poll = QTimer(self)
        self._poll.setInterval(_FOCUS_POLL_MS)
        self._poll.timeout.connect(self._check_focus)

    @property
    def active(self) -> bool:
        """``True`` tant que les touches sont retenues."""
        return self._disp is not None

    def install(self) -> bool:
        """Retient les touches. ``False`` si les touches de refus ne peuvent pas l'être
        (pas de X11, déjà prises par un autre programme) : rien n'est alors retenu."""
        if self.active:
            return True
        if QGuiApplication.platformName() != "xcb":
            return False
        try:
            self._disp = self._open_display()
            complete = self._grab()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log.warning("Clavier non retenu pendant la confirmation : %s", exc)
            complete = False
        if not complete:
            self.release()
            return False
        self._notifier = QSocketNotifier(
            self._disp.fileno(), QSocketNotifier.Type.Read, self
        )
        self._notifier.activated.connect(self._read)
        # Une touche a pu arriver pendant l'installation (déjà lue par python-xlib).
        QTimer.singleShot(0, self, self._read)
        return True

    def release(self) -> None:
        """Rend le clavier (idempotent). Au retour, le serveur X l'a déjà fait : la
        frappe du modèle, qui suit la réponse, n'est pas retenue."""
        self._poll.stop()
        notifier, self._notifier = self._notifier, None
        if notifier is not None:
            notifier.setEnabled(False)
            notifier.deleteLater()
        disp, self._disp = self._disp, None
        if disp is None:
            return
        try:
            from Xlib import X  # pylint: disable=import-outside-toplevel

            disp.screen().root.ungrab_key(X.AnyKey, X.AnyModifier)
            disp.ungrab_keyboard(X.CurrentTime)
            disp.sync()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log.warning("Clavier rendu à la fermeture de la connexion : %s", exc)
        finally:
            disp.close()

    def hand_over(self, window: int) -> None:
        """Rend le clavier dès que ``window`` (identifiant X) a le focus, qu'elle vient
        de demander, puis émet :attr:`handed_over`."""
        if self.active:
            self._window, self._tries = window, _FOCUS_TRIES
            self._poll.start()

    # ---- interne ---------------------------------------------------------------
    def _check_focus(self) -> None:
        self._tries -= 1
        if self._tries <= 0:
            self._poll.stop()
        try:
            focus = self._disp.get_input_focus().focus
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log.warning("Focus inconnu, clavier toujours retenu : %s", exc)
            self._poll.stop()
            self.refused.emit()  # serveur X perdu : la question ne reste pas posée
            return
        # Touches lues avec la réponse du serveur : une Entrée déjà frappée refuse.
        self._read()
        if self.active and getattr(focus, "id", focus) == self._window:
            self.release()
            self.handed_over.emit()

    def _codes(self, names: tuple[str, ...]) -> set[int]:
        from Xlib import XK  # pylint: disable=import-outside-toplevel

        XK.load_keysym_group("xkb")  # ISO_Left_Tab
        return {
            code
            for name in names
            for code, _index in self._disp.keysym_to_keycodes(XK.string_to_keysym(name))
        }

    def _grab(self) -> bool:
        from Xlib import X  # pylint: disable=import-outside-toplevel

        disp = self._disp
        self._deny = self._codes(_DENY_KEYS)
        self._focus = self._codes(_FOCUS_KEYS) - self._deny
        # Une touche de modification seule ne fait rien : la retenir ferait perdre la
        # saisie en cours pour rien.
        modifiers = {code for row in disp.get_modifier_mapping() for code in row}
        info = disp.display.info
        codes = [
            code
            for code in range(info.min_keycode, info.max_keycode + 1)
            if code in self._deny or code not in modifiers
        ]
        taken = self._try([(code, X.AnyModifier) for code in codes])
        refused = self._try(
            [(code, mask) for code, _any in taken for mask in _ALL_MODIFIERS]
        )
        return bool(self._deny) and not any(
            code in self._deny and mask in _PLAIN for code, mask in refused
        )

    def _try(self, wanted: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Prend les touches ``(code, modificateurs)`` ; renvoie celles refusées par le
        serveur (déjà prises par un autre programme)."""
        from Xlib import X, error  # pylint: disable=import-outside-toplevel

        root = self._disp.screen().root
        asked = []
        for code, mask in wanted:
            catch = error.CatchError(error.BadAccess)
            root.grab_key(
                code, mask, False, X.GrabModeAsync, X.GrabModeAsync, onerror=catch
            )
            asked.append((code, mask, catch))
        self._disp.sync()
        return [
            (code, mask) for code, mask, catch in asked if catch.get_error() is not None
        ]

    def _held(self, code: int) -> bool:
        return bool(self._disp.query_keymap()[code // 8] & (1 << (code % 8)))

    def _read(self) -> None:
        """Traite les touches retenues, une fois **relâchées** : répondre à l'appui
        rendrait le clavier touche enfoncée, et sa répétition irait à l'application."""
        from Xlib import X  # pylint: disable=import-outside-toplevel

        try:
            while self._disp is not None and self._disp.pending_events():
                event = self._disp.next_event()
                if event.type != X.KeyRelease or self._held(event.detail):
                    continue  # appui, ou répétition d'une touche tenue
                if event.detail in self._deny:
                    self.refused.emit()
                elif event.detail in self._focus:
                    self.focus_requested.emit()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            _log.warning("Lecture du clavier retenu impossible : %s", exc)
            self.refused.emit()  # plus de bouclier : la question ne reste pas posée
