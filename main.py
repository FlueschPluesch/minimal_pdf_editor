import sys
import os
import platform
import subprocess
import re
try:
    import winreg
except ImportError:
    winreg = None

_DLL_DIR_HANDLES = []


def _ensure_bundled_windows_dlls():
    """Ensure bundled MSVC++ runtime DLLs are registered and preloaded before PyMuPDF/Qt load."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return

    qt_bin_dir = os.path.join(meipass, "PyQt6", "Qt6", "bin")
    search_dirs = [d for d in (qt_bin_dir, meipass) if os.path.isdir(d)]

    add_dll_dir = getattr(os, "add_dll_directory", None)
    if add_dll_dir is not None:
        for d in search_dirs:
            try:
                _DLL_DIR_HANDLES.append(add_dll_dir(d))
            except OSError:
                pass

    import ctypes

    for dll_name in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        for d in search_dirs:
            dll_path = os.path.join(d, dll_name)
            if os.path.isfile(dll_path):
                try:
                    ctypes.WinDLL(dll_path)
                except OSError:
                    pass
                break


_ensure_bundled_windows_dlls()

import fitz  # PyMuPDF
import logging
import traceback
from PyQt6.QtWidgets import (QApplication, QMainWindow, QGraphicsView, QGraphicsScene, 
                             QGraphicsPixmapItem, QGraphicsTextItem, QGraphicsPathItem, QGraphicsRectItem, QGraphicsLineItem,
                             QVBoxLayout, QHBoxLayout,
                             QWidget, QPushButton, QFileDialog, QToolBar,
                             QInputDialog, QMessageBox, QStyle, QProxyStyle, QStyleFactory, QColorDialog, QDoubleSpinBox, QLabel, QComboBox,
                             QMenu, QSizePolicy, QPlainTextEdit, QDialog, QLineEdit)

def get_safe_log_path(filename="log.txt"):
    try:
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        elif sys.platform == "darwin":
            base = os.path.expanduser("~/Library/Logs")
        else:
            base = os.path.expanduser("~/.local/share")
        
        path = os.path.join(base, "MinimalPDFEditor")
        os.makedirs(path, exist_ok=True)
        return os.path.join(path, filename)
    except:
        return filename

IS_UPDATER_MODE = len(sys.argv) >= 3 and sys.argv[1] == "--updater"
LOG_PATH = get_safe_log_path("updater_log.txt" if IS_UPDATER_MODE else "log.txt")

# Configure comprehensive error logging (overwriting on each start)
logging.basicConfig(
    filename=LOG_PATH,
    filemode='w',
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

def global_exception_handler(exc_type, exc_value, exc_traceback):
    logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
    sys.__excepthook__(exc_type, exc_value, exc_traceback)

sys.excepthook = global_exception_handler
logger.info("Application started")
from PyQt6.QtGui import QImage, QPixmap, QFont, QTransform, QWheelEvent, QPen, QColor, QPainter, QCursor, QIcon, QPolygonF, QFontMetricsF, QPainterPath, QShortcut, QKeySequence, QPalette
from PyQt6.QtCore import Qt, QSettings, QRectF, QByteArray, QBuffer, QIODevice, QPointF, QStandardPaths, QSize, QTimer
import os
import json
import base64
import shutil
from updater import (
    DEFAULT_APP_VERSION,
    UpdateCheckDialog,
    cleanup_stale_updater_dirs,
    prepare_and_launch_updater,
    restore_editor_session,
    run_updater_mode,
)

DPI = 150
PDF_ZOOM = DPI / 72.0  # Base rendering zoom from PDF to Scene

def resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(os.path.dirname(__file__))
    return os.path.join(base_path, relative_path)

class MovableTextItem(QGraphicsTextItem):
    def __init__(self, text, font_size=16, letter_spacing=0.0, font_family="Courier New", bold=False, italic=False, underline=False):
        super().__init__(text)
        self.setFlags(QGraphicsTextItem.GraphicsItemFlag.ItemIsMovable | 
                      QGraphicsTextItem.GraphicsItemFlag.ItemIsSelectable |
                      QGraphicsTextItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)
        self.setZValue(1.0)
        self.resizing = False
        self.handle_size = 3
        self.font_family = font_family
        self.font_size = font_size
        self.letter_spacing = letter_spacing
        self.font_bold = bold
        self.font_italic = italic
        self.font_underline = underline

        font = QFont(font_family)
        font.setPointSizeF(float(font_size))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, letter_spacing)
        font.setBold(bold)
        font.setItalic(italic)
        font.setUnderline(underline)
        self.setFont(font)
        self.document().setDocumentMargin(0)
        self.setDefaultTextColor(Qt.GlobalColor.black)
        self.type_str = "text"

    def get_handle_size(self):
        scale = self.scale() if self.scale() > 0 else 1.0
        return 3.0 / scale

    def shape(self):
        path = QPainterPath()
        path.addRect(self.boundingRect())
        return path

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if editor and editor.current_tool is not None:
            super().hoverMoveEvent(event)
            return

        rect = self.boundingRect()
        h_size = self.get_handle_size()
        if event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def mousePressEvent(self, event):
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()

        if event.button() == Qt.MouseButton.RightButton:
            if self.scene():
                self.scene().removeItem(self)
            event.accept()
            return

        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()
            if hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if hasattr(editor, 'bring_to_front'):
                editor.bring_to_front(self)
            
        super().mousePressEvent(event)
        
        rect = self.boundingRect()
        h_size = self.get_handle_size()
        if event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            self.setSelected(True)
            self.resizing = True
            self.orig_scale = self.scale()
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            diff = event.scenePos() - self.orig_scene_pos
            rect = self.boundingRect()
            orig_scene_width = rect.width() * self.orig_scale
            new_scene_width = orig_scene_width + diff.x()
            if new_scene_width > 10:
                new_scale = new_scene_width / rect.width()
                self.setScale(new_scale)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.resizing:
            self.resizing = False
            if self.scene() and self.scene().views():
                editor = self.scene().views()[0].parent_editor
                if hasattr(editor, 'last_scales'):
                    editor.last_scales[self.type_str] = self.scale()
            event.accept()
        else:
            super().mouseReleaseEvent(event)
            
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'show_floating_menu') and self.isSelected():
                editor.show_floating_menu()

    def mouseDoubleClickEvent(self, event):
        rect = self.boundingRect()
        h_size = self.get_handle_size()
        # If clicking on the resize handle, ignore custom editing logic
        if event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            super().mouseDoubleClickEvent(event)
            return

        parent_widget = self.scene().views()[0] if self.scene() and self.scene().views() else None
        text, ok = QInputDialog.getMultiLineText(parent_widget, "Edit Text", "Edit text:", self.toPlainText())
        if ok:
            self.setPlainText(text)
            self.setTransformOriginPoint(self.boundingRect().center())
            # Update floating menu position if needed
            if parent_widget and hasattr(parent_widget.parent_editor, 'show_floating_menu') and self.isSelected():
                parent_widget.parent_editor.show_floating_menu()
        event.accept()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state
        
        if self.isSelected():
            scale = self.scale() if self.scale() > 0 else 1.0
            pen_width = 2.0 / scale
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            rect = self.boundingRect()
            painter.drawRect(rect.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            
            h_size = self.get_handle_size()
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(QRectF(rect.right() - h_size, rect.bottom() - h_size, h_size, h_size))

class CommentBoxItem(QGraphicsTextItem):
    def __init__(self, text, max_width):
        super().__init__()
        self.max_width = max_width
        self.setFlags(QGraphicsTextItem.GraphicsItemFlag.ItemIsSelectable)
        font = QFont("Arial", 12)
        self.setFont(font)
        self.setDefaultTextColor(QColor(255, 255, 255))
        self.document().setDocumentMargin(8)
        self.setZValue(2.0)
        
        self.original_text = text
        self.wrap_to_width(max_width)
        
    def wrap_to_width(self, max_width):
        font = self.font()
        metrics = QFontMetricsF(font)
        # Margin is 8 on each side, so available text width is max_width - 16
        available_width = max_width - 16
        if available_width < 10:
            available_width = 10
        
        final_lines = []
        for paragraph in self.original_text.split('\n'):
            words = paragraph.split(' ')
            current_line = ""
            for word in words:
                test_line = current_line + (" " if current_line else "") + word
                if metrics.horizontalAdvance(test_line) <= available_width:
                    current_line = test_line
                else:
                    if current_line:
                        final_lines.append(current_line)
                    current_line = word
            if current_line:
                final_lines.append(current_line)
                
        self.wrapped_text = "\n".join(final_lines)
        self.setPlainText(self.wrapped_text)
        self.setTextWidth(-1) # Let it naturally size to the longest line
            
    def paint(self, painter, option, widget=None):
        painter.save()
        # Draw background
        rect = self.boundingRect()
        painter.setBrush(QColor(0, 0, 0, 220)) # black, mostly opaque
        painter.setPen(QPen(QColor(100, 100, 100), 1.5)) # grey border
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawRoundedRect(rect, 4, 4)
        painter.restore()
        
        # Draw text
        super().paint(painter, option, widget)

class HighlightItem(QGraphicsRectItem):
    """A semi-transparent coloured rectangle used as a text highlighter."""
    def __init__(self, rect, color):
        super().__init__(rect)
        self.type_str = "highlight"
        self.highlight_color = color
        self.setFlags(
            QGraphicsRectItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsRectItem.GraphicsItemFlag.ItemIsSelectable |
            QGraphicsRectItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(0.5)   # above PDF background, below other elements
        self.resizing = False
        self.handle_size = 3
        self.comment_text = ""
        self.comment_box = None
        self.comment_line = None
        self._apply_color(color)

    def _apply_color(self, color):
        self.highlight_color = color
        fill = QColor(color)
        fill.setAlpha(80)           # ~31 % opacity
        self.setBrush(fill)
        border = QColor(color)
        border.setAlpha(160)
        self.setPen(QPen(border, 1.5))
        
        if self.comment_line:
            self.comment_line.setPen(QPen(border, 2))

    def set_comment(self, text):
        self.comment_text = text
        if not text:
            if self.comment_box:
                self.scene().removeItem(self.comment_box)
                self.comment_box = None
            if self.comment_line:
                self.scene().removeItem(self.comment_line)
                self.comment_line = None
            return

        if not self.comment_box:
            # We will create it with dummy width and update it later
            self.comment_box = CommentBoxItem(text, 100)
            self.scene().addItem(self.comment_box)
        else:
            self.comment_box.original_text = text
        if not self.comment_line:
            self.comment_line = QGraphicsLineItem()
            border = QColor(self.highlight_color)
            border.setAlpha(160)
            self.comment_line.setPen(QPen(border, 2))
            self.scene().addItem(self.comment_line)
            
        self.update_comment_position()

    def update_comment_position(self):
        if not self.comment_box or not self.comment_line: return
        if not self.scene() or not self.scene().views(): return
        
        view = self.scene().views()[0]
        max_pdf_x = 800  # fallback
        editor = getattr(view, 'parent_editor', None)
        if editor and hasattr(editor, 'pdf_bg_items') and editor.pdf_bg_items:
            max_pdf_x = editor.pdf_bg_items[0].sceneBoundingRect().right()
            
        # User requirements: max width 22.5%, 1% right margin inside the PDF
        max_box_width = max_pdf_x * 0.225
        margin_right = max_pdf_x * 0.01
        
        # Re-evaluate text wrapping based on new max_width
        self.comment_box.wrap_to_width(max_box_width)
        box_width = self.comment_box.boundingRect().width()
        # Target position: X = right edge - margin - box width, Y = bottom right Y of highlight
        target_x = max_pdf_x - margin_right - box_width
        
        # Calculate the absolute scene position of the highlight's bottom-right
        scene_bottom_right = self.mapToScene(self.rect().bottomRight())
        target_y = scene_bottom_right.y()
        
        self.comment_box.setPos(target_x, target_y)
        
        # Strictly horizontal line from highlight bottom-right to comment box left edge
        self.comment_line.setLine(scene_bottom_right.x(), scene_bottom_right.y(), target_x, scene_bottom_right.y())

    def itemChange(self, change, value):
        if change == QGraphicsRectItem.GraphicsItemChange.ItemPositionHasChanged:
            self.update_comment_position()
        return super().itemChange(change, value)

    def get_handle_size(self):
        return 3.0

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if editor and editor.current_tool is not None:
            super().hoverMoveEvent(event)
            return

        r = self.rect()
        h = self.get_handle_size()
        pos = event.pos()
        if pos.x() >= r.right() - h and pos.y() >= r.bottom() - h:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def mousePressEvent(self, event):
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()

        if event.button() == Qt.MouseButton.RightButton:
            if self.scene():
                if self.comment_box: self.scene().removeItem(self.comment_box)
                if self.comment_line: self.scene().removeItem(self.comment_line)
                self.scene().removeItem(self)
            event.accept()
            return

        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()
            if hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if hasattr(editor, 'bring_to_front'):
                editor.bring_to_front(self)

        super().mousePressEvent(event)
        r = self.rect()
        h = self.get_handle_size()
        if event.pos().x() >= r.right() - h and event.pos().y() >= r.bottom() - h:
            self.resizing = True
            self.orig_rect = QRectF(r)
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            diff = event.scenePos() - self.orig_scene_pos
            new_w = max(10.0, self.orig_rect.width() + diff.x())
            new_h = max(10.0, self.orig_rect.height() + diff.y())
            self.setRect(QRectF(self.orig_rect.x(), self.orig_rect.y(), new_w, new_h))
            self.update_comment_position()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.resizing = False
        super().mouseReleaseEvent(event)
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'show_floating_menu') and self.isSelected():
                editor.show_floating_menu()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state

        if self.isSelected():
            r = self.rect()
            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(r.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            h = self.get_handle_size()
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(QRectF(r.right() - h, r.bottom() - h, h, h))


class MovablePixmapItem(QGraphicsPixmapItem):
    def __init__(self, pixmap, img_path=None, item_type="image"):
        super().__init__(pixmap)
        self.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.setFlags(QGraphicsPixmapItem.GraphicsItemFlag.ItemIsMovable | 
                      QGraphicsPixmapItem.GraphicsItemFlag.ItemIsSelectable |
                      QGraphicsPixmapItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)
        self.resizing = False
        self.handle_size = 3
        self.img_path = img_path
        self.type_str = item_type
        self.scale_x = 1.0
        self.scale_y = 1.0

    def setScale(self, scale):
        self.scale_x = float(scale)
        self.scale_y = float(scale)
        self.setTransform(QTransform().scale(self.scale_x, self.scale_y))

    def setScaleXY(self, sx, sy):
        self.scale_x = float(sx)
        self.scale_y = float(sy)
        self.setTransform(QTransform().scale(self.scale_x, self.scale_y))

    def get_handle_size(self):
        scale = max(self.scale_x, self.scale_y)
        if scale <= 0: scale = 1.0
        return 3.0 / scale

    def get_handle_area(self, pos):
        rect = self.boundingRect()
        h_size = self.get_handle_size()
        x, y = pos.x(), pos.y()
        in_right = x >= rect.right() - h_size
        in_bottom = y >= rect.bottom() - h_size
        
        if in_right and in_bottom:
            return "corner"
        elif in_right:
            return "right"
        elif in_bottom:
            return "bottom"
        return None

    def redraw(self):
        if not hasattr(self, 'color'): return
        self.prepareGeometryChange()
        bw = getattr(self, 'border_width', 3)
        if self.type_str == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if getattr(self, 'filled', False):
                painter.setBrush(self.color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.type_str == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif self.type_str == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif self.type_str == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "brush":
            if hasattr(self, 'drawing_points') and self.drawing_points:
                existing_pm = self.pixmap()
                if not existing_pm.isNull() and existing_pm.width() > 0 and existing_pm.height() > 0:
                    w = existing_pm.width()
                    h = existing_pm.height()
                else:
                    pad = bw + 2
                    max_x = max(p[0] for p in self.drawing_points)
                    max_y = max(p[1] for p in self.drawing_points)
                    w = max(1, int(max_x + pad))
                    h = max(1, int(max_y + pad))
                pixmap = QPixmap(w, h)
                pixmap.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pixmap)
                pen = QPen(self.color, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                path = QPainterPath()
                for i, p in enumerate(self.drawing_points):
                    if i == 0:
                        path.moveTo(p[0], p[1])
                    else:
                        path.lineTo(p[0], p[1])
                painter.drawPath(path)
                painter.end()
                self.setPixmap(pixmap)

    def shape(self):
        path = QPainterPath()
        path.addRect(self.boundingRect())
        return path

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if editor and editor.current_tool is not None:
            super().hoverMoveEvent(event)
            return

        area = self.get_handle_area(event.pos())
        if area == "corner":
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif area == "right":
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif area == "bottom":
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def mousePressEvent(self, event):
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()
            if hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if hasattr(editor, 'bring_to_front'):
                editor.bring_to_front(self)

        if event.button() == Qt.MouseButton.RightButton:
            if self.scene():
                self.scene().removeItem(self)
            event.accept()
            return
            
        super().mousePressEvent(event)
        
        area = self.get_handle_area(event.pos())
        if area:
            self.setSelected(True)
            self.resizing = True
            self.resize_mode = area
            self.orig_scale_x = self.scale_x
            self.orig_scale_y = self.scale_y
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            diff = event.scenePos() - self.orig_scene_pos
            # Map the scene diff to the item's local rotation orientation
            trans = QTransform().rotate(-self.rotation())
            local_diff = trans.map(diff)
            
            rect = self.boundingRect()
            orig_scene_width = rect.width() * self.orig_scale_x
            orig_scene_height = rect.height() * self.orig_scale_y
            
            new_scale_x = self.orig_scale_x
            new_scale_y = self.orig_scale_y
            
            if self.resize_mode == "corner":
                new_scene_width = orig_scene_width + local_diff.x()
                if new_scene_width > 10:
                    scale_factor = new_scene_width / orig_scene_width
                    new_scale_x = self.orig_scale_x * scale_factor
                    new_scale_y = self.orig_scale_y * scale_factor
            elif self.resize_mode == "right":
                new_scene_width = orig_scene_width + local_diff.x()
                if new_scene_width > 10:
                    new_scale_x = new_scene_width / rect.width()
            elif self.resize_mode == "bottom":
                new_scene_height = orig_scene_height + local_diff.y()
                if new_scene_height > 10:
                    new_scale_y = new_scene_height / rect.height()
                    
            self.setScaleXY(new_scale_x, new_scale_y)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.resizing:
            self.resizing = False
            if self.scene() and self.scene().views():
                editor = self.scene().views()[0].parent_editor
                if hasattr(editor, 'last_scales'):
                    # Save the max scale to use for new items
                    editor.last_scales[self.type_str] = max(self.scale_x, self.scale_y)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'show_floating_menu') and self.isSelected():
                editor.show_floating_menu()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state
        
        if self.isSelected():
            scale_x = self.scale_x if self.scale_x > 0 else 1.0
            scale_y = self.scale_y if self.scale_y > 0 else 1.0
            
            # Use inverse scaling for the pen so the border looks uniform
            painter.save()
            painter.setTransform(QTransform().scale(1/scale_x, 1/scale_y), True)
            
            rect = self.boundingRect()
            scaled_rect = QRectF(rect.x() * scale_x, rect.y() * scale_y, 
                                 rect.width() * scale_x, rect.height() * scale_y)
            
            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(scaled_rect.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            
            h_size = 3.0
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            
            # Corner
            painter.drawRect(QRectF(scaled_rect.right() - h_size, scaled_rect.bottom() - h_size, h_size, h_size))
            # Right edge
            painter.drawRect(QRectF(scaled_rect.right() - h_size, scaled_rect.center().y() - h_size/2, h_size, h_size))
            # Bottom edge
            painter.drawRect(QRectF(scaled_rect.center().x() - h_size/2, scaled_rect.bottom() - h_size, h_size, h_size))
            
            painter.restore()

class FloatingMenu(QWidget):
    def __init__(self, editor):
        super().__init__(editor.view)
        self.editor = editor
        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(4, 4, 4, 4)
        self.layout.setSpacing(4)
        self.setStyleSheet("""
            QWidget {
                background-color: #252526;
                border: 1px solid #3e3e42;
                border-radius: 6px;
            }
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 14px;
                color: #cccccc;
            }
            QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
            QPushButton:pressed { background-color: #007acc; color: #ffffff; }
        """)
        self.btn_comment = QPushButton("💬")
        self.btn_comment.setToolTip("Add/Edit Comment")
        self.btn_comment.clicked.connect(self.editor.add_comment_to_selected)
        self.layout.addWidget(self.btn_comment)
        
        self.btn_color = QPushButton("🎨")
        self.btn_color.setToolTip("Change Color")
        self.btn_color.clicked.connect(self.editor.change_selected_color)
        self.layout.addWidget(self.btn_color)
        
        self.btn_fill = QPushButton("🟩")
        self.btn_fill.setToolTip("Toggle Fill")
        self.btn_fill.clicked.connect(self.editor.toggle_selected_fill)
        self.layout.addWidget(self.btn_fill)
        
        self.btn_duplicate = QPushButton("📋")
        self.btn_duplicate.setToolTip("Duplicate Item (Copy)")
        self.btn_duplicate.clicked.connect(self.editor.duplicate_selected)
        self.layout.addWidget(self.btn_duplicate)
        
        self.btn_delete = QPushButton("🗑️")
        self.btn_delete.setToolTip("Delete Item")
        self.btn_delete.clicked.connect(self.editor.delete_selected)
        self.layout.addWidget(self.btn_delete)
        
        # Give the floating menu its own cursor so it doesn't inherit the view's crosshair
        self.setCursor(Qt.CursorShape.ArrowCursor)
        
        self.hide()

    def show_for_item(self, item):
        self.btn_comment.setVisible(item.type_str == "highlight")
        self.btn_color.setVisible(item.type_str in ["text", "check", "cross", "rect", "circle", "triangle", "highlight"])
        self.btn_fill.setVisible(item.type_str in ["rect", "circle", "triangle"])
        
        if item.type_str in ["rect", "circle", "triangle"]:
            filled = getattr(item, 'filled', False)
            self.btn_fill.setText("🟩" if filled else "⬛")
            
        self.adjustSize()
        self.show()

def create_arrow_icon(direction, color='#cccccc', disabled_color='#555555', active_color='#ffffff', size=16):
    path = QPainterPath()
    if direction == 'left':
        path.moveTo(13, 8)
        path.lineTo(3.5, 8)
        path.moveTo(7.5, 4)
        path.lineTo(3.5, 8)
        path.lineTo(7.5, 12)
    elif direction == 'right':
        path.moveTo(3, 8)
        path.lineTo(12.5, 8)
        path.moveTo(8.5, 4)
        path.lineTo(12.5, 8)
        path.lineTo(8.5, 12)
        
    icon = QIcon()
    for col, mode in [(color, QIcon.Mode.Normal), (disabled_color, QIcon.Mode.Disabled), (active_color, QIcon.Mode.Active)]:
        pix = QPixmap(size, size)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(col), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPath(path)
        p.end()
        icon.addPixmap(pix, mode, QIcon.State.Off)
    return icon

class SearchHighlightItem(QGraphicsRectItem):
    def __init__(self, rect, is_active=False):
        super().__init__(rect)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlags(QGraphicsRectItem.GraphicsItemFlag(0))
        self.is_active = is_active
        self.update_style()

    def set_active(self, is_active):
        if self.is_active != is_active:
            self.is_active = is_active
            self.update_style()
            self.update()

    def update_style(self):
        if self.is_active:
            self.setZValue(6.0)
            self._fill_color = QColor(255, 140, 0, 190)
            self._border_color = QColor(230, 70, 0, 255)
            self._border_width = 2
        else:
            self.setZValue(5.0)
            self._fill_color = QColor(255, 235, 59, 130)
            self._border_color = QColor(230, 180, 0, 180)
            self._border_width = 1

    def paint(self, painter, option, widget=None):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self._border_color, self._border_width)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(self._fill_color)
        painter.drawRoundedRect(self.rect(), 2.0, 2.0)
        painter.restore()


class SearchLineEdit(QLineEdit):
    def __init__(self, parent_editor=None):
        super().__init__()
        self.parent_editor = parent_editor

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            self.clearFocus()
            if self.parent_editor and hasattr(self.parent_editor, 'view'):
                self.parent_editor.view.setFocus()
            event.accept()
            return
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                if self.parent_editor:
                    self.parent_editor.search_prev()
                event.accept()
                return
            else:
                if self.parent_editor:
                    self.parent_editor.search_next()
                event.accept()
                return
        super().keyPressEvent(event)


class PDFGraphicsView(QGraphicsView):
    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)
        self.parent_editor = parent

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        scene_pos = self.mapToScene(event.pos())
        
        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, 'is_drawing', False):
            self.parent_editor.continue_drawing(scene_pos)
            event.accept()
            return

        if self.parent_editor.current_tool == "highlight" and getattr(self.parent_editor, 'highlight_drag_start', None) is not None:
            self.parent_editor.update_highlight_preview(scene_pos)
            event.accept()
            return
            
        if self.parent_editor.current_tool and self.parent_editor.ghost_item:
            rect = self.parent_editor.ghost_item.boundingRect()
            scale = self.parent_editor.ghost_item.scale()
            if self.parent_editor.current_tool == "text":
                self.parent_editor.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.parent_editor.ghost_item.setPos(scene_pos.x() - (rect.width()*scale) / 2, scene_pos.y() - (rect.height()*scale) / 2)

    def wheelEvent(self, event: QWheelEvent):
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            if event.angleDelta().y() > 0:
                self.parent_editor.zoom_in()
            else:
                self.parent_editor.zoom_out()
            event.accept()
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        if self.parent_editor.current_tool:
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                if self.parent_editor.current_tool == "brush":
                    self.parent_editor.start_drawing(scene_pos)
                elif self.parent_editor.current_tool == "highlight":
                    self.parent_editor.start_highlight(scene_pos)
                else:
                    self.parent_editor.apply_tool(scene_pos)
                event.accept()
                return
            elif event.button() == Qt.MouseButton.RightButton:
                self.parent_editor.current_tool = None
                if self.parent_editor.ghost_item:
                    self.scene().removeItem(self.parent_editor.ghost_item)
                    self.parent_editor.ghost_item = None
                if self.parent_editor.highlight_preview_item:
                    self.scene().removeItem(self.parent_editor.highlight_preview_item)
                    self.parent_editor.highlight_preview_item = None
                self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, 'is_drawing', False):
            if event.button() == Qt.MouseButton.LeftButton:
                self.parent_editor.finish_drawing()
                event.accept()
                return
        if self.parent_editor.current_tool == "highlight" and getattr(self.parent_editor, 'highlight_drag_start', None) is not None:
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                self.parent_editor.finish_highlight(scene_pos)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.parent_editor.current_tool:
                self.parent_editor.current_tool = None
                if self.parent_editor.ghost_item:
                    self.scene().removeItem(self.parent_editor.ghost_item)
                    self.parent_editor.ghost_item = None
                if self.parent_editor.highlight_preview_item:
                    self.scene().removeItem(self.parent_editor.highlight_preview_item)
                    self.parent_editor.highlight_preview_item = None
                self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
                event.accept()
                return
            elif getattr(self.parent_editor, 'search_matches', None):
                self.parent_editor.search_input.clear()
                event.accept()
                return

        if event.key() == Qt.Key.Key_Delete:
            self.parent_editor.delete_selected()
            event.accept()
            return

        # Arrow keys: move selected element by 1px, otherwise scroll
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            selected = self.scene().selectedItems()
            if selected:
                self.parent_editor.save_to_history()
                dx, dy = 0, 0
                if event.key() == Qt.Key.Key_Left:
                    dx = -1
                elif event.key() == Qt.Key.Key_Right:
                    dx = 1
                elif event.key() == Qt.Key.Key_Up:
                    dy = -1
                elif event.key() == Qt.Key.Key_Down:
                    dy = 1
                for item in selected:
                    item.moveBy(dx, dy)
                event.accept()
                return

        super().keyPressEvent(event)

class PDFEditor(QMainWindow):
    def __init__(self, skip_first_run=False):
        super().__init__()
        self.setWindowTitle("Minimal PDF Editor")
        self.setGeometry(100, 100, 1024, 768)
        self.setWindowState(Qt.WindowState.WindowMaximized)
        self.setWindowIcon(self.create_app_icon())
        
        self.settings = QSettings("MyCompany", "PDFEditorApp")
        
        # Checkbox "Add date to filename" (default: True)
        self.add_date_to_filename = self.settings.value("add_date_to_filename", True, type=bool)
        
        # Load build version info
        self.build_info = {"version": DEFAULT_APP_VERSION, "build_number": "Unknown", "year": "2026"}
        try:
            version_file = resource_path("version.json")
            if os.path.exists(version_file):
                with open(version_file, "r", encoding="utf-8") as f:
                    loaded_info = json.load(f)
                    if isinstance(loaded_info, dict):
                        self.build_info.update(loaded_info)
        except Exception as e:
            logger.error(f"Failed to load version.json: {e}")
        
        self.doc = None
        self.original_pdf_bytes = None
        self.original_filename = None
        self.current_tool = None
        self.ghost_item = None
        self.last_scales = {}
        self.highlight_color = QColor(255, 235, 0)  # default: yellow
        self.highlight_drag_start = None
        self.highlight_preview_item = None
        self.mark_color = QColor(Qt.GlobalColor.black)
        self.shape_filled = False

        # Search state
        self.search_matches = []
        self.current_search_index = -1
        self.search_highlight_items = []
        
        # Undo/Redo history
        self.undo_stack = []
        self.redo_stack = []
        self.max_history = 254
        
        # Z-order counters to manage stacking
        self.z_highlight = 10.0
        self.z_general = 100.0
        self.z_comment = 1000.0
        self.shape_border_width = 3
        self.is_drawing = False
        self.current_drawing_points = []
        self.current_drawing_path = None
        
        app_data_dir = os.path.join(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation), "MinimalPDFEditor")
        os.makedirs(app_data_dir, exist_ok=True)
        self.signature_path = os.path.join(app_data_dir, "signature.png")
        
        # Check if custom path stored in settings exists
        saved_sig = self.settings.value("signature_path", "")
        if saved_sig and os.path.exists(saved_sig):
            self.signature_path = saved_sig
        elif not os.path.exists(self.signature_path):
            # Fallback search across legacy script and exe directories to migrate existing signature
            candidate_paths = [
                os.path.join(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation), "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "main", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "python", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "Minimal_PDF_Editor", "signature.png"),
                os.path.join(os.path.dirname(__file__), "signature.png")
            ]
            for candidate in candidate_paths:
                if os.path.exists(candidate) and candidate != self.signature_path:
                    try:
                        import shutil
                        shutil.copy2(candidate, self.signature_path)
                        logger.info(f"Restored existing signature from {candidate}")
                        break
                    except Exception as e:
                        logger.error(f"Failed copying candidate signature: {e}")
        
        self.page_rects = [] # stores (page_num, start_y, height)
        self.pdf_bg_items = []
        self._rendered_pdf_scale = None
        self._zoom_rerender_timer = QTimer(self)
        self._zoom_rerender_timer.setSingleShot(True)
        self._zoom_rerender_timer.timeout.connect(self.refresh_pdf_page_pixmaps)
        self.current_pdf_dir = None
        self.session_save_dir = None
        
        # Load last zoom or default to 1.0
        try:
            self.view_zoom = float(self.settings.value("view_zoom", 1.0))
        except (TypeError, ValueError):
            self.view_zoom = 1.0
        
        # Central widget and layout
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)
        
        # Global Dark Theme
        self.setStyleSheet("""
            QMainWindow {
                background-color: #1e1e1e;
            }
            QGraphicsView {
                background-color: #2d2d30;
                border: none;
            }
            QToolBar {
                background-color: #252526;
                border-bottom: 1px solid #3e3e42;
                padding: 8px;
                spacing: 8px;
            }
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 6px 12px;
                font-size: 13px;
                font-weight: bold;
                color: #cccccc;
            }
            QPushButton:hover {
                background-color: #3e3e42;
                border-color: #555555;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #007acc;
                border-color: #007acc;
                color: #ffffff;
            }
            QPushButton:disabled {
                background-color: #2a2a2a;
                border-color: #333333;
                color: #666666;
            }
            QToolBar::separator {
                width: 2px;
                background-color: #3e3e42;
                margin: 0 8px;
            }
            QLineEdit {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 4px 8px;
                color: #ffffff;
                font-size: 13px;
            }
            QLineEdit:hover {
                border-color: #555555;
            }
            QLineEdit:focus {
                border: 1px solid #007acc;
                background-color: #2a2d2e;
            }
            QComboBox {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 4px 8px;
                color: #cccccc;
                font-size: 13px;
            }
            QComboBox:hover {
                border-color: #555555;
                color: #ffffff;
            }
            QComboBox QAbstractItemView {
                background-color: #252526;
                color: #cccccc;
                selection-background-color: #007acc;
                selection-color: #ffffff;
                border: 1px solid #3e3e42;
                padding: 4px;
            }
            QDoubleSpinBox {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding-top: 4px;
                padding-bottom: 4px;
                padding-left: 6px;
                padding-right: 25px;
                color: #cccccc;
                font-size: 13px;
            }
            QDoubleSpinBox:hover {
                border-color: #555555;
                color: #ffffff;
            }
            QDoubleSpinBox QLineEdit {
                background: transparent;
                border: none;
                margin-right: 18px;
            }
        """)

        # Toolbar 1 (File & View)
        self.toolbar1 = QToolBar()
        self.toolbar1.setMovable(False)
        self.addToolBar(self.toolbar1)
        
        self.btn_open = QPushButton("📂 Open PDF")
        self.btn_open.clicked.connect(self.open_pdf_dialog)
        self.toolbar1.addWidget(self.btn_open)
        
        self.btn_edit = QPushButton("✏️ Edit PDF")
        self.btn_edit.clicked.connect(self.edit_pdf)
        self.toolbar1.addWidget(self.btn_edit)
        
        self.btn_save = QPushButton("💾 Save PDF")
        self.btn_save.setShortcut("Ctrl+S")
        self.btn_save.clicked.connect(self.save_pdf)
        self.toolbar1.addWidget(self.btn_save)
        
        self.btn_print = QPushButton("🖨️ Print PDF")
        self.btn_print.setShortcut("Ctrl+P")
        self.btn_print.clicked.connect(self.print_pdf)
        self.toolbar1.addWidget(self.btn_print)
        
        self.toolbar1.addSeparator()

        self.btn_undo = QPushButton("⏪ Undo")
        self.btn_undo.setShortcut("Ctrl+Z")
        self.btn_undo.clicked.connect(self.undo)
        self.btn_undo.setEnabled(False)
        self.toolbar1.addWidget(self.btn_undo)

        self.btn_redo = QPushButton("⏩ Redo")
        self.btn_redo.setShortcut("Ctrl+Y")
        self.btn_redo.clicked.connect(self.redo)
        self.btn_redo.setEnabled(False)
        self.toolbar1.addWidget(self.btn_redo)
        
        self.toolbar1.addSeparator()
        
        self.btn_zoom_in = QPushButton("🔍 Zoom In")
        self.btn_zoom_in.clicked.connect(self.zoom_in)
        self.toolbar1.addWidget(self.btn_zoom_in)
        
        self.btn_zoom_out = QPushButton("🔎 Zoom Out")
        self.btn_zoom_out.clicked.connect(self.zoom_out)
        self.toolbar1.addWidget(self.btn_zoom_out)
        
        self.btn_zoom_reset = QPushButton("🔄 Reset Zoom")
        self.btn_zoom_reset.clicked.connect(self.reset_zoom)
        self.toolbar1.addWidget(self.btn_zoom_reset)

        # Spacer to push search and settings to the right
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.toolbar1.addWidget(spacer)

        # Divider before search
        self.toolbar1.addSeparator()

        # Search field
        self.search_input = SearchLineEdit(self)
        self.search_input.setPlaceholderText("🔍 Find in PDF...")
        self.search_input.setToolTip("Search in PDF (Ctrl+F)")
        self.search_input.setFixedWidth(160)
        self.search_input.setFixedHeight(28)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.on_search_text_changed)
        self.toolbar1.addWidget(self.search_input)

        # Match count label
        self.lbl_search_count = QLabel("0 / 0")
        self.lbl_search_count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
        self.lbl_search_count.setMinimumWidth(45)
        self.toolbar1.addWidget(self.lbl_search_count)

        # Previous match button
        self.btn_search_prev = QPushButton()
        self.btn_search_prev.setIcon(create_arrow_icon('left'))
        self.btn_search_prev.setIconSize(QSize(16, 16))
        self.btn_search_prev.setToolTip("Previous match (Shift+Enter / Shift+F3)")
        self.btn_search_prev.setFixedSize(30, 28)
        self.btn_search_prev.setEnabled(False)
        self.btn_search_prev.clicked.connect(self.search_prev)
        self.toolbar1.addWidget(self.btn_search_prev)

        # Next match button
        self.btn_search_next = QPushButton()
        self.btn_search_next.setIcon(create_arrow_icon('right'))
        self.btn_search_next.setIconSize(QSize(16, 16))
        self.btn_search_next.setToolTip("Next match (Enter / F3)")
        self.btn_search_next.setFixedSize(30, 28)
        self.btn_search_next.setEnabled(False)
        self.btn_search_next.clicked.connect(self.search_next)
        self.toolbar1.addWidget(self.btn_search_next)

        # Divider before settings
        self.toolbar1.addSeparator()

        self.btn_settings = QPushButton("⚙️")
        self.btn_settings.setToolTip("Settings")
        self.btn_settings.setFixedWidth(40)
        self.btn_settings.clicked.connect(self.show_settings_menu)
        self.toolbar1.addWidget(self.btn_settings)

        self.addToolBarBreak()

        # Toolbar 2 (Tools)
        self.toolbar2 = QToolBar()
        self.toolbar2.setMovable(False)
        self.addToolBar(self.toolbar2)
        
        self.btn_text = QPushButton("📝 Text")
        self.btn_text.clicked.connect(self.add_text)
        self.toolbar2.addWidget(self.btn_text)
        
        lbl_font = QLabel(" Font:")
        lbl_font.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_font)
        
        self.combo_font = QComboBox()
        font_list = [
            "Courier New",
            "Consolas",
            "Monaco",
            "Liberation Mono",
            "Fira Code",
            "Arial",
            "Helvetica",
            "Segoe UI",
            "Times New Roman",
            "Georgia",
            "Verdana"
        ]
        self.combo_font.addItems(font_list)
        for idx, f_name in enumerate(font_list):
            self.combo_font.setItemData(idx, QFont(f_name, 11), Qt.ItemDataRole.FontRole)
        self.combo_font.setFixedWidth(150)
        self.combo_font.setFont(QFont("Courier New", 11))
        self.combo_font.currentTextChanged.connect(self.update_font_family)
        self.toolbar2.addWidget(self.combo_font)
        
        btn_fmt_style = """
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 5px;
                color: #cccccc;
            }
            QPushButton:hover {
                background-color: #444444;
                border-color: #555555;
                color: #ffffff;
            }
            QPushButton:checked {
                background-color: #007acc;
                border-color: #0099ff;
                color: #ffffff;
                font-weight: bold;
            }
        """

        self.btn_bold = QPushButton("B")
        self.btn_bold.setCheckable(True)
        self.btn_bold.setFixedSize(32, 28)
        self.btn_bold.setToolTip("Bold")
        self.btn_bold.setStyleSheet(btn_fmt_style + " QPushButton { font-weight: bold; font-size: 14px; }")
        self.btn_bold.clicked.connect(self.toggle_bold)
        self.toolbar2.addWidget(self.btn_bold)

        self.btn_italic = QPushButton("I")
        self.btn_italic.setCheckable(True)
        self.btn_italic.setFixedSize(32, 28)
        self.btn_italic.setToolTip("Italic")
        self.btn_italic.setStyleSheet(btn_fmt_style + " QPushButton { font-style: italic; font-size: 14px; font-family: 'Times New Roman', serif; }")
        self.btn_italic.clicked.connect(self.toggle_italic)
        self.toolbar2.addWidget(self.btn_italic)

        self.btn_underline = QPushButton("U")
        self.btn_underline.setCheckable(True)
        self.btn_underline.setFixedSize(32, 28)
        self.btn_underline.setToolTip("Underline")
        self.btn_underline.setStyleSheet(btn_fmt_style + " QPushButton { text-decoration: underline; font-size: 14px; }")
        self.btn_underline.clicked.connect(self.toggle_underline)
        self.toolbar2.addWidget(self.btn_underline)
        
        lbl_spacing = QLabel(" Spacing:")
        lbl_spacing.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_spacing)
        
        self.spin_spacing = QDoubleSpinBox()
        self.spin_spacing.setRange(-20.0, 50.0)
        self.spin_spacing.setValue(0.0)
        self.spin_spacing.setSingleStep(0.5)
        self.spin_spacing.setDecimals(1)
        self.spin_spacing.setFixedWidth(100)
        self.spin_spacing.valueChanged.connect(self.update_spacing)
        self.toolbar2.addWidget(self.spin_spacing)
        
        self.btn_check = QPushButton("✅ Check")
        self.btn_check.clicked.connect(self.add_check)
        self.toolbar2.addWidget(self.btn_check)
        
        self.btn_cross = QPushButton("❌ Cross")
        self.btn_cross.clicked.connect(self.add_cross)
        self.toolbar2.addWidget(self.btn_cross)
        
        self.toolbar2.addSeparator()
        
        self.btn_rect = QPushButton("⬛ Rect")
        self.btn_rect.clicked.connect(self.add_rect)
        self.toolbar2.addWidget(self.btn_rect)
        
        self.btn_circle = QPushButton("⭕ Circle")
        self.btn_circle.clicked.connect(self.add_circle)
        self.toolbar2.addWidget(self.btn_circle)
        
        self.btn_triangle = QPushButton("🔺 Triangle")
        self.btn_triangle.clicked.connect(self.add_triangle)
        self.toolbar2.addWidget(self.btn_triangle)
        
        self.btn_line = QPushButton("➖ Line")
        self.btn_line.clicked.connect(self.add_line)
        self.toolbar2.addWidget(self.btn_line)
        
        self.btn_brush = QPushButton("🖌️ Brush")
        self.btn_brush.clicked.connect(self.add_brush)
        self.toolbar2.addWidget(self.btn_brush)
        
        self.btn_filled = QPushButton("🟩 Fill: OFF")
        self.btn_filled.clicked.connect(self.toggle_filled)
        self.btn_filled.setCheckable(True)
        self.toolbar2.addWidget(self.btn_filled)
        
        lbl_border = QLabel(" Line Width:")
        lbl_border.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_border)
        
        self.spin_border = QDoubleSpinBox()
        self.spin_border.setRange(0.0, 20.0)
        self.spin_border.setValue(3.0)
        self.spin_border.setSingleStep(1.0)
        self.spin_border.setDecimals(1)
        self.spin_border.setFixedWidth(95)
        self.spin_border.valueChanged.connect(self.update_border)
        self.toolbar2.addWidget(self.spin_border)
        
        lbl_rot = QLabel(" Rotation:")
        lbl_rot.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_rot)
        
        self.spin_rotation = QDoubleSpinBox()
        self.spin_rotation.setRange(-360.0, 360.0)
        self.spin_rotation.setValue(0.0)
        self.spin_rotation.setSingleStep(15.0)
        self.spin_rotation.setDecimals(1)
        self.spin_rotation.setFixedWidth(100)
        self.spin_rotation.valueChanged.connect(self.update_rotation)
        self.toolbar2.addWidget(self.spin_rotation)
        
        self.addToolBarBreak()
        
        # Toolbar 3 (Media & Settings)
        self.toolbar3 = QToolBar()
        self.toolbar3.setMovable(False)
        self.addToolBar(self.toolbar3)
        
        self.btn_color = QPushButton("🎨 Color")
        self.btn_color.clicked.connect(self.set_mark_color)
        self.toolbar3.addWidget(self.btn_color)
        
        self.btn_image = QPushButton("🖼️ Image")
        self.btn_image.clicked.connect(self.add_image)
        self.toolbar3.addWidget(self.btn_image)
        
        self.toolbar3.addSeparator()
        
        self.btn_set_sig = QPushButton("⚙️ Set Signature")
        self.btn_set_sig.clicked.connect(self.set_signature)
        self.toolbar3.addWidget(self.btn_set_sig)
        
        self.btn_add_sig = QPushButton("🖋️ Add Signature")
        self.btn_add_sig.clicked.connect(self.add_signature)
        self.toolbar3.addWidget(self.btn_add_sig)
        
        self.toolbar3.addSeparator()

        # --- Highlight tool ---
        self.btn_highlight = QPushButton("🖍️ Highlight / Comment")
        self.btn_highlight.clicked.connect(self.activate_highlight)
        self.toolbar3.addWidget(self.btn_highlight)

        self.btn_highlight_color = QPushButton()
        self.btn_highlight_color.setToolTip("Highlight Color")
        self.btn_highlight_color.setFixedWidth(32)
        self.btn_highlight_color.clicked.connect(self.set_highlight_color)
        self._update_highlight_color_btn()
        self.toolbar3.addWidget(self.btn_highlight_color)

        self.toolbar3.addSeparator()
        
        self.lbl_page_info = QLabel(" Page: - / - ")
        self.lbl_page_info.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px; margin-right: 5px;")
        self.toolbar3.addWidget(self.lbl_page_info)
        
        self.btn_add_page = QPushButton("📄 Add Blank Page")
        self.btn_add_page.clicked.connect(self.add_blank_page)
        self.toolbar3.addWidget(self.btn_add_page)
        
        self.btn_insert_pdf = QPushButton("📑 Insert PDF")
        self.btn_insert_pdf.clicked.connect(self.insert_pdf)
        self.toolbar3.addWidget(self.btn_insert_pdf)
        
        self.btn_del_page = QPushButton("🗑️ Delete Page")
        self.btn_del_page.clicked.connect(self.delete_current_page)
        self.toolbar3.addWidget(self.btn_del_page)

        # Graphics View
        self.scene = QGraphicsScene()
        self.scene.selectionChanged.connect(self.on_selection_changed)
        self.view = PDFGraphicsView(self.scene, self)
        self.view.verticalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.layout.addWidget(self.view)
        
        self.floating_menu = FloatingMenu(self)
        
        self.apply_zoom()
        
        self.update_undo_redo_buttons()

        # Search shortcuts
        self.shortcut_find = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_find.activated.connect(self.focus_search)
        self.shortcut_find_next = QShortcut(QKeySequence("F3"), self)
        self.shortcut_find_next.activated.connect(self.search_next)
        self.shortcut_find_prev = QShortcut(QKeySequence("Shift+F3"), self)
        self.shortcut_find_prev.activated.connect(self.search_prev)
        
        # Check if we should ask to set as default (only on first start, skipped during update session restore)
        if not skip_first_run:
            QTimer.singleShot(500, self.check_first_run)

        self._screen_change_connected = False

    def showEvent(self, event):
        super().showEvent(event)
        if not self._screen_change_connected and self.windowHandle() is not None:
            self._screen_change_connected = True
            self.windowHandle().screenChanged.connect(
                lambda _scr: self._zoom_rerender_timer.start(120) if self.doc and self.pdf_bg_items else None
            )

    def create_app_icon(self):
        return load_app_icon()

    def zoom_in(self):
        self.view_zoom *= 1.2
        self.apply_zoom()

    def zoom_out(self):
        self.view_zoom /= 1.2
        self.apply_zoom()
        
    def reset_zoom(self):
        self.view_zoom = 1.0
        self.apply_zoom()

    def apply_zoom(self):
        self.settings.setValue("view_zoom", self.view_zoom)
        transform = QTransform()
        transform.scale(self.view_zoom, self.view_zoom)
        self.view.setTransform(transform)
        if self.doc and self.pdf_bg_items:
            self._zoom_rerender_timer.start(120)

    def show_settings_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #252526;
                border: 1px solid #3e3e42;
                color: #cccccc;
            }
            QMenu::item {
                padding: 8px 24px;
            }
            QMenu::item:selected {
                background-color: #3e3e42;
                color: #ffffff;
            }
        """)
        about_action = menu.addAction("ℹ️ About")
        about_action.triggered.connect(self.show_about_dialog)
        
        update_action = menu.addAction("🔄 Check for Updates")
        update_action.triggered.connect(self.check_for_updates)
        
        log_action = menu.addAction("📋 Log")
        log_action.triggered.connect(self.show_log_dialog)
        
        menu.addSeparator()
        
        prefix = "✅ " if self.add_date_to_filename else "⬜ "
        add_date_action = menu.addAction(f"{prefix}Add date to filename")
        add_date_action.triggered.connect(self.toggle_add_date_to_filename)
        
        menu.addSeparator()
        
        default_action = menu.addAction("📌 Set as default PDF editor")
        default_action.triggered.connect(self.set_as_default_pdf_editor)
        
        # Position menu below the settings button
        btn_pos = self.btn_settings.mapToGlobal(self.btn_settings.rect().bottomLeft())
        menu.exec(btn_pos)

    def toggle_add_date_to_filename(self):
        self.add_date_to_filename = not self.add_date_to_filename
        self.settings.setValue("add_date_to_filename", self.add_date_to_filename)

    def show_log_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Application Log")
        dialog.setMinimumSize(800, 600)
        
        layout = QVBoxLayout(dialog)
        
        text_edit = QPlainTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setFont(QFont("Consolas", 10))
        
        log_content = "Log file not found."
        if os.path.exists(LOG_PATH):
            try:
                with open(LOG_PATH, "r", encoding="utf-8") as f:
                    log_content = f.read()
            except Exception as e:
                log_content = f"Error reading log file: {e}"
        
        text_edit.setPlainText(log_content)
        text_edit.verticalScrollBar().setValue(text_edit.verticalScrollBar().maximum())
        layout.addWidget(text_edit)
        
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(dialog.accept)
        layout.addWidget(btn_close)
        
        dialog.exec()

    def show_about_dialog(self):
        app_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        build_year = self.build_info.get("year", "2026")
        pymupdf_version = getattr(fitz, "__version__", "Unknown")
        
        QMessageBox.about(self, "About Minimal PDF Editor",
            f"<h3>Minimal PDF Editor</h3>"
            f"<p>A powerful and easy-to-use PDF editor built with Python and PyQt6.</p>"
            f"<p><b>Author:</b> FlueschPluesch<br>"
            f"<b>Release:</b> {app_version}<br>"
            f"<b>Build Number:</b> {build_num}<br>"
            f"<b>Build Year:</b> {build_year}<br>"
            f"<b>PDF Engine (PyMuPDF):</b> v{pymupdf_version}</p>"
            f"<p>&copy; {build_year} FlueschPluesch</p>"
        )

    def check_for_updates(self):
        current_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        dialog = UpdateCheckDialog(
            self,
            current_version=current_version,
            build_number=build_num,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.update_requested and dialog.release_info:
            prepare_and_launch_updater(
                self,
                dialog.release_info,
                current_version=current_version,
            )

    def set_as_default_pdf_editor(self):
        system = platform.system()
        
        if system == "Windows":
            if winreg is None:
                QMessageBox.warning(self, "Not Supported", "Registry operations are only supported on Windows.")
                return

            # Use full path to python executable and current script, or just exe if frozen
            if getattr(sys, 'frozen', False):
                app_path = sys.executable
            else:
                app_path = f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}"'
            
            # We need to quote the app path if it contains spaces (which it likely does on Windows)
            if getattr(sys, 'frozen', False):
                command = f'"{app_path}" "%1"'
            else:
                command = f'{app_path} "%1"'

            prog_id = "MinimalPDFEditor.AssocFile.PDF"
            exe_name = os.path.basename(sys.executable) if getattr(sys, 'frozen', False) else "python.exe"
            
            try:
                # Clean up legacy direct association that triggers Windows 10/11 UserChoice resets
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.pdf", 0, winreg.KEY_ALL_ACCESS) as key:
                        val, _ = winreg.QueryValueEx(key, "")
                        if val == prog_id:
                            winreg.DeleteValue(key, "")
                except Exception:
                    pass

                # 1. Register ProgID
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}") as key:
                    winreg.SetValue(key, "", winreg.REG_SZ, "PDF Document")
                    with winreg.CreateKey(key, r"DefaultIcon") as icon_key:
                        winreg.SetValue(icon_key, "", winreg.REG_SZ, f'"{sys.executable}",0')
                    with winreg.CreateKey(key, r"shell\open\command") as cmd_key:
                        winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)
                
                # 2. Register OpenWithProgids under .pdf to avoid hash-check issues
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.pdf\OpenWithProgids") as key:
                    winreg.SetValueEx(key, prog_id, 0, winreg.REG_SZ, "")
                    
                # 3. Register as an Application
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\Applications\{exe_name}\shell\open\command") as key:
                    winreg.SetValue(key, "", winreg.REG_SZ, command)
                    
                # 4. Add to Explorer FileExts OpenWithProgids list
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\OpenWithProgids") as key:
                    winreg.SetValueEx(key, prog_id, 0, winreg.REG_SZ, "")
                    
                QMessageBox.information(self, "Success", 
                    "Minimal PDF Editor has been registered in the Windows registry as a valid PDF handler.\n\n"
                    "Windows 10/11 will no longer block or reset the association. You can now use 'Open with' -> 'Choose another app', "
                    "select 'Minimal PDF Editor', and choose 'Always' to set it as default.")
                logger.info("Successfully registered as a PDF handler on Windows")
            except Exception as e:
                logger.error(f"Failed to set as default PDF editor on Windows: {e}")
                QMessageBox.critical(self, "Error", f"Failed to set as default PDF editor: {e}")

        elif system == "Linux":
            try:
                if getattr(sys, 'frozen', False):
                    app_path = sys.executable
                else:
                    app_path = f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}"'
                
                desktop_content = f"""[Desktop Entry]
Name=Minimal PDF Editor
Comment=Edit PDF files
Exec={app_path} %f
Terminal=false
Type=Application
Icon={resource_path('icon.png')}
MimeType=application/pdf;
Categories=Office;Graphics;
"""
                desktop_dir = os.path.expanduser("~/.local/share/applications")
                os.makedirs(desktop_dir, exist_ok=True)
                desktop_file = os.path.join(desktop_dir, "minimal-pdf-editor.desktop")
                
                with open(desktop_file, "w") as f:
                    f.write(desktop_content)
                
                # Update mime database and set as default
                subprocess.run(["xdg-mime", "default", "minimal-pdf-editor.desktop", "application/pdf"], check=True)
                
                QMessageBox.information(self, "Success", "Minimal PDF Editor has been registered and set as the default PDF viewer via xdg-mime.")
                logger.info("Successfully registered as default PDF handler on Linux")
            except Exception as e:
                logger.error(f"Failed to set as default PDF editor on Linux: {e}")
                QMessageBox.critical(self, "Error", f"Failed to set as default PDF editor: {e}")
                
        elif system == "Darwin": # macOS
            QMessageBox.information(self, "macOS Information", 
                "On macOS, the best way to set the default PDF editor is:\n\n"
                "1. Right-click any PDF file in Finder.\n"
                "2. Select 'Get Info'.\n"
                "3. Under 'Open with:', select 'Minimal PDF Editor'.\n"
                "4. Click 'Change All...'.\n\n"
                "If you are using a built .app bundle, this association is handled automatically if configured in the build settings.")
        else:
            QMessageBox.warning(self, "Not Supported", f"Setting default editor is not yet implemented for {system}.")

    def check_first_run(self):
        if not self.settings.value("asked_for_default", False, type=bool):
            reply = QMessageBox.question(self, "Set as Default?", 
                "Would you like to set Minimal PDF Editor as your default PDF handler?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            
            if reply == QMessageBox.StandardButton.Yes:
                self.set_as_default_pdf_editor()
            
            self.settings.setValue("asked_for_default", True)

    def show_floating_menu(self):
        if not hasattr(self, 'scene') or self.scene is None: return
        try:
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1:
            item = items[0]
            self.floating_menu.show_for_item(item)
            
            rect = item.sceneBoundingRect()
            top_center_scene = QPointF(rect.center().x(), rect.top())
            view_pos = self.view.mapFromScene(top_center_scene)
            
            x = view_pos.x() - (self.floating_menu.width() // 2)
            y = view_pos.y() - self.floating_menu.height() - 15
            
            if x < 10:
                x = 10
            elif x + self.floating_menu.width() > self.view.width() - 10:
                x = self.view.width() - self.floating_menu.width() - 10
                
            if y < 10:
                bottom_center_scene = QPointF(rect.center().x(), rect.bottom())
                bottom_view_pos = self.view.mapFromScene(bottom_center_scene)
                y = bottom_view_pos.y() + 15
                
            self.floating_menu.move(int(x), int(y))
            self.floating_menu.raise_()
        else:
            self.floating_menu.hide()

    def _update_highlight_color_btn(self):
        c = self.highlight_color
        self.btn_highlight_color.setStyleSheet(
            f"background-color: rgba({c.red()},{c.green()},{c.blue()},200); "
            f"border: 1px solid #555; border-radius: 4px;"
        )

    def set_highlight_color(self):
        color = QColorDialog.getColor(self.highlight_color, self, "Select Highlight Color")
        if color.isValid():
            self.highlight_color = color
            self._update_highlight_color_btn()

    def activate_highlight(self):
        if not self.doc: return
        # Cancel any active tool first
        if self.current_tool:
            if self.ghost_item:
                self.scene.removeItem(self.ghost_item)
                self.ghost_item = None
            self.current_tool = None
        self.current_tool = "highlight"
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def add_comment_to_selected(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        if isinstance(item, HighlightItem):
            current_text = item.comment_text if hasattr(item, 'comment_text') else ""
            text, ok = QInputDialog.getMultiLineText(self, "Highlight Comment", "Enter your comment:", current_text)
            if ok:
                self.save_to_history()
                item.set_comment(text)
                self.floating_menu.hide()

    def change_selected_color(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        
        if isinstance(item, HighlightItem):
            color = QColorDialog.getColor(item.highlight_color, self, "Select Highlight Color")
            if color.isValid():
                self.save_to_history()
                item._apply_color(color)
            return

        current_color = getattr(item, 'color', Qt.GlobalColor.black)
        if isinstance(item, MovableTextItem):
            current_color = item.defaultTextColor()
            
        color = QColorDialog.getColor(QColor(current_color), self, "Select Item Color")
        if color.isValid():
            self.save_to_history()
            if isinstance(item, MovableTextItem):
                item.setDefaultTextColor(color)
            elif isinstance(item, MovablePixmapItem):
                item.color = color
                item.redraw()

    def toggle_selected_fill(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        if isinstance(item, MovablePixmapItem) and item.type_str in ["rect", "circle", "triangle"]:
            self.save_to_history()
            item.filled = not getattr(item, 'filled', False)
            item.redraw()
            self.show_floating_menu()

    def duplicate_selected(self):
        items = self.scene.selectedItems()
        if not items: return
        src_item = items[0]
        
        self.save_to_history()
        
        # Get target position at mouse cursor location
        cursor_global_pos = QCursor.pos()
        cursor_view_pos = self.view.mapFromGlobal(cursor_global_pos)
        target_scene_pos = self.view.mapToScene(cursor_view_pos)
        
        new_item = None
        
        if isinstance(src_item, MovableTextItem):
            new_item = MovableTextItem(
                src_item.toPlainText(),
                font_size=src_item.font_size,
                letter_spacing=src_item.letter_spacing,
                font_family=getattr(src_item, 'font_family', "Courier New"),
                bold=getattr(src_item, 'font_bold', False),
                italic=getattr(src_item, 'font_italic', False),
                underline=getattr(src_item, 'font_underline', False)
            )
            new_item.setDefaultTextColor(src_item.defaultTextColor())
            new_item.setScale(src_item.scale())
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, MovablePixmapItem):
            new_item = MovablePixmapItem(
                QPixmap(src_item.pixmap()),
                img_path=getattr(src_item, 'img_path', None),
                item_type=src_item.type_str
            )
            new_item.color = getattr(src_item, 'color', Qt.GlobalColor.black)
            new_item.filled = getattr(src_item, 'filled', False)
            new_item.border_width = getattr(src_item, 'border_width', 3)
            new_item.scale_x = getattr(src_item, 'scale_x', src_item.scale())
            new_item.scale_y = getattr(src_item, 'scale_y', src_item.scale())
            if hasattr(src_item, 'drawing_points'):
                new_item.drawing_points = list(src_item.drawing_points)
            new_item.setScale(src_item.scale())
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, HighlightItem):
            new_item = HighlightItem(
                QRectF(src_item.rect()),
                src_item.highlight_color
            )
            if hasattr(src_item, 'comment_text') and src_item.comment_text:
                new_item.set_comment(src_item.comment_text)
                
        if new_item:
            rect = new_item.boundingRect()
            scale = new_item.scale() if new_item.scale() > 0 else 1.0
            new_item.setPos(target_scene_pos.x() - (rect.width() * scale) / 2.0, target_scene_pos.y() - (rect.height() * scale) / 2.0)
            new_item.setTransformOriginPoint(rect.center())
            self.bring_to_front(new_item)
            self.scene.addItem(new_item)
            
            # Immediately focus the new item
            self.scene.clearSelection()
            new_item.setSelected(True)
            self.show_floating_menu()

    def delete_selected(self):
        items_to_del = self.scene.selectedItems()
        if not items_to_del: return
        self.save_to_history()
        for item in items_to_del:
            if isinstance(item, HighlightItem):
                if item.comment_box: self.scene.removeItem(item.comment_box)
                if item.comment_line: self.scene.removeItem(item.comment_line)
            self.scene.removeItem(item)
        self.floating_menu.hide()

    def on_selection_changed(self):
        if not hasattr(self, 'scene') or self.scene is None: return
        try:
            self.show_floating_menu()
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1:
            if isinstance(items[0], MovableTextItem):
                self.spin_spacing.blockSignals(True)
                self.spin_spacing.setValue(items[0].letter_spacing)
                self.spin_spacing.blockSignals(False)
                
                self.combo_font.blockSignals(True)
                idx = self.combo_font.findText(items[0].font_family)
                if idx >= 0:
                    self.combo_font.setCurrentIndex(idx)
                    self.combo_font.setFont(QFont(items[0].font_family, 11))
                self.combo_font.blockSignals(False)

                self.btn_bold.blockSignals(True)
                self.btn_bold.setChecked(getattr(items[0], 'font_bold', False))
                self.btn_bold.blockSignals(False)

                self.btn_italic.blockSignals(True)
                self.btn_italic.setChecked(getattr(items[0], 'font_italic', False))
                self.btn_italic.blockSignals(False)

                self.btn_underline.blockSignals(True)
                self.btn_underline.setChecked(getattr(items[0], 'font_underline', False))
                self.btn_underline.blockSignals(False)
            elif isinstance(items[0], MovablePixmapItem) and hasattr(items[0], 'border_width'):
                self.spin_border.blockSignals(True)
                self.spin_border.setValue(items[0].border_width)
                self.spin_border.blockSignals(False)
        else:
            self.btn_bold.blockSignals(True)
            self.btn_bold.setChecked(False)
            self.btn_bold.blockSignals(False)

            self.btn_italic.blockSignals(True)
            self.btn_italic.setChecked(False)
            self.btn_italic.blockSignals(False)

            self.btn_underline.blockSignals(True)
            self.btn_underline.setChecked(False)
            self.btn_underline.blockSignals(False)

    def toggle_bold(self):
        checked = self.btn_bold.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setBold(checked)
            self.ghost_item.setFont(font)
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovableTextItem):
                self.save_to_history()
                item.font_bold = checked
                font = item.font()
                font.setBold(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())

    def toggle_italic(self):
        checked = self.btn_italic.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setItalic(checked)
            self.ghost_item.setFont(font)
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovableTextItem):
                self.save_to_history()
                item.font_italic = checked
                font = item.font()
                font.setItalic(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())

    def toggle_underline(self):
        checked = self.btn_underline.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setUnderline(checked)
            self.ghost_item.setFont(font)
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovableTextItem):
                self.save_to_history()
                item.font_underline = checked
                font = item.font()
                font.setUnderline(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())

    def update_border(self, val):
        self.shape_border_width = val
        if self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line", "brush"] and self.ghost_item:
            current = self.current_tool
            self.set_tool(current)
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovablePixmapItem) and item.type_str in ["check", "cross", "rect", "circle", "triangle", "line", "brush"]:
                self.save_to_history()
                item.border_width = val
                item.redraw()

    def update_rotation(self, val):
        for item in self.scene.selectedItems():
            if isinstance(item, (MovablePixmapItem, MovableTextItem)):
                self.save_to_history()
                rect = item.boundingRect()
                item.setTransformOriginPoint(rect.center())
                item.setRotation(val)

    def update_font_family(self, family):
        self.combo_font.setFont(QFont(family, 11))
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setFamily(family)
            self.ghost_item.setFont(font)
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovableTextItem):
                self.save_to_history()
                item.font_family = family
                font = item.font()
                font.setFamily(family)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())

    def update_spacing(self, val):
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
            self.ghost_item.setFont(font)
            # Reposition ghost item (left-aligned for text)
            scale = self.ghost_item.scale()
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            self.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            
        for item in self.scene.selectedItems():
            if isinstance(item, MovableTextItem):
                self.save_to_history()
                item.letter_spacing = val
                font = item.font()
                font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())

    def open_pdf_dialog(self):
        last_dir = self.settings.value("last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation))
        file_path, _ = QFileDialog.getOpenFileName(self, "Open PDF", last_dir, "PDF Files (*.pdf)")
        if file_path:
            self.open_pdf_file(file_path)

    def open_pdf_file(self, file_path):
        if file_path:
            self.settings.setValue("last_pdf_dir", os.path.dirname(file_path))
            self.current_pdf_dir = os.path.dirname(file_path)
            # Store the original filename (without extension) for save suggestions
            self.original_filename = os.path.splitext(os.path.basename(file_path))[0]
            
            with open(file_path, "rb") as f:
                raw_bytes = f.read()
                
            temp_doc = fitz.open("pdf", raw_bytes)
            
            if "original_pdf" in temp_doc.embfile_names() and "editor_state" in temp_doc.embfile_names():
                self.original_pdf_bytes = temp_doc.embfile_get("original_pdf")
                state_json = temp_doc.embfile_get("editor_state").decode("utf-8")
                self.doc = fitz.open("pdf", self.original_pdf_bytes)
                self.load_pdf()
                self.restore_state(state_json)
            else:
                self.original_pdf_bytes = raw_bytes
                self.doc = temp_doc
                self.load_pdf()

    def _get_target_pdf_render_scale(self):
        """Compute native physical pixel scale for crisp PDF rendering at current zoom & display DPI."""
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        dpr = max(1.0, dpr)
        page_count = len(self.doc) if self.doc else 1
        max_scale = 2.0 if page_count > 30 else 3.0
        return max(0.35, min(max_scale, float(self.view_zoom) * dpr))

    def _render_page_pixmap(self, page, render_scale=None):
        """Render a PDF page natively at target screen resolution while preserving exact 150-DPI scene bounds."""
        base_irect = (page.rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect
        base_w = max(1, base_irect.width)
        base_h = max(1, base_irect.height)

        eff_scale = render_scale if render_scale is not None else self._get_target_pdf_render_scale()
        mat = fitz.Matrix(PDF_ZOOM * eff_scale, PDF_ZOOM * eff_scale)
        pix = page.get_pixmap(matrix=mat, alpha=False)

        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(img)
        return pixmap, base_w, base_h, eff_scale

    @staticmethod
    def _apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h):
        bg_item.setPixmap(pixmap)
        bg_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        sx = base_w / max(1, pixmap.width())
        sy = base_h / max(1, pixmap.height())
        bg_item.setTransform(QTransform.fromScale(sx, sy))

    def refresh_pdf_page_pixmaps(self, force_scale=None):
        """Re-render PDF page backgrounds in-place to match current zoom/DPI without disturbing annotations."""
        if not self.doc or not self.pdf_bg_items:
            return
        if len(self.pdf_bg_items) != len(self.doc):
            return

        target_scale = force_scale if force_scale is not None else self._get_target_pdf_render_scale()
        if (
            force_scale is None
            and self._rendered_pdf_scale is not None
            and abs(target_scale - self._rendered_pdf_scale) / max(self._rendered_pdf_scale, 0.01) < 0.05
        ):
            return

        for page_num in range(len(self.doc)):
            page = self.doc[page_num]
            pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=target_scale)
            self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
        self._rendered_pdf_scale = target_scale

    def load_pdf(self):
        if not self.doc: return
        self._zoom_rerender_timer.stop()
        self.scene.clear()
        self.page_rects = []
        self.pdf_bg_items = []
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        
        current_y = 0
        spacing = 20 # pixels between pages
        eff_scale = self._get_target_pdf_render_scale()
        
        for page_num in range(len(self.doc)):
            page = self.doc[page_num]
            pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=eff_scale)
            
            bg_item = self.scene.addPixmap(pixmap)
            bg_item.setPos(0, current_y)
            self._apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h)
            self.pdf_bg_items.append(bg_item)
            
            self.page_rects.append({
                'page_num': page_num,
                'start_y': current_y,
                'height': base_h
            })
            
            current_y += base_h + spacing

        self._rendered_pdf_scale = eff_scale
        self.scene.setSceneRect(self.scene.itemsBoundingRect())
        self.on_scroll_changed()

        if hasattr(self, 'search_input') and self.search_input.text().strip():
            self.perform_search()
        else:
            if hasattr(self, 'lbl_search_count'):
                self.lbl_search_count.setText("0 / 0")
                self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            if hasattr(self, 'btn_search_prev'):
                self.btn_search_prev.setEnabled(False)
            if hasattr(self, 'btn_search_next'):
                self.btn_search_next.setEnabled(False)

    def set_tool(self, tool_name):
        self.current_tool = tool_name
        if tool_name == "brush":
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.view.viewport().setCursor(Qt.CursorShape.BlankCursor)
        
        if self.ghost_item:
            self.scene.removeItem(self.ghost_item)
            self.ghost_item = None
            
        bw = self.shape_border_width
        
        if tool_name == "text":
            self.ghost_item = QGraphicsTextItem("Text")
            font = QFont(self.combo_font.currentText(), 16)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, self.spin_spacing.value())
            font.setBold(self.btn_bold.isChecked())
            font.setItalic(self.btn_italic.isChecked())
            font.setUnderline(self.btn_underline.isChecked())
            self.ghost_item.setFont(font)
            self.ghost_item.setDefaultTextColor(Qt.GlobalColor.black)
        elif tool_name == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            
            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                
            if tool_name == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool_name == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool_name == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
                
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "image":
            self.ghost_item = QGraphicsTextItem("🖼️")
            font = QFont("Arial", 28)
            self.ghost_item.setFont(font)
        elif tool_name == "signature":
            pixmap = QPixmap(self.signature_path)
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            self.ghost_item = QGraphicsPixmapItem(pixmap)

        if self.ghost_item:
            self.ghost_item.setOpacity(0.5)
            self.ghost_item.setZValue(10000.0)  # Make sure the preview item is always drawn on top of all other graphics items
            scale = self.last_scales.get(tool_name, 1.0)
            self.ghost_item.setScale(scale)
            self.scene.addItem(self.ghost_item)
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            rect = self.ghost_item.boundingRect()
            if tool_name == "text":
                self.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.ghost_item.setPos(scene_pos.x() - (rect.width()*scale) / 2, scene_pos.y() - (rect.height()*scale) / 2)

    def apply_tool(self, pos):
        tool = self.current_tool
        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        
        if self.ghost_item:
            self.scene.removeItem(self.ghost_item)
            self.ghost_item = None
            
        scale = self.last_scales.get(tool, 1.0)
        added_item = None
        bw = self.shape_border_width
        
        if tool == "text":
            text, ok = QInputDialog.getMultiLineText(self, "Add Text", "Enter text:")
            if ok and text:
                self.save_to_history()
                font_family = self.combo_font.currentText()
                item = MovableTextItem(
                    text,
                    font_family=font_family,
                    letter_spacing=self.spin_spacing.value(),
                    bold=self.btn_bold.isChecked(),
                    italic=self.btn_italic.isChecked(),
                    underline=self.btn_underline.isChecked()
                )
                item.type_str = "text"
                item.setScale(scale)
                item.setPos(pos.x(), pos.y())
                self.scene.addItem(item)
                added_item = item
        elif tool == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="check")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="cross")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            
            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                
            if tool == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
                
            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.filled = self.shape_filled
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "image":
            file_path, _ = QFileDialog.getOpenFileName(self, "Open Image", "", "Images (*.png *.jpg *.jpeg *.bmp)")
            if file_path:
                self.save_to_history()
                pixmap = QPixmap(file_path)
                if pixmap.width() > 300:
                    pixmap = pixmap.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation)
                item = MovablePixmapItem(pixmap, img_path=file_path, item_type="image")
                item.setScale(scale)
                rect = item.boundingRect()
                item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
                self.scene.addItem(item)
                added_item = item
        elif tool == "signature":
            self.save_to_history()
            pixmap = QPixmap(self.signature_path)
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            item = MovablePixmapItem(pixmap, img_path=self.signature_path, item_type="signature")
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
            
        if added_item:
            self.scene.clearSelection()
            added_item.setSelected(True)
            self.bring_to_front(added_item)

    def add_text(self):
        if not self.doc: return
        self.set_tool("text")

    def add_check(self):
        if not self.doc: return
        self.set_tool("check")

    def add_cross(self):
        if not self.doc: return
        self.set_tool("cross")

    def add_rect(self):
        if not self.doc: return
        self.set_tool("rect")

    def add_circle(self):
        if not self.doc: return
        self.set_tool("circle")

    def add_triangle(self):
        if not self.doc: return
        self.set_tool("triangle")

    def add_line(self):
        if not self.doc: return
        self.set_tool("line")

    def add_brush(self):
        if not self.doc: return
        self.set_tool("brush")

    def start_drawing(self, pos):
        self.is_drawing = True
        self.current_drawing_points = [pos]
        self.current_drawing_path = QGraphicsPathItem()
        pen = QPen(self.mark_color, self.shape_border_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        self.current_drawing_path.setPen(pen)
        self.scene.addItem(self.current_drawing_path)
        path = QPainterPath(pos)
        self.current_drawing_path.setPath(path)

    def continue_drawing(self, pos):
        self.current_drawing_points.append(pos)
        path = self.current_drawing_path.path()
        path.lineTo(pos)
        self.current_drawing_path.setPath(path)

    def finish_drawing(self):
        self.is_drawing = False
        if not self.current_drawing_path: return
        
        path = self.current_drawing_path.path()
        self.scene.removeItem(self.current_drawing_path)
        self.current_drawing_path = None
        
        if len(self.current_drawing_points) < 2:
            return
            
        rect = path.boundingRect()
        bw = self.shape_border_width
        pad = bw + 2
        
        w = int(rect.width() + pad*2) if rect.width() > 0 else 60
        h = int(rect.height() + pad*2) if rect.height() > 0 else 60
        
        pixmap = QPixmap(w, h)
        pixmap.fill(Qt.GlobalColor.transparent)
        
        painter = QPainter(pixmap)
        pen = QPen(self.mark_color, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        translated_path = QPainterPath()
        local_points = []
        for i, pt in enumerate(self.current_drawing_points):
            lx = pt.x() - rect.x() + pad
            ly = pt.y() - rect.y() + pad
            local_points.append((lx, ly))
            if i == 0:
                translated_path.moveTo(lx, ly)
            else:
                translated_path.lineTo(lx, ly)
                
        painter.drawPath(translated_path)
        painter.end()
        
        self.save_to_history()
        item = MovablePixmapItem(pixmap, item_type="brush")
        item.color = self.mark_color
        item.border_width = bw
        item.drawing_points = local_points
        item.setPos(rect.x() - pad, rect.y() - pad)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)
        
        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    # ---------- Highlight draw helpers ----------
    def start_highlight(self, scene_pos):
        self.highlight_drag_start = scene_pos
        # Create preview rect
        preview_color = QColor(self.highlight_color)
        preview_color.setAlpha(60)
        self.highlight_preview_item = QGraphicsRectItem(QRectF(scene_pos, scene_pos))
        self.highlight_preview_item.setBrush(preview_color)
        pen_color = QColor(self.highlight_color)
        pen_color.setAlpha(140)
        self.highlight_preview_item.setPen(QPen(pen_color, 1, Qt.PenStyle.DashLine))
        self.highlight_preview_item.setZValue(0.5)
        self.scene.addItem(self.highlight_preview_item)

    def update_highlight_preview(self, scene_pos):
        if self.highlight_drag_start is None or self.highlight_preview_item is None:
            return
        start = self.highlight_drag_start
        rect = QRectF(
            min(start.x(), scene_pos.x()),
            min(start.y(), scene_pos.y()),
            abs(scene_pos.x() - start.x()),
            abs(scene_pos.y() - start.y())
        )
        self.highlight_preview_item.setRect(rect)

    def finish_highlight(self, scene_pos):
        if self.highlight_drag_start is None:
            return
        start = self.highlight_drag_start
        self.highlight_drag_start = None

        # Remove preview
        if self.highlight_preview_item:
            self.scene.removeItem(self.highlight_preview_item)
            self.highlight_preview_item = None

        x = min(start.x(), scene_pos.x())
        y = min(start.y(), scene_pos.y())
        w = abs(scene_pos.x() - start.x())
        h = abs(scene_pos.y() - start.y())
        if w < 5 or h < 5:
            # ...
            return

        self.save_to_history()
        item = HighlightItem(QRectF(0, 0, w, h), QColor(self.highlight_color))
        item.setPos(x, y)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

        # Keep tool active so user can draw multiple highlights
        # (right-click or ESC to cancel)
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)

    # ---------- end highlight helpers ----------

    def toggle_filled(self):
        self.shape_filled = not self.shape_filled
        self.btn_filled.setText("🟩 Fill: ON" if self.shape_filled else "🟩 Fill: OFF")
        if self.ghost_item and self.current_tool in ["rect", "circle", "triangle"]:
            current = self.current_tool
            self.set_tool(current)

    def set_mark_color(self):
        color = QColorDialog.getColor(self.mark_color, self, "Select Mark Color")
        if color.isValid():
            self.mark_color = color
            if self.ghost_item and self.current_tool in ["check", "cross", "rect", "circle", "triangle"]:
                current = self.current_tool
                self.set_tool(current)

    def add_image(self):
        if not self.doc: return
        self.set_tool("image")

    def set_signature(self):
        last_dir = self.settings.value("last_img_dir", "")
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Signature Image", last_dir, "Images (*.png *.jpg *.jpeg)")
        if file_path:
            self.settings.setValue("last_img_dir", os.path.dirname(file_path))
            pixmap = QPixmap(file_path)
            if not pixmap.isNull():
                pixmap.save(self.signature_path)
                self.settings.setValue("signature_path", self.signature_path)
                QMessageBox.information(self, "Success", "Signature image updated successfully.")
            else:
                QMessageBox.warning(self, "Error", "Failed to load signature image.")

    def add_signature(self):
        if not self.doc: return
        if not os.path.exists(self.signature_path):
            QMessageBox.warning(self, "Warning", "No signature found. Please set a signature first.")
            return
        self.set_tool("signature")

    def on_scroll_changed(self):
        self.update_page_info()

    def update_page_info(self):
        if not self.doc or not self.page_rects:
            self.lbl_page_info.setText(" Page: - / - ")
            return
        
        view_center = self.view.viewport().rect().center()
        scene_y = self.view.mapToScene(view_center).y()
        
        current_page = 1
        for rect in self.page_rects:
            if rect['start_y'] <= scene_y <= (rect['start_y'] + rect['height']):
                current_page = rect['page_num'] + 1
                break
                
        total_pages = len(self.doc)
        self.lbl_page_info.setText(f" Page: {current_page} / {total_pages} ")

    def bring_to_front(self, item):
        """Increase Z-value of the item and its children within their respective layers."""
        if isinstance(item, HighlightItem):
            self.z_highlight += 0.01
            item.setZValue(self.z_highlight)
            if item.comment_line:
                item.comment_line.setZValue(self.z_highlight + 0.001)
            if item.comment_box:
                self.z_comment += 0.01
                item.comment_box.setZValue(self.z_comment)
        elif isinstance(item, (MovableTextItem, MovablePixmapItem)):
            self.z_general += 0.01
            item.setZValue(self.z_general)
        
        self.update_page_info()

    def delete_current_page(self):
        if not self.doc or len(self.doc) <= 1:
            QMessageBox.warning(self, "Warning", "Cannot delete the only page in the document.")
            return
            
        view_center = self.view.viewport().rect().center()
        scene_y = self.view.mapToScene(view_center).y()
        
        page_to_delete = 0
        for rect in self.page_rects:
            if rect['start_y'] <= scene_y <= (rect['start_y'] + rect['height']):
                page_to_delete = rect['page_num']
                break
                
        reply = QMessageBox.question(self, "Delete Page", f"Are you sure you want to delete page {page_to_delete + 1}?", 
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            self.save_to_history()
            # We need to save the current state, but we MUST modify the y positions of items
            state_json = self.get_state()
            state = json.loads(state_json)
            
            deleted_rect = self.page_rects[page_to_delete]
            height_to_shift = deleted_rect['height'] + 20 # 20 is the spacing
            
            new_items = []
            for item in state.get('items', []):
                y = item['y']
                if y < deleted_rect['start_y']:
                    new_items.append(item)
                elif y > (deleted_rect['start_y'] + deleted_rect['height']):
                    item['y'] = y - height_to_shift
                    new_items.append(item)
                # items inside the deleted page are dropped

            state['items'] = new_items
            modified_state_json = json.dumps(state)

            temp_doc = fitz.open("pdf", self.original_pdf_bytes)
            temp_doc.delete_page(page_to_delete)
            self.original_pdf_bytes = temp_doc.tobytes()
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            
            self.load_pdf()
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def insert_pdf(self):
        if not self.doc: return
        
        last_dir = self.settings.value("last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation))
        file_path, _ = QFileDialog.getOpenFileName(self, "Select PDF to Insert", last_dir, "PDF Files (*.pdf)")
        if not file_path: return
        
        self.settings.setValue("last_pdf_dir", os.path.dirname(file_path))
            
        total_pages = len(self.doc)
        insert_after, ok = QInputDialog.getInt(self, "Insert PDF", "Insert after page number (0 for beginning):", total_pages, 0, total_pages)
        
        if ok:
            self.save_to_history()
            insert_idx = insert_after
            
            with open(file_path, "rb") as f:
                insert_bytes = f.read()
            insert_doc = fitz.open("pdf", insert_bytes)
            num_inserted_pages = len(insert_doc)
            
            # Save state
            state_json = self.get_state()
            state = json.loads(state_json)
            
            temp_doc = fitz.open("pdf", self.original_pdf_bytes)
            
            temp_doc.insert_pdf(insert_doc, start_at=insert_idx)
            
            # Shift items down
            shift_y = 0
            if insert_idx < len(self.page_rects):
                shift_y = self.page_rects[insert_idx]['start_y']
            else:
                shift_y = float('inf') # Nothing to shift
                
            height_to_shift = 0
            for i in range(num_inserted_pages):
                height_to_shift += insert_doc[i].rect.height * PDF_ZOOM + 20
            
            for item in state.get('items', []):
                if item['y'] >= shift_y:
                    item['y'] += height_to_shift
                    
            modified_state_json = json.dumps(state)
            
            self.original_pdf_bytes = temp_doc.tobytes()
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            
            self.load_pdf()
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def add_blank_page(self):
        if not self.doc: return
        
        total_pages = len(self.doc)
        view_center = self.view.viewport().rect().center()
        scene_y = self.view.mapToScene(view_center).y()
        
        current_page = 0
        for rect in self.page_rects:
            if rect['start_y'] <= scene_y <= (rect['start_y'] + rect['height']):
                current_page = rect['page_num']
                break
                
        insert_after, ok = QInputDialog.getInt(self, "Add Blank Page", "Insert after page number (0 for beginning):", current_page + 1, 0, total_pages)
        
        if ok:
            self.save_to_history()
            insert_idx = insert_after
            
            # Save state
            state_json = self.get_state()
            state = json.loads(state_json)
            
            temp_doc = fitz.open("pdf", self.original_pdf_bytes)
            
            # determine width and height from the previous page, or first page
            ref_page_idx = insert_idx - 1 if insert_idx > 0 else 0
            if ref_page_idx < len(temp_doc):
                w, h = temp_doc[ref_page_idx].rect.width, temp_doc[ref_page_idx].rect.height
            else:
                w, h = 595.0, 842.0 # A4
                
            temp_doc.new_page(pno=insert_idx, width=w, height=h)
            
            # Shift items down
            shift_y = 0
            if insert_idx < len(self.page_rects):
                shift_y = self.page_rects[insert_idx]['start_y']
            else:
                shift_y = float('inf') # Nothing to shift
                
            height_to_shift = (h * PDF_ZOOM) + 20
            
            for item in state.get('items', []):
                if item['y'] >= shift_y:
                    item['y'] += height_to_shift
                    
            modified_state_json = json.dumps(state)
            
            self.original_pdf_bytes = temp_doc.tobytes()
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            
            self.load_pdf()
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def get_page_for_y(self, y_pos):
        for rect in self.page_rects:
            if rect['start_y'] <= y_pos <= (rect['start_y'] + rect['height']):
                return rect
        return None

    def get_state(self):
        items_data = []
        for item in self.scene.items():
            if item in self.pdf_bg_items: continue
            if item == self.ghost_item: continue
            if item == self.highlight_preview_item: continue
            if isinstance(item, SearchHighlightItem): continue

            pos = item.pos()
            scale = item.scale()
            rot = item.rotation()
            origin = item.transformOriginPoint()

            if isinstance(item, HighlightItem):
                r = item.rect()
                c = item.highlight_color
                hl_data = {
                    "type": "highlight",
                    "x": pos.x() + r.x(), "y": pos.y() + r.y(),
                    "w": r.width(), "h": r.height(),
                    "color": [c.red(), c.green(), c.blue()],
                    "comment": getattr(item, 'comment_text', ""),
                    "z": item.zValue()
                }
                if item.comment_box is not None:
                    hl_data["comment_z"] = item.comment_box.zValue()
                if item.comment_line is not None:
                    hl_data["comment_line_z"] = item.comment_line.zValue()
                items_data.append(hl_data)
                continue

            if isinstance(item, MovableTextItem):
                c = item.defaultTextColor()
                items_data.append({
                    "type": "text", "text": item.toPlainText(),
                    "x": pos.x(), "y": pos.y(), "scale": scale, "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": [c.red(), c.green(), c.blue()],
                    "font_size": item.font_size,
                    "letter_spacing": item.letter_spacing,
                    "font_family": getattr(item, 'font_family', "Courier New"),
                    "bold": getattr(item, 'font_bold', False),
                    "italic": getattr(item, 'font_italic', False),
                    "underline": getattr(item, 'font_underline', False),
                    "z": item.zValue()
                })
            elif isinstance(item, MovablePixmapItem):
                c = getattr(item, 'color', Qt.GlobalColor.black)
                qc = c if isinstance(c, QColor) else QColor(c)
                c_val = [qc.red(), qc.green(), qc.blue()] if qc.isValid() else [0, 0, 0]
                
                scale_x = getattr(item, 'scale_x', scale)
                scale_y = getattr(item, 'scale_y', scale)
                
                data = {
                    "type": item.type_str,
                    "x": pos.x(), "y": pos.y(), "scale": scale, "scale_x": scale_x, "scale_y": scale_y, "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": c_val,
                    "filled": getattr(item, 'filled', False),
                    "border_width": getattr(item, 'border_width', 3),
                    "z": item.zValue()
                }
                
                if item.type_str == "brush" and hasattr(item, 'drawing_points'):
                    data["drawing_points"] = item.drawing_points
                    pm = item.pixmap()
                    if pm.width() > 0 and pm.height() > 0:
                        data["pixmap_w"] = pm.width()
                        data["pixmap_h"] = pm.height()
                
                if item.type_str in ["image", "signature"]:
                    img = item.pixmap().toImage()
                    ba = QByteArray()
                    buf = QBuffer(ba)
                    buf.open(QIODevice.OpenModeFlag.WriteOnly)
                    img.save(buf, "PNG")
                    data["b64_png"] = base64.b64encode(ba.data()).decode("utf-8")
                
                items_data.append(data)
        return json.dumps({"items": items_data})

    def restore_state(self, json_str):
        try:
            data = json.loads(json_str)
            for item_data in data.get("items", []):
                t = item_data["type"]
                x = item_data["x"]
                y = item_data["y"]
                scale = item_data.get("scale", 1.0)
                scale_x = item_data.get("scale_x", scale)
                scale_y = item_data.get("scale_y", scale)
                rot = item_data.get("rotation", 0.0)
                saved_origin = item_data.get("origin")

                if t == "highlight":
                    c = item_data.get("color", [255, 235, 0])
                    color = QColor(c[0], c[1], c[2])
                    rect = QRectF(0, 0, item_data["w"], item_data["h"])
                    item = HighlightItem(rect, color)
                    item.setPos(x, y)
                    hl_z = item_data.get("z", self.z_highlight)
                    item.setZValue(hl_z)
                    if hl_z > self.z_highlight: self.z_highlight = hl_z
                    self.scene.addItem(item)
                    comment = item_data.get("comment", "")
                    if comment:
                        item.set_comment(comment)
                        if item.comment_line is not None:
                            line_z = item_data.get("comment_line_z", hl_z + 0.001)
                            item.comment_line.setZValue(line_z)
                        if item.comment_box is not None:
                            if "comment_z" in item_data:
                                box_z = item_data["comment_z"]
                            else:
                                self.z_comment += 0.01
                                box_z = self.z_comment
                            item.comment_box.setZValue(box_z)
                            if box_z > self.z_comment: self.z_comment = box_z
                    continue

                if t == "text":
                    font_family = item_data.get("font_family", "Courier New")
                    bold = item_data.get("bold", False)
                    italic = item_data.get("italic", False)
                    underline = item_data.get("underline", False)
                    item = MovableTextItem(
                        item_data["text"],
                        font_size=item_data.get("font_size", 16),
                        letter_spacing=item_data.get("letter_spacing", 0.0),
                        font_family=font_family,
                        bold=bold,
                        italic=italic,
                        underline=underline
                    )
                    color_arr = item_data.get("color", [0,0,0])
                    item.setDefaultTextColor(QColor(color_arr[0], color_arr[1], color_arr[2]))
                    if isinstance(saved_origin, list) and len(saved_origin) == 2:
                        item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                    elif rot != 0.0:
                        item.setTransformOriginPoint(item.boundingRect().center())
                    item.setScale(scale)
                    item.setPos(x, y)
                    item.setRotation(rot)
                    item.setZValue(item_data.get("z", self.z_general))
                    if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                    self.scene.addItem(item)
                else:
                    color_arr = item_data.get("color", [0,0,0])
                    qcolor = QColor(color_arr[0], color_arr[1], color_arr[2])
                    
                    if t in ["image", "signature"]:
                        b64 = item_data.get("b64_png", "")
                        if b64:
                            ba = QByteArray(base64.b64decode(b64))
                            img = QImage()
                            img.loadFromData(ba, "PNG")
                            pixmap = QPixmap.fromImage(img)
                            item = MovablePixmapItem(pixmap, item_type=t)
                            item.color = qcolor
                            if isinstance(saved_origin, list) and len(saved_origin) == 2:
                                item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                            elif rot != 0.0:
                                item.setTransformOriginPoint(item.boundingRect().center())
                            item.setScaleXY(scale_x, scale_y)
                            item.setPos(x, y)
                            item.setRotation(rot)
                            item.setZValue(item_data.get("z", self.z_general))
                            if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                            self.scene.addItem(item)
                    else:
                        pw = item_data.get("pixmap_w")
                        ph = item_data.get("pixmap_h")
                        init_pm = (
                            QPixmap(int(pw), int(ph))
                            if t == "brush" and isinstance(pw, (int, float)) and isinstance(ph, (int, float)) and pw > 0 and ph > 0
                            else QPixmap()
                        )
                        item = MovablePixmapItem(init_pm, item_type=t)
                        item.color = qcolor
                        item.filled = item_data.get("filled", False)
                        item.border_width = item_data.get("border_width", 3)
                        if "drawing_points" in item_data:
                            item.drawing_points = [tuple(p) for p in item_data["drawing_points"]]
                        item.redraw()
                        if isinstance(saved_origin, list) and len(saved_origin) == 2:
                            item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                        elif rot != 0.0:
                            item.setTransformOriginPoint(item.boundingRect().center())
                        item.setScaleXY(scale_x, scale_y)
                        item.setPos(x, y)
                        item.setRotation(rot)
                        item.setZValue(item_data.get("z", self.z_general))
                        if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                        self.scene.addItem(item)
        except Exception as e:
            logger.error("Failed to restore state", exc_info=True)

    def edit_pdf(self):
        if not self.doc: return
        
        reply = QMessageBox.question(self, "Edit PDF", 
            "Convert all text and images in the current PDF into editable elements? "
            "(This cannot be easily undone until saved/reloaded without saving)", 
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.save_to_history()
        temp_doc = fitz.open("pdf", self.original_pdf_bytes)
        
        for page_num in range(len(temp_doc)):
            page = temp_doc[page_num]
            rect_info = self.page_rects[page_num]
            start_y = rect_info['start_y']
            
            # Extract texts
            text_data = page.get_text("dict")
            for block in text_data.get("blocks", []):
                if block.get("type") == 0:  # Text block
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            text = span.get("text", "").strip()
                            if not text: continue
                            
                            bbox = span["bbox"] # (x0, y0, x1, y1)
                            font_size = span["size"]
                            color_int = span["color"]
                            
                            b = color_int & 255
                            g = (color_int >> 8) & 255
                            r = (color_int >> 16) & 255
                            
                            page.add_redact_annot(bbox, cross_out=False)
                            
                            item = MovableTextItem(text, font_size=font_size)
                            item.setDefaultTextColor(QColor(r, g, b))
                            
                            scene_x = bbox[0] * PDF_ZOOM
                            scene_y = start_y + bbox[1] * PDF_ZOOM
                            item.setPos(scene_x, scene_y)
                            
                            item.setScale(PDF_ZOOM / (96.0 / 72.0))
                            self.scene.addItem(item)
            
            # Extract images
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                base_image = temp_doc.extract_image(xref)
                if base_image:
                    image_bytes = base_image["image"]
                    rects = page.get_image_rects(xref)
                    if rects:
                        bbox = rects[0]
                        page.add_redact_annot(bbox, cross_out=False)
                        
                        ba = QByteArray(image_bytes)
                        qimg = QImage()
                        qimg.loadFromData(ba)
                        pixmap = QPixmap.fromImage(qimg)
                        item = MovablePixmapItem(pixmap, item_type="image")
                        
                        scene_x = bbox[0] * PDF_ZOOM
                        scene_y = start_y + bbox[1] * PDF_ZOOM
                        item.setPos(scene_x, scene_y)
                        
                        scale_x = (bbox[2] - bbox[0]) * PDF_ZOOM / pixmap.width()
                        scale_y = (bbox[3] - bbox[1]) * PDF_ZOOM / pixmap.height()
                        item.setScale(max(scale_x, scale_y))
                        self.scene.addItem(item)
            
            # Apply redactions for text and images first so they aren't captured in the vector graphic pixmaps
            page.apply_redactions(images=2)
            
            # Extract vector graphics (paths)
            drawings = page.get_drawings()
            if drawings:
                valid_rects = []
                page_area = page.rect.get_area()
                for d in drawings:
                    r = d["rect"]
                    if r.get_area() < page_area * 0.5:
                        valid_rects.append(r)
                
                merged = True
                while merged:
                    merged = False
                    new_rects = []
                    while valid_rects:
                        r1 = valid_rects.pop(0)
                        merged_r1 = False
                        for i, r2 in enumerate(new_rects):
                            r2_exp = fitz.Rect(r2.x0 - 2, r2.y0 - 2, r2.x1 + 2, r2.y1 + 2)
                            if r1.intersects(r2_exp):
                                new_rects[i] = r2 | r1
                                merged_r1 = True
                                merged = True
                                break
                        if not merged_r1:
                            new_rects.append(r1)
                    valid_rects = new_rects

                mat = fitz.Matrix(PDF_ZOOM, PDF_ZOOM)
                for bbox in valid_rects:
                    pix = page.get_pixmap(matrix=mat, clip=bbox, alpha=True, annots=False)
                    if pix.width > 0 and pix.height > 0:
                        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGBA8888 if pix.alpha else QImage.Format.Format_RGB888)
                        pixmap = QPixmap.fromImage(img)
                        item = MovablePixmapItem(pixmap, item_type="image")
                        
                        scene_x = bbox.x0 * PDF_ZOOM
                        scene_y = start_y + bbox.y0 * PDF_ZOOM
                        item.setPos(scene_x, scene_y)
                        item.setScale(1.0)
                        self.scene.addItem(item)
                        
                        page.add_redact_annot(bbox, cross_out=False)
                
            page.apply_redactions(images=2)
        
        self.original_pdf_bytes = temp_doc.tobytes()
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.refresh_pdf_page_pixmaps(force_scale=self._get_target_pdf_render_scale())

    def _build_save_filename(self):
        """Build a suggested filename with suffixes based on modifications."""
        base = self.original_filename if self.original_filename else ""
        if not base:
            return ""
        
        # Clean up any previously appended editor suffixes from the base name
        if base.endswith("_MS"):
            base = base[:-3]
        elif base.endswith("_M"):
            base = base[:-2]
        
        if self.add_date_to_filename:
            # Check if base already starts with a date pattern (e.g. dd_mm_yyyy, dd-mm-yy, etc.)
            # Match 2-part or 3-part dates at the start with day/month/year or day/month
            has_date = re.match(r'^\d{1,2}[_.\-/]\d{1,2}(?:[_.\-/]\d{2,4})?', base) is not None
            if not has_date:
                from datetime import datetime
                date_prefix = datetime.now().strftime("%d_%m_%Y")
                base = f"{date_prefix}_{base}"
        
        has_modifications = False
        has_signature = False
        
        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if isinstance(item, SearchHighlightItem):
                continue
            # Any user-added element counts as a modification
            if isinstance(item, (MovableTextItem, MovablePixmapItem)):
                has_modifications = True
                if isinstance(item, MovablePixmapItem) and item.type_str == "signature":
                    has_signature = True
        
        suffix = ""
        if has_modifications:
            suffix += "_M"
        if has_signature:
            suffix += "S"
        
        return base + suffix + ".pdf"

    def save_to_history(self):
        # Capture current state BEFORE it is modified by an action.
        state = {
            "items_json": self.get_state(),
            "pdf_bytes": self.original_pdf_bytes,
            "z_highlight": self.z_highlight,
            "z_general": self.z_general,
            "z_comment": self.z_comment
        }
        self.undo_stack.append(state)
        if len(self.undo_stack) > self.max_history:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self.update_undo_redo_buttons()

    def update_undo_redo_buttons(self):
        undo_count = len(self.undo_stack)
        redo_count = len(self.redo_stack)
        
        self.btn_undo.setText(f"⏪ Undo ({undo_count})" if undo_count > 0 else "⏪ Undo")
        self.btn_undo.setEnabled(undo_count > 0)
        
        self.btn_redo.setText(f"⏩ Redo ({redo_count})" if redo_count > 0 else "⏩ Redo")
        self.btn_redo.setEnabled(redo_count > 0)

    def undo(self):
        if not self.undo_stack:
            return
        
        # Save CURRENT state to redo stack
        current_state = {
            "items_json": self.get_state(),
            "pdf_bytes": self.original_pdf_bytes,
            "z_highlight": self.z_highlight,
            "z_general": self.z_general,
            "z_comment": self.z_comment
        }
        self.redo_stack.append(current_state)
        
        # Restore state from undo stack
        prev_state = self.undo_stack.pop()
        self._apply_history_state(prev_state)
        self.update_undo_redo_buttons()

    def redo(self):
        if not self.redo_stack:
            return
        
        # Save CURRENT state to undo stack
        current_state = {
            "items_json": self.get_state(),
            "pdf_bytes": self.original_pdf_bytes,
            "z_highlight": self.z_highlight,
            "z_general": self.z_general,
            "z_comment": self.z_comment
        }
        self.undo_stack.append(current_state)
        
        # Restore state from redo stack
        next_state = self.redo_stack.pop()
        self._apply_history_state(next_state)
        self.update_undo_redo_buttons()

    def _apply_history_state(self, state):
        self.z_highlight = state["z_highlight"]
        self.z_general = state["z_general"]
        self.z_comment = state["z_comment"]
        
        if state["pdf_bytes"] != self.original_pdf_bytes:
            self.original_pdf_bytes = state["pdf_bytes"]
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.load_pdf()
        else:
            # Clear items but keep background
            for item in list(self.scene.items()):
                if item not in self.pdf_bg_items and item != self.ghost_item and item != self.highlight_preview_item and not isinstance(item, SearchHighlightItem):
                    if isinstance(item, HighlightItem):
                        if item.comment_box: self.scene.removeItem(item.comment_box)
                        if item.comment_line: self.scene.removeItem(item.comment_line)
                    self.scene.removeItem(item)
        
        self.restore_state(state["items_json"])

    def save_pdf(self):
        if not self.doc: return
        
        suggested_name = self._build_save_filename()
        
        # Determine initial path (session save dir > current pdf dir > filename only)
        if self.session_save_dir:
            initial_path = os.path.join(self.session_save_dir, suggested_name)
        elif self.current_pdf_dir:
            initial_path = os.path.join(self.current_pdf_dir, suggested_name)
        else:
            initial_path = suggested_name
            
        file_path, _ = QFileDialog.getSaveFileName(self, "Save PDF", initial_path, "PDF Files (*.pdf)")
        if not file_path: return
        
        self.session_save_dir = os.path.dirname(file_path)
        
        # Open a fresh copy of the original PDF bytes so we don't permanently bake items into our live viewer
        out_doc = fitz.open("pdf", self.original_pdf_bytes)
        
        # Iterate through items in REVERSED order (back to front) to respect Z-order in PDF export
        for item in reversed(self.scene.items()):
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item is self.highlight_preview_item:
                continue
            if isinstance(item, SearchHighlightItem):
                continue
                
            pos = item.scenePos()
            page_info = self.get_page_for_y(pos.y())
            
            if not page_info:
                continue # item is outside any page bounds
                
            page_num = page_info['page_num']
            start_y = page_info['start_y']
            
            page = out_doc[page_num]
            
            # Convert qt scene coordinates to pdf coordinates
            pdf_x = pos.x() / PDF_ZOOM
            pdf_y = (pos.y() - start_y) / PDF_ZOOM
            
            if isinstance(item, MovableTextItem):
                text = item.toPlainText()
                color = item.defaultTextColor()
                r, g, b, _ = color.getRgbF()
                fitz_color = (r, g, b)
                pdf_font_size = (item.font_size * item.scale()) / PDF_ZOOM * 1.33 
                
                font = item.font()
                fm = QFontMetricsF(font)
                scale = item.scale()
                
                is_bold = getattr(item, 'font_bold', False)
                is_italic = getattr(item, 'font_italic', False)
                is_underline = getattr(item, 'font_underline', False)
                
                family_lower = getattr(item, 'font_family', 'courier').lower()
                if any(m in family_lower for m in ["courier", "consolas", "monaco", "mono", "code"]):
                    base_font = "cour"
                elif any(s in family_lower for s in ["times", "georgia", "serif"]):
                    base_font = "times"
                else:
                    base_font = "helv"
                
                if base_font == "cour":
                    if is_bold and is_italic: fitz_fontname = "courier-boldoblique"
                    elif is_bold: fitz_fontname = "courier-bold"
                    elif is_italic: fitz_fontname = "courier-oblique"
                    else: fitz_fontname = "courier"
                elif base_font == "times":
                    if is_bold and is_italic: fitz_fontname = "times-bolditalic"
                    elif is_bold: fitz_fontname = "times-bold"
                    elif is_italic: fitz_fontname = "times-italic"
                    else: fitz_fontname = "times-roman"
                else:
                    if is_bold and is_italic: fitz_fontname = "helvetica-boldoblique"
                    elif is_bold: fitz_fontname = "helvetica-bold"
                    elif is_italic: fitz_fontname = "helvetica-oblique"
                    else: fitz_fontname = "helvetica"
                
                rot = item.rotation()
                morph = None
                if rot != 0:
                    center_scene = item.mapToScene(item.transformOriginPoint())
                    cx = center_scene.x() / PDF_ZOOM
                    cy = (center_scene.y() - start_y) / PDF_ZOOM
                    morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))
                
                lines = text.split('\n')
                for i, line_text in enumerate(lines):
                    line_ascent_scene = (fm.ascent() + i * fm.lineSpacing()) * scale
                    line_pdf_y = pdf_y + (line_ascent_scene / PDF_ZOOM)
                    
                    if item.letter_spacing == 0.0:
                        page.insert_text(fitz.Point(pdf_x, line_pdf_y), line_text, fontsize=pdf_font_size, color=fitz_color, fontname=fitz_fontname, morph=morph)
                    else:
                        current_x = pdf_x
                        for char in line_text:
                            page.insert_text(fitz.Point(current_x, line_pdf_y), char, fontsize=pdf_font_size, color=fitz_color, fontname=fitz_fontname, morph=morph)
                            advance_scene = fm.horizontalAdvance(char) * scale
                            current_x += advance_scene / PDF_ZOOM
                            
                    if is_underline and line_text:
                        line_width_scene = fm.horizontalAdvance(line_text) * scale
                        underline_y_scene = (fm.ascent() + 2 + i * fm.lineSpacing()) * scale
                        underline_pdf_y = pdf_y + (underline_y_scene / PDF_ZOOM)
                        pdf_x_end = pdf_x + (line_width_scene / PDF_ZOOM)
                        page.draw_line(fitz.Point(pdf_x, underline_pdf_y), fitz.Point(pdf_x_end, underline_pdf_y), color=fitz_color, width=1.0 * scale / PDF_ZOOM, morph=morph)
            
            elif isinstance(item, HighlightItem):
                r = item.rect()
                scene_x = pos.x() + r.x()
                scene_y = pos.y() + r.y()
                pdf_x0 = scene_x / PDF_ZOOM
                pdf_y0 = (scene_y - start_y) / PDF_ZOOM
                pdf_x1 = pdf_x0 + r.width() / PDF_ZOOM
                pdf_y1 = pdf_y0 + r.height() / PDF_ZOOM
                c = item.highlight_color
                fitz_fill = (c.redF(), c.greenF(), c.blueF())
                fitz_rect = fitz.Rect(pdf_x0, pdf_y0, pdf_x1, pdf_y1)
                page.draw_rect(fitz_rect, color=None, fill=fitz_fill, fill_opacity=0.3, width=0)
                
                if getattr(item, 'comment_text', "") and item.comment_box and item.comment_line:
                    # Draw Line
                    line = item.comment_line.line()
                    l_start = line.p1()
                    l_end = line.p2()
                    
                    pdf_lx0 = l_start.x() / PDF_ZOOM
                    pdf_ly0 = (l_start.y() - start_y) / PDF_ZOOM
                    pdf_lx1 = l_end.x() / PDF_ZOOM
                    pdf_ly1 = (l_end.y() - start_y) / PDF_ZOOM
                    
                    page.draw_line(fitz.Point(pdf_lx0, pdf_ly0), fitz.Point(pdf_lx1, pdf_ly1), color=fitz_fill, width=1.5/PDF_ZOOM)
                    
                    # Draw Comment Box
                    b_rect = item.comment_box.boundingRect()
                    b_pos = item.comment_box.scenePos()
                    pdf_bx = b_pos.x() / PDF_ZOOM
                    pdf_by = (b_pos.y() - start_y) / PDF_ZOOM
                    pdf_font_size = 12 / PDF_ZOOM * 1.33
                    lines = item.comment_box.toPlainText().split('\n')
                    
                    # Calculate true width and height in PyMuPDF to ensure perfect background sizing
                    max_text_width = 0
                    for line in lines:
                        w = fitz.get_text_length(line, fontname="helv", fontsize=pdf_font_size)
                        if w > max_text_width:
                            max_text_width = w
                            
                    pdf_bw = max_text_width + 16/PDF_ZOOM  # 8px margin on left and right
                    # PyQt margins: 8 top, 8 bottom. Each line is 18px line spacing.
                    pdf_bh = len(lines) * (18.0 / PDF_ZOOM) + 16/PDF_ZOOM 
                    
                    # Boundary check to prevent cut-off on the right edge
                    if pdf_bx + pdf_bw > page.rect.width:
                        pdf_bx = page.rect.width - pdf_bw - 4/PDF_ZOOM
                    
                    # Draw background exactly matching the PyMuPDF text bounds
                    bg_rect = fitz.Rect(pdf_bx, pdf_by, pdf_bx + pdf_bw, pdf_by + pdf_bh)
                    # draw translucent black background with grey border UNDER the text but OVER the PDF content
                    page.draw_rect(bg_rect, color=(0.4, 0.4, 0.4), fill=(0,0,0), fill_opacity=0.85, width=1)
                    
                    # Draw text line-by-line
                    # In PyQt, margin=8, ascent=14.0
                    current_y = pdf_by + (8 + 14.0) / PDF_ZOOM
                    for line in lines:
                        page.insert_text(fitz.Point(pdf_bx + 8/PDF_ZOOM, current_y), line, fontsize=pdf_font_size, color=(1,1,1), fontname="helv")
                        # Add exact line height from QFontMetricsF
                        current_y += 18.0 / PDF_ZOOM

            elif isinstance(item, MovablePixmapItem):
                scale_x = getattr(item, 'scale_x', item.scale())
                scale_y = getattr(item, 'scale_y', item.scale())
                if item.type_str in ["rect", "circle", "triangle", "line"]:
                    fitz_color = (item.color.redF(), item.color.greenF(), item.color.blueF())
                    fill_color = fitz_color if item.filled else None
                    width = getattr(item, 'border_width', 3) / PDF_ZOOM
                    
                    inner_x = pdf_x + (5 * scale_x / PDF_ZOOM)
                    inner_y = pdf_y + (5 * scale_y / PDF_ZOOM)
                    inner_w = 50 * scale_x / PDF_ZOOM
                    inner_h = 50 * scale_y / PDF_ZOOM
                    inner_rect = fitz.Rect(inner_x, inner_y, inner_x + inner_w, inner_y + inner_h)
                    
                    rot = item.rotation()
                    morph = None
                    if rot != 0:
                        cx = pdf_x + (30 * scale_x) / PDF_ZOOM
                        cy = pdf_y + (30 * scale_y) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))
                    
                    if item.type_str == "rect":
                        page.draw_rect(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                    elif item.type_str == "circle":
                        page.draw_oval(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                    elif item.type_str == "triangle":
                        p1 = fitz.Point(inner_rect.x0 + inner_w / 2, inner_rect.y0)
                        p2 = fitz.Point(inner_rect.x1, inner_rect.y1)
                        p3 = fitz.Point(inner_rect.x0, inner_rect.y1)
                        page.draw_polygon([p1, p2, p3], color=fitz_color, fill=fill_color, width=width, morph=morph)
                    elif item.type_str == "line":
                        p1 = fitz.Point(pdf_x + (5 * scale_x / PDF_ZOOM), pdf_y + (30 * scale_y / PDF_ZOOM))
                        p2 = fitz.Point(pdf_x + (55 * scale_x / PDF_ZOOM), pdf_y + (30 * scale_y / PDF_ZOOM))
                        page.draw_line(p1, p2, color=fitz_color, width=width, morph=morph)
                elif item.type_str == "brush" and hasattr(item, 'drawing_points'):
                    fitz_color = (item.color.redF(), item.color.greenF(), item.color.blueF())
                    width = getattr(item, 'border_width', 3) / PDF_ZOOM
                    
                    pdf_points = []
                    for px, py in item.drawing_points:
                        pdf_px = pdf_x + (px * scale_x / PDF_ZOOM)
                        pdf_py = pdf_y + (py * scale_y / PDF_ZOOM)
                        pdf_points.append(fitz.Point(pdf_px, pdf_py))
                        
                    rot = item.rotation()
                    morph = None
                    if rot != 0:
                        orig_rect = item.boundingRect()
                        cx = pdf_x + (orig_rect.width() * scale_x / 2) / PDF_ZOOM
                        cy = pdf_y + (orig_rect.height() * scale_y / 2) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))
                        
                    if len(pdf_points) > 1:
                        page.draw_polyline(pdf_points, color=fitz_color, width=width, morph=morph)
                else:
                    img = item.pixmap().toImage()
                    rot = item.rotation()
                    if rot != 0:
                        trans = QTransform().rotate(rot)
                        img = img.transformed(trans, Qt.TransformationMode.SmoothTransformation)
                    
                    pdf_w = (img.width() * scale_x) / PDF_ZOOM
                    pdf_h = (img.height() * scale_y) / PDF_ZOOM
                    
                    orig_rect = item.boundingRect()
                    scaled_orig_w = orig_rect.width() * scale_x
                    scaled_orig_h = orig_rect.height() * scale_y
                    center_x = pdf_x + (scaled_orig_w / 2) / PDF_ZOOM
                    center_y = pdf_y + (scaled_orig_h / 2) / PDF_ZOOM
                    
                    pdf_rect = fitz.Rect(center_x - pdf_w/2, center_y - pdf_h/2, center_x + pdf_w/2, center_y + pdf_h/2)
                    
                    if item.img_path and rot == 0:
                        page.insert_image(pdf_rect, filename=item.img_path)
                    else:
                        byte_array = QByteArray()
                        buffer = QBuffer(byte_array)
                        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                        img.save(buffer, "PNG")
                        page.insert_image(pdf_rect, stream=byte_array.data())

        state_json = self.get_state()
        out_doc.embfile_add("original_pdf", self.original_pdf_bytes, filename="original.pdf")
        out_doc.embfile_add("editor_state", state_json.encode("utf-8"), filename="state.json")
        out_doc.save(file_path)

    def print_pdf(self):
        if not self.doc:
            return
            
        from PyQt6.QtPrintSupport import QPrinter, QPrintDialog
        from PyQt6.QtGui import QPainter
        
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        if self.original_filename:
            printer.setDocName(self.original_filename)
        else:
            printer.setDocName("Document")
            
        dialog = QPrintDialog(printer, self)
        if dialog.exec() == QPrintDialog.DialogCode.Accepted:
            # Save selection
            selected_items = self.scene.selectedItems()
            self.scene.clearSelection()
            
            # Save tool state & ghost visibility
            ghost_visible = False
            preview_visible = False
            if self.ghost_item:
                ghost_visible = self.ghost_item.isVisible()
                self.ghost_item.setVisible(False)
            if self.highlight_preview_item:
                preview_visible = self.highlight_preview_item.isVisible()
                self.highlight_preview_item.setVisible(False)
            search_items_to_restore = []
            for item in getattr(self, 'search_highlight_items', []):
                if item.isVisible():
                    search_items_to_restore.append(item)
                    item.setVisible(False)
                
            # Temporarily hide floating menu
            if hasattr(self, 'floating_menu'):
                self.floating_menu.hide()
                
            prev_scale = self._rendered_pdf_scale
            upgraded_for_print = False
            if prev_scale is None or prev_scale < 2.0:
                self.refresh_pdf_page_pixmaps(force_scale=2.0)
                upgraded_for_print = True

            painter = QPainter(printer)
            painter.setRenderHints(
                QPainter.RenderHint.Antialiasing
                | QPainter.RenderHint.TextAntialiasing
                | QPainter.RenderHint.SmoothPixmapTransform
            )
            try:
                for i, p_rect in enumerate(self.page_rects):
                    if i > 0:
                        printer.newPage()
                    
                    # Original PDF page size in points
                    page = self.doc[p_rect['page_num']]
                    p_width = page.rect.width
                    p_height = page.rect.height
                    
                    # Rect in the QGraphicsScene corresponding to this page
                    scene_rect = QRectF(0, p_rect['start_y'], p_width * PDF_ZOOM, p_height * PDF_ZOOM)
                    
                    # Get printable area on the printer page in pixels at the printer's resolution
                    printer_rect = printer.pageLayout().paintRectPixels(printer.resolution())
                    
                    # Render the scene_rect onto the printer_rect
                    self.scene.render(painter, QRectF(printer_rect), scene_rect)
            finally:
                painter.end()
                if upgraded_for_print:
                    self.refresh_pdf_page_pixmaps(force_scale=prev_scale or self._get_target_pdf_render_scale())
            
            # Restore selection
            for item in selected_items:
                item.setSelected(True)
                
            # Restore ghost visibility
            if self.ghost_item:
                self.ghost_item.setVisible(ghost_visible)
            if self.highlight_preview_item:
                self.highlight_preview_item.setVisible(preview_visible)
            for item in search_items_to_restore:
                item.setVisible(True)

    # -------------------------------------------------------------
    # Search Functionality
    # -------------------------------------------------------------
    def focus_search(self):
        if hasattr(self, 'search_input'):
            self.search_input.setFocus()
            self.search_input.selectAll()

    def clear_search(self):
        for item in getattr(self, 'search_highlight_items', []):
            try:
                if item.scene() == self.scene:
                    self.scene.removeItem(item)
            except RuntimeError:
                pass
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        if hasattr(self, 'lbl_search_count'):
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
        if hasattr(self, 'btn_search_prev'):
            self.btn_search_prev.setEnabled(False)
        if hasattr(self, 'btn_search_next'):
            self.btn_search_next.setEnabled(False)

    def on_search_text_changed(self, text):
        query = text.strip()
        if not query:
            self.clear_search()
            return
        self.perform_search(query)

    def perform_search(self, query=None):
        if query is None:
            query = self.search_input.text().strip()
        if not query:
            self.clear_search()
            return

        # Clear previous highlights
        for item in self.search_highlight_items:
            try:
                if item.scene() == self.scene:
                    self.scene.removeItem(item)
            except RuntimeError:
                pass
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1

        if not self.doc or not self.page_rects:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        pad_x = 2.0
        pad_y = 1.0

        # 1. Search in base PDF document
        for page_num in range(len(self.doc)):
            if page_num >= len(self.page_rects):
                continue
            rect_info = self.page_rects[page_num]
            start_y = rect_info['start_y']
            page = self.doc[page_num]
            try:
                hits = page.search_for(query)
            except Exception as e:
                logger.error(f"Error searching text on page {page_num}: {e}")
                hits = []

            for hit_rect in hits:
                sx = hit_rect.x0 * PDF_ZOOM
                sy = start_y + hit_rect.y0 * PDF_ZOOM
                sw = (hit_rect.x1 - hit_rect.x0) * PDF_ZOOM
                sh = (hit_rect.y1 - hit_rect.y0) * PDF_ZOOM

                scene_rect = QRectF(sx - pad_x, sy - pad_y, sw + 2 * pad_x, sh + 2 * pad_y)
                highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                self.scene.addItem(highlight_item)
                self.search_highlight_items.append(highlight_item)
                self.search_matches.append({
                    'page_num': page_num,
                    'scene_rect': scene_rect,
                    'item': highlight_item
                })

        # 2. Search in user-added text items (MovableTextItem)
        query_lower = query.lower()
        for item in self.scene.items():
            if isinstance(item, MovableTextItem) and item.isVisible():
                item_text = item.toPlainText()
                if query_lower in item_text.lower():
                    item_scene_rect = item.sceneBoundingRect()
                    scene_rect = QRectF(item_scene_rect.x() - pad_x, item_scene_rect.y() - pad_y,
                                        item_scene_rect.width() + 2 * pad_x, item_scene_rect.height() + 2 * pad_y)
                    page_info = self.get_page_for_y(scene_rect.top())
                    p_num = page_info['page_num'] if page_info else 0

                    highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                    self.scene.addItem(highlight_item)
                    self.search_highlight_items.append(highlight_item)
                    self.search_matches.append({
                        'page_num': p_num,
                        'scene_rect': scene_rect,
                        'item': highlight_item
                    })

        total = len(self.search_matches)
        if total == 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #e06c75; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        # Sort matches in natural reading order: page, then top-to-bottom, left-to-right
        self.search_matches.sort(key=lambda m: (m['page_num'], m['scene_rect'].top(), m['scene_rect'].left()))

        # Determine best match near current viewport
        view_top = self.view.mapToScene(0, 0).y()
        best_idx = 0
        for idx, m in enumerate(self.search_matches):
            if m['scene_rect'].bottom() >= view_top:
                best_idx = idx
                break

        self.current_search_index = best_idx
        self.update_search_active_match()

    def update_search_active_match(self):
        total = len(self.search_matches)
        if total == 0 or self.current_search_index < 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        self.btn_search_prev.setEnabled(True)
        self.btn_search_next.setEnabled(True)
        self.lbl_search_count.setText(f"{self.current_search_index + 1} / {total}")
        self.lbl_search_count.setStyleSheet("color: #61afef; font-weight: bold; margin-left: 4px; margin-right: 4px;")

        for i, match in enumerate(self.search_matches):
            match['item'].set_active(i == self.current_search_index)

        # Center on active match in the view
        active_match = self.search_matches[self.current_search_index]
        self.view.centerOn(active_match['scene_rect'].center())

    def search_next(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index + 1) % len(self.search_matches)
        self.update_search_active_match()

    def search_prev(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index - 1) % len(self.search_matches)
        self.update_search_active_match()

