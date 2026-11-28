# PukarSaarthi — Voice-First Ambulance Handover

PukarSaarthi turns ambulance-team speech into a structured patient handover report that receiving hospital staff can review before arrival.

> **Clinical safety:** PukarSaarthi is a communication and documentation prototype. It does not diagnose, prescribe, or recommend treatment. Extracted clinical information must be reviewed by a qualified professional.

## Features

- **Ambulance console:** register each ambulance and its active patient case, capture speech, and review the report.
- **Voice-first input:** use browser speech recognition or dictate into the focused transcript field with Wispr Flow or another desktop dictation tool.
- **Structured handover:** preserve the original transcript, extracted details, vital history, event timestamps, corrections, and verification state.
- **Medical extraction:** optional Gemini structured extraction with validated local-rule fallback when Gemini is not configured or unavailable.
- **Hospital dashboard:** distinguish incoming ambulances and their patients, inspect each case independently, and acknowledge handovers.
- **Location estimates:** optionally share browser location; show approximate straight-line distance and ETA only when hospital coordinates are configured.
- **Persistent storage:** SQLite data is stored in a named Docker volume.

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
2. Select **Wispr Flow desktop** to focus the transcript field, or select **Browser microphone** and choose a speech language.
3. Dictate or speak naturally. Wispr Flow inserts text into the focused field; PukarSaarthi does not launch or control Wispr Flow. Completed desktop dictation is processed after a short pause, and **Process now** is available for immediate submission.
4. Review the transcript and structured report. Critical vital readings are retained in the timeline and marked for confirmation. Manual corrections are recorded without deleting the original event.
5. In **Hospital**, select the ambulance number to review that patient's report and acknowledge the handover.
6. If desired, share the ambulance device's location. Allow browser geolocation when prompted; select **Stop location sharing** to end updates.

An ambulance can have only one active case at a time. Close the current case before assigning that ambulance to another patient. Cases and transcripts are scoped by case ID, and patient IDs cannot be reused.

## Voice input and Wispr Flow

Browser speech recognition works independently of Wispr Flow where the browser supports the Web Speech API and microphone permissions are granted. English (India), Hindi, and Tamil are available in the language selector. Recognition accuracy depends on the browser and device and has not been clinically validated. If browser speech recognition is unavailable, the transcript field remains available for desktop dictation, keyboard input, or paste.

Wispr Flow is desktop dictation, not a direct PukarSaarthi integration. On Windows, Wispr's documented default push-to-talk shortcut is **Ctrl + Win**; **Ctrl + Win + Space** activates hands-free mode. Shortcuts can be configured in Wispr Flow. If Caps Lock is configured there, the focused text field can receive its inserted text; the website does not intercept Caps Lock or start the external app.

### Testing voice input

Try speaking or dictating phrases such as:

- “We have a 19-year-old male road accident patient.”
- “Blood pressure is 90/60, pulse 110, oxygen saturation 92%.”
- “Patient's blood pressure has dropped to 80/50.”
- “We are five minutes away from the hospital.”

The application records what was provided; these examples are not simulated input controls.

## Medical data and processing

The optional Gemini service receives a completed utterance and relevant case context, then returns structured JSON. Pydantic validation and transcript-evidence checks run before report updates. The API key remains in the backend environment and is never sent to the frontend. Missing keys, network failures, timeouts, rate limits, and invalid responses fall back to local extraction. The UI identifies the processing engine used for the case.

The local extractor is intentionally limited and is not a substitute for clinical review. Neither Gemini nor local extraction should be treated as a diagnosis or treatment recommendation. Reported symptoms, suspected conditions, and explicitly stated diagnoses are stored as distinct categories.

## Location configuration

Set the receiving hospital coordinates in the root `.env` file:

```dotenv
HOSPITAL_LATITUDE=
HOSPITAL_LONGITUDE=
AVERAGE_TRAVEL_SPEED_KMH=30
```

The ambulance console requests permission through the browser Geolocation API and updates the case as new coordinates arrive. The dashboard displays the last update time. If permission is denied or location is unavailable, it shows that status without inventing coordinates. If hospital coordinates are missing or invalid, the position may be stored but distance and ETA are shown as unavailable.

## API overview

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Backend and configured extraction-engine status |
| `POST` | `/api/cases` | Create an ambulance patient case |
| `GET` | `/api/cases` | List cases for the hospital dashboard |
| `GET` | `/api/cases/{case_id}` | Get one case and its event history |
| `POST` | `/api/cases/{case_id}/transcript` | Process a completed transcript segment |
| `POST` | `/api/cases/{case_id}/verify` | Confirm or correct an extracted value |
| `POST` | `/api/cases/{case_id}/corrections` | Save a validated manual correction |
| `POST` | `/api/cases/{case_id}/location` | Update a case's ambulance coordinates |
| `POST` | `/api/cases/{case_id}/acknowledge` | Acknowledge the handover |
| `POST` | `/api/cases/{case_id}/close` | Close a case and release its ambulance |
| `WS` | `/ws` | Receive case updates; REST polling is the fallback |

## Tests

From the project root:

```powershell
cd backend
python -m pip install -r requirements.txt
pytest -q
```

Tests cover case creation, extraction, vital history and validation, correction and verification, ambulance assignment conflicts, case isolation, approximate location estimates, and handover acknowledgement.

## Limitations

- Docker Desktop must be installed and running for Compose deployment.
- Gemini requires a valid API key and network access. The local fallback supports only basic extraction patterns.
- Browser speech recognition availability and language accuracy vary by browser, device, and network.
- Wispr Flow is not required and is not controlled by the website.
- Distance and ETA are approximate straight-line estimates and must not be used for navigation.
- SQLite and the in-process WebSocket manager are intended for a single-instance prototype. The app does not provide production authentication or patient-data security controls; use synthetic data only.
