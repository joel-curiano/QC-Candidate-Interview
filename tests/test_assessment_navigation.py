"""Exercise the real MCQ view across Streamlit widget cleanup and reruns."""
from pathlib import Path
import time

import pytest
from streamlit.testing.v1 import AppTest


@pytest.fixture
def mcq_app():
    source = (Path(__file__).parents[1] / 'app.py').read_text(encoding='utf-8')
    phase = source.split('# ---- MCQ phase ----', 1)[1].split('# ---- Essay phase ----', 1)[0]
    setup = '''
import streamlit as st
import time
MCQ_TIME_LIMIT_SECONDS = 2400
MCQ_QUESTIONS_PER_PAGE = 5
user = {'id': 1}
mcq_questions = [{'id': 1, 'question_text': 'First'}, {'id': 2, 'question_text': 'Second'}]
st.session_state.setdefault('assessment_mcq_options', {1: ['A', 'B'], 2: ['A', 'B']})
responses = st.session_state.setdefault('assessment_responses', {})
def countdown_timer(*args):
    pass
def save_current_assessment_draft(*args):
    pass
def save_assessment_answer(candidate_id, question_id):
    responses[question_id] = st.session_state[f'answer_{question_id}']
def is_unanswered(question_id):
    return not st.session_state.get(f'answer_{question_id}', responses.get(question_id, ''))
'''
    test_file = Path(__file__).parents[1] / '.cache' / 'mcq_navigation_test.py'
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(setup + phase, encoding='utf-8')
    return AppTest.from_file(str(test_file)).run()


def click(app, label):
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception


def test_return_restores_answers_and_allows_completing_blanks(mcq_app):
    app = mcq_app
    app.radio[0].set_value('B').run()
    click(app, 'Continue to Essay Questions')
    assert not app.radio
    click(app, 'Return to unanswered questions')
    assert app.radio[0].value == 'B'
    assert app.radio[1].value is None
    app.radio[1].set_value('A').run()
    click(app, 'Continue to Essay Questions')
    assert app.session_state['assessment_responses'] == {1: 'B', 2: 'A'}
    assert app.session_state['assessment_phase'] == 'essay'


def test_mcq_answers_render_in_a_fragment():
    source = (Path(__file__).parents[1] / 'app.py').read_text(encoding='utf-8')
    phase = source.split('# ---- MCQ phase ----', 1)[1].split('# ---- Essay phase ----', 1)[0]
    assert '@st.fragment\n        def render_mcq_answers' in phase
    assert 'MCQ_QUESTIONS_PER_PAGE = 5' in source
    assert 'Previous questions' in phase
    assert 'Next questions' in phase


def test_proceed_preserves_saved_answers(mcq_app):
    app = mcq_app
    app.radio[0].set_value('B').run()
    click(app, 'Continue to Essay Questions')
    click(app, 'Continue with unanswered questions')
    assert app.session_state['assessment_responses'] == {1: 'B', 2: '[Unanswered]'}
    assert app.session_state['assessment_mcq_unanswered_count'] == 1


def test_expired_mcq_proceeds_to_essay_and_marks_blanks(mcq_app):
    app = mcq_app
    app.radio[0].set_value('B').run()
    app.session_state['assessment_responses'].clear()
    app.session_state['assessment_mcq_deadline'] = time.time() - 1
    next(button for button in app.button if button.label == 'Continue to Essay Questions').click().run()
    assert not app.exception
    assert app.session_state['assessment_phase'] == 'essay'
    assert app.session_state['assessment_responses'] == {
        1: 'B',
        2: '[Unanswered - time expired]',
    }


def test_pagination_preserves_answers_when_returning_to_previous_page():
    source = (Path(__file__).parents[1] / 'app.py').read_text(encoding='utf-8')
    phase = source.split('# ---- MCQ phase ----', 1)[1].split('# ---- Essay phase ----', 1)[0]
    setup = '''
import streamlit as st
import time
MCQ_TIME_LIMIT_SECONDS = 2400
MCQ_QUESTIONS_PER_PAGE = 5
user = {'id': 1}
mcq_questions = [{'id': i, 'question_text': f'Question {i}'} for i in range(1, 7)]
st.session_state.setdefault('assessment_mcq_options', {i: ['A', 'B'] for i in range(1, 7)})
responses = st.session_state.setdefault('assessment_responses', {})
def countdown_timer(*args):
    pass
def save_current_assessment_draft(*args):
    pass
def save_assessment_answer(candidate_id, question_id):
    responses[question_id] = st.session_state[f'answer_{question_id}']
def is_unanswered(question_id):
    return not st.session_state.get(f'answer_{question_id}', responses.get(question_id, ''))
'''
    test_file = Path(__file__).parents[1] / '.cache' / 'mcq_pagination_test.py'
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(setup + phase, encoding='utf-8')
    app = AppTest.from_file(str(test_file)).run()

    app.radio[0].set_value('B').run()
    app.radio[2].set_value('A').run()
    click(app, 'Next questions')
    assert len(app.radio) == 1
    app.radio[0].set_value('B').run()

    click(app, 'Previous questions')
    assert len(app.radio) == 5
    assert app.radio[0].value == 'B'
    assert app.radio[1].value is None
    assert app.radio[2].value == 'A'
    assert app.radio[3].value is None
    assert app.radio[4].value is None

    click(app, 'Next questions')
    assert len(app.radio) == 1
    assert app.radio[0].value == 'B'