def parse_startup_args(argv):
    """Parse internal updater/session flags while preserving raw positional PDF paths."""
    result = {
        "mode": "editor",
        "manifest_path": None,
        "restore_session": None,
        "update_ack": None,
        "cleanup_updater": None,
        "positional": [],
    }
    args = list(argv[1:]) if len(argv) > 1 else []
    if len(args) >= 2 and args[0] == "--updater":
        result["mode"] = "updater"
        result["manifest_path"] = args[1]
        return result

    i = 0
    while i < len(args):
        token = args[i]
        if token == "--restore-session" and i + 1 < len(args):
            result["restore_session"] = args[i + 1]
            i += 2
        elif token == "--update-ack" and i + 1 < len(args):
            result["update_ack"] = args[i + 1]
            i += 2
        elif token == "--cleanup-updater" and i + 1 < len(args):
            result["cleanup_updater"] = args[i + 1]
            i += 2
        else:
            result["positional"].append(token)
            i += 1
    return result


def schedule_updater_cleanup(cleanup_dir, parent=None, max_attempts=40, initial_delay_ms=1500):
    """Asynchronously remove temporary updater directory after updater exits."""
    if not cleanup_dir:
        return
    from PyQt6.QtCore import QTimer

    attempts = {"count": 0}
    timer = QTimer(parent)
    timer.setInterval(500)

    def _try_cleanup():
        attempts["count"] += 1
        if not os.path.exists(cleanup_dir):
            timer.stop()
            return
        shutil.rmtree(cleanup_dir, ignore_errors=True)
        if not os.path.exists(cleanup_dir) or attempts["count"] >= max_attempts:
            timer.stop()

    timer.timeout.connect(_try_cleanup)
    if initial_delay_ms > 0:
        QTimer.singleShot(initial_delay_ms, timer.start)
    else:
        timer.start()


