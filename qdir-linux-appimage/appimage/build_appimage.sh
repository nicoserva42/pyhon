#!/usr/bin/env bash
# =============================================================================
#  build_appimage.sh : construit QDir-Linux-<arch>.AppImage
#
#  Contenu de l'AppImage : un Python portable (python-build-standalone) + PySide6 (Qt 6)
#  + les bibliothèques xcb que Qt exige mais que toutes les distributions n'ont pas
#  + qdir_linux.py. Aucune installation n'est nécessaire sur la machine cible.
#
#  Usage :   ./appimage/build_appimage.sh
#            INSTALL_DEPS=1 ./appimage/build_appimage.sh     (Debian/Ubuntu : installe les outils)
#
#  Variables optionnelles :
#    ARCH         x86_64 (défaut sur PC) ou aarch64
#    PY_SERIES    version de Python embarquée (défaut 3.12)
#    PYSIDE_SPEC  paquet pip à installer (défaut "PySide6-Essentials>=6.5")
#    PBS_URL      URL directe d'une archive python-build-standalone "install_only.tar.gz"
#    COMP         compression squashfs (gzip, xz, zstd...) ; défaut : celle d'appimagetool
#    OUT          chemin du fichier produit
# =============================================================================
set -euo pipefail

APP_NAME="QDir-Linux"
APP_ID="qdir-linux"
PY_SERIES="${PY_SERIES:-3.12}"
PYSIDE_SPEC="${PYSIDE_SPEC:-PySide6-Essentials>=6.5}"
ARCH="${ARCH:-$(uname -m)}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$HERE/.." && pwd)"
WORK="${WORK:-$SRC_DIR/build}"
APPDIR="$WORK/AppDir"
OUT="${OUT:-$SRC_DIR/${APP_NAME}-${ARCH}.AppImage}"
PYBIN="$APPDIR/usr/python/bin/python3"

# Paquets Debian/Ubuntu fournissant les bibliothèques à embarquer (voir BUNDLE_LIBS)
XCB_PACKAGES="libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
libxcb-render-util0 libxcb-shape0 libxcb-sync1 libxcb-xfixes0 libxcb-xinerama0 \
libxcb-xinput0 libxcb-xkb1 libxcb-util1 libxkbcommon-x11-0"
# Bibliothèques runtime nécessaires seulement au test de démarrage sur la machine de build
TEST_PACKAGES="libgl1 libegl1 libopengl0 libfontconfig1 libfreetype6 libxkbcommon0 libdbus-1-3 libglib2.0-0"

# Bibliothèques copiées dans l'AppImage (Qt >= 6.5 exige libxcb-cursor, absente de beaucoup de distributions)
BUNDLE_LIBS="libxcb-cursor.so.0 libxcb-icccm.so.4 libxcb-image.so.0 libxcb-keysyms.so.1 \
libxcb-randr.so.0 libxcb-render-util.so.0 libxcb-shape.so.0 libxcb-sync.so.1 \
libxcb-xfixes.so.0 libxcb-xinerama.so.0 libxcb-xinput.so.0 libxcb-xkb.so.1 \
libxcb-util.so.1 libxkbcommon-x11.so.0"

log() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die() { printf '\033[1;31mErreur : %s\033[0m\n' "$*" >&2; exit 1; }
need() { for c in "$@"; do command -v "$c" >/dev/null 2>&1 || die "commande manquante : $c"; done; }

install_build_deps() {
  [ "${INSTALL_DEPS:-0}" = "1" ] || return 0
  command -v apt-get >/dev/null 2>&1 || die "INSTALL_DEPS=1 n'est géré que sur Debian/Ubuntu (apt-get)."
  local sudo=""
  [ "$(id -u)" = "0" ] || sudo="sudo"
  log "Installation des outils de construction (apt)"
  $sudo apt-get update
  # shellcheck disable=SC2086
  $sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    curl ca-certificates tar gzip xz-utils binutils coreutils sed grep gawk \
    $XCB_PACKAGES $TEST_PACKAGES
}

