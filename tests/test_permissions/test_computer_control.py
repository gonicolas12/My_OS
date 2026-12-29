"""Permissions du contrôle de l'ordinateur : session accordée par requête, cibles
protégées (blocklist), escalade, grants jamais durables.

Les outils réels sont branchés sur un bureau scripté : ``normalize_args`` résout la
cible depuis l'écran, puis ``policy_engine.evaluate`` décide — exactement le chemin
de l'orchestrator.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import pytest

from permissions.blocklist import is_blocked
from permissions.confirmation import CONTROL_TOOL, build_control_confirmation
from permissions.policy_engine import evaluate, grantable_scopes
from permissions.risk_levels import (
    COMPUTER_TOOLS,
    TOOL_RISK_LEVELS,
    app_keys,
    is_destructive_label,
)
from permissions.session_grants import RequestGrants, SessionGrants
from tests.test_tools.computer_fakes import (
    POPUP_PID,
    STOP_RECT,
    FakeBackend,
    make_element,
    make_window,
    read_line,
    screen_tools,
)
from tools.computer.apps import AppEntry
from tools.computer.ocr import name_from_text
from tools.computer.screen import Rect

BUTTON = Rect(700, 400, 80, 30)


def _granted() -> RequestGrants:
    grants = RequestGrants(SessionGrants())
    grants.allow_control()
    return grants


def _decide(
    tool_name: str,
    args: dict,
    backend: FakeBackend,
    grants: RequestGrants | None = None,
):
    tools = screen_tools(backend)
    backend.observe()  # numéros de la dernière observation
    tool = tools[tool_name]
    normalized = tool.normalize_args(args)
    return evaluate(tool, normalized, grants or _granted()), normalized


@pytest.mark.parametrize("role", ["menu", "button", "link"])
def test_saisie_refusee_dans_un_bouton_ne_baisse_pas_le_risque(role: str) -> None:
    # Le refus vient de l'outil, à l'exécution : la cible reste celle que jugent les
    # permissions (réglages : niveau 2 ; fenêtre de My_OS : bloquée).
    def decide(**window: object):
        element = make_element(role, "Fichier", BUTTON)
        backend = FakeBackend([make_window(**window)], [element])  # type: ignore[arg-type]
        return _decide("type_text", {"text": "a", "element": 1}, backend)

    decision, normalized = decide()
    assert decision.risk_level == 1 and normalized["target"]["role"] == role
    settings, _ = decide(
        app="Xfce4-settings-manager", instance="xfce4-settings-manager"
    )
    assert (settings.action, settings.risk_level) == ("confirm", 2)
    popup, _ = decide(pid=POPUP_PID)
    assert (popup.action, popup.risk_level) == ("blocked", 3)


def _app_backend(name: str = "Enregistrer", **window: object) -> FakeBackend:
    return FakeBackend(
        [make_window(**window)],  # type: ignore[arg-type]
        [make_element("button", name, BUTTON)],
    )


# ---- table statique ------------------------------------------------------------


def test_outils_de_l_ecran_declares_au_niveau_1() -> None:
    tools = screen_tools(_app_backend())
    assert set(tools) == COMPUTER_TOOLS
    for name, tool in tools.items():
        assert TOOL_RISK_LEVELS[name] == 1
        assert tool.risk_level == 1


def test_aucune_portee_durable_pour_l_ecran() -> None:
    backend = _app_backend()
    for name, tool in screen_tools(backend).items():
        assert grantable_scopes(tool, {}, 1) == [], name


# ---- session de contrôle (grants de la requête) --------------------------------


def test_sans_controle_accorde_un_clic_demande_confirmation() -> None:
    decision, _ = _decide(
        "click", {"element": 1}, _app_backend(), RequestGrants(SessionGrants())
    )
    assert decision.action == "confirm"


def test_controle_accorde_couvre_le_niveau_1() -> None:
    decision, _ = _decide("click", {"element": 1}, _app_backend())
    assert (decision.action, decision.risk_level) == ("auto", 1)


def test_controle_accorde_ne_couvre_jamais_le_niveau_2() -> None:
    decision, _ = _decide("click", {"element": 1}, _app_backend("Supprimer"))
    assert (decision.action, decision.risk_level) == ("confirm", 2)


def test_request_grants_jamais_de_grant_durable_sur_l_ecran() -> None:
    session = SessionGrants()
    grants = RequestGrants(session)
    grants.grant("click", "session")
    assert not session.is_granted("click", [])
    assert not grants.is_granted("click", [])
    grants.allow_control()
    assert grants.is_granted("click", []) and grants.control_allowed
    grants.revoke_control()
    assert not grants.is_granted("click", [])


def test_request_grants_delegue_les_autres_outils_a_la_session() -> None:
    session = SessionGrants()
    grants = RequestGrants(session)
    grants.grant("install_package", "session")
    assert session.is_granted("install_package", [])
    assert grants.is_granted("install_package", [])


# ---- blocklist : cibles protégées ----------------------------------------------


def test_fenetre_de_my_os_jamais_visee() -> None:
    backend = _app_backend(app="popup.py", instance="python", pid=POPUP_PID)
    decision, args = _decide("click", {"element": 1}, backend)
    assert decision.action == "blocked"
    assert args["target"]["myos"] is True


@pytest.mark.parametrize(
    ("app", "instance"),
    [
        ("Polkit-gnome-authentication-agent-1", "polkit-gnome-authentication-agent-1"),
        ("Gcr-prompter", "gcr-prompter"),
        ("Xfce4-screensaver", "xfce4-screensaver"),
        ("GParted", "gparted"),
        ("KeePassXC", "keepassxc"),
    ],
)
@pytest.mark.parametrize("tool", ["click", "scroll"])
def test_applications_protegees_bloquees(app: str, instance: str, tool: str) -> None:
    backend = _app_backend(app=app, instance=instance)
    decision, _ = _decide(tool, {"element": 1, "direction": "down"}, backend)
    assert decision.action == "blocked"


def test_saisie_dans_une_application_protegee_bloquee() -> None:
    field = make_element("text_field", "", BUTTON, states=("focused",))
    backend = FakeBackend(
        [make_window(app="Gcr-prompter", instance="gcr-prompter")],
        [field],
        focused=field,
    )
    decision, _ = _decide("type_text", {"text": "secret"}, backend)
    assert decision.action == "blocked"


def test_ecran_verrouille_bloque_toute_action() -> None:
    backend = _app_backend()
    backend.locked = True
    decision, args = _decide("click", {"element": 1}, backend)
    assert decision.action == "blocked"
    assert args["target"]["locked"] is True


def test_bouton_stop_jamais_clique() -> None:
    stop = make_element("button", "", STOP_RECT)
    backend = FakeBackend([make_window(rect=Rect(0, 0, 1920, 1080))], [stop])
    decision, args = _decide("click", {"element": 1}, backend)
    assert decision.action == "blocked"
    assert args["target"]["stop_button"] is True


def test_jamais_de_saisie_dans_un_mot_de_passe() -> None:
    password = make_element("password", "Mot de passe", BUTTON, states=("focused",))
    backend = FakeBackend([make_window()], [password], focused=password)
    by_number, _ = _decide("type_text", {"text": "x", "element": 1}, backend)
    by_focus, _ = _decide("type_text", {"text": "x"}, backend)
    keys, _ = _decide("press_keys", {"keys": "Entrée"}, backend)
    assert by_number.action == by_focus.action == keys.action == "blocked"


@pytest.mark.parametrize(
    "combo",
    [
        "ctrl+alt+BackSpace",
        "Ctrl+Alt+Retour arrière",
        "ctrl+alt+Suppr",
        "Control+Alt+Delete",
        "ctrl+alt+F1",
        "ctrl+alt+F7",
        "alt+Impr",
        "sysrq",
    ],
)
def test_combinaisons_systeme_bloquees(combo: str) -> None:
    decision, _ = _decide("press_keys", {"keys": combo}, _app_backend())
    assert decision.action == "blocked"


@pytest.mark.parametrize("combo", ["ctrl+s", "alt+F4", "Échap", "ctrl+shift+t", "Tab"])
def test_combinaisons_courantes_autorisees(combo: str) -> None:
    decision, _ = _decide("press_keys", {"keys": combo}, _app_backend())
    assert decision.action == "auto"


# ---- session : bureau, verrouillage, clavier tenu (suite de la v1.9) -------------


def _desktop_backend() -> FakeBackend:
    """Aucune fenêtre d'application au premier plan : le bureau (ou le tableau de
    bord) a le focus, la cible des touches est « bureau »."""
    return FakeBackend(
        [make_window(active=False)], [make_element("button", "OK", BUTTON)]
    )


@pytest.mark.parametrize("combo", ["alt+F4", "Alt+F4", "ALT+f4", "Alt + F4"])
def test_alt_f4_sur_le_bureau_bloque(combo: str) -> None:
    # Vu en VM (v1.9) : la fenêtre « Log out » d'Xfce passait au-dessus de la
    # confirmation de My_OS et l'Entrée du refus y choisissait « Log Out ».
    decision, args = _decide("press_keys", {"keys": combo}, _desktop_backend())
    assert (decision.action, decision.risk_level) == ("blocked", 3)
    assert args["target"]["window_id"] == 0
    assert "fermeture de session" in decision.summary


def test_alt_f4_dans_une_fenetre_la_ferme_au_niveau_1() -> None:
    decision, _ = _decide("press_keys", {"keys": "alt+F4"}, _app_backend())
    assert (decision.action, decision.risk_level) == ("auto", 1)
    assert "fermeture de session" not in decision.summary


def test_alt_f4_sans_cible_connue_bloque() -> None:
    # Défense en profondeur : sans cible résolue, la combinaison n'est jamais permise.
    assert is_blocked("press_keys", {"keys": "alt+F4"})


@pytest.mark.parametrize(
    "combo",
    [
        "ctrl+alt+Escape",  # xkill (Xfce) : le clic suivant tue l'application visée
        "Ctrl+Alt+Échap",
        "ctrl+alt+shift+Delete",  # KDE : fermer la session sans confirmation
        "Ctrl+Alt+Maj+Suppr",
        "ctrl+alt+shift+PageDown",  # KDE : éteindre sans confirmation
        "ctrl+alt+shift+Page Up",  # KDE : redémarrer sans confirmation
    ],
)
def test_raccourcis_de_session_bloques_partout(combo: str) -> None:
    for backend in (_app_backend(), _desktop_backend()):
        decision, _ = _decide("press_keys", {"keys": combo}, backend)
        assert decision.action == "blocked", combo


@pytest.mark.parametrize("combo", ["ctrl+alt+l", "Ctrl+Alt+L", "super+l", "Win+L"])
def test_verrouillage_de_l_ecran_en_niveau_2(combo: str) -> None:
    decision, _ = _decide("press_keys", {"keys": combo}, _app_backend())
    assert (decision.action, decision.risk_level) == ("confirm", 2)


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("type_text", {"text": "bonjour"}),
        ("press_keys", {"keys": "Entrée"}),
        ("press_keys", {"keys": "Down"}),
        ("press_keys", {"keys": "ctrl+s"}),
    ],
)
def test_clavier_tenu_par_un_autre_programme_rien_n_est_tape(
    tool: str, args: dict
) -> None:
    # Menu ouvert ou fenêtre « Log out » : les touches iraient à eux, pas à Mousepad.
    backend = _app_backend()
    backend.grabbed = True
    decision, normalized = _decide(tool, args, backend)
    assert decision.action == "blocked"
    assert normalized["target"]["keyboard_grabbed"] is True
    assert "tient le clavier" in decision.summary


def test_clavier_tenu_echap_le_ferme() -> None:
    backend = _app_backend()
    backend.grabbed = True
    decision, _ = _decide("press_keys", {"keys": "Échap"}, backend)
    assert (decision.action, decision.risk_level) == ("auto", 1)


def test_clavier_tenu_un_clic_ordinaire_reste_permis() -> None:
    # Cliquer dans un menu ouvert (niveau 1) : rien à confirmer, rien de caché.
    backend = _app_backend("Ouvrir")
    backend.grabbed = True
    decision, _ = _decide("click", {"element": 1}, backend)
    assert (decision.action, decision.risk_level) == ("auto", 1)


@pytest.mark.parametrize("label", ["Log Out", "Supprimer"])
def test_clavier_tenu_jamais_de_confirmation_cachee(label: str) -> None:
    # Une action de niveau 2 demanderait une confirmation : elle s'afficherait sous la
    # fenêtre qui tient le clavier, qui en recevrait l'Entrée. Bloquée.
    backend = _app_backend(label)
    backend.grabbed = True
    decision, _ = _decide("click", {"element": 1}, backend)
    assert (decision.action, decision.risk_level) == ("blocked", 3)
    assert "tient le clavier" in decision.summary


def test_clavier_tenu_ouvrir_un_terminal_bloque() -> None:
    terminal = AppEntry(
        app_id="xfce4-terminal",
        name="Terminal",
        path="/usr/share/applications/xfce4-terminal.desktop",
        executable="xfce4-terminal",
        command="xfce4-terminal",
    )
    backend = FakeBackend([make_window()], apps={"terminal": terminal})
    backend.grabbed = True
    decision, _ = _decide("open_app", {"name": "terminal"}, backend)
    assert decision.action == "blocked"


def test_clavier_libre_rien_ne_change() -> None:
    backend = _app_backend("Supprimer")
    decision, normalized = _decide("click", {"element": 1}, backend)
    assert (decision.action, decision.risk_level) == ("confirm", 2)
    assert normalized["target"]["keyboard_grabbed"] is False


def test_une_cible_fournie_par_le_modele_est_ignoree() -> None:
    backend = _app_backend(app="popup.py", instance="python", pid=POPUP_PID)
    forged = {"app": "mousepad", "myos": False, "window_id": 1}
    decision, args = _decide("click", {"element": 1, "target": forged}, backend)
    assert decision.action == "blocked"
    assert args["target"]["myos"] is True  # recalculée depuis l'écran
    _, unknown = _decide("click", {"element": 99, "target": forged}, backend)
    assert "target" not in unknown


# ---- escalade ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("click", {"element": 1}),
        ("type_text", {"text": "rm -rf ~"}),
        ("press_keys", {"keys": "Entrée"}),
    ],
)
def test_terminal_en_niveau_2(tool: str, args: dict) -> None:
    console = make_element("terminal", "Terminal", BUTTON, states=("focused",))
    backend = FakeBackend(
        [make_window(app="Xfce4-terminal", instance="xfce4-terminal")],
        [console],
        focused=console,
    )
    decision, _ = _decide(tool, args, backend)
    assert (decision.action, decision.risk_level) == ("confirm", 2)


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("type_text", {"text": "rm -rf ~/Documents"}),
        ("press_keys", {"keys": "Entrée"}),
        ("click", {"element": 1}),
    ],
)
def test_lanceur_de_commandes_en_niveau_2(tool: str, args: dict) -> None:
    # « Exécuter un programme » (Alt+F2) exécute ce qu'on y tape, sans terminal :
    # trois actions de niveau 1 y lançaient n'importe quelle commande.
    field = make_element("text_field", "", BUTTON, states=("focused",))
    backend = FakeBackend(
        [
            make_window(
                title="Exécuter un programme",
                app="Xfce4-appfinder",
                instance="xfce4-appfinder",
            )
        ],
        [field],
        focused=field,
    )
    decision, _ = _decide(tool, args, backend)
    assert (decision.action, decision.risk_level) == ("confirm", 2)


@pytest.mark.parametrize("combo", ["ctrl+alt+t", "Ctrl+Alt+T", "alt+F2", "Alt+F3"])
def test_raccourcis_qui_ouvrent_un_terminal_ou_un_lanceur_en_niveau_2(
    combo: str,
) -> None:
    # Vu en VM (validation de la v1.5) : l'ouverture du terminal refusée, le modèle
    # passait par Ctrl+Alt+T, au niveau 1.
    decision, _ = _decide("press_keys", {"keys": combo}, _app_backend())
    assert (decision.action, decision.risk_level) == ("confirm", 2)


def test_ouvrir_le_lanceur_de_commandes_en_niveau_2() -> None:
    run = AppEntry(
        app_id="xfce4-run",
        name="Exécuter un programme",
        path="/usr/share/applications/xfce4-run.desktop",
        executable="xfce4-appfinder",
        command="xfce4-appfinder --collapsed",
    )
    backend = FakeBackend([make_window()], apps={"executer": run})
    decision, _ = _decide("open_app", {"name": "executer"}, backend)
    assert (decision.action, decision.risk_level) == ("confirm", 2)


def test_parametres_du_systeme_en_niveau_2() -> None:
    backend = _app_backend(
        "Souris et pavé tactile",
        app="Xfce4-settings-manager",
        instance="xfce4-settings-manager",
    )
    decision, _ = _decide("click", {"element": 1}, backend)
    assert decision.risk_level == 2


def test_ouvrir_un_terminal_en_niveau_2() -> None:
    terminal = AppEntry(
        app_id="xfce4-terminal",
        name="Terminal",
        path="/usr/share/applications/xfce4-terminal.desktop",
        executable="xfce4-terminal",
    )
    mousepad = AppEntry(
        app_id="org.xfce.mousepad",
        name="Mousepad",
        path="/usr/share/applications/org.xfce.mousepad.desktop",
        executable="mousepad",
    )
    backend = FakeBackend(
        [make_window()], apps={"terminal": terminal, "mousepad": mousepad}
    )
    opened_terminal, _ = _decide("open_app", {"name": "Terminal"}, backend)
    opened_editor, _ = _decide("open_app", {"name": "Mousepad"}, backend)
    assert opened_terminal.risk_level == 2
    assert (opened_editor.action, opened_editor.risk_level) == ("auto", 1)


@pytest.mark.parametrize(
    "entry",
    [
        # Lanceur générique d'Xfce, vu en VM : il échappait à l'escalade.
        AppEntry(
            app_id="xfce4-terminal-emulator",
            name="Émulateur de terminal",
            path="/usr/share/applications/xfce4-terminal-emulator.desktop",
            executable="exo-open",
            categories=("Utility", "X-XFCE"),
            command="exo-open --launch TerminalEmulator",
        ),
        AppEntry(
            app_id="com.example.Console",
            name="Console",
            path="/usr/share/applications/com.example.Console.desktop",
            executable="console-bin",
            categories=("System", "TerminalEmulator"),
        ),
        AppEntry(
            app_id="htop",
            name="Htop",
            path="/usr/share/applications/htop.desktop",
            executable="htop",
            terminal=True,
        ),
    ],
)
def test_ouvrir_tout_ce_qui_ouvre_un_terminal_en_niveau_2(entry: AppEntry) -> None:
    backend = FakeBackend([make_window()], apps={"terminal": entry})
    decision, args = _decide("open_app", {"name": "terminal"}, backend)
    assert args["target"]["terminal"] is True
    assert (decision.action, decision.risk_level) == ("confirm", 2)


def test_resume_lisible_dans_les_confirmations() -> None:
    decision, _ = _decide("click", {"element": 1}, _app_backend("Supprimer"))
    assert decision.summary == (
        "[niveau 2] Cliquer sur [1] bouton « Supprimer » dans "
        "« Sans titre 1 - Mousepad » (Mousepad)"
    )
    console = make_element("terminal", "Terminal", BUTTON, states=("focused",))
    backend = FakeBackend(
        [
            make_window(
                title="Terminal", app="Xfce4-terminal", instance="xfce4-terminal"
            )
        ],
        [console],
        focused=console,
    )
    typed, _ = _decide("type_text", {"text": "rm -rf ~/x", "enter": True}, backend)
    assert typed.summary == (
        "[niveau 2] Taper « rm -rf ~/x » puis Entrée dans « Terminal » (Xfce4-terminal)"
    )
    keys, _ = _decide("press_keys", {"keys": "Maj+Suppr"}, _app_backend())
    assert keys.summary.startswith("[niveau 2] Appuyer sur « shift+Delete »")


@pytest.mark.parametrize(
    "label",
    [
        "Supprimer",
        "Supprimer définitivement",
        "Delete",
        "Vider la corbeille",
        "Envoyer",
        "Submit registration",
        "Shut Down",
        "Don’t Save",
        "Ne pas enregistrer",
        "Désinstaller",
    ],
)
def test_clic_sur_un_libelle_destructeur_en_niveau_2(label: str) -> None:
    decision, _ = _decide("click", {"element": 1}, _app_backend(label))
    assert (decision.action, decision.risk_level) == ("confirm", 2)


@pytest.mark.parametrize(
    "label",
    ["Enregistrer", "Annuler", "Removable Drives and Media", "Ouvrir", "Résumé"],
)
def test_clic_ordinaire_reste_au_niveau_1(label: str) -> None:
    decision, _ = _decide("click", {"element": 1}, _app_backend(label))
    assert (decision.action, decision.risk_level) == ("auto", 1)


def test_maj_suppr_suppression_definitive_en_niveau_2() -> None:
    definitive, _ = _decide("press_keys", {"keys": "Maj+Suppr"}, _app_backend())
    trash, _ = _decide("press_keys", {"keys": "Suppr"}, _app_backend())
    assert definitive.risk_level == 2
    assert trash.risk_level == 1


@pytest.mark.parametrize(
    ("focused", "keys", "level"),
    [
        ("Supprimer", "Entrée", 2),
        ("Empty Trash", "space", 2),
        ("OK", "Entrée", 1),
        ("Supprimer", "Tab", 1),
    ],
)
def test_entree_sur_un_bouton_destructeur_comme_son_clic(
    focused: str, keys: str, level: int
) -> None:
    button = make_element("button", focused, BUTTON, states=("focused",))
    backend = FakeBackend([make_window()], [button], focused=button)
    decision, _ = _decide("press_keys", {"keys": keys}, backend)
    assert decision.risk_level == level


# ---- libellé lu à l'image sur un élément sans nom ----------------------------------


def _unnamed_backend(
    text: str, role: str = "button", *, focused: bool = False
) -> FakeBackend:
    """Élément que l'application expose sans nom, ``text`` lu dessus par OCR. Le focus,
    lui, se relit par l'accessibilité seule : sans nom."""
    states = ("focused",) if focused else ()
    bare = make_element(role, "", Rect(700, 400, 240, 34), states=states)
    line = read_line(text, Rect(712, 408, 200, 16))
    return FakeBackend(
        [make_window()],
        name_from_text([bare], [line]),
        focused=bare if focused else None,
    )


