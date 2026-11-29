import asyncio
import logging
import json
import os
import re
import sqlite3
import hashlib
import math
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

def database_path() -> Path:
    path = Path(os.getenv("DATABASE_PATH", "/app/data/pukarsaarthi.db"))
    legacy_path = path.with_name("pulselink.db")
    if path.name.casefold() != "pukarsaarthi.db" or path.exists() or not legacy_path.is_file():
        return path

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        source = sqlite3.connect(legacy_path)
        destination = sqlite3.connect(temporary_path)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        if not path.exists():
            os.replace(temporary_path, path)
            logging.info("Migrated legacy database from %s to %s", legacy_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    return path


def configured_allowed_origins() -> list[str]:
    configured = os.getenv("ALLOWED_ORIGINS")
    if configured is None:
        return [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
        ]
    origins = [origin.strip().rstrip("/") for origin in configured.split(",") if origin.strip()]
    if "*" in origins:
        raise ValueError("ALLOWED_ORIGINS must list explicit origins; wildcard CORS is not supported.")
    return origins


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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY
        )
    """)
    backfill_assignments = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name='ambulance_assignment_backfill'"
    ).fetchone() is None
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ambulance_assignments (
            ambulance_id TEXT NOT NULL,
            case_id TEXT NOT NULL UNIQUE,
            assigned_at TEXT NOT NULL,
            FOREIGN KEY(case_id) REFERENCES cases(id)
        )
    """)
    assignment_schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='ambulance_assignments'"
    ).fetchone()
    if assignment_schema and "ambulance_id TEXT PRIMARY KEY" in assignment_schema["sql"]:
        conn.execute("ALTER TABLE ambulance_assignments RENAME TO ambulance_assignments_legacy")
        conn.execute("""
            CREATE TABLE ambulance_assignments (
                ambulance_id TEXT NOT NULL,
                case_id TEXT NOT NULL UNIQUE,
                assigned_at TEXT NOT NULL,
                FOREIGN KEY(case_id) REFERENCES cases(id)
            )
        """)
        conn.execute("""
            INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at)
            SELECT ambulance_id,case_id,assigned_at FROM ambulance_assignments_legacy
        """)
        conn.execute("DROP TABLE ambulance_assignments_legacy")
    if backfill_assignments:
        rows = conn.execute("SELECT id,data FROM cases").fetchall()
        for row in rows:
            case = json.loads(row["data"])
            ambulance_id = case.get("ambulance_id")
            if not ambulance_id or case.get("closed_at"):
                continue
            conn.execute(
                "INSERT OR IGNORE INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
                (
                    str(ambulance_id).strip().upper(),
                    row["id"],
                    case.get("created_at") or case.get("updated_at") or utc_now(),
                ),
            )
        conn.execute(
            "INSERT INTO schema_migrations(name) VALUES('ambulance_assignment_backfill')"
        )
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

app = FastAPI(title="PukarSaarthi Handover API", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_allowed_origins(),
    allow_credentials=False,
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
transcript_locks: dict[str, asyncio.Lock] = {}


def case_lock(case_id: str) -> asyncio.Lock:
    lock = transcript_locks.get(case_id)
    if lock is None:
        lock = asyncio.Lock()
        transcript_locks[case_id] = lock
    return lock


def configured_float(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if math.isfinite(value) else None
    except ValueError:
        return None


def calculate_route_estimate(latitude: float, longitude: float) -> tuple[Optional[float], Optional[int]]:
    hospital_lat = configured_float("HOSPITAL_LATITUDE")
    hospital_lon = configured_float("HOSPITAL_LONGITUDE")
    if hospital_lat is None or hospital_lon is None:
        return None, None
    if not (-90 <= hospital_lat <= 90 and -180 <= hospital_lon <= 180):
        return None, None
    radius_km = 6371.0
    lat1, lat2 = math.radians(latitude), math.radians(hospital_lat)
    delta_lat = math.radians(hospital_lat - latitude)
    delta_lon = math.radians(hospital_lon - longitude)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    distance_km = 2 * radius_km * math.asin(math.sqrt(min(1.0, a)))
    average_speed = configured_float("AVERAGE_TRAVEL_SPEED_KMH") or 30.0
    if average_speed <= 0 or average_speed > 200:
        average_speed = 30.0
    eta_minutes = math.ceil(distance_km / average_speed * 60) if distance_km else 0
    return round(distance_km, 1), eta_minutes


class CaseCreate(BaseModel):
    ambulance_id: str = Field(min_length=1, max_length=64)
    ambulance_type: str = "ALS"
    patient_name: Optional[str] = None
    age: Optional[int] = Field(default=None, ge=0, le=120)
    gender: Optional[str] = None
    patient_id: Optional[str] = None
    incident_type: Optional[str] = None
    incident_location: Optional[str] = None
    destination: Optional[str] = None
    paramedic_name: Optional[str] = None
    estimated_distance_km: Optional[float] = Field(default=None, ge=0, le=5000)
    estimated_arrival_minutes: Optional[int] = Field(default=None, ge=0, le=1440)

    @field_validator("ambulance_id")
    @classmethod
    def normalize_ambulance_id(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("Ambulance number is required")
        return normalized

    @field_validator("patient_id")
    @classmethod
    def normalize_patient_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @field_validator("patient_name")
    @classmethod
    def normalize_patient_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = clean_text(value)
        return normalized or None


class TranscriptInput(BaseModel):
    transcript: str
    source: Literal["browser", "wispr", "manual", "demo"] = "wispr"
    transcript_id: Optional[str] = None
    language: Optional[str] = None
    clarification_request_id: Optional[str] = None


class ClarificationInput(BaseModel):
    field: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)


class VerificationInput(BaseModel):
    event_id: str
    confirmed_value: str
    action: Literal["confirm", "correction"] = "confirm"
    field: Optional[str] = None


class CorrectionInput(BaseModel):
    field: str
    value: str
    note: Optional[str] = None
    source: str = "manual"
    transcript_id: Optional[str] = None


class DemoInitInput(BaseModel):
    reset: bool = True


class LocationInput(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class GeminiDemographics(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    patient_id: Optional[str] = None


class GeminiVitals(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bp: Optional[str] = None
    systolic: Optional[int] = None
    diastolic: Optional[int] = None
    pulse: Optional[int] = None
    spo2: Optional[int] = None
    respiratory_rate: Optional[int] = None
    temperature: Optional[float] = None
    blood_glucose: Optional[float] = None
    gcs: Optional[int] = None
    blood_type: Optional[str] = None


class GeminiIncidentDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    incident_type: Optional[str] = None
    mechanism: Optional[str] = None
    incident_time: Optional[str] = None
    location: Optional[str] = None


class GeminiMedication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    dosage: Optional[str] = None
    uncertain: bool = False
    qualification: Optional[str] = None
    status: Literal["reported", "pending_verification", "as_indicated", "administered"] = "reported"


class GeminiIntervention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    status: Literal["performed", "established", "ongoing", "not_performed", "reported"]
    details: Optional[str] = None


class GeminiHandoverItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str
    status: Literal["notified", "activated", "standby", "awaiting", "instruction", "reported"]


class GeminiFieldAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Optional[str] = None
    field_name: Optional[str] = None
    value: str
    unit: Optional[str] = None
    source_text: Optional[str] = None
    source_transcript: Optional[str] = None
    information_type: Optional[str] = None
    verification_status: Literal[
        "REPORTED", "PENDING_VERIFICATION", "CONFIRMED", "CORRECTED",
    ] = "REPORTED"
    certainty: Optional[Literal["explicit", "ambiguous", "conflicting", "implausible"]] = None
    action: Literal["UPDATE", "CONFIRM", "IGNORE"]


class GeminiMedicalExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patient_demographics: GeminiDemographics = Field(default_factory=GeminiDemographics)
    reported_symptoms: list[str] = Field(default_factory=list)
    reported_injuries: list[str] = Field(default_factory=list)
    reported_conditions: list[str] = Field(default_factory=list)
    clinical_categories: list[str] = Field(default_factory=list)
    clinical_context: list[str] = Field(default_factory=list)
    suspected_conditions: list[str] = Field(default_factory=list)
    confirmed_diagnoses: list[str] = Field(default_factory=list)
    vitals: GeminiVitals = Field(default_factory=GeminiVitals)
    eta_minutes: Optional[int] = None
    field_assessments: list[GeminiFieldAssessment] = Field(default_factory=list)
    medications_mentioned: list[GeminiMedication] = Field(default_factory=list)
    procedures_performed: list[str] = Field(default_factory=list)
    interventions: list[GeminiIntervention] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)
    handover_notes: list[str] = Field(default_factory=list)
    hospital_handover_items: list[GeminiHandoverItem] = Field(default_factory=list)
    patient_status: Optional[str] = None
    incident_details: GeminiIncidentDetails = Field(default_factory=GeminiIncidentDetails)
    missing_information: list[str] = Field(default_factory=list)
    uncertain_fields: list[str] = Field(default_factory=list)
    changes_detected: list[str] = Field(default_factory=list)
    uncertain_values: dict[str, str | int] = Field(default_factory=dict, exclude=True)


def clean_text(value):
    return re.sub(r"\s+", " ", value).strip()


def match_is_negated(transcript: str, match: re.Match) -> bool:
    prefix = re.split(r"[.!?;]", transcript[max(0, match.start() - 60):match.start()])[-1]
    suffix = transcript[match.end():match.end() + 36]
    negations = list(re.finditer(
        r"\b(?:no|not|never|deny|denies|denied|without|negative for|ruled out|absence of)\b",
        prefix,
    ))
    return bool(
        negations
        and len(re.findall(r"\w+", prefix[negations[-1].end():])) <= 4
        or re.match(r"\s*(?:is\s+)?(?:not present|absent|denied|ruled out|not reported)\b", suffix)
    )


def explicitly_reported(transcript: str, phrase: str) -> bool:
    normalized = clean_text(transcript).lower()
    expression = re.escape(phrase.lower()).replace(r"\ ", r"\s+")
    return any(
        not match_is_negated(normalized, match)
        for match in re.finditer(rf"(?<!\w){expression}(?!\w)", normalized)
    )


def clinically_supported(transcript: str, concept: str) -> bool:
    aliases = {
        "hypotension": ("hypotension", "hypotensive", "low blood pressure"),
        "cardiac arrest": ("cardiac arrest", "in cardiac arrest"),
        "penetrating abdominal trauma": ("penetrating abdominal trauma",),
        "penetrating chest trauma": ("penetrating chest trauma", "penetrating thoracic trauma"),
        "cpr (in progress)": ("cpr in progress", "cpr ongoing"),
        "defibrillation": ("defibrillation", "shock delivered", "shocks delivered"),
        "or preparation requested": ("or prepped", "or prepared", "operating room prepped", "operating room prepared"),
    }
    normalized = clean_text(concept).casefold()
    supported_phrases = aliases.get(normalized, (concept,))
    if normalized.startswith("defibrillation"):
        supported_phrases += ("shock delivered", "shocks delivered")
    return any(
        explicitly_reported(transcript, phrase)
        for phrase in supported_phrases
    )


def procedure_match_key(procedure: str) -> str:
    return re.sub(r"\W+", " ", clean_text(procedure).casefold()).strip()


def explicitly_confirmed_diagnosis(transcript: str, diagnosis: str) -> bool:
    expression = re.escape(clean_text(diagnosis).lower()).replace(r"\ ", r"\s+")
    patterns = (
        rf"\bdiagnosed(?:\s+(?:the\s+)?patient)?\s+(?:with|as)\s+{expression}\b",
        rf"\bdiagnosis\s+(?:of|:)\s+{expression}\b",
        rf"\bconfirmed\s+(?:diagnosis\s+(?:of|:)\s*|as\s+){expression}\b",
    )
    normalized = clean_text(transcript).lower()
    for pattern in patterns:
        for match in re.finditer(pattern, normalized):
            if match_is_negated(normalized, match) or re.search(
                r"\b(?:possible|possibly|suspected|maybe|excluded)\b",
                normalized[max(0, match.start() - 40):match.start()],
            ):
                continue
            return True
    return False


def extract_bp_readings(transcript: str) -> list[str]:
    low = clean_text(transcript).lower()
    matches = []
    standard = re.compile(
        r"(?:(?:systolic|diastolic)\s+)?(?:blood pressure|\bbp\b|\bpressure\b)\s*"
        r"(?:(?:is|was|at|of|to|has\s+dropped\s+to|dropped\s+to)\s*)?"
        r"(?:[\s,.;:-]+(?:it\s+is|now(?:\s+is)?|currently(?:\s+is)?|reading\s+is)\s*)?"
        r"(\d{2,3})\s*(?:/|over|by)\s*(\d{2,3})"
    )
    upper_lower_patterns = (
        r"\bupper(?:\s+body)?\s+(?:blood\s+pressure|bp|number|reading)\s*"
        r"(?:is|was|at|of|:)?\s*(\d{2,3})\b.{0,30}?\blower(?:\s+body)?"
        r"(?:\s+(?:blood\s+pressure|bp|number|reading))?\s*(?:is|was|at|of|:)?\s*(\d{2,3})\b",
        r"\b(?:blood pressure|\bbp\b)\s+(?:is\s+)?upper(?:\s+body)?"
        r"\s*(?:number|reading)?\s*(\d{2,3})\b.{0,30}?\blower(?:\s+body)?"
        r"\s*(?:number|reading)?\s*(\d{2,3})\b",
    )
    for match in standard.finditer(low):
        if not match_is_negated(low, match):
            matches.append((match.start(), f"{match.group(1)}/{match.group(2)}"))
    for pattern in upper_lower_patterns:
        for match in re.finditer(pattern, low):
            if not match_is_negated(low, match):
                matches.append((match.start(), f"{match.group(1)}/{match.group(2)}"))
    spoken_pair = re.compile(
        r"(?:blood pressure|\bbp\b|\bpressure\b)\s*"
        r"(?:(?:is|was|at|reading is)\s*)?"
        r"(\d{2,3})\s+(\d{2,3})\b"
    )
    for match in spoken_pair.finditer(low):
        if not match_is_negated(low, match):
            matches.append((match.start(), f"{match.group(1)}/{match.group(2)}"))
    return list(dict.fromkeys(value for _, value in sorted(matches)))


def extract_incomplete_bp_candidate(transcript: str) -> Optional[str]:
    low = clean_text(transcript).lower()
    if extract_bp_readings(low):
        return None
    match = re.search(
        r"(?:blood pressure|\bbp\b|\bpressure\b)\s*"
        r"(?:(?:is|was|at|to|reading is)\s*)?(\d{2,3})"
        r"(?!\s*(?:/|over|by)\s*\d{2,3})",
        low,
    )
    return match.group(1) if match and not match_is_negated(low, match) else None


def valid_bp_value(value: str) -> bool:
    match = re.fullmatch(r"\s*(\d{2,3})\s*/\s*(\d{2,3})\s*", str(value))
    return bool(match and (
        30 <= int(match.group(1)) <= 300
        and 20 <= int(match.group(2)) <= 200
        and int(match.group(1)) > int(match.group(2))
    ))


def extract_eta_candidate(transcript: str) -> Optional[int]:
    words = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
        "thirty": 30,
    }
    match = re.search(
        r"\beta\s*(?:is|of|:)?\s*"
        r"(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"eleven|twelve|fifteen|twenty|thirty)\s*(?:minutes?|mins?)\b",
        clean_text(transcript),
        flags=re.IGNORECASE,
    )
    if not match:
        match = re.search(
        r"\b(?:(?:eta|we are|we're|about|approximately)\s+)?"
        r"(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"eleven|twelve|fifteen|twenty|thirty)\s*(?:minutes?|mins?)\s*(?:away|from)\b",
        clean_text(transcript),
        flags=re.IGNORECASE,
        )
    if not match:
        return None
    value = match.group(1).casefold()
    return words.get(value, int(value) if value.isdigit() else None)


def extract_numeric_vital_candidates(transcript: str, field: str) -> list[int]:
    labels = {
        "pulse": r"(?:pulse|heart\s+rate|\bhr\b)",
        "spo2": r"(?:oxygen\s+saturation|\bspo2\b|o2\s+sat|saturation)",
        "respiratory_rate": r"(?:respiratory\s+rate|\brr\b|breathing\s+rate)",
    }
    candidates = []
    low = clean_text(transcript).lower().replace("₂", "2")
    pattern = re.compile(labels[field] + r"\D{0,16}(\d{1,3})")
    for match in pattern.finditer(low):
        if not match_is_negated(low, match):
            candidates.append(int(match.group(1)))
    return candidates


def normalize_extraction_field(field: str) -> str:
    normalized = clean_text(field).casefold().replace(" ", "_")
    return {
        "blood_pressure": "bp",
        "systolic_pressure": "systolic",
        "diastolic_pressure": "diastolic",
        "blood_group": "blood_type",
        "temp": "temperature",
        "temperature_c": "temperature",
        "glucose": "blood_glucose",
        "blood_sugar": "blood_glucose",
        "gcs_score": "gcs",
        "incident_mechanism": "incident_mechanism",
        "oxygen_saturation": "spo2",
        "spo₂": "spo2",
        "heart_rate": "pulse",
        "hr": "pulse",
        "rr": "respiratory_rate",
        "symptoms": "reported_symptoms",
        "injuries": "reported_injuries",
        "procedures_performed": "procedures",
        "medications_mentioned": "medications",
        "estimated_arrival_minutes": "eta_minutes",
        "eta": "eta_minutes",
        "name": "patient_name",
        "identifier": "patient_id",
        "incident_details.incident_type": "incident_type",
        "incident_details.incident_time": "incident_time",
        "incident_details.location": "incident_location",
    }.get(normalized, normalized)


def verification_candidate_text(value) -> str | int:
    if isinstance(value, list):
        return "; ".join(clean_text(str(item)) for item in value if clean_text(str(item)))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, (str, int)):
        return value
    return str(value)


