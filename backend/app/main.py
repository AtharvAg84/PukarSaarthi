import asyncio
import json
import os
import re
import sqlite3
import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

def database_path() -> Path:
    return Path(os.getenv("DATABASE_PATH", "/app/data/ambulance.db"))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def db():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cases (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL,
            data TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)


init_db()

app = FastAPI(title="PulseLink Handover API", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ConnectionManager:
    def __init__(self):
        self.connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.connections.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self.connections:
            self.connections.remove(ws)

    async def broadcast(self, payload):
        dead = []
        for ws in self.connections:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()


class CaseCreate(BaseModel):
    ambulance_id: str
    ambulance_type: str = "ALS"
    age: Optional[int] = None
    gender: Optional[str] = None
    patient_id: Optional[str] = None
    incident_type: Optional[str] = None
    incident_location: Optional[str] = None
    destination: str = "Apollo Emergency"


class TranscriptInput(BaseModel):
    transcript: str
    source: str = "browser"
    transcript_id: Optional[str] = None
    language: Optional[str] = None


class VerificationInput(BaseModel):
    event_id: str
    confirmed_value: str
    action: str = "confirm"
    field: Optional[str] = None


class CorrectionInput(BaseModel):
    field: str
    value: str
    note: Optional[str] = None
    source: str = "manual"
    transcript_id: Optional[str] = None


class DemoInitInput(BaseModel):
    reset: bool = True


def clean_text(value):
    return re.sub(r"\s+", " ", value).strip()


def extract_medical(transcript: str, existing: dict) -> dict:
    text = clean_text(transcript)
    low = text.lower()
    extracted = {}

    age_match = re.search(r"(\d{1,3})[- ]year[- ]old", low)
    if age_match:
        extracted["age"] = int(age_match.group(1))
    age_simple = re.search(r"\bage\s+is\s+(\d{1,3})", low)
    if age_simple:
        extracted["age"] = int(age_simple.group(1))

    if re.search(r"\bmale\b", low):
        extracted["gender"] = "Male"
    elif re.search(r"\bfemale\b", low):
        extracted["gender"] = "Female"

    bp_match = re.search(
        r"(?:blood pressure|bp|pressure)\s*(?:(?:is|was|at|to|has\s+dropped\s+to|dropped\s+to)\s*)?([0-9]{2,3})\s*(?:/|over|\s+over\s+)\s*([0-9]{2,3})",
        low,
    )
    if bp_match:
        extracted["bp"] = f"{bp_match.group(1)}/{bp_match.group(2)}"

    pulse_match = re.search(r"(?:pulse|heart rate|hr)\s*(?:is|was|at|:)?\s*(\d{2,3})", low)
    if pulse_match:
        extracted["pulse"] = int(pulse_match.group(1))

    spo_match = re.search(r"(?:oxygen saturation|spo2|o2 sat|saturation)\s*(?:is|was|at|:)?\s*(\d{2,3})\s*(?:percent|%)?", low)
    if spo_match:
        extracted["spo2"] = int(spo_match.group(1))

    rr_match = re.search(r"(?:respiratory rate|rr|breathing rate)\s*(?:is|was|at|:)?\s*(\d{1,3})", low)
    if rr_match:
        extracted["respiratory_rate"] = int(rr_match.group(1))

    if re.search(r"road accident|car accident|collision|rta", low):
        extracted["incident_type"] = "Road accident"
    elif re.search(r"cardiac|heart attack", low):
        extracted["incident_type"] = "Cardiac emergency"
    elif re.search(r"stroke", low):
        extracted["incident_type"] = "Stroke"
    elif re.search(r"fever|respiratory distress|pediatric", low):
        extracted["incident_type"] = "Pediatric emergency"

    for phrase, field in (
        ("neck injury", "neck injury"), ("active bleeding", "active bleeding"),
        ("severe bleeding", "severe bleeding"), ("head injury", "head injury"),
        ("fracture", "fracture"),
        ("chest discomfort", "chest discomfort"),
        ("breathlessness", "breathlessness"),
        ("fever", "fever"),
        ("respiratory distress", "respiratory distress"),
    ):
        if phrase in low:
            extracted.setdefault("conditions", [])
            if field not in extracted["conditions"]:
                extracted["conditions"].append(field)

    location_match = re.search(r"(?:location|at|from)\s+(?:is\s+)?([a-z][a-z0-9 ,_-]{2,40}?)(?:\.|,|$)", low)
    if location_match:
        candidate = location_match.group(1).strip()
        if len(candidate) < 45 and not re.search(r"\b(bp|patient|oxygen|pulse)\b", candidate):
            extracted["incident_location"] = candidate

    if re.search(r"\boxygen administered\b|\boxygen given\b|\bstarted oxygen\b|\bo2 administered\b", low):
        extracted.setdefault("procedures", []).append("oxygen administration")
    if re.search(r"bleeding control|control(?:ling)? the bleeding|pressure dressing", low):
        extracted.setdefault("procedures", []).append("bleeding control")
    if re.search(r"airway management|intubated|suction", low):
        extracted.setdefault("procedures", []).append("airway management")

    med_match = re.search(r"(?:medication|drug|given|administered)\s+([a-zA-Z][a-zA-Z0-9 -]{1,25})(?:\s+(\d+(?:\.\d+)?\s*(?:mg|mcg|ml|units))\b)?", low)
    if med_match:
        name = med_match.group(1).strip()
        if name not in ("oxygen", "oxygen", "the patient"):
            medication = {"name": name.title(), "dosage": med_match.group(2) or None}
            extracted.setdefault("medications", []).append(medication)

    eta_match = re.search(r"(five|5|ten|10|fifteen|15|twenty|20)\s*(?:minutes|mins)\s*(?:away|from)", low)
    if eta_match:
        eta = {"five": 5, "ten": 10, "fifteen": 15, "twenty": 20}.get(eta_match.group(1).lower(), int(eta_match.group(1)) if eta_match.group(1).isdigit() else 5)
        extracted["eta_minutes"] = eta

    return {"text": text, "fields": extracted}


def new_case(case_id: str, payload: CaseCreate):
    now = utc_now()
    return {
        "id": case_id,
        "ambulance_id": payload.ambulance_id,
        "ambulance_type": payload.ambulance_type,
        "destination": payload.destination,
        "patient": {
            "age": payload.age,
            "gender": payload.gender,
            "patient_id": payload.patient_id,
        },
        "incident": {
            "type": payload.incident_type,
            "location": payload.incident_location,
            "time": None,
        },
        "observations": [],
        "conditions": [],
        "procedures": [],
        "medications": [],
        "vitals": {},
        "vital_history": [],
        "eta_minutes": None,
        "status": "Incoming",
        "handover_status": "Awaiting acknowledgement",
        "corrections": [],
        "created_at": now,
        "updated_at": now,
        "pipeline_stage": "Case created",
    }


def save_case(case: dict):
    case["updated_at"] = utc_now()
    with db() as conn:
        conn.execute(
            "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at",
            (case["id"], json.dumps(case), case["updated_at"]),
        )


def load_case(case_id: str):
    with db() as conn:
        row = conn.execute("SELECT data FROM cases WHERE id=?", (case_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Case not found")
    return json.loads(row["data"])


def event_list(case_id: str):
    with db() as conn:
        rows = conn.execute("SELECT data FROM events WHERE case_id=? ORDER BY created_at", (case_id,)).fetchall()
    return [json.loads(row["data"]) for row in rows]


@app.get("/api/health")
def health():
    return {"status": "ok", "speech_mode": "browser-or-demo"}


@app.post("/api/cases")
async def create_case(payload: CaseCreate):
    case_id = f"CASE-{datetime.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    case = new_case(case_id, payload)
    save_case(case)
    await manager.broadcast({"type": "case_created", "case": case})
    return case


@app.get("/api/cases")
def list_cases():
    with db() as conn:
        rows = conn.execute("SELECT data FROM cases ORDER BY updated_at DESC").fetchall()
    return [json.loads(row["data"]) for row in rows]


def reset_demo_record(case_id: str, payload: CaseCreate):
    now = utc_now()
    case = new_case(case_id, payload)
    case["demo"] = True
    with db() as conn:
        conn.execute("DELETE FROM events WHERE case_id=?", (case_id,))
        conn.execute(
            "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at",
            (case_id, json.dumps(case), now),
        )
    return case


@app.post("/api/demo/init")
async def init_demo(payload: DemoInitInput):
    if payload.reset:
        with db() as conn:
            for case_id in ("DEMO-TRAUMA-01", "DEMO-CARDIAC-02", "DEMO-PEDIATRIC-03"):
                conn.execute("DELETE FROM events WHERE case_id=?", (case_id,))
                conn.execute("DELETE FROM cases WHERE id=?", (case_id,))

    demos = [
        ("DEMO-TRAUMA-01", CaseCreate(
            ambulance_id="AMB-TRAUMA-101",
            ambulance_type="ALS",
            age=19,
            gender="Male",
            patient_id="SYNTH-TRAUMA-19",
            incident_type="Road accident",
            incident_location="Mumbai Western Expressway",
            destination="Apollo Emergency",
        )),
        ("DEMO-CARDIAC-02", CaseCreate(
            ambulance_id="AMB-CARDIAC-204",
            ambulance_type="Mobile ICU",
            age=58,
            gender="Female",
            patient_id="SYNTH-CARDIAC-58",
            incident_type="Cardiac emergency",
            incident_location="Pune Station Road",
            destination="City Heart Hospital",
        )),
        ("DEMO-PEDIATRIC-03", CaseCreate(
            ambulance_id="AMB-PED-307",
            ambulance_type="Neonatal / Pediatric",
            age=7,
            gender="Male",
            patient_id="SYNTH-PEDIATRIC-07",
            incident_type="Pediatric emergency",
            incident_location="Delhi East District",
            destination="Children's Emergency Centre",
        )),
    ]
    cases = [reset_demo_record(case_id, item) for case_id, item in demos]
    demo_phrases = {
        "DEMO-TRAUMA-01": [
            "We have a 19-year-old male road accident patient.",
            "Accident occurred at 10:15 am. Patient has a neck injury and active bleeding.",
            "Blood pressure is 90/60, pulse 110, oxygen saturation 92%, oxygen administered.",
            "Blood pressure has dropped to 80/50. Severe bleeding continues.",
            "We are five minutes away from the hospital.",
        ],
        "DEMO-CARDIAC-02": [
            "We have a 58-year-old female with chest discomfort and breathlessness.",
            "Blood pressure is 150/95, pulse 118, oxygen saturation 89%. Oxygen administered.",
            "Oxygen saturation has improved to 94 percent.",
            "We are eight minutes away from the hospital.",
        ],
        "DEMO-PEDIATRIC-03": [
            "We have a 7-year-old male with fever and respiratory distress.",
            "Pulse 132, oxygen saturation 91%, respiratory rate 34.",
            "Patient remains in respiratory distress.",
        ],
    }
    for case_id, phrases in demo_phrases.items():
        for index, phrase in enumerate(phrases):
            await add_transcript(
                case_id,
                TranscriptInput(
                    transcript=phrase,
                    source="demo",
                    transcript_id=f"{case_id}-DEMO-{index + 1}",
                    language="English",
                ),
            )
    cases = [load_case(case_id) | {"events": event_list(case_id)} for case_id, _ in demos]
    await manager.broadcast({"type": "demo_initialized", "cases": cases})
    return cases


@app.get("/api/cases/{case_id}")
def get_case(case_id: str):
    case = load_case(case_id)
    case["events"] = event_list(case_id)
    return case


@app.post("/api/cases/{case_id}/transcript")
async def add_transcript(case_id: str, payload: TranscriptInput):
    case = load_case(case_id)
    normalized = clean_text(payload.transcript)
    if not normalized:
        raise HTTPException(400, "Transcript cannot be empty")

    transcript_id = payload.transcript_id
    if not transcript_id:
        transcript_id = hashlib.sha256(
            f"{case_id}|{normalized.lower()}|{payload.source}".encode("utf-8")
        ).hexdigest()[:16]

    existing_events = event_list(case_id)
    duplicate = next((event for event in existing_events if event.get("transcript_id") == transcript_id), None)
    if duplicate:
        result = dict(case)
        result["events"] = existing_events
        return {"case": result, "event": duplicate, "critical_values": [], "duplicate": True}

    parsed = extract_medical(payload.transcript, case)
    fields = parsed["fields"]
    now = utc_now()
    event_id = f"EVT-{uuid.uuid4().hex[:16]}"
    event = {
        "id": event_id,
        "timestamp": now,
        "source_transcript": parsed["text"],
        "source": payload.source,
        "language": payload.language,
        "transcript_id": transcript_id,
        "case_id": case_id,
        "extracted": fields,
        "verification_status": "confirmed",
        "requires_verification": [],
        "original": json.loads(json.dumps(fields)),
        "correction": None,
    }

    critical = []
    for key in ("bp", "spo2", "pulse", "respiratory_rate"):
        if key in fields:
            critical.append(key)
            event["verification_status"] = "pending_verification"
            event["requires_verification"].append({
                "field": key,
                "value": fields[key],
                "status": "pending",
            })

    if "age" in fields:
        case["patient"]["age"] = fields["age"]
    if "gender" in fields:
        case["patient"]["gender"] = fields["gender"]
    if "incident_type" in fields:
        case["incident"]["type"] = fields["incident_type"]
    if "incident_location" in fields:
        case["incident"]["location"] = fields["incident_location"]
    if "eta_minutes" in fields:
        case["eta_minutes"] = fields["eta_minutes"]
    if "conditions" in fields:
        for condition in fields["conditions"]:
            if condition not in case["conditions"]:
                case["conditions"].append(condition)
    if "procedures" in fields:
        for procedure in fields["procedures"]:
            if procedure not in case["procedures"]:
                case["procedures"].append(procedure)
    if "medications" in fields:
        case["medications"].extend(fields["medications"])

    vital_snapshot = {}
    for key in ("bp", "pulse", "spo2", "respiratory_rate"):
        if key in fields:
            vital_snapshot[key] = fields[key]
            case["vitals"][key] = {"value": fields[key], "status": "pending" if key in critical else "confirmed", "updated_at": now}
    if vital_snapshot:
        case["vital_history"].append({"timestamp": now, **vital_snapshot})

    case["observations"].append({
        "timestamp": now,
        "text": parsed["text"],
        "status": event["verification_status"],
    })
    case["pipeline_stage"] = "Report synchronized"
    save_case(case)
    with db() as conn:
        conn.execute(
            "INSERT INTO events(id,case_id,data,created_at) VALUES(?,?,?,?)",
            (event_id, case_id, json.dumps(event), now),
        )
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_updated", "case": result})
    return {"case": result, "event": event, "critical_values": critical}


@app.post("/api/cases/{case_id}/verify")
async def verify_event(case_id: str, payload: VerificationInput):
    case = load_case(case_id)
    events = event_list(case_id)
    target = next((event for event in events if event["id"] == payload.event_id), None)
    if not target:
        raise HTTPException(404, "Event not found")
    field_value = payload.confirmed_value
    target["correction"] = field_value
    target["verification_status"] = "confirmed"
    target["requires_verification"] = []
    target["correction"] = {
        "action": payload.action,
        "value": field_value,
        "timestamp": utc_now(),
    }
    with db() as conn:
        conn.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(target), payload.event_id))

    correction_field = next((item["field"] for item in target["extracted"].items() if False), None)
    for req in target.get("requires_verification", []):
        pass

    field = payload.field
    if not field:
        for requirement in target.get("correction", {}).get("requires_verification", []):
            field = requirement.get("field")
    if field:
        normalized_key = {"oxygen saturation": "spo2", "spo₂": "spo2", "heart rate": "pulse"}.get(field.lower(), field)
        case["vitals"][normalized_key] = {
            "value": payload.confirmed_value,
            "status": "corrected" if payload.action == "correction" else "confirmed",
            "updated_at": utc_now(),
        }
        if case["vital_history"]:
            case["vital_history"][-1][normalized_key] = payload.confirmed_value

    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_updated", "case": result})
    return result


@app.post("/api/cases/{case_id}/corrections")
async def add_correction(case_id: str, payload: CorrectionInput):
    case = load_case(case_id)
    now = utc_now()
    correction = {
        "field": payload.field,
        "value": payload.value,
        "note": payload.note,
        "source": payload.source,
        "timestamp": now,
    }
    case["corrections"].append(correction)
    field_key = payload.field.lower()
    if field_key in ("age", "gender", "patient id"):
        key = {"patient id": "patient_id"}.get(field_key, field_key)
        case["patient"][key] = payload.value
    vital_key = {
        "bp": "bp", "blood pressure": "bp",
        "pulse": "pulse", "heart rate": "pulse", "hr": "pulse",
        "spo2": "spo2", "spo₂": "spo2", "oxygen saturation": "spo2",
        "respiratory rate": "respiratory_rate", "rr": "respiratory_rate",
    }.get(field_key)
    if vital_key:
        case["vitals"][vital_key] = {"value": payload.value, "status": "corrected", "updated_at": now}
        case["vital_history"].append({"timestamp": now, vital_key: payload.value})

    event_id = f"CORR-{uuid.uuid4().hex[:12]}"
    event = {
        "id": event_id,
        "case_id": case_id,
        "timestamp": now,
        "source_transcript": payload.note or f"Manual correction: {payload.field}",
        "source": payload.source,
        "language": None,
        "transcript_id": payload.transcript_id or event_id,
        "extracted": {payload.field: payload.value},
        "verification_status": "confirmed",
        "requires_verification": [],
        "original": None,
        "correction": {"action": "correction", "value": payload.value, "timestamp": now},
    }
    with db() as conn:
        conn.execute(
            "INSERT INTO events(id,case_id,data,created_at) VALUES(?,?,?,?)",
            (event_id, case_id, json.dumps(event), now),
        )
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "correction", "case": result})
    return result


@app.post("/api/cases/{case_id}/acknowledge")
async def acknowledge(case_id: str):
    case = load_case(case_id)
    case["handover_status"] = "Acknowledged"
    case["acknowledged_at"] = utc_now()
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "acknowledged", "case": result})
    return result


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(ws)
