"""Task queues, workers, subscriptions and retention.

Two task types, each with its own queue and worker so a long subscription poll
never blocks a single-video request:

- ``video``        - one-shot single-video download (``--no-playlist``).
- ``subscription`` - poll a playlist or channel URL with ``--download-archive``
                     so only new uploads get pulled.

State on disk (``STATE_DIR``, keep it on a mounted volume):

- ``subscriptions.json`` - registered subscriptions and their schedules.
- ``archive.txt``        - yt-dlp's dedup log for subscriptions.
- ``tasks.json``         - tasks that are queued or running; re-queued on start.

A daemon thread (``_scheduler``) wakes every ``SCHEDULER_TICK_SECONDS``,
enqueues a poll for every subscription whose ``next_poll`` has passed,
applies the retention limits (``KEEP_DAYS`` / ``KEEP_COUNT``) and once a day
updates yt-dlp (``YTDLP_UPDATE_HOURS``).
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import UTC, datetime
from queue import Queue
from urllib.parse import urlsplit

import notify

DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "downloads")
STATE_DIR = os.environ.get("STATE_DIR", "state")
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", str(60 * 60)))
SCHEDULER_TICK_SECONDS = int(os.environ.get("SCHEDULER_TICK_SECONDS", "60"))
# LAME VBR quality, 0 (largest) to 9. 5 is about 130 kbps, plenty for speech.
AUDIO_QUALITY = os.environ.get("AUDIO_QUALITY", "5")
# What an episode's audio is:
#   m4a        YouTube's own 128 kbps AAC stream, kept as it is. Nothing is
#              re-encoded, so adding takes seconds and no quality is lost.
#   m4a-small  YouTube's 48 kbps AAC stream, also kept as it is: about a third
#              of the size, fine for speech.
#   mp3        re-encode to mp3 at AUDIO_QUALITY (minutes for a long video).
AUDIO_FORMAT = os.environ.get("AUDIO_FORMAT", "m4a").lower()
AUDIO_EXTS = (".m4a", ".mp3")
# How many entries from the top of a channel are looked at on each poll (0 = all).
SUB_MAX_ITEMS = int(os.environ.get("SUB_MAX_ITEMS", "10"))
# Retention, both off by default: drop episodes older than KEEP_DAYS, and keep
# only the newest KEEP_COUNT.
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "0"))
KEEP_COUNT = int(os.environ.get("KEEP_COUNT", "0"))
RETRY_DELAY_SECONDS = int(os.environ.get("RETRY_DELAY_SECONDS", "60"))
# YouTube changes break old yt-dlp builds and the container can run for weeks,
# so yt-dlp updates itself this often while the server runs (0 = never).
YTDLP_UPDATE_HOURS = float(os.environ.get("YTDLP_UPDATE_HOURS", "24"))
YTDLP_STATUS: dict = {"version": None, "checked": None, "result": None, "failures": 0}
# A failed update (often GitHub's rate limit for the home address) is retried
# hourly; ntfy hears about it only after this many failures in a row.
YTDLP_RETRY_HOURS = 1
# SponsorBlock (https://sponsor.ajay.app): segments of these categories are cut
# out of the audio. Comma list, empty = off. Others: interaction, preview,
# filler, music_offtopic.
SPONSORBLOCK_REMOVE = os.environ.get("SPONSORBLOCK_REMOVE", "sponsor,selfpromo,intro,outro").strip()
SPONSORBLOCK_API = os.environ.get("SPONSORBLOCK_API", "https://sponsor.ajay.app").rstrip("/")
SPONSORBLOCK_MIN_GAIN = 5  # seconds; smaller changes are votes nudging a segment, not worth a re-fetch
# After SponsorBlock, the ends of each episode are trimmed: a first or last
# chapter titled like an intro or outro (CHAPTER_CUT, a regex; empty = off) no
# longer than CHAPTER_CUT_MAX_SECONDS - longer "Intro" chapters are usually the
# start of the talk - and then music or silence before the first and after the
# last speech within MUSIC_TRIM_WINDOW seconds of each end (0 = off).
CHAPTER_CUT = os.environ.get(
    "CHAPTER_CUT",
    r"(?i)^\W*((show|video|stream)\s+)?(intro|outro|theme( song)?|end ?(card|screen)|credits)\W*$",
).strip()
CHAPTER_CUT_MAX_SECONDS = float(os.environ.get("CHAPTER_CUT_MAX_SECONDS", "120"))
MUSIC_TRIM_WINDOW = float(os.environ.get("MUSIC_TRIM_WINDOW", "180"))
VAD_MODEL = os.environ.get("VAD_MODEL", "/opt/silero_vad.onnx")  # Silero VAD, see the Dockerfile
_VAD_FRAME = 512 / 16000  # seconds of audio per speech probability
_vad_session = None
_vad_lock = threading.Lock()
YTDLP_NOTIFY_AFTER = 6
# Sites a download or subscription may point at (the host or any subdomain). "*" = any site.
ALLOWED_HOSTS = [
    h.strip().lower()
    for h in os.environ.get("ALLOWED_HOSTS", "youtube.com,youtu.be,youtube-nocookie.com").split(",")
    if h.strip()
]
URL_RULE = "url must be an http(s) address on an allowed site (" + ", ".join(ALLOWED_HOSTS) + ")"
MAX_ATTEMPTS = 2
TASK_HISTORY = 200

# ID3 album tag written into every mp3; rss_downloader uses the same value as the feed title.
FEED_TITLE = os.environ.get("FEED_TITLE", "YouTube Podcast")

# yt-dlp works in a per-task folder under INCOMING_DIR; finished episodes are moved
# up into DOWNLOAD_DIR. The feed lists every mp3 in DOWNLOAD_DIR, so a file must
# never be there half-written.
INCOMING_DIR = os.path.join(DOWNLOAD_DIR, ".incoming")

SUBSCRIPTIONS_FILE = os.path.join(STATE_DIR, "subscriptions.json")
ARCHIVE_FILE = os.path.join(STATE_DIR, "archive.txt")
TASKS_FILE = os.path.join(STATE_DIR, "tasks.json")

VIDEO_QUEUE: "Queue[dict]" = Queue()
SUB_QUEUE: "Queue[dict]" = Queue()
TASKS: dict[str, dict] = {}
TASKS_LOCK = threading.Lock()
_SAVE_LOCK = threading.Lock()
# What yt-dlp printed for each task, newest LOG_LINES lines. Kept apart from the
# task itself so the task list stays small; the admin page fetches it on demand.
TASK_LOGS: dict[str, deque] = {}
LOG_LINES = 400
# The yt-dlp process of each running task, so a task can be stopped.
PROCS: dict[str, subprocess.Popen] = {}

SUBSCRIPTIONS: dict[str, dict] = {}
SUBS_LOCK = threading.Lock()

STATUS_QUEUED = "queued"
STATUS_DOWNLOADING = "downloading"
STATUS_DONE = "done"
STATUS_ERROR = "error"
STATUS_CANCELLED = "cancelled"
_PENDING = (STATUS_QUEUED, STATUS_DOWNLOADING)

TYPE_VIDEO = "video"
TYPE_SUBSCRIPTION = "subscription"
TYPE_RETRIM = "retrim"  # fetch an episode again so newly submitted SponsorBlock segments are cut

# Fields of yt-dlp's info.json the feed uses; the rest (formats, heatmaps,
# automatic captions - hundreds of KB) is dropped when an episode is published.
_INFO_KEYS = (
    "id", "title", "description", "duration", "epoch", "timestamp", "upload_date",
    "channel", "uploader", "channel_url", "uploader_url", "webpage_url", "thumbnail",
)
ARCHIVED_FILE = os.path.join(STATE_DIR, "archived.json")  # written by pocketcasts.py


def _now_iso() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z"


def is_valid_url(url: str) -> bool:
    """Only http(s) URLs on an allowed site are handed to yt-dlp.

    Anything not starting with http(s):// could be read as an option, and an
    unrestricted host would let a request make this box fetch from inside the
    home network.
    """
    if not re.match(r"https?://[^\s]+$", url, flags=re.IGNORECASE):
        return False
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if "*" in ALLOWED_HOSTS:
        return bool(host)
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS)


_CHANNEL_PATH = re.compile(r"^/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)(?:/[^/]*)?/?$")


def normalize_subscription_url(url: str) -> str:
    """A YouTube channel address in any form becomes that channel's Videos tab.

    Given the bare channel address, yt-dlp walks the Videos, Live and Shorts
    tabs. A subscription follows uploads only, so every channel address
    (bare, /featured, /streams, /shorts, ...) is pointed at /videos. Playlists
    and anything that is not a channel are returned unchanged.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    match = _CHANNEL_PATH.match(parts.path)
    if not match or "list=" in parts.query or not (host == "youtube.com" or host.endswith(".youtube.com")):
        return url
    return f"https://www.youtube.com/{match.group(1)}/videos"


