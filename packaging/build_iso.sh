#!/usr/bin/env bash
# Construit l'ISO live de My_OS à partir du profil overlay packaging/archiso/.
#
# Stratégie (cf. packaging/README.md) : on DÉRIVE du profil `releng` fourni par
# archiso (base Arch à jour : kernel, mkinitcpio, bootloaders, pacman.conf), puis
# on applique l'overlay My_OS (profiledef, paquets, airootfs) et on active les
# services. On ne maintient ainsi aucune configuration de bootloader à la main.
#
# PRÉREQUIS : hôte Arch Linux, paquet `archiso` installé. Depuis archiso 91, un
# utilisateur normal suffit : mkarchiso passe par des espaces de noms utilisateur
# (plages de l'utilisateur dans /etc/subuid et /etc/subgid) et déconseille root.
# Avec un archiso plus ancien, exécution en root (sudo). NE se construit PAS sous
# Windows ni en CI.
#
# ESPACE DISQUE : le répertoire de travail a besoin de ~15 Gio et NE doit PAS être
# sur un tmpfs (RAM). Défaut : /var/tmp (sur disque). Adaptez avec -w au besoin.
#
# PAQUETS FIGÉS : l'ISO est construite depuis un instantané daté de l'Arch Linux
# Archive (défaut : la veille, en UTC ; -s pour en choisir un), et le système live
# garde ce même instantané comme miroir. Les bases pacman synchronisées au
# démarrage correspondent donc exactement aux paquets installés : `pacman -S`
# fonctionne en live sans mise à jour partielle, quel que soit l'âge de l'ISO.
#
# Usage :  ./packaging/build_iso.sh [-o REP_SORTIE] [-w REP_TRAVAIL] [-s AAAA/MM/JJ]
#          (précédé de sudo avec un archiso antérieur à la version 91)
set -euo pipefail

RELENG="/usr/share/archiso/configs/releng"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
OVERLAY="$SCRIPT_DIR/archiso"
# Contrôle « aucun service entrant » (profil avant le build, puis image construite).
VERIFY="$SCRIPT_DIR/verify_iso_services.sh"
OUTDIR="$SCRIPT_DIR/out"
# Parent du répertoire de travail temporaire. /var/tmp est sur disque (contrairement
# à /tmp, souvent un tmpfs en RAM trop petit pour une ISO desktop → 'No space left').
WORKPARENT="/var/tmp"
ARCHIVE_URL="https://archive.archlinux.org/repos"
SNAPSHOT=""
# Première version d'archiso dont mkarchiso fonctionne sans root.
ARCHISO_ROOTLESS_MIN=91

usage() {
    echo "Usage : $0 [-o REP_SORTIE] [-w REP_TRAVAIL] [-s AAAA/MM/JJ]" >&2
    echo "  (en root avec sudo si archiso est antérieur à la version $ARCHISO_ROOTLESS_MIN)" >&2
    echo "  -o REP_SORTIE   répertoire de sortie de l'ISO (défaut : $OUTDIR)" >&2
    echo "  -w REP_TRAVAIL  parent du répertoire de travail, ~15 Gio requis," >&2
    echo "                  JAMAIS un tmpfs (défaut : $WORKPARENT)" >&2
    echo "  -s AAAA/MM/JJ   instantané de l'Arch Linux Archive (défaut : la veille, UTC)" >&2
}

while getopts ":o:w:s:h" opt; do
    case "$opt" in
        o) OUTDIR="$OPTARG" ;;
        w) WORKPARENT="$OPTARG" ;;
        s) SNAPSHOT="$OPTARG" ;;
        h) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done

die() {
    echo "Erreur : $*" >&2
    exit 1
}

ROOTLESS=0
[ "$(id -u)" -eq 0 ] || ROOTLESS=1

