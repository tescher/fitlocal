"""
FitLocal pytest test suite.
Uses an in-memory SQLite database — never touches the production DB.
AI calls are mocked throughout.
"""
import io
import json
import re
import os
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch, MagicMock
from werkzeug.datastructures import MultiDict

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
# Must be set before importing app: its startup code creates tables and runs
# migrations against DATABASE_URL, which otherwise defaults to instance/fitlocal.db.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import app as flask_app
from models import (
    db, Account, UserProfile, WorkoutPlan, PlannedWorkout, PlannedExercise,
    WorkoutSession, LoggedSet, AIReview, FitnessTest, ExerciseLibrary,
    TrainerChatMessage, AIUsage,
)
from extensions import bcrypt


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def application():
    flask_app.app.config["TESTING"] = True
    flask_app.app.config["WTF_CSRF_ENABLED"] = False
    # Run background AI jobs (plan generation) inline, so a POST finishes the job
    # before it returns. TestBackgroundPlanGeneration turns this off to test the thread.
    flask_app.app.config["AI_JOBS_INLINE"] = True

    # Flask-SQLAlchemy bakes the engine URI at init_app() time, so we must
    # directly swap the cached engine with an in-memory one.
    # StaticPool ensures all pool connections share the same in-memory DB.
    mem_engine = sa.create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    original_engines = db._app_engines.get(flask_app.app)
    db._app_engines[flask_app.app] = {None: mem_engine}

    with flask_app.app.app_context():
        db.create_all()
        yield flask_app.app
        db.session.remove()
        db.drop_all()

    mem_engine.dispose()
    # Restore so the real app still works after tests
    if original_engines is not None:
        db._app_engines[flask_app.app] = original_engines
    else:
        db._app_engines.pop(flask_app.app, None)


@pytest.fixture
def account(application):
    """Create a claimed account and return its id."""
    with application.app_context():
        acc = Account(
            email="test@example.com",
            password_hash=bcrypt.generate_password_hash("password123").decode("utf-8"),
            email_claimed=True,
        )
        db.session.add(acc)
        db.session.commit()
        return acc.id


@pytest.fixture
def client(application, account):
    """Test client pre-logged-in as the test account."""
    c = application.test_client()
    # Inject Flask-Login session directly (avoids password round-trip)
    with c.session_transaction() as sess:
        sess["_user_id"] = str(account)
        sess["_fresh"] = True
    return c


@pytest.fixture
def profile(application, account):
    with application.app_context():
        p = UserProfile(
            account_id=account,
            name="Tim", age=35, sex="Male",
            fitness_level="Intermediate", goals="Build muscle"
        )
        db.session.add(p)
        db.session.commit()
        return p.id


@pytest.fixture
def active_plan(application, profile):
    """Create an active plan with Mon/Wed/Fri workouts."""
    plan_data = {
        "plan_name": "Test Plan", "description": "desc",
        "days_per_week": 3, "total_weeks": 12,
        "phases": [],
        "workouts": [
            {"day": "Workout A", "name": "Upper Body", "exercises": [
                {"name": "Bench Press", "type": "main", "sets": 3, "reps": "8-10",
                 "rest_seconds": 90, "notes": "", "form_cues": "Feet flat"},
                {"name": "Pull-Ups", "type": "main", "sets": 3, "reps": "6-10",
                 "rest_seconds": 90, "notes": "", "form_cues": "Full hang"},
            ]},
            {"day": "Workout B", "name": "Lower Body", "exercises": [
                {"name": "Squats", "type": "main", "sets": 4, "reps": "8-12",
                 "rest_seconds": 90, "notes": "", "form_cues": "Below parallel"},
            ]},
            {"day": "Workout C", "name": "Conditioning", "exercises": [
                {"name": "Burpees", "type": "main", "sets": 3, "reps": "10",
                 "rest_seconds": 60, "notes": "", "form_cues": "Full extension"},
            ]},
        ]
    }
    with application.app_context():
        p = UserProfile.query.get(profile)
        plan = WorkoutPlan(
            user_id=p.id, name="Test Plan", description="desc",
            days_per_week=3, plan_json=json.dumps(plan_data),
            status="active", total_weeks=12, current_week=1,
            start_date=date.today(),
        )
        db.session.add(plan)
        db.session.flush()
        for i, wd in enumerate(plan_data["workouts"]):
            pw = PlannedWorkout(
                plan_id=plan.id, day_of_week=wd["day"],
                workout_name=wd["name"], order_index=i,
            )
            db.session.add(pw)
            db.session.flush()
            for ex in wd["exercises"]:
                pe = PlannedExercise(
                    planned_workout_id=pw.id,
                    exercise_name=ex["name"],
                    sets_prescribed=ex["sets"],
                    reps_prescribed=ex["reps"],
                    rest_seconds=ex["rest_seconds"],
                    notes=ex["notes"],
                    exercise_type=ex["type"],
                    form_cues=ex["form_cues"],
                )
                db.session.add(pe)
        db.session.commit()
        return plan.id


def log_session(application, profile_id, planned_workout_id, exercises, delta_days=0):
    """Helper: directly insert a WorkoutSession + LoggedSets.
    Mirrors the FK lookup done in the /workout/log route.
    """
    with application.app_context():
        session_date = date.today() - timedelta(days=delta_days)
        ws = WorkoutSession(
            user_id=profile_id,
            planned_workout_id=planned_workout_id,
            date=session_date,
            overall_feeling=4,
            session_notes="Good session",
        )
        db.session.add(ws)
        db.session.flush()
        for name, sets in exercises:
            lib_entry = ExerciseLibrary.query.filter(
                db.func.lower(ExerciseLibrary.name) == name.lower()
            ).first()
            for s in range(1, sets + 1):
                ls = LoggedSet(
                    session_id=ws.id,
                    exercise_name=name,
                    exercise_library_id=lib_entry.id if lib_entry else None,
                    set_number=s,
                    weight_lbs=135.0,
                    reps_completed=10,
                    rpe=7,
                )
                db.session.add(ls)
        db.session.commit()
        return ws.id


# ---------------------------------------------------------------------------
# Route tests — no profile
# ---------------------------------------------------------------------------

class TestNoProfile:
    def test_home_redirects_to_setup(self, client):
        r = client.get("/")
        assert r.status_code == 302
        assert "/setup" in r.headers["Location"]

    def test_setup_page_loads(self, client):
        r = client.get("/setup")
        assert r.status_code == 200
        assert b"Setup" in r.data or b"setup" in r.data


# ---------------------------------------------------------------------------
# Profile creation
# ---------------------------------------------------------------------------

class TestProfileSetup:
    def test_create_profile_redirects(self, client):
        r = client.post("/setup", data={
            "name": "Tim", "age": "35", "sex": "Male",
            "fitness_level": "Intermediate", "goals": "Build muscle",
        })
        assert r.status_code == 302

    def test_profile_saved_to_db(self, client, application):
        client.post("/setup", data={
            "name": "Tim", "age": "35", "sex": "Male",
            "fitness_level": "Intermediate", "goals": "Build muscle",
        })
        with application.app_context():
            p = UserProfile.query.first()
            assert p is not None
            assert p.name == "Tim"
            assert p.age == 35
            assert p.current_streak == 0
            assert p.longest_streak == 0

    def test_duplicate_setup_updates_profile(self, client, application):
        client.post("/setup", data={
            "name": "Tim", "age": "35", "sex": "Male",
            "fitness_level": "Intermediate", "goals": "Build muscle",
        })
        client.post("/setup", data={
            "name": "Tim Updated", "age": "36", "sex": "Male",
            "fitness_level": "Advanced", "goals": "Compete",
        })
        with application.app_context():
            assert UserProfile.query.count() == 1
            p = UserProfile.query.first()
            assert p.name == "Tim Updated"
            assert p.age == 36


# ---------------------------------------------------------------------------
# Birthdate / computed age
# ---------------------------------------------------------------------------

def _setup_form(**overrides):
    data = {
        "name": "Tim", "age": "35", "birthdate": "", "sex": "Male",
        "fitness_level": "Intermediate", "goals": "Build muscle",
    }
    data.update(overrides)
    return data


def _mock_usage(input_tokens=1000, output_tokens=200, cache_read=0, cache_write=0):
    return MagicMock(input_tokens=input_tokens, output_tokens=output_tokens,
                     cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write)


def _mock_ai_message(text, stop_reason="end_turn", thinking_first=False, model="claude-opus-5-5"):
    """A fake Messages API response: optional empty thinking block, then text."""
    blocks = []
    if thinking_first:
        blocks.append(MagicMock(type="thinking", thinking=""))
    blocks.append(MagicMock(type="text", text=text))
    return MagicMock(content=blocks, stop_reason=stop_reason, model=model, usage=_mock_usage())


def _mock_chat_client(*replies):
    """Mock client whose successive stream calls return each reply as plain text."""
    client = MagicMock()
    stream = client.beta.messages.stream.return_value.__enter__.return_value
    stream.get_final_message.side_effect = [
        _mock_ai_message(r, model="claude-sonnet-5-5") for r in replies
    ]
    return client


def _mock_ai_client(response_json, **message_kwargs):
    """Mock Anthropic client whose beta.messages.stream returns response_json as text."""
    client = MagicMock()
    stream = client.beta.messages.stream.return_value.__enter__.return_value
    stream.get_final_message.return_value = _mock_ai_message(json.dumps(response_json), **message_kwargs)
    return client


def _ai_call_kwargs(mock_client):
    """Keyword arguments of the last Claude request made through the mock client."""
    return mock_client.beta.messages.stream.call_args.kwargs