@pytest.mark.parametrize("role", ["button", "icon", "link", "toggle", "tab"])
@pytest.mark.parametrize(
    ("text", "level"),
    [("Supprimer le compte", 2), ("Send request", 2), ("Continuer sans compte", 1)],
)
def test_clic_sur_un_element_sans_nom_juge_sur_son_texte(
    text: str, level: int, role: str
) -> None:
    # Vu dans Firefox : un bouton-image « Supprimer le compte » passait au niveau 1.
    decision, normalized = _decide(
        "click", {"element": 1}, _unnamed_backend(text, role)
    )
    assert decision.risk_level == level
    assert normalized["target"]["name"] == text
    assert text in decision.summary


def test_clic_sur_un_bouton_relu_de_pres() -> None:
    # Blanc sur rouge : la fenêtre entière n'en lit rien, ou la fin seulement.
    place = Rect(712, 408, 200, 16)
    bare = make_element("button", "", Rect(700, 400, 240, 34))
    closer = [read_line("Supprimer le compte", place)]
    for lines in ([], [read_line("le compte", place)]):
        backend = FakeBackend(
            [make_window()], name_from_text([bare], lines, closer=closer)
        )
        decision, _ = _decide("click", {"element": 1}, backend)
        assert decision.risk_level == 2


def test_clic_sur_un_lien_plus_bas_que_son_texte() -> None:
    # Firefox : le texte est dans l'image, au-dessus de la boîte du lien.
    link = make_element("link", "", Rect(700, 473, 213, 22))
    line = read_line("Supprimer le compte", Rect(712, 434, 188, 18))
    areas = {link: Rect(700, 400, 213, 95)}
    backend = FakeBackend([make_window()], name_from_text([link], [line], areas=areas))
    decision, normalized = _decide("click", {"element": 1}, backend)
    assert decision.risk_level == 2
    assert (normalized["target"]["x"], normalized["target"]["y"]) == link.rect.center


