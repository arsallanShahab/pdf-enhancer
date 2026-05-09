import os
import uuid
import logging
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
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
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
    }

    job_id = str(uuid.uuid4())[:8]
    safe_name = secure_filename(file.filename) or 'document.pdf'
    base_name, _ = os.path.splitext(safe_name)
    enhanced_name = f"{base_name}_enhanced.pdf"
    input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_input.pdf")
    output_path = os.path.join(OUTPUT_FOLDER, enhanced_name)
    if os.path.exists(output_path):
        output_path = os.path.join(OUTPUT_FOLDER, f"{base_name}_enhanced_{job_id}.pdf")
        enhanced_name = f"{base_name}_enhanced_{job_id}.pdf"
    job_outputs[job_id] = {'path': output_path, 'download_name': enhanced_name}

    file.save(input_path)
    logger.info(f"Job {job_id}: Processing {file.filename}")

    try:
        processor = PDFProcessor(input_path, output_path, options)
        result = processor.process()
        logger.info(f"Job {job_id}: Done — {result}")
        return jsonify({
            'success': True,
            'job_id': job_id,
            'stats': result
        })
    except Exception as e:
        logger.error(f"Job {job_id}: Failed — {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        if os.path.exists(input_path):
            os.remove(input_path)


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
