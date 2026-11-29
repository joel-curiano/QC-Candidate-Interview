"""Run with: streamlit run app.py

Entry point for the CTA Portal.

Process flow:
  1. Configure the page and inject global CSS once (cached).
  2. On first run, initialise the database schema (idempotent).
  3. If no users exist, render the bootstrap Admin setup form and stop.
  4. If the user is not signed in, render the login form and stop.
  5. Redirect Admin/Reviewer users to the first page in the pages/ directory.
  6. Candidate users see the assessment runner inline on this page.

Server-side timer:
  The MCQ and Essay deadlines are Unix timestamps stored in the Supabase
  assessment draft (JSON payload).  On browser refresh or device switch the
  draft is restored and the original deadlines are reused, so no extra time
  is granted.  The client-side countdown is purely cosmetic; it is
  re-seeded from the server-calculated remaining seconds on every Streamlit
  rerun.
"""
import base64
import json
import secrets
import time
from datetime import date
from pathlib import Path

from PIL import Image as PILImage
import streamlit as st
import streamlit.components.v1 as components

import database as db
import assessment_analysis
from assessment_input import essay_input
from question_types import QUESTION_TYPES, REVIEWER_SCORED_TYPES
from email_service import EmailDeliveryError, send_reviewer_credentials
from candidate_roles import is_valid_candidate_role
from shared import (
    cached_disciplines,
    cached_has_users,
    cached_maintenance_mode,
    cached_questions,
    cached_assessment_settings,
    clear_read_caches,
    inject_global_styles,
    render_logo,
    countdown_timer,
    format_result_datetime,
)
import re


# ---------------------------------------------------------------------------
# Tab icon - cached to avoid re-reading the file on every rerun
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def _load_tab_icon():
    base_dir = Path(__file__).resolve().parent
    icon_png_path = base_dir / "img" / "Icon" / "CAT-Tab-Icon.png"
    static_favicon_path = base_dir / "static" / "favicon.png"

    if icon_png_path.exists():
        try:
            # Do not pass a PIL image into st.set_page_config. Streamlit
            # serializes it during startup, and a deployment can fail before
            # rendering the app if Pillow cannot decode that PNG.
            return ":material/assignment:"
        except Exception:
            pass

    src_white = base_dir / "img" / "Icon" / "CAT Icon White Background.png"
    if src_white.exists():
        try:
            from PIL import ImageDraw

            src = PILImage.open(src_white).convert("RGBA")
            alpha = src.split()[3]
            bbox = alpha.getbbox()
            cropped = src.crop(bbox) if bbox else src
            size = 512
            badge = PILImage.new("RGBA", (size, size), (0, 0, 0, 0))
            draw = ImageDraw.Draw(badge)
            margin, radius, border_w = 20, 112, 14
            draw.rounded_rectangle(
                [margin, margin, size - margin, size - margin],
                radius=radius,
                fill=(255, 255, 255, 255),
                outline=(181, 31, 45, 255),
                width=border_w,
            )
            inner_pad = 56
            max_w, max_h = size - 2 * inner_pad, size - 2 * inner_pad
            w, h = cropped.size
            scale = min(max_w / w, max_h / h)
            cat_resized = cropped.resize((int(w * scale), int(h * scale)), PILImage.Resampling.LANCZOS)
            pos_x = (size - cat_resized.width) // 2
            pos_y = (size - cat_resized.height) // 2
            badge.paste(cat_resized, (pos_x, pos_y), cat_resized)
            icon_png_path.parent.mkdir(parents=True, exist_ok=True)
            static_favicon_path.parent.mkdir(parents=True, exist_ok=True)
            badge.save(icon_png_path, format="PNG")
            badge.save(static_favicon_path, format="PNG")
            return badge
        except Exception:
            pass

    return "🐱"


CAT_TAB_ICON = _load_tab_icon()

st.set_page_config(
    page_title="Competency Technical Assessment (CTA) Portal",
    page_icon=CAT_TAB_ICON,
    layout="centered",
)
st.markdown(
    '<link rel="icon" type="image/png" href="/app/static/favicon.png">'
    '<link rel="shortcut icon" type="image/png" href="/app/static/favicon.png">'
    '<link rel="apple-touch-icon" href="/app/static/favicon.png">',
    unsafe_allow_html=True,
)
inject_global_styles()


# ---------------------------------------------------------------------------
# Database initialisation (runs once per Streamlit process lifetime)
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def initialize_database(schema_version):
    db.init_db()
    return True


try:
    with st.spinner("Loading Competency Technical Assessment (CTA) Portal..."):
        initialize_database(db.RUNTIME_SCHEMA_VERSION)
except db.DatabaseError as exc:
    st.error(str(exc))
    st.stop()


# ---------------------------------------------------------------------------
# Assessment constants
# ---------------------------------------------------------------------------
MCQ_TIME_LIMIT_SECONDS = 40 * 60
ESSAY_TIME_LIMIT_SECONDS = 6 * 60
ASSESSMENT_RESUME_BUFFER_SECONDS = 10
MCQ_QUESTIONS_PER_PAGE = 5

ASSESSMENT_DRAFT_KEYS = (
    "assessment_discipline",
    "attempt_token",
    "candidate_details",
    "assessment_mcq_ids",
    "assessment_essay_ids",
    "assessment_reviewer_ids",
    "assessment_mcq_options",
    "assessment_mcq_deadline",
    "assessment_mcq_page",
    "assessment_essay_started_at",
    "assessment_essay_index",
    "assessment_counts",
    "assessment_phase",
    "assessment_responses",
    "assessment_mcq_pending_unanswered",
    "assessment_essay_pending_unanswered",
    "assessment_suspended_timer",
)