def download_problem(url: str) -> str:
    """Why this address cannot be added as a single video, or an empty string.

    A channel or playlist address handed to the single-video path makes yt-dlp
    fetch everything behind it - a whole channel as one task.
    """
    if not is_valid_url(url):
        return URL_RULE
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    on_youtube = host == "youtube.com" or host.endswith(".youtube.com")
    if on_youtube and (_CHANNEL_PATH.match(parts.path) or parts.path.rstrip("/") == "/playlist"):
        return "that is a channel or playlist address - use Subscribe for it"
    return ""


def _ensure_dirs() -> None:
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    os.makedirs(INCOMING_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)


def _write_json(path: str, data) -> None:
    # One temp file per thread: with a shared name, one save can move the file away
    # while another is still writing it.
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Task tracking
# ---------------------------------------------------------------------------

def queue_length() -> int:
    return VIDEO_QUEUE.qsize() + SUB_QUEUE.qsize()


def _queue_for(task: dict) -> "Queue[dict]":
    return VIDEO_QUEUE if task["type"] == TYPE_VIDEO else SUB_QUEUE


def _save_tasks() -> None:
    """Persist tasks that still have work to do, so a restart does not drop them."""
    # Held from snapshot to write, so an older snapshot never replaces a newer one.
    with _SAVE_LOCK:
        with TASKS_LOCK:
            pending = [dict(t) for t in TASKS.values() if t["status"] in _PENDING]
        try:
            _write_json(TASKS_FILE, pending)
        except OSError as e:
            print(f"[tasks] failed to save {TASKS_FILE}: {e}", flush=True)


def _load_tasks() -> None:
    """Re-queue whatever was queued or mid-download when the process last stopped."""
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            pending = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    for task in pending:
        if task["type"] == TYPE_SUBSCRIPTION:
            # The subscription may have been removed or re-pointed since the poll was queued.
            sub = SUBSCRIPTIONS.get(task.get("subscription_id", ""))
            if not sub:
                continue
            task["url"], task["max_items"] = sub["url"], sub.get("max_items", 0)
        elif download_problem(task["url"]):
            # Queued before channel and playlist addresses were refused as single videos.
            print(f"[tasks] dropped {task['url']}: {download_problem(task['url'])}", flush=True)
            shutil.rmtree(os.path.join(INCOMING_DIR, task["id"]), ignore_errors=True)
            continue
        task["status"] = STATUS_QUEUED
        with TASKS_LOCK:
            TASKS[task["id"]] = task
        _queue_for(task).put(task)
    if pending:
        print(f"[tasks] re-queued {len(pending)} task(s) from {TASKS_FILE}", flush=True)


def _set(task: dict, **fields) -> None:
    with TASKS_LOCK:
        task.update(fields)
    _save_tasks()


def _record_task(task: dict) -> None:
    with TASKS_LOCK:
        TASKS[task["id"]] = task
        finished = [t for t in TASKS.values() if t["status"] not in _PENDING]
        for old in finished[:-TASK_HISTORY]:
            del TASKS[old["id"]]
            TASK_LOGS.pop(old["id"], None)
    _queue_for(task).put(task)
    _save_tasks()


def enqueue_download(url: str) -> str:
    """Queue a single-video download. Returns the new task id."""
    task = {
        "id": str(uuid.uuid4()),
        "type": TYPE_VIDEO,
        "url": url,
        "status": STATUS_QUEUED,
        "created": _now_iso(),
        "attempts": 0,
        "filename": None,
        "error": None,
    }
    _record_task(task)
    return str(task["id"])


