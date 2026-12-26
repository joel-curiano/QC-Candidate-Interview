import json
from datetime import date, timedelta
import pytest
import database as db

PASSWORD = 'test-password-123'

@pytest.fixture
def accounts(postgres_db):
    db.init_db()
    db.create_user('admin', 'Administrator', PASSWORD, bootstrap=True)
    admin = db.authenticate('admin', PASSWORD)['id']
    db.create_user('reviewer', 'Reviewer', PASSWORD, 'Reviewer', actor=admin, email='reviewer@example.com')
    db.create_user('alice', 'Alice', PASSWORD, actor=admin, email='alice@example.com', test_date=date.today())
    db.create_user('bob', 'Bob', PASSWORD, actor=admin, email='bob@example.com', test_date=date.today())
    return {name: db.authenticate(name, PASSWORD)['id'] for name in ('admin', 'reviewer', 'alice', 'bob')}

def attempt(accounts, token='attempt'):
    qs = db.questions('Welding QC')
    responses = {q['id']: q['correct_answer'] if q['q_type'] == 'mcq' else 'Inspection evidence and closure.' for q in qs}
    sid = db.submit(accounts['alice'], 'Welding QC', responses, token)
    return sid, responses

def test_auth_and_roles(accounts):
    assert db.authenticate('ALICE', PASSWORD)['role'] == 'Candidate'
    assert db.authenticate('alice', 'incorrect') is None
    with pytest.raises(ValueError):
        db.create_user('evil', 'Evil', PASSWORD, 'Admin')
    with pytest.raises(ValueError):
        db.create_user('second', 'Second', PASSWORD, bootstrap=True)
    with pytest.raises(ValueError):
        db.set_active(accounts['alice'], 1, False)
    with pytest.raises(ValueError):
        db.create_user('staff', 'Staff', PASSWORD, 'Reviewer', actor=accounts['reviewer'])
    with db.connection() as c:
        assert c.execute("SELECT password FROM users WHERE username='alice'").fetchone()['password'] != PASSWORD
    db.add_question(accounts['reviewer'], 'E&I QC', 'mcq', 'Choose E&I evidence', ['A', 'B'], 'A', '')
    assert 'E&I QC' in db.disciplines()
    assert 'Mechanical QC' in db.disciplines()
    assert 'Telecom QC' in db.disciplines()
    assert 'Batch Plant Civil QC' in db.disciplines()
    assert 'Welding Pipeline QC' in db.disciplines()
    assert 'Welding Piping QC' in db.disciplines()
    assert 'Mechanical Piping QC' in db.disciplines()
    assert 'Mechanical Piping (RTR/RTP) QC' in db.disciplines()
    assert 'Mechanical Pipeline QC' in db.disciplines()
    assert 'Coating (Internal) QC' in db.disciplines()

def test_candidate_login_requires_scheduled_date(accounts):
    db.create_user('future', 'Future Candidate', PASSWORD, actor=accounts['admin'], email='future@example.com', test_date=date.today() + timedelta(days=1))
    assert db.authenticate('future', PASSWORD) is None


def test_submission_retires_candidate_username_and_login(accounts):
    sid, _ = attempt(accounts, token='retire-candidate-credentials')

    assert sid
    assert db.authenticate('alice', PASSWORD) is None
    with db.connection() as c:
        candidate = c.execute(
            'SELECT username, active_login_token FROM users WHERE id=%s',
            (accounts['alice'],),
        ).fetchone()
    assert candidate['username'] is None
    assert candidate['active_login_token'] is None


def test_rescheduled_candidate_username_uses_incrementing_suffix(accounts):
    candidate_id = accounts['alice']
    base_username = 'ali'
    db.create_user(
        base_username, 'Existing One', PASSWORD, 'Reviewer', actor=accounts['admin'],
        email='existing-one@example.com',
    )
    db.create_user(
        f'{base_username}-1', 'Existing Two', PASSWORD, 'Reviewer', actor=accounts['admin'],
        email='existing-two@example.com',
    )
    with db.connection() as c:
        c.execute(
            "UPDATE users SET name='Mohammad Ali', username=NULL WHERE id=%s",
            (candidate_id,),
        )

    username = db.update_candidate_schedule(
        accounts['admin'], candidate_id, date.today(), 'Unassigned', 'Welding QC',
    )

    assert username == f'{base_username}-2'