def _essay_app(initial_answer='', expired=False):
    source = (Path(__file__).parents[1] / 'app.py').read_text(encoding='utf-8')
    phase = '# ---- Essay phase ----\n' + source.split('# ---- Essay phase ----', 1)[1]
    phase = phase.replace('\nelse:\n', '\nif True:\n', 1)
    deadline_offset = -10 if expired else 360
    setup = f'''
import streamlit as st
import time
ESSAY_TIME_LIMIT_SECONDS = 360
user = {{'id': 1}}
essay_questions = [
    {{'id': 10, 'question_text': 'Explain weld inspection.'}},
    {{'id': 11, 'question_text': 'Explain coating thickness.'}},
]
responses = st.session_state.setdefault('assessment_responses', {{10: {initial_answer!r}}})
st.session_state.setdefault('attempt_token', 'tok-1')
st.session_state.setdefault('assessment_essay_started_at', {{10: time.time() - (360 - ({deadline_offset}))}})
def countdown_timer(*args):
    pass
def save_current_assessment_draft(*args):
    pass
def save_assessment_answer(candidate_id, question_id):
    responses[question_id] = st.session_state[f'answer_{{question_id}}']
def essay_input(**kwargs):
    return kwargs.get('default', '')
def submit_candidate_assessment():
    st.session_state['submitted_called'] = True
'''
    test_file = Path(__file__).parents[1] / '.cache' / 'essay_navigation_test.py'
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(setup + phase, encoding='utf-8')
    return AppTest.from_file(str(test_file)).run()


def test_essay_next_question_prompts_to_commit_and_blocks_going_back():
    app = _essay_app(initial_answer='Visual and NDT checks.')
    click(app, 'Save answer and go to next question')
    assert any(
        'locked in as final' in w.value and 'not be able to go back' in w.value
        for w in app.warning
    )
    assert app.session_state['assessment_essay_index'] == 0

    click(app, 'Stay on this question')
    assert app.session_state['assessment_essay_index'] == 0

    click(app, 'Save answer and go to next question')
    click(app, 'Lock in answer and continue')
    assert app.session_state['assessment_essay_index'] == 1
    assert app.session_state['assessment_responses'][10] == 'Visual and NDT checks.'


def test_essay_last_question_commits_and_submits_with_oral_test_prompt():
    app = _essay_app(initial_answer='Visual and NDT checks.')
    app.session_state['assessment_essay_index'] = 1
    app.session_state['assessment_responses'][11] = 'Verify DFT calibration.'
    app.run()

    click(app, 'Save answer and finish test')
    assert any(
        'Multiple Choice and Essay answers will be submitted' in w.value
        for w in app.warning
    )
    click(app, 'Lock in answer and submit')
    assert app.session_state['submitted_called'] is True
    assert app.session_state['assessment_responses'][11] == 'Verify DFT calibration.'

    app_source = (Path(__file__).parents[1] / 'app.py').read_text(encoding='utf-8')
    assert 'computer-aided test' in app_source
    assert 'is now complete' in app_source
    assert 'interviewer or proctor for your Oral test' in app_source
    assert 'Submit assessment' not in app_source


def test_essay_blank_next_question_prompts_and_allows_continuing():
    app = _essay_app(initial_answer='')
    click(app, 'Save answer and go to next question')
    assert any(
        'not written an answer yet' in w.value and 'not be able to go back' in w.value
        for w in app.warning
    )
    click(app, 'Continue without an answer')
    assert app.session_state['assessment_essay_index'] == 1
    assert app.session_state['assessment_responses'][10] == ''


def test_essay_expired_proceeds_without_confirmation():
    app = _essay_app(initial_answer='', expired=True)
    click(app, 'Time expired: Go to next question')
    assert app.session_state['assessment_essay_index'] == 1
    assert app.session_state['assessment_responses'][10] == '[No response submitted - time expired]'
