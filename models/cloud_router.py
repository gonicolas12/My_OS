"""Backend cloud (Claude via l'API Anthropic) + routeur de sélection par requête.

Décision de contrat (cf. docs/INTERFACES.md §5.2) : le backend cloud implémente le
**même protocole** :class:`daemon.orchestrator.Model` que le local
(``respond(messages, on_token) -> Plan``), en s'appuyant sur le **tool use
Anthropic**. L'IA cloud pilote donc les outils par la *même* boucle agentique et le
*même* ``policy_engine`` que le local — un seul chemin de code, un seul choke point
de sécurité. Le LLM cloud n'a **aucun droit supplémentaire** par rapport au local.

Sécurité (cf. docs/SECURITY.md menaces 2 & 4) :

* la clé API n'est **jamais** en dur ni en clair : elle vient de
  :mod:`models.secrets` (trousseau OS) ; ``anthropic`` est importé **paresseusement** ;
* le cloud est **opt-in par requête** : c'est l'``Orchestrator`` qui choisit ce
  backend selon ``use_cloud`` (cf. INTERFACES §5.3), jamais le modèle ;
* le contenu lu reste une **donnée** non fiable : les schémas d'outils et le system
  prompt sont partagés avec le local, qui rappelle déjà l'invariant.

Le schéma d'outils envoyé à Claude est **dérivé** de celui du local
(:func:`models.local_llm.tools_schema`, format Ollama) pour éviter une 3ᵉ copie de la
liste d'outils, et le system prompt réutilise
:data:`models.prompts.BASE_SYSTEM_PROMPTS` (+ une note « cloud » honnête). Les deux
suivent la langue de la requête, comme en local.

**Réflexion** (Claude Sonnet 5.5 et 5.6, cf. INTERFACES §5.2). Le modèle réfléchit par défaut
(réflexion adaptative). Dans une boucle d'outils, chaque tour repart tel que l'API l'a
renvoyé (``Plan.raw_content`` : blocs de réflexion signés, vrais identifiants des appels
d'outils). Ces blocs sont liés à la conversation qui les a produits : toute modification
d'un tour antérieur les invalide (erreur 400 par défaut). Or l'historique
de My_OS change entre deux requêtes (langue, élagage, captures d'écran retirées en fin
de requête) ; pendant une requête en mode cloud, il ne fait que s'allonger (la capture
de chaque étape du contrôle de l'écran reste jusqu'à la fin de la requête, cf.
``Orchestrator._append_tool_result``). D'où deux règles : seule la réflexion de la
requête en cours repart (retirer les blocs du début de l'historique est permis), et
l'API écarte un bloc devenu invalide au lieu d'échouer (``drop_block``, en-tête bêta),
par sécurité. Une réponse coupée (longueur maximale) ou refusée n'exécute aucun outil.

**Cache de prompt** (cf. INTERFACES §5.2). Les outils et le prompt système d'une langue
(~5 000 tokens) ne changent pas d'une requête à l'autre : un point de cache à la fin du
prompt système les fait relire depuis le cache, au vingtième du prix d'entrée, par toute
requête de la même langue, conversation neuve comprise ; le point mobile du cache
automatique (fin de la conversation) couvre la boucle d'outils et la demande suivante.
Rien de variable (date, heure, identifiant) n'entre dans ce préfixe.
"""

from __future__ import annotations

import base64
import hashlib
import time
from typing import Any

from core.i18n import N_, SUPPORTED_LANGUAGES, current_language, tr
from core.logger import get_logger
from daemon.orchestrator import Model, Plan, TokenCallback, ToolCall
from models import secrets
from models.cloud_models import (
    EFFORT_LEVELS,
    is_model_id,
    output_limit,
    recommended_effort,
)
from models.local_llm import tools_schema, with_language_reminders
from models.prompts import system_prompt

# Modèle Claude par défaut (récent, bon rapport vitesse/intelligence). Configurable
# via core.config.ModelConfig.cloud_model.
DEFAULT_CLOUD_MODEL = "claude-sonnet-5-6"

# En-tête bêta qui permet de demander d'écarter un bloc de réflexion invalidé par une
# modification de l'historique au lieu d'échouer (réflexion adaptative seulement).
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
# Arrêts qui coupent le tour avant sa fin : le plan est incomplet, rien ne s'exécute.
_LENGTH_STOPS = frozenset({"max_tokens", "model_context_window_exceeded"})
# Cache de prompt : 5 minutes, renouvelées gratuitement à chaque lecture (le popup
# s'utilise par rafales). L'écriture coûte 1,25 fois le prix d'entrée, la lecture 0,05.
# Deux points sur les quatre permis : fin du prompt système, et fin de la conversation.
CACHE_CONTROL = {"type": "ephemeral"}

