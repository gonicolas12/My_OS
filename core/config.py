"""Chargement et résolution de la configuration de My_OS.

La configuration provient de ``config.yaml`` (défauts versionnés), surchargée
si présent par ``config.local.yaml`` (overrides personnels, **non versionnés** —
cf. ``.gitignore``). Cela permet d'avoir des réglages propres à une machine
(ex. ``backend: ollama``) sans entrer en conflit avec ``config.yaml`` à chaque
mise à jour du dépôt.

Le modèle et l'effort du mode cloud choisis dans le popup vont dans un troisième
fichier, ``~/.config/my_os/config.yaml``, qui l'emporte sur les deux autres : le
dossier du code n'est pas toujours inscriptible (``/opt/my_os`` appartient à root sur
l'ISO). Seuls ces deux réglages y sont lus.

Le chemin de la socket IPC n'est jamais lu depuis le fichier : il est calculé à
l'exécution et partagé entre le daemon et le popup, afin que les deux processus
ne puissent pas diverger (cf. docs/INTERFACES.md §1).

Aucun secret ne transite par ces fichiers (clé API cloud → ``keyring``,
cf. docs/SECURITY.md menace 4).
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from core.i18n import N_, normalize_language, tr
from core.logger import get_logger

_log = get_logger("myos.config")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.yaml"
_LOCAL_CONFIG_PATH = _PROJECT_ROOT / "config.local.yaml"

DEFAULT_HOTKEY = "<ctrl>+<alt>+<space>"
SOCKET_NAME = "myos.sock"
# Langue par défaut : celle du système (cf. core.i18n.resolve_language).
LANGUAGE_AUTO = "auto"

# Réglages du mode cloud que le popup enregistre (section « model »), et eux seuls :
# ce fichier est dans le HOME, il ne doit pas pouvoir changer, par exemple, l'adresse
# du modèle local.
_USER_MODEL_KEYS = ("cloud_model", "cloud_effort")
_USER_CONFIG_HEADER = N_(
    "# Réglages choisis dans le popup de My_OS (bouton du modèle, à côté de « Cloud »).\n"
    "# Fichier réécrit à chaque choix : vos commentaires n'y resteraient pas. Seuls\n"
    "# cloud_model et cloud_effort y sont lus ; ils l'emportent sur config.yaml et\n"
    "# config.local.yaml. Supprimez-le pour revenir à leurs valeurs.\n"
)


def resolve_socket_path() -> Path:
    """Calcule le chemin de la socket Unix IPC.

    Préfère ``$XDG_RUNTIME_DIR/myos.sock`` (cas normal en session systemd
    utilisateur) ; à défaut, replie sur ``/run/user/<uid>/myos.sock``.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        getuid = getattr(os, "getuid", None)
        if getuid is not None:
            runtime_dir = f"/run/user/{getuid()}"
        else:
            # Ni XDG_RUNTIME_DIR ni getuid (ex. Windows en dev/test) : repli sur
            # un dossier temporaire. La cible de déploiement reste Linux.
            runtime_dir = tempfile.gettempdir()
    return Path(runtime_dir) / SOCKET_NAME


@dataclass
class UIConfig:
    """Paramètres du popup Qt."""

    theme: str = "dark"
    # Taille à la 1re ouverture (ensuite mémorisée par le popup) : celle des visuels du
    # README. En 720×540, l'accueil masquait son logo (il lui faut ~550 px de haut).
    width: int = 960
    height: int = 680


@dataclass
class ModelConfig:
    """Choix du backend modèle utilisé par l'orchestrator.

    ``backend``/``name``/``host``/``think`` concernent le backend **local** (défaut).
    ``cloud_model`` est le modèle Claude utilisé quand une requête est routée vers le
    cloud (opt-in par requête, cf. docs/INTERFACES.md §5). La **clé API** n'est jamais
    ici : elle vit dans le trousseau (``models.secrets``), cf. SECURITY menace 4.
    """

    # pylint: disable=too-many-instance-attributes

    backend: str = "stub"  # "stub" | "ollama"
    name: str = "qwen3.5:4b"  # modèle Ollama si backend="ollama"
    host: str | None = None  # URL HTTP Ollama (None = $OLLAMA_HOST ou 127.0.0.1)
    think: bool = False  # raisonnement natif du modèle (latence ↑ ; OFF = réactif)
    num_ctx: int = 16384  # fenêtre de contexte du modèle local, en tokens
    keep_alive: str | int = "1h"  # modèle gardé chargé après une requête (Ollama)
    cloud_model: str = "claude-sonnet-5-6"  # modèle Claude si requête routée cloud
    # Effort de la réflexion : low | medium | high | xhigh | max (None = le conseillé)
    cloud_effort: str | None = None


@dataclass
class ComputerConfig:
    """Contrôle de l'ordinateur (voir l'écran, souris, clavier ; X11).

    ``vision`` : capture annotée envoyée au modèle LOCAL en plus de la liste des
    éléments — ``auto`` (seulement si le modèle tourne sur une carte graphique),
    ``on`` ou ``off``. Le cloud, opt-in, reçoit toujours l'image. ``ocr`` : texte
    lu par Tesseract là où l'accessibilité ne dit rien (``auto`` ou ``off``).
    """

    enabled: bool = True
    vision: str = "auto"  # "auto" | "on" | "off"
    ocr: str = "auto"  # "auto" | "off"


