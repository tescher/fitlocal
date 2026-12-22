import csv
import io
import json
import os
import re
import threading
import uuid
import calendar as cal_module
from datetime import datetime, date, timedelta, timezone
from types import SimpleNamespace

from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, jsonify
from flask import session as flask_session
from flask_login import login_required, current_user
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

app = Flask(__name__)

_secret = os.environ.get("SECRET_KEY", "fitlocal-dev-key-change-me")
if _secret == "fitlocal-dev-key-change-me" and os.environ.get("FLASK_ENV") == "production":
    raise RuntimeError("SECRET_KEY must be set to a strong random value in production.")
app.secret_key = _secret

app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///fitlocal.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["GOOGLE_CLIENT_ID"] = os.environ.get("GOOGLE_CLIENT_ID", "")
app.config["GOOGLE_CLIENT_SECRET"] = os.environ.get("GOOGLE_CLIENT_SECRET", "")

# Session / cookie hardening
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Only mark cookies Secure when running behind HTTPS (set HTTPS=true in prod .env)
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("HTTPS", "false").lower() == "true"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
app.config["REMEMBER_COOKIE_SECURE"] = app.config["SESSION_COOKIE_SECURE"]
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)
app.config["WTF_CSRF_TIME_LIMIT"] = 8 * 3600  # 8 hours in seconds

# Trust one layer of reverse-proxy headers (Opalstack nginx)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

from models import (  # noqa: E402
    db, Account, UserProfile, WorkoutPlan, PlannedWorkout, PlannedExercise,
    WorkoutSession, LoggedSet, AIReview, FitnessTest, TrainingPhase, ExerciseLibrary,
    NextWorkoutNote, TrainerChatMessage, AIUsage, AIJob, ExerciseDemo, CoachEmail, calculate_age,
)
from extensions import login_manager, bcrypt, csrf, limiter, oauth_client  # noqa: E402
from exercise_names import exercise_family  # noqa: E402
import demos  # noqa: E402
import plan_targets  # noqa: E402

db.init_app(app)
login_manager.init_app(app)
bcrypt.init_app(app)
csrf.init_app(app)
limiter.init_app(app)
oauth_client.init_app(app)

