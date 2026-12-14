"""Verify deleting incomplete candidate schedules in Candidate Schedules."""
from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import database as db
import shared


def _candidate(status="Incomplete", test_date=date(2026, 12, 1)):
    return {
        "id": 12,
        "name": "Candidate One",
        "username": "cand1",
        "email": "cand1@test.com",
        "iqama_no": "1234567890",
        "test_date": test_date,
        "scheduled_discipline": "Welding QC" if test_date else "",
        "discipline": "Welding QC",
        "candidate_role": "Welding Inspector" if test_date else "",
        "project_assignment": "Project A" if test_date else "",
        "test_suspension_allowed": False,
        "assessment_completion_status": status,
    }


def _setup_schedule_page(monkeypatch, candidate):
    monkeypatch.setattr(shared, "require_login", lambda: {"id": 3, "name": "Reviewer", "role": "Reviewer"})
    monkeypatch.setattr(shared, "inject_global_styles", lambda: None)
    monkeypatch.setattr(shared, "render_logo", lambda: None)
    monkeypatch.setattr(shared, "sidebar_nav", lambda user: None)
    monkeypatch.setattr(shared, "cached_candidate_accounts", lambda actor_id: [candidate])
    monkeypatch.setattr(shared, "cached_disciplines", lambda: ["Welding QC"])
    monkeypatch.setattr(shared, "cached_projects", lambda actor_id: ["Project A"])
    monkeypatch.setattr(shared, "clear_read_caches", lambda: None)


def test_delete_incomplete_schedule_requires_confirmation_and_removes_schedule(monkeypatch):
    candidate = _candidate(status="Incomplete", test_date=date(2026, 12, 1))
    _setup_schedule_page(monkeypatch, candidate)
    removed = []

    def fake_remove(actor_id, candidate_id):
        removed.append((actor_id, candidate_id))
        candidate["test_date"] = None
        candidate["scheduled_discipline"] = ""
        candidate["candidate_role"] = ""
        candidate["project_assignment"] = ""
        return candidate["name"]

    monkeypatch.setattr(db, "remove_candidate_schedule", fake_remove)

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "2_Candidate_Schedules.py"),
        default_timeout=15,
    ).run()
    assert not app.exception
    delete_btn = next(b for b in app.button if b.label == "Delete Incomplete Schedule")
    assert delete_btn.disabled

    confirm_box = next(c for c in app.checkbox if c.key == "confirm_delete_schedule_12")
    confirm_box.set_value(True).run()

    delete_btn = next(b for b in app.button if b.label == "Delete Incomplete Schedule")
    assert not delete_btn.disabled
    delete_btn.click().run()

    assert not app.exception
    assert removed == [(3, 12)]
    assert any("Incomplete schedule deleted for Candidate One." in s.value for s in app.success)
    assert not any(b.label == "Delete Incomplete Schedule" for b in app.button)


def test_completed_schedule_cannot_be_deleted_from_ui(monkeypatch):
    candidate = _candidate(status="Complete", test_date=date(2026, 12, 1))
    _setup_schedule_page(monkeypatch, candidate)

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "2_Candidate_Schedules.py"),
        default_timeout=15,
    ).run()
    assert not app.exception
    assert not any(b.label == "Delete Incomplete Schedule" for b in app.button)


def test_e_and_i_schedule_renders_the_date_control(monkeypatch):
    """E&I QC uses the standard schedule form, including its test-date control."""
    candidate = _candidate(status="Incomplete", test_date=None)
    candidate["scheduled_discipline"] = "E&I QC"
    candidate["discipline"] = "E&I QC"
    candidate["candidate_role"] = "Inspector"
    _setup_schedule_page(monkeypatch, candidate)
    monkeypatch.setattr(shared, "cached_disciplines", lambda: ["E&I QC"])

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "2_Candidate_Schedules.py"),
        default_timeout=15,
    ).run()

    assert not app.exception
    assert len(app.date_input) == 1
    assert app.date_input[0].label == "Test date schedule *"


def test_pqcs_schedule_offers_specialist_only(monkeypatch):
    candidate = _candidate(status="Incomplete", test_date=None)
    candidate["scheduled_discipline"] = "PQCS"
    candidate["discipline"] = "PQCS"
    candidate["candidate_role"] = "Specialist"
    _setup_schedule_page(monkeypatch, candidate)
    monkeypatch.setattr(shared, "cached_disciplines", lambda: ["PQCS"])

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "2_Candidate_Schedules.py"),
        default_timeout=15,
    ).run()

    assert not app.exception
    role_select = next(select for select in app.selectbox if select.label == "Candidate Role *")
    assert role_select.options == ["Select role", "Specialist"]


def test_remove_candidate_schedule_rejects_completed_or_unscheduled(monkeypatch):
    class FakeCursor:
        def __init__(self, row, has_sub):
            self._row = row
            self._has_sub = has_sub
            self._last = None
            self.executed = []

        def execute(self, sql, params=()):
            self.executed.append((sql, params))
            if "FROM users" in sql:
                self._last = self._row
            elif "FROM submissions" in sql:
                self._last = (1,) if self._has_sub else None
            else:
                self._last = None
            return self

        def fetchone(self):
            return self._last

    class FakeConn:
        def __init__(self, cursor):
            self._cursor = cursor

        def __enter__(self):
            return self._cursor

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(db, "require", lambda c, actor, roles: {"id": actor, "role": "Reviewer"})

    # Rejects completed schedule
    cur_complete = FakeCursor({"id": 12, "name": "C1", "test_date": date(2026, 12, 1)}, True)
    monkeypatch.setattr(db, "connection", lambda: FakeConn(cur_complete))
    with pytest.raises(ValueError, match="Completed schedules cannot be deleted"):
        db.remove_candidate_schedule(3, 12)

    # Rejects unscheduled candidate
    cur_empty = FakeCursor(
        {"id": 12, "name": "C1", "test_date": None, "scheduled_discipline": "", "candidate_role": "", "project_assignment": ""},
        False,
    )
    monkeypatch.setattr(db, "connection", lambda: FakeConn(cur_empty))
    with pytest.raises(ValueError, match="does not have a schedule to delete"):
        db.remove_candidate_schedule(3, 12)

    # Clears incomplete schedule and draft
    cur_ok = FakeCursor(
        {"id": 12, "name": "C1", "test_date": date(2026, 12, 1), "scheduled_discipline": "Welding QC", "candidate_role": "Welding Inspector", "project_assignment": "Project A"},
        False,
    )
    monkeypatch.setattr(db, "connection", lambda: FakeConn(cur_ok))
    assert db.remove_candidate_schedule(3, 12) == "C1"
    assert any("UPDATE users SET test_date=NULL" in sql for sql, _ in cur_ok.executed)
    assert any("DELETE FROM assessment_drafts WHERE user_id=%s" in sql for sql, _ in cur_ok.executed)