# ---------------------------------------------------------------------------
# Assessment draft helpers
# ---------------------------------------------------------------------------
def save_current_assessment_draft(candidate_id: int) -> None:
    """Persist the current assessment state to the database draft."""
    payload = {
        key: st.session_state[key]
        for key in ASSESSMENT_DRAFT_KEYS
        if key in st.session_state
    }
    if payload.get("attempt_token"):
        db.save_assessment_draft(candidate_id, payload)
        st.session_state.assessment_draft_dirty = False


def save_assessment_answer(candidate_id: int, question_id: int) -> None:
    answer = st.session_state.get(f"answer_{question_id}", "")
    st.session_state.setdefault("assessment_responses", {})[question_id] = answer
    st.session_state.assessment_draft_dirty = True
    save_current_assessment_draft(candidate_id)


@st.fragment(run_every="30s")
def assessment_draft_heartbeat(candidate_id: int) -> None:
    """Persist the active assessment draft periodically."""
    if st.session_state.get("assessment_draft_dirty"):
        save_current_assessment_draft(candidate_id)


def restore_assessment_draft(draft: dict) -> None:
    """Restore session state from a saved draft and rehydrate answer widgets."""
    for key in ASSESSMENT_DRAFT_KEYS:
        if key in draft:
            st.session_state[key] = draft[key]
    for key in ("assessment_mcq_options", "assessment_responses", "assessment_essay_started_at"):
        if isinstance(st.session_state.get(key), dict):
            st.session_state[key] = {
                int(qid): val for qid, val in st.session_state[key].items()
            }
    for question_id, answer in st.session_state.get("assessment_responses", {}).items():
        st.session_state[f"answer_{question_id}"] = answer


def resume_suspended_assessment_timer() -> bool:
    """Restart an authorized suspended timer with its saved remaining duration."""
    suspended_timer = st.session_state.pop("assessment_suspended_timer", None)
    if not suspended_timer:
        return False
    remaining_seconds = max(0, float(suspended_timer.get("remaining_seconds", 0)))
    remaining_seconds += ASSESSMENT_RESUME_BUFFER_SECONDS
    if suspended_timer.get("phase") == "mcq":
        st.session_state.assessment_mcq_deadline = time.time() + remaining_seconds
    elif suspended_timer.get("phase") == "essay":
        question_id = int(suspended_timer["question_id"])
        essay_started_at = st.session_state.setdefault("assessment_essay_started_at", {})
        essay_started_at[question_id] = time.time() - (ESSAY_TIME_LIMIT_SECONDS - remaining_seconds)
    else:
        return False
    return True


def suspend_assessment_timer() -> bool:
    """Freeze the active MCQ or Essay timer before the candidate signs out."""
    phase = st.session_state.get("assessment_phase")
    if phase == "mcq":
        deadline = st.session_state.get("assessment_mcq_deadline")
        if deadline is None:
            return False
        st.session_state.assessment_suspended_timer = {
            "phase": "mcq",
            "remaining_seconds": max(0, float(deadline) - time.time()),
        }
        return True
    if phase == "essay":
        essay_index = st.session_state.get("assessment_essay_index", 0)
        essay_ids = st.session_state.get("assessment_essay_ids", [])
        if essay_index >= len(essay_ids):
            return False
        question_id = essay_ids[essay_index]
        started_at = st.session_state.get("assessment_essay_started_at", {}).get(question_id)
        if started_at is None:
            return False
        st.session_state.assessment_suspended_timer = {
            "phase": "essay",
            "question_id": question_id,
            "remaining_seconds": max(0, started_at + ESSAY_TIME_LIMIT_SECONDS - time.time()),
        }
        return True
    return False


def hide_login_sidebar() -> None:
    """Hide Streamlit's multipage navigation before authentication."""
    st.markdown(
        """<style>
        [data-testid="stSidebar"] { display: none; }
        [data-testid="stSidebarCollapsedControl"] { display: none; }
        </style>""",
        unsafe_allow_html=True,
    )


