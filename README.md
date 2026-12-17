# MaternalCare — Staff & ASHA Worker Prototype

> **Disclaimer:** Hackathon / educational prototype using **fictional synthetic data only**. Not ready for real patient data or clinical deployment. ABHA lookups and alerts are **simulated locally** (no live ABDM or SMS/push integration).

## Features Implemented
- **Hospital Staff Website (`/`, `/patients`, `/register`, `/patient/<id>`, `/dashboard`)**:
  - Pregnancy registration with unique project Registration ID (`MC-YYYY-NNNN`) — Aadhaar is not required.
  - Checkup entry & history with reliable `next_checkup_date` storage and display.
  - Automated overdue detection (`overdue_since` clock) + in-app alerts for staff and assigned ASHA workers.
  - **14-day escalation** to Government Authority (`/authority`) when unresolved past 14 days; stops immediately upon a verified checkup.
- **ASHA / Local Worker Mobile PWA (`/worker`) + Android APK Wrapper (`android_worker_app/`)**:
  - Mobile-first interface for assigned cases, overdue filters, in-app alerts, ABHA/ID search, and one-tap follow-up logging.
  - Installable as a mobile PWA (`/manifest.webmanifest`, `/sw.js`), plus an Android WebView project and GitHub Actions APK workflow.
- **Simulated ABHA Number Lookup (`/abha`, `/api/abha/lookup`)**:
  - Lookup/autofill by 14-digit mock ABHA number (`XX-XXXX-XXXX-XXXX`) across both Hospital and Worker views.
- **Synthetic Data & Analysis (`seed_data.py`, `analytics.py`, `/analytics`)**:
  - Generates 65+ fictional patients, 80 mock ABHA records, 200+ checkups, follow-ups, overdue/escalated cases, and clinical risk flags (BP `>=140/90`, Hb `<10.0 g/dL`).
- **Compact SQLite & Rate Limiting (`database.py`, `rate_limiter.py`, `/system`)**:
  - Normalized integer-key schema, `WITHOUT ROWID` mock ABHA directory, WAL mode, `PRAGMA auto_vacuum = INCREMENTAL`, and `VACUUM` compaction.
  - Thread-safe sliding-window rate limiter enforcing per-tier `429 Too Many Requests` + `X-RateLimit-*` headers.
- **Hindsight AI Memory Agent (`hindsight_agent.py`, `/agent`, `/api/agent/*`)**:
  - Persistent `retain`, `recall`, and `reflect` memory per patient (`patient:<reg_id>`) and facility (`facility:global`).
  - Automatically retains checkups, follow-ups, and outreach barriers; surfaces personalized care & ASHA outreach briefs on `/patient/<id>`, `/worker`, `/authority`, and `/agent`.
  - Supports **Hindsight Cloud** (`HINDSIGHT_API_KEY` + optional `hindsight-client`) and **Groq** (`GROQ_API_KEY`) with a built-in local SQLite Hindsight fallback for offline demos.

## Quick Start
```powershell
pip install -r requirements.txt
python seed_data.py
python app.py
```
Open `http://127.0.0.1:5000` (Hospital/Authority Web) or `http://127.0.0.1:5000/worker` (ASHA Worker Mobile App).
Demo password for all seeded accounts is `demo123`, or use the one-click role switcher on `/login`.

## Run Tests
```powershell
python -m unittest discover -s tests -v
```
#### the link below provided is the acess to app
t https://pooja01258.github.io/MaternalCare/
