# PukarSaarthi — Voice-First Ambulance Handover

PukarSaarthi turns ambulance-team speech into a structured patient handover report that receiving hospital staff can review before arrival.

> **Clinical safety:** PukarSaarthi is a communication and documentation prototype. It does not diagnose, prescribe, or recommend treatment. Extracted clinical information must be reviewed by a qualified professional.

## Features

- **Ambulance console:** register each ambulance and its active patient case, capture speech, and review the report.
- **Voice-first input:** dictate into the focused transcript field with Wispr Flow; review or edit the inserted text before processing.
- **Structured handover:** preserve the original transcript, extracted details, vital history, event timestamps, corrections, and verification state.
- **Medical extraction:** optional Gemini structured extraction with validated local-rule fallback when Gemini is not configured or unavailable.
- **Hospital dashboard:** distinguish incoming ambulances and their patients, inspect each case independently, and acknowledge handovers.
- **Location estimates:** optionally share browser location; show approximate straight-line distance and ETA only when hospital coordinates are configured.
- **Persistent storage:** SQLite data is stored in a named Docker volume.

The sample records used by automated tests are synthetic. Do not enter real patient information; this prototype does not provide production authentication or patient-data security controls.

## Project structure

- `frontend/` — React, TypeScript, Vite UI, Wispr Flow text input, and Nginx configuration for the production container.
- `backend/app/main.py` — FastAPI endpoints, Gemini/local extraction, Pydantic validation, case-scoped SQLite persistence, and WebSocket broadcasts.
- `backend/tests/` — API and extraction tests, including case isolation, clarification, verification, and location estimates.
- `docker-compose.yml` — frontend/backend services and the persistent SQLite volume.

## Quick start with Docker Compose

Docker Desktop is required on Windows. Start Docker Desktop and wait for its engine to run, then use PowerShell from the project root:

```powershell
docker compose up --build
```

