"""Syllabus ingest: relative-date resolution, DAG validation, mocked Structured Outputs, PDF."""

import io
from datetime import date, time

import pytest

import fake_openai
from conftest import query
from services import openai_client, syllabus_ingest
from services.dag import CycleError, break_cycles, validate_dag
from services.dates import resolve_relative_date

ANCHOR = date(2026, 1, 14)            # Wednesday
SEMESTER = date(2026, 1, 12)          # Monday, week 1


@pytest.mark.parametrize("expr, expected", [
    ("due Friday", date(2026, 1, 16)),
    ("Friday", date(2026, 1, 16)),
    ("this Friday", date(2026, 1, 16)),
    ("Wednesday", date(2026, 1, 14)),          # today counts
    ("next Tuesday", date(2026, 1, 20)),        # Tuesday of the following week
    ("next Friday", date(2026, 1, 23)),
    ("tomorrow", date(2026, 1, 15)),
    ("day after tomorrow", date(2026, 1, 16)),
    ("Week 3", date(2026, 1, 30)),              # Friday of semester week 3
    ("Week 3 Monday", date(2026, 1, 26)),
    ("Monday of week 2", date(2026, 1, 19)),
    ("end of month", date(2026, 1, 31)),
    ("end of next month", date(2026, 2, 28)),
    ("end of week", date(2026, 1, 16)),
    ("in 2 weeks", date(2026, 1, 28)),
    ("in three days", date(2026, 1, 17)),
    ("Mar 5", date(2026, 3, 5)),
    ("March 5th, 2026", date(2026, 3, 5)),
    ("5 March", date(2026, 3, 5)),
    ("2/14", date(2026, 2, 14)),
    ("Jan 2", date(2027, 1, 2)),                # already past at semester start -> next year
    ("2026-04-01", date(2026, 4, 1)),
])
def test_relative_date_resolution(expr, expected):
    resolved = resolve_relative_date(expr, ANCHOR, SEMESTER)
    assert resolved is not None, expr
    assert resolved.date == expected, (expr, resolved)


def test_time_extraction_and_unknown_expressions():
    r = resolve_relative_date("due Friday at 11:59pm", ANCHOR, SEMESTER)
    assert r.date == date(2026, 1, 16) and r.time == time(23, 59)
    assert resolve_relative_date("Mar 5 by noon", ANCHOR, SEMESTER).time == time(12, 0)
    assert resolve_relative_date("Week 3", ANCHOR, None) is None    # needs semester start
    assert resolve_relative_date("whenever you like", ANCHOR, SEMESTER) is None
    assert resolve_relative_date("Feb 30", ANCHOR, SEMESTER) is None


def test_dag_validation_and_cycle_breaking():
    assert validate_dag(["a", "b", "c"], [("b", "a"), ("c", "b")]) == ["a", "b", "c"]
    with pytest.raises(CycleError) as exc:
        validate_dag(["a", "b", "c"], [("b", "a"), ("c", "b"), ("a", "c")])
    assert set(exc.value.cycle) == {"a", "b", "c"}
    kept, dropped = break_cycles(["a", "b", "c"], [("b", "a"), ("c", "b"), ("a", "c"), ("a", "zz"), ("b", "b")])
    validate_dag(["a", "b", "c"], kept)
    reasons = sorted(d["reason"] for d in dropped)
    assert reasons == ["cycle", "self_loop", "unknown_reference"]