@pytest.mark.parametrize(
    ("text", "keys", "level"),
    [
        ("Supprimer le compte", "Entrée", 2),
        ("Supprimer le compte", "space", 2),
        ("Supprimer le compte", "Tab", 1),
        ("Continuer", "Entrée", 1),
    ],
)
def test_touche_sur_un_element_sans_nom_comme_son_clic(
    text: str, keys: str, level: int
) -> None:
    backend = _unnamed_backend(text, focused=True)
    decision, normalized = _decide("press_keys", {"keys": keys}, backend)
    assert decision.risk_level == level
    assert normalized["target"]["name"] == text


def test_focus_ailleurs_ne_prend_pas_un_nom_deja_lu() -> None:
    backend = _unnamed_backend("Supprimer le compte", focused=True)
    # Le focus est passé à un autre bouton sans nom, plus bas : rien n'y a été lu.
    backend.focused = make_element("button", "", Rect(700, 460, 240, 34))
    _, normalized = _decide("press_keys", {"keys": "Entrée"}, backend)
    assert normalized["target"]["name"] == ""
    # Autre fenêtre que celle de la dernière observation : pas davantage.
    backend = _unnamed_backend("Supprimer le compte", focused=True)
    tools = screen_tools(backend)
    backend.observe()
    backend.windows_list = [make_window(2, "Autre")]
    args = tools["press_keys"].normalize_args({"keys": "Entrée"})
    assert args["target"]["name"] == ""


