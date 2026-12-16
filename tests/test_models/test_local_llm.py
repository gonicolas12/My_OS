"""Tests du client Ollama avec un client mocké (pas de daemon Ollama requis)."""

# pylint: disable=missing-function-docstring,use-implicit-booleaness-not-comparison
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from core.config import ModelConfig
from daemon.orchestrator import ModelUnavailable, Orchestrator, ToolCall
from models import model_pull
from models.local_llm import (
    ALL_TOOLS_SCHEMA,
    DEFAULT_HOST,
    DEFAULT_NUM_CTX,
    FILE_TOOLS_SCHEMA,
    IncompleteResponse,
    OllamaClient,
    OllamaUnreachable,
    _is_local_address,
    _ollama_host,
)
from models.model_pull import ModelNotInstalled
from permissions.audit_log import AuditLog
from permissions.session_grants import SessionGrants


def _history(user_message: str) -> list[dict]:
    return [{"role": "user", "content": user_message}]


def _chunk(
    *,
    content: str = "",
    tool_calls: list[tuple[str, dict]] | None = None,
) -> SimpleNamespace:
    """Construit un fragment de stream compatible avec ollama.ChatResponse."""
    calls = [
        SimpleNamespace(function=SimpleNamespace(name=name, arguments=args))
        for name, args in (tool_calls or [])
    ]
    return SimpleNamespace(
        message=SimpleNamespace(content=content, tool_calls=calls or None)
    )


def _done() -> SimpleNamespace:
    """Dernier fragment d'un flux complet (``done``), comme Ollama l'envoie."""
    return SimpleNamespace(
        message=SimpleNamespace(content="", tool_calls=None), done=True
    )


class _FakeClient:
    """Client Ollama factice : ``chat`` renvoie une suite de fragments (stream),
    terminée par le fragment ``done``."""

    def __init__(self, chunks: list[SimpleNamespace]) -> None:
        self._chunks = chunks
        self.last_kwargs: dict[str, Any] | None = None

    def chat(self, **kwargs: Any) -> list[SimpleNamespace]:
        self.last_kwargs = kwargs
        return [*self._chunks, _done()]


def test_adresse_par_defaut_127_0_0_1(monkeypatch) -> None:
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    assert _ollama_host(None) == DEFAULT_HOST == "http://127.0.0.1:11434"
    assert _ollama_host("  ") == DEFAULT_HOST


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("http://localhost:11434", "http://127.0.0.1:11434"),
        ("http://LocalHost:11434/", "http://127.0.0.1:11434/"),
        ("localhost", "127.0.0.1"),
        ("localhost:11500", "127.0.0.1:11500"),
        (
            "https://moi:secret@localhost:8443/ollama",
            "https://moi:secret@127.0.0.1:8443/ollama",
        ),
    ],
)
def test_localhost_devient_127_0_0_1(configured: str, expected: str) -> None:
    # « localhost » se résout d'abord en ::1, où Ollama n'écoute pas.
    assert _ollama_host(configured) == expected


@pytest.mark.parametrize(
    "configured",
    [
        "http://192.168.1.20:11434",  # Ollama sur une autre machine
        "http://localhost.lan:11434",  # autre nom qui commence par localhost
        "http://monlocalhost:11434",
        "http://[::1]:11434",  # IPv6 demandé explicitement
        "http://127.0.0.1:8080",
    ],
)
def test_autres_adresses_inchangees(configured: str) -> None:
    assert _ollama_host(configured) == configured


def test_ollama_host_de_l_environnement_sans_adresse_en_config(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "localhost:11500")
    assert _ollama_host(None) == "127.0.0.1:11500"


def test_adresse_de_la_config_prioritaire_sur_ollama_host(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://10.0.0.5:11434")
    assert _ollama_host("http://localhost:11434") == "http://127.0.0.1:11434"


def test_client_ollama_cree_sur_127_0_0_1(monkeypatch) -> None:
    # Câblage réel : sans adresse configurée, la lib ``ollama`` reçoit 127.0.0.1
    # explicitement (faux module : la lib n'est pas requise pour les tests).
    received: dict[str, Any] = {}

    class _Client:
        def __init__(self, host: str | None = None) -> None:
            received["host"] = host

    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(Client=_Client))
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    OllamaClient()
    assert received["host"] == "http://127.0.0.1:11434"


def _turn(n: int, result: str) -> list[dict]:
    """Un tour complet : demande, appel d'outil, résultat, réponse finale."""
    return [
        {"role": "user", "content": f"demande {n}"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [ToolCall("list_dir", {"path": f"/tmp/{n}"})],
        },
        {"role": "tool", "tool": "list_dir", "content": result},
        {"role": "assistant", "content": f"réponse {n}", "tool_calls": []},
    ]


def _sent(fake: _FakeClient) -> list[dict]:
    """Messages envoyés à Ollama lors du dernier appel, sans le prompt système."""
    assert fake.last_kwargs is not None
    return fake.last_kwargs["messages"][1:]


def test_fenetre_de_contexte_envoyee_a_chaque_requete() -> None:
    # Toujours la même : Ollama recharge le modèle quand elle change.
    fake = _FakeClient([_chunk(content="ok")])
    OllamaClient(client=fake).respond(_history("ping"))
    assert fake.last_kwargs["options"]["num_ctx"] == DEFAULT_NUM_CTX
    OllamaClient(client=fake, num_ctx=8192).respond(_history("ping"))
    assert fake.last_kwargs["options"]["num_ctx"] == 8192


