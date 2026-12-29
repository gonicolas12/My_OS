"""Texte lu à l'écran par OCR (Tesseract), là où l'accessibilité ne dit rien.

Complément de l'arbre d'accessibilité : certaines zones n'y exposent aucun
élément (vue des fichiers de Thunar, icônes du bureau, applications sans
accessibilité, jeux). Tesseract lit le texte de la fenêtre active ; chaque ligne
qui ne recouvre aucun élément déjà connu devient un élément « texte lu », cliquable
par son numéro. Un bouton ou une icône que l'application expose sans nom reçoit, lui,
le texte lu dessus : le modèle et les permissions savent ce qu'il presse.

Mesuré en VM (fenêtre de 650×514, processeur) : 0,3 s. ``tesseract`` est lancé
sans shell via :func:`core.elevation.run_command` ; l'image passe par un fichier
d'un dossier temporaire privé (0700), supprimé aussitôt. Le texte lu est une
DONNÉE (cf. docs/SECURITY.md §2.2).
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import cached_property, reduce
from typing import Any

from core.elevation import run_command
from core.logger import get_logger
from tools.computer.screen import VALUE_ROLES, Element, Rect

_log = get_logger("myosd.computer.ocr")

# Confiance minimale d'un mot (0-100) : en dessous, ce sont des icônes lues comme
# des lettres (« « », « | », « = »).
MIN_CONFIDENCE = 60.0
_TIMEOUT_S = 20.0
# Langues préférées, dans l'ordre (paquets tesseract-data-*).
_PREFERRED_LANGS = ("fra", "eng")
# Une ligne lue recouvrant un élément accessible à plus de cette part est un doublon.
_OVERLAP_DUPLICATE = 0.4
# Les images sombres (texte clair sur fond sombre) sont inversées avant lecture.
_DARK_MEAN = 110
# Éléments dont le texte est le contenu, et non le nom de ce qu'un clic presse.
_CONTENT_ROLES = VALUE_ROLES | {"password", "slider"}
# Éléments qui ne sont pas pressés à part de celui qui les contient.
_PASSIVE_ROLES = frozenset({"label", "heading", "status", "icon"})
# Un mot est posé sur un élément qui en couvre plus de cette part. Moins de la moitié :
# Firefox donne à un lien autour d'une image une boîte de la hauteur d'une ligne de
# texte, décalée vers le bas (43 % des mots couverts) ; plus que l'espace entre deux
# boutons, lu comme une lettre (17 %).
_WORD_ON_ELEMENT = 0.25
# Relecture des éléments sans nom, réunis sur une planche : agrandissement (à l'échelle
# 1, « Send » en 13 px se lit « send » ou se perd), espace entre deux éléments, écart de
# couleur au fond en dessous duquel rien n'est dessiné, hauteur au-delà de laquelle un
# élément est un contenu, et surface relue au plus : 20 photos de 300×160 prendraient 3 s,
# 40 boutons 0,4 s.
_SHEET_SCALE = 2
_SHEET_GAP = 40
_SHEET_MIN_INK = 40
_SHEET_MAX_HEIGHT = 160
_SHEET_MAX_AREA = 250_000
# Dessin aussi haut que large et pas plus grand que cela : une icône, pas un mot.
_ICON_SIZE = 32
# Au-delà de tant de fois la hauteur du texte, une image n'est plus un bouton dessiné
# mais un contenu (vidéo, page, jeu) : seul le texte sous le point cliqué la nomme.
_DRAWN_BUTTON_ROWS = 3
# Éléments dont la boîte peut n'être qu'une ligne de texte, au bas d'une image plus haute
# (cf. drawn_areas), et écart de couleur entre deux rangées qui marque le bord du dessin.
_INLINE_ROLES = frozenset({"link", "button"})
_EDGE_STEP = 8


@dataclass(frozen=True)
class Line:
    """Ligne lue : ses mots, chacun avec son rectangle d'écran (au moins un)."""

    words: tuple[tuple[str, Rect], ...]

    @cached_property
    def text(self) -> str:
        """Texte de la ligne."""
        return " ".join(word for word, _ in self.words)

    @cached_property
    def rect(self) -> Rect:
        """Rectangle qui contient tous ses mots."""
        return reduce(Rect.union, (rect for _, rect in self.words))


