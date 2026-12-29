"""Modèles Claude proposés par le mode cloud, et niveaux d'effort (cf. INTERFACES §5.5).

L'utilisateur choisit les deux dans le popup (bouton à côté de « ☁ Cloud ») ; le modèle
et l'effort partent avec chaque requête cloud. **Jamais** le LLM ne les choisit.

Module sans dépendance : le popup l'importe pour son menu, le daemon pour vérifier ce
qu'il reçoit et régler l'appel à l'API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.i18n import N_

# Niveaux d'effort de la réflexion, du plus économe au plus poussé. Les modèles de
# CLOUD_MODELS les acceptent tous les cinq (documentation de l'API, décembre 2026).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_LABELS = {
    "low": N_("Faible"),
    "medium": N_("Moyen"),
    "high": N_("Élevé"),
    "xhigh": N_("Très élevé"),
    "max": N_("Maximal"),
}


@dataclass(frozen=True)
class CloudModel:
    """Un modèle du menu : identifiant de l'API, nom court, repère et effort conseillé.

    ``hint`` situe le prix du token par rapport à Claude Sonnet 5.6 (entrée et sortie,
    tarif de l'API en décembre 2026), ou dit que c'est le modèle conseillé.
    """

    id: str
    name: str
    hint: str
    effort: str


CLOUD_MODELS = (
    CloudModel("claude-haiku-5-5", "Haiku 5.5", N_("prix ÷ 20"), "medium"),
    CloudModel("claude-sonnet-5-6", "Sonnet 5.6", N_("conseillé"), "medium"),
    CloudModel("claude-opus-5-6", "Opus 5.6", N_("prix × 2"), "medium"),
    CloudModel("claude-fable-5-2", "Fable 5.2", N_("prix × 4"), "high"),
)
_BY_ID = {model.id: model for model in CLOUD_MODELS}

# Plafond de tokens de sortie par tour, réflexion comprise (même quand son texte n'est
# pas renvoyé) : un plafond atteint coupe le tour avant la réponse ou l'appel d'outil.
# Aux efforts les plus hauts, l'API conseille de partir de 64 000.
DEFAULT_MAX_TOKENS = 16_000
LARGE_MAX_TOKENS = 64_000
_LARGE_OUTPUT = frozenset({"xhigh", "max"})

_MODEL_ID = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+){1,6}")
_VERSIONED = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?")


def is_model_id(value: object) -> bool:
    """``True`` si ``value`` a la forme d'un identifiant de modèle Claude."""
    return isinstance(value, str) and _MODEL_ID.fullmatch(value) is not None


def model_name(model_id: str) -> str:
    """Nom court d'un modèle : ``claude-opus-5-6`` → ``Opus 5.6``.

    Vaut aussi pour un modèle absent du menu, nommé dans ``config.local.yaml`` ; un
    identifiant d'une autre forme est rendu tel quel.
    """
    known = _BY_ID.get(model_id)
    if known is not None:
        return known.name
    match = _VERSIONED.fullmatch(model_id)
    if match is None:
        return model_id
    family, major, minor = match.groups()
    return f"{family.capitalize()} {major}" + (f".{minor}" if minor else "")


def recommended_effort(model_id: str) -> str | None:
    """Effort conseillé, envoyé explicitement : le défaut de l'API change d'un modèle à
    l'autre. ``None`` pour un modèle absent du menu, qui garde le défaut de l'API."""
    known = _BY_ID.get(model_id)
    return known.effort if known is not None else None


def output_limit(model_id: str, effort: str | None) -> int:
    """Plafond de tokens de sortie d'un appel, selon la réflexion attendue.

    Claude Fable réfléchit plus à effort égal : grand plafond dès ``high``.
    """
    if effort in _LARGE_OUTPUT:
        return LARGE_MAX_TOKENS
    if effort == "high" and model_id.startswith("claude-fable-"):
        return LARGE_MAX_TOKENS
    return DEFAULT_MAX_TOKENS