class TestBirthdate:
    def test_calculate_age_before_and_after_birthday(self):
        from models import calculate_age
        bd = date(1980, 6, 15)
        assert calculate_age(bd, date(2026, 6, 14)) == 45
        assert calculate_age(bd, date(2026, 6, 15)) == 46
        assert calculate_age(bd, date(2026, 12, 31)) == 46

    def test_calculate_age_leap_day_birthdate(self):
        from models import calculate_age
        bd = date(2000, 2, 29)
        assert calculate_age(bd, date(2025, 2, 28)) == 24
        assert calculate_age(bd, date(2025, 3, 1)) == 25
        assert calculate_age(bd, date(2028, 2, 29)) == 28

    def test_current_age_uses_birthdate(self, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.birthdate = date(date.today().year - 40, 1, 1)
            db.session.commit()
            assert p.current_age == 40

    def test_current_age_falls_back_to_manual_age(self, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert p.birthdate is None
            assert p.current_age == 35

    def test_setup_with_birthdate_saves_it_and_computes_age(self, client, application):
        bd = date(date.today().year - 40, 1, 1)
        r = client.post("/setup", data=_setup_form(age="", birthdate=bd.isoformat()))
        assert r.status_code == 302
        with application.app_context():
            p = UserProfile.query.first()
            assert p.birthdate == bd
            assert p.age == 40
            assert p.current_age == 40

    def test_birthdate_overrides_submitted_age(self, client, application):
        bd = date(date.today().year - 40, 1, 1)
        client.post("/setup", data=_setup_form(age="99", birthdate=bd.isoformat()))
        with application.app_context():
            assert UserProfile.query.first().age == 40

    def test_clearing_birthdate_reverts_to_manual_age(self, client, application):
        bd = date(date.today().year - 40, 1, 1)
        client.post("/setup", data=_setup_form(birthdate=bd.isoformat()))
        client.post("/setup", data=_setup_form(age="37", birthdate=""))
        with application.app_context():
            p = UserProfile.query.first()
            assert p.birthdate is None
            assert p.age == 37
            assert p.current_age == 37

    def test_neither_age_nor_birthdate_rejected(self, client, application):
        r = client.post("/setup", data=_setup_form(age="", birthdate=""))
        assert r.status_code == 200
        assert b"age or birthdate" in r.data
        with application.app_context():
            assert UserProfile.query.count() == 0

    def test_future_birthdate_rejected(self, client, application):
        future = date.today() + timedelta(days=30)
        r = client.post("/setup", data=_setup_form(birthdate=future.isoformat()))
        assert r.status_code == 200
        with application.app_context():
            assert UserProfile.query.count() == 0

    def test_invalid_birthdate_rejected_without_changing_profile(self, client, application, profile):
        r = client.post("/setup", data=_setup_form(age="50", birthdate="not-a-date"))
        assert r.status_code == 200
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert p.age == 35
            assert p.birthdate is None

    def test_setup_form_shows_saved_birthdate(self, client, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.birthdate = date(1985, 3, 7)
            db.session.commit()
        r = client.get("/setup")
        assert b'name="birthdate"' in r.data
        assert b'value="1985-03-07"' in r.data

    def test_generate_plan_page_shows_computed_age(self, client, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.birthdate = date(date.today().year - 40, 1, 1)
            db.session.commit()
        r = client.get("/generate-plan")
        assert b"<strong>Age:</strong> 40" in r.data

    def test_plan_prompt_uses_computed_age(self, application, profile):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.birthdate = date(date.today().year - 40, 1, 1)
            mock_client = _mock_ai_client({"plan_name": "X", "workouts": []})
            with patch("ai.get_client", return_value=mock_client):
                ai.generate_workout_plan(p)
        prompt = _ai_call_kwargs(mock_client)["messages"][0]["content"]
        assert "Age: 40," in prompt

    def test_review_prompt_uses_computed_age(self, application, profile):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.birthdate = date(date.today().year - 40, 1, 1)
            mock_client = _mock_ai_client({"whats_working": "", "watch_out_for": "",
                                           "suggestions": [], "overall_assessment": ""})
            with patch("ai.get_client", return_value=mock_client):
                ai.generate_progress_review(p, [], plan_name="Plan")
        prompt = _ai_call_kwargs(mock_client)["messages"][0]["content"]
        assert "Age: 40," in prompt


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

class TestDashboard:
    def test_home_loads_with_profile(self, client, profile):
        r = client.get("/")
        assert r.status_code == 200

    def test_home_with_active_plan(self, client, active_plan, profile):
        r = client.get("/")
        assert r.status_code == 200
        # Dashboard shows the "Next Up" card when a plan is active (not the "Get Started" card)
        assert b"Next Up" in r.data
        assert b"Get Started" not in r.data


class TestPlanGeneration:
    def test_generate_plan_page_loads(self, client, profile):
        r = client.get("/generate-plan")
        assert r.status_code == 200

    def test_confirm_plan_activates_it(self, client, application, profile):
        plan_json = json.dumps({
            "plan_name": "AI Plan", "description": "desc",
            "days_per_week": 3, "total_weeks": 12,
            "phases": [],
            "workouts": [
                {"day": "Workout A", "name": "Upper Body", "exercises": [
                    {"name": "Push-Ups", "type": "main", "sets": 3, "reps": "15",
                     "rest_seconds": 60, "notes": "", "form_cues": "Body straight"}
                ]}
            ]
        })
        with application.app_context():
            p = UserProfile.query.get(profile)
            pending = WorkoutPlan(
                user_id=p.id, name="AI Plan", description="desc",
                days_per_week=3, plan_json=plan_json,
                status="pending", total_weeks=12,
            )
            db.session.add(pending)
            db.session.commit()

        r = client.post("/generate-plan/confirm")
        assert r.status_code == 302

        with application.app_context():
            plan = WorkoutPlan.query.filter_by(status="active").first()
            assert plan is not None
            assert plan.name == "AI Plan"
            assert plan.start_date == date.today()

    def test_confirm_creates_planned_workouts(self, client, application, profile):
        plan_json = json.dumps({
            "plan_name": "Plan", "description": "", "days_per_week": 3,
            "total_weeks": 12, "phases": [],
            "workouts": [
                {"day": "Workout A", "name": "Day A", "exercises": [
                    {"name": "Squat", "type": "main", "sets": 3, "reps": "10",
                     "rest_seconds": 90, "notes": "", "form_cues": ""}
                ]},
                {"day": "Wednesday", "name": "Day B", "exercises": [
                    {"name": "Press", "type": "main", "sets": 3, "reps": "10",
                     "rest_seconds": 90, "notes": "", "form_cues": ""}
                ]},
            ]
        })
        with application.app_context():
            p = UserProfile.query.get(profile)
            pending = WorkoutPlan(
                user_id=p.id, name="Plan", description="",
                days_per_week=3, plan_json=plan_json,
                status="pending", total_weeks=12,
            )
            db.session.add(pending)
            db.session.commit()

        client.post("/generate-plan/confirm")

        with application.app_context():
            assert PlannedWorkout.query.count() == 2
            assert PlannedExercise.query.count() == 2


# ---------------------------------------------------------------------------
# Exercise library FK
# ---------------------------------------------------------------------------

class TestExerciseLibraryFK:
    def test_fk_populated_when_name_matches(self, client, application, profile):
        """Exercise library FK is set when exercise name matches library entry."""
        with application.app_context():
            lib = ExerciseLibrary(name="Bench Press", muscle_group="Chest", equipment="Barbell")
            db.session.add(lib)
            db.session.commit()
            lib_id = lib.id

        plan_json = json.dumps({
            "plan_name": "Plan", "description": "", "days_per_week": 3,
            "total_weeks": 12, "phases": [],
            "workouts": [{"day": "Workout A", "name": "Upper", "exercises": [
                {"name": "Bench Press", "type": "main", "sets": 3, "reps": "8",
                 "rest_seconds": 90, "notes": "", "form_cues": ""}
            ]}]
        })
        with application.app_context():
            p = UserProfile.query.get(profile)
            pending = WorkoutPlan(
                user_id=p.id, name="Plan", description="", days_per_week=3,
                plan_json=plan_json, status="pending", total_weeks=12,
            )
            db.session.add(pending)
            db.session.commit()

        client.post("/generate-plan/confirm")

        with application.app_context():
            pe = PlannedExercise.query.filter_by(exercise_name="Bench Press").first()
            assert pe is not None
            assert pe.exercise_library_id == lib_id

    def test_fk_null_when_no_library_match(self, client, application, profile):
        """FK stays null for free-text exercise names not in the library."""
        plan_json = json.dumps({
            "plan_name": "Plan", "description": "", "days_per_week": 3,
            "total_weeks": 12, "phases": [],
            "workouts": [{"day": "Workout A", "name": "Upper", "exercises": [
                {"name": "Some Custom Exercise", "type": "main", "sets": 2, "reps": "10",
                 "rest_seconds": 60, "notes": "", "form_cues": ""}
            ]}]
        })
        with application.app_context():
            p = UserProfile.query.get(profile)
            pending = WorkoutPlan(
                user_id=p.id, name="Plan", description="", days_per_week=3,
                plan_json=plan_json, status="pending", total_weeks=12,
            )
            db.session.add(pending)
            db.session.commit()

        client.post("/generate-plan/confirm")

        with application.app_context():
            pe = PlannedExercise.query.filter_by(exercise_name="Some Custom Exercise").first()
            assert pe is not None
            assert pe.exercise_library_id is None

    def test_logged_set_fk_populated(self, application, profile, active_plan):
        """LoggedSet.exercise_library_id is set when name matches library."""
        with application.app_context():
            lib = ExerciseLibrary(name="Bench Press", muscle_group="Chest", equipment="Barbell")
            db.session.add(lib)
            db.session.commit()
            lib_id = lib.id
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id
            p_id = profile

        log_session(application, p_id, pw_id, [("Bench Press", 3)])

        with application.app_context():
            ls = LoggedSet.query.filter_by(exercise_name="Bench Press").first()
            assert ls is not None
            assert ls.exercise_library_id == lib_id


class TestExerciseVideoCsvExport:
    def test_export_returns_csv_of_active_plan_names(self, client, application, profile, active_plan):
        r = client.get("/settings/export-exercises")
        assert r.status_code == 200
        assert "text/csv" in r.content_type
        body = r.data.decode("utf-8")
        for name in ["Bench Press", "Pull-Ups", "Squats", "Burpees"]:
            assert name in body

    def test_export_dedups_exercise_names_across_days(self, client, application, profile):
        plan_data = {
            "plan_name": "Plan", "description": "", "days_per_week": 2, "total_weeks": 12, "phases": [],
            "workouts": [
                {"day": "Mon", "name": "A", "exercises": [
                    {"name": "Squats", "type": "main", "sets": 3, "reps": "8", "rest_seconds": 90, "notes": "", "form_cues": ""},
                ]},
                {"day": "Wed", "name": "B", "exercises": [
                    {"name": "Squats", "type": "main", "sets": 3, "reps": "8", "rest_seconds": 90, "notes": "", "form_cues": ""},
                ]},
            ],
        }
        with application.app_context():
            p = UserProfile.query.get(profile)
            plan = WorkoutPlan(
                user_id=p.id, name="Plan", description="", days_per_week=2,
                plan_json=json.dumps(plan_data), status="active", total_weeks=12,
            )
            db.session.add(plan)
            db.session.flush()
            for i, wd in enumerate(plan_data["workouts"]):
                pw = PlannedWorkout(plan_id=plan.id, day_of_week=wd["day"], workout_name=wd["name"], order_index=i)
                db.session.add(pw)
                db.session.flush()
                for ex in wd["exercises"]:
                    pe = PlannedExercise(
                        planned_workout_id=pw.id, exercise_name=ex["name"],
                        sets_prescribed=ex["sets"], reps_prescribed=ex["reps"],
                        rest_seconds=ex["rest_seconds"], notes=ex["notes"],
                        exercise_type=ex["type"], form_cues=ex["form_cues"],
                    )
                    db.session.add(pe)
            db.session.commit()

        r = client.get("/settings/export-exercises")
        body = r.data.decode("utf-8")
        assert body.count("Squats") == 1

    def test_export_no_active_plan_flashes_error(self, client, profile):
        r = client.get("/settings/export-exercises", follow_redirects=True)
        assert b"No active plan" in r.data


class TestExerciseVideoCsvImport:
    def _upload(self, client, csv_text, filename="exercises.csv"):
        data = {"csv_file": (io.BytesIO(csv_text.encode("utf-8")), filename)}
        return client.post("/settings/import-exercise-videos", data=data, content_type="multipart/form-data")

    def test_import_creates_library_entries_and_sets_video_url(self, client, application, profile):
        csv_text = "Bench Press,https://example.com/bench\nSquats,https://example.com/squats\n"
        r = self._upload(client, csv_text)
        assert r.status_code == 302
        with application.app_context():
            bench = ExerciseLibrary.query.filter_by(name="Bench Press").first()
            squats = ExerciseLibrary.query.filter_by(name="Squats").first()
            assert bench is not None and bench.video_url == "https://example.com/bench"
            assert squats is not None and squats.video_url == "https://example.com/squats"

    def test_import_backfills_planned_exercise_fk_across_plans(self, client, application, profile):
        """Two plans (only one active) each have an unlinked 'Squats' exercise.
        Import must link both, not just the active plan's -- this is the exact
        gap the earlier (reverted) feature's own bug report was about."""
        with application.app_context():
            p = UserProfile.query.get(profile)
            for status, plan_name in [("active", "Active Plan"), ("inactive", "Old Plan")]:
                plan = WorkoutPlan(
                    user_id=p.id, name=plan_name, description="", days_per_week=1,
                    plan_json="{}", status=status, total_weeks=12,
                )
                db.session.add(plan)
                db.session.flush()
                pw = PlannedWorkout(plan_id=plan.id, day_of_week="Mon", workout_name="A", order_index=0)
                db.session.add(pw)
                db.session.flush()
                pe = PlannedExercise(
                    planned_workout_id=pw.id, exercise_name="Squats",
                    sets_prescribed=3, reps_prescribed="8", rest_seconds=90,
                    notes="", exercise_type="main", form_cues="",
                )
                db.session.add(pe)
            db.session.commit()

        self._upload(client, "Squats,https://example.com/squats\n")

        with application.app_context():
            exercises = PlannedExercise.query.filter_by(exercise_name="Squats").all()
            assert len(exercises) == 2
            assert all(pe.exercise_library_id is not None for pe in exercises)

    def test_import_skips_malformed_rows(self, client, application, profile):
        csv_text = "Bench Press,https://example.com/bench\nMissing URL Row\nSquats,https://example.com/squats\n"
        r = self._upload(client, csv_text)
        assert r.status_code == 302
        with application.app_context():
            assert ExerciseLibrary.query.filter_by(name="Bench Press").first() is not None
            assert ExerciseLibrary.query.filter_by(name="Squats").first() is not None
            assert ExerciseLibrary.query.filter_by(name="Missing URL Row").first() is None

    def test_import_no_file_flashes_error(self, client, profile):
        r = client.post(
            "/settings/import-exercise-videos", data={}, content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert b"Please choose a CSV file" in r.data

    def test_import_does_not_call_any_network_request(self, client, profile):
        """Import must be pure local CSV parsing + DB writes -- no outbound
        network calls, guarding against ever reintroducing the kind of
        request-blocking call that made the earlier feature need
        background threading in the first place."""
        with patch("requests.get", side_effect=AssertionError("import must not make network requests")):
            r = self._upload(client, "Bench Press,https://example.com/bench\n")
        assert r.status_code == 302


class TestWorkoutTodayVideoLink:
    def test_shows_watch_video_link_when_library_has_video_url(self, client, application, profile, active_plan):
        with application.app_context():
            lib = ExerciseLibrary(name="Bench Press", video_url="https://example.com/bench")
            db.session.add(lib)
            db.session.commit()
            pe = PlannedExercise.query.filter_by(exercise_name="Bench Press").first()
            pe.exercise_library_id = lib.id
            db.session.commit()

        r = client.get("/workout/today")
        assert b"Watch form video" in r.data
        assert b"https://example.com/bench" in r.data

    def test_no_video_link_when_not_linked(self, client, application, profile, active_plan):
        r = client.get("/workout/today")
        assert b"Watch form video" not in r.data


# ---------------------------------------------------------------------------
# Workout logging
# ---------------------------------------------------------------------------

class TestWorkoutLogging:
    def _build_form(self, application, active_plan):
        items = [("overall_feeling", "4"), ("session_notes", "Good")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            items.append(("planned_workout_id", str(pw.id)))
            for ex in PlannedExercise.query.filter_by(planned_workout_id=pw.id).all():
                for s in range(1, ex.sets_prescribed + 1):
                    items += [
                        ("exercise_name", ex.exercise_name),
                        ("set_number", str(s)),
                        ("weight", "135"),
                        ("reps", "10"),
                        ("rpe", "7"),
                        ("set_notes", ""),
                    ]
        return items

    def test_log_returns_done_page(self, client, application, profile, active_plan):
        form = self._build_form(application, active_plan)
        r = client.post("/workout/log", data=MultiDict(form))
        assert r.status_code == 200
        assert b"Great Work" in r.data

    def test_logged_sets_saved(self, client, application, profile, active_plan):
        form = self._build_form(application, active_plan)
        client.post("/workout/log", data=MultiDict(form))
        with application.app_context():
            assert WorkoutSession.query.count() == 1
            assert LoggedSet.query.count() == 6  # 3 sets × 2 exercises

    def test_streak_increments(self, client, application, profile, active_plan):
        form = self._build_form(application, active_plan)
        client.post("/workout/log", data=MultiDict(form))
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert p.current_streak == 1
            assert p.last_workout_date == date.today()

    def test_duplicate_log_same_day_no_double_streak(self, client, application, profile, active_plan):
        form = self._build_form(application, active_plan)
        client.post("/workout/log", data=MultiDict(form))
        client.post("/workout/log", data=MultiDict(form))
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert p.current_streak == 1  # Not 2

    # ------------------------------------------------------------------
    # Add / Remove Set (variable set count submitted by the JS feature)
    # ------------------------------------------------------------------

    def test_extra_set_saved_when_user_adds_set(self, client, application, profile, active_plan):
        """Submitting more sets than prescribed (JS 'Add Set') saves all of them."""
        items = [("overall_feeling", "4"), ("session_notes", "")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            items.append(("planned_workout_id", str(pw.id)))
            # Bench Press is prescribed for 3 sets — submit 4 (user added one)
            for s in range(1, 5):
                items += [
                    ("exercise_name", "Bench Press"),
                    ("set_number", str(s)),
                    ("weight", "135"),
                    ("reps", "10"),
                    ("rpe", "7"),
                    ("set_notes", ""),
                ]
            # Pull-Ups at prescribed 3 sets
            for s in range(1, 4):
                items += [
                    ("exercise_name", "Pull-Ups"),
                    ("set_number", str(s)),
                    ("weight", "0"),
                    ("reps", "8"),
                    ("rpe", ""),
                    ("set_notes", ""),
                ]

        r = client.post("/workout/log", data=MultiDict(items))
        assert r.status_code == 200

        with application.app_context():
            bench_sets = LoggedSet.query.filter_by(exercise_name="Bench Press").count()
            assert bench_sets == 4  # extra set was saved

    def test_fewer_sets_saved_when_user_removes_set(self, client, application, profile, active_plan):
        """Submitting fewer sets than prescribed (JS 'Remove Set') saves only submitted sets."""
        items = [("overall_feeling", "3"), ("session_notes", "")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            items.append(("planned_workout_id", str(pw.id)))
            # Bench Press prescribed 3 sets — user removed one, only 2 submitted
            for s in range(1, 3):
                items += [
                    ("exercise_name", "Bench Press"),
                    ("set_number", str(s)),
                    ("weight", "135"),
                    ("reps", "10"),
                    ("rpe", "8"),
                    ("set_notes", ""),
                ]
            # Pull-Ups at prescribed 3 sets — also reduced to 1
            items += [
                ("exercise_name", "Pull-Ups"),
                ("set_number", "1"),
                ("weight", "0"),
                ("reps", "6"),
                ("rpe", ""),
                ("set_notes", ""),
            ]

        r = client.post("/workout/log", data=MultiDict(items))
        assert r.status_code == 200

        with application.app_context():
            bench_sets = LoggedSet.query.filter_by(exercise_name="Bench Press").count()
            pullup_sets = LoggedSet.query.filter_by(exercise_name="Pull-Ups").count()
            assert bench_sets == 2
            assert pullup_sets == 1

    def test_set_number_stored_correctly_for_added_set(self, client, application, profile, active_plan):
        """The set_number on the extra row is stored as submitted (JS sets it sequentially)."""
        items = [("overall_feeling", "4"), ("session_notes", "")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            items.append(("planned_workout_id", str(pw.id)))
            for s in range(1, 5):  # 4 sets, 4th is the added one
                items += [
                    ("exercise_name", "Bench Press"),
                    ("set_number", str(s)),
                    ("weight", str(100 + s * 5)),
                    ("reps", "10"),
                    ("rpe", ""),
                    ("set_notes", ""),
                ]
            # Pull-Ups minimal
            items += [
                ("exercise_name", "Pull-Ups"), ("set_number", "1"),
                ("weight", "0"), ("reps", "8"), ("rpe", ""), ("set_notes", ""),
            ]

        client.post("/workout/log", data=MultiDict(items))

        with application.app_context():
            fourth = LoggedSet.query.filter_by(
                exercise_name="Bench Press", set_number=4
            ).first()
            assert fourth is not None
            assert fourth.weight_lbs == 120.0  # 100 + 4*5


# ---------------------------------------------------------------------------
# Streak logic
# ---------------------------------------------------------------------------

class TestStreakLogic:
    def test_first_workout_sets_streak_to_1(self, application, profile):
        with application.app_context():
            from app import update_streak
            p = UserProfile.query.get(profile)
            update_streak(p)
            db.session.commit()
            assert p.current_streak == 1
            assert p.longest_streak == 1

    def test_consecutive_day_increments(self, application, profile):
        with application.app_context():
            from app import update_streak
            p = UserProfile.query.get(profile)
            p.last_workout_date = date.today() - timedelta(days=1)
            p.current_streak = 1
            p.longest_streak = 1
            update_streak(p)
            db.session.commit()
            assert p.current_streak == 2
            assert p.longest_streak == 2

    def test_gap_within_3_days_keeps_streak(self, application, profile):
        with application.app_context():
            from app import update_streak
            p = UserProfile.query.get(profile)
            p.last_workout_date = date.today() - timedelta(days=3)
            p.current_streak = 5
            p.longest_streak = 5
            update_streak(p)
            db.session.commit()
            assert p.current_streak == 6

    def test_gap_over_3_days_resets_streak(self, application, profile):
        with application.app_context():
            from app import update_streak
            p = UserProfile.query.get(profile)
            p.last_workout_date = date.today() - timedelta(days=4)
            p.current_streak = 10
            p.longest_streak = 10
            update_streak(p)
            db.session.commit()
            assert p.current_streak == 1
            assert p.longest_streak == 10  # Longest preserved

    def test_same_day_no_change(self, application, profile):
        with application.app_context():
            from app import update_streak
            p = UserProfile.query.get(profile)
            p.last_workout_date = date.today()
            p.current_streak = 5
            update_streak(p)
            db.session.commit()
            assert p.current_streak == 5


# ---------------------------------------------------------------------------
# Last performance
# ---------------------------------------------------------------------------

class TestLastPerformance:
    def test_returns_none_when_no_history(self, application, profile):
        with application.app_context():
            from app import get_last_performance
            result = get_last_performance(profile, "Bench Press")
            assert result is None

    def test_returns_best_set(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id

        log_session(application, profile, pw_id, [("Bench Press", 3)])

        with application.app_context():
            from app import get_last_performance
            result = get_last_performance(profile, "Bench Press")
            assert result is not None
            assert result["sets"][1]["weight"] == 135.0
            assert result["sets"][1]["reps"] == 10

    def test_returns_most_recent_session(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id

        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=7)
        # Second session with higher weight
        with application.app_context():
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw_id,
                                date=date.today(), overall_feeling=4)
            db.session.add(ws)
            db.session.flush()
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=1, weight_lbs=155.0, reps_completed=8))
            db.session.commit()

        with application.app_context():
            from app import get_last_performance
            result = get_last_performance(profile, "Bench Press")
            assert result["sets"][1]["weight"] == 155.0


# ---------------------------------------------------------------------------
# Exercise history (for the exercise history popup chart)
# ---------------------------------------------------------------------------

class TestExerciseHistory:
    def test_returns_empty_list_when_no_history(self, application, profile):
        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert result == []

    def test_computes_volume_and_avg_rpe(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw.id,
                                 date=date.today(), overall_feeling=4)
            db.session.add(ws)
            db.session.flush()
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=1, weight_lbs=135.0, reps_completed=10, rpe=7))
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=2, weight_lbs=145.0, reps_completed=8, rpe=9))
            db.session.commit()

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert len(result) == 1
            assert result[0]["volume"] == 135.0 * 10 + 145.0 * 8
            assert result[0]["avg_rpe"] == 8.0

    def test_includes_drop_set_b_values_in_volume(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw.id,
                                 date=date.today(), overall_feeling=4)
            db.session.add(ws)
            db.session.flush()
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=1, weight_lbs=135.0, reps_completed=10,
                                     weight_b=95.0, reps_b=6, rpe=8))
            db.session.commit()

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert result[0]["volume"] == 135.0 * 10 + 95.0 * 6

    def test_avg_rpe_is_none_when_no_rpe_recorded(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw.id,
                                 date=date.today(), overall_feeling=4)
            db.session.add(ws)
            db.session.flush()
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=1, weight_lbs=135.0, reps_completed=10))
            db.session.commit()

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert result[0]["avg_rpe"] is None

    def test_orders_sessions_oldest_first(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id

        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=7)
        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=0)

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert len(result) == 2
            assert result[0]["date"] < result[1]["date"]

    def test_null_weight_uses_multiplier_of_one_for_bodyweight_exercises(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw.id,
                                 date=date.today(), overall_feeling=4)
            db.session.add(ws)
            db.session.flush()
            # Bodyweight set: no weight logged at all (weight_lbs is None)
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Pull-Ups",
                                     set_number=1, weight_lbs=None, reps_completed=12, rpe=7))
            # Weighted set with a bodyweight drop set (weight_b is None)
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Pull-Ups",
                                     set_number=2, weight_lbs=25.0, reps_completed=6,
                                     weight_b=None, reps_b=5, rpe=8))
            db.session.commit()

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Pull-Ups")
            assert len(result) == 1
            # (1 * 12) + (25.0 * 6) + (1 * 5) -- null weight treated as bodyweight (multiplier 1)
            assert result[0]["volume"] == 12 + 150.0 + 5

    def test_ignores_other_exercises_and_incomplete_sessions(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id

        log_session(application, profile, pw_id, [("Pull-Ups", 2)])

        with application.app_context():
            ws = WorkoutSession(user_id=profile, planned_workout_id=pw_id,
                                 date=date.today(), status="in_progress")
            db.session.add(ws)
            db.session.flush()
            db.session.add(LoggedSet(session_id=ws.id, exercise_name="Bench Press",
                                     set_number=1, weight_lbs=999.0, reps_completed=1))
            db.session.commit()

        with application.app_context():
            from app import get_exercise_history
            result = get_exercise_history(profile, "Bench Press")
            assert result == []


# ---------------------------------------------------------------------------
# Fitness test
# ---------------------------------------------------------------------------

class TestFitnessTest:
    def test_fitness_test_page_loads(self, client, profile):
        r = client.get("/fitness-test")
        assert r.status_code == 200

    def test_no_tests_days_since_is_none(self, client, application, profile):
        """Regression: days_since must be initialized to None before conditional."""
        r = client.get("/fitness-test")
        assert r.status_code == 200
        assert b"Take Fitness Test" in r.data

    def test_fitness_test_saved(self, client, application, profile):
        r = client.post("/fitness-test/new", data={
            "pushups": "30", "pullups": "8", "wall_sit_seconds": "90",
            "toe_touch_inches": "3", "plank_seconds": "120",
            "vertical_jump_inches": "20", "notes": "Baseline",
        })
        assert r.status_code == 302
        with application.app_context():
            ft = FitnessTest.query.first()
            assert ft is not None
            assert ft.pushups == 30
            assert ft.plank_seconds == 120

    def test_retest_blocked_within_30_days(self, client, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            ft = FitnessTest(
                user_id=p.id, test_date=date.today() - timedelta(days=5),
                pushups=20, pullups=5, wall_sit_seconds=60,
                toe_touch_inches=2, plank_seconds=90, vertical_jump_inches=18,
            )
            db.session.add(ft)
            db.session.commit()

        r = client.get("/fitness-test")
        assert r.status_code == 200
        assert b"Next retest available" in r.data

    def test_retest_allowed_after_30_days(self, client, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            ft = FitnessTest(
                user_id=p.id, test_date=date.today() - timedelta(days=31),
                pushups=20, pullups=5, wall_sit_seconds=60,
                toe_touch_inches=2, plank_seconds=90, vertical_jump_inches=18,
            )
            db.session.add(ft)
            db.session.commit()

        r = client.get("/fitness-test")
        assert r.status_code == 200
        assert b"Take Fitness Test" in r.data


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

class TestHistory:
    def test_history_loads_empty(self, client, profile):
        r = client.get("/history")
        assert r.status_code == 200

    def test_history_shows_sessions(self, client, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id
        log_session(application, profile, pw_id, [("Bench Press", 3)])
        r = client.get("/history")
        assert r.status_code == 200
        assert b"Upper Body" in r.data

    def test_session_detail_loads(self, client, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id
        sid = log_session(application, profile, pw_id, [("Bench Press", 3)])
        r = client.get(f"/history/{sid}")
        assert r.status_code == 200
        assert b"Bench Press" in r.data

    def test_session_detail_404_on_missing(self, client, profile):
        r = client.get("/history/9999")
        assert r.status_code == 404

    def test_session_detail_hidden_from_other_users(self, application, profile, active_plan):
        with application.app_context():
            pw_id = PlannedWorkout.query.filter_by(day_of_week="Workout A").first().id
            other = Account(email="other@example.com", email_claimed=True)
            db.session.add(other)
            db.session.flush()
            db.session.add(UserProfile(account_id=other.id, name="Other", age=30, sex="Female",
                                       fitness_level="Beginner", goals="Run a 5K"))
            db.session.commit()
            other_id = other.id
        sid = log_session(application, profile, pw_id, [("Bench Press", 3)])

        other_client = application.test_client()
        with other_client.session_transaction() as sess:
            sess["_user_id"] = str(other_id)
            sess["_fresh"] = True
        r = other_client.get(f"/history/{sid}")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/history")
        assert b"Bench Press" not in r.data

    def test_session_detail_without_profile_redirects_to_setup(self, client, application, profile, active_plan):
        with application.app_context():
            pw_id = PlannedWorkout.query.filter_by(day_of_week="Workout A").first().id
            sid = log_session(application, profile, pw_id, [("Bench Press", 3)])
            # A fresh account with no profile of its own
            lonely = Account(email="lonely@example.com", email_claimed=True)
            db.session.add(lonely)
            db.session.commit()
            lonely_id = lonely.id
        lonely_client = application.test_client()
        with lonely_client.session_transaction() as sess:
            sess["_user_id"] = str(lonely_id)
            sess["_fresh"] = True
        r = lonely_client.get(f"/history/{sid}")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/setup")


# ---------------------------------------------------------------------------
# Exercise ordering in workout summary and history detail
# ---------------------------------------------------------------------------

@pytest.fixture
def reversed_order_plan(application, profile):
    """Plan where exercise order is intentionally reverse-alphabetical
    (Squats at index 0, Bench Press at index 1), so plan order differs
    from alphabetical order and can be detected in tests."""
    plan_data = {
        "plan_name": "Order Test Plan", "description": "desc",
        "days_per_week": 1, "total_weeks": 4,
        "phases": [],
        "workouts": [
            {"day": "Workout A", "name": "Full Body", "exercises": [
                {"name": "Squats", "type": "main", "sets": 2, "reps": "10",
                 "rest_seconds": 90, "notes": "", "form_cues": ""},
                {"name": "Bench Press", "type": "main", "sets": 2, "reps": "10",
                 "rest_seconds": 90, "notes": "", "form_cues": ""},
            ]},
        ],
    }
    with application.app_context():
        p = UserProfile.query.get(profile)
        plan = WorkoutPlan(
            user_id=p.id, name="Order Test Plan", description="desc",
            days_per_week=1, plan_json=json.dumps(plan_data),
            status="active", total_weeks=4, current_week=1,
            start_date=date.today(),
        )
        db.session.add(plan)
        db.session.flush()
        pw = PlannedWorkout(
            plan_id=plan.id, day_of_week="Workout A",
            workout_name="Full Body", order_index=0,
        )
        db.session.add(pw)
        db.session.flush()
        for idx, ex in enumerate([
            {"name": "Squats", "type": "main", "sets": 2, "reps": "10",
             "rest_seconds": 90, "notes": "", "form_cues": ""},
            {"name": "Bench Press", "type": "main", "sets": 2, "reps": "10",
             "rest_seconds": 90, "notes": "", "form_cues": ""},
        ]):
            pe = PlannedExercise(
                planned_workout_id=pw.id,
                exercise_name=ex["name"],
                sets_prescribed=ex["sets"],
                reps_prescribed=ex["reps"],
                rest_seconds=ex["rest_seconds"],
                notes=ex["notes"],
                exercise_type=ex["type"],
                form_cues=ex["form_cues"],
                order_index=idx,
            )
            db.session.add(pe)
        db.session.commit()
        return plan.id


class TestExerciseOrdering:
    """Exercises in workout summary and history detail follow plan order, not alphabetical."""

    def _build_form(self, application):
        items = [("overall_feeling", "4"), ("session_notes", "")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(workout_name="Full Body").first()
            items.append(("planned_workout_id", str(pw.id)))
            for ex in (PlannedExercise.query
                       .filter_by(planned_workout_id=pw.id)
                       .order_by(PlannedExercise.order_index)
                       .all()):
                for s in range(1, ex.sets_prescribed + 1):
                    items += [
                        ("exercise_name", ex.exercise_name),
                        ("set_number", str(s)),
                        ("weight", "135"),
                        ("reps", "10"),
                        ("rpe", "7"),
                        ("set_notes", ""),
                    ]
        return items

    def test_workout_done_shows_exercises_in_plan_order(
        self, client, application, profile, reversed_order_plan
    ):
        """POST /workout/log summary must show Squats (order 0) before Bench Press (order 1)."""
        r = client.post("/workout/log", data=MultiDict(self._build_form(application)))
        assert r.status_code == 200
        html = r.data
        assert b"Squats" in html and b"Bench Press" in html
        assert html.index(b"Squats") < html.index(b"Bench Press"), (
            "Squats (plan order 0) should appear before Bench Press (plan order 1) "
            "but response shows alphabetical order (Bench Press first)"
        )

    def test_session_detail_shows_exercises_in_plan_order(
        self, client, application, profile, reversed_order_plan
    ):
        """GET /history/<id> must show Squats (order 0) before Bench Press (order 1)."""
        client.post("/workout/log", data=MultiDict(self._build_form(application)))
        with application.app_context():
            ws = WorkoutSession.query.first()
            sid = ws.id
        r = client.get(f"/history/{sid}")
        assert r.status_code == 200
        html = r.data
        assert b"Squats" in html and b"Bench Press" in html
        assert html.index(b"Squats") < html.index(b"Bench Press"), (
            "Squats (plan order 0) should appear before Bench Press (plan order 1) "
            "but response shows alphabetical order (Bench Press first)"
        )


# ---------------------------------------------------------------------------
# Review page
# ---------------------------------------------------------------------------

class TestReview:
    def test_review_page_loads_no_sessions(self, client, profile):
        r = client.get("/review")
        assert r.status_code == 200

    def test_generate_review(self, client, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id
        for i in range(3):
            log_session(application, profile, pw_id, [("Bench Press", 3)], delta_days=i * 7)

        mock_response = {
            "whats_working": "Great consistency!",
            "watch_out_for": "Watch your form.",
            "suggestions": ["Add more volume", "Sleep more"],
            "overall_assessment": "Bring it!"
        }
        with patch("ai.generate_progress_review", return_value=mock_response):
            r = client.post("/review/generate")
            assert r.status_code in (200, 302)

        with application.app_context():
            review = AIReview.query.first()
            assert review is not None
            data = json.loads(review.suggestions_json)
            assert data["whats_working"] == "Great consistency!"

    def test_review_suggestions_none_safe(self, client, application, profile):
        """Regression: review page must not crash when suggestions is None."""
        with application.app_context():
            p = UserProfile.query.get(profile)
            rev = AIReview(
                user_id=p.id,
                review_text="Good job",
                suggestions_json=json.dumps({
                    "whats_working": "Good",
                    "watch_out_for": "Volume",
                    "suggestions": None,
                    "overall_assessment": "Keep going",
                }),
                data_summary="summary",
            )
            db.session.add(rev)
            db.session.commit()

        r = client.get("/review")
        assert r.status_code == 200  # Must not 500


# ---------------------------------------------------------------------------
# Review range (1 month / 3 months / entire plan) and progress overlay
# ---------------------------------------------------------------------------

_MOCK_REVIEW = {
    "whats_working": "Good", "watch_out_for": "Form",
    "suggestions": ["More sleep"], "overall_assessment": "Bring it!",
}


@pytest.fixture
def range_sessions(application, profile, active_plan):
    """Sessions spread across time and plans. Returns dict of label -> session id.

    current plan: 10, 60, 120 days ago
    old plan:     20 days ago
    unplanned:    5 days ago
    """
    with application.app_context():
        old = WorkoutPlan(
            user_id=profile, name="Old Plan", description="", days_per_week=3,
            plan_json="{}", status="inactive", total_weeks=12,
        )
        db.session.add(old)
        db.session.flush()
        old_pw = PlannedWorkout(plan_id=old.id, day_of_week="Workout A",
                                workout_name="Old Upper", order_index=0)
        db.session.add(old_pw)
        db.session.commit()
        old_pw_id = old_pw.id
        cur_pw_id = PlannedWorkout.query.filter_by(plan_id=active_plan).first().id

    ids = {}
    for label, pw_id, days in [("cur_10", cur_pw_id, 10), ("cur_60", cur_pw_id, 60),
                               ("cur_120", cur_pw_id, 120), ("old_20", old_pw_id, 20),
                               ("unplanned_5", None, 5)]:
        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=days)
        with application.app_context():
            ids[label] = WorkoutSession.query.order_by(WorkoutSession.id.desc()).first().id
    return ids


def _ids(sessions):
    return {s.id for s in sessions}


class TestReviewRange:
    def test_entire_plan_range_is_current_plan_only(self, application, profile, active_plan, range_sessions):
        with application.app_context():
            got = _ids(flask_app._get_review_sessions(profile, active_plan, "plan"))
        assert got == {range_sessions[k] for k in ("cur_10", "cur_60", "cur_120")}

    def test_default_range_is_entire_plan(self, application, profile, active_plan, range_sessions):
        with application.app_context():
            assert (_ids(flask_app._get_review_sessions(profile, active_plan))
                    == _ids(flask_app._get_review_sessions(profile, active_plan, "plan")))

    def test_one_month_spans_all_plans_within_30_days(self, application, profile, active_plan, range_sessions):
        with application.app_context():
            got = _ids(flask_app._get_review_sessions(profile, active_plan, "1m"))
        assert got == {range_sessions[k] for k in ("cur_10", "old_20", "unplanned_5")}

    def test_three_months_spans_all_plans_within_90_days(self, application, profile, active_plan, range_sessions):
        with application.app_context():
            got = _ids(flask_app._get_review_sessions(profile, active_plan, "3m"))
        assert got == {range_sessions[k] for k in ("cur_10", "cur_60", "old_20", "unplanned_5")}

    def test_one_month_boundary_is_30_days(self, application, profile, active_plan):
        with application.app_context():
            pw_id = PlannedWorkout.query.filter_by(plan_id=active_plan).first().id
        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=30)
        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=31)
        with application.app_context():
            dates = [s.date for s in flask_app._get_review_sessions(profile, active_plan, "1m")]
        assert dates == [date.today() - timedelta(days=30)]

    def test_generate_review_sends_only_sessions_in_range(self, client, application, range_sessions):
        with patch("ai.generate_progress_review", return_value=_MOCK_REVIEW) as mock_review:
            client.post("/review/generate", data={"range": "1m"})
        sessions_data = mock_review.call_args.args[1]
        assert len(sessions_data) == 3
        cutoff = (date.today() - timedelta(days=30)).isoformat()
        assert all(s["date"] >= cutoff for s in sessions_data)
        assert mock_review.call_args.kwargs["range_label"] == "the last month"

    def test_generate_review_tags_sessions_with_plan_name(self, client, application, range_sessions):
        with patch("ai.generate_progress_review", return_value=_MOCK_REVIEW) as mock_review:
            client.post("/review/generate", data={"range": "3m"})
        plans = sorted(str(s["plan"]) for s in mock_review.call_args.args[1])
        assert plans == ["None", "Old Plan", "Test Plan", "Test Plan"]

    def test_generate_review_records_range_in_data_summary(self, client, application, range_sessions):
        with patch("ai.generate_progress_review", return_value=_MOCK_REVIEW):
            client.post("/review/generate", data={"range": "3m"})
        with application.app_context():
            summary = json.loads(AIReview.query.first().data_summary)
        assert summary == {"sessions_count": 4, "range": "3m"}

    def test_generate_review_invalid_range_falls_back_to_plan(self, client, application, range_sessions):
        with patch("ai.generate_progress_review", return_value=_MOCK_REVIEW) as mock_review:
            client.post("/review/generate", data={"range": "bogus"})
        assert len(mock_review.call_args.args[1]) == 3
        assert mock_review.call_args.kwargs["range_label"] is None
        with application.app_context():
            assert json.loads(AIReview.query.first().data_summary)["range"] == "plan"

    def test_generate_review_empty_range_creates_no_review(self, client, application, profile, active_plan):
        with application.app_context():
            pw_id = PlannedWorkout.query.filter_by(plan_id=active_plan).first().id
        log_session(application, profile, pw_id, [("Bench Press", 1)], delta_days=45)
        with patch("ai.generate_progress_review", return_value=_MOCK_REVIEW) as mock_review:
            r = client.post("/review/generate", data={"range": "1m"}, follow_redirects=True)
        mock_review.assert_not_called()
        assert b"No completed sessions" in r.data
        with application.app_context():
            assert AIReview.query.count() == 0

    def test_review_page_shows_range_selector_with_counts(self, client, range_sessions):
        r = client.get("/review")
        html = r.data.decode()
        assert 'name="range"' in html
        assert 'value="1m" data-count="3"' in html
        assert 'value="3m" data-count="4"' in html
        assert 'value="plan" data-count="3" selected' in html
        assert "Last 1 month" in html and "Last 3 months" in html and "Entire plan" in html

    def test_review_page_shows_last_review_coverage(self, client, application, profile):
        with application.app_context():
            db.session.add(AIReview(user_id=profile, review_text="x",
                                    suggestions_json=json.dumps(_MOCK_REVIEW),
                                    data_summary=json.dumps({"sessions_count": 14, "range": "3m"})))
            db.session.commit()
        html = client.get("/review").data.decode()
        assert "Last 3 months · 14 sessions" in html

    def test_review_page_handles_legacy_data_summary(self, client, application, profile):
        with application.app_context():
            db.session.add(AIReview(user_id=profile, review_text="x",
                                    suggestions_json=json.dumps(_MOCK_REVIEW),
                                    data_summary=json.dumps({"sessions_count": 36})))
            db.session.commit()
        r = client.get("/review")
        assert r.status_code == 200
        assert "36 sessions" in r.data.decode()

    def test_review_prompt_describes_selected_range(self, application, profile):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            mock_client = _mock_ai_client(_MOCK_REVIEW)
            with patch("ai.get_client", return_value=mock_client):
                ai.generate_progress_review(p, [{}, {}], plan_name="Test Plan",
                                            range_label="the last 3 months")
        prompt = _ai_call_kwargs(mock_client)["messages"][0]["content"]
        assert "2 completed sessions from the last 3 months" in prompt
        assert 'current plan is "Test Plan"' in prompt

    def test_review_prompt_without_range_describes_plan(self, application, profile):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            mock_client = _mock_ai_client(_MOCK_REVIEW)
            with patch("ai.get_client", return_value=mock_client):
                ai.generate_progress_review(p, [{}, {}], plan_name="Test Plan")
        prompt = _ai_call_kwargs(mock_client)["messages"][0]["content"]
        assert 'all 2 completed sessions from their "Test Plan" plan' in prompt

    def test_review_page_has_progress_overlay(self, client, range_sessions):
        html = client.get("/review").data.decode()
        assert 'id="loadingOverlay"' in html
        assert "Reviewing Your Progress" in html
        assert 'onsubmit="showLoading(this)"' in html

    def test_generate_plan_page_still_has_progress_overlay(self, client, profile):
        html = client.get("/generate-plan").data.decode()
        assert 'id="loadingOverlay"' in html
        assert "Building Your Plan" in html
        assert 'onsubmit="showLoading(this)"' in html


# ---------------------------------------------------------------------------
# Claude models: Opus 5.5 with streaming, effort, and refusal fallbacks
# ---------------------------------------------------------------------------

_MOCK_PLAN = {"plan_name": "X", "workouts": []}


class TestClaudeModels:
    def _generate_plan(self, application, profile, mock_client):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            with patch("ai.get_client", return_value=mock_client):
                return ai.generate_workout_plan(p)

    def _generate_review(self, application, profile, mock_client):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            with patch("ai.get_client", return_value=mock_client):
                return ai.generate_progress_review(p, [], plan_name="Plan")

    def test_model_constants_are_opus_5_5(self):
        import ai
        assert ai.MODEL_PLAN == "claude-opus-5-5"
        assert ai.MODEL_REVIEW == "claude-opus-5-5"

    def test_plan_generation_request(self, application, profile):
        mock_client = _mock_ai_client(_MOCK_PLAN)
        self._generate_plan(application, profile, mock_client)
        kwargs = _ai_call_kwargs(mock_client)
        assert kwargs["model"] == "claude-opus-5-5"
        assert kwargs["output_config"] == {"effort": "high"}
        assert kwargs["max_tokens"] >= 64000  # thinking counts toward max_tokens
        assert kwargs["fallbacks"] == "default"
        assert "server-side-fallback-2026-07-01" in kwargs["betas"]

    def test_review_request(self, application, profile):
        mock_client = _mock_ai_client(_MOCK_REVIEW)
        self._generate_review(application, profile, mock_client)
        kwargs = _ai_call_kwargs(mock_client)
        assert kwargs["model"] == "claude-opus-5-5"
        assert kwargs["output_config"] == {"effort": "high"}
        assert kwargs["max_tokens"] >= 16000
        assert kwargs["fallbacks"] == "default"
        assert "server-side-fallback-2026-07-01" in kwargs["betas"]

    def test_requests_send_no_sampling_parameters(self, application, profile):
        # Opus 5.5 rejects temperature/top_p/top_k with a 400.
        mock_client = _mock_ai_client(_MOCK_PLAN)
        self._generate_plan(application, profile, mock_client)
        kwargs = _ai_call_kwargs(mock_client)
        assert not {"temperature", "top_p", "top_k", "thinking"} & kwargs.keys()

    def test_plan_reads_text_after_thinking_block(self, application, profile):
        mock_client = _mock_ai_client(_MOCK_PLAN, thinking_first=True)
        assert self._generate_plan(application, profile, mock_client)["plan_name"] == "X"

    def test_review_reads_text_after_thinking_block(self, application, profile):
        mock_client = _mock_ai_client(_MOCK_REVIEW, thinking_first=True)
        assert self._generate_review(application, profile, mock_client) == _MOCK_REVIEW

    def test_refusal_raises_clear_error(self, application, profile):
        import ai
        mock_client = _mock_ai_client(_MOCK_PLAN, stop_reason="refusal")
        with pytest.raises(ai.AIRefusalError, match="declined"):
            self._generate_plan(application, profile, mock_client)

    def test_plan_route_flashes_refusal(self, client, profile):
        mock_client = _mock_ai_client(_MOCK_PLAN, stop_reason="refusal")
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/generate-plan/generate", follow_redirects=True)
        assert "declined" in r.data.decode()
        assert "Plan generated" not in r.data.decode()


# ---------------------------------------------------------------------------
# In-workout trainer chat
# ---------------------------------------------------------------------------

CHAT_KEY = "0123456789abcdef" * 2

_SNAPSHOT = {
    "elapsed_seconds": 1380,
    "rest_remaining": 45,
    "exercises": [{"name": "Bench Press", "sets": [
        {"set": 1, "weight": "135", "reps": "10", "rpe": "8", "notes": ""},
        {"set": 2, "weight": "", "reps": "", "rpe": "", "notes": ""},
    ]}],
}


@pytest.fixture
def upper_body(application, active_plan):
    with application.app_context():
        return PlannedWorkout.query.filter_by(workout_name="Upper Body").first().id


def _chat(client, planned_workout_id, message="Should I add weight?", key=CHAT_KEY, snapshot=_SNAPSHOT):
    return client.post("/api/workout/chat", json={
        "chat_key": key, "planned_workout_id": planned_workout_id,
        "message": message, "snapshot": snapshot,
    })


def _add_chat_messages(application, profile_id, key=CHAT_KEY):
    with application.app_context():
        db.session.add(TrainerChatMessage(user_id=profile_id, chat_key=key, role="user",
                                          content="Is 135 too light?", context="[status]"))
        db.session.add(TrainerChatMessage(user_id=profile_id, chat_key=key, role="assistant",
                                          content="Go up to 145 next set."))
        db.session.commit()


class TestTrainerChatAI:
    def _workout_context(self, application, upper_body):
        with application.app_context():
            return flask_app.build_trainer_context(
                UserProfile.query.first(), PlannedWorkout.query.get(upper_body))

    def test_chat_model_is_sonnet_5_5(self):
        import ai
        assert ai.MODEL_CHAT == "claude-sonnet-5-5"

    def test_chat_request_uses_low_effort_and_fallbacks(self, application, profile, upper_body):
        import ai
        mock_client = _mock_chat_client("Add 5 lbs.")
        ctx = self._workout_context(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                reply = ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                             [{"role": "user", "content": "Hi"}])
        assert reply == "Add 5 lbs."
        kwargs = _ai_call_kwargs(mock_client)
        assert kwargs["model"] == "claude-sonnet-5-5"
        assert kwargs["output_config"] == {"effort": "low"}
        assert kwargs["fallbacks"] == "default"

    def test_system_prompt_has_profile_plan_and_cache_marker(self, application, profile, upper_body):
        import ai
        mock_client = _mock_chat_client("ok")
        ctx = self._workout_context(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                     [{"role": "user", "content": "Hi"}])
        system = _ai_call_kwargs(mock_client)["system"]
        assert system[0]["cache_control"] == {"type": "ephemeral"}
        text = system[0]["text"]
        assert "Build muscle" in text
        assert "Upper Body" in text
        assert "Bench Press: 3 sets x 8-10 reps, rest 90s" in text

    def test_system_prompt_includes_recent_history(self, application, profile, upper_body):
        log_session(application, profile, upper_body, [("Bench Press", 2)], delta_days=3)
        ctx = self._workout_context(application, upper_body)
        assert "135 lbs x 10" in ctx["exercises"][0]["recent"]

    def test_format_live_snapshot(self):
        import ai
        text = ai.format_live_snapshot(_SNAPSHOT)
        assert "23 min in" in text
        assert "rest timer: 45s left" in text
        assert "Bench Press" in text
        assert "set 1: 135 lbs x 10 reps, RPE 8" in text
        assert "set 2: not logged yet" in text

    def test_format_live_snapshot_ignores_junk(self):
        import ai
        text = ai.format_live_snapshot({"elapsed_seconds": "abc", "exercises": "nope"})
        assert "Live workout status" in text

    def test_on_usage_gets_model_and_usage(self, application, profile, upper_body):
        import ai
        mock_client = _mock_chat_client("ok")
        seen = []
        ctx = self._workout_context(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                     [{"role": "user", "content": "Hi"}],
                                     on_usage=lambda model, usage: seen.append((model, usage.input_tokens)))
        assert seen == [("claude-sonnet-5-5", 1000)]

    def test_estimate_cost(self):
        import ai
        usage = _mock_usage(1_000_000, 100_000, cache_read=1_000_000, cache_write=1_000_000)
        assert ai.estimate_cost("claude-sonnet-5-5", usage) == pytest.approx(2 + 1 + 0.2 + 2.5)
        assert ai.estimate_cost("claude-opus-5-5", usage) == pytest.approx(4 + 2 + 0.2 + 5)


class TestTrainerChatRoute:
    def test_requires_login(self, application, profile, upper_body):
        r = _chat(application.test_client(), upper_body)
        assert r.status_code in (302, 401)

    def test_reply_saves_messages_and_usage(self, client, application, profile, upper_body):
        with patch("ai.get_client", return_value=_mock_chat_client("Add 5 lbs.")):
            r = _chat(client, upper_body)
        assert r.status_code == 200
        body = r.get_json()
        assert body["reply"] == "Add 5 lbs."
        assert body["usage"]["messages"] == 1
        assert body["usage"]["cost"] == pytest.approx(0.004)
        assert body["usage"]["budget"] == pytest.approx(1.0)
        with application.app_context():
            msgs = TrainerChatMessage.query.filter_by(chat_key=CHAT_KEY).order_by(TrainerChatMessage.id).all()
            assert [(m.role, m.content) for m in msgs] == [
                ("user", "Should I add weight?"), ("assistant", "Add 5 lbs.")]
            assert "set 1: 135 lbs x 10 reps" in msgs[0].context
            usage = AIUsage.query.one()
            assert (usage.feature, usage.model, usage.chat_key) == ("chat", "claude-sonnet-5-5", CHAT_KEY)
            assert usage.input_tokens == 1000 and usage.output_tokens == 200

    def test_second_turn_replays_history_unchanged(self, client, application, profile, upper_body):
        mock_client = _mock_chat_client("Add 5 lbs.", "Nice work.")
        with patch("ai.get_client", return_value=mock_client):
            _chat(client, upper_body, "Should I add weight?")
            _chat(client, upper_body, "Done, felt good")
        first, second = mock_client.beta.messages.stream.call_args_list
        first_msgs = first.kwargs["messages"]
        second_msgs = second.kwargs["messages"]
        assert [m["role"] for m in second_msgs] == ["user", "assistant", "user"]
        # Append-only: earlier turns are byte-identical so the prompt cache hits.
        assert second_msgs[0] == first_msgs[0]
        assert second_msgs[1]["content"] == "Add 5 lbs."
        assert "Done, felt good" in second_msgs[2]["content"]
        assert "Live workout status" in second_msgs[2]["content"]

    def test_rejects_empty_message(self, client, profile, upper_body):
        assert _chat(client, upper_body, message="   ").status_code == 400

    def test_rejects_overlong_message(self, client, profile, upper_body):
        assert _chat(client, upper_body, message="x" * 2001).status_code == 400

    def test_rejects_bad_chat_key(self, client, profile, upper_body):
        assert _chat(client, upper_body, key="not-a-key").status_code == 400

    def test_rejects_unknown_planned_workout(self, client, profile, upper_body):
        assert _chat(client, 99999).status_code == 404

    def test_ai_error_returns_502_and_saves_nothing(self, client, application, profile, upper_body):
        mock_client = MagicMock()
        mock_client.beta.messages.stream.side_effect = RuntimeError("boom")
        with patch("ai.get_client", return_value=mock_client):
            r = _chat(client, upper_body)
        assert r.status_code == 502
        assert "error" in r.get_json()
        with application.app_context():
            assert TrainerChatMessage.query.count() == 0

    def test_refusal_returns_502_with_message(self, client, application, profile, upper_body):
        mock_client = MagicMock()
        stream = mock_client.beta.messages.stream.return_value.__enter__.return_value
        stream.get_final_message.return_value = _mock_ai_message("", stop_reason="refusal")
        with patch("ai.get_client", return_value=mock_client):
            r = _chat(client, upper_body)
        assert r.status_code == 502
        assert "declined" in r.get_json()["error"]


class TestTrainerChatWorkoutFlow:
    def _form(self, application, upper_body, key=CHAT_KEY):
        items = [("overall_feeling", "4"), ("session_notes", ""),
                 ("planned_workout_id", str(upper_body)), ("chat_key", key),
                 ("exercise_name", "Bench Press"), ("set_number", "1"), ("weight", "135"),
                 ("reps", "10"), ("rpe", "7"), ("set_notes", "")]
        return MultiDict(items)

    def test_workout_page_has_chat_panel_and_key(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'id="coachPanel"' in html
        assert 'id="coachMeter"' in html
        import re
        assert re.search(r'name="chat_key" value="[0-9a-f]{32}"', html)

    def test_log_links_chat_to_session(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        client.post("/workout/log", data=self._form(application, upper_body))
        with application.app_context():
            ws = WorkoutSession.query.one()
            assert ws.chat_key == CHAT_KEY
            assert {m.session_id for m in TrainerChatMessage.query.all()} == {ws.id}

    def test_session_detail_shows_chat(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        client.post("/workout/log", data=self._form(application, upper_body))
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        html = client.get(f"/history/{ws_id}").data.decode()
        assert "Trainer Chat" in html
        assert "Go up to 145 next set." in html

    def test_resume_restores_chat(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        client.post("/workout/pause", data=self._form(application, upper_body))
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        html = client.get(f"/workout/resume/{ws_id}").data.decode()
        assert f'name="chat_key" value="{CHAT_KEY}"' in html
        assert "Go up to 145 next set." in html

    def test_delete_session_deletes_chat(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        client.post("/workout/log", data=self._form(application, upper_body))
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        client.post(f"/history/{ws_id}/delete")
        with application.app_context():
            assert TrainerChatMessage.query.count() == 0

    def test_delete_account_deletes_chat_and_usage(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        with application.app_context():
            db.session.add(AIUsage(user_id=profile, feature="chat", model="claude-sonnet-5-5", cost_usd=0.01))
            db.session.commit()
        client.post("/settings/delete-account", data={"confirm_email": "test@example.com"})
        with application.app_context():
            assert TrainerChatMessage.query.count() == 0
            assert AIUsage.query.count() == 0


class TestTrainerVoice:
    def test_permissions_policy_allows_microphone_for_this_site_only(self, client, profile):
        policy = client.get("/settings").headers["Permissions-Policy"]
        assert "microphone=(self)" in policy
        assert "camera=()" in policy
        assert "geolocation=()" in policy

    def test_workout_page_has_voice_toggles_and_mic(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'id="coachVoiceIn"' in html
        assert 'id="coachVoiceOut"' in html
        assert 'id="coachMic"' in html
        assert "Voice input" in html
        assert "Speak replies" in html

    def test_workout_page_has_safari_ipad_fixes(self, client, profile, active_plan):
        """iPad Safari only plays speech/sound started from a tap, has no Chrome
        mic flag, and lets the on-screen keyboard cover fixed panels."""
        html = client.get("/workout/today").data.decode()
        assert "function unlockCoachAudio" in html      # speech + sound unlocked on first tap
        assert "function coachAudioContext" in html     # one reused audio player for the chime
        assert "function isAppleMobile" in html
        assert "use the https address" in html          # iPad guidance instead of the Chrome flag
        assert "visualViewport" in html                 # keep the panel above the keyboard


def _log_sets(application, profile_id, planned_workout_id, sets, delta_days):
    """Insert a completed session with explicit (exercise, set_number, weight, reps) rows."""
    with application.app_context():
        ws = WorkoutSession(user_id=profile_id, planned_workout_id=planned_workout_id,
                            date=date.today() - timedelta(days=delta_days), overall_feeling=4)
        db.session.add(ws)
        db.session.flush()
        for name, set_number, weight, reps in sets:
            db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=set_number,
                                     weight_lbs=weight, reps_completed=reps, rpe=7))
        db.session.commit()
        return ws.id


def _checkin(client, planned_workout_id, event, key=CHAT_KEY):
    return client.post("/api/workout/checkin", json={
        "chat_key": key, "planned_workout_id": planned_workout_id,
        "snapshot": _SNAPSHOT, "event": event,
    })


def _set_event(weight, reps, set_number=1, exercise="Bench Press", flags=()):
    return {"type": "set_logged", "exercise": exercise, "set": set_number,
            "weight": weight, "reps": reps, "rpe": 8, "flags": list(flags)}


def _set_chattiness(application, profile_id, level):
    with application.app_context():
        UserProfile.query.get(profile_id).trainer_chattiness = level
        db.session.commit()


class TestSetClassification:
    def test_no_history_is_not_notable(self, application, profile, upper_body):
        with application.app_context():
            assert flask_app.classify_set(profile, "Bench Press", 1, 135, 10) is None

    def test_heavier_than_ever_is_a_pr(self, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with application.app_context():
            result = flask_app.classify_set(profile, "Bench Press", 1, 145, 8)
        assert result["kind"] == "pr"
        assert "135 lbs x 10" in result["previous"]

    def test_more_reps_at_best_weight_is_a_pr(self, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with application.app_context():
            assert flask_app.classify_set(profile, "Bench Press", 1, 135, 11)["kind"] == "pr"

    def test_beating_last_session_without_a_pr(self, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 155, 10)], delta_days=10)
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with application.app_context():
            result = flask_app.classify_set(profile, "Bench Press", 1, 140, 10)
        assert result["kind"] == "beat_last_time"
        assert "135 lbs x 10" in result["previous"]

    def test_matching_last_time_is_not_notable(self, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with application.app_context():
            assert flask_app.classify_set(profile, "Bench Press", 1, 135, 10) is None

    def test_bodyweight_rep_pr(self, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Pull-Ups", 1, None, 8)], delta_days=3)
        with application.app_context():
            assert flask_app.classify_set(profile, "Pull-Ups", 1, None, 9)["kind"] == "pr"

    def test_other_users_history_is_ignored(self, application, profile, upper_body):
        with application.app_context():
            other = UserProfile(name="Other", age=30, sex="Female", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        _log_sets(application, other_id, upper_body, [("Bench Press", 1, 100, 5)], delta_days=3)
        with application.app_context():
            assert flask_app.classify_set(profile, "Bench Press", 1, 135, 10) is None


class TestCoachStyleAndCheckinAI:
    def _context(self, application, upper_body):
        with application.app_context():
            return flask_app.build_trainer_context(
                UserProfile.query.first(), PlannedWorkout.query.get(upper_body))

    def _system_text(self, application, profile, upper_body, style):
        import ai
        mock_client = _mock_chat_client("ok")
        ctx = self._context(application, upper_body)
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.trainer_style = style
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(p, ctx, [{"role": "user", "content": "Hi"}])
        return _ai_call_kwargs(mock_client)["system"][0]["text"]

    def test_checkin_model_is_sonnet_5_5(self):
        import ai
        assert ai.MODEL_CHECKIN == "claude-sonnet-5-5"

    def test_styles_change_the_system_prompt(self, application, profile, upper_body):
        import ai
        tough = self._system_text(application, profile, upper_body, "tough_love")
        calm = self._system_text(application, profile, upper_body, "calm")
        assert ai.COACH_STYLES["tough_love"]["instruction"] in tough
        assert ai.COACH_STYLES["calm"]["instruction"] in calm

    def test_unknown_style_falls_back_to_encouraging(self, application, profile, upper_body):
        import ai
        text = self._system_text(application, profile, upper_body, "bogus")
        assert ai.COACH_STYLES["encouraging"]["instruction"] in text

    def test_checkin_turn_asks_for_specific_motivation_or_pass(self):
        import ai
        turn = ai.format_checkin_turn("Bench Press set 1: a personal record.", "[Live workout status]")
        assert "personal record" in turn
        assert "PASS" in turn
        assert "repeat" in turn
        assert turn.rstrip().endswith("[Live workout status]")

    def test_pass_reply_returns_empty(self, application, profile, upper_body):
        import ai
        ctx = self._context(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=_mock_chat_client("PASS")):
                reply = ai.trainer_checkin(UserProfile.query.get(profile), ctx,
                                           [{"role": "user", "content": "x"}])
        assert reply == ""

    def test_checkin_request_uses_low_effort(self, application, profile, upper_body):
        import ai
        mock_client = _mock_chat_client("Huge lift!")
        ctx = self._context(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                reply = ai.trainer_checkin(UserProfile.query.get(profile), ctx,
                                           [{"role": "user", "content": "x"}])
        assert reply == "Huge lift!"
        kwargs = _ai_call_kwargs(mock_client)
        assert (kwargs["model"], kwargs["output_config"]) == ("claude-sonnet-5-5", {"effort": "low"})


class TestCheckinRoute:
    def test_requires_login(self, application, profile, upper_body):
        r = _checkin(application.test_client(), upper_body, _set_event(145, 8))
        assert r.status_code in (302, 401)

    def test_rejects_bad_key_and_unknown_workout(self, client, profile, upper_body):
        assert _checkin(client, upper_body, _set_event(145, 8), key="bad").status_code == 400
        assert _checkin(client, 99999, _set_event(145, 8)).status_code == 404

    def test_off_never_calls_claude(self, client, application, profile, upper_body):
        _set_chattiness(application, profile, "off")
        mock_client = _mock_chat_client("x")
        with patch("ai.get_client", return_value=mock_client):
            r = _checkin(client, upper_body, _set_event(145, 8, flags=["exercise_done"]))
        assert r.get_json()["skipped"] == "off"
        assert not mock_client.beta.messages.stream.called

    def test_ordinary_set_is_skipped_without_calling_claude(self, client, profile, upper_body):
        mock_client = _mock_chat_client("x")
        with patch("ai.get_client", return_value=mock_client):
            r = _checkin(client, upper_body, _set_event(135, 10, set_number=2))
        assert r.get_json()["skipped"] == "not_notable"
        assert not mock_client.beta.messages.stream.called

    def test_pr_checkin_is_saved_with_usage(self, client, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with patch("ai.get_client", return_value=_mock_chat_client("145 is a new best. Huge.")):
            r = _checkin(client, upper_body, _set_event(145, 8))
        body = r.get_json()
        assert body["message"] == "145 is a new best. Huge."
        assert body["usage"]["checkins"] == 1
        with application.app_context():
            row = TrainerChatMessage.query.one()
            assert (row.role, row.kind, row.chat_key) == ("assistant", "checkin", CHAT_KEY)
            assert "personal record" in row.context
            assert AIUsage.query.one().feature == "checkin"

    def test_gap_between_checkins_but_pr_bypasses_it(self, client, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        mock_client = _mock_chat_client("Done with bench, nice.", "New best!")
        with patch("ai.get_client", return_value=mock_client):
            first = _checkin(client, upper_body, _set_event(135, 10, flags=["exercise_done"]))
            second = _checkin(client, upper_body, _set_event(135, 10, set_number=2, flags=["halfway"]))
            pr = _checkin(client, upper_body, _set_event(150, 6, set_number=3))
        assert "message" in first.get_json()
        assert second.get_json()["skipped"] == "too_soon"
        assert pr.get_json()["message"] == "New best!"

    def test_quiet_ignores_normal_level_moments(self, client, application, profile, upper_body):
        _set_chattiness(application, profile, "quiet")
        mock_client = _mock_chat_client("x")
        with patch("ai.get_client", return_value=mock_client):
            r = _checkin(client, upper_body, _set_event(135, 10, flags=["high_rpe", "exercise_done"]))
        assert r.get_json()["skipped"] == "not_notable"
        assert not mock_client.beta.messages.stream.called

    def test_long_rest_needs_to_pass_the_threshold(self, client, application, profile, upper_body):
        mock_client = _mock_chat_client("Clock's running, back under the bar.")
        event = {"type": "long_rest", "exercise": "Bench Press", "prescribed_rest": 90}
        with patch("ai.get_client", return_value=mock_client):
            short = _checkin(client, upper_body, dict(event, seconds=120))
            long = _checkin(client, upper_body, dict(event, seconds=300))
        assert short.get_json()["skipped"] == "not_notable"
        assert long.get_json()["message"].startswith("Clock's running")
        with application.app_context():
            assert "5 min" in TrainerChatMessage.query.one().context

    def test_over_budget_skips(self, client, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with application.app_context():
            db.session.add(AIUsage(user_id=profile, feature="chat", model="claude-sonnet-5-5",
                                   cost_usd=1.50, chat_key=CHAT_KEY))
            db.session.commit()
        mock_client = _mock_chat_client("x")
        with patch("ai.get_client", return_value=mock_client):
            r = _checkin(client, upper_body, _set_event(145, 8))
        assert r.get_json()["skipped"] == "budget"
        assert not mock_client.beta.messages.stream.called

    def test_pass_reply_saves_nothing_but_counts_usage(self, client, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        with patch("ai.get_client", return_value=_mock_chat_client("PASS")):
            r = _checkin(client, upper_body, _set_event(145, 8))
        assert r.get_json()["skipped"] == "pass"
        with application.app_context():
            assert TrainerChatMessage.query.count() == 0
            assert AIUsage.query.count() == 1

    def test_chat_replays_checkins_as_user_then_assistant(self, client, application, profile, upper_body):
        _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=3)
        mock_client = _mock_chat_client("New best!", "Yes, add 5.")
        with patch("ai.get_client", return_value=mock_client):
            _checkin(client, upper_body, _set_event(145, 8))
            _chat(client, upper_body, "Should I go heavier?")
        checkin_call, chat_call = mock_client.beta.messages.stream.call_args_list
        msgs = chat_call.kwargs["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
        assert msgs[0] == checkin_call.kwargs["messages"][-1]  # replayed unchanged
        assert msgs[1]["content"] == "New best!"


class TestTrainerSettings:
    def test_defaults(self, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert (p.trainer_chattiness, p.trainer_style) == ("normal", "encouraging")

    def test_update_settings(self, client, application, profile):
        r = client.post("/api/trainer/settings", json={"chattiness": "chatty", "style": "tough_love"})
        assert r.status_code == 200
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert (p.trainer_chattiness, p.trainer_style) == ("chatty", "tough_love")

    def test_rejects_unknown_values(self, client, application, profile):
        assert client.post("/api/trainer/settings", json={"chattiness": "loud"}).status_code == 400
        assert client.post("/api/trainer/settings", json={"style": "mean"}).status_code == 400
        with application.app_context():
            assert UserProfile.query.get(profile).trainer_chattiness == "normal"

    def test_workout_page_has_checkin_controls(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'id="coachChattiness"' in html
        assert 'id="coachStyle"' in html
        assert 'value="tough_love"' in html
        assert 'id="coachBubble"' in html
        assert 'data-rest-seconds="90"' in html
        assert '"gap_minutes"' in html  # check-in levels passed to the page

    def test_session_detail_marks_checkins(self, client, application, profile, upper_body):
        sid = _log_sets(application, profile, upper_body, [("Bench Press", 1, 135, 10)], delta_days=0)
        with application.app_context():
            db.session.add(TrainerChatMessage(user_id=profile, chat_key=CHAT_KEY, session_id=sid,
                                              role="assistant", kind="checkin", content="Strong start!",
                                              context="[Check-in]"))
            db.session.commit()
        html = client.get(f"/history/{sid}").data.decode()
        assert "coach-msg-checkin" in html
        assert "Strong start!" in html


_PHASES = [
    {"phase_name": "Foundation", "phase_type": "progressive", "week_start": 1, "week_end": 3,
     "description": "Build base strength at RPE 6-7 with 3-second lowers."},
    {"phase_name": "Recovery Week 1", "phase_type": "recovery", "week_start": 4, "week_end": 4,
     "description": "Deload week: reduce all working weights by 40%, drop to 2 sets on everything, RPE 5-6."},
]


@pytest.fixture
def phased_plan(application, active_plan):
    """The active plan with a Foundation phase followed by a recovery week."""
    with application.app_context():
        plan = WorkoutPlan.query.get(active_plan)
        data = json.loads(plan.plan_json)
        data["phases"] = _PHASES
        plan.plan_json = json.dumps(data)
        db.session.commit()
    return active_plan


class TestTrainerPhase:
    """The trainer must know which phase of the plan the workout is in (2026-10-21:
    it told the user to keep 3 sets in a recovery week that called for 2)."""

    def _context(self, application, upper_body, **kwargs):
        with application.app_context():
            return flask_app.build_trainer_context(
                UserProfile.query.first(), PlannedWorkout.query.get(upper_body), **kwargs)

    def test_context_uses_the_phase_chosen_on_the_page(self, application, profile, phased_plan, upper_body):
        phase = self._context(application, upper_body, phase_name="Recovery Week 1")["phase"]
        assert phase["name"] == "Recovery Week 1"
        assert phase["is_recovery"] is True
        assert (phase["week_start"], phase["week_end"]) == (4, 4)
        assert "drop to 2 sets on everything" in phase["description"]

    def test_context_defaults_to_the_current_phase(self, application, profile, phased_plan, upper_body):
        assert self._context(application, upper_body)["phase"]["name"] == "Foundation"

    def test_unknown_phase_falls_back_to_the_current_phase(self, application, profile, phased_plan, upper_body):
        assert self._context(application, upper_body, phase_name="Bogus")["phase"]["name"] == "Foundation"

    def test_plan_without_phases_has_no_phase(self, application, profile, active_plan, upper_body):
        assert self._context(application, upper_body)["phase"] is None

    def test_system_prompt_puts_the_phase_above_standard_prescriptions(self, application, profile, phased_plan,
                                                                     upper_body):
        import ai
        mock_client = _mock_chat_client("ok")
        ctx = self._context(application, upper_body, phase_name="Recovery Week 1")
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(UserProfile.query.get(profile), ctx, [{"role": "user", "content": "Hi"}])
        text = _ai_call_kwargs(mock_client)["system"][0]["text"]
        assert "Current training phase: Recovery Week 1" in text
        assert "recovery" in text.lower()
        assert "drop to 2 sets on everything" in text
        assert "override" in text  # phase instructions win over the standard sets/reps
        assert text.index("Current training phase") < text.index("Planned exercises")

    def test_chat_route_uses_the_page_phase(self, client, profile, phased_plan, upper_body):
        mock_client = _mock_chat_client("Two sets today.")
        with patch("ai.get_client", return_value=mock_client):
            client.post("/api/workout/chat", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "message": "How many sets?",
                "snapshot": _SNAPSHOT, "phase_name": "Recovery Week 1"})
        assert "Current training phase: Recovery Week 1" in _ai_call_kwargs(mock_client)["system"][0]["text"]

    def test_checkin_route_uses_the_page_phase(self, client, profile, phased_plan, upper_body):
        mock_client = _mock_chat_client("Back to it.")
        with patch("ai.get_client", return_value=mock_client):
            client.post("/api/workout/checkin", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "snapshot": _SNAPSHOT,
                "phase_name": "Recovery Week 1",
                "event": {"type": "long_rest", "exercise": "Bench Press", "prescribed_rest": 90, "seconds": 400}})
        assert "Current training phase: Recovery Week 1" in _ai_call_kwargs(mock_client)["system"][0]["text"]

    def test_workout_page_sends_the_selected_phase(self, client, profile, phased_plan):
        html = client.get("/workout/today").data.decode()
        assert "function coachPhaseName" in html
        assert html.count("phase_name: coachPhaseName()") == 2  # chat and check-in requests


class TestNextWorkoutInPhase:
    """Within a phase, a workout that was skipped comes up before the rotation
    repeats (2026-10-26: a recovery week went Push, Legs, Push and never Pull)."""

    def _log(self, application, profile_id, history):
        """history: [(phase_name, workout_name), ...] oldest first, one per day."""
        with application.app_context():
            ids = {w.workout_name: w.id for w in PlannedWorkout.query.all()}
            for i, (phase_name, workout_name) in enumerate(history):
                db.session.add(WorkoutSession(
                    user_id=profile_id, planned_workout_id=ids[workout_name],
                    date=date.today() - timedelta(days=len(history) - i),
                    status="completed", phase_name=phase_name,
                ))
            db.session.commit()

    def _next(self, application, profile_id):
        with application.app_context():
            plan = flask_app.get_active_plan(profile_id)
            return flask_app.get_next_workout(profile_id, plan).workout_name

    def test_skipped_workout_comes_up_before_the_rotation_repeats(self, application, profile, phased_plan):
        foundation = [("Foundation", w) for w in ["Upper Body", "Lower Body", "Conditioning"] * 3]
        self._log(application, profile, foundation + [
            ("Recovery Week 1", "Upper Body"),
            ("Recovery Week 1", "Conditioning"),  # Lower Body skipped
        ])
        assert self._next(application, profile) == "Lower Body"

    def test_skipped_workout_still_comes_up_after_a_repeat(self, application, profile, phased_plan):
        self._log(application, profile, [
            ("Foundation", "Upper Body"),
            ("Foundation", "Conditioning"),
            ("Foundation", "Upper Body"),
            ("Foundation", "Conditioning"),
        ])
        assert self._next(application, profile) == "Lower Body"

    def test_rotation_without_skips_is_unchanged(self, application, profile, phased_plan):
        self._log(application, profile, [
            ("Foundation", "Conditioning"),
            ("Foundation", "Upper Body"),
            ("Foundation", "Lower Body"),
            ("Foundation", "Conditioning"),
        ])
        assert self._next(application, profile) == "Upper Body"

    def test_new_phase_continues_the_rotation(self, application, profile, phased_plan):
        # 2026-11-27: Build ended with PUSH and Recovery Week 2 started with PUSH
        # again. A new phase picks up after the last workout of the previous one.
        self._log(application, profile,
                  [("Foundation", w) for w in ["Lower Body", "Conditioning", "Upper Body"] * 3])
        assert self._next(application, profile) == "Lower Body"
        with application.app_context():
            pos = flask_app.get_plan_position(profile, flask_app.get_active_plan(profile))
        assert (pos["phase_name"], pos["workout_in_phase"]) == ("Recovery Week 1", 1)

    def test_first_workout_of_a_plan_is_the_first_in_order(self, application, profile, phased_plan):
        assert self._next(application, profile) == "Upper Body"


class TestAddExerciseDuringWorkout:
    """The workout page can add an exercise that isn't in the plan (2026-11-27)."""

    def _form(self, upper_body, resume_id=""):
        return MultiDict([
            ("overall_feeling", "4"), ("session_notes", ""),
            ("planned_workout_id", str(upper_body)), ("resume_session_id", str(resume_id)),
            ("exercise_name", "Bench Press"), ("set_number", "1"), ("weight", "135"),
            ("reps", "10"), ("rpe", "7"), ("set_notes", ""),
            ("exercise_name", "Face Pulls"), ("set_number", "1"), ("weight", "30"),
            ("reps", "15"), ("rpe", ""), ("set_notes", ""),
            ("exercise_name", "Face Pulls"), ("set_number", "2"), ("weight", "30"),
            ("reps", "12"), ("rpe", "8"), ("set_notes", "burn"),
        ])

    def test_workout_page_has_add_exercise_controls(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'id="addExerciseButton"' in html
        assert 'id="addedExerciseTemplate"' in html
        assert 'id="addedExercises"' in html
        assert 'data-added="true"' in html

    def test_log_saves_an_added_exercise(self, client, application, profile, upper_body):
        client.post("/workout/log", data=self._form(upper_body))
        with application.app_context():
            sets = LoggedSet.query.filter_by(exercise_name="Face Pulls").order_by(LoggedSet.set_number).all()
            assert [(s.weight_lbs, s.reps_completed, s.rpe) for s in sets] == [(30, 15, None), (30, 12, 8)]

    def test_resume_keeps_an_added_exercise(self, client, application, profile, upper_body):
        client.post("/workout/pause", data=self._form(upper_body))
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        html = client.get(f"/workout/resume/{ws_id}").data.decode()
        block = html.split('id="addedExercises"', 1)[1]
        assert 'data-exercise-name="Face Pulls"' in block
        assert 'value="Face Pulls"' in block
        assert 'value="burn"' in block
        assert 'data-exercise-name="Bench Press"' not in block

    def test_last_performance_api(self, client, application, profile, upper_body):
        log_session(application, profile, upper_body, [("Face Pulls", 2)], delta_days=3)
        r = client.get("/api/workout/last-performance?name=Face%20Pulls")
        assert r.status_code == 200
        body = r.get_json()
        assert body["last"]["sets"]["1"]["weight"] == 135.0
        assert body["last"]["sets"]["2"]["reps"] == 10
        assert len(body["recent"]) == 1

    def test_last_performance_api_with_no_history(self, client, profile):
        assert client.get("/api/workout/last-performance?name=Nope").get_json() == {"last": None, "recent": [], "prefill": None}

    def test_last_performance_api_is_per_user(self, client, application, profile, upper_body):
        with application.app_context():
            other = UserProfile(name="Other", age=30, sex="Female", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        log_session(application, other_id, upper_body, [("Face Pulls", 1)])
        assert client.get("/api/workout/last-performance?name=Face%20Pulls").get_json()["last"] is None

    def test_last_performance_api_needs_a_name(self, client, profile):
        assert client.get("/api/workout/last-performance").status_code == 400

    def test_last_performance_api_needs_login(self, application, profile):
        r = application.test_client().get("/api/workout/last-performance?name=Squats")
        assert r.status_code in (302, 401)

    def test_trainer_sees_which_exercises_were_added(self):
        import ai
        text = ai.format_live_snapshot({"exercises": [
            {"name": "Bench Press", "sets": [{"weight": "135", "reps": "10"}]},
            {"name": "Face Pulls", "added": True, "sets": [{"weight": "30", "reps": "15"}]},
        ]})
        assert "Bench Press: set 1" in text
        assert "Face Pulls (added during this workout): set 1" in text

    def test_coach_snapshot_sends_added_flag(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert "added: block.dataset.added === 'true'" in html.split("function coachSnapshot", 1)[1]

    def test_autosave_restores_added_exercises(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        autosave = html.split('const WORKOUT_DRAFT', 1)[1]
        assert "added: block.dataset.added === 'true'" in autosave
        assert "addExerciseBlock(ex.name" in autosave


CLEAR_DRAFT_MARKER = "fitlocal-clear-workout-draft"


class TestWorkoutAutosave:
    """The workout page keeps an unsaved draft in localStorage; the server tells
    the browser to clear it only after a log or pause has actually been saved."""

    def _form(self, application, upper_body):
        return TestTrainerChatWorkoutFlow()._form(application, upper_body)

    def test_workout_page_has_autosave_with_per_user_key(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'id="draftBanner"' in html
        assert f'"fitlocal.workoutDraft.{profile}"' in html
        assert CLEAR_DRAFT_MARKER not in html

    def test_logging_clears_the_draft_once(self, client, application, profile, upper_body):
        r = client.post("/workout/log", data=self._form(application, upper_body))
        assert CLEAR_DRAFT_MARKER in r.data.decode()
        assert CLEAR_DRAFT_MARKER not in client.get("/history").data.decode()

    def test_pausing_clears_the_draft_on_the_next_page(self, client, application, profile, upper_body):
        r = client.post("/workout/pause", data=self._form(application, upper_body), follow_redirects=True)
        assert CLEAR_DRAFT_MARKER in r.data.decode()
        assert CLEAR_DRAFT_MARKER not in client.get("/").data.decode()

    def test_chat_transcript_endpoint(self, client, application, profile, upper_body):
        _add_chat_messages(application, profile)
        r = client.get(f"/api/workout/chat?key={CHAT_KEY}")
        assert r.status_code == 200
        body = r.get_json()
        assert [(m["role"], m["kind"], m["content"]) for m in body["messages"]] == [
            ("user", "chat", "Is 135 too light?"), ("assistant", "chat", "Go up to 145 next set.")]
        assert body["usage"]["messages"] == 1

    def test_chat_transcript_is_per_user(self, client, application, profile, upper_body):
        with application.app_context():
            other = UserProfile(name="Other", age=30, sex="Female", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        _add_chat_messages(application, other_id)
        assert client.get(f"/api/workout/chat?key={CHAT_KEY}").get_json()["messages"] == []

    def test_chat_transcript_rejects_bad_key(self, client, profile):
        assert client.get("/api/workout/chat?key=nope").status_code == 400

    def test_chat_transcript_needs_login(self, application, profile):
        # Its own test: the application fixture keeps one app context open, and
        # Flask-Login caches the logged-in user on it, so a request from the
        # logged-in `client` earlier in the same test would leak into this one.
        assert application.test_client().get(f"/api/workout/chat?key={CHAT_KEY}").status_code in (302, 401)


class TestAIUsageTracking:
    def test_plan_generation_records_usage(self, client, application, profile):
        with patch("ai.get_client", return_value=_mock_ai_client(_MOCK_PLAN)):
            client.post("/generate-plan/generate")
        with application.app_context():
            usage = AIUsage.query.one()
            assert (usage.feature, usage.model) == ("plan", "claude-opus-5-5")
            assert usage.cost_usd == pytest.approx(1000 * 4 / 1e6 + 200 * 20 / 1e6)

    def test_review_records_usage(self, client, application, profile, active_plan, upper_body):
        log_session(application, profile, upper_body, [("Bench Press", 1)])
        with patch("ai.get_client", return_value=_mock_ai_client(_MOCK_REVIEW)):
            client.post("/review/generate", data={"range": "plan"})
        with application.app_context():
            assert AIUsage.query.one().feature == "review"

    def test_settings_shows_this_months_usage(self, client, application, profile):
        with application.app_context():
            old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=40)
            db.session.add_all([
                AIUsage(user_id=profile, feature="chat", model="claude-sonnet-5-5", cost_usd=0.50),
                AIUsage(user_id=profile, feature="plan", model="claude-opus-5-5", cost_usd=0.25),
                AIUsage(user_id=profile, feature="plan", model="claude-opus-5-5", cost_usd=9.99, created_at=old),
            ])
            db.session.commit()
        html = client.get("/settings").data.decode()
        assert "$0.75" in html
        assert "Trainer chat" in html
        assert "$9.99" not in html
        assert 'name="budget" value="1.00"' in html

    def test_update_budget(self, client, application, profile):
        client.post("/settings/ai-budget", data={"budget": "2.50"})
        with application.app_context():
            assert UserProfile.query.get(profile).ai_budget_per_workout == pytest.approx(2.5)

    def test_rejects_invalid_budget(self, client, application, profile):
        r = client.post("/settings/ai-budget", data={"budget": "-1"}, follow_redirects=True)
        assert "Budget must be" in r.data.decode()
        with application.app_context():
            assert UserProfile.query.get(profile).ai_budget_per_workout == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Stored UTC timestamps are shown in the viewer's local time
# ---------------------------------------------------------------------------

class TestLocalTimes:
    """created_at columns hold naive UTC. Templates emit them via the local_time
    filter as <time datetime="...Z">, which base.html converts in the browser."""

    def test_filter_marks_naive_datetime_as_utc(self, application):
        from datetime import datetime
        out = str(flask_app.local_time(datetime(2026, 9, 30, 0, 23), "datetime"))
        assert 'class="local-time"' in out
        assert 'datetime="2026-09-30T00:23:00Z"' in out
        assert 'data-format="datetime"' in out
        assert "September 30, 2026 at 12:23 AM UTC" in out  # no-JS fallback

    def test_filter_accepts_aware_utc_datetime(self, application):
        from datetime import datetime, timezone
        out = str(flask_app.local_time(datetime(2026, 9, 30, 0, 23, tzinfo=timezone.utc), "date"))
        assert 'datetime="2026-09-30T00:23:00Z"' in out
        assert 'data-format="date"' in out
        assert "Sep 30, 2026" in out

    def test_filter_handles_none(self, application):
        assert str(flask_app.local_time(None)) == ""

    def test_base_template_converts_local_times(self, client, profile):
        html = client.get("/review").data.decode()
        assert "document.querySelectorAll('time.local-time')" in html

    def _add_review(self, application, profile):
        from datetime import datetime
        with application.app_context():
            db.session.add(AIReview(user_id=profile, review_text="x",
                                    suggestions_json=json.dumps(_MOCK_REVIEW),
                                    data_summary=json.dumps({"sessions_count": 1, "range": "plan"}),
                                    created_at=datetime(2026, 9, 30, 0, 23)))
            db.session.commit()

    def test_review_page_last_review_time_is_local(self, client, application, profile):
        self._add_review(application, profile)
        html = client.get("/review").data.decode()
        assert '<time class="local-time" datetime="2026-09-30T00:23:00Z" data-format="datetime">' in html

    def test_generate_plan_last_review_date_is_local(self, client, application, profile):
        self._add_review(application, profile)
        html = client.get("/generate-plan").data.decode()
        assert '<time class="local-time" datetime="2026-09-30T00:23:00Z" data-format="date">' in html

    def test_plan_history_created_at_fallback_is_local(self, client, application, profile):
        from datetime import datetime
        with application.app_context():
            db.session.add(WorkoutPlan(user_id=profile, name="Old", description="", days_per_week=3,
                                       plan_json="{}", status="inactive", total_weeks=12,
                                       start_date=None, created_at=datetime(2026, 9, 30, 0, 23)))
            db.session.commit()
        html = client.get("/plan/history").data.decode()
        assert '<time class="local-time" datetime="2026-09-30T00:23:00Z" data-format="date">' in html


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

class TestExport:
    def test_export_page_loads(self, client, profile):
        r = client.get("/export")
        assert r.status_code == 200

    def test_export_xlsx_download(self, client, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            pw_id = pw.id
        log_session(application, profile, pw_id, [("Bench Press", 3)])

        r = client.get("/export/download")
        assert r.status_code == 200
        assert "spreadsheetml" in r.content_type or "officedocument" in r.content_type


# ---------------------------------------------------------------------------
# Settings / Plan view
# ---------------------------------------------------------------------------

class TestMiscRoutes:
    def test_settings_loads(self, client, profile):
        r = client.get("/settings")
        assert r.status_code == 200

    def test_plan_view_loads(self, client, profile, active_plan):
        r = client.get("/plan")
        assert r.status_code == 200
        assert b"Test Plan" in r.data

    def test_plan_view_no_plan(self, client, profile):
        r = client.get("/plan")
        assert r.status_code in (200, 302)

    def test_calendar_loads(self, client, profile):
        r = client.get("/calendar")
        assert r.status_code == 200

    def test_nutrition_loads(self, client, profile, active_plan):
        r = client.get("/nutrition")
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Mini calendar
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Reactivating a previous plan
# ---------------------------------------------------------------------------

def _make_plan(profile_id, name, status, workout_days, start_date=None):
    """Create a WorkoutPlan (+ PlannedWorkouts/Exercises) and return its id.

    Name-agnostic: workout_days drives both the plan_json and the
    PlannedWorkout rows, so tests never assume a particular workout name.
    """
    plan_data = {
        "plan_name": name, "description": name + " desc",
        "days_per_week": len(workout_days), "total_weeks": 12,
        "phases": [],
        "workouts": [
            {"day": d, "name": d + " Session", "exercises": [
                {"name": "Bench Press", "type": "main", "sets": 3, "reps": "8-10",
                 "rest_seconds": 90, "notes": "", "form_cues": ""},
            ]}
            for d in workout_days
        ],
    }
    plan = WorkoutPlan(
        user_id=profile_id, name=name, description=name + " desc",
        days_per_week=len(workout_days), plan_json=json.dumps(plan_data),
        status=status, total_weeks=12, current_week=1,
        start_date=start_date or (date.today() - timedelta(days=200)),
    )
    db.session.add(plan)
    db.session.flush()
    for i, d in enumerate(workout_days):
        pw = PlannedWorkout(
            plan_id=plan.id, day_of_week=d,
            workout_name=d + " Session", order_index=i,
        )
        db.session.add(pw)
        db.session.flush()
        db.session.add(PlannedExercise(
            planned_workout_id=pw.id, exercise_name="Bench Press",
            sets_prescribed=3, reps_prescribed="8-10", rest_seconds=90,
            exercise_type="main", order_index=0,
        ))
    db.session.commit()
    return plan.id


@pytest.fixture
def two_plans(application, profile):
    """An active plan and an older inactive plan for the same user.

    Returns (active_plan_id, inactive_plan_id).
    """
    with application.app_context():
        old_id = _make_plan(profile, "Old Plan", "inactive", ["Workout A", "Workout B"])
        new_id = _make_plan(profile, "Current Plan", "active",
                            ["Workout A", "Workout B", "Workout C"])
        return new_id, old_id


class TestReactivatePlan:
    def test_reactivate_promotes_old_plan_and_demotes_current(self, client, application, two_plans):
        active_id, inactive_id = two_plans
        r = client.post("/plan/%d/reactivate" % inactive_id, follow_redirects=True)
        assert r.status_code == 200
        with application.app_context():
            assert WorkoutPlan.query.get(inactive_id).status == "active"
            assert WorkoutPlan.query.get(active_id).status == "inactive"

    def test_reactivate_resets_start_date_to_today(self, client, application, two_plans):
        _, inactive_id = two_plans
        client.post("/plan/%d/reactivate" % inactive_id, follow_redirects=True)
        with application.app_context():
            assert WorkoutPlan.query.get(inactive_id).start_date == date.today()

    def test_reactivate_leaves_pending_plan_untouched(self, client, application, profile, two_plans):
        _, inactive_id = two_plans
        with application.app_context():
            pending_id = _make_plan(profile, "Pending Plan", "pending", ["Workout A"])
        client.post("/plan/%d/reactivate" % inactive_id, follow_redirects=True)
        with application.app_context():
            assert WorkoutPlan.query.get(pending_id).status == "pending"

    def test_cannot_reactivate_a_pending_plan(self, client, application, profile, two_plans):
        active_id, _ = two_plans
        with application.app_context():
            pending_id = _make_plan(profile, "Pending Plan", "pending", ["Workout A"])
        client.post("/plan/%d/reactivate" % pending_id, follow_redirects=True)
        with application.app_context():
            assert WorkoutPlan.query.get(pending_id).status == "pending"
            assert WorkoutPlan.query.get(active_id).status == "active"

    def test_reactivating_the_active_plan_is_a_noop(self, client, application, two_plans):
        active_id, _ = two_plans
        client.post("/plan/%d/reactivate" % active_id, follow_redirects=True)
        with application.app_context():
            assert WorkoutPlan.query.get(active_id).status == "active"

    def test_reactivate_rejects_another_users_plan(self, client, application, two_plans):
        """A plan belonging to a different profile must not be reactivatable.

        two_plans is required so the caller actually has a profile and an
        active plan of their own -- without it the route short-circuits on
        `if not profile` and the ownership check is never reached.
        """
        caller_active_id, _ = two_plans
        with application.app_context():
            other_acc = Account(email="other@example.com", password_hash="x", email_claimed=True)
            db.session.add(other_acc)
            db.session.flush()
            other = UserProfile(
                account_id=other_acc.id, name="Other", age=40, sex="Female",
                fitness_level="Beginner", goals="Get fit",
            )
            db.session.add(other)
            db.session.flush()
            foreign_id = _make_plan(other.id, "Foreign Plan", "inactive", ["Workout A"])
        r = client.post("/plan/%d/reactivate" % foreign_id, follow_redirects=True)
        assert r.status_code in (200, 302, 404)
        with application.app_context():
            # The foreign plan stays inactive AND the caller's own active plan
            # must not be demoted as a side effect.
            assert WorkoutPlan.query.get(foreign_id).status == "inactive"
            assert WorkoutPlan.query.get(caller_active_id).status == "active"

    def test_reactivate_missing_plan_404s(self, client, profile):
        r = client.post("/plan/999999/reactivate")
        assert r.status_code == 404

    def test_reactivate_requires_login(self, application, two_plans):
        _, inactive_id = two_plans
        anon = application.test_client()
        r = anon.post("/plan/%d/reactivate" % inactive_id)
        assert r.status_code == 302
        with application.app_context():
            assert WorkoutPlan.query.get(inactive_id).status == "inactive"

    def test_reactivate_blocked_while_a_session_is_paused(self, client, application, profile, two_plans):
        """A paused session hijacks /workout/today, so reactivation must be
        blocked until it is resolved rather than silently switching plans."""
        active_id, inactive_id = two_plans
        with application.app_context():
            pw = (PlannedWorkout.query.filter_by(plan_id=active_id)
                  .order_by(PlannedWorkout.order_index).first())
            db.session.add(WorkoutSession(
                user_id=profile, planned_workout_id=pw.id, date=date.today(),
                status="paused",
            ))
            db.session.commit()
        client.post("/plan/%d/reactivate" % inactive_id, follow_redirects=True)
        with application.app_context():
            assert WorkoutPlan.query.get(inactive_id).status == "inactive"
            assert WorkoutPlan.query.get(active_id).status == "active"

    def test_position_resumes_from_the_reactivated_plans_own_history(
        self, client, application, profile, two_plans
    ):
        """Sessions logged under the old plan still drive its position, so
        reactivating resumes where that plan left off."""
        active_id, inactive_id = two_plans
        with application.app_context():
            old_workouts = (PlannedWorkout.query.filter_by(plan_id=inactive_id)
                            .order_by(PlannedWorkout.order_index).all())
            first_id, second_id = old_workouts[0].id, old_workouts[1].id
        log_session(application, profile, first_id, [("Bench Press", 3)])

        client.post("/plan/%d/reactivate" % inactive_id, follow_redirects=True)

        with application.app_context():
            from app import get_active_plan, get_next_workout
            plan = get_active_plan(profile)
            assert plan.id == inactive_id
            nxt = get_next_workout(profile, plan)
            assert nxt.id == second_id

    def test_plan_history_offers_a_reactivate_control(self, client, two_plans):
        r = client.get("/plan/history")
        assert r.status_code == 200
        assert b"reactivate" in r.data.lower()


# ---------------------------------------------------------------------------
# Test runs must never open the real database (instance/fitlocal.db)
# ---------------------------------------------------------------------------

import subprocess
import sys
import textwrap

_APP_DIR = os.path.dirname(os.path.abspath(__file__))

# Runs in a subprocess: makes any sqlite connection to the real database fail,
# then executes the given code. Prints "ok" if nothing tried to open it.
_REAL_DB_GUARD = textwrap.dedent('''
    import os, sys, sqlite3
    app_dir = sys.argv[1]
    real_db = os.path.normcase(os.path.abspath(os.path.join(app_dir, "instance", "fitlocal.db")))

    def guard(orig):
        def connect(database, *args, **kwargs):
            path = str(database)
            if path.startswith("file:"):
                path = path[len("file:"):].split("?")[0]
            if path != ":memory:" and os.path.normcase(os.path.abspath(path)) == real_db:
                raise RuntimeError("opened the real database: " + path)
            return orig(database, *args, **kwargs)
        return connect

    sqlite3.connect = guard(sqlite3.connect)
    sqlite3.dbapi2.connect = guard(sqlite3.dbapi2.connect)
    sys.path.insert(0, app_dir)
    os.chdir(app_dir)
''')


def _run_isolated(code, env_overrides=None):
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(env_overrides or {})
    return subprocess.run(
        [sys.executable, "-c", _REAL_DB_GUARD + textwrap.dedent(code), _APP_DIR],
        capture_output=True, text=True, env=env, timeout=120,
    )


class TestRequirements:
    def test_anthropic_pin_matches_python_version(self):
        """anthropic 1.x needs Python 3.10+; Opalstack runs 3.9, which gets the last 0.x."""
        from packaging.requirements import Requirement
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
        with open(path, encoding="utf-8") as f:
            reqs = [Requirement(line) for line in f
                    if line.strip() and not line.startswith("#") and Requirement(line).name == "anthropic"]
        chosen = {
            py: [str(r.specifier) for r in reqs
                 if r.marker is None or r.marker.evaluate({"python_version": py})]
            for py in ("3.9", "3.10", "3.14")
        }
        assert chosen == {"3.9": ["==0.125.0"], "3.10": ["==1.17.0"], "3.14": ["==1.17.0"]}


class TestGunicornConfig:
    """Opalstack's 512 MB plan kills every process on the account when it's
    exceeded; each extra gunicorn worker costs ~110 MB."""

    def _load(self, monkeypatch, **env):
        import runpy
        for key in ("WEB_CONCURRENCY", "GUNICORN_THREADS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gunicorn.conf.py")
        return runpy.run_path(path)

    def test_defaults_to_one_worker_with_threads(self, monkeypatch):
        cfg = self._load(monkeypatch)
        assert cfg["workers"] == 1
        assert cfg["threads"] >= 4

    def test_worker_count_can_be_raised_by_env(self, monkeypatch):
        cfg = self._load(monkeypatch, WEB_CONCURRENCY="2", GUNICORN_THREADS="2")
        assert (cfg["workers"], cfg["threads"]) == (2, 2)


class TestDatabaseIsolation:
    def test_importing_tests_module_never_opens_real_db(self):
        result = _run_isolated('''
            import tests
            print("ok")
        ''')
        assert result.returncode == 0, result.stderr[-2000:]
        assert "ok" in result.stdout

    def test_migrate_uses_given_db_path(self, tmp_path):
        import migrate
        db_file = tmp_path / "old.db"
        engine = sa.create_engine(f"sqlite:///{db_file}")
        db.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(sa.text("ALTER TABLE exercise_library DROP COLUMN video_url"))
        engine.dispose()

        migrate.migrate(str(db_file))

        engine = sa.create_engine(f"sqlite:///{db_file}")
        cols = [c["name"] for c in sa.inspect(engine).get_columns("exercise_library")]
        engine.dispose()
        assert "video_url" in cols

    def test_app_startup_migrates_the_configured_db(self, tmp_path):
        db_file = tmp_path / "configured.db"
        result = _run_isolated('''
            import json, migrate
            calls = []
            migrate.migrate = lambda *a, **k: calls.append([list(a), k])
            import app
            print("CALLS=" + json.dumps(calls))
        ''', {"DATABASE_URL": f"sqlite:///{db_file}"})
        assert result.returncode == 0, result.stderr[-2000:]
        calls = json.loads(result.stdout.split("CALLS=")[1])
        assert len(calls) == 1
        args, kwargs = calls[0]
        called_path = (args + list(kwargs.values()))[0]
        assert os.path.normcase(os.path.abspath(called_path)) == os.path.normcase(str(db_file))

    def test_app_startup_skips_file_migration_for_in_memory_db(self):
        result = _run_isolated('''
            import json, migrate
            calls = []
            migrate.migrate = lambda *a, **k: calls.append([list(a), k])
            import app
            print("CALLS=" + json.dumps(calls))
        ''', {"DATABASE_URL": "sqlite:///:memory:"})
        assert result.returncode == 0, result.stderr[-2000:]
        assert json.loads(result.stdout.split("CALLS=")[1]) == []


# ---------------------------------------------------------------------------
# Coach history lookups: read-only tools the trainer chat can call
# ---------------------------------------------------------------------------

def _history_session(application, profile_id, planned_workout_id, start_utc, sets=(("Pull-Ups", 2),),
                     status="completed", chat_key=None, notes="Felt strong"):
    """Insert a WorkoutSession that started at start_utc (naive UTC) with simple sets."""
    with application.app_context():
        ws = WorkoutSession(
            user_id=profile_id, planned_workout_id=planned_workout_id,
            date=start_utc.date(), start_time=start_utc,
            end_time=start_utc + timedelta(minutes=55), elapsed_seconds=55 * 60,
            overall_feeling=4, session_notes=notes, status=status, chat_key=chat_key,
        )
        db.session.add(ws)
        db.session.flush()
        for name, count in sets:
            for n in range(1, count + 1):
                db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=n,
                                         weight_lbs=None if name == "Pull-Ups" else 135.0,
                                         reps_completed=8, rpe=8))
        db.session.commit()
        return ws.id


def _other_user_session(application, start_utc):
    """A second account + profile + plan with one session, to check isolation."""
    with application.app_context():
        acc = Account(email="other@example.com", password_hash="x", email_claimed=True)
        db.session.add(acc)
        db.session.flush()
        p = UserProfile(account_id=acc.id, name="Other", age=30, sex="Female",
                        fitness_level="Beginner", goals="Run")
        db.session.add(p)
        db.session.flush()
        plan = WorkoutPlan(user_id=p.id, name="Other Plan", days_per_week=1,
                           plan_json="{}", status="active")
        db.session.add(plan)
        db.session.flush()
        pw = PlannedWorkout(plan_id=plan.id, day_of_week="Workout A",
                            workout_name="Upper Body Secret", order_index=0)
        db.session.add(pw)
        db.session.commit()
        profile_id, pw_id = p.id, pw.id
    return _history_session(application, profile_id, pw_id, start_utc, notes="other user's notes")


def _tool_use_message(*calls, model="claude-sonnet-5-5"):
    """A fake response that asks to run tools: calls are (id, name, input)."""
    blocks = [MagicMock(type="thinking", thinking="")]
    for call_id, name, tool_input in calls:
        block = MagicMock(type="tool_use", id=call_id, input=tool_input)
        block.name = name  # MagicMock(name=...) names the mock instead
        blocks.append(block)
    return MagicMock(content=blocks, stop_reason="tool_use", model=model, usage=_mock_usage())


def _mock_sequence_client(*messages):
    """Mock client whose successive stream calls return each message in turn."""
    client = MagicMock()
    stream = client.beta.messages.stream.return_value.__enter__.return_value
    stream.get_final_message.side_effect = list(messages)
    return client


def _all_call_kwargs(mock_client):
    return [c.kwargs for c in mock_client.beta.messages.stream.call_args_list]


def _tool_results(request_kwargs):
    """The tool_result blocks in the last user turn of a request."""
    last = request_kwargs["messages"][-1]
    return [b for b in last["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]


class TestCoachHistoryTools:
    def _tools(self, profile_id, time_zone="America/Chicago", chat_key=None):
        import coach_tools
        return coach_tools.HistoryTools(profile_id, time_zone=time_zone, exclude_chat_key=chat_key)

    def _run(self, application, tools, name, tool_input):
        with application.app_context():
            return json.loads(tools.run(name, tool_input))

    def test_definitions_are_strict_lookups_plus_email(self, application, profile):
        names = {d["name"] for d in self._tools(profile).definitions}
        assert names == {"list_past_workouts", "get_workout_details", "get_exercise_history", "send_email"}
        for d in self._tools(profile).definitions:
            assert d["strict"] is True
            assert d["input_schema"]["additionalProperties"] is False

    def test_lists_newest_first_with_local_times(self, application, profile, upper_body):
        # 13:30 UTC in July is 8:30 AM CDT; 19:05 UTC in January is 1:05 PM CST.
        _history_session(application, profile, upper_body, datetime(2026, 1, 15, 19, 5))
        _history_session(application, profile, upper_body, datetime(2026, 7, 15, 13, 30))
        out = self._run(application, self._tools(profile), "list_past_workouts", {})
        assert out["time_zone"] == "America/Chicago"
        first, second = out["workouts"]
        assert (first["date"], first["start_time"], first["end_time"]) == ("2026-07-15", "8:30 AM", "9:25 AM")
        assert (second["date"], second["start_time"]) == ("2026-01-15", "1:05 PM")
        assert first["weekday"] == "Wednesday"
        assert first["workout_name"] == "Upper Body"
        assert first["plan_name"] == "Test Plan"
        assert first["duration_minutes"] == 55
        assert first["exercises"] == ["Pull-Ups"]
        assert first["notes"] == "Felt strong"
        assert isinstance(first["days_ago"], int)

    def test_workout_name_filter_and_limit(self, application, profile, active_plan, upper_body):
        with application.app_context():
            lower = PlannedWorkout.query.filter_by(workout_name="Lower Body").first().id
        _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0))
        _history_session(application, profile, upper_body, datetime(2026, 7, 3, 13, 0))
        _history_session(application, profile, lower, datetime(2026, 7, 5, 13, 0), sets=(("Squats", 1),))
        out = self._run(application, self._tools(profile), "list_past_workouts",
                        {"workout_name": "UPPER", "limit": 1})
        assert [w["date"] for w in out["workouts"]] == ["2026-07-03"]
        assert out["more_available"] is True
        by_exercise = self._run(application, self._tools(profile), "list_past_workouts",
                                {"exercise_name": "squat"})
        assert [w["workout_name"] for w in by_exercise["workouts"]] == ["Lower Body"]

    def test_date_range_filter(self, application, profile, upper_body):
        _history_session(application, profile, upper_body, datetime(2026, 6, 1, 13, 0))
        _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0))
        out = self._run(application, self._tools(profile), "list_past_workouts",
                        {"date_from": "2026-06-15", "date_to": "2026-07-31"})
        assert [w["date"] for w in out["workouts"]] == ["2026-07-01"]

    def test_bad_date_is_an_input_error(self, application, profile):
        with application.app_context():
            with pytest.raises(ValueError):
                self._tools(profile).run("list_past_workouts", {"date_from": "last tuesday"})

    def test_never_returns_another_users_sessions(self, application, profile, upper_body):
        mine = _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0))
        theirs = _other_user_session(application, datetime(2026, 7, 2, 13, 0))
        tools = self._tools(profile)
        out = self._run(application, tools, "list_past_workouts", {})
        assert [w["session_id"] for w in out["workouts"]] == [mine]
        history = self._run(application, tools, "get_exercise_history", {"exercise_name": "pull"})
        assert [h["session_id"] for h in history["sessions"]] == [mine]
        with application.app_context():
            with pytest.raises(ValueError):
                tools.run("get_workout_details", {"session_id": theirs})

    def test_excludes_the_workout_in_progress(self, application, profile, upper_body):
        _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0))
        _history_session(application, profile, upper_body, datetime(2026, 7, 2, 13, 0),
                         status="paused", chat_key=CHAT_KEY)
        out = self._run(application, self._tools(profile, chat_key=CHAT_KEY), "list_past_workouts", {})
        assert [w["date"] for w in out["workouts"]] == ["2026-07-01"]

    def test_workout_details_lists_sets(self, application, profile, upper_body):
        sid = _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0),
                               sets=(("Bench Press", 2), ("Pull-Ups", 1)))
        out = self._run(application, self._tools(profile), "get_workout_details", {"session_id": sid})
        assert out["start_time"] == "8:00 AM"
        assert out["feeling"] == 4
        assert out["notes"] == "Felt strong"
        assert out["exercises"] == [
            {"name": "Bench Press", "sets": ["135 lbs x 8 reps, RPE 8", "135 lbs x 8 reps, RPE 8"]},
            {"name": "Pull-Ups", "sets": ["bodyweight x 8 reps, RPE 8"]},
        ]

    def test_exercise_history_matches_names_loosely(self, application, profile, upper_body):
        _history_session(application, profile, upper_body, datetime(2026, 7, 1, 13, 0),
                         sets=(("Bench Press", 2),))
        _history_session(application, profile, upper_body, datetime(2026, 7, 8, 13, 0),
                         sets=(("Incline Bench Press", 1),))
        out = self._run(application, self._tools(profile), "get_exercise_history", {"exercise_name": "bench"})
        newest, oldest = out["sessions"]
        assert newest["exercise"] == "Incline Bench Press"
        assert oldest["sets"] == ["135 lbs x 8 reps, RPE 8", "135 lbs x 8 reps, RPE 8"]
        assert oldest["volume"] == 135 * 8 * 2
        assert oldest["avg_rpe"] == 8

    def test_unknown_time_zone_falls_back_to_utc(self, application, profile, upper_body):
        _history_session(application, profile, upper_body, datetime(2026, 7, 15, 13, 30))
        out = self._run(application, self._tools(profile, time_zone="Mars/Olympus"), "list_past_workouts", {})
        assert out["time_zone"] == "UTC"
        assert out["workouts"][0]["start_time"] == "1:30 PM"

    def test_unknown_tool_is_an_input_error(self, application, profile):
        with application.app_context():
            with pytest.raises(ValueError):
                self._tools(profile).run("drop_tables", {})


class TestTrainerToolLoop:
    def _ctx(self, application, upper_body):
        with application.app_context():
            return flask_app.build_trainer_context(
                UserProfile.query.first(), PlannedWorkout.query.get(upper_body))

    def _lookups(self, results=None, error=None):
        lookups = MagicMock()
        lookups.definitions = [{"name": "list_past_workouts", "description": "d", "strict": True,
                                "input_schema": {"type": "object", "properties": {},
                                                 "additionalProperties": False}}]
        if error:
            lookups.run.side_effect = error
        else:
            lookups.run.return_value = results or '{"workouts": []}'
        return lookups

    def test_runs_a_tool_and_sends_the_result_back(self, application, profile, upper_body):
        import ai
        mock_client = _mock_sequence_client(
            _tool_use_message(("toolu_1", "list_past_workouts", {"workout_name": "pull"})),
            _mock_ai_message("Your last pull day started at 8:30 AM.", model="claude-sonnet-5-5"),
        )
        lookups = self._lookups('{"workouts": [{"start_time": "8:30 AM"}]}')
        seen = []
        ctx = self._ctx(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                reply = ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                             [{"role": "user", "content": "When was my last pull workout?"}],
                                             on_usage=lambda model, usage: seen.append(model), history=lookups)
        assert reply == "Your last pull day started at 8:30 AM."
        lookups.run.assert_called_once_with("list_past_workouts", {"workout_name": "pull"})
        first, second = _all_call_kwargs(mock_client)
        assert first["tools"] == lookups.definitions == second["tools"]
        assert len(first["messages"]) == 1  # each round sends a new list; the first request is unchanged
        assistant = second["messages"][-2]
        assert assistant["role"] == "assistant"
        assert [b.type for b in assistant["content"]] == ["thinking", "tool_use"]  # replayed unchanged
        (result,) = _tool_results(second)
        assert result["tool_use_id"] == "toolu_1"
        assert "8:30 AM" in result["content"]
        assert not result.get("is_error")
        assert seen == ["claude-sonnet-5-5", "claude-sonnet-5-5"]  # every round is counted

    def test_input_errors_go_back_as_tool_errors(self, application, profile, upper_body):
        import ai
        mock_client = _mock_sequence_client(
            _tool_use_message(("toolu_1", "get_workout_details", {"session_id": 999})),
            _mock_ai_message("I couldn't find that workout.", model="claude-sonnet-5-5"),
        )
        lookups = self._lookups(error=ValueError("No workout with id 999."))
        ctx = self._ctx(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                     [{"role": "user", "content": "Hi"}], history=lookups)
        (result,) = _tool_results(_ai_call_kwargs(mock_client))
        assert result["is_error"] is True
        assert result["content"] == "No workout with id 999."

    def test_tool_rounds_are_capped(self, application, profile, upper_body):
        import ai
        calls = [_tool_use_message((f"toolu_{i}", "list_past_workouts", {})) for i in range(10)]
        mock_client = _mock_sequence_client(*calls)
        lookups = self._lookups()
        ctx = self._ctx(application, upper_body)
        with application.app_context():
            with patch("ai.get_client", return_value=mock_client):
                reply = ai.chat_with_trainer(UserProfile.query.get(profile), ctx,
                                             [{"role": "user", "content": "Hi"}], history=lookups)
        assert reply == ""
        requests = _all_call_kwargs(mock_client)
        assert len(requests) == ai.MAX_TOOL_ROUNDS + 1
        assert lookups.run.call_count == ai.MAX_TOOL_ROUNDS
        last_turn = requests[-1]["messages"][-1]["content"]
        assert any(b.get("type") == "text" and "limit" in b["text"].lower() for b in last_turn)

    def test_chat_and_checkins_send_the_same_tools(self, application, profile, upper_body):
        """Tools come first in the prompt cache, so both must send the same list."""
        import ai
        import coach_tools
        mock_client = _mock_chat_client("ok", "PASS")
        ctx = self._ctx(application, upper_body)
        with application.app_context():
            p = UserProfile.query.get(profile)
            with patch("ai.get_client", return_value=mock_client):
                ai.chat_with_trainer(p, ctx, [{"role": "user", "content": "Hi"}],
                                     history=coach_tools.HistoryTools(p.id))
                ai.trainer_checkin(p, ctx, [{"role": "user", "content": "[Check-in]"}],
                                   history=coach_tools.HistoryTools(p.id, time_zone="Europe/Paris"))
        chat, checkin = _all_call_kwargs(mock_client)
        assert chat["tools"] == checkin["tools"] == coach_tools.TOOL_DEFINITIONS
        assert chat["system"] == checkin["system"]

    def test_system_prompt_mentions_history_lookups(self, application, profile, upper_body):
        import ai
        with application.app_context():
            text = ai._trainer_system_prompt(UserProfile.query.get(profile), self._ctx(application, upper_body))
        assert "look it up" in text
        assert "local time" in text


class TestTrainerChatHistoryRoute:
    def test_chat_answers_from_history_in_the_browsers_time_zone(self, client, application, profile, upper_body):
        _history_session(application, profile, upper_body, datetime(2026, 7, 15, 13, 30))
        mock_client = _mock_sequence_client(
            _tool_use_message(("toolu_1", "list_past_workouts", {"workout_name": "upper", "limit": 1})),
            _mock_ai_message("8:30 in the morning.", model="claude-sonnet-5-5"),
        )
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/api/workout/chat", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "time_zone": "America/Chicago",
                "message": "What time was my last upper body workout?", "snapshot": _SNAPSHOT,
            })
        assert r.status_code == 200
        assert r.get_json()["reply"] == "8:30 in the morning."
        (result,) = _tool_results(_ai_call_kwargs(mock_client))
        assert '"start_time": "8:30 AM"' in result["content"]
        with application.app_context():
            assert AIUsage.query.filter_by(chat_key=CHAT_KEY, feature="chat").count() == 2
            # Only the question and the final answer are stored, so history replays as before.
            assert [m.role for m in TrainerChatMessage.query.filter_by(chat_key=CHAT_KEY)] == ["user", "assistant"]

    def test_checkin_sends_history_tools(self, client, application, profile, upper_body):
        import coach_tools
        mock_client = _mock_chat_client("Nice work.")
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/api/workout/checkin", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "time_zone": "America/Chicago",
                "snapshot": _SNAPSHOT, "event": _set_event(135, 10, flags=("first_set",)),
            })
        assert r.get_json().get("message") == "Nice work."
        assert _ai_call_kwargs(mock_client)["tools"] == coach_tools.TOOL_DEFINITIONS

    def test_workout_page_sends_the_browsers_time_zone(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert "Intl.DateTimeFormat().resolvedOptions().timeZone" in html
        assert html.count("time_zone: coachTimeZone()") == 2  # chat and check-in requests


class TestTzdataRequirement:
    def test_tzdata_is_required_on_windows(self):
        """Windows has no system time zone database for zoneinfo."""
        from packaging.requirements import Requirement
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
        with open(path, encoding="utf-8") as f:
            reqs = [Requirement(line) for line in f if line.strip() and not line.startswith("#")]
        tz = [r for r in reqs if r.name == "tzdata"]
        assert tz and all(r.marker is None or r.marker.evaluate({"sys_platform": "win32"}) for r in tz)


# ---------------------------------------------------------------------------
# Plan generation runs in the background, so a slow Claude call can't hit the
# proxy's gateway timeout (a 504 on Opalstack after ~5 minutes)
# ---------------------------------------------------------------------------

class TestBackgroundPlanGeneration:
    def _job(self, application, profile, status="running", minutes_ago=0, seen=False):
        from models import AIJob
        with application.app_context():
            job = AIJob(user_id=profile, feature="plan", status=status, seen=seen,
                        created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
            db.session.add(job)
            db.session.commit()
            return job.id

    def test_post_returns_while_claude_is_still_working(self, client, application, profile, monkeypatch):
        """The request that starts generation must not wait for Claude."""
        import threading
        monkeypatch.setitem(application.config, "AI_JOBS_INLINE", False)
        release = threading.Event()
        mock_client = _mock_ai_client(_MOCK_PLAN)
        stream = mock_client.beta.messages.stream.return_value.__enter__.return_value
        finished = stream.get_final_message.return_value

        def slow_reply():
            assert release.wait(5), "test never released the fake Claude call"
            return finished
        stream.get_final_message.side_effect = slow_reply

        threads = []
        start = flask_app._start_background

        def record(*args):
            threads.append(start(*args))
            return threads[-1]

        with patch("ai.get_client", return_value=mock_client), \
                patch.object(flask_app, "_start_background", side_effect=record):
            r = client.post("/generate-plan/generate", data={"extra_context": "Knee rehab focus"})
            assert r.status_code == 302
            assert client.get("/generate-plan/status").get_json() == {"status": "running"}
            html = client.get("/generate-plan").data.decode()
            assert 'data-job-running="1"' in html
            assert "Plan generated" not in html

            release.set()
            assert len(threads) == 1
            threads[0].join(5)
            assert not threads[0].is_alive()

        assert client.get("/generate-plan/status").get_json() == {"status": "done"}
        html = client.get("/generate-plan").data.decode()
        assert "Plan generated! Review it below." in html
        assert 'data-job-running="1"' not in html
        # The form's inputs reached Claude from the background thread.
        assert "Knee rehab focus" in json.dumps(_ai_call_kwargs(mock_client)["messages"])
        with application.app_context():
            assert WorkoutPlan.query.filter_by(user_id=profile, status="pending").one().name == "X"

    def test_status_is_none_without_a_job(self, client, profile):
        assert client.get("/generate-plan/status").get_json() == {"status": "none"}

    def test_status_needs_login(self, application, profile):
        assert application.test_client().get("/generate-plan/status").status_code in (302, 401)

    def test_page_shows_progress_while_a_job_runs(self, client, application, profile):
        self._job(application, profile, minutes_ago=2)
        html = client.get("/generate-plan").data.decode()
        assert 'data-job-running="1"' in html
        assert "/generate-plan/status" in html
        assert "You can leave this page" in html

    def test_second_post_while_running_does_not_start_another(self, client, application, profile):
        from models import AIJob
        self._job(application, profile, minutes_ago=1)
        mock_client = _mock_ai_client(_MOCK_PLAN)
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/generate-plan/generate", follow_redirects=True)
        assert "already being generated" in r.data.decode()
        assert not mock_client.beta.messages.stream.called
        with application.app_context():
            assert AIJob.query.count() == 1

    def test_stale_running_job_is_reported_as_failed(self, client, application, profile):
        """A job left 'running' by a server restart must not block the page forever."""
        from models import AIJob
        job_id = self._job(application, profile, minutes_ago=30)
        assert client.get("/generate-plan/status").get_json() == {"status": "error"}
        html = client.get("/generate-plan").data.decode()
        assert 'data-job-running="1"' not in html
        assert "the server may have restarted" in html
        with application.app_context():
            assert db.session.get(AIJob, job_id).status == "error"
        # A new attempt is allowed.
        with patch("ai.get_client", return_value=_mock_ai_client(_MOCK_PLAN)):
            r = client.post("/generate-plan/generate", follow_redirects=True)
        assert "Plan generated! Review it below." in r.data.decode()

    def test_result_message_is_shown_once(self, client, profile):
        with patch("ai.get_client", return_value=_mock_ai_client(_MOCK_PLAN, stop_reason="refusal")):
            first = client.post("/generate-plan/generate", follow_redirects=True).data.decode()
        assert "declined" in first
        assert "declined" not in client.get("/generate-plan").data.decode()

    def test_other_users_job_does_not_show(self, client, application, profile):
        with application.app_context():
            other_acc = Account(email="other@example.com", password_hash="x", email_claimed=True)
            db.session.add(other_acc)
            db.session.commit()
            other = UserProfile(account_id=other_acc.id, name="Other", age=40, sex="Male",
                                fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        self._job(application, other_id, minutes_ago=1)
        assert client.get("/generate-plan/status").get_json() == {"status": "none"}
        assert 'data-job-running="1"' not in client.get("/generate-plan").data.decode()

    def test_deleting_account_removes_jobs(self, client, application, profile):
        from models import AIJob
        self._job(application, profile, status="done", seen=True)
        client.post("/settings/delete-account", data={"confirm_email": "test@example.com"})
        with application.app_context():
            assert AIJob.query.count() == 0



class TestRestTimers:
    """Timer buttons include 1:15, and each set row has a clock that starts the
    suggested rest, shorter in a recovery (deload) phase (2026-11-30)."""

    def test_timer_buttons_include_75_seconds_in_order(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        buttons = html[html.index('class="timer-buttons"'):]
        buttons = buttons[:buttons.index("</div>")]
        order = [buttons.index(f"startRest({s})") for s in (30, 45, 60, 75, 90, 120)]
        assert order == sorted(order)
        assert ">1:15<" in buttons
        assert "stopRest()" in buttons

    @pytest.mark.parametrize("rest, recovery", [
        (90, 60), (120, 75), (60, 45), (75, 45), (45, 30), (30, 30), (15, 15),
    ])
    def test_recovery_phase_cuts_rest_by_a_third(self, rest, recovery):
        assert flask_app.phase_rest_seconds(rest, "recovery") == recovery
        assert flask_app.phase_rest_seconds(rest, "progressive") == rest
        assert flask_app.phase_rest_seconds(rest, None) == rest

    @pytest.mark.parametrize("rest", [None, 0])
    def test_missing_rest_falls_back_to_90_seconds(self, rest):
        assert flask_app.phase_rest_seconds(rest, "progressive") == 90
        assert flask_app.phase_rest_seconds(rest, "recovery") == 60

    def test_every_set_row_has_a_rest_clock(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        # Upper Body: 3 Bench Press + 3 Pull-Ups rows, plus one in the added-exercise template
        assert html.count('class="btn-set-rest"') == 7
        assert html.count('onclick="startSetRest(this)"') == 7
        assert 'data-rest-timer="90" data-rest-timer-recovery="60"' in html

    def test_added_exercise_uses_the_fallback_rest(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        template = html[html.index('id="addedExerciseTemplate"'):]
        assert 'data-rest-timer="90" data-rest-timer-recovery="60"' in template[:template.index("</table>")]

    def test_page_lists_recovery_phases_for_the_clock(self, client, profile, phased_plan):
        html = client.get("/workout/today").data.decode()
        start = html.index("const REST_TIMER = ")
        config = json.loads(html[start + len("const REST_TIMER = "):html.index(";", start)])
        assert config["recoveryPhases"] == ["Recovery Week 1"]
        assert "function startSetRest" in html

    def test_plan_without_phases_has_no_recovery_phases(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert 'const REST_TIMER = {"recoveryPhases": []};' in html


# ---------------------------------------------------------------------------
# Dark mode (2026-11-30)
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?(?:[0-9a-fA-F]{2})?\b")


def _read(rel_path):
    with open(os.path.join(_HERE, rel_path), encoding="utf-8") as f:
        return f.read()


def _css_blocks(css):
    """Yield (selector, body) for each top-level or @media-nested rule."""
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        yield m.group(1).strip(), m.group(2)


def _token_names(body):
    return set(re.findall(r"(--[\w-]+)\s*:", body))


class TestDarkMode:
    """System / Light / Dark theme: CSS tokens with a dark set, a per-device
    choice in localStorage applied before the page paints, a nav toggle and a
    Settings control."""

    def test_theme_is_applied_in_head_before_the_stylesheet(self, client, profile):
        html = client.get("/settings").data.decode()
        head = html[:html.index("</head>")]
        assert "fitlocal.theme" in head
        assert head.index("data-theme") < head.index("style.css")
        assert '<meta name="color-scheme" content="light dark">' in head

    def test_nav_has_a_theme_toggle(self, client, profile):
        html = client.get("/").data.decode()
        nav = html[html.index("<nav"):html.index("</nav>")]
        assert 'id="themeToggle"' in nav
        assert "toggleTheme()" in nav

    def test_login_page_also_gets_the_theme(self, application):
        html = application.test_client().get("/login").data.decode()
        assert "fitlocal.theme" in html[:html.index("</head>")]

    def test_settings_offers_system_light_dark(self, client, profile):
        html = client.get("/settings").data.decode()
        for value in ("system", "light", "dark"):
            assert f'name="theme" value="{value}"' in html
        assert "setTheme(this.value)" in html

    def test_dark_tokens_cover_every_light_token(self):
        css = _read("static/style.css")
        blocks = list(_css_blocks(css))
        light = [_token_names(b) for s, b in blocks if s == ":root"]
        media_dark = [_token_names(b) for s, b in blocks if s == ':root:not([data-theme="light"])']
        forced_dark = [_token_names(b) for s, b in blocks if s == ':root[data-theme="dark"]']
        assert light and media_dark and forced_dark
        assert "@media (prefers-color-scheme: dark)" in css
        light_tokens = set().union(*light)
        colors = {t for t in light_tokens if t not in ("--radius",)}
        assert colors <= set().union(*media_dark)
        assert colors <= set().union(*forced_dark)
        assert set().union(*media_dark) == set().union(*forced_dark)

    def test_stylesheet_colors_come_from_tokens(self):
        css = _read("static/style.css")
        offenders = []
        for selector, body in _css_blocks(css):
            if selector in (":root", ':root:not([data-theme="light"])', ':root[data-theme="dark"]'):
                continue
            for line in body.splitlines():
                if _HEX_COLOR.search(line) or re.search(r"background(-color)?:\s*white\b", line):
                    offenders.append(f"{selector}: {line.strip()}")
        assert offenders == []

    def test_templates_have_no_hard_coded_colors(self):
        offenders = []
        tdir = os.path.join(_HERE, "templates")
        color_literal = re.compile(r"(?:[:(,]\s*|')#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?\b|:\s*white\b")
        for name in sorted(os.listdir(tdir)):
            for n, line in enumerate(_read(os.path.join("templates", name)).splitlines(), 1):
                if color_literal.search(line):
                    offenders.append(f"{name}:{n}: {line.strip()[:100]}")
        assert offenders == []


# ---------------------------------------------------------------------------
# Rest between sets, from the per-set clock (2026-11-30)
# ---------------------------------------------------------------------------

def _rest_session(application, profile_id, planned_workout_id, sets, delta_days=0, phase_name=None):
    """Insert a completed session whose sets carry clock taps.
    sets: (exercise, set_number, reps, rest_at) or (..., reps_b)."""
    with application.app_context():
        ws = WorkoutSession(user_id=profile_id, planned_workout_id=planned_workout_id,
                            date=date.today() - timedelta(days=delta_days),
                            status="completed", elapsed_seconds=3000, phase_name=phase_name)
        db.session.add(ws)
        db.session.flush()
        for row in sets:
            name, set_number, reps, rest_at = row[:4]
            db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=set_number,
                                     weight_lbs=100.0, reps_completed=reps,
                                     reps_b=row[4] if len(row) > 4 else None,
                                     rest_started_s=rest_at))
        db.session.commit()
        return ws.id


def _rest_stats(application, profile_id):
    with application.app_context():
        return flask_app.get_rest_stats(profile_id)


def _pe(name, type_="main", rest=90, notes="", superset=False):
    return PlannedExercise(exercise_name=name, exercise_type=type_, rest_seconds=rest,
                           sets_prescribed=2, reps_prescribed="10",
                           notes=notes, is_superset_default=superset)


@pytest.fixture
def transition_workout(application, active_plan):
    """Upper Body gets a warm-up, a labelled superset pair and a cool-down,
    as the 2026-12 plans write them."""
    with application.app_context():
        pw = PlannedWorkout.query.filter_by(workout_name="Upper Body").first()
        for i, pe in enumerate([
            _pe("Band Pull-Aparts", "warmup", 0, "Light band."),
            _pe("Arm Circles", "warmup", 30, "Rest 30 s between rounds."),
            _pe("Step-Down", "main", 0, "C1, go straight into C2. Required every lower day."),
            _pe("Leg Extension", "main", 75, "C2, superset with C1. Rest 75 s after the pair."),
            _pe("Wall Calf Stretch", "cooldown", 0, "Gentle."),
        ]):
            pe.planned_workout_id = pw.id
            pe.order_index = 10 + i
            db.session.add(pe)
        db.session.commit()
        return pw.id


class TestRestTransitions:
    """Warm-up, cool-down and superset clocks are 15 s transitions unless the
    exercise's notes give a rest (Tim, 2026-12-02: the 12-02 lower day's
    warm-ups, cool-downs and C1/A2 got the 90 s fallback)."""

    @pytest.mark.parametrize("text, expected", [
        ("Rest 75 s after the pair.", (75, True)),
        ("Rest 90 sec after completing both exercises.", (90, True)),
        ("Rest 75 seconds after each pair.", (75, True)),
        ("Rest 30 s between rounds.", (30, False)),
        ("rest 1 min between sides", (60, False)),
        ("Rest 1:30 after the pair", (90, True)),
        # Other ways plans write a rest (Tim, 2026-12-13: a 45 s rest got 15 s).
        ("45 s rest between rounds.", (45, False)),
        ("45 seconds rest after the pair.", (45, True)),
        ("Take a 45-second rest between sides.", (45, False)),
        ("Rest: 45 s.", (45, False)),
        ("Rest ~45s between sets.", (45, False)),
        ("Rest 30-45 s between rounds.", (45, False)),
        ("Rest 30 to 45 seconds.", (45, False)),
        ("2 rounds, 45 sec rest.", (45, False)),
        # Tim, 2026-12-15: a warm-up with a 30 s rest still got 15 s.
        ("30 s between rounds.", (30, False)),
        ("30 seconds between exercises.", (30, False)),
        ("Circuit x2, 30 sec between circuits.", (30, False)),
        ("Pause 30 s between sides.", (30, False)),
        ("Recover 30 seconds between rounds.", (30, False)),
        ("30 s break between rounds.", (30, False)),
        ("Rest :30 between rounds.", (30, False)),
        ("Pause 2 s at the bottom.", None),       # a tempo pause, not a rest
        ("Hold 30 s each side.", None),
        ("Peak: hit failure, rest 15 sec, continue to failure.", None),
        ("Hold 45 s, then rest.", None),
        ("This is a rest-pause set.", None),
        ("Alternate with A2 during the rest.", None),
        ("", None),
        (None, None),
    ])
    def test_rest_from_text(self, text, expected):
        assert flask_app.rest_from_text(text) == expected

    def _rests(self, exercises):
        return flask_app.planned_rests(exercises)

    def test_warmup_and_cooldown_are_15_s_transitions(self):
        rests = self._rests([_pe("Glide", "warmup", 0), _pe("Walks", "warmup", 30),
                             _pe("Stretch", "cooldown", None)])
        assert rests["Glide"]["rest"] == 15
        assert rests["Stretch"]["rest"] == 15

    def test_warmup_planned_rest_counts(self):
        # Tim, 2026-12-15: the page showed "Rest: 30s" on a warm-up and the
        # clock gave 15 s. A warm-up or cool-down's own rest_seconds is used.
        rests = self._rests([_pe("Walks", "warmup", 30), _pe("Stretch", "cooldown", 45)])
        assert rests["Walks"]["rest"] == 30
        assert rests["Stretch"]["rest"] == 45

    def test_warmup_notes_rest_beats_planned_rest(self):
        rests = self._rests([_pe("Walks", "warmup", 60, "Rest 30 s between rounds.")])
        assert rests["Walks"]["rest"] == 30

    def test_warmup_rest_in_the_notes_wins(self):
        rests = self._rests([_pe("Walks", "warmup", 0, "Rest 30 s between rounds.")])
        assert rests["Walks"]["rest"] == 30

    def test_main_exercise_keeps_its_planned_rest(self):
        rests = self._rests([_pe("Squat", "main", 120), _pe("Carry", "main", None)])
        assert rests["Squat"]["rest"] == 120
        assert rests["Carry"]["rest"] == 90

    # Superset rule (Tim, 2026-12-02): "Set A1 - 15s - B1 - 15s - A2 - 15s - B2 -
    # Plan rest". Every changeover in a plan superset is 15 s, between rounds too;
    # after the last set of the pair the clock uses the plan's rest. A rest the
    # notes give ("Rest 75 s after the pair") replaces both the between-rounds 15 s
    # and the plan rest. planned_rests() gives each member its group and those two
    # values; the page's clockRestSeconds() picks one per set row at tap time.

    def test_pair_members_share_a_group(self):
        rests = self._rests([
            _pe("Squat", "main", 120),
            _pe("Step-Down", "main", 0, "C1, go straight into C2."),
            _pe("Leg Extension", "main", 75, "C2, superset with C1."),
        ])
        assert rests["Step-Down"]["group"] == rests["Leg Extension"]["group"] is not None
        assert rests["Squat"]["group"] is None

    def test_pair_without_a_written_rest_uses_the_plan_rest_after_every_pair(self):
        # Tim, 2026-12-13: the plan rest applies after every pair, not only the
        # last (the D1/D2 Pallof Press pair's 45 s gave 15 s between rounds).
        rests = self._rests([
            _pe("Lateral Raise", "main", 0, "B1, go straight into B2."),
            _pe("Rear-Delt Raise", "main", 60, "B2, superset with B1. Adds pulling volume."),
        ])
        for name in ("Lateral Raise", "Rear-Delt Raise"):
            assert rests[name]["round"] == 60
            assert rests[name]["final"] == 60      # the last exercise's planned rest

    def test_pair_rest_in_the_notes_replaces_both(self):
        rests = self._rests([
            _pe("Incline Press", "main", 90, "A1, superset with A2. Rest 75 s after each pair."),
            _pe("Row", "main", 60, "A2, superset with A1."),
        ])
        assert rests["Row"]["round"] == 75
        assert rests["Row"]["final"] == 75

    def test_plan_rest_falls_back_to_the_partner_then_90(self):
        rests = self._rests([
            _pe("Wall Sit", "main", 45, "A1, alternate with A2 (calf raises) during the rest."),
            _pe("Calf Raise", "main", 0, "A2. Do one set between each isometric round."),
            _pe("Y-Raise", "main", 0, "D1, go straight into D2."),
            _pe("Pallof Press", "main", None, "D2, superset with D1."),
        ])
        assert rests["Calf Raise"]["final"] == 45
        assert rests["Pallof Press"]["final"] == 90
        assert rests["Pallof Press"]["round"] == 15   # no rest anywhere: rounds stay 15 s

    # Openings of the superset notes in the active plan (Opalstack, 2026-12-02),
    # with each workout's other exercises left out. Every pair is in the plan's
    # text only (is_superset_default is off), so detection must come from the notes.
    REAL_PAIRS = [
        # (first, notes, rest_seconds, second, notes, rest_seconds, between rounds, after the last set)
        ("Spanish Squat or Wall Sit Isometric",
         "A1, alternate with A2 (calf raises) during the rest. Required every lower day.", 45,
         "Single-Leg Calf Raise",
         "A2. Do one set between each of the first three isometric rounds. Required every lower day.", 0,
         45, 45),
        ("Slow Step-Down from Low Box", "C1, go straight into C2. Required every lower day.", 0,
         "Slow-Eccentric Leg Extension",
         "C2, superset with C1. Rest 75 s after the pair. Required every lower day.", 75, 75, 75),
        ("Incline Dumbbell Press (Stop at Upper Arms Parallel)",
         "A1, superset with A2 (Chest-Supported Row). Rest 75 s after each pair. First do 2 ramp sets.", 75,
         "Chest-Supported Incline Dumbbell Row (Neutral Grip)",
         "A2, superset with A1. This row matches the press set for set.", 75, 75, 75),
        ("Dumbbell Lateral Raise", "B1, go straight into B2. These hit RPE 10 repeatedly last cycle.", 0,
         "Prone Incline Rear-Delt Raise", "B2, superset with B1. Adds pulling volume.", 60, 60, 60),
        ("Seated Hammer Curl", "C1, go straight into C2. This is the only curl in the plan.", 0,
         "Overhead Dumbbell Triceps Extension (Seated, Two Hands)",
         "C2, superset with C1. Last cycle you reached 35 lb at RPE 10.", 60, 60, 60),
        ("Neutral-Grip Pull-Up", "A1, go straight into A2. Replaces chin-ups.", 0,
         "Half-Kneeling Landmine Press",
         "A2, superset with A1. Rest 90 s after the pair. This shoulder-friendly press angle suits your repair.", 90,
         90, 90),
        ("Single-Arm Dumbbell Row (Bench-Supported, Neutral Grip)",
         "B1, go straight into B2. Start around 35-45 lb.", 0,
         "Incline Neutral-Grip Dumbbell Squeeze Press",
         "B2, superset with B1. Rest 75 s after the pair.", 75, 75, 75),
        ("Standing Straight-Arm Lat Pulldown", "C1, go straight into C2. Done on the lat pulldown cable.", 0,
         "Cable Triceps Pushdown (Rope or Band, Neutral Grip)",
         "C2, superset with C1. Rest 60 s after the pair. Uses the lat pulldown cable.", 60, 60, 60),
        ("Prone Incline Y-Raise", "D1, go straight into D2. Strengthens the lower traps.", 0,
         "Half-Kneeling Pallof Press", "D2, superset with D1. Anti-rotation core for carving turns.", 45,
         45, 45),
    ]

    @pytest.mark.parametrize("first, first_notes, first_rest, second, second_notes, second_rest, "
                             "between, final", REAL_PAIRS)
    def test_every_superset_in_the_current_plan(self, first, first_notes, first_rest, second,
                                                second_notes, second_rest, between, final):
        rests = self._rests([
            _pe("Box Squat", "main", 120, "Replaces front squats. Weeks 2, 6 and 10: 2 sets."),
            _pe(first, "main", first_rest, first_notes),
            _pe(second, "main", second_rest, second_notes),
            _pe("Dead Bug", "main", 30, "Anti-extension core."),
        ])
        assert rests[first]["group"] == rests[second]["group"] is not None
        assert (rests[second]["round"], rests[second]["final"]) == (between, final)
        assert rests["Box Squat"] == {"rest": 120, "group": None, "round": 15, "final": 120, "exact": False}
        assert rests["Dead Bug"]["group"] is None

    def test_superset_toggle_rounds_are_15_s_then_the_planned_rest(self):
        rests = self._rests([
            _pe("SUPERSET: Curl / Pushdown", "main", 90,
                "Rest 90 sec after completing both exercises.", superset=True),
            _pe("Bench Press", "main", 90, ""),
        ])
        combined = rests["SUPERSET: Curl / Pushdown"]
        assert (combined["round"], combined["final"]) == (90, 90)
        assert (rests["Bench Press"]["round"], rests["Bench Press"]["final"]) == (15, 90)

    def test_page_clocks_carry_the_transition_rests(self, client, profile, transition_workout):
        html = client.get("/workout/today").data.decode()

        def block(name):
            start = html.index(f'data-exercise-name="{name}"')
            return html[html.rindex("<div", 0, start):html.index(">", start)]

        def clock(name):
            b = html[html.index(f'data-exercise-name="{name}"'):]
            b = b[b.index('class="btn-set-rest"'):]
            return b[:b.index(">")]

        assert 'data-rest-timer="15"' in clock("Band Pull-Aparts")
        assert 'data-rest-timer="30"' in clock("Arm Circles")
        assert 'data-rest-timer="15"' in clock("Wall Calf Stretch")
        assert 'data-rest-round="75" data-rest-round-recovery="45"' in clock("Leg Extension")
        assert 'data-rest-final="75" data-rest-final-recovery="45"' in clock("Leg Extension")
        assert 'data-superset-group="C"' in block("Step-Down")
        assert 'data-superset-group="C"' in block("Leg Extension")
        assert "data-superset-group" not in block("Bench Press")
        assert 'data-rest-timer="90" data-rest-timer-recovery="60"' in clock("Bench Press")
        assert 'data-rest-round="15"' in clock("Bench Press")
        assert 'data-rest-final="90"' in clock("Bench Press")

    def test_added_exercise_superset_rounds_are_transitions(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        template = html[html.index('id="addedExerciseTemplate"'):]
        template = template[:template.index("</table>")]
        assert 'data-rest-round="15"' in template
        assert 'data-rest-final="90"' in template

    def test_clock_picks_the_value_for_the_set_row_at_tap_time(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function startSetRest"):]
        body = body[:body.index("\n}\n")]
        assert "clockRestSeconds(btn)" in body
        helper = html[html.index("function clockRestSeconds"):]
        helper = helper[:helper.index("\n}\n")]
        # Rows are counted when the clock is tapped, so "+ Add Set" rows count too.
        for needed in ("supersetGroup", "restRound", "restFinal", "TRANSITION_REST_SECONDS",
                       ".superset-checkbox"):
            assert needed in helper
        # toggleSuperset() flips the hidden checkbox, not data-superset-active.
        assert "supersetActive" not in helper

    def test_long_rest_check_uses_the_logged_rows_clock(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function checkCoachTimers"):]
        body = body[:body.index("\n}\n")]
        assert "clockRestSeconds(" in body
        assert "lastRow" in body
        assert "dataset.restSeconds" not in body

    def test_rest_stats_compare_with_the_transition(self, application, profile, transition_workout):
        for d in (1, 2, 3):
            _rest_session(application, profile, transition_workout, [
                ("Band Pull-Aparts", 1, 5, 100), ("Band Pull-Aparts", 2, 5, 135)], delta_days=d)
        stats = _rest_stats(application, profile)
        assert stats["avg_planned"] == 15
        assert stats["avg_rest"] == 20

    def test_rest_stats_skip_plan_superset_exercises(self, application, profile, transition_workout):
        # A gap between two sets of a superset exercise holds the other exercise too.
        for d in (1, 2, 3):
            _rest_session(application, profile, transition_workout, [
                ("Step-Down", 1, 8, 100), ("Leg Extension", 1, 10, 160),
                ("Step-Down", 2, 8, 300), ("Leg Extension", 2, 10, 360),
                ("Band Pull-Aparts", 1, 5, 400), ("Band Pull-Aparts", 2, 5, 435)], delta_days=d)
        assert _rest_stats(application, profile)["gaps"] == 3


class TestRestRecording:
    """Tapping a set row's clock records when the set ended (seconds on the
    workout timer). The dashboard averages the gaps between consecutive sets
    of the same exercise, minus about 3 s per rep for the set itself."""

    def test_every_clock_has_a_hidden_tap_field(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        assert html.count('<input type="hidden" name="rest_at" value="">') == 7  # 6 set rows + the added-exercise template

    def test_clock_records_the_workout_timer(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function startSetRest"):]
        body = body[:body.index("\n}\n")]
        assert "rest_at" in body
        assert "sessionStart" in body

    def test_new_set_rows_start_without_a_tap(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function addSet"):]
        body = body[:body.index("\n}\n")]
        assert "rest_at" in body

    def test_taps_are_in_the_autosave_draft(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        start = html.index("setFields:")
        assert "'rest_at'" in html[start:html.index("]", start)]

    def test_log_saves_taps(self, client, application, profile, upper_body):
        form = MultiDict([
            ("planned_workout_id", str(upper_body)), ("overall_feeling", "4"), ("session_notes", ""),
            ("exercise_name", "Bench Press"), ("set_number", "1"), ("weight", "135"), ("reps", "10"),
            ("rpe", "7"), ("set_notes", ""), ("rest_at", "312"),
            ("exercise_name", "Bench Press"), ("set_number", "2"), ("weight", "135"), ("reps", "9"),
            ("rpe", "8"), ("set_notes", ""), ("rest_at", ""),
            ("exercise_name", "Bench Press"), ("set_number", "3"), ("weight", "135"), ("reps", "8"),
            ("rpe", "8"), ("set_notes", ""), ("rest_at", "abc"),
        ])
        client.post("/workout/log", data=form)
        with application.app_context():
            taps = [s.rest_started_s for s in LoggedSet.query.order_by(LoggedSet.set_number)]
        assert taps == [312, None, None]

    def test_resume_keeps_taps(self, client, application, profile, upper_body):
        form = MultiDict([
            ("planned_workout_id", str(upper_body)), ("overall_feeling", ""), ("session_notes", ""),
            ("session_elapsed_seconds", "600"),
            ("exercise_name", "Bench Press"), ("set_number", "1"), ("weight", "135"), ("reps", "10"),
            ("rpe", "7"), ("set_notes", ""), ("rest_at", "245"),
        ])
        client.post("/workout/pause", data=form)
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        html = client.get(f"/workout/resume/{ws_id}").data.decode()
        assert 'name="rest_at" value="245"' in html

    def test_startup_migration_adds_the_column(self):
        assert "ALTER TABLE logged_set ADD COLUMN rest_started_s INTEGER" in _read("app.py")

    def test_stats_from_the_first_workout_with_taps(self, application, profile, upper_body):
        """Tim (2026-12-02): waiting for 3 tapped workouts left the tile empty
        after a workout he had tapped through."""
        _rest_session(application, profile, upper_body,
                      [("Bench Press", 1, 10, None), ("Bench Press", 2, 10, None)], delta_days=3)
        assert _rest_stats(application, profile) is None  # the untapped workout doesn't count
        _rest_session(application, profile, upper_body,
                      [("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 250)], delta_days=1)
        assert _rest_stats(application, profile)["sessions"] == 1

    def test_rest_is_the_gap_minus_three_seconds_per_rep(self, application, profile, upper_body):
        for d in (1, 2, 3):
            # gaps 150 s and 130 s; the later sets have 10 and 8 reps
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 250), ("Bench Press", 3, 8, 380)],
                delta_days=d)
        stats = _rest_stats(application, profile)
        assert stats["gaps"] == 6
        assert stats["avg_gap"] == 140
        assert stats["avg_rest"] == 113       # (120 + 106) / 2
        assert stats["avg_planned"] == 90

    def test_only_consecutive_sets_of_one_exercise_count(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 220),  # 120 s gap counts
                ("Pull-Ups", 1, 10, 400),                                   # moving on: not rest
                ("Pull-Ups", 3, 10, 600),                                   # set 2 untapped: skipped
            ], delta_days=d)
        stats = _rest_stats(application, profile)
        assert stats["gaps"] == 3
        assert stats["avg_gap"] == 120

    def test_interruptions_and_out_of_order_taps_are_dropped(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 220),   # 90 s rest: kept
                ("Bench Press", 3, 10, 700),                                 # 450 s rest: over 6 min
                ("Pull-Ups", 1, 10, 900), ("Pull-Ups", 2, 10, 850),         # tapped out of order
            ], delta_days=d)
        stats = _rest_stats(application, profile)
        assert stats["gaps"] == 3
        assert stats["avg_rest"] == 90

    def test_more_than_three_times_the_planned_rest_is_dropped(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 230),   # 100 s rest: kept
                ("Bench Press", 3, 10, 560),                                 # 300 s > 3 x 90: dropped
            ], delta_days=d)
        assert _rest_stats(application, profile)["gaps"] == 3

    def test_sets_without_reps_are_dropped(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, None, 200), ("Bench Press", 3, 10, 300)],
                delta_days=d)
        assert _rest_stats(application, profile) is None or _rest_stats(application, profile)["gaps"] == 0

    def test_superset_allowance_counts_both_exercises(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100, 10), ("Bench Press", 2, 10, 260, 10)], delta_days=d)
        assert _rest_stats(application, profile)["avg_rest"] == 100   # 160 - 3 x 20

    def test_recovery_phase_compares_with_the_shorter_rest(self, application, profile, phased_plan):
        with application.app_context():
            pw_id = PlannedWorkout.query.filter_by(workout_name="Upper Body").first().id
        for d in (1, 2, 3):
            _rest_session(application, profile, pw_id, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 200)],
                delta_days=d, phase_name="Recovery Week 1")
        assert _rest_stats(application, profile)["avg_planned"] == 60

    def test_uses_the_last_twelve_tapped_workouts(self, application, profile, upper_body):
        for d in range(1, 15):
            gap = 130 if d <= 12 else 230
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 100 + gap)], delta_days=d)
        stats = _rest_stats(application, profile)
        assert stats["sessions"] == 12
        assert stats["avg_gap"] == 130

    def test_other_users_and_paused_sessions_are_ignored(self, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 220)], delta_days=d)
        with application.app_context():
            other = UserProfile(name="Other", age=30, sex="Female", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        for d in (1, 2, 3):
            _rest_session(application, other_id, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 300)], delta_days=d)
        paused = _rest_session(application, profile, upper_body, [
            ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 300)])
        with application.app_context():
            db.session.get(WorkoutSession, paused).status = "paused"
            db.session.commit()
        stats = _rest_stats(application, profile)
        assert stats["sessions"] == 3
        assert stats["avg_gap"] == 120


# ---------------------------------------------------------------------------
# Dashboard redesign (2026-11-30): week streak, workout length, rest, key lifts,
# 12-week grid
# ---------------------------------------------------------------------------

def _monday(weeks_ago=0):
    today = date.today()
    return today - timedelta(days=today.weekday()) - timedelta(weeks=weeks_ago)


def _dash_session(application, profile_id, day, planned_workout_id=None, elapsed=3000,
                  status="completed", phase_name=None, sets=()):
    """Insert a session on `day`. sets: (exercise, set_number, weight, reps, rpe)."""
    with application.app_context():
        ws = WorkoutSession(user_id=profile_id, planned_workout_id=planned_workout_id, date=day,
                            status=status, elapsed_seconds=elapsed, phase_name=phase_name)
        db.session.add(ws)
        db.session.flush()
        for name, number, weight, reps, rpe in sets:
            db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=number,
                                     weight_lbs=weight, reps_completed=reps, rpe=rpe))
        db.session.commit()
        return ws.id


