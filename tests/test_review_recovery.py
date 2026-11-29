"""Verify in-progress review draft persistence, recovery, and non-disruptive UI."""
from pathlib import Path
import json

from streamlit.testing.v1 import AppTest

import assessment_analysis
import database as db
import shared


def _mock_submission():
    return {
        "id": 42,
        "user_id": 7,
        "candidate_name": "Candidate One",
        "discipline": "Telecom QC",
        "designation": "Inspector",
        "project_assignment": "Project A",
        "status": "Pending Review",
        "exam_date": "2026-11-28",
        "submitted_at": "2026-11-28 09:00:00",
        "graded_at": None,
        "reviewer_comments": "",
        "reviewer_name": None,
        "email": "cand@test.com",
        "iqama_no": "1234567890",
        "employee_no": "EMP-1",
        "conf_agreement_version": "1.0",
        "calculated_mcq_score": 1.0,
        "calculated_mcq_max": 1.0,
        "calculated_essay_score": 0.0,
        "calculated_essay_max": 10.0,
        "calculated_oral_practical_score": 0.0,
        "calculated_oral_practical_max": 10.0,
    }


def _mock_answers():
    return [
        {
            "id": 101,
            "submission_id": 42,
            "submitted_answer": "Candidate essay answer",
            "awarded_score": 0.0,
            "snapshot": json.dumps({
                "q_type": "essay",
                "question_text": "Explain fiber splicing.",
                "rubric": "Mention alignment and loss check.",
                "max_points": 10,
            }),
        },
        {
            "id": 102,
            "submission_id": 42,
            "submitted_answer": "",
            "awarded_score": 0.0,
            "snapshot": json.dumps({
                "q_type": "oral_practical",
                "question_text": "Demonstrate OTDR setup.",
                "rubric": "Verify launch cable.",
                "max_points": 10,
            }),
        },
    ]


def test_review_page_uses_fragment_and_background_draft_persistence():
    source = (Path(__file__).parents[1] / "pages" / "3_Review_Assessments.py").read_text(encoding="utf-8")
    assert "@st.fragment\ndef render_grading_panel()" in source
    assert "with st.form(" not in source.split("# Grading panel.", 1)[1].split("Employment Verification", 1)[0]
    assert "db.save_review_draft" in source
    assert "essay_input(" in source


def test_review_draft_restores_scores_observed_responses_and_comments(monkeypatch):
    sub = _mock_submission()
    answers = _mock_answers()
    saved_drafts = {
        42: {
            "payload": {
                "scores": {"101": 8.5, "102": 9.0},
                "observed_responses": {"102": "Verified launch cable and pulse width."},
                "comments": "Strong practical execution.",
            },
            "updated_at": "2026-11-28 09:10:00",
        }
    }

    monkeypatch.setattr(shared, "require_login", lambda: {"id": 9, "name": "Reviewer", "role": "Reviewer"})
    monkeypatch.setattr(shared, "inject_global_styles", lambda: None)
    monkeypatch.setattr(shared, "render_logo", lambda: None)
    monkeypatch.setattr(shared, "sidebar_nav", lambda user: None)
    monkeypatch.setattr(shared, "cached_submission_review_candidates", lambda actor_id: [sub])
    monkeypatch.setattr(shared, "cached_submission_status_counts", lambda actor_id: {"Pending Review": 1, "Graded": 0})
    monkeypatch.setattr(shared, "cached_submission_page", lambda actor_id, status=None, limit=15, offset=0, submission_id=None: (1, [sub]))
    monkeypatch.setattr(shared, "cached_questions", lambda *args, **kwargs: [])
    monkeypatch.setattr(shared, "clear_read_caches", lambda: None)
    monkeypatch.setattr(db, "assessment_drafts_for_review", lambda actor_id: [])
    monkeypatch.setattr(db, "assessment_project_options", lambda actor_id: ["Project A"])
    monkeypatch.setattr(db, "answer_details", lambda actor_id, sid: answers)
    monkeypatch.setattr(db, "assessment_report", lambda actor_id, s: {"weak_areas": [], "reviewer_feedback_snippet": "Auto summary"})
    monkeypatch.setattr(db, "employment_verification_history_for_assessment", lambda actor_id, sid: [])
    monkeypatch.setattr(db, "review_draft", lambda actor_id, sid: saved_drafts.get(sid))
    monkeypatch.setattr(
        db,
        "save_review_draft",
        lambda actor_id, sid, payload: saved_drafts.__setitem__(sid, {"payload": payload}) or True,
    )
    monkeypatch.setattr(assessment_analysis, "render_assessment_analysis", lambda *args, **kwargs: None)

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "3_Review_Assessments.py"),
        default_timeout=15,
    ).run()

    assert not app.exception
    assert app.session_state["review_score_42_101"] == 8.5
    assert app.session_state["review_score_42_102"] == 9.0
    assert app.session_state["review_observed_val_42_102"] == "Verified launch cable and pulse width."
    assert app.session_state["review_comments_val_42"] == "Strong practical execution."

    score_widget = next(w for w in app.number_input if w.key == "review_score_42_101")
    assert score_widget.value == 8.5
    score_widget.set_value(7.5).run()

    assert not app.exception
    assert saved_drafts[42]["payload"]["scores"]["101"] == 7.5
    assert saved_drafts[42]["payload"]["observed_responses"]["102"] == "Verified launch cable and pulse width."
    assert saved_drafts[42]["payload"]["comments"] == "Strong practical execution."


