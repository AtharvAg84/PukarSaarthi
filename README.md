# PulseLink — Voice-First Ambulance Handover

PulseLink turns ambulance-team voice notes into a structured patient handover report that can be reviewed by the receiving hospital. The prototype supports browser speech recognition, Wispr Flow desktop dictation through text insertion, and clearly labelled synthetic demo input.

> **Safety:** PulseLink is a clinical communication and documentation prototype. It does not diagnose, prescribe, or recommend treatment. All included patient scenarios are synthetic and for demonstration only.

## Features

- **Ambulance console:** start/select a case, capture speech or dictation, review the transcript, and track report updates.
- **Structured handover:** patient details, incident, observations, vital signs, procedures, medication, event history, and verification state.
- **Clinical verification:** extracted vital signs are marked for confirmation; corrections are retained in the event history.
- **Hospital dashboard:** review multiple incoming cases and acknowledge each handover independently.
- **Live synchronization:** backend WebSocket broadcasts, with frontend polling as a fallback.
- **Repeatable demo:** initialize or reset three separate synthetic emergency cases.

## Quick start with Docker Compose

Docker Desktop for Windows includes Docker Engine, the Docker CLI, and Docker Compose. Start Docker Desktop and wait for the engine to report that it is running, then run these commands from the project root:

```powershell
docker --version
docker compose version
docker compose config
docker compose up --build
```

Open [http://localhost:8080](http://localhost:8080). No `.env` file, paid service, or API key is required for the main application.

To stop the containers:

```powershell
docker compose down
```

## Local development

Run the backend in one PowerShell terminal:

```powershell
cd backend
python -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Run the frontend in a second terminal:

```powershell
cd frontend
npm install
npm run dev -- --port 5173
```

Open [http://localhost:5173](http://localhost:5173). The Vite development server proxies `/api` and `/ws` requests to the local backend.

## Demonstration workflow

1. Open **Overview** and choose **Reset demo environment** to load the three synthetic cases.
2. Open **Ambulance** and select a case from the case selector.
3. Choose an input path:
   - **Browser microphone:** select Browser speech and start listening. Availability depends on browser speech-recognition support and microphone permission.
   - **Wispr Flow desktop:** focus the desktop dictation text area, use Wispr Flow's configured Windows dictation shortcut, then select **Process transcript**.
   - **Demo input:** use the listed sample phrases. These are explicitly marked as simulated, not live transcription.
4. Review the structured report and confirm or correct pending vital readings.
5. Open **Hospital**, select the same patient, review the report, and acknowledge the handover.

## Synthetic demo cases

| Case | Scenario | Ambulance | Important demo data |
|---|---|---|---|
| `DEMO-TRAUMA-01` | Road accident | `AMB-TRAUMA-101` · ALS | 19-year-old male; neck injury; bleeding; BP history; pulse; SpO₂; oxygen recorded |
| `DEMO-CARDIAC-02` | Cardiac emergency | `AMB-CARDIAC-204` · Mobile ICU | 58-year-old female; chest discomfort; breathlessness; BP; pulse; SpO₂ observations |
| `DEMO-PEDIATRIC-03` | Pediatric emergency | `AMB-PED-307` · Pediatric ambulance | 7-year-old male; fever; respiratory distress; pulse; SpO₂; respiratory rate; **BP not provided** |

Demo initialization is persisted in the backend database. Repeating the reset reinitializes these three demo records and their timelines without changing other patient cases.

## Speech input and Wispr Flow

PulseLink accepts browser microphone recognition independently of Wispr Flow. Supported languages and accuracy depend on the browser, device, permissions, and speech-recognition provider; multilingual accuracy has not been clinically validated.

Wispr Flow is used as a desktop dictation tool, not as a direct website integration. Its documented Windows workflow inserts completed dictation into the currently focused text field. PulseLink labels that input as `wispr` and sends it through the same backend transcript-processing route used by browser, manual, and demo input. The operator reviews the transcript and presses **Process transcript**; this avoids treating interim dictation as complete.

No public Wispr Flow API or React SDK is integrated. PulseLink does not connect to undocumented endpoints or claim to receive Wispr live-transcription events.

## Architecture

```text
Browser speech ─┐
Wispr desktop ──┼─> Transcript input ─> FastAPI extraction ─> Verification/report
Demo phrases ───┘                              │
                                              ├─> SQLite event and case persistence
                                              └─> WebSocket broadcast ─> Hospital dashboard
                                                   REST polling fallback
```

- **Frontend:** React, TypeScript, Vite, Lucide icons, responsive CSS.
- **Backend:** FastAPI with REST endpoints and WebSocket broadcasts.
- **Persistence:** SQLite, stored under `data/` in the Compose setup.
- **Deployment:** Docker Compose; Nginx serves the frontend and proxies API/WebSocket traffic.

Extraction currently uses deterministic rules for supported phrases rather than a medical LLM. The extraction layer should be treated as a prototype and all clinical values require human review.

## API endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Backend health status |
| `POST` | `/api/cases` | Create a case |
| `GET` | `/api/cases` | List cases |
| `GET` | `/api/cases/{case_id}` | Get a case and event history |
| `POST` | `/api/cases/{case_id}/transcript` | Process transcript input |
| `POST` | `/api/cases/{case_id}/verify` | Confirm or correct an extracted value |
| `POST` | `/api/cases/{case_id}/corrections` | Save a manual report correction |
| `POST` | `/api/cases/{case_id}/acknowledge` | Acknowledge a handover |
| `POST` | `/api/demo/init` | Initialize/reset synthetic demo cases |
| `WS` | `/ws` | Receive case update broadcasts |

## Configuration

The app starts without an `.env` file. `.env.example` contains placeholders for optional configuration:

| Variable | Purpose |
|---|---|
| `DATABASE_PATH` | SQLite file path; defaults to `/app/data/ambulance.db` in the backend container |
| `VITE_SPEECH_PROVIDER` | Reserved provider configuration |
| `WISPR_API_KEY` | Placeholder for a future integration; no current feature depends on it |

Do not add real credentials or API keys to the repository.

## Tests

From the project root:

```powershell
cd backend
python -m pip install -r requirements.txt
pytest -q
```

The current backend tests cover case creation, extraction, vital history, verification and correction, acknowledgement, demo-case isolation, missing pediatric BP, and reset behavior.

## Known limitations

- Docker Compose must be validated on a machine with Docker Desktop installed and running.
- Wispr integration is desktop text insertion with an explicit submit step, not a direct API connection.
- Browser speech recognition is browser-dependent and may not be available in every browser or deployment context.
- Hindi, Tamil, code-switching, accents, and medical-vocabulary accuracy are not validated to a clinical standard.
- Extraction is rule-based and supports only a limited set of phrases and medical entities.
- SQLite and the current realtime manager are intended for a single-instance prototype, not a production multi-server deployment.
- The prototype has no authentication or production patient-data security controls; use synthetic data only.