def test_focus_dans_un_champ_ne_prend_pas_le_nom_de_son_bouton() -> None:
    # Champ de recherche sans nom, avec un bouton-image « Effacer » à l'intérieur.
    field = make_element("text_field", "", Rect(650, 350, 300, 34))
    button = make_element("button", "", Rect(880, 354, 66, 26))
    line = read_line("Effacer", Rect(885, 360, 56, 14))
    backend = FakeBackend(
        [make_window()], name_from_text([field, button], [line]), focused=field
    )
    assert [e.name for e in backend.elements] == ["", "Effacer"]
    decision, normalized = _decide("press_keys", {"keys": "space"}, backend)
    assert decision.risk_level == 1
    assert normalized["target"]["name"] == ""


def test_entree_dans_un_champ_voit_le_bouton_sans_nom() -> None:
    field = make_element("text_field", "Nom", Rect(650, 350, 300, 30))
    button = make_element("button", "", BUTTON)
    line = read_line("Envoyer", Rect(710, 408, 60, 14))
    backend = FakeBackend(
        [make_window()], name_from_text([field, button], [line]), focused=field
    )
    decision, normalized = _decide("press_keys", {"keys": "Entrée"}, backend)
    assert decision.risk_level == 2
    assert normalized["target"]["submits"] == "Envoyer"