def test_modele_garde_charge_une_heure_par_defaut() -> None:
    # Avec les 5 min d'Ollama, une requête après une pause relisait tout le prompt
    # système (près d'une minute sans GPU).
    fake = _FakeClient([_chunk(content="ok")])
    OllamaClient(client=fake).respond(_history("ping"))
    assert fake.last_kwargs["keep_alive"] == "1h"
    OllamaClient(client=fake, keep_alive=-1).respond(_history("ping"))
    assert fake.last_kwargs["keep_alive"] == -1


@pytest.mark.parametrize("num_ctx", [4096, 16384])
def test_prompt_lu_par_lots_de_256_tokens(num_ctx: int) -> None:
    # Ollama passe à des lots de 1 024 dès 8 192 tokens de fenêtre ; llama.cpp
    # reprenant un prompt un lot avant la fin du précédent, une nouvelle
    # conversation relirait alors ~1 000 tokens du prompt système au lieu de ~250.
    fake = _FakeClient([_chunk(content="ok")])
    OllamaClient(client=fake, num_ctx=num_ctx).respond(_history("ping"))
    assert fake.last_kwargs["options"]["num_batch"] == 256


def test_daemon_transmet_la_fenetre_de_la_config(monkeypatch) -> None:
    from daemon.myosd import _build_model

    received: dict[str, Any] = {}

    class _Client:
        def __init__(self, host: str | None = None) -> None:
            self.host = host

        def chat(self, **kwargs: Any) -> list[SimpleNamespace]:
            received.update(kwargs)
            return [_chunk(content="ok"), _done()]

    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(Client=_Client))
    model = _build_model(ModelConfig(backend="ollama", num_ctx=8192, keep_alive="30m"))
    model.respond(_history("ping"))
    assert received["options"]["num_ctx"] == 8192
    assert received["keep_alive"] == "30m"


def test_historique_court_envoye_en_entier() -> None:
    history = _turn(1, "a.txt b.txt") + _turn(2, "c.txt")
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(history)
    assert [m["content"] for m in _sent(fake)] == [m["content"] for m in history]


def test_resultat_d_outil_trop_long_tronque_et_signale() -> None:
    # Un fichier lu en entier occuperait toute la fenêtre : début gardé, coupure
    # signalée au modèle. L'historique du daemon, lui, reste intact.
    content = "x" * 100_000
    history = [
        {"role": "user", "content": "lis /tmp/f"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [ToolCall("read_file", {"path": "/tmp/f"})],
        },
        {"role": "tool", "tool": "read_file", "content": content},
    ]
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(history)
    sent = _sent(fake)[-1]["content"]
    assert sent.startswith("x" * 10_000)
    assert len(sent) < 20_000
    assert "tronqué" in sent
    assert history[-1]["content"] == content


@pytest.mark.parametrize("num_ctx", [4096, 8192, 16384])
def test_prompt_envoye_tient_dans_la_fenetre(num_ctx: int) -> None:
    # Avant : au-delà de la fenêtre, Ollama coupait le DÉBUT du prompt (règles et
    # outils compris) et la réponse s'arrêtait net, fenêtre pleine.
    history = [m for n in range(30) for m in _turn(n, "fichier.txt\n" * 400)]
    history.append({"role": "user", "content": "et maintenant ?"})
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake, num_ctx=num_ctx).respond(history)

    messages = fake.last_kwargs["messages"]
    tools = json.dumps(fake.last_kwargs["tools"], ensure_ascii=False)
    chars = len(tools) + sum(len(m["content"]) for m in messages)
    assert chars / 3 < num_ctx  # ~3,5 caractères par token mesurés : marge comprise
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"  # tours entiers : aucun résultat orphelin
    assert messages[-1] == {"role": "user", "content": "et maintenant ?"}


def test_debut_de_l_envoi_stable_d_une_requete_a_l_autre() -> None:
    # Les tours les plus anciens partent d'un bloc (jusqu'à la moitié du budget) :
    # tant que la fenêtre ne redéborde pas, le début de l'envoi ne bouge plus et
    # Ollama reprend ce qu'il a déjà lu au lieu de tout relire.
    fake = _FakeClient([_chunk()])
    client = OllamaClient(client=fake, num_ctx=8192)
    history = [m for n in range(12) for m in _turn(n, "y" * 3000)]
    history.append({"role": "user", "content": "suite 1"})
    client.respond(history)
    first = _sent(fake)[0]
    assert first["role"] == "user" and first["content"] != "demande 0"

    history += [
        {"role": "assistant", "content": "ok", "tool_calls": []},
        {"role": "user", "content": "suite 2"},
    ]
    client.respond(history)
    assert _sent(fake)[0] == first

    # Nouveau débordement : le début avance de nouveau, d'un bloc.
    history += [m for n in range(12, 20) for m in _turn(n, "y" * 3000)]
    history.append({"role": "user", "content": "suite 3"})
    client.respond(history)
    assert _sent(fake)[0]["content"] not in (first["content"], "demande 0")


