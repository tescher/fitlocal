# FitLocal — Claude Code Project Spec

## Project Overview

Build a Python Flask web application called **FitLocal** — a personal workout trainer that runs on a home network. The data and AI agent live on a desktop computer; a second computer (in a workout room) accesses the app via browser over the local network. No installation is needed on the second machine.

---

## Tech Stack

- Python 3.10+ (the desktop runs 3.14, Opalstack runs 3.12). Keep app code 3.9-compatible syntax-wise: `requirements.txt` still pins `anthropic==0.125.0` for Python < 3.10 via an environment marker, as a fallback for an old 3.9 virtualenv.
- Flask (web framework + Jinja2 templates)
- SQLite via SQLAlchemy ORM
- openpyxl (for spreadsheet export)
- Anthropic Python SDK (AI plan generation, progress review, and the in-workout trainer chat/check-ins)
- Plain HTML/CSS with minimal JavaScript (keep it simple and mobile-friendly — used on a tablet or laptop in the workout room)
- Bind server to `0.0.0.0` port `5000`

---

## Database Schema

Create the following SQLAlchemy models:

**UserProfile** — id, name, age, birthdate (nullable), sex, fitness_level (beginner/intermediate/advanced), goals (text), created_at, updated_at, ai_budget_per_workout (default $1.00, the trainer chat meter's budget), trainer_chattiness ("off"/"quiet"/"normal"/"chatty", default "normal"), trainer_style ("encouraging"/"tough_love"/"calm", default "encouraging"), prefill_suggestions (bool, default on: the workout page's suggested weight/reps; a checkbox on `/setup`), and its rules, also on `/setup` (Tim, 2026-12-13): prefill_max_rpe (7), prefill_weight_step (5), prefill_light_step (2.5, under 25 lbs), prefill_deload_pct (40); `prefill_rules()` reads them, `_parse_prefill_rules()` validates the form (`PREFILL_RULE_FIELDS`). When a birthdate is set it determines the age: read `profile.current_age` (never `profile.age` directly) wherever age is displayed or sent to the AI. `age` holds the manually entered age, or the last age computed from the birthdate, so profiles without a birthdate keep working.

