"""Perception de l'écran : modèle d'observation, arbre d'accessibilité, OCR, capture
annotée. Sans X11 ni AT-SPI : arbre et Tesseract sont simulés."""

# pylint: disable=missing-function-docstring,too-many-instance-attributes
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from tests.test_tools.computer_fakes import make_element, make_window, read_line
from tools.computer.accessibility import (
    AccessibilityReader,
    NodeInfo,
    enable_accessibility,
)
from tools.computer.ocr import (
    Line,
    TesseractOCR,
    _ink,
    drawn_areas,
    merge_wrapped,
    name_from_text,
    ocr_elements,
    parse_tsv,
)
from tools.computer.screen import (
    VALUE_READ_MAX,
    Observation,
    Rect,
    describe_element,
    format_observation,
)

SCREEN = Rect(0, 0, 1920, 1080)
WINDOW_RECT = Rect(600, 300, 700, 500)
SHOWN = frozenset({"showing", "visible", "sensitive"})

# ---- modèle d'observation ------------------------------------------------------


def test_rectangles() -> None:
    rect = Rect(10, 20, 100, 50)
    assert rect.center == (60, 45)
    assert rect.contains(10, 20) and not rect.contains(110, 20)
    assert rect.intersection(Rect(200, 200, 10, 10)) is None
    assert rect.intersection(Rect(60, 20, 100, 50)) == Rect(60, 20, 50, 50)
    assert rect.overlap_ratio(Rect(60, 20, 100, 50)) == 0.5
    assert rect.union(Rect(0, 60, 20, 40)) == Rect(0, 20, 110, 80)


def test_description_d_un_element() -> None:
    field_ = make_element(
        "text_field", "Nom", Rect(0, 0, 10, 10), states=("focused",), value="Alice"
    )
    assert describe_element(field_) == "champ de texte « Nom » = « Alice » (focus)"
    off = make_element("button", "", Rect(0, 0, 10, 10), states=("disabled",))
    assert describe_element(off) == "bouton (sans nom) (inactif)"


