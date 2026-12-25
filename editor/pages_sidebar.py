"""Collapsible left-hand sidebar with Page Thumbnails, Bookmarks (TOC), and Notes/Comments tabs."""

import pymupdf as fitz
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QIcon, QImage, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem

_SIDEBAR_STYLE = """
    PagesSidebarWidget {
        background-color: #252526;
        border-right: 1px solid #3e3e42;
    }
    QLabel {
        color: #cccccc;
        font-size: 12px;
        font-weight: bold;
    }
    QTabWidget::pane {
        border: none;
        background-color: #252526;
    }
    QTabBar::tab {
        background-color: #2d2d30;
        color: #bbbbbb;
        padding: 5px 7px;
        font-size: 11px;
        font-weight: bold;
        border: 1px solid #3e3e42;
        border-bottom: none;
        border-top-left-radius: 4px;
        border-top-right-radius: 4px;
    }
    QTabBar::tab:selected {
        background-color: #007acc;
        color: #ffffff;
    }
    QListWidget, QTreeWidget {
        background-color: #1e1e1e;
        border: 1px solid #333337;
        border-radius: 4px;
        color: #cccccc;
        font-size: 12px;
        outline: none;
    }
    QListWidget::item, QTreeWidget::item {
        padding: 5px;
        border-radius: 4px;
    }
    QListWidget::item:hover, QTreeWidget::item:hover {
        background-color: #2d2d30;
    }
    QListWidget::item:selected, QTreeWidget::item:selected {
        background-color: #094771;
        color: #ffffff;
    }
    QPushButton {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 4px;
        padding: 4px 6px;
        font-size: 11px;
        font-weight: bold;
        color: #cccccc;
    }
    QPushButton:hover {
        background-color: #3e3e42;
        color: #ffffff;
    }
    QPushButton:disabled {
        background-color: #2a2a2a;
        color: #666666;
    }
    QSpinBox {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 4px;
        padding: 2px 6px;
        color: #ffffff;
        font-size: 12px;
    }
"""

_THUMB_MAX_W = 128
_THUMB_MAX_H = 160