def _view(task: dict) -> dict:
    """A copy of the task for the API, with how long its current step has been running."""
    view = dict(task)
    converting = view.pop("converting", None)
    if view["status"] == STATUS_DOWNLOADING and view.get("progress_at"):
        view["progress_age"] = max(0, int(time.time() - view["progress_at"]))
        # ffmpeg prints nothing while it converts; the growing mp3 is the progress.
        if converting:
            try:
                view["converted_bytes"] = os.path.getsize(converting)
            except OSError:
                pass
    return view


def get_task(task_id: str) -> dict | None:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        return _view(task) if task else None


def list_tasks() -> list[dict]:
    with TASKS_LOCK:
        return [_view(t) for t in TASKS.values()]


def cancel_task(task_id: str) -> str | None:
    """Stop a queued or running task. Returns its status afterwards, None if unknown."""
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return None
        if task["status"] not in _PENDING:
            return task["status"]
        task["cancelled"] = True
        proc = PROCS.get(task_id)
        if task["status"] == STATUS_QUEUED:
            # nothing is running yet; the worker skips it when its turn comes
            task["status"], task["ended"] = STATUS_CANCELLED, _now_iso()
    if proc:
        proc.kill()  # the worker sees yt-dlp end and marks the task cancelled
    _save_tasks()
    return STATUS_CANCELLED


def get_task_log(task_id: str) -> dict | None:
    """The command yt-dlp was started with and the lines it has printed so far."""
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return None
        return {**_view(task), "lines": list(TASK_LOGS.get(task_id, ()))}


# ---------------------------------------------------------------------------
# Subscriptions (playlists/channels polled on a schedule)
# ---------------------------------------------------------------------------

def _load_subscriptions() -> None:
    if not os.path.exists(SUBSCRIPTIONS_FILE):
        return
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        repointed = False
        with SUBS_LOCK:
            SUBSCRIPTIONS.clear()
            for sub in data:
                videos_url = normalize_subscription_url(sub["url"])
                if videos_url != sub["url"]:
                    # Saved before channel addresses were pointed at the Videos tab:
                    # fix it, drop what the old address left in staging, poll again now.
                    print(f"[subs] {sub['url']} -> {videos_url}", flush=True)
                    sub["url"], sub["next_poll"] = videos_url, 0.0
                    shutil.rmtree(os.path.join(INCOMING_DIR, "sub-" + sub["id"]), ignore_errors=True)
                    repointed = True
                SUBSCRIPTIONS[sub["id"]] = sub
    except (OSError, json.JSONDecodeError) as e:
        print(f"[subs] failed to load {SUBSCRIPTIONS_FILE}: {e}", flush=True)
        return
    if repointed:
        _save_subscriptions()


def _save_subscriptions() -> None:
    _ensure_dirs()
    with SUBS_LOCK:
        data = list(SUBSCRIPTIONS.values())
    _write_json(SUBSCRIPTIONS_FILE, data)


def list_subscriptions() -> list[dict]:
    with SUBS_LOCK:
        return [dict(s) for s in SUBSCRIPTIONS.values()]


def get_subscription(sub_id: str) -> dict | None:
    with SUBS_LOCK:
        sub = SUBSCRIPTIONS.get(sub_id)
        return dict(sub) if sub else None


def add_subscription(
    url: str, interval_seconds: int | None = None, max_items: int | None = None
) -> dict:
    """Register a playlist/channel URL for periodic polling.

    The first poll is scheduled immediately (``next_poll`` = now). The
    background scheduler will pick it up within ``SCHEDULER_TICK_SECONDS``.

    A channel address is stored as that channel's Videos tab (see
    ``normalize_subscription_url``), so Shorts and live streams are left out.
    Subscribing to something already subscribed returns the existing entry.

    ``max_items`` is how many entries from the top of the list each poll looks
    at (0 = all). Channels list newest first, so the default keeps a new
    subscription from pulling the whole back catalogue. Playlists are finite
    and usually grow at the end, so they default to all.
    """
    url = normalize_subscription_url(url)
    with SUBS_LOCK:
        existing = next((dict(s) for s in SUBSCRIPTIONS.values() if s["url"] == url), None)
    if existing:
        return existing  # already subscribed: nothing to add
    if max_items is None:
        max_items = 0 if "list=" in url else SUB_MAX_ITEMS
    sub = {
        "id": str(uuid.uuid4()),
        "url": url,
        "interval_seconds": int(interval_seconds or POLL_INTERVAL_SECONDS),
        "max_items": max(0, int(max_items)),
        "added": _now_iso(),
        "last_poll": None,
        "last_result": None,
        "last_task_id": None,
        "next_poll": 0.0,  # epoch seconds; 0 = poll immediately
    }
    sub_id = str(sub["id"])
    with SUBS_LOCK:
        SUBSCRIPTIONS[sub_id] = sub
    _save_subscriptions()
    return dict(sub)


def remove_subscription(sub_id: str) -> bool:
    with SUBS_LOCK:
        if sub_id not in SUBSCRIPTIONS:
            return False
        del SUBSCRIPTIONS[sub_id]
    _save_subscriptions()
    shutil.rmtree(os.path.join(INCOMING_DIR, "sub-" + sub_id), ignore_errors=True)
    return True


def set_subscription_items(sub_id: str, max_items: int) -> dict | None:
    """Change how many entries from the top of the list each poll looks at (0 = all)."""
    with SUBS_LOCK:
        sub = SUBSCRIPTIONS.get(sub_id)
        if not sub:
            return None
        sub["max_items"] = max(0, int(max_items))
    _save_subscriptions()
    return get_subscription(sub_id)


def check_subscription_now(sub_id: str) -> str | None:
    """Poll a subscription now instead of at its next interval. Returns the poll's task id.

    If a poll of it is already queued or running, that one is returned.
    """
    sub = get_subscription(sub_id)
    if not sub:
        return None
    with TASKS_LOCK:
        pending = next((t["id"] for t in TASKS.values()
                        if t.get("subscription_id") == sub_id and t["status"] in _PENDING), None)
    if pending:
        return str(pending)
    _update_subscription(sub_id, next_poll=time.time() + sub["interval_seconds"])
    return _enqueue_subscription_poll(sub)


def _update_subscription(sub_id: str, **fields) -> None:
    with SUBS_LOCK:
        sub = SUBSCRIPTIONS.get(sub_id)
        if not sub:
            return
        sub.update(fields)
    _save_subscriptions()