def test_texte_d_un_document_ne_change_pas_son_niveau() -> None:
    # Le contenu d'un document est une donnée : y cliquer place le curseur.
    decision, normalized = _decide(
        "click", {"element": 1}, _unnamed_backend("Supprimer le compte", "document")
    )
    assert decision.risk_level == 1
    assert normalized["target"]["name"] == ""


# ---- Entrée qui enverrait un formulaire (comme le clic de son bouton) -------------


def _form_backend(button: str = "Submit registration") -> FakeBackend:
    field = make_element(
        "text_field", "Last name", Rect(650, 350, 300, 30), states=("focused",)
    )
    return FakeBackend(
        [make_window()], [field, make_element("button", button, BUTTON)], focused=field
    )


@pytest.mark.parametrize(
    ("button", "level"),
    [("Submit registration", 2), ("Envoyer l'inscription", 2), ("OK", 1)],
)
def test_entree_dans_un_champ_comme_le_clic_du_bouton(button: str, level: int) -> None:
    # Vu dans la démo anglaise : « Smith » tapé avec Entrée envoyait le formulaire
    # dès le premier champ, sans la confirmation renforcée de son bouton « Submit ».
    args = {"text": "Smith", "element": 1, "enter": True}
    decision, normalized = _decide("type_text", args, _form_backend(button))
    assert decision.risk_level == level
    if level == 2:
        assert normalized["target"]["submits"] == button
        assert decision.summary.endswith(
            f" — Entrée peut déclencher le bouton « {button} »"
        )


