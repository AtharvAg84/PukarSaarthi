import os
import sys
import importlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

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

    vitals = client.post(
        f"/api/cases/{case_id}/transcript",
        json={"transcript": "Blood pressure is 90/60, pulse 110, oxygen saturation 92%, oxygen administered.", "source": "demo"},
    )
    assert vitals.status_code == 200
    assert vitals.json()["case"]["vitals"]["bp"]["value"] == "90/60"
    assert vitals.json()["critical_values"] == ["bp", "spo2", "pulse"]

    dropped = client.post(
        f"/api/cases/{case_id}/transcript",
        json={"transcript": "Patient's BP has dropped to 80/50. Severe bleeding continues.", "source": "demo"},
    )
    assert dropped.status_code == 200
    assert dropped.json()["case"]["vitals"]["bp"]["value"] == "80/50"
    assert len(dropped.json()["case"]["vital_history"]) == 2


def test_verification_correction_and_acknowledgement(tmp_path):
    client = make_client(tmp_path)
    case = client.post("/api/cases", json={"ambulance_id": "AMB-02"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "Oxygen saturation is 82 percent.", "source": "demo"},
    ).json()
    event_id = result["event"]["id"]

    corrected = client.post(
        f"/api/cases/{case['id']}/verify",
        json={"event_id": event_id, "field": "spo2", "confirmed_value": "92", "action": "correction"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["spo2"]["value"] == 92
    assert corrected.json()["vital_history"][0]["spo2"] == 82
    assert any("Correction recorded" in item["text"] for item in corrected.json()["observations"])

    acknowledged = client.post(f"/api/cases/{case['id']}/acknowledge")
    assert acknowledged.status_code == 200
    assert acknowledged.json()["handover_status"] == "Acknowledged"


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

    reset = client.post("/api/demo/init", json={"reset": True}).json()
    assert len(reset) == 3
    assert all(case["patient"]["age"] in (19, 58, 7) for case in reset)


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
    assert result["case"]["patient"]["patient_id"] == "SYNTH-58"
    assert result["case"]["vitals"]["bp"]["value"] == "150/95"
    assert result["case"]["vitals"]["pulse"]["value"] == 118
    assert "chest pain" in result["case"]["reported_symptoms"]
    assert "Cardiac symptoms reported" in result["case"]["clinical_categories"]
    assert result["event"]["source_transcript"].startswith("Patient is a 58-year-old")


def test_local_extractor_rejects_out_of_range_vitals(tmp_path):
    client = make_client(tmp_path)
    case = client.post("/api/cases", json={"ambulance_id": "AMB-INVALID"}).json()
    result = client.post(
        f"/api/cases/{case['id']}/transcript",
        json={"transcript": "BP is 999/400 and pulse is 999.", "source": "manual"},
    ).json()
    assert "bp" not in result["case"]["vitals"]
    assert "pulse" not in result["case"]["vitals"]
    assert "bp" in result["event"]["extracted"]["uncertain_fields"]
    assert "pulse" in result["event"]["extracted"]["uncertain_fields"]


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