def hide_app_sidebar_link() -> None:
    """Remove the root app entry from authenticated multipage navigation."""
    st.markdown(
        """<style>
        [data-testid="stSidebarNav"] a[href$="/"] { display: none; }
        [data-testid="stSidebarNav"] a[href$="/app"] { display: none; }
        </style>""",
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# MCQ helpers
# ---------------------------------------------------------------------------
def question_options(question: dict) -> list:
    """Return MCQ options regardless of whether the DB driver decoded JSON."""
    raw_options = question.get("options")
    if isinstance(raw_options, str):
        raw_options = json.loads(raw_options)
    if not isinstance(raw_options, list) or len(raw_options) < 2:
        raise ValueError(
            f"Question {question.get('id', '')} has invalid Multiple Choice options."
        )
    return [str(opt) for opt in raw_options]


DIFFICULTY_RATIOS = {"easy": 0.30, "moderate": 0.50, "difficult": 0.20}
# The question bank uses Easy, Moderate, and Difficult labels.  Moderate is
# the middle difficulty requested as "difficult" and Difficult is "hard".
MCQ_DIFFICULTY_RATIOS = {"easy": 0.60, "moderate": 0.20, "difficult": 0.20}
DIFFICULTY_TIE_ORDER = {"moderate": 0, "easy": 1, "difficult": 2}


def difficulty_targets(question_count: int, ratios=None) -> dict:
    ratios = DIFFICULTY_RATIOS if ratios is None else ratios
    exact_targets = {d: question_count * r for d, r in ratios.items()}
    targets = {d: int(c) for d, c in exact_targets.items()}
    remaining = question_count - sum(targets.values())
    ranked = sorted(
        ratios,
        key=lambda d: (-(exact_targets[d] - targets[d]), DIFFICULTY_TIE_ORDER[d]),
    )
    for d in ranked[:remaining]:
        targets[d] += 1
    return targets


def select_by_difficulty(pool, question_count, kind, rng):
    from question_types import QUESTION_TYPE_LABELS

    ratios = MCQ_DIFFICULTY_RATIOS if kind == "mcq" else DIFFICULTY_RATIOS
    targets = difficulty_targets(question_count, ratios)
    difficulty_pools = {
        d: [q for q in pool if q.get("difficulty", "moderate") == d]
        for d in DIFFICULTY_RATIOS
    }
    shortages = [
        f"{targets[d]} {d} (only {len(difficulty_pools[d])} available)"
        for d in DIFFICULTY_RATIOS
        if len(difficulty_pools[d]) < targets[d]
    ]
    if shortages:
        fallback_ratios = {"easy": 0.50, "moderate": 0.40, "difficult": 0.10}
        targets = difficulty_targets(question_count, fallback_ratios)
        shortages = [
            f"{targets[d]} {d} (only {len(difficulty_pools[d])} available)"
            for d in fallback_ratios
            if len(difficulty_pools[d]) < targets[d]
        ]
        if shortages:
            mix = ", ".join(f"{ratio:.0%} {difficulty}" for difficulty, ratio in fallback_ratios.items())
            raise ValueError(
                f"This discipline needs {', '.join(shortages)} "
                f"{QUESTION_TYPE_LABELS[kind]} questions to follow the fallback "
                f"{mix} mix."
            )
    selected = [
        q
        for d in DIFFICULTY_RATIOS
        for q in rng.sample(difficulty_pools[d], targets[d])
    ]
    rng.shuffle(selected)
    return selected


def select_assessment_questions(bank, settings, rng, candidate_role='Inspector'):
    """Select questions with the required difficulty mix and MCQ subject-topic alignment."""
    role = 'Inspector' if not candidate_role or candidate_role in ('All', '') else candidate_role
    pools = {kind: [q for q in bank if q["q_type"] == kind and (q.get('candidate_role') or 'Inspector') == role] for kind in QUESTION_TYPES}
    selected = {"mcq": select_by_difficulty(pools["mcq"], settings["mcq"], "mcq", rng)}
    selected_subject_topics = {
        (q.get("subject", "General"), q.get("topic_group", "General"))
        for q in selected["mcq"]
    }
    for kind in REVIEWER_SCORED_TYPES:
        aligned_pool = [
            q for q in pools[kind]
            if (q.get("subject", "General"), q.get("topic_group", "General"))
            in selected_subject_topics
        ]
        selected[kind] = select_by_difficulty(aligned_pool, settings[kind], kind, rng)
    return selected


# ---------------------------------------------------------------------------
# Bootstrap / login gate
# ---------------------------------------------------------------------------
render_logo()
st.title("Competency Technical Assessment (CTA) Portal")
st.caption("Technical assessments · Multiple disciplines · Evidence-based grading")

if not cached_has_users():
    hide_login_sidebar()
    st.subheader("Initial administrator setup")
    st.info(
        "Create the first administrator on a trusted local connection "
        "before exposing this app to the network."
    )

    # Inline bootstrap form (cannot use pages/_shared.account_form here because
    # the database is not yet seeded and imports may not be safe).
    password_key = "bootstrap_password"
    confirm_key = "bootstrap_confirm_password"
    generated_key = "bootstrap_generated_password"
    field_reset = st.session_state.get("bootstrap_reset", 0)
    name_key = f"bootstrap_full_name_{field_reset}"
    username_key = f"bootstrap_username_{field_reset}"

    def _suggest_username_bootstrap():
        full_name = st.session_state.get(name_key, "")
        base = re.sub(r"[^a-z0-9]+", ".", full_name.lower()).strip(".")
        if base:
            st.session_state[username_key] = base

    def _generate_bootstrap_password():
        generated = db.generate_password()
        st.session_state[password_key] = generated
        st.session_state[confirm_key] = generated
        st.session_state[generated_key] = generated

    name = st.text_input("Full name *", key=name_key, on_change=_suggest_username_bootstrap)
    username = st.text_input("Username *", key=username_key)

    with st.form("bootstrap_form"):
        account_email = st.text_input("Email *")
        password = st.text_input(
            "Password (at least 6 characters)", type="password", key=password_key
        )
        confirm = st.text_input("Confirm password", type="password", key=confirm_key)
        st.form_submit_button("Generate random password", on_click=_generate_bootstrap_password)
        if st.form_submit_button("Create account", type="primary"):
            try:
                if password != confirm:
                    raise ValueError("Passwords do not match.")
                db.create_user(username, name, password, "Admin", None, True, email=account_email)
                clear_read_caches()
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))

    if generated_key in st.session_state:
        st.caption("Copy this generated password:")
        st.code(st.session_state[generated_key], language=None)
    st.stop()

