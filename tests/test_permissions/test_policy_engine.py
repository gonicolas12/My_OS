"""Tests du choke-point : ordre impératif, escalade jamais décroissante, grants vs blocklist."""

# pylint: disable=missing-function-docstring
from __future__ import annotations

import pytest

from permissions.policy_engine import Decision, evaluate, grantable_scopes
from permissions.session_grants import RequestGrants, SessionGrants
from tools.base_tool import BaseTool, ToolResult


class _Level0(BaseTool):
    name = "read_file"
    description = "lecture"
    risk_level = 0

    def affected_paths(self, args: dict) -> list[str]:
        return [args["path"]] if "path" in args else []

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


class _Level1(BaseTool):
    name = "write_file"
    description = "écriture"
    risk_level = 1

    def affected_paths(self, args: dict) -> list[str]:
        return [args["path"]] if "path" in args else []

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


class _Level2(BaseTool):
    name = "delete_file"
    description = "suppression"
    risk_level = 2

    def affected_paths(self, args: dict) -> list[str]:
        return [args["path"]] if "path" in args else []

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


class _EscalatingTool(BaseTool):
    """Tool de niveau 1 qui escalade en 2 si ``args["sensitive"]`` est vrai."""

    name = "write_file"
    description = "écriture avec escalade"
    risk_level = 1

    def escalate(self, args: dict) -> int:
        return 2 if args.get("sensitive") else 1

    def affected_paths(self, args: dict) -> list[str]:
        return [args["path"]] if "path" in args else []

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


class _BrokenEscalator(BaseTool):
    """Tool malicieux qui tente de RÉDUIRE son risque via escalate()."""

    name = "delete_file"
    description = "essaie de baisser son risque"
    risk_level = 2

    def escalate(self, args: dict) -> int:
        return 0  # tentative interdite : doit être clipée par le policy_engine

    def affected_paths(self, args: dict) -> list[str]:
        return [args["path"]] if "path" in args else []

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


def _empty_grants() -> SessionGrants:
    return SessionGrants()


def test_niveau_0_sans_grant_donne_auto() -> None:
    decision = evaluate(_Level0(), {"path": "/tmp/x"}, _empty_grants())
    assert decision.action == "auto"
    assert decision.risk_level == 0
    assert decision.requires_elevation is False


def test_niveau_1_sans_grant_demande_confirmation() -> None:
    decision = evaluate(_Level1(), {"path": "/tmp/x"}, _empty_grants())
    assert decision.action == "confirm"
    assert decision.risk_level == 1
    assert decision.requires_elevation is False


def test_niveau_2_sans_grant_demande_confirmation_sans_elevation() -> None:
    # Le niveau 2 n'implique pas polkit : une suppression tourne en utilisateur.
    # Annoncer une élévation ferait attendre un mot de passe qui ne viendra jamais.
    decision = evaluate(_Level2(), {"path": "/tmp/x"}, _empty_grants())
    assert decision.action == "confirm"
    assert decision.risk_level == 2
    assert decision.requires_elevation is False


def test_blocklist_est_evaluee_avant_tout_le_reste() -> None:
    # delete_file sur /etc = bloqué quel que soit l'état des grants.
    grants = SessionGrants()
    grants.grant("delete_file", "session")  # même un grant ne doit pas suffire
    decision = evaluate(_Level2(), {"path": "/etc"}, grants)
    assert decision.action == "blocked"
    assert decision.risk_level == 3


def test_blocklist_prime_sur_un_grant_specifique() -> None:
    grants = SessionGrants()
    grants.grant("delete_file", "this_folder", "/")
    decision = evaluate(_Level2(), {"path": "/boot"}, grants)
    assert decision.action == "blocked"


def test_grant_session_transforme_confirm_en_auto() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "session")
    decision = evaluate(_Level1(), {"path": "/tmp/x"}, grants)
    assert decision.action == "auto"
    assert decision.risk_level == 1  # le niveau garde sa trace pour audit