def test_conversation_videe_envoyee_depuis_le_debut() -> None:
    fake = _FakeClient([_chunk()])
    client = OllamaClient(client=fake, num_ctx=8192)
    long_history = [m for n in range(12) for m in _turn(n, "y" * 3000)]
    client.respond(long_history + [{"role": "user", "content": "suite"}])
    # Ctrl+L : le daemon repart d'un historique neuf.
    client.respond(_history("bonjour"))
    assert _sent(fake) == [{"role": "user", "content": "bonjour"}]


def test_requete_en_cours_trop_longue_anciens_resultats_retires() -> None:
    # Une seule requête qui lit trois gros fichiers : les plus anciens résultats
    # cèdent la place, le dernier reste lisible en entier.
    history: list[dict] = [{"role": "user", "content": "compare trois fichiers"}]
    for n in range(3):
        history += [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [ToolCall("read_file", {"path": f"/tmp/{n}"})],
            },
            {"role": "tool", "tool": "read_file", "content": str(n) * 6000},
        ]
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake, num_ctx=8192, screen_control=False).respond(history)

    results = [m["content"] for m in _sent(fake) if m["role"] == "tool"]
    assert len(results) == 3
    assert "retiré" in results[0]
    assert results[-1] == "2" * 6000
    assert _sent(fake)[0] == {"role": "user", "content": "compare trois fichiers"}


def test_plan_assemble_narration_et_tool_calls_depuis_les_fragments() -> None:
    fake = _FakeClient(
        [
            _chunk(content="Je vais "),
            _chunk(content="lire /tmp/x."),
            _chunk(tool_calls=[("read_file", {"path": "/tmp/x"})]),
        ]
    )
    client = OllamaClient(client=fake)

    plan = client.respond(_history("lis /tmp/x"))

    assert plan.narration == "Je vais lire /tmp/x."
    assert len(plan.tool_calls) == 1
    assert plan.tool_calls[0].tool == "read_file"
    assert plan.tool_calls[0].args == {"path": "/tmp/x"}


def test_plan_streame_chaque_fragment_via_on_token() -> None:
    fake = _FakeClient(
        [_chunk(content="Bon"), _chunk(content="soir"), _chunk(content=" !")]
    )
    received: list[str] = []
    OllamaClient(client=fake).respond(_history("salut"), received.append)
    assert received == ["Bon", "soir", " !"]


def test_plan_active_le_streaming() -> None:
    fake = _FakeClient([_chunk(content="ok")])
    OllamaClient(client=fake).respond(_history("ping"))
    assert fake.last_kwargs is not None
    assert fake.last_kwargs["stream"] is True


def test_think_desactive_par_defaut() -> None:
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(_history("ping"))
    assert fake.last_kwargs["think"] is False


def test_think_active_si_demande() -> None:
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake, think=True).respond(_history("ping"))
    assert fake.last_kwargs["think"] is True


def test_plan_passe_le_systeme_et_le_user_au_modele() -> None:
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(_history("salut"))

    assert fake.last_kwargs is not None
    messages = fake.last_kwargs["messages"]
    roles = [m["role"] for m in messages]
    assert roles == ["system", "user"]
    assert messages[1]["content"] == "salut"


def test_system_prompt_inclut_le_contexte_machine() -> None:
    # Le HOME réel est injecté pour éviter que le modèle invente un chemin
    # (ex. /home/user/... au lieu du vrai dossier personnel).
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(_history("salut"))
    system = fake.last_kwargs["messages"][0]["content"]
    assert os.path.expanduser("~") in system


def test_plan_envoie_le_schema_de_tous_les_outils() -> None:
    fake = _FakeClient([_chunk()])
    OllamaClient(client=fake).respond(_history("ping"))

    assert fake.last_kwargs is not None
    tools = fake.last_kwargs["tools"]
    names = {t["function"]["name"] for t in tools}
    assert names == {
        # fichiers (jalon 2)
        "read_file",
        "list_dir",
        "write_file",
        "create_file",
        "move_file",
        "delete_file",
        # processus (jalon 3)
        "list_processes",
        "kill_process",
        # paquets (jalon 3)
        "search_package",
        "install_package",
        "remove_package",
        "update_system",
        # réglages (jalon 3)
        "set_brightness",
        "set_volume",
        "set_mute",
        "set_wifi",
        # contrôle de l'ordinateur
        "observe_screen",
        "click",
        "type_text",
        "press_keys",
        "scroll",
        "open_app",
        "focus_window",
    }


def test_plan_sans_tool_calls_donne_un_plan_de_narration_seule() -> None:
    fake = _FakeClient([_chunk(content="Je n'ai pas besoin d'outil.")])
    plan = OllamaClient(client=fake).respond(_history("dis-moi bonjour"))
    assert plan.tool_calls == []
    assert plan.narration == "Je n'ai pas besoin d'outil."


def test_schema_couvre_tous_les_outils_du_jalon_2() -> None:
    # Le schéma envoyé au LLM doit être le même que la liste connue.
    names = {entry["function"]["name"] for entry in FILE_TOOLS_SCHEMA}
    assert names == {
        "read_file",
        "list_dir",
        "write_file",
        "create_file",
        "move_file",
        "delete_file",
    }
    for entry in FILE_TOOLS_SCHEMA:
        assert entry["type"] == "function"
        fn = entry["function"]
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert fn["parameters"]["required"]


