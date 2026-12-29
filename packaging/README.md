# 📦 Packaging — ISO live de My_OS (archiso)

Ce dossier produit une **ISO live bootable** de My_OS, dérivée du profil `releng`
d'[archiso](https://wiki.archlinux.org/title/Archiso).

> **Le build ne se fait PAS sous Windows ni en CI.** Il requiert un hôte **Arch
> Linux** avec le paquet `archiso`, et `mkarchiso` doit tourner en **root**. Le
> profil, les scripts et cette doc sont livrés ; **le build et le boot réels sont
> une étape manuelle en VM** (cf. plus bas).

---

## 1 · Décisions de packaging (et pourquoi)

| Sujet | Choix | Raison |
|-------|-------|--------|
| **Base** | dérivée de `releng` (overlay) | kernel, `mkinitcpio`, bootloaders et `pacman.conf` restent ceux, à jour, d'archiso ; aucune config bootloader maintenue à la main. |
| **Compositeur** | **Xfce / X11** | chemin **nominal** pleinement supporté (le port Wayland reste expérimental, cf. §5). Robuste pour une première ISO. |
| **Modèle local** | **téléchargé au 1er boot** (`ollama pull qwen3.5:4b`) | ISO légère ; reste *local et privé* à l'usage. Compromis : **réseau requis au 1er démarrage**. Alternative « modèle embarqué » (ISO lourde, hors-ligne) : cf. §6. |
| **Contexte du modèle** | **8 bits** (`OLLAMA_KV_CACHE_TYPE=q8_0`, drop-in systemd du service `ollama`) | deux fois moins de mémoire pour la même fenêtre ; mêmes outils choisis et même vitesse, mesurés en VM sur Ollama 0.40.6, revérifiés sur 0.40.15, 0.40.16, 0.40.17, 0.40.18, 0.40.21, 0.40.22, 0.40.24 puis 0.40.26 (décembre 2026 : cache toujours chargé en 8 bits, mêmes outils choisis). Exige la flash attention, qu'Ollama active seul (ne pas poser `OLLAMA_FLASH_ATTENTION=0`). |
| **Ollama en local seul** | `OLLAMA_NO_CLOUD=1` (même drop-in) | sans lui, Ollama contacte ollama.com au démarrage puis toutes les 4 h (recommandations de modèles, cache des modèles cloud). Le téléchargement du modèle au 1er boot reste possible ; seuls les modèles cloud et la recherche web d'Ollama, inutilisés par My_OS, sont coupés. |
| **Carte graphique** | **Vulkan** (`ollama-vulkan` + pilotes Mesa `vulkan-radeon`, `vulkan-intel`, `vulkan-nouveau`) | le paquet `ollama` seul n'a que des backends processeur. Avec Vulkan, une carte dédiée AMD, Intel ou NVIDIA (Turing et suivantes, via NVK) fait tourner le modèle, sinon le processeur prend le relais. ~120 Mio installés, contre 1 Gio pour CUDA et 3 Gio pour ROCm, laissés hors de l'ISO. |
| **Dépendances Python** | venv `--system-site-packages` au 1er boot | les paquets système (`pyside6`, `python-dbus`, `python-gobject`, le SDK du mode cloud `python-anthropic`…) viennent de pacman, figés sur l'instantané ; seul le **PyPI-only** (`pynput`, `ollama`) passe par `pip`. |
| **Utilisateur** | `myos`, **non-root**, créé au 1er boot | le daemon ne tourne **jamais** en root (cf. [SECURITY.md](../docs/SECURITY.md) menace 3). Élévation ponctuelle via polkit/`pkexec`. |
| **Autologin** | LightDM → session Xfce de `myos` | démo immédiate ; le service utilisateur `myosd` et le popup démarrent dans la session. |
| **Langue** | aucune locale posée → bureau **et My_OS en anglais** | My_OS suit la langue du système (français seulement si la session est en français) ; le bouton 🌐 du popup le passe en français en un clic, choix mémorisé. |
| **Dépôts pacman** | **instantané daté** de l'[Arch Linux Archive](https://wiki.archlinux.org/title/Arch_Linux_Archive) (build ET live) | mkarchiso retire les bases pacman de l'image ; elles sont resynchronisées au démarrage **sur le même instantané que le build**, donc cohérentes avec les paquets installés : `pacman -S` marche en live sans mise à jour partielle, quel que soit l'âge de l'ISO. Compromis : pas de mises à jour en live, et l'Archive est plus lente qu'un miroir. |

