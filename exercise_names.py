"""Exercise-name matching shared by app.py (history, key lifts, PRs) and demos.py."""
import re


def exercise_family(name):
    """Key that links renamed variants of one exercise across plans: lower case,
    without parentheticals ("(Stop at Upper Arms Parallel)"), dash suffixes
    ("— TEMPO"), "with pause" and punctuation, DB -> dumbbell, plurals made
    singular, and words sorted so word order doesn't matter."""
    s = re.sub(r"\([^)]*\)", " ", name or "").lower()
    s = re.split(r"\s+[—–]\s+|\s+-\s+", s)[0]   # "Press — TEMPO" -> "press"
    s = re.sub(r"\bdb\b", "dumbbell", s)
    s = re.sub(r"\bwith (a )?pause\b|\bpaused\b", " ", s)
    words = re.sub(r"[^a-z0-9]+", " ", s).split()
    # Plurals and word order: "Leg Extensions", "Bent-Over Barbell Row" / "Barbell Bent-Over Row".
    words = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]
    return " ".join(sorted(words))
