#!/usr/bin/env python3
"""
QDir-Linux : gestionnaire de fichiers à 4 zones, façon Q-Dir.

- Arborescence des dossiers à gauche
- 4 zones indépendantes (grille 2x2), chacune avec ses propres onglets
- Tri par nom, date, taille ou type
- Glisser-déposer entre zones (et vers l'arborescence) :
    * relâché simple -> menu Déplacer / Copier / Annuler
    * Ctrl au relâché -> copie directe ; Maj au relâché -> déplacement direct
- Copies/déplacements en arrière-plan avec barre de progression et bouton Annuler
- Menu Édition : Annuler / Rétablir (copie, déplacement, renommage, corbeille, création),
  Couper, Copier, Coller, Renommer, Dupliquer, Corbeille, Supprimer, Créer nouveau, Sélection
- Clic gauche : ouvre l'élément (dossier = navigation, fichier = application par défaut)
  (Ctrl/Maj + clic pour sélectionner plusieurs éléments)
- Clic droit : menu contextuel façon Dolphin (Ouvrir avec, Couper/Copier/Coller,
  Renommer, Corbeille, Supprimer, Créer nouveau, Propriétés, terminal...)

Dépendance : pip install PySide6
Lancement  : python3 qdir_linux.py
"""
import errno
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from urllib.parse import unquote

from PySide6.QtCore import (
    QDir, QFile, QItemSelectionModel, QMimeData, QMimeDatabase, QModelIndex,
    QObject, QRect, Qt, QThread, QTimer, QUrl, Signal, Slot,
)
from PySide6.QtGui import (
    QAction, QActionGroup, QColor, QCursor, QDesktopServices, QIcon,
    QKeySequence, QPainter, QPalette, QPen, QShortcut,
)

try:  # Qt 6 : QFileSystemModel est dans QtGui
    from PySide6.QtGui import QFileSystemModel
except ImportError:  # Qt 5 / anciennes versions
    from PySide6.QtWidgets import QFileSystemModel

from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QProgressDialog, QSplitter,
    QTabWidget, QToolBar, QToolButton, QTreeView, QVBoxLayout, QWidget,
)

# Colonnes de QFileSystemModel : 0 = Nom, 1 = Taille, 2 = Type, 3 = Date de modification
SORT_CHOICES = [
    ("Nom", 0),
    ("Date de modification", 3),
    ("Taille", 1),
    ("Type", 2),
]


# --------------------------------------------------------------------------- #
#  Utilitaires
# --------------------------------------------------------------------------- #
def dir_filter(show_hidden: bool):
    flags = QDir.AllEntries | QDir.NoDotAndDotDot
    if show_hidden:
        flags |= QDir.Hidden
    return flags


