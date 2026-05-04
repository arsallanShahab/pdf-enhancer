"""
PDF Enhancement Engine
- OCR for scanned PDFs (makes text selectable/searchable)
- Remove hyperlinks and optional link text (including image-baked URLs)
- Add custom watermark with proper opacity
- Clean and rebuild PDF with proper metadata
"""

import os
import io
import re
import logging

import fitz  # PyMuPDF
from PIL import Image, ImageDraw
import pytesseract
from pdf2image import convert_from_path
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

logger = logging.getLogger(__name__)

# URL regex used in multiple places
URL_RE = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)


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
            stats['links_removed'] = self._remove_links(doc)
            doc.save(self.output_path, garbage=4, deflate=True, clean=True)

        if self.options.get('watermark_text'):
            self._add_watermark_overlay(self.output_path)

        doc.close()
        return stats

    # ── helpers ────────────────────────────────────────────────────────────────

    def _is_scanned(self, doc) -> bool:
        total_chars = sum(len(p.get_text().strip()) for p in doc)
        return (total_chars / max(len(doc), 1)) < 50

    def _remove_links(self, doc) -> int:
        """Remove hyperlink annotations and optionally white-out visible URL text."""
        removed = 0
        for page in doc:
            for link in page.get_links():
                page.delete_link(link)
                removed += 1

            annots_to_delete = [a for a in page.annots() if a.type[0] == fitz.PDF_ANNOT_LINK]
            for annot in annots_to_delete:
                page.delete_annot(annot)

            if self.options.get('remove_link_text'):
                for block in page.get_text("dict")["blocks"]:
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            if URL_RE.search(span.get("text", "")):
                                page.draw_rect(
                                    fitz.Rect(span["bbox"]),
                                    color=(1, 1, 1), fill=(1, 1, 1)
                                )
        return removed

    def _ocr_pipeline(self, doc, stats: dict):
        """
        Full OCR pipeline:
        1. Render pages to high-res PNG images
        2. Optionally paint over URL regions detected by OCR (image-baked URLs)
        3. Rebuild as searchable PDF (image background + invisible text layer)
        """
        stats['links_removed'] = self._remove_links(doc)

        # FIX 1: track actual DPI so px_to_pt is always correct
        dpi = 300 if self.options.get('output_quality') == 'high' else 200
        self._render_dpi = dpi

        logger.info(f"Converting pages to images at {dpi} DPI...")
        images = convert_from_path(
            self.input_path,
            dpi=dpi,
            fmt='png',
            thread_count=2
        )

        tmp_dir = '/tmp/pdf_ocr_pages'
        os.makedirs(tmp_dir, exist_ok=True)

        page_pdfs = []
        for i, img in enumerate(images):
            logger.info(f"  OCR page {i+1}/{len(images)}")
            page_pdf_path = os.path.join(tmp_dir, f"page_{i:04d}.pdf")
            self._render_ocr_page(img, page_pdf_path)
            page_pdfs.append(page_pdf_path)

        self._merge_pdfs(page_pdfs, self.output_path)

        for p in page_pdfs:
            try:
                os.remove(p)
            except Exception:
                pass

    def _render_ocr_page(self, pil_image: Image.Image, output_path: str):
        """
        Render one page:
        - Optionally erase URL regions from the PIL image (fixes image-baked URLs like footer)
        - Embed as lossless PNG background (fixes blur vs JPEG)
        - Overlay invisible OCR text for searchability
        """
        # Normalise mode early
        if pil_image.mode not in ('RGB',):
            pil_image = pil_image.convert('RGB')

        img_w, img_h = pil_image.size
        dpi = getattr(self, '_render_dpi', 300)
        # FIX 1: use actual render DPI for correct pt scaling
        px_to_pt = 72.0 / dpi

        # Run OCR once; reuse data for both URL removal and text overlay
        ocr_data = pytesseract.image_to_data(
            pil_image,
            output_type=pytesseract.Output.DICT,
            config='--oem 1 --psm 3'
        )

        # FIX 2: paint over URL tokens directly on the PIL image pixels.
        # This handles URLs baked into the scanned image (e.g. https://www.makaut.com footer).
        # We group adjacent URL tokens on the same line into a single wider rect for a clean cover.
        if self.options.get('remove_link_text'):
            draw = ImageDraw.Draw(pil_image)
            n = len(ocr_data['text'])
            # Group tokens by (block_num, par_num, line_num) to merge adjacent URL pieces
            line_url_boxes: dict = {}
            for j in range(n):
                word = ocr_data['text'][j]
                if not word.strip():
                    continue
                if URL_RE.search(word):
                    key = (ocr_data['block_num'][j], ocr_data['par_num'][j], ocr_data['line_num'][j])
                    x0 = ocr_data['left'][j]
                    y0 = ocr_data['top'][j]
                    x1 = x0 + ocr_data['width'][j]
                    y1 = y0 + ocr_data['height'][j]
                    if key in line_url_boxes:
                        ex0, ey0, ex1, ey1 = line_url_boxes[key]
                        line_url_boxes[key] = (min(ex0, x0), min(ey0, y0), max(ex1, x1), max(ey1, y1))
                    else:
                        line_url_boxes[key] = (x0, y0, x1, y1)

            for (x0, y0, x1, y1) in line_url_boxes.values():
                pad = 4
                draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], fill=(255, 255, 255))
            del draw

        page_w_pt = img_w * px_to_pt
        page_h_pt = img_h * px_to_pt

        c = canvas.Canvas(output_path, pagesize=(page_w_pt, page_h_pt))

        # FIX 1: save as lossless PNG — eliminates JPEG compression blur entirely
        img_buf = io.BytesIO()
        pil_image.save(img_buf, format='PNG', optimize=False)
        img_buf.seek(0)
        c.drawImage(ImageReader(img_buf), 0, 0, width=page_w_pt, height=page_h_pt)

        # Invisible text overlay for searchability / copy-paste
        c.setFillColorRGB(0, 0, 0, alpha=0)

        n = len(ocr_data['text'])
        for j in range(n):
            word = ocr_data['text'][j]
            conf = int(ocr_data['conf'][j])
            if not word.strip() or conf < 30:
                continue
            if self.options.get('remove_link_text') and URL_RE.search(word):
                continue

            x = ocr_data['left'][j] * px_to_pt
            y_top = ocr_data['top'][j] * px_to_pt
            w = ocr_data['width'][j] * px_to_pt
            h = ocr_data['height'][j] * px_to_pt

            if w <= 0 or h <= 0:
                continue

            y_rl = page_h_pt - y_top - h
            font_size = max(h * 0.85, 4)

            try:
                c.setFont('Helvetica', font_size)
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
        writer = fitz.open()
        for path in page_paths:
            page_doc = fitz.open(path)
            writer.insert_pdf(page_doc)
            page_doc.close()
        writer.save(output_path, garbage=4, deflate=True)
        writer.close()

    def _add_watermark_overlay(self, pdf_path: str):
        """
        FIX 3: PyMuPDF's insert_text does not support fill_opacity / alpha.
        Solution: build a proper transparent watermark PDF with ReportLab
        (which supports setFillColorRGB alpha natively), then overlay it onto
        each page using PyMuPDF's show_pdf_page which respects transparency.
        """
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
        tmp_wm_dir = '/tmp/pdf_watermarks'
        os.makedirs(tmp_wm_dir, exist_ok=True)
        wm_pages = []

        for i, page in enumerate(doc):
            pw, ph = page.rect.width, page.rect.height
            wm_path = os.path.join(tmp_wm_dir, f'wm_{i}.pdf')
            self._make_watermark_page(wm_path, pw, ph, text, r, g, b, opacity)
            wm_pages.append(wm_path)

        doc.close()

        # Re-open and overlay the watermark pages
        doc = fitz.open(pdf_path)
        for i, page in enumerate(doc):
            wm_doc = fitz.open(wm_pages[i])
            page.show_pdf_page(page.rect, wm_doc, 0, overlay=True)
            wm_doc.close()

        tmp_path = pdf_path + '.wm_tmp.pdf'
        doc.save(tmp_path, garbage=4, deflate=True)
        doc.close()
        os.replace(tmp_path, pdf_path)

        for p in wm_pages:
            try:
                os.remove(p)
            except Exception:
                pass

    def _make_watermark_page(self, path: str, pw: float, ph: float,
                              text: str, r: float, g: float, b: float, opacity: float):
        """Single-page transparent PDF with diagonal repeated watermark text."""
        c = canvas.Canvas(path, pagesize=(pw, ph))
        # ReportLab's setFillColorRGB alpha parameter works correctly here
        c.setFillColorRGB(r, g, b, alpha=opacity)

        font_size = min(pw, ph) * 0.06
        c.setFont('Helvetica-Bold', font_size)

        positions = [
            (pw * 0.25, ph * 0.35),
            (pw * 0.55, ph * 0.65),
            (pw * 0.15, ph * 0.70),
            (pw * 0.60, ph * 0.25),
        ]

        for (px, py) in positions:
            c.saveState()
            c.translate(px, py)
            c.rotate(45)
            c.drawCentredString(0, 0, text)
            c.restoreState()

        c.save()