def parse_tsv(
    tsv: str, *, offset: tuple[int, int] = (0, 0), min_conf: float = MIN_CONFIDENCE
) -> list[Line]:
    """Lignes de texte d'une sortie TSV de Tesseract.

    Les mots d'une même ligne (bloc, paragraphe, ligne) sont réunis ; les mots peu
    sûrs ou sans lettre ni chiffre sont écartés. ``offset`` décale les rectangles
    de l'image vers l'écran.
    """
    lines: dict[tuple[str, str, str], list[tuple[str, Rect]]] = {}
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) != 12 or not cols[11].strip():
            continue
        try:
            conf = float(cols[10])
            left, top, width, height = (int(v) for v in cols[6:10])
        except ValueError:
            continue
        word = cols[11].strip()
        if conf < min_conf or not any(ch.isalnum() for ch in word):
            continue
        key = (cols[2], cols[3], cols[4])  # bloc, paragraphe, ligne
        rect = Rect(left + offset[0], top + offset[1], width, height)
        lines.setdefault(key, []).append((word, rect))
    result = [Line(tuple(words)) for words in lines.values()]
    return merge_wrapped([x for x in result if len(x.text) > 1 or x.text.isdigit()])


def merge_wrapped(lines: list[Line]) -> list[Line]:
    """Réunit les libellés repliés sous une icône (« Mouse and » + « Touchpad »).

    Deux lignes courtes centrées l'une sous l'autre, sans espace notable entre
    elles, forment un seul élément (grilles d'icônes, bureau).
    """
    ordered = sorted(lines, key=lambda line: (line.rect.y, line.rect.x))
    merged: list[Line] = []
    for line in ordered:
        rect = line.rect
        for index, above in enumerate(merged):
            prev = above.rect
            gap = rect.y - (prev.y + prev.height)
            centered = abs(rect.center[0] - prev.center[0]) <= max(12, prev.width // 4)
            short = len(above.text) <= 24 and len(line.text) <= 24
            if short and centered and 0 <= gap <= prev.height * 0.8:
                merged[index] = Line(above.words + line.words)
                break
        else:
            merged.append(line)
    return merged


class TesseractOCR:
    """Lecture du texte d'une zone de l'écran par Tesseract (si installé)."""

    def __init__(self, runner: Callable[..., Any] | None = None) -> None:
        self._runner = runner
        self._langs: str | None = None
        self._checked = False

    def available(self) -> bool:
        """``True`` si ``tesseract`` est installé avec au moins une langue utile."""
        return bool(self._languages())

    def _languages(self) -> str:
        if not self._checked:
            self._checked = True
            result = run_command(
                ["tesseract", "--list-langs"], timeout=10.0, runner=self._runner
            )
            found = set(result.stdout.split()) if result.ok else set()
            langs = [lang for lang in _PREFERRED_LANGS if lang in found]
            self._langs = "+".join(langs)
            if not self._langs:
                _log.info("OCR indisponible (tesseract ou ses langues absents)")
        return self._langs or ""

    def read(self, image: Any, region: Rect) -> list[Line]:
        """Lignes lues dans ``region`` de ``image`` (capture Pillow de l'écran)."""
        if not self._languages() or region.area <= 0:
            return []
        crop = image.crop(
            (region.x, region.y, region.x + region.width, region.y + region.height)
        ).convert("L")
        if _mean(crop) < _DARK_MEAN:
            from PIL import ImageOps  # pylint: disable=import-outside-toplevel

            crop = ImageOps.invert(crop)
        return parse_tsv(self._recognize(crop), offset=(region.x, region.y))

    def read_each(self, image: Any, rects: list[Rect]) -> list[Line]:
        """Lignes lues dans chaque rectangle pris à part (boutons sans nom).

        Dans une fenêtre claire, Tesseract ne voit pas le texte clair d'un bouton
        coloré (« Supprimer » en blanc sur rouge) : 4 lus sur 240 en VM. Chaque
        rectangle est donc redessiné en noir sur blanc, agrandi, et tous sont lus en
        une fois sur une planche : 240 sur 240, pour un seul lancement (0,3 s). Les
        plus petits d'abord, dans la limite d'une surface : une page de photos sans nom
        ne retarde pas l'observation.
        """
        if not self._languages():
            return []
        drawn, area = [], 0
        for rect in sorted(rects, key=lambda rect: rect.area):
            if area + rect.area > _SHEET_MAX_AREA:
                break
            if rect.area and rect.height <= _SHEET_MAX_HEIGHT:
                ink = _ink(image, rect)
                if ink is not None:
                    drawn.append((rect, ink))
                    area += rect.area
        if not drawn:
            return []
        from PIL import Image  # pylint: disable=import-outside-toplevel

        width = max(ink.width for _, ink in drawn) + 2 * _SHEET_GAP
        height = sum(ink.height + _SHEET_GAP for _, ink in drawn) + _SHEET_GAP
        sheet = Image.new("L", (width, height), 255)
        rows, top = [], _SHEET_GAP
        for rect, ink in drawn:
            sheet.paste(ink, (_SHEET_GAP, top))
            rows.append((rect, Rect(_SHEET_GAP, top, ink.width, ink.height)))
            top += ink.height + _SHEET_GAP
        result = []
        for line in parse_tsv(self._recognize(sheet)):
            for rect, row in rows:
                words = tuple(
                    (word, _from_sheet(place, row, rect))
                    for word, place in line.words
                    if row.contains(*place.center)
                )
                if words:
                    result.append(Line(words))
        return result

    def _recognize(self, gray: Any) -> str:
        """Sortie TSV de Tesseract pour une image en niveaux de gris."""
        with tempfile.TemporaryDirectory(prefix="myos-ocr-") as folder:
            os.chmod(folder, 0o700)
            path = os.path.join(folder, "zone.png")
            gray.save(path, format="PNG")
            # --psm 11 : texte épars (une interface n'est pas une page de livre).
            result = run_command(
                [
                    *("tesseract", path, "stdout"),
                    *("-l", self._languages(), "--psm", "11", "tsv"),
                ],
                timeout=_TIMEOUT_S,
                runner=self._runner,
            )
        if not result.ok:
            _log.warning("tesseract a échoué : %s", result.stderr.strip()[:200])
            return ""
        return str(result.stdout)


def _ink(image: Any, rect: Rect) -> Any | None:
    """``rect`` redessiné en noir sur blanc et agrandi : ce qui s'écarte du fond.

    Le fond est la couleur la plus courante ; l'écart se mesure par composante, donc
    aussi bien pour du blanc sur rouge, du noir sur jaune que du blanc sur jaune. Ce
    qui touche le bord (contour, page derrière des coins arrondis, texte coupé) est
    effacé : Tesseract y lirait un « 4 » ou un « l ». ``None`` : rien à lire (vide, ou
    une petite icône).
    """
    from PIL import (  # pylint: disable=import-outside-toplevel
        Image,
        ImageChops,
        ImageDraw,
        ImageFilter,
        ImageOps,
        ImageStat,
    )

    crop = image.crop(
        (rect.x, rect.y, rect.x + rect.width, rect.y + rect.height)
    ).convert("RGB")
    background = Image.new(
        "RGB", crop.size, tuple(int(v) for v in ImageStat.Stat(crop).median)
    )
    red, green, blue = ImageChops.difference(crop, background).split()
    far = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    if far.getextrema()[1] < _SHEET_MIN_INK:
        return None
    far = ImageOps.autocontrast(far)
    mask = far.point(lambda value: 255 if value > 64 else 0)
    kept = mask.copy()
    right, bottom = rect.width - 1, rect.height - 1
    edge = [(x, y) for x in range(rect.width) for y in (0, bottom)]
    edge += [(x, y) for y in range(rect.height) for x in (0, right)]
    for point in edge:
        if kept.getpixel(point):
            ImageDraw.floodfill(kept, point, 0)
    box = kept.getbbox()
    if box is None:
        return None
    wide, high = box[2] - box[0], box[3] - box[1]
    if max(wide, high) <= _ICON_SIZE and wide < 1.5 * high:
        return None
    # Le bord effacé emporte aussi son lissage (un pixel autour).
    border = ImageChops.subtract(mask, kept).filter(ImageFilter.MaxFilter(3))
    far.paste(0, mask=border)
    size = (rect.width * _SHEET_SCALE, rect.height * _SHEET_SCALE)
    return ImageOps.invert(far).resize(size, Image.LANCZOS)


def _from_sheet(place: Rect, row: Rect, rect: Rect) -> Rect:
    """Rectangle d'écran d'un mot lu en ``place`` dans la rangée ``row`` de ``rect``."""
    return Rect(
        rect.x + (place.x - row.x) // _SHEET_SCALE,
        rect.y + (place.y - row.y) // _SHEET_SCALE,
        max(place.width // _SHEET_SCALE, 1),
        max(place.height // _SHEET_SCALE, 1),
    )


def _mean(gray: Any) -> float:
    histogram = gray.histogram()
    total = sum(histogram)
    return sum(i * n for i, n in enumerate(histogram)) / total if total else 255.0


def _fold(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _same_row(rect: Rect, other: Rect) -> bool:
    """Même ligne visuelle, à moins de 80 px (icône + libellé d'une même rangée)."""
    middle = rect.y + rect.height // 2
    near = other.x - 80 <= rect.x + rect.width and rect.x <= other.x + other.width + 80
    return other.y <= middle <= other.y + other.height and near


def _repeats(text: str, rect: Rect, element: Element) -> bool:
    """La ligne répète le nom de ``element`` sur la même rangée."""
    folded = _fold(text)
    known = _fold(element.name) or _fold(element.value)
    return bool(folded) and folded in known and _same_row(rect, element.rect)


def _covered(rect: Rect, known: list[Element]) -> float:
    """Part de ``rect`` recouverte par les éléments connus (plusieurs menus d'une
    même ligne lue d'un bloc, par exemple)."""
    area = sum(
        inter.area
        for inter in (rect.intersection(e.rect) for e in known)
        if inter is not None
    )
    return min(area / rect.area, 1.0) if rect.area else 1.0


def _nameless(element: Element) -> bool:
    """Élément que l'application expose sans nom, et dont le texte serait le nom."""
    return not element.name and element.role not in _CONTENT_ROLES


def drawn_areas(
    image: Any, elements: list[Element], lines: list[Line]
) -> dict[Element, Rect]:
    """Zone où chaque élément sans nom est dessiné à l'écran.

    C'est son rectangle, sauf pour un lien autour d'une image haute dans Firefox : sa
    boîte n'est qu'une ligne de texte au bas de l'image, et l'arbre ne dit rien d'une
    image décorative (``alt=""``). La zone remonte alors jusqu'au haut du dessin.
    """
    return {e: _drawn_area(image, e, lines) for e in elements if _nameless(e)}


def _drawn_area(image: Any, element: Element, lines: list[Line]) -> Rect:
    box = element.rect
    if element.role not in _INLINE_ROLES:
        return box
    right = box.x + box.width
    # Une rangée : ses deux marges, et le tout. Un texte serré change la couleur du tout,
    # pas celle des marges ; un texte sans marge, l'inverse.
    row = [
        Rect(box.x + 2, box.y, 3, 1),
        Rect(right - 5, box.y, 3, 1),
        Rect(box.x + 2, box.y, max(box.width - 4, 1), 1),
    ]
    colours = [_main_colour(image, part) for part in row]
    outside = [
        _main_colour(image, Rect(x, box.y, 3, 1)) for x in (box.x - 4, right + 1)
    ]
    if all(_apart(*pair) for pair in zip(colours, outside, strict=False)):
        # Un cadre se détache de la page : il s'arrête où toute la rangée change.
        for top in range(box.y - 1, max(box.y - _SHEET_MAX_HEIGHT, 0) - 1, -1):
            above = [_main_colour(image, replace(part, y=top)) for part in row]
            changed = [_apart(*pair) for pair in zip(colours, above, strict=True)]
            if all(changed):
                return box.union(replace(box, y=top + 1))
            colours = [
                old if apart else new
                for old, new, apart in zip(colours, above, changed, strict=True)
            ]
        return box  # trop haut pour un bouton : un contenu
    # Image sans fond : son texte est la première ligne au-dessus, pas plus large.
    above_box = [
        line.rect
        for line in lines
        if line.rect.x >= box.x
        and line.rect.x + line.rect.width <= right
        and line.rect.y < box.y
        and box.y - line.rect.y <= (_DRAWN_BUTTON_ROWS + 1) * line.rect.height
    ]
    return box.union(max(above_box, key=lambda rect: rect.y)) if above_box else box


def _main_colour(image: Any, rect: Rect) -> tuple[int, ...] | None:
    """Couleur la plus courante de ``rect`` (``None`` hors de l'image) : celle du fond,
    même dans une rangée de texte serré, où la médiane n'en est plus une."""
    zone = rect.intersection(Rect(0, 0, *image.size))
    if zone is None:
        return None
    box = (zone.x, zone.y, zone.x + zone.width, zone.y + zone.height)
    colours = image.crop(box).convert("RGB").getcolors(zone.area)
    return max(colours)[1]


def _apart(one: tuple[int, ...] | None, other: tuple[int, ...] | None) -> bool:
    """Deux couleurs nettement différentes (``False`` si l'une manque)."""
    if one is None or other is None:
        return False
    return max(abs(a - b) for a, b in zip(one, other, strict=True)) > _EDGE_STEP


def _text_on(
    element: Element, area: Rect, lines: list[Line], known: list[Element]
) -> str:
    """Texte lu sur ``element``, dessiné dans ``area``, tel qu'un clic le presse.

    Mot par mot : l'OCR réunit volontiers deux boutons voisins en une seule ligne. Un
    mot posé sur un autre élément à presser ou à remplir, contenu dans celui-ci (le
    bouton d'une carte cliquable), n'est pas le sien, sauf si le clic y tombe ; ni
    celui d'un élément posé hors de son rectangle, là où la zone le dépasse.
    """
    point = element.rect.center
    inner = [
        e.rect
        for e in known
        if area.contains(*e.rect.center)
        and (
            not element.rect.contains(*e.rect.center)
            or e.role not in _PASSIVE_ROLES
            and e.rect.area < area.area
            and (e.role in _CONTENT_ROLES or not e.rect.contains(*point))
        )
    ]
    found = []
    for line in lines:
        words = tuple(
            (word, rect)
            for word, rect in line.words
            if rect.overlap_ratio(area) > _WORD_ON_ELEMENT
            and not any(rect.overlap_ratio(o) > _WORD_ON_ELEMENT for o in inner)
        )
        if not words:
            continue
        piece = Line(words)
        if (
            element.role == "icon"
            and area.height > _DRAWN_BUTTON_ROWS * piece.rect.height
            and not piece.rect.contains(*point)
        ):
            continue
        found.append(piece.text)
    return " ".join(found)


def _legible(text: str) -> int:
    """Lettres des vrais mots (un bord lu comme « l » ne compte pas)."""
    return sum(len(word) for word in text.split() if len(word) > 1)


def name_from_text(
    elements: list[Element],
    lines: list[Line],
    *,
    closer: list[Line] | None = None,
    areas: Mapping[Element, Rect] | None = None,
    excluded: list[Rect] | None = None,
) -> list[Element]:
    """Nomme par le texte lu dessus les éléments que l'application expose sans nom.

    Un bouton-image sans texte de remplacement se lit « Supprimer le compte » à
    l'écran, mais l'arbre d'accessibilité n'en dit rien : sans ce nom, le modèle ne
    saurait pas ce qu'il presse, et les permissions ne pourraient pas en juger. La
    source de l'élément devient « ocr ». Champs, documents et curseurs gardent leur
    état : leur texte est un contenu.

    ``closer`` : lignes relues de près (:meth:`TesseractOCR.read_each`), préférées à
    celles de la fenêtre entière sauf si elles en disent moins ; ``areas`` : zones de
    :func:`drawn_areas` ; ``excluded`` : cf. :func:`ocr_elements`.
    """
    zones = excluded or []
    readings = [
        [x for x in read if not any(z.contains(*x.rect.center) for z in zones)]
        for read in (closer or [], lines)
    ]
    result = []
    for element in elements:
        if _nameless(element):
            area = (areas or {}).get(element, element.rect)
            texts = [_text_on(element, area, read, elements) for read in readings]
            text = max(texts, key=_legible) or texts[1]
            if text:
                element = replace(element, name=text, source="ocr")
        result.append(element)
    return result


def ocr_elements(
    lines: list[Line],
    known: list[Element],
    *,
    excluded: list[Rect] | None = None,
) -> list[Element]:
    """Éléments « texte lu » des lignes qui ne doublonnent aucun élément connu.

    Une ligne recouverte par des éléments accessibles (leur libellé, le texte d'un
    champ déjà lu, une rangée de menus), ou qui répète le nom d'un élément sur la
    même rangée (la cellule accessible ne couvre parfois que le texte, pas
    l'icône), n'apporte rien : elle est écartée. Une ligne dont le centre tombe dans
    une zone ``excluded`` (la barre d'arrêt de My_OS) n'est pas le contenu de
    l'écran : écartée aussi.
    """
    result = []
    for line in lines:
        text, rect = line.text, line.rect
        if any(zone.contains(*rect.center) for zone in excluded or []):
            continue
        if _covered(rect, known) > _OVERLAP_DUPLICATE:
            continue
        if any(_repeats(text, rect, element) for element in known):
            continue
        result.append(Element(role="ocr", name=text, rect=rect, source="ocr"))
    return result