# Register Google OAuth provider (skipped if credentials not set)
if os.environ.get("GOOGLE_CLIENT_ID"):
    oauth_client.register(
        name="google",
        client_id=os.environ.get("GOOGLE_CLIENT_ID"),
        client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

from auth import auth as auth_blueprint  # noqa: E402
app.register_blueprint(auth_blueprint)


@app.after_request
def set_security_headers(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Microphone allowed for this site only: trainer chat voice input
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(self), camera=()"
    # Strict CSP — relaxed only enough for inline styles used in templates
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        # Exercise demos: the browser reads wger.de's API and shows its media,
        # or a picture/video link the user pasted (demos.py).
        "img-src 'self' data: https:; "
        "media-src 'self' https:; "
        "connect-src 'self' https://wger.de; "
        # A video link plays in its site's embedded player: YouTube's
        # privacy-enhanced (no-cookie) one, Vimeo's (with dnt=1), TikTok's, Instagram's.
        "frame-src https://www.youtube-nocookie.com https://player.vimeo.com "
        "https://www.tiktok.com https://www.instagram.com; "
        "font-src 'self'; "
        "frame-ancestors 'none';"
    )
    if app.config.get("SESSION_COOKIE_SECURE"):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


with app.app_context():
    # Add account_id column to user_profile if it doesn't exist yet
    # (db.create_all won't alter existing tables)
    with db.engine.connect() as conn:
        from sqlalchemy import inspect, text
        insp = inspect(db.engine)
        if insp.has_table("user_profile"):
            cols = [c["name"] for c in insp.get_columns("user_profile")]
            if "account_id" not in cols:
                conn.execute(text(
                    "ALTER TABLE user_profile ADD COLUMN account_id INTEGER REFERENCES account(id)"
                ))
                conn.commit()
            if "birthdate" not in cols:
                conn.execute(text("ALTER TABLE user_profile ADD COLUMN birthdate DATE"))
                conn.commit()
            if "ai_budget_per_workout" not in cols:
                conn.execute(text(
                    "ALTER TABLE user_profile ADD COLUMN ai_budget_per_workout FLOAT DEFAULT 1.0"
                ))
                conn.commit()
            if "trainer_chattiness" not in cols:
                conn.execute(text(
                    "ALTER TABLE user_profile ADD COLUMN trainer_chattiness VARCHAR(20) DEFAULT 'normal'"
                ))
                conn.commit()
            if "trainer_style" not in cols:
                conn.execute(text(
                    "ALTER TABLE user_profile ADD COLUMN trainer_style VARCHAR(20) DEFAULT 'encouraging'"
                ))
                conn.commit()
            if "prefill_suggestions" not in cols:
                conn.execute(text(
                    "ALTER TABLE user_profile ADD COLUMN prefill_suggestions BOOLEAN DEFAULT 1"
                ))
                conn.commit()
            for col, ddl in (("prefill_max_rpe", "FLOAT DEFAULT 7.0"),
                             ("prefill_weight_step", "FLOAT DEFAULT 5.0"),
                             ("prefill_light_step", "FLOAT DEFAULT 2.5"),
                             ("prefill_deload_pct", "INTEGER DEFAULT 40")):
                if col not in cols:
                    conn.execute(text(f"ALTER TABLE user_profile ADD COLUMN {col} {ddl}"))
                    conn.commit()

        # Add kind to trainer_chat_message if missing (check-ins vs chat replies)
        if insp.has_table("trainer_chat_message"):
            tcm_cols = [c["name"] for c in insp.get_columns("trainer_chat_message")]
            if "kind" not in tcm_cols:
                conn.execute(text(
                    "ALTER TABLE trainer_chat_message ADD COLUMN kind VARCHAR(20) NOT NULL DEFAULT 'chat'"
                ))
                conn.commit()

        # Add status column to workout_plan if it doesn't exist, backfilling from is_active + notes
        if insp.has_table("workout_plan"):
            wp_cols = [c["name"] for c in insp.get_columns("workout_plan")]
            if "status" not in wp_cols:
                conn.execute(text(
                    "ALTER TABLE workout_plan ADD COLUMN status VARCHAR(20) DEFAULT 'inactive'"
                ))
                conn.execute(text("""
                    UPDATE workout_plan SET status = CASE
                        WHEN is_active = 1 THEN 'active'
                        WHEN notes = 'pending' THEN 'pending'
                        ELSE 'inactive'
                    END
                """))
                conn.commit()

            if "targets_json" not in wp_cols:
                conn.execute(text("ALTER TABLE workout_plan ADD COLUMN targets_json TEXT"))
                conn.commit()

        # Add status, elapsed_seconds, superset_exercises columns to workout_session if missing
        if insp.has_table("workout_session"):
            ws_cols = [c["name"] for c in insp.get_columns("workout_session")]
            if "status" not in ws_cols:
                conn.execute(text(
                    "ALTER TABLE workout_session ADD COLUMN status VARCHAR(20) DEFAULT 'completed'"
                ))
                conn.commit()
            if "elapsed_seconds" not in ws_cols:
                conn.execute(text(
                    "ALTER TABLE workout_session ADD COLUMN elapsed_seconds INTEGER DEFAULT 0"
                ))
                conn.commit()
            if "superset_exercises" not in ws_cols:
                conn.execute(text(
                    "ALTER TABLE workout_session ADD COLUMN superset_exercises TEXT"
                ))
                conn.commit()
            if "phase_name" not in ws_cols:
                conn.execute(text(
                    "ALTER TABLE workout_session ADD COLUMN phase_name VARCHAR(100)"
                ))
                conn.commit()
            if "chat_key" not in ws_cols:
                conn.execute(text("ALTER TABLE workout_session ADD COLUMN chat_key VARCHAR(32)"))
                conn.commit()

        # Add order_index and is_superset_default to planned_exercise if missing
        if insp.has_table("planned_exercise"):
            pe_cols = [c["name"] for c in insp.get_columns("planned_exercise")]
            if "order_index" not in pe_cols:
                conn.execute(text(
                    "ALTER TABLE planned_exercise ADD COLUMN order_index INTEGER DEFAULT 0"
                ))
                conn.commit()
            if "is_superset_default" not in pe_cols:
                conn.execute(text(
                    "ALTER TABLE planned_exercise ADD COLUMN is_superset_default BOOLEAN DEFAULT 0"
                ))
                conn.commit()

        # Add weight_b and reps_b to logged_set if missing
        if insp.has_table("logged_set"):
            ls_cols = [c["name"] for c in insp.get_columns("logged_set")]
            if "weight_b" not in ls_cols:
                conn.execute(text("ALTER TABLE logged_set ADD COLUMN weight_b FLOAT"))
                conn.commit()
            if "reps_b" not in ls_cols:
                conn.execute(text("ALTER TABLE logged_set ADD COLUMN reps_b INTEGER"))
                conn.commit()
            if "rest_started_s" not in ls_cols:
                conn.execute(text("ALTER TABLE logged_set ADD COLUMN rest_started_s INTEGER"))
                conn.commit()

    db.create_all()

    # migrate.py works on a SQLite file; run it against the configured database only.
    from migrate import migrate as _run_migrations
    db_url = db.engine.url
    if db_url.get_backend_name() == "sqlite" and db_url.database not in (None, "", ":memory:"):
        _run_migrations(db_url.database)

    # One-time migration: link an existing UserProfile to a new Account
    # so legacy data is not lost when auth is first enabled.
    if Account.query.count() == 0:
        existing_profile = UserProfile.query.first()
        if existing_profile and existing_profile.account_id is None:
            migrated = Account(
                email="local@fitlocal.local",
                email_claimed=False,
                is_admin=True,
            )
            db.session.add(migrated)
            db.session.flush()
            existing_profile.account_id = migrated.id
            db.session.commit()


@app.before_request
def redirect_unclaimed_account():
    """Block all non-auth requests until the legacy migrated account is claimed."""
    if request.endpoint is None:
        return
    if request.endpoint.startswith("static") or request.endpoint.startswith("auth."):
        return
    unclaimed = Account.query.filter_by(email_claimed=False).first()
    if unclaimed:
        return redirect(url_for("auth.claim_account"))


_LOCAL_TIME_FALLBACK_FORMATS = {
    "datetime": "%B %d, %Y at %I:%M %p UTC",
    "date": "%b %d, %Y",
}


@app.template_filter("local_time")
def local_time(dt, fmt="datetime"):
    """Render a stored UTC datetime as <time> for base.html to show in the viewer's
    local timezone. created_at-style columns hold naive UTC; the text inside is the
    UTC fallback if JavaScript doesn't run. fmt is "datetime" or "date"."""
    if dt is None:
        return Markup("")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return Markup('<time class="local-time" datetime="{}Z" data-format="{}">{}</time>').format(
        dt.isoformat(timespec="seconds"), fmt, dt.strftime(_LOCAL_TIME_FALLBACK_FORMATS[fmt])
    )


DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

SESSION_STATUS_COMPLETED = 'completed'
SESSION_STATUS_PAUSED = 'paused'


def get_profile():
    if not current_user.is_authenticated:
        return None
    return UserProfile.query.filter_by(account_id=current_user.id).first()


# ---------------------------------------------------------------------------
# AI usage tracking and the in-workout trainer chat
# ---------------------------------------------------------------------------

DEFAULT_AI_BUDGET = 1.0
AI_BUDGET_RANGE = (0.05, 50.0)
AI_FEATURE_LABELS = {"chat": "Trainer chat", "checkin": "Trainer check-ins",
                     "plan": "Plan generation", "review": "Progress reviews",
                     "demo_search": "Demo video searches", "targets": "Reading plan targets"}

CHAT_KEY_RE = re.compile(r"[0-9a-f]{32}")

# Workout autosave: workout_today.html keeps the unsaved workout in localStorage
# under WORKOUT_DRAFT_KEY_PREFIX + profile id. After a log or pause is saved,
# this session flag makes base.html clear it on the next page rendered.
WORKOUT_DRAFT_KEY_PREFIX = "fitlocal.workoutDraft."
CLEAR_WORKOUT_DRAFT = "clear_workout_draft"
CHAT_MESSAGE_MAX_CHARS = 2000
CHAT_HISTORY_MAX_MESSAGES = 40  # even, so the replayed history starts on a user turn


def record_ai_usage(profile_id, feature, chat_key=None):
    """Return an on_usage callback for ai.* calls that saves tokens and cost.

    Commits right away: the tokens were spent even if the caller later fails.
    """
    def _record(model, usage):
        from ai import estimate_cost
        db.session.add(AIUsage(
            user_id=profile_id,
            feature=feature,
            model=model,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
            cost_usd=estimate_cost(model, usage),
            chat_key=chat_key,
        ))
        db.session.commit()
    return _record


def _chat_messages(profile_id, chat_key):
    return (TrainerChatMessage.query
            .filter_by(user_id=profile_id, chat_key=chat_key)
            .order_by(TrainerChatMessage.id).all())


def _chat_usage_summary(profile, chat_key):
    """Data for the chat panel's usage meter: this workout's spend vs budget."""
    cost = (db.session.query(db.func.coalesce(db.func.sum(AIUsage.cost_usd), 0.0))
            .filter(AIUsage.user_id == profile.id, AIUsage.chat_key == chat_key).scalar())
    messages = TrainerChatMessage.query.filter_by(
        user_id=profile.id, chat_key=chat_key, role="user").count()
    checkins = TrainerChatMessage.query.filter_by(
        user_id=profile.id, chat_key=chat_key, kind="checkin").count()
    return {
        "messages": messages,
        "checkins": checkins,
        "cost": round(cost, 4),
        "budget": profile.ai_budget_per_workout or DEFAULT_AI_BUDGET,
    }


def _monthly_ai_usage(profile):
    """This calendar month's (UTC) AI spend, total and per feature."""
    month_start = datetime.now(timezone.utc).replace(
        tzinfo=None, day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = (db.session.query(AIUsage.feature, db.func.count(AIUsage.id), db.func.sum(AIUsage.cost_usd))
            .filter(AIUsage.user_id == profile.id, AIUsage.created_at >= month_start)
            .group_by(AIUsage.feature).all())
    features = [
        {"label": AI_FEATURE_LABELS.get(feature, feature), "requests": count, "cost": cost or 0.0}
        for feature, count, cost in sorted(rows, key=lambda r: -(r[2] or 0))
    ]
    return {"since": month_start.date(), "total": sum(f["cost"] for f in features), "features": features}


def _format_recent_performance(recent):
    """'Oct 17: 135 lbs x 10, 135 lbs x 9 @RPE 8; ...' for the trainer prompt."""
    sessions = []
    for sess in recent:
        sets = []
        for set_number in sorted(sess["sets"]):
            s = sess["sets"][set_number]
            text = (f"{s['weight']:g} lbs x {s['reps'] or 0}" if s["weight"]
                    else f"bodyweight x {s['reps'] or 0}")
            if s["rpe"]:
                text += f" @RPE {rpe_filter(s['rpe'])}"
            sets.append(text)
        sessions.append(f"{sess['date'].strftime('%b %d')}: " + ", ".join(sets))
    return "; ".join(sessions)


def _latest_review_suggestions(profile_id, max_chars=1500):
    latest = AIReview.query.filter_by(user_id=profile_id).order_by(AIReview.created_at.desc()).first()
    if not latest or not latest.suggestions_json:
        return ""
    try:
        suggestions = json.loads(latest.suggestions_json).get("suggestions") or []
    except (ValueError, AttributeError):
        return ""
    if not isinstance(suggestions, list):
        suggestions = [suggestions]
    text = "; ".join(s if isinstance(s, str) else json.dumps(s) for s in suggestions)
    return text[:max_chars]


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


REST_FALLBACK_SECONDS = 90  # also what the trainer's long-rest check assumes


@app.template_global()
def phase_rest_seconds(rest_seconds, phase_type):
    """Suggested rest for a set, started by the clock on each set row of
    /workout/today. Uses the exercise's planned rest (90 s when it has none).
    In a recovery (deload) phase the weights are light, so rest is cut by about
    a third, rounded to 15 s, at least 30 s and never longer than planned."""
    rest = int(rest_seconds or 0) or REST_FALLBACK_SECONDS
    if phase_type != "recovery":
        return rest
    return min(rest, max(30, int(round(rest * 2 / 3 / 15.0)) * 15))


TRANSITION_REST_SECONDS = 15  # warm-up, cool-down and superset changeovers

_REST_UNIT = r"(s|secs?|seconds?|mins?|minutes?)\b"
_REST_AMOUNT = r"(?:\d+\s*(?:-|to|–)\s*)?(\d+)"  # a range like "30-45" uses its upper end
# "Rest 45 s", "Rest: 45 s", "rest ~45s", "Rest 30-45 s", "Rest 1:30" ...
# "Recover 45 s", and "Pause 30 s between sides" (a pause without "between"
# is a tempo pause inside a rep, not a rest).
_REST_DURATION = (r"\b(?:rest|recover(?:y)?|pause(?=[^.;]*\bbetween\b))\s*:?\s*"
                  r"(?:for\s+|of\s+|about\s+|~\s*)?"
                  r"(?:(\d*):(\d{2})|" + _REST_AMOUNT + r"\s*" + _REST_UNIT + r")")
# ... and "45 s rest", "45-second rest", "45 sec of rest", "30 s break",
# "30 s between rounds".
_DURATION_REST = (_REST_AMOUNT + r"\s*-?\s*" + _REST_UNIT
                  + r"\s*(?:(?:of\s+)?(?:rest|recovery|break)\b|between\b)")
_PAIR_REST = re.compile(r"^\s*after\s+(?:the\s+|each\s+)?(?:pair|both|completing|superset|round)", re.I)
_SUPERSET_LABEL = re.compile(r"^\s*([A-Z])(\d)\b")


def rest_from_text(text):
    """A rest written in an exercise's notes, as (seconds, after_pair), or None.

    "Rest 75 s after the pair." -> (75, True); "Rest 30 s between rounds." ->
    (30, False). A rest inside a set ("hit failure, rest 15 sec, continue",
    rest-pause) is not a rest between sets, so a sentence that mentions
    failure or rest-pause is skipped."""
    for sentence in re.split(r"(?<=[.!?;])\s+", text or ""):
        if re.search(r"failure|rest-pause", sentence, re.I):
            continue
        m = re.search(_REST_DURATION, sentence, re.I)
        if m:
            if m.group(2):
                seconds = int(m.group(1) or 0) * 60 + int(m.group(2))
            else:
                seconds = int(m.group(3)) * (60 if m.group(4).lower().startswith("m") else 1)
        else:
            m = re.search(_DURATION_REST, sentence, re.I)
            if not m:
                continue
            seconds = int(m.group(1)) * (60 if m.group(2).lower().startswith("m") else 1)
        if seconds <= 0:
            continue
        return seconds, bool(_PAIR_REST.match(sentence[m.end():]))
    return None


def planned_rests(exercises, written=None):
    """What each exercise's set-row clocks start, before the recovery-phase cut:
    {name: {"rest", "group", "round", "final", "exact"}}.

    written ({name: (seconds, exact) or None}) is the rest the plan's text gives
    for the exercises that have been read (exercise_targets()); the notes of the
    others are searched here. "exact" marks a rest the plan gives for this phase,
    which the recovery-phase cut must leave alone.

    - "rest": the clock of an exercise that is not in a superset. Warm-up and
      cool-down: the rest in the notes, else their rest_seconds, else a 15 s
      transition. Main: the rest in the notes, else the planned rest_seconds
      (90 s when none).
    - "group": the superset letter shared by a pair written in the plan's notes
      (A1/A2, B1/B2, ...; or an unlabelled "go straight into" with the next
      exercise), else None.
    - "round" / "final" (Tim, 2026-12-02: "Set A1 - 15s - B1 - 15s - A2 - 15s -
      B2 - Plan rest"): within a superset every changeover between exercises is
      15 s. After each pair the clock uses the plan rest (Tim, 2026-12-13: after
      every pair, not only the last): "round" is the last exercise's
      rest_seconds, else its partner's, else 15 s; "final" falls back to 90 s.
      A rest in either exercise's notes ("Rest 75 s after the pair") is used for
      both instead. An exercise toggled to Superset on the page is a superset of
      one: its rounds are its set rows.
    The page's clockRestSeconds() picks transition, round or final per set row
    when the clock is tapped, so rows added with "+ Add Set" count."""
    written = written or {}
    texts, exact = {}, {}
    for e in exercises:
        if e.exercise_name in written:
            texts[e.exercise_name], exact[e.exercise_name] = written[e.exercise_name] or (None, False)
        else:
            found = rest_from_text(e.notes)
            texts[e.exercise_name], exact[e.exercise_name] = (found[0] if found else None), False
    groups = {}
    for e in exercises:
        m = _SUPERSET_LABEL.match(e.notes or "")
        if m:
            groups.setdefault(m.group(1), []).append(e)
    groups = {k: v for k, v in groups.items() if len(v) > 1}
    grouped = {e.exercise_name for members in groups.values() for e in members}
    for i, e in enumerate(exercises[:-1]):
        nxt = exercises[i + 1]
        if (e.exercise_name not in grouped and nxt.exercise_name not in grouped
                and re.search(r"go straight into|immediately followed by", e.notes or "", re.I)):
            groups[f"pair{i + 1}"] = [e, nxt]
            grouped.update((e.exercise_name, nxt.exercise_name))

    rests = {}
    for e in exercises:
        text = texts[e.exercise_name]
        if e.exercise_type in ("warmup", "cooldown"):
            # Tim, 2026-12-15: the page shows "Rest: 30s", so the clock uses it.
            rest = text or int(e.rest_seconds or 0) or TRANSITION_REST_SECONDS
        else:
            rest = text or int(e.rest_seconds or 0) or REST_FALLBACK_SECONDS
        rests[e.exercise_name] = {"rest": rest, "group": None,
                                  "round": text or TRANSITION_REST_SECONDS,
                                  "final": rest, "exact": exact[e.exercise_name]}

    for key, members in groups.items():
        source = next((e.exercise_name for e in sorted(members, key=lambda m: not exact[m.exercise_name])
                       if texts[e.exercise_name]), None)
        pair_rest = texts.get(source)
        plan_rest = next((int(e.rest_seconds) for e in reversed(members) if e.rest_seconds), None)
        for e in members:
            rests[e.exercise_name].update(
                group=key,
                round=pair_rest or plan_rest or TRANSITION_REST_SECONDS,
                final=pair_rest or plan_rest or REST_FALLBACK_SECONDS,
                exact=exact.get(source, False))
    return rests


# ---------------------------------------------------------------------------
# Today's targets: the plan's prescription for each exercise in a phase
# ---------------------------------------------------------------------------
# Tim, 2026-12-22: "The set lines and the coach should follow the plan at all
# times ... Only fall back to profile or guess if ALL of that is missing."
# plan_targets.py holds what the plan's text says; exercise_targets() is the one
# place that combines it with the standard fields and the defaults.

def _plan_phases(plan):
    try:
        phases = json.loads(plan.plan_json or "{}").get("phases") or [] if plan else []
    except (ValueError, AttributeError):
        phases = []
    return [p for p in phases if isinstance(p, dict) and p.get("phase_name")]


def _phase_week(phase, position, days_per_week):
    """The plan week the next workout falls in: counted from workouts done when
    phase is the current one (never from dates), else the phase's first week."""
    start = _int_or_none(phase.get("week_start"))
    if start is None:
        return None
    if not position or position.get("phase_name") != phase["phase_name"]:
        return start
    week = start + ((position.get("workout_in_phase") or 1) - 1) // max(days_per_week or 3, 1)
    return min(week, _int_or_none(phase.get("week_end")) or week)


_PLAIN_REPS_RE = re.compile(r"\s*\d+(\s*(-|–|—|to)\s*\d+)?\s*(reps)?\s*", re.I)
_PER_SIDE_RE = re.compile(r"\b(?:per|each|every)\s+(?:side|leg|arm|hand|foot|way|direction)\b", re.I)
_TIMED_REPS_RE = re.compile(r"\d\s*-?\s*(?:s|secs?|seconds?|mins?|minutes?)\b", re.I)


def _planned_reps(ex, said, phase_name, phases):
    """(reps, whether they come from the reading). A phase's rule for a whole
    group ("Accessories: 2 x 12-15") doesn't replace standard reps counted
    another way, such as "8 per side" or "30 s"; and "per side" is kept when the
    exercise's note for the phase shortens it to "1x8"."""
    standard = phase_reps(ex.reps_prescribed, phase_name, phases)
    if "reps" not in said:
        return standard, False
    reps = said["reps"]["value"]
    if (said["reps"]["rank"] == plan_targets.PHASE_TEXT and _PLAIN_REPS_RE.fullmatch(reps)
            and re.search(r"\d", standard or "") and not _PLAIN_REPS_RE.fullmatch(standard)):
        return standard, False
    per_side = _PER_SIDE_RE.search(standard or "")
    if per_side and not _PER_SIDE_RE.search(reps):
        reps = f"{reps} {per_side.group(0)}"
    return reps, True


def exercise_targets(ex, phase, phases, week, targets_json, deload_pct):
    """What to do for one planned exercise in this phase:
    {sets, ramp_sets, reps, rpe (low, high) or None, rpe_is_limit (the plan gives
    only a limit such as "cap at RPE 8", not a target), load (share of the normal
    working weight; None outside a load instruction), bodyweight, rest (seconds,
    exact) or None, read, sources {field: text}}.

    Each value comes from the plan's text (plan_targets.planned_values()), else
    the exercise's standard fields, else a default: a recovery phase whose plan
    gives no load uses the profile's deload cut. For an exercise that hasn't
    been read, the notes and phase description are searched for the usual
    wordings instead."""
    name = phase["phase_name"] if phase else None
    recovery = bool(phase) and phase.get("phase_type") == "recovery"
    main = (ex.exercise_type or "main") == "main"
    entries = plan_targets.entries_for(ex, phases, targets_json)
    said = plan_targets.planned_values(entries, name, week)
    sources = {field: v["source"] for field, v in said.items()}
    value = lambda field: said[field]["value"] if field in said else None

    # A range such as "1-2 sets" keeps the standard count when it is inside it.
    standard = int(ex.sets_prescribed or 1)
    sets = min(max(standard, value("sets")[0]), value("sets")[1]) if value("sets") else standard

    reps, reps_read = _planned_reps(ex, said, name, phases)
    if not reps_read:
        sources.pop("reps", None)

    rpe_is_limit = False
    if entries is None:
        rpe = target_rpe(ex.notes, name, phases, own_phase=True) if main else None
    else:
        rpe = tuple(value("rpe")) if value("rpe") else None
        cap = value("rpe_cap")
        if cap is not None:
            rpe_is_limit = rpe is None
            rpe = (min(rpe[0], cap), min(rpe[1], cap)) if rpe else (cap, cap)

    load = None
    if recovery and main:
        if value("load_pct"):
            load = sum(value("load_pct")) / 200
        elif _TIMED_REPS_RE.search(reps or ""):
            load = 1    # a hold is eased by its time and sets, not a weight cut
        else:
            load = 1 - recovery_cut(phase.get("description"), default=deload_pct / 100)

    rest = None
    if value("rest_seconds"):
        rest = (value("rest_seconds"), said["rest_seconds"]["rank"] < plan_targets.EXERCISE_GENERAL)
    return {"sets": sets, "ramp_sets": value("ramp_sets") or [],
            "reps": reps, "rpe": rpe, "rpe_is_limit": rpe_is_limit,
            "load": load, "bodyweight": bool(value("bodyweight")), "rest": rest,
            "read": entries is not None, "sources": sources}


def workout_targets(profile, exercises, plan, phase, position=None):
    """exercise_targets() for a workout's exercises in one phase (a plan_json
    phase dict, or None), plus "clock": the final seconds each exercise's clocks
    start ({"rest", "round", "final", "group"}). Keyed by exercise name."""
    phases = _plan_phases(plan)
    week = _phase_week(phase, position, plan.days_per_week) if phase else None
    deload_pct = prefill_rules(profile)["deload_pct"]
    targets = {ex.exercise_name: exercise_targets(ex, phase, phases, week, plan.targets_json if plan else None,
                                                  deload_pct) for ex in exercises}
    rests = planned_rests(exercises, {name: t["rest"] for name, t in targets.items() if t["read"]})
    phase_type = phase.get("phase_type") if phase else None
    for name, t in targets.items():
        r = rests[name]
        cut = (lambda s: s) if r["exact"] else (lambda s: phase_rest_seconds(s, phase_type))
        t["clock"] = {"rest": cut(r["rest"]), "round": cut(r["round"]), "final": cut(r["final"]),
                      "group": r["group"]}
    return targets


def targets_summary(t):
    """One line for the workout and plan pages: "2 ramp + 2 sets x 10 reps | ..."."""
    ramp = f"{len(t['ramp_sets'])} ramp + " if t["ramp_sets"] else ""
    reps = t["reps"] if re.search(r"[a-z]", t["reps"], re.I) else f"{t['reps']} reps"
    parts = [f"{ramp}{t['sets']} set{'' if t['sets'] == 1 else 's'} x {reps}"]
    if t["rpe"]:
        low, high = t["rpe"]
        parts.append(f"RPE {low:g}" + (f"-{high:g}" if high != low else "")
                     + (" at most" if t["rpe_is_limit"] else ""))
    if t["bodyweight"]:
        parts.append("bodyweight")
    elif t["load"] not in (None, 1):
        parts.append(f"{t['load'] * 100:g}% of normal weight")
    clock = t["clock"]
    parts.append(f"Rest: {clock['round'] if clock['group'] else clock['rest']}s")
    return " | ".join(parts)


ADDED_EXERCISE_RESTS = {"rest": REST_FALLBACK_SECONDS, "group": None,
                        "round": TRANSITION_REST_SECONDS, "final": REST_FALLBACK_SECONDS}


def _trainer_phase(profile, planned_workout, phase_name=None):
    """The plan phase this workout belongs to, for the trainer prompt, or None
    when the plan has no phases.

    Uses phase_name (the phase picked on the workout page) when it names one of
    the plan's phases, otherwise the user's current phase from get_plan_position.
    """
    plan = planned_workout.plan
    if plan is None:
        return None
    try:
        phases = json.loads(plan.plan_json or "{}").get("phases") or []
    except (ValueError, AttributeError):
        phases = []
    phases = [p for p in phases if isinstance(p, dict) and p.get("phase_name")]
    if not phases:
        return None
    by_name = {p["phase_name"]: p for p in phases}

    position = get_plan_position(profile.id, plan)
    chosen = by_name.get(phase_name) if phase_name else None
    if chosen is None:
        chosen = by_name.get(position["phase_name"]) if position else None
    if chosen is None:
        chosen = phases[0]

    in_this_phase = position and position.get("phase_name") == chosen["phase_name"]
    week_ends = [_int_or_none(p.get("week_end")) for p in phases]
    return {
        "name": chosen["phase_name"],
        "is_recovery": chosen.get("phase_type") == "recovery",
        "week_start": _int_or_none(chosen.get("week_start")),
        "week_end": _int_or_none(chosen.get("week_end")),
        "total_weeks": max([w for w in week_ends if w] or [0]) or None,
        "description": str(chosen.get("description") or "")[:2000],
        "workout_in_phase": position.get("workout_in_phase") if in_this_phase else None,
        "phase_total_workouts": position.get("phase_total_workouts") if in_this_phase else None,
    }


def build_trainer_context(profile, planned_workout, phase_name=None):
    """The parts of the trainer chat prompt that stay fixed for a workout.

    phase_name is the phase picked on the workout page; see _trainer_phase.
    """
    exercises = (PlannedExercise.query.filter_by(planned_workout_id=planned_workout.id)
                 .order_by(PlannedExercise.order_index).all())
    plan = planned_workout.plan
    phase = _trainer_phase(profile, planned_workout, phase_name)
    plan_phase = next((p for p in _plan_phases(plan) if phase and p["phase_name"] == phase["name"]), None)
    targets = workout_targets(profile, exercises, plan, plan_phase,
                              get_plan_position(profile.id, plan) if plan else None)
    skip = [p["phase_name"] for p in _plan_phases(plan) if p.get("phase_type") == "recovery"]
    suggested = {ex.exercise_name: suggest_for_targets(
        get_last_performance(profile.id, ex.exercise_name, skip_phases=skip, with_numbers=True),
        targets[ex.exercise_name], ex.exercise_type, prefill_rules(profile)) for ex in exercises}

    def _clock(name):
        clock = targets[name]["clock"]
        return clock["round"] if clock["group"] else clock["rest"]

    return {
        "plan_name": planned_workout.plan.name if planned_workout.plan else None,
        "workout_name": planned_workout.workout_name,
        "phase": phase,
        "targets_ready": bool(targets) and all(t["read"] for t in targets.values()),
        "exercises": [{
            "name": ex.exercise_name,
            "sets": targets[ex.exercise_name]["sets"],
            "ramp_sets": targets[ex.exercise_name]["ramp_sets"],
            "reps": targets[ex.exercise_name]["reps"],
            "rest_seconds": _clock(ex.exercise_name),
            "notes": ex.notes,
            "form_cues": ex.form_cues,
            "target_rpe": targets[ex.exercise_name]["rpe"],
            "rpe_is_limit": targets[ex.exercise_name]["rpe_is_limit"],
            "suggested": _suggested_text(suggested[ex.exercise_name], len(targets[ex.exercise_name]["ramp_sets"])),
            "recent": _format_recent_performance(
                get_recent_performance(profile.id, ex.exercise_name, limit=2)),
        } for ex in exercises],
        "supersets": plan_supersets(exercises, targets),
        "review_suggestions": _latest_review_suggestions(profile.id),
    }


def _suggested_text(suggestion, ramps):
    """The working sets' suggested weights for the trainer ("30 lbs", or
    "35, 35, 30 lbs" when they differ), or None when there is no weight."""
    weights = [s["weight"] for n, s in sorted(suggestion.items()) if n > ramps]
    if not weights or None in weights:
        return None
    if len(set(weights)) == 1:
        weights = weights[:1]
    return ", ".join(f"{w:g}" for w in weights) + " lbs"


def plan_supersets(exercises, targets=None):
    """The plan's supersets, in workout order, for the trainer: [{"exercises":
    [names in order], "sets": rounds, "rest": seconds after each pair}]. Uses the
    same pairing as the rest clock (planned_rests()): A1/A2 labels or "go
    straight into" in the notes."""
    rests = planned_rests(exercises)
    groups = {}
    for ex in exercises:
        key = rests[ex.exercise_name]["group"]
        if key:
            groups.setdefault(key, []).append(ex)
    return [{"exercises": [e.exercise_name for e in members],
             "sets": max(targets[e.exercise_name]["sets"] if targets else int(e.sets_prescribed or 0)
                         for e in members),
             "rest": (targets[members[-1].exercise_name]["clock"]["round"] if targets
                      else rests[members[-1].exercise_name]["round"])}
            for members in groups.values()]


def _chat_api_messages(rows):
    """Stored chat rows in Messages API form, rebuilt exactly as first sent so
    history replays unchanged: a user turn is its status block + text, and a
    check-in is its prompt (as a user turn) followed by the trainer's reply."""
    messages = []
    for row in rows:
        if row.kind == "checkin":
            messages.append({"role": "user", "content": row.context or "[Check-in]"})
            messages.append({"role": "assistant", "content": row.content})
        elif row.role == "user" and row.context:
            messages.append({"role": "user", "content": f"{row.context}\n\n{row.content}"})
        else:
            messages.append({"role": row.role, "content": row.content})
    while messages and messages[0]["role"] != "user":  # history may be trimmed mid-pair
        messages.pop(0)
    return messages


# ---------------------------------------------------------------------------
# Trainer check-ins: the trainer speaking up unprompted during a workout
# ---------------------------------------------------------------------------

# Moments the workout page can report, most important first. "pr" and
# "beat_last_time" come from classify_set(); "set" is any other logged set.
CHECKIN_PRIORITY = [
    "pr", "skipped_sets", "rep_drop", "high_rpe", "beat_last_time", "long_rest",
    "idle", "exercise_done", "last_exercise", "halfway", "first_set", "set",
]
_QUIET_EVENTS = ["pr", "skipped_sets", "long_rest", "idle"]
_NORMAL_EVENTS = _QUIET_EVENTS + [
    "rep_drop", "high_rpe", "beat_last_time", "exercise_done", "last_exercise", "halfway", "first_set"]

# How often the trainer may speak up. gap_minutes is the minimum time between
# check-ins (personal records ignore it); a rest counts as long once it passes
# max(prescribed x long_rest_factor, prescribed + 60s); idle_minutes is how
# long with no set logged before it nudges. Sent to the page as JSON.
CHECKIN_LEVELS = {
    "off": {"label": "Off"},
    "quiet": {"label": "Quiet", "gap_minutes": 15, "long_rest_factor": 3, "idle_minutes": 15,
              "events": _QUIET_EVENTS},
    "normal": {"label": "Normal", "gap_minutes": 8, "long_rest_factor": 2, "idle_minutes": 10,
               "events": _NORMAL_EVENTS},
    "chatty": {"label": "Chatty", "gap_minutes": 3, "long_rest_factor": 1.5, "idle_minutes": 6,
               "events": _NORMAL_EVENTS + ["set"]},
}
DEFAULT_CHATTINESS = "normal"

from ai import COACH_STYLES as _COACH_STYLES, DEFAULT_COACH_STYLE as COACH_STYLES_DEFAULT  # noqa: E402
COACH_STYLE_OPTIONS = [(key, style["label"]) for key, style in _COACH_STYLES.items()]
DEFAULT_REST_SECONDS = 90
CHECKIN_FLAGS = {"first_set", "high_rpe", "rep_drop", "exercise_done", "skipped_sets", "halfway",
                 "last_exercise"}


def _fmt_set(weight, reps):
    return f"{weight:g} lbs x {reps}" if weight else f"bodyweight x {reps}"


def classify_set(profile_id, exercise_name, set_number, weight, reps):
    """Compare a just-logged set with this user's completed history.

    Returns {"kind": "pr", "previous": ...} for a personal record (heavier than
    ever, or more reps at the heaviest weight; for bodyweight, most reps ever),
    {"kind": "beat_last_time", "previous": ...} for beating the same set last
    session, or None (also when there is no history to compare with).
    """
    if not reps or reps <= 0:
        return None
    weight = weight or 0
    sessions = (WorkoutSession.query
                .filter(WorkoutSession.user_id == profile_id,
                        WorkoutSession.status == SESSION_STATUS_COMPLETED,
                        WorkoutSession.logged_sets.any(LoggedSet.exercise_name == exercise_name))
                .order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc()).all())
    prior = [s for ws in sessions for s in ws.logged_sets
             if s.exercise_name == exercise_name and (s.reps_completed or 0) > 0]
    if not prior:
        return None

    same_kind = [s for s in prior if bool(s.weight_lbs) == bool(weight)]
    if same_kind:
        if weight:
            best_weight = max(s.weight_lbs for s in same_kind)
            best_reps = max(s.reps_completed for s in same_kind if s.weight_lbs == best_weight)
            if weight > best_weight or (weight == best_weight and reps > best_reps):
                return {"kind": "pr", "previous": f"best was {_fmt_set(best_weight, best_reps)}"}
        else:
            best_reps = max(s.reps_completed for s in same_kind)
            if reps > best_reps:
                return {"kind": "pr", "previous": f"best was {_fmt_set(0, best_reps)}"}

    last = next((s for s in sessions[0].logged_sets
                 if s.exercise_name == exercise_name and s.set_number == set_number), None)
    if last and last.reps_completed:
        last_weight = last.weight_lbs or 0
        if ((weight > last_weight and reps >= last.reps_completed)
                or (weight == last_weight and reps > last.reps_completed)):
            return {"kind": "beat_last_time",
                    "previous": f"last time was {_fmt_set(last_weight, last.reps_completed)}"}
    return None


def _number_or_none(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _workouts_this_week(profile_id):
    today = date.today()
    return WorkoutSession.query.filter(
        WorkoutSession.user_id == profile_id,
        WorkoutSession.date >= today - timedelta(days=today.weekday()),
        WorkoutSession.status == SESSION_STATUS_COMPLETED,
    ).count()


def _checkin_moment(profile, event, level, supersets=None):
    """Pick the most important moment in a page event that this chattiness
    level speaks up for. Returns (kind, description) or None. supersets
    (plan_supersets()) keeps moving between the exercises of a superset from
    counting as skipping sets."""
    if not isinstance(event, dict):
        return None
    allowed = set(level["events"])
    exercise = str(event.get("exercise") or "").strip()[:100]
    event_type = event.get("type")

    if event_type == "set_logged":
        set_number = int(_number_or_none(event.get("set")) or 0)
        weight = _number_or_none(event.get("weight"))
        reps = _number_or_none(event.get("reps"))
        reps = int(reps) if reps is not None else None
        flags = {f for f in (event.get("flags") or []) if f in CHECKIN_FLAGS} if isinstance(
            event.get("flags"), list) else set()
        label = str(event.get("set_label") or "")
        if not re.fullmatch(r"ramp set|set \d{1,2}", label):
            label = f"set {set_number}"
        this_set = f"{exercise} {label}: {_fmt_set(weight, reps or 0)}"
        candidates = {"set": f"They just logged {this_set}."}
        result = classify_set(profile.id, exercise, set_number, weight, reps) if exercise else None
        if result and result["kind"] == "pr":
            candidates["pr"] = f"{this_set}. That's a personal record ({result['previous']})."
        elif result:
            candidates["beat_last_time"] = f"{this_set}, which beats last time ({result['previous']})."
        skipped = str(event.get("skipped_exercise") or "the previous exercise")[:100]
        if any(skipped in g["exercises"] and exercise in g["exercises"] for g in supersets or []):
            flags.discard("skipped_sets")  # A1 -> A2 is the superset, not a skip
        if "skipped_sets" in flags:
            candidates["skipped_sets"] = f"They moved on from {skipped} with sets still unlogged."
        if "rep_drop" in flags:
            candidates["rep_drop"] = f"{this_set}. Reps are down 30% or more from their first set."
        if "high_rpe" in flags:
            candidates["high_rpe"] = f"{this_set}. RPE 9 or higher on two sets in a row."
        if "exercise_done" in flags:
            candidates["exercise_done"] = f"They just finished every set of {exercise}."
        if "last_exercise" in flags:
            candidates["last_exercise"] = f"They've started {exercise}, the last exercise of the workout."
        if "halfway" in flags:
            candidates["halfway"] = "They're about halfway through today's sets."
        if "first_set" in flags:
            n = _workouts_this_week(profile.id) + 1
            candidates["first_set"] = (f"First set of the day is in ({this_set}). This is workout {n} "
                                       f"this week; they're on a {_checkin_week_streak(profile)}-week streak "
                                       f"of hitting their plan's days per week.")
    elif event_type == "long_rest":
        # seconds counts from when the last set ended (its clock tap). The page
        # can't tell when the next set started, so work_allowance is the next
        # set's likely working time, which isn't rest (Tim, 2026-12-13).
        seconds = _number_or_none(event.get("seconds")) or 0
        allowance = min(max(_number_or_none(event.get("work_allowance")) or 0, 0), 180)
        rest = seconds - allowance
        prescribed = _number_or_none(event.get("prescribed_rest")) or DEFAULT_REST_SECONDS
        threshold = max(prescribed * level["long_rest_factor"], prescribed + 60)
        if rest < threshold:
            return None
        where = f"{exercise or 'the current exercise'}"
        if allowance:
            r_min, r_sec = divmod(int(rest), 60)
            t_min, t_sec = divmod(int(seconds), 60)
            text = (f"About {r_min} min {r_sec} s of rest since their last set of {where} ended "
                    f"({t_min} min {t_sec} s since it ended, less about {int(allowance)} s for the "
                    f"next set in case they've started it); prescribed rest is {int(prescribed)} s.")
        else:
            minutes, secs = divmod(int(seconds), 60)
            text = (f"It's been {minutes} min {secs} s since their last set of {where}; "
                    f"prescribed rest is {int(prescribed)} s.")
        candidates = {"long_rest": text}
    elif event_type == "idle":
        seconds = _number_or_none(event.get("seconds")) or 0
        if seconds < level["idle_minutes"] * 60:
            return None
        candidates = {"idle": f"{int(seconds // 60)} minutes into the session and no sets logged yet."}
    else:
        return None

    for kind in CHECKIN_PRIORITY:
        if kind in candidates and kind in allowed:
            return kind, candidates[kind]
    return None


def _last_checkin_age_minutes(profile_id, chat_key):
    last = (TrainerChatMessage.query
            .filter_by(user_id=profile_id, chat_key=chat_key, kind="checkin")
            .order_by(TrainerChatMessage.id.desc()).first())
    if not last or not last.created_at:
        return None
    created = last.created_at.replace(tzinfo=None)
    return (datetime.now(timezone.utc).replace(tzinfo=None) - created).total_seconds() / 60


def get_active_plan(user_id):
    return WorkoutPlan.query.filter_by(status="active", user_id=user_id).first()


# Review ranges: key -> (display label, lookback days or None for the whole current plan,
# phrase used in the AI prompt or None for the plan wording).
REVIEW_RANGES = {
    "1m": ("Last 1 month", 30, "the last month"),
    "3m": ("Last 3 months", 90, "the last 3 months"),
    "plan": ("Entire plan", None, None),
}
DEFAULT_REVIEW_RANGE = "plan"


def _get_review_sessions(user_id, plan_id, review_range=DEFAULT_REVIEW_RANGE):
    """Return completed WorkoutSessions for a progress review, newest first.

    "plan" returns the given plan's sessions. The time-based ranges return every
    completed session in the window, whichever plan (if any) it belonged to.
    """
    days = REVIEW_RANGES[review_range][1]
    if days is not None:
        cutoff = date.today() - timedelta(days=days)
        return (
            WorkoutSession.query
            .filter(
                WorkoutSession.user_id == user_id,
                WorkoutSession.date >= cutoff,
                WorkoutSession.status == SESSION_STATUS_COMPLETED,
            )
            .order_by(WorkoutSession.date.desc())
            .all()
        )

    pw_ids = [
        w.id for w in PlannedWorkout.query.filter_by(plan_id=plan_id).all()
    ]
    if not pw_ids:
        return []
    return (
        WorkoutSession.query
        .filter(
            WorkoutSession.user_id == user_id,
            WorkoutSession.planned_workout_id.in_(pw_ids),
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        )
        .order_by(WorkoutSession.date.desc())
        .all()
    )


def _phase_workout_count(phase_data, days_per_week):
    """Number of workouts in a phase. Read from plan_json: a phase spanning
    `num_weeks` weeks contains num_weeks * days_per_week workouts. This is a
    plain count of workouts — no calendar/date math is used for positioning."""
    week_start = phase_data.get("week_start", 1)
    week_end = phase_data.get("week_end", week_start)
    num_weeks = (week_end - week_start) + 1
    return max(num_weeks, 1) * days_per_week


def resolve_plan_position(profile_id, active_plan):
    """Resolve where the user is in the plan, purely from completed-session
    phase tags — never from weeks, dates, or session_offset.

    The current phase is the phase of the most recently completed session. The
    number of completed sessions tagged with that phase says how far through it
    the user is; once that count reaches the phase's workout total, the user
    moves to the next phase, whose first workout is the one after the last
    workout logged in the previous phase (the rotation carries on). Within a phase, the
    next workout is the one AFTER the last logged workout in plan order (so the
    workout switcher / out-of-order logging behaves correctly), unless another
    workout has been logged fewer times in the phase: a skipped workout comes
    up before the rotation repeats.

    Returns a dict (or None if there's no usable plan) with keys:
      phase_data, phase_index (0-based), workouts_done_in_phase,
      phase_total_workouts, next_workout (PlannedWorkout), workouts.
    """
    if not active_plan:
        return None

    workouts = PlannedWorkout.query.filter_by(
        plan_id=active_plan.id
    ).order_by(PlannedWorkout.order_index).all()
    if not workouts:
        return None

    days_per_week = active_plan.days_per_week or 3
    workout_ids = [w.id for w in workouts]
    pos_by_id = {w.id: i for i, w in enumerate(workouts)}

    try:
        plan_data = json.loads(active_plan.plan_json or "{}")
        phases_data = plan_data.get("phases", [])
    except Exception:
        phases_data = []

    base_filter = (
        WorkoutSession.user_id == profile_id,
        WorkoutSession.planned_workout_id.in_(workout_ids),
        WorkoutSession.status == SESSION_STATUS_COMPLETED,
    )

    def _last_session(*extra):
        return (
            WorkoutSession.query
            .filter(*base_filter, *extra)
            .order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc())
            .first()
        )

    def _next_after(session):
        """The workout after `session`'s workout in plan order, or workouts[0]."""
        if session is not None and session.planned_workout_id in pos_by_id:
            return workouts[(pos_by_id[session.planned_workout_id] + 1) % len(workouts)]
        return workouts[0]

    # No phases at all — simple sequential cycling after the last logged workout.
    if not phases_data:
        total = WorkoutSession.query.filter(*base_filter).count()
        return {
            "phase_data": None,
            "phase_index": 0,
            "workouts_done_in_phase": total,
            "phase_total_workouts": None,
            "next_workout": _next_after(_last_session()) if total else workouts[0],
            "workouts": workouts,
        }

    name_to_index = {p.get("phase_name"): i for i, p in enumerate(phases_data)}

    def _count_in_phase(phase_name):
        return WorkoutSession.query.filter(
            *base_filter, WorkoutSession.phase_name == phase_name
        ).count()

    # Current phase = the phase of the most recently completed, tagged session.
    last_tagged = _last_session(WorkoutSession.phase_name.isnot(None))
    if last_tagged and last_tagged.phase_name in name_to_index:
        idx = name_to_index[last_tagged.phase_name]
    else:
        idx = 0  # legacy / untagged history: start at the first phase

    done = _count_in_phase(phases_data[idx].get("phase_name"))

    # Advance past any phase whose workout total is already complete.
    guard = 0
    advanced = False
    while done >= _phase_workout_count(phases_data[idx], days_per_week) and guard <= len(phases_data):
        advanced = True
        if idx + 1 < len(phases_data):
            idx += 1
            done = _count_in_phase(phases_data[idx].get("phase_name"))
        else:
            idx = 0   # plan complete — wrap to the first phase
            done = 0
            break
        guard += 1

    # Within-phase: next workout follows the last one logged in THIS phase,
    # but a workout logged fewer times in the phase (one that was skipped)
    # comes first. A phase entered by completing the previous one continues
    # the rotation from that phase's last workout, so a phase that ended with
    # PUSH doesn't start the next one with PUSH again. With no tagged history
    # (a new plan, or legacy untagged sessions) the first workout comes first.
    if done == 0:
        next_workout = _next_after(_last_session()) if advanced else workouts[0]
    else:
        phase_name = phases_data[idx].get("phase_name")
        counts = dict(
            db.session.query(WorkoutSession.planned_workout_id, db.func.count())
            .filter(*base_filter, WorkoutSession.phase_name == phase_name)
            .group_by(WorkoutSession.planned_workout_id)
            .all()
        )
        start = pos_by_id[_next_after(_last_session(WorkoutSession.phase_name == phase_name)).id]
        rotation = workouts[start:] + workouts[:start]
        # min() keeps the first of equal counts, so ties follow the rotation.
        next_workout = min(rotation, key=lambda w: counts.get(w.id, 0))

    return {
        "phase_data": phases_data[idx],
        "phase_index": idx,
        "workouts_done_in_phase": done,
        "phase_total_workouts": _phase_workout_count(phases_data[idx], days_per_week),
        "next_workout": next_workout,
        "workouts": workouts,
    }


def get_current_phase(profile_id, active_plan):
    """Return the TrainingPhase ORM row for the user's current phase, resolved
    from completed-session phase tags (not the calendar). Matched by name so
    templates keep working; returns None if no match."""
    pos = resolve_plan_position(profile_id, active_plan)
    if not pos or not pos.get("phase_data"):
        return None
    phase_name = pos["phase_data"].get("phase_name")
    for phase in active_plan.phases:
        if phase.phase_name == phase_name:
            return phase
    return None


def update_plan_week(plan):
    """Maintain the calendar-derived current_week column for the descriptive
    "Week N" label shown on the plan/nutrition pages. NOTE: this is purely
    cosmetic — plan position and the next workout are determined from logged
    workouts, never from current_week."""
    if not plan or not plan.start_date:
        return
    days_elapsed = (date.today() - plan.start_date).days
    week = (days_elapsed // 7) + 1
    plan.current_week = min(week, plan.total_weeks or week)


def _plan_total_sessions(plan_json_data):
    """Total expected sessions for a plan (phases × weeks × days_per_week)."""
    phases = plan_json_data.get("phases", [])
    days_per_week = plan_json_data.get("days_per_week", 3)
    if phases:
        return sum(
            (p.get("week_end", p.get("week_start", 1)) - p.get("week_start", 1) + 1) * days_per_week
            for p in phases
        )
    return len(plan_json_data.get("workouts", []))


def _session_offset_for_workout(workout_index, phases, days_per_week):
    """Effective session count that makes get_next_workout return the workout at workout_index."""
    if not phases:
        return workout_index
    block_index = workout_index // days_per_week
    within_block = workout_index % days_per_week
    sessions_before = 0
    for i, phase in enumerate(phases):
        if i >= block_index:
            break
        num_weeks = phase.get("week_end", phase.get("week_start", 1)) - phase.get("week_start", 1) + 1
        sessions_before += num_weeks * days_per_week
    return sessions_before + within_block


def _compute_suggested_start(old_plan, old_session_count, new_plan_json):
    """Suggest a starting workout index in the new plan proportional to progress in the old plan."""
    old_pj = json.loads(old_plan.plan_json or "{}")
    old_total = _plan_total_sessions(old_pj)
    if old_total == 0:
        return 0
    fraction = min(old_session_count / old_total, 1.0)

    new_phases = new_plan_json.get("phases", [])
    new_workouts = new_plan_json.get("workouts", [])
    new_days = new_plan_json.get("days_per_week", 3)
    new_total = _plan_total_sessions(new_plan_json)
    if new_total == 0 or not new_workouts:
        return 0

    target_session = int(fraction * new_total)

    if new_phases:
        workout_offset = 0
        sessions_accounted = 0
        for phase in new_phases:
            num_weeks = phase.get("week_end", phase.get("week_start", 1)) - phase.get("week_start", 1) + 1
            phase_sessions = num_weeks * new_days
            if target_session < sessions_accounted + phase_sessions:
                within_block = (target_session - sessions_accounted) % new_days
                return min(workout_offset + within_block, len(new_workouts) - 1)
            sessions_accounted += phase_sessions
            workout_offset += new_days
        return 0
    else:
        return min(target_session % len(new_workouts), len(new_workouts) - 1)


def get_paused_session(profile_id):
    """Return the most recent paused WorkoutSession for this user, or None."""
    return (
        WorkoutSession.query
        .filter_by(user_id=profile_id, status=SESSION_STATUS_PAUSED)
        .order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc())
        .first()
    )


def get_plan_position(profile_id, active_plan):
    """Where the user is in their plan, as a display dict, or None.

    Workout-based and date-free. Keys: phase_name, is_recovery, phase_index
    (1-based), workout_in_phase (1-based position of the upcoming workout),
    phase_total_workouts (or None when the plan has no phases).
    """
    pos = resolve_plan_position(profile_id, active_plan)
    if not pos:
        return None

    phase_data = pos["phase_data"]
    done = pos["workouts_done_in_phase"]

    if phase_data is None:
        return {
            'phase_index': 1,
            'phase_name': 'Training',
            'is_recovery': False,
            'workout_in_phase': done + 1,
            'phase_total_workouts': None,
        }

    total = pos["phase_total_workouts"]
    return {
        'phase_index': pos["phase_index"] + 1,
        'phase_name': phase_data.get("phase_name", f"Phase {pos['phase_index'] + 1}"),
        'is_recovery': phase_data.get("phase_type") == 'recovery',
        'workout_in_phase': min(done + 1, total) if total else done + 1,
        'phase_total_workouts': total,
    }


def get_next_workout(profile_id, active_plan):
    """Return the next PlannedWorkout: the workout after the last one logged in
    the current phase (a workout skipped in the phase comes first). Once the
    current phase's workout total is complete, the next phase starts with the
    workout after the last one logged. Purely workout-count based — no weeks,
    dates, or session_offset."""
    pos = resolve_plan_position(profile_id, active_plan)
    if not pos:
        return None
    return pos["next_workout"]


def get_last_performance(user_id, exercise_name, skip_phases=(), with_numbers=False):
    """Get the last logged sets for a specific exercise. skip_phases leaves out
    workouts logged in those phases (e.g. recovery weeks); with_numbers leaves
    out workouts whose sets for it were all saved empty."""
    query = (
        WorkoutSession.query
        .join(LoggedSet)
        .filter(
            WorkoutSession.user_id == user_id,
            LoggedSet.exercise_name == exercise_name,
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        )
    )
    if with_numbers:
        query = query.filter(db.or_(LoggedSet.reps_completed.isnot(None), LoggedSet.weight_lbs.isnot(None)))
    if skip_phases:
        query = query.filter(db.or_(WorkoutSession.phase_name.is_(None),
                                    WorkoutSession.phase_name.notin_(list(skip_phases))))
    last_session = query.order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc()).first()
    if not last_session:
        return None
    sets = [s for s in last_session.logged_sets if s.exercise_name == exercise_name]
    if not sets:
        return None
    return {
        "date": last_session.date,
        "sets": {
            s.set_number: {
                "weight": s.weight_lbs,
                "reps": s.reps_completed,
                "weight_b": s.weight_b,
                "reps_b": s.reps_b,
                "rpe": s.rpe,
                "notes": s.notes or "",
            }
            for s in sets
        },
    }


