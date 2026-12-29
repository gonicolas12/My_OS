"""Tests du backend cloud et du routeur, sans réseau ni clé réelle.

Le client ``anthropic`` est un faux (streaming simulé) et ``keyring`` est mocké via
``models.secrets``. On vérifie : la traduction de l'historique au format Anthropic
(appariement tool_use ↔ tool_result), l'assemblage du Plan, le routage par
disponibilité de clé, et surtout que **la clé ne fuit jamais** dans ce qui est
envoyé au modèle. Puis la réflexion de Claude : blocs renvoyés tels quels dans une
boucle d'outils, réponse coupée ou refusée sans outil, modèle et effort envoyés et
aucun paramètre d'échantillonnage (le vrai SDK est couvert par test_cloud_sdk.py).
Enfin le cache de prompt : points de cache envoyés, préfixe (outils et prompt système)
identique octet pour octet d'une requête à l'autre dans une langue.
"""

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name
from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core.config import ModelConfig
from core.i18n import use_language
from daemon.orchestrator import ToolCall
from models import cloud_router, secrets
from models.cloud_models import DEFAULT_MAX_TOKENS
from models.cloud_router import (
    CACHE_CONTROL,
    DEFAULT_CLOUD_MODEL,
    THINKING_BINDING_BETA,
    ClaudeClient,
    CloudRouter,
    CloudUnavailable,
    _to_anthropic,
    _to_anthropic_tools,
)
from models.local_llm import ALL_TOOLS_SCHEMA

# ---------- faux client anthropic (context manager de streaming) ----------


class _FakeStream:
    """Imite ``client.beta.messages.stream(...)`` : itérable de texte + message final."""

    def __init__(self, text_parts: list[str], final_message: object) -> None:
        self.text_stream = list(text_parts)
        self._final = final_message

    # typing.Self n'existe qu'en 3.11 ; le projet vise 3.10+.
    def __enter__(self) -> _FakeStream:  # noqa: PYI034
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def get_final_message(self) -> object:
        return self._final


class _FakeMessages:
    """Un flux par appel, dans l'ordre (le dernier resservi ensuite)."""

    def __init__(self, *streams: _FakeStream) -> None:
        self._streams = list(streams)
        self.calls: list[dict] = []

    @property
    def last_kwargs(self) -> dict | None:
        return self.calls[-1] if self.calls else None

    def stream(self, **kwargs: object) -> _FakeStream:
        self.calls.append(kwargs)
        return self._streams.pop(0) if len(self._streams) > 1 else self._streams[0]


class _FakeAnthropic:
    def __init__(self, *streams: _FakeStream) -> None:
        self.messages = _FakeMessages(*streams)
        self.beta = SimpleNamespace(messages=self.messages)


def _final(blocks: list[object], stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_use_block(name: str, args: dict, block_id: str = "srv-id") -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, input=args, id=block_id)


def _thinking_block(signature: str) -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking="", signature=signature)


def _system_text(kwargs: dict) -> str:
    """Texte du prompt système envoyé (un seul bloc, qui porte le point de cache)."""
    [block] = kwargs["system"]
    return block["text"]


# ---------- ClaudeClient.respond ----------


def test_respond_assemble_narration_et_tool_calls() -> None:
    final = _final(
        [_text_block("Je lis."), _tool_use_block("read_file", {"path": "/tmp/x"})]
    )
    anthropic = _FakeAnthropic(_FakeStream(["Je ", "lis."], final))
    received: list[str] = []

    plan = ClaudeClient(client=anthropic).respond(
        [{"role": "user", "content": "lis /tmp/x"}], received.append
    )

    assert received == ["Je ", "lis."]  # streaming fragment par fragment
    assert plan.narration == "Je lis."
    assert len(plan.tool_calls) == 1
    assert plan.tool_calls[0].tool == "read_file"
    assert plan.tool_calls[0].args == {"path": "/tmp/x"}


def test_respond_envoie_systeme_outils_et_messages_traduits() -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic, model="claude-sonnet-5-6").respond(
        [{"role": "user", "content": "salut"}]
    )

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    assert kwargs["model"] == "claude-sonnet-5-6"
    assert kwargs["messages"] == [{"role": "user", "content": "salut"}]
    names = {tool["name"] for tool in kwargs["tools"]}
    assert "read_file" in names and "install_package" in names
    system = _system_text(kwargs)
    assert "CLOUD" in system  # note de backend honnête
    assert os.path.expanduser("~") in system  # contexte machine partagé


