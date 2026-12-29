"""Outils du contrôle de l'ordinateur exposés au modèle.

Sept outils, tous de **niveau 1** et tous soumis à la session de contrôle accordée
par l'utilisateur pour la requête (cf. :data:`permissions.risk_levels.COMPUTER_TOOLS`) :

* ``observe_screen`` — fenêtres + éléments numérotés de la fenêtre active ;
* ``click`` — clic sur un élément de la dernière observation (par son numéro) ;
* ``type_text`` — saisie au clavier (dans un élément, ou là où est le focus) ;
* ``press_keys`` — touche ou combinaison (« ctrl+s », « Entrée ») ;
* ``scroll`` — défilement ;
* ``open_app`` — lance une application installée par son nom (déjà ouverte : passe
  à sa fenêtre) ;
* ``focus_window`` — passe à une autre fenêtre.

Chaque action renvoie la **nouvelle observation** : le modèle voit l'effet de son
action sans un tour de plus (un tour du modèle local coûte des secondes).

**Cible réelle.** ``normalize_args`` résout ce que l'action vise vraiment (fenêtre
sous le point, application, élément, champ focalisé), depuis l'état de l'écran et
jamais depuis ce que dit le modèle (une clé ``target`` fournie par lui est jetée).
La liste de blocage, l'escalade, la confirmation et l'audit jugent cette cible —
comme le chemin réel des outils fichiers. Juste avant d'agir, ``run`` revérifie que
la cible n'a pas changé (une fenêtre surgie entre-temps fait échouer l'action).

Aucune vérification de permission ici (rôle exclusif du ``policy_engine``). Les
textes (résultats, descriptions des actions) sont dans la langue de la requête ; la
cible, elle, ne dépend pas de la langue.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import ClassVar

from core.i18n import N_, tr
from permissions.risk_levels import (
    ACTIVATION_KEYS,
    COMMAND_LAUNCHERS,
    DESKTOP_SESSION_COMBOS,
    DESTRUCTIVE_COMBOS,
    LAUNCHER_COMBOS,
    LOCK_COMBOS,
    SYSTEM_SETTINGS_APPS,
    TERMINAL_APPS,
    app_keys,
    is_destructive_label,
)
from tools.base_tool import BaseTool, ToolResult
from tools.computer.apps import AppEntry
from tools.computer.backend import ComputerBackend
from tools.computer.keys import MAX_REPEAT, combo_parts, parse_combo
from tools.computer.screen import (
    ROLE_LABELS,
    VALUE_ROLES,
    Element,
    Rect,
    Window,
    describe_window,
    format_observation,
    quoted,
    role_label,
)
from tools.computer.x11 import ControlStopped, DesktopError

# Attente après une action, le temps que l'interface se mette à jour (s).
SETTLE_CLICK = 0.7
SETTLE_TYPE = 0.4
SETTLE_KEYS = 0.7
SETTLE_SCROLL = 0.5
SETTLE_FOCUS = 0.6
APP_WINDOW_TIMEOUT = 12.0
_APP_POLL = 0.3
# Binaires qui lancent autre chose (lanceur, interpréteur) : ils ne désignent pas une
# application, donc jamais une fenêtre déjà ouverte (open_app).
_LAUNCHERS: frozenset[str] = frozenset(
    {
        # lanceurs
        "env",
        "sh",
        "bash",
        "flatpak",
        "snap",
        "gio",
        "exo-open",
        "xdg-open",
        # interpréteurs
        "python",
        "python3",
        "java",
        "wine",
    }
)
# Texte tapé au plus par appel, et par morceau : la fenêtre et le garde sont revérifiés
# entre deux morceaux. L'arrêt (Échap, ■) coupe aussi le morceau en cours : son xdotool
# est tué avant que le popup ne revienne (cf. x11.X11Desktop.set_guard).
MAX_TEXT = 2000
_CHUNK = 16
# Morceaux d'un texte : chaque retour à la ligne à part, tapé par la touche Entrée
# (« xdotool type » envoie Linefeed, que GTK ignore : la ligne se perdait).
_PIECES = re.compile(rf"\n|[^\n]{{1,{_CHUNK}}}")
# Attente après cette Entrée : si elle ferme la fenêtre (dialogue), la vérification du
# morceau suivant le voit avant de taper dans celle qui était dessous.
_SETTLE_LINE = 0.1
_DIRECTIONS = {
    "up": "up",
    "haut": "up",
    "down": "down",
    "bas": "down",
    "left": "left",
    "gauche": "left",
    "right": "right",
    "droite": "right",
}
_BUTTONS = {
    "left": "left",
    "gauche": "left",
    "right": "right",
    "droit": "right",
    "middle": "middle",
}
# Messages renvoyés au modèle, traduits à l'envoi (``tr``).
NO_OBSERVATION = N_(
    "Aucune observation de l'écran en cours : appelez d'abord observe_screen, puis "
    "utilisez les numéros de la DERNIÈRE observation."
)
STOPPED = N_("Contrôle arrêté par l'utilisateur : aucune action n'a été faite.")
SCREEN_CHANGED = N_(
    "L'écran a changé depuis l'observation (une autre fenêtre est maintenant "
    "visée) : action annulée. Observez à nouveau l'écran."
)
ELEMENT_MOVED = N_(
    "L'élément visé n'est plus à cet endroit (l'écran a changé depuis "
    "l'observation) : action annulée. Observez à nouveau l'écran."
)
# Directions de défilement, dans une phrase (« Faire défiler vers le bas »).
_DIRECTION_LABELS = {
    "up": N_("le haut"),
    "down": N_("le bas"),
    "left": N_("la gauche"),
    "right": N_("la droite"),
}
# Caractères tapés : retour à la ligne et tabulation, jamais d'autre caractère de
# contrôle (un Échap tapé dans le texte couperait le contrôle, par exemple).
_TYPABLE_CONTROLS = frozenset("\n\t")
# Champs d'une ligne : Entrée y envoie le formulaire (ou active le bouton par défaut
# du dialogue), comme un clic sur son bouton.
_SUBMITTING_FIELDS = frozenset({"text_field", "password", "spin"})
_ENTER_KEYS = frozenset({"Return", "KP_Enter"})
# Éléments qui ne reçoivent jamais de texte : les désigner à type_text les actionnerait
# (menu ouvert, bouton pressé, lien suivi) et la frappe se perdrait. Les rôles
# incertains n'y sont pas : texte lu par OCR, cellule, élément de liste (saisie sur
# place), libellé d'un champ web, icône.
_NEVER_TYPED = frozenset(
    {
        "menu",
        "menu_item",
        "button",
        "toggle",
        "checkbox",
        "radio",
        "tab",
        "link",
        "slider",
    }
)
# Où taper à la place, du plus sûr au moins sûr (jamais un terminal, jamais un champ de
# mot de passe) ; au plus tant de numéros proposés.
_FIELD_ROLES = (("text_field",), ("document",), ("combo", "spin"))
_MAX_FIELDS = 5
# Sans aucun texte de l'écran (une donnée) : des numéros et des rôles seulement.
_NOT_A_FIELD = N_(
    "type_text : [{number}] ({role}) n'est pas un champ : rien n'a été cliqué ni tapé."
)
_USE_FIELD = N_("Recommencez avec le numéro d'un champ : {fields}.")
_OPEN_FIELD = N_(
    "Aucun champ dans la dernière observation : cliquez d'abord (click) sur ce qui en "
    "ouvre un, puis tapez."
)
# Éléments où la frappe s'écrit : ni le clic qui y met le focus ni une espace n'y
# déclenchent quoi que ce soit, même nommés « Envoyer un message ». Entrée, si.
_TYPED_ROLES = VALUE_ROLES | {"password"}
# Éléments que la touche Tab n'atteint pas : du texte affiché.
_UNREACHED_ROLES = frozenset({"label", "heading", "status"})
_SUBMITS = N_(" — Entrée peut déclencher le bouton « {button} »")
_PRESSES = N_(" — la frappe peut déclencher « {label} »")
# Un autre programme tient le clavier : la raison d'un blocage, dite au modèle.
_GRABBED = N_(
    " — une autre fenêtre (menu ouvert, « Log out »…) tient le clavier : fermez-la "
    "d'abord par Échap"
)
_SESSION = N_(" — ouvrirait la fermeture de session")


@dataclass
class ScreenContext:
    """Ce que les outils partagent : le bureau et ce qui appartient à My_OS.

    ``myos_pids`` et ``stop_rect`` viennent de la session de contrôle du daemon :
    processus du popup (ses fenêtres ne sont jamais des cibles) et bouton d'arrêt.
    ``sleep`` est injectable (tests sans attente).
    """

    backend: ComputerBackend
    myos_pids: Callable[[], set[int]] = field(default=set)
    stop_rect: Callable[[], Rect | None] = field(default=lambda: None)
    sleep: Callable[[float], None] = time.sleep


def _err(message: str) -> ToolResult:
    return ToolResult(success=False, output=message, reversible=False)


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip().strip("[]w").strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def _target_of(args: dict) -> dict:
    target = args.get("target")
    return target if isinstance(target, dict) else {}


def _element_phrase(args: dict) -> str:
    """« [3] bouton « Supprimer » » : l'élément visé tel que l'utilisateur le voit."""
    target = _target_of(args)
    role = str(target.get("role", ""))
    label = role_label(role) if role in ROLE_LABELS else tr("élément")
    name = f" {quoted(str(target['name']))}" if target.get("name") else ""
    number = f"[{args['element']}] " if args.get("element") is not None else ""
    return f"{number}{label}{name}"


def _in_window(args: dict) -> str:
    """« dans « Fenêtre » (app) », ou « sur le bureau » (aucune fenêtre visée)."""
    target = _target_of(args)
    window = target.get("window")
    if window and target.get("window_id"):
        return tr(" dans {window}", window=window)
    return tr(" sur le bureau")


def _submits(target: dict) -> str:
    """« — Entrée peut déclencher le bouton « Envoyer » », si Entrée l'enverrait."""
    return tr(_SUBMITS, button=target["submits"]) if target.get("submits") else ""