Open [http://localhost:8080](http://localhost:8080). The app starts without a Gemini key. To enable Gemini and location estimates, copy `.env.example` to `.env`, then configure `GEMINI_API_KEY` and, optionally, the receiving hospital's `HOSPITAL_LATITUDE` and `HOSPITAL_LONGITUDE`. Never commit real credentials.

`AVERAGE_TRAVEL_SPEED_KMH` defaults to `30` and is used only for the approximate ETA calculation. Distance is a Haversine straight-line estimate, not road distance or navigation guidance. Without valid hospital coordinates, distance and ETA remain unavailable.

Stop the containers with:

```powershell
docker compose down
```

The named `pukarsaarthi_data` volume preserves SQLite data between restarts. To remove the database as well, use `docker compose down --volumes`.

## Railway deployment

Create two Railway services from this repository and select the Dockerfile builder for each:

1. **Backend service:** set the root directory to `/backend`; Railway will use `backend/Dockerfile`.
2. **Frontend service:** set the root directory to `/frontend`; Railway will use `frontend/Dockerfile`.
3. Generate a public domain for each service. Set the frontend's `VITE_API_BASE_URL` to the backend's HTTPS origin (origin only, without `/api`). The frontend calls the backend directly; Nginx serves the SPA and does not proxy API traffic.
4. Add a Railway volume to the backend mounted at `/app/data`. Set `DATABASE_PATH=/app/data/pukarsaarthi.db`. On startup, an existing `/app/data/pulselink.db` is copied into the new database so existing cases are preserved.
5. Set backend `ALLOWED_ORIGINS` to the frontend's exact HTTPS origin. Do not use `*`.

Use matching listener and domain target ports: set backend `PORT=8000` and its Railway domain target port to `8000`; set frontend `PORT=80` and its domain target port to `80`. The backend binds Uvicorn to `0.0.0.0` and keeps `8000` as its startup fallback. Frontend Nginx explicitly listens on `0.0.0.0:$PORT` (default `80`) and preserves SPA fallback routing. The Docker images expose ports `8000` and `80`, respectively. Set `GEMINI_API_KEY` only on the backend; leaving it unset enables local extraction fallback.

Configure these service variables in Railway (replace the example origins with the domains Railway generates; do not add the examples verbatim):

| Service | Variable | Value |
|---|---|---|
| Backend | `DATABASE_PATH` | `/app/data/pukarsaarthi.db` |
| Backend | `ALLOWED_ORIGINS` | `https://<your-frontend-domain>` |
| Backend | `PORT` | `8000` (set Railway domain target port to `8000`) |
| Backend | `GEMINI_API_KEY` | Your Gemini key (optional; backend only) |
| Backend | `GEMINI_MODEL` | `gemini-2.5-flash` (optional) |
| Frontend | `VITE_API_BASE_URL` | `https://<your-backend-domain>` |
| Frontend | `PORT` | `80` (set Railway domain target port to `80`) |

The frontend URL is a Vite build-time variable, so set it on the frontend service before its deployment/build. Do not set `BACKEND_URL`; API and WebSocket requests both use `VITE_API_BASE_URL`, without an `/api` suffix. Add the Railway volume before relying on SQLite persistence. Configure domains and variables before the first deployment; this repository does not hardcode Railway-generated hostnames.

## Local development

Start the backend in one PowerShell terminal:

```powershell
cd backend
python -m pip install -r requirements.txt
$env:DATABASE_PATH = Join-Path $PWD "ambulance.db"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Start the frontend in a second terminal:

```powershell
cd frontend
npm install
npm run dev -- --port 5173
```

Open [http://localhost:5173](http://localhost:5173). Vite proxies `/api` and `/ws` requests to the local backend.

## Ambulance-to-hospital workflow

1. In **Ambulance**, register an ambulance number and type. Paramedic name and patient ID are optional and can be entered when known.
2. Open the ambulance case; its transcript field is focused and ready for Wispr Flow.
3. Speak naturally through Wispr Flow. It inserts recognized text into the focused field; PukarSaarthi does not launch or control Wispr Flow. Completed dictation is processed after a short pause, and **Process now** is available for immediate submission.
4. Review the transcript and structured report. Paramedic-reported measurements are labeled **Reported**; explicitly pending or conflicting fields are marked **Pending verification**. Manual corrections are recorded without deleting the original event.
5. In **Hospital**, select the ambulance number and choose **Review handover** before acknowledgement.
6. If desired, share the ambulance device's location. Allow browser geolocation when prompted; select **Stop location sharing** to end updates.

Every new case receives a unique system-generated Patient ID and Case ID. A supplied or spoken patient identifier is retained separately as an external identifier. Cases and transcripts are scoped by case ID. Normal ambulance registration still prevents accidental duplicate assignments, while a clear demographic conflict in a transcript creates a separate patient case under the same ambulance. If identity signals conflict but do not clearly establish a new patient, the transcript is rejected for clarification without changing either record.

The Live measurements card includes blood pressure (with systolic and diastolic values), pulse, SpO₂, respiratory rate, temperature, blood glucose, and blood type. Blood type remains **Not recorded** until explicitly stated; a value described as awaiting confirmation is displayed as pending rather than confirmed. GCS and other clinical observations remain in the structured handover.

## Closed-case recovery and demo reset

Closing a case releases its ambulance but keeps the case and event history in SQLite. Closed cases appear under **Closed cases** on the overview page; expand **View saved transcript history** to review recorded events. **Reopen case** restores the case to active use if that ambulance is not assigned to another active case. If it is assigned, the application reports the conflict and leaves both cases unchanged.

Use **Reset demo cases** to restore the three built-in sample cases to their initial synthetic data. The confirmation explains that the demo cases' current histories will be replaced; all other cases are kept. This does not reset or delete user-created cases.

## Hospital review and clarification

The hospital dashboard does not acknowledge a case immediately. **Review handover** checks current vital verification, uncertain fields, medication dose gaps or conflicts, and outstanding clarification requests. It displays the relevant transcript and recorded values when available.

Different readings in the vital timeline are treated as chronological changes, not contradictions; the latest value is identified separately. Missing age or patient ID is shown as optional information and does not by itself block acknowledgement. Required unresolved issues do block it.

For a required issue, hospital staff can request clarification for that case. The ambulance console receives the field and reason. A paramedic selects **Reply through voice input**, then speaks or dictates a response through the usual transcript field. The response is stored as a new event linked to the request; original transcripts and readings remain in history. Hospital staff review the response and mark the request resolved, then review the updated handover again before acknowledging it.

## Voice input and Wispr Flow

Wispr Flow is the only supported speech-input method in this version. It inserts recognized text into the focused transcript field; PukarSaarthi does not control or launch the desktop app. On Windows, Wispr's documented default push-to-talk shortcut is **Ctrl + Win**; **Ctrl + Win + Space** activates hands-free mode. Shortcuts can be configured in Wispr Flow. If Caps Lock is configured there, the focused text field can receive its inserted text; the website does not intercept Caps Lock or start the external app. You can still edit, paste, and submit transcript text manually.

### Testing voice input

Try speaking or dictating phrases such as:

- “We have a 19-year-old male road accident patient.”
- “Blood pressure is 90/60, pulse 110, oxygen saturation 92%.”
- “Patient's blood pressure has dropped to 80/50.”
- “We are five minutes away from the hospital.”

The application records what was provided; these examples are not simulated input controls.

## Medical data and processing

Gemini is the primary medical language-understanding engine when a backend API key is configured. It receives a completed utterance and relevant case context, then returns structured JSON. Pydantic validation and transcript-evidence checks run before report updates; explicitly negated findings and diagnoses are not promoted to report facts. The API key remains in the backend environment and is never sent to the frontend. Missing keys, network failures, timeouts, rate limits, and invalid responses fall back to local extraction. The UI identifies the processing engine used for the case.

The local extractor handles common emergency handover terminology as a fallback and is not a substitute for clinical review. Neither Gemini nor local extraction should be treated as a diagnosis or treatment recommendation. Reported symptoms, injuries, conditions, observations, suspected conditions, and explicitly stated diagnoses are stored as distinct categories. Interventions preserve performed, ongoing, established, and explicitly not-performed states; medication/fluids preserve qualifications such as “as indicated”; hospital notifications, activations, standby states, and instructions remain separate from completed procedures. Field assessments carry the source transcript, information type, action, and `REPORTED`, `PENDING_VERIFICATION`, `CONFIRMED`, or `CORRECTED` verification state. The API response and SQLite records retain these structured fields alongside the original timeline transcript.

## Location configuration

Set the receiving hospital coordinates in the root `.env` file:

```dotenv
GEMINI_API_KEY=
GEMINI_MODEL=gemini-2.5-flash
HOSPITAL_LATITUDE=
HOSPITAL_LONGITUDE=
AVERAGE_TRAVEL_SPEED_KMH=30
```

The ambulance console requests permission through the browser Geolocation API and updates the case as new coordinates arrive. The dashboard displays the last update time. If permission is denied or location is unavailable, it shows that status without inventing coordinates. If hospital coordinates are missing or invalid, the position may be stored but distance and ETA are shown as unavailable.

## API overview

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health`, `/api/health` | Backend and configured extraction-engine status |
| `POST` | `/api/cases` | Create an ambulance patient case |
| `GET` | `/api/cases` | List cases for the hospital dashboard |
| `GET` | `/api/cases/{case_id}` | Get one case and its event history |
| `POST` | `/api/cases/{case_id}/transcript` | Process a completed transcript segment |
| `POST` | `/api/cases/{case_id}/verify` | Confirm or correct an extracted value |
| `POST` | `/api/cases/{case_id}/corrections` | Save a validated manual correction |
| `POST` | `/api/cases/{case_id}/location` | Update a case's ambulance coordinates |
| `POST` | `/api/cases/{case_id}/handover-review` | Audit current issues before acknowledgement |
| `POST` | `/api/cases/{case_id}/clarifications` | Send a case-scoped clarification request |
| `POST` | `/api/cases/{case_id}/clarifications/{request_id}/resolve` | Resolve a reviewed paramedic response |
| `POST` | `/api/cases/{case_id}/acknowledge` | Acknowledge the handover |
| `POST` | `/api/cases/{case_id}/close` | Close a case and release its ambulance |
| `POST` | `/api/cases/{case_id}/reopen` | Reactivate a closed case if its ambulance is available |
| `POST` | `/api/demo/init` | Initialize or reset the built-in demo cases only |
| `WS` | `/ws` | Receive case updates; REST polling is the fallback |

## Tests

From the project root:

```powershell
cd backend
python -m pip install -r requirements.txt
pytest -q
```

Tests cover case creation and generated IDs, medical handover extraction, patient-identity case splitting and clarification, vital history and validation, explicit blood type, negated/uncertain findings, Gemini success and timeout/rate-limit/invalid-response fallback, concurrent transcript deduplication, SQLite persistence and assignment migration, case-scoped WebSocket updates, ambulance assignment conflicts, location estimates, clarification request/response/resolution, medication conflicts, and acknowledgement blocking.

## Troubleshooting

- **Docker command not found / daemon unavailable:** install and start Docker Desktop, then wait for the engine before running Compose.
- **Frontend cannot reach the API in local development:** run FastAPI on port `8000` and Vite on port `5173`; the Vite proxy expects those defaults.
- **Wispr Flow text is not appearing:** focus the transcript field, check the shortcut configured in Wispr Flow, or enter/correct text directly in the field.
- **Location unavailable:** allow browser geolocation and configure valid hospital coordinates. Without coordinates, the ambulance position may be recorded but distance and ETA remain unavailable.
- **Gemini unavailable:** confirm the backend `GEMINI_API_KEY` and network access. The UI identifies the local fallback when Gemini cannot process a transcript.

## Limitations

- Docker Desktop must be installed and running for Compose deployment.
- Gemini requires a valid API key and network access. The local fallback supports only basic extraction patterns.
- Wispr Flow is required for speech dictation and is not controlled by the website.
- Distance and ETA are approximate straight-line estimates and must not be used for navigation.
- SQLite and the in-process WebSocket manager are intended for a single-instance prototype. The app does not provide production authentication or patient-data security controls; use synthetic data only.