@pytest.mark.parametrize(
    ('name', 'expected'),
    [
        ('Ahmed Hassan', 'ahmed'),
        ('Mohammad Ali', 'ali'),
        ('Mohammed Saleh', 'saleh'),
        ('Mohamad Noor', 'noor'),
        ('Mohamed Omar', 'omar'),
        ('Md. Iqbal', 'iqbal'),
    ],
)
def test_automatic_candidate_username_uses_required_name_part(name, expected):
    assert db._automatic_candidate_username(name, 7) == expected


def test_admin_can_delete_candidate_account_and_assessment_data(accounts):
    sid, _ = attempt(accounts, token='candidate-account-deletion')
    db.save_assessment_draft(accounts['alice'], {'assessment_phase': 'mcq'})

    db.delete_user(accounts['admin'], accounts['alice'])

    with db.connection() as c:
        assert c.execute('SELECT id FROM users WHERE id=%s', (accounts['alice'],)).fetchone() is None
        assert c.execute('SELECT id FROM submissions WHERE id=%s', (sid,)).fetchone() is None
        assert c.execute('SELECT id FROM answers WHERE submission_id=%s', (sid,)).fetchall() == []
        assert c.execute(
            'SELECT user_id FROM assessment_drafts WHERE user_id=%s', (accounts['alice'],)
        ).fetchone() is None


def test_adverse_employment_finding_requires_evidence_notes_and_outcome():
    with pytest.raises(ValueError, match='evidence source'):
        db.record_employment_verification(
            1, 2, 'Adverse finding', date.today(),
        )


def test_employment_verification_keeps_auditable_history_and_role_scope(accounts):
    with pytest.raises(ValueError):
        db.employment_verification_candidates(accounts['reviewer'])
    with pytest.raises(ValueError, match='evidence source'):
        db.record_employment_verification(
            accounts['admin'], accounts['alice'], 'Adverse finding', date.today(),
            notes='Document details did not match issuer records.',
            outcome='Escalated for HR review.',
        )

    pending_id = db.record_employment_verification(
        accounts['admin'], accounts['alice'], 'Pending', date.today(),
        evidence_source='Issuer verification request',
        notes='Confirmation requested.',
        outcome='Awaiting response.',
    )
    adverse_id = db.record_employment_verification(
        accounts['admin'], accounts['alice'], 'Adverse finding', date.today(),
        evidence_source='Issuer confirmation email',
        notes='The issuer confirmed the certificate number was not issued.',
        outcome='Referred to HR for employment decision.',
    )
    assert adverse_id > pending_id

    sid, _ = attempt(accounts, token='employment-verification-history')
    history = db.employment_verification_history_for_assessment(accounts['reviewer'], sid)
    assert [entry['status'] for entry in history] == ['Adverse finding', 'Pending']
    assert history[0]['recorded_by_name'] == 'Administrator'
    assert history[0]['evidence_source'] == 'Issuer confirmation email'
    assert history[0]['outcome'] == 'Referred to HR for employment decision.'
    with pytest.raises(ValueError, match='employment verification history'):
        db.delete_user(accounts['admin'], accounts['alice'])

    submission = next(row for row in db.submissions(accounts['reviewer']) if row['id'] == sid)
    assert db.result(submission) == 'Pending Review'

    candidate_rows = db.employment_verification_candidates(accounts['admin'])
    alice = next(row for row in candidate_rows if row['id'] == accounts['alice'])
    assert alice['status'] == 'Adverse finding'


def test_verified_login_replaces_orphaned_session_token(accounts):
    user_id = accounts['reviewer']
    assert db.claim_login(user_id, 'first-token')
    assert db.login_is_active(user_id, 'first-token')

    assert db.claim_login(user_id, 'replacement-token')
    assert not db.login_is_active(user_id, 'first-token')
    assert db.login_is_active(user_id, 'replacement-token')

    db.release_login(user_id, 'first-token')
    assert db.login_is_active(user_id, 'replacement-token')
    db.release_login(user_id, 'replacement-token')
    assert not db.login_is_active(user_id, 'replacement-token')