def test_save_project_does_not_raise_widget_already_instantiated(monkeypatch):
    sub = _mock_submission()
    answers = _mock_answers()
    updated = {}

    monkeypatch.setattr(shared, "require_login", lambda: {"id": 9, "name": "Admin", "role": "Admin"})
    monkeypatch.setattr(shared, "inject_global_styles", lambda: None)
    monkeypatch.setattr(shared, "render_logo", lambda: None)
    monkeypatch.setattr(shared, "sidebar_nav", lambda user: None)
    monkeypatch.setattr(shared, "cached_submission_review_candidates", lambda actor_id: [sub])
    monkeypatch.setattr(shared, "cached_submission_status_counts", lambda actor_id: {"Pending Review": 1, "Graded": 0})
    monkeypatch.setattr(shared, "cached_submission_page", lambda actor_id, status=None, limit=15, offset=0, submission_id=None: (1, [sub]))
    monkeypatch.setattr(shared, "cached_questions", lambda *args, **kwargs: [])
    monkeypatch.setattr(shared, "clear_read_caches", lambda: None)
    monkeypatch.setattr(db, "assessment_drafts_for_review", lambda actor_id: [])
    monkeypatch.setattr(db, "assessment_project_options", lambda actor_id: ["Project A", "Project B"])
    monkeypatch.setattr(
        db,
        "update_assessment_project",
        lambda actor_id, sid, project: updated.update({"sid": sid, "project": project}) or sub.__setitem__("project_assignment", project),
    )
    monkeypatch.setattr(db, "answer_details", lambda actor_id, sid: answers)
    monkeypatch.setattr(db, "assessment_report", lambda actor_id, s: {"weak_areas": [], "reviewer_feedback_snippet": "Auto summary"})
    monkeypatch.setattr(db, "employment_verification_history_for_assessment", lambda actor_id, sid: [])
    monkeypatch.setattr(db, "review_draft", lambda actor_id, sid: None)
    monkeypatch.setattr(assessment_analysis, "render_assessment_analysis", lambda *args, **kwargs: None)

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "pages" / "3_Review_Assessments.py"),
        default_timeout=15,
    ).run()
    assert not app.exception

    project_select = next(w for w in app.selectbox if w.key == "assessment_project_42")
    project_select.set_value("Project B").run()
    save_btn = next(b for b in app.button if b.label == "Save project")
    save_btn.click().run()

    assert not app.exception
    assert updated == {"sid": 42, "project": "Project B"}
    assert any("Assessment project updated." in s.value for s in app.success)
