import asyncio
import os
import sys
import importlib
import json
import sqlite3
import time
from urllib.error import HTTPError
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def make_client(tmp_path):
    os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
    from app.main import app
    return TestClient(app)


def test_create_event_extract_and_history(tmp_path):
    client = make_client(tmp_path)
    created = client.post("/api/cases", json={
        "ambulance_id": "AMB-TEST",
        "ambulance_type": "ALS",
        "destination": "Apollo Emergency",
    })
    assert created.status_code == 200
    case_id = created.json()["id"]

    spoken = client.post(
        f"/api/cases/{case_id}/transcript",
        json={"transcript": "We have a 19-year-old male road accident patient.", "source": "demo"},
    )
    assert spoken.status_code == 200
    assert spoken.json()["case"]["patient"]["age"] == 19
    assert spoken.json()["case"]["patient"]["gender"] == "Male"
    assert "Trauma reported" in spoken.json()["case"]["clinical_categories"]

    vitals = client.post(
        f"/api/cases/{case_id}/transcript",
        json={"transcript": "Blood pressure is 90/60, pulse 110, oxygen saturation 92%, oxygen administered.", "source": "demo"},
    )
    assert vitals.status_code == 200
    assert vitals.json()["case"]["vitals"]["bp"]["value"] == "90/60"
    assert vitals.json()["critical_values"] == []
    assert vitals.json()["event"]["verification_status"] == "reported"
    assert vitals.json()["event"]["requires_verification"] == []

    dropped = client.post(
        f"/api/cases/{case_id}/transcript",
        json={"transcript": "Patient's BP has dropped to 80/50. Severe bleeding continues.", "source": "demo"},
    )
    assert dropped.status_code == 200
    assert dropped.json()["case"]["vitals"]["bp"]["value"] == "80/50"
    assert len(dropped.json()["case"]["vital_history"]) == 2


def test_clear_voice_updates_write_patient_fields_without_verification(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    case = client.post("/api/cases", json={"ambulance_id": "AMB-VOICE-FIELDS"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": (
                "Patient is 26 years old female. Blood pressure is 80 60. "
                "Patient pulse is 135. SpO2 is 99. Symptoms are headache and blood in urine."
            ),
            "source": "wispr",
        },
    )
    assert result.status_code == 200
    body = result.json()
    assert body["case"]["patient"]["age"] == 26
    assert body["case"]["patient"]["gender"] == "Female"
    assert {
        field: body["case"]["vitals"][field]["value"]
        for field in ("bp", "pulse", "spo2")
    } == {"bp": "80/60", "pulse": 135, "spo2": 99}
    assert body["case"]["reported_symptoms"] == ["headache", "blood in urine"]
    assert body["critical_values"] == []
    assert body["event"]["requires_verification"] == []
    assert body["event"]["verification_status"] == "reported"
    assert body["case"]["observations"][-1]["status"] == "reported"
    assert all(
        body["case"]["vitals"][field]["status"] == "reported"
        for field in ("bp", "pulse", "spo2")
    )

    next_update = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Patient is 89 years old adult male.", "source": "wispr"},
    ).json()
    assert next_update["identity_action"] == "new_case_created"
    assert next_update["case"]["patient"]["age"] == 89
    assert next_update["case"]["patient"]["gender"] == "Male"
    assert "bp" not in next_update["case"]["vitals"]
    assert next_update["case"]["reported_symptoms"] == []
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["patient"]["age"] == 26
    assert persisted["patient"]["gender"] == "Female"
    assert persisted["vitals"]["bp"]["value"] == "80/60"
    assert len(persisted["events"]) == 1
    assert len(client.get("/api/cases").json()) == 2


def test_gemini_updates_clear_fields_and_only_queues_implausible_value(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    responses = [
        {
            "patient_demographics": {"age": 26, "gender": "female"},
            "reported_symptoms": ["headache", "blood in urine"],
            "reported_injuries": [],
            "clinical_categories": [],
            "suspected_conditions": [],
            "confirmed_diagnoses": [],
            "vitals": {"bp": "80/60", "pulse": 135, "spo2": 99},
            "medications_mentioned": [],
            "procedures_performed": [],
            "observations": [],
            "incident_details": {},
            "missing_information": [],
            "uncertain_fields": [],
            "changes_detected": [],
        },
        {
            "patient_demographics": {},
            "reported_symptoms": [],
            "reported_injuries": [],
            "clinical_categories": [],
            "suspected_conditions": [],
            "confirmed_diagnoses": [],
            "vitals": {"spo2": 250},
            "medications_mentioned": [],
            "procedures_performed": [],
            "observations": [],
            "incident_details": {},
            "missing_information": [],
            "uncertain_fields": [],
            "changes_detected": [],
        },
    ]

    class FakeResponse:
        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(self.value)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse(responses.pop(0)))
    case = client.post("/api/cases", json={"ambulance_id": "AMB-GEMINI-DECISIONS"}).json()
    valid = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": (
                "Patient is 26 years old female. Blood pressure is 80 60. "
                "Patient pulse is 135. SpO2 is 99. Symptoms are headache and blood in urine."
            ),
            "source": "wispr",
        },
    ).json()
    assert valid["processing_engine"] == "gemini"
    assert valid["case"]["patient"]["age"] == 26
    assert valid["case"]["patient"]["gender"] == "Female"
    assert {field: valid["case"]["vitals"][field]["value"] for field in ("bp", "pulse", "spo2")} == {
        "bp": "80/60", "pulse": 135, "spo2": 99,
    }
    assert valid["case"]["reported_symptoms"] == ["headache", "blood in urine"]
    assert valid["event"]["requires_verification"] == []
    assert all(item["action"] == "UPDATE" for item in valid["event"]["field_assessments"])

    invalid = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "SpO2 is 250.", "source": "wispr"},
    ).json()
    assert invalid["case"]["vitals"]["spo2"]["value"] == 99
    assert [item["field"] for item in invalid["event"]["requires_verification"]] == ["spo2"]
    assert invalid["event"]["field_assessments"][-1]["action"] == "CONFIRM"
    assert invalid["event"]["field_assessments"][-1]["certainty"] == "implausible"
    corrected = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": invalid["event"]["id"],
            "field": "spo2",
            "confirmed_value": "98",
            "action": "correction",
        },
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["spo2"]["value"] == 98
    assert corrected.json()["events"][-1]["requires_verification"][0]["status"] == "confirmed"
    assert corrected.json()["events"][-1]["structured_extraction"]["vitals"]["spo2"] == 98
    assert corrected.json()["events"][-1]["field_assessments"][-1]["value"] == "98"
    assert client.get(f"/api/cases/{case['id']}").json()["vitals"]["spo2"]["value"] == 98