def test_all_tools_schema_coherent_avec_registres_et_risk_levels() -> None:
    # Garde-fou contre la dérive de la triple déclaration connue
    # (outil Python ↔ schéma JSON ↔ table risk_levels).
    from daemon.myosd import _build_tools
    from permissions.risk_levels import TOOL_RISK_LEVELS

    schema_names = {entry["function"]["name"] for entry in ALL_TOOLS_SCHEMA}
    registry_names = set(_build_tools())

    assert schema_names == registry_names
    # Tout outil câblé a un niveau de risque statique déclaré.
    assert registry_names <= set(TOOL_RISK_LEVELS)
    # Chaque schéma est bien formé.
    for entry in ALL_TOOLS_SCHEMA:
        assert entry["type"] == "function"
        assert entry["function"]["description"]
        assert entry["function"]["parameters"]["type"] == "object"


def test_arguments_none_devient_dict_vide() -> None:
    # Certains modèles renvoient arguments=None ; on ne doit pas paniquer.
    fake = _FakeClient(
        [_chunk(tool_calls=[("read_file", None)])]  # type: ignore[list-item]
    )
    plan = OllamaClient(client=fake).respond(_history("?"))
    assert plan.tool_calls[0].args == {}


def test_historique_est_traduit_au_format_ollama() -> None:
    # L'historique générique (user/assistant/tool) est passé après le system,
    # avec les tool_calls reconstruits (cohérence du template de chat Qwen).
    fake = _FakeClient([_chunk(content="ok")])
    history = [
        {"role": "user", "content": "liste /tmp"},
        {
            "role": "assistant",
            "content": "je liste",
            "tool_calls": [ToolCall("list_dir", {"path": "/tmp"})],
        },
        {"role": "tool", "tool": "list_dir", "content": "a.txt b.txt"},
    ]
    OllamaClient(client=fake).respond(history)

    assert fake.last_kwargs is not None
    sent = fake.last_kwargs["messages"]
    assert sent[0]["role"] == "system"
    assert [m["role"] for m in sent[1:]] == ["user", "assistant", "tool"]
    # L'assistant porte ses tool_calls au format Ollama.
    assert sent[2]["tool_calls"] == [
        {"function": {"name": "list_dir", "arguments": {"path": "/tmp"}}}
    ]
    # Le résultat d'outil est transmis avec le nom de l'outil.
    assert sent[-1] == {
        "role": "tool",
        "content": "a.txt b.txt",
        "tool_name": "list_dir",
    }


# ---- modèle absent d'Ollama (pas encore téléchargé) ----------------------------------


class _ResponseError(Exception):
    """Comme ``ollama.ResponseError`` : le code HTTP dans ``status_code``."""

    def __init__(self, error: str, status_code: int) -> None:
        super().__init__(error)
        self.status_code = status_code


class _ModelMissingClient:
    """Ollama sans le modèle : HTTP 404 à l'appel, ou en lisant le flux (la lib
    ``ollama`` ne fait la requête qu'à la première lecture du flux)."""

    def __init__(self, *, lazy: bool = False) -> None:
        self._lazy = lazy

    def chat(self, **kwargs: Any) -> Any:
        error = _ResponseError(
            f'model "{kwargs["model"]}" not found, try pulling it first', 404
        )
        if not self._lazy:
            raise error

        def stream() -> Any:
            raise error
            yield  # pylint: disable=unreachable

        return stream()


@pytest.fixture
def no_firstrun(tmp_path, monkeypatch) -> None:
    """Aucun état de téléchargement du 1er démarrage (installation hors ISO)."""
    monkeypatch.setattr(model_pull, "FIRSTRUN_DIR", tmp_path)


@pytest.mark.parametrize("lazy", [False, True])
def test_modele_absent_message_avec_la_commande(no_firstrun, lazy: bool) -> None:
    client = OllamaClient(client=_ModelMissingClient(lazy=lazy))
    with pytest.raises(ModelNotInstalled) as raised:
        client.respond(_history("Baisse le volume"))
    message = str(raised.value)
    assert message.startswith("le modèle local qwen3.5:4b n'est pas installé")
    assert message.endswith("\nollama pull qwen3.5:4b")


def test_modele_absent_celui_de_la_config(no_firstrun) -> None:
    client = OllamaClient(model="qwen3.5:9b", client=_ModelMissingClient())
    with pytest.raises(ModelNotInstalled, match="ollama pull qwen3.5:9b"):
        client.respond(_history("ping"))


def test_autres_erreurs_d_ollama_inchangees(no_firstrun, monkeypatch) -> None:
    class _Down:
        def chat(self, **_kwargs: Any) -> Any:
            raise ConnectionError("Failed to connect to Ollama")

    class _Busy:
        def chat(self, **_kwargs: Any) -> Any:
            raise _ResponseError("server busy", 503)

    # Ollama injoignable (la lib ``ollama`` lève ConnectionError avant tout flux) :
    # message traduit qui dit quoi faire, cf. test_ollama_arrete_avant_la_demande_*.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    with pytest.raises(OllamaUnreachable, match="systemctl start ollama"):
        OllamaClient(client=_Down()).respond(_history("ping"))
    with pytest.raises(_ResponseError):
        OllamaClient(client=_Busy()).respond(_history("ping"))