def test_change_password_requires_current_password(accounts):
    with pytest.raises(ValueError, match='Current password is incorrect'):
        db.change_password(accounts['alice'], 'wrong-password', 'new-password')
    with pytest.raises(ValueError, match='at least 6 characters'):
        db.change_password(accounts['alice'], PASSWORD, 'short')
    with pytest.raises(ValueError, match='different'):
        db.change_password(accounts['alice'], PASSWORD, PASSWORD)

    db.change_password(accounts['alice'], PASSWORD, 'new-password')

    assert db.authenticate('alice', PASSWORD) is None
    assert db.authenticate('alice', 'new-password')['id'] == accounts['alice']

    temporary_password = db.generate_password()
    db.set_candidate_temporary_password(accounts['admin'], accounts['alice'], temporary_password)
    assert db.authenticate('alice', 'new-password') is None
    assert db.authenticate('alice', temporary_password)['id'] == accounts['alice']
    with pytest.raises(ValueError):
        db.set_candidate_temporary_password(accounts['alice'], accounts['bob'], temporary_password)

    reviewer_password = db.generate_password()
    db.set_reviewer_temporary_password(accounts['admin'], accounts['reviewer'], reviewer_password)
    assert db.authenticate('reviewer', PASSWORD) is None
    assert db.authenticate('reviewer', reviewer_password)['id'] == accounts['reviewer']
    with pytest.raises(ValueError):
        db.set_reviewer_temporary_password(accounts['reviewer'], accounts['reviewer'], reviewer_password)


def test_generated_password_meets_requirements():
    password = db.generate_password()
    assert len(password) == 12
    assert any(char.islower() for char in password)
    assert any(char.isupper() for char in password)
    assert any(char.isdigit() for char in password)
    assert any(not char.isalnum() for char in password)
    assert password != db.generate_password()

    # Test candidate alphanumeric passwords
    cand_password = db.generate_password(length=6, alphanumeric_only=True)
    assert len(cand_password) == 6
    assert any(char.islower() for char in cand_password)
    assert any(char.isupper() for char in cand_password)
    assert any(char.isdigit() for char in cand_password)
    assert all(char.isalnum() for char in cand_password)