def test_confirming_pending_demographic_updates_patient_record(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    extracted = {
        "patient_demographics": {"age": 26, "gender": "female"},
        "reported_symptoms": [],
        "reported_injuries": [],
        "clinical_categories": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {},
        "medications_mentioned": [],
        "procedures_performed": [],
        "observations": [],
        "incident_details": {},
        "missing_information": [],
        "uncertain_fields": ["age"],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(extracted)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-AGE-VERIFY"}).json()
    initial_revision = case["revision"]
    pending = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Patient is 26 years old female.", "source": "wispr"},
    ).json()
    assert pending["case"]["revision"] > initial_revision
    assert pending["case"]["patient"]["age"] is None
    requirement = pending["event"]["requires_verification"][0]
    assert requirement == {"field": "age", "value": 26, "status": "pending"}
    confirmed = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": pending["event"]["id"],
            "field": "age",
            "confirmed_value": "26",
            "action": "confirm",
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["patient"]["age"] == 26
    assert confirmed.json()["events"][0]["requires_verification"][0]["status"] == "confirmed"
    assert confirmed.json()["events"][0]["verification_status"] == "confirmed"
    assert confirmed.json()["observations"][0]["status"] == "confirmed"
    assert confirmed.json()["events"][0]["structured_extraction"]["patient_demographics"]["age"] == 26
    assessment = next(
        item for item in confirmed.json()["events"][0]["field_assessments"]
        if item["field"] == "age"
    )
    assert assessment["value"] == "26"
    assert assessment["action"] == "UPDATE"
    assert confirmed.json()["revision"] > pending["case"]["revision"]
    assert client.get(f"/api/cases/{case['id']}").json()["patient"]["age"] == 26


def test_voice_patient_name_and_id_map_to_identity_fields(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    case = client.post("/api/cases", json={"ambulance_id": "AMB-PATIENT-ID"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": "Patient name is Priya Sharma. Patient ID is PT-104.",
            "source": "wispr",
        },
    ).json()
    assert result["case"]["patient"]["name"] == "Priya Sharma"
    generated_patient_id = result["case"]["patient"]["patient_id"]
    assert generated_patient_id.startswith("PL-")
    assert result["case"]["patient"]["external_identifier"] == "PT-104"
    assert result["event"]["requires_verification"] == []

    other = client.post("/api/cases", json={"ambulance_id": "AMB-DUPLICATE-ID"}).json()
    duplicate = client.post(
        f"/api/cases/{other['id']}/transcript",
        json={"transcript": "Patient ID is PT-104.", "source": "wispr"},
    ).json()
    assert duplicate["case"]["patient"]["patient_id"].startswith("PL-")
    assert duplicate["case"]["patient"].get("external_identifier") is None
    assert duplicate["event"]["requires_verification"] == [
        {"field": "patient_id", "value": "PT-104", "status": "pending"},
    ]
    corrected = client.post(
        f"/api/cases/{other['id']}/verify",
        json={
            "event_id": duplicate["event"]["id"],
            "field": "patient_id",
            "confirmed_value": "PT-105",
            "action": "correction",
        },
    )
    assert corrected.status_code == 200
    assert corrected.json()["patient"]["patient_id"] == duplicate["case"]["patient"]["patient_id"]
    assert corrected.json()["patient"]["external_identifier"] == "PT-105"


def test_unusable_speech_is_recorded_as_ignored_without_field_updates(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    case = client.post("/api/cases", json={"ambulance_id": "AMB-IGNORE"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Radio check, unintelligible background conversation.", "source": "wispr"},
    ).json()
    assert result["event"]["verification_status"] == "ignored"
    assert result["event"]["field_assessments"] == []
    assert result["case"]["patient"]["age"] is None
    assert result["case"]["vitals"] == {}
    assert result["case"]["observations"][-1]["status"] == "ignored"


def test_new_clear_vital_supersedes_stale_pending_candidate(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    case = client.post("/api/cases", json={"ambulance_id": "AMB-SUPERSEDE"}).json()
    uncertain = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "SpO2 is 250.", "source": "wispr"},
    ).json()
    assert uncertain["event"]["verification_status"] == "pending_verification"
    latest = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "SpO2 is 98.", "source": "wispr"},
    ).json()
    assert latest["case"]["vitals"]["spo2"]["value"] == 98
    assert latest["event"]["requires_verification"] == []
    assert latest["case"]["events"][0]["requires_verification"][0]["status"] == "superseded"
    assert latest["case"]["events"][0]["verification_status"] == "superseded"
    assert latest["case"]["observations"][0]["status"] == "superseded"


def test_verification_correction_and_acknowledgement(tmp_path):
    client = make_client(tmp_path)
    case = client.post("/api/cases", json={"ambulance_id": "AMB-02"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Oxygen saturation is 250 percent.", "source": "demo"},
    ).json()
    event_id = result["event"]["id"]
    assert result["event"]["verification_status"] == "pending_verification"

    corrected = client.post(
        f"/api/cases/{case['id']}/verify",
        json={"event_id": event_id, "field": "spo2", "confirmed_value": "92", "action": "correction"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["spo2"]["value"] == 92
    assert corrected.json()["vital_history"][0]["spo2"] == 92
    assert corrected.json()["events"][0]["requires_verification"][0]["status"] == "confirmed"
    assert corrected.json()["events"][0]["verification_status"] == "corrected"
    assert corrected.json()["observations"][0]["status"] == "corrected"
    assert result["event"]["original"]["uncertain_values"]["spo2"] == 250
    duplicate = client.post(
        f"/api/cases/{case['id']}/verify",
        json={"event_id": event_id, "field": "spo2", "confirmed_value": "92", "action": "confirm"},
    )
    assert duplicate.status_code == 409
    assert any("Correction recorded" in item["text"] for item in corrected.json()["observations"])

    review = client.post(f"/api/cases/{case['id']}/handover-review")
    assert review.status_code == 200
    assert review.json()["review"]["required_issues"] == []
    acknowledged = client.post(f"/api/cases/{case['id']}/acknowledge")
    assert acknowledged.status_code == 200
    assert acknowledged.json()["acknowledged"] is True
    assert acknowledged.json()["case"]["handover_status"] == "Acknowledged"


def test_handover_requires_clarification_and_preserves_vital_history(tmp_path):
    client = make_client(tmp_path)
    first = client.post("/api/cases", json={"ambulance_id": "TN-CLAR-01"}).json()
    second = client.post("/api/cases", json={"ambulance_id": "TN-CLAR-02"}).json()
    first_id = first["id"]
    second_id = second["id"]

    earlier = client.post(f"/api/cases/{first_id}/transcript", json={
        "transcript": "Blood pressure is 90/60.", "source": "manual",
    }).json()["event"]
    later = client.post(f"/api/cases/{first_id}/transcript", json={
        "transcript": "Blood pressure has dropped to 80/50.", "source": "manual",
    }).json()["event"]
    unclear = client.post(f"/api/cases/{first_id}/transcript", json={
        "transcript": "Blood pressure is 80.", "source": "manual",
    }).json()["event"]
    assert unclear["verification_status"] == "pending_verification"
    review = client.post(f"/api/cases/{first_id}/handover-review").json()["review"]
    assert any(issue["field"] == "bp" and issue["required"] for issue in review["findings"])
    trend = next(issue for issue in review["findings"] if issue["field"] == "trend:bp")
    assert trend["required"] is False
    assert first["patient"]["patient_id"]
    assert review["can_acknowledge"] is False

    request = client.post(f"/api/cases/{first_id}/clarifications", json={
        "field": "bp", "reason": "Please confirm the latest blood pressure reading.",
    })
    assert request.status_code == 200
    request_id = request.json()["clarification"]["id"]
    wrong_case = client.post(f"/api/cases/{second_id}/transcript", json={
        "transcript": "Blood pressure rechecked: 80/50.",
        "source": "manual",
        "clarification_request_id": request_id,
    })
    assert wrong_case.status_code == 404

    unclear_response = client.post(f"/api/cases/{first_id}/transcript", json={
        "transcript": "The previous reading has been confirmed.",
        "source": "manual",
        "clarification_request_id": request_id,
    })
    assert unclear_response.status_code == 200
    unresolved = client.post(
        f"/api/cases/{first_id}/clarifications/{request_id}/resolve",
    )
    assert unresolved.status_code == 409
    assert client.get(f"/api/cases/{first_id}").json()["clarification_requests"][0]["status"] == "response_received"

    response = client.post(f"/api/cases/{first_id}/transcript", json={
        "transcript": "Blood pressure rechecked. Latest blood pressure is 80/50.",
        "source": "manual",
        "clarification_request_id": request_id,
    })
    assert response.status_code == 200
    assert response.json()["case"]["clarification_requests"][0]["status"] == "response_received"
    clarification = client.post(
        f"/api/cases/{first_id}/clarifications/{request_id}/resolve",
    )
    assert clarification.status_code == 200
    resolved = clarification.json()
    assert resolved["vitals"]["bp"]["value"] == "80/50"
    assert resolved["vitals"]["bp"]["status"] == "confirmed"
    assert resolved["clarification_requests"][0]["status"] == "resolved"
    assert resolved["vital_history"][0]["bp"] == "90/60"
    assert resolved["vital_history"][0]["bp"] == "90/60"
    assert resolved["vital_history"][-1]["bp"] == "80/50"
    assert resolved["events"][0]["source_transcript"] == "Blood pressure is 90/60."
    assert resolved["events"][0]["requires_verification"] == []
    assert resolved["events"][1]["source_transcript"] == "Blood pressure has dropped to 80/50."
    assert resolved["events"][2]["requires_verification"][0]["status"] == "superseded"

    final_review = client.post(f"/api/cases/{first_id}/handover-review").json()["review"]
    assert final_review["can_acknowledge"] is True
    final_ack = client.post(f"/api/cases/{first_id}/acknowledge").json()
    assert final_ack["acknowledged"] is True
    assert client.get(f"/api/cases/{second_id}").json()["vitals"] == {}


def test_review_flags_conflicting_medication_doses(tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    case = {
        "patient": {"age": 40, "patient_id": "PL-40"},
        "vitals": {},
        "vital_history": [],
        "medications": [
            {"name": "Aspirin", "dosage": "75 mg"},
            {"name": "Aspirin", "dosage": "150 mg"},
        ],
        "clarification_requests": [],
        "uncertain_fields": [],
    }
    review = main.handover_review(case, [])
    medication_issue = next(issue for issue in review["required_issues"] if issue["field"] == "medication:aspirin")
    assert medication_issue["required"] is True


def test_review_flags_transcript_report_mismatch(tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    case = {
        "patient": {"age": 58, "patient_id": "PL-58"},
        "vitals": {
            "bp": {
                "value": "80/50",
                "status": "confirmed",
                "updated_at": "2026-01-01T10:00:00+00:00",
            },
        },
        "vital_history": [],
        "medications": [],
        "clarification_requests": [],
        "uncertain_fields": [],
    }
    events = [{
        "id": "EVT-MISMATCH",
        "timestamp": "2026-01-01T10:01:00+00:00",
        "source_transcript": "Blood pressure is 90/60.",
        "extracted": {"bp": "90/60"},
        "requires_verification": [],
    }]
    review = main.handover_review(case, events)
    mismatch = next(issue for issue in review["required_issues"] if issue["field"] == "bp")
    assert "differs between transcript and report" in mismatch["title"]


def test_ambulance_assignments_are_unique_and_released_after_close(tmp_path):
    client = make_client(tmp_path)
    created = client.post("/api/cases", json={
        "ambulance_id": "TN-XX-1234", "patient_id": "PL-2048",
    })
    assert created.status_code == 200
    conflict = client.post("/api/cases", json={"ambulance_id": "tn-xx-1234"})
    assert conflict.status_code == 409
    duplicate_patient = client.post("/api/cases", json={
        "ambulance_id": "TN-YY-4567", "patient_id": "pl-2048",
    })
    assert duplicate_patient.status_code == 409

    case_id = created.json()["id"]
    assert client.post(f"/api/cases/{case_id}/close").status_code == 200
    assert client.post(f"/api/cases/{case_id}/transcript", json={
        "transcript": "Pulse is 110.", "source": "manual",
    }).status_code == 409
    reopened = client.post("/api/cases", json={"ambulance_id": "TN-XX-1234"})
    assert reopened.status_code == 200


def test_closed_case_can_be_reopened_without_losing_history_or_stealing_ambulance(tmp_path):
    client = make_client(tmp_path)
    original = client.post("/api/cases", json={"ambulance_id": "AMB-RECOVER-01"}).json()
    submitted = client.post(
        f"/api/cases/{original['id']}/transcript",
        json={
            "transcript": "Blood pressure is 90/60.",
            "source": "manual",
            "transcript_id": "recover-history-1",
        },
    )
    assert submitted.status_code == 200
    assert client.post(f"/api/cases/{original['id']}/close").status_code == 200

    replacement = client.post("/api/cases", json={"ambulance_id": "AMB-RECOVER-01"})
    assert replacement.status_code == 200
    conflict = client.post(f"/api/cases/{original['id']}/reopen")
    assert conflict.status_code == 409
    assert client.get(f"/api/cases/{original['id']}").json()["closed_at"]

    assert client.post(f"/api/cases/{replacement.json()['id']}/close").status_code == 200
    with client.websocket_connect("/ws") as websocket:
        reopened = client.post(f"/api/cases/{original['id']}/reopen")
        update = websocket.receive_json()
    assert reopened.status_code == 200
    assert update["type"] == "case_reopened"
    assert update["case"]["id"] == original["id"]
    assert "closed_at" not in reopened.json()
    assert reopened.json()["status"] == "Case active"
    assert reopened.json()["events"][0]["source_transcript"] == "Blood pressure is 90/60."
    assert client.post("/api/cases", json={"ambulance_id": "AMB-RECOVER-01"}).status_code == 409


def test_location_estimate_is_approximate_and_case_scoped(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("HOSPITAL_LATITUDE", "0")
    monkeypatch.setenv("HOSPITAL_LONGITUDE", "0")
    monkeypatch.setenv("AVERAGE_TRAVEL_SPEED_KMH", "60")
    first = client.post("/api/cases", json={"ambulance_id": "TN-LOC-01"}).json()
    second = client.post("/api/cases", json={"ambulance_id": "TN-LOC-02"}).json()

    location = client.post(f"/api/cases/{first['id']}/location", json={
        "latitude": 0, "longitude": 1,
    })
    assert location.status_code == 200
    assert location.json()["estimated_distance_km"] == 111.2
    assert location.json()["estimated_arrival_minutes"] == 112
    assert location.json()["ambulance_location"]["estimate_type"] == "straight_line_approximation"
    assert client.get(f"/api/cases/{second['id']}").json().get("ambulance_location") is None


def test_manual_vital_correction_rejects_invalid_values(tmp_path):
    client = make_client(tmp_path)
    case = client.post("/api/cases", json={"ambulance_id": "AMB-MANUAL"}).json()
    invalid = client.post(f"/api/cases/{case['id']}/corrections", json={
        "field": "SpO₂", "value": "150",
    })
    assert invalid.status_code == 422
    assert client.get(f"/api/cases/{case['id']}").json()["corrections"] == []


def test_three_demo_cases_are_isolated_and_reset(tmp_path):
    client = make_client(tmp_path)
    demos = client.post("/api/demo/init", json={"reset": True})
    assert demos.status_code == 200
    cases = demos.json()
    assert len(cases) == 3
    ids = {case["id"] for case in cases}
    assert ids == {"CASE-TRAUMA-01", "CASE-CARDIAC-02", "CASE-PEDIATRIC-03"}

    trauma = next(case for case in cases if case["id"] == "CASE-TRAUMA-01")
    pediatric = next(case for case in cases if case["id"] == "CASE-PEDIATRIC-03")
    assert trauma["patient"]["age"] == 19
    assert pediatric["patient"]["age"] == 7

    result = client.post(
        "/api/cases/CASE-TRAUMA-01/transcript",
        json={"transcript": "BP is 90/60.", "source": "demo", "transcript_id": "TRAUMA-BP-1"},
    )
    assert result.status_code == 200
    assert result.json()["case"]["vitals"]["bp"]["value"] == "90/60"

    pediatric_after = client.get("/api/cases/CASE-PEDIATRIC-03").json()
    assert "bp" not in pediatric_after["vitals"]

    repeated = client.post(
        "/api/cases/CASE-TRAUMA-01/transcript",
        json={"transcript": "BP is 90/60.", "source": "demo", "transcript_id": "TRAUMA-BP-1"},
    )
    assert repeated.json()["duplicate"] is True
    event_count = len(repeated.json()["case"]["events"])

    custom = client.post("/api/cases", json={
        "ambulance_id": "AMB-CUSTOM-01",
        "patient_id": "SYNTH-CUSTOM-01",
    }).json()
    custom_update = client.post(
        f"/api/cases/{custom['id']}/transcript",
        json={
            "transcript": "Pulse is 104.",
            "source": "manual",
            "transcript_id": "custom-case-history-1",
        },
    )
    assert custom_update.status_code == 200

    reset = client.post("/api/demo/init", json={"reset": True}).json()
    assert len(reset) == 3
    assert all(case["patient"]["age"] in (19, 58, 7) for case in reset)
    preserved_custom = client.get(f"/api/cases/{custom['id']}").json()
    assert preserved_custom["events"][0]["source_transcript"] == "Pulse is 104."


def test_missing_pediatric_bp_is_not_fabricated_and_manual_correction_persists(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/demo/init", json={"reset": True})
    pediatric = client.get("/api/cases/CASE-PEDIATRIC-03").json()
    assert "bp" not in pediatric["vitals"]
    assert pediatric["patient"]["age"] == 7

    corrected = client.post(
        "/api/cases/CASE-PEDIATRIC-03/corrections",
        json={"field": "Pulse", "value": "130", "note": "Manual hospital review", "source": "manual"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["pulse"]["value"] == 130
    assert corrected.json()["corrections"][0]["source"] == "manual"
    bp_corrected = client.post(
        "/api/cases/CASE-PEDIATRIC-03/corrections",
        json={"field": "Blood pressure", "value": "120/80", "source": "manual"},
    ).json()
    assert bp_corrected["vitals"]["bp"]["value"] == "120/80"
    assert bp_corrected["vitals"]["systolic"]["value"] == 120
    assert bp_corrected["vitals"]["diastolic"]["value"] == 80


def test_local_cardio_extraction_is_evidence_derived_and_keeps_context(tmp_path):
    client = make_client(tmp_path)
    created = client.post(
        "/api/cases",
        json={"ambulance_id": "AMB-CARDIO", "patient_id": "SYNTH-58"},
    ).json()
    response = client.post(
        f"/api/cases/{created['id']}/transcript",
        json={
            "transcript": "Patient is a 58-year-old female, complaining of chest pain and breathlessness. BP is 150 by 95 and pulse is 118.",
            "source": "manual",
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["processing_engine"] == "local_fallback"
    assert result["case"]["patient"]["age"] == 58
    assert result["case"]["patient"]["patient_id"].startswith("PL-")
    assert result["case"]["patient"]["external_identifier"] == "SYNTH-58"
    assert result["case"]["vitals"]["bp"]["value"] == "150/95"
    assert result["case"]["vitals"]["pulse"]["value"] == 118
    assert "chest pain" in result["case"]["reported_symptoms"]
    assert "Cardiac symptoms reported" in result["case"]["clinical_categories"]
    assert result["event"]["source_transcript"].startswith("Patient is a 58-year-old")


def test_local_extractor_keeps_out_of_range_vitals_pending_and_correctable(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = make_client(tmp_path)
    case = client.post("/api/cases", json={"ambulance_id": "AMB-INVALID"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": "BP is 500/40, pulse is 999, oxygen saturation 250, respiratory rate 0.",
            "source": "manual",
        },
    ).json()
    assert "bp" not in result["case"]["vitals"]
    assert "pulse" not in result["case"]["vitals"]
    assert result["case"]["vitals"] == {}
    requirements = {item["field"]: item for item in result["event"]["requires_verification"]}
    assert {field: requirements[field]["value"] for field in ("bp", "pulse", "spo2", "respiratory_rate")} == {
        "bp": "500/40", "pulse": 999, "spo2": 250, "respiratory_rate": 0,
    }
    assert all(requirements[field]["status"] == "pending" for field in requirements)
    assert result["event"]["verification_status"] == "pending_verification"
    assert result["case"]["observations"][-1]["status"] == "pending_verification"

    for field, value in {
        "bp": "120/80",
        "pulse": "98",
        "spo2": "92",
        "respiratory_rate": "18",
    }.items():
        corrected = client.post(
            f"/api/cases/{case['id']}/verify",
            json={
                "event_id": result["event"]["id"],
                "field": field,
                "confirmed_value": value,
                "action": "correction",
            },
        )
        assert corrected.status_code == 200
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["vitals"]["bp"]["value"] == "120/80"
    assert persisted["vitals"]["spo2"]["value"] == 92
    assert persisted["events"][0]["verification_status"] == "corrected"


def test_confirming_an_older_vital_does_not_replace_the_latest_value(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    responses = [
        {"vitals": {"bp": "90/60"}, "uncertain_fields": ["bp"]},
        {"vitals": {"bp": "80/50"}, "uncertain_fields": []},
    ]

    class FakeResponse:
        def __init__(self, value):
            self.value = {
                "patient_demographics": {},
                "reported_symptoms": [],
                "reported_injuries": [],
                "clinical_categories": [],
                "suspected_conditions": [],
                "confirmed_diagnoses": [],
                "medications_mentioned": [],
                "procedures_performed": [],
                "observations": [],
                "incident_details": {},
                "missing_information": [],
                "changes_detected": [],
                **value,
            }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(self.value)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse(responses.pop(0)))
    case = client.post("/api/cases", json={"ambulance_id": "AMB-HISTORY-VERIFY"}).json()
    earlier = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Blood pressure is 90/60.", "source": "manual"},
    ).json()["event"]
    latest_result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Blood pressure is now 80/50.", "source": "manual"},
    ).json()
    latest = latest_result["event"]

    stale_confirmation = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": earlier["id"],
            "field": "bp",
            "confirmed_value": "90/60",
            "action": "confirm",
        },
    )
    assert stale_confirmation.status_code == 409
    assert latest_result["case"]["events"][0]["requires_verification"][0]["status"] == "superseded"

    assert latest["requires_verification"] == []
    saved = client.get(f"/api/cases/{case['id']}").json()
    assert saved["vitals"]["bp"]["value"] == "80/50"
    assert [item["bp"] for item in saved["vital_history"]] == ["80/50"]


def test_negated_medical_statements_are_not_promoted_to_report_facts():
    main = importlib.import_module("app.main")
    transcript = (
        "Patient denies chest pain and has no active bleeding. "
        "Blood pressure is not 90/60. Oxygen not administered. "
        "The patient was not diagnosed with sepsis and is not a 58-year-old male. "
        "The patient was not intubated and is not controlling the bleeding."
    )
    fields = main.extract_medical(transcript, {})["fields"]
    assert fields["reported_symptoms"] == []
    assert fields["reported_injuries"] == []
    assert "age" not in fields
    assert "gender" not in fields
    assert "bp" not in fields
    assert fields.get("procedures", []) == []
    assert fields["confirmed_diagnoses"] == []

    positive = main.extract_medical("The doctor diagnosed the patient with sepsis.", {})["fields"]
    assert positive["confirmed_diagnoses"] == ["sepsis"]
    suspected = main.extract_medical("Possible cardiac issue reported.", {})["fields"]
    assert suspected["suspected_conditions"] == ["cardiac issue"]
    assert suspected["confirmed_diagnoses"] == []

    structured = main.GeminiMedicalExtraction(
        reported_symptoms=["chest pain"],
        reported_injuries=["active bleeding"],
        confirmed_diagnoses=["sepsis"],
        procedures_performed=["oxygen administration"],
    )
    main.validate_gemini_facts(structured, transcript)
    assert structured.reported_symptoms == []
    assert structured.reported_injuries == []
    assert structured.confirmed_diagnoses == []
    assert structured.procedures_performed == []


def test_health_endpoint_starts_without_gemini_key(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["gemini_configured"] is False
    assert health.json()["medical_engine"] == "local_fallback"
    assert client.get("/api/health").json() == health.json()


def test_database_path_creates_configured_parent_directory(monkeypatch, tmp_path):
    database = tmp_path / "persistent" / "pukarsaarthi.db"
    monkeypatch.setenv("DATABASE_PATH", str(database))
    from app.main import app

    client = TestClient(app)
    created = client.post("/api/cases", json={"ambulance_id": "AMB-DATABASE-PATH"})
    assert created.status_code == 200
    assert database.is_file()


def test_database_path_migrates_existing_pulselink_data(monkeypatch, tmp_path):
    directory = tmp_path / "persistent"
    legacy_database = directory / "pulselink.db"
    database = directory / "pukarsaarthi.db"
    directory.mkdir()
    with sqlite3.connect(legacy_database) as connection:
        connection.execute("CREATE TABLE preserved_data (value TEXT NOT NULL)")
        connection.execute("INSERT INTO preserved_data(value) VALUES('existing case data')")

    monkeypatch.setenv("DATABASE_PATH", str(database))
    from app import main

    assert main.database_path() == database

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT value FROM preserved_data").fetchone()[0] == "existing case data"
    assert legacy_database.is_file()


def test_websocket_allows_configured_frontend_origin_and_rejects_other_origins(tmp_path):
    client = make_client(tmp_path)
    with client.websocket_connect("/ws", headers={"origin": "http://localhost:5173"}):
        pass
    with pytest.raises(WebSocketDisconnect) as disconnected:
        with client.websocket_connect("/ws", headers={"origin": "https://unexpected.example"}):
            pass
    assert disconnected.value.code == 1008


@pytest.mark.parametrize("failure", ["timeout", "rate_limit", "invalid_response"])
def test_gemini_failures_use_local_extraction(monkeypatch, tmp_path, failure):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")

    class InvalidResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": '{"unexpected": true}'}]},
                }],
            }).encode()

    def fail_or_respond(_request, timeout):
        assert timeout == 12
        if failure == "timeout":
            raise TimeoutError("simulated timeout")
        if failure == "rate_limit":
            raise HTTPError("https://example.invalid", 429, "rate limited", {}, None)
        return InvalidResponse()

    monkeypatch.setattr(main, "urlopen", fail_or_respond)
    case = client.post("/api/cases", json={"ambulance_id": f"AMB-{failure}"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Pulse is 110.", "source": "manual", "transcript_id": failure},
    )
    assert result.status_code == 200
    assert result.json()["processing_engine"] == "local_fallback"
    assert result.json()["case"]["vitals"]["pulse"]["value"] == 110


def test_concurrent_duplicate_transcripts_are_extracted_once(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    case = client.post("/api/cases", json={"ambulance_id": "AMB-IDEMPOTENT"}).json()
    original_extract = main.extract_with_fallback
    calls = 0

    def slow_extract(transcript, existing):
        nonlocal calls
        calls += 1
        time.sleep(0.05)
        return original_extract(transcript, existing)

    monkeypatch.setattr(main, "extract_with_fallback", slow_extract)

    async def submit_twice():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            payload = {
                "transcript": "Pulse is 110.",
                "source": "manual",
                "transcript_id": "same-segment",
            }
            return await asyncio.gather(
                api.post(f"/api/cases/{case['id']}/transcript", json=payload),
                api.post(f"/api/cases/{case['id']}/transcript", json=payload),
            )

    responses = asyncio.run(submit_twice())
    assert all(response.status_code == 200 for response in responses)
    assert calls == 1
    assert len(client.get(f"/api/cases/{case['id']}").json()["events"]) == 1


def test_uncertain_gemini_medication_is_kept_as_a_required_review_issue(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    structured = main.GeminiMedicalExtraction(
        medications_mentioned=[
            main.GeminiMedication(name="Aspirin", dosage="75 mg", uncertain=True),
        ],
    ).model_dump()

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(structured)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-UNCERTAIN-MED"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": "Aspirin 75 mg was possibly administered, but I am unsure.",
            "source": "manual",
            "transcript_id": "uncertain-aspirin",
        },
    )
    assert result.status_code == 200
    assert result.json()["processing_engine"] == "gemini"
    assert result.json()["case"]["medications"] == []
    assert "medication:aspirin" in result.json()["case"]["uncertain_fields"]
    review = client.post(f"/api/cases/{case['id']}/handover-review").json()["review"]
    assert any(
        finding["field"] == "medication:aspirin" and finding["required"]
        for finding in review["findings"]
    )


def test_gemini_incremental_updates_context_deduplicate_and_broadcast(monkeypatch, tmp_path):
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    requests = []

    class FakeResponse:
        def __init__(self, structured):
            self.structured = structured

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(self.structured)}]},
                }],
            }).encode()

    def fake_urlopen(request, timeout):
        assert timeout == 12
        prompt = json.loads(request.data.decode("utf-8"))["contents"][0]["parts"][0]["text"]
        prompt = json.loads(prompt)
        requests.append(prompt)
        if "58-year-old" in prompt["new_transcript"]:
            structured = main.GeminiMedicalExtraction(
                patient_demographics=main.GeminiDemographics(age=58, gender="female"),
                reported_symptoms=["chest pain"],
                vitals=main.GeminiVitals(bp="150/95"),
            )
        else:
            structured = main.GeminiMedicalExtraction(
                vitals=main.GeminiVitals(bp="140/90", pulse=102),
            )
        return FakeResponse(structured.model_dump())

    monkeypatch.setattr(main, "urlopen", fake_urlopen)
    with make_client(tmp_path) as client:
        case = client.post("/api/cases", json={
            "ambulance_id": "AMB-GEMINI-CONTEXT",
            "patient_id": "SYNTH-GEMINI-01",
        }).json()
        with client.websocket_connect("/ws") as websocket:
            first = client.post(
                f"/api/cases/{case['id']}/transcript",
                json={
                    "transcript": "Patient is a 58-year-old female with chest pain. Blood pressure is 150/95.",
                    "source": "manual",
                    "transcript_id": "gemini-context-1",
                },
            )
            first_update = websocket.receive_json()
            second = client.post(
                f"/api/cases/{case['id']}/transcript",
                json={
                    "transcript": "Blood pressure now 140/90. Pulse is 102.",
                    "source": "manual",
                    "transcript_id": "gemini-context-2",
                },
            )
            second_update = websocket.receive_json()
            duplicate = client.post(
                f"/api/cases/{case['id']}/transcript",
                json={
                    "transcript": "Blood pressure now 140/90. Pulse is 102.",
                    "source": "manual",
                    "transcript_id": "gemini-context-2",
                },
            )

    assert first.status_code == second.status_code == duplicate.status_code == 200
    assert first.json()["processing_engine"] == second.json()["processing_engine"] == "gemini"
    assert duplicate.json()["duplicate"] is True
    assert len(requests) == 2
    assert requests[1]["existing_context"]["patient"]["age"] == 58
    assert requests[1]["existing_context"]["vitals"]["bp"]["value"] == "150/95"
    assert second.json()["case"]["vitals"]["bp"]["value"] == "140/90"
    assert second.json()["case"]["vital_history"][0]["bp"] == "150/95"
    assert second.json()["case"]["vital_history"][1]["bp"] == "140/90"
    assert first_update["case"]["id"] == second_update["case"]["id"] == case["id"]