def test_la_cle_n_apparait_jamais_dans_ce_qui_part_au_modele() -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic, api_key="sk-ant-supersecret").respond(
        [{"role": "user", "content": "coucou"}]
    )

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    assert "sk-ant-supersecret" not in str(kwargs["system"])
    assert "sk-ant-supersecret" not in str(kwargs["messages"])
    assert "sk-ant-supersecret" not in str(kwargs["tools"])


# ---------- réflexion de Claude ----------


def test_blocs_de_reflexion_renvoyes_tels_quels_dans_la_boucle_d_outils() -> None:
    thinking = _thinking_block("sig-1")
    first = [
        thinking,
        _text_block("Je lis."),
        _tool_use_block("read_file", {"path": "/tmp/x"}, "toolu_srv1"),
    ]
    anthropic = _FakeAnthropic(
        _FakeStream(["Je lis."], _final(first, "tool_use")),
        _FakeStream(["C'est fait."], _final([_text_block("C'est fait.")])),
    )
    client = ClaudeClient(client=anthropic)
    history: list[dict] = [{"role": "user", "content": "lis /tmp/x", "language": "fr"}]
    plan = client.respond(history)
    assert plan.raw_content == first

    history += [
        {
            "role": "assistant",
            "content": plan.narration,
            "tool_calls": plan.tool_calls,
            "raw_content": plan.raw_content,
        },
        {"role": "tool", "tool": "read_file", "content": "contenu"},
    ]
    client.respond(history)

    sent = anthropic.messages.calls[1]["messages"]
    assert sent[1] == {"role": "assistant", "content": first}  # tour renvoyé tel quel
    assert sent[1]["content"][0] is thinking  # bloc signé, rien de reconstruit
    assert sent[2]["content"][0]["tool_use_id"] == "toolu_srv1"  # vrai identifiant


def test_reflexion_des_requetes_precedentes_non_renvoyee() -> None:
    earlier = [_thinking_block("sig-0"), _text_block("Bonjour !")]
    out = _to_anthropic(
        [
            {"role": "user", "content": "salut"},
            {
                "role": "assistant",
                "content": "Bonjour !",
                "tool_calls": [],
                "raw_content": earlier,
            },
            {"role": "user", "content": "et ensuite ?"},
        ]
    )
    # Retirée du début de l'historique (permis), la réflexion d'une requête passée
    # ne peut plus être invalidée par l'élagage ou un changement de langue.
    assert out[1] == {"role": "assistant", "content": [earlier[1]]}


def test_contenu_brut_qui_ne_correspond_plus_aux_appels_ignore() -> None:
    raw = [_tool_use_block("read_file", {}, "toolu_srv1")]
    out = _to_anthropic(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [ToolCall("list_dir", {})],
                "raw_content": raw,
            },
            {"role": "tool", "tool": "list_dir", "content": "r"},
        ]
    )
    [block] = out[1]["content"]
    assert block["name"] == "list_dir" and block["id"] != "toolu_srv1"
    assert out[2]["content"][0]["tool_use_id"] == block["id"]


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_reponse_coupee_n_execute_aucun_outil(stop: str) -> None:
    final = _final(
        [_thinking_block("sig"), _tool_use_block("write_file", {"path": "/tm"})], stop
    )
    plan = ClaudeClient(client=_FakeAnthropic(_FakeStream([], final))).respond(
        [{"role": "user", "content": "écris /tmp/x"}]
    )
    assert plan.tool_calls == []  # appel tronqué : jamais exécuté
    assert plan.raw_content is None
    assert plan.interrupted.startswith("⚠ Réponse coupée")


def test_reponse_coupee_signalee_dans_la_langue_de_la_requete() -> None:
    final = _final([_text_block("Hal")], "max_tokens")
    with use_language("en"):
        plan = ClaudeClient(client=_FakeAnthropic(_FakeStream(["Hal"], final))).respond(
            [{"role": "user", "content": "write a long story"}]
        )
    assert plan.narration == "Hal"
    assert plan.interrupted.startswith("⚠ Answer cut off")


def test_refus_signale_sans_outil() -> None:
    final = SimpleNamespace(
        content=[_text_block("Je "), _tool_use_block("run_command", {})],
        stop_reason="refusal",
        stop_details=SimpleNamespace(category="cyber"),
    )
    plan = ClaudeClient(client=_FakeAnthropic(_FakeStream(["Je "], final))).respond(
        [{"role": "user", "content": "..."}]
    )
    assert plan.tool_calls == []
    assert "refusé" in plan.interrupted


