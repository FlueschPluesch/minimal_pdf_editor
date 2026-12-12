import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DPI = 150
PDF_ZOOM = DPI / 72.0  # Base rendering zoom from PDF to Scene
MIN_VIEW_ZOOM = 0.1
MAX_VIEW_ZOOM = 10.0
MAX_SEARCH_MATCHES = 2000
PAGE_SPACING = 20  # Vertical gap in scene pixels between rendered PDF pages

FONT_LIST = [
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
    "Verdana",
]