# --- Suggested weight and reps (the workout page's prefill) -----------------
# Double progression from the last workout outside a recovery week: one more
# rep per set until every set reaches the top of the plan's rep range at an
# easy enough RPE, then add weight and go back to the bottom of the range.
# Defaults; each profile can change them on Edit Profile (UserProfile.prefill_*).
PROGRESSION_MAX_RPE = 7          # "3x8 at RPE 7 or less, then add weight"; no RPE logged counts as easy
WEIGHT_STEP = 5.0                # lbs added
LIGHT_WEIGHT_STEP = 2.5          # lbs added under LIGHT_WEIGHT_LBS
LIGHT_WEIGHT_LBS = 25
DEFAULT_RECOVERY_CUT = 0.4       # a deload phase that doesn't say how much lighter
_REP_RANGE_RE = re.compile(r"(\d+)(?:\s*(?:-|–|—|to)\s*(\d+))?")
_PERCENT_RE = re.compile(r"(\d{1,3})(?:\s*(?:%|percent)?\s*(?:-|–|—|to)\s*(\d{1,3}))?\s*(?:%|percent\b)", re.I)


def _rep_range(reps_prescribed):
    """(low, high) reps from a prescription like "8-12", "8", "10 each side";
    None for "AMRAP", "to failure" and the like."""
    m = _REP_RANGE_RE.search(str(reps_prescribed or ""))
    if not m:
        return None
    low = int(m.group(1))
    high = int(m.group(2)) if m.group(2) else low
    return (min(low, high), max(low, high)) if low > 0 else None


_PHASE_REPS_RE = re.compile(r"([A-Za-z][A-Za-z ]*?)\s*:\s*(\d+(?:\s*(?:-|–|—|to)\s*\d+)?)")


def phase_reps(reps_prescribed, phase_name, phases):
    """The reps for this phase from a prescription written per phase, like
    "Foundation: 12-15 / Build: 10-12 / Peak: 8-10". A recovery phase uses the
    training phase before it; an unknown phase, the first one listed. Other
    prescriptions come back unchanged."""
    text = str(reps_prescribed or "")
    parts = [(label.strip().lower(), reps) for label, reps in _PHASE_REPS_RE.findall(text)]
    if len(parts) < 2:
        return text
    names = [p.get("phase_name") or "" for p in phases or []]
    order = []
    if phase_name in names:
        i = names.index(phase_name)
        order = list(range(i, -1, -1)) + list(range(i + 1, len(names)))
        order = [j for j in order if (phases[j].get("phase_type") != "recovery")] or [i]
    candidates = [names[j] for j in order] if order else [phase_name or ""]
    for name in candidates:
        lowered = name.lower()
        for label, reps in parts:
            if label and (label in lowered or lowered.split(" ")[0] == label.split(" ")[0]):
                return reps
    return parts[0][1]


_RPE_NUM = r"(\d{1,2}(?:\.5)?)"
_RPE_PATTERNS = (
    # "RPE 8", "RPE: 7-8", "@ RPE 7.5", "RPE 7 to 8"
    (re.compile(r"\bRPE\s*[:@~=]?\s*" + _RPE_NUM + r"(?:\s*(?:-|–|—|to)\s*" + _RPE_NUM + r")?", re.I), False),
    # "2 RIR", "2-3 reps in reserve", "RIR 2"
    (re.compile(r"\b(\d)(?:\s*(?:-|–|—|to)\s*(\d))?\s*(?:RIR\b|reps?\s+in\s+(?:the\s+)?reserve)", re.I), True),
    (re.compile(r"\bRIR\s*[:=]?\s*(\d)(?:\s*(?:-|–|—|to)\s*(\d))?", re.I), True),
)
# Segments of an exercise note: sentences, "/", ";", "|" and commas (a decimal
# point such as "7.5" doesn't split).
_NOTE_SPLIT = re.compile(r"(?<!\d)\.(?!\d)|[;/|\n,]")


def rpe_from_text(text):
    """The target RPE written in text, as (low, high), or None: "RPE 6-7" ->
    (6, 7), "RPE 8" -> (8, 8), "2-3 reps in reserve" -> (7, 8)."""
    found = []
    for pattern, reserve in _RPE_PATTERNS:
        m = pattern.search(text or "")
        if m:
            a = float(m.group(1))
            b = float(m.group(2)) if m.group(2) else a
            if reserve:
                a, b = 10 - a, 10 - b
            low, high = min(a, b), max(a, b)
            if 1 <= low and high <= 10:
                found.append((m.start(), (low, high)))
    return min(found)[1] if found else None


def _phase_order(phase_name, phases, own=False):
    """The phases whose instructions apply to phase_name, best first: the phase
    itself, or for a recovery phase the training phase before it (its normal
    suggestions are the training phase's), unless own is set."""
    names = [p.get("phase_name") or "" for p in phases or []]
    if phase_name not in names:
        return []
    i = names.index(phase_name)
    if own:
        return [phases[i]]
    order = [phases[j] for j in range(i, -1, -1) if phases[j].get("phase_type") != "recovery"]
    return order[:1] or [phases[i]]


def _mentions_phase(segment, phase):
    name = (phase.get("phase_name") or "").strip()
    if not name:
        return False
    words = {name.lower(), name.lower().split(" ")[0]}
    return any(re.search(r"\b" + re.escape(w) + r"\b", segment, re.I) for w in words if len(w) > 2)


def target_rpe(notes, phase_name, phases, own_phase=False):
    """The target RPE for an exercise in this phase (Tim, 2026-12-18: "The
    target RPE will be dependent on phase"), as (low, high) or None. Best first:
    the exercise notes' RPE for this phase ("Build: RPE 7-8 / Peak: RPE 8-9"),
    the phase's description ("Build base strength at RPE 6-7"), then an RPE in
    the notes that names no phase. Notes about other phases are ignored.
    own_phase uses a recovery phase's own RPE (for the trainer) rather than
    the training phase before it (for the normal prefill)."""
    phase = next(iter(_phase_order(phase_name, phases, own_phase)), None)
    segments = [seg for seg in _NOTE_SPLIT.split(notes or "") if seg.strip()]
    tagged = [(seg, [p for p in phases or [] if _mentions_phase(seg, p)]) for seg in segments]
    if phase:
        for seg, mentioned in tagged:
            if phase in mentioned and rpe_from_text(seg):
                return rpe_from_text(seg)
        from_phase = rpe_from_text(phase.get("description"))
        if from_phase:
            return from_phase
    for seg, mentioned in tagged:
        if not mentioned and rpe_from_text(seg):
            return rpe_from_text(seg)
    return None


def weight_step(weight, step=WEIGHT_STEP, light_step=LIGHT_WEIGHT_STEP):
    """How much weight to add: light_step under LIGHT_WEIGHT_LBS, otherwise step."""
    return light_step if weight < LIGHT_WEIGHT_LBS else step


def _round_weight(weight, step=WEIGHT_STEP, light_step=LIGHT_WEIGHT_STEP):
    inc = weight_step(weight, step, light_step)
    return float(max(inc, round(weight / inc) * inc))


def recovery_cut(phase_description, default=DEFAULT_RECOVERY_CUT):
    """How much lighter a recovery phase goes, from its description; default
    when it doesn't say. Reads both ways of putting it: a cut ("reduce all
    working weights by 40%", "15-20% lighter") and a share to keep ("deload to
    80-85%", "about 80-85 percent of Week 3 loads"). A range uses its middle.
    Percentages of volume, sets or reps aren't about weight."""
    text = phase_description or ""
    for m in _PERCENT_RE.finditer(text):
        before, after = text[max(0, m.start() - 30):m.start()].lower(), text[m.end():m.end() + 20].lower()
        if re.search(r"\b(?:volume\s+(?:by|to|at)|(?:sets|reps)\s+by)\s+(?:about\s+)?$", before) \
                or re.match(r"\s*(?:less|lower|fewer|of)?\s*(?:the\s+)?(?:volume|sets|reps)\b", after):
            continue
        percent = (int(m.group(1)) + int(m.group(2) or m.group(1))) / 2
        lighter = re.match(r"\s*(?:lighter|less|lower|off|reduction|cut)\b", after)
        by = re.search(r"\b(?:by|minus|cut|reduce)\s+(?:about\s+|roughly\s+|~\s*)?$|-$", before)
        keep = re.search(r"\b(?:to|at)\s+(?:about\s+|around\s+|roughly\s+|~\s*)?$", before) or re.match(r"\s*of\b", after)
        cut = percent if lighter or by or not (keep or percent > 50) else 100 - percent
        if 5 <= cut <= 70:
            return round(cut / 100, 4)
    return default