# ---------------------------------------------------------------------------
# Login form
# ---------------------------------------------------------------------------
if "user" not in st.session_state:
    hide_login_sidebar()
    if st.session_state.pop("password_changed", False):
        st.success("Password changed. Sign in with your new password.")
    if st.session_state.pop("assessment_submitted", False):
        st.success(
            "Your Multiple Choice and Essay answers have been submitted, and your computer-aided test "
            "is now complete. Please proceed to the interviewer or proctor for your Oral test. "
            "You have been logged out."
        )

    if st.session_state.get("pending_conf_user"):
        user = st.session_state.pending_conf_user
        agreement = db.active_confidentiality_agreement()
        if not agreement:
            st.error("No active confidentiality agreement found. Please contact an administrator.")
            if st.button("Cancel"):
                st.session_state.clear()
                st.rerun()
            st.stop()
        
        st.subheader("Confidentiality Agreement")
        st.info("You must accept this confidentiality agreement before accessing the application.")
        st.markdown(f"**Version {agreement['version']}**")
        st.text_area("Agreement", value=agreement["agreement_text"], height=300, disabled=True)
        
        ack = st.checkbox("I acknowledge and accept the confidentiality agreement.")
        col1, col2 = st.columns(2)
        if col1.button("Accept and continue", type="primary", disabled=not ack):
            login_token = secrets.token_urlsafe(32)
            if not db.claim_login(user["id"], login_token):
                st.error("This account is already logged in on another session.")
                st.stop()
            db.record_confidentiality_acceptance(
                user["id"], user["role"], agreement["version"], agreement["text_fingerprint"], login_token
            )
            st.session_state.clear()
            st.session_state.user = user
            st.session_state.login_token = login_token
            st.rerun()
        if col2.button("Decline and sign out"):
            st.session_state.clear()
            st.rerun()
        st.stop()

    login_container = st.empty()
    with login_container.container():
        with st.form("login"):
            username = st.text_input("Username")
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Sign in", type="primary"):
                user = db.authenticate(username, password)
                if user:
                    if cached_maintenance_mode() and user["role"] != "Admin":
                        st.warning(
                            "The portal is temporarily unavailable while maintenance is "
                            "in progress. Please try again later."
                        )
                        st.stop()
                    
                    has_accepted = db.check_confidentiality_acceptance(user["id"])
                    if not has_accepted:
                        st.session_state.pending_conf_user = user
                        st.rerun()
                        
                    login_token = secrets.token_urlsafe(32)
                    if not db.claim_login(user["id"], login_token):
                        st.error("This account is already logged in on another session.")
                        st.stop()
                    login_container.empty()
                    st.session_state.clear()
                    st.session_state.user = user
                    st.session_state.login_token = login_token
                    st.rerun()
                else:
                    st.error("Invalid username or password.")
    st.stop()

# ---------------------------------------------------------------------------
# Session validation
# ---------------------------------------------------------------------------
user = st.session_state.user
login_token = st.session_state.get("login_token")
if not login_token:
    st.session_state.clear()
    st.error("Your login session is invalid. Please sign in again.")
    st.stop()

if not db.login_is_active(user["id"], login_token):
    st.session_state.clear()
    st.warning("Your login session was refreshed or replaced. Please sign in again.")
    st.stop()

if cached_maintenance_mode() and user["role"] != "Admin":
    db.release_login(user["id"], login_token)
    st.session_state.clear()
    st.warning(
        "The portal is temporarily unavailable while maintenance is in progress. "
        "Please try again later."
    )
    st.stop()

hide_app_sidebar_link()
if user["role"] == "Candidate":
    hide_login_sidebar()

# ---------------------------------------------------------------------------
# Admin / Reviewer: redirect to pages via sidebar
# ---------------------------------------------------------------------------
if user["role"] != "Candidate":
    try:
        st.logo("img/Icon/CAT Icon White Background.png", icon_image="img/Icon/CAT-Tab-Icon.png")
    except AttributeError:
        st.sidebar.image("img/Icon/CAT Icon White Background.png", width="stretch")
    st.sidebar.write(f"**{user['name']}**")
    st.sidebar.caption(user["role"])

    if user["role"] == "Reviewer":
        st.markdown(
            """<style>
            [data-testid="stSidebarNav"] a[href$="/Projects"] { display: none !important; }
            [data-testid="stSidebarNav"] a[href$="/Accounts"] { display: none !important; }
            [data-testid="stSidebarNav"] a[href$="/Maintenance"] { display: none !important; }
            </style>""",
            unsafe_allow_html=True,
        )

    # Change password expander
    if user["role"] in ("Admin", "Reviewer"):
        with st.sidebar.expander("Change password"):
            def _generate_new_password():
                generated = db.generate_password()
                st.session_state.change_new_password = generated
                st.session_state.change_confirm_password = generated
                st.session_state.change_generated_password = generated

            with st.form("change_password_form"):
                current_password = st.text_input("Current password", type="password")
                new_password = st.text_input(
                    "New password (at least 6 characters)", type="password",
                    key="change_new_password",
                )
                confirm_password = st.text_input(
                    "Confirm new password", type="password", key="change_confirm_password"
                )
                st.form_submit_button("Generate random password", on_click=_generate_new_password)
                if st.form_submit_button("Change password", type="primary"):
                    try:
                        if new_password != confirm_password:
                            raise ValueError("New passwords do not match.")
                        db.change_password(user["id"], current_password, new_password)
                        db.release_login(user["id"], login_token)
                        st.session_state.clear()
                        st.session_state.password_changed = True
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
            if generated := st.session_state.get("change_generated_password"):
                st.caption("Copy your generated password before saving:")
                st.code(generated, language=None)

    if st.sidebar.button("Sign out"):
        db.release_login(user["id"], login_token)
        st.session_state.clear()
        st.rerun()

    st.info(
        "Use the sidebar to open Candidate Schedules, Question Bank, Review Assessments, "
        "and other admin pages."
    )
    st.stop()

# ---------------------------------------------------------------------------
# Candidate assessment runner
# ---------------------------------------------------------------------------
if user["role"] == "Candidate" and st.session_state.get("assessment_phase"):
    assessment_draft_heartbeat(user["id"])

try:
    st.logo("img/Icon/CAT Icon White Background.png", icon_image="img/Icon/CAT-Tab-Icon.png")
except AttributeError:
    st.sidebar.image("img/Icon/CAT Icon White Background.png", width="stretch")
st.sidebar.write(f"**{user['name']}**")
st.sidebar.caption(user["role"])

assessment_in_progress = bool(st.session_state.get("assessment_phase"))
can_suspend_test = assessment_in_progress and user.get("test_suspension_allowed")