# ---- 1. Python portable ------------------------------------------------------
resolve_python_url() {
  if [ -n "${PBS_URL:-}" ]; then echo "$PBS_URL"; return; fi
  local base="https://github.com/astral-sh/python-build-standalone/releases"
  local tag series_re name
  # La page "latest" redirige vers .../tag/<TAG> : pas besoin de l'API GitHub (limitée en débit)
  tag=$(curl -fsSIL -o /dev/null -w '%{url_effective}' "$base/latest" | sed 's|.*/tag/||')
  [ -n "$tag" ] || die "Impossible de déterminer la dernière version de python-build-standalone (réseau ?). Indiquez PBS_URL."
  series_re=$(printf '%s' "$PY_SERIES" | sed 's/\./\\./g')
  name=$(curl -fsSL "$base/download/$tag/SHA256SUMS" | awk '{print $2}' | sed 's/^\*//' \
         | grep -E "^cpython-${series_re}\.[0-9]+\+${tag}-${ARCH}-unknown-linux-gnu-install_only\.tar\.gz$" \
         | sort -V | tail -1 || true)
  [ -n "$name" ] || die "Aucune archive Python ${PY_SERIES} pour ${ARCH} dans la version ${tag}. Indiquez PBS_URL=<url .tar.gz install_only>."
  echo "$base/download/$tag/${name//+/%2B}"
}

fetch_python() {
  local url
  url=$(resolve_python_url)
  echo "Téléchargement : $url"
  curl -fL --retry 3 -o "$WORK/python.tar.gz" "$url"
  tar -xzf "$WORK/python.tar.gz" -C "$WORK"          # crée "$WORK/python"
  mkdir -p "$APPDIR/usr"
  mv "$WORK/python" "$APPDIR/usr/python"
  rm -f "$WORK/python.tar.gz"
  [ -x "$PYBIN" ] || die "Python portable introuvable après extraction ($PYBIN)."
  "$PYBIN" --version
}

# ---- 2. PySide6 ------------------------------------------------------------------
install_python_deps() {
  rm -f "$APPDIR"/usr/python/lib/python3*/EXTERNALLY-MANAGED
  "$PYBIN" -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: "$PYSIDE_SPEC"
}

# ---- 3. Bibliothèques système à embarquer --------------------------------------------
find_lib() {  # $1 = nom de bibliothèque (soname) -> chemin sur cette machine
  local ldc
  ldc=$(command -v ldconfig 2>/dev/null || echo /sbin/ldconfig)
  { "$ldc" -p 2>/dev/null || true; } | grep -E 'x86-64|AArch64' \
    | awk -v n="$1" '$1 == n { print $NF; exit }' || true
}

bundle_system_libs() {
  mkdir -p "$APPDIR/usr/lib"
  local missing=() so p
  for so in $BUNDLE_LIBS; do
    p=$(find_lib "$so")
    if [ -n "$p" ]; then cp -L "$p" "$APPDIR/usr/lib/"; else missing+=("$so"); fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "Non embarquées (absentes de cette machine) : ${missing[*]}"
    # libxcb-cursor est indispensable à Qt >= 6.5 (sauf si la roue PySide6 l'embarque déjà)
    if printf '%s\n' "${missing[@]}" | grep -q 'libxcb-cursor' \
       && [ -z "$(find "$APPDIR/usr/python" -name 'libxcb-cursor*' -print -quit)" ]; then
      die "libxcb-cursor.so.0 introuvable. Installez-la (Debian/Ubuntu : apt install libxcb-cursor0) ou lancez avec INSTALL_DEPS=1."
    fi
  fi
}

# ---- 4. Application, lanceur, icône -------------------------------------------------------
install_app() {
  mkdir -p "$APPDIR/usr/share/$APP_ID" \
           "$APPDIR/usr/share/applications" \
           "$APPDIR/usr/share/icons/hicolor/256x256/apps"
  cp "$SRC_DIR/qdir_linux.py" "$APPDIR/usr/share/$APP_ID/"
  cp "$HERE/AppRun" "$APPDIR/AppRun" && chmod +x "$APPDIR/AppRun"
  cp "$HERE/$APP_ID.desktop" "$APPDIR/$APP_ID.desktop"
  cp "$HERE/$APP_ID.desktop" "$APPDIR/usr/share/applications/"
  cp "$HERE/$APP_ID.png" "$APPDIR/$APP_ID.png"
  cp "$HERE/$APP_ID.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/"
  ln -sf "$APP_ID.png" "$APPDIR/.DirIcon"
}