def extract_medical(transcript: str, existing: dict) -> dict:
    text = clean_text(transcript)
    low = text.lower().replace("₂", "2")
    extracted = {}

    age_matches = list(re.finditer(
        r"\b(\d{1,3})\s*(?:-\s*year\s*-\s*old|years?\s+old)\b"
        r"|\b(?:age(?:\s+is)?|aged)\s*:?\s*(\d{1,3})\b",
        low,
    ))
    for age_match in age_matches:
        if not match_is_negated(low, age_match):
            extracted["age"] = int(age_match.group(1) or age_match.group(2))

    name_match = re.search(
        r"\bpatient\s+name\s*(?:is|:)?\s*"
        r"([a-z][a-z'-]*(?:\s+[a-z][a-z'-]*){0,3})",
        text,
        flags=re.IGNORECASE,
    )
    if name_match and not match_is_negated(low, name_match):
        extracted["patient_name"] = clean_text(name_match.group(1))
    patient_id_match = re.search(
        r"\b(?:patient\s+(?:id|identifier)|id)\s*(?:is|:)?\s*"
        r"([a-z0-9][a-z0-9-]{1,39})\b",
        text,
        flags=re.IGNORECASE,
    )
    if patient_id_match and not match_is_negated(low, patient_id_match):
        extracted["patient_id"] = patient_id_match.group(1)

    if explicitly_reported(low, "male"):
        extracted["gender"] = "Male"
    elif explicitly_reported(low, "female"):
        extracted["gender"] = "Female"

    bp_readings = extract_bp_readings(low)
    if bp_readings:
        extracted["bp"] = bp_readings[-1]
        extracted["systolic"], extracted["diastolic"] = (
            int(value) for value in bp_readings[-1].split("/")
        )
    else:
        incomplete_bp = extract_incomplete_bp_candidate(low)
        if incomplete_bp:
            extracted["uncertain_fields"] = ["bp"]
            extracted["uncertain_values"] = {"bp": incomplete_bp}

    for key in ("pulse", "spo2", "respiratory_rate"):
        candidates = extract_numeric_vital_candidates(low, key)
        if candidates:
            extracted[key] = candidates[-1]

    temperature_match = re.search(
        r"\b(?:temperature|temp)\s*(?:is|of|:)?\s*(\d{2}(?:\.\d+)?)"
        r"\s*\u00b0?\s*(?:c|celsius)\b",
        low,
    )
    if temperature_match and not match_is_negated(low, temperature_match):
        extracted["temperature"] = float(temperature_match.group(1))

    glucose_match = re.search(
        r"\b(?:blood glucose|glucose|blood sugar|bgl)\s*(?:is|of|:)?\s*"
        r"(\d{1,4}(?:\.\d+)?)\s*(?:mg\s*/\s*dl|mg/dl|milligrams?\s+per\s+deciliter)\b",
        low,
    )
    if glucose_match and not match_is_negated(low, glucose_match):
        extracted["blood_glucose"] = float(glucose_match.group(1))

    gcs_match = re.search(r"\bgcs\s*(?:is|of|:)?\s*(\d{1,2})\s*/\s*15\b", low)
    if gcs_match and not match_is_negated(low, gcs_match):
        extracted["gcs"] = int(gcs_match.group(1))

    blood_type_match = re.search(
        r"\b(?:blood\s+(?:type|group))\s*(?:is|of|:)?\s*"
        r"(AB|A|B|O)\s*(positive|negative|pos\b|neg\b|\+|-)"
        r"(?:\s*\(\s*(?:AB|A|B|O)\s*[+-]\s*\))?",
        text,
        flags=re.IGNORECASE,
    )
    if blood_type_match and not match_is_negated(low, blood_type_match):
        group, rh = blood_type_match.groups()
        extracted["blood_type"] = group.upper() + (
            "+" if rh.casefold() in ("positive", "pos", "+") else "-"
        )
        context_start = max(
            low.rfind(".", 0, blood_type_match.start()),
            low.rfind(";", 0, blood_type_match.start()),
            low.rfind("!", 0, blood_type_match.start()),
            low.rfind("?", 0, blood_type_match.start()),
        ) + 1
        context_end_candidates = [
            index for punctuation in ".;!?"
            if (index := low.find(punctuation, blood_type_match.end())) >= 0
        ]
        context_end = min(context_end_candidates) if context_end_candidates else len(low)
        blood_type_context = low[context_start:context_end]
        if re.search(r"\b(?:pending|awaiting)\s+(?:confirmation|verification)\b", blood_type_context):
            extracted.setdefault("uncertain_fields", []).append("blood_type")
            extracted.setdefault("uncertain_values", {})["blood_type"] = extracted["blood_type"]

    penetrating_trauma = re.search(
        r"\bpenetrating\s+(abdominal|chest|thoracic)\s+trauma\b",
        text,
        flags=re.IGNORECASE,
    )
    if penetrating_trauma and not match_is_negated(low, penetrating_trauma):
        injury = clean_text(penetrating_trauma.group(0)).capitalize()
        extracted["incident_type"] = injury
        extracted["reported_injuries"] = [injury]

    if explicitly_reported(low, "motorcycle collision"):
        extracted["incident_mechanism"] = "Motorcycle Collision"
    if explicitly_reported(low, "road traffic accident") or explicitly_reported(low, "rta"):
        extracted["incident_type"] = "Road Traffic Accident"
    elif extracted.get("incident_mechanism"):
        extracted["incident_type"] = "Road Traffic Accident"

    if not extracted.get("incident_type"):
        if any(explicitly_reported(low, term) for term in ("road accident", "car accident", "collision", "rta")):
            extracted["incident_type"] = "Road accident"
        elif any(explicitly_reported(low, term) for term in ("cardiac emergency", "heart attack", "cardiac arrest")):
            extracted["incident_type"] = "Cardiac emergency"
        elif explicitly_reported(low, "stroke"):
            extracted["incident_type"] = "Stroke"
        elif any(explicitly_reported(low, term) for term in ("fever", "respiratory distress", "pediatric emergency")):
            extracted["incident_type"] = "Pediatric emergency"

    if explicitly_reported(low, "cardiac arrest"):
        extracted["reported_conditions"] = ["Cardiac arrest"]
    if any(explicitly_reported(low, term) for term in ("hypotensive", "hypotension", "low blood pressure")):
        extracted.setdefault("conditions", []).append("Hypotension")

    location_match = re.search(
        r"\blocation\b\s*(?:is|:)?\s+([a-z][a-z0-9 ,_-]{2,40}?)(?:\.|,|$)",
        text,
        flags=re.IGNORECASE,
    )
    if not location_match:
        location_match = re.search(
            r"\b(?:at|from)\s+(?!location\b)([a-z][a-z0-9 ,_-]{2,40}?)(?:\.|,|$)",
            text,
            flags=re.IGNORECASE,
        )
    if location_match:
        candidate = location_match.group(1).strip()
        if len(candidate) < 45 and candidate.casefold() != "bay" and not re.search(r"\b(bp|patient|oxygen|pulse)\b", candidate):
            extracted["incident_location"] = candidate
    incident_time_match = re.search(
        r"\b(?:incident|accident)\s+(?:occurred\s+)?(?:at|around)\s+"
        r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\b",
        low,
    )
    if incident_time_match:
        extracted["incident_time"] = clean_text(incident_time_match.group(1))

    procedures = []
    interventions = []
    if any(explicitly_reported(low, phrase) for phrase in (
        "oxygen administered", "oxygen given", "started oxygen", "o2 administered",
    )) or re.search(r"\boxygen\s+(?:therapy|administration)\b", low):
        procedures.append("Oxygen administration")
        interventions.append({"name": "Oxygen administration", "status": "performed"})
    if any(explicitly_reported(low, phrase) for phrase in (
        "cervical spine immobilisation", "cervical spine immobilization",
        "c-spine immobilisation", "c-spine immobilization", "cervical collar applied",
    )):
        procedures.append("Cervical spine immobilisation")
        interventions.append({"name": "Cervical spine immobilisation", "status": "performed"})
    if re.search(r"\biv\s+(?:access|line)\s+(?:is\s+)?(?:established|secured|in place)\b", low) or (
        re.search(r"\bprocedures?\s+(?:performed|include)\b", low)
        and explicitly_reported(low, "iv access")
    ):
        procedures.append("IV access")
        interventions.append({"name": "IV access", "status": "established"})
    if any(explicitly_reported(low, phrase) for phrase in (
        "bleeding control", "control the bleeding", "controlling the bleeding",
        "controlled the bleeding", "pressure dressing",
    )):
        procedures.append("Bleeding control")
        interventions.append({"name": "Bleeding control", "status": "performed"})
    if any(explicitly_reported(low, phrase) for phrase in (
        "airway management", "intubated", "suction", "suctioned",
    )):
        procedures.append("Airway management")
        interventions.append({"name": "Airway management", "status": "performed"})
    if re.search(r"\bcontinuous\s+monitoring\b", low):
        procedures.append("Continuous monitoring")
        interventions.append({"name": "Continuous monitoring", "status": "ongoing"})
    if re.search(r"\bcpr\s+(?:was\s+)?not\s+performed\b", low):
        procedures.append("CPR (not performed)")
        interventions.append({"name": "CPR", "status": "not_performed"})
    if explicitly_reported(low, "cpr in progress") or explicitly_reported(low, "cpr ongoing"):
        procedures.append("CPR (in progress)")
        interventions.append({"name": "CPR", "status": "ongoing"})
    zero_shocks = re.search(
        r"\b(?:zero|0|no)\s+(?:defibrillation\s+)?shocks?\s+(?:have\s+been\s+)?delivered\b",
        low,
    )
    if zero_shocks:
        procedures.append("Defibrillation (0 shocks delivered)")
        interventions.append({
            "name": "Defibrillation",
            "status": "not_performed",
            "details": "0 shocks delivered",
        })
    shock_match = re.search(
        r"\b(one|1|two|2|three|3)\s+shocks?\s+(?:was\s+)?delivered\b",
        low,
    )
    if shock_match and not match_is_negated(low, shock_match):
        number = {"one": "one", "1": "one", "two": "two", "2": "two", "three": "three", "3": "three"}[
            shock_match.group(1)
        ]
        procedures.append(f"Defibrillation ({number} shock delivered)")
        interventions.append({
            "name": "Defibrillation",
            "status": "performed",
            "details": f"{number.title()} shock delivered",
        })
    elif explicitly_reported(low, "defibrillation") or explicitly_reported(low, "shock delivered"):
        if not zero_shocks:
            procedures.append("Defibrillation")
            interventions.append({"name": "Defibrillation", "status": "performed"})
    if procedures:
        extracted["procedures"] = list(dict.fromkeys(item.casefold() for item in procedures))
        extracted["interventions"] = list({(item["name"], item["status"]): item for item in interventions}.values())

    handover_notes = []
    handover_items = []
    note_patterns = (
        (r"\breceiving hospital notified\b", "Receiving hospital notified", "notified"),
        (r"\bemergency department(?:\s+and\s+trauma\s+team)? (?:is )?activated\b", "Emergency Department activated", "activated"),
        (r"\btrauma team (?:is )?activated\b", "Trauma team activated", "activated"),
        (r"\b(?:operating room|or) (?:is )?on standby\b", "Operating room on standby", "standby"),
        (r"\bsurgical team (?:is )?awaiting arrival\b", "Surgical team awaiting arrival", "awaiting"),
        (r"\bprepare for immediate trauma assessment\b", "Immediate trauma assessment required", "instruction"),
        (r"\bblood transfusion if required\b", "Blood transfusion if required", "instruction"),
        (r"\burgent imaging (?:is )?required\b", "Urgent imaging required", "instruction"),
    )
    for pattern, note, status in note_patterns:
        if re.search(pattern, low):
            handover_notes.append(note)
            handover_items.append({"note": note, "status": status})
    if (
        re.search(r"\badditional instructions\b", low)
        and re.search(r"\burgent imaging\b", low)
        and not any(item["note"] == "Urgent imaging required" for item in handover_items)
    ):
        handover_notes.append("Urgent imaging required")
        handover_items.append({"note": "Urgent imaging required", "status": "instruction"})
    ong_match = re.search(r"\bONG\s+waiting\s+at\s+bay\b", text, flags=re.IGNORECASE)
    if ong_match:
        handover_notes.append(ong_match.group(0))
        handover_items.append({"note": ong_match.group(0), "status": "awaiting"})
    if re.search(r"\b(?:or|operating room)\s+(?:is\s+)?(?:prepped|prepared|ready)\b", low):
        handover_notes.append("OR preparation requested")
        handover_items.append({"note": "OR preparation requested", "status": "instruction"})
    if handover_notes:
        extracted["handover_notes"] = list(dict.fromkeys(handover_notes))
        extracted["hospital_handover_items"] = handover_items

    patient_status_match = re.search(
        r"\bpatient\s+status\s*:\s*(critical\s+and\s+unstable)\b",
        text,
        flags=re.IGNORECASE,
    )
    if patient_status_match:
        extracted["patient_status"] = clean_text(patient_status_match.group(1)).upper()
    elif re.search(r"\bpatient\s+is\s+(?:unconscious\s+and\s+)?critically\s+unstable\b", low):
        extracted["patient_status"] = "CRITICAL AND UNSTABLE"


    medication_pattern = re.compile(
        r"\b(?:medication|drug|given|administered)\s+"
        r"([a-zA-Z][a-zA-Z0-9-]{1,24})"
        r"(?:\s+(\d+(?:\.\d+)?\s*(?:mg|mcg|ml|units))\b)?"
    )
    for med_match in medication_pattern.finditer(low):
        name = med_match.group(1).strip()
        if (
            name.casefold() not in ("and", "the", "to", "oxygen", "patient")
            and not match_is_negated(low, med_match)
        ):
            extracted.setdefault("medications", []).append({
                "name": name.title(),
                "dosage": med_match.group(2) or None,
            })
    administered_dose = re.search(
        r"\b([a-zA-Z][a-zA-Z0-9-]{1,24})\s+"
        r"(\d+(?:\.\d+)?\s*(?:mg|mcg|ml|units))\s+"
        r"(?:given|administered)\b",
        low,
    )
    if administered_dose and not match_is_negated(low, administered_dose):
        name = administered_dose.group(1)
        if name.casefold() not in ("oxygen", "patient", "blood", "pressure"):
            extracted.setdefault("medications", []).append({
                "name": name.title(),
                "dosage": administered_dose.group(2),
            })
    if re.search(r"\biv\s+normal\s+saline\s+as\s+indicated\b", low):
        extracted.setdefault("medications", []).append({
            "name": "IV normal saline",
            "dosage": None,
            "qualification": "As indicated",
            "status": "as_indicated",
        })
    extracted["medications"] = list({
        clean_text(item["name"]).casefold(): item
        for item in extracted.get("medications", [])
    }.values())

    eta = extract_eta_candidate(text)
    if eta is not None:
        extracted["eta_minutes"] = eta

    symptoms = [
        item for item in (
            "chest pain", "chest discomfort", "breathlessness",
            "shortness of breath", "fever", "respiratory distress",
        )
        if explicitly_reported(low, item)
    ]
    for phrase, normalized in (
        ("severe chest pain", "Severe chest pain"),
        ("breathing difficulty", "Breathing difficulty"),
        ("difficulty breathing", "Breathing difficulty"),
        ("laboured breathing", "Breathing difficulty"),
        ("labored breathing", "Breathing difficulty"),
        ("loss of consciousness", "Loss of consciousness"),
        ("unconscious", "Loss of consciousness"),
    ):
        if explicitly_reported(low, phrase):
            symptoms.append(normalized)
    symptom_clause = re.search(
        r"\bsymptoms?\s+(?:are|include|:)\s+([^.;]+?)(?=,\s+with\b|[.;]|$)",
        text,
        flags=re.IGNORECASE,
    )
    if symptom_clause:
        symptoms.extend(
            item.casefold()
            for item in re.split(r"\s*(?:,|\band\b)\s*", symptom_clause.group(1))
            if item.strip()
        )
    symptom_labels = {
        "severe chest pain": "Severe chest pain",
        "breathing difficulty": "Breathing difficulty",
        "loss of consciousness": "Loss of consciousness",
        "chest pain": "chest pain",
        "chest discomfort": "chest discomfort",
        "shortness of breath": "shortness of breath",
        "breathlessness": "breathlessness",
    }
    symptoms = [symptom_labels.get(item.casefold(), item) for item in symptoms]
    symptoms_by_key = {item.casefold(): item for item in symptoms}
    symptoms = list(symptoms_by_key.values())
    if "severe chest pain" in symptoms_by_key:
        symptoms = [item for item in symptoms if item.casefold() != "chest pain"]
    injuries = [
        item for item in (
            "neck injury", "head injury", "active bleeding",
            "severe bleeding", "fracture",
        )
        if explicitly_reported(low, item)
    ]
    injuries.extend(extracted.get("reported_injuries", []))
    injury_patterns = (
        (r"\bsuspected\s+rib\s+fractures?\b", "Suspected rib fractures"),
        (r"\bleft\s+femur\s+fracture\b", "Left femur fracture"),
        (r"\bmultiple\s+external\s+injuries\b", "Multiple external injuries"),
    )
    for pattern, injury in injury_patterns:
        if re.search(pattern, low):
            injuries.append(injury)
    injuries = list(dict.fromkeys(injuries))
    if any("fracture" in item.casefold() and item.casefold() != "fracture" for item in injuries):
        injuries = [item for item in injuries if item.casefold() != "fracture"]
    suspected = []
    if re.search(r"\bsuspected\s+rib\s+fractures?\b", low):
        suspected.append("Suspected rib fractures")
    if re.search(r"\bsuspected\s+left\s+femur\s+fracture\b", low) or re.search(
        r"\bsuspected[^.]{0,80}\bleft\s+femur\s+fracture\b", low,
    ):
        suspected.append("Suspected left femur fracture")
    if not suspected:
        suspected = extract_explicit_suspicions(text)
    if suspected:
        extracted["suspected_conditions"] = list(dict.fromkeys(suspected))
    observations = []
    observation_patterns = (
        (r"\bpatient\s+is\s+unconscious\b", "Patient unconscious"),
        (r"\blabou?red\s+breathing\b", "Laboured breathing"),
        (r"\bweak\s+pulse\b", "Weak pulse"),
    )
    for pattern, observation in observation_patterns:
        if re.search(pattern, low):
            observations.append(observation)
    if "gcs" in extracted:
        observations.append(f"GCS: {extracted['gcs']}/15")
    if observations:
        extracted["conditions"] = list(dict.fromkeys(
            extracted.get("conditions", []) + observations
        ))
    if re.search(r"\bpatient\s+is\s+unconscious\s+and\s+critically\s+unstable\b", low):
        extracted["clinical_context"] = [
            "Suspected chest and skeletal injuries",
            "Critically unstable patient",
        ]
    extracted["reported_symptoms"] = symptoms
    extracted["reported_injuries"] = injuries
    extracted["clinical_categories"] = derive_clinical_categories(text, symptoms, injuries)
    if re.search(r"\broad traffic accident\b|\bmotorcycle collision\b", low):
        extracted["clinical_categories"] = list(dict.fromkeys(
            ["Trauma / Emergency"] + extracted["clinical_categories"]
        ))
    suspected_conditions = extracted.get("suspected_conditions", [])
    for candidate in extract_explicit_suspicions(text):
        if not any(
            candidate.casefold() in existing.casefold()
            or existing.casefold() in candidate.casefold()
            for existing in suspected_conditions
        ):
            suspected_conditions.append(candidate)
    extracted["suspected_conditions"] = list(dict.fromkeys(suspected_conditions))
    extracted["confirmed_diagnoses"] = extract_explicit_diagnoses(text)
    extracted["missing_information"] = []
    extracted.setdefault("uncertain_fields", [])
    extracted["changes_detected"] = []
    return {"text": text, "fields": extracted}