def test_sqlite_persistence_and_case_scoped_websocket_updates(tmp_path):
    main = importlib.import_module("app.main")
    with make_client(tmp_path) as client:
        first = client.post("/api/cases", json={"ambulance_id": "AMB-WS-01"}).json()
        second = client.post("/api/cases", json={"ambulance_id": "AMB-WS-02"}).json()
        with client.websocket_connect("/ws") as websocket:
            response = client.post(
                f"/api/cases/{first['id']}/transcript",
                json={
                    "transcript": "Blood pressure is 90/60.",
                    "source": "manual",
                    "transcript_id": "ws-update",
                },
            )
            assert response.status_code == 200
            update = websocket.receive_json()
        assert update["type"] == "case_updated"
        assert update["case"]["id"] == first["id"]
        assert all(event["case_id"] == first["id"] for event in update["case"]["events"])

    with TestClient(main.app) as reopened:
        saved = reopened.get(f"/api/cases/{first['id']}").json()
        isolated = reopened.get(f"/api/cases/{second['id']}").json()
    assert saved["vitals"]["bp"]["value"] == "90/60"
    assert saved["events"][0]["source_transcript"] == "Blood pressure is 90/60."
    assert isolated["vitals"] == {}


def test_gemini_response_is_validated_and_key_stays_in_backend_header(monkeypatch, tmp_path):
    make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    transcript = "58-year-old female has chest discomfort and breathlessness. BP 150/95, pulse 118."
    gemini_data = {
        "patient_demographics": {"age": 58, "gender": "female"},
        "reported_symptoms": ["chest discomfort", "breathlessness"],
        "reported_injuries": [],
        "clinical_categories": ["Untrusted category"],
        "suspected_conditions": [],
        "confirmed_diagnoses": ["heart attack"],
        "vitals": {"bp": "150/95", "pulse": 118},
        "medications_mentioned": [],
        "procedures_performed": [],
        "observations": [],
        "incident_details": {},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(gemini_data)}]},
                }],
            }).encode()

    def fake_urlopen(request, timeout):
        assert timeout == 12
        assert request.get_header("X-goog-api-key") == "test-only-key"
        assert "test-only-key" not in request.full_url
        return FakeResponse()

    monkeypatch.setattr(main, "urlopen", fake_urlopen)
    fields, engine, structured = main.extract_with_fallback(transcript, {})
    assert engine == "gemini"
    assert fields["age"] == 58
    assert fields["bp"] == "150/95"
    assert fields["clinical_categories"] == [
        "Cardiac symptoms reported",
        "Respiratory symptoms reported",
    ]
    assert fields["confirmed_diagnoses"] == []
    assert structured is not None