# Realistic structured-output payload, including a wrong AI date and a cycle.
REALISTIC = {
    "course_name": "PSYC 101 — Intro to Psychology",
    "notes": ["Quiz dates may shift; check Canvas."],
    "items": [
        {"ref": "t1", "title": "Problem Set 1", "kind": "assignment", "due_expression": "due Friday",
         "due_date": "2026-01-17", "due_time": None, "estimated_minutes": 120, "priority_hint": "medium",
         "difficulty": 2, "depends_on": [], "subtasks": []},
        {"ref": "t2", "title": "Read Chapters 1-3", "kind": "reading", "due_expression": "next Tuesday",
         "due_date": "2026-01-20", "due_time": None, "estimated_minutes": 180, "priority_hint": "low",
         "difficulty": 1, "depends_on": [], "subtasks": []},
        {"ref": "t3", "title": "Midterm Exam", "kind": "exam", "due_expression": "Week 3",
         "due_date": None, "due_time": "10:00", "estimated_minutes": 360, "priority_hint": "high",
         "difficulty": 3, "depends_on": ["t1", "t2"],
         "subtasks": [
             {"title": "Make flashcards", "estimated_minutes": 60, "due_expression": "Week 3 Monday",
              "due_date": None},
             {"title": "Practice exam", "estimated_minutes": 90, "due_expression": None, "due_date": None},
         ]},
        {"ref": "t4", "title": "Research Paper Proposal", "kind": "project", "due_expression": "end of month",
         "due_date": "2026-01-31", "due_time": None, "estimated_minutes": 150, "priority_hint": "medium",
         "difficulty": 2, "depends_on": ["t5"], "subtasks": []},
        {"ref": "t5", "title": "Final Paper", "kind": "project", "due_expression": "Mar 5 at 11:59pm",
         "due_date": "2026-03-05", "due_time": None, "estimated_minutes": 900, "priority_hint": "high",
         "difficulty": 3, "depends_on": ["t4", "t9"],
         "subtasks": [
             {"title": "Outline", "estimated_minutes": 90, "due_expression": "Feb 13", "due_date": "2026-02-13"},
             {"title": "Draft", "estimated_minutes": 300, "due_expression": "Feb 27", "due_date": "2026-02-27"},
         ]},
    ],
}


def test_normalize_resolves_dates_and_breaks_cycles():
    extraction = syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)
    preview = syllabus_ingest.normalize_extraction(extraction, ANCHOR, SEMESTER)
    items = {it["ref"]: it for it in preview["items"]}

    assert items["t1"]["due_date"] == "2026-01-16"         # AI said 01-17: corrected
    assert items["t1"]["date_source"] == "rule:upcoming_weekday"
    assert items["t2"]["due_date"] == "2026-01-20"
    assert items["t3"]["due_date"] == "2026-01-30" and items["t3"]["due_time"] == "10:00"
    assert items["t3"]["subtasks"][0]["due_date"] == "2026-01-26"
    assert items["t3"]["subtasks"][1]["due_date"] == "2026-01-30"   # inherits parent
    assert items["t4"]["due_date"] == "2026-01-31"
    assert items["t5"]["due_date"] == "2026-03-05" and items["t5"]["due_time"] == "23:59"
    assert items["t3"]["priority"] == 1 and items["t2"]["priority"] == 3

    # t4 <-> t5 cycle broken; unknown t9 dropped; result is a DAG.
    assert preview["dag_valid"] is True
    edges = [(it["ref"], d) for it in preview["items"] for d in it["depends_on"]]
    validate_dag(list(items), edges)
    assert ("t3", "t1") in edges and ("t3", "t2") in edges
    assert not (("t4", "t5") in edges and ("t5", "t4") in edges)
    assert "t9" not in items["t5"]["depends_on"]
    text = " ".join(preview["warnings"])
    assert "corrected AI date 2026-01-17 -> 2026-01-16" in text
    assert "circular dependency" in text and "unknown item 't9'" in text


def test_extract_with_ai_injects_anchor_and_handles_refusal(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    parsed = syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)
    client = fake_openai.FakeClient(parse_result=fake_openai.completion(parsed=parsed))
    result = syllabus_ingest.extract_with_ai("Syllabus text " * 5, ANCHOR, "America/Chicago", SEMESTER, client)
    assert result.parsed.course_name.startswith("PSYC")
    call = client.calls[0]
    assert call["response_format"] is syllabus_ingest.SyllabusExtraction
    system = call["messages"][0]["content"]
    assert "current_date: 2026-01-14 (Wednesday)" in system
    assert "timezone: America/Chicago" in system and "semester_start_date: 2026-01-12" in system

    refusing = fake_openai.FakeClient(parse_result=fake_openai.completion(refusal="I can't help with that."))
    with pytest.raises(openai_client.AIRefusal):
        syllabus_ingest.extract_with_ai("Syllabus text " * 5, ANCHOR, "UTC", SEMESTER, refusing)