def test_modele_absent_jusqu_au_popup_en_anglais(no_firstrun, tmp_path) -> None:
    # Toute la chaîne : client local → orchestrator → message ``error`` du popup,
    # dans la langue de la requête et sans « échec du modèle : » devant.
    audit = AuditLog(tmp_path / "audit.db")
    orch = Orchestrator(
        model=OllamaClient(client=_ModelMissingClient(lazy=True)),
        tools={},
        grants=SessionGrants(),
        audit=audit,
        confirmation_provider=None,  # type: ignore[arg-type]
    )
    replies: list[dict] = []
    orch.handle(
        {"id": "m1", "content": "Turn the volume down", "language": "en"},
        replies.append,
    )
    audit.close()
    assert [r["type"] for r in replies] == ["error"]
    assert replies[0]["message"] == (
        "the local model qwen3.5:4b is not installed. To install it (network "
        "required), run in a terminal:\nollama pull qwen3.5:4b"
    )


# ---- flux d'Ollama terminé sans ``done`` (réponse incomplète) -----------------------

_INCOMPLETE_MARK = "\n\n[réponse interrompue, nouvelle demande au modèle]\n\n"
_LIB_MESSAGE = "Response stream ended without a final done record"


class _Streams:
    """Ollama factice : chaque appel à ``chat`` renvoie le flux suivant (liste de
    fragments, ou générateur pour un flux qui lève en cours de lecture)."""

    def __init__(self, *streams: Any) -> None:
        self.streams = list(streams)
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.streams.pop(0)


class _LibResponseError(Exception):
    """Comme ``ollama.ResponseError`` : message dans ``error``, code HTTP dans
    ``status_code`` (-1 sans réponse HTTP d'erreur)."""

    def __init__(self, error: str, status_code: int = -1) -> None:
        super().__init__(error)
        self.error = error
        self.status_code = status_code


def _raising_stream(error: Exception, *chunks: SimpleNamespace) -> Any:
    """Flux qui rend ``chunks`` puis lève ``error`` (lib ``ollama`` après 0.6.5)."""
    yield from chunks
    raise error


def _respond(fake: _Streams) -> tuple[Any, list[str]]:
    tokens: list[str] = []
    plan = OllamaClient(client=fake).respond(_history("liste /tmp"), tokens.append)
    return plan, tokens


def test_flux_complet_inchange() -> None:
    fake = _Streams([_chunk(content="Bonjour"), _done()])
    plan, tokens = _respond(fake)
    assert plan.narration == "Bonjour" and plan.tool_calls == []
    assert tokens == ["Bonjour"]
    assert len(fake.calls) == 1


def test_flux_sans_done_apres_du_texte_redemande_une_fois() -> None:
    fake = _Streams(
        [_chunk(content="Je vais lister "), _chunk(content="les fich")],
        [_chunk(content="Voici les fichiers."), _done()],
    )
    plan, tokens = _respond(fake)
    assert plan.narration == "Voici les fichiers."
    assert len(fake.calls) == 2
    note = fake.calls[1]["messages"][-1]
    assert note["role"] == "user" and "n'a pas pu être lue" in note["content"]
    assert len(fake.calls[0]["messages"]) + 1 == len(fake.calls[1]["messages"])
    # Le texte déjà affiché reste, séparé de la nouvelle réponse par une mention.
    assert "".join(tokens) == (
        "Je vais lister les fich" + _INCOMPLETE_MARK + "Voici les fichiers."
    )


def test_flux_vide_sans_done_redemande_sans_mention() -> None:
    fake = _Streams([], [_chunk(tool_calls=[("list_dir", {"path": "/tmp"})]), _done()])
    plan, tokens = _respond(fake)
    assert [call.tool for call in plan.tool_calls] == ["list_dir"]
    assert len(fake.calls) == 2
    assert tokens == []


@pytest.mark.parametrize("first", [[_chunk(content="Je vais")], []])
def test_flux_sans_done_deux_fois_signale(first: list[SimpleNamespace]) -> None:
    fake = _Streams(first, [])
    with pytest.raises(IncompleteResponse, match="interrompue"):
        _respond(fake)
    assert len(fake.calls) == 2


def test_appels_d_outils_d_un_flux_coupe_jamais_executes() -> None:
    fake = _Streams(
        [_chunk(tool_calls=[("delete_file", {"path": "/tmp/x"})])],
        [_chunk(content="Rien à supprimer."), _done()],
    )
    plan, _tokens = _respond(fake)
    assert plan.tool_calls == [] and plan.narration == "Rien à supprimer."


def _lib_errors() -> list[Exception]:
    errors: list[Exception] = [_LibResponseError(_LIB_MESSAGE)]
    try:
        import ollama  # pylint: disable=import-outside-toplevel
    except ImportError:
        return errors
    return [*errors, ollama.ResponseError(_LIB_MESSAGE)]


@pytest.mark.parametrize("error", _lib_errors(), ids=lambda e: type(e).__name__)
def test_erreur_de_la_lib_ollama_meme_chemin(error: Exception) -> None:
    # Le futur client Python lève lui-même ResponseError pour un flux sans ``done``.
    fake = _Streams(
        _raising_stream(error, _chunk(content="Je vais")),
        [_chunk(content="C'est fait."), _done()],
    )
    plan, tokens = _respond(fake)
    assert plan.narration == "C'est fait."
    assert "".join(tokens) == "Je vais" + _INCOMPLETE_MARK + "C'est fait."
    fake = _Streams(_raising_stream(error), _raising_stream(error))
    with pytest.raises(IncompleteResponse) as raised:
        _respond(fake)
    assert raised.value.__cause__ is error


