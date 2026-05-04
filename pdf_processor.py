"""
PDF Enhancement Engine
- OCR for scanned PDFs (makes text selectable/searchable)
- Remove hyperlinks and optional link text
- Add custom watermark
- Clean and rebuild PDF with proper metadata
"""

import os
import io
import re
import logging
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
import pytesseract
from pdf2image import convert_from_path
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor, Color
import math

logger = logging.getLogger(__name__)


class PDFProcessor:
    def __init__(self, input_path: str, output_path: str, options: dict):
        self.input_path = input_path
        self.output_path = output_path
        self.options = options

    def process(self) -> dict:
        doc = fitz.open(self.input_path)
        stats = {
            'pages': len(doc),
            'links_removed': 0,
            'ocr_applied': False,
            'watermark_added': bool(self.options.get('watermark_text')),
        }

        is_scanned = self._is_scanned(doc)
        logger.info(f"PDF type: {'scanned' if is_scanned else 'digital'}, pages: {stats['pages']}")

        if is_scanned and self.options.get('ocr_enabled'):
            logger.info("Applying OCR pipeline...")
            self._ocr_pipeline(doc, stats)
            stats['ocr_applied'] = True
        else:
            # Digital PDF: clean links, optionally rebuild
            stats['links_removed'] = self._remove_links(doc)
            doc.save(self.output_path, garbage=4, deflate=True, clean=True)

        # Add watermark as overlay if requested
        if self.options.get('watermark_text'):
            self._add_watermark_overlay(self.output_path)

        doc.close()
        return stats

    # ── helpers ────────────────────────────────────────────────────────────────

    def _is_scanned(self, doc) -> bool:
        """Heuristic: if most pages have very little selectable text, it's scanned."""
        total_chars = 0
        for page in doc:
            total_chars += len(page.get_text().strip())
        avg = total_chars / max(len(doc), 1)
        return avg < 50  # fewer than 50 chars/page on average → likely scanned

    def _remove_links(self, doc) -> int:
        """Remove all hyperlink annotations and optionally their visible text."""
        removed = 0
        link_url_pattern = re.compile(
            r'https?://\S+|www\.\S+',
            re.IGNORECASE
        )

        for page in doc:
            # Remove annotation links
            links = page.get_links()
            for link in links:
                page.delete_link(link)
                removed += 1

            # Remove annotation objects of type URI
            annots_to_delete = []
            for annot in page.annots():
                if annot.type[0] in (fitz.PDF_ANNOT_LINK,):
                    annots_to_delete.append(annot)
            for annot in annots_to_delete:
                page.delete_annot(annot)

            # Optionally white-out visible URL text
            if self.options.get('remove_link_text'):
                blocks = page.get_text("dict")["blocks"]
                for block in blocks:
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            text = span.get("text", "")
                            if link_url_pattern.search(text):
                                bbox = fitz.Rect(span["bbox"])
                                page.draw_rect(bbox, color=(1, 1, 1), fill=(1, 1, 1))

        return removed

    def _ocr_pipeline(self, doc, stats: dict):
        """
        Full OCR pipeline for scanned PDFs:
        1. Render each page to high-res image
        2. OCR with tesseract (returns hOCR / text + bbox)
        3. Rebuild as a proper searchable PDF using ReportLab
        """
        # First: remove links from the original if any
        stats['links_removed'] = self._remove_links(doc)

        dpi = 300 if self.options.get('output_quality') == 'high' else 200

        logger.info(f"Converting pages to images at {dpi} DPI...")
        images = convert_from_path(
            self.input_path,
            dpi=dpi,
            fmt='png',
            thread_count=2
        )

        # Build output PDF page by page using ReportLab
        from reportlab.platypus import SimpleDocTemplate
        pdf_pages = []

        tmp_dir = '/tmp/pdf_ocr_pages'
        os.makedirs(tmp_dir, exist_ok=True)

        page_pdfs = []
        for i, img in enumerate(images):
            logger.info(f"  OCR page {i+1}/{len(images)}")
            page_pdf_path = os.path.join(tmp_dir, f"page_{i:04d}.pdf")
            self._render_ocr_page(img, page_pdf_path, i)
            page_pdfs.append(page_pdf_path)

        # Merge all page PDFs
        self._merge_pdfs(page_pdfs, self.output_path)

        # Cleanup
        for p in page_pdfs:
            try:
                os.remove(p)
            except Exception:
                pass

    def _render_ocr_page(self, pil_image: Image.Image, output_path: str, page_idx: int):
        """
        Render one OCR'd page: background image + invisible text layer.
        This gives you a searchable PDF that looks exactly like the original.
        """
        img_w, img_h = pil_image.size

        # Run tesseract to get word-level bboxes
        ocr_data = pytesseract.image_to_data(
            pil_image,
            output_type=pytesseract.Output.DICT,
            config='--oem 1 --psm 3'
        )

        # Page dimensions for PDF (points, 1pt = 1/72 inch)
        # At 300dpi: 1px = 72/300 pt
        px_to_pt = 72.0 / 300.0
        page_w_pt = img_w * px_to_pt
        page_h_pt = img_h * px_to_pt

        c = canvas.Canvas(output_path, pagesize=(page_w_pt, page_h_pt))

        # Draw the full-page image as background
        img_buf = io.BytesIO()
        # Convert to RGB if needed (handles RGBA, palette modes etc.)
        if pil_image.mode not in ('RGB', 'L'):
            pil_image = pil_image.convert('RGB')
        pil_image.save(img_buf, format='JPEG', quality=92, optimize=True)
        img_buf.seek(0)
        img_reader = ImageReader(img_buf)
        c.drawImage(img_reader, 0, 0, width=page_w_pt, height=page_h_pt)

        # Invisible text overlay for searchability
        c.setFillColorRGB(0, 0, 0, alpha=0)  # transparent

        n = len(ocr_data['text'])
        for j in range(n):
            word = ocr_data['text'][j]
            conf = int(ocr_data['conf'][j])
            if not word.strip() or conf < 30:
                continue

            # Skip URLs if remove_link_text is on
            if self.options.get('remove_link_text') and re.search(r'https?://|www\.', word, re.I):
                continue

            x = ocr_data['left'][j] * px_to_pt
            y_top = ocr_data['top'][j] * px_to_pt
            w = ocr_data['width'][j] * px_to_pt
            h = ocr_data['height'][j] * px_to_pt

            if w <= 0 or h <= 0:
                continue

            # ReportLab origin is bottom-left; image origin is top-left
            y_rl = page_h_pt - y_top - h

            font_size = max(h * 0.85, 4)
            try:
                c.setFont('Helvetica', font_size)
                # Scale text to fit bbox width
                text_w = c.stringWidth(word, 'Helvetica', font_size)
                if text_w > 0:
                    c.saveState()
                    c.translate(x, y_rl)
                    c.scale(min(w / text_w, 2.0), 1.0)
                    c.drawString(0, 0, word)
                    c.restoreState()
            except Exception:
                pass

        c.save()

    def _merge_pdfs(self, page_paths: list, output_path: str):
        """Merge individual page PDFs into one."""
        writer = fitz.open()
        for path in page_paths:
            page_doc = fitz.open(path)
            writer.insert_pdf(page_doc)
            page_doc.close()
        writer.save(output_path, garbage=4, deflate=True)
        writer.close()

    def _add_watermark_overlay(self, pdf_path: str):
        """Add a diagonal text watermark to every page of the PDF at pdf_path."""
        text = self.options['watermark_text']
        opacity = float(self.options.get('watermark_opacity', 0.15))
        color_hex = self.options.get('watermark_color', '#888888').lstrip('#')

        try:
            r = int(color_hex[0:2], 16) / 255
            g = int(color_hex[2:4], 16) / 255
            b = int(color_hex[4:6], 16) / 255
        except Exception:
            r, g, b = 0.5, 0.5, 0.5

        doc = fitz.open(pdf_path)
        for page in doc:
            w, h = page.rect.width, page.rect.height

            # Draw text diagonally at multiple positions
            angle = 45
            font_size = min(w, h) * 0.06
            color = (r, g, b)

            positions = [
                (w * 0.25, h * 0.35),
                (w * 0.55, h * 0.65),
                (w * 0.15, h * 0.70),
                (w * 0.60, h * 0.25),
            ]

            for px, py in positions:
                page.insert_text(
                    (px, py),
                    text,
                    fontsize=font_size,
                    color=color,
                    rotate=angle,
                    overlay=True,
                    fill_opacity=opacity,
                )

        tmp_path = pdf_path + '.wm_tmp.pdf'
        doc.save(tmp_path, garbage=4, deflate=True)
        doc.close()
        os.replace(tmp_path, pdf_path)