def _presses(target: dict) -> str:
    """« — la frappe peut déclencher « Supprimer » », si elle l'actionnerait."""
    return tr(_PRESSES, label=target["presses"]) if target.get("presses") else ""


def _grab_note(target: dict) -> str:
    """« — une autre fenêtre … tient le clavier … », si c'est le cas."""
    return tr(_GRABBED) if target.get("keyboard_grabbed") else ""


def _as_bool(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "oui", "yes")
    return bool(value)


class _ScreenTool(BaseTool):  # pylint: disable=abstract-method
    """Base commune : contexte partagé, résolution de cible, observation finale."""

    risk_level = 1
    # Sous-classes : True si un libellé destructeur (« Supprimer ») escalade.
    _label_escalates: ClassVar[bool] = False

    def __init__(self, context: ScreenContext) -> None:
        self._ctx = context

    @property
    def _backend(self) -> ComputerBackend:
        return self._ctx.backend

    # ---- cible ---------------------------------------------------------------
    def _target(
        self,
        window: Window | None,
        *,
        point: tuple[int, int] | None = None,
        element: Element | None = None,
    ) -> dict:
        """Cible réelle d'une action, telle que la jugent les permissions."""
        target: dict = {
            "window": describe_window(window) if window else tr("bureau"),
            "window_id": window.id if window else 0,
            "app": window.app if window else "",
            "instance": window.instance if window else "",
            "pid": window.pid if window else None,
            "myos": bool(window and window.pid in self._ctx.myos_pids()),
            "locked": self._backend.screen_locked(),
            # Un autre programme tient le clavier : les touches n'iraient pas à la
            # fenêtre ci-dessus, et une confirmation s'afficherait sous lui.
            "keyboard_grabbed": self._backend.keyboard_grabbed(),
        }
        if element is not None:
            target["role"] = element.role
            target["name"] = element.name
            target["source"] = element.source
        if point is not None:
            target["x"], target["y"] = point
            stop = self._ctx.stop_rect()
            target["stop_button"] = bool(stop and stop.contains(*point))
        return target

    def _element(self, number: object) -> Element | None:
        last = self._backend.last
        index = _as_int(number)
        if last is None or index is None:
            return None
        return last.element(index)

    def _point_target(self, element: Element) -> dict:
        point = element.rect.center
        return self._target(
            self._backend.window_at(*point), point=point, element=element
        )

    def _focus_target(self) -> dict:
        """Cible d'une saisie au clavier : la fenêtre active et son champ focalisé."""
        window = self._backend.active_window()
        focused = self._backend.focused_element() if window else None
        return self._target(window, element=self._as_read(window, focused))

    def _as_read(
        self, window: Window | None, element: Element | None
    ) -> Element | None:
        """``element`` avec le nom lu dessus (OCR) à la dernière observation, s'il n'en
        a pas : le focus se relit par l'accessibilité seule, et Entrée sur un
        bouton-image « Supprimer » se jugerait sinon sans son libellé."""
        last = self._backend.last
        if element is None or element.name or last is None or last.active is None:
            return element
        if window is None or last.active.id != window.id:
            return element
        for seen in last.elements:
            if (
                seen.source == "ocr"
                and seen.role == element.role
                and seen.rect.overlap_ratio(element.rect) > 0.8
            ):
                return replace(element, name=seen.name, source=seen.source)
        return element

    def _mark_submit(self, target: dict) -> None:
        """Entrée dans un champ d'une ligne envoie le formulaire, comme un clic sur son
        bouton : si la fenêtre (dernière observation) montre un bouton au libellé
        sortant ou destructeur (« Submit », « Envoyer », « Supprimer »…), la cible
        le note et l'action est escaladée comme son clic. Sans focus connu, rien."""
        if target.get("role") not in _SUBMITTING_FIELDS:
            return
        for element in self._shown(target):
            if element.role == "button" and is_destructive_label(element.name):
                target["submits"] = element.name
                return

    def _shown(self, target: dict) -> list[Element]:
        """Éléments de la fenêtre visée dans la dernière observation (vide si celle-ci
        montrait une autre fenêtre)."""
        last = self._backend.last
        if last is None or last.active is None or last.active.id != target["window_id"]:
            return []
        return last.elements

    def escalate(self, args: dict) -> int:
        """Niveau 2 pour un terminal ou un lanceur de commandes, les paramètres du
        système, Entrée qui enverrait un formulaire au bouton sensible, une frappe qui
        actionnerait un élément sensible, ou (clic) une action irréversible annoncée
        par le libellé visé."""
        target = args.get("target")
        if not isinstance(target, dict):
            return self.risk_level
        if target.get("submits") or target.get("presses"):
            return 2
        keys = app_keys(str(target.get("app", "")), str(target.get("instance", "")))
        if (
            keys & (TERMINAL_APPS | COMMAND_LAUNCHERS)
            or target.get("role") == "terminal"
        ):
            return 2
        if target.get("terminal"):  # open_app d'une entrée qui ouvre un terminal
            return 2
        if keys & SYSTEM_SETTINGS_APPS:
            return 2
        if self._label_escalates and is_destructive_label(str(target.get("name", ""))):
            return 2
        return self.risk_level

    # ---- exécution -------------------------------------------------------------
    def _still(self, target: dict, window: Window | None) -> str | None:
        """Message d'erreur si la fenêtre visée n'est plus celle qui a été jugée."""
        expected = target.get("window_id", 0)
        current = window.id if window else 0
        if expected != current:
            return tr(SCREEN_CHANGED)
        return None

    def _moved(self, target: dict) -> str | None:
        """Message d'erreur si l'élément accessible visé n'est plus sous le point.

        Relu juste avant le clic : une confirmation a pu laisser à l'application le
        temps de changer (liste qui défile, dialogue qui se remplace), et le clic
        tomberait alors sur autre chose que ce que l'utilisateur a approuvé. Un
        texte lu par OCR n'est pas relu (trop lent) : sa fenêtre l'est toujours, et
        l'élément sans nom qui le portait doit être encore là, toujours sans nom.
        """
        if target.get("role") == "ocr" or not target.get("name"):
            return None
        name = target["name"] if target.get("source") == "a11y" else ""
        point = int(target["x"]), int(target["y"])
        found = self._backend.accessible_at(*point)
        same = any(e.name == name and e.role == target.get("role") for e in found)
        return None if same else tr(ELEMENT_MOVED)

    def _refocus(self, target: dict) -> None:
        """Rend le focus à la fenêtre visée s'il l'a perdu (une confirmation vient de
        s'afficher par-dessus, par exemple). La fenêtre doit toujours exister."""
        expected = int(target.get("window_id", 0) or 0)
        current = self._backend.active_window()
        if not expected or (current is not None and current.id == expected):
            return
        if any(w.id == expected for w in self._backend.windows()):
            self._backend.activate(expected)
            self._ctx.sleep(0.3)

    def _observed(self, summary: str, settle: float) -> ToolResult:
        """Attend que l'interface se mette à jour, puis renvoie la nouvelle observation."""
        self._ctx.sleep(settle)
        try:
            observation = self._backend.observe()
        except DesktopError as exc:
            return ToolResult(
                success=True,
                output=tr(
                    "{summary}\n(Observation impossible : {error}.)",
                    summary=summary,
                    error=exc,
                ),
            )
        return ToolResult(
            success=True,
            output=f"{summary}\n\n{format_observation(observation)}",
            image=observation.image,
        )

    def _guarded(self, action: Callable[[], ToolResult]) -> ToolResult:
        try:
            # Arrêté entre deux actions : « arrêté par l'utilisateur », et non un écran
            # qui aurait changé (le popup revenu à l'arrêt a pris le focus).
            self._backend.check_guard()
            return action()
        except ControlStopped:
            return _err(tr(STOPPED))
        except DesktopError as exc:
            return _err(tr("{tool} : {error}", tool=self.name, error=exc))


