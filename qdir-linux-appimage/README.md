# QDir-Linux : construire l'AppImage

Un AppImage est un fichier unique, exécutable, qui embarque Python, Qt (PySide6) et
l'application. Rien à installer sur la machine cible.

## Trois façons de le construire

### 1. GitHub Actions (aucune machine Linux nécessaire)
1. Mettez le contenu de ce dossier dans un dépôt GitHub (`qdir_linux.py`, `appimage/`, `.github/`).
2. Onglet **Actions** → **Build AppImage** → **Run workflow**.
3. Téléchargez `QDir-Linux-x86_64` (et `-aarch64`) dans les *Artifacts* du run.
   Avec une étiquette `v1.0`, l'AppImage est aussi publiée dans les *Releases*.

### 2. Docker (depuis n'importe quelle distribution)
```bash
docker run --rm -v "$PWD":/src -w /src -e INSTALL_DEPS=1 ubuntu:22.04 \
    bash appimage/build_appimage.sh
sudo chown "$USER" QDir-Linux-*.AppImage
```

### 3. Directement sur Debian / Ubuntu
```bash
INSTALL_DEPS=1 ./appimage/build_appimage.sh
```
(Autre distribution : installez curl, tar, binutils et la bibliothèque `libxcb-cursor`
ainsi que les paquets xcb-util équivalents, puis lancez sans `INSTALL_DEPS`.)

Le script télécharge : Python portable (python-build-standalone), PySide6 (pip) et
appimagetool. Il faut donc un accès Internet pendant la construction. Résultat :
`QDir-Linux-x86_64.AppImage` (environ 100 Mo).

## Utilisation
```bash
chmod +x QDir-Linux-x86_64.AppImage
./QDir-Linux-x86_64.AppImage
```
Si le système n'a pas FUSE : `./QDir-Linux-x86_64.AppImage --appimage-extract-and-run`

## Compatibilité
- x86_64 et aarch64, distributions à glibc >= 2.28 : Debian 10+, Ubuntu 20.04+,
  Fedora 29+, RHEL/Alma/Rocky 8+, openSUSE Leap 15.1+, Arch, Mint, etc.
  (le script affiche la glibc réellement requise à la fin du test).
- Non supporté : Alpine / musl, systèmes 32 bits.
- Bibliothèques attendues sur la machine cible (présentes sur tout poste de travail) :
  libGL/libOpenGL, fontconfig, libxkbcommon, libdbus. X11 ou Wayland.
- Les icônes des menus viennent du thème d'icônes du système ; sans thème, les menus
  s'affichent sans icônes mais fonctionnent normalement.

## Options (variables d'environnement)
`ARCH`, `PY_SERIES` (3.12), `PYSIDE_SPEC` (`PySide6-Essentials>=6.5`), `PBS_URL`, `COMP`
(ex. `COMP=xz` pour un fichier plus petit), `OUT`.