**WorkoutPlan** — id, user_id, name, description, days_per_week, plan_json (stores the full structured plan as JSON), status ("active" / "inactive" / "pending"), created_at, notes, targets_json (what the plan's text prescribes per exercise and phase; see "Plan Targets"). `is_active` (bool) still exists in the table but is deprecated: filter and set plans by `status`, including in test fixtures.

**Exercise** — id, name, muscle_group, equipment, description

**PlannedWorkout** — id, plan_id, day_of_week (Mon/Tue/etc), workout_name, order_index

**PlannedExercise** — id, planned_workout_id, exercise_name, sets_prescribed, reps_prescribed (e.g. "8-12"), rest_seconds, notes

**WorkoutSession** — id, user_id, planned_workout_id (nullable), date, start_time, end_time, overall_feeling (1-5), session_notes, status ("completed"/"paused"), chat_key (links the workout's trainer chat)

**LoggedSet** — id, session_id, exercise_name, set_number, weight_lbs (nullable), reps_completed, weight_b/reps_b (nullable — second exercise's weight/reps when the set is part of a superset), rpe (1-10 with half steps 7.5/8.5/9.5, nullable; the dropdown's values are `RPE_CHOICES` in `app.py`, entered in a narrow text box (`input.rpe-input`, `inputmode="decimal"`) that shows only the number; focusing it opens the one shared pick list `#rpeMenu` (outside the form, 10 down to 1, each with its `RPE_DESCRIPTIONS` meaning, e.g. "7.5 · maybe 3 left"). Typing "7.5" works as typed (focus selects the old value, so typing replaces it); leaving the box snaps the value to the scale (`snapRpe()`, `commitRpeInput()`), and Enter in the box never submits the workout. Tim, 2026-12-11: a native `<select>` failed both ways (its type-ahead can't take "7.5", and it sizes itself to its longest label); posted values go through `parse_rpe()`, and templates show it with the `rpe` filter so 8.0 reads as 8; the model is `Float`, and existing SQLite `INTEGER` columns store the half steps as REAL without a migration), notes, rest_started_s (nullable: seconds on the workout timer when the set's rest clock was tapped, i.e. when the set ended). A `null` weight (as opposed to an explicit `0`) means a bodyweight exercise; volume calculations (`get_exercise_history()` in `app.py`) treat a null weight as a multiplier of 1, not 0, so bodyweight reps still count toward volume.

**AIReview** — id, user_id, created_at, review_text, suggestions_json, data_summary

**TrainerChatMessage** — id, user_id, chat_key, session_id (nullable), role ("user"/"assistant"), kind ("chat" or "checkin"), content, context (the text sent to Claude as the user turn: the live-status block ahead of a user message, or the whole check-in prompt), created_at. A workout's chat is keyed by `chat_key` (generated when the workout page renders; a resumed session reuses `WorkoutSession.chat_key`) until log/pause sets `session_id`. Deleting a session or account deletes its chat rows.

**AIUsage** — id, user_id, created_at, feature ("plan"/"review"/"chat"/"checkin"/"demo_search"/"targets"), model, input/output/cache_read/cache_write tokens, cost_usd (estimated from `ai.PRICES`), chat_key (nullable). One row per Claude call.

**ExerciseDemo** — id, user_id, exercise_name (unique per user), family (`exercise_family()`), source ("wger"/"url"/"none"), wger_id, url, title (wger's name, shown on Settings), updated_at. The user's form-demo choice for an exercise; see "Exercise Demos". Deleting an account deletes its demos.

**CoachEmail** — id, user_id, chat_key, to_address, subject, sent_at. One row per email the trainer chat sent (`send_email` tool); used for the daily cap. Deleting an account deletes them.

**AIJob** — id, user_id, feature ("plan"/"targets"), status ("running"/"done"/"error"), error, seen (its result has been flashed), created_at, finished_at. Tracks a slow Claude call running in a background thread (see `GET /generate-plan`). Deleting an account deletes its jobs.

---

## Pages & Routes

**`GET /`** — Home/dashboard. If no profile exists, redirect to `/setup`. Otherwise, top to bottom: the Next Up card (next workout, this week's days, last workout's notes, Start Workout; a paused workout's banner replaces it), four stats, key lifts, and a 12-week grid. All stats are computed on read by functions in app.py:
- **Week streak** (`get_week_streak()`): weeks (Mon–Sun) in a row with at least the active plan's `days_per_week` training days; several workouts on one day count once, and the week in progress adds to the streak once hit but never breaks it. The Calendar page uses it too. The old `UserProfile.current_streak`/`longest_streak` (3-day-gap rule, updated by `update_streak()`) are no longer shown.
- **Avg workout** (`get_workout_length_stats()`): `elapsed_seconds` of the last 10 completed workouts, skipping ones under 5 minutes, with the change against the 10 before.
- **Avg rest between sets** (`get_rest_stats()`): from the set-row clock taps (`LoggedSet.rest_started_s`) of the last 12 completed workouts that have taps, shown from the first one (the label says how many workouts it covers), with a sparkline of each workout's average rest (`trend`, `points`) and a dashed planned-rest line (`plan_points`) on one scale (Tim, 2026-12-02). Only consecutive set numbers of the same exercise pair up; rest = gap minus 3 s per rep logged (both exercises of a superset); gaps that go backwards, or rests over 6 minutes or over 3× the planned rest, are dropped. Planned rest is what the clock suggested: `planned_rests()` (the round rest for exercises the session toggled to Superset), cut by `phase_rest_seconds()` for the session's phase. Exercises in a plan superset are left out, since the gap between their sets holds the partner's set.
- **PRs · last 30 days** (`get_recent_prs()`): replaced the "Last session" tile (Tim, 2026-12-02: it repeated the Next Up card). Counts records in the last 30 days, one per exercise per workout: heavier than ever, or more reps at the heaviest weight (most reps for bodyweight), matched by `exercise_family()`; a first time isn't a record, and warm-up/cool-down exercises don't count. Names the latest.
- **Key lifts** (`get_key_lifts()`): up to 4 lifts with real history, matched across plans by `exercise_family()` (drops parentheticals, dash suffixes like "— TEMPO", "with pause" and punctuation; DB → dumbbell; plurals singular; words sorted), so "Incline Dumbbell Press (Stop at Upper Arms Parallel)" shares "Incline Dumbbell Press"'s history. `_key_lift_candidates()` order: this plan's signature lifts (each workout's first main exercise with 3+ sets, else its first) with 3+ workouts in the last 52 weeks; then earlier plans' signature lifts (3+ sets required, so a deload day's opener doesn't count), then any plan's other 3+ set lifts, each by workouts in the window; only if none qualify, this plan's lifts done once ("First workout", no trend). Weighted or not doesn't matter for picking (Tim, 2026-11-30: frequency picked Dead Bug and Side Plank; signature-only on a renamed plan showed only "First workout" tiles). Each tile is a weekly sparkline over the last 52 weeks: each week's value is the best `estimated_strength()` (Epley with reps in reserve, 10 − RPE, added to the reps) of that week and the 3 before it, so deloads and light variations don't read as lost strength; best reps for a bodyweight exercise. It shows the change since the first week and a dashed line where the week's best set changed name (a new variation). The tile and the history popup (`get_exercise_history()`) both use the family.
- **Strength trend** (`get_strength_trend()`): one weekly line, the average across the key lifts of each lift's percent change from its own first week (a lift's last value carries forward; it joins from its first week), with each lift's change listed beside it.
- **12-week grid** (`get_week_grid()`): one column per week, colored by phase via `_session_phase_colors()` (shared with the month calendar); the month view lives on `/calendar`.

**`GET/POST /setup`** — Profile setup form. Fields: name, birthdate (optional; when entered, the age field fills itself in and becomes read-only), age (required only without a birthdate; 10–120), sex (Male/Female/Other), fitness level (Beginner/Intermediate/Advanced), goals (free text area, e.g. "lose weight", "build muscle", "train for a 5K"). On submit, save profile and redirect to `/generate-plan`.

**`GET /generate-plan`** — Page that shows a "Generate My Workout Plan" button with a summary of the user's profile. When clicked, calls the Anthropic API with the user's profile and generates a structured multi-day workout plan. Display the generated plan for review. Include an "Activate This Plan" button and a "Regenerate" button.

**Plan generation runs in the background** (PR #48). A high-effort Opus call takes 6–7 minutes, longer than the Opalstack proxy waits before answering 504. So `POST /generate-plan/generate` records an `AIJob`, starts `_run_plan_job` with `_start_background()` (a daemon thread), and redirects at once:
- While the job runs, `/generate-plan` shows the loading overlay with the real elapsed time and polls `GET /generate-plan/status` (`none`/`running`/`done`/`error`) every 5 s. When the job ends it reloads, and the page flashes the result once.
- A second start while one is running is refused.
- A job still `running` after `AI_JOB_STALE_MINUTES` (20) was lost to a restart and is reported as failed.
- `_latest_ai_job()` re-reads the row (`populate_existing`) because the thread updates it from its own session.
- Tests set `AI_JOBS_INLINE` (in the `application` fixture), so jobs run inline. `TestBackgroundPlanGeneration` turns it off to test the real thread.
- The progress review (`/review`) still runs inside its request. If it starts hitting 504s, move it onto the same mechanism.

**`POST /generate-plan/confirm`** — Saves the generated plan to the database as the active plan.

**`GET /workout/today`** — Shows today's planned workout (based on day of week mapping to the active plan). Lists all planned exercises with their prescribed sets/reps. For each exercise, render a logging table with rows for each set: columns are Set #, Weight (lbs), Reps, RPE (optional), Notes. Each exercise heading has an info-icon ("ⓘ") button that opens a popup chart (total volume + avg RPE per past session) — see "Exercise History Popup Chart" below. Include a session notes field and overall feeling rating. Submit button saves the session. A "Coach" button opens the trainer chat panel (see "Trainer Chat" below). **Rest timers:** the sticky timer card has presets 0:30, 0:45, 1:00, 1:15, 1:30, 2:00 and Stop, in one row (two rows of four under 600px wide). Each set row ends with a clock button (`rest_clock` macro, `startSetRest()`, `clockRestSeconds()`, which the trainer's long-rest check also uses) that starts the suggested rest from `planned_rests()` in `app.py` (Tim, 2026-12-02), picked per set row at tap time by `clockRestSeconds()`, which the trainer's long-rest check also uses (on the last logged row): warm-up and cool-down exercises use a rest in their notes (`rest_from_text()`, e.g. "Rest 30 s between rounds", "Rest: 45 s", "Rest :30", "45 s rest", "45-second rest", "30 s between rounds", "30 s break", "Recover 30 s", "Pause 30 s between sides" (a pause without "between" is a tempo pause); a range such as "Rest 30-45 s" uses its upper end), else their own `rest_seconds` (the "Rest: 30s" the page shows; Tim, 2026-12-15), else a 15 s transition (`TRANSITION_REST_SECONDS`); other main exercises keep `rest_seconds` (90 s when none). **Supersets** follow Tim's rule "Set A1 - 15s - B1 - 15s - A2 - 15s - B2 - Plan rest": a pair is written in the plan's notes (A1/A2, B1/B2 labels, or an unlabelled "go straight into" with the next exercise; the block gets `data-superset-group`), or a block toggled to Superset is a superset of one. Each clock carries `data-rest-round` and `data-rest-final`; at tap time the clock gives 15 s if a later exercise of the pair still has this set number, the round rest if any member has another set, and the final rest after the pair's last set. Both are the plan rest (the last exercise's `rest_seconds`, else its partner's), so it runs after every pair (Tim, 2026-12-13); without one, rounds get 15 s and the final rest 90 s. Rows are counted when tapped, so "+ Add Set" rows count. A rest in either exercise's notes ("Rest 75 s after the pair") is used for both round and final. Rests inside a set ("hit failure, rest 15 sec", rest-pause) don't count. `phase_rest_seconds()` then cuts it by about a third (rounded to 15 s, at least 30 s, never longer) when the phase dropdown is on a `phase_type: "recovery"` phase, so 90 s becomes 60 s. **"+ Add Exercise"** (below the main exercises) adds an exercise that isn't in the plan: a name with suggestions from `/api/plan/exercise-library`, and a set count. The block is cloned from `#addedExerciseTemplate`, rendered by the `added_exercise_block` macro, into `#addedExercises`. It carries `data-added="true"` and gets "last time" rows from `GET /api/workout/last-performance?name=`. **Rest recording:** the clock also writes the workout-timer second (`Date.now() - sessionStart`, so pauses don't count) into the row's hidden `rest_at` input, saved as `LoggedSet.rest_started_s`; a second tap replaces the first, and a row added with "+ Add Set" starts empty. Every set row must post exactly one `rest_at`, since the server pairs the list with `exercise_name` by index (and ignores it when the counts differ). A name already on the page is refused, since sets are saved by exercise name. Added exercises come back on resume (logged names not in the planned workout → `added_exercises`), in the autosave draft (`added: true` → `addExerciseBlock()`), and in the trainer's live snapshot as "(added during this workout)".

**Suggested weight and reps (prefill, Tim 2026-12-13):** each set row's weight/reps boxes show a suggestion as a blue italic *placeholder* (`input.prefill`, token `--prefill-text`), never a value, so an unconfirmed suggestion isn't posted, autosaved, sent to the trainer or counted by check-ins. Tapping the row's clock (`acceptPrefill()`) or typing its reps copies the suggestions into the empty boxes in the normal font (hidden Superset B columns excepted); the Log Workout prompt says how many sets still show only a suggestion. `get_prefill_suggestions()` / `suggest_sets()` in `app.py` build them from the last completed workout outside a recovery phase by double progression: one more rep per set if its RPE was below the target, up to the top of the plan's rep range; once every set reached the top at the target or less (no RPE logged counts as easy), add weight. **The target RPE depends on the phase** (Tim, 2026-12-18): `target_rpe()` reads, best first, the exercise notes' RPE for this phase ("Build: RPE 7-8 / Peak: RPE 8-9"; notes naming other phases are ignored), the phase description's ("at RPE 6-7"), then a note's RPE that names no phase (`rpe_from_text()`: "RPE 8", "RPE 6-7", "2-3 reps in reserve"); a set at or above the target's top keeps its reps. Without a target, the profile's rules: weight at the add-weight RPE or less (default `PROGRESSION_MAX_RPE` 7), a rep below that + 1. The trainer prompt shows each main exercise's target (`target_rpe(..., own_phase=True)`, so a recovery week uses its own RPE). When weight goes up it is by `weight_step()` (the profile's steps, default 2.5 lbs under 25, else 5), back at the bottom of the range; bodyweight keeps adding reps. Reps written per phase ("Foundation: 12-15 / Build: 10-12 / Peak: 8-10") use the selected phase's range (`phase_reps()`; a recovery phase uses the training phase before it). Past workouts whose sets for the exercise were all saved empty are skipped. Warm-up/cool-down repeat last time. An exercise with no history gets `plan_suggestion()`: the bottom of the plan's rep range (or its fixed reps) and no weight (Tim, 2026-12-13); nothing when the prescription has no number. A recovery phase in the dropdown switches to the "recovery" suggestion: last time's reps at the weight cut by `recovery_cut()` (the % in the phase description, else the profile's deload cut, default 40%). `/api/workout/last-performance` returns `prefill` for added exercises.

**`POST /workout/log`** — Receives the form submission from today's workout page. Saves WorkoutSession and all LoggedSets to the database. Redirects to a simple "Great work!" confirmation page showing a summary of what was logged.

**`GET /history`** — Table of all past WorkoutSessions, sorted newest first. Each row shows date, workout name, exercises count, overall feeling. Clicking a row goes to `/history/<session_id>`.

**`GET /history/<session_id>`** — Detail view of a single session, visible only to the session's owner (anyone else is redirected to `/history`; no profile redirects to `/setup`). Shows all logged sets grouped by exercise, session notes, feeling rating, the trainer chat transcript (check-ins marked), and any AI review notes associated with that timeframe. Each exercise heading also has the same info-icon popup chart as `/workout/today` (see "Exercise History Popup Chart" below).

**`GET /review`** — AI Progress Review page. Shows the last review if one exists (with date and what it covered, e.g. "Last 3 months · 14 sessions"). A range selector picks which completed sessions to review: **Last 1 month** (30 days) or **Last 3 months** (90 days), both spanning all plans with each session tagged with its plan name, or **Entire plan** (the default: all sessions in the active plan). Ranges are defined in `REVIEW_RANGES` in `app.py`. "Generate New Review" shows the shared loading overlay while the Anthropic API call runs, then saves the review (the range goes in `AIReview.data_summary`) and displays it with sections for: what's going well, what to watch, and suggested plan adjustments.

### Plan Targets

**Rule (Tim, 2026-12-22):** "The set lines and the coach should follow the plan at all times, including the phase notes, the exercise notes and cues, the rest times in the set notes, and # of sets in the phase notes ... Only fall back to profile or guess if ALL of that is missing." So the workout page, the rest clock and the coach must never work out sets, reps, weight, RPE or rest on their own: they use `workout_targets()` / `exercise_targets()` in `app.py`. Where older sections here describe `target_rpe()`, `recovery_cut()` or `phase_reps()`, those text searches now apply only to exercises that haven't been read.

- **Reading:** `ai.read_plan_targets()` (`MODEL_TARGETS`) reads the phase descriptions, notes and form cues once per plan, in the background (`AIJob` feature "targets"). `plan_targets.clean_reading()` drops any value out of range or whose quoted source isn't in the plan, and it's saved in `WorkoutPlan.targets_json` with a fingerprint per exercise. `ensure_plan_targets()` runs on activating a plan and on opening the Plan or workout page, and reads only exercises that are unread or edited since. After a failure it waits `TARGETS_RETRY_HOURS` unless the Plan page's "Read the plan again" is pressed. It does nothing under `TESTING` unless `PLAN_TARGETS_AUTO` is set.
- **Which text wins,** per value (`plan_targets.planned_values()`): the exercise's text for this phase (or week), the phase description, the exercise's general text, the standard sets/reps/rest fields, then the profile or a default. An `rpe_cap` ("RPE 7 maximum") always limits the target; when it is the only RPE given, `rpe_is_limit` makes the page and coach call it a limit ("RPE 7 at most"), not a target. `_planned_reps()`: a phase's group rule ("Accessories: 2 x 12-15") doesn't replace standard reps counted another way ("8 per side", "30 s"), and "per side" is kept when a note shortens it to "1x8". A set range such as "1-2 sets" keeps the standard count when it's inside the range.
- **Recovery load** is a share of the last workout outside a recovery phase: the exercise's own percentage, else the phase description's (`recovery_cut()` reads both "by 40%" and "to 80-85%"), else the profile's deload cut. Timed holds, and exercises the plan keeps as normal, get no weight cut. Reps are the plan's for that phase.
- **Ramp sets** in the notes get their own rows ahead of the working sets, labelled R1, R2 (`data-ramp`; saved `set_number` still counts every row). Weights are the plan's share of today's working weight; `_split_ramp()` keeps last time's ramp sets out of the working-set suggestions.
- **Rest:** a rest in the notes counts for every exercise. A rest the plan gives for this phase runs as written; otherwise a recovery phase keeps the default one-third cut (Tim, 2026-12-22: "If the plan says nothing, use the default rules").
- **Page:** `page_targets()` sends every phase's targets as `PHASE_TARGETS`. `applyPhaseTargets(true)` runs when the phase dropdown changes and adds or removes set rows, never one with something entered. The Plan page lists each phase's targets with the words they came from ("By phase").

### Trainer Chat

`templates/_trainer_chat.html` (included by `workout_today.html`) is the in-workout chat: a "Coach" button opens a panel with quick replies and a usage meter (this workout's estimated cost vs `ai_budget_per_workout`). Each message posts JSON to `POST /api/workout/chat` with a snapshot of every set row and the timers; `ai.format_live_snapshot()` turns it into the `[Live workout status]` block. History is replayed append-only (user turns rebuilt from `content` + `context`) so the prompt cache stays valid; never edit or drop earlier turns. **The trainer must know the plan phase:** chat and check-in requests send the workout page's phase dropdown (`coachPhaseName()`), and `build_trainer_context()` / `_trainer_phase()` add that phase (or the current one from `get_plan_position()`) with its `plan_json` instructions. `ai._phase_prompt()` states it ahead of the planned exercises and says the phase's instructions override the standard prescriptions, so a recovery week's "2 sets at 40% lighter" wins over the exercises' normal 3 sets. Anything else that changes what today's workout should be must also reach this prompt. **Supersets (Tim, 2026-12-18):** `plan_supersets()` (the rest clock's `planned_rests()` pairing) goes in the context as `supersets`; the system prompt spells out each pair's order (A set 1, B set 1, rest, A set 2), the status block adds "Superset in progress … next is B set 1", and moving between partners never counts as `skipped_sets` (page: `sameSuperset` via `data-superset-group`; server: `_checkin_moment(..., supersets)`). The transcript shows on `/history/<id>`. **Timing (Tim, 2026-12-13):** the snapshot sends each exercise's `section` (warmup/main/cooldown) and each set's `rest_at`. `ai.workout_timing()` turns the taps into section lengths and the rest after each set: the gap to the next tap minus the next set's work (3 s per rep, both exercises of a superset), since a tap gap holds a set as well as rest. The status header splits warm-up and main workout time, the history tools give `main_minutes` and each set's rest, and the system prompt says a session-length target (e.g. 45 min) covers the main workout only. The long-rest check-in counts from the last clock tap and sends a `work_allowance` (the last set's reps × 3 s, 15–120 s) that the server takes off before comparing with the threshold.

**History lookups:** the trainer can read the user's workout log through three read-only Claude tools in `coach_tools.py` (`list_past_workouts`, `get_workout_details`, `get_exercise_history`), e.g. to answer "What time of day was my previous pull workout?". Each is a fixed ORM query filtered to the logged-in user, never raw SQL, and leaves out the workout in progress (the session whose `chat_key` matches). Times are stored as naive UTC, so chat and check-in requests send the browser's IANA zone (`coachTimeZone()`) and the tools convert with `zoneinfo` (an unknown zone falls back to UTC; `tzdata` is a Windows-only requirement). Routes build the tools with `_history_tools()` and pass them as `history=` to `ai.chat_with_trainer()` / `ai.trainer_checkin()`. `ai._send()` runs the loop:
- Up to `MAX_TOOL_ROUNDS` lookups per message.
- The assistant content is replayed unchanged, thinking blocks included.
- Every round is recorded through `on_usage`.
- A tool's `ValueError` goes back to Claude as an `is_error` result.

**Email (Tim, 2026-12-16):** a fourth tool, `send_email` (subject, body), emails the user when they ask ("Send me a message about ..."). It goes only to the account's own address (`Account.email`, and only when `email_claimed`), only from the chat: `_history_tools(..., can_email=True)` in `api_workout_chat`; check-ins get the tool (same cache) but it refuses. One email per message, `EMAILS_PER_DAY` (10) a day, counted in `CoachEmail`; a footer says the coach sent it. `mailer.py` sends over SMTP when `.env` has `SMTP_HOST` and a sender (`SMTP_PORT` 587 STARTTLS / 465 SSL, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`); otherwise through the server's `sendmail -t` (`find_sendmail()`: `SENDMAIL_PATH`, `off` to disable, else `/usr/local/bin/sendmail` etc.). Opalstack needs no setup (Tim, 2026-12-16: "too much setup"): its sendmail delivered a test to Tim's Gmail inbox from `tescher@opal20.opalstack.com`. With neither, the tool says email isn't set up. Tests patch `mailer.smtplib.SMTP` (the `smtp` fixture) or `mailer.subprocess.run`; `no_mail` turns both off. Chat and check-ins must send the same `coach_tools.TOOL_DEFINITIONS`, since tools come first in the shared prompt cache. Only the final reply is stored, so the replayed history is unchanged. Under the text box, **Voice input** (browser `SpeechRecognition`: Chrome/Edge/Safari only, and only in a secure context, so `http://` LAN access needs the Chrome flag in README §8) and **Speak replies** (`speechSynthesis`, any browser) are per-device checkboxes stored in `localStorage`. The `Permissions-Policy` header must keep `microphone=(self)`. **iPad/iPhone Safari:** every iOS browser uses Safari's engine but only Safari offers speech-to-text, and there is no insecure-origin flag, so voice input needs Safari on the https site. Safari only plays speech/sound that a tap started, so `unlockCoachAudio()` spends the first tap on a silent utterance and resuming the one shared `AudioContext` (`coachAudioContext()`); never create a new `AudioContext` per sound, and don't `cancel()` speech unless something is playing (Safari drops an utterance queued right after `cancel()`). `fitCoachAboveKeyboard()` keeps the panel above the on-screen keyboard via `visualViewport` while the chat box has focus.

**Form first (Tim, 2026-12-28):** "The coach needs to spend more time giving form tips and less time repeating what is already on the screen (number of reps, next exercise, etc.)." The system prompt makes form coaching the main job (one specific cue, beyond the plan's form cues, which the page also shows, and never claiming to have seen a set) and lists what's on the screen so the coach doesn't say it unprompted. Numbers are for when they ask or for recommending a change. Check-ins are form tips for the set that's coming: `ai.up_next()` works it out from the snapshot (superset order included) and it goes in the prompt as "Up next". Don't add a check-in moment for something the screen already shows; halfway, last exercise and first set of the day were removed for that. The first set of an exercise (`form`) and a finished exercise are moments only when a main exercise is next, so tips aren't spent on warm-ups.

**Check-ins:** the trainer also speaks up unprompted. The page's JS notices moments (a set logged, with flags like `exercise_done`/`high_rpe`/`rep_drop`/`skipped_sets`; a long rest; no sets yet) and posts them to `POST /api/workout/checkin`. The server decides: `CHECKIN_LEVELS` in `app.py` (Off/Quiet/Normal/Chatty: allowed moments, minimum gap, long-rest and idle thresholds) filters them, `classify_set()` spots personal records (which skip the gap) and beating last time, the per-workout budget stops them, and `ai.trainer_checkin()` may answer `PASS` to stay quiet. A check-in is a `TrainerChatMessage` with `kind="checkin"` whose `context` is the prompt, replayed as a user turn before the reply. The page waits 5 s after reps are entered (so RPE can be filled in) before reporting a set. A delivered check-in (`deliverCoachCheckin()`) plays the **check-in chime** (`playCoachChime()`: two soft rising sine tones, 660 Hz then 880 Hz, under half a second, distinct from the rest timer's three square-wave beeps), then shows in the chat with an amber "Check-in" label, or in a bubble above the Coach button when the panel is minimized, and is read aloud if Speak replies is on. Chat replies get no chime. The chime has no separate on/off; only check-ins Off silences it. The chattiness slider and coaching style (`ai.COACH_STYLES`: Encouraging / Tough love / Calm & technical, used in the system prompt for chat and check-ins) live in the panel's ⚙ strip and save to `UserProfile.trainer_chattiness` / `trainer_style` via `POST /api/trainer/settings`. The panel can be dragged by its header; minimizing resets it to the default corner.

### Workout Autosave

`templates/_workout_autosave.html` is included at the end of `workout_today.html`, after its scripts. It keeps the unsaved workout in `localStorage` under `fitlocal.workoutDraft.<profile id>` (`draft_key` in the template context):
- **What's saved:** set values (including the rest-clock taps), added and removed sets and exercises, supersets, notes, feeling, phase, the session start time and the chat key.
- **When:** on every change, when the page is hidden (`visibilitychange` / `pagehide`, since iPad Safari has no "leave page?" prompt), and every 15 s.
- **Restoring:** a matching draft (same planned workout and resumed session, under 12 hours old) is restored on load. A "Restored your unsaved entries" banner offers Discard. Restored sets are marked as already logged, so they don't trigger check-ins. The chat comes back via `GET /api/workout/chat?key=` (`loadCoachTranscript()`).
- **Clearing:** only after the server has actually saved the workout. `workout_log` and `workout_pause` set `session["clear_workout_draft"]`, and `base.html` pops it and clears the draft on the next page rendered. A failed submit, such as the server being down, keeps the draft.

When adding a field to the workout form, add it to the draft (`WORKOUT_DRAFT.fields` or `setFields`).

### Loading Overlay

`templates/_loading_overlay.html` is the shared full-screen progress overlay (spinner and elapsed-time counter) for slow AI requests, used by `generate_plan.html` and `review.html`. Include it with `{% with overlay_title=..., overlay_message=... %}{% include "_loading_overlay.html" %}{% endwith %}` and add `onsubmit="showLoading(this)"` to the form; that also disables the form's submit buttons to prevent a double submit. `showLoading(null, seconds)` shows it for a background job that has already been running that long. Don't copy the overlay into individual pages.

**`GET /export`** — Generates and downloads an XLSX spreadsheet of the full workout log. Columns: Date, Workout Name, Exercise, Set, Weight, Reps, RPE, Notes.

**`GET /plan`** — View the current active plan in full. Shows each workout day and its exercises with prescribed sets/reps/rest.

**`GET /settings`** — Links to edit profile, generate a new plan, and view app info. Also shows this month's estimated AI spend per feature and the trainer chat budget per workout (`POST /settings/ai-budget`, $0.05–$50).

### Exercise Demos

Each exercise heading on `/workout/today` (planned and added) has a **Demo** button after the ⓘ (`demo_button` macro): "Demo" when one is set, a dashed "+ Demo" to pick one, hidden after "None". It opens `templates/_exercise_demo.html`, whose logic is `static/exercise_demo.js`:
- **The browser loads wger.de, never the server** (Tim, 2026-12-13: wger.de is blocked from Claude's cloud and may be from Opalstack). The CSP allows `connect-src https://wger.de` and `https:` images/media. The viewer reads `GET https://wger.de/api/v2/exerciseinfo/<id>/` and shows videos first, then pictures, with thumbnails to switch and a credit line (author or "wger.de contributors", the CC license, a link to the wger page); the media is CC-BY-SA, so keep the credit.
- **Picker:** two tabs over one search box pre-filled with the exercise name (parentheticals dropped); the last tab used is remembered per device (`fitlocal.demoSearchMode`). **wger.de** searches as you type over a catalog of the wger exercises that have a picture or video, built from three bulk API calls and cached in `localStorage` (`fitlocal.wgerCatalog.v1`, a week). `normalizeName()` evens out wording (pull-down/pulldown, DB/dumbbell, plurals), and variation words (light, seated, dumbbell…) count less. Tap a result to preview it, then "Use this". **Web videos** (Tim, 2026-12-16) runs only on Search/Enter, since each search is a paid Claude call: `POST /api/exercise/demo/search` → `ai.find_demo_videos()` (`MODEL_DEMO_SEARCH`, low effort, the `web_search` server tool limited to youtube.com and vimeo.com, `pause_turn` resumed) → `demos.web_results()`, which keeps Claude's picks that are a single playable video the search actually returned (made-up links are dropped; an unreadable reply falls back to the search results). Recorded as `demo_search` usage; `ai.estimate_cost()` adds `WEB_SEARCH_PRICE` per search; the reply's `cost_usd` is shown. Results are cached per device (`fitlocal.demoWebSearch.v1`, 30 days), so retyping a query shows them without a new search. A chosen web result is saved as a `url` demo with its title. Also "Use a video link or my own picture" and "No demo for this exercise". A link plays inside the box when it is a single video on YouTube (watch, youtu.be, Shorts, embed and live links; `t=`/`start=` kept; `demos.youtube_video()`), Vimeo (`vimeo_video()`: id, unlisted hash, `#t=`), TikTok (`tiktok.com/@name/video/<id>`; vm.tiktok.com short links are refused since they need a redirect) or Instagram (`/p/`, `/reel/`, `/tv/`) (`social_video()`), each in its site's embedded player (`video_link()`; the CSP's `frame-src` lists exactly those four player hosts); any other page on those sites is refused. Otherwise it is a direct image or video file URL (http/https only); a web page saved by mistake shows "can't play inside the box". Removing the iframe is the only way to stop an embedded player, so `stopMedia()` does that.
- **Server** (`demos.py`): `GET/POST /api/exercise/demo` (POST `source` wger/url/none/reset). A name's demo is the user's choice for that exact name, else their latest choice for its `exercise_family()`, else `WGER_SEED` (good matches hand-checked against wger) by name, then by family. The page gets `exercise_demos` (`demos.demo_map()`) as `window.EXERCISE_DEMOS`. Settings lists saved choices with Reset (`POST /settings/exercise-demos/<id>/reset`).
- The older CSV-imported `ExerciseLibrary.video_url` "Watch form video" link under Form Cues still works.

### Exercise History Popup Chart

Powered by `GET /api/exercise/history?name=<exercise>` → `get_exercise_history()` in `app.py`, which returns every completed session containing that exercise (oldest first) with computed total volume and average RPE. The modal markup and all chart/rendering JS (SVG line chart, hover tooltip, "View as table" toggle) live in a single shared partial, `templates/_exercise_history_modal.html`, included via `{% include %}` by both `workout_today.html` and `session_detail.html` — do not duplicate this JS per page; add the info-icon button and the include to any new page that needs it.

---

## AI Integration Details

Use the `anthropic` Python SDK (1.x). Read the API key from an environment variable `ANTHROPIC_API_KEY`. Each feature's model is a constant at the top of `ai.py` (`MODEL_PLAN` and `MODEL_REVIEW` are `claude-opus-5-5` at high effort; `MODEL_CHAT` and `MODEL_CHECKIN` are `claude-sonnet-5-5` at low effort, kept the same so chat and check-ins share one prompt cache; `MODEL_TARGETS` is `claude-opus-5-5` at medium effort; `MODEL_DEMO_SEARCH` is `claude-opus-5-5` at low effort with web search); never hardcode a model ID elsewhere. Every Claude call takes an `on_usage` callback: routes pass `record_ai_usage(profile.id, "<feature>")` from `app.py` so the call lands in `AIUsage`, and `ai.PRICES` must list any model you add. Send requests through `_send()` / `_ask_claude()` in `ai.py`, which stream, set `output_config.effort`, enable server-side refusal fallbacks (`fallbacks="default"`), and read the reply from the text blocks. The 5.5 models always think first, so never read `content[0]`, and never pass `temperature`/`top_p`/`top_k` (they return a 400). A refusal raises `ai.AIRefusalError`.

### Plan Generation Prompt

Send a prompt structured like this (fill in real values from the profile):

```
You are a certified personal trainer. Create a detailed workout plan for the following person:
Age: {age}, Sex: {sex}, Fitness Level: {fitness_level}, Goals: {goals}.

Return a JSON object with this structure:
{
  "plan_name": string,
  "description": string,
  "days_per_week": int,
  "workouts": [
    {
      "day": "Monday",
      "name": string,
      "exercises": [
        {
          "name": string,
          "sets": int,
          "reps": string,
          "rest_seconds": int,
          "notes": string
        }
      ]
    }
  ]
}

Return only valid JSON, no commentary.
```

### Progress Review Prompt

Send the completed sessions for the selected review range (see `GET /review`), formatted as a structured summary, with each session tagged with its plan name. The prompt names the range and the current plan. Ask Claude to: identify strength trends, flag any plateaus or concerning patterns, note themes from session comments, and suggest 3-5 specific adjustments to the workout plan. Return the review as JSON with keys: `whats_working`, `watch_out_for`, `suggestions`, `overall_assessment`.

---

## UI & UX Requirements

- Mobile-friendly and tablet-friendly layout (large tap targets, readable fonts)
- Simple, clean design — no heavy CSS frameworks needed, but use a clean base stylesheet
- Navigation bar on every page with links to: Home, Today's Workout, History, Review, Plan, Settings
- Flash messages for success/error feedback
- The workout logging page should be especially clean — this will be used mid-workout, so minimize clutter and make the form easy to fill out quickly
- All forms should use POST with CSRF-safe patterns
- **Dark mode:** every color comes from a token in `static/style.css`: the light set on `:root`, and the same tokens redefined under `@media (prefers-color-scheme: dark)` (guarded by `:root:not([data-theme="light"])`) and `:root[data-theme="dark"]`. Keep those two dark blocks identical and give any new color token a dark value. Never write a literal color in a template or outside the token blocks (`TestDarkMode` enforces it); in SVG built by JS, set `el.style.fill`/`stroke` to a `var(--…)`, since presentation attributes don't resolve variables. The theme (System/Light/Dark) is per device in `localStorage` `fitlocal.theme`, applied by a script in `base.html`'s `<head>` before the stylesheet; Settings has the three-way choice and the nav has a light/dark toggle.
- `DateTime` columns (`created_at`, `start_time`, etc.) are stored as naive UTC. Display them with the `local_time` template filter (`{{ x.created_at | local_time }}` or `| local_time('date')`), never with `.strftime` directly, so `base.html` shows them in the viewer's timezone. Plain `Date` columns (e.g. `WorkoutSession.date`, `start_date`) are already local dates and are fine with `strftime`.

---

## Project Structure

```
fitlocal/
├── app.py               # Flask app, routes
├── models.py            # SQLAlchemy models
├── ai.py                # Anthropic API calls
├── coach_tools.py       # trainer chat tools: read-only workout history lookups, send_email
├── mailer.py            # SMTP email (coach's send_email), settings from .env
├── demos.py             # exercise form demos: wger seed matches, saved choices
├── plan_targets.py      # what the plan's text prescribes per exercise and phase: checks, storage, lookup
├── exercise_names.py    # exercise_family(): matches renamed variants of an exercise
├── export.py            # XLSX export logic
├── requirements.txt
├── .env.example         # Shows ANTHROPIC_API_KEY=your_key_here
├── README.md            # Setup and network access instructions
├── templates/
│   ├── base.html
│   ├── index.html
│   ├── setup.html
│   ├── generate_plan.html
│   ├── workout_today.html
│   ├── workout_done.html
│   ├── history.html
│   ├── session_detail.html
│   ├── _exercise_history_modal.html  # shared popup chart, included by workout_today.html + session_detail.html
│   ├── _loading_overlay.html         # shared AI progress overlay, included by generate_plan.html + review.html
│   ├── _trainer_chat.html            # in-workout trainer chat panel + usage meter, included by workout_today.html
│   ├── _workout_autosave.html        # browser autosave/restore of the unsaved workout, included by workout_today.html
│   ├── _exercise_demo.html           # exercise form demo viewer/picker, included by workout_today.html
│   ├── review.html
│   ├── plan.html
│   ├── export.html
│   └── settings.html
└── static/
    ├── style.css
    └── exercise_demo.js # demo viewer/picker: wger API, search, own links
```

---

## README Must Include

1. How to install dependencies (`pip install -r requirements.txt`)
2. How to set the `ANTHROPIC_API_KEY` environment variable
3. How to initialize the database
4. How to run the app (`python app.py`)
5. How to find your desktop's local IP address (Windows: `ipconfig`, Linux/Mac: `ip addr` or `ifconfig`)
6. How to access from another device on the network (`http://<your-ip>:5000`)
7. How to set it up to run on startup — instructions for both Windows Task Scheduler and Linux systemd

---

## Development & Testing

- **Two test suites; run them separately.** `python -m pytest tests.py` (pytest) and `python test_app.py` (a standalone smoke-test script). Collecting both in one pytest run fails with `UNIQUE constraint failed: account.email`. New tests go in `tests.py`.
- **Tests must never touch `instance/fitlocal.db`.** Importing `app` runs its startup code (create tables, add columns, `migrate.migrate()`) against `DATABASE_URL`, so any test file must set `os.environ["DATABASE_URL"]` (e.g. `sqlite:///:memory:`) *before* `import app`. `TestDatabaseIsolation` in `tests.py` enforces this.
- **Schema changes:** `db.create_all()` doesn't alter existing tables. Add each new column to the startup migration block near the top of `app.py` (it uses the configured engine), mirroring the existing `ALTER TABLE ... ADD COLUMN` checks. `migrate.py` is the older migration script; the app runs it on startup against the configured SQLite file, and `python migrate.py` migrates `instance/fitlocal.db`.
- **AI calls are always mocked in tests.** Patch `ai.get_client` with `_mock_ai_client()` from `tests.py` and read the request with `_ai_call_kwargs()`, or patch `ai.generate_*` at route level.
- **Previews:** run a second copy with `DATABASE_URL=sqlite:///_preview.db PORT=5050 python app.py`. It lands in `instance/`, which is git-ignored; delete it afterwards. Previews never make real Claude calls: to exercise AI features, run the app from a launcher script (kept outside the repo) that sets `DATABASE_URL`, replaces `ai.get_client` with a fake client whose `beta.messages.stream(...)` returns canned text and a `usage` object, seeds a user and plan, adds a preview-only route that calls `login_user()` (so no password is typed), and then calls `app.run(port=5050)`.

---

## Deployment (Opalstack)

Production runs on Opalstack (`opal20.opalstack.com`, https at `fitlocal.tescher.opalstacked.com`), behind nginx (`ProxyFix` in `app.py`). The owner deploys by pulling there manually.

- Layout: `~/apps/fitlocal/myapp` is the git checkout (with `.env` holding `ANTHROPIC_API_KEY`, and the DB at `myapp/instance/fitlocal.db`). `~/apps/fitlocal/env` is the virtualenv (Python 3.12) that `~/apps/fitlocal/start.sh` activates before running gunicorn with `gunicorn.conf.py` on `127.0.0.1:14758`. The log is `~/logs/apps/fitlocal/gunicorn.log`.
- **Memory limit:** the account's plan allowed **512 MB RAM for all its apps together** (an upgrade to the 1 GB Single Stack was requested on 2026-10-21; check the plan before relying on either number) (FitLocal, zoningwiki, community-updates, and so on). Going over makes Opalstack's quota monitor kill **every** process on the account with no log line; cron restarts them within 10 minutes. Each FitLocal gunicorn worker is ~110 MB, so `gunicorn.conf.py` runs **one worker with 4 threads** (override with `WEB_CONCURRENCY` / `GUNICORN_THREADS` only on a bigger plan). Don't add a memory-hungry dependency or a second process without checking the total (`ps -u tescher -o rss=,args=`).
- Install dependencies with `~/apps/fitlocal/env/bin/pip install -r ~/apps/fitlocal/myapp/requirements.txt`. Plain `pip` there is the system Python 3.9 and installs into `~/.local`, which the app's virtualenv can't see.
- **Keep-alive and restarts (changed 2026-10-21; old versions kept as `*.bak-20261021`):**
  - Cron runs `~/apps/fitlocal/start.sh` **every minute** (plus `@reboot`).
  - `start.sh` exits quietly if FitLocal's gunicorn is already running, so after a kill FitLocal is back within a minute. Before, the cron ran every 10 minutes and logged "Connection in use" on every run.
  - `stop.sh` stops gunicorn and waits until it has exited.
  - **To restart after a pull, run `~/apps/fitlocal/stop.sh` and let cron start it within a minute.** Running `start.sh` in a terminal keeps gunicorn attached to that terminal.
  - **To keep FitLocal stopped,** comment out its crontab line first.
  - Both scripts find gunicorn with a pattern anchored to the start of the command line (`^…/env/bin/python… …/env/bin/gunicorn app:app`). An unanchored `pkill -f "gunicorn app:app"` also kills any shell command that merely mentions that text.
- Schema changes apply on restart via the startup migration; there is no separate migrate step.
- Newer Pythons (3.10, 3.12–3.15) are in `/usr/local/bin`. To move to one, stop the app, rename `env`, create the new virtualenv at the same path (virtualenv scripts hardcode their own path, so build it in place), install, and start.
- The workout-room machine is a Linux laptop using Google Chrome. Voice input works over the https Opalstack URL; on the LAN (`http://<desktop-ip>:5000`) it needs the Chrome flag in README §8.

---

## Networking Notes

- Flask must bind to `0.0.0.0` (not `localhost`) to accept connections from other devices on the network
- The desktop's firewall must allow inbound connections on port 5000
- Consider setting a static local IP on the desktop so the workout room bookmark never breaks
- The workout room machine needs only a browser — no Python or app installation required

---

## Build Instructions for Claude Code

Build the complete project. Make sure:
- All routes are connected and functional
- All templates extend `base.html`
- The database initializes automatically on first run
- The `.env.example` file is present
- The `requirements.txt` is complete and accurate
- The app is fully usable after following the README steps