def make_pdf(lines):
    """Build a tiny valid single-page PDF with real extractable text."""
    def esc(s):
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = "BT /F1 12 Tf 72 720 Td 16 TL " + " ".join(f"({esc(l)}) Tj T*" for l in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def test_pdf_text_extraction_and_errors():
    pdf = make_pdf(["PSYC 101 Syllabus", "Problem Set 1 due Friday", "Midterm Exam: Week 3"])
    text = syllabus_ingest.extract_pdf_text(pdf)
    assert "Problem Set 1 due Friday" in text and "Midterm Exam" in text
    with pytest.raises(syllabus_ingest.IngestInputError):
        syllabus_ingest.extract_pdf_text(b"not a pdf at all")
    with pytest.raises(syllabus_ingest.IngestInputError):
        syllabus_ingest.extract_pdf_text(b"")


def test_ingest_endpoint_not_configured(client):
    r = client.post("/api/intelligence/ingest", json={"text": "Problem set 1 due Friday. Midterm in Week 3."})
    assert r.status_code == 503
    assert r.get_json()["code"] == "AI_NOT_CONFIGURED"


def test_ingest_pdf_upload_preview_and_apply(client, flask_app, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    parsed = syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)
    fake = fake_openai.FakeClient(parse_result=fake_openai.completion(parsed=parsed))
    monkeypatch.setattr(openai_client, "get_client", lambda: fake)

    pdf = make_pdf(["PSYC 101", "Problem Set 1 due Friday", "Midterm Week 3", "Final paper Mar 5"])
    r = client.raw.post(
        "/api/intelligence/ingest",
        data={"file": (io.BytesIO(pdf), "syllabus.pdf"), "semester_start_date": "2026-01-12"},
        headers={"X-CSRF-Token": "test-csrf-token"},
        content_type="multipart/form-data",
    )
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["proposal_id"] and len(body["items"]) == 5
    assert "Problem Set 1 due Friday" in fake.calls[0]["messages"][1]["content"]  # PDF text reached the model

    metrics = query(flask_app, "SELECT endpoint, status, total_tokens FROM ai_request_metrics WHERE user_id = ?",
                    (client.user_id,))
    assert metrics[-1] == {"endpoint": "ingest", "status": "ok", "total_tokens": 200}

    # Apply only the exam: its prerequisites (t1, t2) are pulled in automatically.
    r = client.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"], "refs": ["t3"]})
    assert r.status_code == 201, r.get_json()
    applied = r.get_json()
    assert set(applied["task_ids"]) == {"t1", "t2", "t3"}
    assert applied["dependencies"] == 2
    tasks = query(flask_app, "SELECT title, due_date, origin, parent_id FROM planner_tasks WHERE user_id = ?",
                  (client.user_id,))
    assert {t["title"] for t in tasks} >= {"Problem Set 1", "Read Chapters 1-3", "Midterm Exam", "Make flashcards"}
    assert all(t["origin"] == "syllabus" for t in tasks)
    deps = query(flask_app, "SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = ?",
                 (client.user_id,))
    ids = applied["task_ids"]
    assert {(d["task_id"], d["depends_on_task_id"]) for d in deps} == {(ids["t3"], ids["t1"]), (ids["t3"], ids["t2"])}

    # A proposal can only be applied once.
    again = client.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"]})
    assert again.status_code == 409


def test_dependency_endpoint_rejects_cycles(client):
    a = client.post("/planner/add", json={"title": "A"}).get_json()["task"]["id"]
    b = client.post("/planner/add", json={"title": "B"}).get_json()["task"]["id"]
    assert client.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]}).status_code == 200
    r = client.post(f"/api/intelligence/tasks/{a}/dependencies", json={"depends_on": [b]})
    assert r.status_code == 400 and r.get_json()["code"] == "CYCLE_DETECTED"