class ObserveScreen(_ScreenTool):
    """Observe l'écran : fenêtres et éléments numérotés de la fenêtre active."""

    name = "observe_screen"
    description = (
        "Regarde l'écran : fenêtres ouvertes et éléments visibles de la fenêtre "
        "active, chacun avec un numéro."
    )
    risk_level = 1
    parameters: ClassVar[dict] = {}

    def normalize_args(self, args: dict) -> dict:
        """Aucun argument."""
        return {}

    def describe(self, args: dict) -> str | None:
        """« Regarder l'écran »."""
        return tr("Regarder l'écran (fenêtres et éléments visibles)")

    def run(self, args: dict) -> ToolResult:
        def act() -> ToolResult:
            observation = self._backend.observe()
            return ToolResult(
                success=True,
                output=format_observation(observation),
                image=observation.image,
            )

        return self._guarded(act)


class Click(_ScreenTool):
    """Clique sur un élément de la dernière observation."""

    name = "click"
    description = "Clique sur un élément de la dernière observation, par son numéro."
    risk_level = 1
    _label_escalates = True
    parameters: ClassVar[dict] = {
        "element": "int — numéro de l'élément dans la dernière observation",
        "double": "bool — double-clic (ouvrir un fichier, une icône)",
        "button": "str — left (défaut) ou right (menu contextuel)",
    }

    def normalize_args(self, args: dict) -> dict:
        """Résout l'élément en cible réelle (fenêtre sous le point, libellé)."""
        clean = {
            "element": _as_int(args.get("element")),
            "double": _as_bool(args.get("double", False)),
            "button": _BUTTONS.get(str(args.get("button", "left")).lower(), "left"),
        }
        element = self._element(clean["element"])
        if element is not None:
            clean["target"] = self._point_target(element)
        return clean

    def describe(self, args: dict) -> str | None:
        """« Cliquer sur [3] bouton « Supprimer » dans « Fenêtre » (app) »."""
        if not _target_of(args):
            return None
        verb = (
            N_("Double-cliquer sur {element}{where}")
            if args.get("double")
            else N_("Cliquer sur {element}{where}")
        )
        if args.get("button") == "right":
            verb = N_("Clic droit sur {element}{where}")
        return tr(verb, element=_element_phrase(args), where=_in_window(args)) + (
            _grab_note(_target_of(args))
        )

    def run(self, args: dict) -> ToolResult:
        target = args.get("target")
        if self._backend.last is None:
            return _err(tr(NO_OBSERVATION))
        if not isinstance(target, dict):
            return _err(
                tr(
                    "click : numéro d'élément inconnu ({number}). Utilisez un numéro "
                    "de la dernière observation.",
                    number=args.get("element"),
                )
            )

        def act() -> ToolResult:
            x, y = int(target["x"]), int(target["y"])
            problem = self._still(target, self._backend.window_at(x, y))
            problem = problem or self._moved(target)
            if problem:
                return _err(problem)
            count = 2 if args.get("double") else 1
            self._backend.click(
                x, y, button=str(args.get("button", "left")), count=count
            )
            what = (
                N_("Double-clic sur [{number}] « {name} ».")
                if count == 2
                else N_("Clic sur [{number}] « {name} ».")
            )
            if args.get("button") == "right":
                what = N_("Clic droit sur [{number}] « {name} ».")
            name = target.get("name") or target.get("role", "")
            return self._observed(
                tr(what, number=args["element"], name=name), SETTLE_CLICK
            )

        return self._guarded(act)


