"""
PDF Enhancement Engine
- OCR for scanned PDFs (searchable overlay or word-like text rebuild)
- Remove hyperlinks and optional link text (including image-baked URLs)
- Add custom watermark with proper opacity
- Clean and rebuild PDF with proper metadata
- Remove bottom promotional/footer content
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

URL_RE = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)

PII_PATTERNS = [
    re.compile(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+'),
    re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),
    re.compile(r'\b(?:\d[ -]*?){13,16}\b'),
    re.compile(r'\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}')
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

        needs_edit = (
            self.options.get('remove_links', True)
            or self.options.get('remove_link_text')
            or self.options.get('redact_pii')
            or self.options.get('remove_bottom_content')
        )

        if is_scanned and self.options.get('ocr_enabled'):
            logger.info("Applying OCR pipeline...")
            self._ocr_pipeline(doc, stats, working_pdf_path)
            stats['ocr_applied'] = True
        else:
            if needs_edit:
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

    def _bottom_cutoff_pt(self, page_h_pt: float, is_last_page: bool = False) -> float:
        """Returns the Y coordinate (in pt) above which content is kept.
        Bottom removal only applies to the last page."""
        if not is_last_page:
            return page_h_pt
        pct = float(self.options.get('bottom_crop_pct', 0)) / 100.0
        return page_h_pt * (1.0 - pct) if pct > 0 else page_h_pt

    def _bottom_cutoff_px(self, img_h: int, is_last_page: bool = False) -> int:
        if not is_last_page:
            return img_h
        pct = float(self.options.get('bottom_crop_pct', 0)) / 100.0
        return int(img_h * (1.0 - pct)) if pct > 0 else img_h

    def _remove_links_and_pii(self, doc) -> int:
        removed = 0
        total_pages = len(doc)
        for page_idx, page in enumerate(doc):
            is_last = (page_idx == total_pages - 1)
            page_h = page.rect.height
            page_w = page.rect.width
            cutoff = self._bottom_cutoff_pt(page_h, is_last)

            if self.options.get('remove_links', True):
                for link in page.get_links():
                    page.delete_link(link)
                    removed += 1

                annots_iter = page.annots()
                if annots_iter:
                    to_delete = [a for a in annots_iter if a.type[0] == fitz.PDF_ANNOT_LINK]
                    for annot in to_delete:
                        page.delete_annot(annot)

            # White-out bottom strip for digital PDFs
            if self.options.get('remove_bottom_content') and cutoff < page_h:
                bottom_rect = fitz.Rect(0, cutoff, page_w, page_h)
                page.draw_rect(bottom_rect, color=(1, 1, 1), fill=(1, 1, 1))

            if self.options.get('remove_link_text') or self.options.get('redact_pii'):
                for block in page.get_text("dict")["blocks"]:
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            text = span.get("text", "")
                            bbox = fitz.Rect(span["bbox"])

                            if self.options.get('remove_link_text') and URL_RE.search(text):
                                page.draw_rect(bbox, color=(1, 1, 1), fill=(1, 1, 1))
                                continue

                            if self.options.get('redact_pii'):
                                for pii_regex in PII_PATTERNS:
                                    if pii_regex.search(text):
                                        page.draw_rect(bbox, color=(0, 0, 0), fill=(0, 0, 0))
                                        break
        return removed

    def _enhance_for_ocr(self, pil_image: Image.Image) -> Image.Image:
        """Aggressive preprocessing optimised for Tesseract accuracy."""
        gray = pil_image.convert('L')
        # Denoise
        gray = gray.filter(ImageFilter.MedianFilter(size=3))
        # Auto-level to handle uneven lighting / yellowed paper
        gray = ImageOps.autocontrast(gray, cutoff=2)
        # Unsharp to sharpen text edges
        gray = gray.filter(ImageFilter.UnsharpMask(radius=1, percent=200, threshold=2))
        # Hard binarize: clean black-on-white that Tesseract loves
        gray = gray.point(lambda px: 255 if px > 155 else 0, 'L')
        return gray

    def _enhance_scanned_image(self, pil_image: Image.Image) -> Image.Image:
        """Visual enhancement for the embedded image in searchable-image mode."""
        if pil_image.mode != 'RGB':
            pil_image = pil_image.convert('RGB')
        pil_image = ImageEnhance.Contrast(pil_image).enhance(1.4)
        pil_image = ImageEnhance.Sharpness(pil_image).enhance(2.2)
        pil_image = pil_image.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
        pil_image = ImageOps.autocontrast(pil_image, cutoff=1)
        return pil_image

    def _build_ocr_lang(self) -> str:
        base = 'eng'
        if self.options.get('ocr_lang_hindi'):
            base = 'eng+hin'
        return base

    def _ocr_pipeline(self, doc, stats: dict, output_path: str):
        if self.options.get('remove_links', True) or self.options.get('remove_link_text') or self.options.get('redact_pii'):
            stats['links_removed'] = self._remove_links_and_pii(doc)

        quality = self.options.get('output_quality', 'high')
        dpi_map = {'high': 300, 'ultra': 400, 'normal': 200}
        dpi = dpi_map.get(quality, 300)
        self._render_dpi = dpi
        reconstruction_mode = self.options.get('reconstruction_mode', 'auto')

        logger.info(f"Converting pages to images at {dpi} DPI...")
        images = convert_from_path(self.input_path, dpi=dpi, fmt='png', thread_count=2)

        tmp_dir = os.path.join(tempfile.gettempdir(), 'pdf_ocr_pages')
        os.makedirs(tmp_dir, exist_ok=True)

        total = len(images)
        page_pdfs = []
        for i, img in enumerate(images):
            logger.info(f"  OCR page {i+1}/{total}")
            is_last = (i == total - 1)
            page_pdf_path = os.path.join(tmp_dir, f"page_{i:04d}.pdf")
            if reconstruction_mode == 'searchable_image':
                self._render_searchable_image_page(img, page_pdf_path, is_last_page=is_last)
            else:
                self._render_word_like_page(img, page_pdf_path, is_last_page=is_last)
            page_pdfs.append(page_pdf_path)

        self._merge_pdfs(page_pdfs, output_path)

        for p in page_pdfs:
            try:
                os.remove(p)
            except Exception:
                pass

    def _render_word_like_page(self, pil_image: Image.Image, output_path: str, is_last_page: bool = False):
        """
        Build a text-native PDF page from OCR layout so it looks like a proper
        Word/document file: white background, Times-Roman font, paragraph grouping,
        proper heading detection, and bottom-content removal (last page only).
        """
        img_w, img_h = pil_image.size
        dpi = getattr(self, '_render_dpi', 300)
        px_to_pt = 72.0 / dpi
        page_w_pt = img_w * px_to_pt
        page_h_pt = img_h * px_to_pt
        cutoff_px = self._bottom_cutoff_px(img_h, is_last_page)

        ocr_img = self._enhance_for_ocr(pil_image)
        lang = self._build_ocr_lang()

        try:
            ocr_data = pytesseract.image_to_data(
                ocr_img,
                output_type=pytesseract.Output.DICT,
                lang=lang,
                config='--oem 3 --psm 6'
            )
        except Exception as e:
            logger.warning(f"OCR failed with lang={lang}, falling back to eng: {e}")
            ocr_data = pytesseract.image_to_data(
                ocr_img,
                output_type=pytesseract.Output.DICT,
                lang='eng',
                config='--oem 3 --psm 6'
            )

        # ── Group words by line ──────────────────────────────────────────────
        lines: dict = {}
        n = len(ocr_data['text'])
        for j in range(n):
            word = ocr_data['text'][j].strip()
            try:
                conf = int(float(ocr_data['conf'][j]))
            except Exception:
                conf = -1
            if not word or conf < 40:
                continue
            if self.options.get('remove_bottom_content') and ocr_data['top'][j] >= cutoff_px:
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

            key = (ocr_data['block_num'][j], ocr_data['par_num'][j], ocr_data['line_num'][j])
            lines.setdefault(key, []).append({
                'word': word,
                'left': ocr_data['left'][j],
                'top': ocr_data['top'][j],
                'width': ocr_data['width'][j],
                'height': ocr_data['height'][j],
                'block': ocr_data['block_num'][j],
            })

        # ── Render ───────────────────────────────────────────────────────────
        c = canvas.Canvas(output_path, pagesize=(page_w_pt, page_h_pt))

        # Explicit white background (makes it look like a clean document)
        c.setFillColorRGB(1, 1, 1)
        c.rect(0, 0, page_w_pt, page_h_pt, fill=1, stroke=0)
        c.setFillColorRGB(0, 0, 0)

        prev_block = None
        for key in sorted(lines.keys()):
            words = lines[key]
            if not words:
                continue

            line_top_px = min(w['top'] for w in words)
            line_h_px = max(w['height'] for w in words)
            line_top_pt = line_top_px * px_to_pt
            line_h_pt = line_h_px * px_to_pt

            # Font size derived from OCR-detected glyph height
            raw_size = line_h_pt * 0.88
            font_size = max(min(raw_size, 72), 7)

            # Use document-quality fonts (Times for body, Bold for headings)
            if font_size >= 15:
                font_name = 'Times-Bold'
            else:
                font_name = 'Times-Roman'

            c.setFont(font_name, font_size)

            y_rl = page_h_pt - line_top_pt - line_h_pt

            # Extra gap between paragraphs (different block_num)
            cur_block = words[0]['block']
            if prev_block is not None and cur_block != prev_block:
                y_rl -= font_size * 0.5
            prev_block = cur_block

            space_w = c.stringWidth(' ', font_name, font_size)
            cursor_x = None

            for w_data in sorted(words, key=lambda w: w['left']):
                x_pt = w_data['left'] * px_to_pt
                word = w_data['word']

                if cursor_x is None:
                    c.drawString(x_pt, y_rl, word)
                    cursor_x = x_pt + c.stringWidth(word, font_name, font_size)
                else:
                    draw_x = max(x_pt, cursor_x + space_w)
                    c.drawString(draw_x, y_rl, word)
                    cursor_x = draw_x + c.stringWidth(word, font_name, font_size)

        c.save()

    def _render_searchable_image_page(self, pil_image: Image.Image, output_path: str, is_last_page: bool = False):
        """
        Render one page as a crisp enhanced image with an invisible OCR text layer.
        Preserves original layout while making text searchable and copyable.
        Bottom-content removal applies only to the last page.
        """
        img_w, img_h = pil_image.size
        dpi = getattr(self, '_render_dpi', 300)
        px_to_pt = 72.0 / dpi
        cutoff_px = self._bottom_cutoff_px(img_h, is_last_page)

        render_img = self._enhance_scanned_image(pil_image.copy())

        # White-out bottom strip on the visual image
        if self.options.get('remove_bottom_content') and cutoff_px < img_h:
            draw = ImageDraw.Draw(render_img)
            draw.rectangle([0, cutoff_px, img_w, img_h], fill=(255, 255, 255))
            del draw

        ocr_img = self._enhance_for_ocr(pil_image)
        lang = self._build_ocr_lang()

        try:
            ocr_data = pytesseract.image_to_data(
                ocr_img,
                output_type=pytesseract.Output.DICT,
                lang=lang,
                config='--oem 3 --psm 3'
            )
        except Exception as e:
            logger.warning(f"OCR failed with lang={lang}, falling back to eng: {e}")
            ocr_data = pytesseract.image_to_data(
                ocr_img,
                output_type=pytesseract.Output.DICT,
                lang='eng',
                config='--oem 3 --psm 3'
            )

        if self.options.get('remove_link_text') or self.options.get('redact_pii'):
            draw = ImageDraw.Draw(render_img)
            n = len(ocr_data['text'])
            line_masks: dict = {}
            for j in range(n):
                word = ocr_data['text'][j]
                if not word.strip():
                    continue
                if self.options.get('remove_bottom_content') and ocr_data['top'][j] >= cutoff_px:
                    continue

                needs_mask = False
                mask_color = (255, 255, 255)

                if self.options.get('remove_link_text') and URL_RE.search(word):
                    needs_mask = True
                elif self.options.get('redact_pii'):
                    for pii_regex in PII_PATTERNS:
                        if pii_regex.search(word):
                            needs_mask = True
                            mask_color = (0, 0, 0)
                            break

                if needs_mask:
                    key = (ocr_data['block_num'][j], ocr_data['par_num'][j], ocr_data['line_num'][j])
                    x0, y0 = ocr_data['left'][j], ocr_data['top'][j]
                    x1, y1 = x0 + ocr_data['width'][j], y0 + ocr_data['height'][j]
                    if key in line_masks:
                        ex0, ey0, ex1, ey1, old_col = line_masks[key]
                        merged_col = mask_color if mask_color == (0, 0, 0) else old_col
                        line_masks[key] = (min(ex0, x0), min(ey0, y0), max(ex1, x1), max(ey1, y1), merged_col)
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
        render_img.save(img_buf, format='PNG', optimize=False)
        img_buf.seek(0)
        c.drawImage(ImageReader(img_buf), 0, 0, width=page_w_pt, height=page_h_pt)

        # Invisible text layer for search/copy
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
            if self.options.get('remove_bottom_content') and ocr_data['top'][j] >= cutoff_px:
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

    def _merge_pdfs(self, page_paths: list, output_path: str):
        writer = fitz.open()
        for path in page_paths:
            try:
                page_doc = fitz.open(path)
                writer.insert_pdf(page_doc)
                page_doc.close()
            except Exception as e:
                logger.warning(f"Skipping corrupt page {path}: {e}")
        writer.save(output_path, garbage=4, deflate=True)
        writer.close()

    def _add_watermark_overlay(self, pdf_path: str):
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
        c = canvas.Canvas(path, pagesize=(pw, ph))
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
        target_dir = os.path.dirname(pdf_path) or None
        fd, tmp_path = tempfile.mkstemp(prefix='pdf_edit_', suffix='.pdf', dir=target_dir)
        os.close(fd)
        doc.save(tmp_path, garbage=4, deflate=True, clean=True)
        doc.close()
        os.replace(tmp_path, pdf_path)

    def _add_invisible_watermark(self, pdf_path: str):
        text = self.options['inv_watermark']
        doc = fitz.open(pdf_path)
        for page in doc:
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
        doc = fitz.open(pdf_path)
        doc.set_metadata({
            "creationDate": "", "modDate": "", "author": "",
            "creator": "", "producer": "", "title": "",
            "subject": "", "keywords": ""
        })
        self._save_doc_atomic(doc, pdf_path)

    def _extract_markdown(self, pdf_path: str, out_md_path: str):
        doc = fitz.open(pdf_path)
        md_lines = []

        for i, page in enumerate(doc):
            md_lines.append(f"\n<!-- Page {i+1} -->\n")
            blocks = page.get_text("dict")["blocks"]
            for b in blocks:
                if b.get('type') != 0:
                    continue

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