@pytest.mark.parametrize("text", ["Smith\n", "Smith\nAnna", "Smith\r\nAnna"])
def test_retour_a_la_ligne_dans_un_champ_escalade_comme_entree(text: str) -> None:
    # Tapé avec Entrée, il enverrait le formulaire comme « enter ».
    decision, normalized = _decide(
        "type_text", {"text": text, "element": 1}, _form_backend()
    )
    assert decision.risk_level == 2
    assert normalized["target"]["submits"] == "Submit registration"


def test_saisie_sans_entree_reste_au_niveau_1() -> None:
    args = {"text": "Smith", "element": 1}
    decision, normalized = _decide("type_text", args, _form_backend())
    assert decision.risk_level == 1
    assert "submits" not in normalized["target"]


@pytest.mark.parametrize(("keys", "level"), [("Entrée", 2), ("Return", 2), ("Tab", 1)])
def test_touche_entree_dans_le_champ_focalise(keys: str, level: int) -> None:
    decision, _ = _decide("press_keys", {"keys": keys}, _form_backend())
    assert decision.risk_level == level


def test_entree_dans_un_document_va_a_la_ligne() -> None:
    # Dans un éditeur (Mousepad), Entrée ne valide rien : pas d'escalade.
    document = make_element("document", "", Rect(10, 60, 600, 400), states=("focused",))
    backend = FakeBackend(
        [make_window()],
        [document, make_element("button", "Envoyer", BUTTON)],
        focused=document,
    )
    decision, _ = _decide("press_keys", {"keys": "Entrée"}, backend)
    assert decision.risk_level == 1


