"""
AOT3 Subtitle Editor (PySide6).

    python editor.py

Open Game     pick AOT3.exe once, the path is kept in settings.json next to this file and reopened on start
Language      one of the nine language blocks, or the shared tables
Tables        the string tables of that language from both archives, filter box above
Lines         the non-empty lines of the open table. The search box above searches every listed table (Enter) and
              shows the hits with their table. Edit a line in the grid (double-click or type) or in the box below;
              either applies at once. Revert line puts the text back to what the game has on disk
Export JSON   every non-empty line of every table of the selected language, both archives, with the edits in, to one file
Imp ort JSON   such a file: every line that differs from the game becomes an edit. Nothing is written to the game
Apply Patch   writes every edited table into the game's archives. The first patch keeps each original in
              asset/archive_backup/ (not inside asset/archive: the game mounts every file in that folder)
Restore       copies the backups back

Edits live in memory until Apply Patch; closing with unapplied edits asks first.

How a line is replaced: the table is rebuilt (record headers kept byte for byte, string offsets and the string block
size recomputed, UTF-8), encrypted, and the archive is rewritten with every entry's size and offset recomputed.
The format has no length limit, lines can grow or shrink freely. The game's text boxes are not checked.
"""

import json
import shutil
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSplitter,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

import aot3_text

SETTINGS = Path(sys.executable).with_name("settings.json")   # next to the exe
if not SETTINGS.exists():
    SETTINGS = Path(__file__).with_name("settings.json")      # or in lib/, next to the script
ARCHIVES = ["data1.arc", "data4.arc"]   # dialogue, subtitles, names; interface text
BACKUP_FOLDER = "asset/archive_backup"
LANGUAGES = aot3_text.LANGUAGES + ["common"]


class Game:
    """both archives in memory, plus the edits made to them"""

    def __init__(self, folder):
        self.folder = Path(folder)
        # the game mounts every file in asset/archive, a backup left there is loaded too and wins over the patched file
        for archive in ARCHIVES:
            stray = self.path(archive).with_suffix(".arc.bak")
            if stray.exists() and not self.backup(archive).exists():
                self.backup(archive).parent.mkdir(exist_ok=True)
                shutil.move(stray, self.backup(archive))
        self.entries = {archive: aot3_text.read_arc(self.path(archive)) for archive in ARCHIVES}
        # every string table decoded once, on all cores. Searching and showing never decrypt again
        decoded = {archive: aot3_text.decode_tables(self.entries[archive]) for archive in ARCHIVES}
        self.decoded = {(archive, index): table for archive, tables in decoded.items() for index, table in tables.items()}
        self.tables = {archive: aot3_text.describe_tables(archive, decoded[archive]) for archive in ARCHIVES}
        self.all_tables = [(archive, *table) for archive, tables in self.tables.items() for table in tables]
        self.edits = {}   # (archive, index) -> {(record, slot): text}

    def path(self, archive):
        return self.folder / "asset/archive" / archive

    def backup(self, archive):
        """the shipped archive, kept outside asset/archive so the game does not mount it"""
        return self.folder / BACKUP_FOLDER / archive

    def original(self, archive, index):
        """(record size, records) as the game has them on disk. Shared, do not change it"""
        return self.decoded[(archive, index)]

    def edited(self, archive, index):
        """(record size, records) with the edits in, a copy"""
        size, records = self.original(archive, index)
        records = [(fixed, list(strings)) for fixed, strings in records]
        for (record, slot), text in self.edits.get((archive, index), {}).items():
            records[record][1][slot] = text
        return size, records

    def set_line(self, archive, index, record, slot, text, original):
        lines = self.edits.setdefault((archive, index), {})
        if text == original:
            lines.pop((record, slot), None)
        else:
            lines[(record, slot)] = text
        if not lines:
            del self.edits[(archive, index)]

    @property
    def edit_count(self):
        return sum(len(lines) for lines in self.edits.values())

    def patch(self):
        """write every edited table into the archives, backing each archive up first. Gives back the archives written"""
        written = []
        for archive in ARCHIVES:
            indexes = [index for (a, index) in self.edits if a == archive]
            if not indexes:
                continue
            backup = self.backup(archive)
            if not backup.exists():
                backup.parent.mkdir(exist_ok=True)
                shutil.copy2(self.path(archive), backup)
            entries = list(self.entries[archive])
            for index in indexes:
                hash_, flags, _ = entries[index]
                entries[index] = (hash_, flags, aot3_text.encrypt(aot3_text.build_table(*self.edited(archive, index))))
            aot3_text.write_arc(self.path(archive), entries)
            written.append(archive)
        return written

    def restore(self):
        """put every backed up archive back. Gives back the archives restored"""
        restored = []
        for archive in ARCHIVES:
            backup = self.backup(archive)
            if backup.exists():
                shutil.copy2(backup, self.path(archive))
                backup.unlink()
                restored.append(archive)
        return restored

    def export(self, path, language):
        """
        every non-empty line of every table of one language, edits in:
        {archive: [{index, language, name, lines: [{record, slot, id, text}]}]}
        """
        def line(text):
            return json.dumps(text, ensure_ascii=False)

        with open(path, "w", encoding="utf-8", newline="\n") as file:
            file.write("{\n")
            for a, (archive, tables) in enumerate(self.tables.items()):
                file.write(f'{"," if a else ""}{line(archive)}: [\n')
                for t, (index, _, name, _) in enumerate(table for table in tables if table[1] == language):
                    _, records = self.edited(archive, index)
                    file.write(f'{"," if t else ""}{{"index": {index}, "language": {line(language)}, "name": {line(name)}, "lines": [\n')
                    file.write(",\n".join(
                        f'{{"record": {n}, "slot": {slot}, "id": "{int.from_bytes(fixed[:4], "little"):08x}", "text": {line(text)}}}'
                        for n, (fixed, strings) in enumerate(records) for slot, text in enumerate(strings) if text))
                    file.write("\n]}\n")
                file.write("]\n")
            file.write("}\n")

    def import_(self, path):
        """lines that differ from the game become edits. Gives back how many"""
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        changed = 0
        for archive, tables in data.items():
            if archive not in ARCHIVES:
                raise ValueError(f"unknown archive {archive}")
            for table in tables:
                index = table["index"]
                _, records = self.original(archive, index)
                name = next((t[2] for t in self.tables[archive] if t[0] == index), None)
                if table["name"] != name or any(line["record"] >= len(records) for line in table["lines"]):
                    raise ValueError(f"{archive} table {index}: the file says {table['name']!r} "
                                     f"with records up to {max((line['record'] for line in table['lines']), default=-1)}, "
                                     f"the game has {name!r} with {len(records)} records")
                for line in table["lines"]:
                    original = records[line["record"]][1][line["slot"]]
                    before = self.edits.get((archive, index), {}).get((line["record"], line["slot"]), original)
                    self.set_line(archive, index, line["record"], line["slot"], line["text"], original)
                    changed += line["text"] != before
        return changed


