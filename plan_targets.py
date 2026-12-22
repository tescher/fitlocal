"""What the plan prescribes for each exercise in each phase.

A plan states sets, reps, load, effort and rest in several places: the phase
descriptions, each exercise's notes and form cues, and the exercise's standard
fields. Claude reads that text once per plan (ai.read_plan_targets()); the
result is checked here and saved in WorkoutPlan.targets_json, so the set rows,
the suggested weights, the rest clock and the trainer all use the same numbers.

Saved shape: {"version": 1, "exercises": {"<PlannedExercise.id>":
  {"fingerprint": "...", "targets": [entry, ...]}}}, where an entry is
  {"phases": ["Build"] or ["all"], "weeks": [5, 7] (optional), "source": the
  sentence it came from, "from": "exercise"/"phase", plus any of FIELDS}.

An exercise whose text changed since it was read has a different fingerprint
and counts as unread until it is read again.
"""
import hashlib
import json
import re

VERSION = 1
ALL_PHASES = "all"
FIELDS = ("sets", "reps", "load_pct", "bodyweight", "rpe", "rpe_cap", "rest_seconds", "ramp_sets")
MAX_RAMP_SETS = 4


# --- Saving and loading ------------------------------------------------------

def _phase_text(phases):
    return [[p.get("phase_name"), p.get("phase_type"), p.get("week_start"), p.get("week_end"),
             p.get("description")] for p in phases or []]


def fingerprint(exercise, phases):
    """Changes whenever text the reading depends on changes."""
    parts = [VERSION, exercise.exercise_name, exercise.exercise_type, exercise.sets_prescribed,
             exercise.reps_prescribed, exercise.rest_seconds, exercise.notes or "",
             exercise.form_cues or "", _phase_text(phases)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def _saved(targets_json):
    try:
        data = json.loads(targets_json or "{}")
        exercises = data.get("exercises") if data.get("version") == VERSION else None
    except (ValueError, AttributeError):
        exercises = None
    return exercises if isinstance(exercises, dict) else {}


def entries_for(exercise, phases, targets_json):
    """The saved entries for an exercise, or None when it hasn't been read (or
    its text changed since)."""
    saved = _saved(targets_json).get(str(getattr(exercise, "id", None)))
    if not saved or saved.get("fingerprint") != fingerprint(exercise, phases):
        return None
    return saved.get("targets") or []


def merge(targets_json, readings, fingerprints, keep_ids):
    """targets_json with new readings ({id: entries}) saved under the
    fingerprints they were read with; exercises not in keep_ids are dropped."""
    exercises = {k: v for k, v in _saved(targets_json).items() if k in {str(i) for i in keep_ids}}
    for ex_id, entries in readings.items():
        exercises[str(ex_id)] = {"fingerprint": fingerprints[ex_id], "targets": entries}
    return json.dumps({"version": VERSION, "exercises": exercises})


# --- Checking Claude's reading -----------------------------------------------

def _norm(text):
    text = str(text or "").lower().replace("–", "-").replace("—", "-").replace("’", "'")
    return re.sub(r"\s+", " ", text).strip(" .;")


def _number_range(value, low, high):
    """[a, b] from a number or a pair inside low..high, else None."""
    pair = value if isinstance(value, list) else [value, value]
    if len(pair) == 1:
        pair = pair * 2
    if len(pair) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pair):
        return None
    a, b = sorted(pair)
    return [a, b] if low <= a and b <= high else None