Mot de passe par défaut de l'utilisateur live : **`myos`** (défini par
`myos-prepare`). **À changer pour tout usage réel** (`passwd` une fois connecté).

---

## 2 · Structure du profil

```
packaging/
├── build_iso.sh              # dérive releng + overlay + active les services + mkarchiso
├── verify_iso_services.sh    # contrôle « aucun service entrant » (profil, puis image construite)
├── README.md                 # ce fichier
└── archiso/
    ├── profiledef.sh         # métadonnées ISO + permissions des fichiers My_OS
    ├── packages.x86_64       # AJOUTS de paquets (fusionnés avec releng au build)
    ├── syslinux/splash.png   # fond du menu de démarrage BIOS (aux couleurs de My_OS)
    └── airootfs/             # fichiers déposés dans le système live
        ├── etc/motd                                  # message d'accueil
        ├── etc/lightdm/lightdm.conf.d/…              # autologin → Xfce
        ├── etc/sudoers.d/10-myos-wheel               # wheel admin (polkit reste la voie d'élévation)
        ├── etc/systemd/system/myos-prepare.service   # crée l'utilisateur au 1er boot
        ├── etc/systemd/system/myos-pacman-sync.service  # resynchronise les bases pacman
        ├── etc/systemd/system/ollama.service.d/10-myos.conf  # Ollama : contexte du modèle en 8 bits
        ├── etc/systemd/resolved.conf.d/90-myos.conf  # ni LLMNR ni mDNS sur le réseau local
        ├── etc/skel/.xprofile                        # init session : firstrun + redémarre myosd
        ├── etc/skel/.config/autostart/…              # autostart du popup résident
        ├── etc/skel/.config/systemd/user/myosd.service  # service UTILISATEUR (ISO)
        ├── usr/local/bin/myos-daemon|popup           # lanceurs (venv utilisateur)
        ├── usr/local/bin/myos-prepare                # utilisateur + miroir figé (1er boot)
        ├── usr/local/bin/myos-pacman-sync            # pacman -Sy sur l'instantané (réessaie)
        ├── usr/local/bin/myos-user-firstrun          # venv + deps + pull modèle (1er run)
        └── opt/my_os/                                # code (copié par build_iso.sh)
```

`etc/myos/mirrorlist` (instantané choisi) n'est pas versionné : `build_iso.sh` le
génère dans l'image.

**Activation des services.** `build_iso.sh` crée les symlinks systemd dans
l'image (`default.target` → `graphical.target`, `display-manager.service` →
LightDM, `NetworkManager`, `ollama`, `myos-prepare`, `myos-pacman-sync`). Ces
symlinks ne sont pas versionnés (ils seraient peu fiables depuis Windows et
« pendants » tant que les paquets ne sont pas installés) : ils sont posés au build,
sur l'hôte Arch.

**Services de `releng` retirés : aucun service entrant.** `releng` est le support
d'installation d'Arch : il sert à installer une machine à distance, et active pour cela
des services dont un bureau live n'a pas l'usage. Jusqu'à la v1.10, l'ISO les gardait,
serveur SSH compris (cf. [SECURITY.md](../docs/SECURITY.md) §5.2). `build_iso.sh` les
retire depuis la v1.11 :

