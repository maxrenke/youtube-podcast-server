"""Delete episodes that have been archived in Pocket Casts for ARCHIVE_DELETE_DAYS.

The server cannot see what you do in a podcast app, so it asks Pocket Casts.
It signs in to your account through the unofficial API that Pocket Casts' web
player uses, finds this feed among your podcasts and reads which of its
episodes are archived. An episode deleted here has been archived for
ARCHIVE_DELETE_DAYS (14) days. Pocket Casts does not say when an episode was
archived, so the days count from the first check that saw it archived. Starred
episodes are kept, and an episode you unarchive starts over.

The check runs at start and every ARCHIVE_CHECK_HOURS (6). Set it up from the
server's shell, so the password is typed there and never on a web page:

    docker exec -it youtube-podcast-server python pocketcasts.py login
    docker exec youtube-podcast-server python pocketcasts.py check
    docker exec youtube-podcast-server python pocketcasts.py clean    # delete all archived now
    docker exec youtube-podcast-server python pocketcasts.py logout

``login`` keeps the email and password in STATE_DIR/pocketcasts.json (only
readable by the server's user); ``check`` runs one check and prints what it
found and when each archived episode will go; ``clean`` deletes every archived
episode at once, without the wait.
"""

import getpass
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit

import notify

API = "https://api.pocketcasts.com"
PODCAST_API = "https://podcast-api.pocketcasts.com"
ARCHIVE_DELETE_DAYS = float(os.environ.get("ARCHIVE_DELETE_DAYS", "14"))
ARCHIVE_CHECK_HOURS = float(os.environ.get("ARCHIVE_CHECK_HOURS", "6"))
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5757").rstrip("/")
FEED_TITLE = os.environ.get("FEED_TITLE", "YouTube Podcast")
# Not imported from tasks: importing it starts the workers and the scheduler,
# which the shell commands below must not run a second copy of.
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "downloads")
STATE_DIR = os.environ.get("STATE_DIR", "state")
AUDIO_EXTS = (".m4a", ".mp3")
ACCOUNT_FILE = os.path.join(STATE_DIR, "pocketcasts.json")
SEEN_FILE = os.path.join(STATE_DIR, "archived.json")  # stem -> when a check first saw it archived


def _call(url: str, body: dict | None = None, token: str = "") -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "youtube-podcast-server"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="GET" if body is None else "POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        # podcast-api sends gzip whether or not it was asked for
        return json.loads(gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw)


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _stems_on_disk() -> set[str]:
    try:
        names = os.listdir(DOWNLOAD_DIR)
    except OSError:
        return set()
    return {os.path.splitext(n)[0] for n in names if n.lower().endswith(AUDIO_EXTS)}


def _remove(stem: str) -> None:
    for ext in (*AUDIO_EXTS, ".jpg", ".info.json"):
        try:
            os.remove(os.path.join(DOWNLOAD_DIR, stem + ext))
        except FileNotFoundError:
            pass


def _login(email: str, password: str) -> str:
    try:
        token = _call(API + "/user/login", {"email": email, "password": password, "scope": "webplayer"}).get("token")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Pocket Casts refused the sign-in (HTTP {e.code})") from None
    if not token:
        raise RuntimeError("Pocket Casts refused the sign-in")
    return token


def _our_podcasts(token: str) -> list[dict]:
    """The followed podcasts that are feeds of this server (main feed and per-channel feeds)."""
    host = urlsplit(PUBLIC_BASE_URL).hostname
    podcasts = _call(API + "/user/podcast/list", {}, token).get("podcasts") or []
    return [p for p in podcasts if urlsplit(p.get("url") or "").hostname == host or p.get("title") == FEED_TITLE]


def _stems_by_uuid(podcast_uuid: str, token: str) -> dict[str, str]:
    """Pocket Casts episode uuid -> our file stem, from each episode's enclosure address."""
    doc = _call(f"{PODCAST_API}/podcast/full/{podcast_uuid}", None, token)
    stems = {}
    for ep in (doc.get("podcast") or {}).get("episodes") or []:
        path = urlsplit(ep.get("url") or "").path
        if path.startswith("/audio/"):
            stems[ep.get("uuid")] = os.path.splitext(unquote(path[len("/audio/"):]))[0]
    return stems


