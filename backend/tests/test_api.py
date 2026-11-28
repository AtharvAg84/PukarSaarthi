import os
import sys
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
    assert corrected.json()["vitals"]["spo2"]["value"] == "92"

    acknowledged = client.post(f"/api/cases/{case['id']}/acknowledge")
    assert acknowledged.status_code == 200
    assert acknowledged.json()["handover_status"] == "Acknowledged"


def test_three_demo_cases_are_isolated_and_reset(tmp_path):
    client = make_client(tmp_path)
    demos = client.post("/api/demo/init", json={"reset": True})
    assert demos.status_code == 200
    cases = demos.json()
    assert len(cases) == 3
    ids = {case["id"] for case in cases}
    assert ids == {"DEMO-TRAUMA-01", "DEMO-CARDIAC-02", "DEMO-PEDIATRIC-03"}

    trauma = next(case for case in cases if case["id"] == "DEMO-TRAUMA-01")
    pediatric = next(case for case in cases if case["id"] == "DEMO-PEDIATRIC-03")
    assert trauma["patient"]["age"] == 19
    assert pediatric["patient"]["age"] == 7

    result = client.post(
        "/api/cases/DEMO-TRAUMA-01/transcript",
        json={"transcript": "BP is 90/60.", "source": "demo", "transcript_id": "TRAUMA-BP-1"},
    )
    assert result.status_code == 200
    assert result.json()["case"]["vitals"]["bp"]["value"] == "90/60"

    pediatric_after = client.get("/api/cases/DEMO-PEDIATRIC-03").json()
    assert "bp" not in pediatric_after["vitals"]

    repeated = client.post(
        "/api/cases/DEMO-TRAUMA-01/transcript",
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
    pediatric = client.get("/api/cases/DEMO-PEDIATRIC-03").json()
    assert "bp" not in pediatric["vitals"]
    assert pediatric["patient"]["age"] == 7

    corrected = client.post(
        "/api/cases/DEMO-PEDIATRIC-03/corrections",
        json={"field": "Pulse", "value": "130", "note": "Manual hospital review", "source": "manual"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["vitals"]["pulse"]["value"] == "130"
    assert corrected.json()["corrections"][0]["source"] == "manual"