def test_reflexion_adaptative_par_defaut_sans_echantillonnage() -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic).respond([{"role": "user", "content": "salut"}])

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    assert kwargs["max_tokens"] == DEFAULT_MAX_TOKENS == 16000
    assert kwargs["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert kwargs["betas"] == [THINKING_BINDING_BETA]
    assert kwargs["model"] == DEFAULT_CLOUD_MODEL == "claude-sonnet-5-6"
    assert kwargs["output_config"] == {"effort": "medium"}  # envoyé explicitement
    assert not {"temperature", "top_p", "top_k", "extra_body"} & kwargs.keys()


def test_sonnet_5_5_choisi_en_config_garde_l_effort_de_l_api() -> None:
    # Un config.local.yaml qui nomme l'ancien modèle continue de marcher comme avant.
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic, model="claude-sonnet-5-5").respond(
        [{"role": "user", "content": "salut"}]
    )

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert "output_config" not in kwargs
    assert kwargs["thinking"]["type"] == "adaptive"


def test_modele_cloud_par_defaut_identique_dans_les_trois_fichiers() -> None:
    config_yaml = Path(__file__).resolve().parents[2] / "config.yaml"
    shipped = yaml.safe_load(config_yaml.read_text(encoding="utf-8"))
    assert shipped["model"]["cloud_model"] == DEFAULT_CLOUD_MODEL
    assert ModelConfig().cloud_model == DEFAULT_CLOUD_MODEL


def test_effort_inconnu_rejete_d_emblee() -> None:
    with pytest.raises(ValueError, match="extreme"):
        ClaudeClient(
            client=_FakeAnthropic(_FakeStream([], _final([]))), effort="extreme"
        )


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-sonnet-5-6"])
@pytest.mark.parametrize("effort", ["medium", "high"])
def test_effort_explicite_pour_chaque_modele(model: str, effort: str) -> None:
    # Le défaut de l'API change d'un modèle à l'autre (high sur 5.5, medium sur 5.6) :
    # un effort choisi doit partir tel quel, avec la même réflexion adaptative.
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic, model=model, effort=effort).respond(
        [{"role": "user", "content": "salut"}]
    )

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    assert kwargs["model"] == model
    assert kwargs["output_config"] == {"effort": effort}
    assert kwargs["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert kwargs["betas"] == [THINKING_BINDING_BETA]


def test_reponse_journalisee_sans_contenu(caplog: pytest.LogCaptureFixture) -> None:
    final = SimpleNamespace(
        content=[_text_block("secret du fichier")],
        stop_reason="end_turn",
        usage=SimpleNamespace(
            input_tokens=1200,
            output_tokens=80,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=0,
        ),
        input_transformations=[
            SimpleNamespace(type="thinking_dropped", reason="prefix_binding_mismatch")
        ],
    )
    anthropic = _FakeAnthropic(_FakeStream(["secret du fichier"], final))
    with caplog.at_level(logging.INFO, logger="myosd.cloud"):
        ClaudeClient(client=anthropic).respond([{"role": "user", "content": "lis"}])

    [text] = [r.getMessage() for r in caplog.records if r.name == "myosd.cloud"]
    assert "entrée 1200" in text and "sortie 80" in text
    assert "blocs de réflexion écartés 1" in text
    assert "captures d'écran envoyées 0" in text
    assert "secret" not in text


def test_captures_envoyees_journalisees(caplog: pytest.LogCaptureFixture) -> None:
    # Contrôle de l'écran en mode cloud : la capture de chaque étape repart à chaque
    # appel (cf. Orchestrator._append_tool_result) ; le journal dit combien.
    history: list[dict] = [{"role": "user", "content": "écris dans Mousepad"}]
    for step in (1, 2):
        history += [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [ToolCall(tool="observe_screen", args={})],
            },
            {
                "role": "tool",
                "tool": "observe_screen",
                "content": f"[1] champ {step}",
                "image": f"capture-{step}".encode(),
            },
        ]
    anthropic = _FakeAnthropic(_FakeStream(["Fait."], _final([_text_block("Fait.")])))
    with caplog.at_level(logging.INFO, logger="myosd.cloud"):
        ClaudeClient(client=anthropic).respond(history)

    [text] = [r.getMessage() for r in caplog.records if r.name == "myosd.cloud"]
    assert "captures d'écran envoyées 2" in text
    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    # Dans l'ordre des étapes, chacune avec le texte du résultat de son étape.
    results = [
        (
            block["content"][0]["text"],
            base64.b64decode(block["content"][1]["source"]["data"]),
        )
        for message in kwargs["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert results == [("[1] champ 1", b"capture-1"), ("[1] champ 2", b"capture-2")]


# ---------- cache de prompt ----------


def _prefix(kwargs: dict) -> str:
    """Préfixe mis en cache, tel que sérialisé : outils puis prompt système."""
    return json.dumps([kwargs["tools"], kwargs["system"]], ensure_ascii=False)


def test_requete_porte_le_cache_de_prompt() -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    ClaudeClient(client=anthropic).respond([{"role": "user", "content": "salut"}])

    kwargs = anthropic.messages.last_kwargs
    assert kwargs is not None
    # Point mobile (cache automatique) : fin de la conversation.
    assert kwargs["cache_control"] == CACHE_CONTROL == {"type": "ephemeral"}
    # Point fixe : fin du prompt système (outils + système, rendus dans cet ordre),
    # relu par toute requête de la langue, conversation neuve comprise.
    [block] = kwargs["system"]
    assert block["type"] == "text" and block["cache_control"] == {"type": "ephemeral"}
    # Deux points sur les quatre permis : aucun sur les outils ni dans les messages.
    assert "cache_control" not in json.dumps(kwargs["tools"])
    assert "cache_control" not in json.dumps(kwargs["messages"])
    assert not {"temperature", "top_p", "top_k"} & kwargs.keys()


@pytest.mark.parametrize("language", ["fr", "en"])
def test_prefixe_identique_octet_pour_octet_dans_une_langue(language: str) -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    first = ClaudeClient(client=anthropic)
    # Conversation neuve, puis conversation plus longue avec un appel d'outil et une
    # autre demande, puis un autre client (reconstruit si la clé change) : même préfixe.
    longer = [
        {"role": "user", "content": "liste /tmp", "language": language},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [ToolCall("list_dir", {"path": "/tmp"})],
        },
        {"role": "tool", "tool": "list_dir", "content": "a.txt"},
        {"role": "assistant", "content": "Un fichier.", "tool_calls": []},
        {"role": "user", "content": "et /var ?", "language": language},
    ]
    with use_language(language):
        first.respond([{"role": "user", "content": "salut", "language": language}])
        first.respond(longer)
        ClaudeClient(client=anthropic).respond(longer)
    prefixes = {_prefix(kwargs) for kwargs in anthropic.messages.calls}
    assert len(prefixes) == 1
    assert len(anthropic.messages.calls) == 3


def test_un_prefixe_par_langue() -> None:
    anthropic = _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))
    client = ClaudeClient(client=anthropic)
    for language in ("fr", "en"):
        with use_language(language):
            client.respond([{"role": "user", "content": "x", "language": language}])
    french, english = anthropic.messages.calls
    # Deux entrées de cache, une par langue ; une conversation qui change de langue
    # n'altère que ses messages (rappels de langue), jamais ce préfixe.
    assert _prefix(french) != _prefix(english)
    assert "mode CLOUD" in _system_text(french)
    assert "CLOUD mode" in _system_text(english)


