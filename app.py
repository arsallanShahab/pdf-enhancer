import os
import uuid
import logging
import shutil
import zipfile
from flask import Flask, request, jsonify, send_file, render_template
from werkzeug.utils import secure_filename
from pdf_processor import PDFProcessor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(BASE_DIR, 'uploads'))
OUTPUT_FOLDER = os.environ.get('OUTPUT_FOLDER', os.path.join(BASE_DIR, 'outputs'))
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

job_outputs = {}


def _extract_uploaded_files(req):
    files = []
    seen = set()
    for key in ('file', 'file[]', 'files'):
        for uploaded in req.files.getlist(key):
            if not uploaded or not uploaded.filename or not uploaded.filename.strip():
                continue
            marker = id(uploaded)
            if marker in seen:
                continue
            seen.add(marker)
            files.append(uploaded)
    return files


def _unique_name(name, used_names):
    base, ext = os.path.splitext(name)
    candidate = name
    counter = 2
    while candidate.lower() in used_names:
        candidate = f"{base}_{counter}{ext}"
        counter += 1
    used_names.add(candidate.lower())
    return candidate


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/enhance', methods=['POST'])
def enhance_pdf():
    files = _extract_uploaded_files(request)
    if not files or len(files) == 0:
        return jsonify({'error': 'No file provided'}), 400

    for file in files:
        if not file.filename.lower().endswith('.pdf'):
            return jsonify({'error': 'Only PDF files are supported'}), 400

    # Options from form
    options = {
        'remove_links': request.form.get('remove_links', 'true') == 'true',
        'remove_link_text': request.form.get('remove_link_text', 'false') == 'true',
        'ocr_enabled': request.form.get('ocr_enabled', 'true') == 'true',
        'watermark_text': request.form.get('watermark_text', '').strip(),
        'watermark_opacity': float(request.form.get('watermark_opacity', '0.15')),
        'watermark_color': request.form.get('watermark_color', '#888888'),
        'output_quality': request.form.get('output_quality', 'high'),
        'reconstruction_mode': request.form.get('reconstruction_mode', 'word_like'),
        'remove_metadata': request.form.get('remove_metadata', 'false') == 'true',
        'redact_pii': request.form.get('redact_pii', 'false') == 'true',
        'inv_watermark': request.form.get('inv_watermark', '').strip(),
        'export_markdown': request.form.get('export_markdown', 'false') == 'true',
        'remove_bottom_content': request.form.get('remove_bottom_content', 'false') == 'true',
        'bottom_crop_pct': float(request.form.get('bottom_crop_pct', '20')),
        'ocr_lang_hindi': request.form.get('ocr_lang_hindi', 'false') == 'true',
    }

    job_id = str(uuid.uuid4())[:8]
    is_bulk = len(files) > 1

    if is_bulk:
        download_name = f"bulk_enhanced_{job_id}.zip"
        output_path = os.path.join(OUTPUT_FOLDER, download_name)
    else:
        file = files[0]
        safe_name = secure_filename(file.filename) or 'document.pdf'
        base_name, _ = os.path.splitext(safe_name)
        ext = '.zip' if options['export_markdown'] else '.pdf'
        download_name = f"{base_name}_enhanced{ext}"
        # Keep internal file path unique while preserving a stable download name.
        output_path = os.path.join(OUTPUT_FOLDER, f"{base_name}_enhanced_{job_id}{ext}")

    job_outputs[job_id] = {'path': output_path, 'download_name': download_name}

    temp_paths = []
    try:
        combined_stats = {'pages': 0, 'links_removed': 0, 'ocr_applied': False, 'files_processed': 0, 'watermark_added': False}
        
        if is_bulk:
            used_archive_names = set()
            with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as bulk_zip:
                for idx, file in enumerate(files):
                    safe_name = secure_filename(file.filename) or f'document_{idx}.pdf'
                    input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_{idx}_input.pdf")
                    temp_paths.append(input_path)
                    file.save(input_path)
                    
                    # For bulk items that generate zip locally (export_markdown), we extract its contents
                    sub_out_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_{idx}_output{'.zip' if options['export_markdown'] else '.pdf'}")
                    temp_paths.append(sub_out_path)
                    
                    processor = PDFProcessor(input_path, sub_out_path, options)
                    res = processor.process()
                    
                    combined_stats['pages'] += res.get('pages', 0)
                    combined_stats['links_removed'] += res.get('links_removed', 0)
                    combined_stats['ocr_applied'] = combined_stats['ocr_applied'] or res.get('ocr_applied', False)
                    combined_stats['watermark_added'] = combined_stats['watermark_added'] or res.get('watermark_added', False)
                    combined_stats['files_processed'] += 1
                    
                    # Add to bulk zip
                    if options['export_markdown']:
                        with zipfile.ZipFile(sub_out_path, 'r') as sub_zip:
                            base_dir_name = _unique_name(os.path.splitext(safe_name)[0], used_archive_names)
                            for zip_info in sub_zip.infolist():
                                if zip_info.is_dir():
                                    continue
                                arcname = f"{base_dir_name}/{zip_info.filename}"
                                with sub_zip.open(zip_info, 'r') as src, bulk_zip.open(arcname, 'w') as dst:
                                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                    else:
                        enhanced_pdf_name = _unique_name(f"{os.path.splitext(safe_name)[0]}_enhanced.pdf", used_archive_names)
                        bulk_zip.write(sub_out_path, enhanced_pdf_name)
                    
            result = combined_stats
        else:
            file = files[0]
            input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_input.pdf")
            temp_paths.append(input_path)
            file.save(input_path)
            logger.info(f"Job {job_id}: Processing {file.filename}")
            
            processor = PDFProcessor(input_path, output_path, options)
            result = processor.process()
            result['files_processed'] = 1
            
        logger.info(f"Job {job_id}: Done — {result}")
        return jsonify({
            'success': True,
            'job_id': job_id,
            'stats': result
        })
    except Exception as e:
        job_outputs.pop(job_id, None)
        logger.error(f"Job {job_id}: Failed — {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        for path in temp_paths:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.warning(f"Job {job_id}: Failed to remove temp file {path}")


@app.route('/download/<job_id>')
def download(job_id):
    # Sanitize job_id
    job_id = ''.join(c for c in job_id if c.isalnum() or c == '-')[:8]
    output_info = job_outputs.get(job_id)
    if not output_info:
        return jsonify({'error': 'File not found'}), 404
    path = output_info.get('path')
    if not path or not os.path.exists(path):
        return jsonify({'error': 'File not found'}), 404
    download_name = output_info.get('download_name', f'{job_id}_enhanced.pdf')
    return send_file(path, as_attachment=True, download_name=download_name)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=7171, debug=False)