_cloud_log = get_logger("myosd.cloud")

_CUT_NOTICE = N_(
    "⚠ Réponse coupée : Claude a atteint la longueur maximale d'une réponse. Aucune "
    "action de ce tour n'a été lancée ; reformulez la demande ou découpez-la."
)
_REFUSAL_NOTICE = N_(
    "⚠ Claude a refusé de poursuivre cette demande (règles d'usage d'Anthropic). "
    "Aucune action de ce tour n'a été lancée."
)

# Note de backend « cloud » ajoutée au prompt de base : honnête sur le fait que la
# conversation quitte la machine, et rappelle que les permissions restent locales.
_CLOUD_NOTES = {
    "fr": (
        "\n\nPour cette requête, tu fonctionnes en mode CLOUD : la conversation est "
        "envoyée à l'API Anthropic (Claude), un service distant. Tu restes soumis au "
        "moteur de permissions LOCAL — tu n'as aucun droit supplémentaire, et toute "
        "action sensible passe par une confirmation de l'utilisateur, exactement "
        "comme en local."
    ),
    "en": (
        "\n\nFor this request, you run in CLOUD mode: the conversation is sent to "
        "the Anthropic API (Claude), a remote service. You remain subject to the "
        "LOCAL permission engine — you have no extra rights, and every sensitive "
        "action goes through a confirmation by the user, exactly as in local mode."
    ),
}


def _to_anthropic_tools(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convertit le schéma d'outils Ollama (``function``) au format Anthropic.

    Ollama : ``{"type": "function", "function": {name, description, parameters}}``.
    Anthropic : ``{name, description, input_schema}``. On dérive le second du
    premier pour garder **une seule** source de vérité des outils.
    """
    tools: list[dict[str, Any]] = []
    for entry in schema:
        function = entry.get("function", entry)
        tools.append(
            {
                "name": function["name"],
                "description": function.get("description", ""),
                "input_schema": function.get(
                    "parameters", {"type": "object", "properties": {}}
                ),
            }
        )
    return tools


def _field(block: Any, name: str) -> Any:
    """Champ d'un bloc de contenu, objet du SDK ou dict."""
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def _raw_blocks(message: dict, *, current_request: bool) -> list[Any] | None:
    """Tour assistant tel que l'API l'a renvoyé, s'il correspond encore au message.

    Dans la requête en cours (la boucle d'outils), le contenu brut repart tel quel,
    blocs de réflexion signés compris. Pour les requêtes précédentes, seuls le texte et
    les appels d'outils (avec leurs vrais identifiants) repartent : retirer la réflexion
    du début de l'historique est permis, alors qu'un historique modifié entre deux
    requêtes (langue, élagage) invaliderait ces blocs. ``None`` : pas de contenu brut,
    ou des appels d'outils qui ne correspondent plus (conversion générique).
    """
    raw = message.get("raw_content")
    if not isinstance(raw, list) or not raw:
        return None
    uses = [
        _field(block, "name") for block in raw if _field(block, "type") == "tool_use"
    ]
    if uses != [call.tool for call in message.get("tool_calls") or []]:
        return None
    if current_request:
        return list(raw)
    kept = [block for block in raw if _field(block, "type") not in _THINKING_TYPES]
    return kept or None


def _to_anthropic(messages: list[dict]) -> list[dict]:
    """Traduit l'historique générique de l'orchestrator au format Messages Anthropic.

    Historique générique (cf. INTERFACES §6.5) :
      - ``{"role": "user", "content": str}``
      - ``{"role": "assistant", "content": str, "tool_calls": list[ToolCall]}``,
        plus ``raw_content`` pour un tour produit par le cloud
      - ``{"role": "tool", "tool": str, "content": str}``

    Format Anthropic : le ``system`` est passé à part ; un appel d'outil est un bloc
    ``tool_use`` (avec un ``id``) dans un message ``assistant`` ; son résultat est un
    bloc ``tool_result`` (référant le **même** ``tool_use_id``) dans un message
    ``user``. Un tour produit par le cloud repart tel que l'API l'a renvoyé (cf.
    :func:`_raw_blocks`). Les ``ToolCall`` génériques (tours du local) n'ont pas
    d'``id`` : on en **synthétise** de façon déterministe. Chaque résultat d'outil est
    apparié au ``tool_use`` qui précède, dans l'ordre (l'orchestrator émet un message
    ``tool`` par ``tool_call``, dans l'ordre — cf. INTERFACES §6).
    """
    out: list[dict] = []
    pending_ids: list[str] = []  # file des tool_use en attente de leur résultat
    counter = 0
    # La requête en cours commence au dernier message de l'utilisateur.
    last_user = max(
        (i for i, message in enumerate(messages) if message.get("role") == "user"),
        default=-1,
    )
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "user":
            out.append({"role": "user", "content": str(message.get("content", ""))})
        elif role == "assistant":
            raw = _raw_blocks(message, current_request=index > last_user)
            if raw is not None:
                out.append({"role": "assistant", "content": raw})
                pending_ids.extend(
                    str(_field(block, "id"))
                    for block in raw
                    if _field(block, "type") == "tool_use"
                )
                continue
            blocks: list[dict] = []
            text = str(message.get("content", "") or "")
            if text.strip():
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                counter += 1
                tool_use_id = f"toolu_{counter}"
                pending_ids.append(tool_use_id)
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tool_use_id,
                        "name": call.tool,
                        "input": dict(call.args or {}),
                    }
                )
            if blocks:  # un tour assistant vide (ni texte ni outil) n'est pas envoyé
                out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            tool_use_id = pending_ids.pop(0) if pending_ids else f"toolu_{counter}"
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": _tool_content(message),
                        }
                    ],
                }
            )
    return out