def _full_week(application, profile_id, weeks_ago, days=(0, 2, 4)):
    for d in days:
        _dash_session(application, profile_id, _monday(weeks_ago) + timedelta(days=d))


class TestWeekStreak:
    """Weeks in a row hitting the plan's days per week. The week in progress
    only adds to the streak once it's hit; it never breaks it."""

    def _streak(self, application, profile_id, target=3):
        with application.app_context():
            return flask_app.get_week_streak(profile_id, target)

    def test_no_workouts(self, application, profile):
        s = self._streak(application, profile)
        assert (s["current"], s["best"], s["this_week"], s["target"]) == (0, 0, 0, 3)

    def test_past_full_weeks_count_and_this_week_does_not_break_it(self, application, profile):
        for w in (1, 2, 3):
            _full_week(application, profile, w)
        _dash_session(application, profile, _monday())
        s = self._streak(application, profile)
        assert (s["current"], s["best"], s["this_week"]) == (3, 3, 1)

    def test_hitting_this_week_adds_to_the_streak(self, application, profile):
        for w in (0, 1, 2):
            _full_week(application, profile, w, days=(0, 1, 2))
        s = self._streak(application, profile)
        assert (s["current"], s["best"]) == (3, 3)

    def test_a_short_week_breaks_it_and_best_is_kept(self, application, profile):
        for w in (6, 5, 4, 3):
            _full_week(application, profile, w)
        _full_week(application, profile, 2, days=(0, 2))   # 2 of 3
        _full_week(application, profile, 1)
        s = self._streak(application, profile)
        assert (s["current"], s["best"]) == (1, 4)

    def test_several_workouts_on_one_day_count_once(self, application, profile):
        _full_week(application, profile, 1, days=(0, 0, 0, 2))
        assert self._streak(application, profile)["current"] == 0

    def test_a_break_resets_it(self, application, profile):
        for w in (5, 4, 3):
            _full_week(application, profile, w)
        s = self._streak(application, profile)
        assert (s["current"], s["best"]) == (0, 3)

    def test_paused_workouts_dont_count(self, application, profile):
        for d in (0, 2, 4):
            _dash_session(application, profile, _monday(1) + timedelta(days=d), status="paused")
        assert self._streak(application, profile)["current"] == 0

    def test_target_comes_from_the_plan(self, application, profile):
        _full_week(application, profile, 1, days=(0, 3))
        assert self._streak(application, profile, target=2)["current"] == 1
        assert self._streak(application, profile, target=3)["current"] == 0