def test_scoring_and_isolation(accounts):
    sid, responses = attempt(accounts)
    assert db.submit(accounts['alice'], 'Welding QC', responses, 'attempt') == sid
    assert db.submissions(accounts['bob']) == []
    sub = db.submissions(accounts['alice'])[0]
    assert db.result(sub) == 'Pending Review'
    with pytest.raises(ValueError):
        db.answer_details(accounts['alice'], sid)
    answers = db.answer_details(accounts['reviewer'], sid)
    essay = next(a for a in answers if json.loads(a['snapshot'])['q_type'] == 'essay')
    with pytest.raises(ValueError):
        db.grade(accounts['alice'], sid, {essay['id']: 20}, '')
    for bad in (-1, 21, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            db.grade(accounts['reviewer'], sid, {essay['id']: bad}, '')
    with pytest.raises(ValueError):
        db.grade(accounts['reviewer'], sid, {}, '')
    db.grade(accounts['reviewer'], sid, {essay['id']: 11}, 'Meets threshold')
    graded = db.submissions(accounts['alice'])[0]
    assert db.result(graded) == 'PASS (70.0%)'
    with db.connection() as c:
        stored = c.execute(
            '''SELECT has_stored_scores, mcq_score, essay_score, oral_practical_score,
                      mcq_max, essay_max, oral_practical_max
               FROM submissions WHERE id=%s''',
            (sid,),
        ).fetchone()
    assert stored['has_stored_scores'] is True
    assert (stored['mcq_max'], stored['essay_max'], stored['oral_practical_max']) == (60, 20, 20)
    assert sum(stored[key] for key in ('mcq_score', 'essay_score', 'oral_practical_score')) == pytest.approx(70)
    with pytest.raises(ValueError):
        db.grade(accounts['admin'], sid, {essay['id']: 0}, '')


def test_admin_can_submit_a_saved_candidate_assessment(accounts):
    questions = db.questions('Welding QC')
    mcq_ids = [question['id'] for question in questions if question['q_type'] == 'mcq']
    essay_ids = [question['id'] for question in questions if question['q_type'] == 'essay']
    responses = {
        question['id']: (
            None if question['id'] == mcq_ids[0]
            else question['correct_answer'] if question['q_type'] == 'mcq'
            else 'Inspection evidence and closure.'
        )
        for question in questions
        if question['q_type'] != 'oral_practical'
    }
    db.save_assessment_draft(accounts['alice'], {
        'attempt_token': 'admin-recovery',
        'assessment_discipline': 'Welding QC',
        'assessment_mcq_ids': mcq_ids,
        'assessment_essay_ids': essay_ids,
        'assessment_reviewer_ids': [],
        'assessment_responses': responses,
        'candidate_details': {'name': 'Alice', 'designation': 'Inspector'},
    })

    submission_id = db.submit_candidate_draft(accounts['admin'], accounts['alice'])

    answers = db.answer_details(accounts['admin'], submission_id)
    recovered_answer = next(answer for answer in answers if answer['question_id'] == mcq_ids[0])
    assert recovered_answer['submitted_answer'] == '[Unanswered]'
    assert db.assessment_draft(accounts['alice']) is None


def test_reviewer_can_see_legacy_unassigned_candidate(accounts):
    attempt(accounts, 'legacy-unassigned')
    db.update_staff_projects(accounts['admin'], accounts['reviewer'], ['Project A'])
    db.update_reviewer_disciplines(accounts['admin'], accounts['reviewer'], ['Welding QC'])
    with db.connection() as c:
        c.execute(
            "UPDATE users SET project_assignment='', scheduled_discipline='Welding QC' WHERE id=%s",
            (accounts['alice'],),
        )

    assert [sub['user_id'] for sub in db.submissions(accounts['reviewer'])] == [accounts['alice']]


def test_candidate_assessments_keep_individual_project_assignments(accounts):
    db.add_project(accounts['admin'], 'Project A')
    db.add_project(accounts['admin'], 'Project B')
    db.add_project(accounts['admin'], 'Project C')
    db.update_candidate_schedule(
        accounts['admin'], accounts['alice'], date.today(), 'Project A', 'Welding QC',
    )
    first_submission, _ = attempt(accounts, 'project-a-assessment')
    db.update_candidate_schedule(
        accounts['admin'], accounts['alice'], date.today(), 'Project B', 'Welding QC',
    )
    second_submission, _ = attempt(accounts, 'project-b-assessment')

    db.update_assessment_project(accounts['admin'], first_submission, 'Project B')

    projects = {
        row['id']: row['project_assignment']
        for row in db.submissions(accounts['admin'])
        if row['id'] in (first_submission, second_submission)
    }
    assert projects == {
        first_submission: 'Project B',
        second_submission: 'Project B',
    }
    db.update_assessment_project(accounts['admin'], first_submission, 'Unassigned')
    projects = {
        row['id']: row['project_assignment']
        for row in db.submissions(accounts['admin'])
        if row['id'] in (first_submission, second_submission)
    }
    assert projects == {
        first_submission: 'Unassigned',
        second_submission: 'Project B',
    }
    with db.connection() as c:
        candidate = c.execute(
            'SELECT project_assignment FROM users WHERE id=%s', (accounts['alice'],)
        ).fetchone()
    assert candidate['project_assignment'] == 'Project B'

    db.update_staff_projects(accounts['admin'], accounts['reviewer'], ['Project A', 'Project B'])
    assert db.assessment_project_options(accounts['reviewer']) == ['Project A', 'Project B']
    db.update_assessment_project(accounts['reviewer'], first_submission, 'Project A')
    assert next(
        row for row in db.submissions(accounts['admin']) if row['id'] == first_submission
    )['project_assignment'] == 'Project A'
    with pytest.raises(ValueError, match='assigned projects'):
        db.update_assessment_project(accounts['reviewer'], first_submission, 'Project C')

def test_validation_and_snapshots(accounts):
    qs = db.questions('Welding QC')
    with pytest.raises(ValueError):
        db.submit(accounts['alice'], 'Welding QC', {q['id']: '' for q in qs}, 'blank')
    assert db.submissions(accounts['alice']) == []
    sid, responses = attempt(accounts)
    db.set_active(accounts['admin'], qs[0]['id'], False)
    with pytest.raises(ValueError):
        db.submit(accounts['alice'], 'Welding QC', responses, 'stale')
    assert len(db.answer_details(accounts['admin'], sid)) == 2
    assert json.loads(db.answer_details(accounts['admin'], sid)[0]['snapshot'])['max_points'] == 10

def test_mcq_only_and_wrong_answer(accounts):
    db.add_question(accounts['admin'], 'Test', 'mcq', 'Choose A', ['A', 'B'], 'A', '')
    q = db.questions('Test')[0]
    sid = db.submit(accounts['alice'], 'Test', {q['id']: 'B'}, 'wrong')
    assert db.result(db.submissions(accounts['alice'])[0]) == 'FAIL (0.0%)'
    assert db.answer_details(accounts['admin'], sid)[0]['awarded_score'] == 0


def test_wipe_questions_archives_used_questions_and_preserves_answer_references(accounts):
    qs = db.questions('Welding QC')
    responses = {q['id']: q['correct_answer'] if q['q_type'] == 'mcq' else 'Inspection evidence and closure.' for q in qs}
    sid = db.submit(accounts['alice'], 'Welding QC', responses, 'archive-wipe')

    db.wipe_questions(accounts['admin'])

    with db.connection() as c:
        archived = c.execute('SELECT * FROM archived_questions ORDER BY id').fetchall()
        assert len(archived) == len(qs)
        archived_ids = {row['source_question_id'] for row in archived}
        assert archived_ids == {q['id'] for q in qs}
        answer_question_ids = {row['question_id'] for row in c.execute('SELECT question_id FROM answers WHERE submission_id=%s', (sid,)).fetchall()}
        assert answer_question_ids == {row['id'] for row in archived}
        assert c.execute('SELECT COUNT(*) FROM questions WHERE id = ANY(%s)', ([q['id'] for q in qs],)).fetchone()[0] == 0


def test_wipe_inspector_questions_includes_blank_candidate_role(accounts):
    db.add_question(
        accounts['admin'], 'Inspector Blank Role Test', 'mcq',
        'Choose the accepted option.', ['Accepted', 'Rejected'], 'Accepted', '',
    )
    question = db.questions('Inspector Blank Role Test')[0]
    with db.connection() as c:
        c.execute("UPDATE questions SET candidate_role = '' WHERE id = %s", (question['id'],))

    submission_id = db.submit(
        accounts['alice'], 'Inspector Blank Role Test',
        {question['id']: 'Accepted'}, 'inspector-blank-role-wipe',
    )
    db.wipe_questions(
        accounts['admin'], 'Inspector Blank Role Test', 'Inspector',
    )

    with db.connection() as c:
        archived = c.execute(
            'SELECT id, source_question_id, candidate_role FROM archived_questions WHERE source_question_id = %s',
            (question['id'],),
        ).fetchone()
        assert archived['source_question_id'] == question['id']
        assert archived['candidate_role'] == ''
        assert c.execute(
            'SELECT COUNT(*) FROM answers WHERE submission_id = %s AND question_id = %s',
            (submission_id, archived['id']),
        ).fetchone()[0] == 1


def test_concurrent_duplicate_submission(accounts):
    from concurrent.futures import ThreadPoolExecutor
    qs = db.questions('Welding QC')
    responses = {q['id']: q['correct_answer'] if q['q_type'] == 'mcq' else 'Essay' for q in qs}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(db.submit, accounts['alice'], 'Welding QC', responses, 'same-token') for _ in range(2)]
        ids = [future.result() for future in futures]
    assert ids[0] == ids[1]
    assert len(db.submissions(accounts['alice'])) == 1