def derive_clinical_categories(transcript: str, symptoms: list[str], injuries: list[str]) -> list[str]:
    low = transcript.lower()
    categories = []
    if "chest pain" in symptoms or "chest discomfort" in symptoms:
        categories.append("Cardiac symptoms reported")
    if any(explicitly_reported(low, term) for term in (
        "cardiac arrest", "cardiac emergency", "heart attack",
    )):
        categories.append("Cardiac emergency")
    if injuries or any(
        explicitly_reported(low, term)
        for term in ("road accident", "road traffic accident", "rta", "collision", "penetrating trauma")
    ):
        categories.append("Trauma reported")
    if explicitly_reported(low, "road traffic accident") or explicitly_reported(low, "motorcycle collision"):
        categories.insert(0, "Trauma / Emergency")
    if "respiratory distress" in symptoms or "shortness of breath" in symptoms or "breathlessness" in symptoms:
        categories.append("Respiratory symptoms reported")
    if "fever" in symptoms:
        categories.append("Fever reported")
    return list(dict.fromkeys(categories))


def extract_explicit_suspicions(transcript: str) -> list[str]:
    return [clean_text(match) for match in re.findall(
        r"(?:possible|suspected|maybe)\s+([A-Za-z][A-Za-z -]{1,39}?)"
        r"(?=\s+(?:is|was|were|has|have|had|reported|not|but|however|and)\b|[,.!?;]|$)",
        transcript,
        flags=re.IGNORECASE,
    )]


def extract_explicit_diagnoses(transcript: str) -> list[str]:
    matches = re.findall(
        r"(?:diagnosed(?:\s+(?:the\s+)?patient)?\s+(?:with|as)|diagnosis of|confirmed diagnosis of)\s+([A-Za-z][A-Za-z -]{2,40})",
        transcript,
        flags=re.IGNORECASE,
    )
    return [
        diagnosis for diagnosis in (
            clean_text(match).rstrip(".,") for match in matches
        )
        if explicitly_confirmed_diagnosis(transcript, diagnosis)
    ]


GEMINI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "patient_demographics": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING"},
                "age": {"type": "INTEGER"},
                "gender": {"type": "STRING"},
                "patient_id": {"type": "STRING"},
            },
        },
        "reported_symptoms": {"type": "ARRAY", "items": {"type": "STRING"}},
        "reported_injuries": {"type": "ARRAY", "items": {"type": "STRING"}},
        "reported_conditions": {"type": "ARRAY", "items": {"type": "STRING"}},
        "clinical_categories": {"type": "ARRAY", "items": {"type": "STRING"}},
        "clinical_context": {"type": "ARRAY", "items": {"type": "STRING"}},
        "suspected_conditions": {"type": "ARRAY", "items": {"type": "STRING"}},
        "confirmed_diagnoses": {"type": "ARRAY", "items": {"type": "STRING"}},
        "vitals": {
            "type": "OBJECT",
            "properties": {
                "bp": {"type": "STRING"},
                "systolic": {"type": "INTEGER"},
                "diastolic": {"type": "INTEGER"},
                "pulse": {"type": "INTEGER"},
                "spo2": {"type": "INTEGER"},
                "respiratory_rate": {"type": "INTEGER"},
                "temperature": {"type": "NUMBER"},
                "blood_glucose": {"type": "NUMBER"},
                "gcs": {"type": "INTEGER"},
                "blood_type": {"type": "STRING"},
            },
        },
        "eta_minutes": {"type": "INTEGER"},
        "field_assessments": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "field": {"type": "STRING"},
                    "value": {"type": "STRING"},
                    "unit": {"type": "STRING"},
                    "source_text": {"type": "STRING"},
                    "certainty": {
                        "type": "STRING",
                        "enum": ["explicit", "ambiguous", "conflicting", "implausible"],
                    },
                    "field_name": {"type": "STRING"},
                    "source_transcript": {"type": "STRING"},
                    "information_type": {"type": "STRING"},
                    "verification_status": {
                        "type": "STRING",
                        "enum": ["REPORTED", "PENDING_VERIFICATION", "CONFIRMED", "CORRECTED"],
                    },
                    "action": {"type": "STRING", "enum": ["UPDATE", "CONFIRM", "IGNORE"]},
                },
                "required": [
                    "field_name", "value", "unit", "source_transcript",
                    "information_type", "verification_status", "action",
                ],
            },
        },
        "medications_mentioned": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "dosage": {"type": "STRING"},
                    "uncertain": {"type": "BOOLEAN"},
                    "qualification": {"type": "STRING"},
                    "status": {
                        "type": "STRING",
                        "enum": ["reported", "pending_verification", "as_indicated", "administered"],
                    },
                },
                "required": ["name", "uncertain"],
            },
        },
        "procedures_performed": {"type": "ARRAY", "items": {"type": "STRING"}},
        "interventions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "status": {"type": "STRING", "enum": [
                        "performed", "established", "ongoing", "not_performed", "reported",
                    ]},
                    "details": {"type": "STRING"},
                },
                "required": ["name", "status"],
            },
        },
        "observations": {"type": "ARRAY", "items": {"type": "STRING"}},
        "handover_notes": {"type": "ARRAY", "items": {"type": "STRING"}},
        "hospital_handover_items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "note": {"type": "STRING"},
                    "status": {"type": "STRING", "enum": [
                        "notified", "activated", "standby", "awaiting", "instruction", "reported",
                    ]},
                },
                "required": ["note", "status"],
            },
        },
        "patient_status": {"type": "STRING"},
        "incident_details": {
            "type": "OBJECT",
            "properties": {
                "incident_type": {"type": "STRING"},
                "mechanism": {"type": "STRING"},
                "incident_time": {"type": "STRING"},
                "location": {"type": "STRING"},
            },
        },
        "missing_information": {"type": "ARRAY", "items": {"type": "STRING"}},
        "uncertain_fields": {"type": "ARRAY", "items": {"type": "STRING"}},
        "changes_detected": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": [
        "patient_demographics", "reported_symptoms", "reported_injuries", "reported_conditions",
        "clinical_categories", "clinical_context", "suspected_conditions", "confirmed_diagnoses",
        "vitals", "medications_mentioned", "procedures_performed", "observations",
        "interventions", "handover_notes", "hospital_handover_items", "patient_status",
        "incident_details", "missing_information", "uncertain_fields", "changes_detected",
        "field_assessments",
    ],
}