def check(now: float | None = None, days: float | None = None) -> dict:
    """Read the archive state, start the clock on newly archived episodes, delete the expired ones.

    ``days`` overrides ARCHIVE_DELETE_DAYS (0: delete everything archived now).
    """
    days = ARCHIVE_DELETE_DAYS if days is None else days
    account = _load(ACCOUNT_FILE)
    if not account:
        return {"signed_in": False}
    now = time.time() if now is None else now
    token = _login(account["email"], account["password"])
    podcasts = _our_podcasts(token)
    if not podcasts:
        raise RuntimeError(f"none of the Pocket Casts account's podcasts is a feed of {PUBLIC_BASE_URL}")
    # The feed can be followed more than once (e.g. at /rss and at /feed). An
    # episode archived in one copy but active or starred in another is kept.
    archived: set[str] = set()
    kept: set[str] = set()
    unmatched = 0
    for podcast in podcasts:
        stems = _stems_by_uuid(podcast["uuid"], token)
        # Despite its name this lists the episodes you have a state for; isDeleted means archived.
        for ep in _call(API + "/user/podcast/episodes/bookmarks", {"uuid": podcast["uuid"]}, token).get("episodes") or []:
            stem = stems.get(ep.get("uuid"))
            if not stem:
                unmatched += bool(ep.get("isDeleted"))
            elif ep.get("isDeleted") and not ep.get("starred"):
                archived.add(stem)
            else:
                kept.add(stem)
    archived -= kept
    on_disk = _stems_on_disk()
    seen = _load(SEEN_FILE)
    seen = {stem: seen.get(stem, now) for stem in archived & on_disk}
    removed = sorted(s for s, since in seen.items() if now - since >= days * 86400)
    for stem in removed:
        _remove(stem)
        del seen[stem]
        print(f"[pocketcasts] removed {stem} (archived for {days:g}+ days)", flush=True)
    _save(SEEN_FILE, seen)
    return {
        "signed_in": True,
        "podcasts": [p.get("title") for p in podcasts],
        "archived": len(archived & on_disk),
        "unmatched": unmatched,
        "removed": removed,
        "waiting": {stem: since + days * 86400 for stem, since in seen.items()},
    }


def _summary(result: dict) -> str:
    if not result["signed_in"]:
        return "not signed in to Pocket Casts (python pocketcasts.py login)"
    return (f"{result['archived']} archived episodes on the server, {len(result['removed'])} removed, "
            f"{len(result['waiting'])} waiting, {result['unmatched']} archived in Pocket Casts but not on the server")


def loop() -> None:
    """Run check() now and every ARCHIVE_CHECK_HOURS; tell once when it starts failing."""
    failing = False
    while True:
        try:
            result = check()
            print(f"[pocketcasts] {_summary(result)}", flush=True)
            if result.get("removed"):
                notify.send("Podcast: removed archived episodes",
                            f"{len(result['removed'])} episodes archived in Pocket Casts for "
                            f"{ARCHIVE_DELETE_DAYS:g}+ days", "low", "wastebasket")
            failing = False
        except Exception as e:  # noqa: BLE001 - a failed check must not end the loop
            print(f"[pocketcasts] check failed: {e}", flush=True)
            if not failing:
                notify.send("Podcast: Pocket Casts check failed", str(e)[:300], "default", "warning")
            failing = True
        time.sleep(ARCHIVE_CHECK_HOURS * 3600)


def _report(result: dict) -> None:
    print(_summary(result))
    if result["signed_in"]:
        print("Feeds found:", ", ".join(result["podcasts"]))
        for stem, when in sorted(result["waiting"].items(), key=lambda kv: kv[1]):
            print(f"  goes {time.strftime('%Y-%m-%d', time.localtime(when))}  {stem}")


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "login":
        email = input("Pocket Casts email: ").strip()
        password = getpass.getpass("Pocket Casts password: ")
        _login(email, password)
        _save(ACCOUNT_FILE, {"email": email, "password": password})
        print("Signed in. The server checks every", f"{ARCHIVE_CHECK_HOURS:g}", "hours; first check now:")
        _report(check())
    elif cmd == "check":
        _report(check())
    elif cmd == "clean":
        _report(check(days=0))
    elif cmd == "logout":
        for path in (ACCOUNT_FILE, SEEN_FILE):
            if os.path.exists(path):
                os.remove(path)
        print("Signed out; nothing will be deleted for being archived.")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