def suggest_sets(last_sets, reps_prescribed, sets_prescribed, *, progress=True, recovery_cut=None,
                 max_rpe=PROGRESSION_MAX_RPE, step=WEIGHT_STEP, light_step=LIGHT_WEIGHT_STEP,
                 target=None):
    """Suggested {set_number: {weight, reps, weight_b, reps_b}} from last time's
    sets (get_last_performance()["sets"]). Sets past last time's count repeat
    its last suggestion. A None weight is bodyweight. progress=False (warm-up,
    cool-down) repeats last time; recovery_cut takes that share off the weight
    and keeps last time's reps.

    target (target_rpe(): the phase's or the exercise's RPE, as (low, high))
    is the effort ceiling: a set below its top gets another rep, one at or
    above it keeps its reps, and the weight goes up once every set reached the
    top of the rep range at or under it. Without a target, the profile's rules:
    weight at max_rpe or less, another rep below max_rpe + 1."""
    numbers = sorted(n for n, v in last_sets.items() if v.get("reps") or v.get("weight"))
    if not numbers:
        return {}
    num = lambda v: float(v) if v not in (None, "") else None
    rep_range = _rep_range(reps_prescribed) if progress and recovery_cut is None else None
    working = [last_sets[n] for n in numbers]
    weight_rpe = target[1] if target else max_rpe
    rep_rpe = target[1] if target else max_rpe + 1
    add_weight = False
    if rep_range:
        low, high = rep_range
        add_weight = all((num(v.get("reps")) or 0) >= high
                         and (num(v.get("rpe")) is None or num(v.get("rpe")) <= weight_rpe)
                         for v in working)

    def one(v):
        weight, reps, rpe = num(v.get("weight")), num(v.get("reps")), num(v.get("rpe"))
        weighted = weight is not None and weight > 0
        if recovery_cut is not None and weighted:
            weight = _round_weight(weight * (1 - recovery_cut), step, light_step)
        elif rep_range and reps is not None:
            low, high = rep_range
            easy = rpe is None or rpe < rep_rpe
            if add_weight and weighted:
                weight, reps = weight + weight_step(weight, step, light_step), low
            elif add_weight:
                reps = reps + 1            # bodyweight: keep adding reps
            elif easy and reps < high:
                reps = reps + 1
        weight_b = num(v.get("weight_b"))
        if recovery_cut is not None and weight_b:
            weight_b = _round_weight(weight_b * (1 - recovery_cut), step, light_step)
        clean = lambda x: (int(x) if x is not None and float(x).is_integer() else x)
        return {"weight": clean(weight) if weight else None, "reps": clean(reps),
                "weight_b": clean(weight_b) if weight_b else None, "reps_b": clean(num(v.get("reps_b")))}

    result = {n: one(last_sets[n]) for n in numbers}
    last = result[numbers[-1]]
    for n in range(1, max(sets_prescribed or 0, numbers[-1]) + 1):
        result.setdefault(n, dict(last))
    return dict(sorted(result.items()))


def _split_ramp(last_sets, ramps):
    """(ramp set count, working sets renumbered from 1) of a past workout. Up to
    `ramps` leading sets clearly lighter than the heaviest one were ramp sets."""
    done = [last_sets[n] for n in sorted(last_sets) if last_sets[n].get("reps") or last_sets[n].get("weight")]
    top = max((float(v.get("weight") or 0) for v in done), default=0)
    count = 0
    while top and count < min(ramps, len(done) - 1) and float(done[count].get("weight") or 0) < 0.9 * top:
        count += 1
    return count, {i: v for i, v in enumerate(done[count:], start=1)}


def suggest_for_targets(last, targets, exercise_type, rules):
    """Suggested {set number: {weight, reps, weight_b, reps_b}} for a set of
    exercise_targets(), ramp sets first. last is get_last_performance() from the
    last workout outside a recovery phase, or None. The plan decides the number
    of sets, the reps and the load; last time only says where to start, and
    progression (suggest_sets()) stays inside the plan's rep range."""
    count, reps = targets["sets"], targets["reps"]
    rep_range = _rep_range(reps)
    working = _split_ramp(last["sets"], len(targets["ramp_sets"]))[1] if last else {}
    main = (exercise_type or "main") == "main"
    steps = {"step": rules["step"], "light_step": rules["light_step"]}
    if not working:
        rows = {int(n): v for n, v in plan_suggestion(reps, count).items()}
    else:
        rows = suggest_sets(working, reps, count, progress=main and targets["load"] is None,
                            recovery_cut=1 - targets["load"] if main and targets["load"] is not None else None,
                            target=targets["rpe"], max_rpe=rules["max_rpe"], **steps)
        rows = {n: dict(v) for n, v in rows.items() if n <= count}
        for row in rows.values():
            if rep_range:
                low, high = rep_range
                # In training a set below the range works its way up to it; a
                # recovery week, warm-up or cool-down is done as written.
                as_written = not main or targets["load"] is not None
                if row["reps"] is None or row["reps"] < low and as_written:
                    row["reps"] = low
                row["reps"] = min(row["reps"], high)
            if targets["bodyweight"]:
                row["weight"] = None
    first = next(iter(rows.values()), None)
    ramp_rows = []
    for ramp in targets["ramp_sets"]:
        weight = first["weight"] if first else None
        if weight:
            weight = _round_weight(weight * ramp["load_pct"] / 100, **steps)
            weight = int(weight) if float(weight).is_integer() else weight
        ramp_rows.append({"weight": weight or None, "reps": ramp["reps"], "weight_b": None, "reps_b": None})
    return dict(enumerate(ramp_rows + list(rows.values()), start=1))


def page_targets(profile, exercises, plan, selected=None):
    """The workout page's targets for every phase of the plan, so switching the
    phase dropdown needs no request: {phase name: {exercise name: {sets (rows,
    ramp included), ramp, clock, summary, prefill}}}. A plan without phases has
    one entry, "". prefill is empty when the profile has it turned off."""
    phases = _plan_phases(plan)
    position = get_plan_position(profile.id, plan) if plan else None
    skip = [p["phase_name"] for p in phases if p.get("phase_type") == "recovery"]
    rules = prefill_rules(profile)
    last = {}
    if profile.prefill_suggestions is not False:
        last = {ex.exercise_name: get_last_performance(profile.id, ex.exercise_name, skip_phases=skip,
                                                       with_numbers=True) for ex in exercises}
    result = {}
    for phase in phases or [None]:
        targets = workout_targets(profile, exercises, plan, phase, position)
        result[phase["phase_name"] if phase else ""] = {ex.exercise_name: {
            "sets": targets[ex.exercise_name]["sets"] + len(targets[ex.exercise_name]["ramp_sets"]),
            "ramp": len(targets[ex.exercise_name]["ramp_sets"]),
            "clock": targets[ex.exercise_name]["clock"],
            "summary": targets_summary(targets[ex.exercise_name]),
            "prefill": {str(n): v for n, v in suggest_for_targets(
                last[ex.exercise_name], targets[ex.exercise_name], ex.exercise_type, rules).items()}
            if last else {},
        } for ex in exercises}
    return result


def plan_suggestion(reps_prescribed, sets_prescribed):
    """Suggestion for an exercise with no history: the bottom of the plan's rep
    range for each set and no weight, keyed by set number as a string; {} when
    the prescription has no number ("AMRAP")."""
    rep_range = _rep_range(reps_prescribed)
    if not rep_range or not sets_prescribed:
        return {}
    return {str(n): {"weight": None, "reps": rep_range[0], "weight_b": None, "reps_b": None}
            for n in range(1, sets_prescribed + 1)}


# Edit Profile's prefill rule fields: (form/column name, label, low, high, default).
PREFILL_RULE_FIELDS = (
    ("prefill_max_rpe", "Add-weight RPE", 5, 10, PROGRESSION_MAX_RPE),
    ("prefill_weight_step", "Weight step", 0.5, 50, WEIGHT_STEP),
    ("prefill_light_step", "Light weight step", 0.5, 50, LIGHT_WEIGHT_STEP),
    ("prefill_deload_pct", "Deload cut", 5, 70, int(DEFAULT_RECOVERY_CUT * 100)),
)


def prefill_rules(profile):
    """The profile's progression rules for suggest_sets(), defaults filling gaps."""
    value = lambda name, default: getattr(profile, name, None) if getattr(profile, name, None) is not None else default
    return {"max_rpe": value("prefill_max_rpe", PROGRESSION_MAX_RPE),
            "step": value("prefill_weight_step", WEIGHT_STEP),
            "light_step": value("prefill_light_step", LIGHT_WEIGHT_STEP),
            "deload_pct": value("prefill_deload_pct", int(DEFAULT_RECOVERY_CUT * 100))}


def _parse_prefill_rules(form):
    """Edit Profile's prefill rule fields as {column: value}; a blank field keeps
    the default. Raises ValueError naming the field for a bad value."""
    rules = {}
    for name, label, low, high, default in PREFILL_RULE_FIELDS:
        raw = (form.get(name) or "").strip()
        try:
            number = float(raw) if raw else float(default)
        except ValueError:
            raise ValueError(f"{label} must be a number.")
        if not low <= number <= high:
            raise ValueError(f"{label} must be between {low:g} and {high:g}.")
        if name == "prefill_max_rpe" and number * 2 != int(number * 2):
            raise ValueError(f"{label} must be a whole or half number, like 7 or 7.5.")
        rules[name] = int(number) if name == "prefill_deload_pct" else number
    return rules


def get_prefill_suggestions(profile, exercises, plan, phase_name=None):
    """The workout page's prefill: {exercise name: {"normal": sets, "recovery": sets}}
    with sets keyed by set number as a string. Built from the last workout
    outside a recovery phase, so a deload doesn't hold progress back; the page
    picks "recovery" when its phase dropdown is on a recovery phase. An exercise
    never done gets plan_suggestion(). Empty when the profile has prefill turned off."""
    if profile.prefill_suggestions is False:
        return {}
    rules = prefill_rules(profile)
    default_cut = rules.pop("deload_pct") / 100
    recovery_names, cut, phases = [], default_cut, []
    if plan:
        try:
            phases = json.loads(plan.plan_json or "{}").get("phases", [])
        except (TypeError, ValueError):
            phases = []
        if phase_name is None:
            position = get_plan_position(profile.id, plan)
            phase_name = position.get("phase_name") if position else None
        recovery = [p for p in phases if p.get("phase_type") == "recovery" and p.get("phase_name")]
        recovery_names = [p["phase_name"] for p in recovery]
        if recovery:
            # The selected recovery phase's own cut; from a training phase, the next one's.
            names = [p.get("phase_name") for p in phases]
            here = names.index(phase_name) if phase_name in names else 0
            chosen = next((p for p in phases[here:] if p in recovery), recovery[0])
            cut = recovery_cut(chosen.get("description"), default=default_cut)
    result = {}
    for ex in exercises:
        name = ex.exercise_name if hasattr(ex, "exercise_name") else ex["name"]
        perf = get_last_performance(profile.id, name, skip_phases=recovery_names, with_numbers=True)
        progress = getattr(ex, "exercise_type", "main") == "main"
        reps = phase_reps(getattr(ex, "reps_prescribed", None), phase_name, phases)
        sets = getattr(ex, "sets_prescribed", None) or (ex.get("sets") if isinstance(ex, dict) else 0)
        if not perf:
            # Never done: the plan's reps (bottom of a range), no weight (Tim, 2026-12-13).
            first = plan_suggestion(reps, sets)
            if first:
                result[name] = {"normal": first, "recovery": first}
            continue
        target = target_rpe(getattr(ex, "notes", None), phase_name, phases)
        normal = suggest_sets(perf["sets"], reps, sets, progress=progress, target=target, **rules)
        deload = suggest_sets(perf["sets"], reps, sets, recovery_cut=cut, **rules) if progress else normal
        if normal:
            result[name] = {"normal": {str(k): v for k, v in normal.items()},
                            "recovery": {str(k): v for k, v in deload.items()}}
    return result


def get_recent_performance(user_id, exercise_name, limit=3):
    """Get the last N sessions for a specific exercise, for history tooltips."""
    names = _family_names(user_id, exercise_name)
    sessions = (
        WorkoutSession.query
        .filter(
            WorkoutSession.user_id == user_id,
            WorkoutSession.logged_sets.any(LoggedSet.exercise_name.in_(names)),
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        )
        .order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc())
        .limit(limit)
        .all()
    )
    result = []
    for session in sessions:
        sets = [s for s in session.logged_sets if s.exercise_name == exercise_name]
        if sets:
            result.append({
                "date": session.date,
                "sets": {
                    s.set_number: {
                        "weight": s.weight_lbs,
                        "reps": s.reps_completed,
                        "weight_b": s.weight_b,
                        "reps_b": s.reps_b,
                        "rpe": s.rpe,
                        "notes": s.notes or "",
                    }
                    for s in sets
                },
            })
    return result


def _logged_names(user_id):
    return [n for (n,) in (db.session.query(LoggedSet.exercise_name)
                           .join(WorkoutSession, LoggedSet.session_id == WorkoutSession.id)
                           .filter(WorkoutSession.user_id == user_id).distinct().all()) if n]


def _family_names(user_id, exercise_name):
    """Every name this user logged in exercise_name's family (always including it)."""
    family = exercise_family(exercise_name)
    return sorted({exercise_name} | {n for n in _logged_names(user_id) if exercise_family(n) == family})


def get_exercise_history(user_id, exercise_name):
    """All completed sessions containing this exercise (or a renamed variant,
    see exercise_family()), oldest first, with
    per-session total volume (sum of weight x reps) and average RPE.
    Powers the exercise history popup chart on the workout logging page.
    """
    names = _family_names(user_id, exercise_name)
    sessions = (
        WorkoutSession.query
        .filter(
            WorkoutSession.user_id == user_id,
            WorkoutSession.logged_sets.any(LoggedSet.exercise_name.in_(names)),
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        )
        .order_by(WorkoutSession.date.asc(), WorkoutSession.id.asc())
        .all()
    )

    result = []
    for session in sessions:
        sets = [s for s in session.logged_sets if s.exercise_name in names]
        volume = sum(
            (1 if s.weight_lbs is None else s.weight_lbs) * (s.reps_completed or 0)
            + (1 if s.weight_b is None else s.weight_b) * (s.reps_b or 0)
            for s in sets
        )
        rpes = [s.rpe for s in sets if s.rpe is not None]
        avg_rpe = round(sum(rpes) / len(rpes), 1) if rpes else None
        result.append({
            "date": session.date.isoformat(),
            "session_id": session.id,
            "volume": volume,
            "avg_rpe": avg_rpe,
        })
    return result


def update_streak(profile):
    """Update the user's workout streak after logging a session."""
    today = date.today()
    if profile.last_workout_date == today:
        return  # Already logged today

    if profile.last_workout_date:
        days_gap = (today - profile.last_workout_date).days
        # Allow up to 3 days between workouts before breaking the streak
        if days_gap <= 3:
            profile.current_streak += 1
        else:
            profile.current_streak = 1
    else:
        profile.current_streak = 1

    if profile.current_streak > profile.longest_streak:
        profile.longest_streak = profile.current_streak

    profile.last_workout_date = today


PHASE_COLORS = [
    "#4CAF50", "#2196F3", "#FF9800", "#9C27B0",
    "#F44336", "#00BCD4", "#FF5722", "#607D8B",
]
NO_PHASE_COLOR = "#555555"


def build_phase_color_map(active_plan):
    """Return {phase_name: color} for the active plan's phases (legend use only)."""
    if not active_plan:
        return {}
    try:
        plan_data = json.loads(active_plan.plan_json or "{}")
        phases = [p.get("phase_name", "") for p in plan_data.get("phases", []) if p.get("phase_name")]
    except Exception:
        phases = []
    return {name: PHASE_COLORS[i % len(PHASE_COLORS)] for i, name in enumerate(phases)}


def _session_phase_colors(sessions):
    """{session id: color} for completed sessions, each colored by its phase's
    position (index) in the plan it belongs to, so colors survive plan
    activation without polluting the legend. Used by both calendars."""
    # Build per-plan phase-name → color map (keyed by plan_id) for all plans
    # referenced by these sessions, resolved in one batch.
    pw_ids = {s.planned_workout_id for s in sessions if s.planned_workout_id}
    plan_id_by_pw: dict = {}
    if pw_ids:
        for pw in PlannedWorkout.query.filter(PlannedWorkout.id.in_(pw_ids)).all():
            plan_id_by_pw[pw.id] = pw.plan_id

    phase_colors_by_plan: dict = {}
    plan_ids = set(plan_id_by_pw.values())
    if plan_ids:
        for plan in WorkoutPlan.query.filter(WorkoutPlan.id.in_(plan_ids)).all():
            try:
                phases = json.loads(plan.plan_json or "{}").get("phases", [])
                phase_colors_by_plan[plan.id] = {
                    p["phase_name"]: PHASE_COLORS[i % len(PHASE_COLORS)]
                    for i, p in enumerate(phases)
                    if p.get("phase_name")
                }
            except Exception:
                phase_colors_by_plan[plan.id] = {}

    colors = {}
    for s in sessions:
        plan_id = plan_id_by_pw.get(s.planned_workout_id)
        plan_phases = phase_colors_by_plan.get(plan_id, {}) if plan_id else {}
        colors[s.id] = plan_phases.get(s.phase_name, NO_PHASE_COLOR) if s.phase_name else NO_PHASE_COLOR
    return colors


def build_month_calendar(profile_id, year, month):
    """Build a Sun-Sat calendar grid for the given month.

    Each day is None (padding) or a dict with keys:
        day, date, is_today, sessions=[{id, phase_name, color}]

    Sessions are colored by their phase's position (index) in the plan they
    belong to, so colors survive plan activation without polluting the legend.
    """
    today = date.today()
    first_day = date(year, month, 1)
    last_day = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year + 1, 1, 1) - timedelta(days=1)

    sessions = WorkoutSession.query.filter(
        WorkoutSession.user_id == profile_id,
        WorkoutSession.date >= first_day,
        WorkoutSession.date <= last_day,
        WorkoutSession.status == SESSION_STATUS_COMPLETED,
    ).order_by(WorkoutSession.date, WorkoutSession.id).all()

    colors = _session_phase_colors(sessions)
    sessions_by_date = {}
    for s in sessions:
        sessions_by_date.setdefault(s.date, []).append({
            "id": s.id,
            "phase_name": s.phase_name,
            "workout_name": s.planned_workout.workout_name if s.planned_workout else None,
            "color": colors[s.id],
        })

    # Build Sun-Sat grid (firstweekday=6 means Sunday)
    cal = cal_module.Calendar(firstweekday=6)
    weeks = []
    for week in cal.monthdayscalendar(year, month):
        week_data = []
        for day_num in week:
            if day_num == 0:
                week_data.append(None)
            else:
                d = date(year, month, day_num)
                week_data.append({
                    "day": day_num,
                    "date": d,
                    "is_today": d == today,
                    "sessions": sessions_by_date.get(d, []),
                })
        weeks.append(week_data)
    return weeks


def _prev_next_month(year, month):
    """Return (prev_year, prev_month, next_year, next_month) for calendar nav."""
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    return prev_year, prev_month, next_year, next_month


# ---------------------------------------------------------------------------
# Dashboard stats
# ---------------------------------------------------------------------------

REST_STATS_SESSIONS = 12      # average and chart over the last 12 workouts with clock taps
REST_STATS_MIN_SESSIONS = 1   # show from the first workout with taps (Tim, 2026-12-02)
REST_SECONDS_PER_REP = 3      # allowance for the set itself inside a tap-to-tap gap
REST_MAX_SECONDS = 360        # longer than 6 min is an interruption, not rest
REST_MAX_PLANNED_FACTOR = 3   # so is more than 3x the planned rest


def _plan_phase_types(plan):
    """{phase_name: phase_type} from a plan's plan_json."""
    try:
        phases = json.loads(plan.plan_json or "{}").get("phases") or []
    except (ValueError, AttributeError):
        return {}
    return {p["phase_name"]: p.get("phase_type") for p in phases
            if isinstance(p, dict) and p.get("phase_name")}


def _checkin_week_streak(profile):
    plan = get_active_plan(profile.id)
    return get_week_streak(profile.id, (plan.days_per_week if plan else None) or 3)["current"]


PR_WINDOW_DAYS = 30


def get_recent_prs(user_id, days=PR_WINDOW_DAYS):
    """Personal records in the last `days` days, for the dashboard tile.

    Walks every completed workout oldest first, keeping each exercise
    family's best (exercise_family(), so renamed variants share history): the
    heaviest weight and the most reps at it, or the most reps for bodyweight.
    A workout counts one record per exercise whose best set beats everything
    before it; a first time is not a record. Warm-up and cool-down exercises
    are left out.

    Returns {"count", "latest": {"name", "weight", "reps", "date"} or None}.
    """
    since = date.today() - timedelta(days=days)
    sessions = (WorkoutSession.query
                .filter(WorkoutSession.user_id == user_id,
                        WorkoutSession.status == SESSION_STATUS_COMPLETED)
                .order_by(WorkoutSession.date, WorkoutSession.id).all())
    best = {}    # (family, weighted) -> (weight, reps)
    count, latest = 0, None
    for ws in sessions:
        types = _exercise_type_map(ws) if ws.planned_workout_id else {}
        top = {}
        for ls in ws.logged_sets:
            if not ls.reps_completed or ls.reps_completed <= 0:
                continue
            if types.get(ls.exercise_name) in ("warmup", "cooldown"):
                continue
            weight = ls.weight_lbs or 0
            key = (exercise_family(ls.exercise_name), bool(weight))
            if key not in top or (weight, ls.reps_completed) > top[key][:2]:
                top[key] = (weight, ls.reps_completed, ls.exercise_name)
        for key, (weight, reps, name) in top.items():
            prior = best.get(key)
            if prior is None or (weight, reps) > prior:
                best[key] = (weight, reps)
                if prior is not None and ws.date >= since:
                    count += 1
                    short = re.sub(r"\s*\([^)]*\)", "", name).strip() or name
                    latest = {"name": short, "weight": weight or None, "reps": reps, "date": ws.date}
    return {"count": count, "latest": latest}