def gemini_extract(transcript: str, existing: dict) -> tuple[GeminiMedicalExtraction, list[str]]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Gemini API key is not configured")
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='-._')}:generateContent"
    context = {
        "patient": existing.get("patient", {}),
        "incident": existing.get("incident", {}),
        "vitals": existing.get("vitals", {}),
        "reported_symptoms": existing.get("reported_symptoms", []),
        "reported_injuries": existing.get("reported_injuries", []),
        "conditions": existing.get("conditions", []),
        "procedures": existing.get("procedures", []),
        "medications": existing.get("medications", []),
    }
    instruction = (
        "Extract only facts explicitly stated in the NEW TRANSCRIPT. This is a clinical "
        "handover documentation task, not diagnosis or treatment advice. Do not infer or "
        "recommend treatment. Use concise clinical concepts, not whole sentences. Keep symptoms "
        "as reported symptoms, explicit conditions such as cardiac arrest in reported_conditions, "
        "and signs such as hypotension in observations; do not copy a condition into symptoms. "
        "Add a suspected condition "
        "only when the speaker explicitly says possible, suspected, or equivalent; add a "
        "confirmed diagnosis only when the speaker explicitly states it was diagnosed or "
        "confirmed. Omit unknown values; never guess. Return only newly identified or changed "
        "fields, including patient name and patient ID. Existing context is only to recognize changes; never repeat or overwrite "
        "unmentioned facts. Preserve uncertainty in uncertain_fields. Do not convert a "
        "paramedic's report into clinician confirmation. Use the exact field names and types "
        "from the response schema. For every extracted item, also provide one field_assessments "
        "entry with its canonical field identifier, normalized value and unit when applicable, "
        "exact supporting transcript text, certainty (explicit, ambiguous, conflicting, or "
        "implausible), and recommended action (UPDATE, CONFIRM, or IGNORE). Use UPDATE only "
        "for clearly stated values, CONFIRM for unclear/conflicting/implausible values, and "
        "IGNORE for irrelevant or unsupported information. "
        "For blood pressure, return systolic/diastolic as `bp: "
        "\"90/40\"`; interpret upper and lower values as BP only when the transcript explicitly "
        "connects both numbers to a blood pressure reading, and also return systolic and diastolic "
        "as separate integer vital fields. Recognize medical synonyms and abbreviations from their "
        "clinical context (for example hypotensive -> observation hypotension; cardiac arrest -> "
        "Cardiac emergency category; CPR in progress and shock delivered -> procedures; penetrating "
        "abdominal trauma -> incident/injury). Record reported facts, not diagnoses or advice. "
        "Extract BP, systolic, diastolic, pulse, SpO2, respiratory rate, temperature, glucose, GCS, "
        "and blood group independently with units. Treat blood group as pending_verification only "
        "when the transcript says pending/awaiting confirmation. Keep explicitly suspected injuries "
        "in both reported injuries and suspected conditions, never confirmed diagnoses. Keep clinical "
        "observations, patient status, symptoms, and conditions separate. Preserve explicit negatives "
        "such as CPR not performed and zero shocks as intervention records with status. Distinguish "
        "performed/established/ongoing interventions from recommendations or preparations. Oxygen "
        "therapy is an intervention, not a medication. Preserve qualified fluids such as IV normal "
        "saline 'as indicated' without claiming administration. Capture each hospital notification, "
        "activation, standby, awaiting, and instruction as handover items with its status. "
        "Extract blood type only when explicitly stated. Keep hospital preparation / handover notes "
        "separate from observations, preserving unusual phrases verbatim. For uncertain_fields, use canonical "
        "schema field names such as age, bp, spo2, pulse, respiratory_rate, medications, or "
        "reported_symptoms, and include a candidate value only when one was actually stated."
    )
    request_body = {
        "systemInstruction": {"parts": [{"text": instruction}]},
        "contents": [{
            "role": "user",
            "parts": [{"text": json.dumps({
                "existing_context": context,
                "new_transcript": transcript,
            }, ensure_ascii=False)}],
        }],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
            "temperature": 0.1,
        },
    }
    request = Request(
        url,
        data=json.dumps(request_body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urlopen(
            request,
            timeout=float(os.getenv("GEMINI_TIMEOUT_SECONDS", "12")),
        ) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"Gemini returned HTTP {exc.code}") from exc
    except (TimeoutError, URLError) as exc:
        raise RuntimeError("Gemini network request failed") from exc
    try:
        response_text = response_data["candidates"][0]["content"]["parts"][0]["text"]
        extracted = GeminiMedicalExtraction.model_validate_json(response_text)
    except (KeyError, IndexError, TypeError, ValidationError, json.JSONDecodeError) as exc:
        raise RuntimeError("Gemini response failed structured validation") from exc
    return extracted, validate_gemini_facts(extracted, transcript)


def validate_gemini_facts(data: GeminiMedicalExtraction, transcript: str) -> list[str]:
    low = transcript.lower()
    uncertain = {normalize_extraction_field(field) for field in data.uncertain_fields}
    uncertain_values = data.uncertain_values
    local_candidates = extract_medical(transcript, {})["fields"]
    symptom_terms = {
        "chest pain": ("chest pain",),
        "chest discomfort": ("chest discomfort", "chest pain"),
        "breathlessness": ("breathlessness", "shortness of breath", "difficulty breathing"),
        "shortness of breath": ("shortness of breath", "difficulty breathing", "breathlessness"),
        "difficulty breathing": ("difficulty breathing", "shortness of breath", "breathlessness"),
        "fever": ("fever", "febrile"),
        "respiratory distress": ("respiratory distress", "difficulty breathing"),
    }
    injury_terms = {
        "neck injury": ("neck injury", "injured neck"),
        "head injury": ("head injury", "injured head"),
        "active bleeding": ("active bleeding", "bleeding"),
        "severe bleeding": ("severe bleeding", "heavy bleeding"),
        "fracture": ("fracture", "broken bone"),
    }
    data.reported_symptoms = [
        item for item in data.reported_symptoms
        if any(
            explicitly_reported(low, term)
            for term in (item.lower(), *symptom_terms.get(item.lower(), ()))
        )
    ]
    data.reported_injuries = [
        item for item in data.reported_injuries
        if any(
            explicitly_reported(low, term)
            for term in (item.lower(), *injury_terms.get(item.lower(), ()))
        ) or clinically_supported(low, item)
    ]
    data.reported_conditions = [
        item for item in data.reported_conditions
        if clinically_supported(low, item)
    ]
    for field in (
        "reported_symptoms", "reported_injuries", "reported_conditions", "suspected_conditions",
        "confirmed_diagnoses",         "procedures", "observations",
    ):
        attribute = {
            "procedures": "procedures_performed",
        }.get(field, field)
        values = getattr(data, attribute)
        if field in uncertain and values:
            uncertain_values[field] = verification_candidate_text(values)
            setattr(data, attribute, [])

    demographics = data.patient_demographics
    age_mentioned = local_candidates.get("age") == demographics.age
    if demographics.age is not None and (
        not age_mentioned or not 0 <= demographics.age <= 120 or "age" in uncertain
    ):
        if age_mentioned:
            uncertain_values["age"] = demographics.age
        data.patient_demographics.age = None
        uncertain.add("age")
    for field in ("name", "patient_id"):
        canonical_field = "patient_name" if field == "name" else field
        value = getattr(demographics, field)
        candidate = local_candidates.get(canonical_field)
        if value and (
            candidate is None
            or clean_text(value).casefold() != clean_text(str(candidate)).casefold()
            or canonical_field in uncertain
        ):
            if candidate is not None and clean_text(value).casefold() == clean_text(str(candidate)).casefold():
                uncertain_values[canonical_field] = value
            elif candidate is not None:
                uncertain_values[canonical_field] = candidate
            setattr(demographics, field, None)
            uncertain.add(canonical_field)
    if demographics.gender:
        gender = demographics.gender.lower()
        if not re.search(rf"\b{re.escape(gender)}\b", low) or "gender" in uncertain:
            if re.search(rf"\b{re.escape(gender)}\b", low):
                uncertain_values["gender"] = demographics.gender
            data.patient_demographics.gender = None
            uncertain.add("gender")

    vital_values = data.vitals
    if vital_values.bp:
        bp_readings = extract_bp_readings(transcript)
        incomplete_bp = extract_incomplete_bp_candidate(transcript)
        if (
            (not bp_readings or vital_values.bp != bp_readings[-1])
            or not valid_bp_value(vital_values.bp)
            or "bp" in uncertain
        ):
            uncertain_values["bp"] = vital_values.bp
            vital_values.bp = None
            uncertain.add("bp")
        elif incomplete_bp:
            uncertain_values["bp"] = incomplete_bp
    if vital_values.bp and valid_bp_value(vital_values.bp):
        systolic, diastolic = (int(value) for value in vital_values.bp.split("/"))
        if vital_values.systolic not in (None, systolic) or vital_values.diastolic not in (None, diastolic):
            uncertain_values["bp"] = vital_values.bp
            vital_values.bp = None
            vital_values.systolic = None
            vital_values.diastolic = None
            uncertain.add("bp")
        else:
            vital_values.systolic = systolic
            vital_values.diastolic = diastolic
    elif vital_values.systolic is not None or vital_values.diastolic is not None:
        vital_values.systolic = None
        vital_values.diastolic = None
        uncertain.add("bp")

    vital_values.blood_type = local_candidates.get("blood_type")
    if "blood_type" in local_candidates.get("uncertain_fields", []):
        uncertain.add("blood_type")
        uncertain_values["blood_type"] = vital_values.blood_type
    elif vital_values.blood_type:
        uncertain.discard("blood_type")
        uncertain_values.pop("blood_type", None)

    vital_bounds = {
        "pulse": (20, 300),
        "spo2": (1, 100),
        "respiratory_rate": (1, 100),
        "temperature": (25, 45),
        "blood_glucose": (1, 3000),
        "gcs": (3, 15),
    }
    for key, (minimum, maximum) in vital_bounds.items():
        value = getattr(vital_values, key)
        if value is None:
            continue
        candidate = local_candidates.get(key)
        mentioned = candidate is not None and value == candidate
        if not mentioned or not minimum <= value <= maximum or key in uncertain:
            uncertain_values[key] = value
            setattr(vital_values, key, None)
            uncertain.add(key)

    eta_candidate = local_candidates.get("eta_minutes")
    if data.eta_minutes is not None and (
        eta_candidate != data.eta_minutes
        or not 0 <= data.eta_minutes <= 1440
        or "eta_minutes" in uncertain
    ):
        uncertain_values["eta_minutes"] = data.eta_minutes
        data.eta_minutes = None
        uncertain.add("eta_minutes")

    for field in uncertain:
        if field in uncertain_values:
            continue
        if field in (
            "bp", "blood_type", "pulse", "spo2", "respiratory_rate", "temperature",
            "blood_glucose", "gcs", "age", "gender",
            "patient_name", "patient_id", "eta_minutes",
            "reported_symptoms", "reported_injuries", "suspected_conditions",
            "reported_conditions",
            "confirmed_diagnoses", "procedures", "observations",
            "incident_type", "incident_location", "incident_time",
        ):
            candidate_field = "conditions" if field == "observations" else field
            candidate = local_candidates.get(candidate_field)
            if candidate is None:
                candidate = local_candidates.get("uncertain_values", {}).get(field)
            if candidate is not None:
                uncertain_values[field] = verification_candidate_text(candidate)

    data.suspected_conditions = [
        item for item in data.suspected_conditions
        if clinically_supported(low, item)
    ]
    data.suspected_conditions = list(dict.fromkeys(
        data.suspected_conditions + local_candidates.get("suspected_conditions", [])
    ))
    data.confirmed_diagnoses = [
        item for item in data.confirmed_diagnoses
        if explicitly_confirmed_diagnosis(low, item)
    ]

    verified_medications = []
    for medication in data.medications_mentioned:
        medication_field = f"medication:{clean_text(medication.name).casefold()}"
        if not explicitly_reported(low, medication.name):
            continue
        if "oxygen" in medication.name.casefold():
            continue
        if re.search(r"\biv\s+normal\s+saline\s+as\s+indicated\b", low):
            medication.status = "as_indicated"
            medication.qualification = "As indicated"
        if medication.uncertain or "medications" in uncertain or (
            medication.dosage and medication.dosage.casefold() not in low
        ) or medication_field in uncertain:
            uncertain.add(medication_field)
            uncertain_values[medication_field] = (
                f"{clean_text(medication.name)}"
                + (f" {clean_text(medication.dosage)}" if medication.dosage else " (dose unclear)")
            )
            continue
        verified_medications.append(medication)
    data.medications_mentioned = verified_medications
    uncertain.discard("medications")
    procedure_evidence = {
        "oxygen administration": ("oxygen administered", "oxygen given", "started oxygen", "o2 administered"),
        "bleeding control": ("bleeding control", "controlled the bleeding", "pressure dressing applied"),
        "airway management": ("airway management", "intubated", "suctioned", "airway secured"),
    }
    data.procedures_performed = [
        procedure for procedure in data.procedures_performed
        if any(
            explicitly_reported(low, phrase)
            for phrase in procedure_evidence.get(procedure.lower(), (procedure.lower(),))
        ) or clinically_supported(low, procedure)
    ]
    procedures = []
    procedure_keys = set()
    for procedure in data.procedures_performed + local_candidates.get("procedures", []):
        key = procedure_match_key(procedure)
        if key not in procedure_keys:
            procedures.append(procedure)
            procedure_keys.add(key)
    data.procedures_performed = procedures
    local_intervention_statuses = {
        entry["name"].casefold(): entry["status"]
        for entry in local_candidates.get("interventions", [])
    }
    data.interventions = [
        item for item in data.interventions
        if (
            item.name.casefold() in local_intervention_statuses
            and item.status == local_intervention_statuses[item.name.casefold()]
        ) or (
            item.name.casefold() not in local_intervention_statuses
            and clinically_supported(low, item.name)
        )
    ]
    known_interventions = {(item.name.casefold(), item.status) for item in data.interventions}
    for item in local_candidates.get("interventions", []):
        key = (item["name"].casefold(), item["status"])
        if key not in known_interventions:
            data.interventions.append(GeminiIntervention(**item))
            known_interventions.add(key)
    normalized_observations = []
    for item in data.observations:
        if clinically_supported(low, item):
            normalized_observations.append({
                "hypotensive": "Hypotension",
                "hypotension": "Hypotension",
                "cardiac arrest": "Cardiac arrest",
            }.get(item.casefold(), clean_text(item)))
    data.observations = list(dict.fromkeys(normalized_observations))
    data.observations = list(dict.fromkeys(
        data.observations + local_candidates.get("conditions", [])
    ))
    local_handover_notes = local_candidates.get("handover_notes", [])
    data.handover_notes = list(dict.fromkeys(
        [
            note for note in data.handover_notes
            if note in local_handover_notes or clinically_supported(low, note)
        ] + local_handover_notes
    ))
    data.hospital_handover_items = [
        item for item in data.hospital_handover_items
        if any(
            item.note.casefold() == candidate["note"].casefold()
            or clinically_supported(low, item.note)
            for candidate in local_candidates.get("hospital_handover_items", [])
        )
    ]
    known_handover_items = {
        (item.note.casefold(), item.status) for item in data.hospital_handover_items
    }
    for item in local_candidates.get("hospital_handover_items", []):
        key = (item["note"].casefold(), item["status"])
        if key not in known_handover_items:
            data.hospital_handover_items.append(GeminiHandoverItem(**item))
            known_handover_items.add(key)
    data.clinical_context = list(dict.fromkeys(
        [
            item for item in data.clinical_context
            if clinically_supported(low, item)
        ] + local_candidates.get("clinical_context", [])
    ))
    if data.patient_status:
        normalized_status = clean_text(data.patient_status).upper()
        if normalized_status.casefold() != "critical and unstable" or not (
            local_candidates.get("patient_status")
        ):
            data.patient_status = None
        else:
            data.patient_status = normalized_status
    if not data.patient_status:
        data.patient_status = local_candidates.get("patient_status")
    incident = data.incident_details
    incident_fields = {
        "incident_type": "incident_type",
        "incident_location": "location",
        "incident_time": "incident_time",
    }
    for field, attribute in incident_fields.items():
        value = getattr(incident, attribute)
        if field in uncertain and value:
            uncertain_values[field] = value
            setattr(incident, attribute, None)
    incident_aliases = {
        "road accident": ("road accident", "car accident", "collision", "rta"),
        "road traffic accident": ("road traffic accident", "motorcycle collision", "rta"),
        "cardiac emergency": ("cardiac emergency", "heart attack"),
        "penetrating abdominal trauma": ("penetrating abdominal trauma",),
        "penetrating chest trauma": ("penetrating chest trauma", "penetrating thoracic trauma"),
    }
    if incident.incident_type and not any(
        explicitly_reported(low, phrase)
        for phrase in incident_aliases.get(incident.incident_type.lower(), (incident.incident_type.lower(),))
    ):
        incident.incident_type = None
    if incident.mechanism and not explicitly_reported(low, incident.mechanism):
        incident.mechanism = None
    if not incident.incident_type:
        incident.incident_type = local_candidates.get("incident_type")
    if not incident.mechanism:
        incident.mechanism = local_candidates.get("incident_mechanism")
    if incident.location and incident.location.lower() not in low:
        incident.location = None
    if incident.incident_time and incident.incident_time.lower() not in low:
        incident.incident_time = None
    data.clinical_categories = derive_clinical_categories(
        transcript, data.reported_symptoms, data.reported_injuries,
    )
    if re.search(r"\broad traffic accident\b|\bmotorcycle collision\b", low):
        data.clinical_categories = list(dict.fromkeys(
            ["Trauma / Emergency"] + data.clinical_categories
        ))
    uncertain.discard("clinical_categories")
    data.uncertain_fields = sorted(uncertain)
    data.uncertain_values = uncertain_values
    return data.uncertain_fields


def structured_to_fields(data: GeminiMedicalExtraction) -> dict:
    fields = {}
    if data.patient_demographics.name:
        fields["patient_name"] = data.patient_demographics.name
    if data.patient_demographics.age is not None:
        fields["age"] = data.patient_demographics.age
    if data.patient_demographics.gender:
        fields["gender"] = data.patient_demographics.gender.title()
    if data.patient_demographics.patient_id:
        fields["patient_id"] = data.patient_demographics.patient_id
    if data.vitals.bp is not None:
        fields["bp"] = data.vitals.bp
        systolic, diastolic = (int(value) for value in data.vitals.bp.split("/"))
        fields["systolic"] = systolic
        fields["diastolic"] = diastolic
    for key in ("pulse", "spo2", "respiratory_rate", "temperature", "blood_glucose", "gcs"):
        value = getattr(data.vitals, key)
        if value is not None:
            fields[key] = value
    if data.vitals.blood_type:
        fields["blood_type"] = data.vitals.blood_type
    if data.eta_minutes is not None:
        fields["eta_minutes"] = data.eta_minutes
    incident = data.incident_details
    if incident.incident_type:
        fields["incident_type"] = incident.incident_type
    if incident.mechanism:
        fields["incident_mechanism"] = incident.mechanism
    if incident.location:
        fields["incident_location"] = incident.location
    if incident.incident_time:
        fields["incident_time"] = incident.incident_time
    fields["reported_symptoms"] = data.reported_symptoms
    fields["reported_injuries"] = data.reported_injuries
    fields["reported_conditions"] = data.reported_conditions
    fields["clinical_categories"] = data.clinical_categories
    fields["clinical_context"] = data.clinical_context
    fields["suspected_conditions"] = data.suspected_conditions
    fields["confirmed_diagnoses"] = data.confirmed_diagnoses
    fields["conditions"] = data.observations
    fields["procedures"] = data.procedures_performed
    fields["interventions"] = [
        item.model_dump() for item in data.interventions
    ]
    fields["handover_notes"] = data.handover_notes
    fields["hospital_handover_items"] = [
        item.model_dump() for item in data.hospital_handover_items
    ]
    if data.patient_status:
        fields["patient_status"] = {
            "value": data.patient_status,
            "verification_status": "REPORTED",
        }
    fields["medications"] = [
        {
            "name": medication.name,
            "dosage": medication.dosage,
            "qualification": medication.qualification,
            "status": medication.status,
        }
        for medication in data.medications_mentioned
    ]
    fields["missing_information"] = data.missing_information
    fields["uncertain_fields"] = data.uncertain_fields
    fields["changes_detected"] = data.changes_detected
    if data.uncertain_values:
        fields["uncertain_values"] = dict(data.uncertain_values)
    return fields


def build_field_assessments(fields: dict, transcript: str) -> list[dict]:
    uncertain_fields = {
        normalize_extraction_field(field)
        for field in fields.get("uncertain_fields", [])
    }
    candidates = {
        key: value
        for key, value in fields.items()
        if key not in {
            "uncertain_fields", "uncertain_values", "missing_information",
            "changes_detected", "field_assessments",
        } and value not in (None, [], "")
    }
    for field in uncertain_fields:
        candidate = fields.get("uncertain_values", {}).get(field)
        if candidate is None:
            candidate = fields.get(field)
        if candidate is not None:
            candidates[field] = candidate

    units = {
        "age": "years",
        "bp": "mmHg",
        "systolic": "mmHg",
        "diastolic": "mmHg",
        "pulse": "bpm",
        "spo2": "%",
        "respiratory_rate": "breaths/min",
        "temperature": "°C",
        "blood_glucose": "mg/dL",
        "gcs": "/15",
        "blood_type": None,
        "eta_minutes": "minutes",
    }
    information_types = {
        "reported_symptoms": "symptom",
        "reported_injuries": "injury",
        "reported_conditions": "reported_condition",
        "suspected_conditions": "suspected_condition",
        "confirmed_diagnoses": "diagnosis",
        "conditions": "clinical_observation",
        "procedures": "intervention",
        "interventions": "intervention",
        "medications": "medication_or_fluid",
        "handover_notes": "hospital_handover",
        "hospital_handover_items": "hospital_handover",
        "clinical_categories": "clinical_category",
        "clinical_context": "clinical_context",
        "patient_status": "patient_status",
    }
    assessments = []
    for field, value in candidates.items():
        normalized_field = normalize_extraction_field(field)
        assessment_field = "observations" if field == "conditions" else normalized_field
        values = value if isinstance(value, list) else [value]
        for item in values:
            pending = normalized_field in uncertain_fields
            status = "PENDING_VERIFICATION" if pending else "REPORTED"
            certainty = "ambiguous" if pending else "explicit"
            rendered = verification_candidate_text(item)
            if isinstance(item, dict):
                if field == "patient_status":
                    rendered = item.get("value", verification_candidate_text(item))
                else:
                    rendered = item.get("name") or item.get("note") or verification_candidate_text(item)
                    qualification = item.get("qualification")
                    if qualification:
                        rendered = f"{rendered} — {qualification}"
                    if item.get("status"):
                        rendered = f"{rendered} ({item['status'].replace('_', ' ')})"
            if pending:
                try:
                    numeric_value = float(item)
                except (TypeError, ValueError):
                    numeric_value = None
                bounds = {
                    "age": (0, 120),
                    "pulse": (20, 300),
                    "spo2": (1, 100),
                    "respiratory_rate": (1, 100),
                    "temperature": (25, 45),
                    "blood_glucose": (1, 3000),
                    "gcs": (3, 15),
                }.get(normalized_field)
                if normalized_field == "bp" and not valid_bp_value(str(item)):
                    certainty = "implausible"
                elif bounds and (numeric_value is None or not bounds[0] <= numeric_value <= bounds[1]):
                    certainty = "implausible"
            assessments.append({
                "field": assessment_field,
                "field_name": assessment_field,
                "value": str(rendered),
                "unit": units.get(normalized_field),
                "source_text": transcript,
                "source_transcript": transcript,
                "information_type": information_types.get(field, "reported_measurement"),
                "verification_status": status,
                "certainty": certainty,
                "action": "CONFIRM" if pending else "UPDATE",
            })
    return assessments


def validated_local_extraction(transcript: str, existing: dict) -> dict:
    local = extract_medical(transcript, existing)["fields"]
    uncertain = set(local.get("uncertain_fields", []))
    uncertain_values = dict(local.get("uncertain_values", {}))
    if "age" in local and not 0 <= local["age"] <= 120:
        uncertain_values["age"] = local.pop("age")
        uncertain.add("age")
    numeric_bounds = {
        "pulse": (20, 300),
        "spo2": (1, 100),
        "respiratory_rate": (1, 100),
        "temperature": (25, 45),
        "blood_glucose": (1, 3000),
        "gcs": (3, 15),
    }
    for key, (minimum, maximum) in numeric_bounds.items():
        value = local.get(key)
        if value is not None and not minimum <= value <= maximum:
            uncertain_values[key] = local.pop(key)
            uncertain.add(key)
    if "bp" in local:
        if not valid_bp_value(local["bp"]):
            uncertain_values["bp"] = local.pop("bp")
            local.pop("systolic", None)
            local.pop("diastolic", None)
            uncertain.add("bp")
    if "bp" not in local and "bp" not in uncertain_values:
        incomplete_bp = extract_incomplete_bp_candidate(transcript)
        if incomplete_bp:
            uncertain_values["bp"] = incomplete_bp
            uncertain.add("bp")
    eta = local.get("eta_minutes")
    if eta is not None and not 0 <= eta <= 1440:
        uncertain_values["eta_minutes"] = local.pop("eta_minutes")
        uncertain.add("eta_minutes")
    local["uncertain_fields"] = sorted(uncertain)
    if uncertain_values:
        local["uncertain_values"] = uncertain_values
    return local


def merge_local_evidence(data: GeminiMedicalExtraction, local: dict, transcript: str) -> GeminiMedicalExtraction:
    uncertain = {normalize_extraction_field(field) for field in data.uncertain_fields}
    uncertain.update(normalize_extraction_field(field) for field in local.get("uncertain_fields", []))
    uncertain_values = dict(data.uncertain_values)
    for field, value in local.get("uncertain_values", {}).items():
        uncertain_values.setdefault(normalize_extraction_field(field), value)

    def merge_scalar(field: str, current, local_value, assign):
        if field in uncertain:
            candidate = current if current is not None else local_value
            if candidate is not None:
                uncertain_values.setdefault(field, verification_candidate_text(candidate))
            assign(None)
        elif current is None and local_value is not None:
            assign(local_value)

    demographics = data.patient_demographics
    merge_scalar("patient_name", demographics.name, local.get("patient_name"), lambda value: setattr(demographics, "name", value))
    merge_scalar("age", demographics.age, local.get("age"), lambda value: setattr(demographics, "age", value))
    merge_scalar("gender", demographics.gender, local.get("gender"), lambda value: setattr(demographics, "gender", value))
    merge_scalar("patient_id", demographics.patient_id, local.get("patient_id"), lambda value: setattr(demographics, "patient_id", value))

    vital_bounds = {
        "bp": "bp",
        "pulse": "pulse",
        "spo2": "spo2",
        "respiratory_rate": "respiratory_rate",
        "temperature": "temperature",
        "blood_glucose": "blood_glucose",
        "gcs": "gcs",
    }
    for field, attribute in vital_bounds.items():
        current = data.vitals.bp if field == "bp" else getattr(data.vitals, attribute)
        merge_scalar(
            field,
            current,
            local.get(field),
            lambda value, attr=attribute: setattr(data.vitals, attr, value),
        )
    if "blood_type" in uncertain and local.get("blood_type"):
        data.vitals.blood_type = local["blood_type"]
        uncertain_values["blood_type"] = local["blood_type"]
    else:
        merge_scalar(
            "blood_type",
            data.vitals.blood_type,
            local.get("blood_type"),
            lambda value: setattr(data.vitals, "blood_type", value),
        )
    if data.vitals.bp and valid_bp_value(data.vitals.bp):
        data.vitals.systolic, data.vitals.diastolic = (
            int(value) for value in data.vitals.bp.split("/")
        )
    merge_scalar(
        "eta_minutes",
        data.eta_minutes,
        local.get("eta_minutes"),
        lambda value: setattr(data, "eta_minutes", value),
    )

    incident_fields = {
        "incident_type": "incident_type",
        "incident_mechanism": "mechanism",
        "incident_location": "location",
        "incident_time": "incident_time",
    }
    for field, attribute in incident_fields.items():
        local_value = local.get(field)
        if field == "incident_location" and not re.search(r"\blocation\b", transcript, re.IGNORECASE):
            local_value = None
        merge_scalar(
            field,
            getattr(data.incident_details, attribute),
            local_value,
            lambda value, attr=attribute: setattr(data.incident_details, attr, value),
        )

    list_fields = (
        ("reported_symptoms", "reported_symptoms"),
        ("reported_injuries", "reported_injuries"),
        ("reported_conditions", "reported_conditions"),
        ("clinical_categories", "clinical_categories"),
        ("clinical_context", "clinical_context"),
        ("suspected_conditions", "suspected_conditions"),
        ("confirmed_diagnoses", "confirmed_diagnoses"),
        ("procedures", "procedures_performed"),
        ("observations", "observations"),
        ("handover_notes", "handover_notes"),
    )
    for field, attribute in list_fields:
        current = getattr(data, attribute)
        local_key = {
            "observations": "conditions",
        }.get(field, field)
        local_values = local.get(local_key, [])
        if field in uncertain:
            candidate = current or local_values
            if candidate:
                uncertain_values.setdefault(field, verification_candidate_text(candidate))
            setattr(data, attribute, [])
        else:
            setattr(data, attribute, list(dict.fromkeys(current + local_values)))

    uncertain_medication_names = {
        field.split(":", 1)[1]
        for field in uncertain
        if field.startswith("medication:")
    }
    if "medications" not in uncertain:
        known_medications = {
            clean_text(item.name).casefold(): item
            for item in data.medications_mentioned
        }
        for item in local.get("medications", []):
            name = clean_text(item.get("name", ""))
            if (
                name
                and name.casefold() not in known_medications
                and name.casefold() not in uncertain_medication_names
            ):
                medication = GeminiMedication(name=name, dosage=item.get("dosage"))
                medication.qualification = item.get("qualification")
                medication.status = item.get("status", "reported")
                data.medications_mentioned.append(medication)
                known_medications[name.casefold()] = medication
    else:
        candidate = [
            {"name": item.name, "dosage": item.dosage}
            for item in data.medications_mentioned
        ] or local.get("medications", [])
        if candidate:
            uncertain_values.setdefault("medications", verification_candidate_text(candidate))
        data.medications_mentioned = []

    local_interventions = local.get("interventions", [])
    known_interventions = {(item.name.casefold(), item.status) for item in data.interventions}
    for item in local_interventions:
        key = (item["name"].casefold(), item["status"])
        if key not in known_interventions:
            data.interventions.append(GeminiIntervention(**item))
            known_interventions.add(key)
    if "procedures" not in uncertain:
        procedures = []
        procedure_keys = set()
        for procedure in data.procedures_performed + local.get("procedures", []):
            key = procedure_match_key(procedure)
            if key not in procedure_keys:
                procedures.append(procedure)
                procedure_keys.add(key)
        data.procedures_performed = procedures

    known_handover_items = {
        (item.note.casefold(), item.status) for item in data.hospital_handover_items
    }
    for item in local.get("hospital_handover_items", []):
        key = (item["note"].casefold(), item["status"])
        if key not in known_handover_items:
            data.hospital_handover_items.append(GeminiHandoverItem(**item))
            known_handover_items.add(key)
    if local.get("patient_status"):
        data.patient_status = local["patient_status"]

    data.clinical_categories = derive_clinical_categories(
        transcript,
        data.reported_symptoms,
        data.reported_injuries,
    )
    data.uncertain_fields = sorted(uncertain)
    data.uncertain_values = uncertain_values
    return data


def extract_with_fallback(transcript: str, existing: dict) -> tuple[dict, str, Optional[dict]]:
    if os.getenv("GEMINI_API_KEY", "").strip():
        try:
            structured, _ = gemini_extract(transcript, existing)
            local = validated_local_extraction(transcript, existing)
            structured = merge_local_evidence(structured, local, transcript)
            return structured_to_fields(structured), "gemini", structured.model_dump(exclude_none=True)
        except (RuntimeError, ValidationError, ValueError) as exc:
            logging.getLogger("uvicorn.error").warning("Gemini extraction failed, using local fallback: %s: %s", type(exc).__name__, str(exc)[:200])
    return validated_local_extraction(transcript, existing), "local_fallback", None


def new_case(case_id: str, payload: CaseCreate):
    now = utc_now()
    patient_id = f"PL-{datetime.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:12].upper()}"
    return {
        "id": case_id,
        "revision": 0,
        "ambulance_id": payload.ambulance_id,
        "ambulance_type": payload.ambulance_type,
        "destination": payload.destination,
        "paramedic_name": payload.paramedic_name,
        "estimated_distance_km": payload.estimated_distance_km,
        "estimated_arrival_minutes": payload.estimated_arrival_minutes,
        "patient": {
            "name": payload.patient_name,
            "age": payload.age,
            "gender": payload.gender,
            "patient_id": patient_id,
            "patient_id_generated": True,
            "external_identifier": payload.patient_id,
        },
        "patient_field_updated_at": {
            "name": now if payload.patient_name else "",
            "age": now if payload.age is not None else "",
            "gender": now if payload.gender else "",
            "patient_id": now,
        },
        "incident": {
            "type": payload.incident_type,
            "location": payload.incident_location,
            "time": None,
        },
        "observations": [],
        "conditions": [],
        "reported_symptoms": [],
        "reported_injuries": [],
        "reported_conditions": [],
        "clinical_categories": [],
        "clinical_context": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "changes_detected": [],
        "missing_information": [],
        "uncertain_fields": [],
        "procedures": [],
        "interventions": [],
        "medications": [],
        "patient_status": None,
        "vitals": {},
        "handover_notes": [],
        "hospital_handover_items": [],
        "vital_history": [],
        "eta_minutes": payload.estimated_arrival_minutes,
        "status": "Case active",
        "handover_status": "Awaiting acknowledgement",
        "clarification_requests": [],
        "handover_review": None,
        "corrections": [],
        "manual_fields": [],
        "created_at": now,
        "updated_at": now,
        "pipeline_stage": "Case created",
        "processing_engine": "not_processed",
    }


def save_case(case: dict):
    case["revision"] = int(case.get("revision", 0)) + 1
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


def patient_id_conflict(patient_id: str, exclude_case_id: str) -> bool:
    with db() as conn:
        rows = conn.execute(
            "SELECT data FROM cases WHERE id!=?",
            (exclude_case_id,),
        ).fetchall()
    normalized = clean_text(patient_id).casefold()
    for row in rows:
        patient = json.loads(row["data"]).get("patient", {})
        identifiers = (patient.get("patient_id"), patient.get("external_identifier"))
        if any(clean_text(str(value or "")).casefold() == normalized for value in identifiers):
            return True
    return False


def identity_disposition(case: dict, fields: dict) -> Optional[str]:
    patient = case.get("patient", {})
    age_conflict = (
        fields.get("age") is not None
        and patient.get("age") is not None
        and fields["age"] != patient["age"]
    )
    gender_conflict = bool(
        fields.get("gender")
        and patient.get("gender")
        and clean_text(fields["gender"]).casefold() != clean_text(patient["gender"]).casefold()
    )
    name_conflict = bool(
        fields.get("patient_name")
        and patient.get("name")
        and clean_text(fields["patient_name"]).casefold() != clean_text(patient["name"]).casefold()
    )

    existing_identifier = patient.get("external_identifier")
    if not existing_identifier and not patient.get("patient_id_generated"):
        existing_identifier = patient.get("patient_id")
    incoming_identifier = fields.get("patient_id")
    identifier_match = bool(
        incoming_identifier and existing_identifier
        and clean_text(incoming_identifier).casefold() == clean_text(existing_identifier).casefold()
    )
    identifier_conflict = bool(
        incoming_identifier and existing_identifier and not identifier_match
    )

    if identifier_conflict:
        return "new"
    if age_conflict:
        return "clarify" if identifier_match or (
            fields.get("patient_name")
            and patient.get("name")
            and clean_text(fields["patient_name"]).casefold() == clean_text(patient["name"]).casefold()
        ) else "new"
    if gender_conflict or name_conflict:
        return "clarify"
    return None


def create_identity_case(original: dict, fields: dict) -> dict:
    case_id = f"CASE-{datetime.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:12].upper()}"
    payload = CaseCreate(
        ambulance_id=original["ambulance_id"],
        ambulance_type=original.get("ambulance_type") or "ALS",
        patient_name=fields.get("patient_name"),
        age=fields.get("age"),
        gender=fields.get("gender"),
        destination=original.get("destination"),
        paramedic_name=original.get("paramedic_name"),
        estimated_distance_km=original.get("estimated_distance_km"),
        estimated_arrival_minutes=original.get("estimated_arrival_minutes"),
    )
    case = new_case(case_id, payload)
    case["identity_parent_case_id"] = original["id"]
    with db() as conn:
        conn.execute(
            "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?)",
            (case_id, json.dumps(case), case["updated_at"]),
        )
        conn.execute(
            "INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
            (case["ambulance_id"], case_id, case["created_at"]),
        )
    return case


def append_handover_event(case: dict, event_type: str, text: str, details: Optional[dict] = None) -> dict:
    now = utc_now()
    event_id = f"EVT-{uuid.uuid4().hex[:16]}"
    event = {
        "id": event_id,
        "case_id": case["id"],
        "timestamp": now,
        "source_transcript": text,
        "source": "hospital" if event_type != "clarification_response" else "paramedic",
        "event_type": event_type,
        "transcript_id": event_id,
        "extracted": {},
        "verification_status": "confirmed",
        "requires_verification": [],
        "original": None,
        "correction": None,
        **(details or {}),
    }
    case.setdefault("observations", []).append({
        "timestamp": now,
        "text": text,
        "status": "confirmed",
    })
    with db() as conn:
        conn.execute(
            "INSERT INTO events(id,case_id,data,created_at) VALUES(?,?,?,?)",
            (event_id, case["id"], json.dumps(event), now),
        )
    return event


def handover_review(case: dict, events: list[dict]) -> dict:
    findings: list[dict] = []
    seen_required_fields = set()

    def evidence_for(field: str, medication_name: Optional[str] = None) -> list[dict]:
        for event in reversed(events):
            extracted = event.get("extracted", {})
            transcript = event.get("source_transcript", "")
            if field in extracted or any(
                item.get("field") == field for item in event.get("requires_verification", [])
            ) or (medication_name and medication_name.casefold() in transcript.casefold()):
                return [{
                    "timestamp": event.get("timestamp"),
                    "transcript": transcript,
                    "value": extracted.get(field),
                }]
        return []

    def add_finding(
        field: str,
        title: str,
        detail: str,
        required: bool,
        evidence: Optional[list[dict]] = None,
    ):
        if required and field in seen_required_fields:
            return
        if required:
            seen_required_fields.add(field)
        findings.append({
            "field": field,
            "title": title,
            "detail": detail,
            "required": required,
            "evidence": evidence or [],
        })

    vital_labels = {
        "bp": "Blood pressure",
        "pulse": "Pulse",
        "spo2": "SpO₂",
        "respiratory_rate": "Respiratory rate",
    }
    for field, label in vital_labels.items():
        vital = case.get("vitals", {}).get(field)
        if vital and vital.get("status") == "pending":
            add_finding(
                field,
                f"{label} needs confirmation",
                f"Latest recorded value is {vital.get('value')}. Confirm it with the ambulance before accepting the handover.",
                True,
                evidence_for(field),
            )
        current_value = vital.get("value") if vital else None
        latest_event = next(
            (event for event in reversed(events) if field in event.get("extracted", {})),
            None,
        )
        if (
            latest_event
            and current_value is not None
            and latest_event["extracted"][field] != current_value
            and latest_event.get("timestamp", "") > (vital or {}).get("updated_at", "")
        ):
            add_finding(
                field,
                f"{label} differs between transcript and report",
                f"The latest transcript records {latest_event['extracted'][field]}, while the current report shows {current_value}. Clarify which value should be current.",
                True,
                evidence_for(field),
            )

    demographics = case.get("patient", {})
    for field in ("age", "gender"):
        latest_event = next(
            (event for event in reversed(events) if field in event.get("extracted", {})),
            None,
        )
        field_updated_at = case.get("patient_field_updated_at", {}).get(field, "")
        if (
            latest_event
            and demographics.get(field) != latest_event["extracted"][field]
            and latest_event.get("timestamp", "") > field_updated_at
        ):
            add_finding(
                field,
                f"Patient {field} differs between transcript and report",
                f"The latest transcript records {latest_event['extracted'][field]}, while the patient report shows {demographics.get(field, 'Not provided')}. Clarify the correct information.",
                True,
                evidence_for(field),
            )

    for field, label in (("age", "Patient age"), ("patient_id", "Patient identity")):
        value = case.get("patient", {}).get(field)
        if value in (None, ""):
            add_finding(
                field,
                f"{label} not provided",
                "This information is missing. It is optional and does not block acknowledgement.",
                False,
            )

    history = case.get("vital_history", [])
    for field, label in vital_labels.items():
        readings = [item for item in history if field in item]
        if len(readings) >= 2 and readings[-2][field] != readings[-1][field]:
            add_finding(
                f"trend:{field}",
                f"{label} changed over time",
                f"Earlier: {readings[-2][field]}; latest: {readings[-1][field]}. This is shown as a chronological change, not a contradiction.",
                False,
                [
                    {"timestamp": readings[-2].get("timestamp"), "value": readings[-2][field]},
                    {"timestamp": readings[-1].get("timestamp"), "value": readings[-1][field]},
                ],
            )

    medication_groups: dict[str, list[dict]] = {}
    for medication in case.get("medications", []):
        name = clean_text(medication.get("name", ""))
        if name:
            medication_groups.setdefault(name.casefold(), []).append(medication)
    resolved_clarifications = {
        item.get("field", "").casefold()
        for item in case.get("clarification_requests", [])
        if item.get("status") == "resolved"
    }
    for normalized_name, medications in medication_groups.items():
        name = medications[0].get("name", normalized_name)
        dosages = {
            clean_text(item["dosage"]).casefold()
            for item in medications
            if item.get("dosage")
        }
        missing_dose = any(not item.get("dosage") for item in medications)
        field = f"medication:{normalized_name}"
        if len(dosages) > 1 and field.casefold() not in resolved_clarifications:
            add_finding(
                field,
                f"Conflicting doses recorded for {name}",
                f"Recorded doses: {', '.join(sorted(dosages))}. Clarify which information is correct.",
                True,
                evidence_for(field, name),
            )
        elif missing_dose and f"medication-dose:{normalized_name}" not in resolved_clarifications:
            dose_field = f"medication-dose:{normalized_name}"
            add_finding(
                dose_field,
                f"Dose not recorded for {name}",
                "The medication was mentioned without a clearly captured dose. Request clarification if needed for this handover.",
                True,
                evidence_for(dose_field, name),
            )

    for field in case.get("uncertain_fields", []):
        if (
            field in vital_labels
            and case.get("vitals", {}).get(field, {}).get("status") == "pending"
        ):
            continue
        label = vital_labels.get(field, field.replace("_", " ").capitalize())
        add_finding(
            field,
            f"{label} is uncertain",
            "The extracted information was unclear and has not been treated as confirmed.",
            True,
            evidence_for(field),
        )

    for request in case.get("clarification_requests", []):
        if request.get("status") in ("requested", "response_received"):
            response = next(
                (event for event in events if event.get("id") == request.get("response_event_id")),
                None,
            )
            evidence = []
            if response:
                evidence.append({
                    "timestamp": response.get("timestamp"),
                    "transcript": response.get("source_transcript"),
                    "value": response.get("extracted", {}).get(request.get("field")),
                })
            add_finding(
                request.get("field", "clarification"),
                f"Clarification {request.get('status').replace('_', ' ')}: {request.get('field')}",
                request.get("reason", "A requested clarification is not yet resolved."),
                True,
                evidence,
            )

    return {
        "findings": findings,
        "required_issues": [item for item in findings if item["required"]],
        "can_acknowledge": not any(item["required"] for item in findings),
    }


def validated_vital_value(field: str, value: str) -> int | str:
    if field == "bp":
        if not re.fullmatch(r"\s*\d{2,3}\s*/\s*\d{2,3}\s*", value):
            raise HTTPException(422, "Blood pressure must use systolic/diastolic format.")
        if not valid_bp_value(value):
            raise HTTPException(422, "Blood pressure is outside accepted validation bounds.")
        systolic, diastolic = map(int, value.split("/"))
        return f"{systolic}/{diastolic}"
    if field == "blood_type":
        normalized_type = clean_text(value).upper().replace(" ", "")
        if normalized_type not in {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}:
            raise HTTPException(422, "Blood type must be an explicit ABO/Rh value.")
        return normalized_type
    if field == "temperature":
        try:
            normalized_temperature = float(value)
        except ValueError as exc:
            raise HTTPException(422, "Temperature must be a numeric Celsius value.") from exc
        if not 25 <= normalized_temperature <= 45:
            raise HTTPException(422, "Temperature is outside accepted validation bounds.")
        return normalized_temperature
    if field == "blood_glucose":
        try:
            normalized_glucose = float(value)
        except ValueError as exc:
            raise HTTPException(422, "Blood glucose must be a numeric value.") from exc
        if not 1 <= normalized_glucose <= 3000:
            raise HTTPException(422, "Blood glucose is outside accepted validation bounds.")
        return normalized_glucose
    if field == "gcs":
        try:
            normalized_gcs = int(value)
        except ValueError as exc:
            raise HTTPException(422, "GCS must be a whole number.") from exc
        if not 3 <= normalized_gcs <= 15:
            raise HTTPException(422, "GCS is outside accepted validation bounds.")
        return normalized_gcs
    try:
        normalized = int(value)
    except ValueError as exc:
        raise HTTPException(422, f"{field} must be a whole number.") from exc
    limits = {"pulse": 300, "spo2": 100, "respiratory_rate": 100}
    minimum = 20 if field == "pulse" else 1
    if not minimum <= normalized <= limits[field]:
        raise HTTPException(422, f"{field} is outside accepted validation bounds.")
    return normalized


@app.get("/health")
@app.get("/api/health")
def health():
    configured = bool(os.getenv("GEMINI_API_KEY", "").strip())
    return {
        "status": "ok",
        "speech_mode": "wispr-flow-desktop-dictation",
        "medical_engine": "gemini" if configured else "local_fallback",
        "gemini_configured": configured,
        "gemini_model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash") if configured else None,
    }