if can_suspend_test:
    st.caption("Need to leave? Your assessment can be safely paused and resumed at your next sign-in.")
    if st.button("Log out and pause test", type="primary", key="pause_logout_button"):
        st.session_state.confirm_assessment_pause_logout = True

    if st.session_state.get("confirm_assessment_pause_logout"):
        if hasattr(st, "dialog"):
            @st.dialog("Pause test and log out?")
            def _confirm_assessment_pause_logout():
                st.write(
                    "Your test will be paused. The active timer will stop now and resume "
                    "when you next log in."
                )
                confirm_column, cancel_column = st.columns(2)
                if confirm_column.button(
                    "Pause test and log out", type="primary", key="confirm_pause_logout_button"
                ):
                    suspend_assessment_timer()
                    save_current_assessment_draft(user["id"])
                    db.release_login(user["id"], login_token)
                    st.session_state.clear()
                    st.rerun()
                if cancel_column.button("Continue test", key="cancel_pause_logout_button"):
                    st.session_state.pop("confirm_assessment_pause_logout", None)
                    st.rerun()
            _confirm_assessment_pause_logout()
        else:
            st.warning(
                "Your test will be paused. The active timer will stop now and resume "
                "when you next log in."
            )
            confirm_column, cancel_column = st.columns(2)
            if confirm_column.button(
                "Pause test and log out", type="primary", key="confirm_pause_logout_button"
            ):
                suspend_assessment_timer()
                save_current_assessment_draft(user["id"])
                db.release_login(user["id"], login_token)
                st.session_state.clear()
                st.rerun()
            if cancel_column.button("Continue test", key="cancel_pause_logout_button"):
                st.session_state.pop("confirm_assessment_pause_logout", None)
                st.rerun()
elif assessment_in_progress:
    st.button("Sign out", disabled=True, key="disabled_assessment_logout_button")
    st.caption("Sign-out is unavailable while this assessment is in progress.")
elif st.button("Sign out", key="candidate_logout_button"):
    db.release_login(user["id"], login_token)
    st.session_state.clear()
    st.rerun()

candidate_subs = db.submissions(user["id"])
if candidate_subs and not user.get("test_date") and not st.session_state.get("assessment_phase"):
    latest_sub = candidate_subs[0]
    st.subheader("Assessment Completed")
    status = latest_sub["status"]
    if status == "Graded":
        final_res = db.result(latest_sub)
        is_pass = final_res.startswith("PASS")
        (st.success if is_pass else st.error)(f"Status: Graded | Result: {final_res}")
    else:
        st.info("Status: Pending Review | Your assessment has been submitted and is awaiting Reviewer evaluation.")

    st.markdown(
        f"<b>Candidate:</b> {user['name']}<br>"
        f"<b>Discipline:</b> {latest_sub['discipline']}<br>"
        f"<b>Exam Date:</b> {format_result_datetime(latest_sub.get('exam_date', ''))}<br>"
        f"<b>Submission Reference:</b> #{latest_sub['id']}",
        unsafe_allow_html=True,
    )

    try:
        cand_analysis = db.assessment_report(user["id"], latest_sub)
        with st.expander("Automated Assessment Performance Analysis", expanded=True):
            assessment_analysis.render_assessment_analysis(cand_analysis, allow_feedback_copy=False, for_candidate=True)
    except (db.DatabaseError, ValueError):
        st.warning("The assessment analysis could not be loaded. Please reload the result.")

    st.stop()

st.subheader("Take an assessment")

discipline = user.get("scheduled_discipline") or user.get("discipline", "")
if not discipline:
    st.info("No discipline is assigned to this candidate.")
    st.stop()
if discipline not in cached_disciplines():
    st.info("No assessments are currently available.")
    st.stop()

bank = cached_questions(discipline)
settings = cached_assessment_settings(user["id"])
candidate_role = str(user.get('candidate_role') or '').strip()
if not candidate_role:
    st.warning("Your candidate role has not been assigned. Contact the assessment administrator.")
    st.stop()
if not is_valid_candidate_role(discipline, candidate_role):
    st.warning("Your assigned candidate role does not match the scheduled discipline. Contact the assessment administrator.")
    st.stop()
question_pools = {
    kind: [
        q for q in bank
        if q["q_type"] == kind
        and (not candidate_role or q.get('candidate_role', 'All') in ('All', candidate_role))
    ]
    for kind in QUESTION_TYPES
}
if any(len(question_pools[kind]) < settings[kind] for kind in QUESTION_TYPES):
    st.error(
        f"This discipline needs {settings['mcq']} MCQ, "
        f"{settings['essay']} Essay, and {settings['oral_practical']} Oral-Practical questions"
        f"{(' for ' + candidate_role + ' role') if candidate_role else ''}."
    )
    st.stop()

# Restore or initialise assessment state for this discipline.
if st.session_state.get("assessment_discipline") != discipline:
    for key in list(st.session_state):
        if isinstance(key, str) and (
            key.startswith("assessment_")
            or key.startswith("answer_")
            or key in ("candidate_details", "candidate_discipline_display", "candidate_job_title")
        ):
            del st.session_state[key]
    draft = db.assessment_draft(user["id"])
    if (
        draft
        and draft.get("assessment_discipline") == discipline
        and draft.get("attempt_token")
    ):
        restore_assessment_draft(draft)
        if st.session_state.get("assessment_suspended_timer"):
            st.session_state.assessment_timer_resume_pending = True
        st.session_state.assessment_draft_restored = True
    else:
        st.session_state.assessment_discipline = discipline
        st.session_state.attempt_token = secrets.token_hex(24)

