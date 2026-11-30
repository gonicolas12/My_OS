"""Aucun service entrant sur l'ISO (docs/SECURITY.md §5) : le serveur SSH, cloud-init
et les répondeurs LLMNR et mDNS que le profil ``releng`` d'archiso active sont retirés
par ``build_iso.sh``, et ``verify_iso_services.sh`` fait échouer le build s'il en reste.

Deux familles de tests :

- les fichiers du dépôt lus comme du texte (tournent partout, Windows compris) :
  réglage de systemd-resolved, même liste d'unités masquées des deux côtés, contrôle
  appelé sur le profil puis sur l'image construite, ISO livrée seulement après ;
- le vrai script de contrôle lancé sur de fausses racines (Linux seulement : ``bash``,
  liens symboliques ; la partie ``--image`` demande en plus ``systemctl``) : une
  racine conforme passe, chaque écart est refusé avec son message.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
_BUILD = _PACKAGING / "build_iso.sh"
_VERIFY = _PACKAGING / "verify_iso_services.sh"
_RESOLVED = (
    _PACKAGING
    / "archiso"
    / "airootfs"
    / "etc"
    / "systemd"
    / "resolved.conf.d"
    / "90-myos.conf"
)

_LINUX = sys.platform == "linux" and shutil.which("bash") is not None
linux_only = pytest.mark.skipif(
    not _LINUX, reason="script de contrôle de l'ISO : Linux (bash, liens)"
)
needs_systemctl = pytest.mark.skipif(
    not _LINUX or shutil.which("systemctl") is None,
    reason="contrôle de l'image construite : systemctl --root",
)


def _masked_units_of_verify() -> list[str]:
    """Unités du tableau ``MASKED_UNITS`` du script de contrôle."""
    text = _VERIFY.read_text(encoding="utf-8")
    block = re.search(r"^MASKED_UNITS=\(\n(.*?)^\)", text, re.DOTALL | re.MULTILINE)
    assert block, "tableau MASKED_UNITS introuvable"
    return block.group(1).split()


def _masked_units_of_build() -> list[str]:
    """Unités que ``build_iso.sh`` lie à /dev/null dans sa partie « service entrant »."""
    text = _BUILD.read_text(encoding="utf-8")
    section = text[text.index(">> Aucun service entrant") :]
    loop = re.search(r"for unit in (.*?); do\n\s+ln -sf /dev/null", section, re.DOTALL)
    assert loop, "boucle de masquage introuvable"
    return loop.group(1).replace("\\\n", " ").split()


# --- Fichiers du dépôt, lus comme du texte ----------------------------------------


def test_resolved_ni_llmnr_ni_mdns() -> None:
    lines = [
        line.strip() for line in _RESOLVED.read_text(encoding="utf-8").splitlines()
    ]
    assert "[Resolve]" in lines
    assert "LLMNR=no" in lines
    assert "MulticastDNS=no" in lines


def test_meme_liste_d_unites_masquees_des_deux_cotes() -> None:
    assert _masked_units_of_build() == _masked_units_of_verify()


def test_le_serveur_ssh_et_ses_sockets_sont_masques() -> None:
    units = _masked_units_of_verify()
    for unit in (
        "sshd.service",
        "sshd.socket",
        "sshd-unix-local.socket",
        "sshd-vsock.socket",
    ):
        assert unit in units
    # Le gabarit ne démarre que par une socket ; le masquer casserait l'écoute
    # demandée explicitement par l'hyperviseur (labo de test), sans rien fermer.
    assert "sshd@.service" not in units


def test_build_retire_les_fichiers_de_releng() -> None:
    text = _BUILD.read_text(encoding="utf-8")
    assert '"$sysdir/multi-user.target.wants/sshd.service"' in text
    assert "etc/ssh/sshd_config.d/10-archiso.conf" in text
    assert 'rm -rf "$sysdir/cloud-init.target.wants"' in text
    assert "etc/systemd/resolved.conf.d/archiso.conf" in text
    assert '"$sysdir/multi-user.target.wants/choose-mirror.service"' in text
    # cloud-init quitte la liste de paquets fusionnée.
    assert "grep -vxF 'cloud-init'" in text


def test_build_coupe_l_acces_ssh_automatique_au_demarrage() -> None:
    text = _BUILD.read_text(encoding="utf-8")
    assert "s/$/ systemd.ssh_auto=no/" in text
    # Et le build s'arrête si une entrée de démarrage ne l'a pas reçu.
    assert "grep -qv 'systemd\\.ssh_auto=no'" in text


def test_build_controle_le_profil_puis_l_image_avant_de_livrer() -> None:
    text = _BUILD.read_text(encoding="utf-8")
    profile = text.index('bash "$VERIFY" "$PROFILE/airootfs"')
    build = text.index('mkarchiso -v -w "$WORK/build" -o "$WORK/out" "$PROFILE"')
    image = text.index('bash "$VERIFY" --image "$image_root"')
    delivery = text.index('mv -- "$WORK/out"/* "$OUTDIR"/')
    assert profile < build < image < delivery
    # mkarchiso n'écrit jamais directement dans le répertoire de sortie.
    assert '-o "$OUTDIR"' not in text
    # Un échec du contrôle arrête le build (die) : l'ISO n'est pas déplacée.
    assert re.search(r'bash "\$VERIFY" --image "\$image_root" \\\n\s+\|\| die ', text)


def test_certifi_du_systeme_reste_sur_l_iso() -> None:
    # cloud-init l'entraînait jusqu'à la v1.10 ; sans lui, le pip du 1er démarrage
    # prendrait certifi (dépendance du client ollama) sur PyPI.
    packages = (
        (_PACKAGING / "archiso" / "packages.x86_64")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert "python-certifi" in packages
    assert "cloud-init" not in packages


# --- Le vrai script, sur de fausses racines ---------------------------------------


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_VERIFY), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Racine conforme : unités masquées, réglage de resolved de l'overlay."""
    sysdir = tmp_path / "etc" / "systemd" / "system"
    (sysdir / "multi-user.target.wants").mkdir(parents=True)
    for unit in _masked_units_of_verify():
        (sysdir / unit).symlink_to("/dev/null")
    (sysdir / "multi-user.target.wants" / "NetworkManager.service").symlink_to(
        "/usr/lib/systemd/system/NetworkManager.service"
    )
    resolved = tmp_path / "etc" / "systemd" / "resolved.conf.d"
    resolved.mkdir()
    shutil.copy(_RESOLVED, resolved / "90-myos.conf")
    (tmp_path / "etc" / "ssh" / "sshd_config.d").mkdir(parents=True)
    (tmp_path / "etc" / "ssh" / "sshd_config.d" / "99-archlinux.conf").write_text(
        "UsePAM yes\n"
    )
    return tmp_path


