"""Bouton « Sonnet 5.6 · Moyen » du popup : modèle et effort du mode cloud.

Un seul menu, deux choix : le modèle Claude et l'effort de sa réflexion (cf.
docs/INTERFACES.md §5.5). Le bouton ne fait que montrer et proposer ; le popup
enregistre le choix et le joint aux requêtes cloud.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMenu, QToolButton, QWidget

from core.i18n import tr
from models.cloud_models import (
    CLOUD_MODELS,
    EFFORT_LABELS,
    EFFORT_LEVELS,
    model_name,
    recommended_effort,
)


class CloudModelButton(QToolButton):
    """Montre le modèle et l'effort choisis, et ouvre le menu pour en changer."""

    # (identifiant du modèle, effort ou None = défaut de l'API)
    choice_changed = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("modelButton")
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.model = CLOUD_MODELS[0].id
        self.effort: str | None = None
        self.model_actions: dict[str, QAction] = {}
        self.effort_actions: dict[str, QAction] = {}
        self._build_menu()

    def set_choice(self, model: str, effort: str | None) -> None:
        """Affiche ce choix, sans émettre :attr:`choice_changed`."""
        self.model, self.effort = model, effort
        if model not in self.model_actions:
            # Modèle nommé dans la configuration : il rejoint le menu, et y reste.
            self._add_model(model)
        self.retranslate()

    def retranslate(self) -> None:
        """Texte, infobulle et menu dans la langue courante."""
        name = model_name(self.model)
        label = EFFORT_LABELS.get(self.effort or "")
        # « ▾ » : un menu s'ouvre (l'indicateur de Qt est masqué, trop discret ici).
        self.setText(f"{name} · {tr(label)}  ▾" if label else f"{name}  ▾")
        self.setToolTip(
            tr(
                "Modèle Claude du mode cloud et effort de sa réflexion.\n"
                "Plus d'effort : réponses plus lentes et plus chères.\n"
                "Le choix est gardé pour les prochaines fois."
            )
        )
        self._models_title.setText(tr("Modèle"))
        self._efforts_title.setText(tr("Effort de réflexion"))
        hints = {entry.id: entry.hint for entry in CLOUD_MODELS}
        for model, action in self.model_actions.items():
            hint = tr(hints[model]) if model in hints else tr("configuration")
            action.setText(f"{model_name(model)}\t{hint}")
            action.setChecked(model == self.model)
        advised = recommended_effort(self.model)
        for level, action in self.effort_actions.items():
            text = tr(EFFORT_LABELS[level])
            action.setText(f"{text}\t{tr('conseillé')}" if level == advised else text)
            action.setChecked(level == self.effort)

    # ---- interne -------------------------------------------------------------
    def _build_menu(self) -> None:
        """Construit le menu une fois : ensuite, seuls les textes et les coches changent
        (le vider pendant un clic détruirait l'action en train d'être cliquée)."""
        menu = self._menu = QMenu(self)
        self._models_title = menu.addAction("")
        self._models_title.setEnabled(False)
        self._separator = menu.addSeparator()
        self._efforts_title = menu.addAction("")
        self._efforts_title.setEnabled(False)
        self._model_group = QActionGroup(menu)
        self._effort_group = QActionGroup(menu)
        for entry in CLOUD_MODELS:
            self._add_model(entry.id)
        for level in EFFORT_LEVELS:
            action = menu.addAction("")
            action.setCheckable(True)
            self._effort_group.addAction(action)
            action.triggered.connect(
                lambda _checked=False, chosen=level: self._pick_effort(chosen)
            )
            self.effort_actions[level] = action
        self.setMenu(menu)

    def _add_model(self, model: str) -> None:
        action = QAction(self)
        action.setCheckable(True)
        self._model_group.addAction(action)
        action.triggered.connect(
            lambda _checked=False, chosen=model: self._pick_model(chosen)
        )
        self._menu.insertAction(self._separator, action)
        self.model_actions[model] = action

    def _pick_model(self, model: str) -> None:
        # L'effort choisi suit d'un modèle à l'autre ; sans choix, celui conseillé.
        self._pick(model, self.effort or recommended_effort(model))

    def _pick_effort(self, effort: str) -> None:
        self._pick(self.model, effort)

    def _pick(self, model: str, effort: str | None) -> None:
        if (model, effort) != (self.model, self.effort):
            self.choice_changed.emit(model, effort)