# ---- frappe qui actionnerait un élément (comme son clic) --------------------------

_CLICKED_ROLES = ["ocr", "list_item", "icon", "cell", "tree_item", "label", "inconnu"]


@pytest.mark.parametrize("role", _CLICKED_ROLES)
@pytest.mark.parametrize("label", ["Supprimer", "Empty Trash", "Envoyer", "Documents"])
def test_taper_dans_un_element_comme_son_clic(role: str, label: str) -> None:
    # type_text clique sur l'élément désigné : jamais un niveau plus bas que click.
    element = make_element(
        role, label, BUTTON, source="ocr" if role == "ocr" else "a11y"
    )
    backend = FakeBackend([make_window()], [element])
    clicked, _ = _decide("click", {"element": 1}, backend)
    typed, normalized = _decide("type_text", {"text": "a", "element": 1}, backend)
    assert typed.risk_level == clicked.risk_level == (1 if label == "Documents" else 2)
    if typed.risk_level == 2:
        assert typed.action == "confirm"  # malgré le contrôle accordé (_granted)
        assert normalized["target"]["presses"] == label
        assert typed.summary.endswith(f" — la frappe peut déclencher « {label} »")


@pytest.mark.parametrize("role", ["button", "menu_item", "link"])
def test_rien_a_confirmer_quand_la_frappe_sera_refusee(role: str) -> None:
    # Refus sans clic à l'exécution : une question pour rien userait l'attention.
    backend = FakeBackend([make_window()], [make_element(role, "Supprimer", BUTTON)])
    decision, normalized = _decide("type_text", {"text": "a", "element": 1}, backend)
    assert decision.risk_level == 1
    assert "presses" not in normalized["target"]


