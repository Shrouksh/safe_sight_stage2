# AI SafeSight (TITAN AI)

CCTV-based construction-site safety monitoring (graduation project).
A YOLO11 model watches a Hikvision camera, detects people without a helmet or vest, and sends live
violations to a FastAPI backend. A web dashboard (and soon a Flutter app) shows them in real time.

> **Current tasks and deadlines for each team: [TASKS.md](TASKS.md)**

```
Hikvision camera ──RTSP──▶ camera_yolo.py (YOLO + ByteTrack)
                              │ dashboard_link.py
                              ├─ POST /api/ingest/events  (violation start / end + snapshot)
                              └─ POST /api/ingest/tracks  (people in view, every 3 s)
                                         ▼
                              api/  (FastAPI + SQLite)
                                         │ WebSocket /ws/alerts + REST /api/*
                              ┌──────────┴──────────┐
                         Frontend/ (web)       mobile/ (Flutter)
```

## Folders

| Path | What it is | Team |
|---|---|---|
| `camera_yolo.py` | **Current live pipeline**: camera → YOLO → live window, recordings, dashboard | Model / Dashboard |
| `dashboard_link.py` | Decides when a tracked person is in violation and posts it to the API (background thread) | Dashboard |
| `api/` | FastAPI backend, SQLite, auth, WebSocket. See [api/README.md](api/README.md) | Dashboard |
| `Frontend/` | Web dashboard (plain HTML/JS, served by the API on port 8000) | Dashboard |
| `mobile/` | Flutter app goes here. See [mobile/README.md](mobile/README.md) | Flutter |
| `docs/api_contracts.md` | **The contract** between pipeline, backend, web and mobile. Read this first | All |
| `models/best.pt` | Current trained model (10 classes, see below) | All |
| `tools/` | `camera_pipeline.py` (older CLI version of the pipeline), `fake_pipeline.py` (fake violations without a camera), dataset tools | All |
| `src/training/`, `notebooks/` | Training and evaluation scripts | Model |
| `powerbi/` | Power BI report and data | BI |
| `deploy/`, `render.yaml` | Online demo deployment (Render) | Dashboard |

The labelled dataset lives in the older dataset repository (Git LFS), not here.

## Quick start (Windows)

Full steps (Python 3.12, CUDA PyTorch, camera password): **[SETUP_SAFESIGHT.txt](SETUP_SAFESIGHT.txt)**.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu118
pip install -r api\requirements.txt
```

- **Without a camera** (enough for dashboard and Flutter work): run `run_api.bat`, open http://127.0.0.1:8000/, then in a second terminal `python tools\fake_pipeline.py` to generate fake live violations.
- **With the site camera**: copy `camera.local.example.json` to `camera.local.json`, put the password in it, then double-click `start_safesight.bat`.

Test accounts for local use are in `api/seed_users.example.json`. Never use them in a real deployment.

## Model classes (fixed order)

`0 person, 1 helmet, 2 no_helmet, 3 vest, 4 no_vest, 5 wheelbarrow, 6 mixer_truck, 7 vehicle_other, 8 chain_closed, 9 chain_open`

## Rules

- Work on a branch, open a Pull Request into `main`. Don't push to `main` directly.
  Branch names: `dashboard/<task>`, `mobile/<task>`, `model/<task>`, `fix/<task>`.
- **Never commit**: `camera.local.json` (camera password), `api/*.db`, `api/snapshots/`, camera recordings or any TITAN site footage. `.gitignore` already blocks them; don't force-add them.
- If you change an endpoint or a message format, update `docs/api_contracts.md` in the same PR, because web and mobile both depend on it.