@app.post("/api/cases")
async def create_case(payload: CaseCreate):
    case_id = f"CASE-{datetime.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:12].upper()}"
    case = new_case(case_id, payload)
    try:
        with db() as conn:
            assignment = conn.execute(
                "SELECT case_id FROM ambulance_assignments WHERE ambulance_id=? LIMIT 1",
                (payload.ambulance_id,),
            ).fetchone()
            if assignment:
                raise HTTPException(
                    409,
                    f"Ambulance {payload.ambulance_id} already has an active patient case. Close that case before assigning another patient.",
                )
            if payload.patient_id:
                existing_cases = conn.execute("SELECT data FROM cases").fetchall()
                if any(
                    payload.patient_id.casefold() in {
                        str(identifier or "").casefold()
                        for identifier in (
                            json.loads(row["data"]).get("patient", {}).get("patient_id"),
                            json.loads(row["data"]).get("patient", {}).get("external_identifier"),
                        )
                    }
                    for row in existing_cases
                ):
                    raise HTTPException(409, f"Patient ID {payload.patient_id} is already assigned to a case.")
            conn.execute(
                "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?)",
                (case_id, json.dumps(case), case["updated_at"]),
            )
            conn.execute(
                "INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
                (payload.ambulance_id, case_id, case["created_at"]),
            )
    except HTTPException:
        raise
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Ambulance {payload.ambulance_id} already has an active patient case. Close that case before assigning another patient.",
        ) from exc
    await manager.broadcast({"type": "case_created", "case": case})
    return case


