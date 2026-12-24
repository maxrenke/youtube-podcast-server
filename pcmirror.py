"""Keep a regular Pocket Casts playlist in step with the iPhone's "New Releases" smart playlist.

The desktop and web apps cannot open smart playlists, only regular ones. This
keeps a regular playlist, "New Releases (PC)", holding what the phone's smart
playlist shows, so the desktop app can play the same list.

The phone's list is built from what the phone has downloaded, and the phone
never tells Pocket Casts what it has downloaded. So the server works it out the
way the phone's Auto Download does (PodcastManager.checkForEpisodesToDownload in
the iOS app): when a podcast gets a new episode, the phone downloads its newest
PC_MIRROR_DOWNLOAD_LIMIT (2) episodes, stopping at the first one that is played
or archived or was published 12+ hours before the newest. A download stays
until the episode is archived or finished. The list starts from a snapshot of
the phone's downloads (``seed``); the smart playlist's own rules (played status,
starred, podcasts, age, length, sort order) are read from the account each run.

Episodes downloaded or deleted by hand on the phone are not seen, and the
phone refreshes on its own schedule, so the two lists can drift; ``seed`` again
to line them up. Commands, from the server's shell:

    docker exec youtube-podcast-server python pcmirror.py seed EPISODE_UUID...
    docker exec youtube-podcast-server python pcmirror.py run
    docker exec youtube-podcast-server python pcmirror.py off

It runs every PC_MIRROR_MINUTES (15) once seeded, with the Pocket Casts login
of pocketcasts.py. Podcasts whose Auto Download is off on the phone go in
PC_MIRROR_NO_AUTODOWNLOAD (comma-separated Pocket Casts podcast uuids).
"""

import os
import sys
import time
import urllib.request
import uuid
from datetime import datetime

import notify
import pocketcasts as pc

MINUTES = float(os.environ.get("PC_MIRROR_MINUTES", "15"))
TITLE = os.environ.get("PC_MIRROR_TITLE", "New Releases (PC)")
SOURCE = os.environ.get("PC_MIRROR_SOURCE", "New Releases")
DOWNLOAD_LIMIT = int(os.environ.get("PC_MIRROR_DOWNLOAD_LIMIT", "2"))
NO_AUTODOWNLOAD = {u.strip() for u in os.environ.get("PC_MIRROR_NO_AUTODOWNLOAD", "").split(",") if u.strip()}
STATE_FILE = os.path.join(pc.STATE_DIR, "pc_mirror.json")
MAX_GAP = 12 * 3600  # iOS maxAutoDownloadSeperationTime
FINISHED = 3  # playingStatus: 0/1 not played, 2 in progress, 3 finished


# --- protobuf, just enough for /user/sync/update (sync_api.proto in pocket-casts-android) ---

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _num(field: int, n: int) -> bytes:
    return _varint(field << 3) + _varint(n)


def _bytes(field: int, b: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(b)) + b


def _str(field: int, s: str) -> bytes:
    return _bytes(field, s.encode())


def _wrapped(field: int, v: bool | int | str) -> bytes:
    """google.protobuf.{Bool,Int32,Int64,String}Value"""
    return _bytes(field, _str(1, v) if isinstance(v, str) else _num(1, int(v)))


def _playlist_record(playlist_uuid: str, episodes: list[dict], added_ms: int) -> bytes:
    """A SyncUserPlaylist for a regular (manual) playlist holding ``episodes`` in that order."""
    pl = (_str(1, playlist_uuid) + _wrapped(2, False) + _wrapped(3, TITLE) + _wrapped(4, True)
          + _wrapped(15, True) + _wrapped(17, 4) + _wrapped(18, 10) + _str(20, playlist_uuid))
    pl += b"".join(_str(24, e["uuid"]) for e in episodes)
    for e in episodes:
        ep = (_str(1, e["uuid"]) + _str(2, e["podcast"]) + _wrapped(3, added_ms)
              + _bytes(4, _num(1, int(_ts(e["published"])))) + _wrapped(5, e["title"]) + _wrapped(6, e["url"]))
        pl += _bytes(25, ep)
    return pl


