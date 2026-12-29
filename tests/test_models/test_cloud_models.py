"""Tests du catalogue des modèles cloud : noms, efforts conseillés, plafonds."""

# pylint: disable=missing-function-docstring
from __future__ import annotations

import pytest

from core.config import ModelConfig
from models.cloud_models import (
    CLOUD_MODELS,
    DEFAULT_MAX_TOKENS,
    EFFORT_LABELS,
    EFFORT_LEVELS,
    LARGE_MAX_TOKENS,
    is_model_id,
    model_name,
    output_limit,
    recommended_effort,
)


def test_catalogue_coherent() -> None:
    ids = [model.id for model in CLOUD_MODELS]
    assert len(set(ids)) == len(ids)
    assert ModelConfig().cloud_model in ids  # le modèle par défaut est au menu
    assert all(is_model_id(model_id) for model_id in ids)
    assert all(model.effort in EFFORT_LEVELS for model in CLOUD_MODELS)
    assert tuple(EFFORT_LABELS) == EFFORT_LEVELS


@pytest.mark.parametrize(
    ("model_id", "name"),
    [
        ("claude-opus-5-6", "Opus 5.6"),
        ("claude-sonnet-5-5", "Sonnet 5.5"),  # hors menu, nommé en configuration
        ("claude-sonnet-5", "Sonnet 5"),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001"),
        ("autre-chose", "autre-chose"),
    ],
)
def test_nom_court(model_id: str, name: str) -> None:
    assert model_name(model_id) == name


@pytest.mark.parametrize(
    "value",
    [None, 12, "", "claude-", "gpt-5", "claude-opus-5-6\n", "claude-opus 5", "../x"],
)
def test_identifiant_invalide(value: object) -> None:
    assert not is_model_id(value)


def test_effort_conseille() -> None:
    assert recommended_effort("claude-sonnet-5-6") == "medium"
    assert recommended_effort("claude-fable-5-2") == "high"
    assert recommended_effort("claude-sonnet-5-5") is None  # défaut de l'API


def test_plafond_de_sortie_suit_l_effort() -> None:
    # Au plafond de 16 000, un effort maximal pourrait se couper avant la réponse.
    for model in CLOUD_MODELS:
        assert output_limit(model.id, "medium") == DEFAULT_MAX_TOKENS
        assert output_limit(model.id, "xhigh") == LARGE_MAX_TOKENS
        assert output_limit(model.id, "max") == LARGE_MAX_TOKENS
    assert output_limit("claude-sonnet-5-6", "high") == DEFAULT_MAX_TOKENS
    assert output_limit("claude-fable-5-2", "high") == LARGE_MAX_TOKENS
    assert output_limit("claude-sonnet-5-5", None) == DEFAULT_MAX_TOKENS