def _enqueue_subscription_poll(sub: dict) -> str:
    task = {
        "id": str(uuid.uuid4()),
        "type": TYPE_SUBSCRIPTION,
        "subscription_id": sub["id"],
        "url": sub["url"],
        "max_items": sub.get("max_items", 0),
        "status": STATUS_QUEUED,
        "created": _now_iso(),
        "attempts": 0,
        "downloaded": [],
        "error": None,
    }
    _record_task(task)
    return str(task["id"])


# ---------------------------------------------------------------------------
# Episodes on disk: publishing, deleting, retention
# ---------------------------------------------------------------------------

_ARCHIVE_CACHE: dict = {"mtime": None, "ids": frozenset()}


def subscription_video_ids() -> frozenset:
    """Ids of the videos that arrived through a subscription (yt-dlp's archive file)."""
    try:
        mtime = os.stat(ARCHIVE_FILE).st_mtime
    except OSError:
        return frozenset()
    if _ARCHIVE_CACHE["mtime"] != mtime:
        with open(ARCHIVE_FILE, "r", encoding="utf-8") as f:
            ids = frozenset(line.split()[-1] for line in f if line.strip())
        _ARCHIVE_CACHE.update(mtime=mtime, ids=ids)
    return _ARCHIVE_CACHE["ids"]


