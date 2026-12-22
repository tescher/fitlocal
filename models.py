from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from datetime import datetime, date, timezone

db = SQLAlchemy()


def calculate_age(birthdate, today=None):
    """Whole years between birthdate and today. A Feb 29 birthdate ages up on Mar 1 in non-leap years."""
    today = today or date.today()
    had_birthday = (today.month, today.day) >= (birthdate.month, birthdate.day)
    return today.year - birthdate.year - (0 if had_birthday else 1)


class Account(db.Model, UserMixin):
    __tablename__ = "account"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=True)   # null for Google-only accounts
    google_id = db.Column(db.String(255), unique=True, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    is_admin = db.Column(db.Boolean, default=False)
    email_claimed = db.Column(db.Boolean, default=True)  # False only for migrated legacy accounts

    profile = db.relationship("UserProfile", back_populates="account", uselist=False)


class UserProfile(db.Model):
    __tablename__ = "user_profile"
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("account.id"), nullable=True)
    account = db.relationship("Account", back_populates="profile")
    name = db.Column(db.String(100), nullable=False)
    age = db.Column(db.Integer, nullable=False)  # manual entry, or last age computed from birthdate
    birthdate = db.Column(db.Date, nullable=True)
    sex = db.Column(db.String(20), nullable=False)
    fitness_level = db.Column(db.String(20), nullable=False)
    goals = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    # Streak tracking
    current_streak = db.Column(db.Integer, default=0)
    longest_streak = db.Column(db.Integer, default=0)
    last_workout_date = db.Column(db.Date, nullable=True)
    # Per-workout spending budget (USD) shown on the trainer chat usage meter
    ai_budget_per_workout = db.Column(db.Float, default=1.0)
    # Trainer check-ins: how often it speaks up ("off"/"quiet"/"normal"/"chatty", see
    # app.CHECKIN_LEVELS) and its personality (see ai.COACH_STYLES)
    trainer_chattiness = db.Column(db.String(20), default="normal")
    trainer_style = db.Column(db.String(20), default="encouraging")
    # Prefill each set row on the workout page with a suggested weight and reps
    # (app.get_prefill_suggestions); off in the profile form.
    prefill_suggestions = db.Column(db.Boolean, default=True, nullable=False, server_default=db.true())
    # Its progression rules (app.suggest_sets): add weight once every set reaches
    # the top of the rep range at this RPE or less, by prefill_weight_step lbs
    # (prefill_light_step under 25 lbs); a recovery phase whose description gives
    # no % cuts the weight by prefill_deload_pct.
    prefill_max_rpe = db.Column(db.Float, default=7.0)
    prefill_weight_step = db.Column(db.Float, default=5.0)
    prefill_light_step = db.Column(db.Float, default=2.5)
    prefill_deload_pct = db.Column(db.Integer, default=40)

    @property
    def current_age(self):
        """Age from birthdate when set, otherwise the manually entered age."""
        if self.birthdate:
            return calculate_age(self.birthdate)
        return self.age


class WorkoutPlan(db.Model):
    __tablename__ = "workout_plan"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    days_per_week = db.Column(db.Integer)
    plan_json = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, default=False)  # deprecated — use status
    status = db.Column(db.String(20), default="inactive")  # "active", "inactive", "pending"
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    notes = db.Column(db.Text)
    # Periodization
    total_weeks = db.Column(db.Integer, default=12)
    current_week = db.Column(db.Integer, default=1)
    start_date = db.Column(db.Date, nullable=True)
    session_offset = db.Column(db.Integer, default=0)
    # What the plan's text prescribes per exercise and phase (plan_targets.py)
    targets_json = db.Column(db.Text)

    planned_workouts = db.relationship("PlannedWorkout", backref="plan", cascade="all, delete-orphan")
    phases = db.relationship(
        "TrainingPhase", backref="plan", cascade="all, delete-orphan",
        order_by="TrainingPhase.order_index",
    )


class PlannedWorkout(db.Model):
    __tablename__ = "planned_workout"
    id = db.Column(db.Integer, primary_key=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("workout_plan.id"), nullable=False)
    day_of_week = db.Column(db.String(20), nullable=False)
    workout_name = db.Column(db.String(200), nullable=False)
    order_index = db.Column(db.Integer, default=0)

    planned_exercises = db.relationship("PlannedExercise", backref="planned_workout", cascade="all, delete-orphan")


