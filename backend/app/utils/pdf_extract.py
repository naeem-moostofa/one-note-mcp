"""Local text extraction from PDF "file printout" attachments.

OneNote rasterizes every PDF page into its own embedded image; fetching those costs one Graph
``$value`` request each. Instead we fetch the source PDF once (see graph_client `_parse_page_elements`
/ `pdf_attachment`) and pull text locally with PyMuPDF. Digital slide decks carry a real, lossless
embedded text layer (free); only pages with too little extractable text fall back to Vision OCR of a
locally rendered page. See plans/attachment-fetch-optimization.md.

Extraction runs in two passes so the caller never holds more than one rendered page at a time:
`extract_pdf_text` returns the embedded text plus the indices that need OCR, then `render_pdf_page`
renders those pages one at a time as the caller consumes them. Both are pure PyMuPDF/CPU work with
no network, meant to run inside `asyncio.to_thread`; each opens and closes its own document within
that one call, so a `fitz.Document` (not thread-safe) never crosses threads. Re-opening per page is
~0.4 ms and flat in page count — negligible beside a ~50 ms render — because the source bytes are
already in memory. See plans/railway-cost-investigation.md.
"""

import logging
from dataclasses import dataclass
from typing import cast

import fitz  # PyMuPDF

logger = logging.getLogger(__name__)

# MuPDF's C core writes diagnostics (e.g. the benign "format error: No common ancestor in structure
# tree" on tagged PDFs) straight to the process stderr, bypassing Python logging. Route them into the
# standard logging system under the `pymupdf` logger instead — they arrive at DEBUG, so they're
# silent at the app's INFO level but captured and turn-up-able when actually debugging a PDF.
fitz.set_messages(pylogging=True)

# PDF user space is 72 units per inch, so get_pixmap() with no matrix renders at 72 DPI.
_PDF_POINTS_PER_INCH = 72.0


@dataclass
class PdfText:
    """Result of the text pass over one PDF.

    `page_texts` is index-aligned to the PDF pages (embedded text, always kept).
    `ocr_page_indices` lists the pages the detector flagged — the caller renders each with
    `render_pdf_page`, OCRs it, and passes the results, keyed by page index, to `merge_pdf_text`.
    """

    page_texts: list[str]
    ocr_page_indices: list[int]


def extract_pdf_text(pdf_bytes: bytes, *, text_threshold: int) -> PdfText:
    """Open a PDF from bytes, pull per-page embedded text, and flag the pages needing OCR.

    A page is sent to OCR only when its embedded text is shorter than ``text_threshold`` — i.e. it's
    a figure/scan page with no usable text layer. (An earlier image-coverage heuristic was dropped:
    it summed overlapping image rects and so flagged text-rich decorated slides — e.g. decks with a
    per-page watermark — for needless OCR, replacing clean embedded text with noisy OCR.)

    No rendering happens here: `get_pixmap` is both the slow and the memory-heavy step, so it is
    deferred to `render_pdf_page` and paid one page at a time.
    """
    page_texts: list[str] = []
    ocr_page_indices: list[int] = []

    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        for index in range(document.page_count):
            page = document.load_page(index)
            # PyMuPDF's get_text() stub returns str | list | dict; the "text" mode always yields str.
            text = cast(str, page.get_text("text"))
            page_texts.append(text)
            if len(text.strip()) < text_threshold:
                ocr_page_indices.append(index)

    logger.info(
        "PDF extracted: %d page(s), %d need OCR",
        len(page_texts), len(ocr_page_indices),
    )
    return PdfText(page_texts=page_texts, ocr_page_indices=ocr_page_indices)


def render_pdf_page(pdf_bytes: bytes, page_index: int, *, render_dpi: int) -> bytes:
    """Render one page to PNG bytes, for OCR of a figure page flagged by `extract_pdf_text`."""
    zoom = render_dpi / _PDF_POINTS_PER_INCH
    matrix = fitz.Matrix(zoom, zoom)

    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        pixmap = document.load_page(page_index).get_pixmap(matrix=matrix)
        return pixmap.tobytes("png")


def merge_pdf_text(page_texts: list[str], ocr_by_index: dict[int, str]) -> str:
    """Combine embedded text with OCR text, in page order, deduping repeated lines.

    The embedded text is always kept. For an OCR'd page, only OCR lines not already present in that
    page's embedded text are appended — Vision re-reads text the PDF already carries, so this avoids
    doubling. Lines are matched on their stripped form.
    """
    parts: list[str] = []
    for index, page_text in enumerate(page_texts):
        if page_text.strip():
            parts.append(page_text.strip())

        ocr_text = ocr_by_index.get(index, "")
        if not ocr_text.strip():
            continue
        existing = {line.strip() for line in page_text.splitlines() if line.strip()}
        new_lines = [line for line in ocr_text.splitlines() if line.strip() and line.strip() not in existing]
        if new_lines:
            parts.append("\n".join(new_lines))

    return "\n\n".join(parts)