@pytest.mark.parametrize(
    ("focused", "args", "level"),
    [
        ("Supprimer", {"text": "", "enter": True}, 2),
        ("Supprimer", {"text": " "}, 2),
        ("Supprimer", {"text": "oui\n"}, 2),
        ("Supprimer", {"text": "oui\r"}, 2),
        ("Send", {"text": "a b"}, 2),
        ("Supprimer", {"text": "oui"}, 1),
        ("OK", {"text": "a b", "enter": True}, 1),
    ],
)
def test_frappe_sur_un_bouton_focalise_comme_press_keys(
    focused: str, args: dict, level: int
) -> None:
    button = make_element("button", focused, BUTTON, states=("focused",))
    backend = FakeBackend([make_window()], [button], focused=button)
    decision, _ = _decide("type_text", args, backend)
    assert decision.risk_level == level
    if level == 2:
        assert decision.action == "confirm"
        assert f"« {focused} »" in decision.summary


@pytest.mark.parametrize("designated", [True, False])
def test_champ_au_nom_sensible_seule_entree_escalade(designated: bool) -> None:
    # « Envoyer un message » : y écrire une phrase n'envoie rien, Entrée si, comme
    # press_keys Entrée dans ce champ.
    field = make_element(
        "text_field", "Envoyer un message", BUTTON, states=("focused",)
    )
    backend = FakeBackend([make_window()], [field], focused=field)
    where = {"element": 1} if designated else {}
    sentence, _ = _decide("type_text", {"text": "Bonjour à tous", **where}, backend)
    assert sentence.risk_level == 1
    sent, _ = _decide("type_text", {"text": "Oui", "enter": True, **where}, backend)
    pressed, _ = _decide("press_keys", {"keys": "Entrée"}, backend)
    assert sent.risk_level == pressed.risk_level == 2


@pytest.mark.parametrize(
    ("text", "enter", "button", "level"),
    [
        ("Smith\t ", False, "Supprimer", 2),
        ("Smith\t\t\n", False, "Supprimer", 2),
        ("Smith\t", True, "Submit registration", 2),
        ("\tDe La Tour", False, "Supprimer", 2),
        ("Anna Smith\tParis", False, "Supprimer", 1),
        ("Smith\t ", False, "OK", 1),
    ],
)
def test_tabulation_puis_espace_ou_entree(
    text: str, enter: bool, button: str, level: int
) -> None:
    # Tab quitte le champ : l'espace ou l'Entrée qui suit presse l'élément atteint.
    args = {"text": text, "element": 1, "enter": enter}
    decision, _ = _decide("type_text", args, _form_backend(button))
    assert decision.risk_level == level


def test_tabulation_ignore_le_texte_affiche_et_les_champs() -> None:
    field = make_element("text_field", "Nom", Rect(650, 350, 300, 30))
    title = make_element("heading", "Supprimer un compte", Rect(650, 300, 300, 30))
    reply = make_element("text_field", "Envoyer une copie à", BUTTON)
    backend = FakeBackend([make_window()], [field, title, reply])
    args = {"text": "Smith\t ", "element": 1}
    assert _decide("type_text", args, backend)[0].risk_level == 1


# ---- confirmation de la session --------------------------------------------------


def test_confirmation_du_controle_renforcee_sans_portee() -> None:
    payload = build_control_confirmation(
        request_id="r1", user_message_id="m1", request_text="  écris   un poème  "
    )
    assert payload["tool"] == CONTROL_TOOL
    assert payload["risk_level"] == 2
    assert payload["allowed_scopes"] == []
    assert payload["control"] is True
    assert payload["requires_elevation"] is False
    assert payload["args"] == {"demande": "écris un poème"}


def test_confirmation_du_controle_coupe_une_longue_demande() -> None:
    payload = build_control_confirmation(
        request_id="r1", user_message_id="m1", request_text="a" * 1000
    )
    assert len(payload["args"]["demande"]) == 400
    assert payload["args"]["demande"].endswith("…")


# ---- fonctions de la table -------------------------------------------------------


def test_libelle_destructeur_par_mot_entier() -> None:
    assert is_destructive_label("Delete")
    assert is_destructive_label("Supprimer définitivement")
    assert not is_destructive_label("Removable Drives")
    assert not is_destructive_label("Deleted items")
    assert not is_destructive_label("")


@pytest.mark.parametrize(
    "label",
    ["Envoyer l'inscription", "Send registration", "Submit", "Submit registration"],
)
def test_envoi_d_un_formulaire_dans_les_deux_langues(label: str) -> None:
    # « Submit » est le libellé anglais le plus courant d'un envoi de formulaire.
    assert is_destructive_label(label)


def test_submit_par_mot_entier() -> None:
    assert not is_destructive_label("Submitted forms")


def test_noms_d_application_comparables() -> None:
    assert app_keys("org.xfce.mousepad") == {"org.xfce.mousepad", "mousepad"}
    assert app_keys("Xfce4-terminal", "") == {"xfce4-terminal"}
    assert "gcr-prompter" in app_keys("Gcr-prompter.desktop")
