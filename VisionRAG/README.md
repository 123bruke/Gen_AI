

https://github.com/user-attachments/assets/8535e908-c836-4800-bf03-08896b49b57e     


<img width="1917" height="912" alt="Screenshot 2026-10-19 204857" src="https://github.com/user-attachments/assets/f1a2b69f-8f89-4cf6-a987-aa178c82b97e" />
# VisionRAG - Multimodal Retrieval-Augmented Generation

[![CI Lint](https://github.com/visionrag/visionrag/actions/workflows/lint.yml/badge.svg)](.github/workflows/lint.yml)
[![CI Tests](https://github.com/visionrag/visionrag/actions/workflows/tests.yml/badge.svg)](.github/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%20%7C%203.11-blue.svg)](https://www.python.org/)
[![Node 18+](https://img.shields.io/badge/node-18%2B%20%7C%2020%2B-green.svg)](https://nodejs.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**VisionRAG** is an advanced, production-grade Multimodal Retrieval-Augmented Generation (RAG) platform designed to ingest, ground, and synthesize answers across complex visual assets: technical diagrams, multi-column scientific PDFs, high-resolution imagery, and temporal video streams.

---

## Key Highlights & Features

### 1. Futuristic Intro Splash Animation
- **"O" Letter with Intelligent Eye:** Startup animation featuring a sleek outer "O" letter ring with an inner iris and pupil.
- **Blink In & Blink Out Dynamics:** Smooth saccade movement, scanner line, pupil dilation, and natural eyelid blink transitions into the web app.
- **Replay Capability:** Replay the intro anytime via the brand logo or General Settings.

### 2. ChatGPT-Style Clean White Aesthetic
- **Minimalist Design System:** Pure white surface (`#FFFFFF`), light neutral sidebar (`#F9FAFB`), subtle borders (`#ECECF1`), and refined typography using Google Inter.
- **Centered Chat Stream:** Message bubbles with user attachments, markdown formatting, syntax-highlighted code blocks with copy buttons, and typewriter streaming effect.

### 3. Folder Hierarchy & Chat Organization
- **User-Created Folders:** Create, rename, and delete custom project folders (e.g., *Research & Documents*, *Financial & Reports*, *Video Intelligence*), mirroring modern ChatGPT workspaces.
- **Chat Management:** Organize conversations into folders, search chat history, pin critical chats, rename, and delete sessions.
- **Date Grouping:** Automated classification into *Today*, *Yesterday*, *Previous 7 Days*, and *Older*.

### 4. Multimodal Uploads & Visual Grounding
- **Multimodal Support:** Native drag-and-drop ingestion for PDFs, images (PNG, JPG, TIFF), videos (MP4, WebM), audio recordings, and text files.
- **Upload Tray:** Real-time upload progress bars, file type detection chips, and preview badges.    v
- **Grounding Inspector:** Interactive citation pills (e.g., `[power_schematic_v2.pdf (p. 3) - 96% Match]`) that open an inspector displaying the exact text chunk, confidence score, and visual bounding box coordinate mapping.

### 5. Interactive Voice Mode & Live Camera
- **Hands-Free Voice Chat:** Fullscreen overlay with a pulsing, fluid 3D glowing voice orb that listens, transcribes in real-time, and speaks back assistant responses using natural speech synthesis.
- **Live Camera / Video Stream Mode:** Live camera feed integration (`getUserMedia`) with simulated ColPali target bounding box overlays and one-click frame capture for direct RAG visual inquiry.

### Audio transcription configuration

Production audio transcription is supplied by the providers configured in `TRANSCRIPTION_PROVIDERS`
(default: `gemini,whisper`). Gemini transcription requires `GEMINI_API_KEY` or a per-request key.
Local Whisper requires `ENABLE_HEAVY_TRANSFORMERS=true` and downloads or uses the model configured
by `WHISPER_MODEL` (default: `openai/whisper-tiny`). Transcription does not use demonstration text:
only recognized model output is accepted.

Supported uploads include WAV, MP3, WebM, OGG, MP4/M4A, and FLAC. Configure
`AUDIO_MAX_BYTES` (default 25 MB), `AUDIO_MAX_DURATION_SECONDS` (default 300 seconds), and
`TRANSCRIPTION_TIMEOUT_SECONDS` (default 30 seconds). Failure codes include
`AUDIO_VALIDATION_ERROR`, `UNSUPPORTED_AUDIO_FORMAT`, `EMPTY_AUDIO`,
`TRANSCRIPTION_MODEL_UNAVAILABLE`, `TRANSCRIPTION_TIMEOUT`, and
`TRANSCRIPTION_PROCESSING_ERROR`.

### Remote resource change detection

`backend/app/storage/change_detector.py` uses conditional GETs with stored ETag and
Last-Modified validators when available. Otherwise it hashes downloaded response bytes
with SHA-256. Downloads are streamed and limited to 25 MiB by default; connect/read
timeouts are 5 seconds, with two retries and exponential backoff. Only public HTTP(S)
destinations are allowed, and every redirect destination is validated before it is
requested. Results expose `UNCHANGED`, `CHANGED`, `UNAVAILABLE`, `FAILED`, or `UNKNOWN`
along with verification metadata. Failed checks do not update the last successful
verification time or overwrite a previous content hash. The online link-ingestion flow
skips `UNCHANGED` resources, indexes only actual `CHANGED` response bytes, and reports
unavailable/unknown resources as retryable failures.

### Hybrid retrieval and BM25 benchmark

Hybrid retrieval independently searches Chroma's dense vectors and an incrementally
maintained BM25 term index, then combines their rankings with reciprocal-rank fusion
before reranking. The sparse index is initialized from the current collection on its
first retrieval and receives updates and deletions made through the same
`ChromaVectorStore` instance. Equality metadata filters are applied to both retrievers.
The cache key includes the query, filters, BM25 generation, and fusion candidate
settings; degraded retrieval results are not cached. Results identify the retrieval
sources and whether reranking used the cross-encoder or lexical fallback.

The BM25 index is held in process memory and rebuilt from Chroma at process startup.
Deployments that write to Chroma outside a backend process, or run multiple backend
workers that do not share writes, need a shared invalidation/rebuild mechanism before
they can guarantee immediate cross-worker sparse-index consistency.

Run the manually labeled six-subject microbenchmark from the project root with
`python evaluation/benchmark_retrieval.py`. It compares sparse, dense, fused hybrid,
and reranked retrieval using P@3, Recall@3, MRR, NDCG@3, and per-query latency. The
benchmark uses the configured local text-embedding model and reports embedding and
index initialization separately; its small curated judgments are diagnostic, not
evidence of production-wide retrieval quality.

### 6. Comprehensive Settings Panel
- **General:** Theme options, typewriter speed tuning, replay intro splash.
- **RAG & Retrieval:** Top-K retrieved chunks (1–10), similarity threshold (0.50–0.95), and neural reranker toggles.
- **Vision & Multimodal:** Selection between ColPali v1.2 multi-vector, CLIP ViT-L/14, and SigLIP SO400M, OCR engines (EasyOCR, Tesseract, PaddleOCR), and video frame extraction rates.
- **Voice & Audio:** Speech rate, pitch, and automated speech readout toggles.
- **Backend API:** FastAPI URL configuration with intelligent fallback simulation.
- **Data:** Export conversations to JSON or reset local storage.

---

## System Architecture

```mermaid
graph TD
    A[User Query / File Upload] --> B[VisionRAG Frontend]
    B -->|Blinking Eye Intro| C[ChatGPT-Style White Workspace]
    
    subgraph Frontend Subsystems
        C --> D[Folders & History Manager]
        C --> E[Chat Stream with Typewriter]
        C --> F[Hands-free Voice Mode]
        C --> G[Live Camera Stream]
        C --> H[Grounding Inspector]
        C --> I[Settings Panel]
    end

    subgraph Multimodal Engine
        B -->|REST / WebSocket| J[FastAPI Backend]
        J --> K[Document Parser: PyMuPDF / OCR]
        J --> L[Video Parser: OpenCV / Decord]
        J --> M[Embedding Model: ColPali / CLIP / SigLIP]
        M --> N[Vector Index: Qdrant / Chroma / FAISS]
        N --> O[Neural Reranker: BGE]
        O --> P[Multimodal LLM Synthesis]
    end

    P -->|Citations & Chunks| E
```

---

## Directory Structure

```
VisionRAG/
├── .github/
│   └── workflows/
│       ├── lint.yml             # Python & Frontend linting workflow
│       └── tests.yml            # Automated matrix tests & build check
├── backend/
│   └── requirements.txt         # Core backend ML & RAG dependencies
├── frontend/
│   ├── public/
│   ├── src/
│   │   ├── components/
│   │   │   ├── ChatArea.js      # Main chat area & input pill
│   │   │   ├── IntroSplash.js   # O letter & blinking eye animation
│   │   │   ├── Sidebar.js       # Folders & date-grouped history
│   │   │   ├── SettingsModal.js # Tabbed settings configuration
│   │   │   ├── SourceModal.js   # Grounding & bounding box inspector
│   │   │   ├── VideoModal.js    # Live webcam & video analysis
│   │   │   └── VoiceModal.js    # Hands-free fluid voice orb mode
│   │   ├── services/
│   │   │   └── api.js           # FastAPI client & neural simulation engine
│   │   ├── store/
│   │   │   └── state.js         # Reactive state & localStorage sync
│   │   ├── styles/
│   │   │   └── main.css         # Modern white ChatGPT design system
│   │   └── main.js              # Application entrypoint
│   ├── index.html               # Main HTML shell
│   ├── package.json             # Vite scripts & frontend dependencies
│   └── vite.config.js           # Dev server & API proxy
├── requirements-dev.txt         # Developer linting, formatting & test tools
└── README.md                    # Project documentation
```

---

## Getting Started

### 1. Frontend Setup & Launch

The frontend is built with vanilla modern JavaScript and bundled with Vite for fast HMR.

```bash
cd frontend
npm install
npm run dev
```

The application will launch at `http://localhost:3000/`.

To build the production bundle:
```bash
npm run build
npm run preview
```

### 2. Backend Environment Setup

Install backend Python dependencies:
```bash
cd backend
python -m venv venv
# Windows:
venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

pip install -r requirements.txt
pip install -r ../requirements-dev.txt
```

---

## CI/CD Workflows

Continuous Integration is configured with GitHub Actions:

- **`.github/workflows/lint.yml`**:
  - Backend: Black code formatting, Ruff linting, Flake8 syntax checks, and Mypy static typing.
  - Frontend: Dependency verification and build checks.
- **`.github/workflows/tests.yml`**:
  - Multi-version Python test runner (Python 3.10 and 3.11).
  - Frontend production build verification on Node.js 20.

---

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