def _clean_values(raw):
    values = {}
    sets = _number_range(raw.get("sets"), 1, 12)
    if sets:
        values["sets"] = [int(sets[0]), int(sets[1])]
    reps = raw.get("reps")
    if isinstance(reps, (str, int)) and not isinstance(reps, bool) and re.search(r"\d", str(reps)):
        values["reps"] = str(reps).strip()[:50]
    for field, low, high in (("load_pct", 20, 120), ("rpe", 1, 10)):
        pair = _number_range(raw.get(field), low, high)
        if pair:
            values[field] = pair
    cap = _number_range(raw.get("rpe_cap"), 1, 10)
    if cap:
        values["rpe_cap"] = cap[1]
    rest = _number_range(raw.get("rest_seconds"), 5, 900)
    if rest:
        values["rest_seconds"] = int(rest[1])
    if raw.get("bodyweight") is True:
        values["bodyweight"] = True
    ramp = raw.get("ramp_sets")
    if isinstance(ramp, list) and 0 < len(ramp) <= MAX_RAMP_SETS:
        rows = []
        for r in ramp:
            reps = _number_range(r.get("reps"), 1, 50) if isinstance(r, dict) else None
            pct = _number_range(r.get("load_pct"), 5, 100) if isinstance(r, dict) else None
            if reps and pct:
                rows.append({"reps": int(reps[0]), "load_pct": (pct[0] + pct[1]) / 2})
        if len(rows) == len(ramp):
            values["ramp_sets"] = rows
    return values


def clean_reading(raw, exercises, phases):
    """Claude's reply as {exercise id: [entry, ...]}, keeping only values in
    range whose source sentence really is in that exercise's text or in the
    phase's description. An exercise the reply leaves out stays out."""
    by_id = {ex.id: ex for ex in exercises}
    descriptions = {p["phase_name"]: _norm(p.get("description")) for p in phases or [] if p.get("phase_name")}
    readings = {}
    items = raw.get("exercises") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        ex = by_id.get(item.get("id")) if isinstance(item, dict) else None
        if ex is None or not isinstance(item.get("targets"), list):
            continue
        own_text = _norm(" ".join(str(t or "") for t in (ex.notes, ex.form_cues)))
        entries = []
        for target in item["targets"]:
            if not isinstance(target, dict):
                continue
            values = _clean_values(target)
            source = str(target.get("source") or "").strip()
            wanted = target.get("phases") if isinstance(target.get("phases"), list) else []
            if not values or not _norm(source):
                continue
            if _norm(source) in own_text:
                origin = "exercise"
                names = [ALL_PHASES] if ALL_PHASES in wanted else [n for n in wanted if n in descriptions]
            else:
                origin = "phase"
                names = [n for n in descriptions
                         if (n in wanted or ALL_PHASES in wanted) and _norm(source) in descriptions[n]]
            if not names:
                continue
            entry = {"phases": names, "source": source[:500], "from": origin, **values}
            weeks = [w for w in target.get("weeks") or [] if isinstance(w, int) and not isinstance(w, bool)] \
                if isinstance(target.get("weeks"), list) else []
            if weeks:
                entry["weeks"] = weeks
            entries.append(entry)
        readings[ex.id] = entries
    return readings


# --- Looking up one exercise in one phase --------------------------------------

EXERCISE_PHASE, PHASE_TEXT, EXERCISE_GENERAL = 0, 1, 2


def _rank(entry):
    if entry.get("from") == "phase":
        return PHASE_TEXT
    return EXERCISE_GENERAL if ALL_PHASES in entry["phases"] and not entry.get("weeks") else EXERCISE_PHASE


def planned_values(entries, phase_name, week=None):
    """What the entries say for this phase and week: {field: {"value", "source",
    "rank"}}. For each field the exercise's text for this phase wins, then the
    phase's description, then the exercise's general text; an instruction for
    particular weeks beats one for the whole phase."""
    applying = [e for e in entries or []
                if (ALL_PHASES in e["phases"] or phase_name in e["phases"])
                and (not e.get("weeks") or week in e["weeks"])]
    applying.sort(key=lambda e: (_rank(e), 0 if e.get("weeks") else 1))
    found = {}
    for entry in applying:
        for field in FIELDS:
            if field in entry and field not in found:
                found[field] = {"value": entry[field], "source": entry["source"], "rank": _rank(entry)}
    return found