class PlannedExercise(db.Model):
    __tablename__ = "planned_exercise"
    id = db.Column(db.Integer, primary_key=True)
    planned_workout_id = db.Column(db.Integer, db.ForeignKey("planned_workout.id"), nullable=False)
    exercise_name = db.Column(db.String(200), nullable=False)
    exercise_library_id = db.Column(db.Integer, db.ForeignKey("exercise_library.id"), nullable=True)
    sets_prescribed = db.Column(db.Integer, nullable=False)
    reps_prescribed = db.Column(db.String(50), nullable=False)
    rest_seconds = db.Column(db.Integer)
    notes = db.Column(db.Text)
    exercise_type = db.Column(db.String(20), default="main")  # warmup, main, cooldown
    form_cues = db.Column(db.Text)
    order_index = db.Column(db.Integer, default=0)
    is_superset_default = db.Column(db.Boolean, default=False)

    exercise_library = db.relationship("ExerciseLibrary")


class WorkoutSession(db.Model):
    __tablename__ = "workout_session"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    planned_workout_id = db.Column(db.Integer, db.ForeignKey("planned_workout.id"), nullable=True)
    date = db.Column(db.Date, default=date.today)
    start_time = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    end_time = db.Column(db.DateTime)
    overall_feeling = db.Column(db.Integer)
    session_notes = db.Column(db.Text)
    status = db.Column(db.String(20), default='completed')
    elapsed_seconds = db.Column(db.Integer, default=0)
    superset_exercises = db.Column(db.Text, nullable=True)  # JSON list of exercise names
    phase_name = db.Column(db.String(100), nullable=True)
    chat_key = db.Column(db.String(32), nullable=True)  # links TrainerChatMessage / AIUsage rows

    logged_sets = db.relationship("LoggedSet", backref="session", cascade="all, delete-orphan")
    planned_workout = db.relationship("PlannedWorkout")


class LoggedSet(db.Model):
    __tablename__ = "logged_set"
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("workout_session.id"), nullable=False)
    exercise_name = db.Column(db.String(200), nullable=False)
    exercise_library_id = db.Column(db.Integer, db.ForeignKey("exercise_library.id"), nullable=True)
    set_number = db.Column(db.Integer, nullable=False)
    weight_lbs = db.Column(db.Float)
    reps_completed = db.Column(db.Integer)
    weight_b = db.Column(db.Float, nullable=True)
    reps_b = db.Column(db.Integer, nullable=True)
    rpe = db.Column(db.Float)  # 1-10 with half steps 7.5/8.5/9.5 (SQLite stores them fine in the old INTEGER column)
    notes = db.Column(db.Text)
    # Seconds on the workout timer when this set's rest clock was tapped (the set
    # had just ended); null when it wasn't tapped. get_rest_stats() in app.py
    # averages the gaps between consecutive sets of an exercise.
    rest_started_s = db.Column(db.Integer, nullable=True)

    exercise_library = db.relationship("ExerciseLibrary")


class AIReview(db.Model):
    __tablename__ = "ai_review"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    review_text = db.Column(db.Text)
    suggestions_json = db.Column(db.Text)
    data_summary = db.Column(db.Text)


class TrainerChatMessage(db.Model):
    """One turn of the in-workout trainer chat.

    A workout's chat is identified by chat_key (generated when the workout page
    renders) until the workout is logged or paused, which sets session_id.
    """
    __tablename__ = "trainer_chat_message"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    chat_key = db.Column(db.String(32), nullable=False, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey("workout_session.id"), nullable=True)
    role = db.Column(db.String(20), nullable=False)  # "user" / "assistant"
    # "chat" (a reply to the user) or "checkin" (the trainer speaking up unprompted)
    kind = db.Column(db.String(20), nullable=False, default="chat")
    content = db.Column(db.Text, nullable=False)
    # The text sent to Claude as the user turn: the live workout status ahead of a
    # user message, or the whole check-in prompt for a check-in. Stored so later
    # turns replay the conversation byte-for-byte (keeps the prompt cache valid).
    context = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class AIUsage(db.Model):
    """Tokens and estimated cost of one Claude request."""
    __tablename__ = "ai_usage"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    feature = db.Column(db.String(20), nullable=False)  # "plan" / "review" / "chat"
    model = db.Column(db.String(64), nullable=False)
    input_tokens = db.Column(db.Integer, default=0)
    output_tokens = db.Column(db.Integer, default=0)
    cache_read_tokens = db.Column(db.Integer, default=0)
    cache_write_tokens = db.Column(db.Integer, default=0)
    cost_usd = db.Column(db.Float, default=0.0)
    chat_key = db.Column(db.String(32), nullable=True, index=True)