def get_rest_stats(user_id):
    """Average rest between sets from the set-row clock taps, or None until
    REST_STATS_MIN_SESSIONS completed workouts have taps.

    A tap marks the end of a set, so the gap from set N's tap to set N+1's tap
    (same exercise, consecutive set numbers, both with reps) is the rest plus
    set N+1 itself; REST_SECONDS_PER_REP per rep logged (both exercises of a
    superset) is taken off. Gaps that go backwards, or rests over
    REST_MAX_SECONDS or REST_MAX_PLANNED_FACTOR x the planned rest, are dropped.
    The planned rest is what the clock suggested in the session's phase
    (workout_targets()).

    Returns {avg_rest, avg_planned, avg_gap, gaps, sessions} in whole seconds.
    """
    tapped = (db.session.query(WorkoutSession.id)
              .join(LoggedSet, LoggedSet.session_id == WorkoutSession.id)
              .filter(WorkoutSession.user_id == user_id,
                      WorkoutSession.status == SESSION_STATUS_COMPLETED,
                      LoggedSet.rest_started_s.isnot(None))
              .group_by(WorkoutSession.id)
              .order_by(db.func.max(WorkoutSession.date).desc(), WorkoutSession.id.desc())
              .limit(REST_STATS_SESSIONS).all())
    session_ids = [row[0] for row in tapped]
    if len(session_ids) < REST_STATS_MIN_SESSIONS:
        return None

    sessions = (WorkoutSession.query.filter(WorkoutSession.id.in_(session_ids))
                .order_by(WorkoutSession.date, WorkoutSession.id).all())
    profile = db.session.get(UserProfile, user_id)
    phase_types_by_plan = {}
    rests, planned, gaps = [], [], []
    trend = []
    for ws in sessions:
        first = len(rests)
        planned_rest = {}
        in_pairs = set()
        phase_type = None
        try:
            supersets = set(json.loads(ws.superset_exercises or "[]"))
        except ValueError:
            supersets = set()
        if ws.planned_workout:
            # A gap between two sets of a plan-superset exercise holds its
            # partner's set too, so those exercises are left out.
            plan = ws.planned_workout.plan
            ws_phase = next((p for p in _plan_phases(plan) if p["phase_name"] == ws.phase_name), None)
            clocks = {name: t["clock"] for name, t in workout_targets(
                profile, PlannedExercise.query.filter_by(
                    planned_workout_id=ws.planned_workout_id).order_by(
                        PlannedExercise.order_index, PlannedExercise.id).all(), plan, ws_phase).items()}
            planned_rest = {name: c["round" if name in supersets else "rest"]
                            for name, c in clocks.items()}
            in_pairs = {name for name, c in clocks.items() if c["group"]}
            if plan is not None:
                if plan.id not in phase_types_by_plan:
                    phase_types_by_plan[plan.id] = _plan_phase_types(plan)
                phase_type = phase_types_by_plan[plan.id].get(ws.phase_name)

        by_exercise = {}
        for ls in ws.logged_sets:
            if ls.rest_started_s is not None and ls.reps_completed:
                by_exercise.setdefault(ls.exercise_name, {})[ls.set_number] = ls
        for name, sets in by_exercise.items():
            if name in in_pairs:
                continue
            suggested = planned_rest.get(name) or phase_rest_seconds(None, phase_type)
            for number, ls in sets.items():
                nxt = sets.get(number + 1)
                if nxt is None:
                    continue
                gap = nxt.rest_started_s - ls.rest_started_s
                if gap <= 0:
                    continue
                work = REST_SECONDS_PER_REP * ((nxt.reps_completed or 0) + (nxt.reps_b or 0))
                rest = max(0, gap - work)
                if rest > REST_MAX_SECONDS or rest > REST_MAX_PLANNED_FACTOR * suggested:
                    continue
                gaps.append(gap)
                rests.append(rest)
                planned.append(suggested)
        if len(rests) > first:
            n = len(rests) - first
            trend.append({"date": ws.date,
                          "rest": int(round(sum(rests[first:]) / n)),
                          "planned": int(round(sum(planned[first:]) / n))})

    if not rests:
        return None
    # Both lines on one scale, so the gap between them reads as long or short.
    values = [t["rest"] for t in trend] + [t["planned"] for t in trend]
    lo, hi = min(values), max(values)
    pad_y = max(5, (hi - lo) * 0.1)

    def _points(key):
        return _sparkline_points([t[key] for t in trend], lo=lo - pad_y, hi=hi + pad_y)
    return {
        "trend": trend,
        "points": _points("rest"),
        "plan_points": _points("planned"),
        "avg_rest": int(round(sum(rests) / len(rests))),
        "avg_planned": int(round(sum(planned) / len(planned))),
        "avg_gap": int(round(sum(gaps) / len(gaps))),
        "gaps": len(rests),
        "sessions": len(session_ids),
    }


WEEK_GRID_WEEKS = 12       # dashboard consistency grid
WORKOUT_LENGTH_SESSIONS = 10
WORKOUT_MIN_SECONDS = 300  # shorter "workouts" are accidental logs or tests
KEY_LIFTS = 4
KEY_LIFT_WEEKS = 52
KEY_LIFT_MIN_SESSIONS = 3
KEY_LIFT_BEST_OF_WEEKS = 4


# RPE dropdown values: whole steps plus the RIR-based half steps near failure
# (7.5 = maybe 3 reps left, 8.5 = maybe 2, 9.5 = no more reps but a little
# more weight possible) (Tim, 2026-12-11).
# Each value's meaning (reps in reserve), shown in the dropdown; only the
# number is stored.
RPE_DESCRIPTIONS = [
    (1, "very light, warm-up"),
    (2, "very light, warm-up"),
    (3, "very light, warm-up"),
    (4, "very light, warm-up"),
    (5, "light to moderate, 4-6 left"),
    (6, "moderate, 4-6 left"),
    (7, "3 reps left"),
    (7.5, "maybe 3 left"),
    (8, "2 reps left"),
    (8.5, "maybe 2 left"),
    (9, "1 rep left"),
    (9.5, "no more reps, a bit more weight"),
    (10, "max effort, 0 left"),
]
RPE_CHOICES = [value for value, _ in RPE_DESCRIPTIONS]


def parse_rpe(value):
    """A posted RPE as a number on the RPE_CHOICES scale, or None."""
    try:
        rpe = float(value)
    except (TypeError, ValueError):
        return None
    return rpe if rpe in RPE_CHOICES else None


@app.template_filter("rpe")
def rpe_filter(value):
    """An RPE without a trailing .0: 8.0 -> '8', 8.5 -> '8.5'."""
    if value is None or value == "":
        return ""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


@app.context_processor
def _rpe_choices():
    return {"rpe_choices": RPE_CHOICES, "rpe_descriptions": RPE_DESCRIPTIONS}