def human_size(n: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or unit == "To":
            return f"{n:.0f} {unit}" if unit == "o" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def unique_path(folder: str, name: str, taken=()) -> str:
    """Renvoie un chemin libre : 'nom (1).ext', 'nom (2).ext', ..."""
    target = os.path.join(folder, name)
    if not os.path.lexists(target) and target not in taken:
        return target
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        candidate = os.path.join(folder, f"{stem} ({n}){ext}")
        if not os.path.lexists(candidate) and candidate not in taken:
            return candidate
        n += 1


def themed_icon(name: str) -> QIcon:
    if not name:
        return QIcon()
    if os.path.isabs(name):
        return QIcon(name)
    return QIcon.fromTheme(name)


def add_action(menu: QMenu, icon: str, text: str, slot, enabled: bool = True) -> QAction:
    act = QAction(themed_icon(icon), text, menu)
    act.setEnabled(enabled)
    act.triggered.connect(lambda checked=False: slot())
    menu.addAction(act)
    return act


# --- Presse-papiers (compatible Dolphin / Nautilus) ---------------------------
def clipboard_set(paths, cut: bool):
    md = QMimeData()
    urls = [QUrl.fromLocalFile(p) for p in paths]
    md.setUrls(urls)
    uris = "\n".join(u.toString() for u in urls)
    md.setData("x-special/gnome-copied-files",
               (("cut" if cut else "copy") + "\n" + uris).encode())
    if cut:
        md.setData("application/x-kde-cutselection", b"1")
    QApplication.clipboard().setMimeData(md)


def clipboard_get():
    md = QApplication.clipboard().mimeData()
    if md is None or not md.hasUrls():
        return [], False
    paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
    cut = bytes(md.data("application/x-kde-cutselection").data()) == b"1"
    if not cut:
        cut = bytes(md.data("x-special/gnome-copied-files").data()).startswith(b"cut")
    return paths, cut


# --- Applications .desktop ("Ouvrir avec") -----------------------------------
def _desktop_dirs():
    dirs = [os.path.expanduser("~/.local/share/applications")]
    xdg = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    dirs += [os.path.join(d, "applications") for d in xdg.split(":") if d]
    return dirs


def _parse_desktop(entry: str):
    """Lit un fichier .desktop -> (nom, commande, icône) ou None."""
    for d in _desktop_dirs():
        path = os.path.join(d, entry)
        if not os.path.isfile(path):
            continue
        name = exec_line = icon = ""
        in_main = False
        hidden = False
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("["):
                        in_main = line == "[Desktop Entry]"
                    elif in_main and line.startswith("Name=") and not name:
                        name = line[5:]
                    elif in_main and line.startswith("Exec=") and not exec_line:
                        exec_line = line[5:]
                    elif in_main and line.startswith("Icon=") and not icon:
                        icon = line[5:]
                    elif in_main and line in ("NoDisplay=true", "Hidden=true"):
                        hidden = True
        except OSError:
            continue
        if name and exec_line and not hidden:
            return name, exec_line, icon
    return None


def apps_for_mime(mime: str, limit: int = 12):
    entries = []
    for d in _desktop_dirs():
        try:
            with open(os.path.join(d, "mimeinfo.cache"), encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith(mime + "="):
                        for e in line.strip().split("=", 1)[1].split(";"):
                            if e and e not in entries:
                                entries.append(e)
        except OSError:
            continue
    apps = []
    for e in entries:
        info = _parse_desktop(e)
        if info:
            apps.append(info)
        if len(apps) >= limit:
            break
    return apps


def run_detached(cmd, cwd=None):
    try:
        subprocess.Popen(cmd, cwd=cwd, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, ValueError):
        return False


def launch_desktop_exec(exec_line: str, paths):
    """Lance une commande Exec= d'un .desktop en remplaçant %f %F %u %U."""
    try:
        args = shlex.split(exec_line)
    except ValueError:
        return

    def build(files):
        out = []
        for a in args:
            if a in ("%f", "%u"):
                out += files[:1]
            elif a in ("%F", "%U"):
                out += files
            else:
                a = re.sub(r"%[fFuUdDnNickvm]", "", a.replace("%%", "\0")).replace("\0", "%")
                if a:
                    out.append(a)
        return out

    if any(a in ("%F", "%U") for a in args):
        run_detached(build(list(paths)))
    else:
        for p in paths:
            run_detached(build([p]))


TERMINALS = [
    ("konsole", ["--workdir", "{d}"]),
    ("gnome-terminal", ["--working-directory={d}"]),
    ("xfce4-terminal", ["--working-directory={d}"]),
    ("mate-terminal", ["--working-directory={d}"]),
    ("tilix", ["--working-directory={d}"]),
    ("alacritty", ["--working-directory", "{d}"]),
    ("kitty", ["--directory", "{d}"]),
    ("x-terminal-emulator", []),
]


def open_terminal(folder: str):
    for prog, args in TERMINALS:
        if shutil.which(prog):
            run_detached([prog] + [a.format(d=folder) for a in args], cwd=folder)
            return
    QMessageBox.information(None, "Terminal", "Aucun émulateur de terminal trouvé.")


# --------------------------------------------------------------------------- #
#  Corbeille (norme freedesktop)
# --------------------------------------------------------------------------- #
def find_trash_entry(original: str):
    """Retrouve dans ~/.local/share/Trash le fichier qui vient d'y être placé."""
    base = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                        "Trash")
    info_dir = os.path.join(base, "info")
    best, best_time = None, -1.0
    try:
        names = os.listdir(info_dir)
    except OSError:
        return None
    for n in names:
        if not n.endswith(".trashinfo"):
            continue
        info = os.path.join(info_dir, n)
        try:
            with open(info, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("Path="):
                        if unquote(line[5:].strip()) == original:
                            t = os.path.getmtime(info)
                            if t > best_time:
                                best, best_time = n[:-len(".trashinfo")], t
                        break
        except OSError:
            continue
    if best:
        candidate = os.path.join(base, "files", best)
        if os.path.lexists(candidate):
            return candidate
    return None


def trash_path(path: str):
    """Met à la corbeille -> (succès, chemin dans la corbeille ou None si introuvable)."""
    result = QFile.moveToTrash(path)
    ok = result[0] if isinstance(result, tuple) else bool(result)
    return (True, find_trash_entry(path)) if ok else (False, None)


def restore_from_trash(trashed: str, original: str):
    os.makedirs(os.path.dirname(original), exist_ok=True)
    shutil.move(trashed, original)
    info = os.path.join(os.path.dirname(os.path.dirname(trashed)), "info",
                        os.path.basename(trashed) + ".trashinfo")
    try:
        os.remove(info)
    except OSError:
        pass


def report(parent, errors):
    if errors:
        QMessageBox.warning(parent, "Erreur", "\n".join(errors))


# --------------------------------------------------------------------------- #
#  Copie / déplacement en arrière-plan, avec progression
# --------------------------------------------------------------------------- #
CHUNK = 1024 * 1024


class Cancelled(Exception):
    pass


class TransferWorker(QThread):
    """Copie ou déplace une liste de couples (source, destination_exacte)."""
    progress = Signal(int, str)  # (millièmes, nom du fichier en cours)

    def __init__(self, items, move: bool, parent=None):
        super().__init__(parent)
        self.items = items
        self.move = move
        self.done_pairs = []
        self.errors = []
        self.cancelled = False
        self._cancel = False
        self._total = 1
        self._done = 0
        self._last_value = -1
        self._name = ""

    def cancel(self):
        self._cancel = True

    # --- utilitaires ------------------------------------------------------------
    def _advance(self, n: int):
        self._done += n
        value = min(1000, self._done * 1000 // self._total)
        if value != self._last_value:
            self._last_value = value
            self.progress.emit(value, self._name)

    def _size(self, path: str) -> int:
        if self._cancel:
            raise Cancelled
        try:
            st = os.lstat(path)
        except OSError:
            return 1
        if stat.S_ISDIR(st.st_mode):
            total = 1
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        total += self._size(entry.path)
            except OSError:
                pass
            return total
        return st.st_size + 1

    def _copy(self, src: str, dst: str):
        if self._cancel:
            raise Cancelled
        st = os.lstat(src)
        if stat.S_ISLNK(st.st_mode):
            os.symlink(os.readlink(src), dst)
        elif stat.S_ISDIR(st.st_mode):
            os.mkdir(dst)
            with os.scandir(src) as it:
                entries = list(it)
            for entry in entries:
                self._copy(entry.path, os.path.join(dst, entry.name))
            try:
                shutil.copystat(src, dst)
            except OSError:
                pass
        elif stat.S_ISREG(st.st_mode):
            self._name = os.path.basename(src)
            with open(src, "rb") as fin, open(dst, "wb") as fout:
                while True:
                    if self._cancel:
                        raise Cancelled
                    buf = fin.read(CHUNK)
                    if not buf:
                        break
                    fout.write(buf)
                    self._advance(len(buf))
            try:
                shutil.copystat(src, dst)
            except OSError:
                pass
        self._advance(1)  # fichiers spéciaux (sockets, tubes...) : ignorés

    @staticmethod
    def _remove(path: str):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    @classmethod
    def _cleanup(cls, path: str):
        try:
            cls._remove(path)
        except OSError:
            pass

    # --- exécution --------------------------------------------------------------------
    def run(self):
        pending = []
        try:
            for src, dst in self.items:
                if self._cancel:
                    raise Cancelled
                name = os.path.basename(src)
                if os.path.lexists(dst):
                    self.errors.append(f"« {os.path.basename(dst)} » existe déjà à destination")
                    continue
                if not os.path.lexists(src):
                    self.errors.append(f"« {name} » n'existe plus")
                    continue
                if self.move:  # déplacement instantané si même disque
                    try:
                        os.rename(src, dst)
                        self.done_pairs.append((src, dst))
                        continue
                    except OSError as e:
                        if e.errno != errno.EXDEV:
                            self.errors.append(f"{name} : {e.strerror or e}")
                            continue
                pending.append((src, dst))

            self._total = max(1, sum(self._size(src) for src, _ in pending))
            for src, dst in pending:
                if self._cancel:
                    raise Cancelled
                name = os.path.basename(src)
                self._name = name
                self.progress.emit(max(self._last_value, 0), name)
                try:
                    self._copy(src, dst)
                except Cancelled:
                    self._cleanup(dst)
                    raise
                except (OSError, shutil.Error) as e:
                    self._cleanup(dst)
                    self.errors.append(f"{name} : {e}")
                    continue
                if self.move:
                    try:
                        self._remove(src)
                    except OSError as e:
                        self.errors.append(f"{name} : copié, mais la source n'a pas pu être supprimée ({e})")
                        continue
                self.done_pairs.append((src, dst))
        except Cancelled:
            self.cancelled = True


ACTIVE_JOBS = []


class TransferJob(QObject):
    """Associe un TransferWorker à une fenêtre de progression (dans le thread principal)."""

    def __init__(self, parent_widget, items, move: bool, on_done):
        super().__init__()
        self.window = parent_widget.window() if parent_widget is not None else None
        self.on_done = on_done
        self.verb = "Déplacement de" if move else "Copie de"
        self.cancelled = False
        self.worker = TransferWorker(items, move)

        self.dialog = QProgressDialog("", "Annuler", 0, 1000, self.window)
        label = QLabel()
        label.setTextFormat(Qt.PlainText)  # noms de fichiers affichés tels quels
        self.dialog.setLabel(label)
        self.dialog.setLabelText("Préparation…")
        self.dialog.setWindowTitle("Déplacement en cours" if move else "Copie en cours")
        self.dialog.setWindowModality(Qt.NonModal)
        self.dialog.setMinimumDuration(400)  # pas de fenêtre pour les opérations rapides
        self.dialog.setMinimumWidth(440)

        self.worker.progress.connect(self._on_progress)
        self.worker.finished.connect(self._on_finished)
        self.dialog.canceled.connect(self._on_cancel)

    def start(self):
        ACTIVE_JOBS.append(self)
        self.dialog.setValue(0)
        self.worker.start()

    @Slot(int, str)
    def _on_progress(self, value, name):
        if self.cancelled:
            return
        self.dialog.setLabelText(f"{self.verb} « {name} »" if name else "Préparation…")
        self.dialog.setValue(value)

    @Slot()
    def _on_cancel(self):
        self.cancelled = True
        self.worker.cancel()

    @Slot()
    def _on_finished(self):
        if self in ACTIVE_JOBS:
            ACTIVE_JOBS.remove(self)
        self.dialog.reset()
        self.dialog.deleteLater()
        w = self.worker
        if self.on_done:
            self.on_done(list(w.done_pairs), list(w.errors), w.cancelled)
        report(self.window, w.errors)
        w.deleteLater()
        self.deleteLater()


def run_transfer(parent, items, move: bool, on_done=None):
    """Lance la copie/le déplacement en arrière-plan. on_done(paires_faites, erreurs, annulé)."""
    if not items:
        if on_done:
            on_done([], [], False)
        return
    TransferJob(parent, items, move, on_done).start()


def plan_items(paths, dest: str, move: bool):
    """Prépare les couples (source, destination libre) et les erreurs évidentes."""
    dest = os.path.normpath(dest)
    items, errors, taken = [], [], set()
    for src in paths:
        src_norm = os.path.normpath(src)
        name = os.path.basename(src_norm)
        if not os.path.lexists(src_norm):
            continue
        if move and os.path.dirname(src_norm) == dest:
            continue  # déjà dans ce dossier
        if (os.path.isdir(src_norm) and not os.path.islink(src_norm)
                and (dest == src_norm or dest.startswith(src_norm + os.sep))):
            errors.append(f"{name} : impossible de copier un dossier dans lui-même")
            continue
        target = unique_path(dest, name, taken)
        taken.add(target)
        items.append((src_norm, target))
    return items, errors


def transfer_paths(parent, paths, dest: str, move: bool):
    """Copie ou déplace `paths` dans `dest`, avec progression et possibilité d'annuler."""
    items, errors = plan_items(paths, dest, move)
    report(parent, errors)

    def done(pairs, errs, cancelled):
        if pairs:
            UNDO.push(TransferOp(pairs, move))

    run_transfer(parent, items, move, done)


def handle_drop(parent, paths, dest: str, mode: str = "ask"):
    """Au relâché : copie directe (Ctrl), déplacement direct (Maj) ou menu au curseur."""
    def go():
        if mode in ("copy", "move"):
            transfer_paths(parent, paths, dest, move=(mode == "move"))
            return
        folder = os.path.basename(dest.rstrip("/")) or "/"
        what = (os.path.basename(paths[0].rstrip("/")) if len(paths) == 1
                else f"{len(paths)} éléments")
        menu = QMenu(parent)
        menu.addSection(f"{what} → {folder}".replace("&", "&&"))
        add_action(menu, "go-jump", "Déplacer ici",
                   lambda: transfer_paths(parent, paths, dest, move=True))
        add_action(menu, "edit-copy", "Copier ici",
                   lambda: transfer_paths(parent, paths, dest, move=False))
        menu.addSeparator()
        add_action(menu, "dialog-cancel", "Annuler", lambda: None)
        menu.exec(QCursor.pos())
        menu.deleteLater()

    # Différé : on laisse d'abord l'opération de glisser-déposer se terminer.
    QTimer.singleShot(0, go)


# --------------------------------------------------------------------------- #
#  Annuler / Rétablir
# --------------------------------------------------------------------------- #
def _names(paths):
    names = [os.path.basename(p.rstrip("/")) for p in paths]
    return f"« {names[0]} »" if len(names) == 1 else f"{len(names)} éléments"


class FileOp:
    """Opération annulable. undo()/redo() appellent done(ok) quand elles ont terminé."""
    label = ""

    def undo(self, parent, done):
        done(False)

    def redo(self, parent, done):
        done(False)


class TransferOp(FileOp):
    def __init__(self, pairs, move: bool):
        self.pairs, self.move = pairs, move
        self.label = ("Déplacement de " if move else "Copie de ") + _names([d for _, d in pairs])

    def undo(self, parent, done):
        if self.move:  # on remet chaque élément à sa place d'origine
            run_transfer(parent, [(d, s) for s, d in self.pairs], True,
                         lambda pairs, errs, canc: done(not errs and not canc))
            return
        errors = []  # annuler une copie = mettre les copies à la corbeille
        for _, dst in self.pairs:
            if os.path.lexists(dst) and not trash_path(dst)[0]:
                errors.append(f"« {os.path.basename(dst)} » : impossible de le mettre à la corbeille")
        report(parent, errors)
        done(not errors)

    def redo(self, parent, done):
        run_transfer(parent, self.pairs, self.move,
                     lambda pairs, errs, canc: done(not errs and not canc))


class RenameOp(FileOp):
    def __init__(self, old: str, new: str):
        self.old, self.new = old, new
        self.label = f"Renommage de « {os.path.basename(old)} » en « {os.path.basename(new)} »"

    @staticmethod
    def _rename(parent, src, dst, done):
        try:
            if os.path.lexists(dst):
                raise FileExistsError(f"« {os.path.basename(dst)} » existe déjà.")
            os.rename(src, dst)
        except OSError as e:
            report(parent, [str(e)])
            done(False)
            return
        done(True)

    def undo(self, parent, done):
        self._rename(parent, self.new, self.old, done)

    def redo(self, parent, done):
        self._rename(parent, self.old, self.new, done)


class TrashOp(FileOp):
    def __init__(self, entries):
        self.entries = entries  # liste de [chemin d'origine, chemin dans la corbeille ou None]
        self.label = "Mise à la corbeille de " + _names([e[0] for e in entries])

    def undo(self, parent, done):
        errors = []
        for orig, trashed in self.entries:
            name = os.path.basename(orig)
            if not trashed or not os.path.lexists(trashed):
                errors.append(f"« {name} » : restauration impossible, utilisez la corbeille du système")
            elif os.path.lexists(orig):
                errors.append(f"« {name} » existe déjà à son emplacement d'origine")
            else:
                try:
                    restore_from_trash(trashed, orig)
                except (OSError, shutil.Error) as e:
                    errors.append(f"« {name} » : {e}")
        report(parent, errors)
        done(not errors)

    def redo(self, parent, done):
        errors = []
        for entry in self.entries:
            ok, trashed = trash_path(entry[0])
            if ok:
                entry[1] = trashed
            else:
                errors.append(f"« {os.path.basename(entry[0])} » : impossible de le mettre à la corbeille")
        report(parent, errors)
        done(not errors)


class CreateOp(FileOp):
    def __init__(self, path: str, is_dir: bool):
        self.path, self.is_dir = path, is_dir
        self.label = f"Création de « {os.path.basename(path)} »"

    def undo(self, parent, done):
        if os.path.lexists(self.path) and not trash_path(self.path)[0]:
            report(parent, [f"« {os.path.basename(self.path)} » : impossible de le mettre à la corbeille"])
            done(False)
            return
        done(True)

    def redo(self, parent, done):
        try:
            if os.path.lexists(self.path):
                raise FileExistsError(f"« {os.path.basename(self.path)} » existe déjà.")
            if self.is_dir:
                os.mkdir(self.path)
            else:
                open(self.path, "x").close()
        except OSError as e:
            report(parent, [str(e)])
            done(False)
            return
        done(True)


class UndoManager(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.undo_stack, self.redo_stack, self.busy = [], [], False

    def push(self, op: FileOp):
        self.undo_stack.append(op)
        del self.undo_stack[:-50]  # on garde les 50 dernières opérations
        self.redo_stack.clear()
        self.changed.emit()

    def undo(self, parent):
        self._run(parent, self.undo_stack, self.redo_stack, undo=True)

    def redo(self, parent):
        self._run(parent, self.redo_stack, self.undo_stack, undo=False)

    def _run(self, parent, source, target, undo: bool):
        if self.busy or not source:
            return
        op = source[-1]
        self.busy = True

        def finished(ok: bool):
            self.busy = False
            if source and source[-1] is op:
                source.pop()  # en cas d'échec, l'opération est abandonnée
            if ok:
                target.append(op)
            self.changed.emit()

        (op.undo if undo else op.redo)(parent, finished)


UNDO = UndoManager()


# --------------------------------------------------------------------------- #
#  Vues : cibles de dépôt, puis liste de fichiers (clic gauche = ouvrir)
# --------------------------------------------------------------------------- #
class DropTreeView(QTreeView):
    """QTreeView qui accepte le dépôt de fichiers et émet pathsDropped(chemins, dossier)."""
    pathsDropped = Signal(object, str, str)  # (chemins, dossier cible, mode : ask/copy/move)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._hint = None  # rectangle (coordonnées viewport) de la cible surlignée

    def default_drop_dir(self) -> str:
        """Dossier cible quand on dépose hors d'un dossier ('' = dépôt refusé)."""
        return ""

    @staticmethod
    def _dragged_paths(event):
        return [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]

    @staticmethod
    def _drop_mode(event) -> str:
        """Ctrl au relâché = copie directe, Maj = déplacement direct, sinon menu."""
        try:
            mods = event.modifiers()
        except AttributeError:  # repli si l'événement n'expose pas les modificateurs
            mods = QApplication.keyboardModifiers()
        ctrl, shift = bool(mods & Qt.ControlModifier), bool(mods & Qt.ShiftModifier)
        if ctrl and not shift:
            return "copy"
        if shift and not ctrl:
            return "move"
        return "ask"

    def _target_info(self, event):
        """-> (dossier cible, rectangle à surligner) ou ('', None)."""
        pos = event.position().toPoint()
        dragged = {os.path.normpath(p) for p in self._dragged_paths(event)}
        idx = self.indexAt(pos)
        if idx.isValid():
            idx0 = idx.siblingAtColumn(0)
            path = self.model().filePath(idx0)
            # Un dossier ne peut pas être déposé sur lui-même
            if self.model().isDir(idx0) and os.path.normpath(path) not in dragged:
                r = self.visualRect(idx0)
                return path, QRect(0, r.top(), self.viewport().width(), r.height())
        default = self.default_drop_dir()
        if default:
            return default, self.viewport().rect()
        return "", None

    def _set_hint(self, rect):
        if rect != self._hint:
            self._hint = rect
            self.viewport().update()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        # Défilement automatique près des bords
        y, h, sb = event.position().toPoint().y(), self.viewport().height(), self.verticalScrollBar()
        if y < 24:
            sb.setValue(sb.value() - sb.singleStep())
        elif y > h - 24:
            sb.setValue(sb.value() + sb.singleStep())

        target, rect = self._target_info(event)
        if not target:
            self._set_hint(None)
            event.ignore()
            return
        self._set_hint(rect)
        # Simple retour visuel (curseur) ; le vrai déplacement est fait par nos soins.
        event.setDropAction(Qt.MoveAction if self._drop_mode(event) == "move" else Qt.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event):
        self._set_hint(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        target, _ = self._target_info(event)
        paths = self._dragged_paths(event)
        mode = self._drop_mode(event)
        self._set_hint(None)
        if not target or not paths:
            event.ignore()
            return
        # CopyAction : ainsi la vue source ne supprime jamais elle-même les fichiers.
        # Le déplacement éventuel est fait par handle_drop() après le choix de l'utilisateur.
        event.setDropAction(Qt.CopyAction)
        event.accept()
        self.pathsDropped.emit(paths, target, mode)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._hint is not None:
            painter = QPainter(self.viewport())
            color = self.palette().color(QPalette.Highlight)
            fill = QColor(color)
            fill.setAlpha(45)
            painter.setPen(QPen(color, 2))
            painter.setBrush(fill)
            painter.drawRect(self._hint.adjusted(1, 1, -1, -1))
            painter.end()


class FileView(DropTreeView):
    itemClicked = Signal(QModelIndex)  # clic gauche simple (sans Ctrl/Maj) sur un élément

    def __init__(self, parent=None):
        super().__init__(parent)
        self._press_path = ""
        self._press_pos = None

    def default_drop_dir(self) -> str:
        return self.model().filePath(self.rootIndex())  # dossier affiché

    def startDrag(self, supportedActions):
        self._press_path = ""  # un glisser ne doit jamais compter comme un clic
        super().startDrag(supportedActions)

    def mousePressEvent(self, event):
        self._press_path = ""
        self._press_pos = event.position().toPoint()
        if event.button() == Qt.LeftButton:
            idx = self.indexAt(self._press_pos)
            if idx.isValid():
                self._press_path = self.model().filePath(idx)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # Le 1er clic a déjà ouvert l'élément : on évite une 2e ouverture.
        self._press_path = ""
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        path = self.model().filePath(idx) if idx.isValid() else ""
        plain = not (event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier))
        moved = (self._press_pos is not None and
                 (pos - self._press_pos).manhattanLength() > QApplication.startDragDistance())
        super().mouseReleaseEvent(event)
        if (event.button() == Qt.LeftButton and plain and not moved
                and path and path == self._press_path):
            self._press_path = ""
            self.itemClicked.emit(idx)


# --------------------------------------------------------------------------- #
#  Un onglet = un explorateur de fichiers
# --------------------------------------------------------------------------- #
class FileTab(QWidget):
    pathChanged = Signal(str)
    newTabRequested = Signal(str)

    def __init__(self, path: str, show_hidden: bool = False, parent=None):
        super().__init__(parent)
        self.path = ""
        self.history: list[str] = []

        # --- Barre de navigation -------------------------------------------
        self.back_btn = QToolButton(text="◀")
        self.back_btn.setToolTip("Précédent")
        self.up_btn = QToolButton(text="▲")
        self.up_btn.setToolTip("Dossier parent")
        self.path_edit = QLineEdit()
        self.sort_combo = QComboBox()
        for label, col in SORT_CHOICES:
            self.sort_combo.addItem(label, col)
        self.sort_combo.setToolTip("Trier par")
        self.order_btn = QToolButton(text="↑")
        self.order_btn.setToolTip("Inverser l'ordre de tri")

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(2)
        for w in (self.back_btn, self.up_btn):
            bar.addWidget(w)
        bar.addWidget(self.path_edit, 1)
        bar.addWidget(self.sort_combo)
        bar.addWidget(self.order_btn)

        # --- Modèle + vue ----------------------------------------------------
        self.model = QFileSystemModel(self)
        self.model.setReadOnly(False)  # nécessaire pour renommer
        self.model.fileRenamed.connect(self._on_renamed)
        self.model.setFilter(dir_filter(show_hidden))
        self.view = FileView()
        self.view.setModel(self.model)
        self.view.setRootIsDecorated(False)
        self.view.setItemsExpandable(False)
        self.view.setAlternatingRowColors(True)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setUniformRowHeights(True)
        self.view.setSortingEnabled(True)
        self.view.sortByColumn(0, Qt.AscendingOrder)
        self.view.setColumnWidth(0, 260)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.setDragEnabled(True)
        self.view.setDragDropMode(QAbstractItemView.DragDrop)
        self.view.setDefaultDropAction(Qt.CopyAction)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)
        layout.addLayout(bar)
        layout.addWidget(self.view, 1)

        # --- Signaux -----------------------------------------------------------
        self.back_btn.clicked.connect(self.go_back)
        self.up_btn.clicked.connect(self.go_up)
        self.path_edit.returnPressed.connect(lambda: self.navigate(self.path_edit.text()))
        self.view.itemClicked.connect(lambda idx: self.open_paths([self.model.filePath(idx)]))
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.pathsDropped.connect(
            lambda paths, dest, mode: handle_drop(self, paths, dest, mode))
        self.sort_combo.currentIndexChanged.connect(self._sort_from_combo)
        self.order_btn.clicked.connect(self._toggle_order)
        self.view.header().sortIndicatorChanged.connect(self._sync_sort_widgets)

        # --- Raccourcis clavier (actifs quand la vue a le focus) --------------
        # (Copier/Couper/Coller/Renommer/Suppr... sont gérés par le menu Édition de la fenêtre.)
        for seq, slot in [
            ("Return", self.open_selected), ("Enter", self.open_selected),
            ("Backspace", self.go_up),
        ]:
            sc = QShortcut(QKeySequence(seq), self.view)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(slot)

        self.navigate(path)

    # --- Navigation ------------------------------------------------------------
    def navigate(self, path: str, record: bool = True):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            self.path_edit.setText(self.path)
            return
        if not os.access(path, os.R_OK | os.X_OK):
            QMessageBox.warning(self, "Accès refusé", f"Impossible d'ouvrir :\n{path}")
            self.path_edit.setText(self.path)
            return
        if record and self.path and path != self.path:
            self.history.append(self.path)
        self.path = path
        self.model.setRootPath(path)
        self.view.setRootIndex(self.model.index(path))
        self.path_edit.setText(path)
        self.pathChanged.emit(path)

    def go_up(self):
        self.navigate(os.path.dirname(self.path))

    def go_back(self):
        if self.history:
            self.navigate(self.history.pop(), record=False)

    def set_show_hidden(self, show: bool):
        self.model.setFilter(dir_filter(show))

    # --- Sélection / ouverture ------------------------------------------------------
    def selected_paths(self):
        return [self.model.filePath(i) for i in self.view.selectionModel().selectedRows(0)]

    def open_selected(self):
        paths = self.selected_paths()
        if not paths and self.view.currentIndex().isValid():
            paths = [self.model.filePath(self.view.currentIndex())]
        self.open_paths(paths)

    def open_paths(self, paths):
        for p in paths:
            if os.path.isdir(p):
                if len(paths) == 1:
                    self.navigate(p)
                else:
                    self.newTabRequested.emit(p)
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(p))

    # --- Opérations sur les fichiers -----------------------------------------------------
    def copy_selected(self, cut: bool):
        paths = self.selected_paths()
        if paths:
            clipboard_set(paths, cut)

    def paste_into(self, dest: str):
        paths, cut = clipboard_get()
        if not paths:
            return
        transfer_paths(self, paths, dest, move=cut)
        if cut:
            QApplication.clipboard().clear()

    def rename_selected(self):
        paths = self.selected_paths()
        if paths:
            idx = self.model.index(paths[0])
            if idx.isValid():
                self.view.edit(idx)

    def duplicate_selected(self):
        paths = self.selected_paths()
        if paths:
            transfer_paths(self, paths, self.path, move=False)

    def select_all(self):
        self.view.selectAll()

    def invert_selection(self):
        sm, root = self.view.selectionModel(), self.view.rootIndex()
        for row in range(self.model.rowCount(root)):
            sm.select(self.model.index(row, 0, root),
                      QItemSelectionModel.Toggle | QItemSelectionModel.Rows)

    def _on_renamed(self, folder, old_name, new_name):
        UNDO.push(RenameOp(os.path.join(folder, old_name), os.path.join(folder, new_name)))

    def trash(self, paths):
        entries, errors = [], []
        for p in paths:
            ok, trashed = trash_path(p)
            if ok:
                entries.append([p, trashed])
            else:
                errors.append(os.path.basename(p))
        if entries:
            UNDO.push(TrashOp(entries))
        if errors:
            QMessageBox.warning(self, "Corbeille",
                                "Impossible de mettre à la corbeille :\n" + "\n".join(errors))

    def delete_permanently(self, paths):
        if not paths:
            return
        what = os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} éléments"
        answer = QMessageBox.question(
            self, "Supprimer", f"Supprimer définitivement « {what} » ?\nCette action est irréversible.")
        if answer != QMessageBox.Yes:
            return
        errors = []
        for p in paths:
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except OSError as e:
                errors.append(f"{os.path.basename(p)} : {e}")
        if errors:
            QMessageBox.warning(self, "Erreur", "\n".join(errors))

    def create_folder(self):
        self._create("Nouveau dossier", "Nom du dossier :", is_dir=True)

    def create_text_file(self):
        self._create("Nouveau fichier.txt", "Nom du fichier :", is_dir=False)

    def _create(self, default: str, label: str, is_dir: bool):
        name, ok = QInputDialog.getText(self, "Créer nouveau", label, text=default)
        name = name.strip()
        if not ok or not name:
            return
        target = os.path.join(self.path, name)
        try:
            if os.path.lexists(target):
                raise FileExistsError(f"« {name} » existe déjà.")
            if is_dir:
                os.mkdir(target)
            else:
                open(target, "x").close()
            UNDO.push(CreateOp(target, is_dir))
        except OSError as e:
            QMessageBox.warning(self, "Erreur", str(e))

    def show_properties(self, paths):
        paths = paths or [self.path]
        try:
            if len(paths) == 1:
                p = paths[0]
                st = os.lstat(p)
                isdir = os.path.isdir(p)
                kind = QMimeDatabase().mimeTypeForFile(p).comment() or "Fichier"
                if isdir:
                    try:
                        size = f"{len(os.listdir(p))} élément(s)"
                    except OSError:
                        size = "inconnue"
                else:
                    size = f"{human_size(st.st_size)} ({st.st_size} octets)"
                text = (f"Nom : {os.path.basename(p) or '/'}\n"
                        f"Emplacement : {os.path.dirname(p)}\n"
                        f"Type : {kind}\n"
                        f"Taille : {size}\n"
                        f"Modifié : {datetime.fromtimestamp(st.st_mtime):%d/%m/%Y %H:%M}\n"
                        f"Permissions : {stat.filemode(st.st_mode)}")
            else:
                total = sum(os.lstat(p).st_size for p in paths if os.path.isfile(p))
                text = (f"{len(paths)} éléments sélectionnés\n"
                        f"Taille totale des fichiers : {human_size(total)}")
        except OSError as e:
            text = str(e)
        QMessageBox.information(self, "Propriétés", text)

    # --- Menu contextuel (façon Dolphin) ----------------------------------------------
    def _context_menu(self, pos):
        sel = self.view.selectionModel()
        idx = self.view.indexAt(pos)
        if idx.isValid():
            idx0 = idx.siblingAtColumn(0)
            if not sel.isSelected(idx0):
                sel.select(idx0, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            sel.setCurrentIndex(idx0, QItemSelectionModel.NoUpdate)
            menu = self._item_menu(self.selected_paths())
        else:
            self.view.clearSelection()
            menu = self._background_menu()
        menu.exec(self.view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _item_menu(self, paths) -> QMenu:
        menu = QMenu(self)
        first = paths[0]
        single = len(paths) == 1
        single_dir = single and os.path.isdir(first)
        can_paste = bool(clipboard_get()[0])

        if single_dir:
            add_action(menu, "document-open", "Ouvrir", lambda: self.navigate(first))
            add_action(menu, "tab-new", "Ouvrir dans un nouvel onglet",
                       lambda: self.newTabRequested.emit(first))
        else:
            add_action(menu, "document-open", "Ouvrir", lambda: self.open_paths(paths))
            if all(os.path.isfile(p) for p in paths):
                self._add_open_with(menu, paths)
        menu.addSeparator()

        add_action(menu, "edit-cut", "Couper\tCtrl+X", lambda: clipboard_set(paths, True))
        add_action(menu, "edit-copy", "Copier\tCtrl+C", lambda: clipboard_set(paths, False))
        if single_dir:
            add_action(menu, "edit-paste", "Coller dans le dossier",
                       lambda: self.paste_into(first), enabled=can_paste)
        add_action(menu, "edit-copy", "Copier l'emplacement",
                   lambda: QApplication.clipboard().setText("\n".join(paths)))
        menu.addSeparator()

        add_action(menu, "edit-rename", "Renommer…\tF2", self.rename_selected, enabled=single)
        add_action(menu, "user-trash", "Déplacer vers la corbeille\tSuppr",
                   lambda: self.trash(paths))
        add_action(menu, "edit-delete", "Supprimer\tMaj+Suppr",
                   lambda: self.delete_permanently(paths))
        menu.addSeparator()

        if single_dir:
            add_action(menu, "utilities-terminal", "Ouvrir un terminal ici",
                       lambda: open_terminal(first))
        add_action(menu, "document-properties", "Propriétés", lambda: self.show_properties(paths))
        return menu

    def _add_open_with(self, menu: QMenu, paths):
        mime = QMimeDatabase().mimeTypeForFile(paths[0]).name()
        sub = menu.addMenu(QIcon.fromTheme("document-open"), "Ouvrir avec")
        for name, exec_line, icon in apps_for_mime(mime):
            add_action(sub, icon, name, lambda e=exec_line: launch_desktop_exec(e, paths))
        if sub.actions():
            sub.addSeparator()
        add_action(sub, "", "Autre application…", lambda: self._open_with_other(paths))

    def _open_with_other(self, paths):
        cmd, ok = QInputDialog.getText(self, "Ouvrir avec", "Commande de l'application :")
        if ok and cmd.strip():
            try:
                run_detached(shlex.split(cmd) + list(paths))
            except ValueError as e:
                QMessageBox.warning(self, "Erreur", str(e))

    def _background_menu(self) -> QMenu:
        menu = QMenu(self)

        new = menu.addMenu(QIcon.fromTheme("document-new"), "Créer nouveau")
        add_action(new, "folder-new", "Dossier…\tF10", self.create_folder)
        add_action(new, "text-plain", "Fichier texte…", self.create_text_file)

        add_action(menu, "edit-paste", "Coller\tCtrl+V",
                   lambda: self.paste_into(self.path), enabled=bool(clipboard_get()[0]))
        menu.addSeparator()

        # Sous-menu "Trier par"
        header = self.view.header()
        cur_col, cur_order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        sort = menu.addMenu(QIcon.fromTheme("view-sort-ascending"), "Trier par")
        by_group = QActionGroup(sort)
        for label, col in SORT_CHOICES:
            act = QAction(label, sort)
            act.setCheckable(True)
            act.setChecked(col == cur_col)
            by_group.addAction(act)
            sort.addAction(act)
            act.triggered.connect(
                lambda checked=False, c=col: self.view.sortByColumn(
                    c, self.view.header().sortIndicatorOrder()))
        sort.addSeparator()
        order_group = QActionGroup(sort)
        for label, order in (("Croissant", Qt.AscendingOrder), ("Décroissant", Qt.DescendingOrder)):
            act = QAction(label, sort)
            act.setCheckable(True)
            act.setChecked(order == cur_order)
            order_group.addAction(act)
            sort.addAction(act)
            act.triggered.connect(
                lambda checked=False, o=order: self.view.sortByColumn(
                    self.view.header().sortIndicatorSection(), o))
        menu.addSeparator()

        add_action(menu, "utilities-terminal", "Ouvrir un terminal ici",
                   lambda: open_terminal(self.path))
        add_action(menu, "document-properties", "Propriétés du dossier",
                   lambda: self.show_properties([self.path]))
        return menu

    # --- Tri -----------------------------------------------------------------------
    def _sort_from_combo(self):
        self.view.sortByColumn(self.sort_combo.currentData(),
                               self.view.header().sortIndicatorOrder())

    def _toggle_order(self):
        header = self.view.header()
        new_order = (Qt.DescendingOrder if header.sortIndicatorOrder() == Qt.AscendingOrder
                     else Qt.AscendingOrder)
        self.view.sortByColumn(header.sortIndicatorSection(), new_order)

    def _sync_sort_widgets(self, column, order):
        """Garde la liste déroulante et le bouton synchronisés avec l'en-tête."""
        idx = self.sort_combo.findData(column)
        if idx >= 0:
            self.sort_combo.blockSignals(True)
            self.sort_combo.setCurrentIndex(idx)
            self.sort_combo.blockSignals(False)
        self.order_btn.setText("↑" if order == Qt.AscendingOrder else "↓")


# --------------------------------------------------------------------------- #
#  Une zone = un jeu d'onglets
# --------------------------------------------------------------------------- #
class Pane(QFrame):
    locationChanged = Signal(object, str)  # (pane, chemin) pour l'onglet actif

    def __init__(self, start_path: str, show_hidden: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("pane")
        self.setProperty("active", False)
        self.setStyleSheet(
            "#pane { border: 2px solid transparent; }"
            '#pane[active="true"] { border: 2px solid palette(highlight); }'
        )
        self.show_hidden = show_hidden

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(lambda _: self._emit_location())

        add_btn = QToolButton(text="＋")
        add_btn.setToolTip("Nouvel onglet (Ctrl+T)")
        add_btn.setAutoRaise(True)
        add_btn.clicked.connect(lambda: self.add_tab(self.current_path()))
        self.tabs.setCornerWidget(add_btn, Qt.TopRightCorner)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)

        self.add_tab(start_path)

    # --- Onglets -----------------------------------------------------------------
    def add_tab(self, path: str):
        tab = FileTab(path or os.path.expanduser("~"), self.show_hidden)
        tab.pathChanged.connect(lambda p, t=tab: self._tab_path_changed(t, p))
        tab.newTabRequested.connect(self.add_tab)
        index = self.tabs.addTab(tab, self._title(tab.path))
        self.tabs.setTabToolTip(index, tab.path)
        self.tabs.setCurrentIndex(index)
        return tab

    def close_tab(self, index: int):
        if self.tabs.count() <= 1:  # on garde toujours au moins un onglet
            return
        widget = self.tabs.widget(index)
        self.tabs.removeTab(index)
        widget.deleteLater()

    def close_current_tab(self):
        self.close_tab(self.tabs.currentIndex())

    def current_tab(self) -> FileTab:
        return self.tabs.currentWidget()

    def current_path(self) -> str:
        tab = self.current_tab()
        return tab.path if tab else os.path.expanduser("~")

    def set_show_hidden(self, show: bool):
        self.show_hidden = show
        for i in range(self.tabs.count()):
            self.tabs.widget(i).set_show_hidden(show)

    # --- Interne -----------------------------------------------------------------
    @staticmethod
    def _title(path: str) -> str:
        return os.path.basename(path.rstrip("/")) or "/"

    def _tab_path_changed(self, tab: FileTab, path: str):
        index = self.tabs.indexOf(tab)
        if index < 0:
            return
        self.tabs.setTabText(index, self._title(path))
        self.tabs.setTabToolTip(index, path)
        if tab is self.current_tab():
            self.locationChanged.emit(self, path)

    def _emit_location(self):
        if self.current_tab():
            self.locationChanged.emit(self, self.current_path())

    def set_active(self, active: bool):
        self.setProperty("active", active)
        self.style().unpolish(self)
        self.style().polish(self)


# --------------------------------------------------------------------------- #
#  Fenêtre principale
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("QDir-Linux")
        self.resize(1450, 880)

        home = os.path.expanduser("~")

        def pick(*candidates):
            for c in candidates:
                if os.path.isdir(c):
                    return c
            return home

        start_paths = [
            home,
            pick(os.path.join(home, "Documents")),
            pick(os.path.join(home, "Téléchargements"), os.path.join(home, "Downloads")),
            "/",
        ]

        # --- Arborescence à gauche --------------------------------------------
        self.tree_model = QFileSystemModel(self)
        self.tree_model.setFilter(QDir.AllDirs | QDir.NoDotAndDotDot | QDir.Drives)
        self.tree_model.setRootPath("/")
        self.tree = DropTreeView()
        self.tree.setModel(self.tree_model)
        self.tree.setRootIndex(self.tree_model.index("/"))
        for col in (1, 2, 3):
            self.tree.hideColumn(col)
        self.tree.setHeaderHidden(True)
        self.tree.clicked.connect(self._tree_clicked)
        self.tree.pathsDropped.connect(
            lambda paths, dest, mode: handle_drop(self, paths, dest, mode))

        # --- 4 zones en grille 2x2 -----------------------------------------------
        self.panes = [Pane(p) for p in start_paths]
        for pane in self.panes:
            pane.locationChanged.connect(self._pane_location_changed)

        top = QSplitter(Qt.Horizontal)
        top.addWidget(self.panes[0])
        top.addWidget(self.panes[1])
        bottom = QSplitter(Qt.Horizontal)
        bottom.addWidget(self.panes[2])
        bottom.addWidget(self.panes[3])
        grid = QSplitter(Qt.Vertical)
        grid.addWidget(top)
        grid.addWidget(bottom)
        for s in (top, bottom, grid):
            s.setChildrenCollapsible(False)
            s.setStretchFactor(0, 1)
            s.setStretchFactor(1, 1)

        main = QSplitter(Qt.Horizontal)
        main.addWidget(self.tree)
        main.addWidget(grid)
        main.setStretchFactor(0, 0)
        main.setStretchFactor(1, 1)
        main.setSizes([260, 1190])
        self.setCentralWidget(main)

        self.active_pane = self.panes[0]
        self.active_pane.set_active(True)
        self._sync_tree(self.active_pane.current_path())

        self._files_focused = True  # le dernier focus était-il dans une zone (et non l'arborescence) ?
        self._build_menus()
        UNDO.changed.connect(self._refresh_undo_actions)
        self._refresh_undo_actions()
        QApplication.instance().focusChanged.connect(self._focus_changed)

    # --- Menus, barre d'outils et raccourcis ---------------------------------------------
    def _build_menus(self):
        def make(text, slot, shortcuts=(), icon=""):
            act = QAction(themed_icon(icon), text, self)
            if shortcuts:
                act.setShortcuts([QKeySequence(s) for s in shortcuts])
            act.triggered.connect(lambda checked=False: slot())
            self.addAction(act)  # le raccourci reste actif même menu fermé
            return act

        # Fichier / Affichage
        new_tab = make("Nouvel onglet",
                       lambda: self.active_pane.add_tab(self.active_pane.current_path()),
                       ["Ctrl+T"], "tab-new")
        close_tab = make("Fermer l'onglet", lambda: self.active_pane.close_current_tab(),
                         ["Ctrl+W"], "tab-close")
        quit_act = make("Quitter", self.close, ["Ctrl+Q"], "application-exit")
        hidden = QAction("Fichiers cachés", self)
        hidden.setCheckable(True)
        hidden.setShortcut(QKeySequence("Ctrl+H"))
        hidden.toggled.connect(self._toggle_hidden)
        self.addAction(hidden)

        # Édition (les actions agissent sur l'onglet actif de la zone active)
        self.act_undo = make("Annuler", lambda: UNDO.undo(self), ["Ctrl+Z"], "edit-undo")
        self.act_redo = make("Rétablir", lambda: UNDO.redo(self),
                             ["Ctrl+Shift+Z", "Ctrl+Y"], "edit-redo")
        self.act_cut = make("Couper", lambda: self._edit(lambda t: t.copy_selected(cut=True)),
                            ["Ctrl+X"], "edit-cut")
        self.act_copy = make("Copier", lambda: self._edit(lambda t: t.copy_selected(cut=False)),
                             ["Ctrl+C"], "edit-copy")
        self.act_paste = make("Coller", lambda: self._edit(lambda t: t.paste_into(t.path)),
                              ["Ctrl+V"], "edit-paste")
        self.act_rename = make("Renommer…", lambda: self._edit(lambda t: t.rename_selected()),
                               ["F2"], "edit-rename")
        self.act_duplicate = make("Dupliquer ici",
                                  lambda: self._edit(lambda t: t.duplicate_selected()),
                                  ["Ctrl+D"], "edit-duplicate")
        self.act_trash = make("Déplacer vers la corbeille",
                              lambda: self._edit(lambda t: t.trash(t.selected_paths())),
                              ["Delete"], "user-trash")
        self.act_delete = make("Supprimer",
                               lambda: self._edit(lambda t: t.delete_permanently(t.selected_paths())),
                               ["Shift+Delete"], "edit-delete")
        self.act_new_folder = make("Dossier…", lambda: self._edit(lambda t: t.create_folder()),
                                   ["F10"], "folder-new")
        self.act_new_file = make("Fichier texte…",
                                 lambda: self._edit(lambda t: t.create_text_file()), [], "text-plain")
        self.act_select_all = make("Tout sélectionner",
                                   lambda: self._edit(lambda t: t.select_all()),
                                   ["Ctrl+A"], "edit-select-all")
        self.act_invert = make("Inverser la sélection",
                               lambda: self._edit(lambda t: t.invert_selection()),
                               ["Ctrl+Shift+A"], "edit-select-invert")

        self._tab_actions = [self.act_cut, self.act_copy, self.act_paste, self.act_rename,
                             self.act_duplicate, self.act_trash, self.act_delete,
                             self.act_new_folder, self.act_new_file, self.act_select_all,
                             self.act_invert]

        bar = self.menuBar()
        m_file = bar.addMenu("&Fichier")
        for a in (new_tab, close_tab):
            m_file.addAction(a)
        m_file.addSeparator()
        m_file.addAction(quit_act)

        self.edit_menu = bar.addMenu("&Édition")
        em = self.edit_menu
        em.addAction(self.act_undo)
        em.addAction(self.act_redo)
        em.addSeparator()
        for a in (self.act_cut, self.act_copy, self.act_paste):
            em.addAction(a)
        em.addSeparator()
        for a in (self.act_rename, self.act_duplicate, self.act_trash, self.act_delete):
            em.addAction(a)
        em.addSeparator()
        new_menu = em.addMenu(themed_icon("document-new"), "Créer nouveau")
        new_menu.addAction(self.act_new_folder)
        new_menu.addAction(self.act_new_file)
        em.addSeparator()
        em.addAction(self.act_select_all)
        em.addAction(self.act_invert)
        em.aboutToShow.connect(self._update_edit_menu)
        em.aboutToHide.connect(self._reset_edit_menu)

        m_view = bar.addMenu("&Affichage")
        m_view.addAction(hidden)

        tb = QToolBar("Principal")
        tb.setMovable(False)
        self.addToolBar(tb)
        for a in (new_tab, close_tab, hidden):
            tb.addAction(a)

    def _edit_tab(self):
        """Onglet visé par le menu Édition (aucun si le focus est dans l'arborescence)."""
        return self.active_pane.current_tab() if self._files_focused else None

    def _edit(self, fn):
        tab = self._edit_tab()
        if tab:
            fn(tab)

    def _update_edit_menu(self):
        """Grise ce qui n'a pas de sens (rien de sélectionné, presse-papiers vide...)."""
        tab = self._edit_tab()
        sel = tab.selected_paths() if tab else []
        for a in (self.act_cut, self.act_copy, self.act_duplicate, self.act_trash, self.act_delete):
            a.setEnabled(bool(sel))
        self.act_rename.setEnabled(len(sel) == 1)
        self.act_paste.setEnabled(bool(tab) and bool(clipboard_get()[0]))
        for a in (self.act_new_folder, self.act_new_file, self.act_select_all, self.act_invert):
            a.setEnabled(bool(tab))

    def _reset_edit_menu(self):
        # Menu fermé : tout redevient actif pour que les raccourcis clavier fonctionnent.
        for a in self._tab_actions:
            a.setEnabled(True)

    def _refresh_undo_actions(self):
        for act, base, stack in ((self.act_undo, "Annuler", UNDO.undo_stack),
                                 (self.act_redo, "Rétablir", UNDO.redo_stack)):
            if stack:
                act.setText(f"{base} : {stack[-1].label}".replace("&", "&&"))
                act.setEnabled(True)
            else:
                act.setText(base)
                act.setEnabled(False)

    def closeEvent(self, event):
        for job in list(ACTIVE_JOBS):  # on arrête proprement les copies en cours
            job.worker.cancel()
        for job in list(ACTIVE_JOBS):
            job.worker.wait(5000)
        super().closeEvent(event)

    def _toggle_hidden(self, checked: bool):
        for pane in self.panes:
            pane.set_show_hidden(checked)

    # --- Synchronisation arbre <-> zones ----------------------------------------------
    def _tree_clicked(self, index):
        path = self.tree_model.filePath(index)
        tab = self.active_pane.current_tab()
        if tab:
            tab.navigate(path)

    def _pane_location_changed(self, pane, path):
        if pane is self.active_pane:
            self._sync_tree(path)

    def _sync_tree(self, path: str):
        index = self.tree_model.index(path)
        if not index.isValid():
            return
        parent = index.parent()
        while parent.isValid():
            self.tree.expand(parent)
            parent = parent.parent()
        self.tree.setCurrentIndex(index)
        self.tree.scrollTo(index)

    def _focus_changed(self, _old, new):
        widget = new
        while widget is not None:
            if isinstance(widget, Pane):
                self._files_focused = True
                self._set_active_pane(widget)
                return
            if widget is self.tree:
                self._files_focused = False
                return
            widget = widget.parentWidget()

    def _set_active_pane(self, pane: Pane):
        if pane is self.active_pane:
            return
        self.active_pane.set_active(False)
        self.active_pane = pane
        pane.set_active(True)
        self._sync_tree(pane.current_path())


def restore_host_environment():
    """Sous AppImage : rend aux programmes lancés par l'application (xdg-open, kate, konsole...)
    l'environnement d'origine, sans les bibliothèques embarquées dans l'AppImage.
    (Le chargeur dynamique a déjà lu LD_LIBRARY_PATH : notre propre processus n'est pas affecté.)"""
    if "QDIR_ORIG_LD_LIBRARY_PATH" not in os.environ:
        return  # lancement normal, hors AppImage
    original = os.environ.pop("QDIR_ORIG_LD_LIBRARY_PATH")
    if original:
        os.environ["LD_LIBRARY_PATH"] = original
    else:
        os.environ.pop("LD_LIBRARY_PATH", None)
    for var in ("PYTHONHOME", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"):
        os.environ.pop(var, None)


def main():
    appdir = os.environ.get("APPDIR", "")
    restore_host_environment()
    app = QApplication(sys.argv)
    app.setApplicationName("QDir-Linux")
    app.setDesktopFileName("qdir-linux")  # associe la fenêtre au .desktop (icône sous Wayland)
    icon = os.path.join(appdir, "usr/share/icons/hicolor/256x256/apps/qdir-linux.png")
    if appdir and os.path.isfile(icon):
        app.setWindowIcon(QIcon(icon))
    win = MainWindow()
    win.show()
    if os.environ.get("QDIR_SELFTEST"):  # test de démarrage automatisé (build de l'AppImage)
        QTimer.singleShot(800, app.quit)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