def _trim_info(info_path: str, ends: dict | None = None) -> None:
    """Rewrite yt-dlp's info.json keeping only what the feed needs.

    ``ends`` is what _trim_ends cut, if anything; its duration and chapters are
    those of the finished file.
    """
    try:
        with open(info_path, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    slim = {k: info[k] for k in _INFO_KEYS if info.get(k) is not None}
    # yt-dlp writes info.json before it cuts the SponsorBlock segments, so its
    # duration and chapter times are those of the uncut video.
    cuts = _merge_cuts([(c.get("start_time") or 0, c.get("end_time") or 0)
                        for c in (info.get("sponsorblock_chapters") or [])])
    if cuts:
        slim["sponsorblock"] = [[round(s, 3), round(e, 3)] for s, e in cuts]
    if cuts and slim.get("duration"):
        slim["duration"] = max(0, round(slim["duration"] - sum(e - s for s, e in cuts)))
    slim["chapters"] = [
        {"start_time": _after_cuts(c.get("start_time") or 0, cuts), "title": c.get("title") or ""}
        for c in (info.get("chapters") or [])
        # a chapter that was cut out entirely
        if not any(s <= (c.get("start_time") or 0) and (c.get("end_time") or 0) <= e for s, e in cuts)
    ]
    if ends:
        slim["duration"] = round(ends["duration"])
        slim["chapters"] = [{"start_time": round(c["start"], 3), "title": c["title"]} for c in ends["chapters"]]
        slim["trimmed"] = [round(ends["head"], 1), round(ends["tail"], 1)]
    _write_json(info_path, slim)


def _merge_cuts(spans) -> list[tuple[float, float]]:
    """Sorted, non-overlapping (start, end) spans."""
    merged: list[tuple[float, float]] = []
    for s, e in sorted((float(s), float(e)) for s, e in spans if e > s):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _after_cuts(t: float, cuts) -> float:
    """Where second ``t`` of the uncut video lands once ``cuts`` are removed."""
    return round(max(0.0, t - sum(min(e, t) - s for s, e in cuts if s < t)), 3)


def _probe(path: str) -> tuple[float, list[dict]]:
    """Duration and chapters ({"start", "end", "title"}) of an audio file."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-show_chapters", "-of", "json", path],
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout
    data = json.loads(out)
    chapters = [{"start": float(c["start_time"]), "end": float(c["end_time"]),
                 "title": (c.get("tags") or {}).get("title", "")} for c in data.get("chapters") or []]
    return float(data["format"]["duration"]), chapters


def _chapter_ends(chapters: list[dict], duration: float) -> tuple[float, float]:
    """Where the audio should start and end once an intro or outro chapter is cut."""
    start, end = 0.0, duration
    if not CHAPTER_CUT or len(chapters) < 2:
        return start, end
    rx = re.compile(CHAPTER_CUT)
    first, last = chapters[0], chapters[-1]
    if rx.search(first["title"]) and first["end"] - first["start"] <= CHAPTER_CUT_MAX_SECONDS:
        start = first["end"]
    if rx.search(last["title"]) and last["end"] - last["start"] <= CHAPTER_CUT_MAX_SECONDS:
        end = last["start"]
    return start, end


def _speech_probs(path: str, start: float, seconds: float, until_speech: bool = False) -> list[float] | None:
    """Silero VAD speech probability for each 32 ms of a stretch of the file; None if it can't run.

    With ``until_speech`` it stops after the first two seconds of mostly speech.
    """
    global _vad_session
    try:
        import numpy as np
        import onnxruntime  # type: ignore[import-untyped]
    except ImportError:
        return None
    if not os.path.isfile(VAD_MODEL):
        return None
    with _vad_lock:
        if _vad_session is None:
            opts = onnxruntime.SessionOptions()
            opts.inter_op_num_threads = opts.intra_op_num_threads = 1
            _vad_session = onnxruntime.InferenceSession(VAD_MODEL, sess_options=opts,
                                                        providers=["CPUExecutionProvider"])
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", path,
         "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True, check=True, timeout=600,
    ).stdout
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
    # The model takes 512 new samples plus the last 64 of the previous chunk.
    state = np.zeros((2, 1, 128), dtype=np.float32)
    context = np.zeros((1, 64), dtype=np.float32)
    sr = np.array(16000, dtype=np.int64)
    probs: list[float] = []
    two_seconds = int(2 / _VAD_FRAME)
    recent = 0  # frames of speech among the last two seconds
    for i in range(0, len(audio) - 511, 512):
        x = np.concatenate([context, audio[None, i:i + 512]], axis=1)
        out, state = _vad_session.run(None, {"input": x, "state": state, "sr": sr})
        context = x[:, -64:]
        probs.append(float(out[0][0]))
        recent += (probs[-1] >= 0.5) - (len(probs) > two_seconds and probs[-1 - two_seconds] >= 0.5)
        if until_speech and recent * 2 >= two_seconds:
            break
    return probs


def _speech_span(probs: list[float]) -> tuple[float, float] | None:
    """Seconds from the start of the stretch to where speech first begins and last ends.

    Speech is a frame the model scores 0.5 or more with at least half of the
    second after it (or, for the end, before it) speech too, so a word sung
    over the theme or a cough in the silence doesn't count.
    """
    speech = [p >= 0.5 for p in probs]
    span = int(1 / _VAD_FRAME)
    first = next((i for i in range(len(speech)) if speech[i] and sum(speech[i:i + span]) * 2 >= span), None)
    if first is None:
        return None
    last = next(j for j in range(len(speech) - 1, -1, -1)
                if speech[j] and sum(speech[max(0, j - span + 1):j + 1]) * 2 >= span)
    return first * _VAD_FRAME, (last + 1) * _VAD_FRAME


def _trim_ends(path: str) -> dict | None:
    """Cut an intro/outro chapter and music or silence off the ends of a finished download.

    Returns {"duration", "chapters", "head", "tail"} of the result, or None if
    nothing was cut. Anything going wrong leaves the file as it was.
    """
    if not CHAPTER_CUT and MUSIC_TRIM_WINDOW <= 0:
        return None
    try:
        duration, chapters = _probe(path)
        start, end = _chapter_ends(chapters, duration)
        if MUSIC_TRIM_WINDOW > 0:
            window = min(MUSIC_TRIM_WINDOW, (end - start) / 2)
            head = _speech_probs(path, start, window, until_speech=True)
            span = _speech_span(head) if head else None
            if span:  # no speech at all in the window: leave it, it may be a long cold open
                start += max(0.0, span[0] - 0.3)
            # Most episodes talk until the last few seconds: look at the last 30 first.
            for seconds in sorted({min(30.0, window), window}):
                tail = _speech_probs(path, end - seconds, seconds)
                span = _speech_span(tail) if tail else None
                if span:
                    end = min(end, end - seconds + span[1] + 0.5)
                    break
        if start < 1 and duration - end < 1:
            return None
        if end - start < duration / 2:  # never take half an episode for an intro and outro
            print(f"[trim] {os.path.basename(path)}: refusing to cut {start:.0f}s-{end:.0f}s of {duration:.0f}s",
                  flush=True)
            return None
        kept = [{"start": max(0.0, c["start"] - start), "end": min(c["end"], end) - start, "title": c["title"]}
                for c in chapters if c["end"] > start + 0.5 and c["start"] < end - 0.5]
        meta = path + ".chapters.txt"
        with open(meta, "w", encoding="utf-8") as f:
            f.write(";FFMETADATA1\n")
            for c in kept:
                title = re.sub(r"([=;#\\\n])", r"\\\1", c["title"])
                f.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={int(c['start'] * 1000)}\n"
                        f"END={int(c['end'] * 1000)}\ntitle={title}\n")
        stem, ext = os.path.splitext(path)
        out = stem + ".trimmed" + ext
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", path,
               "-f", "ffmetadata", "-i", meta, "-map", "0:a", "-map", "0:v?", "-map_metadata", "0",
               "-map_chapters", "1" if kept else "-1", "-c", "copy", "-disposition:v", "attached_pic"]
        if ext.lower() == ".m4a":
            cmd += ["-movflags", "+faststart"]
        try:
            subprocess.run([*cmd, out], capture_output=True, text=True, check=True, timeout=600)
            new_duration = _probe(out)[0]
            os.replace(out, path)
        finally:
            for leftover in (meta, out):
                if os.path.exists(leftover):
                    os.remove(leftover)
    except Exception as e:  # noqa: BLE001 - trimming is a nicety; publish the episode regardless
        detail = getattr(e, "stderr", "") or ""
        print(f"[trim] {os.path.basename(path)}: left as is ({e} {str(detail)[-300:]})", flush=True)
        return None
    print(f"[trim] {os.path.basename(path)}: cut {start:.1f}s from the start, {duration - end:.1f}s from the end",
          flush=True)
    return {"duration": new_duration, "chapters": kept, "head": start, "tail": duration - end}


def _publish(incoming_audio: str) -> str | None:
    """Move a finished episode from its staging folder into DOWNLOAD_DIR.

    Sidecars go first and the audio last, so the feed never shows an episode
    without its metadata. Returns the published audio path.
    """
    stem, audio_ext = os.path.splitext(os.path.basename(incoming_audio))
    audio_ext = audio_ext.lower()
    if audio_ext not in AUDIO_EXTS or not os.path.exists(incoming_audio):
        return None
    workdir = os.path.dirname(incoming_audio)
    _trim_info(os.path.join(workdir, stem + ".info.json"), _trim_ends(incoming_audio))
    for ext in (".info.json", ".jpg", audio_ext):
        src = os.path.join(workdir, stem + ext)
        if os.path.exists(src):
            os.replace(src, os.path.join(DOWNLOAD_DIR, stem + ext))
    # the same video fetched again in the other format replaces the old file
    for other in AUDIO_EXTS:
        if other != audio_ext:
            try:
                os.remove(os.path.join(DOWNLOAD_DIR, stem + other))
            except FileNotFoundError:
                pass
    return os.path.join(DOWNLOAD_DIR, stem + audio_ext)


def _episodes_on_disk() -> list[dict]:
    """Every published episode as ``{"stem", "video_id", "added"}``, newest first."""
    if not os.path.isdir(DOWNLOAD_DIR):
        return []
    found = []
    for fn in os.listdir(DOWNLOAD_DIR):
        if not fn.lower().endswith(AUDIO_EXTS):
            continue
        stem = os.path.splitext(fn)[0]
        info: dict = {}
        try:
            with open(os.path.join(DOWNLOAD_DIR, stem + ".info.json"), "r", encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
        try:
            mtime = os.path.getmtime(os.path.join(DOWNLOAD_DIR, fn))
        except OSError:
            continue
        found.append({
            "stem": stem,
            "video_id": str(info.get("id") or fn),
            "added": info.get("epoch") or mtime,
        })
    found.sort(key=lambda e: e["added"], reverse=True)
    return found


def _remove_files(stem: str) -> None:
    for ext in (*AUDIO_EXTS, ".jpg", ".info.json"):
        try:
            os.remove(os.path.join(DOWNLOAD_DIR, stem + ext))
        except FileNotFoundError:
            pass


def delete_episode(video_id: str) -> bool:
    """Remove an episode's mp3, cover and info.json. Returns False if there is no such episode."""
    stems = [e["stem"] for e in _episodes_on_disk() if e["video_id"] == video_id]
    for stem in stems:
        _remove_files(stem)
    return bool(stems)


def prune() -> list[str]:
    """Apply KEEP_DAYS / KEEP_COUNT. Returns the stems that were removed."""
    if KEEP_DAYS <= 0 and KEEP_COUNT <= 0:
        return []
    episodes = _episodes_on_disk()
    doomed = episodes[KEEP_COUNT:] if KEEP_COUNT > 0 else []
    if KEEP_DAYS > 0:
        cutoff = time.time() - KEEP_DAYS * 86400
        doomed += [e for e in episodes if e["added"] < cutoff and e not in doomed]
    for ep in doomed:
        _remove_files(ep["stem"])
        print(f"[retention] removed {ep['stem']}", flush=True)
    return [e["stem"] for e in doomed]


# ---------------------------------------------------------------------------
# yt-dlp invocations
# ---------------------------------------------------------------------------

# Square, blurred-fill version of the 16:9 YouTube thumbnail: podcast apps expect square art.
_SQUARE_THUMB = (
    "ThumbnailsConvertor+ffmpeg_o:-filter_complex "
    "[0:v]split[a][b];"
    "[a]scale=1400:1400:force_original_aspect_ratio=increase,crop=1400:1400,boxblur=40:5[bg];"
    "[b]scale=1400:-2[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2 -q:v 3"
)


def _audio_args() -> list[str]:
    """Which stream to take and what to turn it into (see AUDIO_FORMAT)."""
    if AUDIO_FORMAT == "mp3":
        return ["-x", "--audio-format", "mp3", "--audio-quality", AUDIO_QUALITY]
    # Among same-quality streams yt-dlp prefers the original language over dubs.
    small = "bestaudio[ext=m4a][abr<=64]/" if AUDIO_FORMAT == "m4a-small" else ""
    return [
        "-f", small + "bestaudio[ext=m4a]/bestaudio",
        # A no-op when the stream already is m4a; converts only if YouTube had none.
        "-x", "--audio-format", "m4a",
        # Index at the front of the file, so a player can start before it has all of it.
        "--ppa", "Metadata+ffmpeg_o:-movflags +faststart",
    ]


def _ytdlp_common_args(workdir: str, sponsorblock: bool = True) -> list[str]:
    """Options shared by single and playlist downloads.

    Each episode ends up as three files with the same stem: the audio (``.m4a``
    or ``.mp3``, with tags, chapters and cover art embedded), ``.jpg`` (the same
    square cover, served at ``/thumb/``) and ``.info.json`` (source of the RSS
    item metadata).
    """
    # "%(xx|literal)s" is yt-dlp's way to set a metadata field to a fixed string.
    album = FEED_TITLE.replace("%", "").replace(")", "").replace("|", "")
    # yt-dlp asks SponsorBlock with the first characters of the video id's hash,
    # so the service does not learn which video it is.
    cut = ["--sponsorblock-remove", SPONSORBLOCK_REMOVE] if sponsorblock and SPONSORBLOCK_REMOVE else []
    return [
        *_audio_args(),
        *cut,
        "--embed-metadata",
        "--embed-chapters",
        "--embed-thumbnail",
        "--write-thumbnail",
        "--convert-thumbnails", "jpg",
        "--ppa", _SQUARE_THUMB,
        "--parse-metadata", f"%(xx|{album})s:%(meta_album)s",
        "--parse-metadata", "%(xx|Podcast)s:%(meta_genre)s",
        "--write-info-json",
        "--no-write-playlist-metafiles",  # no info.json/cover for the playlist or channel itself
        "-o", os.path.join(workdir, "%(title)s [%(id)s].%(ext)s"),
        "--print", "after_move:filepath",
        # --print makes yt-dlp quiet; turn its normal output back on, with one
        # progress line per update, so the admin page can show what it is doing.
        "--no-quiet", "--progress", "--newline",
        "--encoding", "utf-8",  # what _run_ytdlp decodes, whatever the platform's default is
    ]


def _prepare_workdir(workdir: str) -> None:
    """Create the staging folder and drop mp3s left there by an interrupted run.

    yt-dlp treats an existing mp3 as a finished conversion and would hand back
    the truncated file. Source downloads (.webm, .part) are kept so a retry
    can resume.
    """
    _ensure_dirs()
    os.makedirs(workdir, exist_ok=True)
    for fn in os.listdir(workdir):
        if fn.lower().endswith(".mp3"):
            os.remove(os.path.join(workdir, fn))


def _run_ytdlp(cmd: list[str], task: dict, timeout: int, workdir: str = "") -> tuple[list[str], str]:
    """Run yt-dlp, keeping its command line and live output on the task.

    Every line it prints goes into the task's log, and the newest line is the
    task's ``progress`` (with the staging folder cut out of it, to keep it
    readable). A line that is the path of a finished mp3 is published
    right away, so a playlist's episodes appear one by one instead of all at
    the end. Returns the published paths and, if yt-dlp exited non-zero, its
    error text.
    """
    log: deque = deque(maxlen=LOG_LINES)
    with TASKS_LOCK:
        TASK_LOGS[task["id"]] = log
        task["command"] = shlex.join(cmd)
        task["progress"], task["progress_at"] = "starting yt-dlp", time.time()
    paths: list[str] = []
    errors: list[str] = []
    # stderr is merged into stdout: one stream in the order things happened, and
    # no second pipe that could fill up and stall yt-dlp.
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    killer = threading.Timer(timeout, proc.kill)
    killer.start()
    with TASKS_LOCK:
        PROCS[task["id"]] = proc
    try:
        for raw in proc.stdout or []:
            line = raw.rstrip()
            if not line:
                continue
            published = _publish(line)
            if published:
                paths.append(published)
                line = "published " + os.path.basename(published)
            elif line.startswith("ERROR:"):
                errors.append(line)
            marker = "[ExtractAudio] Destination: "
            with TASKS_LOCK:
                log.append(line)
                task["converting"] = line[len(marker):] if line.startswith(marker) else None
                short = line.replace(workdir + os.sep, "") if workdir else line
                task["progress"], task["progress_at"] = short[:300], time.time()
        proc.wait()
    finally:
        killer.cancel()
        with TASKS_LOCK:
            PROCS.pop(task["id"], None)
    if task.get("cancelled"):
        raise RuntimeError("stopped")
    error = ""
    if proc.returncode != 0:
        error = "\n".join(errors)[-2000:] or "\n".join(list(log)[-5:]) or "yt-dlp failed"
    return paths, error


def _ytdlp_single(task: dict, workdir: str) -> str | None:
    """Download one video; returns the published mp3 path or None."""
    _prepare_workdir(workdir)
    # --playlist-items 1 is a backstop: whatever the address turns out to be, one item at most.
    # If SponsorBlock was what failed last time, the retry goes without it.
    sponsorblock = "SponsorBlock" not in (task.get("error") or "")
    cmd = ["yt-dlp", *_ytdlp_common_args(workdir, sponsorblock), "--no-playlist", "--playlist-items", "1",
           "--", task["url"]]
    paths, error = _run_ytdlp(cmd, task, 60 * 60, workdir)
    if error and not paths:
        raise RuntimeError(error)
    return paths[-1] if paths else None


def _ytdlp_playlist(task: dict, workdir: str) -> list[str]:
    """Download every new item in a playlist/channel. Returns paths of newly published mp3s.

    Uses ``--download-archive`` so previously-downloaded video IDs are skipped.
    """
    _prepare_workdir(workdir)
    cmd = [
        "yt-dlp",
        *_ytdlp_common_args(workdir),
        "--ignore-errors",
        "--yes-playlist",
        "--download-archive", ARCHIVE_FILE,
        # Members-only videos cannot be fetched; skip them quietly instead of
        # failing the poll every hour.
        "--match-filter", "availability!=subscriber_only",
    ]
    max_items = int(task.get("max_items") or 0)
    if max_items > 0:
        cmd += ["--playlist-end", str(max_items)]
    cmd += ["--", task["url"]]
    paths, error = _run_ytdlp(cmd, task, 60 * 60 * 6, workdir)
    # With --ignore-errors yt-dlp may exit non-zero even with partial success;
    # report the error only if nothing landed.
    if error and not paths:
        raise RuntimeError(error)
    return paths


# ---------------------------------------------------------------------------
# Workers + scheduler
# ---------------------------------------------------------------------------

def _handle_video_task(task: dict) -> None:
    workdir = os.path.join(INCOMING_DIR, task["id"])
    final_path = _ytdlp_single(task, workdir)
    if not final_path:
        raise RuntimeError("No mp3 produced")
    task["filename"] = os.path.basename(final_path)
    shutil.rmtree(workdir, ignore_errors=True)


def _handle_retrim_task(task: dict) -> None:
    """Fetch an episode again, now with its SponsorBlock segments cut, in place of the old file."""
    workdir = os.path.join(INCOMING_DIR, task["id"])
    final_path = _ytdlp_single(task, workdir)
    if not final_path:
        raise RuntimeError("No audio produced")
    stem = os.path.splitext(os.path.basename(final_path))[0]
    # Keep its place in the feed: a hand-added episode is dated by when it was added.
    info_path = os.path.join(DOWNLOAD_DIR, stem + ".info.json")
    try:
        with open(info_path, encoding="utf-8") as f:
            info = json.load(f)
        info["epoch"] = task["added"]
        _write_json(info_path, info)
    except (OSError, json.JSONDecodeError):
        pass
    if stem != task["stem"]:  # the title changed on YouTube since
        _remove_files(task["stem"])
    task["filename"] = os.path.basename(final_path)
    shutil.rmtree(workdir, ignore_errors=True)


def _sponsor_segments(video_id: str) -> list[tuple[float, float]] | None:
    """Current SponsorBlock cuts for a video (merged), [] if none, None if SponsorBlock could not be asked."""
    categories = [c.strip() for c in SPONSORBLOCK_REMOVE.split(",") if c.strip()]
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]  # k-anonymity: many videos share it
    url = (f"{SPONSORBLOCK_API}/api/skipSegments/{prefix}"
           f"?categories={urllib.parse.quote(json.dumps(categories))}&actionTypes=%5B%22skip%22%5D")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "youtube-podcast-server"})
        with urllib.request.urlopen(req, timeout=20) as r:
            videos = json.load(r)
    except urllib.error.HTTPError as e:
        return [] if e.code == 404 else None
    except (OSError, ValueError):
        return None
    for v in videos:
        if v.get("videoID") == video_id:
            return _merge_cuts(s["segment"] for s in v.get("segments") or [])
    return []