class Opener(QThread):
    """reads and decodes a game off the GUI thread, so the window keeps painting"""
    opened = Signal(object)   # the Game
    failed = Signal(str)

    def __init__(self, folder, parent):
        super().__init__(parent)
        self.folder = folder

    def run(self):
        try:
            self.opened.emit(Game(self.folder))
        except Exception as error:   # shown to the user, whatever the archive did wrong
            self.failed.emit(f"{type(error).__name__}: {error}")


class Editor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AOT3 Subtitle Editor")
        self.resize(800, 800)
        self.game = None
        self.opener = None       # worker reading the game, while one runs
        self.shown = []          # tables in the list, in order
        self.records = {}        # (archive, index) -> (record size, records with edits) of the tables shown in the grid

        # top bar
        self.open_button = QPushButton("Open Game")
        self.open_button.clicked.connect(self.pick_game)
        self.game_label = QLabel("No game open")
        self.language = QComboBox()
        self.language.addItems(LANGUAGES)
        self.language.currentIndexChanged.connect(self.fill_tables)
        self.export_button = QPushButton("Export JSON")
        self.export_button.clicked.connect(self.export_json)
        self.import_button = QPushButton("Import JSON")
        self.import_button.clicked.connect(self.import_json)
        self.patch_button = QPushButton("Apply Patch")
        self.patch_button.clicked.connect(self.apply_patch)
        self.restore_button = QPushButton("Restore")
        self.restore_button.clicked.connect(self.restore)
        self.about_button = QPushButton("About")
        self.about_button.clicked.connect(self.about)
        top = QHBoxLayout()
        top.addWidget(self.open_button)
        top.addWidget(self.game_label)
        top.addStretch()
        for widget in (QLabel("Language"), self.language, self.export_button, self.import_button, self.patch_button,
                       self.restore_button, self.about_button):
            top.addWidget(widget)

        # tables
        self.table_filter = QLineEdit(placeholderText="Filter tables")
        self.table_filter.textChanged.connect(self.fill_tables)
        self.table_list = QListWidget()
        self.table_list.currentRowChanged.connect(self.open_table)
        left = QVBoxLayout()
        left.addWidget(self.table_filter)
        left.addWidget(self.table_list)
        left_box = QWidget()
        left_box.setLayout(left)

        # lines
        self.line_search = QLineEdit(placeholderText="Search all tables")
        self.search_timer = QTimer(self, singleShot=True, interval=250)   # search once typing pauses, not per keystroke
        self.search_timer.timeout.connect(self.search_all)
        self.line_search.textChanged.connect(self.search_timer.start)
        for bar in (self.table_filter, self.line_search):
            bar.setMinimumHeight(int(bar.sizeHint().height() * 1.1))
        self.lines = QTableWidget(0, 4)
        self.lines.setHorizontalHeaderLabels(["Table", "#", "ID", "Text"])
        self.lines.horizontalHeader().setStretchLastSection(True)
        self.lines.setSelectionBehavior(QTableWidget.SelectRows)
        self.lines.setSelectionMode(QTableWidget.SingleSelection)
        self.lines.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed | QTableWidget.AnyKeyPressed)
        self.lines.verticalHeader().hide()
        self.lines.currentCellChanged.connect(self.pick_line)
        self.lines.itemChanged.connect(self.cell_edited)
        self.original = QLabel("Select a line")
        self.original.setWordWrap(True)
        self.edit = QPlainTextEdit()
        self.edit.setFixedHeight(110)
        self.edit.textChanged.connect(self.box_edited)
        self.showing = False     # True while show_line fills the box, so its textChanged is not an edit
        self.revert_button = QPushButton("Revert line")
        self.revert_button.clicked.connect(self.revert_line)
        buttons = QHBoxLayout()
        buttons.addWidget(self.revert_button)
        buttons.addStretch()
        right = QVBoxLayout()
        right.addWidget(self.line_search)
        right.addWidget(self.lines)
        right.addWidget(self.original)
        right.addWidget(self.edit)
        right.addLayout(buttons)
        right_box = QWidget()
        right_box.setLayout(right)

        split = QSplitter()
        split.addWidget(left_box)
        split.addWidget(right_box)
        split.setSizes([380, 1000])

        layout = QVBoxLayout()
        layout.addLayout(top)
        layout.addWidget(split)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self.set_enabled(False)

        settings = json.loads(SETTINGS.read_text("utf-8")) if SETTINGS.exists() else {}
        if settings.get("game") and (Path(settings["game"]) / "asset/archive/data1.arc").exists():
            self.open_game(settings["game"])
        else:
            self.statusBar().showMessage("Open the game to list its text")

    def set_enabled(self, on):
        for widget in (self.language, self.export_button, self.import_button, self.patch_button,
                       self.restore_button, self.table_filter, self.table_list, self.line_search, self.lines,
                       self.edit, self.revert_button):
            widget.setEnabled(on)

    def status(self, text=""):
        edits = f"{self.game.edit_count} edits in {len(self.game.edits)} tables, not applied" if self.game and self.game.edits else ""
        self.statusBar().showMessage(" | ".join(part for part in (text, edits) if part))

    def closeEvent(self, event):
        if self.game and self.game.edits and QMessageBox.question(
                self, "Unapplied edits", f"{self.game.edit_count} edits are not applied to the game. Close anyway?") != QMessageBox.Yes:
            event.ignore()
        elif self.opener and self.opener.isRunning():
            self.opener.wait()

    # ------------------------------------------------------------------ game

    def pick_game(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select AOT3.exe", "", "AOT3 (AOT3.exe);;Programs (*.exe)")
        if not path:
            return
        folder = Path(path).parent
        if not (folder / "asset/archive/data1.arc").exists():
            return QMessageBox.critical(self, "Not the game", f"{folder}\\asset\\archive\\data1.arc not found")
        self.open_game(folder)

    def open_game(self, folder):
        """starts reading the game, game_opened takes over when it is in memory"""
        self.open_button.setEnabled(False)
        self.set_enabled(False)
        self.status(f"Opening {folder} ...")
        self.opener = Opener(folder, self)
        self.opener.opened.connect(self.game_opened)
        self.opener.failed.connect(self.open_failed)
        self.opener.start()

    def game_opened(self, game):
        self.game = game
        SETTINGS.write_text(json.dumps({"game": str(game.folder)}), "utf-8")
        self.game_label.setText(str(game.folder))
        self.open_button.setEnabled(True)
        self.set_enabled(True)
        self.fill_tables()

    def open_failed(self, error):
        self.open_button.setEnabled(True)
        self.set_enabled(bool(self.game))
        QMessageBox.critical(self, "Could not open the game", error)
        self.status()

    # ------------------------------------------------------------------ tables

    def fill_tables(self):
        if not self.game:
            return
        self.table_list.blockSignals(True)
        self.table_list.clear()
        wanted = self.table_filter.text().lower()
        self.shown = [t for t in self.game.all_tables
                      if t[4] and t[2] == self.language.currentText() and wanted in t[3].lower()]
        for archive, index, _, name, count in self.shown:
            self.table_list.addItem(self.table_item(archive, index, name, count))
        self.table_list.blockSignals(False)
        self.lines.setRowCount(0)
        self.records = {}
        self.show_line(None)
        self.status(f"{len(self.shown)} tables")

    def table_item(self, archive, index, name, count):
        edited = len(self.game.edits.get((archive, index), {}))
        item = QListWidgetItem(f"{name}  ({count})" + (f"  *{edited}" if edited else ""))
        if edited:
            item.setForeground(Qt.darkYellow)
        return item

    def refresh_table_item(self, archive, index):
        row = next((row for row, table in enumerate(self.shown) if table[:2] == (archive, index)), None)
        if row is None:
            return
        _, _, _, name, count = self.shown[row]
        fresh = self.table_item(archive, index, name, count)
        self.table_list.item(row).setText(fresh.text())
        self.table_list.item(row).setForeground(fresh.foreground())

    def open_table(self, row):
        if row < 0:
            return
        self.search_timer.stop()
        self.line_search.blockSignals(True)
        self.line_search.clear()
        self.line_search.blockSignals(False)
        self.fill_lines([self.shown[row]])

    # ------------------------------------------------------------------ lines

    def search_all(self):
        """every line of every listed table that contains the search text, as it is typed"""
        wanted = self.line_search.text().lower()
        self.table_list.blockSignals(True)
        self.table_list.setCurrentRow(-1)
        self.table_list.blockSignals(False)
        if not wanted:
            self.lines.setRowCount(0)
            self.show_line(None)
            return self.status()
        self.fill_lines(self.shown, wanted)
        self.status(f"{self.lines.rowCount()} lines contain '{self.line_search.text()}' in {len(self.shown)} tables")

    def fill_lines(self, tables, wanted=""):
        self.lines.setColumnHidden(0, len(tables) == 1)
        self.lines.blockSignals(True)
        self.lines.setRowCount(0)
        self.show_line(None)
        self.records = {(archive, index): self.game.edited(archive, index) for archive, index, _, _, _ in tables}
        rows = [(archive, index, name, n, slot, fixed, text)
                for archive, index, _, name, _ in tables
                for n, (fixed, strings) in enumerate(self.records[(archive, index)][1])
                for slot, text in enumerate(strings) if text and wanted in text.lower()]
        if wanted:   # exact line first, then lines starting with the text, then the rest; shorter lines first within a group
            rows.sort(key=lambda row: (0 if row[6].lower() == wanted else 1 if row[6].lower().startswith(wanted) else 2, len(row[6])))
        self.lines.setRowCount(len(rows))
        for row, (archive, index, name, n, slot, fixed, text) in enumerate(rows):
            edited = (n, slot) in self.game.edits.get((archive, index), {})
            cells = [QTableWidgetItem(name), QTableWidgetItem(f"{n}.{slot}" if slot else str(n)),
                     QTableWidgetItem(f"{int.from_bytes(fixed[:4], 'little'):08x}"), self.text_item(text, edited)]
            cells[0].setData(Qt.UserRole, (archive, index, n, slot))
            for column, cell in enumerate(cells):
                if column < 3:
                    cell.setFlags(cell.flags() & ~Qt.ItemIsEditable)
                self.lines.setItem(row, column, cell)
        for column in range(3):
            self.lines.resizeColumnToContents(column)
        self.lines.blockSignals(False)

    def text_item(self, text, edited):
        item = QTableWidgetItem(text.replace("\n", "⏎ "))
        item.setForeground(Qt.darkYellow if edited else self.palette().text())
        return item

    def current_key(self):
        """(archive, index, record, slot) of the selected row"""
        item = self.lines.item(self.lines.currentRow(), 0)
        return item.data(Qt.UserRole) if item else None

    def pick_line(self, *_):
        self.show_line(self.current_key())

    def show_line(self, key):
        self.showing = True
        if key is None:
            self.original.setText("Select a line")
            self.edit.setPlainText("")
        else:
            archive, index, n, slot = key
            fixed, strings = self.records[(archive, index)][1][n]
            self.original.setText(f"{self.lines.item(self.lines.currentRow(), 0).text()}, line {n}, "
                                  f"id {int.from_bytes(fixed[:4], 'little'):08x}, {len(strings[slot])} characters")
            self.edit.setPlainText(strings[slot])
        self.showing = False

    def apply_line(self, new):
        """the current line becomes new, in the edits, the grid and the box"""
        key = self.current_key()
        if key is None:
            return
        archive, index, n, slot = key
        records = self.records[(archive, index)][1]
        if new == records[n][1][slot]:
            return
        original = self.game.original(archive, index)[1][n][1][slot]
        self.game.set_line(archive, index, n, slot, new, original)
        records[n][1][slot] = new
        self.lines.blockSignals(True)
        self.lines.setItem(self.lines.currentRow(), 3, self.text_item(new, new != original))
        self.lines.blockSignals(False)
        if self.edit.toPlainText() != new:
            self.show_line(key)
        self.refresh_table_item(archive, index)
        self.status()

    def box_edited(self):
        if not self.showing:
            self.apply_line(self.edit.toPlainText())

    def cell_edited(self, item):
        if item.column() == 3 and item.row() == self.lines.currentRow():
            self.apply_line(item.text().replace("⏎ ", "\n"))

    def revert_line(self):
        key = self.current_key()
        if key is None:
            return
        archive, index, n, slot = key
        self.apply_line(self.game.original(archive, index)[1][n][1][slot])

    # ------------------------------------------------------------------ json, patch, restore

    def export_json(self):
        language = self.language.currentText()
        path, _ = QFileDialog.getSaveFileName(self, f"Export every {language} line", f"aot3_text_{language}.json", "JSON (*.json)")
        if not path:
            return
        self.status("Exporting...")
        QApplication.processEvents()
        self.game.export(path, language)
        self.status(f"Exported every {language} line of both archives to {path}")

    def import_json(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import lines", "", "JSON (*.json)")
        if not path:
            return
        try:
            changed = self.game.import_(path)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            return QMessageBox.critical(self, "Import failed", str(error))
        row = self.table_list.currentRow()
        self.fill_tables()
        self.table_list.setCurrentRow(row)
        self.status(f"Imported {changed} changed lines from {Path(path).name}, nothing written to the game yet")

    def apply_patch(self):
        if not self.game.edits:
            return self.status("No edits to apply")
        if QMessageBox.question(self, "Apply Patch", f"Write {self.game.edit_count} edits in {len(self.game.edits)} tables "
                                                     f"into the game's archives?\n\nClose the game first.") != QMessageBox.Yes:
            return
        written = self.game.patch()
        self.game.edits = {}
        self.game = Game(self.game.folder)
        row = self.table_list.currentRow()
        self.fill_tables()
        self.table_list.setCurrentRow(row)
        self.status(f"Patched {', '.join(written)} (originals kept in {BACKUP_FOLDER})")

    def about(self):
        QMessageBox.about(self, "About", "<h3>AOT3 Subtitle Editor</h3>"
                                         "<p>Made by thunderlol</p>"
                                         '<p><a href="https://reddit.com/u/_Thunderlol_">u/_Thunderlol_</a></p>'
                                         '<p>AOT3 Discord: <a href="https://discord.com/invite/t8SwB7kkjy">https://discord.com/invite/t8SwB7kkjy</a></p>')

    def restore(self):
        if QMessageBox.question(self, "Restore", "Put the original archives back?\n\nClose the game first.") != QMessageBox.Yes:
            return
        restored = self.game.restore()
        self.game = Game(self.game.folder)
        self.fill_tables()
        self.status(f"Restored {', '.join(restored)}" if restored else "No backup to restore")


STYLE = """
QWidget { background: #1F1F1F; color: #E6E6E6; }
QLineEdit, QPlainTextEdit, QListWidget, QTableWidget, QComboBox { background: #262626; border: 1px solid #3A3A3A; }
QHeaderView::section { background: #2B2B2B; border: 1px solid #3A3A3A; padding: 3px; }
QTableWidget { gridline-color: #3A3A3A; }
QPushButton { background: #2E2E2E; border: 1px solid #444; padding: 4px 12px; }
QPushButton:hover { background: #3A3A3A; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled { color: #777; }
QListWidget::item:selected, QTableWidget::item:selected { background: #3D5A80; color: #FFFFFF; }
QComboBox QAbstractItemView { background: #262626; selection-background-color: #3D5A80; }
"""

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    font = app.font()
    font.setPointSizeF(font.pointSizeF() * 1.05)
    app.setFont(font)
    window = Editor()
    window.show()
    x, y = window.x(), window.y()   # Windows reuses the last position, which may be off screen
    if x < 0:
        x = 30
    if y < 0:
        y = 30
    window.move(x, y)
    sys.exit(app.exec())