def test_concurrent_review_and_transaction_rollback(accounts):
    from concurrent.futures import ThreadPoolExecutor
    sid, _ = attempt(accounts)
    essays = [a for a in db.answer_details(accounts['admin'], sid) if json.loads(a['snapshot'])['q_type'] == 'essay']
    scores = {a['id']: 15 for a in essays}

    def finalize():
        try:
            db.grade(accounts['reviewer'], sid, scores, 'Reviewed')
            return 'saved'
        except ValueError:
            return 'already graded'

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(finalize) for _ in range(2)]
        assert sorted(f.result() for f in futures) == ['already graded', 'saved']

    db.add_question(accounts['admin'], 'Welding QC', 'essay', 'Second essay', [], '', 'Rubric')
    sid, _ = attempt(accounts, 'rollback')
    essays = [a for a in db.answer_details(accounts['admin'], sid) if json.loads(a['snapshot'])['q_type'] == 'essay']
    with pytest.raises(ValueError):
        db.grade(accounts['reviewer'], sid, {essays[0]['id']: 10, essays[1]['id']: 11}, '')
    assert all(a['awarded_score'] == 0 for a in db.answer_details(accounts['admin'], sid) if json.loads(a['snapshot'])['q_type'] == 'essay')
    assert db.submissions(accounts['alice'])[0]['status'] == 'Pending Review'


