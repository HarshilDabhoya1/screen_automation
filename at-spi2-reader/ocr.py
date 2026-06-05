"""
ocr.py — Phase 3

Runs Tesseract OCR on a captured image and returns a structured layout
tree that mirrors the dict format produced by tree_walker.py.

Pipeline
────────
  PNG  →  preprocess()  →  tesseract  →  word boxes  →  group_into_lines()
       →  classify_elements()  →  [{role, name, pos, size, text, states}]

Preprocessing improves OCR accuracy on:
  • Dark-theme GNOME apps  (invert if mean brightness < threshold)
  • Low-contrast apps      (auto-contrast via PIL.ImageOps)
  • Scaled HiDPI outputs   (downsample to 150 DPI equivalent)

Element classification is heuristic:
  We don't detect button borders or input-field underlines at this stage.
  Every OCR'd text block becomes a "label" node.  The LLM planner receives
  the raw text + position and can decide what is interactive.
  Phase 4 will add CNN-based UI element detection on top of this.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)


# ── Data types ────────────────────────────────────────────────────────────────

@dataclass
class OcrWord:
    text:       str
    x:          int
    y:          int
    w:          int
    h:          int
    conf:       float   # tesseract confidence 0-100
    block_num:  int
    par_num:    int
    line_num:   int
    word_num:   int


@dataclass
class OcrLine:
    words:  list[OcrWord] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words if w.text.strip())

    @property
    def x(self) -> int:
        return min(w.x for w in self.words) if self.words else 0

    @property
    def y(self) -> int:
        return min(w.y for w in self.words) if self.words else 0

    @property
    def w(self) -> int:
        if not self.words:
            return 0
        right = max(w.x + w.w for w in self.words)
        return right - self.x

    @property
    def h(self) -> int:
        if not self.words:
            return 0
        return max(w.h for w in self.words)

    @property
    def mean_conf(self) -> float:
        if not self.words:
            return 0.0
        return sum(w.conf for w in self.words) / len(self.words)


# ── Config ────────────────────────────────────────────────────────────────────

MIN_CONFIDENCE    = 30    # discard words below this tesseract confidence
MIN_WORD_HEIGHT   = 4     # discard tiny noise artefacts (px)
MAX_IMAGE_WIDTH   = 2560  # downsample wider images before OCR
DARK_THRESHOLD    = 128   # mean pixel value below this → invert image


# ── Main entry point ──────────────────────────────────────────────────────────

def run_ocr(image_path: str,
            region_x: int = 0,
            region_y: int = 0,
            lang: str = "eng") -> Optional[dict]:
    """
    Run OCR on the image at image_path.

    region_x, region_y: the desktop-absolute coordinates of the image's
    top-left corner (so returned node positions are in desktop space).

    Returns a tree dict in the same format as tree_walker.serialize_node(),
    or None if tesseract is not available / OCR returned nothing useful.
    """
    try:
        import pytesseract
        from PIL import Image
    except ImportError:
        log.error("pytesseract / Pillow not installed.  "
                  "Run: pip install pytesseract Pillow  "
                  "and: sudo apt install tesseract-ocr tesseract-ocr-eng")
        return None

    try:
        img = Image.open(image_path)
    except Exception as e:
        log.error("Cannot open image %s: %s", image_path, e)
        return None

    img = _preprocess(img)

    # ── Run tesseract ──
    try:
        data = pytesseract.image_to_data(
            img,
            lang=lang,
            output_type=pytesseract.Output.DICT,
            config="--psm 11",   # sparse text: finds text anywhere on page
        )
    except Exception as e:
        log.error("tesseract failed: %s", e)
        return None

    # ── Parse word boxes ──
    words = _parse_words(data, region_x, region_y)
    if not words:
        log.debug("No usable words from OCR")
        return None

    # ── Group into lines ──
    lines = _group_into_lines(words)

    # ── Build tree ──
    return _build_tree(lines, image_path, region_x, region_y, img.size)


# ── Preprocessing ─────────────────────────────────────────────────────────────

def _preprocess(img):
    """Enhance image for better OCR accuracy."""
    from PIL import Image, ImageOps, ImageFilter

    # Convert to RGB if needed
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    # Downsample very wide images (HiDPI → 1920-wide equivalent)
    if img.width > MAX_IMAGE_WIDTH:
        scale  = MAX_IMAGE_WIDTH / img.width
        neww   = MAX_IMAGE_WIDTH
        newh   = int(img.height * scale)
        img    = img.resize((neww, newh), Image.LANCZOS)
        log.debug("Downsampled to %dx%d", neww, newh)

    # Convert to greyscale for analysis
    grey = img.convert("L")

    # Detect dark theme: if the image is mostly dark, invert it
    import statistics
    sample = list(grey.getdata())
    # Sample every 100th pixel for speed
    mean_val = statistics.mean(sample[::100]) if sample else 128
    if mean_val < DARK_THRESHOLD:
        log.debug("Dark theme detected (mean=%.0f) — inverting", mean_val)
        grey = ImageOps.invert(grey)

    # Auto-contrast to improve separation between text and background
    grey = ImageOps.autocontrast(grey, cutoff=2)

    # Mild sharpening helps OCR on blurry screenshots
    grey = grey.filter(ImageFilter.SHARPEN)

    return grey


# ── Word parsing ──────────────────────────────────────────────────────────────

def _parse_words(data: dict,
                 offset_x: int,
                 offset_y: int) -> list[OcrWord]:
    words = []
    n = len(data["text"])

    for i in range(n):
        text = data["text"][i].strip()
        conf = float(data["conf"][i])

        if not text:
            continue
        if conf < MIN_CONFIDENCE:
            continue
        if data["height"][i] < MIN_WORD_HEIGHT:
            continue

        words.append(OcrWord(
            text      = text,
            x         = data["left"][i]   + offset_x,
            y         = data["top"][i]    + offset_y,
            w         = data["width"][i],
            h         = data["height"][i],
            conf      = conf,
            block_num = data["block_num"][i],
            par_num   = data["par_num"][i],
            line_num  = data["line_num"][i],
            word_num  = data["word_num"][i],
        ))

    return words


# ── Line grouping ─────────────────────────────────────────────────────────────

def _group_into_lines(words: list[OcrWord]) -> list[OcrLine]:
    """
    Group words that share the same (block, par, line) key into OcrLine objects,
    then sort lines top-to-bottom, left-to-right.
    """
    buckets: dict[tuple, OcrLine] = {}

    for w in words:
        key = (w.block_num, w.par_num, w.line_num)
        if key not in buckets:
            buckets[key] = OcrLine()
        buckets[key].words.append(w)

    # Sort words within each line left-to-right
    for line in buckets.values():
        line.words.sort(key=lambda w: w.x)

    # Sort lines top-to-bottom
    lines = sorted(buckets.values(), key=lambda l: (l.y, l.x))

    # Filter out empty lines
    return [l for l in lines if l.text.strip()]


# ── Tree builder ──────────────────────────────────────────────────────────────

def _build_tree(lines:     list[OcrLine],
                image_path: str,
                region_x:   int,
                region_y:   int,
                image_size: tuple) -> dict:
    """
    Build a tree dict matching the tree_walker.py format.
    Every OCR'd line becomes a "label" child node.
    """
    children = []
    for idx, line in enumerate(lines):
        if not line.text.strip():
            continue

        node = {
            "id":     f"ocr_{idx}",
            "role":   "label",           # generic; LLM will interpret
            "name":   line.text,
            "desc":   "",
            "states": ["visible", "showing"],
            "pos":    {"x": line.x, "y": line.y},
            "size":   {"w": line.w, "h": line.h},
            "text":   line.text,
            "source": "ocr",
            "conf":   round(line.mean_conf, 1),
        }

        # Heuristic: short ALL-CAPS or Title Case text in a small bounding box
        # is likely a button label
        if _looks_like_button(line):
            node["role"]   = "push button"
            node["states"] = ["visible", "showing", "enabled", "focusable"]

        # Heuristic: lines ending in ':' are usually field labels
        elif line.text.rstrip().endswith(":"):
            node["role"] = "label"

        children.append(node)

    img_w, img_h = image_size
    return {
        "id":       "ocr_root",
        "role":     "document frame",
        "name":     f"OCR capture ({os.path.basename(image_path)})",
        "desc":     f"Screenshot OCR at ({region_x},{region_y}) size {img_w}×{img_h}",
        "states":   ["visible"],
        "pos":      {"x": region_x, "y": region_y},
        "size":     {"w": img_w, "h": img_h},
        "source":   "ocr",
        "children": children,
    }


def _looks_like_button(line: OcrLine) -> bool:
    """
    Very rough heuristic: a button tends to be:
    - Short (1-4 words)
    - Compact height relative to width  OR  roughly square
    - Title Case or ALL CAPS
    """
    text = line.text.strip()
    words = text.split()

    if len(words) > 4:
        return False

    # Check case pattern
    is_title = text.istitle()
    is_upper = text.isupper()
    if not (is_title or is_upper):
        return False

    # Compact aspect ratio
    if line.h > 0 and line.w / line.h < 8:
        return True

    return False