# --- Vérifications de l'environnement -----------------------------------------
command -v mkarchiso >/dev/null 2>&1 || die "mkarchiso introuvable — installez 'archiso' (pacman -S archiso)"
if [ "$ROOTLESS" -eq 1 ]; then
    # Sans root : archiso récent, et plages d'identifiants subordonnés pour les
    # utilisateurs des paquets installés dans l'image (pacstrap -N, unshare).
    archiso_version="$(pacman -Q archiso 2>/dev/null | awk '{print $2}' || true)"
    if [ -z "$archiso_version" ] \
        || [ "$(vercmp "$archiso_version" "$ARCHISO_ROOTLESS_MIN")" -lt 0 ]; then
        die "archiso ${archiso_version:-de version inconnue} : sans root, archiso ≥ $ARCHISO_ROOTLESS_MIN est requis ; sinon : sudo $0"
    fi
    me="$(id -un)"
    for file in /etc/subuid /etc/subgid; do
        grep -qE "^($me|$(id -u)):" "$file" 2>/dev/null \
            || die "aucune plage pour $me dans $file (sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $me), ou bien : sudo $0"
    done
    # Essai de l'espace de noms de mkarchiso avant le long build : newuidmap et
    # newgidmap doivent garder leurs capacités (perdues par certaines images, WSL).
    unshare --map-auto --map-root-user -- true 2>/dev/null \
        || die "espace de noms utilisateur impossible (unshare --map-auto) : newuidmap et newgidmap ont-ils leurs capacités ? (getcap /usr/bin/newuidmap) ; sinon : sudo $0"
fi
[ -d "$RELENG" ] || die "profil releng introuvable dans $RELENG — installez 'archiso'"
[ -f "$OVERLAY/profiledef.sh" ] || die "overlay introuvable : $OVERLAY/profiledef.sh"
[ -f "$VERIFY" ] || die "script de contrôle introuvable : $VERIFY"
# Le contrôle de l'image construite interroge systemd (systemctl --root).
command -v systemctl >/dev/null 2>&1 || die "systemctl introuvable — le contrôle de l'image en a besoin"
command -v curl >/dev/null 2>&1 || die "curl introuvable — installez 'curl'"

# Instantané de l'Arch Linux Archive : la veille par défaut (celui du jour peut
# être encore incomplet). Vérifié AVANT le long build.
SNAPSHOT="${SNAPSHOT:-$(date -u -d yesterday +%Y/%m/%d)}"
[[ "$SNAPSHOT" =~ ^[0-9]{4}/[0-9]{2}/[0-9]{2}$ ]] || die "instantané invalide : $SNAPSHOT (attendu AAAA/MM/JJ)"
curl -fsI --max-time 30 "$ARCHIVE_URL/$SNAPSHOT/core/os/x86_64/core.db" >/dev/null \
    || die "instantané $SNAPSHOT introuvable sur $ARCHIVE_URL (réseau ? date ?)"

# Répertoire de travail sur disque (cf. WORKPARENT). Avertit si l'espace semble
# insuffisant (une ISO desktop demande ~15 Gio d'espace de travail).
mkdir -p "$WORKPARENT"
avail_gib="$(df -Pk "$WORKPARENT" | awk 'NR==2 {printf "%d", $4 / 1024 / 1024}')"
if [ "${avail_gib:-0}" -lt 15 ]; then
    echo "Attention : ~${avail_gib:-0} Gio libres sur $WORKPARENT ; une ISO desktop" >&2
    echo "  demande ~15 Gio. En cas d'echec 'No space left on device', pointez -w" >&2
    echo "  vers un disque plus grand (ex. -w /mnt/build)." >&2
fi

WORK="$(mktemp -d -p "$WORKPARENT" myos-iso.XXXXXX)"
PROFILE="$WORK/profile"
cleanup() {
    # Sans root, l'image contient des fichiers d'identifiants subordonnés : seul un
    # espace de noms comme celui de mkarchiso peut les supprimer.
    if [ "$ROOTLESS" -eq 1 ]; then
        unshare --map-auto --map-root-user -- rm -rf -- "$WORK" 2>/dev/null \
            || rm -rf -- "$WORK"
    else
        rm -rf -- "$WORK"
    fi
}
trap cleanup EXIT