# ---------------------------------------------------------------------------
# Candidate details / start screen
# ---------------------------------------------------------------------------
if st.session_state.get("assessment_timer_resume_pending"):
    st.subheader("Assessment Paused")
    st.info(
        "Your saved assessment is ready to continue. The timer is still paused and will only "
        "resume after you click the button below. Ten seconds will be added to allow for the "
        "connection to settle."
    )
    if st.button("Click to Resume Assessment", type="primary", key="resume_assessment_button"):
        if resume_suspended_assessment_timer():
            save_current_assessment_draft(user["id"])
            st.session_state.pop("assessment_timer_resume_pending", None)
            st.session_state.assessment_timer_resumed = True
            st.rerun()
        else:
            st.error("The saved timer could not be resumed. Please contact the assessment administrator.")
    st.stop()

details = st.session_state.get("candidate_details")
if not details:
    st.subheader("Candidate Details")
    st.info(
        "**Candidate instructions**\n\n"
        "- Assessment questions and answers are confidential. Do not discuss, copy, photograph, record, or share them with anyone outside the assessment.\n"
        "- Be presentable and maintain a professional appearance and conduct throughout the "
        "assessment, including the Oral-Practical portion.\n"
        "- You have 40 minutes to answer all Multiple Choice Questions. The countdown begins "
        "when you press the Start Multiple Choice Questions button."
    )
    with st.form("candidate_details_form"):
        st.text_input("Discipline", value=discipline, disabled=True, key="candidate_discipline_display")
        st.text_input("Job Title", value=candidate_role, disabled=True)
        if st.form_submit_button("Start Multiple Choice Questions", type="primary"):
            st.session_state.candidate_details = {
                "name": user["name"],
                "email": user.get("email", ""),
                "designation": candidate_role,
                "iqama_no": user.get("iqama_no", ""),
                "employee_no": user.get("employee_no", ""),
                "exam_date": user.get("test_date") or date.today(),
                "project_assignment": user.get("project_assignment", ""),
            }
            rng = secrets.SystemRandom()
            try:
                selected = select_assessment_questions(bank, settings, rng, candidate_role)
                selected_mcqs = selected["mcq"]
                st.session_state.assessment_mcq_ids = [q["id"] for q in selected["mcq"]]
                st.session_state.assessment_essay_ids = [q["id"] for q in selected["essay"]]
                st.session_state.assessment_reviewer_ids = [
                    q["id"] for q in selected["oral_practical"]
                ]
                st.session_state.assessment_mcq_options = {
                    q["id"]: rng.sample(question_options(q), len(question_options(q)))
                    for q in selected_mcqs
                }
                # SERVER-SIDE TIMER: deadline is set here and stored in the draft.
                # On browser refresh the original deadline is restored from the DB,
                # so candidates cannot gain extra time by reloading.
                started_at = time.time()
                st.session_state.assessment_mcq_deadline = started_at + MCQ_TIME_LIMIT_SECONDS
                st.session_state.assessment_essay_started_at = {}
                st.session_state.assessment_essay_index = 0
                st.session_state.assessment_counts = {kind: settings[kind] for kind in QUESTION_TYPES}
                st.session_state.assessment_phase = "mcq"
                save_current_assessment_draft(user["id"])
                st.rerun()
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                st.error(f"Unable to start the Competency Technical Assessment: {exc}")
    st.stop()

# ---------------------------------------------------------------------------
# Assessment runner
# ---------------------------------------------------------------------------
question_map = {q["id"]: q for q in bank}
mcq_questions = [question_map[qid] for qid in st.session_state.assessment_mcq_ids]
essay_questions = [
    question_map[qid]
    for qid in st.session_state.assessment_essay_ids
    if question_map[qid]["q_type"] == "essay"
]
responses = st.session_state.setdefault("assessment_responses", {})

def is_unanswered(question_id):
    answer = st.session_state.get(f"answer_{question_id}", responses.get(question_id, ""))
    if not isinstance(answer, str) or not answer.strip():
        return True
    return answer.strip() in {
        "[Unanswered]",
        "[Unanswered - time expired]",
        "[No response submitted - time expired]",
    }


def submit_candidate_assessment():
    for question in mcq_questions:
        if not isinstance(responses.get(question["id"]), str) or not responses[question["id"]].strip():
            responses[question["id"]] = "[Unanswered]"
    for question in essay_questions:
        if question["id"] not in responses or not str(responses[question["id"]]).strip():
            responses[question["id"]] = "[No response submitted - time expired]"
    try:
        db.submit(
            user["id"],
            discipline,
            responses,
            st.session_state.attempt_token,
            st.session_state.candidate_details,
            (
                st.session_state.assessment_mcq_ids
                + st.session_state.assessment_essay_ids
                + st.session_state.assessment_reviewer_ids
            ),
            point_settings={kind: settings[f"{kind}_points"] for kind in QUESTION_TYPES},
            expected_counts=st.session_state.get("assessment_counts"),
        )
        db.delete_assessment_draft(user["id"])
        clear_read_caches()
        db.release_login(user["id"], st.session_state.login_token)
        st.session_state.clear()
        st.session_state.assessment_submitted = True
        st.rerun()
    except ValueError as exc:
        st.error(str(exc))

if st.session_state.pop("assessment_draft_restored", False):
    st.success("Your saved assessment answers have been restored.")
if st.session_state.pop("assessment_timer_resumed", False):
    st.info("Your assessment timer has resumed from where it was suspended.")

st.info(
    f"Complete {settings['mcq']} Multiple Choice Questions and "
    f"{settings['essay']} Essay questions in the app. "
    f"Oral-Practical questions ({settings['oral_practical']}) are completed and graded by a Reviewer."
)