def sponsorblock_check(days: float | None) -> int:
    """Queue a re-trim for each episode SponsorBlock can now cut more of.

    ``days`` limits it to episodes added that recently; None looks at all of
    them. Episodes archived in Pocket Casts (waiting to be deleted) are
    skipped. Returns how many were queued.
    """
    if not SPONSORBLOCK_REMOVE:
        return 0
    try:
        with open(ARCHIVED_FILE, encoding="utf-8") as f:
            archived = set(json.load(f))
    except (OSError, json.JSONDecodeError):
        archived = set()
    with TASKS_LOCK:
        pending = {t.get("video_id") for t in TASKS.values() if t["type"] == TYPE_RETRIM and t["status"] in _PENDING}
    cutoff = 0.0 if days is None else time.time() - days * 86400
    queued = 0
    for ep in _episodes_on_disk():
        if ep["added"] < cutoff or ep["stem"] in archived or ep["video_id"] in pending:
            continue
        try:
            with open(os.path.join(DOWNLOAD_DIR, ep["stem"] + ".info.json"), encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not info.get("webpage_url"):
            continue
        cuts = _sponsor_segments(ep["video_id"])
        if cuts is None:
            print("[sponsorblock] SponsorBlock did not answer; trying again next time", flush=True)
            return queued
        done = sum(e - s for s, e in info.get("sponsorblock") or [])
        if sum(e - s for s, e in cuts) - done < SPONSORBLOCK_MIN_GAIN:
            continue
        _record_task({
            "id": str(uuid.uuid4()), "type": TYPE_RETRIM, "url": info["webpage_url"],
            "video_id": ep["video_id"], "stem": ep["stem"], "added": ep["added"],
            "status": STATUS_QUEUED, "created": _now_iso(), "attempts": 0, "filename": None, "error": None,
        })
        queued += 1
    if queued:
        print(f"[sponsorblock] {queued} episode(s) queued to be trimmed again", flush=True)
    return queued


def _handle_subscription_task(task: dict) -> None:
    sub_id = task["subscription_id"]
    workdir = os.path.join(INCOMING_DIR, "sub-" + sub_id)
    try:
        paths = _ytdlp_playlist(task, workdir)
        task["downloaded"] = [os.path.basename(p) for p in paths]
        result = {"ok": True, "new": len(paths), "at": _now_iso()}
        # Every episode has been published out of it; what is left is the
        # channel's own cover and info.json.
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception as e:
        result = {"ok": False, "error": str(e)[:2000], "at": _now_iso()}
        raise
    finally:
        with SUBS_LOCK:
            sub = SUBSCRIPTIONS.get(sub_id)
            interval = sub["interval_seconds"] if sub else POLL_INTERVAL_SECONDS
            was_ok = not sub or not sub.get("last_result") or sub["last_result"].get("ok")
        # tell once when a subscription starts failing, not on every hourly retry
        if was_ok and not result["ok"] and not task.get("cancelled"):
            notify.send("Podcast: subscription check failed",
                        f"{task['url']}\n{str(result['error']).strip().splitlines()[-1][:300]}", "default", "x")
        _update_subscription(
            sub_id,
            last_poll=_now_iso(),
            last_result=result,
            last_task_id=task["id"],
            next_poll=time.time() + interval,
        )


def _run_task(task: dict) -> None:
    if task["type"] == TYPE_VIDEO:
        _handle_video_task(task)
    elif task["type"] == TYPE_SUBSCRIPTION:
        _handle_subscription_task(task)
    elif task["type"] == TYPE_RETRIM:
        _handle_retrim_task(task)
    else:
        raise RuntimeError(f"unknown task type: {task['type']}")


def _worker(q: "Queue[dict]") -> None:
    _ensure_dirs()
    while True:
        task = q.get()
        try:
            if task.get("cancelled"):
                continue  # stopped while it was still waiting
            _set(task, status=STATUS_DOWNLOADING, started=_now_iso(),
                 attempts=int(task.get("attempts") or 0) + 1)
            _run_task(task)
            _set(task, status=STATUS_DONE, ended=_now_iso(), error=None)
        except Exception as e:  # noqa: BLE001 - one bad task must not kill the worker
            if task.get("cancelled"):
                _set(task, status=STATUS_CANCELLED, ended=_now_iso(), error=None)
                if task["type"] != TYPE_SUBSCRIPTION:
                    shutil.rmtree(os.path.join(INCOMING_DIR, task["id"]), ignore_errors=True)
                continue
            error = str(e)[:2000]
            # A failed single download gets one more try; a failed poll simply
            # runs again at the subscription's next interval.
            if task["type"] == TYPE_VIDEO and task["attempts"] < MAX_ATTEMPTS:
                _set(task, status=STATUS_QUEUED, error=error)
                retry = threading.Timer(RETRY_DELAY_SECONDS, q.put, args=(task,))
                retry.daemon = True
                retry.start()
            else:
                _set(task, status=STATUS_ERROR, error=error, ended=_now_iso())
                if task["type"] == TYPE_RETRIM:
                    # the untrimmed episode stays; the next check tries again
                    shutil.rmtree(os.path.join(INCOMING_DIR, task["id"]), ignore_errors=True)
                if task["type"] == TYPE_VIDEO:
                    shutil.rmtree(os.path.join(INCOMING_DIR, task["id"]), ignore_errors=True)
                    last_line = error.strip().splitlines()[-1] if error.strip() else "unknown error"
                    notify.send("Podcast: download failed", f"{task['url']}\n{last_line[:300]}", "default", "x")
        finally:
            q.task_done()


def update_ytdlp() -> bool:
    """Run ``yt-dlp -U`` and keep its outcome in YTDLP_STATUS (shown on /health). True if it worked."""
    try:
        run = subprocess.run(["yt-dlp", "-U"], check=False, capture_output=True, text=True, timeout=300)
        lines = [ln.strip() for ln in (run.stdout + run.stderr).splitlines() if ln.strip()]
        result = lines[-1] if lines else f"yt-dlp -U exited {run.returncode}"
        failed = run.returncode != 0 or result.startswith("ERROR")
        version = subprocess.run(["yt-dlp", "--version"], check=False, capture_output=True, text=True,
                                 timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        result, failed, version = f"yt-dlp -U failed: {e}", True, ""
    failures = YTDLP_STATUS["failures"] + 1 if failed else 0
    YTDLP_STATUS.update(version=version or YTDLP_STATUS["version"], checked=_now_iso(), result=result,
                        failures=failures)
    print(f"[yt-dlp -U] {result}", flush=True)
    if failures == YTDLP_NOTIFY_AFTER:
        notify.send("Podcast: yt-dlp update failed",
                    f"{failures} tries in a row, still on {YTDLP_STATUS['version']}\n{result[:300]}",
                    "default", "warning")
    return not failed


def _scheduler() -> None:
    """Wake on a fixed tick: update yt-dlp when due, enqueue polls for due subscriptions, apply retention."""
    next_update = 0.0
    while True:
        try:
            now = time.time()
            if YTDLP_UPDATE_HOURS > 0 and now >= next_update:
                ok = update_ytdlp()
                next_update = now + (YTDLP_UPDATE_HOURS if ok else YTDLP_RETRY_HOURS) * 3600
                now = time.time()
            due: list[dict] = []
            with SUBS_LOCK:
                for sub in SUBSCRIPTIONS.values():
                    if sub.get("next_poll", 0) <= now:
                        due.append(dict(sub))
            for sub in due:
                # Push next_poll forward immediately so we don't double-enqueue
                # if the worker is slow.
                _update_subscription(sub["id"], next_poll=now + sub["interval_seconds"])
                _enqueue_subscription_poll(sub)
            prune()
        except Exception as e:  # noqa: BLE001 - keep the scheduler alive
            print(f"[scheduler] tick error: {e}", flush=True)
        time.sleep(SCHEDULER_TICK_SECONDS)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

_ensure_dirs()
_load_subscriptions()
_load_tasks()

for _name, _queue in (("ytps-video", VIDEO_QUEUE), ("ytps-subs", SUB_QUEUE)):
    threading.Thread(target=_worker, args=(_queue,), daemon=True, name=_name).start()

threading.Thread(target=_scheduler, daemon=True, name="ytps-scheduler").start()