echo ">> Dérivation du profil releng → $PROFILE"
mkdir -p "$PROFILE"
cp -a "$RELENG/." "$PROFILE/"

echo ">> Application de l'overlay My_OS (profiledef + airootfs + fond du menu BIOS)"
cp -a "$OVERLAY/profiledef.sh" "$PROFILE/profiledef.sh"
cp -aT "$OVERLAY/airootfs" "$PROFILE/airootfs"
cp -a "$OVERLAY/syslinux/." "$PROFILE/syslinux/"

echo ">> Menus de démarrage aux couleurs de My_OS"
# releng affiche « Arch Linux install medium » (et le logo Arch en BIOS) dans les
# trois chargeurs : syslinux (BIOS), systemd-boot (UEFI) et GRUB (loopback, Ventoy).
find "$PROFILE/syslinux" "$PROFILE/efiboot" "$PROFILE/grub" -type f \
    \( -name '*.cfg' -o -name '*.conf' \) -exec sed -i \
    -e 's/It allows you to install Arch Linux or perform system maintenance with speech feedback\./It runs My_OS from memory, with speech feedback; nothing is written to the disk./' \
    -e 's/It allows you to install Arch Linux or perform system maintenance\./It runs My_OS from memory; nothing is written to the disk./' \
    -e 's/Boot the Arch Linux \(install\|live\) medium/Boot My_OS live/' \
    -e 's/Arch Linux \(install\|live\) medium/My_OS live/g' \
    -e 's/^MENU TITLE Arch Linux$/MENU TITLE My_OS/' {} +
if grep -rqE "Arch Linux (install|live) medium|install Arch Linux" \
    "$PROFILE/syslinux" "$PROFILE/efiboot" "$PROFILE/grub"; then
    die "menus de démarrage : libellés Arch Linux non remplacés (releng a changé ?)"
fi

echo ">> Fusion de la liste de paquets (releng + ajouts My_OS, sans cloud-init)"
merged="$WORK/packages.x86_64"
# Union triée, commentaires et lignes vides retirés (mkarchiso les ignore).
# cloud-init (releng) est RETIRÉ : il configure le système, root compris, depuis le
# premier disque étiqueté CIDATA présent au démarrage ; My_OS n'en a aucun usage.
# openssh reste : gcr (donc gnome-keyring) en dépend, et le client ssh sert ; c'est
# son SERVEUR qui est coupé plus bas (« Aucun service entrant »).
grep -vhE '^[[:space:]]*(#|$)' \
    "$PROFILE/packages.x86_64" "$OVERLAY/packages.x86_64" \
    | sort -u | grep -vxF 'cloud-init' > "$merged"
mv "$merged" "$PROFILE/packages.x86_64"
if grep -qxF 'cloud-init' "$PROFILE/packages.x86_64"; then
    die "liste de paquets : cloud-init n'a pas été retiré"
fi

echo ">> Paquets figés sur l'instantané Arch Linux Archive du $SNAPSHOT"
# Build (pacman.conf du profil, lu par mkarchiso) ET système live (miroir installé
# au démarrage par myos-prepare) sur le même instantané : cf. en-tête du script.
snapshot_server="Server = $ARCHIVE_URL/$SNAPSHOT/\$repo/os/\$arch"
sed -i "s|^Include = /etc/pacman.d/mirrorlist\$|$snapshot_server|" "$PROFILE/pacman.conf"
if grep -q '^Include = /etc/pacman.d/mirrorlist' "$PROFILE/pacman.conf" \
    || ! grep -qF "$snapshot_server" "$PROFILE/pacman.conf"; then
    die "pacman.conf du profil : redirection vers l'instantané impossible"
fi
mkdir -p "$PROFILE/airootfs/etc/myos"
printf '# Miroir figé de cette ISO My_OS (instantané %s, build_iso.sh -s).\n%s\n' \
    "$SNAPSHOT" "$snapshot_server" > "$PROFILE/airootfs/etc/myos/mirrorlist"