class PagesSidebarWidget(QWidget):
    """Multi-tab navigation panel: Page Thumbnails, Bookmarks (TOC), and Comments/Notes overview."""

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self._syncing = False
        self.setMinimumWidth(245)
        self.setMaximumWidth(340)
        self.setStyleSheet(_SIDEBAR_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        self.tabs = QTabWidget(self)
        self.tabs.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tabs.tabBar().setUsesScrollButtons(False)
        self._build_pages_tab()
        self._build_toc_tab()
        self._build_notes_tab()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        self._update_buttons_enabled()

    def _build_pages_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(2, 6, 2, 2)
        layout.setSpacing(6)

        header_row = QHBoxLayout()
        header_row.setSpacing(6)
        header_row.addWidget(QLabel("Go to:"))
        header_row.addStretch()

        self.spin_goto = QSpinBox()
        self.spin_goto.setRange(1, 1)
        self.spin_goto.setToolTip("Jump to page number")
        self.spin_goto.setFixedWidth(64)
        self.spin_goto.editingFinished.connect(self._on_goto_entered)
        header_row.addWidget(self.spin_goto)
        layout.addLayout(header_row)

        row1 = QHBoxLayout()
        row1.setSpacing(4)
        self.btn_rot_left = self._make_btn("⟲", "Rotate page 90° left", self._on_rotate_left)
        self.btn_rot_right = self._make_btn("⟳", "Rotate page 90° right", self._on_rotate_right)
        self.btn_move_up = self._make_btn("↑", "Move page up", self._on_move_up)
        self.btn_move_down = self._make_btn("↓", "Move page down", self._on_move_down)
        for b in (self.btn_rot_left, self.btn_rot_right, self.btn_move_up, self.btn_move_down):
            row1.addWidget(b)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(4)
        self.btn_dup = self._make_btn("📋 Dup", "Duplicate selected page", self._on_duplicate)
        self.btn_extract = self._make_btn("✂️ Split", "Extract pages to a new PDF", self._on_extract)
        self.btn_del = self._make_btn("🗑️", "Delete selected page", self._on_delete)
        row2.addWidget(self.btn_dup)
        row2.addWidget(self.btn_extract)
        row2.addWidget(self.btn_del)
        layout.addLayout(row2)

        self.list_widget = QListWidget(tab)
        self.list_widget.setViewMode(QListWidget.ViewMode.ListMode)
        self.list_widget.setIconSize(QSize(_THUMB_MAX_W, _THUMB_MAX_H))
        self.list_widget.setSpacing(4)
        self.list_widget.setDragEnabled(True)
        self.list_widget.setAcceptDrops(True)
        self.list_widget.setDropIndicatorShown(True)
        self.list_widget.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.list_widget.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_widget.itemClicked.connect(self._on_item_clicked)
        self.list_widget.model().rowsMoved.connect(self._on_rows_moved)
        layout.addWidget(self.list_widget, 1)

        hint = QLabel("Drag thumbnails to reorder")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setStyleSheet("color: #7f7f7f; font-size: 11px; font-weight: normal;")
        layout.addWidget(hint)

        self.tabs.addTab(tab, "📑 Pages")

    def _build_toc_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(2, 6, 2, 2)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.btn_add_bookmark = self._make_btn("+ Add", "Add bookmark for current page", self._on_add_bookmark)
        self.btn_del_bookmark = self._make_btn("🗑️ Del", "Remove selected bookmark", self._on_del_bookmark)
        bar.addWidget(self.btn_add_bookmark)
        bar.addWidget(self.btn_del_bookmark)
        layout.addLayout(bar)

        self.toc_tree = QTreeWidget(tab)
        self.toc_tree.setHeaderHidden(True)
        self.toc_tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toc_tree.itemClicked.connect(self._on_toc_clicked)
        layout.addWidget(self.toc_tree, 1)

        self.lbl_toc_empty = QLabel("No bookmarks in this PDF.")
        self.lbl_toc_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_toc_empty.setStyleSheet("color: #7f7f7f; font-size: 11px; font-weight: normal;")
        layout.addWidget(self.lbl_toc_empty)

        self.tabs.addTab(tab, "🔖 TOC")

    def _build_notes_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(2, 6, 2, 2)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("Notes & Redactions"))
        bar.addStretch()
        self.btn_refresh_notes = self._make_btn("🔄", "Refresh list", self.refresh_notes)
        self.btn_refresh_notes.setFixedWidth(28)
        bar.addWidget(self.btn_refresh_notes)
        layout.addLayout(bar)

        self.notes_list = QListWidget(tab)
        self.notes_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.notes_list.itemClicked.connect(self._on_note_clicked)
        layout.addWidget(self.notes_list, 1)

        self.lbl_notes_empty = QLabel("No highlights or notes yet.")
        self.lbl_notes_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_notes_empty.setStyleSheet("color: #7f7f7f; font-size: 11px; font-weight: normal;")
        layout.addWidget(self.lbl_notes_empty)

        self.tabs.addTab(tab, "💬 Notes")

    def _make_btn(self, text: str, tooltip: str, slot) -> QPushButton:
        btn = QPushButton(text)
        btn.setToolTip(tooltip)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.clicked.connect(slot)
        return btn

    def _selected_page_index(self) -> int:
        row = self.list_widget.currentRow()
        if row >= 0:
            return row
        return self.editor._get_current_page_index()

    @staticmethod
    def _doc_page_count(doc) -> int:
        if doc is None:
            return 0
        try:
            return len(doc)
        except TypeError:
            return 0

    def _update_buttons_enabled(self):
        doc = getattr(self.editor, "doc", None)
        count = self._doc_page_count(doc)
        has_doc = count > 0
        multi = count > 1
        cur = self._selected_page_index() if has_doc else 0
        self.spin_goto.setEnabled(has_doc)
        self.btn_rot_left.setEnabled(has_doc)
        self.btn_rot_right.setEnabled(has_doc)
        self.btn_dup.setEnabled(has_doc)
        self.btn_extract.setEnabled(has_doc)
        self.btn_del.setEnabled(multi)
        self.btn_move_up.setEnabled(multi and cur > 0)
        self.btn_move_down.setEnabled(multi and cur < count - 1)
        self.btn_add_bookmark.setEnabled(has_doc)
        self.btn_del_bookmark.setEnabled(has_doc and self.toc_tree.topLevelItemCount() > 0)

    @staticmethod
    def _render_thumbnail(page) -> QIcon:
        w = max(1.0, float(page.rect.width))
        h = max(1.0, float(page.rect.height))
        scale = min(_THUMB_MAX_W / w, _THUMB_MAX_H / h)
        scale = max(0.05, min(1.0, scale))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        return QIcon(QPixmap.fromImage(img))

    def refresh_thumbnails(self):
        """Rebuild thumbnails, TOC bookmarks, and notes overview from self.editor."""
        self._syncing = True
        try:
            self.list_widget.clear()
            doc = getattr(self.editor, "doc", None)
            total = self._doc_page_count(doc)
            if total == 0:
                self.spin_goto.setRange(1, 1)
                self.spin_goto.setValue(1)
            else:
                self.spin_goto.blockSignals(True)
                self.spin_goto.setRange(1, total)
                self.spin_goto.blockSignals(False)

                for idx in range(total):
                    page = doc[idx]
                    icon = self._render_thumbnail(page)
                    item = QListWidgetItem(icon, f"Page {idx + 1}")
                    item.setData(Qt.ItemDataRole.UserRole, idx)
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.list_widget.addItem(item)

                cur = max(0, min(total - 1, self.editor._get_current_page_index()))
                self.list_widget.setCurrentRow(cur)
                self.spin_goto.blockSignals(True)
                self.spin_goto.setValue(cur + 1)
                self.spin_goto.blockSignals(False)
        finally:
            self._syncing = False
            self.refresh_toc()
            self.refresh_notes()
            self._update_buttons_enabled()

    def refresh_toc(self):
        """Populate the Bookmarks tree from doc.get_toc()."""
        self.toc_tree.clear()
        doc = getattr(self.editor, "doc", None)
        if doc is None or self._doc_page_count(doc) == 0:
            self.lbl_toc_empty.show()
            return
        try:
            toc = list(doc.get_toc(simple=True) or [])
        except Exception:
            toc = []

        if not toc:
            self.lbl_toc_empty.show()
            return
        self.lbl_toc_empty.hide()

        stack: list[tuple[int, QTreeWidgetItem]] = []
        for idx, entry in enumerate(toc):
            if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                continue
            level = max(1, int(entry[0]))
            title = str(entry[1] or "Untitled")
            page_num = max(1, int(entry[2]))
            node = QTreeWidgetItem([f"{title}  (p.{page_num})"])
            node.setData(0, Qt.ItemDataRole.UserRole, (idx, page_num - 1))
            node.setToolTip(0, f"{title} — Page {page_num}")

            while stack and stack[-1][0] >= level:
                stack.pop()
            if stack:
                stack[-1][1].addChild(node)
            else:
                self.toc_tree.addTopLevelItem(node)
            stack.append((level, node))
        self.toc_tree.expandAll()

    def refresh_notes(self):
        """List all user Highlights/Comments, Redactions, and foreign PDF Sticky Notes."""
        self.notes_list.clear()
        scene = getattr(self.editor, "scene", None)
        if scene is not None:
            user_entries = []
            for it in scene.items():
                if isinstance(it, HighlightItem):
                    pinfo = self.editor._get_page_for_item(it)
                    pnum = pinfo["page_num"] if pinfo else 0
                    comment = (getattr(it, "comment_text", "") or "").strip()
                    label = f"💬 p.{pnum + 1}: {comment}" if comment else f"🖍️ p.{pnum + 1}: Highlight"
                    user_entries.append((pnum, it.sceneBoundingRect().top(), label, ("scene_item", it, pnum)))
                elif isinstance(it, RedactionItem):
                    pinfo = self.editor._get_page_for_item(it)
                    pnum = pinfo["page_num"] if pinfo else 0
                    user_entries.append((pnum, it.sceneBoundingRect().top(), f"⬛ p.{pnum + 1}: Redaction", ("scene_item", it, pnum)))

            for _p, _y, label, payload in sorted(user_entries, key=lambda e: (e[0], e[1])):
                li = QListWidgetItem(label[:72] + ("…" if len(label) > 72 else ""))
                li.setToolTip(label)
                li.setData(Qt.ItemDataRole.UserRole, payload)
                self.notes_list.addItem(li)

        for note in getattr(self.editor, "_pdf_foreign_notes", []):
            pnum = int(note.get("page_num", 0))
            author = note.get("author", "")
            content = note.get("content", "")
            prefix = f"📌 p.{pnum + 1} ({author}): " if author else f"📌 p.{pnum + 1}: "
            full = prefix + content
            li = QListWidgetItem(full[:72] + ("…" if len(full) > 72 else ""))
            li.setToolTip(full)
            li.setData(Qt.ItemDataRole.UserRole, ("foreign_note", note, pnum))
            self.notes_list.addItem(li)

        self.lbl_notes_empty.setVisible(self.notes_list.count() == 0)

    def _on_tab_changed(self, idx: int):
        if idx == 1:
            self.refresh_toc()
        elif idx == 2:
            self.refresh_notes()
        self._update_buttons_enabled()

    def set_active_page(self, page_idx: int):
        """Highlight page_idx in the sidebar without triggering scroll recursion."""
        if self._syncing:
            return
        count = self.list_widget.count()
        if count <= 0:
            self._update_buttons_enabled()
            return
        idx = max(0, min(count - 1, int(page_idx)))
        self._syncing = True
        try:
            if self.list_widget.currentRow() != idx:
                self.list_widget.setCurrentRow(idx)
            if self.spin_goto.value() != idx + 1:
                self.spin_goto.blockSignals(True)
                self.spin_goto.setValue(idx + 1)
                self.spin_goto.blockSignals(False)
        finally:
            self._syncing = False
            self._update_buttons_enabled()

    def _on_item_clicked(self, item: QListWidgetItem):
        if self._syncing:
            return
        row = self.list_widget.row(item)
        if row >= 0:
            self.editor.jump_to_page(row)
            self._update_buttons_enabled()

    def _on_toc_clicked(self, item: QTreeWidgetItem, _col: int):
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            self.editor.jump_to_page(data[1])

    def _on_note_clicked(self, item: QListWidgetItem):
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) != 3:
            return
        kind, obj, pnum = data
        if kind == "scene_item":
            try:
                if obj.scene() == self.editor.scene:
                    self.editor.scene.clearSelection()
                    obj.setSelected(True)
                    self.editor.view.centerOn(obj)
                    self.editor.on_scroll_changed()
                    return
            except RuntimeError:
                pass
        self.editor.jump_to_page(pnum)

    def _on_add_bookmark(self):
        if hasattr(self.editor, "add_bookmark_dialog"):
            self.editor.add_bookmark_dialog()

    def _on_del_bookmark(self):
        cur = self.toc_tree.currentItem()
        if cur is None:
            return
        data = cur.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and len(data) == 2 and hasattr(self.editor, "delete_bookmark"):
            self.editor.delete_bookmark(data[0])

    def _on_rows_moved(self, *_args):
        if self._syncing:
            return
        new_order = [
            int(self.list_widget.item(r).data(Qt.ItemDataRole.UserRole))
            for r in range(self.list_widget.count())
        ]
        if not self.editor.reorder_pages(new_order):
            self.refresh_thumbnails()

    def _on_goto_entered(self):
        if self._syncing or not getattr(self.editor, "doc", None):
            return
        self.editor.jump_to_page(self.spin_goto.value() - 1)

    def _on_rotate_left(self):
        self.editor.rotate_page(-90, page_idx=self._selected_page_index())

    def _on_rotate_right(self):
        self.editor.rotate_page(90, page_idx=self._selected_page_index())

    def _on_move_up(self):
        cur = self._selected_page_index()
        if cur > 0:
            self.editor.move_page(cur, cur - 1)

    def _on_move_down(self):
        cur = self._selected_page_index()
        if cur + 1 < self._doc_page_count(getattr(self.editor, "doc", None)):
            self.editor.move_page(cur, cur + 1)

    def _on_duplicate(self):
        self.editor.duplicate_page(page_idx=self._selected_page_index())

    def _on_extract(self):
        self.editor.extract_pages()

    def _on_delete(self):
        cur = self._selected_page_index()
        self.editor.jump_to_page(cur)
        self.editor.delete_current_page()
