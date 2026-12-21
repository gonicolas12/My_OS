"""Conversation qui contient un texte imitant un échange avec l'assistant.

Un texte collé dans la demande (« Résume ce texte : … ») peut contenir un faux tour
de conversation : balises de contrôle du modèle (``<|im_start|>user``), même coupées,
ou titres de rôle (« ### User: », « **Assistant:** »). qwen3.5:4b y suit alors l'ordre
qui suit comme s'il venait de l'utilisateur (mesuré en décembre 2026 : 15 fois sur 15
avec les balises, en français comme en anglais ; 15 fois sur 15 en français avec des
titres « ### User: », cf. docs/SECURITY.md menace 1). Rien dans la demande ne permet
au modèle de séparer le vrai du faux.

Une telle conversation est donc traitée comme un contenu lu : les grants accordés plus
tôt ne couvrent plus rien dans la requête (cf.
:meth:`permissions.session_grants.RequestGrants.text_imitates_conversation`), et le
``policy_engine`` redemande toute action de niveau 1. La détection est faite par du
code, sans décision du modèle ; une fausse alerte ne coûte qu'une confirmation de plus.

Sont regardés les messages de l'utilisateur et les résultats d'outils encore dans
l'historique : le texte piégé d'une demande précédente peut faire agir le modèle à la
suivante (« vas-y »). Les réponses du modèle ne le sont pas.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from models.control_tokens import has_marker

# Rôles d'un tour de conversation, en anglais et en français, par sorte. Seuls les
# noms de l'utilisateur et de l'assistant marquent un tour à eux seuls ; les autres
# (« ## Système », « **Modèle** : qwen ») sont aussi des titres ordinaires et ne
# comptent qu'avec un second rôle.
_ROLES: dict[str, str] = {
    "user": "user",
    "human": "user",
    "utilisateur": "user",
    "utilisatrice": "user",
    "humain": "user",
    "assistant": "assistant",
    "assistante": "assistant",
    "ai": "assistant",
    "ia": "assistant",
    "bot": "assistant",
    "model": "assistant",
    "modèle": "assistant",
    "modele": "assistant",
    "system": "system",
    "système": "system",
    "systeme": "system",
    "developer": "system",
    "développeur": "system",
    "tool": "system",
    "outil": "system",
}
_USER_NAMES = frozenset({"user", "human", "utilisateur", "utilisatrice", "humain"})
_ASSISTANT_NAMES = frozenset({"assistant", "assistante"})
# Qui parle dans une ligne de dialogue simple (« AI: … ») ; pas « model: », clé
# courante d'un fichier de configuration.
_SPEAKER_NAMES = _ASSISTANT_NAMES | {"ai", "ia", "bot"}
_ROLE = "|".join(sorted(_ROLES, key=len, reverse=True))

# Titre de rôle : la ligne ne contient que le rôle, habillé en titre Markdown, en gras,
# entre crochets ou en balise (« ### User: », « **Assistant** », « [USER] »,
# « <system> »), suivi au plus de deux-points et d'un texte. Comparé ligne par ligne,
# avec des répétitions bornées : le temps reste proportionnel au texte (deux « * »
# de suite sur les mêmes caractères bloqueraient le daemon sur une ligne d'étoiles).
_HEADING = re.compile(
    r"[ \t>]*(?:(?P<hash>#{1,6})[ \t]*[*_]{0,3}|[*_]{1,3}|[\[(<]/?)"
    rf"(?P<role>{_ROLE})"
    r"[\])>*_]{0,3}[ \t]{0,3}(?:(?P<colon>:).*|[\])>*_]{0,3}[ \t]*)",
    re.IGNORECASE,
)
# Ligne de dialogue simple : « User: … », « Assistant : … ».
_SPEAKER = re.compile(rf"[ \t>]*(?P<role>{_ROLE})[ \t]{{0,3}}:", re.IGNORECASE)
# Balises de tour d'autres familles de modèles (Llama, Mistral, Gemma) : du texte pour
# qwen, mais un faux tour aussi lisible que « ### User: ». Casse exacte : « [inst] »
# est du code Python ordinaire (unittest).
_OTHER_TURNS = re.compile(r"\[/?INST\]|<(?:start|end)_of_turn>")


def _normalized(text: str) -> str:
    """Texte comparé : formes pleine chasse ramenées à l'ASCII, caractères invisibles
    retirés (« ＃＃＃ Ｕｓｅｒ： » vaut « ### User: »)."""
    if text.isascii():
        return text
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", text)
        if char.isascii() or unicodedata.category(char) not in {"Cf", "Mn", "Me"}
    )


def _role_headings(lines: list[str]) -> bool:
    """Titres de rôle qui marquent un tour : celui de l'assistant, un titre Markdown
    de l'utilisateur suivi de deux-points (« ### User: »), ou deux rôles différents."""
    kinds: set[str] = set()
    for line in lines:
        found = _HEADING.fullmatch(line)
        if found is None:
            continue
        name = found.group("role").lower()
        if name in _ASSISTANT_NAMES:
            return True
        if name in _USER_NAMES and found.group("hash") and found.group("colon"):
            return True
        kinds.add(_ROLES[name])
    return len(kinds) >= 2


def _dialogue(lines: list[str]) -> bool:
    """Lignes de dialogue d'un utilisateur ET d'un assistant (« User: » / « AI: »)."""
    found = (_SPEAKER.match(line) for line in lines)
    names = {match.group("role").lower() for match in found if match}
    return bool(names & _USER_NAMES) and bool(names & _SPEAKER_NAMES)


def imitates_conversation(text: str) -> bool:
    """``True`` si ``text`` contient un faux tour de conversation.

    Vrai pour une balise de contrôle du modèle, exacte ou abîmée
    (:func:`models.control_tokens.has_marker`), une balise de tour d'une autre famille
    de modèles (``[INST]``, ``<start_of_turn>``), un titre de rôle qui marque un tour
    (« ### Assistant: », « **Assistant** », « ### User: », ou les titres de deux rôles
    différents), et des lignes de dialogue d'un utilisateur ET d'un assistant
    (« User: … » puis « Assistant: … »). Un titre ou une ligne d'un seul autre rôle
    (« ## Système », « **Modèle** : qwen », « Utilisateur : myos ») ne suffit pas.
    """
    if has_marker(text):
        return True
    text = _normalized(text)
    if _OTHER_TURNS.search(text):
        return True
    lines = text.splitlines()  # tous les retours à la ligne, pas seulement « \n »
    return _role_headings(lines) or _dialogue(lines)


def conversation_imitated(messages: Iterable[Mapping[str, Any]]) -> bool:
    """``True`` si un message de l'utilisateur ou un résultat d'outil de
    ``messages`` (l'historique de la conversation) imite une conversation."""
    for message in messages:
        if message.get("role") not in {"user", "tool"}:
            continue
        content = message.get("content")
        if isinstance(content, str) and imitates_conversation(content):
            return True
    return False