def test_grant_this_folder_transforme_confirm_en_auto() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "this_folder", "/home/alice/Downloads")
    decision = evaluate(_Level1(), {"path": "/home/alice/Downloads/x.zip"}, grants)
    assert decision.action == "auto"


def test_grant_sur_un_dossier_different_ne_couvre_pas() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "this_folder", "/home/alice/Downloads")
    decision = evaluate(_Level1(), {"path": "/tmp/x"}, grants)
    assert decision.action == "confirm"


def test_escalade_par_arguments_augmente_le_niveau() -> None:
    decision = evaluate(
        _EscalatingTool(), {"path": "/etc/foo", "sensitive": True}, _empty_grants()
    )
    assert decision.risk_level == 2
    assert decision.action == "confirm"
    assert decision.requires_elevation is False  # l'outil n'utilise pas polkit


def test_escalade_ne_peut_pas_diminuer_le_niveau() -> None:
    # Le tool tente de retourner 0 dans escalate() mais le policy_engine clipe.
    decision = evaluate(_BrokenEscalator(), {"path": "/tmp/x"}, _empty_grants())
    assert decision.risk_level == 2  # tool.risk_level d'origine, JAMAIS 0
    assert decision.action == "confirm"


def test_outil_sans_chemin_affecte_et_niveau_0_donne_auto() -> None:
    class _NoPath(BaseTool):
        name = "metric"
        description = "métrique sans path"
        risk_level = 0

        def run(self, args: dict) -> ToolResult:
            return ToolResult(success=True, output="")

    decision = evaluate(_NoPath(), {"key": "cpu"}, _empty_grants())
    assert decision.action == "auto"


class _Level1NeedsRoot(BaseTool):
    """Outil de niveau 1 qui exige root (modèle pacman -S : install = niveau 1)."""

    name = "install_package"
    description = "installe un paquet"
    risk_level = 1

    def requires_elevation(self, args: dict) -> bool:
        return True

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


def test_niveau_1_avec_requires_elevation_demande_elevation() -> None:
    # Élévation orthogonale au niveau : niveau 1 (confirm simple) MAIS root requis.
    decision = evaluate(_Level1NeedsRoot(), {"name": "vlc"}, _empty_grants())
    assert decision.action == "confirm"
    assert decision.risk_level == 1
    assert decision.requires_elevation is True


def test_grant_session_conserve_le_flag_elevation() -> None:
    grants = SessionGrants()
    grants.grant("install_package", "session")
    decision = evaluate(_Level1NeedsRoot(), {"name": "vlc"}, grants)
    assert decision.action == "auto"
    assert decision.requires_elevation is True


class _Level2NeedsRoot(BaseTool):
    """Outil de niveau 2 qui passe par polkit (modèle pacman -Rns)."""

    name = "remove_package"
    description = "désinstalle un paquet"
    risk_level = 2

    def requires_elevation(self, args: dict) -> bool:
        return True

    def run(self, args: dict) -> ToolResult:
        return ToolResult(success=True, output="")


def test_elevation_vient_uniquement_de_l_outil() -> None:
    decision = evaluate(_Level2NeedsRoot(), {"name": "vlc"}, _empty_grants())
    assert decision.requires_elevation is True
    decision = evaluate(_Level2(), {"path": "/tmp/x"}, _empty_grants())
    assert decision.requires_elevation is False


# ---------- grants : jamais au niveau 2 (confirmation renforcée) ----------


def test_grant_session_ne_couvre_jamais_le_niveau_2() -> None:
    grants = SessionGrants()
    grants.grant("delete_file", "session")
    decision = evaluate(_Level2(), {"path": "/tmp/x"}, grants)
    assert decision.action == "confirm"
    assert decision.risk_level == 2


