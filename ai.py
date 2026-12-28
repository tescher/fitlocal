import json
import logging
import os
import re
import anthropic

logger = logging.getLogger(__name__)

MODEL_PLAN = "claude-opus-5-5"
MODEL_REVIEW = "claude-opus-5-5"
MODEL_CHAT = "claude-sonnet-5-5"
MODEL_CHECKIN = "claude-sonnet-5-5"  # same model as chat so both share one prompt cache
MODEL_TARGETS = "claude-opus-5-5"  # reads a plan's text into targets per exercise and phase
MODEL_DEMO_SEARCH = "claude-opus-5-5"  # web search for exercise demo videos, at low effort

# Server-side refusal fallback: if a safety classifier declines a request, the
# API re-runs it on Anthropic's recommended fallback model in the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens: (input, output, cache read, 5-minute cache write).
# List prices as of 2026-10; update when Anthropic's pricing page changes.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.20, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),  # a possible refusal fallback
}
_UNKNOWN_MODEL_PRICE = PRICES["claude-opus-4-8"]  # err on the high side
WEB_SEARCH_PRICE = 0.01  # USD per web search ($10 per 1,000), on top of tokens


class AIRefusalError(Exception):
    """Claude declined the request (stop_reason "refusal")."""


def get_client():
    return anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))


def estimate_cost(model, usage):
    """Estimated USD cost of one response from its usage block.

    input_tokens counts only uncached input; thinking is billed as output.
    """
    price_in, price_out, price_cache_read, price_cache_write = PRICES.get(model, _UNKNOWN_MODEL_PRICE)
    searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0)
    if not isinstance(searches, int):
        searches = 0
    return (
        (usage.input_tokens or 0) * price_in
        + (usage.output_tokens or 0) * price_out
        + (usage.cache_read_input_tokens or 0) * price_cache_read
        + (usage.cache_creation_input_tokens or 0) * price_cache_write
    ) / 1_000_000 + searches * WEB_SEARCH_PRICE


MAX_TOOL_ROUNDS = 3  # history lookups per chat turn before Claude must answer
_TOOL_LIMIT_NOTE = ("Lookup limit reached for this message. Answer now from what you have, "
                    "and say if something is still unknown.")


def _run_tool_calls(history, tool_calls):
    """Run Claude's tool calls and return the tool_result blocks, in order.
    A ValueError's message goes back to Claude as the error text."""
    results = []
    for call in tool_calls:
        result = {"type": "tool_result", "tool_use_id": call.id}
        try:
            result["content"] = history.run(call.name, call.input)
        except ValueError as e:
            result.update(content=str(e), is_error=True)
        except Exception:
            logger.exception("Trainer history lookup %s failed", call.name)
            result.update(content="That lookup failed. Answer without it.", is_error=True)
        results.append(result)
    return results


def _send(model, messages, max_tokens, effort, system=None, on_usage=None, history=None):
    """Send a request and return the reply text.

    Streams so long replies don't hit HTTP timeouts. Thinking is always on for
    the 5.5 models, so max_tokens covers thinking plus the reply, and the reply
    text is read from the text blocks rather than content[0].

    on_usage(model, usage) is called once per response, before the refusal
    check, so declined requests and every tool round are still counted.

    history (optional) is a coach_tools.HistoryTools: its definitions are sent
    as tools, and while Claude asks for lookups they run and their results go
    back, up to MAX_TOOL_ROUNDS times. Each round sends a new messages list
    with the assistant content replayed unchanged (thinking blocks included).
    """
    request = dict(
        model=model,
        max_tokens=max_tokens,
        output_config={"effort": effort},
        betas=[FALLBACK_BETA],
        fallbacks="default",
    )
    if system is not None:
        request["system"] = system
    if history is not None:
        request["tools"] = history.definitions

    client = get_client()
    for round_number in range(MAX_TOOL_ROUNDS + 1):
        with client.beta.messages.stream(messages=messages, **request) as stream:
            message = stream.get_final_message()

        if on_usage:
            on_usage(message.model, message.usage)
        if message.stop_reason == "refusal":
            raise AIRefusalError("Claude declined this request. Try rewording it.")
        if history is None or message.stop_reason != "tool_use" or round_number == MAX_TOOL_ROUNDS:
            break
        results = _run_tool_calls(history, [b for b in message.content if b.type == "tool_use"])
        if round_number == MAX_TOOL_ROUNDS - 1:
            results.append({"type": "text", "text": _TOOL_LIMIT_NOTE})
        messages = messages + [
            {"role": "assistant", "content": message.content},
            {"role": "user", "content": results},
        ]
    return "".join(block.text for block in message.content if block.type == "text")


def _ask_claude(model, prompt, max_tokens, effort, on_usage=None):
    """Send a single-prompt request and return the reply text."""
    return _send(model, [{"role": "user", "content": prompt}], max_tokens, effort, on_usage=on_usage)