def _add_unit(root: Path, name: str) -> None:
    """Unité de paquet installée dans la racine, activable (section [Install])."""
    lib = root / "usr" / "lib" / "systemd" / "system"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / name).write_text(
        "[Unit]\nDescription=essai\n[Service]\nExecStart=/usr/bin/true\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


@linux_only
def test_racine_conforme(root: Path) -> None:
    result = _run(root)
    assert result.returncode == 0, result.stderr
    assert "conforme" in result.stdout


@linux_only
def test_lien_d_activation_de_sshd_refuse(root: Path) -> None:
    wants = root / "etc" / "systemd" / "system" / "multi-user.target.wants"
    (wants / "sshd.service").symlink_to("/usr/lib/systemd/system/sshd.service")
    result = _run(root)
    assert result.returncode == 1
    assert "multi-user.target.wants/sshd.service" in result.stderr


@linux_only
@pytest.mark.parametrize(
    "unit", ["sshd.service", "sshd-vsock.socket", "cloud-init-main.service"]
)
def test_unite_non_masquee_refusee(root: Path, unit: str) -> None:
    (root / "etc" / "systemd" / "system" / unit).unlink()
    result = _run(root)
    assert result.returncode == 1
    assert f"{unit} n'est pas masquée" in result.stderr


@linux_only
def test_masque_remplace_par_un_fichier_refuse(root: Path) -> None:
    path = root / "etc" / "systemd" / "system" / "sshd.service"
    path.unlink()
    path.write_text("[Service]\nExecStart=/usr/bin/sshd -D\n")
    result = _run(root)
    assert result.returncode == 1
    assert "sshd.service n'est pas masquée" in result.stderr


@linux_only
def test_configuration_ssh_de_releng_refusee(root: Path) -> None:
    (root / "etc" / "ssh" / "sshd_config.d" / "10-archiso.conf").write_text(
        "PasswordAuthentication yes\nPermitRootLogin yes\n"
    )
    result = _run(root)
    assert result.returncode == 1
    assert "10-archiso.conf" in result.stderr


@linux_only
def test_liens_de_cloud_init_refuses(root: Path) -> None:
    wants = root / "etc" / "systemd" / "system" / "cloud-init.target.wants"
    wants.mkdir()
    (wants / "cloud-final.service").symlink_to(
        "/usr/lib/systemd/system/cloud-final.service"
    )
    result = _run(root)
    assert result.returncode == 1
    assert "cloud-init.target.wants/cloud-final.service" in result.stderr


@linux_only
def test_lien_de_choose_mirror_refuse(root: Path) -> None:
    wants = root / "etc" / "systemd" / "system" / "multi-user.target.wants"
    (wants / "choose-mirror.service").symlink_to("../choose-mirror.service")
    result = _run(root)
    assert result.returncode == 1
    assert "choose-mirror.service" in result.stderr


@linux_only
def test_mdns_de_releng_refuse(root: Path) -> None:
    (root / "etc" / "systemd" / "resolved.conf.d" / "archiso.conf").write_text(
        "[Resolve]\nMulticastDNS=yes\n"
    )
    result = _run(root)
    assert result.returncode == 1
    assert "MulticastDNS" in result.stderr
    assert "LLMNR" not in result.stderr


@linux_only
def test_llmnr_laisse_a_son_defaut_refuse(root: Path) -> None:
    # Le défaut de systemd pour LLMNR est « yes » : ne rien poser, c'est répondre.
    (root / "etc" / "systemd" / "resolved.conf.d" / "90-myos.conf").write_text(
        "[Resolve]\nMulticastDNS=no\n"
    )
    result = _run(root)
    assert result.returncode == 1
    assert "LLMNR=no n'est posé nulle part" in result.stderr


@linux_only
def test_plusieurs_ecarts_tous_signales(root: Path) -> None:
    sysdir = root / "etc" / "systemd" / "system"
    (sysdir / "sshd.service").unlink()
    (sysdir / "multi-user.target.wants" / "sshd.service").symlink_to(
        "/usr/lib/systemd/system/sshd.service"
    )
    (root / "etc" / "ssh" / "sshd_config.d" / "10-archiso.conf").write_text(
        "PermitRootLogin yes\n"
    )
    result = _run(root)
    assert result.returncode == 1
    assert result.stderr.count("ÉCART") == 3
    assert "3 écart(s)" in result.stderr


@linux_only
@pytest.mark.parametrize("args", [[], ["--image"], ["a", "b"], ["/nulle/part"]])
def test_appel_invalide(args: list[str]) -> None:
    assert _run(*args).returncode == 2


@needs_systemctl
def test_image_conforme_unites_absentes(root: Path) -> None:
    # Aucune unité de paquet dans la racine : masquées par /etc, cela suffit.
    result = _run("--image", root)
    assert result.returncode == 0, result.stderr


@needs_systemctl
def test_image_conforme_unites_installees_et_masquees(root: Path) -> None:
    for unit in ("sshd.service", "cloud-final.service"):
        _add_unit(root, unit)
    result = _run("--image", root)
    assert result.returncode == 0, result.stderr


@needs_systemctl
def test_image_unite_reactivee_refusee(root: Path) -> None:
    # Ce qu'un preset ferait à l'installation du paquet : masque parti, lien posé.
    _add_unit(root, "sshd.service")
    sysdir = root / "etc" / "systemd" / "system"
    (sysdir / "sshd.service").unlink()
    (sysdir / "multi-user.target.wants" / "sshd.service").symlink_to(
        "/usr/lib/systemd/system/sshd.service"
    )
    result = _run("--image", root)
    assert result.returncode == 1
    assert "is-enabled sshd.service répond « enabled »" in result.stderr