def test_autre_erreur_en_lisant_le_flux_inchangee() -> None:
    busy = _LibResponseError("server busy", 503)
    fake = _Streams(_raising_stream(busy, _chunk(content="Je")))
    with pytest.raises(_LibResponseError):
        _respond(fake)
    assert len(fake.calls) == 1


# Coupures réelles, mesurées avec Ollama 0.40.22 (décembre 2026) : Ollama arrêté en
# pleine réponse ferme la connexion ; llama-server tué envoie une erreur dans le flux.
_CUT = "peer closed connection without sending complete message body (incomplete chunked read)"
_RUNNER_DIED = "an error was encountered while running the model: unexpected EOF"


def _transport_cuts() -> list[Exception]:
    httpx = pytest.importorskip("httpx")
    return [
        httpx.RemoteProtocolError(_CUT),
        httpx.ReadError("Connection reset by peer"),
    ]


def _runner_errors() -> list[Exception]:
    errors: list[Exception] = [_LibResponseError(_RUNNER_DIED)]
    try:
        import ollama  # pylint: disable=import-outside-toplevel
    except ImportError:
        return errors
    return [*errors, ollama.ResponseError(_RUNNER_DIED)]


@pytest.mark.parametrize("index", [0, 1], ids=["RemoteProtocolError", "ReadError"])
def test_connexion_coupee_en_plein_flux_meme_chemin(index: int) -> None:
    # Ollama arrêté ou planté en pleine réponse : connexion fermée avant ``done``.
    cut = _transport_cuts()[index]
    fake = _Streams(
        _raising_stream(
            cut,
            _chunk(content="Je vais"),
            _chunk(tool_calls=[("delete_file", {"path": "/tmp/x"})]),
        ),
        [_chunk(content="C'est fait."), _done()],
    )
    plan, tokens = _respond(fake)
    assert plan.narration == "C'est fait." and plan.tool_calls == []
    assert "".join(tokens) == "Je vais" + _INCOMPLETE_MARK + "C'est fait."
    assert len(fake.calls) == 2


@pytest.mark.parametrize("error", _runner_errors(), ids=lambda e: type(e).__name__)
def test_erreur_envoyee_dans_le_flux_meme_chemin(error: Exception) -> None:
    # llama-server mort en pleine génération : Ollama envoie l'erreur dans le flux
    # (sans code HTTP) et reste joignable ; la nouvelle demande recharge le modèle.
    fake = _Streams(
        _raising_stream(error, _chunk(content="Je vais")),
        [_chunk(content="C'est fait."), _done()],
    )
    plan, tokens = _respond(fake)
    assert plan.narration == "C'est fait."
    assert "".join(tokens) == "Je vais" + _INCOMPLETE_MARK + "C'est fait."


@pytest.mark.parametrize("refused", ["httpx", "builtin"])
def test_ollama_arrete_pendant_la_nouvelle_demande(refused: str) -> None:
    # ``systemctl stop ollama`` en pleine réponse : la connexion est coupée, puis la
    # nouvelle demande est refusée. L'erreur reste celle de la réponse interrompue.
    httpx = pytest.importorskip("httpx")
    error = (
        httpx.ConnectError("[Errno 111] Connection refused")
        if refused == "httpx"
        else ConnectionError("Failed to connect to Ollama.")
    )
    fake = _Streams(
        _raising_stream(httpx.RemoteProtocolError(_CUT), _chunk(content="Je")),
        _raising_stream(error),
    )
    with pytest.raises(IncompleteResponse, match="interrompue") as raised:
        _respond(fake)
    assert raised.value.__cause__ is error
    assert len(fake.calls) == 2


@pytest.mark.parametrize("index", [0, 1], ids=["RemoteProtocolError", "ReadError"])
def test_connexion_coupee_apres_done_reponse_gardee(index: int) -> None:
    # Vu en VM : Ollama arrêté juste après sa réponse, ``done`` reçu mais pas la fin
    # du flux HTTP. La réponse est entière : gardée telle quelle, sans relance.
    fake = _Streams(
        _raising_stream(
            _transport_cuts()[index],
            _chunk(content="Hello! How can I help you today?"),
            _chunk(tool_calls=[("list_dir", {"path": "/tmp"})]),
            _done(),
        )
    )
    plan, tokens = _respond(fake)
    assert plan.narration == "Hello! How can I help you today?"
    assert [c.tool for c in plan.tool_calls] == ["list_dir"]
    assert "".join(tokens) == "Hello! How can I help you today?"
    assert len(fake.calls) == 1


def test_autre_erreur_apres_done_inchangee() -> None:
    # Seules les coupures sont pardonnées après ``done`` : une autre erreur remonte.
    fake = _Streams(_raising_stream(ValueError("bug"), _chunk(content="Oui."), _done()))
    with pytest.raises(ValueError, match="bug"):
        _respond(fake)