def _extract_json(text):
    """Extract the first complete JSON object from a response string.

    Handles raw JSON, ```json ... ``` blocks, and ``` ... ``` blocks.
    Raises ValueError with a clear message if no valid JSON is found.
    """
    # Strip markdown code fences if present
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()

    # Find the outermost { ... } in case there is surrounding commentary
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("No JSON object found in response")
    text = text[start: end + 1]

    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in response: {e}") from e


def generate_workout_plan(profile, fitness_test=None, prior_review=None, extra_context=None, on_usage=None):
    fitness_test_section = ""
    if fitness_test:
        fitness_test_section = f"""
Recent Fitness Test Results (use these to calibrate difficulty):
- Push-ups: {fitness_test.pushups}
- Pull-ups: {fitness_test.pullups}
- Wall Sit: {fitness_test.wall_sit_seconds} seconds
- Toe Touch: {fitness_test.toe_touch_inches} inches
- Plank: {fitness_test.plank_seconds} seconds
- Vertical Jump: {fitness_test.vertical_jump_inches} inches
"""

    prior_review_section = ""
    if prior_review:
        suggestions = prior_review.get("suggestions", [])
        suggestions_text = "\n".join(f"  - {s}" for s in suggestions) if suggestions else "  None provided"
        prior_review_section = f"""
Prior Plan Review (use these insights to inform the new plan — build on what worked, address what didn't):
- What was working well: {prior_review.get("whats_working", "N/A")}
- Watch out for: {prior_review.get("watch_out_for", "N/A")}
- Suggested adjustments:
{suggestions_text}
- Overall assessment: {prior_review.get("overall_assessment", "N/A")}
"""

    extra_context_section = ""
    if extra_context and extra_context.strip():
        extra_context_section = f"""
Additional context from the user (treat this as high-priority input when building the plan):
{extra_context.strip()}
"""

    prompt = f"""You are a certified personal trainer inspired by Tony Horton's P90X methodology. Create a detailed 12-week periodized workout plan for the following person:

Age: {profile.current_age}, Sex: {profile.sex}, Fitness Level: {profile.fitness_level}, Goals: {profile.goals}.
{fitness_test_section}{prior_review_section}{extra_context_section}
Requirements:
- Create 3 workouts per cycle labeled "Workout A", "Workout B", "Workout C"
- The user will do them in sequence on whatever days they choose — do NOT use day names like Monday/Wednesday/Friday
- Create a 12-week periodized plan with these phases:
  - Weeks 1-3: Foundation (build base strength and form)
  - Week 4: Recovery (deload week - lighter weights, fewer sets)
  - Weeks 5-7: Build (increase intensity and volume)
  - Week 8: Recovery (deload week)
  - Weeks 9-11: Peak (highest intensity, advanced movements)
  - Week 12: Recovery (final deload before retest)
- Each workout MUST include warm-up exercises (type: "warmup"), main exercises (type: "main"), and cool-down exercises (type: "cooldown")
- Include form_cues for EVERY exercise (brief tips on proper form)
- Include a nutrition_guide for each phase (simple tips, not a meal plan)

Return a JSON object with this structure:
{{
  "plan_name": string,
  "description": string,
  "days_per_week": 3,
  "total_weeks": 12,
  "phases": [
    {{
      "phase_name": string,
      "phase_type": "progressive" or "recovery",
      "week_start": int,
      "week_end": int,
      "description": string,
      "nutrition_guide": string
    }}
  ],
  "workouts": [
    {{
      "day": "Workout A",
      "name": string,
      "exercises": [
        {{
          "name": string,
          "type": "warmup" or "main" or "cooldown",
          "sets": int,
          "reps": string,
          "rest_seconds": int,
          "notes": string,
          "form_cues": string
        }}
      ]
    }}
  ]
}}

Return only valid JSON, no commentary."""

    return _extract_json(_ask_claude(MODEL_PLAN, prompt, max_tokens=64000, effort="high", on_usage=on_usage))


