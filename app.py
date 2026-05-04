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

UPLOAD_FOLDER = '/app/uploads'
OUTPUT_FOLDER = '/app/outputs'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)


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
    }

    job_id = str(uuid.uuid4())[:8]
    input_path = os.path.join(UPLOAD_FOLDER, f"{job_id}_input.pdf")
    output_path = os.path.join(OUTPUT_FOLDER, f"{job_id}_enhanced.pdf")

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
    path = os.path.join(OUTPUT_FOLDER, f"{job_id}_enhanced.pdf")
    if not os.path.exists(path):
        return jsonify({'error': 'File not found'}), 404
    return send_file(path, as_attachment=True, download_name='enhanced.pdf')


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=False)