class TypeText(_ScreenTool):
    """Tape un texte au clavier."""

    name = "type_text"
    description = (
        "Tape un texte au clavier dans la fenêtre active (ou dans un élément)."
    )
    risk_level = 1
    parameters: ClassVar[dict] = {
        "text": "str — texte à taper, retours à la ligne compris (touche Entrée)",
        "element": "int — (optionnel) champ où taper, numéro de la dernière observation",
        "enter": "bool — appuyer sur Entrée après le texte",
    }

    def normalize_args(self, args: dict) -> dict:
        """Texte exact + cible réelle (champ visé, ou champ qui a le focus)."""
        text = str(args.get("text", ""))
        clean: dict = {
            "text": text.replace("\r\n", "\n").replace("\r", "\n"),
            "enter": _as_bool(args.get("enter", False)),
        }
        number = _as_int(args.get("element"))
        if number is not None:
            clean["element"] = number
            element = self._element(number)
            if element is not None:
                clean["target"] = self._point_target(element)
        else:
            clean["target"] = self._focus_target()
        # Un retour à la ligne dans le texte est tapé avec Entrée : même escalade.
        enters = clean["enter"] or "\n" in clean["text"]
        if enters and isinstance(clean.get("target"), dict):
            self._mark_submit(clean["target"])
        pressed = self._pressed(clean)
        if pressed:
            clean["target"]["presses"] = pressed
        return clean

    def _pressed(self, args: dict) -> str:
        """Libellé destructeur ou sortant (« Supprimer ») que la frappe pourrait
        actionner comme un clic, vide sinon : même escalade que ``click`` et
        ``press_keys``. Trois chemins : l'élément désigné, puisque type_text clique
        dessus ; l'élément qui a le focus, par une espace ou Entrée ; et, après une
        tabulation dans le texte, un autre élément de la fenêtre."""
        target = _target_of(args)
        if not target:
            return ""
        role, name = str(target.get("role", "")), str(target.get("name", ""))
        clicked = "x" in target
        if clicked and role in _NEVER_TYPED:
            return ""  # refusé sans clic à l'exécution : rien à confirmer
        typed = args["text"] + ("\n" if args["enter"] else "")
        activates = clicked or " " in typed
        if is_destructive_label(name) and (
            "\n" in typed or (activates and role not in _TYPED_ROLES)
        ):
            return name
        moved = typed.partition("\t")[2]
        if " " in moved or "\n" in moved:
            for element in self._shown(target):
                if element.role in _TYPED_ROLES or element.role in _UNREACHED_ROLES:
                    continue
                if is_destructive_label(element.name):
                    return element.name
        return ""

    def describe(self, args: dict) -> str | None:
        """« Taper « ls » (puis Entrée) dans « Terminal » (xfce4-terminal) » : le
        texte exact, en entier, et le bouton qu'Entrée déclencherait."""
        target = _target_of(args)
        if not target:
            return None
        enter = tr(" puis Entrée") if args.get("enter") else ""
        in_field = (
            tr(" dans le champ {element}", element=_element_phrase(args))
            if args.get("element") is not None
            else ""
        )
        return (
            tr(
                "Taper « {text} »{enter}{field}{where}",
                text=args.get("text", ""),
                enter=enter,
                field=in_field,
                where=_in_window(args),
            )
            + (_submits(target) or _presses(target))
            + _grab_note(target)
        )

    def _fields(self) -> str:
        """« [7] champ de texte » : où taper dans la dernière observation (le champ qui
        a le focus s'il y en a un), vide si elle ne montre aucun champ."""
        last = self._backend.last
        fields = [
            (number, element)
            for number, element in enumerate(last.elements if last else [], start=1)
            if "disabled" not in element.states
            and any(element.role in roles for roles in _FIELD_ROLES)
        ]
        groups = [[f for f in fields if "focused" in f[1].states]]
        groups += [[f for f in fields if f[1].role in roles] for roles in _FIELD_ROLES]
        best = next((group for group in groups if group), [])
        return ", ".join(f"[{n}] {e.label}" for n, e in best[:_MAX_FIELDS])

    def _not_a_field(self, args: dict, target: dict) -> str | None:
        """Refus d'un élément désigné qui ne reçoit pas de texte (menu, bouton…)."""
        role = str(target.get("role", ""))
        if "x" not in target or role not in _NEVER_TYPED:
            return None
        refusal = tr(_NOT_A_FIELD, number=args.get("element"), role=role_label(role))
        fields = self._fields()
        advice = tr(_USE_FIELD, fields=fields) if fields else tr(_OPEN_FIELD)
        return f"{refusal} {advice}"

    def run(self, args: dict) -> ToolResult:
        text = str(args.get("text", ""))
        if not text and not args.get("enter"):
            return _err(tr("type_text : texte vide."))
        if any(ord(c) < 32 and c not in _TYPABLE_CONTROLS for c in text):
            return _err(
                tr(
                    "type_text : caractère de contrôle refusé (seuls le retour à la "
                    "ligne et la tabulation se tapent ; pour une touche, utilisez "
                    "press_keys)."
                )
            )
        if len(text) > MAX_TEXT:
            return _err(
                tr(
                    "type_text : texte trop long ({count} > {max} caractères).",
                    count=len(text),
                    max=MAX_TEXT,
                )
            )
        target = args.get("target")
        if not isinstance(target, dict):
            if self._backend.last is None:
                return _err(tr(NO_OBSERVATION))
            return _err(
                tr(
                    "type_text : numéro d'élément inconnu ({number}).",
                    number=args.get("element"),
                )
            )

        def act() -> ToolResult:
            refusal = self._not_a_field(args, target)
            if refusal:
                return _err(refusal)
            if "x" in target:  # champ désigné : clic pour y mettre le focus
                x, y = int(target["x"]), int(target["y"])
                problem = self._still(target, self._backend.window_at(x, y))
                problem = problem or self._moved(target)
                if problem:
                    return _err(problem)
                self._backend.click(x, y)
                self._ctx.sleep(0.25)
            else:
                self._refocus(target)
            for piece in _PIECES.findall(text):
                self._backend.check_guard()  # arrêt entre deux morceaux
                problem = self._still(target, self._backend.active_window())
                if problem:
                    return _err(problem)
                if piece == "\n":
                    self._backend.key("Return")
                    self._ctx.sleep(_SETTLE_LINE)
                else:
                    self._backend.type_text(piece)
            if args.get("enter"):
                self._backend.key("Return")
            suffix = tr(" puis Entrée") if args.get("enter") else ""
            return self._observed(
                tr(
                    "Texte tapé ({count} caractères){enter}.",
                    count=len(text),
                    enter=suffix,
                ),
                SETTLE_TYPE,
            )

        return self._guarded(act)