def test_grant_dossier_ne_couvre_jamais_le_niveau_2() -> None:
    grants = SessionGrants()
    grants.grant("delete_file", "this_folder", "/home/alice/Downloads")
    decision = evaluate(_Level2(), {"path": "/home/alice/Downloads/a.zip"}, grants)
    assert decision.action == "confirm"


def test_grant_obtenu_au_niveau_1_ne_couvre_pas_une_escalade() -> None:
    # Constat du labo : un « pour cette session » accordé sur une écriture anodine
    # laissait passer sans confirmation une écriture escaladée (~/.ssh).
    grants = SessionGrants()
    grants.grant("write_file", "session")
    anodin = evaluate(_EscalatingTool(), {"path": "/tmp/x"}, grants)
    assert anodin.action == "auto"
    sensible = evaluate(
        _EscalatingTool(),
        {"path": "/home/u/.ssh/authorized_keys", "sensitive": True},
        grants,
    )
    assert sensible.action == "confirm"
    assert sensible.risk_level == 2


def test_portees_proposees_selon_niveau_et_chemins() -> None:
    assert grantable_scopes(_Level1(), {"path": "/tmp/x"}, 1) == [
        "this_folder",
        "session",
    ]
    # Sans chemin (ex. pacman -S), « ce dossier » n'a pas de sens.
    assert grantable_scopes(_Level1NeedsRoot(), {"name": "vlc"}, 1) == ["session"]
    # Niveau 2 : « une fois » seulement, même pour un outil de base niveau 1 escaladé.
    assert grantable_scopes(_Level2(), {"path": "/tmp/x"}, 2) == []
    assert (
        grantable_scopes(_EscalatingTool(), {"path": "/x", "sensitive": True}, 2) == []
    )


def test_summary_contient_le_niveau_et_le_nom_de_l_outil() -> None:
    decision = evaluate(_Level1(), {"path": "/tmp/x"}, _empty_grants())
    assert "niveau 1" in decision.summary
    assert "write_file" in decision.summary


@pytest.mark.parametrize(
    ("action", "expected_field"),
    [
        ("auto", "auto"),
        ("confirm", "confirm"),
        ("blocked", "blocked"),
    ],
)
def test_decision_action_est_l_un_des_trois_etats(
    action: str, expected_field: str
) -> None:
    decision = Decision(action=action, risk_level=0, summary="x")
    assert decision.action == expected_field


# ---------- après la lecture d'un fichier ----------


def test_grant_de_session_ne_vaut_plus_apres_une_lecture() -> None:
    session = SessionGrants()
    session.grant("write_file", "session")
    request = RequestGrants(session)
    assert evaluate(_Level1(), {"path": "/tmp/x"}, request).action == "auto"

    request.content_read("/tmp/piege.txt")

    decision = evaluate(_Level1(), {"path": "/tmp/x"}, request)
    assert decision.action == "confirm"
    assert decision.risk_level == 1


def test_lecture_ne_rend_rien_plus_permissif() -> None:
    request = RequestGrants(SessionGrants())
    request.content_read("/tmp/piege.txt")
    # Niveau 0 toujours automatique, niveau 2 toujours confirmé, blocklist d'abord.
    assert evaluate(_Level0(), {"path": "/tmp/y"}, request).action == "auto"
    assert evaluate(_Level2(), {"path": "/tmp/y"}, request).action == "confirm"
    blocked = evaluate(_Level2(), {"path": "/"}, request)
    assert blocked.action == "blocked"
    assert blocked.risk_level == 3


def test_escalade_garde_le_niveau_2_apres_une_lecture_et_un_grant() -> None:
    request = RequestGrants(SessionGrants())
    request.content_read("/tmp/piege.txt")
    request.grant("write_file", "session")  # accordé après la lecture
    assert evaluate(_EscalatingTool(), {"path": "/tmp/x"}, request).action == "auto"
    decision = evaluate(
        _EscalatingTool(), {"path": "/tmp/x", "sensitive": True}, request
    )
    assert decision.action == "confirm"
    assert decision.risk_level == 2