def default_audit_db_path() -> Path:
    """Chemin par défaut du journal d'audit (cf. docs/ARCHITECTURE.md §7).

    ``$XDG_DATA_HOME/my_os/audit.db`` (défaut ``~/.local/share/my_os/audit.db``) :
    toujours inscriptible par l'utilisateur du daemon, contrairement au dossier du
    code, en lecture seule une fois installé (ex. ``/opt/my_os`` sur l'ISO).
    """
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / "my_os" / "audit.db"


@dataclass
class Config:
    """Configuration résolue de My_OS.

    ``language`` : ``"fr"``, ``"en"`` ou ``"auto"`` (langue du système). Langue de
    départ du popup tant que l'utilisateur n'en a pas choisi une, et langue du daemon
    pour une requête qui n'en précise pas.
    """

    hotkey: str = DEFAULT_HOTKEY
    language: str = LANGUAGE_AUTO
    socket_path: Path = field(default_factory=resolve_socket_path)
    audit_db_path: Path = field(default_factory=default_audit_db_path)
    ui: UIConfig = field(default_factory=UIConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    computer: ComputerConfig = field(default_factory=ComputerConfig)


def _read_yaml(path: Path) -> dict:
    """Lit un YAML en dict ; renvoie ``{}`` si absent ou si le contenu n'est pas un mapping."""
    if not path.exists():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _deep_merge(base: dict, override: dict) -> dict:
    """Fusionne ``override`` dans ``base`` (récursif sur les sous-dicts)."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def user_config_path() -> Path:
    """Fichier où le popup enregistre le choix du modèle cloud.

    ``$XDG_CONFIG_HOME/my_os/config.yaml`` (défaut ``~/.config/my_os/config.yaml``),
    à côté de ``popup.conf``.
    """
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "my_os" / "config.yaml"


def _user_choices() -> dict:
    """Choix enregistrés par le popup, sous la forme d'une surcharge de configuration.

    Un fichier illisible n'empêche jamais My_OS de démarrer : il est ignoré et signalé
    dans le journal.
    """
    path = user_config_path()
    try:
        model = _read_yaml(path).get("model")
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        _log.warning("Réglages du popup ignorés (%s illisible : %s)", path, exc)
        return {}
    if not isinstance(model, dict):
        return {}
    chosen = {
        key: model[key]
        for key in _USER_MODEL_KEYS
        if isinstance(model.get(key), str) and model[key].strip()
    }
    return {"model": chosen} if chosen else {}


def save_cloud_choice(model: str, effort: str | None) -> Path:
    """Enregistre le modèle et l'effort du mode cloud ; renvoie le fichier écrit.

    Le reste du fichier est gardé (hors commentaires). Écriture d'un bloc : un fichier
    temporaire remplace l'ancien, jamais laissé à moitié écrit. Lève ``OSError`` si
    l'écriture échoue, ``yaml.YAMLError`` ou ``UnicodeDecodeError`` si le fichier
    présent est illisible (il n'est alors pas écrasé).
    """
    # Chemin réel : un fichier rangé ailleurs derrière un lien reste derrière ce lien.
    path = Path(os.path.realpath(user_config_path()))
    data = _read_yaml(path)
    section = data.get("model")
    section = dict(section) if isinstance(section, dict) else {}
    section["cloud_model"] = model
    if effort is None:
        section.pop("cloud_effort", None)
    else:
        section["cloud_effort"] = effort
    data["model"] = section
    text = tr(_USER_CONFIG_HEADER) + yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".config-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return path


def load_config(path: Path | None = None) -> Config:
    """Charge la configuration et renvoie un :class:`Config` résolu.

    Sans ``path`` : lit ``config.yaml`` puis applique, s'ils existent,
    ``config.local.yaml`` et les choix faits dans le popup
    (:func:`user_config_path`). Avec ``path`` explicite (tests) : lit uniquement ce
    fichier, sans surcharge.

    Les clés inconnues sont ignorées. Le chemin de la socket est toujours
    recalculé (jamais pris dans le fichier) pour rester cohérent entre processus.
    """
    if path is not None:
        data = _read_yaml(path)
    else:
        data = _deep_merge(
            _read_yaml(_DEFAULT_CONFIG_PATH), _read_yaml(_LOCAL_CONFIG_PATH)
        )
        data = _deep_merge(data, _user_choices())

    ui_raw = data.get("ui") or {}
    allowed_ui = {"theme", "width", "height"}
    ui = UIConfig(**{k: v for k, v in ui_raw.items() if k in allowed_ui})

    model_raw = data.get("model") or {}
    allowed_model = {
        "backend",
        "name",
        "host",
        "think",
        "num_ctx",
        "keep_alive",
        "cloud_model",
        "cloud_effort",
    }
    model = ModelConfig(**{k: v for k, v in model_raw.items() if k in allowed_model})

    computer_raw = data.get("computer") or {}
    allowed_computer = {"enabled", "vision", "ocr"}
    computer = ComputerConfig(
        **{k: v for k, v in computer_raw.items() if k in allowed_computer}
    )
    # YAML lit « on » / « off » comme des booléens : on les ramène aux mots attendus.
    for key in ("vision", "ocr"):
        value = getattr(computer, key)
        if isinstance(value, bool):
            setattr(computer, key, "on" if value else "off")

    return Config(
        hotkey=data.get("hotkey", DEFAULT_HOTKEY),
        # Langue inconnue (ou « auto ») : celle du système.
        language=normalize_language(data.get("language")) or LANGUAGE_AUTO,
        socket_path=resolve_socket_path(),
        audit_db_path=default_audit_db_path(),
        ui=ui,
        model=model,
        computer=computer,
    )