@pytest.mark.parametrize('existing_bank', [False, True])
def test_civil_qc_seed_is_idempotent(postgres_db, existing_bank):
    if existing_bank:
        with db.connection() as c:
            c.execute("INSERT INTO questions(discipline,q_type,question_text,options,correct_answer,max_points) VALUES ('Other QC','mcq','Existing question','[\"A\",\"B\"]','A',10)")
    db.init_db()
    civil = db.questions('Civil QC')
    assert {q['q_type'] for q in civil} == {'mcq', 'essay'}
    assert len(civil) == 2
    ids = {q['id'] for q in civil}
    db.init_db()
    assert {q['id'] for q in db.questions('Civil QC')} == ids
    with db.connection() as c:
        c.execute("UPDATE questions SET active=0 WHERE discipline='Civil QC'")
    db.init_db()
    assert db.questions('Civil QC') == []
    assert {q['id'] for q in db.questions('Civil QC', include_inactive=True)} == ids
    if existing_bank:
        assert len(db.questions('Other QC')) == 1


def test_submission_with_timed_out_essay(accounts):
    qs = db.questions('Welding QC')
    mcq = next(q for q in qs if q['q_type'] == 'mcq')
    essay = next(q for q in qs if q['q_type'] == 'essay')
    responses = {
        mcq['id']: 'Shielding gas and clean bevel',
        essay['id']: '[No response submitted - time expired]',
    }
    sid = db.submit(accounts['alice'], 'Welding QC', responses, 'timeout-attempt')
    assert sid > 0
    answers = db.answer_details(accounts['admin'], sid)
    essay_ans = next(a for a in answers if a['question_id'] == essay['id'])
    assert essay_ans['submitted_answer'] == '[No response submitted - time expired]'


def test_stored_submission_scores_remain_visible_without_answers(accounts):
    submission_id, _ = attempt(accounts, 'stored-score-recovery')
    with db.connection() as c:
        c.execute('DELETE FROM answers WHERE submission_id=%s', (submission_id,))
        c.execute(
            '''UPDATE submissions
               SET mcq_score=40, essay_score=14.5, oral_practical_score=14,
                   mcq_max=60, essay_max=20, oral_practical_max=20,
                   max_possible_points=100, has_stored_scores=TRUE
               WHERE id=%s''',
            (submission_id,),
        )

    submission = next(row for row in db.submissions(accounts['admin']) if row['id'] == submission_id)

    assert db.category_result(submission, 'mcq') == '40.0% of 60%'
    assert db.category_result(submission, 'essay') == '14.5% of 20%'
    assert db.category_result(submission, 'oral_practical') == '14.0% of 20%'
    assert db.result(submission) == 'FAIL (68.5%)'


def test_assessment_report_persists_across_review_and_grading(accounts):
    sid, responses = attempt(accounts)
    submission = next(s for s in db.submissions(accounts['alice']) if s['id'] == sid)
    first = db.assessment_report(accounts['alice'], submission)
    assert db.assessment_report(accounts['reviewer'], submission) == first
    with pytest.raises(ValueError, match='Assessment not found'):
        db.assessment_report(accounts['bob'], submission)
    answers = db.answer_details(accounts['reviewer'], sid)
    scores = {a['id']: 8 for a in answers if json.loads(a['snapshot'])['q_type'] != 'mcq'}
    db.grade(accounts['reviewer'], sid, scores, 'Reviewed')
    graded = db.assessment_report(accounts['alice'], submission)
    assert graded['is_graded'] is True
    assert db.assessment_report(accounts['reviewer'], submission) == graded
    with db.connection() as c:
        saved = c.execute('SELECT analysis_reports FROM submissions WHERE id=%s', (sid,)).fetchone()['analysis_reports']
    assert saved['Pending Review'] == first
    assert saved['Graded'] == graded