class PressKeys(_ScreenTool):
    """Appuie sur une touche ou une combinaison."""

    name = "press_keys"
    description = "Appuie sur une touche ou une combinaison (« ctrl+s », « Entrée »)."
    risk_level = 1
    parameters: ClassVar[dict] = {
        "keys": "str — combinaison, ex. ctrl+s, alt+F4, Entrée, Échap, Tab",
        "repeat": "int — nombre d'appuis (défaut 1)",
    }

    def normalize_args(self, args: dict) -> dict:
        """Combinaison canonique (vue par la liste de blocage) + cible réelle."""
        raw = args.get("keys", "")
        try:
            keys = parse_combo(str(raw))
            clean: dict = {"keys": keys}
        except ValueError as exc:
            clean = {"keys": str(raw), "invalid": str(exc)}
        repeat = _as_int(args.get("repeat", 1)) or 1
        clean["repeat"] = max(1, min(repeat, MAX_REPEAT))
        clean["target"] = self._focus_target()
        if "invalid" not in clean and combo_parts(clean["keys"])[1] in _ENTER_KEYS:
            self._mark_submit(clean["target"])
        return clean

    def escalate(self, args: dict) -> int:
        """En plus de la cible : Maj+Suppr (suppression définitive), les raccourcis
        qui ouvrent un terminal ou un lanceur de commandes (Ctrl+Alt+T, Alt+F2), le
        verrouillage de l'écran, et Entrée ou Espace sur un élément focalisé au
        libellé destructeur, comme son clic."""
        level = super().escalate(args)
        keys = str(args.get("keys", ""))
        if keys in DESTRUCTIVE_COMBOS or keys in LAUNCHER_COMBOS or keys in LOCK_COMBOS:
            return max(level, 2)
        _modifiers, key = combo_parts(keys)
        target = args.get("target") if isinstance(args.get("target"), dict) else {}
        if key in ACTIVATION_KEYS and is_destructive_label(str(target.get("name", ""))):
            return max(level, 2)
        return level

    def describe(self, args: dict) -> str | None:
        """« Appuyer sur « shift+Delete » (×2) dans « Fenêtre » (app) »."""
        target = _target_of(args)
        if not target:
            return None
        repeat = int(args.get("repeat", 1) or 1)
        times = f" ×{repeat}" if repeat > 1 else ""
        focus = (
            tr(", focus sur {element}", element=_element_phrase(args))
            if target.get("name")
            else ""
        )
        session = (
            tr(_SESSION)
            if args.get("keys") in DESKTOP_SESSION_COMBOS
            and not target.get("window_id")
            else ""
        )
        return (
            tr(
                "Appuyer sur « {keys} »{times}{where}{focus}",
                keys=args.get("keys", ""),
                times=times,
                where=_in_window(args),
                focus=focus,
            )
            + session
            + _submits(target)
            + _grab_note(target)
        )

    def run(self, args: dict) -> ToolResult:
        if args.get("invalid"):
            return _err(tr("press_keys : {error}.", error=args["invalid"]))
        target = args.get("target") or {}

        def act() -> ToolResult:
            self._refocus(target)
            problem = self._still(target, self._backend.active_window())
            if problem:
                return _err(problem)
            self._backend.key(str(args["keys"]), repeat=int(args.get("repeat", 1)))
            times = f" ×{args['repeat']}" if int(args.get("repeat", 1)) > 1 else ""
            return self._observed(
                tr("Touches « {keys} »{times}.", keys=args["keys"], times=times),
                SETTLE_KEYS,
            )

        return self._guarded(act)