echo ">> Espace d'écriture live (cowspace) : 50 % de la RAM"
# Défaut archiso : 256 Mio, saturés par le venv puis le `ollama pull` (~3,3 Go) du
# 1er run. tmpfs n'occupe que ce qui est écrit ; 50 % laisse la RAM nécessaire au
# chargement du modèle. Paramètre ajouté à toutes les entrées de boot de releng.
grep -rlZ 'archisobasedir=' "$PROFILE/syslinux" "$PROFILE/efiboot" "$PROFILE/grub" 2>/dev/null \
    | xargs -0 -r sed -i '/archisobasedir=/ s/$/ cow_spacesize=50%/'

echo ">> Aucun accès SSH automatique (systemd.ssh_auto=no sur chaque entrée de démarrage)"
# Dès que le binaire sshd existe, systemd-ssh-generator ouvre de lui-même un accès
# SSH sur une socket Unix locale et, dans une VM, sur AF_VSOCK (port 22, joignable
# par l'hyperviseur). systemd.ssh_auto=no les coupe (man systemd-ssh-generator,
# systemd ≥ 256) ; ces sockets sont en plus masquées plus bas, pour le cas où
# quelqu'un démarre avec une autre ligne de commande.
boot_dirs=("$PROFILE/syslinux" "$PROFILE/efiboot" "$PROFILE/grub")
grep -rlZ 'archisobasedir=' "${boot_dirs[@]}" 2>/dev/null \
    | xargs -0 -r sed -i '/archisobasedir=/ s/$/ systemd.ssh_auto=no/'
if ! grep -rq 'archisobasedir=' "${boot_dirs[@]}" \
    || grep -rh 'archisobasedir=' "${boot_dirs[@]}" | grep -qv 'systemd\.ssh_auto=no'; then
    die "entrées de démarrage : systemd.ssh_auto=no n'a pas pu être posé partout (releng a changé ?)"
fi

echo ">> Copie des sources de My_OS → airootfs/opt/my_os"
dest="$PROFILE/airootfs/opt/my_os"
mkdir -p "$dest"
if git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    # Export propre du contenu suivi par git (exclut .git, venv, data/*.db…).
    git -C "$REPO_ROOT" archive --format=tar HEAD | tar -x -C "$dest"
else
    cp -a "$REPO_ROOT/." "$dest/"
    rm -rf "$dest/.git" "$dest/.venv" "$dest/packaging/out"
fi
# Backend local Ollama sur l'ISO (le modèle est tiré au 1er run) ; config.yaml
# versionné garde le stub, pratique en dev. config.local.yaml le surcharge.
printf 'model:\n  backend: ollama\n' > "$dest/config.local.yaml"

echo ">> Activation des services (symlinks systemd dans l'image)"
sysdir="$PROFILE/airootfs/etc/systemd/system"
mkdir -p "$sysdir/multi-user.target.wants"
# Cible graphique par défaut + gestionnaire d'affichage = LightDM.
ln -sf /usr/lib/systemd/system/graphical.target "$sysdir/default.target"
ln -sf /usr/lib/systemd/system/lightdm.service "$sysdir/display-manager.service"
# Services système (liens potentiellement « pendants » au build : leurs cibles
# n'existent qu'une fois les paquets installés par mkarchiso — c'est attendu).
for unit in NetworkManager.service ollama.service; do
    ln -sf "/usr/lib/systemd/system/$unit" "$sysdir/multi-user.target.wants/$unit"
done
# Réseau géré par NetworkManager SEUL : releng active systemd-networkd et iwd, qui
# configureraient les mêmes interfaces en parallèle (double DHCP, conflit Wi-Fi
# avec le wpa_supplicant de NetworkManager). networkd est MASQUÉ (et non juste
# désactivé) : les presets systemd le réactivent à l'installation des paquets.
rm -f "$sysdir/multi-user.target.wants/iwd.service" \
    "$sysdir/multi-user.target.wants/systemd-networkd.service" \
    "$sysdir/sockets.target.wants/systemd-networkd.socket" \
    "$sysdir/network-online.target.wants/systemd-networkd-wait-online.service" \
    "$sysdir/dbus-org.freedesktop.network1.service"