@app.post("/api/cases/{case_id}/close")
async def close_case(case_id: str):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Case is already closed.")
    case["status_before_close"] = case.get("status", "Case active")
    case["status"] = "Handover complete"
    case["closed_at"] = utc_now()
    with db() as conn:
        conn.execute("DELETE FROM ambulance_assignments WHERE case_id=?", (case_id,))
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_closed", "case": result})
    return result


@app.post("/api/cases/{case_id}/reopen")
async def reopen_case(case_id: str):
    case = load_case(case_id)
    if not case.get("closed_at"):
        raise HTTPException(409, "Case is already active.")

    ambulance_id = str(case["ambulance_id"]).strip().upper()
    case.pop("closed_at", None)
    case["status"] = case.pop("status_before_close", "Case active")
    case["updated_at"] = utc_now()
    try:
        with db() as conn:
            assignment = conn.execute(
                "SELECT case_id FROM ambulance_assignments WHERE ambulance_id=?",
                (ambulance_id,),
            ).fetchone()
            if assignment and assignment["case_id"] != case_id:
                raise HTTPException(
                    409,
                    f"Ambulance {ambulance_id} is already assigned to another active case.",
                )
            if not assignment:
                conn.execute(
                    "INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
                    (ambulance_id, case_id, case["updated_at"]),
                )
            conn.execute(
                "UPDATE cases SET data=?,updated_at=? WHERE id=?",
                (json.dumps(case), case["updated_at"], case_id),
            )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            409,
            f"Ambulance {ambulance_id} is already assigned to another active case.",
        ) from exc

    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_reopened", "case": result})
    return result


@app.post("/api/cases/{case_id}/location")
async def update_location(case_id: str, payload: LocationInput):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Cannot update the location of a closed case.")
    now = utc_now()
    distance_km, eta_minutes = calculate_route_estimate(payload.latitude, payload.longitude)
    case["ambulance_location"] = {
        "latitude": payload.latitude,
        "longitude": payload.longitude,
        "last_location_update": now,
        "estimate_type": "straight_line_approximation" if distance_km is not None else "unavailable",
    }
    case["estimated_distance_km"] = distance_km
    case["estimated_arrival_minutes"] = eta_minutes
    case["location_status"] = "available" if distance_km is not None else "hospital_coordinates_not_configured"
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_updated", "case": result})
    return result


@app.get("/api/cases")
def list_cases():
    with db() as conn:
        rows = conn.execute("SELECT data FROM cases ORDER BY updated_at DESC").fetchall()
    cases = [json.loads(row["data"]) for row in rows]
    for case in cases:
        case["events"] = event_list(case["id"])
    return cases


def reset_demo_record(case_id: str, payload: CaseCreate):
    now = utc_now()
    case = new_case(case_id, payload)
    case["demo"] = True
    case["status"] = "En route"
    with db() as conn:
        conn.execute("DELETE FROM events WHERE case_id=?", (case_id,))
        conn.execute("DELETE FROM ambulance_assignments WHERE case_id=?", (case_id,))
        conn.execute(
            "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at",
            (case_id, json.dumps(case), now),
        )
        conn.execute(
            "INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
            (payload.ambulance_id, case_id, now),
        )
    return case