class TestWorkoutLength:
    def _stats(self, application, profile_id):
        with application.app_context():
            return flask_app.get_workout_length_stats(profile_id)

    def test_none_without_timed_workouts(self, application, profile):
        _dash_session(application, profile, date.today(), elapsed=0)
        assert self._stats(application, profile) is None

    def test_average_of_last_ten_in_minutes(self, application, profile):
        for i in range(10):
            _dash_session(application, profile, date.today() - timedelta(days=i), elapsed=(50 + i % 2 * 4) * 60)
        s = self._stats(application, profile)
        assert (s["avg_minutes"], s["count"], s["delta_minutes"]) == (52, 10, None)

    def test_change_against_the_ten_before(self, application, profile):
        for i in range(10):
            _dash_session(application, profile, date.today() - timedelta(days=i), elapsed=52 * 60)
        for i in range(10, 14):
            _dash_session(application, profile, date.today() - timedelta(days=i), elapsed=48 * 60)
        assert self._stats(application, profile)["delta_minutes"] == 4

    def test_workouts_under_five_minutes_are_skipped(self, application, profile):
        _dash_session(application, profile, date.today(), elapsed=40)
        _dash_session(application, profile, date.today() - timedelta(days=1), elapsed=45 * 60)
        assert self._stats(application, profile)["avg_minutes"] == 45