for unit in systemd-networkd.service systemd-networkd.socket \
    systemd-networkd-varlink.socket systemd-networkd-varlink-metrics.socket \
    systemd-networkd-resolve-hook.socket systemd-networkd-wait-online.service; do
    ln -sf /dev/null "$sysdir/$unit"
done
# Services My_OS (fichiers réguliers déjà présents dans l'image).
for unit in myos-prepare.service myos-pacman-sync.service; do
    ln -sf "/etc/systemd/system/$unit" "$sysdir/multi-user.target.wants/$unit"
done

echo ">> Aucun service entrant (serveur SSH, cloud-init, LLMNR et mDNS de releng retirés)"
# releng est un support d'installation à distance : il active un serveur SSH qui
# accepte les mots de passe, root compris (sshd_config.d/10-archiso.conf). Avec
# l'utilisateur live de My_OS (mot de passe documenté, sudo) et sans pare-feu, cela
# donnait root à tout le réseau local une minute après l'allumage (ISO v1.0 à v1.10 ;
# docs/SECURITY.md §5). Le serveur est MASQUÉ, comme networkd (un simple retrait du
# lien ne résiste pas aux presets systemd), avec les sockets de systemd-ssh-generator
# et les unités de cloud-init. La liste des unités masquées est celle que
# verify_iso_services.sh contrôle : la garder identique des deux côtés.
rm -f "$sysdir/multi-user.target.wants/sshd.service" \
    "$PROFILE/airootfs/etc/ssh/sshd_config.d/10-archiso.conf"
rm -rf "$sysdir/cloud-init.target.wants"
for unit in sshd.service sshd.socket \
    sshd-unix-local.socket sshd-vsock.socket sshd-unix-export.socket \
    cloud-init-local.service cloud-init-main.service cloud-init-network.service \
    cloud-config.service cloud-final.service cloud-init.target; do
    ln -sf /dev/null "$sysdir/$unit"
done
# systemd-resolved reste le résolveur du live (NetworkManager y dépose le DNS), mais
# sans répondeur LLMNR ni mDNS : releng pose « MulticastDNS=yes », et LLMNR est actif
# par défaut. L'overlay apporte resolved.conf.d/90-myos.conf (les deux à « no »).
rm -f "$PROFILE/airootfs/etc/systemd/resolved.conf.d/archiso.conf"
# choose-mirror (paramètre « mirror= » du noyau) remplacerait le miroir figé de l'ISO.
rm -f "$sysdir/multi-user.target.wants/choose-mirror.service"
# Contrôle du profil avant le long build ; l'image construite est contrôlée à la fin.
bash "$VERIFY" "$PROFILE/airootfs" \
    || die "profil : un service entrant de releng est encore activé (cf. les écarts ci-dessus)"

echo ">> Construction de l'ISO (mkarchiso) — cela peut être long"
# L'ISO sort d'abord dans le répertoire de travail : elle n'arrive dans $OUTDIR
# qu'une fois l'image contrôlée (une ISO non conforme ne doit pas pouvoir servir).
mkdir -p "$OUTDIR" "$WORK/out"
mkarchiso -v -w "$WORK/build" -o "$WORK/out" "$PROFILE"

echo ">> Contrôle de l'image construite : aucun service entrant"
# Sur l'image, pas seulement sur le profil : l'installation des paquets (presets
# systemd, scripts d'installation) peut réactiver une unité, comme networkd.
image_root="$WORK/build/x86_64/airootfs"
[ -d "$image_root/etc/systemd/system" ] \
    || die "image construite introuvable dans $image_root (mkarchiso a changé ?) : ISO non contrôlée, non livrée"
bash "$VERIFY" --image "$image_root" \
    || die "image construite : un service entrant est activé (cf. les écarts ci-dessus) ; ISO non livrée"
mv -- "$WORK/out"/* "$OUTDIR"/

echo ">> Terminé (paquets : instantané $SNAPSHOT). ISO disponible dans : $OUTDIR"
ls -1sh "$OUTDIR"/*.iso 2>/dev/null || true
