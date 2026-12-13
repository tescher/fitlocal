"""Exercise form demos: which wger.de exercise (or link of the user's own) shows
how to do each exercise.

The server only stores the choice. The browser loads the pictures and videos
straight from wger.de (static/exercise_demo.js), so the server never has to
reach wger, and wger's media stays under its CC-BY-SA credit.

A name's demo is found by, in order: the user's choice for that exact name, the
user's latest choice for another name in its exercise_family() (so "Incline
Dumbbell Press (Light)" shares "Incline Dumbbell Press"'s demo), then
WGER_SEED by exact name, then WGER_SEED by family.
"""
import re
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs

from exercise_names import exercise_family
from models import db, ExerciseDemo

# Good matches checked by hand against wger's catalog on 2026-12-13 (Tim's plans).
# Close-but-different variants are left out: the picker offers them instead.
WGER_SEED = {
    "Barbell Back Squat": 615,
    "Bench Press": 73,
    "Barbell Bench Press": 73,
    "Barbell Bicep Curl": 91,
    "Bent-Over Barbell Row": 83,
    "Bulgarian Split Squat with Dumbbells": 1706,
    "Dumbbell Bulgarian Split Squat": 1706,
    "Cable Lat Pulldown": 355,
    "Cable Lat Pulldown (Wide Grip)": 355,
    "Cable Lat Pulldown (Close/Neutral Grip or Underhand Grip)": 1127,
    "Light Lat Pulldown": 355,
    "Dumbbell Hammer Curls": 272,
    "Dumbbell Kickbacks": 655,
    "Dumbbell Lateral Raises": 348,
    "Flat Dumbbell Press": 75,
    "Flat Dumbbell Bench Press": 75,
    "Incline Dumbbell Press": 537,
    "Light Incline Dumbbell Press": 537,
    "Dumbbell Incline Press (30-degree angle)": 537,
    "Dumbbell Incline Bench Press": 537,
    "Pull-Ups": 475,
    "Pull-Ups or Assisted Pull-Ups": 475,
    "Single-Arm Dumbbell Row": 81,
    "Standing Dumbbell Overhead Press": 567,
    "Seated Dumbbell Overhead Press": 567,
    "Walking Lunges (Bodyweight)": 206,
    "Dumbbell Calf Raises": 622,
    "Bodyweight Squats": 1963,
    "Bodyweight Squats with 3-Second Hold at Bottom": 1963,
    "Child's Pose with Shoulder Reach": 1002,
    "Child's Pose with Lat Stretch": 1002,
    "Child's Pose": 1002,
    "Dumbbell Romanian Deadlift": 1652,
    "Barbell Romanian Deadlift (RDL)": 507,
    "Glute Bridge Hold": 265,
    "Glute Bridge with Hip Circle or Band": 265,
    "Bodyweight Glute Bridges": 265,
    "Leg Extensions": 369,
    "Pallof Press (using cable pulldown or band)": 1194,
    "Standing Bicep and Forearm Stretch": 1232,
    "Standing Quad Stretch": 2687,
    "Standing Tricep and Shoulder Stretch": 1230,
    "Supine Knee-to-Chest Stretch": 1452,
    "Barbell Skull Crushers (EZ bar or straight bar)": 246,
    "Dumbbell Bent-Over Row (Supported)": 1283,
    "Chest-Supported Dumbbell Row (Incline Bench)": 1283,
    "Dumbbell Chest-Supported Rear Delt Fly (on incline bench)": 828,
    "Dumbbell Curl (Standing, Alternating)": 1192,
    "Dumbbell Floor Press": 1084,
    "Dumbbell Hip Thrust (shoulders on bench)": 1642,
    "Barbell Hip Thrust": 294,
    "Goblet Squat": 203,
    "Hanging Knee Raise or Leg Raise (on pull-up bar)": 979,
    "Pigeon Stretch (Modified on Floor)": 1872,
    "Supine Hamstring Stretch with Strap/Towel": 1870,
    "Bird Dog": 1572,
    "Plank (Front)": 1307,
    "Plank with Shoulder Taps": 1091,
    "Kettlebell or Dumbbell Swing": 960,
    "Step-Ups (Holding Dumbbells)": 981,
    "Band Face Pulls": 1732,
}
_SEED_BY_FAMILY = {}
for _name, _wid in WGER_SEED.items():
    _SEED_BY_FAMILY.setdefault(exercise_family(_name), _wid)

SOURCES = ("wger", "url", "none")
MAX_URL_LENGTH = 1000
_VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".ogv")


class DemoError(ValueError):
    """A demo choice that can't be saved (bad link, id or source)."""


def seed_wger_id(name):
    """The hand-checked wger exercise for this name or its family, else None."""
    if name in WGER_SEED:
        return WGER_SEED[name]
    return _SEED_BY_FAMILY.get(exercise_family(name))


_YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                  "youtube-nocookie.com", "www.youtube-nocookie.com")
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


def _is_youtube_host(host):
    return host in _YOUTUBE_HOSTS or host in ("youtu.be", "www.youtu.be")