def _tool_content(message: dict) -> str | list[dict]:
    """Contenu d'un résultat d'outil : le texte, et la capture d'écran s'il y en a une.

    En mode cloud, l'historique garde la capture de chaque étape de la requête en cours
    (une par tour du modèle, cf. ``Orchestrator._append_tool_result``) : elles
    repartent toutes, à leur place, à chaque appel.
    """
    text = str(message.get("content", ""))
    image = message.get("image")
    if not isinstance(image, bytes):
        return text
    return [
        {"type": "text", "text": text},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.b64encode(image).decode("ascii"),
            },
        },
    ]


def _count_captures(messages: list[dict]) -> int:
    """Nombre de captures d'écran dans les messages d'une requête (résultats d'outils)."""
    return sum(
        1
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and isinstance(block.get("content"), list)
        for part in block["content"]
        if part.get("type") == "image"
    )


def _make_anthropic_client(api_key: str | None) -> Any:
    """Instancie un client Anthropic. Import paresseux : ``anthropic`` n'est requis
    qu'ici, pas pour importer le module (tests, mode stub)."""
    import anthropic  # pylint: disable=import-outside-toplevel

    return anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()


def _log_response(  # pylint: disable=too-many-arguments
    final: Any,
    model: str,
    first_word: float | None,
    total: float,
    captures: int = 0,
    effort: str | None = None,
) -> None:
    """Journalise une réponse du cloud : arrêt, durées, tokens facturés et captures
    d'écran envoyées avec l'appel (sans contenu).

    Complète l'envoi tracé par l'orchestrator (cf. INTERFACES §5.4) ; sert aussi à
    mesurer les réglages de la réflexion (« premier mot » = premier texte affiché).
    """
    usage = getattr(final, "usage", None)

    def count(name: str) -> int:
        return int(getattr(usage, name, None) or 0)

    dropped = sum(
        1
        for change in getattr(final, "input_transformations", None) or []
        if _field(change, "type") == "thinking_dropped"
    )
    details = getattr(final, "stop_details", None)
    _cloud_log.info(
        "Réponse CLOUD (%s) : arrêt %s%s, premier mot %s, durée %.1f s ; tokens : "
        "entrée %d (cache lu %d, écrit %d), sortie %d ; blocs de réflexion écartés %d ; "
        "captures d'écran envoyées %d ; effort %s",
        model,
        getattr(final, "stop_reason", None),
        f" ({_field(details, 'category')})" if details is not None else "",
        f"{first_word:.1f} s" if first_word is not None else "aucun",
        total,
        count("input_tokens"),
        count("cache_read_input_tokens"),
        count("cache_creation_input_tokens"),
        count("output_tokens"),
        dropped,
        captures,
        effort or "par défaut",
    )