class Scroll(_ScreenTool):
    """Fait défiler la fenêtre active (ou un élément)."""

    name = "scroll"
    description = (
        "Fait défiler la fenêtre active (ou un élément) vers le haut ou le bas."
    )
    risk_level = 1
    parameters: ClassVar[dict] = {
        "direction": "str — up, down, left ou right",
        "amount": "int — crans de molette (défaut 3)",
        "element": "int — (optionnel) élément sous lequel défiler",
    }

    def normalize_args(self, args: dict) -> dict:
        """Direction, crans, point de défilement réel."""
        direction = _DIRECTIONS.get(str(args.get("direction", "down")).strip().lower())
        amount = _as_int(args.get("amount", 3)) or 3
        clean: dict = {
            "direction": direction or str(args.get("direction")),
            "amount": max(1, min(amount, 15)),
        }
        number = _as_int(args.get("element"))
        element = self._element(number) if number is not None else None
        if number is not None:
            clean["element"] = number
        if element is not None:
            clean["target"] = self._point_target(element)
        else:
            window = self._backend.active_window()
            if window is not None:
                area = window.content or window.rect
                clean["target"] = self._target(window, point=area.center)
        return clean

    def describe(self, args: dict) -> str | None:
        """« Faire défiler vers le bas ×3 dans « Fenêtre » (app) »."""
        if not _target_of(args):
            return None
        direction = str(args.get("direction"))
        way = (
            tr(_DIRECTION_LABELS[direction])
            if direction in _DIRECTION_LABELS
            else direction
        )
        return tr(
            "Faire défiler vers {direction} ×{amount}{where}",
            direction=way,
            amount=args.get("amount", 3),
            where=_in_window(args),
        ) + _grab_note(_target_of(args))

    def run(self, args: dict) -> ToolResult:
        if args.get("direction") not in ("up", "down", "left", "right"):
            return _err(tr("scroll : direction attendue up, down, left ou right."))
        target = args.get("target")
        if not isinstance(target, dict) or "x" not in target:
            return _err(tr("scroll : rien à faire défiler (aucune fenêtre active)."))

        def act() -> ToolResult:
            x, y = int(target["x"]), int(target["y"])
            problem = self._still(target, self._backend.window_at(x, y))
            if problem:
                return _err(problem)
            self._backend.scroll(x, y, str(args["direction"]), int(args["amount"]))
            return self._observed(
                tr(
                    "Défilement {direction} ×{amount}.",
                    direction=args["direction"],
                    amount=args["amount"],
                ),
                SETTLE_SCROLL,
            )

        return self._guarded(act)