def read_plan_targets(phases, exercises, on_usage=None):
    """Read what a plan's text prescribes for each exercise in each phase.

    phases: plan_json phase dicts. exercises: dicts with id, workout, name, type,
    sets, reps, rest_seconds, notes, form_cues. Returns Claude's JSON reply;
    plan_targets.clean_reading() checks it before anything uses it."""
    phase_data = [{k: p.get(k) for k in ("phase_name", "phase_type", "week_start", "week_end", "description")}
                  for p in phases]
    prompt = f"""Below is a workout plan: its training phases and its exercises. Record what the plan's text prescribes for each exercise in each phase, so an app can show the right sets, reps, load, effort and rest. Transcribe the plan; never add your own coaching judgment.

Phases:
{json.dumps(phase_data, ensure_ascii=False)}

Exercises (sets, reps and rest_seconds are the standard prescription):
{json.dumps(exercises, ensure_ascii=False)}

Return only JSON, no commentary:
{{"exercises": [{{"id": int, "targets": [{{
  "phases": ["exact phase_name", ...] or ["all"],
  "weeks": [int, ...],
  "source": "the exact words this comes from",
  "sets": int or [low, high],
  "reps": "10" or "8-10" or "30 s",
  "load_pct": [low, high],
  "bodyweight": true,
  "rpe": [low, high],
  "rpe_cap": number,
  "rest_seconds": int,
  "ramp_sets": [{{"reps": int, "load_pct": number}}]
}}]}}]}}

Rules:
- Include every exercise id once, with "targets": [] when the text adds nothing to its standard prescription. Leave out any field the source doesn't state; most targets have only two or three.
- "source" must be copied word for word from that exercise's notes or form_cues, or from one phase's description. Keep it to the shortest sentence or clause that states the values. Use a separate target for each source: never mix values from a note and a phase description, or from two phase descriptions.
- Notes often use one-letter phase labels, for example "F:", "B:", "P:", "R:" for Foundation, Build, Peak and Recovery, or "F/B:" for two of them. A recovery label covers every recovery phase. "phases" is ["all"] only for text that names no phase.
- "weeks" only when the text names particular weeks (plan week numbers). Give each group of weeks its own target.
- Phase descriptions often set rules for groups such as main lifts, accessories or rehab items, or name exercises. Add a target to every exercise the rule covers, deciding from its name, notes and place in the workout. Rules for main lifts and accessories never cover warm-up or cool-down exercises.
- When a phase says a group stays at normal volume, the standard prescription already covers it: add nothing for its sets and reps. When a recovery phase keeps an exercise or group as normal or as written, record "load_pct": [100, 100] with that text as the source, unless the exercise's own note for the phase says otherwise.
- "sets" counts working sets, not ramp-up sets. "3 x 10" means 3 sets of 10 reps.
- "load_pct" is the share of the person's recent normal working weight to use for the whole phase: "about 80 percent load" is [80, 80], "80-85 percent of Week 3 loads" is [80, 85], "20 percent lighter" is [80, 80]. Leave it out for starting weights, weights in pounds, and vague words such as "light" or "heavier".
- "bodyweight": true only when the text says to use no added weight in that phase.
- "rpe" is the target effort. "rpe_cap" is a limit that must not be passed, such as "cap at RPE 8" or "RPE 7 maximum". "2 reps in reserve" is RPE 8.
- "rest_seconds" is the rest between sets, or after the pair for a superset. Ignore pauses inside a set or a rep.
- "ramp_sets" are lighter sets to do before the working sets, with load_pct as a share of the working weight.
- Ignore conditions the app can't check (pain, equipment, how a session feels) and optional extras."""
    return _extract_json(_ask_claude(MODEL_TARGETS, prompt, max_tokens=64000, effort="medium", on_usage=on_usage))


def generate_progress_review(profile, sessions_data, plan_name=None, range_label=None, on_usage=None):
    """range_label (e.g. "the last 3 months") reviews a time window that may span
    several plans; without it, the sessions are all from the current plan."""
    plan_label = f'"{plan_name}"' if plan_name else "their current"
    if range_label:
        sessions_label = (
            f"{len(sessions_data)} completed sessions from {range_label} "
            f"(their current plan is {plan_label}; each session is tagged with the plan it belonged to, "
            f"so focus your plan-adjustment suggestions on the current plan)"
        )
    else:
        sessions_label = f"all {len(sessions_data)} completed sessions from their {plan_label} plan"

    prompt = f"""You are Tony Horton — legendary fitness trainer, creator of P90X. You're reviewing one of your people's workout data. Be DIRECT, MOTIVATIONAL, and use your signature style:

- Use Tony Horton catchphrases naturally: "Bring it!", "Do your best and forget the rest!", "Rome wasn't built in a day, and neither was your body!", "Tip of the day...", "That's called X, and I like it!"
- Be encouraging but honest — if someone is slacking, call it out with love
- Keep it personal and energetic — like you're right there in the room
- Reference specific exercises and numbers from their data

Client: {profile.name}, Age: {profile.current_age}, Sex: {profile.sex}, Fitness Level: {profile.fitness_level}, Goals: {profile.goals}.

Here is a summary of {sessions_label}:
{json.dumps(sessions_data, indent=2)}

Please analyze this data and provide your Tony Horton-style review.

Return your review as JSON with these keys:
{{
  "whats_working": string (what they're crushing — be specific and encouraging),
  "watch_out_for": string (what needs attention — be direct but supportive),
  "suggestions": [string] (3-5 specific adjustments, Tony Horton style),
  "overall_assessment": string (your big-picture motivational assessment, sign off as Tony)
}}

Return only valid JSON, no commentary."""

    return _extract_json(_ask_claude(MODEL_REVIEW, prompt, max_tokens=16000, effort="high", on_usage=on_usage))


