"""Welcome overlay widget and QSettings-backed Recent Files management."""

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

MAX_RECENT_FILES = 8
RECENT_FILES_SETTINGS_KEY = "recent_pdf_files"


def load_recent_files(settings, *, existing_only: bool = True) -> list[str]:
    """Read normalized recent PDF paths from QSettings."""
    if settings is None:
        return []
    raw = settings.value(RECENT_FILES_SETTINGS_KEY, [])
    if isinstance(raw, str):
        items = [raw] if raw else []
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw if x]
    else:
        items = []

    seen = set()
    result = []
    for path in items:
        norm = os.path.abspath(path)
        key = os.path.normcase(norm)
        if key in seen:
            continue
        if existing_only and not os.path.isfile(norm):
            continue
        seen.add(key)
        result.append(norm)
        if len(result) >= MAX_RECENT_FILES:
            break
    return result


def record_recent_file(settings, file_path: str) -> list[str]:
    """Prepend file_path to the recent files list in QSettings and return the updated list."""
    if settings is None or not file_path:
        return []
    norm = os.path.abspath(file_path)
    norm_key = os.path.normcase(norm)
    existing = load_recent_files(settings, existing_only=False)
    updated = [norm]
    for p in existing:
        if os.path.normcase(p) != norm_key:
            updated.append(p)
        if len(updated) >= MAX_RECENT_FILES:
            break
    settings.setValue(RECENT_FILES_SETTINGS_KEY, updated)
    return updated


def clear_recent_files(settings) -> None:
    """Clear the persisted recent files list."""
    if settings is not None:
        settings.setValue(RECENT_FILES_SETTINGS_KEY, [])


class WelcomeOverlay(QWidget):
    """Centered start card displayed over the empty canvas before any PDF is loaded."""

    def __init__(self, editor):
        super().__init__(editor.view)
        self.editor = editor
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("""
            WelcomeOverlay {
                background-color: transparent;
            }
            QFrame#welcomeCard {
                background-color: #252526;
                border: 1px solid #3e3e42;
                border-radius: 12px;
            }
            QLabel#welcomeTitle {
                color: #ffffff;
                font-size: 20px;
                font-weight: bold;
            }
            QLabel#welcomeSubtitle {
                color: #aaaaaa;
                font-size: 13px;
            }
            QLabel#recentHeader {
                color: #bbbbbb;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton#primaryAction {
                background-color: #007acc;
                border: 1px solid #0099ff;
                border-radius: 6px;
                padding: 9px 18px;
                font-size: 13px;
                font-weight: bold;
                color: #ffffff;
            }
            QPushButton#primaryAction:hover {
                background-color: #168ad8;
            }
            QPushButton#secondaryAction {
                background-color: #333333;
                border: 1px solid #4a4a4f;
                border-radius: 6px;
                padding: 9px 18px;
                font-size: 13px;
                font-weight: bold;
                color: #e0e0e0;
            }
            QPushButton#secondaryAction:hover {
                background-color: #3e3e42;
                color: #ffffff;
            }
            QPushButton#recentItem {
                background-color: #2d2d30;
                border: 1px solid #3a3a3e;
                border-radius: 5px;
                padding: 6px 10px;
                font-size: 12px;
                font-weight: normal;
                color: #d4d4d4;
                text-align: left;
            }
            QPushButton#recentItem:hover {
                background-color: #37373d;
                border-color: #007acc;
                color: #ffffff;
            }
            QPushButton#clearRecent {
                background-color: transparent;
                border: none;
                color: #888888;
                font-size: 11px;
                font-weight: normal;
                padding: 2px 4px;
            }
            QPushButton#clearRecent:hover {
                color: #cccccc;
                text-decoration: underline;
            }
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.card = QFrame(self)
        self.card.setObjectName("welcomeCard")
        self.card.setFixedWidth(480)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(28, 24, 28, 24)
        card_layout.setSpacing(14)

        title = QLabel("Minimal PDF Editor")
        title.setObjectName("welcomeTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(title)

        subtitle = QLabel("Drop a PDF or image file anywhere here to get started.")
        subtitle.setObjectName("welcomeSubtitle")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setWordWrap(True)
        card_layout.addWidget(subtitle)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.btn_open = QPushButton("📂 Open PDF (Ctrl+O)")
        self.btn_open.setObjectName("primaryAction")
        self.btn_open.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_open.clicked.connect(self.editor.open_pdf_dialog)
        btn_row.addWidget(self.btn_open)

        self.btn_new = QPushButton("📄 New Blank PDF (Ctrl+N)")
        self.btn_new.setObjectName("secondaryAction")
        self.btn_new.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_new.clicked.connect(self.editor.new_blank_pdf)
        btn_row.addWidget(self.btn_new)

        card_layout.addLayout(btn_row)

        self.recent_container = QWidget(self.card)
        self.recent_layout = QVBoxLayout(self.recent_container)
        self.recent_layout.setContentsMargins(0, 8, 0, 0)
        self.recent_layout.setSpacing(6)
        card_layout.addWidget(self.recent_container)

        outer.addWidget(self.card)
        self.refresh_recent_files()

    def refresh_recent_files(self):
        """Rebuild the clickable recent files section inside the welcome card."""
        while self.recent_layout.count():
            child = self.recent_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
            elif child.layout() is not None:
                sub = child.layout()
                while sub.count():
                    sc = sub.takeAt(0)
                    if sc.widget() is not None:
                        sc.widget().deleteLater()

        recents = load_recent_files(getattr(self.editor, "settings", None), existing_only=True)
        if not recents:
            self.recent_container.hide()
            self.reposition()
            return

        self.recent_container.show()
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 2)
        lbl = QLabel("Recent Files")
        lbl.setObjectName("recentHeader")
        header_row.addWidget(lbl)
        header_row.addStretch()

        btn_clear = QPushButton("Clear")
        btn_clear.setObjectName("clearRecent")
        btn_clear.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_clear.clicked.connect(self._on_clear_recent)
        header_row.addWidget(btn_clear)
        self.recent_layout.addLayout(header_row)

        for path in recents[:6]:
            name = os.path.basename(path)
            parent_dir = os.path.basename(os.path.dirname(path))
            display = f"📄 {name}   ({parent_dir})" if parent_dir else f"📄 {name}"
            btn = QPushButton(display)
            btn.setObjectName("recentItem")
            btn.setToolTip(path)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _checked=False, p=path: self.editor.open_recent_pdf(p))
            self.recent_layout.addWidget(btn)

        self.reposition()

    def _on_clear_recent(self):
        clear_recent_files(getattr(self.editor, "settings", None))
        self.refresh_recent_files()

    def reposition(self):
        """Center the overlay card inside the parent QGraphicsView without blocking empty margins."""
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        pw = parent.width()
        ph = parent.height()
        w = min(self.sizeHint().width(), max(320, pw - 40))
        h = min(self.sizeHint().height(), max(180, ph - 40))
        self.resize(w, h)
        self.move(max(0, (pw - w) // 2), max(0, (ph - h) // 2))