class ClaudeClient:  # pylint: disable=too-many-instance-attributes
    """Implémentation :class:`daemon.orchestrator.Model` via l'API Anthropic.

    Le client réel est injectable (``client=``) pour les tests : aucun appel réseau
    n'est fait à l'import ni en test. En production, il est construit paresseusement
    à partir de la clé du trousseau.

    ``effort`` règle la réflexion du modèle (cf. :data:`EFFORT_LEVELS`) ; par défaut,
    celui conseillé pour ce modèle (``medium`` sur Claude Sonnet 5.6), sinon celui de
    l'API. ``max_tokens`` suit l'effort par défaut (cf.
    :func:`models.cloud_models.output_limit`).
    Un effort inconnu lève une ``ValueError`` dès la construction. Jamais de
    ``temperature``, ``top_p`` ni ``top_k`` : refusés par ces modèles (erreur 400).
    """

    name = "claude"

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        api_key: str | None = None,
        model: str = DEFAULT_CLOUD_MODEL,
        max_tokens: int | None = None,
        client: Any | None = None,
        screen_control: bool = True,
        effort: str | None = None,
    ) -> None:
        if effort is not None and effort not in EFFORT_LEVELS:
            raise ValueError(f"effort inconnu : {effort!r}")
        self._model = model
        self._effort = effort if effort is not None else recommended_effort(model)
        self._max_tokens = (
            max_tokens if max_tokens is not None else output_limit(model, self._effort)
        )
        self._client = client if client is not None else _make_anthropic_client(api_key)
        # Par langue : prompt de base partagé (+ section écran) + note « cloud »
        # honnête + contexte machine réel, et outils traduits. Les captures d'écran
        # partent avec les résultats d'outils.
        self._system_prompts = {
            language: system_prompt(
                language,
                screen_control=screen_control,
                backend_note=_CLOUD_NOTES[language],
            )
            for language in SUPPORTED_LANGUAGES
        }
        self._tools_by_language = {
            language: _to_anthropic_tools(
                tools_schema(language, screen_control=screen_control)
            )
            for language in SUPPORTED_LANGUAGES
        }

    @property
    def _tools(self) -> list[dict[str, Any]]:
        """Outils envoyés à Claude dans la langue courante."""
        return self._tools_by_language[current_language()]

    def _request(self, messages: list[dict]) -> dict[str, Any]:
        """Paramètres de l'appel (jamais de paramètre d'échantillonnage).

        Le préfixe (outils puis prompt système, dans l'ordre où l'API les lit) est le
        même, octet pour octet, pour toutes les requêtes d'une langue : il est relu
        depuis le cache. Deux points de cache : la fin du prompt système (préfixe
        commun à toutes les conversations) et la fin de la conversation (cache
        automatique, avancé à chaque tour).
        """
        request: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": [
                {
                    "type": "text",
                    "text": self._system_prompts[current_language()],
                    "cache_control": dict(CACHE_CONTROL),
                }
            ],
            "tools": self._tools,
            "messages": _to_anthropic(with_language_reminders(messages)),
            "cache_control": dict(CACHE_CONTROL),
            # Réflexion adaptative (le défaut de l'API) ; un bloc invalidé par une
            # modification de l'historique est écarté au lieu de faire échouer.
            "thinking": {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            },
            "betas": [THINKING_BINDING_BETA],
        }
        if self._effort is not None:
            request["output_config"] = {"effort": self._effort}
        return request

    def respond(
        self, messages: list[dict], on_token: TokenCallback | None = None
    ) -> Plan:
        """Soumet l'historique à Claude en streaming et le convertit en :class:`Plan`.

        Le texte est diffusé fragment par fragment via ``on_token`` ; les blocs
        ``tool_use`` du message final deviennent des :class:`ToolCall` que
        l'orchestrator route vers le ``policy_engine`` puis les outils réels, et le
        contenu brut (``Plan.raw_content``) repart tel quel au tour suivant. Une
        réponse coupée ou refusée ne donne aucun appel d'outil (``Plan.interrupted``).
        Prompt et outils sont ceux de la langue de la requête.
        """
        request = self._request(messages)
        started = time.monotonic()
        first_word: float | None = None
        narration_parts: list[str] = []
        with self._client.beta.messages.stream(**request) as stream:
            for fragment in stream.text_stream:
                if first_word is None:
                    first_word = time.monotonic() - started
                narration_parts.append(fragment)
                if on_token is not None:
                    on_token(fragment)
            final = stream.get_final_message()
        _log_response(
            final,
            self._model,
            first_word,
            time.monotonic() - started,
            captures=_count_captures(request["messages"]),
            effort=self._effort,
        )

        narration = "".join(narration_parts).strip()
        stop = getattr(final, "stop_reason", None)
        if stop in _LENGTH_STOPS:
            return Plan(narration=narration, interrupted=tr(_CUT_NOTICE))
        if stop == "refusal":
            return Plan(narration=narration, interrupted=tr(_REFUSAL_NOTICE))
        content = list(getattr(final, "content", None) or [])
        tool_calls = [
            ToolCall(tool=block.name, args=dict(getattr(block, "input", {}) or {}))
            for block in content
            if getattr(block, "type", None) == "tool_use"
        ]
        return Plan(narration=narration, tool_calls=tool_calls, raw_content=content)