def _write_playlist(token: str, playlist_uuid: str, episodes: list[dict], now: float) -> None:
    last = int(pc._call(pc.API + "/user/last_sync_at", {"v": 1}, token).get("lastSyncAtMs") or 0)
    body = (_num(1, int(now * 1000)) + _num(2, last) + _str(4, "youtube-podcast-server")
            + _bytes(5, _bytes(3, _playlist_record(playlist_uuid, episodes, int(now * 1000)))))
    req = urllib.request.Request(pc.API + "/user/sync/update", body, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/octet-stream",
        "Accept": "application/octet-stream", "User-Agent": "youtube-podcast-server"})
    with urllib.request.urlopen(req, timeout=60) as r:
        r.read()


# --- the phone's rules ---

def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def auto_download(episodes: list[dict], states: dict) -> list[dict]:
    """The episodes the phone downloads when it sees a podcast's new episodes."""
    newest = sorted(episodes, key=lambda e: e["published"], reverse=True)[:DOWNLOAD_LIMIT]
    picked = []
    for e in newest:
        s = states.get(e["uuid"], {})
        if s.get("isDeleted") or s.get("playingStatus") == FINISHED:
            break
        if _ts(newest[0]["published"]) - _ts(e["published"]) > MAX_GAP:
            break
        picked.append(e)
    return picked


def matches(rule: dict, ep: dict, state: dict, now: float) -> bool:
    """The smart playlist's rules (PlaylistQueryBuilder.add(smartRulesFor:)), apart from download status."""
    status = state.get("playingStatus") or 1
    if not {1: rule.get("unplayed"), 2: rule.get("partiallyPlayed"), FINISHED: rule.get("finished")}.get(status):
        return False
    if rule.get("starred") and not state.get("starred"):
        return False
    av = rule.get("audioVideo") or 0
    kind = (ep.get("file_type") or "").split("/")[0]
    if (av == 1 and kind != "audio") or (av == 2 and kind != "video"):
        return False
    if not rule.get("allPodcasts", True) and ep["podcast"] not in (rule.get("podcastUuids") or "").split(","):
        return False
    if rule.get("filterHours") and _ts(ep["published"]) <= now - rule["filterHours"] * 3600:
        return False
    if rule.get("filterDuration"):
        d = ep.get("duration") or 0
        if not rule.get("longerThan", 0) * 60 <= d <= rule.get("shorterThan", 0) * 60 + 59:
            return False
    return True


def _order(rule: dict, episodes: list[dict]) -> list[dict]:
    sort = rule.get("sortType") or 0
    if sort in (2, 3):
        return sorted(episodes, key=lambda e: e.get("duration") or 0, reverse=sort == 3)
    return sorted(episodes, key=lambda e: e["published"], reverse=sort != 1)


# --- one pass ---

def _keep(e: dict, podcast_uuid: str) -> dict:
    return {"uuid": e["uuid"], "podcast": podcast_uuid, "title": e.get("title") or "", "url": e.get("url") or "",
            "published": e["published"], "duration": e.get("duration") or 0, "file_type": e.get("file_type") or ""}


class _Account:
    def __init__(self) -> None:
        account = pc._load(pc.ACCOUNT_FILE)
        if not account:
            raise RuntimeError("not signed in to Pocket Casts (python pocketcasts.py login)")
        self.token = pc._login(account["email"], account["password"])
        self._states: dict[str, dict] = {}

    def call(self, path: str, body: dict | None = None) -> dict:
        return pc._call(path if path.startswith("http") else pc.API + path, body, self.token)

    def podcasts(self) -> dict[str, dict]:
        return {p["uuid"]: p for p in self.call("/user/podcast/list", {"v": 1}).get("podcasts") or []}

    def episodes(self, podcast_uuid: str) -> list[dict]:
        return (self.call(f"{pc.PODCAST_API}/podcast/full/{podcast_uuid}").get("podcast") or {}).get("episodes") or []

    def states(self, podcast_uuid: str) -> dict:
        if podcast_uuid not in self._states:
            eps = self.call("/user/podcast/episodes", {"uuid": podcast_uuid}).get("episodes") or []
            self._states[podcast_uuid] = {e["uuid"]: e for e in eps}
        return self._states[podcast_uuid]

    def rule(self) -> dict:
        for p in self.call("/user/playlist/list", {"v": 1}).get("playlists") or []:
            if p.get("title") == SOURCE and not p.get("manual") and not p.get("isDeleted"):
                return p
        raise RuntimeError(f'no smart playlist named "{SOURCE}" in the Pocket Casts account')