@app.template_filter("mmss")
def mmss_filter(seconds):
    """Whole seconds as m:ss, e.g. 113 -> 1:53."""
    seconds = int(seconds or 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _week_monday(d):
    return d - timedelta(days=d.weekday())


def get_week_streak(user_id, target):
    """Week streak for the dashboard: weeks (Mon-Sun) in a row with at least
    `target` training days (the plan's days per week; several workouts on one
    day count once). The week in progress adds to the streak once it's hit and
    never breaks it. Returns {current, best, target, this_week}."""
    target = max(1, int(target or 3))
    rows = (db.session.query(WorkoutSession.date)
            .filter(WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SESSION_STATUS_COMPLETED)
            .distinct().all())
    days_by_week = {}
    for (d,) in rows:
        if d:
            monday = _week_monday(d)
            days_by_week[monday] = days_by_week.get(monday, 0) + 1
    this_monday = _week_monday(date.today())
    result = {"current": 0, "best": 0, "target": target,
              "this_week": days_by_week.get(this_monday, 0)}
    if not days_by_week:
        return result

    def hit(monday):
        return days_by_week.get(monday, 0) >= target

    current = 0
    monday = this_monday - timedelta(weeks=1)
    while hit(monday):
        current += 1
        monday -= timedelta(weeks=1)
    if hit(this_monday):
        current += 1

    best = run = 0
    monday = min(days_by_week)
    while monday <= this_monday:
        run = run + 1 if hit(monday) else 0
        best = max(best, run)
        monday += timedelta(weeks=1)
    result.update(current=current, best=max(best, current))
    return result


def get_workout_length_stats(user_id):
    """Average length (workout timer, so pauses don't count) of the last
    WORKOUT_LENGTH_SESSIONS completed workouts, skipping ones under
    WORKOUT_MIN_SECONDS, and the change against the ten before (None with
    fewer than 3 of those). Returns {avg_minutes, delta_minutes, count} or None."""
    rows = (db.session.query(WorkoutSession.elapsed_seconds)
            .filter(WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SESSION_STATUS_COMPLETED,
                    WorkoutSession.elapsed_seconds >= WORKOUT_MIN_SECONDS)
            .order_by(WorkoutSession.date.desc(), WorkoutSession.id.desc())
            .limit(WORKOUT_LENGTH_SESSIONS * 2).all())
    seconds = [r[0] for r in rows]
    recent, before = seconds[:WORKOUT_LENGTH_SESSIONS], seconds[WORKOUT_LENGTH_SESSIONS:]
    if not recent:
        return None
    avg = sum(recent) / len(recent) / 60
    delta = None
    if len(before) >= 3:
        delta = int(round(avg - sum(before) / len(before) / 60))
    return {"avg_minutes": int(round(avg)), "delta_minutes": delta, "count": len(recent)}


def estimated_strength(weight, reps, rpe):
    """Estimated one-rep max for a set: the Epley formula with reps in reserve
    (10 - RPE) added to the reps, so an easier set at the same load scores
    higher. A trend number for the dashboard, not a max to test. None for a
    set without weight or reps."""
    if not weight or weight <= 0 or not reps or reps <= 0:
        return None
    in_reserve = max(0, 10 - rpe) if rpe else 0
    return weight * (1 + (reps + in_reserve) / 30.0)


def _sparkline_points(values, width=100, height=32, pad=3, xs=None, x_span=None,
                      lo=None, hi=None):
    """SVG polyline points for a small trend line (viewBox 0 0 width height).
    xs places the values along a time axis of x_span steps (e.g. week
    offsets); without it they are spaced evenly. lo/hi fix the vertical
    range (to draw several lines on one scale); by default it fits the values."""
    if not values:
        return ""
    lo = min(values) if lo is None else lo
    hi = max(values) if hi is None else hi
    span = (hi - lo) or 1
    n = len(values)
    if xs is None:
        xs, x_span = list(range(n)), n - 1
    points = []
    for i, v in enumerate(values):
        x = pad + (xs[i] * (width - 2 * pad) / x_span if x_span else (width - 2 * pad) / 2)
        y = height - pad - (v - lo) / span * (height - 2 * pad)
        points.append(f"{x:.1f},{y:.1f}")
    return " ".join(points)


def _fmt_lbs(weight):
    return f"{weight:g}"


def _plan_signatures(plan, strict=False):
    """A plan's main exercises: (signature lifts in workout order, other
    exercises with 3+ sets). A workout's signature lift is its first main
    exercise with 3+ sets, else (unless strict) its first main exercise."""
    signatures, others = [], []
    for pw in PlannedWorkout.query.filter_by(plan_id=plan.id).order_by(PlannedWorkout.order_index):
        mains = (PlannedExercise.query
                 .filter_by(planned_workout_id=pw.id, exercise_type="main")
                 .order_by(PlannedExercise.order_index, PlannedExercise.id).all())
        if not mains:
            continue
        signature = next((pe for pe in mains if (pe.sets_prescribed or 0) >= 3), None if strict else mains[0])
        if signature is not None:
            signatures.append(signature.exercise_name)
        others += [pe.exercise_name for pe in mains
                   if pe is not signature and (pe.sets_prescribed or 0) >= 3]
    return signatures, others


def _key_lift_candidates(user_id, plan, family_sessions):
    """Key lift candidates in order, as (display name or None, family):
    1. this plan's signature lifts with KEY_LIFT_MIN_SESSIONS+ workouts in
       their family over the window, in workout order;
    2. earlier plans' signature lifts, then any plan's other 3+ set lifts,
       each group by workouts in the window, most first (min as above);
    3. only when nothing qualifies, this plan's signature and other 3+ set
       lifts done at least once, so a new user still sees something."""
    def count(name):
        return family_sessions.get(exercise_family(name), 0)

    current_sig, current_other = _plan_signatures(plan) if plan else ([], [])
    past_sig, past_other = [], []
    for p in (WorkoutPlan.query.filter(WorkoutPlan.user_id == user_id)
              .order_by(WorkoutPlan.created_at.desc(), WorkoutPlan.id.desc())):
        if plan is not None and p.id == plan.id:
            continue
        sig, other = _plan_signatures(p, strict=True)  # a deload day's 2-set opener isn't a signature
        past_sig += sig
        past_other += other

    def ranked(names):
        return sorted(names, key=lambda n: -count(n))  # stable: plan order breaks ties

    out = [(n, exercise_family(n)) for n in current_sig if count(n) >= KEY_LIFT_MIN_SESSIONS]
    out += [(None, exercise_family(n)) for n in ranked(past_sig) if count(n) >= KEY_LIFT_MIN_SESSIONS]
    out += [(None, exercise_family(n)) for n in ranked(past_other + current_other)
            if count(n) >= KEY_LIFT_MIN_SESSIONS]
    if plan is not None and not out:
        out = [(n, exercise_family(n)) for n in current_sig + current_other if count(n) >= 1]
    return out


def get_key_lifts(user_id, plan):
    """Trends for the dashboard's key lifts: up to KEY_LIFTS lifts in
    _key_lift_candidates() order, one per exercise family, so renamed variants
    across plans share one history.

    Values are weekly (Monday weeks) over the last KEY_LIFT_WEEKS weeks,
    oldest first: the best estimated_strength() set of that week and the
    KEY_LIFT_BEST_OF_WEEKS - 1 before it, or for a bodyweight exercise (no
    weight logged in the window) best reps. With
    one week there is no trend yet (change None). `switch_at` is the index of
    the week where the best set's exercise name changed (a new variation)."""
    since = _week_monday(date.today()) - timedelta(weeks=KEY_LIFT_WEEKS - 1)
    rows = (db.session.query(LoggedSet, WorkoutSession.date)
            .join(WorkoutSession, LoggedSet.session_id == WorkoutSession.id)
            .filter(WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SESSION_STATUS_COMPLETED,
                    WorkoutSession.date >= since, LoggedSet.reps_completed > 0)
            .order_by(WorkoutSession.date, WorkoutSession.id, LoggedSet.id).all())
    by_family, sessions = {}, {}
    for ls, day in rows:
        fam = exercise_family(ls.exercise_name)
        by_family.setdefault(fam, []).append((ls, day))
        sessions.setdefault(fam, set()).add(ls.session_id)
    family_sessions = {f: len(ids) for f, ids in sessions.items()}

    lifts, used = [], set()
    for display, family in _key_lift_candidates(user_id, plan, family_sessions):
        if len(lifts) == KEY_LIFTS:
            break
        if family in used or family not in by_family:
            continue
        used.add(family)
        sets = by_family[family]
        weighted = any(ls.weight_lbs and ls.weight_lbs > 0 for ls, _ in sets)
        weeks = {}
        for ls, day in sets:
            if weighted:
                value = estimated_strength(ls.weight_lbs, ls.reps_completed, ls.rpe)
                if value is None:
                    continue
            else:
                value = ls.reps_completed
            monday = _week_monday(day)
            if monday not in weeks or value > weeks[monday][0]:
                weeks[monday] = (value, ls)
        if not weeks:
            continue
        mondays = sorted(weeks)
        # Each week shows the best of the last KEY_LIFT_BEST_OF_WEEKS weeks, so
        # a deload week or a lighter variation doesn't read as lost strength.
        values = [int(round(max(weeks[w][0] for w in mondays
                                if m - timedelta(weeks=KEY_LIFT_BEST_OF_WEEKS - 1) <= w <= m)))
                  for m in mondays]
        best_sets = [weeks[m][1] for m in mondays]
        first, last, top = values[0], values[-1], best_sets[-1]
        change = None
        if len(values) > 1:
            unit = "lb" if weighted else "reps"
            change = f"{last - first:+d} {unit} since {mondays[0].strftime('%b')}"
        if weighted:
            top_set = f"{_fmt_lbs(top.weight_lbs)} lb × {top.reps_completed}"
            if top.rpe:
                top_set += f" @ RPE {rpe_filter(top.rpe)}"
        else:
            top_set = f"best set {top.reps_completed} reps"
        switch_at = None
        for i in range(1, len(best_sets)):
            if best_sets[i].exercise_name != best_sets[i - 1].exercise_name:
                switch_at = i
        offsets = [(m - mondays[0]).days // 7 for m in mondays]
        x_span = (_week_monday(date.today()) - mondays[0]).days // 7
        name = display or top.exercise_name
        lifts.append({
            "name": name, "base_name": re.sub(r"\s*\([^)]*\)", "", name).strip() or name,
            "variant": "; ".join(re.findall(r"\(([^)]*)\)", name)), "kind": "weight" if weighted else "reps",
            "unit": "lb" if weighted else "reps", "values": values, "latest": last,
            "change": change, "improving": last >= first, "top_set": top_set,
            "workouts": family_sessions.get(family, 0),
            "start_label": mondays[0].strftime("%b"),
            "weeks": mondays,
            "points": _sparkline_points(values, xs=offsets, x_span=x_span) if len(values) > 1 else "",
            "switch_x": (round(3 + ((offsets[switch_at - 1] + offsets[switch_at]) / 2) * 94 / x_span, 1)
                         if switch_at and x_span else None),
        })
    return lifts


def get_strength_trend(lifts):
    """One weekly line for the dashboard: the average, across the key lifts,
    of each lift's percent change from its own first week (a lift's last
    value carries over weeks it wasn't done; a lift joins the average from
    its first week). None with fewer than two weeks. Returns {values,
    change, start_label, points, lifts: [{name, change}]}."""
    lifts = [l for l in lifts if len(l.get("weeks") or []) > 1 and l["values"][0]]
    if not lifts:
        return None
    start = min(l["weeks"][0] for l in lifts)
    end = max(l["weeks"][-1] for l in lifts)
    n = (end - start).days // 7 + 1
    if n < 2:
        return None
    values = []
    for i in range(n):
        week = start + timedelta(weeks=i)
        pcts = []
        for l in lifts:
            done = [v for w, v in zip(l["weeks"], l["values"]) if w <= week]
            if done:
                pcts.append((done[-1] / l["values"][0] - 1) * 100)
        values.append(round(sum(pcts) / len(pcts), 1))
    return {
        "values": values, "change": int(round(values[-1])), "start_label": start.strftime("%b"),
        "points": _sparkline_points(values, width=300, height=90, pad=4),
        "zero_y": round(90 - 4 - (0 - min(values)) / ((max(values) - min(values)) or 1) * 82, 1),
        "high": int(round(max(values))), "low": int(round(min(values))),
        "lifts": [{"name": l["base_name"],
                   "change": int(round((l["values"][-1] / l["values"][0] - 1) * 100))} for l in lifts],
    }


def get_week_grid(user_id, weeks=WEEK_GRID_WEEKS):
    """The dashboard's consistency grid: the last `weeks` weeks (Mon-Sun, this
    week last), each day with its first completed workout colored by phase.
    Returns [{start, days: [{date, is_today, is_future, session}]}]."""
    today = date.today()
    first = _week_monday(today) - timedelta(weeks=weeks - 1)
    sessions = (WorkoutSession.query
                .filter(WorkoutSession.user_id == user_id,
                        WorkoutSession.status == SESSION_STATUS_COMPLETED,
                        WorkoutSession.date >= first,
                        WorkoutSession.date <= first + timedelta(weeks=weeks, days=-1))
                .order_by(WorkoutSession.date, WorkoutSession.id).all())
    colors = _session_phase_colors(sessions)
    by_date = {}
    for s in sessions:
        if s.date in by_date:
            continue
        name = s.planned_workout.workout_name if s.planned_workout else "Workout"
        title = f"{s.date.strftime('%a %b')} {s.date.day} · {name}"
        if s.phase_name:
            title += f" · {s.phase_name}"
        by_date[s.date] = {"id": s.id, "color": colors[s.id], "title": title}
    grid = []
    for w in range(weeks):
        start = first + timedelta(weeks=w)
        days = []
        for i in range(7):
            d = start + timedelta(days=i)
            days.append({"date": d, "is_today": d == today, "is_future": d > today,
                         "session": by_date.get(d)})
        grid.append({"start": start, "days": days})
    return grid


@app.route("/")
@login_required
def index():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active_plan = get_active_plan(profile.id)

    if active_plan:
        update_plan_week(active_plan)
        db.session.commit()

    next_workout = get_next_workout(profile.id, active_plan) if active_plan else None
    current_phase = get_current_phase(profile.id, active_plan) if active_plan else None
    paused_session = get_paused_session(profile.id)
    plan_position = get_plan_position(profile.id, active_plan) if active_plan else None

    next_workout_name = next_workout.workout_name if next_workout else None
    next_general_note, next_specific_note = (
        _get_next_workout_notes(profile.id, next_workout_name)
        if next_workout_name else (None, None)
    )
    next_exercise_count = (
        PlannedExercise.query.filter_by(planned_workout_id=next_workout.id).count()
        if next_workout else 0
    )

    days_per_week = (active_plan.days_per_week if active_plan else None) or 3
    key_lifts = get_key_lifts(profile.id, active_plan)
    week_grid = get_week_grid(profile.id)
    this_week_days = [{"date": d["date"], "done": d["session"] is not None, "is_today": d["is_today"]}
                      for d in week_grid[-1]["days"]]

    return render_template(
        "index.html",
        profile=profile,
        active_plan=active_plan,
        next_workout=next_workout,
        next_exercise_count=next_exercise_count,
        recent_prs=get_recent_prs(profile.id),
        current_phase=current_phase,
        paused_session=paused_session,
        plan_position=plan_position,
        next_general_note=next_general_note,
        next_specific_note=next_specific_note,
        streak=get_week_streak(profile.id, days_per_week),
        workout_length=get_workout_length_stats(profile.id),
        rest_stats=get_rest_stats(profile.id),
        key_lifts=key_lifts,
        strength_trend=get_strength_trend(key_lifts),
        week_grid=week_grid,
        this_week_days=this_week_days,
        phase_color_map=build_phase_color_map(active_plan),
    )


def _parse_age_fields(form):
    """Return (age, birthdate) from the profile form. A birthdate, when given,
    determines the age. Raises ValueError with a user-facing message."""
    raw_birthdate = form.get("birthdate", "").strip()
    raw_age = form.get("age", "").strip()
    if raw_birthdate:
        try:
            birthdate = date.fromisoformat(raw_birthdate)
        except ValueError:
            raise ValueError("Birthdate is not a valid date.")
        age = calculate_age(birthdate)
    elif raw_age:
        birthdate = None
        try:
            age = int(raw_age)
        except ValueError:
            raise ValueError("Age must be a whole number.")
    else:
        raise ValueError("Please enter your age or birthdate.")
    if not 10 <= age <= 120:
        raise ValueError("Age must be between 10 and 120.")
    return age, birthdate


@app.route("/setup", methods=["GET", "POST"])
@login_required
def setup():
    profile = get_profile()
    if request.method == "POST":
        try:
            age, birthdate = _parse_age_fields(request.form)
            rules = _parse_prefill_rules(request.form)
        except ValueError as e:
            flash(str(e), "error")
            return render_template("setup.html", profile=profile, rules=prefill_rules(profile))
        if profile:
            profile.name = request.form["name"]
            profile.age = age
            profile.birthdate = birthdate
            profile.sex = request.form["sex"]
            profile.fitness_level = request.form["fitness_level"]
            profile.goals = request.form["goals"]
            profile.prefill_suggestions = "prefill_suggestions" in request.form
            for name, value in rules.items():
                setattr(profile, name, value)
            profile.updated_at = datetime.now(timezone.utc)
        else:
            profile = UserProfile(
                account_id=current_user.id,
                name=request.form["name"],
                age=age,
                birthdate=birthdate,
                sex=request.form["sex"],
                fitness_level=request.form["fitness_level"],
                goals=request.form["goals"],
                prefill_suggestions="prefill_suggestions" in request.form,
                **rules,
            )
            db.session.add(profile)
        db.session.commit()
        flash("Profile saved!", "success")
        return redirect(url_for("generate_plan"))
    return render_template("setup.html", profile=profile, rules=prefill_rules(profile))


def get_pending_plan(profile):
    """Get a pending (not yet activated) plan from the database."""
    return WorkoutPlan.query.filter_by(
        user_id=profile.id, status="pending"
    ).order_by(WorkoutPlan.created_at.desc()).first()


# Plan generation runs in a background thread (an AIJob row tracks it) because a
# high-effort Opus call takes several minutes, longer than the proxy in front of
# gunicorn waits before answering 504. A job still "running" after this long was
# lost (the process restarted or was killed), so it's reported as failed.
AI_JOB_STALE_MINUTES = 20


def _start_background(target, *args):
    """Run target(*args) on a daemon thread, or inline when AI_JOBS_INLINE is set (tests)."""
    if app.config.get("AI_JOBS_INLINE"):
        target(*args)
        return None
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def _latest_ai_job(profile_id, feature):
    """The user's newest job for feature, marking a lost 'running' job as failed."""
    # populate_existing: the job thread updates this row from its own session, so
    # don't trust a copy this session may already hold.
    job = (AIJob.query.filter_by(user_id=profile_id, feature=feature)
           .order_by(AIJob.id.desc())
           .execution_options(populate_existing=True).first())
    if job and job.status == "running" and job.created_at:
        age = datetime.now(timezone.utc).replace(tzinfo=None) - job.created_at.replace(tzinfo=None)
        if age > timedelta(minutes=AI_JOB_STALE_MINUTES):
            job.status = "error"
            what = "Reading the plan" if feature == "targets" else "Plan generation"
            job.error = (f"{what} didn't finish (the server may have restarted). "
                         "Please try again.")
            job.finished_at = datetime.now(timezone.utc)
            db.session.commit()
    return job


def _run_plan_job(job_id, profile_id, include_review, extra_context):
    """Background thread: generate a plan, save it as pending, and record the job's outcome."""
    with app.app_context():
        try:
            profile = db.session.get(UserProfile, profile_id)
            fitness_test = FitnessTest.query.filter_by(
                user_id=profile_id
            ).order_by(FitnessTest.test_date.desc()).first()

            # Optionally pass the most recent AI review into the plan generation prompt
            prior_review = None
            if include_review:
                latest_ai_review = (
                    AIReview.query
                    .filter_by(user_id=profile_id)
                    .order_by(AIReview.created_at.desc())
                    .first()
                )
                if latest_ai_review and latest_ai_review.suggestions_json:
                    try:
                        prior_review = json.loads(latest_ai_review.suggestions_json)
                    except json.JSONDecodeError:
                        pass

            from ai import generate_workout_plan
            plan_data = generate_workout_plan(profile, fitness_test=fitness_test, prior_review=prior_review,
                                              extra_context=extra_context,
                                              on_usage=record_ai_usage(profile_id, "plan"))

            # Remove any old pending plans
            WorkoutPlan.query.filter_by(user_id=profile_id, status="pending").delete()
            db.session.add(WorkoutPlan(
                user_id=profile_id,
                name=plan_data["plan_name"],
                description=plan_data.get("description", ""),
                days_per_week=plan_data.get("days_per_week", 3),
                plan_json=json.dumps(plan_data),
                status="pending",
                total_weeks=plan_data.get("total_weeks", 12),
            ))
            job = db.session.get(AIJob, job_id)
            job.status = "done"
            job.finished_at = datetime.now(timezone.utc)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.exception("Plan generation job %s failed", job_id)
            job = db.session.get(AIJob, job_id)
            if job:
                job.status = "error"
                job.error = f"Error generating plan: {e}"
                job.finished_at = datetime.now(timezone.utc)
                db.session.commit()
        finally:
            db.session.remove()


TARGETS_RETRY_HOURS = 6  # after a failed reading, wait this long before trying again unasked


def _plan_exercises(plan):
    return (PlannedExercise.query.join(PlannedWorkout, PlannedExercise.planned_workout_id == PlannedWorkout.id)
            .filter(PlannedWorkout.plan_id == plan.id)
            .order_by(PlannedWorkout.order_index, PlannedExercise.order_index, PlannedExercise.id).all())


def _unread_exercises(plan):
    phases = _plan_phases(plan)
    return [ex for ex in _plan_exercises(plan)
            if plan_targets.entries_for(ex, phases, plan.targets_json) is None]


def _targets_reading(profile, plan):
    """True while the plan is being read (some targets still use the fallback rules)."""
    job = _latest_ai_job(profile.id, "targets") if plan else None
    return bool(job and job.status == "running")


def ensure_plan_targets(profile, plan, force=False):
    """Start reading the plan's text in the background when some of it hasn't
    been read: a newly activated plan, or exercises edited since. force reads
    everything again (the Plan page's button). Without force, a failed reading
    isn't repeated for TARGETS_RETRY_HOURS. Returns whether a reading started."""
    if not app.config.get("PLAN_TARGETS_AUTO", not app.config.get("TESTING")):
        return False
    if not plan or not os.environ.get("ANTHROPIC_API_KEY") or not _plan_phases(plan):
        return False
    exercises = _plan_exercises(plan) if force else _unread_exercises(plan)
    if not exercises:
        return False
    job = _latest_ai_job(profile.id, "targets")
    if job and job.status == "running":
        return False
    if job and job.status == "error" and not force and job.finished_at and (
            datetime.now(timezone.utc).replace(tzinfo=None) - job.finished_at.replace(tzinfo=None)
            < timedelta(hours=TARGETS_RETRY_HOURS)):
        return False
    job = AIJob(user_id=profile.id, feature="targets", status="running")
    db.session.add(job)
    db.session.commit()
    _start_background(_run_targets_job, job.id, profile.id, plan.id, [ex.id for ex in exercises])
    return True


def _run_targets_job(job_id, profile_id, plan_id, exercise_ids):
    """Background thread: read the plan text of these exercises and save the targets."""
    with app.app_context():
        try:
            plan = db.session.get(WorkoutPlan, plan_id)
            phases = _plan_phases(plan)
            wanted = set(exercise_ids)
            exercises = [ex for ex in _plan_exercises(plan) if ex.id in wanted]
            payload = [{"id": ex.id, "workout": ex.planned_workout.workout_name, "name": ex.exercise_name,
                        "type": ex.exercise_type, "sets": ex.sets_prescribed, "reps": ex.reps_prescribed,
                        "rest_seconds": ex.rest_seconds, "notes": ex.notes or "", "form_cues": ex.form_cues or ""}
                       for ex in exercises]
            # The text as sent: an edit made while Claude reads leaves a different
            # fingerprint, so that exercise stays unread and is read again.
            fingerprints = {ex.id: plan_targets.fingerprint(ex, phases) for ex in exercises}
            sent = [SimpleNamespace(id=p["id"], notes=p["notes"], form_cues=p["form_cues"]) for p in payload]
            db.session.commit()  # no open transaction during the call

            from ai import read_plan_targets
            raw = read_plan_targets(phases, payload, on_usage=record_ai_usage(profile_id, "targets"))
            readings = plan_targets.clean_reading(raw, sent, phases)

            plan = db.session.get(WorkoutPlan, plan_id, populate_existing=True)
            plan.targets_json = plan_targets.merge(plan.targets_json, readings, fingerprints,
                                                   [ex.id for ex in _plan_exercises(plan)])
            job = db.session.get(AIJob, job_id)
            missed = len(sent) - len(readings)
            job.status = "error" if missed else "done"
            job.error = f"{missed} exercises could not be read." if missed else None
            job.finished_at = datetime.now(timezone.utc)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.exception("Reading plan targets, job %s, failed", job_id)
            job = db.session.get(AIJob, job_id)
            if job:
                job.status = "error"
                job.error = f"Error reading the plan: {e}"
                job.finished_at = datetime.now(timezone.utc)
                db.session.commit()
        finally:
            db.session.remove()


@app.route("/plan/targets/read", methods=["POST"])
@login_required
def plan_targets_read():
    """Read the whole plan again (the Plan page's button)."""
    profile = get_profile()
    plan = get_active_plan(profile.id) if profile else None
    if not ensure_plan_targets(profile, plan, force=True) and not _targets_reading(profile, plan):
        flash("The plan can't be read right now.", "error")
    return redirect(url_for("plan_view"))


@app.route("/plan/targets/status")
@login_required
def plan_targets_status():
    profile = get_profile()
    job = _latest_ai_job(profile.id, "targets") if profile else None
    return jsonify({"status": job.status if job else "none"})


@app.route("/generate-plan")
@login_required
def generate_plan():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    # Report a finished job once, then show the page as usual.
    job = _latest_ai_job(profile.id, "plan")
    job_running = bool(job and job.status == "running")
    job_elapsed = 0
    if job_running and job.created_at:
        job_elapsed = int((datetime.now(timezone.utc).replace(tzinfo=None)
                           - job.created_at.replace(tzinfo=None)).total_seconds())
    elif job and not job.seen:
        if job.status == "done":
            flash("Plan generated! Review it below.", "success")
        else:
            flash(job.error or "Error generating plan.", "error")
        job.seen = True
        db.session.commit()

    pending = get_pending_plan(profile)
    pending_plan = json.loads(pending.plan_json) if pending else None

    suggested_start_index = 0
    if pending_plan:
        old_plan = get_active_plan(profile.id)
        if old_plan:
            old_session_count = WorkoutSession.query.filter(
                WorkoutSession.user_id == profile.id,
                WorkoutSession.planned_workout_id.in_([w.id for w in old_plan.planned_workouts])
            ).count()
            suggested_start_index = _compute_suggested_start(old_plan, old_session_count, pending_plan)

    past_plan_records = (
        WorkoutPlan.query
        .filter(WorkoutPlan.user_id == profile.id, WorkoutPlan.status.in_(["active", "inactive"]))
        .order_by(WorkoutPlan.created_at.desc())
        .all()
    )
    past_plans = []
    for p in past_plan_records:
        try:
            pj = json.loads(p.plan_json or "{}")
        except Exception:
            pj = {}
        session_count = WorkoutSession.query.filter(
            WorkoutSession.user_id == profile.id,
            WorkoutSession.planned_workout_id.in_([w.id for w in p.planned_workouts]),
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        ).count()
        past_plans.append({
            "plan": p,
            "plan_json": pj,
            "session_count": session_count,
            "workouts": PlannedWorkout.query.filter_by(plan_id=p.id).order_by(PlannedWorkout.order_index).all(),
        })

    latest_review = (
        AIReview.query
        .filter_by(user_id=profile.id)
        .order_by(AIReview.created_at.desc())
        .first()
    )

    return render_template("generate_plan.html", profile=profile, pending_plan=pending_plan,
                           suggested_start_index=suggested_start_index, past_plans=past_plans,
                           latest_review=latest_review, job_running=job_running,
                           job_elapsed=job_elapsed)


@app.route("/generate-plan/generate", methods=["POST"])
@login_required
def generate_plan_api():
    """Start plan generation in the background; /generate-plan shows progress."""
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    running = _latest_ai_job(profile.id, "plan")
    if running and running.status == "running":
        flash("Your plan is already being generated.", "info")
        return redirect(url_for("generate_plan"))

    job = AIJob(user_id=profile.id, feature="plan", status="running")
    db.session.add(job)
    db.session.commit()
    _start_background(_run_plan_job, job.id, profile.id,
                      bool(request.form.get("include_review")),
                      request.form.get("extra_context", "").strip() or None)
    return redirect(url_for("generate_plan"))


@app.route("/generate-plan/status")
@login_required
def generate_plan_status():
    """JSON status of the user's latest plan job: none / running / done / error."""
    profile = get_profile()
    job = _latest_ai_job(profile.id, "plan") if profile else None
    return jsonify({"status": job.status if job else "none"})


@app.route("/generate-plan/confirm", methods=["POST"])
@login_required
def confirm_plan():
    profile = get_profile()
    pending = get_pending_plan(profile) if profile else None
    if not pending or not profile:
        flash("No plan to activate.", "error")
        return redirect(url_for("generate_plan"))

    pending_plan = json.loads(pending.plan_json)

    start_workout_index = request.form.get("start_workout_index", 0, type=int)
    plan_phases = pending_plan.get("phases", [])
    plan_days_per_week = pending_plan.get("days_per_week", 3)
    offset = _session_offset_for_workout(start_workout_index, plan_phases, plan_days_per_week)

    db.session.delete(pending)

    # Deactivate existing plans for this user only
    WorkoutPlan.query.filter_by(status="active", user_id=profile.id).update({"status": "inactive"})

    plan = WorkoutPlan(
        user_id=profile.id,
        name=pending_plan["plan_name"],
        description=pending_plan.get("description", ""),
        days_per_week=pending_plan.get("days_per_week", 3),
        plan_json=json.dumps(pending_plan),
        status="active",
        total_weeks=pending_plan.get("total_weeks", 12),
        current_week=1,
        start_date=date.today(),
        session_offset=offset,
    )
    db.session.add(plan)
    db.session.flush()

    # Create training phases
    for i, phase_data in enumerate(pending_plan.get("phases", [])):
        tp = TrainingPhase(
            plan_id=plan.id,
            phase_name=phase_data["phase_name"],
            phase_type=phase_data.get("phase_type", "progressive"),
            week_start=phase_data["week_start"],
            week_end=phase_data["week_end"],
            description=phase_data.get("description", ""),
            nutrition_guide=phase_data.get("nutrition_guide", ""),
            order_index=i,
        )
        db.session.add(tp)

    # Create planned workouts and exercises
    for i, workout_data in enumerate(pending_plan.get("workouts", [])):
        pw = PlannedWorkout(
            plan_id=plan.id,
            day_of_week=workout_data["day"],
            workout_name=workout_data["name"],
            order_index=i,
        )
        db.session.add(pw)
        db.session.flush()

        for exercise_data in workout_data.get("exercises", []):
            lib_entry = ExerciseLibrary.query.filter(
                db.func.lower(ExerciseLibrary.name) == exercise_data["name"].lower()
            ).first()
            pe = PlannedExercise(
                planned_workout_id=pw.id,
                exercise_name=exercise_data["name"],
                exercise_library_id=lib_entry.id if lib_entry else None,
                sets_prescribed=exercise_data["sets"],
                reps_prescribed=str(exercise_data["reps"]),
                rest_seconds=exercise_data.get("rest_seconds"),
                notes=exercise_data.get("notes", ""),
                exercise_type=exercise_data.get("type", "main"),
                form_cues=exercise_data.get("form_cues", ""),
            )
            db.session.add(pe)

    db.session.commit()
    ensure_plan_targets(profile, plan)
    flash("Workout plan activated!", "success")
    return redirect(url_for("index"))


@app.route("/workout/paused-choice")
@login_required
def workout_paused_choice():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    paused_session = get_paused_session(profile.id)
    if not paused_session:
        return redirect(url_for("workout_today"))
    return render_template("workout_paused_choice.html", paused_session=paused_session)


@app.route("/workout/today")
@login_required
def workout_today():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    paused_session = get_paused_session(profile.id)
    if paused_session:
        return redirect(url_for("workout_paused_choice"))

    active_plan = get_active_plan(profile.id)
    if not active_plan:
        flash("No active plan. Generate one first!", "error")
        return redirect(url_for("generate_plan"))

    # The switcher passes ?show=<index> to display a chosen workout for today.
    # This is a display-only override — it does NOT change the plan position,
    # which is driven entirely by what gets logged.
    show_idx = request.args.get("show", type=int)
    next_workout = None
    if show_idx is not None:
        plan_workouts = (
            PlannedWorkout.query.filter_by(plan_id=active_plan.id)
            .order_by(PlannedWorkout.order_index).all()
        )
        if 0 <= show_idx < len(plan_workouts):
            next_workout = plan_workouts[show_idx]
    if next_workout is None:
        next_workout = get_next_workout(profile.id, active_plan)
    if not next_workout:
        flash("No workouts found in your plan. Try regenerating it.", "error")
        return redirect(url_for("index"))
    ensure_plan_targets(profile, active_plan)

    ctx = _build_workout_context(profile, next_workout, active_plan)
    return render_template("workout_today.html", **ctx)


@app.route("/workout/choose", methods=["POST"])
@login_required
def choose_workout():
    """Switcher: show a different workout for today. Display-only — it does not
    persist any position change (the plan position follows what you log)."""
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    active_plan = get_active_plan(profile.id)
    if not active_plan:
        return redirect(url_for("generate_plan"))

    workout_index = request.form.get("workout_index", 0, type=int)
    return redirect(url_for("workout_today", show=workout_index))


def _planned_exercises_for_session(session_obj):
    if not session_obj.planned_workout_id:
        return []
    return (
        PlannedExercise.query
        .filter_by(planned_workout_id=session_obj.planned_workout_id)
        .order_by(PlannedExercise.order_index)
        .all()
    )


_TYPE_PRIORITY = {"warmup": 0, "main": 1, "cooldown": 2}


def _exercise_order_key(session_obj):
    planned = _planned_exercises_for_session(session_obj)
    order_map = {e.exercise_name: i for i, e in enumerate(planned)}
    type_map = {e.exercise_name: e.exercise_type for e in planned}
    fallback_order = len(order_map)
    return lambda s: (
        _TYPE_PRIORITY.get(type_map.get(s.exercise_name, "main"), 1),
        order_map.get(s.exercise_name, fallback_order),
        s.set_number,
    )


def _exercise_type_map(session_obj):
    return {e.exercise_name: e.exercise_type
            for e in _planned_exercises_for_session(session_obj)}


def _parse_logged_sets_from_form():
    """Parse the list-based set fields from the current request form."""
    exercise_names = request.form.getlist("exercise_name")
    set_numbers = request.form.getlist("set_number")
    weights = request.form.getlist("weight")
    reps = request.form.getlist("reps")
    rpes = request.form.getlist("rpe")
    set_notes = request.form.getlist("set_notes")
    weights_b = request.form.getlist("weight_b")
    reps_b = request.form.getlist("reps_b")
    return exercise_names, set_numbers, weights, reps, rpes, set_notes, weights_b, reps_b


def _tap_seconds(value):
    """A rest-clock tap from the form: whole seconds >= 0, or None."""
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _build_logged_sets(session_id, exercise_names, set_numbers, weights, reps, rpes, set_notes,
                       weights_b=None, reps_b=None, skip_empty=False, rest_ats=None):
    """Create LoggedSet objects for the given session; returns list of LoggedSet instances.

    rest_ats holds each row's rest-clock tap (seconds on the workout timer). Every
    set row posts one, so the list lines up with exercise_names; if it doesn't
    (a page from before the field existed), the taps are ignored."""
    if not exercise_names:
        return []
    if not rest_ats or len(rest_ats) != len(exercise_names):
        rest_ats = [None] * len(exercise_names)

    unique_lower = list({n.lower() for n in exercise_names})
    lib_entries = ExerciseLibrary.query.filter(
        db.func.lower(ExerciseLibrary.name).in_(unique_lower)
    ).all()
    lib_by_name = {e.name.lower(): e for e in lib_entries}

    logged_list = []
    for i in range(len(exercise_names)):
        weight_val = None
        if i < len(weights) and weights[i]:
            try:
                weight_val = float(weights[i])
            except ValueError:
                pass

        reps_val = None
        if i < len(reps) and reps[i]:
            try:
                reps_val = int(reps[i])
            except ValueError:
                pass

        rpe_val = None
        if i < len(rpes) and rpes[i]:
            rpe_val = parse_rpe(rpes[i])

        if skip_empty and weight_val is None and reps_val is None:
            continue

        weight_b_val = None
        if weights_b and i < len(weights_b) and weights_b[i]:
            try:
                weight_b_val = float(weights_b[i])
            except ValueError:
                pass

        reps_b_val = None
        if reps_b and i < len(reps_b) and reps_b[i]:
            try:
                reps_b_val = int(reps_b[i])
            except ValueError:
                pass

        lib_entry = lib_by_name.get(exercise_names[i].lower())
        logged = LoggedSet(
            session_id=session_id,
            exercise_name=exercise_names[i],
            exercise_library_id=lib_entry.id if lib_entry else None,
            set_number=int(set_numbers[i]) if i < len(set_numbers) and set_numbers[i] else 1,
            weight_lbs=weight_val,
            reps_completed=reps_val,
            weight_b=weight_b_val,
            reps_b=reps_b_val,
            rpe=rpe_val,
            notes=set_notes[i] if i < len(set_notes) else "",
            rest_started_s=_tap_seconds(rest_ats[i]),
        )
        logged_list.append(logged)
    return logged_list


def _upsert_workout_session(profile, status):
    """Create or update a WorkoutSession from the current request form.

    Returns the upserted WorkoutSession (flushed, not committed), or None if the
    resume_session_id belongs to a different user.
    """
    planned_workout_id = request.form.get("planned_workout_id")
    overall_feeling = request.form.get("overall_feeling", type=int)
    session_notes = request.form.get("session_notes", "")
    elapsed_seconds = request.form.get("session_elapsed_seconds", 0, type=int)
    resume_session_id = request.form.get("resume_session_id", type=int)
    superset_exercises = json.dumps(request.form.getlist("superset_exercise"))
    phase_name = request.form.get("phase_name") or None
    chat_key = request.form.get("chat_key", "")
    if not CHAT_KEY_RE.fullmatch(chat_key):
        chat_key = None

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(seconds=elapsed_seconds)

    if resume_session_id:
        workout_session = WorkoutSession.query.get_or_404(resume_session_id)
        if workout_session.user_id != profile.id:
            return None
        LoggedSet.query.filter_by(session_id=workout_session.id).delete()
        workout_session.status = status
        workout_session.end_time = end_time
        workout_session.start_time = start_time
        workout_session.overall_feeling = overall_feeling
        workout_session.session_notes = session_notes
        workout_session.elapsed_seconds = elapsed_seconds
        workout_session.superset_exercises = superset_exercises
        workout_session.phase_name = phase_name
        if chat_key:
            workout_session.chat_key = chat_key
        if planned_workout_id:
            workout_session.planned_workout_id = int(planned_workout_id)
    else:
        if status == SESSION_STATUS_PAUSED:
            WorkoutSession.query.filter_by(
                user_id=profile.id, status=SESSION_STATUS_PAUSED
            ).update({"status": SESSION_STATUS_COMPLETED, "end_time": end_time})
        workout_session = WorkoutSession(
            user_id=profile.id,
            planned_workout_id=int(planned_workout_id) if planned_workout_id else None,
            date=date.today(),
            start_time=start_time,
            end_time=end_time,
            overall_feeling=overall_feeling,
            session_notes=session_notes,
            status=status,
            elapsed_seconds=elapsed_seconds,
            superset_exercises=superset_exercises,
            phase_name=phase_name,
            chat_key=chat_key,
        )
        db.session.add(workout_session)
    db.session.flush()
    if chat_key:
        TrainerChatMessage.query.filter_by(user_id=profile.id, chat_key=chat_key).update(
            {"session_id": workout_session.id})
    return workout_session


def _get_next_workout_notes(profile_id, workout_name):
    """Return (general_note_text, specific_note_text) for the given workout, or None each."""
    general = NextWorkoutNote.query.filter_by(user_id=profile_id, workout_name=None).first()
    specific = NextWorkoutNote.query.filter_by(user_id=profile_id, workout_name=workout_name).first()
    return (general.note if general else None), (specific.note if specific else None)


def _save_next_workout_notes(profile_id, workout_name, general_text, specific_text):
    """Upsert next-workout notes for the just-logged workout.

    Deletes the current general note and current workout-specific note (both were
    shown in this session), then creates new rows for any non-empty replacement text.
    Notes for other workout names are left untouched.
    """
    gen = NextWorkoutNote.query.filter_by(user_id=profile_id, workout_name=None).first()
    if gen:
        db.session.delete(gen)
    if general_text:
        db.session.add(NextWorkoutNote(user_id=profile_id, workout_name=None, note=general_text))

    if workout_name:
        spec = NextWorkoutNote.query.filter_by(user_id=profile_id, workout_name=workout_name).first()
        if spec:
            db.session.delete(spec)
        if specific_text:
            db.session.add(NextWorkoutNote(user_id=profile_id, workout_name=workout_name, note=specific_text))


def _perf_payload(data, notes=True):
    """JSON-ready form of a get_last_performance() / get_recent_performance()
    entry, as the workout page's lastPerfData / recentPerfData use it."""
    sets = {}
    for k, v in data["sets"].items():
        row = {"weight": v["weight"], "reps": v["reps"],
               "weight_b": v.get("weight_b"), "reps_b": v.get("reps_b"), "rpe": v["rpe"]}
        if notes:
            row["notes"] = v.get("notes", "")
        sets[str(k)] = row
    return {"date": data["date"].strftime("%b %d"), "sets": sets}


def _build_workout_context(profile, planned_workout, active_plan, *, resume_session=None):
    """Build the template context dict for rendering workout_today.html."""
    all_exercises = PlannedExercise.query.filter_by(
        planned_workout_id=planned_workout.id
    ).order_by(PlannedExercise.order_index).all()

    rest_suggestions = planned_rests(all_exercises)  # before resume drops any
    warmup = [e for e in all_exercises if e.exercise_type == "warmup"]
    main = [e for e in all_exercises if e.exercise_type == "main"]
    cooldown = [e for e in all_exercises if e.exercise_type == "cooldown"]

    last_perf = {}
    recent_perf = {}
    for ex in all_exercises:
        perf = get_last_performance(profile.id, ex.exercise_name)
        if perf:
            last_perf[ex.exercise_name] = perf
        recent = get_recent_performance(profile.id, ex.exercise_name, limit=3)
        if recent:
            recent_perf[ex.exercise_name] = recent

    all_plan_workouts = []
    if active_plan:
        all_plan_workouts = PlannedWorkout.query.filter_by(
            plan_id=active_plan.id
        ).order_by(PlannedWorkout.order_index).all()


    # Phase list from plan_json; current phase as default selection
    plan_phases = []
    recovery_phases = []
    current_phase_name = None
    if active_plan:
        try:
            plan_data = json.loads(active_plan.plan_json or "{}")
            plan_phases = [p.get("phase_name", "") for p in plan_data.get("phases", []) if p.get("phase_name")]
            recovery_phases = [p["phase_name"] for p in plan_data.get("phases", [])
                               if p.get("phase_name") and p.get("phase_type") == "recovery"]
        except Exception:
            plan_phases = []
            recovery_phases = []
        phase_info = get_plan_position(profile.id, active_plan)
        if phase_info:
            current_phase_name = phase_info.get("phase_name")

    resume_data = None
    resume_session_id = None
    resume_elapsed = 0
    overall_feeling = None
    session_notes = ''
    selected_phase_name = current_phase_name
    # Seed superset defaults from the plan; resume will override if applicable
    superset_exercises = [
        ex.exercise_name for ex in all_exercises if ex.is_superset_default
    ]

    if resume_session:
        resume_session_id = resume_session.id
        resume_elapsed = resume_session.elapsed_seconds or 0
        overall_feeling = resume_session.overall_feeling
        session_notes = resume_session.session_notes or ''
        superset_exercises = json.loads(resume_session.superset_exercises or "[]")
        if resume_session.phase_name:
            selected_phase_name = resume_session.phase_name
        resume_data = {}
        for ls in sorted(resume_session.logged_sets, key=lambda ls: ls.id):
            if ls.exercise_name not in resume_data:
                resume_data[ls.exercise_name] = {}
            resume_data[ls.exercise_name][ls.set_number] = {
                'weight': ls.weight_lbs,
                'reps': ls.reps_completed,
                'rpe': ls.rpe,
                'notes': ls.notes or '',
                'weight_b': ls.weight_b,
                'reps_b': ls.reps_b,
                'rest_at': ls.rest_started_s,
            }
        # Only show exercises that were present in the saved session — removals must not reappear
        warmup = [e for e in warmup if e.exercise_name in resume_data]
        main = [e for e in main if e.exercise_name in resume_data]
        cooldown = [e for e in cooldown if e.exercise_name in resume_data]
        all_exercises = warmup + main + cooldown

    # Exercises added during the workout (not in the plan) come back on resume,
    # in the order they were logged, with their "last time" history.
    planned_names = {e.exercise_name for e in PlannedExercise.query.filter_by(
        planned_workout_id=planned_workout.id)}
    added_exercises = [
        {"name": name, "sets": sets}
        for name, sets in (resume_data or {}).items() if name not in planned_names
    ]
    for ex in added_exercises:
        perf = get_last_performance(profile.id, ex["name"])
        if perf:
            last_perf[ex["name"]] = perf
        recent = get_recent_performance(profile.id, ex["name"], limit=3)
        if recent:
            recent_perf[ex["name"]] = recent

    prefill = get_prefill_suggestions(
        profile, list(PlannedExercise.query.filter_by(planned_workout_id=planned_workout.id))
        + added_exercises, active_plan, phase_name=selected_phase_name)

    last_perf_json = json.dumps({name: _perf_payload(data) for name, data in last_perf.items()})
    recent_perf_json = json.dumps({
        name: [_perf_payload(sess, notes=False) for sess in sessions]
        for name, sessions in recent_perf.items()
    })

    incoming_general_note, incoming_specific_note = _get_next_workout_notes(
        profile.id, planned_workout.workout_name
    )

    # A resumed workout keeps its chat; a new one gets a fresh key.
    chat_key = (resume_session.chat_key if resume_session and resume_session.chat_key
                else uuid.uuid4().hex)

    return dict(
        draft_key=f"{WORKOUT_DRAFT_KEY_PREFIX}{profile.id}",
        chat_key=chat_key,
        chat_messages=_chat_messages(profile.id, chat_key),
        chat_usage=_chat_usage_summary(profile, chat_key),
        trainer_settings={
            "chattiness": profile.trainer_chattiness or DEFAULT_CHATTINESS,
            "style": profile.trainer_style or COACH_STYLES_DEFAULT,
        },
        checkin_levels=CHECKIN_LEVELS,
        coach_styles=COACH_STYLE_OPTIONS,
        workout=planned_workout,
        warmup_exercises=warmup,
        main_exercises=main,
        cooldown_exercises=cooldown,
        added_exercises=added_exercises,
        all_exercises=all_exercises,
        last_perf=last_perf,
        recent_perf=recent_perf,
        last_perf_json=last_perf_json,
        prefill=prefill,
        phase_targets=page_targets(
            profile, PlannedExercise.query.filter_by(planned_workout_id=planned_workout.id)
            .order_by(PlannedExercise.order_index).all(), active_plan),
        targets_reading=_targets_reading(profile, active_plan),
        recent_perf_json=recent_perf_json,
        all_plan_workouts=all_plan_workouts,
        paused_session=None,
        resume_session_id=resume_session_id,
        resume_data=resume_data,
        resume_elapsed=resume_elapsed,
        overall_feeling=overall_feeling,
        session_notes=session_notes,
        superset_exercises=superset_exercises,
        rest_suggestions=rest_suggestions,
        added_exercise_rests=ADDED_EXERCISE_RESTS,
        transition_rest_seconds=TRANSITION_REST_SECONDS,
        plan_phases=plan_phases,
        recovery_phases=recovery_phases,
        selected_phase_name=selected_phase_name,
        incoming_general_note=incoming_general_note,
        incoming_specific_note=incoming_specific_note,
        exercise_demos=demos.demo_map(
            profile.id, [e.exercise_name for e in all_exercises] + [a["name"] for a in added_exercises]),
    )


@app.route("/workout/log", methods=["POST"])
@login_required
def workout_log():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    workout_session = _upsert_workout_session(profile, SESSION_STATUS_COMPLETED)
    if workout_session is None:
        return redirect(url_for("index"))

    exercise_names, set_numbers, weights, reps, rpes, set_notes, weights_b, reps_b = _parse_logged_sets_from_form()
    for ls in _build_logged_sets(
            workout_session.id, exercise_names, set_numbers,
            weights, reps, rpes, set_notes, weights_b, reps_b,
            rest_ats=request.form.getlist("rest_at")):
        db.session.add(ls)

    workout_name = (
        workout_session.planned_workout.workout_name
        if workout_session.planned_workout else None
    )
    _save_next_workout_notes(
        profile.id,
        workout_name,
        request.form.get("notes_for_next_general", "").strip(),
        request.form.get("notes_for_next_workout", "").strip(),
    )

    update_streak(profile)
    db.session.commit()
    # The workout is saved: the next page tells the browser to drop its draft.
    flask_session[CLEAR_WORKOUT_DRAFT] = True

    return render_template(
        "workout_done.html",
        session_obj=workout_session,
        logged_sets=sorted(workout_session.logged_sets, key=_exercise_order_key(workout_session)),
        exercise_type_map=_exercise_type_map(workout_session),
    )


@app.route("/workout/pause", methods=["POST"])
@login_required
def workout_pause():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    workout_session = _upsert_workout_session(profile, SESSION_STATUS_PAUSED)
    if workout_session is None:
        return redirect(url_for("index"))

    exercise_names, set_numbers, weights, reps, rpes, set_notes, weights_b, reps_b = _parse_logged_sets_from_form()
    for ls in _build_logged_sets(
            workout_session.id, exercise_names, set_numbers,
            weights, reps, rpes, set_notes, weights_b, reps_b,
            rest_ats=request.form.getlist("rest_at")):
        db.session.add(ls)

    db.session.commit()
    flask_session[CLEAR_WORKOUT_DRAFT] = True  # saved; the next page drops the browser draft
    flash("Workout paused. Resume it anytime from the dashboard.", "info")
    return redirect(url_for("index"))


@app.route("/workout/resume/<int:session_id>")
@login_required
def workout_resume(session_id):
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    workout_session = WorkoutSession.query.get_or_404(session_id)
    if workout_session.user_id != profile.id or workout_session.status != SESSION_STATUS_PAUSED:
        return redirect(url_for("history"))

    active_plan = get_active_plan(profile.id)
    planned_workout = workout_session.planned_workout

    if not planned_workout and active_plan:
        planned_workout = get_next_workout(profile.id, active_plan)

    if not planned_workout:
        flash("Cannot resume: workout not found.", "error")
        return redirect(url_for("index"))

    ctx = _build_workout_context(profile, planned_workout, active_plan, resume_session=workout_session)
    return render_template("workout_today.html", **ctx)


@app.route("/workout/finish-paused/<int:session_id>", methods=["POST"])
@login_required
def workout_finish_paused(session_id):
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    workout_session = WorkoutSession.query.get_or_404(session_id)
    if workout_session.user_id != profile.id:
        return redirect(url_for("history"))

    workout_session.status = SESSION_STATUS_COMPLETED
    workout_session.end_time = datetime.now(timezone.utc)
    update_streak(profile)
    db.session.commit()

    flash("Workout logged as finished.", "success")
    return redirect(url_for("workout_today"))


@app.route("/history")
@login_required
def history():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    sessions = (
        WorkoutSession.query
        .filter_by(user_id=profile.id)
        .order_by(WorkoutSession.date.desc())
        .all()
    )
    return render_template("history.html", sessions=sessions)


@app.route("/history/<int:session_id>/delete", methods=["POST"])
@login_required
def delete_session(session_id):
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    workout_session = WorkoutSession.query.get_or_404(session_id)
    if workout_session.user_id != profile.id:
        return redirect(url_for("history"))
    LoggedSet.query.filter_by(session_id=session_id).delete()
    TrainerChatMessage.query.filter_by(session_id=session_id).delete()
    db.session.delete(workout_session)
    db.session.commit()
    flash("Workout deleted.", "success")
    return redirect(url_for("history"))


@app.route("/history/<int:session_id>")
@login_required
def session_detail(session_id):
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    workout_session = WorkoutSession.query.get_or_404(session_id)
    if workout_session.user_id != profile.id:
        return redirect(url_for("history"))
    logged_sets = sorted(workout_session.logged_sets, key=_exercise_order_key(workout_session))

    exercises = {}
    for s in logged_sets:
        exercises.setdefault(s.exercise_name, []).append(s)

    chat_messages = (TrainerChatMessage.query
                     .filter_by(session_id=workout_session.id, user_id=workout_session.user_id)
                     .order_by(TrainerChatMessage.id).all())

    return render_template(
        "session_detail.html",
        session_obj=workout_session,
        exercises=exercises,
        exercise_type_map=_exercise_type_map(workout_session),
        chat_messages=chat_messages,
    )


@app.route("/review")
@login_required
def review():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active_plan = get_active_plan(profile.id)
    range_options = [
        {
            "key": key,
            "label": label,
            "count": len(_get_review_sessions(profile.id, active_plan.id, key)) if active_plan else 0,
        }
        for key, (label, _days, _phrase) in REVIEW_RANGES.items()
    ]

    last_review = (
        AIReview.query
        .filter_by(user_id=profile.id)
        .order_by(AIReview.created_at.desc())
        .first()
    )

    review_data = None
    if last_review and last_review.suggestions_json:
        try:
            review_data = json.loads(last_review.suggestions_json)
        except json.JSONDecodeError:
            pass

    return render_template("review.html", last_review=last_review, review_data=review_data,
                           range_options=range_options, default_range=DEFAULT_REVIEW_RANGE,
                           last_review_coverage=_review_coverage(last_review),
                           active_plan=active_plan)


def _review_coverage(ai_review):
    """Describe what a saved review covered, e.g. "Last 3 months · 14 sessions".
    Older reviews may lack a range, or have a non-JSON data_summary."""
    if not ai_review or not ai_review.data_summary:
        return None
    try:
        summary = json.loads(ai_review.data_summary)
    except json.JSONDecodeError:
        return None
    if not isinstance(summary, dict) or "sessions_count" not in summary:
        return None
    count = summary["sessions_count"]
    sessions = f"{count} session{'s' if count != 1 else ''}"
    label = REVIEW_RANGES.get(summary.get("range"), (None,))[0]
    return f"{label} · {sessions}" if label else sessions


@app.route("/review/generate", methods=["POST"])
@login_required
def generate_review():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active_plan = get_active_plan(profile.id)
    if not active_plan:
        flash("No active plan to review.", "info")
        return redirect(url_for("review"))

    review_range = request.form.get("range", DEFAULT_REVIEW_RANGE)
    if review_range not in REVIEW_RANGES:
        review_range = DEFAULT_REVIEW_RANGE
    range_label, _days, range_phrase = REVIEW_RANGES[review_range]

    sessions = _get_review_sessions(profile.id, active_plan.id, review_range)

    if not sessions:
        if review_range == DEFAULT_REVIEW_RANGE:
            flash("No completed sessions on your current plan yet!", "info")
        else:
            flash(f"No completed sessions in that range ({range_label.lower()}).", "info")
        return redirect(url_for("review"))

    sessions_data = []
    for s in sessions:
        sets_data = []
        for ls in s.logged_sets:
            sets_data.append({
                "exercise": ls.exercise_name,
                "set": ls.set_number,
                "weight_lbs": ls.weight_lbs,
                "reps": ls.reps_completed,
                "rpe": ls.rpe,
            })
        sessions_data.append({
            "date": s.date.isoformat() if s.date else None,
            "plan": s.planned_workout.plan.name if s.planned_workout else None,
            "workout_name": s.planned_workout.workout_name if s.planned_workout else "Unplanned",
            "phase": s.phase_name,
            "feeling": s.overall_feeling,
            "notes": s.session_notes,
            "sets": sets_data,
        })

    from ai import generate_progress_review
    try:
        review_result = generate_progress_review(profile, sessions_data, plan_name=active_plan.name,
                                                 range_label=range_phrase,
                                                 on_usage=record_ai_usage(profile.id, "review"))

        ai_review = AIReview(
            user_id=profile.id,
            review_text=review_result.get("overall_assessment", ""),
            suggestions_json=json.dumps(review_result),
            data_summary=json.dumps({"sessions_count": len(sessions_data), "range": review_range}),
        )
        db.session.add(ai_review)
        db.session.commit()
        flash("Progress review generated!", "success")
    except Exception as e:
        flash(f"Error generating review: {str(e)}", "error")

    return redirect(url_for("review"))


@app.route("/export")
@login_required
def export_page():
    return render_template("export.html")


@app.route("/export/download")
@login_required
def export_download():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    from export import generate_xlsx
    output = generate_xlsx(profile.id)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"fitlocal_log_{date.today().isoformat()}.xlsx",
    )


def _plan_page_targets(profile, plan, workouts):
    """{PlannedExercise.id: [{"phase", "summary", "sources"}]} for the Plan page:
    each phase's targets with the plan sentences they came from."""
    phases = _plan_phases(plan)
    position = get_plan_position(profile.id, plan)
    result = {}
    for pw in workouts:
        exercises = sorted(pw.planned_exercises, key=lambda e: (e.order_index or 0, e.id))
        for phase in phases:
            targets = workout_targets(profile, exercises, plan, phase, position)
            for ex in exercises:
                t = targets[ex.exercise_name]
                result.setdefault(ex.id, []).append({
                    "phase": phase["phase_name"], "summary": targets_summary(t),
                    "sources": list(dict.fromkeys(t["sources"].values())) if t["read"] else []})
    return result


@app.route("/plan")
@login_required
def plan_view():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active_plan = get_active_plan(profile.id)
    workouts = []
    phases = []
    current_phase = None

    if active_plan:
        update_plan_week(active_plan)
        db.session.commit()
        workouts = (
            PlannedWorkout.query
            .filter_by(plan_id=active_plan.id)
            .order_by(PlannedWorkout.order_index)
            .all()
        )
        phases = active_plan.phases
        current_phase = get_current_phase(profile.id, active_plan)
        ensure_plan_targets(profile, active_plan)

    return render_template(
        "plan.html",
        exercise_phases=_plan_page_targets(profile, active_plan, workouts) if active_plan else {},
        targets_job=_latest_ai_job(profile.id, "targets") if active_plan else None,
        targets_unread=len(_unread_exercises(active_plan)) if active_plan and _plan_phases(active_plan) else 0,
        plan=active_plan,
        workouts=workouts,
        phases=phases,
        current_phase=current_phase,
    )


@app.route("/plan/history")
@login_required
def plan_history():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    past_plans = (
        WorkoutPlan.query
        .filter_by(user_id=profile.id, status="inactive")
        .order_by(WorkoutPlan.created_at.desc())
        .all()
    )

    # Attach parsed plan_json and workout counts for display
    plans_data = []
    for p in past_plans:
        try:
            pj = json.loads(p.plan_json or "{}")
        except Exception:
            pj = {}
        session_count = WorkoutSession.query.filter(
            WorkoutSession.user_id == profile.id,
            WorkoutSession.planned_workout_id.in_([w.id for w in p.planned_workouts]),
            WorkoutSession.status == SESSION_STATUS_COMPLETED,
        ).count()
        plans_data.append({
            "plan": p,
            "plan_json": pj,
            "session_count": session_count,
            "workouts": PlannedWorkout.query.filter_by(plan_id=p.id).order_by(PlannedWorkout.order_index).all(),
        })

    return render_template("plan_history.html", plans_data=plans_data)


@app.route("/plan/<int:plan_id>/reactivate", methods=["POST"])
@login_required
def reactivate_plan(plan_id):
    """Make a previously-used plan the active one again.

    This is only a status flip: sessions reach their plan through
    planned_workout_id, so the reactivated plan's own logged history still
    resolves its position. Nothing about where the user left off is stored or
    restored — resolve_plan_position() derives it as it always does.
    """
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    plan = WorkoutPlan.query.get_or_404(plan_id)
    if plan.user_id != profile.id:
        return redirect(url_for("plan_history"))

    if plan.status == "active":
        flash("That plan is already active.", "success")
        return redirect(url_for("plan_view"))

    if plan.status != "inactive":
        flash("Only a previous plan can be reactivated.", "error")
        return redirect(url_for("plan_history"))

    # A paused session sends /workout/today straight to that workout, which may
    # belong to the plan being replaced. Make the user resolve it first rather
    # than switching plans underneath a half-finished workout.
    if get_paused_session(profile.id):
        flash(
            "Finish or discard your paused workout before switching plans.",
            "error",
        )
        return redirect(url_for("plan_history"))

    WorkoutPlan.query.filter_by(
        status="active", user_id=profile.id
    ).update({"status": "inactive"})
    plan.status = "active"
    # Purely cosmetic: start_date only feeds the "Week N" label via
    # update_plan_week(). Left stale, a resumed plan reads as finished.
    plan.start_date = date.today()
    db.session.commit()
    ensure_plan_targets(profile, plan)

    flash(f'"{plan.name}" is now your active plan.', "success")
    return redirect(url_for("plan_view"))


# --- Plan Edit API ---

def _get_planned_exercise_for_user(exercise_id, profile_id):
    """Return PlannedExercise if it belongs to the current user's plan, else None."""
    ex = PlannedExercise.query.get(exercise_id)
    if ex is None:
        return None
    pw = PlannedWorkout.query.get(ex.planned_workout_id)
    if pw is None:
        return None
    plan = WorkoutPlan.query.get(pw.plan_id)
    if plan is None or plan.user_id != profile_id:
        return None
    return ex


def _get_planned_workout_for_user(workout_id, profile_id):
    """Return PlannedWorkout if it belongs to the current user's active plan, else None."""
    pw = PlannedWorkout.query.get(workout_id)
    if pw is None:
        return None
    plan = WorkoutPlan.query.get(pw.plan_id)
    if plan is None or plan.user_id != profile_id:
        return None
    return pw


@app.route("/api/plan/exercise/<int:exercise_id>", methods=["PATCH"])
@csrf.exempt
@login_required
def api_patch_exercise(exercise_id):
    profile = get_profile()
    ex = _get_planned_exercise_for_user(exercise_id, profile.id if profile else -1)
    if ex is None:
        return jsonify({"error": "not found"}), 404

    data = request.get_json(silent=True) or {}
    if "sets" in data:
        ex.sets_prescribed = int(data["sets"])
    if "reps" in data:
        ex.reps_prescribed = str(data["reps"])
    if "rest_seconds" in data:
        ex.rest_seconds = int(data["rest_seconds"]) if data["rest_seconds"] is not None else None
    if "notes" in data:
        ex.notes = str(data["notes"])
    if "is_superset_default" in data:
        ex.is_superset_default = bool(data["is_superset_default"])
    if "form_cues" in data:
        ex.form_cues = str(data["form_cues"])

    db.session.commit()
    return jsonify({"id": ex.id, "ok": True})


@app.route("/api/plan/workout/<int:workout_id>/reorder", methods=["POST"])
@csrf.exempt
@login_required
def api_reorder_exercises(workout_id):
    profile = get_profile()
    if not profile:
        return jsonify({"error": "no profile"}), 401

    pw = _get_planned_workout_for_user(workout_id, profile.id)
    if pw is None:
        return jsonify({"error": "not found"}), 404

    data = request.get_json(silent=True) or {}
    exercises = data.get("exercises", [])

    if not exercises:
        return jsonify({"error": "no exercises"}), 400

    # Load all exercises and verify they all belong to this workout
    ids = [item["id"] for item in exercises]
    db_exercises = {ex.id: ex for ex in PlannedExercise.query.filter(
        PlannedExercise.id.in_(ids),
        PlannedExercise.planned_workout_id == workout_id,
    ).all()}

    if len(db_exercises) != len(ids):
        return jsonify({"error": "invalid exercise ids"}), 400

    # All exercises in the payload must share the same exercise_type (no cross-group moves)
    types = {db_exercises[eid].exercise_type for eid in ids}
    if len(types) > 1:
        return jsonify({"error": "cannot mix exercise types in reorder"}), 400

    for item in exercises:
        db_exercises[item["id"]].order_index = int(item["order_index"])

    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/plan/exercise/<int:exercise_id>", methods=["DELETE"])
@csrf.exempt
@login_required
def api_delete_exercise(exercise_id):
    profile = get_profile()
    ex = _get_planned_exercise_for_user(exercise_id, profile.id if profile else -1)
    if ex is None:
        return jsonify({"error": "not found"}), 404

    db.session.delete(ex)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/plan/workout/<int:workout_id>/exercise", methods=["POST"])
@csrf.exempt
@login_required
def api_add_exercise(workout_id):
    profile = get_profile()
    if not profile:
        return jsonify({"error": "no profile"}), 401

    pw = _get_planned_workout_for_user(workout_id, profile.id)
    if pw is None:
        return jsonify({"error": "not found"}), 404

    data = request.get_json(silent=True) or {}

    library_id = data.get("library_id")
    exercise_name = data.get("exercise_name")

    if library_id:
        lib = ExerciseLibrary.query.get(library_id)
        if lib is None:
            return jsonify({"error": "library entry not found"}), 404
        exercise_name = lib.name
    elif not exercise_name:
        return jsonify({"error": "exercise_name or library_id required"}), 400

    # Place at end of its type group
    ex_type = data.get("exercise_type", "main")
    max_order = db.session.query(db.func.max(PlannedExercise.order_index)).filter_by(
        planned_workout_id=workout_id, exercise_type=ex_type
    ).scalar() or 0

    new_ex = PlannedExercise(
        planned_workout_id=workout_id,
        exercise_name=exercise_name,
        exercise_library_id=library_id,
        exercise_type=ex_type,
        sets_prescribed=int(data.get("sets", 3)),
        reps_prescribed=str(data.get("reps", "10")),
        rest_seconds=int(data["rest_seconds"]) if data.get("rest_seconds") is not None else None,
        notes=data.get("notes", ""),
        form_cues=data.get("form_cues", ""),
        is_superset_default=bool(data.get("is_superset_default", False)),
        order_index=max_order + 1,
    )
    db.session.add(new_ex)
    db.session.commit()
    return jsonify({"id": new_ex.id, "ok": True}), 201


@app.route("/api/plan/exercise-library")
@login_required
def api_exercise_library():
    profile = get_profile()
    if not profile:
        return jsonify([]), 401

    lib_entries = ExerciseLibrary.query.order_by(ExerciseLibrary.name).all()
    lib_names = {e.name for e in lib_entries}

    # Also include exercise names from user's own history not already in library
    history_names = {
        row[0] for row in
        db.session.query(LoggedSet.exercise_name)
        .join(WorkoutSession, LoggedSet.session_id == WorkoutSession.id)
        .filter(WorkoutSession.user_id == profile.id)
        .distinct()
        .all()
    } - lib_names

    result = [{"id": e.id, "name": e.name, "muscle_group": e.muscle_group,
               "equipment": e.equipment} for e in lib_entries]
    result += [{"id": None, "name": n, "muscle_group": None, "equipment": None}
               for n in sorted(history_names)]

    return jsonify(result)


@app.route("/api/exercise/demo", methods=["GET", "POST"])
@login_required
def api_exercise_demo():
    """GET ?name=: the exercise's form demo (demos.get_demo). POST JSON
    {name, source: wger|url|none|reset, wger_id, url, title}: save the choice."""
    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400
    if request.method == "GET":
        name = (request.args.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Which exercise?"}), 400
        return jsonify(demos.get_demo(profile.id, name))
    data = request.get_json(silent=True) or {}
    try:
        demo = demos.save_demo(profile.id, data.get("name"), data.get("source"),
                               wger_id=data.get("wger_id"), url=data.get("url"),
                               title=data.get("title"))
    except demos.DemoError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(demo)


DEMO_SEARCH_MAX_QUERY = 200


@app.route("/api/exercise/demo/search", methods=["POST"])
@login_required
def api_exercise_demo_search():
    """POST JSON {query}: YouTube/Vimeo videos of the exercise, found by a
    Claude web search (ai.find_demo_videos, demos.web_results). Each search
    is recorded as "demo_search" AI usage; the reply says what it cost."""
    import ai
    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400
    query = " ".join(str((request.get_json(silent=True) or {}).get("query") or "").split())
    if not query:
        return jsonify({"error": "Type what to search for."}), 400
    if len(query) > DEMO_SEARCH_MAX_QUERY:
        return jsonify({"error": "That search is too long."}), 400
    record = record_ai_usage(profile.id, "demo_search")
    spent = []

    def on_usage(model, usage):
        record(model, usage)
        spent.append(ai.estimate_cost(model, usage))

    try:
        found = ai.find_demo_videos(query, on_usage=on_usage)
    except ai.AIRefusalError as e:
        return jsonify({"error": str(e), "cost_usd": sum(spent)}), 400
    except Exception:
        app.logger.exception("Demo video search failed")
        return jsonify({"error": "The video search didn't work. Try again in a minute.",
                        "cost_usd": sum(spent)}), 502
    return jsonify({"results": demos.web_results(found["videos"], found["search_results"]),
                    "cost_usd": sum(spent)})


@app.route("/settings/exercise-demos/<int:demo_id>/reset", methods=["POST"])
@login_required
def reset_exercise_demo(demo_id):
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    if demos.reset_demo(profile.id, demo_id):
        flash("Demo choice reset.", "success")
    return redirect(url_for("settings") + "#exercise-demos")


@app.route("/api/workout/last-performance")
@login_required
def api_workout_last_performance():
    """Last time (and the last 3 sessions) for one exercise, for an exercise
    added during a workout, in the workout page's lastPerfData shape."""
    profile = get_profile()
    if not profile:
        return jsonify({"error": "no profile"}), 401
    name = (request.args.get("name") or "").strip()
    if not name or len(name) > 200:
        return jsonify({"error": "name required"}), 400
    perf = get_last_performance(profile.id, name)
    recent = get_recent_performance(profile.id, name, limit=3)
    return jsonify({
        "last": _perf_payload(perf) if perf else None,
        "recent": [_perf_payload(sess, notes=False) for sess in recent],
        "prefill": get_prefill_suggestions(
            profile, [{"name": name, "sets": 0}], get_active_plan(profile.id)).get(name),
    })


@app.route("/api/exercise/history")
@login_required
def api_exercise_history():
    profile = get_profile()
    if not profile:
        return jsonify([]), 401
    exercise_name = request.args.get("name", "")
    if not exercise_name:
        return jsonify({"error": "name required"}), 400
    return jsonify(get_exercise_history(profile.id, exercise_name))


@app.route("/api/workout/chat", methods=["POST"])
@login_required
@limiter.limit("20 per minute")
def api_workout_chat():
    """One turn of the in-workout trainer chat. Expects JSON with chat_key,
    planned_workout_id, message, and snapshot (the page's logged sets/timers)."""
    import ai

    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400

    data = request.get_json(silent=True) or {}
    chat_key, planned_workout, error = _parse_trainer_request(profile, data)
    if error:
        return error
    message = str(data.get("message") or "").strip()
    if not message or len(message) > CHAT_MESSAGE_MAX_CHARS:
        return jsonify({"error": f"Messages must be 1 to {CHAT_MESSAGE_MAX_CHARS} characters."}), 400

    trainer_context = build_trainer_context(profile, planned_workout, _requested_phase(data))
    context = ai.format_live_snapshot(data.get("snapshot"), trainer_context["supersets"])
    history = _chat_messages(profile.id, chat_key)[-CHAT_HISTORY_MAX_MESSAGES:]
    api_messages = _chat_api_messages(history)
    api_messages.append({"role": "user", "content": f"{context}\n\n{message}"})

    try:
        reply = ai.chat_with_trainer(
            profile, trainer_context, api_messages,
            on_usage=record_ai_usage(profile.id, "chat", chat_key),
            history=_history_tools(profile, chat_key, data, can_email=True))
    except ai.AIRefusalError as e:
        return jsonify({"error": str(e), "usage": _chat_usage_summary(profile, chat_key)}), 502
    except Exception:
        app.logger.exception("Trainer chat request failed")
        return jsonify({"error": "The trainer couldn't answer just now. Try again in a moment."}), 502
    if not reply:
        return jsonify({"error": "The trainer didn't reply. Try asking again."}), 502

    db.session.add(TrainerChatMessage(user_id=profile.id, chat_key=chat_key, role="user",
                                      content=message, context=context))
    db.session.add(TrainerChatMessage(user_id=profile.id, chat_key=chat_key, role="assistant",
                                      content=reply))
    db.session.commit()
    return jsonify({"reply": reply, "usage": _chat_usage_summary(profile, chat_key)})


def _history_tools(profile, chat_key, data, can_email=False):
    """The trainer's read-only lookups into this user's workout log, with times in
    the browser's time zone, plus send_email. The workout in progress (a resumed
    session shares its chat_key) is left out, so "my last workout" means a
    previous one. Only the chat passes can_email: a check-in is never asked for,
    so it may not send mail. Mail goes only to the account's own address."""
    from coach_tools import HistoryTools
    account = profile.account
    email_to = account.email if account is not None and account.email_claimed else None
    return HistoryTools(profile.id, time_zone=data.get("time_zone"), exclude_chat_key=chat_key,
                        email_to=email_to, can_email=can_email)


def _requested_phase(data):
    """The phase picked on the workout page, sent with chat and check-in requests."""
    return str(data.get("phase_name") or "").strip()[:100] or None


def _parse_trainer_request(profile, data):
    """Validate the chat_key and planned_workout_id shared by the chat and
    check-in endpoints. Returns (chat_key, planned_workout, error_response)."""
    chat_key = str(data.get("chat_key") or "")
    if not CHAT_KEY_RE.fullmatch(chat_key):
        return None, None, (jsonify({"error": "Invalid chat key."}), 400)
    try:
        planned_workout_id = int(data.get("planned_workout_id"))
    except (TypeError, ValueError):
        planned_workout_id = None
    planned_workout = (_get_planned_workout_for_user(planned_workout_id, profile.id)
                       if planned_workout_id else None)
    if planned_workout is None:
        return None, None, (jsonify({"error": "Workout not found."}), 404)
    return chat_key, planned_workout, None


@app.route("/api/workout/chat", methods=["GET"])
@login_required
def api_workout_chat_transcript():
    """A workout chat's messages and usage, for restoring the panel when an
    autosaved workout draft is brought back. Query: ?key=<chat_key>."""
    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400
    chat_key = request.args.get("key", "")
    if not CHAT_KEY_RE.fullmatch(chat_key):
        return jsonify({"error": "Invalid chat key."}), 400
    return jsonify({
        "messages": [{"role": m.role, "kind": m.kind, "content": m.content}
                     for m in _chat_messages(profile.id, chat_key)],
        "usage": _chat_usage_summary(profile, chat_key),
    })


@app.route("/api/workout/checkin", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def api_workout_checkin():
    """Let the trainer speak up about something the workout page noticed.

    Expects JSON with chat_key, planned_workout_id, snapshot, and event (see
    _checkin_moment). Claude is only called when the moment is one the user's
    chattiness level covers, the gap since the last check-in has passed
    (personal records skip the gap), and the workout is under budget.
    Returns {"message": ..., "usage": ...} or {"skipped": reason}.
    """
    import ai

    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400
    data = request.get_json(silent=True) or {}
    chat_key, planned_workout, error = _parse_trainer_request(profile, data)
    if error:
        return error

    level = CHECKIN_LEVELS.get(profile.trainer_chattiness or DEFAULT_CHATTINESS)
    if not level or "events" not in level:
        return jsonify({"skipped": "off"})
    trainer_context = build_trainer_context(profile, planned_workout, _requested_phase(data))
    moment = _checkin_moment(profile, data.get("event"), level, trainer_context["supersets"])
    if moment is None:
        return jsonify({"skipped": "not_notable"})
    kind, description = moment

    if kind != "pr":
        age = _last_checkin_age_minutes(profile.id, chat_key)
        if age is not None and age < level["gap_minutes"]:
            return jsonify({"skipped": "too_soon"})
    usage = _chat_usage_summary(profile, chat_key)
    if usage["cost"] >= usage["budget"]:
        return jsonify({"skipped": "budget", "usage": usage})

    turn = ai.format_checkin_turn(
        description, ai.format_live_snapshot(data.get("snapshot"), trainer_context["supersets"]))
    history = _chat_messages(profile.id, chat_key)[-CHAT_HISTORY_MAX_MESSAGES:]
    api_messages = _chat_api_messages(history) + [{"role": "user", "content": turn}]
    try:
        reply = ai.trainer_checkin(
            profile, trainer_context, api_messages,
            on_usage=record_ai_usage(profile.id, "checkin", chat_key),
            history=_history_tools(profile, chat_key, data))
    except Exception:
        app.logger.exception("Trainer check-in request failed")
        return jsonify({"skipped": "error"})
    if not reply:
        return jsonify({"skipped": "pass", "usage": _chat_usage_summary(profile, chat_key)})

    db.session.add(TrainerChatMessage(user_id=profile.id, chat_key=chat_key, role="assistant",
                                      kind="checkin", content=reply, context=turn))
    db.session.commit()
    return jsonify({"message": reply, "moment": kind, "usage": _chat_usage_summary(profile, chat_key)})


@app.route("/api/trainer/settings", methods=["POST"])
@login_required
def api_trainer_settings():
    """Save the trainer's check-in chattiness and coaching style (JSON)."""
    import ai

    profile = get_profile()
    if not profile:
        return jsonify({"error": "Set up your profile first."}), 400
    data = request.get_json(silent=True) or {}
    chattiness = data.get("chattiness")
    style = data.get("style")
    if chattiness is not None and chattiness not in CHECKIN_LEVELS:
        return jsonify({"error": "Unknown check-in level."}), 400
    if style is not None and style not in ai.COACH_STYLES:
        return jsonify({"error": "Unknown coaching style."}), 400
    if chattiness is not None:
        profile.trainer_chattiness = chattiness
    if style is not None:
        profile.trainer_style = style
    db.session.commit()
    return jsonify({"chattiness": profile.trainer_chattiness, "style": profile.trainer_style})


@app.route("/settings")
@login_required
def settings():
    profile = get_profile()
    ai_usage = _monthly_ai_usage(profile) if profile else None
    return render_template("settings.html", profile=profile, account=current_user, ai_usage=ai_usage,
                           ai_budget=(profile.ai_budget_per_workout or DEFAULT_AI_BUDGET) if profile else None,
                           saved_demos=demos.saved_demos(profile.id) if profile else [])


@app.route("/settings/ai-budget", methods=["POST"])
@login_required
def update_ai_budget():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))
    low, high = AI_BUDGET_RANGE
    budget = request.form.get("budget", type=float)
    if budget is None or not (low <= budget <= high):
        flash(f"Budget must be between ${low:.2f} and ${high:.2f}.", "error")
    else:
        profile.ai_budget_per_workout = round(budget, 2)
        db.session.commit()
        flash("Trainer budget updated.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/export-exercises")
@login_required
def export_exercises():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active = get_active_plan(profile.id)
    if not active:
        flash("No active plan.", "error")
        return redirect(url_for("settings"))

    names = sorted({
        pe.exercise_name
        for pw in active.planned_workouts
        for pe in pw.planned_exercises
    })

    output = io.StringIO()
    writer = csv.writer(output)
    for name in names:
        writer.writerow([name])

    return send_file(
        io.BytesIO(output.getvalue().encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"exercises_{date.today().isoformat()}.csv",
    )


@app.route("/settings/import-exercise-videos", methods=["GET", "POST"])
@login_required
def import_exercise_videos():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    if request.method == "POST":
        upload = request.files.get("csv_file")
        if not upload or not upload.filename:
            flash("Please choose a CSV file to upload.", "error")
            return redirect(url_for("import_exercise_videos"))

        reader = csv.reader(io.StringIO(upload.stream.read().decode("utf-8")))
        linked = 0
        skipped = 0
        for row in reader:
            if len(row) < 2 or not row[0].strip() or not row[1].strip():
                skipped += 1
                continue
            name, video_url = row[0].strip(), row[1].strip()
            lib = ExerciseLibrary.query.filter(
                db.func.lower(ExerciseLibrary.name) == name.lower()
            ).first()
            if lib is None:
                lib = ExerciseLibrary(name=name)
                db.session.add(lib)
                db.session.flush()
            lib.video_url = video_url
            linked += 1

        # Backfill FKs across every plan, not just the active one -- a plan
        # confirmed before an exercise had a library entry keeps a null FK
        # forever otherwise, even after the video_url is set.
        for pe in PlannedExercise.query.filter(PlannedExercise.exercise_library_id.is_(None)).all():
            lib_entry = ExerciseLibrary.query.filter(
                db.func.lower(ExerciseLibrary.name) == pe.exercise_name.lower()
            ).first()
            if lib_entry:
                pe.exercise_library_id = lib_entry.id

        db.session.commit()

        message = f"Imported {linked} video link{'s' if linked != 1 else ''}."
        if skipped:
            message += f" Skipped {skipped} row{'s' if skipped != 1 else ''} missing a name or URL."
        flash(message, "success")
        return redirect(url_for("settings"))

    return render_template("import_exercise_videos.html", profile=profile)


# --- Fitness Test Routes ---

@app.route("/fitness-test")
@login_required
def fitness_test():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    tests = (
        FitnessTest.query
        .filter_by(user_id=profile.id)
        .order_by(FitnessTest.test_date.desc())
        .all()
    )

    # Check retest eligibility (30+ days since last test)
    days_since = None
    can_retest = True
    if tests:
        days_since = (date.today() - tests[0].test_date).days
        can_retest = days_since >= 30

    return render_template(
        "fitness_test.html",
        tests=tests,
        can_retest=can_retest,
        days_since=days_since,
    )


@app.route("/fitness-test/new", methods=["GET", "POST"])
@login_required
def fitness_test_new():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    if request.method == "POST":
        ft = FitnessTest(
            user_id=profile.id,
            pushups=int(request.form.get("pushups") or 0),
            pullups=int(request.form.get("pullups") or 0),
            wall_sit_seconds=int(request.form.get("wall_sit_seconds") or 0),
            toe_touch_inches=float(request.form.get("toe_touch_inches") or 0),
            plank_seconds=int(request.form.get("plank_seconds") or 0),
            vertical_jump_inches=float(request.form.get("vertical_jump_inches") or 0),
            notes=request.form.get("notes", ""),
        )
        db.session.add(ft)
        db.session.commit()
        flash("Fitness test recorded!", "success")
        return redirect(url_for("fitness_test"))

    return render_template("fitness_test_form.html")


# --- Calendar Route ---

@app.route("/calendar")
@login_required
def calendar_view():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)

    # Reuse the dashboard's phase-colored calendar builder so both views match.
    active_plan = get_active_plan(profile.id)
    phase_color_map = build_phase_color_map(active_plan)
    weeks = build_month_calendar(profile.id, year, month)

    prev_year, prev_month, next_year, next_month = _prev_next_month(year, month)
    month_name = cal_module.month_name[month]

    return render_template(
        "calendar.html",
        weeks=weeks,
        year=year,
        month=month,
        month_name=month_name,
        prev_year=prev_year,
        prev_month=prev_month,
        next_year=next_year,
        next_month=next_month,
        today=today,
        profile=profile,
        phase_color_map=phase_color_map,
        streak=get_week_streak(profile.id, (active_plan.days_per_week if active_plan else None) or 3),
    )


# --- Nutrition Route ---

@app.route("/nutrition")
@login_required
def nutrition():
    profile = get_profile()
    if not profile:
        return redirect(url_for("setup"))

    active_plan = get_active_plan(profile.id)
    phases = []
    current_phase = None
    plan_position = None

    if active_plan:
        phases = active_plan.phases
        current_phase = get_current_phase(profile.id, active_plan)
        plan_position = get_plan_position(profile.id, active_plan)

    return render_template(
        "nutrition.html",
        plan=active_plan,
        phases=phases,
        current_phase=current_phase,
        plan_position=plan_position,
    )


if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=debug)