# ---------- traduction des outils et de l'historique ----------


def test_to_anthropic_tools_format() -> None:
    tools = _to_anthropic_tools(ALL_TOOLS_SCHEMA)
    sample = next(tool for tool in tools if tool["name"] == "read_file")
    assert sample["description"]
    assert sample["input_schema"]["type"] == "object"
    # Plus de wrapper « function » : format Anthropic (name/description/input_schema).
    assert all("function" not in tool for tool in tools)


def test_to_anthropic_apparie_tool_use_et_tool_result() -> None:
    out = _to_anthropic(
        [
            {"role": "user", "content": "liste /tmp"},
            {
                "role": "assistant",
                "content": "je liste",
                "tool_calls": [ToolCall("list_dir", {"path": "/tmp"})],
            },
            {"role": "tool", "tool": "list_dir", "content": "a.txt b.txt"},
        ]
    )

    assert out[0] == {"role": "user", "content": "liste /tmp"}
    assert out[1]["role"] == "assistant"
    text_block, tool_use = out[1]["content"]
    assert text_block == {"type": "text", "text": "je liste"}
    assert tool_use["type"] == "tool_use"
    assert tool_use["name"] == "list_dir"
    assert tool_use["input"] == {"path": "/tmp"}
    assert out[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": tool_use["id"],  # même id que le tool_use
                "content": "a.txt b.txt",
            }
        ],
    }