class TestKeyLifts:
    def test_estimated_strength(self):
        assert flask_app.estimated_strength(100, 10, 7) == pytest.approx(143.33, abs=0.01)
        assert flask_app.estimated_strength(100, 10, None) == pytest.approx(133.33, abs=0.01)
        assert flask_app.estimated_strength(100, 0, 8) is None
        assert flask_app.estimated_strength(None, 10, 8) is None

    def _lifts(self, application, profile_id, plan_id):
        with application.app_context():
            plan = db.session.get(WorkoutPlan, plan_id) if plan_id else None
            return flask_app.get_key_lifts(profile_id, plan)

    def _weekly(self, application, profile, pw, name, weights, reps=10, rpe=None, weeks_ago_first=None):
        """One session a week, oldest first, ending this week."""
        start = len(weights) - 1 if weeks_ago_first is None else weeks_ago_first
        for i, w in enumerate(weights):
            _dash_session(application, profile, _monday(start - i), pw,
                          sets=[(name, 1, w, reps, rpe)])

    def _old_plan(self, application, profile, workouts):
        """An inactive earlier plan. workouts: [[(name, sets), ...], ...]"""
        with application.app_context():
            plan = WorkoutPlan(user_id=profile, name="Old Plan", description="", days_per_week=3,
                               plan_json="{}", status="inactive")
            db.session.add(plan)
            db.session.flush()
            for i, exercises in enumerate(workouts):
                pw = PlannedWorkout(plan_id=plan.id, day_of_week=f"Day {i}", workout_name=f"Old {i}",
                                    order_index=i)
                db.session.add(pw)
                db.session.flush()
                for j, (name, sets) in enumerate(exercises):
                    db.session.add(PlannedExercise(planned_workout_id=pw.id, exercise_name=name,
                                                   exercise_type="main", sets_prescribed=sets,
                                                   reps_prescribed="8", rest_seconds=90, order_index=j))
            db.session.commit()
            return plan.id

    def test_exercise_family_links_renamed_exercises(self):
        fam = flask_app.exercise_family
        assert fam("Incline Dumbbell Press (Stop at Upper Arms Parallel)") == fam("Incline Dumbbell Press")
        assert (fam("Overhead DB Triceps Extension (Seated, Two Hands)")
                == fam("Overhead Dumbbell Tricep Extension (Two Hands, One Dumbbell)"))
        assert fam("Chest-Supported Incline DB Row") == fam("Chest-Supported Incline Dumbbell Row (Neutral Grip)")
        assert fam("Dumbbell Step-Up with Pause") == fam("Dumbbell Step-Up")
        assert fam("Barbell Front Squat") != fam("Box Squat to Pain-Free Depth (Goblet, Progressing to Barbell)")
        # Seen in real logs: dash suffixes, plurals, word order.
        assert fam("Incline Dumbbell Press — TEMPO (3-1-1)") == fam("Incline Dumbbell Press")
        assert fam("Leg Extensions") == fam("Leg Extension")
        assert fam("Dumbbell Hammer Curls") == fam("Dumbbell Hammer Curl")
        assert fam("Bent-Over Barbell Row") == fam("Barbell Bent-Over Row")
        assert fam("Barbell Floor Press") != fam("Dumbbell Floor Press")
        assert fam("Light Incline Dumbbell Press") != fam("Incline Dumbbell Press")

    def test_weekly_trend_over_the_family(self, application, profile, active_plan, upper_body):
        # Earlier plan logged "Bench Press (Paused)"; today's plan says "Bench Press".
        self._weekly(application, profile, upper_body, "Bench Press (Paused)", [100, 105], rpe=7,
                     weeks_ago_first=3)
        self._weekly(application, profile, upper_body, "Bench Press", [110], rpe=7, weeks_ago_first=0)
        bench = self._lifts(application, profile, active_plan)[0]
        assert bench["name"] == "Bench Press" and bench["kind"] == "weight"
        assert bench["values"] == [143, 150, 158]
        assert bench["latest"] == 158
        first_month = _monday(3).strftime("%b")
        assert bench["change"] == f"+15 lb since {first_month}"
        assert bench["top_set"] == "110 lb × 10 @ RPE 7"
        assert bench["points"]

    def test_best_set_of_the_week(self, application, profile, active_plan, upper_body):
        monday = _monday(1)
        _dash_session(application, profile, monday, upper_body, sets=[("Bench Press", 1, 100, 10, None)])
        _dash_session(application, profile, monday + timedelta(days=2), upper_body,
                      sets=[("Bench Press", 1, 120, 10, None)])
        _dash_session(application, profile, _monday(0), upper_body, sets=[("Bench Press", 1, 90, 10, None)])
        # A lighter week (deload, light variation) doesn't pull the line down:
        # each week shows the best of the last 4 weeks.
        assert self._lifts(application, profile, active_plan)[0]["values"] == [160, 160]

    def test_four_week_best_lets_a_real_drop_show(self, application, profile, active_plan, upper_body):
        self._weekly(application, profile, upper_body, "Bench Press", [120, 90, 90, 90, 90, 90])
        assert self._lifts(application, profile, active_plan)[0]["values"] == [160, 160, 160, 160, 120, 120]

    def test_only_the_last_52_weeks(self, application, profile, active_plan, upper_body):
        self._weekly(application, profile, upper_body, "Bench Press", [80 + i for i in range(56)])
        bench = self._lifts(application, profile, active_plan)[0]
        assert len(bench["values"]) == 52

    def test_bodyweight_lift_shows_best_reps(self, application, profile, active_plan, upper_body):
        for i, reps in enumerate((5, 6, 8)):
            _dash_session(application, profile, _monday(2 - i), upper_body,
                          sets=[("Pull-Ups", 1, None, reps, 8), ("Pull-Ups", 2, None, reps - 1, 9)])
        pull = [l for l in self._lifts(application, profile, active_plan) if l["name"] == "Pull-Ups"][0]
        assert pull["kind"] == "reps"
        assert pull["values"] == [5, 6, 8]
        assert pull["change"] == f"+3 reps since {_monday(2).strftime('%b')}"
        assert pull["top_set"] == "best set 8 reps"

    def test_current_signature_lifts_with_history_come_first(self, application, profile, active_plan, upper_body):
        for name in ("Bench Press", "Pull-Ups", "Squats", "Burpees"):
            self._weekly(application, profile, upper_body, name, [50, 55, 60])
        names = [l["name"] for l in self._lifts(application, profile, active_plan)]
        assert names[:3] == ["Bench Press", "Squats", "Burpees"]

    def test_lifts_with_little_history_give_way_to_past_main_lifts(self, application, profile, active_plan,
                                                                    upper_body):
        # The new plan's lifts were done once; the earlier plan's signature
        # lifts have months of history, so they fill the tiles.
        self._old_plan(application, profile, [
            [("Barbell Front Squat", 4), ("Dead Bug", 2)],
            [("Sumo Dumbbell Deadlift", 3), ("Side Plank", 2)],
            [("Leg Extension", 2), ("Z-Press", 3)],
        ])
        for name in ("Bench Press", "Pull-Ups", "Squats", "Burpees"):
            self._weekly(application, profile, upper_body, name, [50])
        self._weekly(application, profile, None, "Barbell Front Squat", [100, 105, 110, 115])
        self._weekly(application, profile, None, "Sumo Dumbbell Deadlift", [80, 85, 90])
        self._weekly(application, profile, None, "Z-Press (Seated Floor Overhead Press)", [40, 45, 50, 55, 60])
        self._weekly(application, profile, None, "Leg Extension", [60] * 8)
        self._weekly(application, profile, None, "Dead Bug", [None] * 10)
        self._weekly(application, profile, None, "Side Plank", [None] * 10)
        # A deload workout's first exercise has only 2 sets: not a signature lift.
        self._old_plan(application, profile, [[("Bodyweight Squat (Slow Tempo)", 2)]])
        self._weekly(application, profile, None, "Bodyweight Squats", [None] * 12)
        names = [l["name"] for l in self._lifts(application, profile, active_plan)]
        # Past signature lifts, most workouts first; never Dead Bug or Side Plank,
        # and no "first workout" tiles while lifts with history qualify.
        assert names == ["Z-Press (Seated Floor Overhead Press)", "Barbell Front Squat", "Sumo Dumbbell Deadlift"]

    def test_tile_uses_the_latest_logged_name_for_past_lifts(self, application, profile, active_plan):
        self._old_plan(application, profile, [[("Z-Press", 3)]])
        self._weekly(application, profile, None, "Z-Press", [40, 45], weeks_ago_first=4)
        self._weekly(application, profile, None, "Z-Press (Seated Floor Overhead Press)", [50], weeks_ago_first=0)
        z = self._lifts(application, profile, active_plan)[0]
        assert z["name"] == "Z-Press (Seated Floor Overhead Press)"
        assert len(z["values"]) == 3

    def test_new_user_falls_back_to_plan_lifts_done_once(self, application, profile, active_plan, upper_body):
        _dash_session(application, profile, date.today(), upper_body, sets=[("Bench Press", 1, 50, 10, 7)])
        bench = self._lifts(application, profile, active_plan)[0]
        assert bench["values"] == [72]     # 50 lb x 10 @ RPE 7
        assert bench["change"] is None and bench["points"] == ""

    def test_at_most_four(self, application, profile, active_plan, upper_body):
        self._old_plan(application, profile, [[("Deadlift", 3), ("Row", 3)]])
        for name in ("Bench Press", "Pull-Ups", "Squats", "Burpees", "Deadlift", "Row"):
            self._weekly(application, profile, upper_body, name, [50, 55, 60])
        assert len(self._lifts(application, profile, active_plan)) == 4

    def test_works_without_an_active_plan(self, application, profile):
        self._old_plan(application, profile, [[("Deadlift", 3)]])
        self._weekly(application, profile, None, "Deadlift", [100, 110, 120])
        assert [l["name"] for l in self._lifts(application, profile, None)] == ["Deadlift"]

    def test_strength_trend_averages_percent_change(self, application, profile, active_plan, upper_body):
        # Bench +5% then +10%; Squats has no workout in the middle week, so it carries 0% over, then +20%.
        self._weekly(application, profile, upper_body, "Bench Press", [99, 104, 109], weeks_ago_first=2)
        _dash_session(application, profile, _monday(3), upper_body, sets=[("Squats", 1, 300, 10, None)])
        self._weekly(application, profile, upper_body, "Squats", [300], weeks_ago_first=2)
        self._weekly(application, profile, upper_body, "Squats", [360], weeks_ago_first=0)
        with application.app_context():
            plan = db.session.get(WorkoutPlan, active_plan)
            trend = flask_app.get_strength_trend(flask_app.get_key_lifts(profile, plan))
        # Week -3: squat only (0%); then bench joins at 0%; then bench +5%, squat 0%; then +10% and +20%.
        assert trend["values"] == pytest.approx([0.0, 0.0, 2.5, 15.0], abs=0.5)
        assert trend["change"] == 15 and trend["start_label"] == _monday(3).strftime("%b")
        assert trend["points"]

    def test_no_strength_trend_without_two_weeks(self, application, profile, active_plan, upper_body):
        self._weekly(application, profile, upper_body, "Bench Press", [100])
        with application.app_context():
            plan = db.session.get(WorkoutPlan, active_plan)
            assert flask_app.get_strength_trend(flask_app.get_key_lifts(profile, plan)) is None

    def test_history_popup_includes_renamed_variants(self, application, profile, upper_body):
        self._weekly(application, profile, upper_body, "Incline Dumbbell Press", [40, 45], weeks_ago_first=3)
        self._weekly(application, profile, upper_body, "Incline Dumbbell Press (Stop at Upper Arms Parallel)",
                     [30], weeks_ago_first=0)
        with application.app_context():
            hist = flask_app.get_exercise_history(profile, "Incline Dumbbell Press (Stop at Upper Arms Parallel)")
        assert [h["volume"] for h in hist] == [400, 450, 300]


class TestWeekGrid:
    def _grid(self, application, profile_id):
        with application.app_context():
            return flask_app.get_week_grid(profile_id)

    def test_twelve_monday_first_weeks_ending_this_week(self, application, profile):
        grid = self._grid(application, profile)
        assert len(grid) == 12
        assert all(len(w["days"]) == 7 for w in grid)
        assert grid[-1]["days"][0]["date"] == _monday()
        assert grid[0]["days"][0]["date"] == _monday(11)
        today = [d for w in grid for d in w["days"] if d["is_today"]]
        assert len(today) == 1 and today[0]["date"] == date.today()
        assert all(d["is_future"] == (d["date"] > date.today()) for w in grid for d in w["days"])

    def test_sessions_are_colored_by_phase(self, application, profile, phased_plan, upper_body):
        ws_id = _dash_session(application, profile, _monday(1), upper_body, phase_name="Foundation")
        _dash_session(application, profile, _monday(1) + timedelta(days=1), upper_body, status="paused")
        cells = {d["date"]: d for w in self._grid(application, profile) for d in w["days"]}
        cell = cells[_monday(1)]["session"]
        assert cell["id"] == ws_id
        assert cell["color"] == flask_app.PHASE_COLORS[0]
        assert "Upper Body" in cell["title"] and "Foundation" in cell["title"]
        assert cells[_monday(1) + timedelta(days=1)]["session"] is None