# ---- 5. Allègement + précompilation ---------------------------------------------------------
prune() {
  local py="$APPDIR/usr/python" sp
  rm -rf "$py/include" "$py/share"
  rm -rf "$py"/lib/python3*/{test,idlelib,turtledemo,ensurepip,tkinter,lib2to3}
  sp=$(echo "$py"/lib/python3*/site-packages)
  rm -rf "$sp/PySide6/Qt/qml" "$sp/PySide6/examples" "$sp/PySide6/include" \
         "$sp/PySide6/typesystems" "$sp/PySide6/glue" "$sp/PySide6/scripts"
  find "$sp/PySide6" -name '*.pyi' -delete
  find "$APPDIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  # Précompilation : l'image est en lecture seule, Python ne pourrait pas écrire ses .pyc
  "$PYBIN" -m compileall -q -j0 --invalidation-mode unchecked-hash \
      "$py/lib" "$APPDIR/usr/share/$APP_ID" >/dev/null || true
}

# ---- 6. Vérifications -----------------------------------------------------------------------------
smoke_test() {
  log "Test de démarrage de l'application (plate-forme Qt 'offscreen')"
  QT_QPA_PLATFORM=offscreen QDIR_SELFTEST=1 timeout 90 "$APPDIR/AppRun" \
    || die "L'application ne démarre pas depuis l'AppDir (voir les messages ci-dessus)."
  echo "OK : la fenêtre principale se construit et se ferme normalement."
}

report_glibc() {
  command -v objdump >/dev/null 2>&1 || return 0
  local v
  v=$(find "$APPDIR" -type f \( -name '*.so' -o -name '*.so.*' -o -path '*/python/bin/*' \) -print0 \
        | xargs -0 -n50 objdump -T 2>/dev/null | grep -o 'GLIBC_[0-9.]*' | sed 's/GLIBC_//' \
        | sort -uV | tail -1 || true)
  [ -z "$v" ] || echo "glibc minimale requise sur la machine cible : $v"
}

# ---- 7. Assemblage -------------------------------------------------------------------------------------
fetch_appimagetool() {
  local url="https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-${ARCH}.AppImage"
  curl -fL --retry 3 -o "$WORK/appimagetool.AppImage" "$url"
  chmod +x "$WORK/appimagetool.AppImage"
  # Extraction : évite d'avoir besoin de FUSE sur la machine de build (conteneurs, CI...)
  ( cd "$WORK" && ./appimagetool.AppImage --appimage-extract >/dev/null )
  APPIMAGETOOL="$WORK/squashfs-root/AppRun"
  [ -x "$APPIMAGETOOL" ] || die "appimagetool introuvable après extraction."
}

build_appimage() {
  rm -f "$OUT"
  # shellcheck disable=SC2086
  ARCH="$ARCH" "$APPIMAGETOOL" ${COMP:+--comp "$COMP"} "$APPDIR" "$OUT"
  chmod +x "$OUT"
}

main() {
  case "$ARCH" in x86_64|aarch64) ;; *) die "architecture non gérée : $ARCH (x86_64 ou aarch64)";; esac
  install_build_deps
  need curl tar sed grep awk
  rm -rf "$APPDIR"
  mkdir -p "$WORK" "$APPDIR"

  log "1/7  Python portable ${PY_SERIES} (${ARCH})";  fetch_python
  log "2/7  PySide6 (Qt 6)";                          install_python_deps
  log "3/7  Bibliothèques système (xcb)";             bundle_system_libs
  log "4/7  Application, lanceur, icône";             install_app
  log "5/7  Allègement et précompilation";            prune
  log "6/7  Vérifications";                           smoke_test; report_glibc
  log "7/7  Assemblage de l'AppImage";                fetch_appimagetool; build_appimage

  log "Terminé"
  ls -lh "$OUT"
  echo "Lancez-le avec :  chmod +x '$OUT' && '$OUT'"
}

# Permet de « sourcer » le script pour tester ses fonctions sans tout lancer
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