@app.post("/api/demo/init")
async def init_demo(payload: DemoInitInput):
    if payload.reset:
        with db() as conn:
            for case_id in ("CASE-TRAUMA-01", "CASE-CARDIAC-02", "CASE-PEDIATRIC-03"):
                conn.execute("DELETE FROM ambulance_assignments WHERE case_id=?", (case_id,))
                conn.execute("DELETE FROM events WHERE case_id=?", (case_id,))
                conn.execute("DELETE FROM cases WHERE id=?", (case_id,))
            for case_id in ("DEMO-TRAUMA-01", "DEMO-CARDIAC-02", "DEMO-PEDIATRIC-03"):
                conn.execute("DELETE FROM ambulance_assignments WHERE case_id=?", (case_id,))
                conn.execute("DELETE FROM events WHERE case_id=?", (case_id,))
                conn.execute("DELETE FROM cases WHERE id=?", (case_id,))

    demos = [
        ("CASE-TRAUMA-01", CaseCreate(
            ambulance_id="AMB-TRAUMA-101",
            ambulance_type="ALS",
            age=19,
            gender="Male",
            patient_id="PL-1024",
            incident_type="Road accident",
            incident_location="Mumbai Western Expressway",
            destination="Apollo Emergency",
        )),
        ("CASE-CARDIAC-02", CaseCreate(
            ambulance_id="AMB-CARDIAC-204",
            ambulance_type="Mobile ICU",
            age=58,
            gender="Female",
            patient_id="PL-1025",
            incident_type="Cardiac emergency",
            incident_location="Pune Station Road",
            destination="City Heart Hospital",
        )),
        ("CASE-PEDIATRIC-03", CaseCreate(
            ambulance_id="AMB-PED-307",
            ambulance_type="Neonatal / Pediatric",
            age=7,
            gender="Male",
            patient_id="PL-1026",
            incident_type="Pediatric emergency",
            incident_location="Delhi East District",
            destination="Children's Emergency Centre",
        )),
    ]
    cases = [reset_demo_record(case_id, item) for case_id, item in demos]
    demo_phrases = {
        "CASE-TRAUMA-01": [
            "We have a 19-year-old male road accident patient.",
            "Accident occurred at 10:15 am. Patient has a neck injury and active bleeding.",
            "Blood pressure is 90/60, pulse 110, oxygen saturation 92%, oxygen administered.",
            "Blood pressure has dropped to 80/50. Severe bleeding continues.",
            "We are five minutes away from the hospital.",
        ],
        "CASE-CARDIAC-02": [
            "We have a 58-year-old female with chest discomfort and breathlessness.",
            "Blood pressure is 150/95, pulse 118, oxygen saturation 89%. Oxygen administered.",
            "Oxygen saturation has improved to 94 percent.",
            "We are eight minutes away from the hospital.",
        ],
        "CASE-PEDIATRIC-03": [
            "We have a 7-year-old male with fever and respiratory distress.",
            "Pulse 132, oxygen saturation 91%, respiratory rate 34.",
            "Patient remains in respiratory distress.",
            "We are six minutes away from the hospital.",
        ],
    }
    for case_id, phrases in demo_phrases.items():
        for index, phrase in enumerate(phrases):
            await add_transcript(
                case_id,
                TranscriptInput(
                    transcript=phrase,
                    source="demo",
                    transcript_id=f"{case_id}-SEED-{index + 1}",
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


def supersede_resolved_requirements(
    case_id: str,
    case: dict,
    events: list[dict],
    fields: dict,
    current_event_id: str,
) -> None:
    uncertain = {
        normalize_extraction_field(field)
        for field in fields.get("uncertain_fields", [])
    }
    manually_managed = {
        normalize_extraction_field(field)
        for field in case.get("manual_fields", [])
    }
    updates = set()
    for field, value in fields.items():
        normalized = normalize_extraction_field(field)
        if (
            field in {
                "uncertain_fields", "uncertain_values", "missing_information",
                "changes_detected", "field_assessments", "conditions",
            }
            or normalized in uncertain
            or normalized in manually_managed
            or value in (None, [], "")
        ):
            continue
        updates.add(normalized)
        if field == "medications":
            updates.update(
                f"medication:{clean_text(item.get('name', '')).casefold()}"
                for item in value
                if item.get("name")
            )

    changed_events = []
    for event in events:
        if event.get("id") == current_event_id:
            continue
        changed = False
        for requirement in event.get("requires_verification", []):
            field = normalize_extraction_field(requirement.get("field", ""))
            if field in updates and requirement.get("status") in ("pending", "uncertain"):
                requirement["status"] = "superseded"
                changed = True
        if not changed:
            continue
        statuses = [
            item.get("status") for item in event.get("requires_verification", [])
        ]
        event["verification_status"] = (
            "pending_verification"
            if any(status in ("pending", "uncertain") for status in statuses)
            else "superseded"
            if "superseded" in statuses
            else "confirmed"
        )
        changed_events.append(event)
        for observation in case.get("observations", []):
            if observation.get("timestamp") == event.get("timestamp"):
                observation["status"] = event["verification_status"]

    if changed_events:
        with db() as conn:
            conn.executemany(
                "UPDATE events SET data=? WHERE id=? AND case_id=?",
                [
                    (json.dumps(event), event["id"], case_id)
                    for event in changed_events
                ],
            )


@app.post("/api/cases/{case_id}/transcript")
async def add_transcript(case_id: str, payload: TranscriptInput):
    async with case_lock(case_id):
        return await _add_transcript_locked(case_id, payload)


async def _add_transcript_locked(case_id: str, payload: TranscriptInput):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Cannot add transcript to a closed case.")
    for key in (
        "conditions", "reported_symptoms", "reported_injuries", "reported_conditions", "clinical_categories",
        "clinical_context", "interventions", "hospital_handover_items",
        "suspected_conditions", "confirmed_diagnoses", "missing_information",
        "changes_detected", "uncertain_fields", "procedures", "medications", "vital_history",
        "observations", "corrections", "manual_fields", "handover_notes",
    ):
        case.setdefault(key, [])
    case.setdefault("patient", {})
    case.setdefault("incident", {})
    case.setdefault("patient_status", None)
    case.setdefault("vitals", {})
    case.setdefault("clarification_requests", [])
    normalized = clean_text(payload.transcript)
    if not normalized:
        raise HTTPException(400, "Transcript cannot be empty")

    clarification = None
    if payload.clarification_request_id:
        clarification = next(
            (item for item in case["clarification_requests"] if item.get("id") == payload.clarification_request_id),
            None,
        )
        if clarification is None:
            raise HTTPException(404, "Clarification request not found for this patient case.")
        if clarification.get("status") not in ("requested", "response_received"):
            raise HTTPException(409, "This clarification is already resolved.")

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

    fields, processing_engine, structured_result = await asyncio.to_thread(
        extract_with_fallback, payload.transcript, case,
    )
    identity_result = identity_disposition(case, fields)
    if identity_result == "clarify":
        raise HTTPException(
            409,
            "The transcript conflicts with this patient's identity. No patient data was changed; confirm the patient or start a separate case.",
        )
    if identity_result == "new":
        case = create_identity_case(case, fields)
        case_id = case["id"]
        existing_events = []
    extracted_patient_id = fields.get("patient_id")
    if extracted_patient_id and patient_id_conflict(extracted_patient_id, case_id):
        fields.pop("patient_id", None)
        fields["uncertain_fields"] = list(dict.fromkeys(fields.get("uncertain_fields", []) + ["patient_id"]))
        fields.setdefault("uncertain_values", {})["patient_id"] = extracted_patient_id
        if structured_result is not None:
            structured_result["patient_demographics"]["patient_id"] = None
            structured_result["uncertain_fields"] = fields["uncertain_fields"]
    parsed_text = clean_text(payload.transcript)
    now = utc_now()
    event_id = f"EVT-{uuid.uuid4().hex[:16]}"
    event = {
        "id": event_id,
        "timestamp": now,
        "source_transcript": payload.transcript,
        "source": payload.source,
        "event_type": "clarification_response" if clarification else "transcript",
        "language": payload.language,
        "transcript_id": transcript_id,
        "case_id": case_id,
        "extracted": fields,
        "structured_extraction": structured_result,
        "processing_engine": processing_engine,
        "verification_status": "reported",
        "requires_verification": [],
        "original": json.loads(json.dumps(fields)),
        "correction": None,
        "clarification_request_id": clarification.get("id") if clarification else None,
    }
    event["field_assessments"] = build_field_assessments(fields, payload.transcript)
    event["original_field_assessments"] = json.loads(json.dumps(event["field_assessments"]))
    if structured_result is not None:
        structured_result["field_assessments"] = event["field_assessments"]

    critical = []
    for key in fields.get("uncertain_fields", []):
        if key not in {item["field"] for item in event["requires_verification"]}:
            uncertain_values = fields.get("uncertain_values", {})
            event["requires_verification"].append({
                "field": key,
                "value": uncertain_values.get(key, fields.get(key)),
                "status": "pending",
            })
            event["verification_status"] = "pending_verification"
            if key not in critical:
                critical.append(key)
    if not event["requires_verification"] and not event["field_assessments"]:
        event["verification_status"] = "ignored"
    supersede_resolved_requirements(
        case_id,
        case,
        existing_events,
        fields,
        event_id,
    )

    case.setdefault("patient_field_updated_at", {})
    if "patient_name" in fields and "patient_name" not in case["manual_fields"]:
        case["patient"]["name"] = fields["patient_name"]
        case["patient_field_updated_at"]["name"] = now
    if "age" in fields and "age" not in case["manual_fields"]:
        case["patient"]["age"] = fields["age"]
        case["patient_field_updated_at"]["age"] = now
    if "gender" in fields and "gender" not in case["manual_fields"]:
        case["patient"]["gender"] = fields["gender"]
        case["patient_field_updated_at"]["gender"] = now
    if "patient_id" in fields and "patient_id" not in case["manual_fields"]:
        if case["patient"].get("patient_id_generated"):
            case["patient"]["external_identifier"] = fields["patient_id"]
        else:
            case["patient"]["patient_id"] = fields["patient_id"]
            case["patient_field_updated_at"]["patient_id"] = now
    if "incident_type" in fields:
        case["incident"]["type"] = fields["incident_type"]
    if "incident_mechanism" in fields:
        case["incident"]["mechanism"] = fields["incident_mechanism"]
    if "incident_location" in fields:
        case["incident"]["location"] = fields["incident_location"]
    if "incident_time" in fields:
        case["incident"]["time"] = fields["incident_time"]
    if "eta_minutes" in fields:
        case["eta_minutes"] = fields["eta_minutes"]
        case["estimated_arrival_minutes"] = fields["eta_minutes"]
    if "conditions" in fields:
        for condition in fields["conditions"]:
            if condition not in case["conditions"]:
                case["conditions"].append(condition)
    for key in (
        "reported_symptoms", "reported_injuries", "reported_conditions", "clinical_categories",
        "clinical_context", "suspected_conditions", "confirmed_diagnoses", "missing_information",
        "changes_detected",
    ):
        for item in fields.get(key, []):
            if item not in case[key]:
                case[key].append(item)
    derived_categories = derive_clinical_categories(
        " ".join(
            case["conditions"]
            + case["reported_conditions"]
            + case["reported_symptoms"]
            + case["reported_injuries"]
            + [case.get("incident", {}).get("type") or ""]
        ),
        case["reported_symptoms"],
        case["reported_injuries"],
    )
    case["clinical_categories"] = list(dict.fromkeys(
        case["clinical_categories"] + derived_categories
    ))
    current_uncertainties = set(fields.get("uncertain_fields", []))
    newly_reported = set(fields)
    resolved_uncertainties = {
        field for field in case["uncertain_fields"]
        if field in newly_reported and field not in current_uncertainties
    }
    for field in case["uncertain_fields"]:
        if not field.startswith("medication:") or field in current_uncertainties:
            continue
        medication_name = field.split(":", 1)[1]
        if any(
            clean_text(item.get("name", "")).casefold() == medication_name
            and item.get("dosage")
            for item in fields.get("medications", [])
        ):
            resolved_uncertainties.add(field)
    case["uncertain_fields"] = list(dict.fromkeys(
        [field for field in case["uncertain_fields"] if field not in resolved_uncertainties]
        + fields.get("uncertain_fields", [])
    ))
    case["changes_detected"] = list(dict.fromkeys(
        case["changes_detected"] + fields.get("changes_detected", [])
    ))
    case["processing_engine"] = processing_engine
    if "procedures" in fields:
        for procedure in fields["procedures"]:
            if not any(
                procedure_match_key(existing) == procedure_match_key(procedure)
                for existing in case["procedures"]
            ):
                case["procedures"].append(procedure)
    for intervention in fields.get("interventions", []):
        if not any(
            item.get("name") == intervention.get("name")
            and item.get("status") == intervention.get("status")
            for item in case["interventions"]
        ):
            case["interventions"].append({
                **intervention,
                "verification_status": "REPORTED",
            })
    if "patient_status" in fields:
        case["patient_status"] = fields["patient_status"]
    for note in fields.get("handover_notes", []):
        if note not in case["handover_notes"]:
            case["handover_notes"].append(note)
    for item in fields.get("hospital_handover_items", []):
        if not any(
            entry.get("note") == item.get("note")
            and entry.get("status") == item.get("status")
            for entry in case["hospital_handover_items"]
        ):
            case["hospital_handover_items"].append({
                **item,
                "verification_status": "REPORTED",
            })
    if "medications" in fields:
        for medication in fields["medications"]:
            key = clean_text(medication.get("name", "")).casefold()
            existing_medication = next(
                (
                    item for item in case["medications"]
                    if clean_text(item.get("name", "")).casefold() == key
                    and item.get("status", "reported") == medication.get("status", "reported")
                ),
                None,
            )
            if existing_medication is None:
                case["medications"].append({
                    **medication,
                    "verification_status": "REPORTED",
                })
            else:
                for medication_key, value in medication.items():
                    if value is not None:
                        existing_medication[medication_key] = value

    vital_snapshot = {}
    for key in (
        "bp", "systolic", "diastolic", "pulse", "spo2", "respiratory_rate",
        "temperature", "blood_glucose", "gcs", "blood_type",
    ):
        if key in fields:
            vital_snapshot[key] = fields[key]
            status = "pending_verification" if key in critical else "reported"
            if key in fields.get("uncertain_fields", []):
                status = "pending_verification"
            manually_managed_bp = key in ("systolic", "diastolic") and "bp" in case["manual_fields"]
            if key not in case["manual_fields"] and not manually_managed_bp:
                case["vitals"][key] = {
                    "value": fields[key],
                    "status": status,
                    "verification_status": (
                        "PENDING_VERIFICATION" if status == "pending_verification" else "REPORTED"
                    ),
                    "updated_at": now,
                }
    if vital_snapshot:
        case["vital_history"].append({"timestamp": now, **vital_snapshot})

    if clarification:
        clarification["status"] = "response_received"
        clarification["responded_at"] = now
        clarification["response_event_id"] = event_id
        previous_response = clarification.get("response_transcript", "")
        clarification["response_transcript"] = (
            f"{previous_response}\n{payload.transcript}" if previous_response else payload.transcript
        )
        case["handover_status"] = "Clarification response received"
    elif case.get("handover_status") not in ("Awaiting acknowledgement", "Clarification requested"):
        case["handover_status"] = "Awaiting review"
        case.pop("acknowledged_at", None)
    case["handover_review"] = None

    case["observations"].append({
        "timestamp": now,
        "text": payload.transcript,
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
    return {
        "case": result,
        "event": event,
        "critical_values": critical,
        "processing_engine": processing_engine,
        "identity_action": "new_case_created" if identity_result == "new" else "updated",
    }


def sync_structured_event(target: dict, field: str, value, case: dict) -> None:
    structured = target.get("structured_extraction")
    if not isinstance(structured, dict):
        return
    if field in (
        "bp", "pulse", "spo2", "respiratory_rate", "temperature",
        "blood_glucose", "blood_type", "gcs",
    ):
        structured.setdefault("vitals", {})[field] = value
        if field == "bp" and valid_bp_value(str(value)):
            systolic, diastolic = (int(item) for item in str(value).split("/"))
            structured["vitals"]["systolic"] = systolic
            structured["vitals"]["diastolic"] = diastolic
    elif field in ("age", "gender", "patient_name", "patient_id"):
        demographic_key = "name" if field == "patient_name" else field
        structured.setdefault("patient_demographics", {})[demographic_key] = value
    elif field == "eta_minutes":
        structured["eta_minutes"] = value
    elif field in ("incident_type", "incident_time", "incident_location"):
        key = "location" if field == "incident_location" else field
        structured.setdefault("incident_details", {})[key] = value
    elif field in (
        "reported_symptoms", "reported_injuries", "reported_conditions", "clinical_categories",
        "suspected_conditions", "confirmed_diagnoses", "procedures", "observations",
    ):
        key = "procedures_performed" if field == "procedures" else field
        structured[key] = [
            item.strip() for item in str(value).split(";") if item.strip()
        ]
    elif field.startswith("medication:") or field == "medications":
        structured["medications_mentioned"] = [
            {"name": item.get("name"), "dosage": item.get("dosage"), "uncertain": False}
            for item in case.get("medications", [])
        ]

    structured["uncertain_fields"] = [
        item for item in structured.get("uncertain_fields", [])
        if normalize_extraction_field(item) != field
    ]
    for assessment in target.get("field_assessments", []):
        if normalize_extraction_field(
            assessment.get("field_name") or assessment.get("field", "")
        ) == field:
            assessment["value"] = str(verification_candidate_text(value))
            assessment["certainty"] = "explicit"
            assessment["verification_status"] = (
                "CORRECTED" if (target.get("correction") or {}).get("action") == "correction"
                else "CONFIRMED"
            )
            assessment["action"] = "UPDATE"


@app.post("/api/cases/{case_id}/verify")
async def verify_event(case_id: str, payload: VerificationInput):
    async with case_lock(case_id):
        return await _verify_event_locked(case_id, payload)


async def _verify_event_locked(case_id: str, payload: VerificationInput):
    case = load_case(case_id)
    case.setdefault("manual_fields", [])
    case.setdefault("corrections", [])
    case.setdefault("observations", [])
    case.setdefault("patient", {})
    case.setdefault("incident", {})
    case.setdefault("vitals", {})
    case.setdefault("vital_history", [])
    case.setdefault("uncertain_details", {})
    case["handover_review"] = None
    if case.get("handover_status") not in ("Awaiting acknowledgement", "Clarification requested"):
        case["handover_status"] = "Awaiting review"
        case.pop("acknowledged_at", None)
    events = event_list(case_id)
    target = next((event for event in events if event["id"] == payload.event_id), None)
    if not target:
        raise HTTPException(404, "Event not found")
    field = normalize_extraction_field(payload.field or "")
    requirement = next(
        (
            item for item in target.get("requires_verification", [])
            if normalize_extraction_field(item.get("field", "")) == field
        ),
        None,
    )
    if requirement is None:
        raise HTTPException(400, "The selected field is not pending verification for this event")
    if requirement.get("status") not in ("pending", "uncertain"):
        raise HTTPException(409, "This field has already been verified.")

    now = utc_now()
    previous_value = requirement.get("value")
    raw_value = payload.confirmed_value if payload.action == "correction" else previous_value
    if raw_value is None or raw_value == "":
        raise HTTPException(422, "No extracted value is available; correct the field before confirming it.")

    vital_fields = (
        "bp", "spo2", "pulse", "respiratory_rate", "temperature",
        "blood_glucose", "blood_type", "gcs",
    )
    if field in vital_fields:
        corrected_value = validated_vital_value(field, str(raw_value))
    elif field == "age":
        try:
            corrected_value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, "Age must be a whole number.") from exc
        if not 0 <= corrected_value <= 120:
            raise HTTPException(422, "Age is outside accepted validation bounds.")
        case["patient"]["age"] = corrected_value
        case.setdefault("patient_field_updated_at", {})["age"] = now
    elif field == "gender":
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "Gender cannot be empty.")
        case["patient"]["gender"] = corrected_value
        case.setdefault("patient_field_updated_at", {})["gender"] = now
    elif field == "patient_name":
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "Patient name cannot be empty.")
        case["patient"]["name"] = corrected_value
        case.setdefault("patient_field_updated_at", {})["name"] = now
    elif field == "eta_minutes":
        try:
            corrected_value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, "ETA must be a whole number of minutes.") from exc
        if not 0 <= corrected_value <= 1440:
            raise HTTPException(422, "ETA is outside accepted validation bounds.")
        case["eta_minutes"] = corrected_value
        case["estimated_arrival_minutes"] = corrected_value
    elif field in ("incident_type", "incident_location", "incident_time", "incident_mechanism"):
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "The confirmed value cannot be empty.")
        incident_key = {
            "incident_type": "type",
            "incident_location": "location",
            "incident_time": "time",
            "incident_mechanism": "mechanism",
        }[field]
        case["incident"][incident_key] = corrected_value
    elif field == "patient_id":
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "Patient ID cannot be empty.")
        if patient_id_conflict(corrected_value, case_id):
            raise HTTPException(409, f"Patient ID {corrected_value} is already assigned to another case.")
        if case["patient"].get("patient_id_generated"):
            case["patient"]["external_identifier"] = corrected_value
        else:
            case["patient"]["patient_id"] = corrected_value
        case.setdefault("patient_field_updated_at", {})["patient_id"] = now
    elif field.startswith("medication:"):
        corrected_value = clean_text(str(raw_value))
        medication_name = field.split(":", 1)[1].strip()
        if not medication_name:
            raise HTTPException(422, "Medication name is missing.")
        dose_match = re.search(
            r"(\d+(?:\.\d+)?\s*(?:mg|mcg|ml|units))\b",
            corrected_value,
            flags=re.IGNORECASE,
        )
        medication = next(
            (
                item for item in case.get("medications", [])
                if clean_text(item.get("name", "")).casefold() == medication_name
            ),
            None,
        )
        if medication is None:
            medication = {"name": medication_name.title(), "dosage": None}
            case.setdefault("medications", []).append(medication)
        if dose_match:
            medication["dosage"] = dose_match.group(1)
        corrected_value = f"{medication['name']}{' ' + medication['dosage'] if medication.get('dosage') else ''}"
    elif field in (
        "reported_symptoms", "reported_injuries", "reported_conditions", "clinical_categories",
        "suspected_conditions", "confirmed_diagnoses", "conditions", "observations", "procedures",
    ):
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "The confirmed value cannot be empty.")
        target_field = "conditions" if field == "observations" else field
        values = case.setdefault(target_field, [])
        if payload.action == "correction" and isinstance(previous_value, str):
            values[:] = [item for item in values if item != previous_value]
        for item in (part.strip() for part in corrected_value.split(";")):
            if item and item not in values:
                values.append(item)
        if field in ("reported_symptoms", "reported_injuries"):
            case["clinical_categories"] = derive_clinical_categories(
                " ".join(
                    case["reported_symptoms"]
                    + case["reported_injuries"]
                    + [case.get("incident", {}).get("type") or ""]
                ),
                case["reported_symptoms"],
                case["reported_injuries"],
            )
    else:
        corrected_value = clean_text(str(raw_value))
        if not corrected_value:
            raise HTTPException(422, "The confirmed value cannot be empty.")
        case["uncertain_details"][field] = corrected_value

    requirement["value"] = corrected_value
    requirement["status"] = "confirmed"
    requirement_statuses = [
        item.get("status") for item in target["requires_verification"]
    ]
    target["verification_status"] = (
        "pending_verification"
        if any(status in ("pending", "uncertain") for status in requirement_statuses)
        else "superseded"
        if "superseded" in requirement_statuses
        else "corrected"
        if payload.action == "correction" or any(
            item.get("action") == "correction"
            for item in target.get("corrections", [])
        )
        else "confirmed"
    )
    for observation in case.get("observations", []):
        if observation.get("timestamp") == target.get("timestamp"):
            observation["status"] = target["verification_status"]
    correction = {
        "field": field,
        "action": payload.action,
        "value": corrected_value,
        "previous_value": previous_value,
        "timestamp": now,
    }
    target.setdefault("corrections", []).append(correction)
    target["correction"] = correction
    target.setdefault("extracted", {})[field] = corrected_value
    target["extracted"]["uncertain_fields"] = [
        item for item in target["extracted"].get("uncertain_fields", [])
        if normalize_extraction_field(item) != field
    ]
    target["extracted"].setdefault("uncertain_values", {}).pop(field, None)
    if payload.action == "correction":
        case["corrections"].append(correction)
        if field not in case["manual_fields"]:
            case["manual_fields"].append(field)
        case["observations"].append({
            "timestamp": now,
            "text": f"Correction recorded: {field} updated to {corrected_value}.",
            "status": "confirmed",
        })

    if field in vital_fields:
        latest = case["vitals"].get(field)
        if not latest or target.get("timestamp", "") >= latest.get("updated_at", ""):
            case["vitals"][field] = {
                "value": corrected_value,
                "status": "corrected" if payload.action == "correction" else "confirmed",
                "verification_status": "CORRECTED" if payload.action == "correction" else "CONFIRMED",
                "updated_at": now,
            }
            if field == "bp":
                systolic, diastolic = (int(value) for value in corrected_value.split("/"))
                for vital_field, vital_value in (("systolic", systolic), ("diastolic", diastolic)):
                    case["vitals"][vital_field] = {
                        "value": vital_value,
                        "status": "corrected" if payload.action == "correction" else "confirmed",
                        "verification_status": "CORRECTED" if payload.action == "correction" else "CONFIRMED",
                        "updated_at": now,
                    }
        snapshot = next(
            (
                item for item in case["vital_history"]
                if item.get("timestamp") == target.get("timestamp")
            ),
            None,
        )
        if snapshot is None:
            snapshot = {"timestamp": target.get("timestamp"), field: corrected_value}
            case["vital_history"].append(snapshot)
            case["vital_history"].sort(key=lambda item: item.get("timestamp", ""))
        elif field not in snapshot:
            snapshot[field] = corrected_value
        if field == "bp":
            systolic, diastolic = (int(value) for value in corrected_value.split("/"))
            snapshot["systolic"] = systolic
            snapshot["diastolic"] = diastolic
        if payload.action == "correction":
            snapshot.setdefault("corrections", []).append(correction)
    if field in case.get("uncertain_fields", []) or field in vital_fields:
        case["uncertain_fields"] = [
            item for item in case["uncertain_fields"]
            if normalize_extraction_field(item) != field
        ]
    sync_structured_event(target, field, corrected_value, case)
    with db() as conn:
        conn.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(target), payload.event_id))

    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "case_updated", "case": result})
    return result