class TestDashboardLayout:
    def test_month_calendar_is_replaced_by_the_week_grid(self, client, profile, active_plan):
        html = client.get("/").data.decode()
        assert "month-calendar" not in html and "mini-calendar" not in html
        assert 'id="weekGrid"' in html
        assert html.count('class="wg-day') == 84
        assert 'href="/calendar"' in html and "Full calendar" in html

    def test_start_workout_comes_before_the_numbers(self, client, profile, active_plan):
        html = client.get("/").data.decode()
        assert html.index("Start Workout") < html.index('id="dashStats"')

    def test_stat_tiles(self, client, application, profile, active_plan):
        for w in (1, 2):
            _full_week(application, profile, w)
        html = client.get("/").data.decode()
        stats = html[html.index('id="dashStats"'):]
        assert "Week streak" in stats and "Best: 2 weeks" in stats
        assert "Avg workout" in stats and "50" in stats
        assert "Last session" not in stats  # repeated the Next Up card (Tim, 2026-12-02)
        assert "PRs" in stats
        assert "Tap the clock after each set" in stats

    def test_rest_tile_shows_the_average(self, client, application, profile, upper_body):
        for d in (1, 2, 3):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 250), ("Bench Press", 3, 8, 380)],
                delta_days=d)
        stats = client.get("/").data.decode()
        stats = stats[stats.index('id="dashStats"'):]
        assert "1:53" in stats and "Plan 1:30" in stats

    def test_key_lift_tiles_open_the_history_chart(self, client, application, profile, active_plan, upper_body):
        for i in range(3):
            _dash_session(application, profile, _monday(2 - i), upper_body,
                          sets=[("Bench Press", 1, 100 + 5 * i, 10, 7)])
        html = client.get("/").data.decode()
        assert 'id="keyLifts"' in html
        tile = html[html.index('data-exercise-name="Bench Press"'):]
        tile = tile[:tile.index("</button>")]
        assert "3 workouts" in tile and " lb since " in tile
        assert 'data-exercise-name="Bench Press"' in html
        assert "openExerciseHistory(this.dataset.exerciseName)" in html
        assert 'id="exerciseHistoryModal"' in html
        assert "<polyline" in html

    def test_calendar_page_shows_the_week_streak(self, client, application, profile, active_plan):
        for w in (1, 2):
            _full_week(application, profile, w)
        html = client.get("/calendar").data.decode()
        assert "Week streak: <strong>2</strong>" in html

    def test_strength_trend_card(self, client, application, profile, active_plan, upper_body):
        for name in ("Bench Press", "Squats"):
            for i, w in enumerate((100, 110, 120)):
                _dash_session(application, profile, _monday(2 - i), upper_body, sets=[(name, 1, w, 10, None)])
        html = client.get("/").data.decode()
        assert 'id="strengthTrend"' in html and "+20%" in html
        assert html.index('id="keyLifts"') < html.index('id="strengthTrend"') < html.index('id="weekGrid"')

    def test_variation_switch_is_marked(self, client, application, profile, active_plan, upper_body):
        _dash_session(application, profile, _monday(2), upper_body, sets=[("Bench Press", 1, 100, 10, 7)])
        _dash_session(application, profile, _monday(1), upper_body, sets=[("Bench Press", 1, 105, 10, 7)])
        _dash_session(application, profile, _monday(0), upper_body, sets=[("Bench Press (Paused)", 1, 90, 10, 7)])
        html = client.get("/").data.decode()
        assert 'class="lift-switch"' in html and "variation changed" in html

    def test_a_lift_done_once_says_so(self, client, application, profile, active_plan, upper_body):
        _dash_session(application, profile, date.today(), upper_body, sets=[("Bench Press", 1, 50, 10, 7)])
        html = client.get("/").data.decode()
        tile = html[html.index('data-exercise-name="Bench Press"'):]
        tile = tile[:tile.index("</button>")]
        assert "First workout" in tile and "<polyline" not in tile

    def test_no_key_lifts_without_history(self, client, profile, active_plan):
        assert 'id="keyLifts"' not in client.get("/").data.decode()


# ---------------------------------------------------------------------------
# Personal records tile, replacing "Last session" (2026-12-02)
# ---------------------------------------------------------------------------

def _pr_session(application, profile_id, planned_workout_id, sets, days_ago):
    """sets: (exercise, weight or None, reps)."""
    with application.app_context():
        ws = WorkoutSession(user_id=profile_id, planned_workout_id=planned_workout_id,
                            date=date.today() - timedelta(days=days_ago), status="completed")
        db.session.add(ws)
        db.session.flush()
        for i, (name, weight, reps) in enumerate(sets, 1):
            db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=i,
                                     weight_lbs=weight, reps_completed=reps))
        db.session.commit()


def _prs(application, profile_id):
    with application.app_context():
        return flask_app.get_recent_prs(profile_id)


class TestRecentPRs:
    """The fourth dashboard tile counts personal records in the last 30 days:
    a set heavier than any before, or more reps at the heaviest weight (most
    reps for bodyweight), matched across plans by exercise_family()."""

    def test_counts_new_bests_in_the_last_30_days(self, application, profile, upper_body):
        _pr_session(application, profile, upper_body, [("Bench Press", 135, 10)], 40)
        _pr_session(application, profile, upper_body, [("Bench Press", 145, 8)], 10)
        _pr_session(application, profile, upper_body,
                    [("Bench Press", 145, 9), ("Bench Press", 145, 7)], 5)
        _pr_session(application, profile, upper_body, [("Bench Press", 140, 10)], 2)
        prs = _prs(application, profile)
        assert prs["count"] == 2
        assert prs["latest"]["name"] == "Bench Press"
        assert (prs["latest"]["weight"], prs["latest"]["reps"]) == (145, 9)
        assert prs["latest"]["date"] == date.today() - timedelta(days=5)

    def test_first_time_is_not_a_record(self, application, profile, upper_body):
        _pr_session(application, profile, upper_body, [("Bench Press", 135, 10)], 3)
        assert _prs(application, profile)["count"] == 0

    def test_bodyweight_counts_reps(self, application, profile, upper_body):
        _pr_session(application, profile, upper_body, [("Pull-Ups", None, 8)], 20)
        _pr_session(application, profile, upper_body, [("Pull-Ups", None, 10)], 1)
        prs = _prs(application, profile)
        assert prs["count"] == 1
        assert prs["latest"]["weight"] is None and prs["latest"]["reps"] == 10

    def test_renamed_variant_shares_history(self, application, profile, upper_body):
        _pr_session(application, profile, upper_body, [("Incline DB Press", 50, 10)], 20)
        _pr_session(application, profile, upper_body,
                    [("Incline Dumbbell Press (Stop at Upper Arms Parallel)", 45, 10)], 1)
        assert _prs(application, profile)["count"] == 0

    def test_warm_up_and_cool_down_dont_count(self, application, profile, upper_body):
        with application.app_context():
            db.session.add(PlannedExercise(planned_workout_id=upper_body, exercise_name="Arm Circles",
                                           sets_prescribed=1, reps_prescribed="10",
                                           exercise_type="warmup"))
            db.session.commit()
        _pr_session(application, profile, upper_body, [("Arm Circles", None, 10)], 20)
        _pr_session(application, profile, upper_body, [("Arm Circles", None, 20)], 1)
        assert _prs(application, profile)["count"] == 0

    def test_tile_shows_count_and_latest(self, client, application, profile, upper_body):
        _pr_session(application, profile, upper_body, [("Bench Press", 135, 10)], 20)
        _pr_session(application, profile, upper_body, [("Bench Press", 145, 8)], 1)
        html = client.get("/").data.decode()
        stats = html[html.index('id="dashStats"'):]
        stats = stats[:stats.index('id="keyLifts"') if 'id="keyLifts"' in stats else len(stats)]
        assert "PRs · last 30 days" in stats
        assert "Bench Press 145 lbs × 8" in stats

    def test_tile_without_records(self, client, profile, active_plan):
        stats = client.get("/").data.decode()
        stats = stats[stats.index('id="dashStats"'):]
        assert "PRs · last 30 days" in stats
        assert "No new bests yet" in stats

    def test_rest_tile_says_how_many_workouts(self, client, application, profile, upper_body):
        _rest_session(application, profile, upper_body, [
            ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 250)], delta_days=1)
        stats = client.get("/").data.decode()
        stats = stats[stats.index('id="dashStats"'):]
        assert "Avg rest between sets · 1 workout<" in stats


class TestRestTrendChart:
    """The average-rest tile draws each workout's average rest over the last
    12 workouts with clock taps, with the planned rest as a dashed line (Tim,
    2026-12-02)."""

    def _sessions(self, application, profile, upper_body, n, gap=160):
        for d in range(n):
            # 10-rep sets: rest = gap - 30
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 100 + gap + d)], delta_days=n - d)

    def test_one_point_per_workout_oldest_first(self, application, profile, upper_body):
        self._sessions(application, profile, upper_body, 3)
        trend = _rest_stats(application, profile)["trend"]
        assert [t["rest"] for t in trend] == [130, 131, 132]
        assert all(t["planned"] == 90 for t in trend)
        assert trend[0]["date"] < trend[-1]["date"]

    def test_covers_the_last_12_workouts(self, application, profile, upper_body):
        self._sessions(application, profile, upper_body, 14)
        stats = _rest_stats(application, profile)
        assert len(stats["trend"]) == 12 and stats["sessions"] == 12
        assert stats["trend"][-1]["rest"] == 130 + 13

    def test_workout_without_usable_gaps_is_skipped(self, application, profile, upper_body):
        self._sessions(application, profile, upper_body, 2)
        _rest_session(application, profile, upper_body, [("Bench Press", 1, 10, 100)], delta_days=0)
        assert len(_rest_stats(application, profile)["trend"]) == 2

    def test_rest_and_plan_lines_share_one_scale(self, application, profile, upper_body):
        self._sessions(application, profile, upper_body, 3)
        stats = _rest_stats(application, profile)
        rest_y = [float(p.split(",")[1]) for p in stats["points"].split()]
        plan_y = [float(p.split(",")[1]) for p in stats["plan_points"].split()]
        assert len(rest_y) == len(plan_y) == 3
        assert max(rest_y) < min(plan_y)   # rest (130 s+) sits above plan (90 s): smaller y

    def test_tile_draws_the_chart(self, client, application, profile, upper_body):
        self._sessions(application, profile, upper_body, 3)
        html = client.get("/").data.decode()
        stats = html[html.index('id="dashStats"'):]
        tile = stats[stats.index('id="restTrend"') - 200:]
        tile = tile[:tile.index("</svg>")]
        assert 'class="rest-spark"' in tile
        assert 'class="rest-line"' in tile and 'class="rest-plan-line"' in tile
        assert "Last 3 workouts" in stats

    def test_tile_without_taps_has_no_chart(self, client, profile, active_plan):
        assert 'id="restTrend"' not in client.get("/").data.decode()


class TestRestTrendChartNeedsTwoWorkouts:
    """One workout drew a lone, stretched dot (Tim, 2026-12-02): the chart
    waits for 2 workouts, and the latest-point dot stays round."""

    def test_one_tapped_workout_has_no_chart(self, client, application, profile, upper_body):
        _rest_session(application, profile, upper_body, [
            ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 260)], delta_days=1)
        html = client.get("/").data.decode()
        stats = html[html.index('id="dashStats"'):]
        assert 'id="restTrend"' not in html
        assert "Chart starts after 2 workouts" in stats

    def test_dot_is_not_stretched(self, client, application, profile, upper_body):
        for d in (1, 2):
            _rest_session(application, profile, upper_body, [
                ("Bench Press", 1, 10, 100), ("Bench Press", 2, 10, 260)], delta_days=d)
        html = client.get("/").data.decode()
        svg = html[html.index('id="restTrend"'):]
        svg = svg[:svg.index("</svg>")]
        assert "<circle" not in svg   # a circle stretches with preserveAspectRatio="none"
        dot = svg[svg.index('class="rest-dot"'):]
        assert 'vector-effect="non-scaling-stroke"' in dot[:dot.index(">")]


class TestHalfStepRPE:
    """Tim (2026-12-11): the RPE dropdown also offers 7.5, 8.5 and 9.5
    (RIR-based scale: 9.5 = no more reps, 8.5 = maybe 2 left, 7.5 = maybe 3)."""

    def _form(self, application, rpes):
        items = [("overall_feeling", "4"), ("session_notes", "")]
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            items.append(("planned_workout_id", str(pw.id)))
        for i, rpe in enumerate(rpes, start=1):
            items += [("exercise_name", "Bench Press"), ("set_number", str(i)),
                      ("weight", "135"), ("reps", "8"), ("rpe", rpe), ("set_notes", "")]
        return MultiDict(items)

    def _saved_rpes(self, application):
        with application.app_context():
            return [s.rpe for s in LoggedSet.query.order_by(LoggedSet.set_number).all()]

    def test_dropdown_offers_half_steps_in_order(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        menu = html[html.index('id="rpeMenu"'):]
        menu = menu[:menu.index("</div>")]
        values = [v.split('"')[0] for v in menu.split('data-value="')[1:]]
        # Highest first, so the values used most (7-10) are at the top on a phone.
        assert values == ["10", "9.5", "9", "8.5", "8", "7.5", "7", "6", "5", "4",
                          "3", "2", "1", ""]

    def test_half_step_rpe_is_saved(self, client, application, profile, active_plan):
        client.post("/workout/log", data=self._form(application, ["7.5", "8.5", "9.5"]))
        assert self._saved_rpes(application) == [7.5, 8.5, 9.5]

    def test_out_of_range_or_off_scale_rpe_is_dropped(self, client, application, profile, active_plan):
        client.post("/workout/log", data=self._form(application, ["11", "0", "8.3", "abc"]))
        assert self._saved_rpes(application) == [None, None, None, None]

    def test_session_detail_shows_half_and_whole_steps_cleanly(self, client, application,
                                                                profile, active_plan):
        client.post("/workout/log", data=self._form(application, ["8.5", "8"]))
        with application.app_context():
            sid = WorkoutSession.query.first().id
        html = client.get(f"/history/{sid}").data.decode()
        assert "<td>8.5</td>" in html
        assert "<td>8</td>" in html
        assert "8.0" not in html

    def test_resumed_workout_keeps_half_step_selected(self, client, application, profile, active_plan):
        form = self._form(application, ["9.5"])
        client.post("/workout/pause", data=form)
        with application.app_context():
            ws_id = WorkoutSession.query.one().id
        html = client.get(f"/workout/resume/{ws_id}").data.decode()
        assert re.search(r'<input[^>]*name="rpe"[^>]*value="9.5"', html)

    def test_estimated_strength_uses_half_step_reserve(self):
        # RPE 8.5 leaves 1.5 reps in reserve: 100 x (1 + 9.5 / 30)
        assert flask_app.estimated_strength(100, 8, 8.5) == pytest.approx(100 * (1 + 9.5 / 30))

    def test_trainer_prompt_formats_half_and_whole_steps(self):
        recent = [{"date": date.today(), "sets": {
            1: {"weight": 135.0, "reps": 10, "rpe": 8.5},
            2: {"weight": 135.0, "reps": 9, "rpe": 8.0}}}]
        text = flask_app._format_recent_performance(recent)
        assert "@RPE 8.5" in text and "@RPE 8," not in text
        assert text.endswith("@RPE 8")


class TestRPEEntry:
    """Tim (2026-12-11): typing "7.5" into the RPE dropdown didn't work, and a
    dropdown sized to its longest description was far too wide. RPE is now a
    narrow text box that shows only the number, with its own pick list
    (#rpeMenu) that shows each value's meaning; only the number is stored."""

    def _page(self, client):
        return client.get("/workout/today").data.decode()

    def _menu(self, html):
        menu = html[html.index('id="rpeMenu"'):]
        return menu[:menu.index("</div>")]

    def test_rpe_is_a_narrow_typed_box_not_a_select(self, client, profile, active_plan):
        html = self._page(client)
        assert '<select name="rpe"' not in html
        boxes = re.findall(r'<input[^>]*name="rpe"[^>]*>', html)
        assert boxes
        for box in boxes:
            assert 'type="text"' in box and 'inputmode="decimal"' in box
            assert 'class="rpe-input"' in box and 'autocomplete="off"' in box

    def test_one_pick_list_describes_each_value(self, client, profile, active_plan):
        html = self._page(client)
        assert html.count('id="rpeMenu"') == 1
        menu = self._menu(html)
        for value, words in [("10", "max effort"), ("9.5", "no more reps"), ("9", "1 rep left"),
                             ("8.5", "maybe 2 left"), ("8", "2 reps left"), ("7.5", "maybe 3 left"),
                             ("7", "3 reps left"), ("6", "4-6 left"), ("2", "warm-up")]:
            item = menu[menu.index(f'data-value="{value}"'):]
            item = item[:item.index("</button>")]
            assert words in item, (value, item)

    def test_pick_list_is_outside_the_form(self, client, profile, active_plan):
        html = self._page(client)
        form_end = html.index("</form>", html.index('id="workoutForm"'))
        assert html.index('id="rpeMenu"') > form_end

    def test_typed_entry_script(self, client, profile, active_plan):
        html = self._page(client)
        for fn in ("function openRpeMenu(", "function commitRpeInput(", "function snapRpe("):
            assert fn in html
        assert "function rpeTypeAhead(" not in html

    def test_box_is_narrow(self):
        css = open(os.path.join(os.path.dirname(flask_app.__file__), "static", "style.css")).read()
        rule = css[css.index(".log-table input.rpe-input"):]
        rule = rule[:rule.index("}")]
        assert "width: 3.5rem" in rule and "min-width: 0" in rule

    def test_rpe_choices_have_descriptions(self):
        assert [v for v, _ in flask_app.RPE_DESCRIPTIONS] == flask_app.RPE_CHOICES
        assert dict(flask_app.RPE_DESCRIPTIONS)[9.5].startswith("no more reps")


class TestCoachTiming:
    """The coach misread rest and workout length (Tim, 2026-12-13): it treated
    all the time between two rest-clock taps as rest, though that gap also holds
    the next set, and it held the whole workout to the 45-minute target that
    only covers the main section."""

    def _snapshot(self, elapsed=3000):
        # Warm-up ends at 600 s; main sets of 10 reps (30 s of work) tapped 150 s apart.
        return {
            "elapsed_seconds": elapsed,
            "exercises": [
                {"name": "Band Pull-Aparts", "section": "warmup", "sets": [
                    {"weight": "", "reps": "15", "rest_at": "300"},
                    {"weight": "", "reps": "15", "rest_at": "600"}]},
                {"name": "Bench Press", "section": "main", "sets": [
                    {"weight": "135", "reps": "10", "rest_at": "700"},
                    {"weight": "135", "reps": "10", "rest_at": "850"},
                    {"weight": "", "reps": "", "rest_at": ""}]},
            ],
        }

    def test_rest_takes_out_the_next_sets_work(self):
        import ai
        text = ai.format_live_snapshot(self._snapshot())
        # 850 - 700 = 150 s between taps, minus 10 reps x 3 s = 120 s of rest.
        assert "set 1: 135 lbs x 10 reps, rested ~120 s after it" in text
        assert "rested ~150 s" not in text
        # The last tapped set has no next set yet.
        assert "set 2: 135 lbs x 10 reps;" in text or text.rstrip().endswith("set 2: 135 lbs x 10 reps")

    def test_status_splits_warmup_from_main(self):
        import ai
        text = ai.format_live_snapshot(self._snapshot(elapsed=3000))
        header = text.splitlines()[0]
        assert "50 min in" in header
        assert "warm-up 10 min" in header
        # Main started when the warm-up ended (600 s) and is still going at 3000 s.
        assert "main workout 40 min so far" in header

    def test_snapshot_without_sections_or_taps_is_unchanged(self):
        import ai
        text = ai.format_live_snapshot(_SNAPSHOT)
        assert "rested" not in text
        assert "main workout" not in text.splitlines()[0]

    def test_workout_timing_finished_session(self):
        import ai
        sets = [
            {"section": "warmup", "rest_at": 300, "reps": 15},
            {"section": "main", "rest_at": 700, "reps": 10},
            {"section": "main", "rest_at": 2400, "reps": 10},
            {"section": "cooldown", "rest_at": 2700, "reps": 1},
        ]
        sections, rests = ai.workout_timing(sets)
        assert sections == {"warmup": 300, "main": 2100, "cooldown": 300}
        assert rests[1] == 2400 - 700 - 30

    def test_superset_b_reps_count_as_work(self):
        import ai
        _, rests = ai.workout_timing([
            {"section": "main", "rest_at": 100, "reps": 10},
            {"section": "main", "rest_at": 250, "reps": 10, "reps_b": 10},
        ])
        assert rests[0] == 150 - 60

    def test_system_prompt_says_target_is_main_only_and_how_rest_is_measured(
            self, application, profile, upper_body):
        import ai
        with application.app_context():
            ctx = flask_app.build_trainer_context(UserProfile.query.get(profile),
                                                  PlannedWorkout.query.get(upper_body))
            text = ai._trainer_system_prompt(UserProfile.query.get(profile), ctx)
        assert "main workout only" in text
        assert "warm-up and cool-down" in text
        assert "between two rest-clock taps" in text

    def test_page_sends_sections_and_clock_taps(self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function coachSnapshot"):]
        body = body[:body.index("\n}\n")]
        assert "rest_at" in body
        assert "section" in body

    def test_long_rest_counts_from_the_clock_and_allows_for_the_next_set(
            self, client, profile, active_plan):
        html = client.get("/workout/today").data.decode()
        body = html[html.index("function checkCoachTimers"):]
        body = body[:body.index("\n}\n")]
        assert "lastTapAt" in body
        assert "work_allowance" in body

    def test_long_rest_takes_out_the_work_allowance(self, client, application, profile, upper_body):
        mock_client = _mock_chat_client("Back to it.")
        event = {"type": "long_rest", "exercise": "Bench Press", "prescribed_rest": 90}
        with patch("ai.get_client", return_value=mock_client):
            # 200 s since the set ended, but ~60 s of that may be the next set:
            # 140 s of rest is under the normal threshold (max(180, 150)).
            r = _checkin(client, upper_body, dict(event, seconds=200, work_allowance=60))
        assert r.get_json()["skipped"] == "not_notable"
        with patch("ai.get_client", return_value=mock_client):
            r = _checkin(client, upper_body, dict(event, seconds=300, work_allowance=60))
        assert r.get_json()["message"] == "Back to it."
        with application.app_context():
            context = TrainerChatMessage.query.one().context
        assert "4 min 0 s of rest" in context

    def test_history_tools_report_main_minutes_and_rest(self, application, profile, transition_workout):
        import coach_tools
        _rest_session(application, profile, transition_workout, [
            ("Band Pull-Aparts", 1, 15, 300), ("Band Pull-Aparts", 2, 15, 600),
            ("Leg Extension", 1, 10, 700), ("Leg Extension", 2, 10, 2400),
            ("Wall Calf Stretch", 1, 1, 2700)], delta_days=1)
        tools = coach_tools.HistoryTools(profile)
        with application.app_context():
            listed = json.loads(tools.run("list_past_workouts", {}))["workouts"][0]
            details = json.loads(tools.run("get_workout_details", {"session_id": listed["session_id"]}))
        assert listed["duration_minutes"] == 50
        assert listed["main_minutes"] == 30
        leg = next(e for e in details["exercises"] if e["name"] == "Leg Extension")
        assert "rested ~1670 s after it" in leg["sets"][0]


# ---------------------------------------------------------------------------
# Suggested weight and reps (prefill), Tim 2026-12-13
# ---------------------------------------------------------------------------

def _last(*sets):
    """get_last_performance()-shaped sets: (weight, reps, rpe) per set."""
    return {i: {"weight": w, "reps": r, "rpe": rpe, "weight_b": None, "reps_b": None, "notes": ""}
            for i, (w, r, rpe) in enumerate(sets, start=1)}


class TestSuggestSets:
    """suggest_sets(): last time's numbers plus double progression."""

    def _suggest(self, last, reps="8-10", sets=3, **kw):
        from app import suggest_sets
        return suggest_sets(last, reps, sets, **kw)

    def test_adds_weight_when_every_set_hit_the_top_at_easy_rpe(self):
        s = self._suggest(_last((135, 10, 7), (135, 10, 7), (135, 10, 7)))
        assert [(v["weight"], v["reps"]) for v in s.values()] == [(140, 8)] * 3

    def test_fixed_reps_add_weight_at_rpe_7(self):
        s = self._suggest(_last((50, 8, 7), (50, 8, 7), (50, 8, 6.5)), reps="8")
        assert s[1]["weight"] == 55 and s[1]["reps"] == 8

    def test_hard_top_sets_keep_the_weight(self):
        s = self._suggest(_last((135, 10, 9), (135, 10, 9), (135, 10, 9)))
        assert [(v["weight"], v["reps"]) for v in s.values()] == [(135, 10)] * 3

    def test_one_more_rep_inside_the_range(self):
        s = self._suggest(_last((135, 10, 7.5), (135, 9, 7.5), (135, 8, 9.5)))
        assert [(v["weight"], v["reps"]) for v in s.values()] == [(135, 10), (135, 10), (135, 8)]

    def test_rpe_8_keeps_the_reps(self):
        # Tim, 2026-12-18: reps went up on a set logged at RPE 8.
        s = self._suggest(_last((135, 9, 8), (135, 8, 8), (135, 8, 7)))
        assert [v["reps"] for v in s.values()] == [9, 8, 9]

    def test_rep_threshold_follows_the_profile_rule(self):
        s = self._suggest(_last((135, 9, 8.5), (135, 9, 9)), sets=2, max_rpe=8)
        assert [v["reps"] for v in s.values()] == [10, 9]

    def test_missing_rpe_counts_as_easy(self):
        s = self._suggest(_last((135, 10, None), (135, 10, None), (135, 10, None)))
        assert s[1]["weight"] == 140

    def test_light_weights_go_up_by_2_5(self):
        s = self._suggest(_last((15, 10, 7), (15, 10, 7), (15, 10, 7)))
        assert s[1]["weight"] == 17.5

    def test_bodyweight_adds_a_rep_and_keeps_no_weight(self):
        s = self._suggest(_last((None, 10, 7), (None, 10, 7), (None, 10, 7)), reps="6-10")
        assert s[1]["weight"] is None and s[1]["reps"] == 11

    def test_extra_sets_repeat_the_last_suggestion(self):
        s = self._suggest(_last((135, 9, 8), (135, 8, 8)), sets=4)
        assert sorted(s) == [1, 2, 3, 4]
        assert s[3] == s[2] == s[4]

    def test_unparseable_reps_repeat_last_time(self):
        s = self._suggest(_last((25, 30, 6)), reps="AMRAP", sets=1)
        assert (s[1]["weight"], s[1]["reps"]) == (25, 30)

    def test_warmup_repeats_last_time(self):
        s = self._suggest(_last((10, 10, 5)), reps="8-10", sets=1, progress=False)
        assert (s[1]["weight"], s[1]["reps"]) == (10, 10)

    def test_recovery_cuts_the_weight_and_keeps_reps(self):
        s = self._suggest(_last((135, 10, 7), (135, 10, 7), (135, 10, 7)), recovery_cut=0.4)
        assert (s[1]["weight"], s[1]["reps"]) == (80, 10)

    def test_superset_b_repeats_last_time(self):
        last = _last((135, 10, 7))
        last[1].update(weight_b=30, reps_b=12)
        s = self._suggest(last, sets=1)
        assert (s[1]["weight_b"], s[1]["reps_b"]) == (30, 12)


class TestRecoveryCut:
    def test_reads_the_percent_from_the_phase(self):
        from app import recovery_cut
        assert recovery_cut("Deload week: reduce all working weights by 40%, drop to 2 sets") == 0.4
        assert recovery_cut("2 sets at 30% lighter") == 0.3

    def test_defaults_to_40_percent(self):
        from app import recovery_cut
        assert recovery_cut("Lighter week") == 0.4
        assert recovery_cut(None) == 0.4


class TestPrefillOnWorkoutPage:
    def _upper(self, application):
        with application.app_context():
            return PlannedWorkout.query.filter_by(day_of_week="Workout A").first().id

    def test_suggestions_are_placeholders_marked_prefill(self, client, application, profile, active_plan):
        log_session(application, profile, self._upper(application), [("Bench Press", 3)], delta_days=2)
        html = client.get("/workout/today?show=0").data.decode()
        prefill = json.loads(re.search(r"const PREFILL = (.*);", html).group(1))
        # 135 x 10 at RPE 7 on an 8-10 range: add 5 lbs, back to 8 reps
        assert prefill["Bench Press"]["normal"]["1"] == {"weight": 140, "reps": 8, "weight_b": None, "reps_b": None}
        assert 'value="140"' not in html  # a placeholder, never a value until confirmed

    def test_no_history_prefills_the_plans_reps_only(self, client, profile, active_plan):
        html = client.get("/workout/today?show=0").data.decode()
        prefill = json.loads(re.search(r"const PREFILL = (.*);", html).group(1))
        assert prefill["Bench Press"]["normal"]["1"] == {"weight": None, "reps": 8, "weight_b": None, "reps_b": None}

    def test_setting_off_hides_prefill(self, client, application, profile, active_plan):
        log_session(application, profile, self._upper(application), [("Bench Press", 3)], delta_days=2)
        with application.app_context():
            UserProfile.query.get(profile).prefill_suggestions = False
            db.session.commit()
        html = client.get("/workout/today?show=0").data.decode()
        assert "const PREFILL = {};" in html

    def test_recovery_phase_suggestions_come_from_the_last_progressive_workout(
            self, client, application, profile, phased_plan):
        pw = self._upper(application)
        ws = log_session(application, profile, pw, [("Bench Press", 3)], delta_days=4)
        deload = log_session(application, profile, pw, [("Bench Press", 2)], delta_days=2)
        with application.app_context():
            WorkoutSession.query.get(ws).phase_name = "Foundation"
            d = WorkoutSession.query.get(deload)
            d.phase_name = "Recovery Week 1"
            for s in d.logged_sets:
                s.weight_lbs = 80
            db.session.commit()
            from app import get_prefill_suggestions, get_profile
            p = UserProfile.query.get(profile)
            exercises = PlannedExercise.query.filter_by(planned_workout_id=pw).all()
            plan = WorkoutPlan.query.get(phased_plan)
            sug = get_prefill_suggestions(p, exercises, plan)
        assert sug["Bench Press"]["normal"]["1"]["weight"] == 140
        assert sug["Bench Press"]["recovery"]["1"]["weight"] == 80


class TestPrefillSetting:
    def test_defaults_on(self, application, profile):
        with application.app_context():
            assert UserProfile.query.get(profile).prefill_suggestions is True

    def test_profile_form_turns_it_off_and_on(self, client, application, profile):
        form = {"name": "Tim", "age": "35", "sex": "Male",
                "fitness_level": "Intermediate", "goals": "Build muscle"}
        assert 'name="prefill_suggestions"' in client.get("/setup").data.decode()
        client.post("/setup", data=form)  # an unticked checkbox posts nothing
        with application.app_context():
            assert UserProfile.query.get(profile).prefill_suggestions is False
        client.post("/setup", data=dict(form, prefill_suggestions="on"))
        with application.app_context():
            assert UserProfile.query.get(profile).prefill_suggestions is True

    def test_startup_migration_adds_the_column(self):
        src = _read("app.py")
        assert "ADD COLUMN prefill_suggestions BOOLEAN" in src

    def test_prefill_color_token_has_a_dark_value(self):
        css = _read("static/style.css")
        assert css.count("--prefill-text:") == 3


class TestPrefillRulesInProfile:
    """Tim 2026-12-13: the add-weight RPE, the weight steps and the default
    deload cut are adjustable on Edit Profile."""
    FORM = {"name": "Tim", "age": "35", "sex": "Male", "fitness_level": "Intermediate",
            "goals": "Build muscle", "prefill_suggestions": "on"}

    def _suggest(self, last, **kw):
        from app import suggest_sets
        return suggest_sets(last, "8-10", 3, **kw)

    def test_defaults(self, application, profile):
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert (p.prefill_max_rpe, p.prefill_weight_step, p.prefill_light_step, p.prefill_deload_pct) \
                == (7, 5, 2.5, 40)

    def test_max_rpe_is_used(self):
        last = _last((135, 10, 8), (135, 10, 8), (135, 10, 8))
        assert self._suggest(last)[1]["weight"] == 135
        assert self._suggest(last, max_rpe=8)[1]["weight"] == 140

    def test_weight_steps_are_used(self):
        last = _last((135, 10, 7), (135, 10, 7), (135, 10, 7))
        assert self._suggest(last, step=10)[1]["weight"] == 145
        light = _last((15, 10, 7), (15, 10, 7), (15, 10, 7))
        assert self._suggest(light, light_step=5)[1]["weight"] == 20

    def test_default_deload_pct_is_used_when_the_phase_doesnt_say(self):
        from app import recovery_cut
        assert recovery_cut("Lighter week", default=0.3) == 0.3
        assert recovery_cut("reduce by 40%", default=0.3) == 0.4

    def test_profile_form_saves_them(self, client, application, profile):
        page = client.get("/setup").data.decode()
        for field in ("prefill_max_rpe", "prefill_weight_step", "prefill_light_step", "prefill_deload_pct"):
            assert f'name="{field}"' in page
        client.post("/setup", data=dict(self.FORM, prefill_max_rpe="8.5", prefill_weight_step="10",
                                        prefill_light_step="5", prefill_deload_pct="30"))
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert (p.prefill_max_rpe, p.prefill_weight_step, p.prefill_light_step, p.prefill_deload_pct) \
                == (8.5, 10, 5, 30)

    def test_bad_values_are_refused(self, client, application, profile):
        r = client.post("/setup", data=dict(self.FORM, prefill_weight_step="0"), follow_redirects=True)
        assert b"Weight step" in r.data
        with application.app_context():
            assert UserProfile.query.get(profile).prefill_weight_step == 5

    def test_workout_page_uses_the_profile(self, client, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first().id
            UserProfile.query.get(profile).prefill_weight_step = 10
            db.session.commit()
        log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)
        html = client.get("/workout/today?show=0").data.decode()
        prefill = json.loads(re.search(r"const PREFILL = (.*);", html).group(1))
        assert prefill["Bench Press"]["normal"]["1"]["weight"] == 145

    def test_startup_migration_adds_the_columns(self):
        src = _read("app.py")
        assert 'ALTER TABLE user_profile ADD COLUMN {col} {ddl}' in src
        for col in ("prefill_max_rpe", "prefill_weight_step", "prefill_light_step", "prefill_deload_pct"):
            assert f'("{col}", "' in src


class TestPrefillWithoutHistory:
    """Tim 2026-12-13: with no history, suggest the plan's reps (no weight)."""

    def _sug(self, application, profile, plan_id, day="Workout A"):
        from app import get_prefill_suggestions
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week=day).first()
            exercises = PlannedExercise.query.filter_by(planned_workout_id=pw.id).all()
            return get_prefill_suggestions(UserProfile.query.get(profile), exercises,
                                           WorkoutPlan.query.get(plan_id))

    def test_bottom_of_the_range_and_no_weight(self, application, profile, active_plan):
        sug = self._sug(application, profile, active_plan)
        assert sug["Bench Press"]["normal"] == {
            str(n): {"weight": None, "reps": 8, "weight_b": None, "reps_b": None} for n in (1, 2, 3)}
        assert sug["Bench Press"]["recovery"] == sug["Bench Press"]["normal"]

    def test_fixed_reps(self, application, profile, active_plan):
        assert self._sug(application, profile, active_plan, "Workout C")["Burpees"]["normal"]["1"]["reps"] == 10

    def test_no_numbers_no_suggestion(self, application, profile, active_plan):
        with application.app_context():
            ex = PlannedExercise.query.filter_by(exercise_name="Pull-Ups").first()
            ex.reps_prescribed = "AMRAP"
            db.session.commit()
        assert "Pull-Ups" not in self._sug(application, profile, active_plan)

    def test_history_still_wins(self, application, profile, active_plan):
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first().id
        log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)
        assert self._sug(application, profile, active_plan)["Bench Press"]["normal"]["1"]["weight"] == 140

    def test_setting_off(self, application, profile, active_plan):
        with application.app_context():
            UserProfile.query.get(profile).prefill_suggestions = False
            db.session.commit()
        assert self._sug(application, profile, active_plan) == {}


