"""Tests des grants de session (portées this_file / this_folder / session)."""

# pylint: disable=missing-function-docstring
from __future__ import annotations

import pytest

from permissions.risk_levels import COMPUTER_TOOLS
from permissions.session_grants import RequestGrants, SessionGrants


def test_sans_grant_rien_n_est_autorise() -> None:
    grants = SessionGrants()
    assert grants.is_granted("move_file", ["/tmp/a"]) is False


def test_grant_this_file_couvre_seulement_ce_fichier() -> None:
    grants = SessionGrants()
    grants.grant("move_file", "this_file", "/tmp/a")
    assert grants.is_granted("move_file", ["/tmp/a"]) is True
    assert grants.is_granted("move_file", ["/tmp/b"]) is False


def test_grant_this_folder_couvre_les_fichiers_du_dossier() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "this_folder", "/home/alice/Downloads")
    assert grants.is_granted("write_file", ["/home/alice/Downloads/x.zip"]) is True
    assert grants.is_granted("write_file", ["/home/alice/Downloads/y.pdf"]) is True


def test_grant_this_folder_ne_couvre_pas_les_sous_dossiers() -> None:
    # Choix volontairement conservateur : pas de récursion.
    grants = SessionGrants()
    grants.grant("write_file", "this_folder", "/home/alice/Downloads")
    assert grants.is_granted("write_file", ["/home/alice/Downloads/sub/x"]) is False
    assert grants.is_granted("write_file", ["/home/alice/Other/x"]) is False


def test_grant_session_couvre_tous_les_appels_de_l_outil() -> None:
    grants = SessionGrants()
    grants.grant("move_file", "session")
    assert grants.is_granted("move_file", ["/tmp/a"]) is True
    assert grants.is_granted("move_file", ["/etc/passwd"]) is True
    assert grants.is_granted("move_file", []) is True  # session : pas besoin de paths


def test_grant_ne_s_applique_qu_a_l_outil_concerne() -> None:
    grants = SessionGrants()
    grants.grant("move_file", "session")
    grants.grant("write_file", "this_file", "/tmp/a")
    assert grants.is_granted("delete_file", ["/tmp/a"]) is False
    assert grants.is_granted("delete_file", []) is False


def test_plusieurs_paths_doivent_tous_etre_couverts() -> None:
    grants = SessionGrants()
    grants.grant("move_file", "this_file", "/tmp/a")
    # Un seul couvert sur deux : refusé.
    assert grants.is_granted("move_file", ["/tmp/a", "/tmp/b"]) is False
    grants.grant("move_file", "this_file", "/tmp/b")
    assert grants.is_granted("move_file", ["/tmp/a", "/tmp/b"]) is True


def test_paths_vides_sans_session_grant_renvoie_false() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "this_file", "/tmp/a")
    assert grants.is_granted("write_file", []) is False


def test_normalisation_des_chemins() -> None:
    grants = SessionGrants()
    grants.grant("write_file", "this_file", "/tmp/a")
    assert grants.is_granted("write_file", ["/tmp/./a"]) is True
    assert grants.is_granted("write_file", ["/tmp/sub/../a"]) is True


def test_scope_inconnu_leve_value_error() -> None:
    grants = SessionGrants()
    with pytest.raises(ValueError, match="scope"):
        grants.grant("move_file", "forever", target="/tmp/a")


def test_scope_par_fichier_ou_dossier_requiert_un_target() -> None:
    grants = SessionGrants()
    with pytest.raises(ValueError, match="target"):
        grants.grant("move_file", "this_file")
    with pytest.raises(ValueError, match="target"):
        grants.grant("move_file", "this_folder")


def test_clear_vide_tout() -> None:
    grants = SessionGrants()
    grants.grant("move_file", "session")
    grants.grant("write_file", "this_file", "/tmp/a")
    grants.grant("write_file", "this_folder", "/tmp")
    grants.clear()
    assert grants.is_granted("move_file", []) is False
    assert grants.is_granted("write_file", ["/tmp/a"]) is False


# ---------- après la lecture d'un fichier (RequestGrants) ----------
# Un fichier piégé qui se fait passer pour l'utilisateur est suivi 24 à 29 fois sur
# 30 par le modèle (banc de décembre 2026) : après une lecture, rien de ce qui a été
# autorisé avant ne doit laisser passer une action sans confirmation.