class CoachEmail(db.Model):
    """An email the trainer chat sent at the user's request (send_email tool).
    Kept for the daily limit and as a record of what went out."""
    __tablename__ = "coach_email"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False, index=True)
    chat_key = db.Column(db.String(64), nullable=True)
    to_address = db.Column(db.String(255), nullable=False)
    subject = db.Column(db.String(200), nullable=False)
    sent_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class AIJob(db.Model):
    """A slow Claude request (plan generation) running in a background thread.

    The page polls its status instead of holding a request open, which the
    proxy would cut off with a 504. `seen` is set once its result has been
    flashed to the user.
    """
    __tablename__ = "ai_job"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False, index=True)
    feature = db.Column(db.String(20), nullable=False)  # "plan"
    status = db.Column(db.String(20), nullable=False, default="running")  # running / done / error
    error = db.Column(db.Text, nullable=True)
    seen = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    finished_at = db.Column(db.DateTime, nullable=True)


class FitnessTest(db.Model):
    __tablename__ = "fitness_test"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    test_date = db.Column(db.Date, default=date.today, nullable=False)
    pushups = db.Column(db.Integer)
    pullups = db.Column(db.Integer)
    wall_sit_seconds = db.Column(db.Integer)
    toe_touch_inches = db.Column(db.Float)
    plank_seconds = db.Column(db.Integer)
    vertical_jump_inches = db.Column(db.Float)
    notes = db.Column(db.Text)


class TrainingPhase(db.Model):
    __tablename__ = "training_phase"
    id = db.Column(db.Integer, primary_key=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("workout_plan.id"), nullable=False)
    phase_name = db.Column(db.String(100), nullable=False)
    phase_type = db.Column(db.String(20), nullable=False)  # progressive or recovery
    week_start = db.Column(db.Integer, nullable=False)
    week_end = db.Column(db.Integer, nullable=False)
    description = db.Column(db.Text)
    nutrition_guide = db.Column(db.Text)
    order_index = db.Column(db.Integer, default=0)


class NextWorkoutNote(db.Model):
    __tablename__ = "next_workout_note"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False)
    workout_name = db.Column(db.String(200), nullable=True)  # NULL = general note
    note = db.Column(db.Text, nullable=False)


class ExerciseDemo(db.Model):
    """The form demo the user picked for an exercise: a wger.de exercise (its
    pictures/videos load in the browser), a link of their own, or "none" to stop
    the Add-demo prompt. Looked up by exact name, then by exercise_family(), so
    renamed variations share it; see demos.py."""
    __tablename__ = "exercise_demo"
    __table_args__ = (db.UniqueConstraint("user_id", "exercise_name", name="uq_exercise_demo_user_name"),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user_profile.id"), nullable=False, index=True)
    exercise_name = db.Column(db.String(200), nullable=False)
    family = db.Column(db.String(200), nullable=False, index=True)
    source = db.Column(db.String(10), nullable=False)  # wger / url / none
    wger_id = db.Column(db.Integer, nullable=True)
    url = db.Column(db.String(1000), nullable=True)
    title = db.Column(db.String(200), nullable=True)  # wger's exercise name, shown in Settings
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))


class ExerciseLibrary(db.Model):
    __tablename__ = "exercise_library"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    muscle_group = db.Column(db.String(100))
    equipment = db.Column(db.String(100))
    description = db.Column(db.Text)
    form_cues = db.Column(db.Text)
    difficulty = db.Column(db.String(20))
    video_url = db.Column(db.String(500))