def _seconds(value):
    """YouTube start times: "95", "95s", "1m30s", "1h2m3s"."""
    value = (value or "").strip().lower()
    if value.isdigit():
        return int(value)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", value)
    if not value or not m:
        return 0
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


def youtube_video(url):
    """(video id, start seconds, is a Short) for a YouTube video link, None for
    a link elsewhere. Raises DemoError for a YouTube link that isn't one video."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if not _is_youtube_host(host):
        return None
    query = parse_qs(parsed.query)
    parts = [p for p in parsed.path.split("/") if p]
    short = False
    if host.endswith("youtu.be"):
        video_id = parts[0] if parts else ""
    elif parts[:1] == ["watch"]:
        video_id = (query.get("v") or [""])[0]
    elif len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
        video_id, short = parts[1], parts[0] == "shorts"
    else:
        video_id = ""
    if not _YOUTUBE_ID.match(video_id):
        raise DemoError("That YouTube link isn't a single video. Open the video and copy its link or Share link.")
    start = _seconds((query.get("t") or query.get("start") or [""])[0])
    return video_id, start, short


def media_kind(url):
    """"youtube" for a YouTube video, "video" for a link to a video file, else "image"."""
    try:
        if youtube_video(url):
            return "youtube"
    except DemoError:
        pass
    path = urlparse(url or "").path.lower()
    return "video" if path.endswith(_VIDEO_EXTENSIONS) else "image"


def _row_for(user_id, name):
    row = ExerciseDemo.query.filter_by(user_id=user_id, exercise_name=name).first()
    if row is None:
        row = (ExerciseDemo.query.filter_by(user_id=user_id, family=exercise_family(name))
               .order_by(ExerciseDemo.updated_at.desc(), ExerciseDemo.id.desc()).first())
    return row


def _as_dict(row=None, seed_id=None):
    if row is None and seed_id is None:
        return {"state": "unset"}
    if row is None:
        return {"state": "set", "source": "wger", "wger_id": seed_id, "seeded": True}
    if row.source == "none":
        return {"state": "none"}
    out = {"state": "set", "source": row.source, "seeded": False, "title": row.title or ""}
    if row.source == "wger":
        out["wger_id"] = row.wger_id
    else:
        out["url"] = row.url
        out["media"] = media_kind(row.url)
        if out["media"] == "youtube":
            out["youtube_id"], out["start"], out["short"] = youtube_video(row.url)
    return out


def get_demo(user_id, name):
    """The demo to show for this exercise, as JSON for the page:
    {"state": "unset"} / {"state": "none"} /
    {"state": "set", "source": "wger", "wger_id", "seeded", "title"} /
    {"state": "set", "source": "url", "url", "media": "image"|"video", "title"}."""
    row = _row_for(user_id, name)
    return _as_dict(row, None if row else seed_wger_id(name))


def demo_map(user_id, names):
    return {n: get_demo(user_id, n) for n in dict.fromkeys(names) if n}


def _clean_url(url):
    url = (url or "").strip()
    parsed = urlparse(url)
    if (len(url) > MAX_URL_LENGTH or parsed.scheme not in ("http", "https")
            or not parsed.netloc or re.search(r"\s", url)):
        raise DemoError("Paste a link that starts with https:// to a picture, a video file or a YouTube video.")
    youtube_video(url)  # a YouTube link must be one video
    return url


def _clean_wger_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise DemoError("Unknown wger exercise.")
    try:
        wger_id = int(value)
    except ValueError:
        raise DemoError("Unknown wger exercise.") from None
    if wger_id <= 0:
        raise DemoError("Unknown wger exercise.")
    return wger_id


def save_demo(user_id, name, source, wger_id=None, url=None, title=None):
    """Save the user's choice for this exact name and return get_demo()'s answer.
    source "reset" forgets the choice (back to the seed, or no demo)."""
    name = (name or "").strip()[:200]
    if not name:
        raise DemoError("Which exercise?")
    if source not in SOURCES + ("reset",):
        raise DemoError("Unknown demo source.")
    row = ExerciseDemo.query.filter_by(user_id=user_id, exercise_name=name).first()
    if source == "reset":
        if row is not None:
            db.session.delete(row)
        db.session.commit()
        return get_demo(user_id, name)

    values = {"source": source, "wger_id": None, "url": None,
              "title": (title or "").strip()[:200] or None}
    if source == "wger":
        values["wger_id"] = _clean_wger_id(wger_id)
    elif source == "url":
        values["url"] = _clean_url(url)
    if row is None:
        row = ExerciseDemo(user_id=user_id, exercise_name=name)
        db.session.add(row)
    row.family = exercise_family(name)
    for key, value in values.items():
        setattr(row, key, value)
    row.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return get_demo(user_id, name)


def saved_demos(user_id):
    """The user's own choices, for the list on Settings."""
    return ExerciseDemo.query.filter_by(user_id=user_id).order_by(ExerciseDemo.exercise_name).all()


def reset_demo(user_id, demo_id):
    """Forget one saved choice; False when it isn't this user's."""
    row = ExerciseDemo.query.filter_by(id=demo_id, user_id=user_id).first()
    if row is None:
        return False
    db.session.delete(row)
    db.session.commit()
    return True