@app.post("/api/cases/{case_id}/corrections")
async def add_correction(case_id: str, payload: CorrectionInput):
    async with case_lock(case_id):
        return await _add_correction_locked(case_id, payload)


async def _add_correction_locked(case_id: str, payload: CorrectionInput):
    case = load_case(case_id)
    case.setdefault("manual_fields", [])
    case.setdefault("corrections", [])
    case.setdefault("patient", {})
    case.setdefault("vitals", {})
    case.setdefault("vital_history", [])
    case.setdefault("observations", [])
    case["handover_review"] = None
    if case.get("handover_status") not in ("Awaiting acknowledgement", "Clarification requested"):
        case["handover_status"] = "Awaiting review"
        case.pop("acknowledged_at", None)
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
    if field_key in ("age", "gender", "patient id", "patient name", "patient_name"):
        key = {"patient id": "patient_id", "patient name": "patient_name"}.get(field_key, field_key)
        if key == "age":
            try:
                age = int(payload.value)
            except ValueError as exc:
                raise HTTPException(422, "Age must be a whole number.") from exc
            if not 0 <= age <= 120:
                raise HTTPException(422, "Age is outside accepted validation bounds.")
            correction["value"] = age
            case["patient"][key] = age
        elif key == "patient_id":
            patient_id = payload.value.strip()
            if patient_id and patient_id_conflict(patient_id, case_id):
                raise HTTPException(409, f"Patient ID {patient_id} is already assigned to another case.")
            if case["patient"].get("patient_id_generated"):
                case["patient"]["external_identifier"] = patient_id or None
            else:
                case["patient"][key] = patient_id or None
            correction["value"] = patient_id or None
        elif key == "patient_name":
            patient_name = payload.value.strip()
            case["patient"]["name"] = patient_name or None
            correction["value"] = patient_name or None
        else:
            case["patient"][key] = payload.value
        if key in ("age", "gender", "patient_name", "patient_id"):
            timestamp_key = "name" if key == "patient_name" else key
            case.setdefault("patient_field_updated_at", {})[timestamp_key] = now
        if key not in case["manual_fields"]:
            case["manual_fields"].append(key)
    vital_key = {
        "bp": "bp", "blood pressure": "bp",
        "pulse": "pulse", "heart rate": "pulse", "hr": "pulse",
        "spo2": "spo2", "spo₂": "spo2", "oxygen saturation": "spo2",
        "respiratory rate": "respiratory_rate", "rr": "respiratory_rate",
        "temperature": "temperature", "temp": "temperature",
        "blood glucose": "blood_glucose", "glucose": "blood_glucose",
        "blood type": "blood_type", "blood group": "blood_type",
        "gcs": "gcs",
    }.get(field_key)
    if vital_key:
        normalized_value = validated_vital_value(vital_key, payload.value)
        correction["value"] = normalized_value
        case["vitals"][vital_key] = {
            "value": normalized_value, "status": "corrected",
            "verification_status": "CORRECTED", "updated_at": now,
        }
        snapshot = {"timestamp": now, vital_key: normalized_value}
        if vital_key == "bp":
            systolic, diastolic = (int(value) for value in normalized_value.split("/"))
            snapshot["systolic"] = systolic
            snapshot["diastolic"] = diastolic
            case["vitals"]["systolic"] = {
                "value": systolic, "status": "corrected",
                "verification_status": "CORRECTED", "updated_at": now,
            }
            case["vitals"]["diastolic"] = {
                "value": diastolic, "status": "corrected",
                "verification_status": "CORRECTED", "updated_at": now,
            }
        case["vital_history"].append(snapshot)
        case["uncertain_fields"] = [
            item for item in case.get("uncertain_fields", []) if item != vital_key
        ]
        if vital_key not in case["manual_fields"]:
            case["manual_fields"].append(vital_key)
    elif field_key not in ("age", "gender", "patient id", "patient name", "patient_name"):
        raise HTTPException(422, f"Unsupported correction field: {payload.field}")
    case["observations"].append({
        "timestamp": now,
        "text": f"Manual correction: {payload.field} updated to {correction['value']}.",
        "status": "confirmed",
    })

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
        "verification_status": "corrected",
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


def store_handover_review(case: dict, events: list[dict], audit: bool) -> dict:
    current_events = events
    if audit:
        append_handover_event(case,         "handover_review", "Hospital staff reviewed the current patient handover.")
        current_events = event_list(case["id"])
    review = handover_review(case, current_events)
    case["handover_review"] = {
        "reviewed_at": utc_now(),
        "reviewed_event_ids": [event["id"] for event in current_events],
        "findings": review["findings"],
    }
    case["handover_status"] = (
        "Review required" if review["required_issues"] else "Ready for acknowledgement"
    )
    save_case(case)
    review["reviewed_at"] = case["handover_review"]["reviewed_at"]
    review["reviewed_event_ids"] = case["handover_review"]["reviewed_event_ids"]
    return review


@app.post("/api/cases/{case_id}/handover-review")
async def review_case(case_id: str):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Cannot review a closed case.")
    review = store_handover_review(case, event_list(case_id), audit=True)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "handover_reviewed", "case": result})
    return {"case": result, "review": review}


@app.post("/api/cases/{case_id}/clarifications")
async def request_clarification(case_id: str, payload: ClarificationInput):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Cannot request clarification on a closed case.")
    case.setdefault("clarification_requests", [])
    findings = handover_review(case, event_list(case_id))
    matching_issue = next(
        (
            issue for issue in findings["required_issues"]
            if issue["field"].casefold() == payload.field.strip().casefold()
        ),
        None,
    )
    if matching_issue is None:
        raise HTTPException(409, "Clarification requests must target an unresolved required review issue.")
    if any(
        item.get("field", "").casefold() == matching_issue["field"].casefold()
        and item.get("status") in ("requested", "response_received")
        for item in case["clarification_requests"]
    ):
        raise HTTPException(409, "A clarification request for this field is already open.")
    now = utc_now()
    request_id = f"CLR-{uuid.uuid4().hex[:12].upper()}"
    clarification = {
        "id": request_id,
        "field": matching_issue["field"],
        "reason": clean_text(payload.reason),
        "status": "requested",
        "requested_at": now,
        "responded_at": None,
        "response_event_id": None,
        "resolved_at": None,
    }
    case["clarification_requests"].append(clarification)
    append_handover_event(
        case,
        "clarification_request",
        f"Hospital requested clarification for {clarification['field']}: {clarification['reason']}",
        {"clarification_request_id": request_id, "field": clarification["field"]},
    )
    case["handover_review"] = None
    case["handover_status"] = "Clarification requested"
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "clarification_requested", "case": result})
    return {"case": result, "clarification": clarification}


@app.post("/api/cases/{case_id}/clarifications/{request_id}/resolve")
async def resolve_clarification(case_id: str, request_id: str):
    case = load_case(case_id)
    case.setdefault("clarification_requests", [])
    clarification = next(
        (item for item in case["clarification_requests"] if item.get("id") == request_id),
        None,
    )
    if clarification is None:
        raise HTTPException(404, "Clarification request not found for this patient case.")
    if clarification.get("status") != "response_received":
        raise HTTPException(409, "The paramedic must submit a response before this clarification can be resolved.")
    events = event_list(case_id)
    response_event = next(
        (event for event in events if event["id"] == clarification.get("response_event_id")),
        None,
    )
    if response_event is None:
        raise HTTPException(409, "The clarification response event is missing.")

    field = clarification["field"]
    event_value = response_event.get("extracted", {}).get(field)
    if field in ("bp", "spo2", "pulse", "respiratory_rate"):
        current_vital = case.get("vitals", {}).get(field)
        if event_value is None or not current_vital or current_vital.get("value") != event_value:
            raise HTTPException(
                409,
                f"The response did not contain a validated {field} value matching the current report. Request a clearer repeat through the transcript field.",
            )
    if field in ("bp", "spo2", "pulse", "respiratory_rate") and event_value is not None:
        case.setdefault("vitals", {})
        current_vital = case["vitals"].get(field)
        if current_vital and current_vital.get("value") == event_value:
            current_vital["status"] = "confirmed"
            for event in events:
                is_latest_response = event["id"] == response_event["id"]
                changed = False
                for requirement in event.get("requires_verification", []):
                    if requirement.get("field") != field or requirement.get("status") != "pending":
                        continue
                    if is_latest_response:
                        requirement["status"] = "confirmed"
                    elif event.get("timestamp", "") < response_event.get("timestamp", ""):
                        requirement["status"] = "superseded"
                    changed = True
                if changed:
                    statuses = [item.get("status") for item in event.get("requires_verification", [])]
                    event["verification_status"] = (
                        "pending_verification"
                        if any(status in ("pending", "uncertain") for status in statuses)
                        else "superseded"
                        if any(status == "superseded" for status in statuses)
                        else "confirmed"
                    )
                    with db() as conn:
                        conn.execute(
                            "UPDATE events SET data=? WHERE id=? AND case_id=?",
                            (json.dumps(event), event["id"], case_id),
                        )
                    for observation in case.get("observations", []):
                        if observation.get("timestamp") == event.get("timestamp"):
                            observation["status"] = event["verification_status"]
            case["uncertain_fields"] = [
                item for item in case.get("uncertain_fields", []) if item != field
            ]

    clarification["status"] = "resolved"
    clarification["resolved_at"] = utc_now()
    clarification["resolved_by"] = "hospital"
    append_handover_event(
        case,
        "clarification_resolved",
        f"Hospital reviewed and resolved the clarification for {field}.",
        {"clarification_request_id": request_id, "field": field},
    )
    case["handover_review"] = None
    case["handover_status"] = "Awaiting review"
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "clarification_resolved", "case": result})
    return result


@app.post("/api/cases/{case_id}/acknowledge")
async def acknowledge(case_id: str):
    case = load_case(case_id)
    if case.get("closed_at"):
        raise HTTPException(409, "Cannot acknowledge a closed case.")
    events = event_list(case_id)
    review_record = case.get("handover_review") or {}
    reviewed_ids = set(review_record.get("reviewed_event_ids", []))
    current_ids = {event["id"] for event in events}
    if not review_record or reviewed_ids != current_ids:
        review = store_handover_review(case, events, audit=False)
        result = dict(case)
        result["events"] = event_list(case_id)
        await manager.broadcast({"type": "handover_reviewed", "case": result})
        return {"acknowledged": False, "review_required": True, "case": result, "review": review}

    review = handover_review(case, events)
    if review["required_issues"]:
        case["handover_status"] = "Review required"
        case["handover_review"]["findings"] = review["findings"]
        save_case(case)
        result = dict(case)
        result["events"] = events
        await manager.broadcast({"type": "handover_reviewed", "case": result})
        return {"acknowledged": False, "review_required": True, "case": result, "review": review}

    case["handover_status"] = "Acknowledged"
    case["acknowledged_at"] = utc_now()
    append_handover_event(case, "handover_acknowledged", "Hospital acknowledged the reviewed patient handover.")
    save_case(case)
    result = dict(case)
    result["events"] = event_list(case_id)
    await manager.broadcast({"type": "acknowledged", "case": result})
    return {"acknowledged": True, "case": result, "review": review}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    origin = ws.headers.get("origin")
    if origin and origin.rstrip("/") not in configured_allowed_origins():
        await ws.close(code=1008, reason="Origin not allowed")
        return
    await manager.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(ws)