def test_to_anthropic_assistant_sans_texte_n_emet_que_le_tool_use() -> None:
    out = _to_anthropic(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [ToolCall("list_dir", {})],
            },
            {"role": "tool", "tool": "list_dir", "content": "r"},
        ]
    )
    blocks = out[1]["content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "tool_use"


def test_to_anthropic_apparie_plusieurs_outils_dans_l_ordre() -> None:
    out = _to_anthropic(
        [
            {"role": "user", "content": "deux"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [ToolCall("a", {}), ToolCall("b", {})],
            },
            {"role": "tool", "tool": "a", "content": "ra"},
            {"role": "tool", "tool": "b", "content": "rb"},
        ]
    )
    ids = [block["id"] for block in out[1]["content"]]
    assert len(ids) == 2 and ids[0] != ids[1]  # ids uniques
    assert out[2]["content"][0]["tool_use_id"] == ids[0]
    assert out[2]["content"][0]["content"] == "ra"
    assert out[3]["content"][0]["tool_use_id"] == ids[1]
    assert out[3]["content"][0]["content"] == "rb"


# ---------- CloudRouter : disponibilité et cache ----------


def test_router_indisponible_sans_cle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secrets, "has_api_key", lambda: False)
    monkeypatch.setattr(secrets, "get_api_key", lambda: None)

    router = CloudRouter()
    assert router.is_available() is False
    with pytest.raises(CloudUnavailable):
        router.get_cloud_model()


def test_router_construit_via_la_fabrique_et_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secrets, "has_api_key", lambda: True)
    monkeypatch.setattr(secrets, "get_api_key", lambda: "sk-test")
    built: list[object] = []
    sentinel = object()

    def factory() -> object:
        built.append(sentinel)
        return sentinel

    router = CloudRouter(client_factory=factory)
    assert router.is_available() is True
    assert router.get_cloud_model() is sentinel
    assert router.get_cloud_model() is sentinel  # caché
    assert len(built) == 1  # construit une seule fois


def test_router_reconstruit_si_la_cle_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secrets, "has_api_key", lambda: True)
    current = {"key": "sk-1"}
    monkeypatch.setattr(secrets, "get_api_key", lambda: current["key"])

    built: list[object] = []

    def factory() -> object:
        obj = object()
        built.append(obj)
        return obj

    router = CloudRouter(client_factory=factory)
    first = router.get_cloud_model()
    current["key"] = "sk-2"  # l'utilisateur corrige sa clé
    second = router.get_cloud_model()

    assert first is not second
    assert len(built) == 2  # reconstruit car l'empreinte de clé a changé


# ---------- CloudRouter : modèle et effort choisis dans le popup ----------


@pytest.fixture
def connexions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Clé présente et SDK simulé ; rend les clés des connexions ouvertes."""
    monkeypatch.setattr(secrets, "has_api_key", lambda: True)
    monkeypatch.setattr(secrets, "get_api_key", lambda: "sk-test")
    opened: list[str] = []

    def connect(key: str) -> object:
        opened.append(key)
        return _FakeAnthropic(_FakeStream([], _final([_text_block("ok")])))

    monkeypatch.setattr(cloud_router, "_make_anthropic_client", connect)
    return opened


def _sent(model: ClaudeClient) -> tuple[str, str | None, int]:
    kwargs = model._request([{"role": "user", "content": "salut"}])
    effort = kwargs.get("output_config", {}).get("effort")
    return kwargs["model"], effort, kwargs["max_tokens"]


def test_router_suit_le_choix_de_chaque_requete(connexions: list[str]) -> None:
    router = CloudRouter()
    assert _sent(router.get_cloud_model()) == ("claude-sonnet-5-6", "medium", 16000)
    opus = router.get_cloud_model("claude-opus-5-6", "xhigh")
    assert _sent(opus) == ("claude-opus-5-6", "xhigh", 64000)
    assert router.get_cloud_model("claude-opus-5-6", "xhigh") is opus  # caché
    assert _sent(router.get_cloud_model("claude-fable-5-2"))[1] == "high"  # conseillé
    # Changer de modèle garde la connexion à l'API.
    assert connexions == ["sk-test"]


def test_router_valeurs_invalides_remplacees_par_la_configuration(
    connexions: list[str],
) -> None:
    router = CloudRouter(model="claude-opus-5-6", effort="low")
    for model, effort in ((None, None), ("gpt-5", "extreme"), (12, ["high"])):
        assert _sent(router.get_cloud_model(model, effort))[:2] == (
            "claude-opus-5-6",
            "low",
        )
    # L'effort de la configuration ne vaut que pour son modèle.
    assert _sent(router.get_cloud_model("claude-sonnet-5-6"))[1] == "medium"


def test_router_effort_inconnu_en_configuration_signale(
    connexions: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="myosd.cloud"):
        router = CloudRouter(effort="extreme")
    assert "extreme" in caplog.text
    assert _sent(router.get_cloud_model())[1] == "medium"
