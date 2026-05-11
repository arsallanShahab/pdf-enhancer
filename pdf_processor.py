"""
PDF Enhancement Engine
- OCR for scanned PDFs (searchable overlay or word-like text rebuild)
- Remove hyperlinks and optional link text (including image-baked URLs)
- Add custom watermark with proper opacity
- Clean and rebuild PDF with proper metadata
"""

import os
import io
import re
import logging
import tempfile
import zipfile

import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
import pytesseract
from pdf2image import convert_from_path
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

logger = logging.getLogger(__name__)

# URL regex used in multiple places
URL_RE = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)

# PII regex patterns
PII_PATTERNS = [
    re.compile(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+'), # Email
    re.compile(r'\b\d{3}-\d{2}-\d{4}\b'), # SSN
    re.compile(r'\b(?:\d[ -]*?){13,16}\b'), # Credit Cards
    re.compile(r'\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}') # Phone
]

class PDFProcessor:
    def __init__(self, input_path: str, output_path: str, options: dict):
        self.input_path = input_path
        self.output_path = output_path
        self.options = options

    def process(self) -> dict:
        doc = fitz.open(self.input_path)
        export_markdown = self.options.get('export_markdown', False)
        working_pdf_path = self.output_path if not export_markdown else f"{self.output_path}_tmp.pdf"
        reconstruction_mode = self.options.get('reconstruction_mode', 'auto')
        stats = {
            'pages': len(doc),
            'links_removed': 0,
            'ocr_applied': False,
            'reconstruction_mode': reconstruction_mode,
            'watermark_added': bool(self.options.get('watermark_text')),
            'metadata_stripped': self.options.get('remove_metadata', False),
            'pii_redacted': self.options.get('redact_pii', False),
            'export_markdown': self.options.get('export_markdown', False),
        }

        is_scanned = self._is_scanned(doc)
        logger.info(f"PDF type: {'scanned' if is_scanned else 'digital'}, pages: {stats['pages']}")

        if is_scanned and self.options.get('ocr_enabled'):
            logger.info("Applying OCR pipeline...")
            self._ocr_pipeline(doc, stats, working_pdf_path)
            stats['ocr_applied'] = True
        else:
            if self.options.get('remove_links', True) or self.options.get('remove_link_text') or self.options.get('redact_pii'):
                stats['links_removed'] = self._remove_links_and_pii(doc)
            
            doc.save(working_pdf_path, garbage=4, deflate=True, clean=True)

        pdf_file_path = working_pdf_path

        if self.options.get('remove_metadata'):
            self._remove_pdf_metadata(pdf_file_path)
            
        if self.options.get('inv_watermark'):
            self._add_invisible_watermark(pdf_file_path)

        if self.options.get('watermark_text'):
            self._add_watermark_overlay(pdf_file_path)
            
        doc.close()
        
        if export_markdown:
            md_path = self.output_path + ".md"
            self._extract_markdown(pdf_file_path, md_path)
            
            with zipfile.ZipFile(self.output_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                zipf.write(pdf_file_path, os.path.basename(self.input_path).replace('.pdf', '_enhanced.pdf'))
                zipf.write(md_path, os.path.basename(self.input_path).replace('.pdf', '.md'))
                
            if os.path.exists(pdf_file_path):
                os.remove(pdf_file_path)
            if os.path.exists(md_path):
                os.remove(md_path)

        return stats

    # ── helpers ────────────────────────────────────────────────────────────────

    def _is_scanned(self, doc) -> bool:
        total_chars = sum(len(p.get_text().strip()) for p in doc)
        return (total_chars / max(len(doc), 1)) < 50

    def _remove_links_and_pii(self, doc) -> int:
        """Remove hyperlink annotations and optionally white-out visible URL text or redact PII."""
        removed = 0
        for page in doc:
            if self.options.get('remove_links', True):
                for link in page.get_links():
                    page.delete_link(link)
                    removed += 1

                annots_iter = page.annots()
                annots_to_delete = []
                if annots_iter:
                    annots_to_delete = [a for a in annots_iter if a.type[0] == fitz.PDF_ANNOT_LINK]
                for annot in annots_to_delete:
                    page.delete_annot(annot)

            # Process text blocks for URL whiteout or PII black-out
            if self.options.get('remove_link_text') or self.options.get('redact_pii'):
                for block in page.get_text("dict")["blocks"]:
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            text = span.get("text", "")
                            
                            # Check URL whiting out
                            if self.options.get('remove_link_text') and URL_RE.search(text):
                                page.draw_rect(
                                    fitz.Rect(span["bbox"]),
                                    color=(1, 1, 1), fill=(1, 1, 1)
                                )
                                continue # Skip checking PII if already whited out
                                
                            # Check PII redaction
                            if self.options.get('redact_pii'):
                                for pii_regex in PII_PATTERNS:
                                    if pii_regex.search(text):
                                        page.draw_rect(
                                            fitz.Rect(span["bbox"]),
                                            color=(0, 0, 0), fill=(0, 0, 0)
                                        )
                                        break
        return removed

    def _ocr_pipeline(self, doc, stats: dict, output_path: str):
        """
        Full OCR pipeline:
        1. Render pages to high-res PNG images
        2. Optionally paint over URL regions detected by OCR (image-baked URLs)
        3. Rebuild as searchable PDF (image background + invisible text layer)
           or as word-like text-first PDF from OCR layout
        """
        if self.options.get('remove_links', True) or self.options.get('remove_link_text') or self.options.get('redact_pii'):
            stats['links_removed'] = self._remove_links_and_pii(doc)

        # FIX 1: track actual DPI so px_to_pt is always correct
        quality = self.options.get('output_quality', 'high')
        dpi_map = {
            'high': 300,
            'ultra': 400,
            'normal': 200
        }
        dpi = dpi_map.get(quality, 300)
        self._render_dpi = dpi
        reconstruction_mode = self.options.get('reconstruction_mode', 'auto')

        logger.info(f"Converting pages to images at {dpi} DPI...")
        images = convert_from_path(
            self.input_path,
            dpi=dpi,
            fmt='png',
            thread_count=2
        )

        tmp_dir = os.path.join(tempfile.gettempdir(), 'pdf_ocr_pages')
        os.makedirs(tmp_dir, exist_ok=True)

        page_pdfs = []
        for i, img in enumerate(images):
            logger.info(f"  OCR page {i+1}/{len(images)}")
            page_pdf_path = os.path.join(tmp_dir, f"page_{i:04d}.pdf")
            if reconstruction_mode == 'word_like':
                self._render_word_like_page(img, page_pdf_path)
            elif reconstruction_mode == 'searchable_image':
                self._render_searchable_image_page(img, page_pdf_path)
            else:
                # Auto mode: favor text-first output for scanned sources
                self._render_word_like_page(img, page_pdf_path)
            page_pdfs.append(page_pdf_path)

        self._merge_pdfs(page_pdfs, output_path)

        for p in page_pdfs:
            try:
                os.remove(p)
            except Exception:
                pass

    def _enhance_scanned_image(self, pil_image: Image.Image) -> Image.Image:
        """Improve scanned page readability before OCR/rendering."""
        if pil_image.mode != 'RGB':
            pil_image = pil_image.convert('RGB')

        # Light denoise + sharper edges + contrast boost for crisper text.
        pil_image = ImageEnhance.Contrast(pil_image).enhance(1.5)
        pil_image = ImageEnhance.Sharpness(pil_image).enhance(2.0)
        pil_image = pil_image.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
        pil_image = ImageOps.autocontrast(pil_image, cutoff=1)
        return pil_image

    def _render_searchable_image_page(self, pil_image: Image.Image, output_path: str):
        """
        Render one page as a crisp image with invisible OCR layer.
        Best when original layout fidelity is more important than text-native output.
        """
        pil_image = self._enhance_scanned_image(pil_image)
        img_w, img_h = pil_image.size
        dpi = getattr(self, '_render_dpi', 300)
        px_to_pt = 72.0 / dpi

        ocr_data = pytesseract.image_to_data(
            pil_image,
            output_type=pytesseract.Output.DICT,
            config='--oem 1 --psm 3'
        )

        if self.options.get('remove_link_text') or self.options.get('redact_pii'):
            draw = ImageDraw.Draw(pil_image)
            n = len(ocr_data['text'])
            line_masks: dict = {}
            for j in range(n):
                word = ocr_data['text'][j]
                if not word.strip():
                    continue
                
                needs_mask = False
                mask_color = (255, 255, 255) # Default white for links
                
                if self.options.get('remove_link_text') and URL_RE.search(word):
                    needs_mask = True
                elif self.options.get('redact_pii'):
                    for pii_regex in PII_PATTERNS:
                        if pii_regex.search(word):
                            needs_mask = True
                            mask_color = (0, 0, 0) # Black for PII
                            break
                            
                if needs_mask:
                    key = (ocr_data['block_num'][j], ocr_data['par_num'][j], ocr_data['line_num'][j])
                    x0 = ocr_data['left'][j]
                    y0 = ocr_data['top'][j]
                    x1 = x0 + ocr_data['width'][j]
                    y1 = y0 + ocr_data['height'][j]
                    if key in line_masks:
                        ex0, ey0, ex1, ey1, old_col = line_masks[key]
                        # Prioritize black mask if mixed
                        c = mask_color if mask_color == (0,0,0) else old_col 
                        line_masks[key] = (min(ex0, x0), min(ey0, y0), max(ex1, x1), max(ey1, y1), c)
                    else:
                        line_masks[key] = (x0, y0, x1, y1, mask_color)

            for (x0, y0, x1, y1, color) in line_masks.values():
                pad = 4
                draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], fill=color)
            del draw

        page_w_pt = img_w * px_to_pt
        page_h_pt = img_h * px_to_pt
        c = canvas.Canvas(output_path, pagesize=(page_w_pt, page_h_pt))

        img_buf = io.BytesIO()
        pil_image.save(img_buf, format='PNG', optimize=False)
        img_buf.seek(0)
        c.drawImage(ImageReader(img_buf), 0, 0, width=page_w_pt, height=page_h_pt)

        c.setFillColorRGB(0, 0, 0, alpha=0)
        n = len(ocr_data['text'])
        for j in range(n):
            word = ocr_data['text'][j]
            try:
                conf = int(float(ocr_data['conf'][j]))
            except Exception:
                conf = -1
            if not word.strip() or conf < 30:
                continue
            
            skip = False
            if self.options.get('remove_link_text') and URL_RE.search(word):
                skip = True
            elif self.options.get('redact_pii'):
                for pii_regex in PII_PATTERNS:
                    if pii_regex.search(word):
                        skip = True
                        break
            if skip:
                continue

            x = ocr_data['left'][j] * px_to_pt
            y_top = ocr_data['top'][j] * px_to_pt
            w = ocr_data['width'][j] * px_to_pt
            h = ocr_data['height'][j] * px_to_pt
            if w <= 0 or h <= 0:
                continue

            y_rl = page_h_pt - y_top - h
            font_size = max(h * 0.85, 4)
            c.setFont('Helvetica', font_size)
            text_w = c.stringWidth(word, 'Helvetica', font_size)
            if text_w <= 0:
                continue
            c.saveState()
            c.translate(x, y_rl)
            c.scale(min(w / text_w, 2.0), 1.0)
            c.drawString(0, 0, word)
            c.restoreState()

        c.save()

    def _render_word_like_page(self, pil_image: Image.Image, output_path: str):
        """
        Build a text-first PDF page from OCR layout so it behaves more like a native PDF.
        """
        pil_image = self._enhance_scanned_image(pil_image)
        img_w, img_h = pil_image.size
        dpi = getattr(self, '_render_dpi', 300)
        px_to_pt = 72.0 / dpi
        page_w_pt = img_w * px_to_pt
        page_h_pt = img_h * px_to_pt

        ocr_data = pytesseract.image_to_data(
            pil_image,
            output_type=pytesseract.Output.DICT,
            config='--oem 1 --psm 6'
        )

        c = canvas.Canvas(output_path, pagesize=(page_w_pt, page_h_pt))
        c.setFillColorRGB(0, 0, 0)
        current_key = None
        cursor_x = 0.0
        cursor_y = 0.0
        space_pt = 0.0

        n = len(ocr_data['text'])
        for j in range(n):
            word = ocr_data['text'][j].strip()
            try:
                conf = int(float(ocr_data['conf'][j]))
            except Exception:
                conf = -1
            if not word or conf < 45:
                continue
                
            skip = False
            if self.options.get('remove_link_text') and URL_RE.search(word):
                skip = True
            elif self.options.get('redact_pii'):
                for pii_regex in PII_PATTERNS:
                    if pii_regex.search(word):
                        skip = True
                        break
            if skip:
                continue

            line_key = (ocr_data['block_num'][j], ocr_data['par_num'][j], ocr_data['line_num'][j])
            x = ocr_data['left'][j] * px_to_pt
            y_top = ocr_data['top'][j] * px_to_pt
            h = ocr_data['height'][j] * px_to_pt
            y = page_h_pt - y_top - h
            font_size = max(h * 0.9, 7)
            c.setFont('Helvetica', font_size)

            if line_key != current_key:
                c.drawString(x, y, word)
                current_key = line_key
                cursor_x = x + c.stringWidth(word, 'Helvetica', font_size)
                cursor_y = y
                space_pt = c.stringWidth(' ', 'Helvetica', font_size)
                continue

            # Maintain natural spacing while keeping line flow similar to OCR coordinates.
            target_x = max(x, cursor_x + space_pt)
            draw_word = f" {word}" if target_x <= (cursor_x + space_pt + 0.01) else word
            c.drawString(target_x if draw_word == word else cursor_x, cursor_y, draw_word)
            cursor_x = target_x + c.stringWidth(word, 'Helvetica', font_size)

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
        tmp_wm_dir = os.path.join(tempfile.gettempdir(), 'pdf_watermarks')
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

    def _save_doc_atomic(self, doc, pdf_path: str):
        """Write updates to a temp file and atomically replace the original PDF."""
        target_dir = os.path.dirname(pdf_path) or None
        fd, tmp_path = tempfile.mkstemp(prefix='pdf_edit_', suffix='.pdf', dir=target_dir)
        os.close(fd)
        doc.save(tmp_path, garbage=4, deflate=True, clean=True)
        doc.close()
        os.replace(tmp_path, pdf_path)

    def _add_invisible_watermark(self, pdf_path: str):
        """Injects a hidden string into the PDF as an invisible text layer"""
        text = self.options['inv_watermark']
        doc = fitz.open(pdf_path)
        for page in doc:
            # Drop perfectly transparent text slightly off-view
            page.insert_text(
                (-10, -10), 
                text, 
                fontsize=2,
                color=(1, 1, 1), 
                fill_opacity=0, 
                stroke_opacity=0
            )
        self._save_doc_atomic(doc, pdf_path)

    def _remove_pdf_metadata(self, pdf_path: str):
        """Strips out all hidden PDF metadata fields for privacy."""
        doc = fitz.open(pdf_path)
        doc.set_metadata({
            "creationDate": "",
            "modDate": "",
            "author": "",
            "creator": "",
            "producer": "",
            "title": "",
            "subject": "",
            "keywords": ""
        })
        self._save_doc_atomic(doc, pdf_path)

    def _extract_markdown(self, pdf_path: str, out_md_path: str):
        """Converts structural text blocks from the PDF into reasonable Markdown."""
        doc = fitz.open(pdf_path)
        md_lines = []
        
        for i, page in enumerate(doc):
            md_lines.append(f"\n<!-- Page {i+1} -->\n")
            blocks = page.get_text("dict")["blocks"]
            for b in blocks:
                if b.get('type') != 0: # not text
                    continue
                
                # Heuristic: largest font in block determines header level
                max_size = 0
                block_text = ""
                for line in b.get("lines", []):
                    for span in line.get("spans", []):
                        max_size = max(max_size, span.get("size", 0))
                        block_text += span.get("text", "") + " "
                    block_text += "\n"
                
                block_text = block_text.strip()
                if not block_text:
                    continue
                    
                # Simple heading heuristics
                if max_size > 20:
                    md_lines.append(f"# {block_text}\n\n")
                elif max_size > 14:
                    md_lines.append(f"## {block_text}\n\n")
                elif max_size > 11:
                    md_lines.append(f"### {block_text}\n\n")
                else:
                    md_lines.append(f"{block_text}\n\n")
        
        doc.close()
        
        with open(out_md_path, 'w', encoding='utf-8') as f:
            f.write("".join(md_lines))
