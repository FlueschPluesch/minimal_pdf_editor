import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DPI = 150
PDF_ZOOM = DPI / 72.0  # Base rendering zoom from PDF to Scene
MIN_VIEW_ZOOM = 0.1
MAX_VIEW_ZOOM = 10.0
MAX_SEARCH_MATCHES = 2000


def parse_page_range(spec: str, total_pages: int) -> list[int]:
    """Parse a 1-based page specification like '1-3, 5, 7-6' into 0-based page indices.

    Raises ValueError if the syntax is invalid or any page number is out of [1, total_pages].
    """
    if total_pages <= 0:
        raise ValueError("Document has no pages.")
    cleaned = (spec or "").strip()
    if not cleaned:
        raise ValueError("Page range cannot be empty.")

    indices: list[int] = []
    for raw_part in cleaned.split(","):
        part = raw_part.strip()
        if not part:
            raise ValueError(f"Empty token in page range: '{spec}'")
        if "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2 or not bounds[0].strip().isdigit() or not bounds[1].strip().isdigit():
                raise ValueError(f"Invalid range '{part}'. Use format like '1-3, 5'.")
            start_p = int(bounds[0].strip())
            end_p = int(bounds[1].strip())
            if start_p < 1 or start_p > total_pages or end_p < 1 or end_p > total_pages:
                raise ValueError(f"Page range '{part}' is out of bounds (1–{total_pages}).")
            step = 1 if start_p <= end_p else -1
            for p in range(start_p, end_p + step, step):
                indices.append(p - 1)
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid page number '{part}'.")
            p = int(part)
            if p < 1 or p > total_pages:
                raise ValueError(f"Page {p} is out of bounds (1–{total_pages}).")
            indices.append(p - 1)

    if not indices:
        raise ValueError("No pages selected.")
    return indices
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
