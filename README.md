# PDF Enhancer 🔮

A local Docker tool to clean, enhance, and watermark PDFs.

## What it does

| Feature               | Description                                                                                       |
| --------------------- | ------------------------------------------------------------------------------------------------- |
| **OCR**               | Detects scanned PDFs and applies Tesseract OCR — making text selectable, copyable, and searchable |
| **Word-like rebuild** | Reconstructs scanned pages into text-first PDFs for a cleaner, native-PDF feel                    |
| **Remove links**      | Strips all hyperlink annotations (the clickable kind)                                             |
| **Remove URL text**   | Optionally whites-out visible URL strings (like `https://www.makaut.com`)                         |
| **Watermark**         | Adds diagonal text watermark with custom color and opacity                                        |
| **Clean rebuild**     | Rebuilds the PDF with garbage collection and compression                                          |

## Requirements

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or Docker + Docker Compose)

That's it. Everything else (Python, Tesseract, Poppler, fonts) runs inside the container.

## Quick Start

```bash
# 1. Clone / copy this folder somewhere on your machine

# 2. Build and run
docker compose up --build

# 3. Open your browser
open http://localhost:5000
```

First build takes ~3-5 minutes (downloads Tesseract and all Python packages).
Subsequent starts are instant.

## Usage

1. Drop one or multiple PDFs onto the web UI
2. Toggle the options you want
3. Optionally type a watermark text
4. Hit **Enhance PDF**
5. Download the result

Enhanced files are also saved to `./outputs/` on your machine and downloaded as:
- Single file: `<original_file_name>_enhanced.pdf`
- Multiple files: `bulk_enhanced_<job_id>.zip`

## Stop / restart

```bash
# Stop
docker compose down

# Start again (fast, no rebuild)
docker compose up

# Rebuild after code changes
docker compose up --build
```

## Folder structure

```
pdf-enhancer/
├── app.py              ← Flask web server
├── pdf_processor.py    ← PDF enhancement engine
├── templates/
│   └── index.html      ← Web UI
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
└── outputs/            ← Enhanced PDFs saved here
```

## Customization

**Add more OCR languages** — edit the Dockerfile:

```dockerfile
RUN apt-get install -y tesseract-ocr-hin tesseract-ocr-ben  # Hindi, Bengali
```

**Change port** — edit `docker-compose.yml`:

```yaml
ports:
  - "8080:5000" # access at localhost:8080
```