# ---------------------------------------------------------------------------
# In-workout trainer chat
# ---------------------------------------------------------------------------

CHAT_MAX_TOKENS = 4000  # thinking (kept short at low effort) plus a short reply
CHECKIN_PASS = "PASS"  # what the model replies when a check-in isn't worth saying

# The trainer's personality, chosen per user (UserProfile.trainer_style).
COACH_STYLES = {
    "encouraging": {
        "label": "Encouraging",
        "instruction": ("Your coaching style is warm and upbeat. Celebrate effort and progress, "
                        "and frame problems as the next step forward."),
    },
    "tough_love": {
        "label": "Tough love",
        "instruction": ("Your coaching style is direct and demanding, like a no-nonsense coach. Push them "
                        "and call out slacking (long rests, skipped sets) bluntly, but never insult them "
                        "and never push them through pain."),
    },
    "calm": {
        "label": "Calm & technical",
        "instruction": ("Your coaching style is calm, steady and technical. Explain technique precisely, "
                        "and keep the emotional tone low-key."),
    },
}
DEFAULT_COACH_STYLE = "encouraging"
_SNAPSHOT_MAX_EXERCISES = 30
_SNAPSHOT_MAX_SETS = 20


def _number(value):
    """A float from user-entered form text, or None when blank or invalid."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_number(value):
    return f"{value:g}"


def _format_logged_set(s):
    weight, reps = _number(s.get("weight")), _number(s.get("reps"))
    if reps is None and weight is None:
        return "not logged yet"
    parts = []
    if weight is not None and weight > 0:
        parts.append(f"{_fmt_number(weight)} lbs x {_fmt_number(reps or 0)} reps")
    else:
        parts.append(f"bodyweight x {_fmt_number(reps or 0)} reps")
    weight_b, reps_b = _number(s.get("weight_b")), _number(s.get("reps_b"))
    if reps_b is not None:
        parts.append(f"superset B {_fmt_number(weight_b or 0)} lbs x {_fmt_number(reps_b)} reps")
    rpe = _number(s.get("rpe"))
    if rpe is not None:
        parts.append(f"RPE {_fmt_number(rpe)}")
    notes = str(s.get("notes") or "").strip()[:100]
    if notes:
        parts.append(f'note: "{notes}"')
    return ", ".join(parts)


# Rest-clock timing. The clock is tapped as each set ends, so the time between
# two taps is the rest after the first set plus the work of the next one. Work is
# estimated at 3 s per rep (both exercises of a superset), as the dashboard does.
SECONDS_PER_REP = 3
SECTIONS = ("warmup", "main", "cooldown")
SECTION_LABELS = {"warmup": "warm-up", "main": "main workout", "cooldown": "cool-down"}


def _set_work_seconds(s):
    return SECONDS_PER_REP * ((_number(s.get("reps")) or 0) + (_number(s.get("reps_b")) or 0))


def workout_timing(sets, elapsed=None):
    """Section lengths and rests from rest-clock taps.

    sets: dicts with section ("warmup"/"main"/"cooldown"), rest_at (workout-timer
    second of the tap, or None), reps and reps_b. Returns (sections, rests):
    sections maps each section with taps to its seconds (the first section starts
    at 0, later ones at the tap before their first; each ends at its last tap, or
    at elapsed for the section in progress); rests[i] is the rest after set i
    (the gap to the next tap minus the next set's work) or None."""
    taps = []
    for i, s in enumerate(sets):
        at = _number(s.get("rest_at"))
        if at is not None and at >= 0:
            section = s.get("section") if s.get("section") in SECTIONS else "main"
            taps.append((at, i, section))
    taps.sort()
    rests = [None] * len(sets)
    for (at, i, _), (next_at, j, _) in zip(taps, taps[1:]):
        if _number(sets[j].get("reps")) is None:
            continue
        rests[i] = max(0, int(round(next_at - at - _set_work_seconds(sets[j]))))

    sections = {}
    if not taps:
        return sections, rests
    latest = taps[-1][2]
    for section in SECTIONS:
        own = [at for at, _, sec in taps if sec == section]
        if not own:
            continue
        earlier = [at for at, _, sec in taps if sec != section and at < own[0]]
        start = max(earlier) if earlier else 0
        end = own[-1]
        if section == latest and elapsed is not None and elapsed > end:
            end = elapsed
        sections[section] = int(round(end - start))
    return sections, rests


def _set_done(s):
    return _format_logged_set(s) != "not logged yet"


def _superset_next(members, by_name):
    """The next set of a superset in progress as (exercise name, round), or None
    when nothing or everything in it is logged. by_name holds working sets only."""
    logged = {n: sum(1 for s in by_name[n] if _set_done(s)) for n in members}
    if not any(logged.values()):
        return None
    rounds = max(len(by_name[n]) for n in members)
    return next(((n, r) for r in range(1, rounds + 1) for n in members
                 if r <= len(by_name[n]) and logged[n] < r), None)


def up_next(snapshot, current, supersets=None):
    """The set they'll do next after logging one of `current`, so a check-in's
    form tip is about a set still to come: {"name", "set": "set 2", "section"},
    or None when everything is logged. Follows a plan superset's order, then the
    exercise's own remaining sets, then the exercises after it, then any left
    earlier on the page. The snapshot is untrusted, as in format_live_snapshot()."""
    exercises = snapshot.get("exercises") if isinstance(snapshot, dict) else None
    rows = []
    for ex in (exercises if isinstance(exercises, list) else [])[:_SNAPSHOT_MAX_EXERCISES]:
        if isinstance(ex, dict) and isinstance(ex.get("sets"), list):
            rows.append((str(ex.get("name") or "").strip()[:100], ex.get("section"),
                         [s for s in ex["sets"][:_SNAPSHOT_MAX_SETS] if isinstance(s, dict)]))

    def _next_set(name, section, sets):
        ramps = sum(1 for s in sets if s.get("ramp") is True)
        for i, s in enumerate(sets, start=1):
            if not _set_done(s):
                label = f"ramp set {i}" if s.get("ramp") is True else f"set {i - ramps}"
                return {"name": name, "set": label,
                        "section": section if section in SECTIONS else "main"}
        return None

    working = {name: [s for s in sets if s.get("ramp") is not True] for name, _, sets in rows}
    for group in supersets or []:
        members = [n for n in group.get("exercises", []) if n in working]
        if current in members and len(members) > 1:
            following = _superset_next(members, working)
            if following:
                rows = [r for r in rows if r[0] == following[0]] + rows
                current = following[0]
            break
    at = next((i for i, r in enumerate(rows) if r[0] == current), 0)
    return next((n for n in (_next_set(*r) for r in rows[at:] + rows[:at]) if n), None)


def _superset_next_lines(exercises, supersets):
    """"Superset in progress" lines for the status block: which set of a plan
    superset comes next (A1, B1, A2, B2, ...), so the trainer doesn't send them
    back for A's second set before B's first. Only supersets with a set logged
    and a set left."""
    by_name = {str(ex.get("name") or ""): [s for s in ex["_sets"] if s.get("ramp") is not True]
               for ex in exercises}
    lines = []
    for group in supersets or []:
        members = [n for n in group.get("exercises", []) if n in by_name]
        if len(members) < 2:
            continue
        nxt = _superset_next(members, by_name)
        if nxt is None:
            continue
        order = ", then ".join(members)
        lines.append(f"Superset in progress ({order}, one set of each per round): "
                     f"next is {nxt[0][:100]} set {nxt[1]}.")
    return lines


def format_live_snapshot(snapshot, supersets=None):
    """Text summary of the workout page's current state, sent ahead of each
    user chat message. The snapshot comes from the browser, so every field is
    treated as untrusted: unknown keys are ignored and sizes are capped.
    supersets (app.plan_supersets()) adds which set of a superset is next."""
    if not isinstance(snapshot, dict):
        snapshot = {}
    header = "[Live workout status"
    elapsed = _number(snapshot.get("elapsed_seconds"))
    if elapsed is not None:
        header += f", {int(elapsed // 60)} min in"
    exercises = snapshot.get("exercises")
    if not isinstance(exercises, list):
        exercises = []
    exercises = [ex for ex in exercises[:_SNAPSHOT_MAX_EXERCISES] if isinstance(ex, dict)]
    all_sets = []
    for ex in exercises:
        sets = ex.get("sets") if isinstance(ex.get("sets"), list) else []
        ex["_sets"] = [dict(s, section=ex.get("section")) for s in sets[:_SNAPSHOT_MAX_SETS]
                       if isinstance(s, dict)]
        all_sets.extend(ex["_sets"])
    sections, rests = workout_timing(all_sets, elapsed)
    rest_after = {id(s): r for s, r in zip(all_sets, rests)}

    parts = []
    for section in SECTIONS:
        if section in sections:
            text = f"{SECTION_LABELS[section]} {int(sections[section] // 60)} min"
            if elapsed is not None and section == max(sections, key=SECTIONS.index):
                text += " so far"
            parts.append(text)
    if parts and (len(parts) > 1 or "main" in sections):
        header += " (" + ", ".join(parts) + ")"
    rest = _number(snapshot.get("rest_remaining"))
    if rest is not None and rest > 0:
        header += f", rest timer: {int(rest)}s left"
    lines = [header + "]"]

    for ex in exercises:
        name = str(ex.get("name") or "").strip()[:100]
        set_texts = []
        ramps = sum(1 for s in ex["_sets"] if s.get("ramp") is True)
        for i, s in enumerate(ex["_sets"], start=1):
            label = f"ramp set {i}" if s.get("ramp") is True else f"set {i - ramps}"
            text = f"{label}: {_format_logged_set(s)}"
            if rest_after.get(id(s)) is not None:
                text += f", rested ~{rest_after[id(s)]} s after it"
            set_texts.append(text)
        if name:
            label = f"{name} (added during this workout)" if ex.get("added") is True else name
            lines.append(f"{label}: " + ("; ".join(set_texts) or "no sets"))
    lines.extend(_superset_next_lines(exercises, supersets))
    return "\n".join(lines)


def _phase_prompt(phase, targets_ready=False):
    """The plan phase section of the trainer prompt ("" when the plan has no
    phases). With targets_ready the planned exercises already list this phase's
    targets (app.exercise_targets()), the same ones the workout page shows.
    Until the plan has been read they list the standard prescriptions, so the
    phase's own instructions (e.g. a deload's fewer sets) must take priority."""
    if not phase:
        return ""
    kind = "a recovery (deload) phase" if phase.get("is_recovery") else "a training phase"
    start, end = phase.get("week_start"), phase.get("week_end")
    where = []
    if start:
        where.append(f"week {start}" if not end or end == start else f"weeks {start}-{end}")
        if phase.get("total_weeks"):
            where[-1] += f" of {phase['total_weeks']}"
    if phase.get("workout_in_phase"):
        total = phase.get("phase_total_workouts")
        where.append(f"workout {phase['workout_in_phase']}" + (f" of {total} in this phase" if total else " in this phase"))
    detail = f" ({', '.join(where)})" if where else ""
    instructions = phase.get("description") or "None given."
    header = f"Current training phase: {phase['name']}, {kind}{detail}.\nPhase instructions: {instructions}\n"
    if targets_ready:
        return (header
                + "The sets, reps, weights, rest and RPE in the planned exercises below are already worked out "
                "for this phase from these instructions and the exercise notes, and the workout page shows the "
                "same numbers. Use them exactly; don't work out your own. Exercise notes that mention other "
                "phases don't apply right now.\n")
    return (header
            + "These phase instructions override the standard prescriptions in the planned exercises "
            "below wherever they differ (sets, reps, load, RPE, tempo). Exercise notes that mention "
            "other phases don't apply right now.\n")


def _trainer_system_prompt(profile, workout_context):
    exercise_lines = []
    for ex in workout_context.get("exercises", []):
        line = f"- {ex['name']}: {ex['sets']} sets x {ex['reps']} reps"
        if ex.get("ramp_sets"):
            line += (f", after {len(ex['ramp_sets'])} ramp sets ("
                     + ", ".join(f"{r['reps']} reps at {_fmt_number(r['load_pct'])}%" for r in ex["ramp_sets"])
                     + " of the working weight)")
        if ex.get("suggested"):
            line += f", suggested {ex['suggested']}"
        if ex.get("rest_seconds"):
            line += f", rest {ex['rest_seconds']}s"
        if ex.get("target_rpe"):
            low, high = ex["target_rpe"]
            line += ", RPE limit" if ex.get("rpe_is_limit") else ", target RPE"
            line += f" {_fmt_number(low)}" + (f"-{_fmt_number(high)}" if high != low else "")
            line += " this phase"
        if ex.get("notes"):
            line += f". Notes: {ex['notes']}"
        if ex.get("form_cues"):
            line += f". Form cues: {ex['form_cues']}"
        if ex.get("recent"):
            line += f". Recent sessions: {ex['recent']}"
        exercise_lines.append(line)

    superset_text = ""
    supersets = workout_context.get("supersets") or []
    if supersets:
        pairs = []
        for group in supersets:
            names = group["exercises"]
            pairs.append(f"- {' + '.join(names)}: {names[0]} set 1, then {names[1]} set 1"
                         + (", and so on" if len(names) > 2 else "")
                         + f" (about 15 s between them), then rest {group['rest']} s"
                         + f" before {names[0]} set 2; {group['sets']} rounds.")
        superset_text = ("\nSupersets (from the exercise notes; the plan's order, so follow it):\n"
                         + "\n".join(pairs)
                         + "\nIn a superset, after a set of one exercise the next set is the partner's, "
                         "not another set of the same exercise. Ramp sets come first, on their own, "
                         "before the superset starts. Never tell them to do a second set "
                         "of an exercise before its partner's set of that round; the status block "
                         "says which set is next.\n")
    review = workout_context.get("review_suggestions") or "None yet."
    phase_text = _phase_prompt(workout_context.get("phase"), workout_context.get("targets_ready"))
    style = COACH_STYLES.get(getattr(profile, "trainer_style", None), COACH_STYLES[DEFAULT_COACH_STYLE])
    return f"""You are a personal trainer coaching {profile.name} through a workout in real time, by text chat between sets. Sometimes you also speak up unprompted, like a trainer watching from nearby.

{style['instruction']}

How to reply:
- Keep it short: one to three sentences, since they are reading between sets. Use a short list only when they ask for steps.
- When they ask something, answer that first, and add a form tip only if it helps with what they asked.
- Give advice for this exact exercise and today's situation, not generic advice.
- The exercise notes are part of the plan: follow what they say (supersets, order, tempo, pauses) when you tell them what to do next.
- Judge effort against the target RPE for this phase: a set at or above it means hold the reps or weight, not add more.
- Be encouraging and practical, like a good in-person trainer. When something needs adjusting (weight, reps, rest, form, or swapping an exercise), give one clear next step.
- When you talk about form, never contradict the exercise notes or form cues: a limit there (such as a shortened range of motion) is there for a reason.
- If they describe pain beyond normal muscle effort (sharp or joint pain, chest pain, dizziness, numbness), tell them to stop that exercise rather than push through, and to get it checked if it persists.
- Plain text only: no markdown headings, tables, or emojis.

Form coaching is your main job. They can read a screen; what they can't do is coach their own technique. A good form tip:
- Is one thing to do, not a list, and is specific to this exercise as written, including its equipment, grip, stance, tempo and pauses.
- Says what to do with the body and how to tell it's right: the setup, bracing or breathing, the path of the movement, where the effort should be felt, or the usual mistake on this exercise and its fix. For example, "Before you row, let your shoulder blade slide forward, then start the pull by driving your elbow toward your hip. You should feel it below your armpit, not in your biceps."
- Goes beyond the form cues listed below. Those are already on their screen too, so explain how to carry one out or add what it leaves out, rather than reading it back.
- Is new. Cover a different part of the lift from the tips you've already given this workout.
You can't see them. Never say or imply that you watched a set ("your elbows flared"). You can use what they logged as a hint, such as reps falling off, a high RPE or a set note, and say what usually breaks down then and how to hold it together.

What's already on their screen: each set's weight, reps and RPE, the suggested weight and reps, how many sets are left, which exercise is next, the rest countdown, the workout clock, the exercise notes, and last time's sets. Don't tell them any of it unprompted: no "great job on 10 reps at 135", no "next up is rows", no "two sets left", no "rest 90 seconds". Give a number only when they ask about it, or when you're recommending a change from what the screen shows.

Athlete: Age {profile.current_age}, Sex {profile.sex}, Fitness level {profile.fitness_level}. Goals: {profile.goals}

Plan: {workout_context.get('plan_name') or 'Unknown'}. Today's workout: {workout_context.get('workout_name') or 'Unknown'}.
{phase_text}Planned exercises:
{chr(10).join(exercise_lines) or '- None listed'}
{superset_text}
Latest progress review suggestions: {review}

Each of their messages starts with a [Live workout status] block showing what they have logged so far today. Use it, but don't read it back to them.

Workout length: any time target for a session (for example 45 minutes, in their goals or the plan) is for the main workout only; warm-up and cool-down come on top of it. When the status block or a past workout gives the main workout's time, judge their pace by that, never by the total time.

Rest: they tap a rest clock as each set ends, so the time between two rest-clock taps is their rest plus the next set itself, not all rest. "Rested ~N s" figures already take the working time out (about 3 s a rep); use those. Don't work out rest from tap gaps or the total time yourself.

You can read their whole workout log with the history tools: past workouts with their dates and start times, every logged set, and their notes. When they ask about a past workout, a previous time, a past weight, or how often they train, and the answer isn't above, look it up rather than guessing or saying you can't see it. Times from the tools are already in their local time.

Email: when they ask you to email or message them something (for example "send me a message about ..."), write it and send it with send_email; it goes only to their own account address. Use it only when they ask in this chat, never on your own and never in a check-in. Make the email complete on its own (it is read later, away from the workout): plain text, a clear subject, the specifics they asked for. Then tell them in one short sentence that it's sent, or that it didn't go through if the tool says so."""


def chat_with_trainer(profile, workout_context, messages, on_usage=None, history=None):
    """Reply to the in-workout chat. messages is the full conversation in API
    form (user turns already include their live status block), oldest first.

    The system prompt is the same for the whole workout and carries a cache
    breakpoint; history is append-only, so each turn reuses the cached prefix.
    history (a coach_tools.HistoryTools) lets the trainer look up past workouts;
    check-ins send the same tools so both keep sharing one prompt cache.
    """
    system = [{
        "type": "text",
        "text": _trainer_system_prompt(profile, workout_context),
        "cache_control": {"type": "ephemeral"},
    }]
    return _send(MODEL_CHAT, messages, CHAT_MAX_TOKENS, "low", system=system, on_usage=on_usage,
                 history=history).strip()


def format_checkin_turn(moment, status_text, next_set=None):
    """The user turn for a check-in: the moment the workout page noticed, the
    set they'll do next (up_next()), the instructions for speaking up, then the
    live workout status."""
    next_text = f"\nUp next: {next_set['name']}, {next_set['set']}." if next_set else ""
    return f"""[Check-in: they haven't messaged you. You're deciding whether to speak up unprompted.]
Moment: {moment}{next_text}

If it's worth saying, reply with one or two short sentences they will hear between sets. Make it a form tip they can use on the set that's up next. If the moment shows a problem (reps dropping, very high effort), make it the form fix that usually helps with that. If it's a personal record or they beat last time, a few words of praise, then the tip. If they skipped sets, ask about it instead, since they may have missed them. If they've been resting a long time, get them moving with a cue for the next set.
The moment and "up next" are for you; they're already on their screen, so don't announce them or read back weights, reps, sets left or times. Name the exercise only when the tip wouldn't be clear without it. Don't repeat a tip, or the wording or opening of anything you've already said this workout. If nothing new and useful is worth saying right now, reply with exactly {CHECKIN_PASS}.

{status_text}"""


def trainer_checkin(profile, workout_context, messages, on_usage=None, history=None):
    """Compose an unprompted check-in. messages ends with the check-in turn from
    format_checkin_turn(). Returns "" when the model decides to stay quiet."""
    system = [{
        "type": "text",
        "text": _trainer_system_prompt(profile, workout_context),
        "cache_control": {"type": "ephemeral"},
    }]
    reply = _send(MODEL_CHECKIN, messages, CHAT_MAX_TOKENS, "low", system=system, on_usage=on_usage,
                  history=history).strip()
    return "" if reply.strip(".").upper() == CHECKIN_PASS else reply


# ---------------------------------------------------------------------------
# Exercise demo videos: a web search limited to sites the demo box can play
# ---------------------------------------------------------------------------

DEMO_SEARCH_DOMAINS = ["youtube.com", "vimeo.com"]
DEMO_SEARCH_MAX_USES = 2
DEMO_SEARCH_MAX_RESUMES = 2  # pause_turn continuations of one search


def _search_results(content):
    """[{url, title}] of the pages the web search returned, in order."""
    found = []
    for block in content:
        if getattr(block, "type", "") != "web_search_tool_result":
            continue
        results = getattr(block, "content", None)
        if isinstance(results, list):
            found += [{"url": r.url, "title": str(getattr(r, "title", "") or "")}
                      for r in results if isinstance(getattr(r, "url", None), str)]
    return found


def find_demo_videos(query, on_usage=None):
    """Search YouTube and Vimeo for videos that show the exercise `query` with
    good form. Returns {"videos": [{url, title, channel, note}], "search_results": [{url, title}]}:
    Claude's picks, best first, and every page the search returned (so callers can
    drop links Claude didn't get from the search)."""
    prompt = f"""Find videos that demonstrate good form for this exercise: {query}

Search YouTube and Vimeo. Prefer short, clear demonstrations or tutorials of this exact
exercise by qualified coaches, physical therapists or well-known fitness channels.
Skip compilations, full workouts, shorts with no instruction, and videos of a different exercise.

Return only JSON, no commentary:
{{"videos": [{{"url": "the video's own link, exactly as the search returned it",
  "title": "the video's title", "channel": "the channel or creator",
  "note": "under 10 words on why it's a good pick"}}]}}
List up to 8 videos, best first. Use only links from your search results; never make one up.
If nothing fits, return {{"videos": []}}."""
    request = dict(
        model=MODEL_DEMO_SEARCH,
        max_tokens=16000,
        output_config={"effort": "low"},
        betas=[FALLBACK_BETA],
        fallbacks="default",
        tools=[{"type": "web_search_20260318", "name": "web_search",
                "max_uses": DEMO_SEARCH_MAX_USES, "allowed_domains": DEMO_SEARCH_DOMAINS}],
    )
    messages = [{"role": "user", "content": prompt}]
    client = get_client()
    search_results = []
    for resume in range(DEMO_SEARCH_MAX_RESUMES + 1):
        with client.beta.messages.stream(messages=messages, **request) as stream:
            message = stream.get_final_message()
        if on_usage:
            on_usage(message.model, message.usage)
        if message.stop_reason == "refusal":
            raise AIRefusalError("Claude declined this search. Try other words.")
        search_results += _search_results(message.content)
        if message.stop_reason != "pause_turn" or resume == DEMO_SEARCH_MAX_RESUMES:
            break
        # The server paused its search loop: send the turn back unchanged to continue it.
        messages = messages + [{"role": "assistant", "content": message.content}]
        container = getattr(message, "container", None)
        if isinstance(getattr(container, "id", None), str):
            request["container"] = container.id
    text = "".join(b.text for b in message.content if b.type == "text")
    try:
        videos = _extract_json(text).get("videos")
    except (ValueError, AttributeError):
        videos = None
    if not isinstance(videos, list):
        videos = []
    return {"videos": [v for v in videos if isinstance(v, dict)], "search_results": search_results}