class TestPrefillPhaseRepsAndEmptyHistory:
    """Tim 2026-12-13 (Incline Dumbbell Press): reps written per phase, and a
    past workout that saved the exercise's sets empty."""
    PHASES = [
        {"phase_name": "Foundation", "phase_type": "progressive"},
        {"phase_name": "Recovery Week 1", "phase_type": "recovery"},
        {"phase_name": "Build Phase", "phase_type": "progressive"},
        {"phase_name": "Recovery Week 2", "phase_type": "recovery"},
        {"phase_name": "Peak", "phase_type": "progressive"},
    ]
    REPS = "Foundation: 12-15 / Build: 10-12 / Peak: 8-10"

    def test_phase_reps(self):
        from app import phase_reps
        assert phase_reps(self.REPS, "Foundation", self.PHASES) == "12-15"
        assert phase_reps(self.REPS, "Build Phase", self.PHASES) == "10-12"
        assert phase_reps(self.REPS, "Peak", self.PHASES) == "8-10"
        # a recovery week uses the phase before it
        assert phase_reps(self.REPS, "Recovery Week 2", self.PHASES) == "10-12"
        # unknown phase or none: the first one
        assert phase_reps(self.REPS, None, self.PHASES) == "12-15"
        assert phase_reps("8-12", "Peak", self.PHASES) == "8-12"

    def _plan_with_phase_reps(self, application, plan_id):
        with application.app_context():
            plan = WorkoutPlan.query.get(plan_id)
            data = json.loads(plan.plan_json)
            data["phases"] = self.PHASES
            plan.plan_json = json.dumps(data)
            ex = PlannedExercise.query.filter_by(exercise_name="Bench Press").first()
            ex.reps_prescribed = self.REPS
            db.session.commit()
            return ex.planned_workout_id

    def _sug(self, application, profile, plan_id, pw, phase):
        from app import get_prefill_suggestions
        with application.app_context():
            exercises = PlannedExercise.query.filter_by(planned_workout_id=pw).all()
            return get_prefill_suggestions(UserProfile.query.get(profile), exercises,
                                           WorkoutPlan.query.get(plan_id), phase_name=phase)

    def test_no_history_uses_the_phase_reps(self, application, profile, active_plan):
        pw = self._plan_with_phase_reps(application, active_plan)
        assert self._sug(application, profile, active_plan, pw, "Build Phase")["Bench Press"]["normal"]["1"]["reps"] == 10

    def test_progression_uses_the_phase_range(self, application, profile, active_plan):
        pw = self._plan_with_phase_reps(application, active_plan)
        log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)  # 135 x 10 @ 7
        sug = self._sug(application, profile, active_plan, pw, "Peak")["Bench Press"]["normal"]["1"]
        assert (sug["weight"], sug["reps"]) == (140, 8)

    def test_empty_past_sets_are_skipped(self, application, profile, active_plan):
        pw = self._plan_with_phase_reps(application, active_plan)
        log_session(application, profile, pw, [("Bench Press", 3)], delta_days=9)
        empty = log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)
        with application.app_context():
            for s in WorkoutSession.query.get(empty).logged_sets:
                s.weight_lbs = s.reps_completed = s.rpe = None
            db.session.commit()
        sug = self._sug(application, profile, active_plan, pw, "Foundation")["Bench Press"]["normal"]["1"]
        assert sug["weight"] == 135  # from the workout with numbers (10 reps, range 12-15)
        assert sug["reps"] == 11

    def test_only_empty_history_uses_the_plan(self, application, profile, active_plan):
        pw = self._plan_with_phase_reps(application, active_plan)
        empty = log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)
        with application.app_context():
            for s in WorkoutSession.query.get(empty).logged_sets:
                s.weight_lbs = s.reps_completed = s.rpe = None
            db.session.commit()
        sug = self._sug(application, profile, active_plan, pw, "Foundation")["Bench Press"]["normal"]["1"]
        assert (sug["weight"], sug["reps"]) == (None, 12)


# ---------------------------------------------------------------------------
# Exercise demos (wger.de pictures/videos, or the user's own link)
# ---------------------------------------------------------------------------

class TestExerciseDemos:
    def _get(self, client, name):
        resp = client.get("/api/exercise/demo", query_string={"name": name})
        assert resp.status_code == 200
        return resp.get_json()

    def _save(self, client, **data):
        return client.post("/api/exercise/demo", json=data)

    def test_seeded_wger_match_by_exact_name(self):
        import demos
        assert demos.seed_wger_id("Flat Dumbbell Press") == 75
        assert demos.seed_wger_id("Incline Dumbbell Press") == 537

    def test_seed_falls_back_to_the_exercise_family(self):
        import demos
        # Parentheticals and plurals don't matter (exercise_family()).
        assert demos.seed_wger_id("Incline Dumbbell Press (Heavy)") == 537
        assert demos.seed_wger_id("Leg Extension") == 369

    def test_unknown_exercise_has_no_demo(self, client, profile):
        assert self._get(client, "Burpees")["state"] == "unset"

    def test_seeded_exercise_reports_its_wger_id(self, client, profile):
        demo = self._get(client, "Flat Dumbbell Press")
        assert demo["state"] == "set"
        assert demo["source"] == "wger"
        assert demo["wger_id"] == 75
        assert demo["seeded"] is True

    def test_choosing_a_wger_demo_saves_it(self, client, application, profile):
        resp = self._save(client, name="Burpees", source="wger", wger_id=1100, title="Wall balls")
        assert resp.status_code == 200
        demo = self._get(client, "Burpees")
        assert demo["state"] == "set" and demo["wger_id"] == 1100 and demo["seeded"] is False
        with application.app_context():
            row = flask_app.ExerciseDemo.query.one()
            assert row.user_id == profile and row.exercise_name == "Burpees"

    def test_choice_overrides_the_seed(self, client, profile):
        self._save(client, name="Flat Dumbbell Press", source="wger", wger_id=73)
        assert self._get(client, "Flat Dumbbell Press")["wger_id"] == 73

    def test_saving_again_replaces_the_choice(self, client, application, profile):
        self._save(client, name="Burpees", source="wger", wger_id=1100)
        self._save(client, name="Burpees", source="wger", wger_id=320)
        assert self._get(client, "Burpees")["wger_id"] == 320
        with application.app_context():
            assert flask_app.ExerciseDemo.query.count() == 1

    def test_variation_of_a_saved_exercise_shares_its_demo(self, client, profile):
        self._save(client, name="Burpees", source="wger", wger_id=1100)
        assert self._get(client, "Burpee (Slow)")["wger_id"] == 1100

    def test_exact_name_wins_over_a_variation(self, client, profile):
        self._save(client, name="Burpees", source="wger", wger_id=1100)
        self._save(client, name="Burpees (Slow)", source="wger", wger_id=320)
        assert self._get(client, "Burpees")["wger_id"] == 1100
        assert self._get(client, "Burpees (Slow)")["wger_id"] == 320

    def test_none_hides_the_prompt(self, client, profile):
        self._save(client, name="Cat-Cow", source="none")
        assert self._get(client, "Cat-Cow")["state"] == "none"

    def test_none_also_overrides_a_seed(self, client, profile):
        self._save(client, name="Flat Dumbbell Press", source="none")
        assert self._get(client, "Flat Dumbbell Press")["state"] == "none"

    def test_own_image_link(self, client, profile):
        resp = self._save(client, name="Dead Bug", source="url", url="https://example.com/deadbug.jpg")
        assert resp.status_code == 200
        demo = self._get(client, "Dead Bug")
        assert demo["state"] == "set" and demo["source"] == "url"
        assert demo["url"] == "https://example.com/deadbug.jpg"
        assert demo["media"] == "image"

    def test_own_video_link(self, client, profile):
        self._save(client, name="Dead Bug", source="url", url="https://example.com/clips/deadbug.MP4?x=1")
        assert self._get(client, "Dead Bug")["media"] == "video"

    @pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://example.com/a.jpg", "", "not a url",
                                     "https://" + "a" * 1100 + ".com/x.jpg"])
    def test_bad_links_are_refused(self, client, profile, url):
        assert self._save(client, name="Dead Bug", source="url", url=url).status_code == 400
        assert self._get(client, "Dead Bug")["state"] == "unset"

    @pytest.mark.parametrize("wger_id", [None, 0, -3, "abc", 1.5])
    def test_bad_wger_ids_are_refused(self, client, profile, wger_id):
        assert self._save(client, name="Burpees", source="wger", wger_id=wger_id).status_code == 400

    def test_unknown_source_and_missing_name_are_refused(self, client, profile):
        assert self._save(client, name="Burpees", source="youtube").status_code == 400
        assert self._save(client, name="  ", source="none").status_code == 400

    def test_reset_goes_back_to_the_seed(self, client, profile):
        self._save(client, name="Flat Dumbbell Press", source="none")
        assert self._save(client, name="Flat Dumbbell Press", source="reset").status_code == 200
        demo = self._get(client, "Flat Dumbbell Press")
        assert demo["state"] == "set" and demo["wger_id"] == 75

    def test_other_users_choices_are_not_used(self, client, application, profile):
        with application.app_context():
            other = UserProfile(name="Other", age=40, sex="Male", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.flush()
            db.session.add(flask_app.ExerciseDemo(user_id=other.id, exercise_name="Burpees",
                                                  family=flask_app.exercise_family("Burpees"),
                                                  source="wger", wger_id=1100))
            db.session.commit()
        assert self._get(client, "Burpees")["state"] == "unset"

    def test_workout_page_has_a_demo_button_per_exercise(self, client, profile, active_plan):
        self._save(client, name="Pull-Ups", source="none")
        html = client.get("/workout/today?show=0").get_data(as_text=True)
        assert re.search(r'class="btn-demo"[^>]*data-exercise-name="Bench Press"[^>]*data-demo-state="set"', html)
        assert re.search(r'class="btn-demo"[^>]*data-exercise-name="Pull-Ups"[^>]*data-demo-state="none"', html)
        assert 'id="exerciseDemoModal"' in html
        assert "exercise_demo.js" in html

    def test_workout_page_sends_the_demo_map(self, client, profile, active_plan):
        html = client.get("/workout/today?show=0").get_data(as_text=True)
        m = re.search(r"window\.EXERCISE_DEMOS = (\{.*?\});", html)
        assert m
        demos_map = json.loads(m.group(1))
        assert demos_map["Bench Press"]["wger_id"] == 73

    def test_added_exercise_template_has_a_demo_button(self, client, profile, active_plan):
        html = client.get("/workout/today?show=0").get_data(as_text=True)
        tmpl = html[html.index('id="addedExerciseTemplate"'):]
        assert 'class="btn-demo"' in tmpl[:4000]

    def test_csp_lets_the_browser_load_wger_and_linked_media(self, client, profile):
        csp = client.get("/settings").headers["Content-Security-Policy"]
        assert "connect-src 'self' https://wger.de" in csp
        assert re.search(r"img-src [^;]*https:", csp)
        assert re.search(r"media-src [^;]*https:", csp)

    def test_settings_lists_saved_demos_with_reset(self, client, application, profile):
        self._save(client, name="Cat-Cow", source="none")
        self._save(client, name="Burpees", source="wger", wger_id=1100, title="Wall balls")
        html = client.get("/settings").get_data(as_text=True)
        assert "Exercise demos" in html and "Cat-Cow" in html and "Wall balls" in html
        with application.app_context():
            row_id = flask_app.ExerciseDemo.query.filter_by(exercise_name="Cat-Cow").one().id
        client.post(f"/settings/exercise-demos/{row_id}/reset")
        assert self._get(client, "Cat-Cow")["state"] == "unset"

    def test_cannot_reset_another_users_demo(self, client, application, profile):
        with application.app_context():
            other = UserProfile(name="Other", age=40, sex="Male", fitness_level="Beginner", goals="x")
            db.session.add(other)
            db.session.flush()
            row = flask_app.ExerciseDemo(user_id=other.id, exercise_name="Burpees",
                                         family="burpee", source="none")
            db.session.add(row)
            db.session.commit()
            row_id = row.id
        client.post(f"/settings/exercise-demos/{row_id}/reset")
        with application.app_context():
            assert flask_app.ExerciseDemo.query.count() == 1

    def test_delete_account_deletes_demos(self, client, application, profile):
        self._save(client, name="Burpees", source="none")
        client.post("/settings/delete-account", data={"confirm_email": "test@example.com"})
        with application.app_context():
            assert flask_app.ExerciseDemo.query.count() == 0


class TestExerciseDemoYouTube:
    def _save(self, client, url, name="Dead Bug"):
        return client.post("/api/exercise/demo", json={"name": name, "source": "url", "url": url})

    def _get(self, client, name="Dead Bug"):
        return client.get("/api/exercise/demo", query_string={"name": name}).get_json()

    @pytest.mark.parametrize("url,video_id,start,short", [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ", 0, False),
        ("https://youtube.com/watch?feature=share&v=dQw4w9WgXcQ&t=95", "dQw4w9WgXcQ", 95, False),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=1m30s", "dQw4w9WgXcQ", 90, False),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc&t=42", "dQw4w9WgXcQ", 42, False),
        ("https://youtu.be/dQw4w9WgXcQ?t=1h2m3s", "dQw4w9WgXcQ", 3723, False),
        ("https://www.youtube.com/shorts/AbC_dEf-123", "AbC_dEf-123", 0, True),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ?start=12", "dQw4w9WgXcQ", 12, False),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ", 0, False),
    ])
    def test_youtube_links_are_accepted(self, client, profile, url, video_id, start, short):
        assert self._save(client, url).status_code == 200
        demo = self._get(client)
        assert demo["media"] == "youtube"
        assert demo["youtube_id"] == video_id
        assert demo["start"] == start
        assert demo["short"] is short
        assert demo["url"] == url

    @pytest.mark.parametrize("url", [
        "https://www.youtube.com/@somechannel",
        "https://www.youtube.com/watch?list=PL123",
        "https://youtu.be/",
        "https://www.youtube.com/watch?v=bad id!",
    ])
    def test_youtube_links_that_are_not_a_video_are_refused(self, client, profile, url):
        resp = self._save(client, url)
        assert resp.status_code == 400
        assert "YouTube" in resp.get_json()["error"]

    def test_lookalike_hosts_are_not_youtube(self, client, profile):
        self._save(client, "https://notyoutube.com/watch?v=dQw4w9WgXcQ")
        assert self._get(client)["media"] == "image"

    def test_csp_allows_the_privacy_enhanced_youtube_player_only(self, client, profile):
        csp = client.get("/settings").headers["Content-Security-Policy"]
        assert "frame-src https://www.youtube-nocookie.com" in csp
        assert "frame-ancestors 'none'" in csp


# ---------------------------------------------------------------------------
# Coach emails: "Send me a message about ..." in the trainer chat
# ---------------------------------------------------------------------------

_SMTP_ENV = {"SMTP_HOST": "smtp.us.opalstack.com", "SMTP_PORT": "587", "SMTP_USER": "fitlocal",
             "SMTP_PASSWORD": "secret", "MAIL_FROM": "FitLocal Coach <coach@example.org>"}


@pytest.fixture
def smtp(monkeypatch):
    """Mail settings in the environment and a mock smtplib.SMTP; yields the open connection."""
    for key, value in _SMTP_ENV.items():
        monkeypatch.setenv(key, value)
    with patch("mailer.smtplib.SMTP") as smtp_class:
        smtp_class.connection = smtp_class.return_value.__enter__.return_value
        yield smtp_class


@pytest.fixture
def no_mail(monkeypatch):
    """No SMTP settings and no sendmail program."""
    for key in _SMTP_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SENDMAIL_PATH", "off")


def _sent_messages(smtp_class):
    return [c.args[0] for c in smtp_class.connection.send_message.call_args_list]


class TestMailer:
    def test_not_configured_without_smtp_or_sendmail(self, no_mail):
        import mailer
        assert not mailer.is_configured()
        with pytest.raises(mailer.MailError):
            mailer.send_mail("a@example.com", "Hi", "Body")

    def test_sends_with_starttls_and_login(self, smtp):
        import mailer
        assert mailer.is_configured()
        mailer.send_mail("tim@example.com", "Squat notes", "Keep the bar over mid-foot.")
        smtp.assert_called_once_with("smtp.us.opalstack.com", 587, timeout=mailer.SMTP_TIMEOUT)
        smtp.connection.starttls.assert_called_once()
        smtp.connection.login.assert_called_once_with("fitlocal", "secret")
        (msg,) = _sent_messages(smtp)
        assert msg["To"] == "tim@example.com"
        assert msg["From"] == "FitLocal Coach <coach@example.org>"
        assert msg["Subject"] == "Squat notes"
        assert "mid-foot" in msg.get_content()

    def test_port_465_uses_ssl(self, smtp, monkeypatch):
        import mailer
        monkeypatch.setenv("SMTP_PORT", "465")
        with patch("mailer.smtplib.SMTP_SSL") as ssl_class:
            mailer.send_mail("tim@example.com", "Hi", "Body")
        ssl_class.assert_called_once()
        ssl_class.return_value.__enter__.return_value.send_message.assert_called_once()
        smtp.assert_not_called()

    def test_sender_defaults_to_smtp_user_when_it_is_an_address(self, smtp, monkeypatch):
        import mailer
        monkeypatch.delenv("MAIL_FROM")
        monkeypatch.setenv("SMTP_USER", "coach@example.org")
        mailer.send_mail("tim@example.com", "Hi", "Body")
        assert _sent_messages(smtp)[0]["From"] == "coach@example.org"

    def test_smtp_failure_raises_mail_error(self, smtp):
        import smtplib
        import mailer
        smtp.connection.send_message.side_effect = smtplib.SMTPException("relay denied")
        with pytest.raises(mailer.MailError):
            mailer.send_mail("tim@example.com", "Hi", "Body")

    def _sendmail(self, monkeypatch, tmp_path):
        for key in _SMTP_ENV:
            monkeypatch.delenv(key, raising=False)
        program = tmp_path / "sendmail"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        monkeypatch.setenv("SENDMAIL_PATH", str(program))
        return str(program)

    def test_uses_the_servers_sendmail_without_settings(self, monkeypatch, tmp_path):
        """Opalstack has /usr/local/bin/sendmail, so no mailbox has to be set up."""
        import mailer
        program = self._sendmail(monkeypatch, tmp_path)
        assert mailer.is_configured()
        with patch("mailer.subprocess.run") as run, patch("mailer.smtplib.SMTP") as smtp_class:
            run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
            mailer.send_mail("tim@example.com", "Squat notes", "Bar over mid-foot.")
        smtp_class.assert_not_called()
        args, kwargs = run.call_args
        assert args[0] == [program, "-t", "-oi"]
        raw = kwargs["input"].decode()
        assert "To: tim@example.com" in raw
        assert "Subject: Squat notes" in raw
        assert "From:" not in raw  # the server's default sender
        assert "mid-foot" in raw

    def test_sendmail_uses_mail_from_when_set(self, monkeypatch, tmp_path):
        import mailer
        self._sendmail(monkeypatch, tmp_path)
        monkeypatch.setenv("MAIL_FROM", "coach@example.org")
        with patch("mailer.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
            mailer.send_mail("tim@example.com", "Hi", "Body")
        assert "From: coach@example.org" in run.call_args.kwargs["input"].decode()

    def test_sendmail_failure_raises_mail_error(self, monkeypatch, tmp_path):
        import mailer
        self._sendmail(monkeypatch, tmp_path)
        with patch("mailer.subprocess.run") as run:
            run.return_value = MagicMock(returncode=75, stdout=b"", stderr=b"deferred")
            with pytest.raises(mailer.MailError, match="deferred"):
                mailer.send_mail("tim@example.com", "Hi", "Body")

    def test_smtp_settings_win_over_sendmail(self, smtp, tmp_path, monkeypatch):
        import mailer
        program = tmp_path / "sendmail"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        monkeypatch.setenv("SENDMAIL_PATH", str(program))
        with patch("mailer.subprocess.run") as run:
            mailer.send_mail("tim@example.com", "Hi", "Body")
        run.assert_not_called()
        smtp.connection.send_message.assert_called_once()

    def test_env_example_lists_mail_settings(self):
        text = open(os.path.join(os.path.dirname(__file__), ".env.example")).read()
        for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM"):
            assert key in text


class TestCoachEmailTool:
    def _tools(self, profile_id, **kwargs):
        import coach_tools
        kwargs.setdefault("email_to", "test@example.com")
        kwargs.setdefault("can_email", True)
        return coach_tools.HistoryTools(profile_id, time_zone="America/Chicago",
                                        exclude_chat_key=CHAT_KEY, **kwargs)

    def _send(self, application, tools, subject="Bench plan", body="Add 5 lbs next week."):
        with application.app_context():
            return json.loads(tools.run("send_email", {"subject": subject, "body": body}))

    def test_definition_is_strict_with_subject_and_body(self):
        import coach_tools
        (d,) = [d for d in coach_tools.TOOL_DEFINITIONS if d["name"] == "send_email"]
        assert d["strict"] is True
        assert d["input_schema"]["required"] == ["subject", "body"]
        assert d["input_schema"]["additionalProperties"] is False
        assert "ask" in d["description"].lower()

    def test_sends_to_the_account_address_and_records_it(self, application, profile, smtp):
        result = self._send(application, self._tools(profile))
        assert result["sent"] is True
        assert result["to"] == "test@example.com"
        (msg,) = _sent_messages(smtp)
        assert msg["To"] == "test@example.com"
        assert msg["Subject"] == "Bench plan"
        assert "Add 5 lbs next week." in msg.get_content()
        assert "FitLocal" in msg.get_content()  # footer says where it came from
        with application.app_context():
            (row,) = flask_app.CoachEmail.query.all()
            assert (row.user_id, row.chat_key, row.to_address, row.subject) == (
                profile, CHAT_KEY, "test@example.com", "Bench plan")

    def test_refused_in_checkins(self, application, profile, smtp):
        with application.app_context():
            with pytest.raises(ValueError, match="ask"):
                self._tools(profile, can_email=False).run("send_email", {"subject": "Hi", "body": "Body"})
        smtp.assert_not_called()

    def test_refused_without_an_address(self, application, profile, smtp):
        with application.app_context():
            with pytest.raises(ValueError, match="email address"):
                self._tools(profile, email_to=None).run("send_email", {"subject": "Hi", "body": "Body"})
        smtp.assert_not_called()

    def test_refused_when_mail_is_not_set_up(self, application, profile, no_mail):
        with application.app_context():
            with pytest.raises(ValueError, match="set up"):
                self._tools(profile).run("send_email", {"subject": "Hi", "body": "Body"})

    def test_needs_a_subject_and_body(self, application, profile, smtp):
        with application.app_context():
            with pytest.raises(ValueError):
                self._tools(profile).run("send_email", {"subject": " ", "body": "Body"})
            with pytest.raises(ValueError):
                self._tools(profile).run("send_email", {"subject": "Hi", "body": ""})
        smtp.assert_not_called()

    def test_one_email_per_message(self, application, profile, smtp):
        tools = self._tools(profile)
        self._send(application, tools)
        with application.app_context():
            with pytest.raises(ValueError, match="already"):
                tools.run("send_email", {"subject": "Again", "body": "Body"})
        assert len(_sent_messages(smtp)) == 1

    def test_daily_limit(self, application, profile, smtp):
        import coach_tools
        for _ in range(coach_tools.EMAILS_PER_DAY):
            self._send(application, self._tools(profile))
        with application.app_context():
            with pytest.raises(ValueError, match="limit"):
                self._tools(profile).run("send_email", {"subject": "Hi", "body": "Body"})
        assert len(_sent_messages(smtp)) == coach_tools.EMAILS_PER_DAY

    def test_mail_server_failure_is_a_tool_error(self, application, profile, smtp):
        import smtplib
        smtp.connection.send_message.side_effect = smtplib.SMTPException("relay denied")
        with application.app_context():
            with pytest.raises(ValueError, match="didn't go through"):
                self._tools(profile).run("send_email", {"subject": "Hi", "body": "Body"})
            assert flask_app.CoachEmail.query.count() == 0

    def test_long_subject_and_body_are_cut(self, application, profile, smtp):
        import coach_tools
        self._send(application, self._tools(profile), subject="S" * 500, body="B" * 50000)
        (msg,) = _sent_messages(smtp)
        assert len(msg["Subject"]) <= coach_tools.EMAIL_SUBJECT_MAX_CHARS
        assert msg.get_content().count("B") <= coach_tools.EMAIL_BODY_MAX_CHARS

    def test_system_prompt_mentions_email(self, application, profile, upper_body):
        import ai
        with application.app_context():
            p = UserProfile.query.get(profile)
            text = ai._trainer_system_prompt(p, flask_app.build_trainer_context(
                p, PlannedWorkout.query.get(upper_body)))
        assert "send_email" in text
        assert "only when they ask" in text.lower()


class TestCoachEmailRoutes:
    def test_chat_sends_an_email_when_asked(self, client, application, profile, upper_body, smtp):
        mock_client = _mock_sequence_client(
            _tool_use_message(("toolu_1", "send_email",
                               {"subject": "Shoulder warm-up", "body": "Band pull-aparts, 2 x 15."})),
            _mock_ai_message("Sent it to your inbox.", model="claude-sonnet-5-5"),
        )
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/api/workout/chat", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "time_zone": "America/Chicago",
                "message": "Send me a message about that shoulder warm-up", "snapshot": _SNAPSHOT,
            })
        assert r.get_json()["reply"] == "Sent it to your inbox."
        (result,) = _tool_results(_ai_call_kwargs(mock_client))
        assert "is_error" not in result
        (msg,) = _sent_messages(smtp)
        assert msg["To"] == "test@example.com"
        assert msg["Subject"] == "Shoulder warm-up"

    def test_checkin_cannot_send_email(self, client, application, profile, upper_body, smtp):
        import coach_tools
        mock_client = _mock_sequence_client(
            _tool_use_message(("toolu_1", "send_email", {"subject": "Hi", "body": "Unasked"})),
            _mock_ai_message("Nice set.", model="claude-sonnet-5-5"),
        )
        with patch("ai.get_client", return_value=mock_client):
            r = client.post("/api/workout/checkin", json={
                "chat_key": CHAT_KEY, "planned_workout_id": upper_body, "time_zone": "America/Chicago",
                "snapshot": _SNAPSHOT, "event": _set_event(135, 10, flags=("first_set",)),
            })
        assert r.get_json().get("message") == "Nice set."
        (result,) = _tool_results(_ai_call_kwargs(mock_client))
        assert result["is_error"] is True
        smtp.assert_not_called()
        assert _ai_call_kwargs(mock_client)["tools"] == coach_tools.TOOL_DEFINITIONS

    def test_unclaimed_account_has_no_address(self, application, profile, upper_body):
        with application.app_context():
            p = UserProfile.query.get(profile)
            p.account.email_claimed = False
            db.session.commit()
            tools = flask_app._history_tools(p, CHAT_KEY, {}, can_email=True)
            assert tools.email_to is None

    def test_delete_account_deletes_coach_emails(self, client, application, profile, smtp):
        with application.app_context():
            db.session.add(flask_app.CoachEmail(user_id=profile, chat_key=CHAT_KEY,
                                                to_address="test@example.com", subject="Hi"))
            db.session.commit()
        client.post("/settings/delete-account", data={"confirm_email": "test@example.com"})
        with application.app_context():
            assert flask_app.CoachEmail.query.count() == 0

class TestExerciseDemoVimeo:
    def _save(self, client, url, name="Dead Bug"):
        return client.post("/api/exercise/demo", json={"name": name, "source": "url", "url": url})

    def _get(self, client, name="Dead Bug"):
        return client.get("/api/exercise/demo", query_string={"name": name}).get_json()

    @pytest.mark.parametrize("url,video_id,video_hash", [
        ("https://vimeo.com/76979871", "76979871", ""),
        ("https://www.vimeo.com/76979871?share=copy", "76979871", ""),
        ("https://vimeo.com/76979871/8e4a1b2c3d", "76979871", "8e4a1b2c3d"),
        ("https://vimeo.com/channels/staffpicks/76979871", "76979871", ""),
        ("https://player.vimeo.com/video/76979871?h=8e4a1b2c3d", "76979871", "8e4a1b2c3d"),
    ])
    def test_vimeo_links_play_in_the_box(self, client, profile, url, video_id, video_hash):
        assert self._save(client, url).status_code == 200
        demo = self._get(client)
        assert demo["media"] == "vimeo"
        assert demo["vimeo_id"] == video_id
        assert demo["vimeo_hash"] == video_hash

    def test_vimeo_page_that_is_not_a_video_is_refused(self, client, profile):
        resp = self._save(client, "https://vimeo.com/somechannel")
        assert resp.status_code == 400
        assert "Vimeo" in resp.get_json()["error"]

    def test_csp_allows_the_vimeo_player(self, client, profile):
        csp = client.get("/settings").headers["Content-Security-Policy"]
        frame_src = re.search(r"frame-src ([^;]*);", csp).group(1).split()
        assert frame_src == ["https://www.youtube-nocookie.com", "https://player.vimeo.com",
                             "https://www.tiktok.com", "https://www.instagram.com"]

    @pytest.mark.parametrize("url,media,video_id", [
        ("https://www.tiktok.com/@coach.a/video/7301234567890123456?lang=en", "tiktok", "7301234567890123456"),
        ("https://www.tiktok.com/embed/v2/7301234567890123456", "tiktok", "7301234567890123456"),
        ("https://www.instagram.com/reel/C1a2B3c4D5e/?igsh=xyz", "instagram", "C1a2B3c4D5e"),
        ("https://instagram.com/p/C1a2B3c4D5e/", "instagram", "C1a2B3c4D5e"),
    ])
    def test_tiktok_and_instagram_links_play_in_the_box(self, client, profile, url, media, video_id):
        assert self._save(client, url).status_code == 200
        demo = self._get(client)
        assert demo["media"] == media and demo["video_id"] == video_id

    @pytest.mark.parametrize("url,site", [
        ("https://vm.tiktok.com/ZMabc123/", "TikTok"),
        ("https://www.tiktok.com/@coach.a", "TikTok"),
        ("https://www.instagram.com/coach.a/", "Instagram"),
    ])
    def test_social_links_that_are_not_a_video_are_refused(self, client, profile, url, site):
        resp = self._save(client, url)
        assert resp.status_code == 400
        assert site in resp.get_json()["error"]


def _web_search_message(reply_json, search_urls):
    """A fake response: a web search result block listing search_urls, then the JSON reply."""
    results = [MagicMock(type="web_search_result", url=u, title="t") for u in search_urls]
    blocks = [MagicMock(type="server_tool_use", name="web_search"),
              MagicMock(type="web_search_tool_result", content=results),
              MagicMock(type="text", text=json.dumps(reply_json))]
    usage = _mock_usage()
    usage.server_tool_use = MagicMock(web_search_requests=2)
    return MagicMock(content=blocks, stop_reason="end_turn", model="claude-opus-5-5", usage=usage)


class TestExerciseDemoWebSearch:
    VIDEOS = {"videos": [
        {"url": "https://www.youtube.com/watch?v=4XLEnwUr1d8", "title": "How to do a Dead Bug",
         "channel": "Coach A", "note": "Slow, clear side view"},
        {"url": "https://vimeo.com/76979871", "title": "Dead bug core drill", "channel": "Physio B",
         "note": ""},
        # Not in the search results: made up, so dropped
        {"url": "https://www.youtube.com/watch?v=madeUpId12", "title": "Invented", "channel": "", "note": ""},
        # Not a single video
        {"url": "https://www.youtube.com/@coachA", "title": "Channel", "channel": "", "note": ""},
    ]}
    SEARCH_URLS = ["https://www.youtube.com/watch?v=4XLEnwUr1d8", "https://vimeo.com/76979871",
                   "https://www.youtube.com/@coachA"]

    def _client(self):
        mock = MagicMock()
        stream = mock.beta.messages.stream.return_value.__enter__.return_value
        stream.get_final_message.return_value = _web_search_message(self.VIDEOS, self.SEARCH_URLS)
        return mock

    def _search(self, client, mock, query="Dead Bug"):
        with patch("ai.get_client", return_value=mock):
            return client.post("/api/exercise/demo/search", json={"query": query})

    def test_returns_playable_videos_found_by_the_search(self, client, profile):
        mock = self._client()
        resp = self._search(client, mock)
        assert resp.status_code == 200
        results = resp.get_json()["results"]
        assert [r["url"] for r in results] == ["https://www.youtube.com/watch?v=4XLEnwUr1d8",
                                               "https://vimeo.com/76979871"]
        yt, vimeo = results
        assert yt["media"] == "youtube" and yt["youtube_id"] == "4XLEnwUr1d8"
        assert yt["thumb"] == "https://i.ytimg.com/vi/4XLEnwUr1d8/mqdefault.jpg"
        assert yt["title"] == "How to do a Dead Bug" and yt["channel"] == "Coach A"
        assert yt["note"] == "Slow, clear side view"
        assert vimeo["media"] == "vimeo" and vimeo["vimeo_id"] == "76979871"

    def test_request_uses_web_search_limited_to_video_sites(self, client, profile):
        import ai
        mock = self._client()
        self._search(client, mock, query="Cat-Cow stretch")
        kwargs = _ai_call_kwargs(mock)
        assert kwargs["model"] == ai.MODEL_DEMO_SEARCH
        tool = kwargs["tools"][0]
        assert tool["type"].startswith("web_search_") and tool["name"] == "web_search"
        assert set(tool["allowed_domains"]) == {"youtube.com", "vimeo.com"}
        assert tool["max_uses"] <= 3
        assert "Cat-Cow stretch" in kwargs["messages"][0]["content"]
        assert "temperature" not in kwargs

    def test_search_is_recorded_with_its_search_fee(self, client, application, profile):
        import ai
        resp = self._search(client, self._client())
        with application.app_context():
            row = AIUsage.query.one()
            assert row.feature == "demo_search"
            token_cost = ai.estimate_cost("claude-opus-5-5", _mock_usage())
            assert row.cost_usd == pytest.approx(token_cost + 2 * ai.WEB_SEARCH_PRICE)
        assert resp.get_json()["cost_usd"] == pytest.approx(row.cost_usd)

    def test_settings_names_demo_searches(self, client, profile):
        self._search(client, self._client())
        assert "Demo video searches" in client.get("/settings").get_data(as_text=True)

    @pytest.mark.parametrize("query", ["", "   ", "x" * 201])
    def test_bad_query_is_refused_without_calling_claude(self, client, profile, query):
        mock = self._client()
        resp = self._search(client, mock, query=query)
        assert resp.status_code == 400
        assert not mock.beta.messages.stream.called

    def test_unreadable_reply_falls_back_to_the_search_results(self, client, profile):
        mock = MagicMock()
        msg = _web_search_message({}, self.SEARCH_URLS)
        msg.content[-1].text = "Sorry, here are some videos."
        mock.beta.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = msg
        results = self._search(client, mock).get_json()["results"]
        assert [r["url"] for r in results] == self.SEARCH_URLS[:2]

    def test_api_error_gives_a_friendly_message(self, client, profile):
        mock = MagicMock()
        mock.beta.messages.stream.side_effect = RuntimeError("boom")
        resp = self._search(client, mock)
        assert resp.status_code == 502
        assert "search" in resp.get_json()["error"].lower()

    def test_picker_has_wger_and_web_search_tabs(self, client, profile, active_plan):
        html = client.get("/workout/today").get_data(as_text=True)
        assert 'id="demoTabWger"' in html and 'id="demoTabWeb"' in html
        assert 'id="demoSearchBtn"' in html