def test_gemini_full_report_mapping_updates_clear_vitals(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    transcript = (
        "A 58-year-old female road accident patient has chest pain and breathlessness, "
        "a neck injury, blood pressure 90/40, pulse 120, SpO2 92, and respiratory rate 24. "
        "Oxygen administered and Aspirin 300 mg given."
    )
    extracted = {
        "patient_demographics": {"age": 58, "gender": "female"},
        "reported_symptoms": ["chest pain", "breathlessness"],
        "reported_injuries": ["neck injury"],
        "clinical_categories": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {"bp": "90/40", "pulse": 120, "spo2": 92, "respiratory_rate": 24},
        "medications_mentioned": [{"name": "Aspirin", "dosage": "300 mg", "uncertain": False}],
        "procedures_performed": ["oxygen administration"],
        "observations": [],
        "incident_details": {"incident_type": "Road accident"},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(extracted)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-FIELDS-01"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": transcript, "source": "wispr"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["processing_engine"] == "gemini"
    assert body["case"]["patient"]["age"] == 58
    assert body["case"]["patient"]["gender"] == "Female"
    assert {key: body["case"]["vitals"][key]["value"] for key in ("bp", "pulse", "spo2", "respiratory_rate")} == {
        "bp": "90/40", "pulse": 120, "spo2": 92, "respiratory_rate": 24,
    }
    assert "chest pain" in body["case"]["reported_symptoms"]
    assert "neck injury" in body["case"]["reported_injuries"]
    assert "Trauma reported" in body["case"]["clinical_categories"]
    assert body["case"]["procedures"] == ["oxygen administration"]
    assert body["case"]["medications"] == [{
        "name": "Aspirin", "dosage": "300 mg", "qualification": None,
        "status": "reported", "verification_status": "REPORTED",
    }]
    assert body["case"]["incident"]["type"] == "Road accident"
    assert body["event"]["verification_status"] == "reported"
    assert body["event"]["requires_verification"] == []
    assert body["case"]["observations"][-1]["status"] == "reported"
    saved = client.get(f"/api/cases/{case['id']}").json()
    assert saved["events"][0]["verification_status"] == "reported"
    assert saved["observations"][-1]["status"] == "reported"
    assert len(saved["vital_history"]) == 1


def test_gemini_partial_response_is_supplemented_from_explicit_transcript(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    transcript = (
        "A 58-year-old female road accident patient. Accident occurred at 10:15 am "
        "at location MG Road. Blood pressure is 90/40, pulse 120, SpO2 92, and "
        "respiratory rate 24. She reports chest pain and a neck injury. Oxygen "
        "administered and Aspirin 300 mg given. We are 5 minutes away."
    )
    partial_response = {
        "patient_demographics": {"age": 58, "gender": "female"},
        "reported_symptoms": [],
        "reported_injuries": [],
        "clinical_categories": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {"pulse": 120},
        "medications_mentioned": [],
        "procedures_performed": [],
        "observations": [],
        "incident_details": {},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(partial_response)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-PARTIAL-GEMINI"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": transcript, "source": "wispr"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["processing_engine"] == "gemini"
    assert body["case"]["patient"]["age"] == 58
    assert body["case"]["patient"]["gender"] == "Female"
    assert {
        field: body["case"]["vitals"][field]["value"]
        for field in ("bp", "pulse", "spo2", "respiratory_rate")
    } == {"bp": "90/40", "pulse": 120, "spo2": 92, "respiratory_rate": 24}
    assert body["case"]["reported_symptoms"] == ["chest pain"]
    assert body["case"]["reported_injuries"] == ["neck injury"]
    assert body["case"]["procedures"] == ["oxygen administration"]
    assert body["case"]["medications"] == [{
        "name": "Aspirin", "dosage": "300 mg", "qualification": None,
        "status": "reported", "verification_status": "REPORTED",
    }]
    assert body["case"]["incident"] == {
        "type": "Road accident",
        "location": "MG Road",
        "time": "10:15 am",
    }
    assert body["case"]["eta_minutes"] == 5
    assert body["case"]["estimated_arrival_minutes"] == 5
    structured = body["event"]["structured_extraction"]
    assert structured["vitals"] == {
        "bp": "90/40", "systolic": 90, "diastolic": 40,
        "pulse": 120, "spo2": 92, "respiratory_rate": 24,
    }
    assert structured["reported_symptoms"] == ["chest pain"]
    assert structured["reported_injuries"] == ["neck injury"]
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["events"][0]["extracted"]["bp"] == "90/40"
    assert persisted["events"][0]["structured_extraction"]["vitals"]["spo2"] == 92


def test_medical_handover_example_populates_structured_fields_and_explicit_blood_type(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    transcript = (
        "Inbound with a 24-year-old male, penetrating abdominal trauma, hypotensive, now in cardiac arrest. "
        "One shock delivered, CPR in progress. ETA 2 minutes. Have OR prepped and ONG waiting at bay. "
        "We have a pulse of 140 BPM and a systolic pressure of 120/80."
    )
    extracted = {
        "patient_demographics": {"age": 24, "gender": "male"},
        "reported_symptoms": [],
        "reported_injuries": ["Penetrating abdominal trauma"],
        "reported_conditions": ["Cardiac arrest"],
        "clinical_categories": ["Cardiac emergency", "Trauma reported"],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {"bp": "120/80", "systolic": 120, "diastolic": 80, "pulse": 140},
        "eta_minutes": 2,
        "medications_mentioned": [],
        "procedures_performed": ["Defibrillation (one shock delivered)", "CPR (in progress)"],
        "observations": ["Hypotension"],
        "handover_notes": ["OR preparation requested", "ONG waiting at bay"],
        "incident_details": {"incident_type": "Penetrating abdominal trauma"},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
        "field_assessments": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(extracted)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-HANDOVER-EXAMPLE"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": transcript, "source": "wispr"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["processing_engine"] == "gemini"
    patient_case = body["case"]
    assert patient_case["patient"]["age"] == 24
    assert patient_case["patient"]["gender"] == "Male"
    assert patient_case["incident"]["type"] == "Penetrating abdominal trauma"
    assert patient_case["clinical_categories"] == ["Cardiac emergency", "Trauma reported"]
    assert patient_case["reported_injuries"] == ["Penetrating abdominal trauma"]
    assert patient_case["reported_conditions"] == ["Cardiac arrest"]
    assert patient_case["conditions"] == ["Hypotension"]
    assert patient_case["procedures"] == [
        "Defibrillation (one shock delivered)", "CPR (in progress)",
    ]
    assert patient_case["vitals"]["pulse"]["value"] == 140
    assert patient_case["vitals"]["bp"]["value"] == "120/80"
    assert patient_case["vitals"]["systolic"]["value"] == 120
    assert patient_case["vitals"]["diastolic"]["value"] == 80
    assert "blood_type" not in patient_case["vitals"]
    assert patient_case["eta_minutes"] == 2
    assert patient_case["handover_notes"] == ["OR preparation requested", "ONG waiting at bay"]
    assert patient_case["reported_symptoms"] == []
    assert patient_case["confirmed_diagnoses"] == []
    assert patient_case["medications"] == []
    assert body["event"]["requires_verification"] == []
    assert client.get(f"/api/cases/{case['id']}").json()["events"][0]["case_id"] == case["id"]

    blood_type = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Verified blood type is O negative.", "source": "manual"},
    ).json()
    assert blood_type["case"]["vitals"]["blood_type"]["value"] == "O-"
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["vitals"]["blood_type"]["value"] == "O-"


def test_complete_clinical_handover_paragraph_populates_reported_fields_and_pending_blood_type(
    monkeypatch, tmp_path,
):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    transcript = (
        "Inbound with a 35-year-old male patient involved in a road traffic accident following a "
        "motorcycle collision. Symptoms include severe chest pain, breathing difficulty, and loss "
        "of consciousness, with suspected rib fractures, left femur fracture, and multiple external "
        "injuries. Patient is unconscious and critically unstable. Clinical observations include "
        "laboured breathing, weak pulse, and GCS 8/15. Latest vital signs: BP 90/60 mmHg, pulse "
        "125 BPM, SpO₂ 88%, respiratory rate 28 breaths/min, temperature 35.8°C, and blood glucose "
        "110 mg/dL. Blood group: O Positive (O+), pending confirmation. Procedures performed include "
        "oxygen administration, cervical spine immobilisation, IV access, bleeding control, and "
        "continuous monitoring. CPR not performed, with 0 defibrillation shocks delivered. "
        "Medications administered: oxygen therapy and IV normal saline as indicated. ETA: 10 minutes. "
        "Receiving hospital notified, with Emergency Department and trauma team activated, operating "
        "room on standby, and surgical team awaiting arrival. Additional instructions: prepare for "
        "immediate trauma assessment, blood transfusion if required, and urgent imaging. Patient "
        "status: CRITICAL AND UNSTABLE; clinical details reported, pending hospital verification."
    )
    gemini_extraction = {
        "patient_demographics": {"age": 35, "gender": "male"},
        "reported_symptoms": [
            "Severe chest pain", "Breathing difficulty", "Loss of consciousness",
        ],
        "reported_injuries": [
            "Suspected rib fractures", "Left femur fracture", "Multiple external injuries",
        ],
        "reported_conditions": [],
        "clinical_categories": ["Trauma / Emergency"],
        "clinical_context": [
            "Suspected chest and skeletal injuries", "Critically unstable patient",
        ],
        "suspected_conditions": [
            "Suspected rib fractures", "Suspected left femur fracture",
        ],
        "confirmed_diagnoses": [],
        "vitals": {
            "bp": "90/60", "systolic": 90, "diastolic": 60, "pulse": 125,
            "spo2": 88, "respiratory_rate": 28, "temperature": 35.8,
            "blood_glucose": 110, "gcs": 8, "blood_type": "O+",
        },
        "eta_minutes": 10,
        "field_assessments": [],
        "medications_mentioned": [{
            "name": "IV normal saline", "uncertain": False,
            "qualification": "As indicated", "status": "as_indicated",
        }],
        "procedures_performed": [
            "oxygen administration", "cervical spine immobilisation", "IV access",
            "bleeding control", "continuous monitoring", "CPR not performed",
            "Defibrillation (0 shocks delivered)",
        ],
        "interventions": [
            {"name": "Oxygen administration", "status": "performed"},
            {"name": "Cervical spine immobilisation", "status": "performed"},
            {"name": "IV access", "status": "established"},
            {"name": "Bleeding control", "status": "performed"},
            {"name": "Continuous monitoring", "status": "ongoing"},
            {"name": "CPR", "status": "not_performed"},
            {"name": "Defibrillation", "status": "reported"},
        ],
        "observations": [
            "Patient unconscious", "Laboured breathing", "Weak pulse", "GCS: 8/15",
        ],
        "handover_notes": [
            "Receiving hospital notified", "Emergency Department activated",
            "Trauma team activated", "Operating room on standby",
            "Surgical team awaiting arrival", "Immediate trauma assessment required",
            "Blood transfusion if required", "Urgent imaging required",
        ],
        "hospital_handover_items": [
            {"note": "Receiving hospital notified", "status": "notified"},
            {"note": "Emergency Department activated", "status": "activated"},
            {"note": "Trauma team activated", "status": "activated"},
            {"note": "Operating room on standby", "status": "standby"},
            {"note": "Surgical team awaiting arrival", "status": "awaiting"},
            {"note": "Immediate trauma assessment required", "status": "instruction"},
            {"note": "Blood transfusion if required", "status": "instruction"},
            {"note": "Urgent imaging required", "status": "instruction"},
        ],
        "patient_status": "CRITICAL AND UNSTABLE",
        "incident_details": {
            "incident_type": "Road Traffic Accident",
            "mechanism": "Motorcycle Collision",
        },
        "missing_information": [],
        "uncertain_fields": ["blood_type"],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(gemini_extraction)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-COMPLETE-HANDOVER"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": transcript, "source": "wispr"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["processing_engine"] == "gemini"
    patient_case = body["case"]
    assert patient_case["patient"]["age"] == 35
    assert patient_case["patient"]["gender"] == "Male"
    assert patient_case["incident"]["type"] == "Road Traffic Accident"
    assert patient_case["incident"]["mechanism"] == "Motorcycle Collision"
    assert "Trauma / Emergency" in patient_case["clinical_categories"]
    assert patient_case["reported_symptoms"] == [
        "Severe chest pain", "Breathing difficulty", "Loss of consciousness",
    ]
    assert patient_case["reported_injuries"] == [
        "Suspected rib fractures", "Left femur fracture", "Multiple external injuries",
    ]
    assert patient_case["suspected_conditions"] == [
        "Suspected rib fractures", "Suspected left femur fracture",
    ]
    assert patient_case["confirmed_diagnoses"] == []
    assert set(patient_case["conditions"]) == {
        "Patient unconscious", "Laboured breathing", "Weak pulse", "GCS: 8/15",
    }
    assert patient_case["patient_status"] == {
        "value": "CRITICAL AND UNSTABLE",
        "verification_status": "REPORTED",
    }
    assert {
        key: patient_case["vitals"][key]["value"]
        for key in ("bp", "systolic", "diastolic", "pulse", "spo2", "respiratory_rate",
                    "temperature", "blood_glucose", "blood_type")
    } == {
        "bp": "90/60", "systolic": 90, "diastolic": 60, "pulse": 125,
        "spo2": 88, "respiratory_rate": 28, "temperature": 35.8,
        "blood_glucose": 110.0, "blood_type": "O+",
    }
    assert patient_case["vitals"]["temperature"]["status"] == "reported"
    assert patient_case["vitals"]["blood_type"]["status"] == "pending_verification"
    assert patient_case["eta_minutes"] == 10
    assert {
        main.procedure_match_key(item) for item in patient_case["procedures"]
    } == {
        "oxygen administration", "cervical spine immobilisation", "iv access",
        "bleeding control", "continuous monitoring", "cpr not performed",
        "defibrillation 0 shocks delivered",
    }
    assert {
        (item["name"], item["status"]) for item in patient_case["interventions"]
    } == {
        ("Oxygen administration", "performed"),
        ("Cervical spine immobilisation", "performed"),
        ("IV access", "established"),
        ("Bleeding control", "performed"),
        ("Continuous monitoring", "ongoing"),
        ("CPR", "not_performed"),
        ("Defibrillation", "not_performed"),
    }
    defibrillation = next(
        item for item in patient_case["interventions"]
        if item["name"] == "Defibrillation"
    )
    assert defibrillation["details"] == "0 shocks delivered"
    assert patient_case["medications"] == [{
        "name": "IV normal saline", "dosage": None,
        "qualification": "As indicated", "status": "as_indicated",
        "verification_status": "REPORTED",
    }]
    assert {
        item["note"] for item in patient_case["hospital_handover_items"]
    } == {
        "Receiving hospital notified", "Emergency Department activated",
        "Trauma team activated", "Operating room on standby",
        "Surgical team awaiting arrival", "Immediate trauma assessment required",
        "Blood transfusion if required", "Urgent imaging required",
    }
    assert {
        item["field_name"]: item["verification_status"]
        for item in body["event"]["field_assessments"]
        if item["field_name"] in ("blood_type", "temperature", "bp")
    } == {
        "blood_type": "PENDING_VERIFICATION",
        "temperature": "REPORTED",
        "bp": "REPORTED",
    }
    assert body["event"]["requires_verification"] == [{
        "field": "blood_type", "value": "O+", "status": "pending",
    }]
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["vitals"] == patient_case["vitals"]
    assert persisted["events"][0]["field_assessments"] == body["event"]["field_assessments"]
    assert persisted["reported_symptoms"] == patient_case["reported_symptoms"]
    confirmed = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": body["event"]["id"],
            "field": "blood_type",
            "confirmed_value": "O+",
            "action": "confirm",
        },
    )
    assert confirmed.status_code == 200
    confirmed_case = confirmed.json()
    assert confirmed_case["vitals"]["blood_type"]["status"] == "confirmed"
    assert confirmed_case["vitals"]["blood_type"]["verification_status"] == "CONFIRMED"
    confirmed_assessment = next(
        assessment for assessment in confirmed_case["events"][0]["field_assessments"]
        if assessment["field_name"] == "blood_type"
    )
    assert confirmed_assessment["verification_status"] == "CONFIRMED"


def test_unrelated_hospital_verification_does_not_make_blood_type_pending():
    main = importlib.import_module("app.main")
    fields = main.validated_local_extraction(
        "Blood group O positive. Other clinical details pending hospital verification.",
        {},
    )
    assert fields["blood_type"] == "O+"
    assert "blood_type" not in fields["uncertain_fields"]


def test_conflicting_patient_demographics_create_case_without_merging_history(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    original = client.post("/api/cases", json={
        "ambulance_id": "AMB-MH-01", "age": 7, "gender": "Male",
    }).json()
    original_id = original["id"]
    original_patient_id = original["patient"]["patient_id"]
    previous = client.post(
        f"/api/cases/{original_id}/transcript",
        json={"transcript": "Patient has fever.", "source": "manual"},
    ).json()["case"]

    result = client.post(
        f"/api/cases/{original_id}/transcript",
        json={
            "transcript": (
                "Inbound with a 24-year-old male, penetrating abdominal trauma, "
                "hypotensive, now in cardiac arrest."
            ),
            "source": "wispr",
        },
    )
    assert result.status_code == 200
    new_case = result.json()["case"]
    assert result.json()["identity_action"] == "new_case_created"
    assert new_case["id"] != original_id
    assert new_case["patient"]["patient_id"] != original_patient_id
    assert new_case["patient"]["age"] == 24
    assert new_case["ambulance_id"] == "AMB-MH-01"
    assert new_case["identity_parent_case_id"] == original_id
    persisted_original = client.get(f"/api/cases/{original_id}").json()
    assert persisted_original["patient"]["age"] == 7
    assert persisted_original["patient"]["gender"] == "Male"
    assert persisted_original["reported_symptoms"] == previous["reported_symptoms"]
    assert len(persisted_original["events"]) == 1
    cases = client.get("/api/cases").json()
    ambulance_cases = [item for item in cases if item["ambulance_id"] == "AMB-MH-01"]
    assert {item["id"] for item in ambulance_cases} == {original_id, new_case["id"]}
    assert len({item["patient"]["patient_id"] for item in ambulance_cases}) == 2
    assert len({item["id"] for item in ambulance_cases}) == 2


def test_matching_patient_identifier_with_demographic_conflict_requires_clarification(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "")
    case = client.post("/api/cases", json={
        "ambulance_id": "AMB-IDENTITY-CLARIFY",
        "patient_name": "Jordan Lee",
        "age": 7,
        "gender": "Male",
        "patient_id": "PT-SAME",
    }).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": "Patient name is Jordan Lee. Patient is a 24-year-old male.",
            "source": "manual",
        },
    )
    assert result.status_code == 409
    assert "No patient data was changed" in result.json()["detail"]
    persisted = client.get(f"/api/cases/{case['id']}").json()
    assert persisted["patient"]["age"] == 7
    assert persisted["patient"]["patient_id"].startswith("PL-")
    assert persisted["patient"]["external_identifier"] == "PT-SAME"
    assert persisted["events"] == []


def test_legacy_ambulance_assignment_schema_migrates_without_losing_active_cases(monkeypatch, tmp_path):
    database = tmp_path / "legacy.db"
    conn = sqlite3.connect(database)
    conn.executescript("""
        CREATE TABLE cases (id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE events (id TEXT PRIMARY KEY, case_id TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE ambulance_assignments (
            ambulance_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL UNIQUE,
            assigned_at TEXT NOT NULL
        );
    """)
    legacy_case = {
        "id": "CASE-LEGACY",
        "ambulance_id": "AMB-LEGACY",
        "patient": {"patient_id": "PL-LEGACY"},
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    conn.execute(
        "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?)",
        ("CASE-LEGACY", json.dumps(legacy_case), legacy_case["updated_at"]),
    )
    conn.execute(
        "INSERT INTO ambulance_assignments(ambulance_id,case_id,assigned_at) VALUES(?,?,?)",
        ("AMB-LEGACY", "CASE-LEGACY", legacy_case["updated_at"]),
    )
    unmapped_case = {
        "id": "CASE-UNMAPPED",
        "ambulance_id": "AMB-UNMAPPED",
        "patient": {"patient_id": "PL-UNMAPPED"},
        "updated_at": "2026-01-02T00:00:00+00:00",
    }
    conn.execute(
        "INSERT INTO cases(id,data,updated_at) VALUES(?,?,?)",
        ("CASE-UNMAPPED", json.dumps(unmapped_case), unmapped_case["updated_at"]),
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(database))
    from app.main import app

    client = TestClient(app)
    assert client.get("/api/cases").status_code == 200
    conn = sqlite3.connect(database)
    assignment_columns = conn.execute("PRAGMA table_info(ambulance_assignments)").fetchall()
    indexes = conn.execute("PRAGMA index_list(ambulance_assignments)").fetchall()
    unique_index_columns = [
        [
            column[2] for column in conn.execute(
                f"PRAGMA index_info({index[1]})"
            ).fetchall()
        ]
        for index in indexes
        if index[2]
    ]
    retained = conn.execute(
        "SELECT ambulance_id,case_id FROM ambulance_assignments"
    ).fetchall()
    conn.close()
    assert [(row[1], row[5]) for row in assignment_columns if row[1] == "ambulance_id"] == [
        ("ambulance_id", 0),
    ]
    assert ["ambulance_id"] not in unique_index_columns
    assert set(retained) == {
        ("AMB-LEGACY", "CASE-LEGACY"),
        ("AMB-UNMAPPED", "CASE-UNMAPPED"),
    }
    assert client.post("/api/cases", json={"ambulance_id": "AMB-LEGACY"}).status_code == 409


def test_gemini_accepts_contextual_upper_lower_blood_pressure(monkeypatch, tmp_path):
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    extracted = {
        "patient_demographics": {},
        "reported_symptoms": [],
        "reported_injuries": [],
        "clinical_categories": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {"bp": "90/40"},
        "medications_mentioned": [],
        "procedures_performed": [],
        "observations": [],
        "incident_details": {},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(extracted)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    fields, engine, _ = main.extract_with_fallback(
        "Upper body blood pressure 90 and lower body 40.",
        {},
    )
    assert engine == "gemini"
    assert fields["bp"] == "90/40"
    assert "bp" not in fields.get("uncertain_fields", [])


def test_implausible_gemini_vitals_are_pending_and_correctable(monkeypatch, tmp_path):
    client = make_client(tmp_path)
    main = importlib.import_module("app.main")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    extracted = {
        "patient_demographics": {},
        "reported_symptoms": [],
        "reported_injuries": [],
        "clinical_categories": [],
        "suspected_conditions": [],
        "confirmed_diagnoses": [],
        "vitals": {"bp": "500", "spo2": 250},
        "medications_mentioned": [],
        "procedures_performed": [],
        "observations": [],
        "incident_details": {},
        "missing_information": [],
        "uncertain_fields": [],
        "changes_detected": [],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps(extracted)}]},
                }],
            }).encode()

    monkeypatch.setattr(main, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    case = client.post("/api/cases", json={"ambulance_id": "AMB-INVALID-GEMINI"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={
            "transcript": "Blood pressure is 500 and oxygen saturation is 250.",
            "source": "wispr",
        },
    )
    assert result.status_code == 200
    body = result.json()
    assert body["processing_engine"] == "gemini"
    assert body["case"]["vitals"] == {}
    requirements = {item["field"]: item for item in body["event"]["requires_verification"]}
    assert requirements["bp"] == {"field": "bp", "value": "500", "status": "pending"}
    assert requirements["spo2"] == {"field": "spo2", "value": 250, "status": "pending"}
    assert body["event"]["verification_status"] == "pending_verification"

    cannot_confirm = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": body["event"]["id"],
            "field": "spo2",
            "confirmed_value": "250",
            "action": "confirm",
        },
    )
    assert cannot_confirm.status_code == 422
    corrected_bp = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": body["event"]["id"],
            "field": "bp",
            "confirmed_value": "120/80",
            "action": "correction",
        },
    )
    assert corrected_bp.status_code == 200
    assert corrected_bp.json()["vitals"]["bp"]["value"] == "120/80"
    corrected = client.post(
        f"/api/cases/{case['id']}/verify",
        json={
            "event_id": body["event"]["id"],
            "field": "spo2",
            "confirmed_value": "92",
            "action": "correction",
        },
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["spo2"]["value"] == 92
    assert corrected.json()["vitals"]["spo2"]["status"] == "corrected"
    saved = client.get(f"/api/cases/{case['id']}").json()
    assert saved["vitals"]["bp"]["value"] == "120/80"
    assert saved["events"][0]["verification_status"] == "corrected"
