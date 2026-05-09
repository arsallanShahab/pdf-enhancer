import os
import uuid
import logging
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


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/enhance', methods=['POST'])
def enhance_pdf():
    files = request.files.getlist('file')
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
    }

    job_id = str(uuid.uuid4())[:8]
    is_bulk = len(files) > 1

    if is_bulk:
        enhanced_name = f"bulk_enhanced_{job_id}.zip"
        output_path = os.path.join(OUTPUT_FOLDER, enhanced_name)
    else:
        file = files[0]
        safe_name = secure_filename(file.filename) or 'document.pdf'
        base_name, _ = os.path.splitext(safe_name)
        if options['export_markdown']:
            enhanced_name = f"{base_name}_enhanced.zip"
        else:
            enhanced_name = f"{base_name}_enhanced.pdf"
            
        output_path = os.path.join(OUTPUT_FOLDER, enhanced_name)
        if os.path.exists(output_path):
            output_path = os.path.join(OUTPUT_FOLDER, f"{base_name}_enhanced_{job_id}{'.zip' if options['export_markdown'] else '.pdf'}")
            enhanced_name = os.path.basename(output_path)
            
    job_outputs[job_id] = {'path': output_path, 'download_name': enhanced_name}

    try:
        combined_stats = {'pages': 0, 'links_removed': 0, 'ocr_applied': False, 'files_processed': 0}
        
        if is_bulk:
            with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as bulk_zip:
                for idx, file in enumerate(files):
                    safe_name = secure_filename(file.filename) or f'document_{idx}.pdf'
                    input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_{idx}_input.pdf")
                    file.save(input_path)
                    
                    # For bulk items that generate zip locally (export_markdown), we extract its contents
                    sub_out_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_{idx}_output{'.zip' if options['export_markdown'] else '.pdf'}")
                    
                    processor = PDFProcessor(input_path, sub_out_path, options)
                    res = processor.process()
                    
                    combined_stats['pages'] += res.get('pages', 0)
                    combined_stats['links_removed'] += res.get('links_removed', 0)
                    combined_stats['ocr_applied'] = combined_stats['ocr_applied'] or res.get('ocr_applied', False)
                    combined_stats['files_processed'] += 1
                    
                    # Add to bulk zip
                    if options['export_markdown']:
                        with zipfile.ZipFile(sub_out_path, 'r') as sub_zip:
                            for zip_info in sub_zip.infolist():
                                # prepend the filename to avoid collisions
                                base_dir_name = os.path.splitext(safe_name)[0]
                                bulk_zip.writestr(f"{base_dir_name}/{zip_info.filename}", sub_zip.read(zip_info.filename))
                    else:
                        bulk_zip.write(sub_out_path, safe_name.replace('.pdf', '_enhanced.pdf'))
                        
                    os.remove(input_path)
                    os.remove(sub_out_path)
                    
            result = combined_stats
        else:
            file = files[0]
            input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_input.pdf")
            file.save(input_path)
            logger.info(f"Job {job_id}: Processing {file.filename}")
            
            processor = PDFProcessor(input_path, output_path, options)
            result = processor.process()
            result['files_processed'] = 1
            os.remove(input_path)
            
        logger.info(f"Job {job_id}: Done — {result}")
        return jsonify({
            'success': True,
            'job_id': job_id,
            'stats': result
        })
    except Exception as e:
        logger.error(f"Job {job_id}: Failed — {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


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
    app.run(host='0.0.0.0', port=5000, debug=False)