class TestCoachSupersets:
    """The trainer follows the plan's supersets (Tim, 2026-12-18: the coach told
    him to do a second set when the notes said to superset with the next exercise)."""

    EXERCISES = [
        _pe("Squat", "main", 120),
        _pe("Step-Down", "main", 0, "C1, go straight into C2."),
        _pe("Leg Extension", "main", 75, "C2, superset with C1."),
    ]
    SUPERSETS = [{"exercises": ["Step-Down", "Leg Extension"], "sets": 2, "rest": 75}]

    def _snapshot(self, step_down, leg_extension):
        row = lambda done: ({"weight": "", "reps": "10", "rpe": "", "notes": ""} if done
                            else {"weight": "", "reps": "", "rpe": "", "notes": ""})
        return {"exercises": [
            {"name": "Step-Down", "section": "main", "sets": [row(d) for d in step_down]},
            {"name": "Leg Extension", "section": "main", "sets": [row(d) for d in leg_extension]},
        ]}

    def test_plan_supersets_pairs_in_order_with_the_plan_rest(self):
        assert flask_app.plan_supersets(self.EXERCISES) == self.SUPERSETS

    def test_status_says_the_partner_is_next(self):
        import ai
        text = ai.format_live_snapshot(self._snapshot([True, False], [False, False]), self.SUPERSETS)
        assert "next is Leg Extension set 1" in text
        text = ai.format_live_snapshot(self._snapshot([True, False], [True, False]), self.SUPERSETS)
        assert "next is Step-Down set 2" in text

    def test_status_is_quiet_before_and_after_the_superset(self):
        import ai
        for snap in (self._snapshot([False, False], [False, False]),
                     self._snapshot([True, True], [True, True])):
            assert "Superset in progress" not in ai.format_live_snapshot(snap, self.SUPERSETS)
        assert "Superset" not in ai.format_live_snapshot(self._snapshot([True, False], [False, False]))

    def test_system_prompt_spells_out_the_order(self, application, profile):
        import ai
        ctx = {"exercises": [], "supersets": self.SUPERSETS}
        with application.app_context():
            text = ai._trainer_system_prompt(UserProfile.query.get(profile), ctx)
        assert "Step-Down set 1, then Leg Extension set 1" in text
        assert "rest 75 s before Step-Down set 2" in text
        assert "not another set of the same exercise" in text
        assert "follow what they say (supersets" in text

    def test_moving_to_the_partner_is_not_skipping_sets(self, application, profile):
        level = flask_app.CHECKIN_LEVELS["normal"]
        event = dict(_set_event(None, 10, exercise="Leg Extension", flags=["skipped_sets"]),
                     skipped_exercise="Step-Down")
        with application.app_context():
            p = UserProfile.query.get(profile)
            assert flask_app._checkin_moment(p, event, level, self.SUPERSETS) is None
            kind, _ = flask_app._checkin_moment(p, event, level)
        assert kind == "skipped_sets"

    def test_workout_page_marks_superset_partners_for_the_skip_check(self):
        with open("templates/_trainer_chat.html", encoding="utf-8") as f:
            assert "sameSuperset" in f.read()


class TestCoachFormTips:
    """Tim, 2026-12-28: "The coach needs to spend more time giving form tips and
    less time repeating what is already on the screen (number of reps, next
    exercise, etc.)." """

    @staticmethod
    def _ex(name, done, section="main", ramps=0):
        return {"name": name, "section": section, "sets": [
            {"weight": "", "reps": "10" if d else "", "rpe": "", "notes": "", "ramp": i < ramps}
            for i, d in enumerate(done)]}

    def _moment(self, application, profile, event, up_next, level="normal"):
        with application.app_context():
            return flask_app._checkin_moment(UserProfile.query.get(profile), event,
                                             flask_app.CHECKIN_LEVELS[level], up_next=up_next)

    def test_up_next_is_the_current_exercises_next_set(self):
        import ai
        snap = {"exercises": [self._ex("Bench Press", [True, False]), self._ex("Row", [False])]}
        assert ai.up_next(snap, "Bench Press") == {"name": "Bench Press", "set": "set 2", "section": "main"}

    def test_up_next_moves_to_the_following_exercise_then_to_skipped_ones(self):
        import ai
        snap = {"exercises": [self._ex("Squat", [False]), self._ex("Bench Press", [True, True]),
                              self._ex("Row", [False, False], ramps=1)]}
        assert ai.up_next(snap, "Bench Press") == {"name": "Row", "set": "ramp set 1", "section": "main"}
        snap["exercises"][2] = self._ex("Row", [True])
        assert ai.up_next(snap, "Row")["name"] == "Squat"

    def test_up_next_follows_a_superset(self):
        import ai
        supersets = [{"exercises": ["Curl", "Pushdown"], "sets": 2, "rest": 60}]
        snap = {"exercises": [self._ex("Curl", [True, False]), self._ex("Pushdown", [False, False])]}
        assert ai.up_next(snap, "Curl", supersets)["name"] == "Pushdown"
        snap["exercises"][1] = self._ex("Pushdown", [True, False])
        assert ai.up_next(snap, "Pushdown", supersets) == {"name": "Curl", "set": "set 2", "section": "main"}

    def test_up_next_survives_junk_and_a_finished_workout(self):
        import ai
        assert ai.up_next(None, "x") is None
        assert ai.up_next({"exercises": ["x", {"name": "Row", "sets": "no"}]}, "Row") is None
        assert ai.up_next({"exercises": [self._ex("Row", [True])]}, "Row") is None

    def test_first_set_of_an_exercise_is_a_moment_for_a_form_tip(self, application, profile):
        nxt = {"name": "Bench Press", "set": "set 2", "section": "main"}
        kind, text = self._moment(application, profile, _set_event(135, 10), nxt)
        assert kind == "form"
        assert self._moment(application, profile, _set_event(135, 10, set_number=2), nxt) is None
        assert self._moment(application, profile, _set_event(135, 10), nxt, "quiet") is None

    def test_no_form_moment_ahead_of_warmups_or_the_end(self, application, profile):
        event = _set_event(None, 10, flags=["exercise_done"])
        for nxt in (None, {"name": "Arm Circles", "set": "set 1", "section": "warmup"}):
            for level in ("normal", "chatty"):
                assert self._moment(application, profile, event, nxt, level) is None

    def test_progress_markers_are_no_longer_moments(self):
        gone = {"halfway", "last_exercise", "first_set"}
        for level in flask_app.CHECKIN_LEVELS.values():
            assert not gone & set(level.get("events", []))
        with open("templates/_trainer_chat.html", encoding="utf-8") as f:
            page = f.read()
        assert not any(f"'{flag}'" in page for flag in gone)

    def test_checkin_turn_asks_for_a_form_tip_for_what_is_next(self):
        import ai
        turn = ai.format_checkin_turn("They just finished every set of Squat.", "[Live workout status]",
                                      {"name": "Row", "set": "set 1", "section": "main"})
        assert "Up next: Row, set 1" in turn
        assert "form tip" in turn
        assert "mention a number" not in turn
        assert "Up next" not in ai.format_checkin_turn("x", "[Live workout status]")

    def test_checkin_route_passes_what_is_next(self, client, application, profile, upper_body):
        with patch("ai.get_client", return_value=_mock_chat_client("Pull the bar apart.")):
            assert _checkin(client, upper_body, _set_event(135, 10)).get_json()["moment"] == "form"
        with application.app_context():
            assert "Up next: Bench Press, set 2" in TrainerChatMessage.query.one().context

    def test_system_prompt_puts_form_first_and_bars_reading_the_screen(self, application, profile):
        import ai
        with application.app_context():
            for style in ai.COACH_STYLES:
                p = UserProfile.query.get(profile)
                p.trainer_style = style
                text = ai._trainer_system_prompt(p, {"exercises": []})
                assert "Form coaching is your main job" in text
                assert "already on their screen" in text
                assert "can't see them" in text
                assert "Use the numbers they have logged today" not in text

    def test_panel_offers_a_form_tip_button(self, client, profile, upper_body):
        html = client.get(f"/workout/today?workout_id={upper_body}").get_data(as_text=True)
        assert "Form tip for my next set" in html


class TestTargetRpeByPhase:
    """Tim, 2026-12-18: "The system needs to look at what phase I'm in and the
    exercise instructions. The target RPE will be dependent on phase." The
    target RPE is the effort ceiling for the prefill's progression."""
    PHASES = [
        {"phase_name": "Foundation", "phase_type": "progressive", "description": "Base strength at RPE 6-7."},
        {"phase_name": "Recovery Week 1", "phase_type": "recovery", "description": "40% lighter, RPE 5."},
        {"phase_name": "Build Phase", "phase_type": "progressive", "description": "Heavier, RPE 7-8."},
        {"phase_name": "Peak", "phase_type": "progressive", "description": "Top sets."},
    ]

    @pytest.mark.parametrize("text, expected", [
        ("RPE 8", (8, 8)), ("Work at RPE 6-7.", (6, 7)), ("@RPE 7.5", (7.5, 7.5)),
        ("RPE: 7 to 8", (7, 8)), ("Leave 2-3 reps in reserve", (7, 8)), ("2 RIR", (8, 8)),
        ("RIR 1", (9, 9)), ("Slow lowers", None), ("RPE 15", None),
    ])
    def test_rpe_from_text(self, text, expected):
        assert flask_app.rpe_from_text(text) == expected

    def test_phase_description_sets_the_target(self):
        assert flask_app.target_rpe("Slow lowers.", "Foundation", self.PHASES) == (6, 7)
        assert flask_app.target_rpe("", "Build Phase", self.PHASES) == (7, 8)

    def test_notes_for_this_phase_beat_the_phase_description(self):
        notes = "Pause at the bottom. Foundation: RPE 7 / Build: RPE 8-9"
        assert flask_app.target_rpe(notes, "Foundation", self.PHASES) == (7, 7)
        assert flask_app.target_rpe(notes, "Build Phase", self.PHASES) == (8, 9)

    def test_notes_about_other_phases_dont_apply(self):
        assert flask_app.target_rpe("Peak: RPE 9", "Foundation", self.PHASES) == (6, 7)

    def test_general_note_rpe_when_the_phase_says_none(self):
        assert flask_app.target_rpe("Keep it at RPE 8.", "Peak", self.PHASES) == (8, 8)
        assert flask_app.target_rpe("Keep it at RPE 8.", None, []) == (8, 8)
        assert flask_app.target_rpe("", None, []) is None

    def test_recovery_week_uses_the_training_phase_before_it_unless_asked(self):
        assert flask_app.target_rpe("", "Recovery Week 1", self.PHASES) == (6, 7)
        assert flask_app.target_rpe("", "Recovery Week 1", self.PHASES, own_phase=True) == (5, 5)

    def _suggest(self, last, target, reps="8-10", sets=3):
        return flask_app.suggest_sets(last, reps, sets, target=target)

    def test_set_at_the_target_keeps_its_reps(self):
        s = self._suggest(_last((135, 9, 7), (135, 8, 6.5), (135, 8, 8)), target=(6, 7))
        assert [v["reps"] for v in s.values()] == [9, 9, 8]

    def test_higher_target_lets_rpe_8_add_a_rep(self):
        s = self._suggest(_last((135, 9, 8), (135, 8, 8.5)), target=(8, 9), sets=2)
        assert [v["reps"] for v in s.values()] == [10, 9]

    def test_weight_goes_up_at_the_top_of_the_range_on_target(self):
        s = self._suggest(_last((135, 10, 8), (135, 10, 8)), target=(7, 8), sets=2)
        assert [(v["weight"], v["reps"]) for v in s.values()] == [(140, 8)] * 2
        s = self._suggest(_last((135, 10, 8), (135, 10, 8)), target=(6, 7), sets=2)
        assert [(v["weight"], v["reps"]) for v in s.values()] == [(135, 10)] * 2

    def test_workout_page_prefill_follows_the_selected_phase(self, application, profile, active_plan):
        with application.app_context():
            plan = WorkoutPlan.query.get(active_plan)
            data = json.loads(plan.plan_json)
            data["phases"] = self.PHASES
            plan.plan_json = json.dumps(data)
            ex = PlannedExercise.query.filter_by(exercise_name="Bench Press").first()
            ex.reps_prescribed, ex.notes = "8-12", ""
            db.session.commit()
            pw = ex.planned_workout_id
        log_session(application, profile, pw, [("Bench Press", 3)], delta_days=2)
        with application.app_context():
            last = flask_app.get_last_performance(profile, "Bench Press")["sets"]
            rpe = last[1]["rpe"]
        assert rpe == 7  # log_session logs 135 x 10 @ RPE 7

        def reps(phase):
            with application.app_context():
                exercises = PlannedExercise.query.filter_by(planned_workout_id=pw).all()
                sug = flask_app.get_prefill_suggestions(UserProfile.query.get(profile), exercises,
                                                        WorkoutPlan.query.get(active_plan), phase_name=phase)
            return sug["Bench Press"]["normal"]["1"]["reps"]
        assert reps("Foundation") == 10   # RPE 7 is Foundation's ceiling: hold
        assert reps("Build Phase") == 11  # under Build's RPE 8: one more rep

    def test_trainer_sees_each_exercises_target(self, application, profile, phased_plan, upper_body):
        import ai
        with application.app_context():
            ctx = flask_app.build_trainer_context(UserProfile.query.first(), PlannedWorkout.query.get(upper_body))
            assert ctx["exercises"][0]["target_rpe"] == (6, 7)   # _PHASES: Foundation at RPE 6-7
            text = ai._trainer_system_prompt(UserProfile.query.get(profile), ctx)
        assert "target RPE 6-7 this phase" in text
        assert "Judge effort against the target RPE" in text


# ---------------------------------------------------------------------------
# Targets from the plan's text (Tim, 2026-12-22): "The set lines and the coach
# should follow the plan at all times ... Only fall back to profile or guess if
# ALL of that is missing."
# ---------------------------------------------------------------------------

class TestRecoveryLoadWording:
    """"Deload to 80-85%" was read as the profile's 40% cut."""

    @pytest.mark.parametrize("text, cut", [
        ("Deload to 80-85% for weight.", 0.175),
        ("Main lifts drop to 2 sets at about 80-85 percent of Week 3 loads, RPE 5-6.", 0.175),
        ("Main lifts at 2 sets with about 80 percent of Week 7 loads", 0.2),
        ("Use 80% of your working weight", 0.2),
        ("reduce all working weights by 40%, drop to 2 sets", 0.4),
        ("2 sets at 30% lighter", 0.3),
        ("15-20% lighter", 0.175),
        ("Cut volume by 40%, weights at 80%", 0.2),
        ("Easy week", 0.25),
    ])
    def test_reads_both_ways_of_saying_it(self, text, cut):
        assert flask_app.recovery_cut(text, default=0.25) == pytest.approx(cut)


_T_PHASES = [
    {"phase_name": "Foundation", "phase_type": "progressive", "week_start": 1, "week_end": 3,
     "description": "Main lifts: 3 x 10, RPE 6-7."},
    {"phase_name": "Recovery Week 1", "phase_type": "recovery", "week_start": 4, "week_end": 4,
     "description": "Deload. Main lifts drop to 2 sets at about 80-85 percent of Week 3 loads, RPE 5-6. "
                    "Accessories 1-2 sets."},
    {"phase_name": "Build", "phase_type": "progressive", "week_start": 5, "week_end": 7,
     "description": "Main lifts: 3 x 8-10 at RPE 7-8."},
    {"phase_name": "Recovery Week 2", "phase_type": "recovery", "week_start": 8, "week_end": 8,
     "description": "Easy week."},
]
_PRESS_NOTES = ("A1, superset with A2. Rest 75 s after each pair. First do 2 ramp sets: 8 reps at about 50 percent "
                "and 4 reps at about 75 percent of the working weight. F: 3x10 at RPE 6-7. "
                "R: 2x10 at about 80 percent load, RPE 5-6.")
_CURL_NOTES = "RPE 7 maximum. R: 1x12 light, rest 30 s."
_SQUAT_NOTES = "Weeks 5 and 7: 3 sets. Week 6: 2 sets. B: 3x8 at RPE 7-8. R: 2x8, 20 percent lighter."
_MAIN_R = "Main lifts drop to 2 sets at about 80-85 percent of Week 3 loads, RPE 5-6"


def _reading(ids):
    """Claude's reply for the plan in targets_plan."""
    rec = ["Recovery Week 1", "Recovery Week 2"]
    return {"exercises": [
        {"id": ids["Press"], "targets": [
            {"phases": ["all"], "source": "Rest 75 s after each pair.", "rest_seconds": 75},
            {"phases": ["all"], "source": "First do 2 ramp sets: 8 reps at about 50 percent and 4 reps at about "
                                          "75 percent of the working weight.",
             "ramp_sets": [{"reps": 8, "load_pct": 50}, {"reps": 4, "load_pct": 75}]},
            {"phases": ["Foundation"], "source": "F: 3x10 at RPE 6-7", "sets": 3, "reps": "10", "rpe": [6, 7]},
            {"phases": rec, "source": "R: 2x10 at about 80 percent load, RPE 5-6",
             "sets": 2, "reps": "10", "load_pct": [80, 80], "rpe": [5, 6]},
            {"phases": ["Recovery Week 1"], "source": _MAIN_R, "sets": 2, "load_pct": [80, 85], "rpe": [5, 6]},
        ]},
        {"id": ids["Row"], "targets": [
            {"phases": ["Recovery Week 1"], "source": _MAIN_R, "sets": 2, "load_pct": [80, 85], "rpe": [5, 6]},
        ]},
        {"id": ids["Curl"], "targets": [
            {"phases": ["all"], "source": "RPE 7 maximum", "rpe_cap": 7},
            {"phases": rec, "source": "R: 1x12 light, rest 30 s", "sets": 1, "reps": "12", "rest_seconds": 30},
            {"phases": ["Recovery Week 1"], "source": "Accessories 1-2 sets", "sets": [1, 2]},
        ]},
        {"id": ids["Raise"], "targets": [
            {"phases": ["Recovery Week 1"], "source": "Accessories 1-2 sets", "sets": [1, 2]},
        ]},
        {"id": ids["Squat"], "targets": [
            {"phases": ["all"], "weeks": [5, 7], "source": "Weeks 5 and 7: 3 sets", "sets": 3},
            {"phases": ["all"], "weeks": [6], "source": "Week 6: 2 sets", "sets": 2},
            {"phases": ["Build"], "source": "B: 3x8 at RPE 7-8", "sets": 3, "reps": "8", "rpe": [7, 8]},
            {"phases": rec, "source": "R: 2x8, 20 percent lighter", "sets": 2, "reps": "8", "load_pct": 80},
        ]},
        {"id": ids["Stretch"], "targets": []},
    ]}


@pytest.fixture
def unread_plan(application, active_plan):
    """Workout A rewritten the way real plans are worded; not read yet."""
    with application.app_context():
        plan = WorkoutPlan.query.get(active_plan)
        data = json.loads(plan.plan_json)
        data["phases"] = _T_PHASES
        plan.plan_json = json.dumps(data)
        for pw in PlannedWorkout.query.filter_by(plan_id=plan.id):
            for ex in list(pw.planned_exercises):
                db.session.delete(ex)
        pw = PlannedWorkout.query.filter_by(plan_id=plan.id, day_of_week="Workout A").first()
        for i, (name, type_, sets, reps, rest, notes, cues) in enumerate([
            ("Press", "main", 3, "8-10", 75, _PRESS_NOTES, "Stop at parallel."),
            ("Row", "main", 3, "10-12", 75, "A2, superset with A1.", ""),
            ("Curl", "main", 2, "10-12", 60, _CURL_NOTES, "Elbows pinned."),
            ("Raise", "main", 2, "12-15", 60, "Light dumbbells.", ""),
            ("Squat", "main", 3, "6-10", 120, _SQUAT_NOTES, ""),
            ("Stretch", "cooldown", 1, "30 s per side", 0, "Gentle only.", ""),
        ]):
            db.session.add(PlannedExercise(
                planned_workout_id=pw.id, exercise_name=name, exercise_type=type_, sets_prescribed=sets,
                reps_prescribed=reps, rest_seconds=rest, notes=notes, form_cues=cues, order_index=i))
        db.session.commit()
        return plan.id


def _exercise_ids():
    return {ex.exercise_name: ex.id for ex in PlannedExercise.query.all()}


def _targets_client(application):
    with application.app_context():
        return _mock_ai_client(_reading(_exercise_ids()))


@pytest.fixture
def targets_plan(application, profile, unread_plan):
    """unread_plan after Claude has read it."""
    application.config["PLAN_TARGETS_AUTO"] = True
    try:
        with patch("ai.get_client", return_value=_targets_client(application)):
            with application.app_context():
                assert flask_app.ensure_plan_targets(UserProfile.query.get(profile),
                                                     WorkoutPlan.query.get(unread_plan))
        yield unread_plan
    finally:
        application.config.pop("PLAN_TARGETS_AUTO", None)


def _log(application, profile, phase, sets_by_exercise, days_ago):
    """A completed Workout A in this phase: {exercise: [(weight, reps, rpe), ...]}."""
    with application.app_context():
        pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
        ws = WorkoutSession(user_id=profile, planned_workout_id=pw.id, phase_name=phase,
                            date=date.today() - timedelta(days=days_ago))
        db.session.add(ws)
        db.session.flush()
        for name, rows in sets_by_exercise.items():
            for i, (weight, reps, rpe) in enumerate(rows, start=1):
                db.session.add(LoggedSet(session_id=ws.id, exercise_name=name, set_number=i,
                                         weight_lbs=weight, reps_completed=reps, rpe=rpe))
        db.session.commit()


_WEEK_3 = {
    "Press": [(20, 8, 5), (25, 4, 5), (35, 10, 8), (35, 10, 8), (30, 10, 8)],
    "Row": [(30, 12, 6), (35, 10, 7.5), (35, 12, 8)],
    "Curl": [(20, 11, 7), (20, 12, 8)],
    "Raise": [(5, 13, 6), (5, 15, 7)],
    "Stretch": [(None, 45, None)],
}


class TestTargetsFromThePlan:
    def _page(self, application, profile, plan_id):
        with application.app_context():
            plan = WorkoutPlan.query.get(plan_id)
            pw = PlannedWorkout.query.filter_by(plan_id=plan_id, day_of_week="Workout A").first()
            exercises = PlannedExercise.query.filter_by(planned_workout_id=pw.id).order_by(
                PlannedExercise.order_index).all()
            return flask_app.page_targets(UserProfile.query.get(profile), exercises, plan)

    def test_sets_follow_the_phase(self, application, profile, targets_plan):
        t = self._page(application, profile, targets_plan)
        rec = {name: v["sets"] - v["ramp"] for name, v in t["Recovery Week 1"].items()}
        assert rec == {"Press": 2, "Row": 2, "Curl": 1, "Raise": 2, "Squat": 2, "Stretch": 1}
        assert t["Foundation"]["Row"]["sets"] == 3
        assert (t["Foundation"]["Press"]["sets"], t["Foundation"]["Press"]["ramp"]) == (5, 2)

    def test_recovery_weight_is_80_percent_not_60(self, application, profile, targets_plan):
        _log(application, profile, "Foundation", _WEEK_3, 8)
        rec = self._page(application, profile, targets_plan)["Recovery Week 1"]
        # ramp sets at 50% and 75% of today's 30, then two working sets
        assert [(s["weight"], s["reps"]) for s in rec["Press"]["prefill"].values()] == [
            (15, 8), (22.5, 4), (30, 10), (30, 10)]
        assert [s["weight"] for s in rec["Row"]["prefill"].values()] == [25, 30]
        # no load of its own: the phase's figure, not the profile's 40% cut
        assert rec["Curl"]["prefill"]["1"]["weight"] == 17.5
        assert rec["Curl"]["prefill"]["1"]["reps"] == 12

    def test_profile_cut_only_when_the_plan_says_nothing(self, application, profile, targets_plan):
        _log(application, profile, "Foundation", _WEEK_3, 8)
        easy = self._page(application, profile, targets_plan)["Recovery Week 2"]
        assert easy["Curl"]["prefill"]["1"]["weight"] == 12.5   # "Easy week.": 40% off 20
        assert easy["Press"]["prefill"]["3"]["weight"] == 30    # the note's own 80 percent

    def test_training_phase_stays_in_the_plans_rep_range(self, application, profile, targets_plan):
        _log(application, profile, "Foundation", {"Row": [(35, 14, 9)] * 3, "Stretch": [(None, 45, None)]}, 8)
        t = self._page(application, profile, targets_plan)["Build"]
        assert [s["reps"] for s in t["Row"]["prefill"].values()] == [12, 12, 12]
        assert t["Stretch"]["prefill"]["1"]["reps"] == 30       # cool-down as written, not last time's 45

    def test_no_history_gives_the_plans_reps_and_no_weight(self, application, profile, targets_plan):
        t = self._page(application, profile, targets_plan)["Recovery Week 1"]["Press"]["prefill"]
        assert [(s["weight"], s["reps"]) for s in t.values()] == [(None, 8), (None, 4), (None, 10), (None, 10)]

    def test_rest_from_the_plan_and_the_default_recovery_cut(self, application, profile, targets_plan):
        t = self._page(application, profile, targets_plan)
        assert t["Foundation"]["Press"]["clock"]["round"] == 75
        # Tim, 2026-12-22: no Recovery rest in the plan -> the default cut stays
        assert t["Recovery Week 1"]["Press"]["clock"]["round"] == 45
        # a Recovery rest in the plan is used exactly as written
        assert t["Recovery Week 1"]["Curl"]["clock"]["rest"] == 30
        assert t["Foundation"]["Curl"]["clock"]["rest"] == 60

    def test_weeks_and_caps(self, application, profile, targets_plan):
        with application.app_context():
            plan = WorkoutPlan.query.get(targets_plan)
            ex = {e.exercise_name: e for e in PlannedExercise.query.all()}
            get = lambda name, phase, week: flask_app.exercise_targets(
                ex[name], _T_PHASES[phase], _T_PHASES, week, plan.targets_json, 40)
            assert [get("Squat", 2, w)["sets"] for w in (5, 6, 7)] == [3, 2, 3]
            assert get("Curl", 2, 5)["rpe"] == (7, 7)
            assert get("Row", 1, 4)["rpe"] == (5, 6)
            assert get("Raise", 0, 1)["load"] is None

    def test_week_comes_from_workouts_done(self):
        week = lambda n: flask_app._phase_week(_T_PHASES[2], {"phase_name": "Build", "workout_in_phase": n}, 3)
        assert [week(n) for n in (1, 3, 4, 7, 9, 12)] == [5, 5, 6, 7, 7, 7]
        assert flask_app._phase_week(_T_PHASES[2], {"phase_name": "Foundation", "workout_in_phase": 9}, 3) == 5

    def test_workout_page_shows_the_phases_rows(self, client, application, profile, targets_plan):
        _log(application, profile, "Recovery Week 1", {"Row": [(25, 12, 5)]}, 1)
        html = client.get("/workout/today?show=0").data.decode()
        block = html[html.index('data-exercise-name="Press"'):html.index('data-exercise-name="Row"')]
        assert block.count('name="set_number"') == 4  # 2 ramp + 2 working
        assert "2 ramp + 2 sets x 10 reps | RPE 5-6 | 80% of normal weight | Rest: 45s" in block

    def _targets(self, entries, reps, sets=2, phase=1, week=4):
        """exercise_targets() for a main exercise with this reading and standard reps."""
        import plan_targets
        ex = _pe("Move", "main", 60, "")
        ex.id, ex.sets_prescribed, ex.reps_prescribed = 1, sets, reps
        saved = plan_targets.merge(None, {1: entries}, {1: plan_targets.fingerprint(ex, _T_PHASES)}, [1])
        t = flask_app.exercise_targets(ex, _T_PHASES[phase], _T_PHASES, week, saved, 40)
        t["clock"] = {"rest": 60, "round": 60, "final": 60, "group": None}
        return t

    def test_an_effort_limit_is_not_shown_as_a_target(self):
        cap = {"phases": ["all"], "source": "Cap at RPE 8", "from": "exercise", "rpe_cap": 8}
        t = self._targets([cap], "12")
        assert t["rpe"] == (8, 8) and "RPE 8 at most" in flask_app.targets_summary(t)
        t = self._targets([cap, {"phases": ["Recovery Week 1"], "source": "RPE 5-6", "from": "phase",
                                 "rpe": [5, 6]}], "12")
        assert "RPE 5-6 |" in flask_app.targets_summary(t)

    def test_group_reps_dont_replace_reps_counted_another_way(self):
        group = {"phases": ["Foundation"], "source": "Accessories: 2 x 12-15", "from": "phase",
                 "sets": [2, 2], "reps": "12-15"}
        reps = lambda standard: self._targets([group], standard, sets=3, phase=0, week=1)
        assert reps("10-12")["reps"] == "12-15"
        assert (reps("8 per side")["reps"], reps("8 per side")["sets"]) == ("8 per side", 2)
        assert reps("8 per side")["sources"].get("reps") is None
        assert reps("30 s")["reps"] == "30 s"

    def test_per_side_is_kept_when_the_notes_shorten_it(self):
        note = lambda value: [{"phases": ["Recovery Week 1"], "source": "R", "from": "exercise", "reps": value}]
        assert self._targets(note("8"), "10 per side")["reps"] == "8 per side"
        assert self._targets(note("30 s"), "30-45 s each side")["reps"] == "30 s each side"
        assert self._targets(note("8 per leg"), "10 per side")["reps"] == "8 per leg"
        assert self._targets(note("8"), "10")["reps"] == "8"

    def test_no_weight_cut_for_holds_or_exercises_kept_as_normal(self):
        assert self._targets([], "30 s")["load"] == 1
        assert self._targets([], "12")["load"] == pytest.approx(0.825)
        kept = [{"phases": ["Recovery Week 1"], "source": "normal volume", "from": "phase", "load_pct": [100, 100]}]
        t = self._targets(kept, "8")
        assert t["load"] == 1 and "normal weight" not in flask_app.targets_summary(t)

    def test_note_rest_counts_for_a_plain_main_exercise(self):
        rests = flask_app.planned_rests([_pe("Squat", "main", 90, "Rest 2 min between sets.")])
        assert rests["Squat"]["rest"] == 120


class TestReadingThePlan:
    def test_values_need_a_source_that_is_in_the_plan(self, application, profile, unread_plan):
        import plan_targets
        with application.app_context():
            ex = PlannedExercise.query.filter_by(exercise_name="Press").first()
            raw = {"exercises": [{"id": ex.id, "targets": [
                {"phases": ["Foundation"], "source": "5 sets because I say so", "sets": 5},
                {"phases": ["Foundation"], "source": "f: 3x10  at RPE 6-7", "sets": 3, "rpe": [6, 70]},
                {"phases": ["Nonsense"], "source": "F: 3x10 at RPE 6-7", "sets": 4},
                {"phases": ["Foundation"], "source": _MAIN_R, "sets": 2},
            ]}, {"id": 99999, "targets": []}]}
            got = plan_targets.clean_reading(raw, [ex], _T_PHASES)
        assert got == {ex.id: [{"phases": ["Foundation"], "source": "f: 3x10  at RPE 6-7",
                                "from": "exercise", "sets": [3, 3]}]}

    def test_request(self, application, targets_plan, profile, unread_plan):
        import ai
        client = _targets_client(application)
        with patch("ai.get_client", return_value=client):
            ai.read_plan_targets(_T_PHASES, [{"id": 1, "name": "Press", "notes": _PRESS_NOTES}])
        kwargs = _ai_call_kwargs(client)
        assert kwargs["model"] == ai.MODEL_TARGETS
        assert "R: 2x10 at about 80 percent load" in kwargs["messages"][0]["content"]

    def test_usage_is_recorded(self, application, targets_plan):
        with application.app_context():
            assert AIUsage.query.filter_by(feature="targets").count() == 1

    def test_only_an_edited_exercise_is_read_again(self, client, application, targets_plan):
        with application.app_context():
            ids = _exercise_ids()
            assert flask_app._unread_exercises(WorkoutPlan.query.get(targets_plan)) == []
        client.patch(f"/api/plan/exercise/{ids['Curl']}", json={"notes": "R: 1x10."})
        mock_client = _mock_ai_client({"exercises": [{"id": ids["Curl"], "targets": [
            {"phases": ["Recovery Week 1"], "source": "R: 1x10", "sets": 1, "reps": "10"}]}]})
        with patch("ai.get_client", return_value=mock_client):
            html = client.get("/plan").data.decode()
        prompt = _ai_call_kwargs(mock_client)["messages"][0]["content"]
        assert "R: 1x10." in prompt and _PRESS_NOTES not in prompt
        assert "R: 1x10" in html and "R: 2x10 at about 80 percent load" in html

    def test_failed_reading_falls_back_and_isnt_repeated_at_once(self, client, application, profile, unread_plan):
        application.config["PLAN_TARGETS_AUTO"] = True
        try:
            with patch("ai.get_client", side_effect=RuntimeError("down")) as get_client:
                assert client.get("/workout/today?show=0").status_code == 200
                html = client.get("/plan").data.decode()
                assert get_client.call_count == 1
                client.post("/plan/targets/read")
                assert get_client.call_count == 2
            assert "6 exercises not read yet" in html
        finally:
            application.config.pop("PLAN_TARGETS_AUTO", None)

    def test_tests_and_plans_without_phases_never_call_claude(self, client, active_plan):
        with patch("ai.get_client") as get_client:
            client.get("/workout/today")
            client.get("/plan")
        get_client.assert_not_called()

    def test_startup_migration_adds_the_column(self):
        assert "ALTER TABLE workout_plan ADD COLUMN targets_json TEXT" in _read("app.py")


class TestCoachFollowsTheTargets:
    def _prompt(self, application, profile, phase):
        import ai
        with application.app_context():
            pw = PlannedWorkout.query.filter_by(day_of_week="Workout A").first()
            p = UserProfile.query.get(profile)
            ctx = flask_app.build_trainer_context(p, pw, phase)
            return ctx, ai._trainer_system_prompt(p, ctx)

    def test_same_numbers_as_the_page(self, application, profile, targets_plan):
        _log(application, profile, "Foundation", _WEEK_3, 8)
        ctx, text = self._prompt(application, profile, "Recovery Week 1")
        assert ("- Press: 2 sets x 10 reps, after 2 ramp sets (8 reps at 50%, 4 reps at 75% of the working weight), "
                "suggested 30 lbs, rest 45s, target RPE 5-6 this phase") in text
        assert "- Curl: 1 sets x 12 reps, suggested 17.5 lbs, rest 30s" in text
        assert "Form cues: Elbows pinned." in text
        assert "Use them exactly" in text
        assert ctx["supersets"] == [{"exercises": ["Press", "Row"], "sets": 2, "rest": 45}]

    def test_unread_plan_keeps_the_phase_override(self, application, profile, unread_plan):
        _, text = self._prompt(application, profile, "Recovery Week 1")
        assert "override the standard prescriptions" in text and "Use them exactly" not in text

    def test_ramp_sets_are_labelled_and_not_rounds(self):
        import ai
        row = lambda reps, ramp: {"weight": "30" if reps else "", "reps": reps, "rpe": "", "notes": "", "ramp": ramp}
        text = ai.format_live_snapshot({"exercises": [
            {"name": "Press", "section": "main",
             "sets": [row("8", True), row("4", True), row("10", False), row("", False)]},
            {"name": "Row", "section": "main", "sets": [row("", False), row("", False)]},
        ]}, [{"exercises": ["Press", "Row"], "sets": 2, "rest": 45}])
        assert "ramp set 2: " in text and "set 1: 30" in text
        assert "next is Row set 1" in text

    def test_checkin_names_the_working_set(self, application, profile):
        level = flask_app.CHECKIN_LEVELS["chatty"]
        with application.app_context():
            _, text = flask_app._checkin_moment(
                UserProfile.query.get(profile),
                {"type": "set_logged", "exercise": "Press", "set": 3, "set_label": "set 1",
                 "weight": "30", "reps": "10", "flags": []}, level,
                up_next={"name": "Press", "set": "set 2", "section": "main"})
        assert "Press set 1:" in text