class DarkFusionProxyStyle(QProxyStyle):
    """Consistent Fusion dark theme with crisp vector spinbox & combobox arrows across Qt 6 / Win 10 & 11."""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element in (
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
        ):
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            if not enabled:
                color = QColor("#666666")
            elif hovered:
                color = QColor("#ffffff")
            else:
                color = QColor("#d4d4d4")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            r = option.rect
            cx = r.center().x() + 0.5
            cy = r.center().y() + 0.5
            if element == QStyle.PrimitiveElement.PE_IndicatorSpinUp:
                w, h = 4.0, 2.5
                poly = QPolygonF([QPointF(cx, cy - h), QPointF(cx - w, cy + h), QPointF(cx + w, cy + h)])
            else:
                w = 4.2 if element == QStyle.PrimitiveElement.PE_IndicatorArrowDown else 4.0
                h = 2.8 if element == QStyle.PrimitiveElement.PE_IndicatorArrowDown else 2.5
                poly = QPolygonF([QPointF(cx, cy + h), QPointF(cx - w, cy - h), QPointF(cx + w, cy - h)])
            painter.drawPolygon(poly)
            painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)


def apply_dark_app_style(app: QApplication) -> None:
    """Apply Fusion dark palette & crisp vector indicator arrows (prevents Qt 6.12 Win11 dark-box spinbox bug)."""
    fusion = QStyleFactory.create("Fusion")
    if fusion is not None:
        app.setStyle(DarkFusionProxyStyle(fusion))

    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor("#1e1e1e"))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#cccccc"))
    pal.setColor(QPalette.ColorRole.Base, QColor("#252526"))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#2d2d30"))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#252526"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Button, QColor("#333333"))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor("#dcdcdc"))
    pal.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Link, QColor("#4ec9b0"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor("#007acc"))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Mid, QColor("#3e3e42"))
    pal.setColor(QPalette.ColorRole.Dark, QColor("#181818"))
    pal.setColor(QPalette.ColorRole.Light, QColor("#4a4a4e"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#666666"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#666666"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor("#666666"))
    app.setPalette(pal)


def set_windows_app_user_model_id(app_id: str) -> None:
    """Bind the Windows taskbar identity before creating QApplication so the app icon is always shown."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception as e:
        logger.debug(f"Could not set Windows AppUserModelID: {e}")


def get_preferred_app_icon_path() -> str:
    """Prefer multi-resolution icon.ico on Windows (crisp taskbar sizes), falling back to icon.png."""
    candidates = ("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png", "icon.ico")
    for name in candidates:
        path = resource_path(name)
        if os.path.exists(path):
            return path
    return resource_path("icon.png")


def load_app_icon() -> QIcon:
    """Load the best available application icon with graceful fallback."""
    candidates = ("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png", "icon.ico")
    for name in candidates:
        path = resource_path(name)
        if os.path.exists(path):
            icon = QIcon(path)
            if not icon.isNull():
                return icon

    # Fallback to generated icon if icon assets are missing
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor("#007acc"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 12, 12)

    painter.setPen(Qt.GlobalColor.white)
    font = QFont("Arial", 16, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(QRectF(4, 4, 56, 56), Qt.AlignmentFlag.AlignCenter, "PDF")

    painter.end()
    return QIcon(pixmap)


if __name__ == "__main__":
    startup_args = parse_startup_args(sys.argv)

    if startup_args["mode"] == "updater":
        set_windows_app_user_model_id("FlueschPluesch.MinimalPDFEditor.Updater")
        sys.exit(
            run_updater_mode(
                startup_args["manifest_path"],
                icon_path=get_preferred_app_icon_path(),
            )
        )

    cleanup_stale_updater_dirs()

    set_windows_app_user_model_id("FlueschPluesch.MinimalPDFEditor")
    app = QApplication(sys.argv)
    apply_dark_app_style(app)
    app.setOrganizationName("MinimalPDFEditor")
    app.setApplicationName("MinimalPDFEditor")
    app.setWindowIcon(load_app_icon())
    window = PDFEditor(skip_first_run=bool(startup_args["restore_session"]))
    window.showMaximized()

    if startup_args["restore_session"]:
        app.processEvents()
        session_dir = startup_args["restore_session"]
        restored = restore_editor_session(window, session_dir)
        app.processEvents()
        if startup_args["update_ack"]:
            try:
                ack_tmp = startup_args["update_ack"] + ".tmp"
                with open(ack_tmp, "w", encoding="utf-8") as ack_f:
                    ack_f.write("restored" if restored else "failed")
                os.replace(ack_tmp, startup_args["update_ack"])
            except OSError as e:
                logger.error(f"Could not write update ack file: {e}")
        if restored:
            shutil.rmtree(session_dir, ignore_errors=True)
    elif startup_args["positional"]:
        pos_args = startup_args["positional"]
        # Strip potential wrapping quotes from the argument
        file_path = pos_args[0].strip('\'"')
        file_path = os.path.abspath(file_path)
        
        # If the path doesn't exist directly, check if it was split by spaces without quotes
        if not os.path.exists(file_path):
            joined_path = " ".join(pos_args).strip('\'"')
            joined_path = os.path.abspath(joined_path)
            if os.path.exists(joined_path):
                file_path = joined_path
        
        logger.info(f"Startup argument path: {file_path}")
        if os.path.exists(file_path) and file_path.lower().endswith(".pdf"):
            window.open_pdf_file(file_path)
        else:
            logger.warning(f"Startup file path not found or invalid: {file_path}")

    if startup_args["cleanup_updater"]:
        schedule_updater_cleanup(startup_args["cleanup_updater"], parent=window)
            
    sys.exit(app.exec())