# ---- MCQ phase ----
if st.session_state.get("assessment_phase", "mcq") == "mcq":
    section = st.expander("Multiple Choice Questions", expanded=True)
    section.__enter__()
    st.subheader("Multiple Choice Questions")

    # Server-side deadline: restored from draft on refresh, so no extra time is granted.
    mcq_deadline = st.session_state.get(
        "assessment_mcq_deadline", time.time() + MCQ_TIME_LIMIT_SECONDS
    )
    st.session_state.assessment_mcq_deadline = mcq_deadline
    countdown_timer("Time remaining for all Multiple Choice Questions", mcq_deadline, "mcq")
    is_mcq_expired = time.time() > mcq_deadline

    if is_mcq_expired:
        st.warning(
            "The 40-minute Multiple Choice time limit has expired. "
            "Selected answers will be saved as you continue."
        )

    pending_unanswered = st.session_state.get("assessment_mcq_pending_unanswered", [])
    if isinstance(pending_unanswered, int):
        pending_unanswered = [
            number
            for number, question in enumerate(mcq_questions, 1)
            if is_unanswered(question["id"])
        ]
        st.session_state.assessment_mcq_pending_unanswered = pending_unanswered
    if pending_unanswered:
        st.warning(
            "These Multiple Choice questions are unanswered: "
            + ", ".join(str(number) for number in pending_unanswered)
            + ". "
            "Return to the questions to complete them, or continue with those answers scored as zero."
        )
        return_col, proceed_col = st.columns(2)
        if return_col.button("Return to unanswered questions", type="primary"):
            st.session_state.pop("assessment_mcq_pending_unanswered", None)
            save_current_assessment_draft(user["id"])
            st.rerun()
        if proceed_col.button("Continue with unanswered questions"):
            for question in mcq_questions:
                answer = st.session_state.get(
                    f"answer_{question['id']}", responses.get(question['id'], "")
                )
                responses[question["id"]] = (
                    answer if isinstance(answer, str) and answer.strip() else "[Unanswered]"
                )
            st.session_state.assessment_mcq_unanswered_count = len(pending_unanswered)
            st.session_state.pop("assessment_mcq_pending_unanswered", None)
            st.session_state.assessment_phase = "essay"
            save_current_assessment_draft(user["id"])
            st.rerun()
    else:
        @st.fragment
        def render_mcq_answers() -> None:
            """Render one MCQ page and save answers without rerunning the assessment page."""
            total_pages = max(1, (len(mcq_questions) + MCQ_QUESTIONS_PER_PAGE - 1) // MCQ_QUESTIONS_PER_PAGE)
            page_index = min(
                max(st.session_state.get("assessment_mcq_page", 0), 0),
                total_pages - 1,
            )
            st.session_state.assessment_mcq_page = page_index
            first_question_index = page_index * MCQ_QUESTIONS_PER_PAGE
            visible_questions = mcq_questions[
                first_question_index:first_question_index + MCQ_QUESTIONS_PER_PAGE
            ]
            st.caption(
                f"Questions {first_question_index + 1}-{first_question_index + len(visible_questions)} "
                f"of {len(mcq_questions)}"
            )
            def go_to_mcq_page(target_page: int) -> None:
                st.session_state.assessment_mcq_page = target_page
                save_current_assessment_draft(user["id"])

            for number, question in enumerate(visible_questions, first_question_index + 1):
                answer_key = f"answer_{question['id']}"
                options = st.session_state.assessment_mcq_options[question["id"]]
                saved_answer = responses.get(question["id"])
                default_index = options.index(saved_answer) if saved_answer in options else None
                if saved_answer in options and st.session_state.get(answer_key) is None:
                    st.session_state[answer_key] = saved_answer
                st.radio(
                    f"{number}. {question['question_text']}",
                    options,
                    index=default_index,
                    key=answer_key,
                    disabled=is_mcq_expired,
                    on_change=save_assessment_answer,
                    args=(user["id"], question["id"]),
                )
            if total_pages > 1:
                previous_column, page_column, next_column = st.columns([1, 2, 1])
                previous_column.button(
                    "Previous questions",
                    key="previous_mcq_page",
                    disabled=page_index == 0,
                    on_click=go_to_mcq_page,
                    args=(page_index - 1,),
                )
                page_column.caption(f"Page {page_index + 1} of {total_pages}")
                next_column.button(
                    "Next questions",
                    key="next_mcq_page",
                    disabled=page_index == total_pages - 1,
                    on_click=go_to_mcq_page,
                    args=(page_index + 1,),
                )
            st.info(
                "Each selected answer is saved automatically. "
                "You have six minutes for each Essay question after continuing."
            )

        render_mcq_answers()
        submit_label = (
            "Time expired: Proceed to Essay Questions"
            if is_mcq_expired
            else "Continue to Essay Questions"
        )
        if st.button(submit_label, type="primary", key="continue_to_essay"):
            for question in mcq_questions:
                answer = st.session_state.get(
                    f"answer_{question['id']}", responses.get(question["id"], "")
                )
                if answer in st.session_state.assessment_mcq_options[question["id"]]:
                    responses[question["id"]] = answer
            unanswered_count = sum(
                is_unanswered(q["id"]) for q in mcq_questions
            )
            if unanswered_count and not is_mcq_expired:
                st.session_state.assessment_mcq_pending_unanswered = [
                    number
                    for number, question in enumerate(mcq_questions, 1)
                    if is_unanswered(question["id"])
                ]
                save_current_assessment_draft(user["id"])
                st.rerun()
            else:
                for question in mcq_questions:
                    if question["id"] not in responses or not str(responses[question["id"]]).strip():
                        responses[question["id"]] = "[Unanswered - time expired]"
                st.session_state.assessment_mcq_unanswered_count = unanswered_count
                st.session_state.assessment_phase = "essay"
                save_current_assessment_draft(user["id"])
                st.rerun()
    section.__exit__(None, None, None)

# ---- Essay phase ----
else:
    section = st.expander("Essay Questions", expanded=True)
    section.__enter__()
    st.subheader("Essay Questions")
    st.info(
        "Each Essay question has six minutes. "
        "Oral-Practical questions are completed and graded by a Reviewer."
    )

    if unanswered_count := st.session_state.pop("assessment_mcq_unanswered_count", 0):
        st.warning(
            f"{unanswered_count} Multiple Choice question(s) were left unanswered "
            "and will receive no score."
        )

    essay_index = st.session_state.setdefault("assessment_essay_index", 0)

    if essay_index >= len(essay_questions):
        submit_candidate_assessment()
    else:
        question = essay_questions[essay_index]
        essay_started_at = st.session_state.setdefault("assessment_essay_started_at", {})

        # SERVER-SIDE TIMER: essay start times are stored in the draft.
        # Refreshing the browser reuses the original start time.
        if question["id"] not in essay_started_at:
            essay_started_at[question["id"]] = time.time()
            save_current_assessment_draft(user["id"])

        started_at = essay_started_at[question["id"]]
        deadline = started_at + ESSAY_TIME_LIMIT_SECONDS
        expired = time.time() >= deadline

        st.caption(f"Essay Question {essay_index + 1} of {len(essay_questions)}")
        countdown_timer(
            f"Time remaining for Essay question {essay_index + 1} of {len(essay_questions)}",
            deadline,
            f"essay-{question['id']}",
        )
        if expired:
            st.warning("Essay time expired. Click below to proceed to the next question.")

        answer_key = f"answer_{question['id']}"
        component_key = f"essay_input_{question['id']}"
        initial_key = f"essay_initial_{question['id']}"
        if initial_key not in st.session_state:
            st.session_state[initial_key] = responses.get(question["id"], "")

        @st.fragment
        def render_essay_editor() -> None:
            saved_val = responses.get(question["id"], "")
            draft_val = essay_input(
                label=f"{essay_index + 1}. Essay: {question['question_text']}",
                value=st.session_state[initial_key],
                default=st.session_state[initial_key],
                recovery_key=f"{user['id']}:{st.session_state.attempt_token}:{question['id']}",
                key=component_key,
                disabled=expired,
            )
            if isinstance(draft_val, str):
                st.session_state[answer_key] = draft_val
                if draft_val != saved_val:
                    save_assessment_answer(user["id"], question["id"])

        render_essay_editor()
        current_val = responses.get(question["id"], "")
        component_val = st.session_state.get(component_key)
        widget_answer = st.session_state.get(answer_key)
        answer = (
            component_val if isinstance(component_val, str)
            else widget_answer if isinstance(widget_answer, str)
            else current_val if isinstance(current_val, str)
            else ""
        )
        if answer != current_val:
            st.session_state[answer_key] = answer
            save_assessment_answer(user["id"], question["id"])
        st.caption("Your response is saved automatically while you type.")
        is_last_essay = essay_index + 1 >= len(essay_questions)
        if expired:
            btn_label = "Time expired: Submit test" if is_last_essay else "Time expired: Go to next question"
        elif is_last_essay:
            btn_label = "Save answer and finish test"
        else:
            btn_label = "Save answer and go to next question"
        confirm_key = f"confirm_next_{question['id']}"
        if st.session_state.get(confirm_key) and not expired:
            if answer.strip():
                st.warning(
                    "Your answer will be locked in as final, and your Multiple Choice and Essay answers "
                    "will be submitted. You will not be able to go back to this question. Do you want to "
                    "finish the computer-aided test?"
                    if is_last_essay
                    else "Your answer will be locked in as final, and you will not be able to go back "
                    "to this question. Do you want to continue to the next question?"
                )
                col1, col2 = st.columns(2)
                if col1.button("Stay on this question", key=f"stay_essay_{question['id']}"):
                    st.session_state.pop(confirm_key, None)
                    st.rerun()
                if col2.button(
                    "Lock in answer and submit" if is_last_essay else "Lock in answer and continue",
                    type="primary",
                    key=f"commit_essay_{question['id']}",
                ):
                    responses[question["id"]] = answer.strip()
                    st.session_state.pop(confirm_key, None)
                    if is_last_essay:
                        submit_candidate_assessment()
                    else:
                        st.session_state.assessment_essay_index = essay_index + 1
                        save_current_assessment_draft(user["id"])
                        st.rerun()
            else:
                st.warning(
                    "You have not written an answer yet. If you continue, this question will stay "
                    "blank, your Multiple Choice and Essay answers will be submitted, and you will not "
                    "be able to go back. Do you want to finish the computer-aided test?"
                    if is_last_essay
                    else "You have not written an answer yet. If you continue, this question will stay "
                    "blank and you will not be able to go back to it. Do you want to continue?"
                )
                col1, col2 = st.columns(2)
                if col1.button(
                    "Stay and write answer",
                    type="primary",
                    key=f"stay_empty_essay_{question['id']}",
                ):
                    st.session_state.pop(confirm_key, None)
                    st.rerun()
                if col2.button(
                    "Submit without an answer" if is_last_essay else "Continue without an answer",
                    key=f"commit_empty_essay_{question['id']}",
                ):
                    responses[question["id"]] = ""
                    st.session_state.pop(confirm_key, None)
                    if is_last_essay:
                        submit_candidate_assessment()
                    else:
                        st.session_state.assessment_essay_index = essay_index + 1
                        save_current_assessment_draft(user["id"])
                        st.rerun()
        else:
            if st.button(btn_label, type="primary"):
                if not expired:
                    st.session_state[confirm_key] = True
                    st.rerun()
                else:
                    responses[question["id"]] = (
                        answer.strip()
                        if answer.strip()
                        else "[No response submitted - time expired]"
                    )
                    if is_last_essay:
                        submit_candidate_assessment()
                    else:
                        st.session_state.assessment_essay_index = essay_index + 1
                        save_current_assessment_draft(user["id"])
                        st.rerun()

    section.__exit__(None, None, None)
