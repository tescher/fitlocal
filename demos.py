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


_VIMEO_HOSTS = ("vimeo.com", "www.vimeo.com", "player.vimeo.com")
_VIMEO_HASH = re.compile(r"^[0-9a-f]{6,20}$")


def vimeo_video(url):
    """(video id, privacy hash or "", start seconds) for a Vimeo video link,
    None for a link elsewhere. Raises DemoError for a Vimeo link that isn't one video.
    Unlisted videos carry a hash: vimeo.com/<id>/<hash> or ?h=<hash>."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host not in _VIMEO_HOSTS:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if host == "player.vimeo.com" and parts[:1] == ["video"]:
        parts = parts[1:]
    elif parts and not parts[0].isdigit():
        # vimeo.com/channels/<name>/<id>, /groups/<name>/videos/<id>: from the last number on
        numbers = [i for i, p in enumerate(parts) if p.isdigit()]
        parts = parts[numbers[-1]:] if numbers else []
    video_id = parts[0] if parts and parts[0].isdigit() else ""
    if not video_id:
        raise DemoError("That Vimeo link isn't a single video. Open the video and copy its link.")
    video_hash = (parse_qs(parsed.query).get("h") or [""])[0]
    if not video_hash and len(parts) > 1 and _VIMEO_HASH.match(parts[1]):
        video_hash = parts[1]
    if video_hash and not _VIMEO_HASH.match(video_hash):
        video_hash = ""
    start = _seconds(re.sub(r"^t=", "", parsed.fragment or ""))
    return video_id, video_hash, start


_TIKTOK_HOSTS = ("tiktok.com", "www.tiktok.com", "m.tiktok.com")
_INSTAGRAM_HOSTS = ("instagram.com", "www.instagram.com")
_INSTAGRAM_CODE = re.compile(r"^[A-Za-z0-9_-]{5,40}$")


def social_video(url):
    """("tiktok", video id) or ("instagram", post code) for a TikTok video or
    Instagram post/reel link, None for a link elsewhere. Raises DemoError for a
    link on those sites that isn't one video."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if host in ("vm.tiktok.com", "vt.tiktok.com"):
        raise DemoError("TikTok share links can't play here. Open the video in a browser "
                        "and copy the address (tiktok.com/@name/video/...).")
    if host in _TIKTOK_HOSTS:
        if len(parts) >= 3 and parts[0].startswith("@") and parts[1] == "video" and parts[2].isdigit():
            return "tiktok", parts[2]
        if len(parts) >= 3 and parts[:2] == ["embed", "v2"] and parts[2].isdigit():
            return "tiktok", parts[2]
        raise DemoError("That TikTok link isn't a single video. Open the video and copy its address.")
    if host in _INSTAGRAM_HOSTS:
        if len(parts) >= 2 and parts[0] in ("p", "reel", "reels", "tv") and _INSTAGRAM_CODE.match(parts[1]):
            return "instagram", parts[1]
        raise DemoError("That Instagram link isn't a single post or reel. Open it and copy its link.")
    return None


def video_link(url):
    """What the page needs to play a YouTube, Vimeo, TikTok or Instagram link in
    the demo box (in that site's embedded player), or None if it isn't one of
    those (or isn't a single video)."""
    try:
        yt = youtube_video(url)
        vm = None if yt else vimeo_video(url)
        social = None if yt or vm else social_video(url)
    except DemoError:
        return None
    if social:
        return {"media": social[0], "video_id": social[1]}
    if yt:
        return {"media": "youtube", "youtube_id": yt[0], "start": yt[1], "short": yt[2]}
    if vm:
        return {"media": "vimeo", "vimeo_id": vm[0], "vimeo_hash": vm[1], "start": vm[2]}
    return None


def media_kind(url):
    """"youtube", "vimeo", "tiktok" or "instagram" for a video on those sites
    (played in their embedded player), "video" for a link to a video file, else "image"."""
    link = video_link(url)
    if link:
        return link["media"]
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
        link = video_link(row.url)
        if link:
            out.update(link)
        else:
            out["media"] = media_kind(row.url)
    return out


def get_demo(user_id, name):
    """The demo to show for this exercise, as JSON for the page:
    {"state": "unset"} / {"state": "none"} /
    {"state": "set", "source": "wger", "wger_id", "seeded", "title"} /
    {"state": "set", "source": "url", "url", "media": "image"|"video"|"youtube"|"vimeo", "title"}
    plus video_link()'s fields for a YouTube or Vimeo video."""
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
    youtube_video(url)  # a YouTube, Vimeo, TikTok or Instagram link must be one video
    vimeo_video(url)
    social_video(url)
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


MAX_WEB_RESULTS = 8


def _clip(value, limit):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _video_key(link):
    return (link["media"], link.get("youtube_id") or link.get("vimeo_id") or link.get("video_id"))


def web_results(videos, search_results):
    """The demo box's web search results from ai.find_demo_videos(): Claude's
    picks that are a single YouTube or Vimeo video found by the search (a link
    the search didn't return is dropped as made up), else the playable pages the
    search returned. Each: {url, title, channel, note, thumb} plus video_link()."""
    found = {}
    for r in search_results:
        link = video_link(r.get("url"))
        if link:
            found.setdefault(_video_key(link), r)
    out, seen = [], set()

    def add(item):
        link = video_link(item.get("url"))
        if not link or _video_key(link) in seen:
            return
        if found and _video_key(link) not in found:
            return
        seen.add(_video_key(link))
        entry = {"url": _clip(item["url"], MAX_URL_LENGTH), "title": _clip(item.get("title"), 200),
                 "channel": _clip(item.get("channel"), 100), "note": _clip(item.get("note"), 120)}
        entry.update(link)
        entry["thumb"] = ("https://i.ytimg.com/vi/%s/mqdefault.jpg" % link["youtube_id"]
                          if link["media"] == "youtube" else "")
        out.append(entry)

    for v in videos:
        add(v)
    if not out:
        for r in search_results:
            add(r)
    return out[:MAX_WEB_RESULTS]