def run(now: float | None = None) -> dict:
    """Catch up on new episodes the phone would download, then rewrite the playlist if it changed."""
    state = pc._load(STATE_FILE)
    if not state.get("playlist"):
        return {"enabled": False}
    now = time.time() if now is None else now
    acct = _Account()
    podcasts = acct.podcasts()
    rule = acct.rule()
    downloaded = {u: e for u, e in state.get("downloaded", {}).items() if e["podcast"] in podcasts}
    seen = state.get("seen", {})
    added = []
    for pu, p in podcasts.items():
        last = p.get("lastEpisodePublished") or ""
        if seen.get(pu) == last:
            continue
        seen[pu] = last
        if pu in NO_AUTODOWNLOAD:
            continue
        for e in auto_download(acct.episodes(pu), acct.states(pu)):
            if e["uuid"] not in downloaded:
                downloaded[e["uuid"]] = _keep(e, pu)
                added.append(e.get("title") or e["uuid"])
    # The phone drops a download once the episode is archived or finished.
    removed = []
    for u, e in list(downloaded.items()):
        s = acct.states(e["podcast"]).get(u, {})
        if s.get("isDeleted") or s.get("playingStatus") == FINISHED:
            del downloaded[u]
            removed.append(f'{e.get("title") or u} ({"archived" if s.get("isDeleted") else "finished"})')
    shown = _order(rule, [e for u, e in downloaded.items() if matches(rule, e, acct.states(e["podcast"]).get(u, {}), now)])
    order = [e["uuid"] for e in shown]
    changed = order != state.get("written")
    if changed:
        _write_playlist(acct.token, state["playlist"], shown, now)
    pc._save(STATE_FILE, {**state, "downloaded": downloaded, "seen": seen, "written": order})
    return {"enabled": True, "episodes": len(order), "added": added, "removed": removed, "changed": changed}


def seed(episode_uuids: list[str], now: float | None = None) -> dict:
    """Start over from the episodes the phone has downloaded now."""
    acct = _Account()
    podcasts = acct.podcasts()
    wanted = set(episode_uuids)
    downloaded = {}
    for pu in podcasts:
        for e in acct.episodes(pu):
            if e["uuid"] in wanted:
                downloaded[e["uuid"]] = _keep(e, pu)
    missing = wanted - set(downloaded)
    if missing:
        raise RuntimeError(f"not episodes of a followed podcast: {', '.join(sorted(missing))}")
    state = pc._load(STATE_FILE)
    pc._save(STATE_FILE, {
        "playlist": state.get("playlist") or str(uuid.uuid4()),
        "downloaded": downloaded,
        "seen": {pu: p.get("lastEpisodePublished") or "" for pu, p in podcasts.items()},
        "written": None,
    })
    return run(now)


def loop() -> None:
    """Run every PC_MIRROR_MINUTES; tell once when it starts failing."""
    failing = False
    while True:
        try:
            result = run()
            if result["enabled"] and (result["changed"] or result["added"] or result["removed"]):
                print(f"[pcmirror] {_summary(result)}", flush=True)
                for title in result["added"]:
                    print(f"[pcmirror]   + {title}", flush=True)
                for title in result["removed"]:
                    print(f"[pcmirror]   - {title}", flush=True)
            failing = False
        except Exception as e:  # noqa: BLE001 - a failed run must not end the loop
            print(f"[pcmirror] failed: {e}", flush=True)
            if not failing:
                notify.send("Podcast: New Releases (PC) sync failed", str(e)[:300], "default", "warning")
            failing = True
        time.sleep(MINUTES * 60)


def _summary(result: dict) -> str:
    if not result["enabled"]:
        return "off (python pcmirror.py seed EPISODE_UUID...)"
    return (f'"{TITLE}": {result["episodes"]} episodes, {len(result["added"])} new downloads, '
            f'{len(result["removed"])} removed'
            + ("" if result["changed"] else ", unchanged"))


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "seed" and len(argv) > 1:
        print(_summary(seed(argv[1:])))
    elif cmd == "run":
        print(_summary(run()))
    elif cmd == "off":
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)
        print("Off. The playlist stays in Pocket Casts as it is; delete it there if you like.")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