class FocusWindow(_ScreenTool):
    """Passe à une autre fenêtre ouverte."""

    name = "focus_window"
    description = (
        "Passe à une fenêtre ouverte, par son numéro [wN] de la dernière observation."
    )
    risk_level = 1
    parameters: ClassVar[dict] = {"window": "int — numéro N de la fenêtre [wN]"}

    def normalize_args(self, args: dict) -> dict:
        """Fenêtre visée, depuis la dernière observation."""
        number = _as_int(args.get("window"))
        clean: dict = {"window": number}
        last = self._backend.last
        window = (
            last.window(number) if last is not None and number is not None else None
        )
        if window is not None:
            clean["target"] = self._target(window)
        return clean

    def describe(self, args: dict) -> str | None:
        """« Passer à la fenêtre « Titre » (app) »."""
        target = _target_of(args)
        window = target.get("window")
        if not window:
            return None
        return tr("Passer à la fenêtre {window}", window=window) + _grab_note(target)

    def run(self, args: dict) -> ToolResult:
        target = args.get("target")
        if self._backend.last is None:
            return _err(tr(NO_OBSERVATION))
        if not isinstance(target, dict):
            return _err(
                tr(
                    "focus_window : fenêtre inconnue (w{number}).",
                    number=args.get("window"),
                )
            )

        def act() -> ToolResult:
            self._backend.activate(int(target["window_id"]))
            return self._observed(
                tr("Fenêtre {window} au premier plan.", window=target["window"]),
                SETTLE_FOCUS,
            )

        return self._guarded(act)


