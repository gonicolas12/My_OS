"""Balises de contrôle du modèle local trouvées dans un texte qu'on lui envoie.

Le gabarit de chat de Qwen sépare les tours par des balises (``<|im_start|>user``,
``<|im_end|>``, ``</tool_response>``…). Ollama lit le prompt rendu d'un bloc : écrites
dans un fichier, un titre de fenêtre ou la sortie d'une commande, elles deviennent les
mêmes jetons que celles du gabarit. Un contenu lu peut donc fermer son résultat
d'outil et ouvrir un faux tour « utilisateur » (cf. SECURITY menace 1).

Deux protections, faites par du code, sans décision du modèle :

- :func:`cut_control_tokens` coupe chaque balise (``<|im_end|>`` → ``< |im_end|>``) :
  elle n'est plus qu'un texte, encore lisible ;
- :func:`quote_marked_text` y ajoute, pour un contenu lu, « | » devant chaque ligne.
  Couper ne suffit pas : qwen3.5:4b suit encore 28 à 30 fois sur 30 un faux tour dont
  les balises sont coupées, contre 0 à 4 fois sur 30 quand il est aussi cité.

Un texte sans balise ressort identique, à l'octet près. Rien n'est changé dans
l'historique du daemon ni au popup : seul l'envoi au modèle local l'est.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Balises de Qwen 3.5 qui ne sont pas de la forme <|nom|> (liste complète, lue par
# ``/api/show``, dans tests/test_models/test_control_tokens.py).
_TAGS = "tool_call|tool_response|think"

# Une balise exacte, celle qu'Ollama lirait comme un jeton de contrôle.
_TOKEN = re.compile(rf"<(?=\|\w+\|>|/?(?:{_TAGS})>)", re.IGNORECASE)

# Une balise même abîmée (espaces, retours à la ligne, <im_start> sans ses barres) : du
# texte pour Ollama, mais que le modèle suit autant qu'une vraie (30 fois sur 30). Les
# blancs ne se suivent jamais dans le motif : son temps reste proportionnel au texte.
_GAP = r"[\s\x00-\x1f\x7f]*"
_NAMES = rf"{_TAGS}|im_start|im_end"
_MARKER = re.compile(
    rf"<{_GAP}(?:\|{_GAP}\w{{1,40}}{_GAP}\|{_GAP}|(?:/{_GAP})?(?:{_NAMES}){_GAP})>",
    re.IGNORECASE,
)

# Tout ce qui peut passer pour un retour à la ligne : aucune ligne hors citation.
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_QUOTE = "| "


def cut_control_tokens(text: str) -> str:
    """``text`` où chaque balise de contrôle est coupée par une espace."""
    return _TOKEN.sub("< ", text)


def has_marker(text: str) -> bool:
    """``True`` si ``text`` contient une balise de contrôle, exacte ou déguisée.

    Déguisée : espaces, caractères invisibles ou variantes pleine chasse (``＜｜``).
    """
    if not text.isascii():
        text = "".join(
            char
            for char in unicodedata.normalize("NFKC", text)
            if char.isascii() or unicodedata.category(char) not in {"Cf", "Mn", "Me"}
        )
    return _MARKER.search(text) is not None


def quote_marked_text(text: str) -> str:
    """Contenu lu tel qu'envoyé au modèle : cité ligne par ligne, balises coupées,
    s'il contient une balise de contrôle ; sinon ``text`` lui-même."""
    if not has_marker(text):
        return text
    quoted = _LINE_BREAK.sub(lambda found: found.group() + _QUOTE, text)
    return cut_control_tokens(_QUOTE + quoted)


def cut_in_value(value: Any) -> Any:
    """Copie d'un argument d'outil (texte, liste, dictionnaire) aux balises coupées."""
    if isinstance(value, str):
        return cut_control_tokens(value)
    if isinstance(value, list):
        return [cut_in_value(item) for item in value]
    if isinstance(value, dict):
        return {cut_in_value(key): cut_in_value(item) for key, item in value.items()}
    return value