def test_coupure_journalisee_sans_le_texte_du_modele(caplog) -> None:
    # Le journal du daemon dit la nature de la coupure, jamais le message d'Ollama :
    # une erreur du flux peut citer la réponse du modèle (donc un contenu lu).
    leaked = "error parsing tool call: raw='contenu secret du fichier'"
    fake = _Streams(
        _raising_stream(_LibResponseError(leaked), _chunk(content="Je")),
        _raising_stream(_LibResponseError(leaked)),
    )
    with (
        caplog.at_level("WARNING", logger="myosd.ollama"),
        pytest.raises(IncompleteResponse),
    ):
        _respond(fake)
    logged = [r.getMessage() for r in caplog.records if r.name == "myosd.ollama"]
    assert logged == [
        "réponse d'Ollama interrompue (_LibResponseError -1) : nouvelle demande au modèle",
        "nouvelle demande au modèle interrompue (_LibResponseError -1)",
    ]
    assert "secret" not in caplog.text


# ---- Ollama injoignable dès la demande (connexion refusée) --------------------------


def _refusals() -> list[Exception]:
    httpx = pytest.importorskip("httpx")
    return [
        httpx.ConnectError("[Errno 111] Connection refused"),
        httpx.ConnectTimeout("timed out"),
        ConnectionError("Failed to connect to Ollama."),  # lib ``ollama`` hors flux
    ]


_UNREACHABLE_LOCAL = {
    "fr": (
        "Ollama ne répond pas : le service qui fait tourner le modèle local est arrêté, "
        "ou pas encore démarré. Réessayez dans un instant ; s'il reste arrêté, son "
        "journal dit pourquoi (journalctl -u ollama). Pour le démarrer, lancez dans un "
        "terminal :\nsystemctl start ollama"
    ),
    "en": (
        "Ollama is not answering: the service that runs the local model is stopped, or "
        "not started yet. Try again in a moment; if it stays stopped, its log says why "
        "(journalctl -u ollama). To start it, run in a terminal:\nsystemctl start ollama"
    ),
}


@pytest.mark.parametrize(
    "index", [0, 1, 2], ids=["ConnectError", "ConnectTimeout", "builtin"]
)
def test_ollama_arrete_avant_la_demande_message_traduit(
    monkeypatch, index: int
) -> None:
    # Ollama déjà arrêté : avant, « échec du modèle : [Errno 111] Connection refused ».
    # Désormais un modèle indisponible (message tel quel), sans relance.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    refused = _refusals()[index]
    fake = _Streams(_raising_stream(refused))
    with pytest.raises(OllamaUnreachable) as raised:
        _respond(fake)
    assert isinstance(raised.value, ModelUnavailable)
    assert str(raised.value) == _UNREACHABLE_LOCAL["fr"]
    assert raised.value.__cause__ is refused
    assert len(fake.calls) == 1


def test_ollama_d_une_autre_machine_adresse_sans_identifiants(
    monkeypatch, caplog
) -> None:
    # Ollama ailleurs (model.host) : l'adresse essayée, jamais ses identifiants ; pas de
    # systemctl, qui viserait cette machine.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    httpx = pytest.importorskip("httpx")
    fake = _Streams(
        _raising_stream(httpx.ConnectError("[Errno 111] Connection refused"))
    )
    client = OllamaClient(client=fake, host="http://moi:secret@gpu.lan:11434")
    with (
        caplog.at_level("WARNING", logger="myosd.ollama"),
        pytest.raises(OllamaUnreachable) as raised,
    ):
        client.respond(_history("liste /tmp"))
    assert str(raised.value) == (
        "Ollama ne répond pas à l'adresse http://gpu.lan:11434 (model.host de la "
        "configuration, ou OLLAMA_HOST) : vérifiez qu'Ollama tourne à cette adresse et "
        "qu'elle est joignable d'ici, puis réessayez"
    )
    assert "secret" not in caplog.text
    assert "Ollama injoignable à http://gpu.lan:11434 (ConnectError)" in caplog.text


@pytest.mark.parametrize(
    ("address", "local"),
    [
        ("http://127.0.0.1:11434", True),
        ("127.0.0.1:11434", True),
        ("http://127.0.0.2", True),
        ("localhost:11434", True),
        ("http://u:p@localhost:11434", True),
        ("http://[::1]:11434", True),
        ("::1", True),
        ("0.0.0.0:11434", True),
        ("http://10.0.2.2:11602", False),
        ("gpu.lan", False),
        ("https://ollama.example.com/", False),
        ("http://127.example.com:11434", False),
    ],
)
def test_adresse_locale_ou_non(address: str, local: bool) -> None:
    assert _is_local_address(address) is local


def test_nouvelle_demande_refusee_apres_reponse_illisible(monkeypatch) -> None:
    # Réponse illisible (rien de lisible, des tokens générés), puis Ollama arrêté avant
    # la nouvelle demande : même message que dès la première.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    httpx = pytest.importorskip("httpx")
    unreadable = SimpleNamespace(
        message=SimpleNamespace(content="", tool_calls=None), done=True, eval_count=800
    )
    fake = _Streams(
        [unreadable],
        _raising_stream(httpx.ConnectError("[Errno 111] Connection refused")),
    )
    with pytest.raises(OllamaUnreachable):
        _respond(fake)
    assert len(fake.calls) == 2