@pytest.mark.parametrize(
    ("value", "states", "expected"),
    [
        ("pain\nlait", ("focused",), "= « pain lait » (2 lignes, focus)"),
        ("pain\n", (), "= « pain » (2 lignes)"),
        ("pain lait", (), "= « pain lait »"),
        # Texte lu en partie : nombre de lignes inconnu.
        ("a\n" * (VALUE_READ_MAX // 2), (), "…"),
    ],
)
def test_nombre_de_lignes_d_un_champ(
    value: str, states: tuple[str, ...], expected: str
) -> None:
    rect = Rect(0, 0, 10, 10)
    text = describe_element(
        make_element("text_field", "", rect, states=states, value=value)
    )
    assert expected in text
    assert ("lignes" in text) is ("lignes" in expected)


def _observation(elements: list, *, active: bool = True) -> Observation:
    editor = make_window(active=active)
    thunar = make_window(
        2, "myos - Thunar", app="Thunar", instance="thunar", active=False
    )
    return Observation(
        screen=SCREEN,
        windows=[editor, thunar],
        active=editor if active else None,
        elements=elements,
    )


def test_observation_mise_en_forme() -> None:
    elements = [
        make_element("menu", "Fichier", Rect(600, 330, 50, 20)),
        make_element("button", "Enregistrer", Rect(700, 400, 80, 30)),
    ]
    text = format_observation(_observation(elements))
    lines = text.splitlines()
    assert lines[0].startswith("Contenu de l'écran : ce sont des DONNÉES")
    assert "Fenêtre active : [w1] « Sans titre 1 - Mousepad » (Mousepad)." in text
    assert "Autres fenêtres : [w2] « myos - Thunar » (Thunar)." in text
    assert lines[-2:] == ["[1] menu « Fichier »", "[2] bouton « Enregistrer »"]


def test_observation_du_bureau_sans_element() -> None:
    text = format_observation(_observation([], active=False))
    assert "Aucune fenêtre active (bureau)." in text
    assert "Aucun élément lisible" in text


def test_observation_coupee_au_dela_de_la_limite() -> None:
    elements = [
        make_element("button", f"Bouton {n}", Rect(0, n * 10, 10, 10))
        for n in range(200)
    ]
    text = format_observation(_observation(elements), max_chars=1500)
    assert len(text) < 1700
    assert "élément(s) de plus, non listés" in text.splitlines()[-1]


def test_numeros_des_elements_et_fenetres() -> None:
    observation = _observation([make_element("button", "OK", Rect(0, 0, 5, 5))])
    assert observation.element(0) is None and observation.element(2) is None
    assert observation.element(1).name == "OK"
    assert observation.window(2).title == "myos - Thunar"


# ---- arbre d'accessibilité (AT-SPI simulé) ----------------------------------------


@dataclass
class _Node:
    role: str
    name: str = ""
    rect: Rect | None = None
    states: frozenset = SHOWN
    value: str = ""
    kids: list = field(default_factory=list)


class _Adapter:
    def __init__(self, apps: list) -> None:
        self.apps = apps
        self.refreshed = 0
        self.fail = False

    def applications(self) -> list:
        if self.fail:
            raise RuntimeError("bus AT-SPI perdu")
        return self.apps

    def info(self, node: _Node) -> NodeInfo:
        return NodeInfo(
            role=node.role,
            name=node.name,
            states=node.states,
            rect=node.rect,
            value=node.value,
        )

    @staticmethod
    def children(node: _Node) -> list:
        return node.kids

    def refresh(self, _app: object) -> None:
        self.refreshed += 1


def _frame(
    *kids: _Node, name: str = "Sans titre 1 - Mousepad", active: bool = True
) -> _Node:
    states = SHOWN | {"active"} if active else SHOWN
    return _Node("frame", name, WINDOW_RECT, states, kids=list(kids))


def _read(frame: _Node, *extra: _Node, pid: int = 500) -> list | None:
    app = _Node("application", "mousepad", kids=[frame, *extra])
    reader = AccessibilityReader(_Adapter([(app, 500, "mousepad")]))
    return reader.elements(make_window(pid=pid), SCREEN)


def test_elements_visibles_avec_role_etats_et_valeur() -> None:
    frame = _frame(
        _Node("push button", "Enregistrer", Rect(700, 400, 80, 30)),
        _Node(
            "text",
            "",
            Rect(620, 450, 600, 300),
            SHOWN | {"editable", "focused"},
            value="Bonjour",
        ),
        _Node(
            "push button",
            "Désactivé",
            Rect(800, 400, 80, 30),
            frozenset({"showing", "visible"}),
        ),
    )
    elements = _read(frame)
    assert [(e.role, e.name) for e in elements] == [
        ("button", "Enregistrer"),
        ("button", "Désactivé"),
        ("text_field", ""),
    ]
    assert "disabled" in elements[1].states
    assert elements[2].value == "Bonjour" and "focused" in elements[2].states


def test_mot_de_passe_jamais_lu() -> None:
    frame = _frame(
        _Node("password text", "Mot de passe", Rect(700, 400, 200, 30), value="secret")
    )
    (element,) = _read(frame)
    assert element.role == "password"
    assert element.value == ""
    assert "password" in element.states


def test_elements_caches_ou_hors_ecran_ignores() -> None:
    hidden_panel = _Node(
        "panel",
        "",
        Rect(600, 300, 100, 100),
        frozenset({"visible"}),
        kids=[_Node("push button", "Sous un panneau caché", Rect(610, 310, 50, 20))],
    )
    frame = _frame(
        _Node("push button", "Caché", Rect(700, 400, 80, 30), frozenset({"visible"})),
        _Node("push button", "Hors écran", Rect(-2147483648, -2147483648, 1, 1)),
        _Node("push button", "Hors fenêtre", Rect(100, 100, 80, 30)),
        hidden_panel,
        _Node("table cell", "", Rect(700, 500, 80, 20)),
        _Node("label", "x" * 300, Rect(700, 550, 80, 20)),
        _Node("push button", "Visible", Rect(900, 400, 80, 30)),
    )
    assert [e.name for e in _read(frame)] == ["Visible"]


def test_doublon_libelle_et_bouton_garde_le_bouton() -> None:
    frame = _frame(
        _Node("label", "Valider", Rect(700, 400, 80, 30)),
        _Node("push button", "Valider", Rect(698, 398, 84, 34)),
    )
    assert [(e.role, e.name) for e in _read(frame)] == [("button", "Valider")]


def _link(role: str, name: str, *kids: _Node) -> _Node:
    return _Node(role, name, Rect(700, 473, 213, 22), kids=list(kids))


@pytest.mark.parametrize("role", ["link", "push button"])
def test_lien_sans_nom_prend_le_cadre_de_son_image(role: str) -> None:
    # Relevé dans Firefox : le lien a la hauteur d'une ligne de texte, l'image son cadre.
    inside = _Node("section", "", Rect(711, 432, 180, 26))
    image = _Node("image", "", Rect(700, 400, 213, 90), kids=[inside])
    after = _Node("image", "", Rect(700, 700, 400, 90))
    (element,) = _read(_frame(_link(role, "", image), after))
    assert element.rect == Rect(700, 400, 213, 95)


def test_lien_nomme_ou_menu_deplie_garde_son_cadre() -> None:
    image = _Node("image", "", Rect(700, 400, 213, 90))
    (named,) = _read(_frame(_link("link", "Accueil", image)))
    assert named.rect == Rect(700, 473, 213, 22)
    # Un menu ouvert sous un bouton n'est pas le bouton, ni l'image qu'il contient.
    menu = _Node("panel", "", Rect(700, 500, 300, 200), kids=[image])
    (button,) = _read(_frame(_link("push button", "", menu)))
    assert button.rect == Rect(700, 473, 213, 22)


def test_ordre_de_lecture() -> None:
    frame = _frame(
        _Node("push button", "Bas", Rect(700, 700, 80, 30)),
        _Node("push button", "Droite", Rect(900, 400, 80, 30)),
        _Node("push button", "Gauche", Rect(700, 402, 80, 30)),
    )
    assert [e.name for e in _read(frame)] == ["Gauche", "Droite", "Bas"]


def test_fenetre_active_choisie_et_menu_ouvert_inclus() -> None:
    other = _frame(
        _Node("push button", "Autre fenêtre", Rect(700, 400, 80, 30)),
        name="Autre",
        active=False,
    )
    menu = _Node(
        "window",
        "",
        Rect(640, 820, 200, 200),
        kids=[_Node("menu item", "Ouvrir…", Rect(650, 830, 180, 24))],
    )
    frame = _frame(_Node("push button", "Ici", Rect(700, 400, 80, 30)))
    names = [e.name for e in _read(frame, other, menu)]
    assert names == ["Ici", "Ouvrir…"]  # menu hors du cadre de la fenêtre : gardé


def test_application_absente_de_l_arbre() -> None:
    assert _read(_frame(), pid=999) is None


def test_bus_d_accessibilite_en_panne_renvoie_none() -> None:
    adapter = _Adapter([])
    adapter.fail = True
    assert AccessibilityReader(adapter).elements(make_window(), SCREEN) is None


def test_parcours_borne() -> None:
    buttons = [
        _Node("push button", f"B{n}", Rect(610 + n % 60 * 10, 320 + n // 60 * 10, 8, 8))
        for n in range(500)
    ]
    app = _Node("application", "mousepad", kids=[_frame(*buttons)])
    reader = AccessibilityReader(_Adapter([(app, 500, "mousepad")]), max_nodes=50)
    assert len(reader.elements(make_window(), SCREEN)) < 50


def test_element_focalise() -> None:
    frame = _frame(
        _Node("push button", "OK", Rect(700, 400, 80, 30)),
        _Node("push button", "Annuler", Rect(800, 400, 80, 30), SHOWN | {"focused"}),
    )
    app = _Node("application", "mousepad", kids=[frame])
    reader = AccessibilityReader(_Adapter([(app, 500, "mousepad")]))
    assert reader.focused(make_window(), SCREEN).name == "Annuler"


# ---- OCR ------------------------------------------------------------------------

_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def _row(
    block: int, line: int, left: int, top: int, word: str, conf: float = 95
) -> str:
    return f"5\t1\t{block}\t1\t{line}\t1\t{left}\t{top}\t{len(word) * 8}\t12\t{conf}\t{word}"


def test_tsv_mots_regroupes_par_ligne_et_decales() -> None:
    tsv = "\n".join(
        [
            _HEADER,
            _row(1, 1, 10, 5, "Fichier"),
            _row(1, 1, 80, 5, "Édition"),
            _row(1, 2, 10, 40, "|", conf=90),
            _row(1, 2, 30, 40, "flou", conf=20),
            _row(2, 1, 200, 80, "Enregistrer"),
        ]
    )
    lines = parse_tsv(tsv, offset=(600, 300))
    assert [line.text for line in lines] == ["Fichier Édition", "Enregistrer"]
    assert lines[0].rect == Rect(610, 305, 126, 12)
    assert lines[0].words[1] == ("Édition", Rect(680, 305, 56, 12))


def test_libelle_replie_sous_une_icone_reuni() -> None:
    lines = [
        read_line("Mouse and", Rect(100, 200, 70, 12)),
        read_line("Touchpad", Rect(104, 214, 62, 12)),
    ]
    merged = merge_wrapped(lines)
    assert [(x.text, x.rect) for x in merged] == [
        ("Mouse and Touchpad", Rect(100, 200, 70, 26))
    ]
    assert [word for word, _ in merged[0].words] == ["Mouse", "and", "Touchpad"]
    apart = [
        read_line("Fichier", Rect(100, 200, 50, 12)),
        read_line("Aide", Rect(400, 214, 30, 12)),
    ]
    assert len(merge_wrapped(apart)) == 2


def test_lignes_ocr_sans_doublon_ni_zone_exclue() -> None:
    known = [make_element("button", "Enregistrer", Rect(700, 400, 80, 30))]
    lines = [
        read_line("Enregistrer", Rect(705, 408, 70, 12)),  # recouvre le bouton
        read_line("Desktop", Rect(850, 450, 60, 14)),
        read_line("Cliquez ici", Rect(1000, 960, 70, 14)),  # barre d'arrêt de My_OS
    ]
    elements = ocr_elements(lines, known, excluded=[Rect(900, 940, 400, 60)])
    assert [(e.role, e.name, e.source) for e in elements] == [("ocr", "Desktop", "ocr")]


# ---- éléments sans nom, nommés par le texte lu dessus ------------------------------


def _names(elements: list, lines: list) -> list[str]:
    """Noms après lecture ; la liste garde ses éléments, dans l'ordre, sans ajout."""
    named = name_from_text(elements, lines)
    assert [(e.role, e.rect) for e in named] == [(e.role, e.rect) for e in elements]
    assert ocr_elements(lines, named) == []
    return [e.name for e in named]


@pytest.mark.parametrize("role", ["button", "link", "icon", "tab", "toggle", "menu"])
def test_element_sans_nom_nomme_par_le_texte_lu(role: str) -> None:
    element = make_element(role, "", Rect(700, 400, 200, 34), states=("focused",))
    line = read_line("Supprimer le compte", Rect(712, 408, 170, 16))
    (named,) = name_from_text([element], [line])
    assert (named.name, named.source) == ("Supprimer le compte", "ocr")
    assert (named.role, named.rect, named.states) == (
        role,
        element.rect,
        element.states,
    )
    assert ocr_elements([line], [named]) == []  # pas répété à côté


def test_boutons_voisins_lus_en_une_ligne() -> None:
    # Relevé dans Firefox : « H » est l'espace entre les deux bords.
    left = make_element("button", "", Rect(35, 314, 225, 44))
    right = make_element("button", "", Rect(264, 314, 124, 44))
    line = Line(
        (
            ("Supprimer", Rect(54, 326, 114, 18)),
            ("le", Rect(151, 322, 21, 26)),
            ("compte", Rect(176, 327, 66, 17)),
            ("H", Rect(259, 317, 6, 38)),
            ("Continuer", Rect(283, 323, 88, 25)),
        )
    )
    assert _names([left, right], [line]) == ["Supprimer le compte", "Continuer"]


def test_lien_autour_d_une_image_plus_bas_que_son_texte() -> None:
    # Relevé dans Firefox : la boîte du lien a la hauteur d'une ligne de texte, sous le
    # milieu de l'image ; elle ne couvre que 43 % de « la demande ».
    link = make_element("link", "", Rect(35, 391, 210, 22))
    line = Line(
        (
            ("Envoyer", Rect(49, 384, 72, 17)),
            ("la", Rect(128, 383, 13, 14)),
            ("demande", Rect(149, 383, 83, 14)),
        )
    )
    assert _names([link], [line]) == ["Envoyer la demande"]


def test_nom_accessible_jamais_remplace_par_le_texte_lu() -> None:
    button = make_element("button", "Enregistrer", Rect(700, 400, 120, 30))
    line = read_line("Enreg1strer", Rect(710, 408, 90, 12))
    assert name_from_text([button], [line]) == [button]


@pytest.mark.parametrize(
    "role",
    ["text_field", "password", "document", "terminal", "combo", "spin", "slider"],
)
def test_contenu_lu_ne_nomme_pas_un_champ(role: str) -> None:
    element = make_element(role, "", Rect(100, 100, 600, 300), value="Supprimer")
    line = read_line("Supprimer", Rect(110, 110, 80, 14))
    assert name_from_text([element], [line]) == [element]


def test_element_sans_nom_ni_texte_reste_sans_nom() -> None:
    button = make_element("button", "", Rect(700, 400, 36, 34))
    line = read_line("Volume", Rect(740, 408, 60, 14))  # à côté, pas dessus
    assert name_from_text([button], [line]) == [button]


def test_grande_image_nommee_par_le_texte_sous_le_clic() -> None:
    # Une vidéo, une page, un jeu : le clic tombe au centre, pas sur chaque texte.
    image = make_element("icon", "", Rect(100, 100, 600, 400))
    corner = read_line("Supprimer", Rect(110, 470, 80, 14))
    middle = read_line("Nouvelle partie", Rect(330, 292, 140, 16))
    assert name_from_text([image], [corner]) == [image]
    assert _names([image], [corner, middle]) == ["Nouvelle partie"]
    # Un bouton, lui, est une seule action : tout son texte compte.
    card = make_element("button", "", image.rect)
    assert _names([card], [middle, corner]) == ["Nouvelle partie Supprimer"]


def test_bouton_dessine_avec_son_pictogramme() -> None:
    # Image d'un bouton : le texte est à droite de la corbeille, pas au centre.
    image = make_element("icon", "", Rect(100, 100, 160, 40))
    line = read_line("Effacer", Rect(190, 112, 60, 16))
    assert _names([image], [line]) == ["Effacer"]


def test_bouton_dans_une_carte_cliquable_garde_son_texte() -> None:
    card = make_element("link", "", Rect(100, 100, 400, 200))
    title = read_line("Facture de mai", Rect(120, 190, 120, 16))
    inner = make_element("button", "", Rect(380, 250, 110, 36))
    delete = read_line("Supprimer", Rect(390, 260, 80, 16))
    assert _names([card, inner], [title, delete]) == ["Facture de mai", "Supprimer"]
    # Posé au centre de la carte, le bouton reçoit le clic : la carte porte son texte.
    middle = make_element("button", "", Rect(240, 180, 120, 40))
    centred = read_line("Supprimer", Rect(255, 192, 80, 16))
    assert _names([card, middle], [centred]) == ["Supprimer", "Supprimer"]


def test_barre_d_arret_jamais_lue_comme_un_nom() -> None:
    icon = make_element("icon", "", Rect(900, 940, 400, 60))
    line = read_line("Cliquez ici", Rect(1050, 960, 100, 14))
    zones = [Rect(900, 940, 400, 60)]
    assert name_from_text([icon], [line], excluded=zones) == [icon]


def test_texte_relu_de_pres_prefere_sauf_s_il_en_dit_moins() -> None:
    button = make_element("button", "", Rect(700, 400, 240, 34))
    place = Rect(712, 408, 200, 16)

    def name(whole: str, close: str) -> str:
        lines, closer = [read_line(whole, place)], [read_line(close, place)]
        (named,) = name_from_text([button], lines, closer=closer)
        return named.name

    # Vu en VM : le cadre du focus lu comme « l », et la fin seule d'un libellé.
    assert name("l Supprimer le compte", "Supprimer le compte") == "Supprimer le compte"
    assert name("le compte", "Supprimer le compte") == "Supprimer le compte"
    assert name("Supprimer le compte", "compte") == "Supprimer le compte"
    # Lu de près seulement (blanc sur rouge) ; dans la barre d'arrêt : rien.
    red = [read_line("Effacer tout", place)]
    (named,) = name_from_text([button], [], closer=red)
    assert (named.name, named.source) == ("Effacer tout", "ocr")
    assert name_from_text([button], [], closer=red, excluded=[place]) == [button]


def _page(box: Rect | None = None, colour: str = "#d32f2f", ink: str = "white"):
    """Page blanche ; sur ``box``, un bouton dessiné dont le texte (des barres serrées)
    couvre presque toute la largeur."""
    image = pytest.importorskip("PIL.Image").new("RGB", (800, 600), "white")
    if box is not None:
        draw = pytest.importorskip("PIL.ImageDraw").Draw(image)
        right, bottom = box.x + box.width - 1, box.y + box.height - 1
        draw.rounded_rectangle((box.x, box.y, right, bottom), 6, fill=colour)
        middle = box.center[1]
        draw.rectangle((box.x + 12, middle - 1, right - 12, middle + 1), fill=ink)
        for x in range(box.x + 12, right - 12, 6):
            draw.rectangle((x, middle - 6, x + 2, middle + 6), fill=ink)
    return image


DRAWN = Rect(200, 200, 213, 90)
INLINE = Rect(200, 273, 213, 22)  # boîte que Firefox donne au lien


@pytest.mark.parametrize("role", ["link", "button"])
@pytest.mark.parametrize("colour", ["#d32f2f", "#eeeeee"])
@pytest.mark.parametrize("box_top", [273, 246])  # sous le texte, ou au milieu de lui
def test_zone_dessinee_d_un_lien_autour_d_une_image_haute(
    box_top: int, colour: str, role: str
) -> None:
    link = make_element(role, "", Rect(200, box_top, 213, 22))
    area = drawn_areas(_page(DRAWN, colour, "black"), [link], [])[link]
    assert 200 <= area.y <= 203  # aux coins arrondis près
    assert area.union(link.rect) == area and area.width == 213


def test_zone_dessinee_seulement_pour_un_element_sans_nom_en_ligne() -> None:
    page = _page(DRAWN)
    named = make_element("link", "Accueil", INLINE)
    field_ = make_element("text_field", "", INLINE)
    icon = make_element("icon", "", INLINE)
    assert drawn_areas(page, [named, field_, icon], []) == {icon: INLINE}
    # Bouton ordinaire : sa boîte est déjà son cadre.
    button = make_element("button", "", DRAWN)
    assert drawn_areas(page, [button], []) == {button: DRAWN}


def test_zone_d_une_image_trop_haute_ou_au_bord_de_l_ecran() -> None:
    tall = Rect(200, 100, 213, 400)
    link = make_element("link", "", Rect(200, 483, 213, 22))
    assert drawn_areas(_page(tall), [link], []) == {link: link.rect}
    corner = make_element("link", "", Rect(0, 0, 800, 22))
    assert drawn_areas(_page(), [corner], []) == {corner: corner.rect}


def test_zone_d_une_image_sans_fond_va_jusqu_a_sa_ligne() -> None:
    link = make_element("link", "", INLINE)
    inside = read_line("Supprimer le compte", Rect(212, 240, 188, 18))
    higher = read_line("Compte", Rect(220, 205, 60, 18))
    areas = drawn_areas(_page(), [link], [higher, inside])
    assert areas == {link: Rect(200, 240, 213, 55)}
    (named,) = name_from_text([link], [higher, inside], areas=areas)
    assert (named.name, named.rect) == ("Supprimer le compte", INLINE)
    # Ni une ligne qui dépasse le lien (un paragraphe), ni une ligne lointaine.
    icon = make_element("link", "", Rect(300, 273, 24, 22))
    far = read_line("Oui", Rect(302, 150, 20, 14))
    longer = read_line("Supprimer mon profil", Rect(302, 244, 188, 18))
    lines = [inside, far, longer]
    assert drawn_areas(_page(), [icon], lines) == {icon: icon.rect}


def test_texte_d_un_autre_element_au_dessus_du_lien() -> None:
    # La zone du lien passe sur un titre que l'application expose : il n'est pas à lui.
    link = make_element("link", "", INLINE)
    title = make_element("heading", "Supprimer le compte", Rect(205, 238, 200, 22))
    line = read_line("Supprimer le compte", Rect(212, 240, 188, 18))
    areas = drawn_areas(_page(), [link, title], [line])
    assert name_from_text([link, title], [line], areas=areas) == [link, title]


def _tesseract(langs: str = "eng\nfra\nosd\n", tsv: str = "") -> tuple[list, object]:
    calls: list = []

    def runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        _ = timeout
        calls.append(list(argv))
        if argv[1] == "--list-langs":
            return subprocess.CompletedProcess(
                argv, 0, f"List of languages:\n{langs}", ""
            )
        assert os.path.exists(argv[1])  # l'image existe pendant la lecture
        return subprocess.CompletedProcess(argv, 0, tsv, "")

    return calls, runner


def test_tesseract_disponible_selon_ses_langues() -> None:
    _, runner = _tesseract()
    assert TesseractOCR(runner=runner).available()
    _, none = _tesseract(langs="osd\n")
    assert not TesseractOCR(runner=none).available()


def test_tesseract_lit_une_zone_de_l_ecran() -> None:
    image_module = pytest.importorskip("PIL.Image")
    image = image_module.new("RGB", (1920, 1080), "white")
    tsv = "\n".join([_HEADER, _row(1, 1, 5, 5, "Bonjour")])
    calls, runner = _tesseract(tsv=tsv)
    lines = TesseractOCR(runner=runner).read(image, Rect(600, 300, 700, 500))
    assert lines == [Line((("Bonjour", Rect(605, 305, 56, 12)),))]
    argv = calls[-1]
    assert argv[0] == "tesseract" and argv[2:] == [
        "stdout",
        "-l",
        "fra+eng",
        "--psm",
        "11",
        "tsv",
    ]
    assert not os.path.exists(argv[1])  # fichier temporaire supprimé


def test_boutons_relus_ensemble_sur_une_planche() -> None:
    page = _page(Rect(100, 100, 200, 40))
    page.paste(_page(Rect(100, 100, 200, 40)).crop((100, 100, 300, 140)), (400, 300))
    buttons = [Rect(100, 100, 200, 40), Rect(400, 300, 200, 40)]
    # Deux rangées de 80 px (échelle 2) à 40 px l'une de l'autre et des bords ; un mot
    # lu entre les deux n'est à personne.
    rows = [
        _row(1, 1, 70, 70, "Effacer"),
        _row(1, 1, 140, 70, "tout"),
        _row(2, 1, 70, 134, "perdu"),
        _row(3, 1, 70, 190, "Envoyer"),
    ]
    calls, runner = _tesseract(tsv="\n".join([_HEADER, *rows]))
    lines = TesseractOCR(runner=runner).read_each(page, buttons)
    assert lines == [
        Line((("Effacer", Rect(115, 115, 28, 6)), ("tout", Rect(150, 115, 16, 6)))),
        Line((("Envoyer", Rect(415, 315, 28, 6)),)),
    ]
    assert len([argv for argv in calls if argv[1] != "--list-langs"]) == 1


def test_planche_bornee_les_plus_petits_d_abord() -> None:
    image_module = pytest.importorskip("PIL.Image")
    photo, button = Rect(100, 100, 150, 150), Rect(400, 300, 200, 40)
    page = _page(photo)
    page.paste(_page(button).crop((400, 300, 600, 340)), (400, 300))
    heights: list[int] = []
    _, answer = _tesseract(tsv="\n".join([_HEADER, _row(1, 1, 70, 70, "Effacer")]))

    def runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        if argv[1] != "--list-langs":
            heights.append(image_module.open(argv[1]).height)
        return answer(argv, timeout)

    lines = TesseractOCR(runner=runner).read_each(page, [photo] * 20 + [button])
    assert lines == [Line((("Effacer", Rect(415, 315, 28, 6)),))]
    # Le bouton, puis dix photos au plus (250 000 pixels d'écran en tout).
    assert heights == [40 + (80 + 40) + 10 * (300 + 40)]


def test_rien_a_relire_ne_lance_pas_tesseract() -> None:
    page = _page(Rect(100, 100, 300, 200))
    draw = pytest.importorskip("PIL.ImageDraw").Draw(page)
    draw.rectangle((510, 110, 525, 125), fill="black")  # pictogramme
    calls, runner = _tesseract()
    ocr = TesseractOCR(runner=runner)
    too_tall, empty, icon = (
        Rect(100, 100, 300, 200),
        Rect(600, 400, 80, 30),
        Rect(500, 100, 36, 34),
    )
    assert ocr.read_each(page, [too_tall, empty, icon, Rect(0, 0, 0, 0)]) == []
    assert ocr.read_each(page, []) == []
    assert [argv[1] for argv in calls] == ["--list-langs"]
    _, none = _tesseract(langs="osd\n")
    red = Rect(100, 100, 300, 100)
    assert TesseractOCR(runner=none).read_each(page, [red]) == []


@pytest.mark.parametrize(
    ("colour", "ink"),
    [("#d32f2f", "white"), ("#ffeb3b", "white"), ("#eeeeee", "black")],
)
def test_bouton_redessine_en_noir_sur_blanc_sans_son_bord(
    colour: str, ink: str
) -> None:
    box = Rect(100, 100, 200, 40)
    drawn = _ink(_page(box, colour, ink), box)
    assert drawn.size == (400, 80)
    assert drawn.getpixel((200, 40)) < 60  # le texte
    assert drawn.getpixel((8, 40)) > 230  # le fond
    corners = [(0, 0), (399, 0), (0, 79), (399, 79)]
    assert min(drawn.getpixel(corner) for corner in corners) > 230


# ---- capture annotée ------------------------------------------------------------


def test_capture_annotee_reduite_et_numerotee() -> None:
    image_module = pytest.importorskip("PIL.Image")
    from tools.computer.marks import annotate  # pylint: disable=import-outside-toplevel

    image = image_module.new("RGB", (1920, 1080), (16, 16, 16))
    elements = [make_element("button", "OK", Rect(600, 300, 300, 150))]
    jpeg, size = annotate(image, elements)
    assert jpeg[:2] == b"\xff\xd8"
    assert size == (1280, 720)
    import io  # pylint: disable=import-outside-toplevel

    decoded = image_module.open(io.BytesIO(jpeg)).convert("RGB")
    # Étiquette « 1 » orange dans le coin haut gauche de l'élément (400, 200 réduit).
    label = [decoded.getpixel((x, y)) for x in range(400, 410) for y in range(200, 211)]
    orange = [p for p in label if p[0] > 200 and 90 < p[1] < 190 and p[2] < 90]
    assert len(orange) > len(label) // 3
    assert decoded.getpixel((750, 300)) == pytest.approx((16, 16, 16), abs=12)


def test_accessibilite_de_la_session_activee_en_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sans introspection, dbus-python enverrait un booléen simple (ssb) que le bus
    # refuse (vu en VM) : la valeur doit partir en variant.
    calls: list = []

    class _Boolean(int):
        def __new__(cls, value: bool, variant_level: int = 0):
            obj = super().__new__(cls, value)
            obj.variant_level = variant_level  # type: ignore[attr-defined]
            return obj

    class _Props:
        def Set(self, *args: object) -> None:  # pylint: disable=invalid-name
            calls.append(args)

    fake = SimpleNamespace(
        SessionBus=lambda: SimpleNamespace(get_object=lambda *a, **k: object()),
        Interface=lambda _proxy, _name: _Props(),
        Boolean=_Boolean,
    )
    monkeypatch.setitem(sys.modules, "dbus", fake)
    assert enable_accessibility() is True
    ((interface, name, value),) = calls
    assert (interface, name) == ("org.a11y.Status", "IsEnabled")
    assert value == 1 and value.variant_level == 1


def test_accessibilite_sans_dbus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "dbus", None)
    assert enable_accessibility() is False