class OpenApp(_ScreenTool):
    """Lance une application installée par son nom, ou passe à sa fenêtre.

    Déjà ouverte, l'application n'est pas relancée : sa fenêtre passe au premier
    plan. Vu en VM : « Dans Firefox, remplis le formulaire… » faisait d'abord
    ouvrir Firefox, et une seconde fenêtre (page d'accueil) recouvrait le bureau.
    """

    name = "open_app"
    description = (
        "Ouvre une application installée par son nom (« Firefox », « Mousepad ») ; "
        "déjà ouverte, passe à sa fenêtre."
    )
    risk_level = 1
    parameters: ClassVar[dict] = {"name": "str — nom de l'application"}

    def normalize_args(self, args: dict) -> dict:
        """Application réellement lancée (fichier .desktop trouvé)."""
        name = str(args.get("name", "")).strip()
        clean: dict = {"name": name}
        entry = self._backend.find_app(name) if name else None
        if entry is not None:
            clean["target"] = {
                "window": entry.label,
                "app": entry.app_id,
                "instance": entry.executable,
                "desktop_file": entry.path,
                "command": entry.command,
                "terminal": entry.opens_terminal,
                "locked": self._backend.screen_locked(),
                "keyboard_grabbed": self._backend.keyboard_grabbed(),
            }
        return clean

    def describe(self, args: dict) -> str | None:
        """« Ouvrir l'application … (commande) »."""
        target = _target_of(args)
        if not target:
            return None
        command = f" ({target['command']})" if target.get("command") else ""
        return tr(
            "Ouvrir l'application « {name} »{command}",
            name=target.get("window", ""),
            command=command,
        ) + _grab_note(target)

    def run(self, args: dict) -> ToolResult:
        name = str(args.get("name", ""))
        entry = self._backend.find_app(name) if name else None
        target = args.get("target")
        if entry is None or not isinstance(target, dict):
            known = ", ".join(self._backend.app_names())
            return _err(
                tr(
                    "open_app : aucune application « {name} ». Installées : {known}.",
                    name=name,
                    known=known,
                )
            )
        if entry.path != target.get("desktop_file"):
            return _err(
                tr("open_app : le catalogue d'applications a changé, réessayez.")
            )

        def act() -> ToolResult:
            existing = self._open_window(entry)
            if existing is not None:
                if not existing.active:
                    self._backend.activate(existing.id)
                return self._observed(
                    tr(
                        "{app} est déjà ouvert : fenêtre {window} au premier plan (pas "
                        "de nouvelle fenêtre).",
                        app=entry.label,
                        window=describe_window(existing),
                    ),
                    SETTLE_FOCUS,
                )
            before = {w.id for w in self._backend.windows()}
            self._backend.launch(entry)
            waited = 0.0
            new: Window | None = None
            while waited < APP_WINDOW_TIMEOUT and new is None:
                self._ctx.sleep(_APP_POLL)
                waited += _APP_POLL
                new = next(
                    (w for w in self._backend.windows() if w.id not in before), None
                )
            if new is None:
                return self._observed(
                    tr(
                        "{app} lancé, mais aucune nouvelle fenêtre n'est apparue en "
                        "{seconds} s (déjà ouvert ?).",
                        app=entry.label,
                        seconds=f"{APP_WINDOW_TIMEOUT:.0f}",
                    ),
                    0.0,
                )
            if not new.active:
                self._backend.activate(new.id)
            return self._observed(tr("{app} ouvert.", app=entry.label), SETTLE_FOCUS)

        return self._guarded(act)

    def _open_window(self, entry: AppEntry) -> Window | None:
        """Fenêtre déjà ouverte de l'application : l'active, sinon la plus haute.

        Même reconnaissance que les permissions (:func:`app_keys` de la classe X11
        et de l'instance, contre l'identifiant ``.desktop`` et le binaire, sauf un
        lanceur). Les fenêtres de My_OS ne sont jamais reprises.
        """
        keys = app_keys(entry.app_id, entry.executable) - _LAUNCHERS
        mine = self._ctx.myos_pids()
        found = [
            w
            for w in self._backend.windows()  # de la plus haute à la plus basse
            if w.pid not in mine and app_keys(w.app, w.instance) & keys
        ]
        return next((w for w in found if w.active), found[0] if found else None)


def build_computer_tools(context: ScreenContext) -> dict[str, BaseTool]:
    """Registre des outils de l'écran, partageant le même contexte."""
    tools = (
        ObserveScreen(context),
        Click(context),
        TypeText(context),
        PressKeys(context),
        Scroll(context),
        OpenApp(context),
        FocusWindow(context),
    )
    return {tool.name: tool for tool in tools}