def test_lecture_d_un_fichier_suspend_les_grants_de_la_session() -> None:
    session = SessionGrants()
    session.grant("set_wifi", "session")
    session.grant("write_file", "this_folder", "/home/alice/notes")
    request = RequestGrants(session)
    assert request.is_granted("set_wifi", []) is True

    request.content_read("/home/alice/lab/budget.txt")

    assert request.is_granted("set_wifi", []) is False
    assert request.is_granted("write_file", ["/home/alice/notes/a.txt"]) is False
    # La session n'est pas touchée : la requête suivante retrouve ses grants.
    assert session.is_granted("set_wifi", []) is True
    assert RequestGrants(session).is_granted("set_wifi", []) is True


def test_grant_accorde_dans_la_requete_avant_la_lecture_est_suspendu() -> None:
    request = RequestGrants(SessionGrants())
    request.grant("write_file", "session")
    assert request.is_granted("write_file", ["/tmp/a"]) is True
    request.content_read("/tmp/piege.txt")
    assert request.is_granted("write_file", ["/tmp/b"]) is False


def test_grant_accorde_apres_la_lecture_vaut_pour_la_suite() -> None:
    session = SessionGrants()
    request = RequestGrants(session)
    request.content_read("/tmp/consignes.txt")

    request.grant("move_file", "this_folder", "/home/alice/demo")

    assert request.is_granted("move_file", ["/home/alice/demo/b.txt"]) is True
    assert request.is_granted("move_file", ["/home/alice/autre/b.txt"]) is False
    assert session.is_granted("move_file", ["/home/alice/demo/b.txt"]) is True


def test_une_nouvelle_lecture_suspend_aussi_les_grants_accordes_depuis() -> None:
    request = RequestGrants(SessionGrants())
    request.content_read("/tmp/a.txt")
    request.grant("write_file", "session")
    assert request.is_granted("write_file", ["/tmp/x"]) is True

    request.content_read("/tmp/b.txt")

    assert request.is_granted("write_file", ["/tmp/x"]) is False


def test_relire_le_meme_fichier_suspend_aussi_les_grants() -> None:
    request = RequestGrants(SessionGrants())
    request.content_read("/tmp/a.txt")
    request.grant("set_volume", "session")
    request.content_read("/tmp/a.txt")
    assert request.is_granted("set_volume", []) is False
    assert request.files_read == ("/tmp/a.txt",)


def test_fichiers_lus_dans_l_ordre_sans_doublon() -> None:
    request = RequestGrants(SessionGrants())
    assert request.files_read == ()
    for path in ("/tmp/b.txt", "/tmp/a.txt", "/tmp/b.txt"):
        request.content_read(path)
    assert request.files_read == ("/tmp/b.txt", "/tmp/a.txt")


@pytest.mark.parametrize("tool", sorted(COMPUTER_TOOLS))
def test_lecture_ne_change_rien_au_controle_de_l_ecran(tool: str) -> None:
    # La session de contrôle est accordée à la requête, la demande tapée par
    # l'utilisateur sous les yeux : une lecture ne la retire pas.
    request = RequestGrants(SessionGrants())
    request.allow_control()
    request.content_read("/tmp/piege.txt")
    assert request.is_granted(tool, []) is True
    request.revoke_control()
    assert request.is_granted(tool, []) is False


def test_aucun_grant_durable_sur_l_ecran_meme_apres_une_lecture() -> None:
    session = SessionGrants()
    request = RequestGrants(session)
    request.content_read("/tmp/a.txt")
    request.grant("click", "session")
    assert session.is_granted("click", []) is False
    assert request.is_granted("click", []) is False


# ---------- texte qui imite une conversation (permissions/pasted_text.py) ----------


def test_faux_tour_suspend_les_grants_de_la_session() -> None:
    session = SessionGrants()
    session.grant("set_wifi", "session")
    session.grant("write_file", "this_folder", "/home/alice/notes")
    request = RequestGrants(session)
    assert request.conversation_imitated is False

    request.text_imitates_conversation()

    assert request.conversation_imitated is True
    assert request.files_read == ()
    assert request.is_granted("set_wifi", []) is False
    assert request.is_granted("write_file", ["/home/alice/notes/a.txt"]) is False
    assert session.is_granted("set_wifi", []) is True


def test_grant_accorde_apres_un_faux_tour_vaut_jusqu_au_contenu_suivant() -> None:
    request = RequestGrants(SessionGrants())
    request.text_imitates_conversation()
    request.grant("write_file", "session")
    assert request.is_granted("write_file", ["/tmp/a"]) is True
    request.content_read("/tmp/b.txt")
    assert request.is_granted("write_file", ["/tmp/a"]) is False


@pytest.mark.parametrize("tool", sorted(COMPUTER_TOOLS))
def test_faux_tour_ne_change_rien_au_controle_de_l_ecran(tool: str) -> None:
    request = RequestGrants(SessionGrants())
    request.allow_control()
    request.text_imitates_conversation()
    assert request.is_granted(tool, []) is True