class CloudUnavailable(RuntimeError):
    """Levée quand le cloud est demandé mais qu'aucune clé API n'est configurée."""


class CloudRouter:
    """Sélecteur du backend cloud, **par requête** (cf. INTERFACES §5.3).

    Ne construit le :class:`ClaudeClient` que lorsqu'une clé existe, et le met en
    cache. Si la clé change (l'utilisateur la corrige via le popup), le client est
    reconstruit (comparaison par empreinte, pour ne pas dupliquer le secret en RAM).

    ``model`` et ``effort`` sont ceux de la configuration, pour une requête qui n'en
    porte pas. Changer de modèle ou d'effort garde la connexion à l'API.
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_CLOUD_MODEL,
        effort: str | None = None,
        client_factory: Any | None = None,
        screen_control: bool = True,
    ) -> None:
        self._model_name = model
        self._effort = effort
        if effort is not None and effort not in EFFORT_LEVELS:
            # Faute de frappe dans un fichier de réglages : le mode cloud reste utilisable.
            _cloud_log.warning(
                "cloud_effort inconnu (%r) : effort conseillé utilisé à la place",
                effort,
            )
            self._effort = None
        self._screen_control = screen_control
        # Fabrique injectable pour les tests : () -> Model. En production, None →
        # construction d'un ClaudeClient réel à partir de la clé du trousseau.
        self._client_factory = client_factory
        self._cloud: Model | None = None
        self._built_for: tuple[str, str, str | None] | None = None
        self._connection: Any | None = None  # client du SDK, propre à la clé
        self._fingerprint: str | None = None

    def is_available(self) -> bool:
        """``True`` si une clé API est configurée (donc le cloud est utilisable)."""
        return secrets.has_api_key()

    def _resolve(self, model: object, effort: object) -> tuple[str, str | None]:
        """Modèle et effort d'une requête, à partir de ce que le popup a envoyé.

        Une valeur absente ou invalide laisse la place à la configuration ; l'effort de
        la configuration ne vaut que pour son modèle.
        """
        name = str(model) if is_model_id(model) else self._model_name
        if effort in EFFORT_LEVELS:
            return name, str(effort)
        return name, self._effort if name == self._model_name else None

    def get_cloud_model(self, model: object = None, effort: object = None) -> Model:
        """Renvoie le :class:`Model` cloud, en le construisant/cachant au besoin.

        ``model`` et ``effort`` : le choix fait dans le popup, porté par la requête
        (cf. INTERFACES §5.5) ; ce sont des données reçues, vérifiées ici.
        Lève :class:`CloudUnavailable` si aucune clé n'est configurée — l'appelant
        (orchestrator) replie alors proprement sur le local.
        """
        key = secrets.get_api_key()
        if not key:
            raise CloudUnavailable("aucune clé API configurée (cf. models.secrets)")
        fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
        name, level = self._resolve(model, effort)
        if fingerprint != self._fingerprint:
            self._connection = None
            self._fingerprint = fingerprint
        wanted = (fingerprint, name, level)
        if self._cloud is None or wanted != self._built_for:
            if self._client_factory is not None:
                self._cloud = self._client_factory()
            else:
                if self._connection is None:
                    self._connection = _make_anthropic_client(key)
                self._cloud = ClaudeClient(
                    client=self._connection,
                    model=name,
                    effort=level,
                    screen_control=self._screen_control,
                )
            self._built_for = wanted
        return self._cloud