| Hérité de `releng` | Ce que fait `build_iso.sh` | Pourquoi |
|---|---|---|
| `sshd.service` activé, `sshd_config.d/10-archiso.conf` (mots de passe et root acceptés) | lien retiré, `sshd.service` et `sshd.socket` **masqués**, fichier supprimé | avec l'utilisateur live (mot de passe documenté, `sudo`), le serveur donnait root au réseau local |
| sockets de `systemd-ssh-generator` (Unix locale, AF_VSOCK dans une VM) | `systemd.ssh_auto=no` sur chaque entrée de démarrage, sockets **masquées** | systemd les ouvre seul dès que le binaire `sshd` existe |
| cloud-init (paquet et unités) | paquet retiré de la liste, unités **masquées** | il configure le système, root compris, depuis tout disque étiqueté `CIDATA` |
| `resolved.conf.d/archiso.conf` (`MulticastDNS=yes`), LLMNR par défaut | fichier supprimé, `90-myos.conf` : `LLMNR=no`, `MulticastDNS=no` | pas de répondeur de noms sur le réseau local |
| `choose-mirror.service` | lien retiré | il remplacerait le miroir figé de l'ISO |
| `systemd-networkd`, `iwd` | liens retirés, networkd masqué | réseau par NetworkManager seul |

Le paquet `openssh` reste dans l'image : `gcr` (donc gnome-keyring, qui garde la clé
API) en dépend, et le client `ssh` sert. Le gabarit `sshd@.service` n'est pas masqué :
il ne démarre que par une socket, et il n'en reste aucune.

**Gardés**, parce qu'ils servent au live et n'écoutent pas le réseau : `pacman-init`
(trousseau de pacman, donc la vérification des signatures), l'horloge
(`systemd-timesyncd`), la synthèse vocale de l'entrée « speech » du menu
(`livecd-talk`), ModemManager (clés 4G par NetworkManager), `pcscd` (exigé par
`wpa_supplicant`), et les agents de VM (`vboxservice`, `vmtoolsd`, `hv_*`), inactifs
hors de leur hyperviseur.

**Contrôle.** `verify_iso_services.sh` vérifie tout cela deux fois : sur le profil
avant `mkarchiso`, puis sur **l'image construite** avec `systemctl --root=… is-enabled`
(réponse attendue : `masked` ou `not-found`), parce que l'installation des paquets
peut réactiver une unité par les presets systemd. L'ISO n'arrive dans le répertoire de
sortie qu'après ce contrôle ; s'il échoue, le build s'arrête et ne livre rien.

**Chaîne de démarrage (1er boot).**
1. `myos-prepare.service` crée l'utilisateur non-root `myos` **avant** l'autologin et
   installe le miroir pacman figé ; `myos-pacman-sync.service` synchronise ensuite les
   bases en arrière-plan dès que le réseau répond (sans retarder la session).
2. LightDM ouvre automatiquement une session **Xfce** pour `myos`.
3. `~/.xprofile` importe `DISPLAY`/`XAUTHORITY` dans systemd `--user`, lance
   `myos-user-firstrun`, puis **redémarre** `myosd.service` (`restart`, pas `start`) :
   après une reconnexion en moins de ~10 s, le gestionnaire systemd utilisateur survit,
   et le myosd de la session précédente avec lui, son raccourci resté sur l'ancien
   serveur X ; un `start` ne ferait rien. Le script crée le venv et rend
   aussitôt la main ; en tâche de fond, il installe les dépendances `pip` (nouveaux
   essais tant que le réseau manque, avec un avis du bureau), démarre lui-même `myosd`
   une fois qu'elles sont là, puis télécharge le modèle (jusqu'à 5 essais espacés).
   Avant, `myosd.service` ne démarre pas (`ConditionPathExists` sur le marqueur
   `~/.local/share/my_os/.firstrun-done`) au lieu de planter en boucle.
4. L'autostart XDG lance le popup résident. Raccourci : **Ctrl+Alt+Espace**.