@pytest.mark.parametrize("language", ["fr", "en"])
def test_ollama_arrete_avant_la_demande_jusqu_au_popup(
    monkeypatch, tmp_path, language: str
) -> None:
    # Toute la chaîne : message traduit tel quel (sans « échec du modèle : »), et la
    # demande jamais vue du modèle n'est pas gardée : Ollama relancé, la suivante part
    # seule.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    httpx = pytest.importorskip("httpx")
    fake = _Streams(
        _raising_stream(httpx.ConnectError("[Errno 111] Connection refused")),
        [_chunk(content="C'est fait."), _done()],
    )
    audit = AuditLog(tmp_path / "audit.db")
    orch = Orchestrator(
        model=OllamaClient(client=fake),
        tools={},
        grants=SessionGrants(),
        audit=audit,
        confirmation_provider=None,  # type: ignore[arg-type]
    )
    replies: list[dict] = []
    orch.handle(
        {"id": "m1", "content": "Coupe le Wi-Fi", "language": language}, replies.append
    )
    assert replies == [
        {"type": "error", "id": "m1", "message": _UNREACHABLE_LOCAL[language]}
    ]
    orch.handle(
        {"id": "m2", "content": "Monte le son", "language": language}, replies.append
    )
    audit.close()
    sent = [m["content"] for m in fake.calls[-1]["messages"] if m["role"] == "user"]
    assert not any("Wi-Fi" in content for content in sent)
    assert any("Monte le son" in content for content in sent)


def test_erreur_http_n_est_pas_une_coupure() -> None:
    # Une erreur rendue avec un code HTTP (avant le flux) garde son chemin, même si
    # son texte ressemble à celui d'une panne de llama-server.
    fake = _Streams(_raising_stream(_LibResponseError(_RUNNER_DIED, 500)))
    with pytest.raises(_LibResponseError):
        _respond(fake)
    assert len(fake.calls) == 1


_POPUP_ERRORS = {
    "fr": (
        "échec du modèle : réponse interrompue (flux d'Ollama arrêté avant la fin) : "
        "réessayez ; si cela se répète, voyez le journal d'Ollama (journalctl -u ollama)"
    ),
    "en": (
        "model failure: interrupted answer (Ollama's stream stopped before the end): "
        "try again; if it keeps happening, check Ollama's log (journalctl -u ollama)"
    ),
}


@pytest.mark.parametrize("language", ["fr", "en"])
def test_flux_coupe_deux_fois_jusqu_au_popup(tmp_path, language: str) -> None:
    # Toute la chaîne : jamais un plan vide silencieux, l'erreur dans la langue de
    # la requête, et l'appel d'outil du flux coupé jamais exécuté.
    fake = _Streams(
        [
            _chunk(content="Je coupe"),
            _chunk(tool_calls=[("set_wifi", {"enabled": False})]),
        ],
        [_chunk(content="Je")],
    )
    audit = AuditLog(tmp_path / "audit.db")
    orch = Orchestrator(
        model=OllamaClient(client=fake),
        tools={},
        grants=SessionGrants(),
        audit=audit,
        confirmation_provider=None,  # type: ignore[arg-type]
    )
    replies: list[dict] = []
    orch.handle(
        {"id": "m1", "content": "Coupe le Wi-Fi", "language": language}, replies.append
    )
    audit.close()
    assert len(fake.calls) == 2
    assert [r["type"] for r in replies if r["type"] != "token"] == ["error"]
    assert replies[-1] == {
        "type": "error",
        "id": "m1",
        "message": _POPUP_ERRORS[language],
    }


_RETRY_MARKS = {
    "fr": "\n\n[réponse interrompue, nouvelle demande au modèle]\n\n",
    "en": "\n\n[answer interrupted, asking the model again]\n\n",
}


@pytest.mark.parametrize("language", ["fr", "en"])
def test_ollama_arrete_en_pleine_reponse_jusqu_au_popup(
    tmp_path, language: str
) -> None:
    # ``systemctl stop ollama`` pendant la réponse : avant, le popup montrait l'erreur
    # brute de httpx (« peer closed connection… »). Désormais la mention de la coupure,
    # puis l'erreur traduite, et l'appel d'outil du flux coupé n'est jamais exécuté.
    httpx = pytest.importorskip("httpx")
    fake = _Streams(
        _raising_stream(
            httpx.RemoteProtocolError(_CUT),
            _chunk(content="Je coupe"),
            _chunk(tool_calls=[("set_wifi", {"enabled": False})]),
        ),
        _raising_stream(httpx.ConnectError("[Errno 111] Connection refused")),
    )
    audit = AuditLog(tmp_path / "audit.db")
    orch = Orchestrator(
        model=OllamaClient(client=fake),
        tools={},
        grants=SessionGrants(),
        audit=audit,
        confirmation_provider=None,  # type: ignore[arg-type]
    )
    replies: list[dict] = []
    orch.handle(
        {"id": "m1", "content": "Coupe le Wi-Fi", "language": language}, replies.append
    )
    audit.close()
    tokens = "".join(r["text"] for r in replies if r["type"] == "token")
    assert tokens == "Je coupe" + _RETRY_MARKS[language]
    assert [r["type"] for r in replies if r["type"] != "token"] == ["error"]
    assert replies[-1] == {
        "type": "error",
        "id": "m1",
        "message": _POPUP_ERRORS[language],
    }
