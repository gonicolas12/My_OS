#!/usr/bin/env bash
# Contrôle « aucun service entrant » de l'ISO My_OS (docs/SECURITY.md §5).
#
# Le profil `releng` d'archiso est un support d'installation à distance : il active
# un serveur SSH qui accepte les mots de passe, cloud-init, et les répondeurs LLMNR
# et mDNS de systemd-resolved. build_iso.sh les retire ; ce script vérifie que c'est
# bien le cas, et fait échouer le build sinon.
#
# Usage :  verify_iso_services.sh RACINE           # airootfs du profil, avant mkarchiso
#          verify_iso_services.sh --image RACINE   # airootfs de l'image construite
#
# Sans --image, seuls les fichiers sont lus (liens, configuration). Avec --image,
# `systemctl --root=RACINE is-enabled` est interrogé en plus : les presets systemd et
# les scripts d'installation des paquets peuvent réactiver une unité que le profil
# avait désactivée (c'est arrivé avec systemd-networkd), et seul l'état vu par systemd
# dans l'image fait foi.
#
# Code de retour : 0 si tout est conforme, 1 sinon (un message par écart), 2 si
# l'appel est invalide.
set -euo pipefail

# Unités qui doivent être MASQUÉES (lien vers /dev/null dans /etc/systemd/system).
# - sshd.service, sshd.socket : le serveur SSH ; le paquet openssh reste installé
#   (client ssh, dépendance de gcr et donc de gnome-keyring), d'où le masquage.
# - sshd-unix-local.socket, sshd-vsock.socket, sshd-unix-export.socket : écoutes que
#   systemd-ssh-generator crée seul dès que le binaire sshd existe (socket Unix
#   locale, AF_VSOCK dans une VM, conteneur). Aussi coupées par systemd.ssh_auto=no.
# - cloud-init : unités que releng active ; le paquet est retiré de la liste.
# sshd@.service n'est PAS masqué : ce gabarit ne démarre que par une socket, et il
# n'en reste aucune (il sert à une écoute demandée explicitement, cf. packaging/README.md).
MASKED_UNITS=(
    sshd.service
    sshd.socket
    sshd-unix-local.socket
    sshd-vsock.socket
    sshd-unix-export.socket
    cloud-init-local.service
    cloud-init-main.service
    cloud-init-network.service
    cloud-config.service
    cloud-final.service
    cloud-init.target
)

usage() {
    echo "Usage : $0 [--image] RACINE" >&2
    echo "  RACINE   racine du système de fichiers à contrôler (airootfs)" >&2
    echo "  --image  image construite : interroge aussi systemctl --root=RACINE" >&2
}

image=0
if [ "${1:-}" = "--image" ]; then
    image=1
    shift
fi
if [ "$#" -ne 1 ] || [ -z "$1" ]; then
    usage
    exit 2
fi
root="${1%/}"
if [ ! -d "$root/etc" ]; then
    echo "Erreur : $root n'est pas une racine de système (pas de etc/)" >&2
    exit 2
fi

sysdir="$root/etc/systemd/system"
failures=0
fail() {
    echo "  ÉCART : $*" >&2
    failures=$((failures + 1))
}

# --- 1. Unités masquées ---------------------------------------------------------
for unit in "${MASKED_UNITS[@]}"; do
    path="$sysdir/$unit"
    if [ ! -L "$path" ] || [ "$(readlink "$path")" != "/dev/null" ]; then
        fail "$unit n'est pas masquée (etc/systemd/system/$unit doit pointer vers /dev/null)"
    fi
done

# --- 2. Plus aucun lien d'activation vers sshd, cloud-init ou choose-mirror ------
# (*.wants, *.requires, *.upholds : tout ce par quoi systemd active une unité).
if [ -d "$sysdir" ]; then
    while IFS= read -r -d '' link; do
        fail "lien d'activation restant : ${link#"$root"/}"
    done < <(find "$sysdir" -mindepth 2 -maxdepth 2 \
        \( -path '*.wants/*' -o -path '*.requires/*' -o -path '*.upholds/*' \) \
        \( -name 'sshd*' -o -name 'cloud-*' -o -name 'choose-mirror.service' \) -print0)
fi

# --- 3. Configuration du serveur SSH de releng ----------------------------------
# (« PasswordAuthentication yes » et « PermitRootLogin yes »).
if [ -e "$root/etc/ssh/sshd_config.d/10-archiso.conf" ]; then
    fail "etc/ssh/sshd_config.d/10-archiso.conf est encore là (mots de passe et root acceptés par SSH)"
fi

# --- 4. systemd-resolved : ni LLMNR ni mDNS -------------------------------------
# resolved reste le résolveur du live (NetworkManager y dépose le DNS), mais il ne
# répond à personne sur le réseau local. Toute ligne LLMNR= ou MulticastDNS= doit
# valoir « no », et les deux doivent être posées (le défaut de LLMNR est « yes »).
resolved_files=()
[ -f "$root/etc/systemd/resolved.conf" ] && resolved_files+=("$root/etc/systemd/resolved.conf")
if [ -d "$root/etc/systemd/resolved.conf.d" ]; then
    while IFS= read -r -d '' file; do
        resolved_files+=("$file")
    done < <(find "$root/etc/systemd/resolved.conf.d" -maxdepth 1 -name '*.conf' -print0)
fi
for key in LLMNR MulticastDNS; do
    values=""
    if [ "${#resolved_files[@]}" -gt 0 ]; then
        values="$(grep -hiE "^[[:space:]]*$key[[:space:]]*=" "${resolved_files[@]}" 2>/dev/null \
            | sed -E 's/^[^=]*=[[:space:]]*//; s/[[:space:]]+$//' | tr '[:upper:]' '[:lower:]' || true)"
    fi
    if [ -z "$values" ]; then
        fail "systemd-resolved : $key=no n'est posé nulle part (etc/systemd/resolved.conf.d/)"
    elif [ -n "$(printf '%s\n' "$values" | grep -vx 'no' || true)" ]; then
        fail "systemd-resolved : $key n'est pas « no » partout ($(printf '%s' "$values" | tr '\n' ' '))"
    fi
done

# --- 5. Image construite : l'état vu par systemd --------------------------------
if [ "$image" -eq 1 ]; then
    if ! command -v systemctl >/dev/null 2>&1; then
        echo "Erreur : systemctl introuvable, l'image ne peut pas être contrôlée" >&2
        exit 2
    fi
    for unit in "${MASKED_UNITS[@]}"; do
        state="$(systemctl --root="$root" is-enabled "$unit" 2>/dev/null || true)"
        if [ -z "$state" ]; then
            # Aucune réponse : acceptable seulement si l'unité n'existe nulle part.
            if [ -e "$root/usr/lib/systemd/system/$unit" ] || [ -L "$sysdir/$unit" ]; then
                state="inconnu"
            else
                state="not-found"
            fi
        fi
        case "$state" in
            masked | masked-runtime | not-found) ;;
            *) fail "systemctl --root is-enabled $unit répond « $state » (attendu : masked ou not-found)" ;;
        esac
    done
    if [ -e "$root/usr/bin/cloud-init" ]; then
        echo "  Attention : le paquet cloud-init est revenu dans l'image (dépendance ?) ; ses unités restent masquées." >&2
    fi
fi

if [ "$failures" -gt 0 ]; then
    echo "Contrôle des services entrants : $failures écart(s) dans $root" >&2
    exit 1
fi
echo "Contrôle des services entrants : conforme ($root)"