> ⏱️ **Au 1er boot, la session s'ouvre tout de suite**, mais My_OS n'est prêt qu'une
> fois ses dépendances installées (quelques secondes en ligne), et le modèle local
> qu'une fois téléchargé (plusieurs minutes). Les démarrages suivants sont immédiats.

---

## 3 · Construire l'ISO (hôte Arch)

> **Prérequis d'espace disque.** Le répertoire de travail a besoin de **~15 Gio** et
> **ne doit pas être sur un tmpfs** (le `/tmp` d'Arch est souvent en RAM → erreur
> `No space left on device` à l'étape ESP/FAT). `build_iso.sh` place donc son travail
> sous **`/var/tmp`** (sur disque) par défaut ; utilisez `-w REP` pour cibler un autre
> disque. Prévoyez aussi ~2 Gio pour l'ISO de sortie.

```bash
# 1) Système à jour AVANT d'installer des paquets (sinon 404 sur des versions
#    périmées de la base pacman) :
sudo pacman -Syu

# 2) Installer archiso (shellcheck est OPTIONNEL — juste pour linter les scripts,
#    il tire toute la chaîne Haskell ; les scripts passent déjà bash -n / sh -n) :
sudo pacman -S archiso

# 3) Depuis la racine du dépôt My_OS, en utilisateur normal (archiso ≥ 91) :
./packaging/build_iso.sh                 # ISO dans packaging/out/
./packaging/build_iso.sh -o /mnt/iso     # répertoire de sortie explicite
./packaging/build_iso.sh -w /mnt/build   # répertoire de travail sur un gros disque
./packaging/build_iso.sh -s 2026/12/28   # instantané de l'Archive (défaut : la veille)
```

Depuis archiso 91, mkarchiso construit sans root (espaces de noms utilisateur) et
déconseille de le lancer en root via `sudo` : il faut seulement que l'utilisateur ait
ses plages d'identifiants dans `/etc/subuid` et `/etc/subgid` (`useradd` les crée
d'office ; sinon `sudo usermod --add-subuids 100000-165535 --add-subgids
100000-165535 $USER`). Avec un archiso plus ancien, `build_iso.sh` le dit et demande
`sudo` ; en root, il fonctionne comme avant.

Les paquets de l'ISO viennent de l'**instantané** `-s` de l'Arch Linux Archive (la
veille par défaut, vérifié avant le build). Le même instantané devient le miroir du
système live, ce qui garde les bases pacman cohérentes avec les paquets installés.

`build_iso.sh` exporte le code suivi par git (`git archive HEAD`) : **buildez
depuis un commit propre** (les modifications non committées ne sont pas incluses).

### Linter les scripts (recommandé avant build)
```bash
shellcheck packaging/build_iso.sh packaging/archiso/profiledef.sh \
           packaging/archiso/airootfs/usr/local/bin/* \
           packaging/archiso/airootfs/etc/skel/.xprofile
```

---

## 4 · Tester l'ISO en VM

```bash
# UEFI (OVMF requis : pacman -S edk2-ovmf) :
qemu-system-x86_64 -enable-kvm -m 4096 -smp 2 \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/x64/OVMF_CODE.4m.fd \
  -cdrom packaging/out/my_os-*.iso

# BIOS (legacy) :
qemu-system-x86_64 -enable-kvm -m 4096 -smp 2 -cdrom packaging/out/my_os-*.iso
```

Donnez à la VM **assez de RAM** (≥ 4 Go ; ≥ 12 Go pour le modèle local, cf. §5) et
un **accès réseau** (1er boot). Pour reproduire une clé USB plutôt qu'un CD, attachez
l'ISO comme disque USB (`-drive if=none,id=cle,format=raw,file=…iso -device qemu-xhci
-device usb-storage,drive=cle`). Pour une vraie clé : cf.
[INSTALLATION.md §5](../docs/INSTALLATION.md) (Ventoy ou Rufus en mode DD). À
vérifier au boot :
1. Menu de démarrage « My_OS live », puis autologin vers Xfce, utilisateur `myos`
   (non-root : `whoami` → `myos`).
2. Fin du 1er run : dépendances (`~/.local/share/my_os/firstrun.log`, essais datés,
   puis `.firstrun-done` et `myosd` actif), puis `ollama pull` (`model-pull.log`, où
   chaque essai est daté, et `model-pull.status`, qui passe de `pulling` à `done`).
3. **Ctrl+Alt+Espace** ouvre le popup, centré et au-dessus de tout, en anglais ; le
   bouton 🌐 de sa barre de titre le passe en français.
4. Une requête simple (« liste mon dossier home ») fonctionne en local.
5. Une action sensible déclenche bien une **confirmation** (polkit pour l'élévation).
6. Contexte du modèle en 8 bits : après une requête,
   `journalctl -u ollama | grep "K (q8_0)"` affiche la taille du cache.
7. Sur un PC avec carte graphique : `vulkaninfo --summary` la liste, et après une
   requête `ollama ps` affiche `100% GPU` dans la colonne PROCESSOR.

---

## 5 · Limites & honnêteté

- **Wayland reste expérimental.** L'ISO démarre en **Xfce/X11** (nominal). Les
  paquets Wayland (`qt6-wayland`, `layer-shell-qt`) sont inclus pour
  *expérimenter* une session Wayland, mais le raccourci global (portal
  `GlobalShortcuts`) et le popup overlay (`layer-shell`) dépendent du compositeur
  (cf. [INTERFACES.md §9](../docs/INTERFACES.md)). Aucun support Wayland n'est promis sur l'ISO.
- **Noms de paquets** : valables sur Arch fin 2026 ; à vérifier contre les dépôts
  courants au moment du build (`pacman -Si <pkg>`).
- **Build et boot validés en VM** (QEMU/KVM, BIOS et UEFI, octobre 2026) : autologin,
  1er run, raccourci → popup, confirmations niveaux 1/2, blocklist, élévation polkit
  (`pacman -S`), réglages et processus, avec le modèle local. Pas encore validé sur
  matériel réel (rétroéclairage, Wi-Fi physique, cartes son).
- **Carte graphique non éprouvée sur matériel réel.** Validé en VM : sans GPU, Ollama
  reste sur le processeur, sans erreur ni ralentissement ; avec un pilote Vulkan
  logiciel forcé (lavapipe), le modèle est chargé en entier sur le périphérique
  Vulkan, flash attention et contexte en 8 bits compris, et répond juste. Ollama écarte
  par défaut les GPU intégrés (`OLLAMA_IGPU_ENABLE=1` pour les essayer, plus rapides
  ou plus lents que le processeur selon la machine). Les cartes NVIDIA antérieures à
  Turing (GTX 10xx et avant) n'ont pas de pilote NVK : modèle sur le processeur, sauf à
  installer sur disque le pilote propriétaire et `ollama-cuda`.
- **Paquets figés** sur l'instantané du build : pas de mises à jour de sécurité en
  live (`update_system` n'a rien à installer), et l'Archive est plus lente qu'un
  miroir. Reconstruire l'ISO pour la rafraîchir.
- **1er boot en ligne** : les dépendances `pip` et le modèle viennent du réseau. Tant
  que les dépendances manquent, `myosd` ne tourne pas et le raccourci n'ouvre rien.
  La tâche de fond de `myos-user-firstrun` attend alors que NetworkManager annonce une
  connexion (30 s au premier essai, 5 min ensuite ; `nm-online` rend la main dès
  qu'elle arrive) et réessaie **tant que la session dure** (en live, il n'y a pas
  d'autre session pour le faire) ; réseau annoncé mais `pip` en échec (portail captif,
  PyPI injoignable) : nouvel essai après 30 s, 1, 2, 4 min, puis toutes les 5 min. Un
  **avis du bureau**, dans la langue de My_OS, le dit (« My_OS n'est pas encore
  prêt ») et reste affiché jusqu'à ce que « My_OS est prêt » le remplace, une fois
  `myosd` démarré. Chaque essai et sa cause sont datés dans
  `~/.local/share/my_os/firstrun.log`. Sur l'ISO, LightDM arrête à la fin d'une
  session tout son groupe de processus, tâche de fond comprise (vu en VM) : la session
  suivante relance la sienne, avis compris. Si une tâche survit à sa session (autre
  gestionnaire d'affichage), le verrou `firstrun.lock` évite une seconde installation :
  la nouvelle session remontre seulement l'avis, que la première tâche remplacera par
  « prêt ».
  Le téléchargement du modèle, en tâche de fond, fait jusqu'à **5 essais**, espacés de
  30 s, 1, 2 puis 4 min (7 min 30 d'attente au plus) ; avant chacun, il attend jusqu'à
  1 min que NetworkManager annonce une connexion, et s'arrête si le modèle est déjà là
  (tiré à la main entre-temps). L'espace libre n'est vérifié qu'avant le premier essai :
  un essai suivant reprend les fichiers partiels du précédent (vérifié en VM : reprise à
  15 % d'un fichier interrompu) ; un modèle déjà là est noté téléchargé sans cette
  vérification, et une place inconnue (`df` en échec) n'empêche pas d'essayer. Chaque
  essai et sa cause d'échec sont datés dans `model-pull.log`. Tant que le modèle
  manque, le popup dit pourquoi (il se télécharge encore ou attend un nouvel essai, les
  essais ont échoué ou ont été interrompus, la place manque) et donne la commande
  `ollama pull qwen3.5:4b` : il lit l'état que le script note dans `model-pull.status`
  (cf. [INTERFACES.md](../docs/INTERFACES.md) §6.5). Lancée pendant le téléchargement,
  la commande suit le même téléchargement (Ollama ne télécharge chaque fichier qu'une
  fois) et en montre la progression. À la session suivante, un téléchargement qui n'a
  pas abouti (essais épuisés, place manquante, tâche interrompue par la fin de la
  session, ou jamais lancé : l'état `pending` est noté avant le marqueur des
  dépendances) est relancé ; jamais celui d'un modèle déjà téléchargé puis retiré.
- **RAM en live** : tout ce qui est écrit vit en RAM (cowspace, fixé à **50 % de la
  RAM** par `build_iso.sh`). Le modèle (~3,3 Go) n'est tiré que s'il reste ≥ 4 Gio
  libres, soit **≥ 12 Go de RAM** pour le modèle local en live ; en dessous, le pull
  est ignoré, la raison est écrite dans `model-pull.log` et le popup le signale.
- **Mot de passe live connu** (`myos`) : acceptable pour une démo live, à changer
  pour un usage réel.

---

## 6 · Variante « modèle embarqué » (hors-ligne)

Pour une ISO utilisable **sans réseau** au 1er boot, embarquez le modèle dans
l'image (ISO nettement plus lourde, +~3 Go) :

1. Sur l'hôte de build, récupérez le modèle dans un dossier dédié :
   `OLLAMA_MODELS=/tmp/ollama-models ollama pull qwen3.5:4b`.
2. Copiez-le dans l'airootfs avant le build (ex. `airootfs/var/lib/ollama/`) et
   ajustez les permissions/propriétaire du service `ollama`.
3. Retirez le `ollama pull` de `myos-user-firstrun`.

Ce compromis (taille vs réseau) est laissé au choix de l'intégrateur ; le défaut
livré privilégie une **ISO légère**.

---

## 7 · Sécurité (rappel)

L'ISO ne déroge à aucun invariant (cf. [SECURITY.md](../docs/SECURITY.md)) :
daemon **non-root**, élévation ponctuelle via **polkit**, clé API cloud **jamais**
dans l'image (toujours via le trousseau `keyring`, saisie au runtime), IPC sur
**socket Unix locale**. Le confinement Wayland, quand il est disponible, est un
**plus** de sécurité, pas un prérequis.
