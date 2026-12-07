#!/usr/bin/env python3
# torclean: replace or drop unregistered torrents and remove leftover download files. Dry-run unless --execute.
# Usage: python3 -B torclean.py {status|scan|inventory|variants|plan|apply|finish} [...]   (on the NAS, as 8tomat8; see ../SKILL.md)
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import IO, Any, Final, Literal, Sequence, TypedDict

QBT_URL: Final = "http://127.0.0.1:5080/api/v2"
APP_URL: Final = {"sonarr": "http://127.0.0.1:8989/api/v3", "radarr": "http://127.0.0.1:7878/api/v3"}
APP_CONFIG: Final = {"sonarr": "/home/8tomat8/media-stack/config/sonarr/config.xml",        # <ApiKey>, read into memory only
                     "radarr": "/home/8tomat8/media-stack/config/radarr/config.xml"}
STATE_DIR: Final = "/home/8tomat8/.local/state/torclean"
LOCK_NAME: Final = "execute.lock"                                   # under STATE_DIR
DATA_MOUNT: Final = ("/data", "/volume2/cinema")                    # container prefix, host prefix
INCOMPLETE_MOUNT: Final = ("/incomplete", "/volume1/torrents-incomplete")
DOWNLOADS: Final = "/data/downloads"
MEDIA_ROOT: Final = "/data/media"
LIBRARY_ROOT: Final = {"sonarr": "/data/media/tv", "radarr": "/data/media/movies"}
CROSS_CATEGORY: Final = {"sonarr": "tv-sonarr.cross", "radarr": "radarr.cross"}   # qui's category affix on each app's own category
CROSS_SEED_TAG: Final = "cross-seed"
TRACKER_STATUS_WORKING: Final = 2
TRACKER_STATUS_UPDATING: Final = 3
SEEDING_STATES: Final = ("uploading", "stalledUP", "forcedUP", "queuedUP")
LEFTOVER_MIN_AGE_S: Final = 86400
MAX_FETCHES_PER_FILE: Final = 3
FINISH_POLL_S: Final = 300
COMMAND_WAIT_S: Final = 120                                         # longest poll of one Sonarr or Radarr command in one pass
UNREGISTERED_MSG: Final = re.compile(
    r"\btorrent (has been |was |is )?(deleted|not registered|unregistered|not found|trumped|nuked)\b"
    r"|\bunregistered torrent\b|\binfo ?hash not found\b", re.I)


class TorcleanError(Exception): ...            # every failure the CLI reports; exit code 1


Status = Literal["registered", "unregistered", "unknown"]
Mode = Literal["dry-run", "execute"]
Stage = Literal["apply", "finish"]
Kind = Literal["episode", "pack"]                                   # the scan flag; it applies to TV files only
VariantKind = Literal["episode", "pack", "movie"]
App = Literal["sonarr", "radarr"]
Search = Literal["unsupported", "exhausted", "not-fetched", "no-import", "selected", "blocked"]
Unsupported = Literal["not in a library", "several library names", "no alias"]   # C1b, first that applies


class FileLink(TypedDict):
    path: str; size: int; dev: int; ino: int; nlink: int; mtime_ns: int      # a file present on disk; path = container path
    complete: bool                                                            # torrents/files progress == 1 for this file; False when lower or absent
class TrackerEvidence(TypedDict):
    tracker: str; status: int; msg: str                                       # tracker = host of the evidence tracker
class Torrent(TypedDict):
    hash: str; name: str; category: str; tags: list[str]; state: str; progress: float; size: int
    save_path: str; download_path: str; content_path: str
    status: Status; evidence: TrackerEvidence | None                          # evidence set iff status == "unregistered"
    reserved: list[str]                                                       # C1c, strings; [] = ownership unknown
    files: list[FileLink]                                                     # only files present on disk
class Inventory(TypedDict):
    generated_at: str; torrents: dict[str, Torrent]
class Reserved(TypedDict):
    complete: bool; paths: dict[str, list[str]]; prefixes: dict[str, str]     # hash -> reserved paths; hash -> content_path (progress < 1)
class SonarrNaming(TypedDict):
    renameEpisodes: bool; seasonFolderFormat: str                             # from Sonarr's GET /config/naming; stored in variants.json
class RadarrNaming(TypedDict):
    renameMovies: bool                                                        # from Radarr's GET /config/naming; stored in variants.json
class ExtraFiles(TypedDict):
    importExtraFiles: bool; extraFileExtensions: list[str]                    # from an app's GET /config/mediamanagement; extensions lower case, without dots; stored in variants.json
class BlockedBy(TypedDict):
    row: str; unseeded_key: str                                               # C1b: the kept torrent, and the file of it that is not selected
class EpisodeRef(TypedDict):
    library_path: str; seriesId: int; seasonNumber: int; seriesTitle: str; seriesPath: str; seasonFolder: bool; episodeFileId: int
    episodeIds: list[int]; episodeNumbers: list[int]; quality: str; resolution: int; releaseGroup: str | None
class MovieRef(TypedDict):
    library_path: str; movieId: int; movieTitle: str; moviePath: str; movieFileId: int
    quality: str; resolution: int; releaseGroup: str | None
class Unseeded(TypedDict):
    unseeded_key: str; path: str; size: int; dev: int; ino: int; nlink: int; mtime_ns: int
    aliases: list[str]; aliases_unresolved: bool                              # aliases: names under DOWNLOADS only
    library_names: list[str]                                                  # every name of the inode under MEDIA_ROOT, sorted
    companions: list[str]                                                     # C1b: entries of the destination directory that are not the app's library videos; [] when app is None
    app: App | None                                                           # None = neither app lists the file, or it has several library names; then search == "unsupported"
    library_path: str | None; seriesId: int | None; seasonNumber: int | None; seriesTitle: str | None   # library_path: the one library name, None when there are none or several
    seriesPath: str | None; seasonFolder: bool | None; episodeFileId: int | None
    episodeIds: list[int]; episodeNumbers: list[int]                          # None / [] unless app == "sonarr"
    movieId: int | None; movieTitle: str | None; moviePath: str | None; movieFileId: int | None   # None unless app == "radarr"
    quality: str | None; resolution: int | None; releaseGroup: str | None     # None when app is None
    rows: list[str]
    search: Search; unsupported_reason: Unsupported | None; blocked_by: BlockedBy | None   # each set iff search has that value
    action: Literal["link", "swap", "keep"]; variant: str | None; reason: str
class PackLayout(TypedDict):
    infohash: str; name: str; piece_length: int; pieces: bytes; files: list[tuple[str, int]]   # (path relative to the root, size)
class PackFile(TypedDict):
    path: str; size: int; dst: str
    src: str | None; dev: int | None; ino: int | None; mtime_ns: int | None
class Variant(TypedDict):
    key: str; tracker: str; indexer: str; title: str; infoUrl: str
    app: App; kind: VariantKind; seriesId: int | None; seasonNumber: int | None; movieId: int | None; fullSeason: bool; episodeNumbers: list[int]
    quality: str; resolution: int; releaseGroup: str | None; size: int; seeders: int | None; releaseWeight: int; rejections: list[str]
    covers: list[str]
    state: Literal["not-fetched", "unsupported", "not-proven", "proven"]; in_client: Literal["usable", "unusable"] | None; note: str
    extras: list[str]                                                         # C1b: files an import would bring along; never a download or reuse successor when not empty
    infohash: str | None; name: str | None; root: str | None; incomplete_root: str | None
    torrent_file: str | None; torrent_sha256: str | None
    files: list[PackFile]; matched_files: int; matched_bytes: int
    action: Literal["replace", "none"]; mode: Literal["link", "download", "reuse"] | None; unseeded: list[str]
class Leftover(TypedDict):
    path: str; size: int; dev: int; ino: int; nlink: int; mtime_ns: int
    entry: str; entry_key: str
    leftover_class: Literal["only-copy", "linked", "unknown-link"]
    origin: Literal["existing", "freed"]; freed_by: list[str]; survivors: list[str]
    action: Literal["remove", "keep"]; reason: str
class Policy(TypedDict):
    picks: list[str]; no_variant: Literal["keep", "drop"]
    leftovers: Literal["all", "only-copy", "none"]; keep_leftovers: list[str]   # picks = variant keys; keep_leftovers = entry keys
class Row(TypedDict):
    hash: str; name: str; category: str; tags: list[str]; size: int
    evidence: TrackerEvidence; is_cross_seed: bool; line: Literal[1, 2, 3, 4]
    files: list[FileLink]; registered_holders: list[str]; unregistered_siblings: list[str]
    action: Literal["drop", "replace", "keep"]; unseeded: list[str]; variants: list[str]; reason: str
class Disk(TypedDict):
    download_gib: float; deleted_gib: float; unresolved_gib: float; net_gib: float   # estimates from scan time
class Manifest(TypedDict):
    schema: int; generated_at: str; variants_sha256: str; variant_kind: Kind; sonarr: SonarrNaming; radarr: RadarrNaming; extra_files: dict[App, ExtraFiles]
    policy: Policy; not_classified: dict[str, int]; search: dict[str, int]; disk: Disk
    rows: list[Row]; unseeded: list[Unseeded]; variants: list[Variant]; leftovers: list[Leftover]
class VariantsFile(TypedDict):                                                # variants.json
    variant_kind: Kind; sonarr: SonarrNaming; radarr: RadarrNaming; extra_files: dict[App, ExtraFiles]; unseeded: list[Unseeded]; variants: list[Variant]
class ImportIntent(TypedDict):                                                # C5b; written before the POST
    unseeded_key: str; app: App; source: str; dev: int; ino: int; destination: str; kept: str
    seriesId: int | None; episodeIds: list[int]; movieId: int | None; replaces_old_name: bool   # seriesId and episodeIds for sonarr, movieId for radarr
class Progress(TypedDict):                                                    # C5b; from execute records of one sha256
    applied: bool
    variants: dict[str, Literal["added", "reused"]]                           # variant key -> stage-1 outcome
    deferred: list[str]; dropped: list[str]                                   # row hashes
    intent: dict[str, ImportIntent]                                           # unseeded_key -> the intent of its one POST
    command: dict[str, int]                                                   # unseeded_key -> the command id the file's app returned to this manifest's own POST; never taken from the command list
    imported: list[str]; done: list[str]                                      # unseeded keys verified imported / fully finished
    closed: dict[str, str]                                                    # unseeded_key -> the outcome that closed it
    removed: list[str]; counted: list[str]                                    # alias paths unlinked; unseeded keys whose bytes were counted
class Claims(TypedDict):                                                      # C5b; value = the claiming OUT
    rows: dict[str, str]; files: dict[str, str]; inodes: dict[str, str]       # row hash / unseeded_key / "dev:ino"
    paths: dict[str, str]; infohashes: dict[str, str]                         # aliases, library names, successor roots and dst, intent destinations / successor infohash
class ApplyResult(TypedDict):
    kind: Literal["row", "variant", "leftover", "file"]; target: str; outcome: str   # C5 / C5b outcome strings
class ApplyRun(TypedDict):
    run: str; stage: Stage; mode: Mode; sha256: str; results: list[ApplyResult]; pruned_dirs: list[str]; post_state: Literal["ok", "mismatch"] | None


SEARCH_VALUES: Final = ("selected", "exhausted", "not-fetched", "no-import", "blocked", "unsupported")
WAITABLE: Final = ("pending:downloading", "pending:not registered", "pending:import running")
ACTIVE: Final = ("queued", "started")


# ---------------------------------------------------------------- small helpers

def _clock() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


_DEADLINE: float | None = None                 # set by a finish --wait run: no poll or HTTP read waits past it


def _remaining(limit: float) -> float:
    return limit if _DEADLINE is None else max(0.0, min(limit, _DEADLINE - _clock()))


def _iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _gib(n: float) -> float:
    return round(n / 2**30, 3)


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/")


def _ext(path: str) -> str:
    base = posixpath.basename(path)
    return base.rsplit(".", 1)[1].lower() if "." in base[1:] else ""


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, indent=1, ensure_ascii=False) + "\n").encode()


def _write_private(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        raise TorcleanError(f"missing {path}") from None


def _tags(t: dict) -> list[str]:
    tags = t.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in tags.split(",")]
    return [x for x in tags if x]


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url or "").hostname or "").lower()


def _container(host: str) -> str:
    for cprefix, hprefix in (DATA_MOUNT, INCOMPLETE_MOUNT):
        if _under(host, hprefix):
            return cprefix + host[len(hprefix.rstrip("/")):]
    raise TorcleanError(f"path outside the mounts: {host}")


def _lstat(container_path: str) -> os.stat_result | None:
    try:
        return os.lstat(host_path(container_path))
    except (FileNotFoundError, NotADirectoryError):
        return None


def _same_inode(st: os.stat_result | None, dev: int | None, ino: int | None) -> bool:
    return st is not None and stat.S_ISREG(st.st_mode) and st.st_dev == dev and st.st_ino == ino


def _listed_count(t: Torrent) -> int:
    return len(t["reserved"]) // (2 if t["download_path"] else 1)


def _listed_paths(t: Torrent) -> list[str]:
    return t["reserved"][:_listed_count(t)]


def _empty_claims() -> Claims:
    return {"rows": {}, "files": {}, "inodes": {}, "paths": {}, "infohashes": {}}


# ---------------------------------------------------------------- HTTP

def _http(req: urllib.request.Request, what: str) -> tuple[bytes, str]:
    try:
        with urllib.request.urlopen(req, timeout=max(1.0, _remaining(300))) as resp:
            return resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        err = TorcleanError(f"{what}: HTTP {e.code}")
        err.http_status = e.code          # type: ignore[attr-defined]
        raise err from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:   # HTTPException: a body cut short (IncompleteRead) or a bad status line
        raise TorcleanError(f"{what}: {e!r}" if isinstance(e, http.client.HTTPException) else f"{what}: {e}") from None


def _status_get(app: App, path: str) -> Any:
    """The command-status GET of poll_command, bounded in elapsed time: urlopen's timeout bounds each blocking step, not
    headers and body together. Read-only by construction; every other request, and every POST, stays synchronous."""
    limit = max(1.0, _remaining(300))
    box: dict[str, Any] = {}

    def call() -> None:
        try:
            box["ok"] = app_get(app, path)
        except BaseException as e:               # handed to the caller below
            box["err"] = e
    worker = threading.Thread(target=call, name=f"torclean status {app} {path}", daemon=True)
    worker.start()
    worker.join(limit)
    if worker.is_alive():                        # abandoned: a GET changes nothing; it ends with its socket or the process
        raise TorcleanError(f"{app} GET {path}: no complete answer within {limit:.0f} s")
    if "err" in box:
        raise box["err"]
    return box["ok"]


def _json(body: bytes, what: str) -> Any:
    try:
        return json.loads(body)
    except ValueError as e:                          # a truncated or garbled document (JSONDecodeError, UnicodeDecodeError)
        raise TorcleanError(f"{what}: unreadable JSON: {e}") from None


def _url(base: str, path: str, params: dict[str, str]) -> str:
    return f"{base}/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")


def qbt_get(path: str, **params: str) -> Any:
    what = f"qBittorrent GET {path}"
    body, ctype = _http(urllib.request.Request(_url(QBT_URL, path, params)), what)
    return _json(body, what) if "json" in ctype else body


def qbt_post(path: str, fields: dict[str, str], files: dict[str, bytes] | None = None) -> str:
    if files:
        boundary = uuid.uuid4().hex
        parts: list[bytes] = []
        for k, v in fields.items():
            parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode(), v.encode(), b"\r\n"]
        for name, data in files.items():
            parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="{name}"\r\n'
                      f"Content-Type: application/x-bittorrent\r\n\r\n".encode(), data, b"\r\n"]
        parts.append(f"--{boundary}--\r\n".encode())
        body, ctype = b"".join(parts), f"multipart/form-data; boundary={boundary}"
    else:
        body, ctype = urllib.parse.urlencode(fields).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(f"{QBT_URL}/{path}", data=body, method="POST", headers={"Content-Type": ctype})
    text = _http(req, f"qBittorrent POST {path}")[0].decode(errors="replace")
    if text.strip() == "Fails.":
        raise TorcleanError(f"qBittorrent POST {path}: Fails.")
    return text


_API_KEYS: dict[str, str] = {}


def _api_key(app: App) -> str:
    if app not in _API_KEYS:
        try:
            with open(APP_CONFIG[app], encoding="utf-8") as fh:
                m = re.search(r"<ApiKey>([^<]+)</ApiKey>", fh.read())
        except OSError as e:
            raise TorcleanError(f"cannot read the {app} API key from {APP_CONFIG[app]}: {e}") from None
        if not m:
            raise TorcleanError(f"no <ApiKey> in {APP_CONFIG[app]}")
        _API_KEYS[app] = m.group(1).strip()
    return _API_KEYS[app]


def app_get(app: App, path: str, **params: str) -> Any:
    req = urllib.request.Request(_url(APP_URL[app], path, params), headers={"X-Api-Key": _api_key(app)})
    return _json(_http(req, f"{app} GET {path}")[0] or b"null", f"{app} GET {path}")


def app_post(app: App, path: str, body: dict) -> Any:
    if path != "command" or body.get("name") != "ManualImport":
        raise TorcleanError("app_post only sends the ManualImport command")
    req = urllib.request.Request(f"{APP_URL[app]}/{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Api-Key": _api_key(app), "Content-Type": "application/json"})
    return _json(_http(req, f"{app} POST {path}")[0] or b"null", f"{app} POST {path}")


def _fetch(url: str) -> bytes:                       # metainfo GET on a downloadUrl; the URL is never stored
    return _http(urllib.request.Request(url), "metainfo GET")[0]


# ---------------------------------------------------------------- stack checks and state directory

def preflight() -> tuple[SonarrNaming, RadarrNaming]:
    try:
        qbt_get("app/version")
    except TorcleanError as e:
        raise TorcleanError(f"qBittorrent does not answer ({e}); check the qbittorrent container and {QBT_URL}") from None
    naming = {}
    for app, label in (("sonarr", "Sonarr"), ("radarr", "Radarr")):
        try:
            naming[app] = app_get(app, "config/naming")
        except TorcleanError as e:
            raise TorcleanError(f"{label} does not answer ({e}); check the {app} container and {APP_URL[app]}") from None
    for _, mount in (DATA_MOUNT, INCOMPLETE_MOUNT):
        if not os.path.isdir(mount):
            raise TorcleanError(f"mount {mount} is missing; check the volume")
    if naming["sonarr"].get("renameEpisodes"):
        raise TorcleanError("Sonarr renames episodes (renameEpisodes is on); torclean needs library files to keep their release names")
    if naming["radarr"].get("renameMovies"):
        raise TorcleanError("Radarr renames movies (renameMovies is on); torclean needs library files to keep their release names")
    fmt = naming["sonarr"].get("seasonFolderFormat") or ""
    season_dir("/", True, fmt, 1)
    return {"renameEpisodes": False, "seasonFolderFormat": fmt}, {"renameMovies": False}


def extra_file_settings(app: App) -> ExtraFiles:
    mm = app_get(app, "config/mediamanagement")
    raw = mm.get("extraFileExtensions") or ""
    if isinstance(raw, str):
        raw = raw.split(",")
    exts = sorted({x.strip().lstrip(".").lower() for x in raw if x.strip().lstrip(".")})
    return {"importExtraFiles": bool(mm.get("importExtraFiles")), "extraFileExtensions": exts}


def new_out_dir() -> str:
    if not os.path.isdir(STATE_DIR):
        os.mkdir(STATE_DIR, 0o700)
        os.chmod(STATE_DIR, 0o700)
    while True:
        out = os.path.join(STATE_DIR, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        try:
            os.mkdir(out, 0o700)
        except FileExistsError:
            _sleep(1)
            continue
        os.chmod(out, 0o700)
        return out


def writer_lock(out_dir: str) -> IO[str]:
    try:
        fd = os.open(os.path.join(STATE_DIR, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise TorcleanError(f"cannot open the writer lock in {STATE_DIR}: {e}") from None
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        held = lock_holder()
        who = f"pid={held[0]} out={held[1]}" if held else "another process"
        raise TorcleanError(f"another torclean writer holds the lock ({who}); wait until it ends") from None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n{out_dir}\n")
    fh.flush()
    os.fsync(fh.fileno())
    return fh


def _lock_device(path: str) -> str:
    """The device of path's filesystem as /proc/locks prints it ("%02x:%02x"): the superblock's, from mountinfo.
    On btrfs st_dev is a per-subvolume device that /proc/locks does not show."""
    real, best = os.path.realpath(path), ("", "")
    with open("/proc/self/mountinfo", encoding="utf-8") as fh:
        for line in fh:
            f = line.split()
            mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), f[4])
            if _under(real, mp) and len(mp) >= len(best[0]):
                best = (mp, f[2])
    major, minor = (int(x) for x in best[1].split(":"))
    return f"{major:02x}:{minor:02x}"


def lock_holder() -> tuple[int, str] | None:
    path = os.path.join(STATE_DIR, LOCK_NAME)
    try:
        want = f"{_lock_device(path)}:{os.stat(path).st_ino}"
        with open("/proc/locks", encoding="ascii") as fh:
            locks = fh.read().splitlines()
    except FileNotFoundError:
        return None
    pid = None
    for line in locks:                     # "1: FLOCK  ADVISORY  WRITE <pid> <maj>:<min>:<ino> 0 EOF"; waiters carry "->"
        f = line.split()
        if len(f) >= 6 and f[1] == "FLOCK" and f[3] == "WRITE" and f[5] == want:
            pid = int(f[4])
    if pid is None:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        return int(lines[0]), lines[1]
    except (OSError, ValueError, IndexError):
        return pid, ""


def host_path(container_path: str) -> str:
    for cprefix, hprefix in (DATA_MOUNT, INCOMPLETE_MOUNT):
        if _under(container_path, cprefix):
            return hprefix.rstrip("/") + container_path[len(cprefix):]
    raise TorcleanError(f"path outside the mounts: {container_path}")


# ---------------------------------------------------------------- C1: classification

def same_site(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _real_trackers(torrent: dict) -> list[dict]:
    return [x for x in torrent.get("trackers") or [] if not str(x.get("url", "")).startswith("** [")]


def unregistered_evidence(torrent: dict) -> TrackerEvidence | None:
    ev = [x for x in _real_trackers(torrent)
          if x.get("status") not in (TRACKER_STATUS_WORKING, TRACKER_STATUS_UPDATING) and UNREGISTERED_MSG.search(x.get("msg") or "")]
    if not ev:
        return None
    hosts = [_host(x.get("url", "")) for x in ev]
    if not all(same_site(a, b) for a in hosts for b in hosts):
        return None
    i = min(range(len(ev)), key=lambda n: (len(hosts[n]), hosts[n]))
    return {"tracker": hosts[i], "status": ev[i].get("status"), "msg": ev[i].get("msg") or ""}


def classify(torrent: dict, files_present: bool) -> Status:
    real = _real_trackers(torrent)
    if torrent.get("progress") == 1 and torrent.get("state") in SEEDING_STATES and any(x.get("status") == TRACKER_STATUS_WORKING for x in real):
        return "registered"
    if (torrent.get("progress") == 1 and files_present and not str(torrent.get("state", "")).startswith("stopped")
            and not any(x.get("status") in (TRACKER_STATUS_WORKING, TRACKER_STATUS_UPDATING) for x in real)
            and unregistered_evidence(torrent) is not None):
        return "unregistered"
    return "unknown"


def is_cross_seed(torrent: dict) -> bool:
    return str(torrent.get("category") or "").endswith(".cross") or CROSS_SEED_TAG in _tags(torrent)


def reserved_paths(torrent: dict, files: list[dict]) -> list[str]:
    sp, dp = torrent.get("save_path") or "", torrent.get("download_path") or ""
    if not sp or not files:
        return []
    out = [posixpath.normpath(posixpath.join(sp, f["name"])) for f in files]
    if dp:
        out += [posixpath.normpath(posixpath.join(dp, f["name"])) for f in files]
    return out


def file_links(torrent: dict, files: list[dict]) -> list[FileLink]:
    out: list[FileLink] = []
    for f in files:
        for base in (torrent.get("save_path"), torrent.get("download_path")):
            if not base:
                continue
            c = posixpath.normpath(posixpath.join(base, f["name"]))
            try:
                st = os.lstat(host_path(c))
            except (OSError, TorcleanError):
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            out.append({"path": c, "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": st.st_nlink,
                        "mtime_ns": st.st_mtime_ns, "complete": f.get("progress") == 1})
            break
    return out


def build_inventory(torrents: list[dict], files_by_hash: dict[str, list[dict]]) -> Inventory:
    out: dict[str, Torrent] = {}
    for t in torrents:
        h = t["hash"]
        files = files_by_hash.get(h) or []
        links = file_links(t, files)
        status = classify(t, bool(files) and len(links) == len(files))
        out[h] = {"hash": h, "name": t.get("name", ""), "category": t.get("category") or "", "tags": _tags(t),
                  "state": t.get("state", ""), "progress": t.get("progress", 0), "size": t.get("size", 0),
                  "save_path": t.get("save_path") or "", "download_path": t.get("download_path") or "",
                  "content_path": t.get("content_path") or "", "status": status,
                  "evidence": unregistered_evidence(t) if status == "unregistered" else None,
                  "reserved": reserved_paths(t, files), "files": links}
    return {"generated_at": _iso(), "torrents": out}


def _live_read() -> tuple[Inventory, dict[str, tuple[dict, list[dict]]]]:
    torrents = qbt_get("torrents/info", includeTrackers="true")
    files = {t["hash"]: qbt_get("torrents/files", hash=t["hash"]) for t in torrents}
    return build_inventory(torrents, files), {t["hash"]: (t, files[t["hash"]]) for t in torrents}


def _live_inventory() -> Inventory:
    return _live_read()[0]


def _live_torrent(infohash: str) -> tuple[dict | None, list[dict]]:
    ts = qbt_get("torrents/info", hashes=infohash, includeTrackers="true")
    if not ts:
        return None, []
    return ts[0], qbt_get("torrents/files", hash=infohash)


def _inodes(t: Torrent) -> set[tuple[int, int]]:
    return {(f["dev"], f["ino"]) for f in t["files"]}


def siblings(inventory: Inventory, hash: str) -> list[str]:
    mine = _inodes(inventory["torrents"][hash])
    if not mine:
        return []
    return sorted(h for h, t in inventory["torrents"].items() if h != hash and mine <= _inodes(t))


def holders(inventory: Inventory, hash: str, ignore: set[str]) -> dict[tuple[int, int], list[str]]:
    out: dict[tuple[int, int], list[str]] = {(f["dev"], f["ino"]): [] for f in inventory["torrents"][hash]["files"]}
    for h2, t2 in inventory["torrents"].items():
        if h2 == hash or h2 in ignore or t2["status"] != "registered":
            continue
        for f in t2["files"]:
            k = (f["dev"], f["ino"])
            if k in out and f["complete"] and h2 not in out[k]:
                out[k].append(h2)
    for v in out.values():
        v.sort()
    return out


def decide_row(torrent: Torrent, inventory: Inventory, policy: Policy, searches: list[Search], ignore: set[str]) -> tuple[Literal[1, 2, 3, 4], Literal["drop", "replace", "keep"]]:
    held = holders(inventory, torrent["hash"], ignore)
    if all(held.values()):
        return 1, "drop"
    if searches and all(s == "selected" for s in searches):
        return 2, "replace"
    if any(s == "unsupported" for s in searches):
        return 3, "keep"
    return 4, "drop" if policy["no_variant"] == "drop" else "keep"


# ---------------------------------------------------------------- C1b: unseeded files

def _index(root: str) -> dict[tuple[int, int], list[str]]:
    out: dict[tuple[int, int], list[str]] = {}
    for d, _, names in os.walk(host_path(root)):
        for n in names:
            hp = os.path.join(d, n)
            try:
                st = os.lstat(hp)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                out.setdefault((st.st_dev, st.st_ino), []).append(_container(hp))
    for v in out.values():
        v.sort()
    return out


def downloads_index(root: str = DOWNLOADS) -> dict[tuple[int, int], list[str]]:
    return _index(root)


def library_index(root: str = MEDIA_ROOT) -> dict[tuple[int, int], list[str]]:
    return _index(root)


def _quality(q: dict | None) -> tuple[str, int]:
    q = (q or {}).get("quality") or {}
    return q.get("name") or "", int(q.get("resolution") or 0)


def episode_ref(library_path: str) -> EpisodeRef | None:
    for s in app_get("sonarr", "series"):
        if not s.get("path") or not _under(library_path, s["path"]):
            continue
        sid = str(s["id"])
        ef = next((e for e in app_get("sonarr", "episodefile", seriesId=sid) if e.get("path") == library_path), None)
        if ef is None:
            continue
        eps = [e for e in app_get("sonarr", "episode", seriesId=sid) if e.get("episodeFileId") == ef["id"]]
        if not eps:
            continue
        name, res = _quality(ef.get("quality"))
        return {"library_path": library_path, "seriesId": s["id"], "seasonNumber": ef.get("seasonNumber", eps[0].get("seasonNumber")),
                "seriesTitle": s.get("title") or "", "seriesPath": s["path"], "seasonFolder": bool(s.get("seasonFolder")),
                "episodeFileId": ef["id"], "episodeIds": sorted(e["id"] for e in eps),
                "episodeNumbers": sorted(e["episodeNumber"] for e in eps), "quality": name, "resolution": res,
                "releaseGroup": ef.get("releaseGroup") or None}
    return None


def movie_ref(library_path: str) -> MovieRef | None:
    for m in app_get("radarr", "movie"):
        mf = m.get("movieFile") or {}
        if mf.get("path") == library_path:
            name, res = _quality(mf.get("quality"))
            return {"library_path": library_path, "movieId": m["id"], "movieTitle": m.get("title") or "", "moviePath": m.get("path") or "",
                    "movieFileId": mf["id"], "quality": name, "resolution": res, "releaseGroup": mf.get("releaseGroup") or None}
    return None


_TOKEN = re.compile(r"\{[^}]*\}")


def season_dir(series_path: str, season_folder: bool, fmt: str, season: int) -> str:
    def sub(m: re.Match) -> str:
        if m.group(0) == "{season}":
            return str(season)
        if m.group(0) == "{season:00}":
            return f"{season:02d}"
        raise TorcleanError(f"seasonFolderFormat holds {m.group(0)}; torclean knows only {{season}} and {{season:00}}")
    name = _TOKEN.sub(sub, fmt)
    return posixpath.join(series_path, name) if season_folder else series_path


def destination_dir(unseeded: Unseeded) -> str:
    if unseeded["app"] == "sonarr":
        return posixpath.dirname(unseeded["library_path"] or "")
    if unseeded["app"] == "radarr":
        return unseeded["moviePath"] or ""
    raise TorcleanError(f"{unseeded['path']}: no app, so no destination directory")


def library_videos(unseeded: Unseeded) -> list[str]:
    d = destination_dir(unseeded)
    if unseeded["app"] == "sonarr":
        return sorted(e["path"] for e in app_get("sonarr", "episodefile", seriesId=str(unseeded["seriesId"]))
                      if e.get("path") and posixpath.dirname(e["path"]) == d)
    return sorted(e["path"] for e in app_get("radarr", "moviefile", movieId=str(unseeded["movieId"])) if e.get("path"))


def companions(unseeded: Unseeded, videos: list[str], journaled: Sequence[str] = ()) -> list[str]:
    d = destination_dir(unseeded)
    try:
        names = os.listdir(host_path(d))
    except (FileNotFoundError, NotADirectoryError):
        return []
    skip = set(videos) | set(journaled)
    return sorted(c for c in (posixpath.join(d, n) for n in names) if c not in skip)


def _unseeded_key(path: str) -> str:
    return _sha(path.encode())[:12]


_NOT_SEARCHED: Final = {"not in a library": "not searched: neither a Sonarr episode nor a Radarr movie",
                        "several library names": "not searched: it has several library names",
                        "no alias": "not searched: its torrent is saved inside the library"}


def find_unseeded(inventory: Inventory, downloads: dict[tuple[int, int], list[str]], library: dict[tuple[int, int], list[str]]) -> list[Unseeded]:
    torrents = inventory["torrents"]
    groups: dict[tuple[int, int], tuple[list[FileLink], set[str]]] = {}
    for h in sorted(torrents):
        if torrents[h]["status"] != "unregistered":
            continue
        held = holders(inventory, h, set())
        for f in torrents[h]["files"]:
            k = (f["dev"], f["ino"])
            if held.get(k):
                continue
            g = groups.setdefault(k, ([], set()))
            g[0].append(f)
            g[1].add(h)
    out: list[Unseeded] = []
    for k, (links, rows) in groups.items():
        f = min(links, key=lambda x: x["path"])
        own = {x["path"] for x in links}
        aliases = sorted(set(downloads.get(k, [])) | {p for p in own if _under(p, DOWNLOADS)})
        lib = sorted(set(library.get(k, [])))
        u: Unseeded = {"unseeded_key": _unseeded_key(f["path"]), "path": f["path"], "size": f["size"], "dev": f["dev"], "ino": f["ino"],
                       "nlink": f["nlink"], "mtime_ns": f["mtime_ns"], "aliases": aliases,
                       "aliases_unresolved": f["nlink"] > len(set(aliases) | set(lib) | own), "library_names": lib, "companions": [],
                       "app": None, "library_path": lib[0] if len(lib) == 1 else None, "seriesId": None, "seasonNumber": None,
                       "seriesTitle": None, "seriesPath": None, "seasonFolder": None, "episodeFileId": None, "episodeIds": [],
                       "episodeNumbers": [], "movieId": None, "movieTitle": None, "moviePath": None, "movieFileId": None,
                       "quality": None, "resolution": None, "releaseGroup": None, "rows": sorted(rows), "search": "not-fetched",
                       "unsupported_reason": None, "blocked_by": None, "action": "keep", "variant": None, "reason": ""}
        reason: Unsupported | None = None
        if not lib:
            reason = "not in a library"
        elif len(lib) > 1:
            reason = "several library names"
        else:
            ref: EpisodeRef | MovieRef | None = None
            app: App | None = None
            if _under(lib[0], LIBRARY_ROOT["sonarr"]):
                ref, app = episode_ref(lib[0]), "sonarr"
            elif _under(lib[0], LIBRARY_ROOT["radarr"]):
                ref, app = movie_ref(lib[0]), "radarr"
            if ref is None:
                reason = "not in a library"
            else:
                u.update(ref)                         # type: ignore[typeddict-item]
                u["app"] = app
                u["companions"] = companions(u, library_videos(u))
                if not aliases:
                    reason = "no alias"
        if reason:
            u.update(search="unsupported", unsupported_reason=reason, reason=_NOT_SEARCHED[reason])
        out.append(u)
    return sorted(out, key=lambda u: u["unseeded_key"])


# ---------------------------------------------------------------- metainfo and byte proof

def _bdec(data: bytes, i: int) -> tuple[Any, int]:
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        i, out = i + 1, []
        while data[i:i + 1] != b"e":
            v, i = _bdec(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i, d = i + 1, {}
        while data[i:i + 1] != b"e":
            k, i = _bdec(data, i)
            d[k], i = _bdec(data, i)
        return d, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        if j + 1 + n > len(data):
            raise ValueError("short string")
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError(f"bad bencode at {i}")


def bdecode(data: bytes) -> Any:
    try:
        v, i = _bdec(data, 0)
    except (ValueError, IndexError, RecursionError) as e:
        raise TorcleanError(f"unsupported: bad bencode ({e})") from None
    if i != len(data):
        raise TorcleanError("unsupported: trailing bytes after bencode")
    return v


def torrent_layout(data: bytes) -> PackLayout:
    top: dict = {}
    raw_info = None
    try:
        if data[:1] != b"d":
            raise ValueError("not a dictionary")
        i = 1
        while data[i:i + 1] != b"e":
            k, i = _bdec(data, i)
            start = i
            top[k], i = _bdec(data, i)
            if k == b"info":
                raw_info = data[start:i]
    except (ValueError, IndexError, RecursionError) as e:
        raise TorcleanError(f"unsupported: not a torrent file ({e})") from None
    info = top.get(b"info")
    if not isinstance(info, dict) or raw_info is None:
        raise TorcleanError("unsupported: no info dictionary")
    pieces, plen = info.get(b"pieces"), info.get(b"piece length")
    if not isinstance(pieces, bytes) or not pieces or len(pieces) % 20 or not isinstance(plen, int) or plen <= 0:
        raise TorcleanError("unsupported: no v1 pieces")
    try:
        name = (info.get(b"name.utf-8") or info.get(b"name") or b"").decode("utf-8")
        if b"files" in info:
            files = []
            for f in info[b"files"]:
                if b"p" in (f.get(b"attr") or b""):
                    raise TorcleanError("unsupported: padding files")
                rel = "/".join(p.decode("utf-8") for p in (f.get(b"path.utf-8") or f.get(b"path") or []))
                safe_dst("/", rel)
                files.append((rel, int(f[b"length"])))
        else:
            files = [(name, int(info[b"length"]))]
    except (UnicodeDecodeError, KeyError, TypeError, AttributeError) as e:
        raise TorcleanError(f"unsupported: bad file list ({e})") from None
    safe_dst("/", name)
    if not files:
        raise TorcleanError("unsupported: no files")
    return {"infohash": hashlib.sha1(raw_info).hexdigest(), "name": name, "piece_length": plen, "pieces": pieces, "files": files}


def safe_dst(root: str, relative: str) -> str:
    parts = relative.split("/")
    if relative.startswith("/") or any(p in ("", ".", "..") or "\0" in p for p in parts):
        raise TorcleanError(f"unsupported: unsafe name {relative!r}")
    return posixpath.join(root, relative)


def _layout_dirname(layout: PackLayout) -> str:
    if len(layout["files"]) == 1 and layout["files"][0][0] == layout["name"]:
        return posixpath.splitext(layout["name"])[0]
    return layout["name"]


def pair_files(layout: PackLayout, sources: list[FileLink]) -> list[PackFile]:
    root = safe_dst(DOWNLOADS, _layout_dirname(layout))
    used: set[str] = set()
    out: list[PackFile] = []
    for rel, size in layout["files"]:
        cands = [s for s in sources if s["size"] == size and s["path"] not in used]
        same = [s for s in cands if posixpath.basename(s["path"]) == posixpath.basename(rel)]
        s = min(same or cands, key=lambda x: x["path"]) if cands else None
        if s:
            used.add(s["path"])
        out.append({"path": rel, "size": size, "dst": safe_dst(root, rel), "src": s["path"] if s else None,
                    "dev": s["dev"] if s else None, "ino": s["ino"] if s else None, "mtime_ns": s["mtime_ns"] if s else None})
    return out


def count_matched(layout: PackLayout, files: list[PackFile]) -> tuple[int, int]:
    paired = [f for f in files if f["src"]]
    return len(paired), sum(f["size"] for f in paired)


def prove_layout(layout: PackLayout, files: list[PackFile]) -> bool:
    if not files or any(f["src"] is None for f in files):
        return False
    plen, pieces = layout["piece_length"], layout["pieces"]
    n, buf = 0, bytearray()

    def piece_ok(chunk: bytes) -> bool:
        return hashlib.sha1(chunk).digest() == pieces[n * 20:(n + 1) * 20]
    try:
        for f in files:
            with open(host_path(f["src"]), "rb") as fh:
                left = f["size"]
                while left:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        return False
                    left -= len(chunk)
                    buf += chunk
                    while len(buf) >= plen:
                        if not piece_ok(bytes(buf[:plen])):
                            return False
                        del buf[:plen]
                        n += 1
        if buf:
            if not piece_ok(bytes(buf)):
                return False
            n += 1
    except (OSError, TorcleanError):
        return False
    return n * 20 == len(pieces)


def client_usability(infohash: str, inventory: Inventory, claims: Claims) -> Literal["usable", "unusable"] | None:
    t = inventory["torrents"].get(infohash)
    if t is None:
        return None
    if infohash in claims["infohashes"]:
        return "unusable"
    ok = (t["status"] == "registered" and _under(t["save_path"], DOWNLOADS) and t["files"]
          and len(t["files"]) == _listed_count(t) and all(f["complete"] for f in t["files"]))
    return "usable" if ok else "unusable"


def layout_extras(files: list[PackFile], extensions: list[str]) -> list[str]:
    exts = {e.lower() for e in extensions}
    return sorted(f["path"] for f in files if _ext(f["path"]) in exts)


def disk_extras(directory: str, extensions: list[str]) -> list[str]:
    exts = {e.lower() for e in extensions}
    out = []
    for d, _, names in os.walk(host_path(directory)):
        out += [_container(os.path.join(d, n)) for n in names if _ext(n) in exts]
    return sorted(out)


def _rank_kind(unseeded: Unseeded, kind: Kind) -> VariantKind:
    return "movie" if unseeded["app"] == "radarr" else kind


def rank_variants(unseeded: Unseeded, variants: list[Variant], kind: Kind) -> list[Variant]:
    k = _rank_kind(unseeded, kind)
    cands = [v for v in variants if v["kind"] == k and unseeded["unseeded_key"] in v["covers"]
             and v["resolution"] == unseeded["resolution"] and (v["seeders"] or 0) >= 1]
    return sorted(cands, key=lambda v: (v["releaseWeight"], -(v["seeders"] or 0), v["key"]))


# ---------------------------------------------------------------- C1b: variants

def _blank_variant(app: App, r: dict, kind: VariantKind, covers: list[str], series: tuple[int, int] | None, movie_id: int | None) -> Variant:
    info = r.get("infoUrl") or ""
    qname, res = _quality(r.get("quality"))
    return {"key": _sha((info or r.get("guid") or "").encode())[:12], "tracker": _host(info), "indexer": r.get("indexer") or "",
            "title": r.get("title") or "", "infoUrl": info, "app": app, "kind": kind,
            "seriesId": series[0] if series else None, "seasonNumber": series[1] if series else None, "movieId": movie_id,
            "fullSeason": bool(r.get("fullSeason")) and kind == "pack",
            "episodeNumbers": sorted(r.get("mappedEpisodeNumbers") or []) if kind == "episode" else [],
            "quality": qname, "resolution": res, "releaseGroup": r.get("releaseGroup") or None, "size": int(r.get("size") or 0),
            "seeders": r.get("seeders"), "releaseWeight": int(r.get("releaseWeight") or 0), "rejections": list(r.get("rejections") or []),
            "covers": covers, "state": "not-fetched", "in_client": None, "note": "", "extras": [], "infohash": None, "name": None,
            "root": None, "incomplete_root": None, "torrent_file": None, "torrent_sha256": None, "files": [],
            "matched_files": 0, "matched_bytes": 0, "action": "none", "mode": None, "unseeded": []}


def _group(v_or_u: dict) -> tuple:
    return (v_or_u["app"], v_or_u["seriesId"], v_or_u["seasonNumber"], v_or_u["movieId"])


def _search(group: tuple, files: list[Unseeded]) -> tuple[list[Variant], dict[str, str], list[FileLink]]:
    """One search on the group's app; returns its variants, key -> downloadUrl (memory only) and the byte-proof sources."""
    app, sid, season, mid = group
    variants: list[Variant] = []
    urls: dict[str, str] = {}
    if app == "sonarr":
        results = app_get("sonarr", "release", seriesId=str(sid), seasonNumber=str(season))
        for r in results:
            mapped = r.get("mappedSeriesId", r.get("seriesId"))
            if r.get("protocol") != "torrent" or (mapped is not None and mapped != sid) or r.get("mappedSeasonNumber", r.get("seasonNumber")) != season:
                continue
            if r.get("fullSeason"):
                kind: VariantKind = "pack"
                covers = [u["unseeded_key"] for u in files]
            else:
                kind = "episode"
                eps = sorted(r.get("mappedEpisodeNumbers") or [])
                covers = [u["unseeded_key"] for u in files if eps and u["episodeNumbers"] == eps]
            if covers:
                variants.append(_blank_variant("sonarr", r, kind, covers, (sid, season), None))
                urls[variants[-1]["key"]] = r.get("downloadUrl") or ""
        paths = [e["path"] for e in app_get("sonarr", "episodefile", seriesId=str(sid)) if e.get("seasonNumber") == season and e.get("path")]
    else:
        for r in app_get("radarr", "release", movieId=str(mid)):
            if r.get("protocol") != "torrent" or r.get("mappedMovieId") != mid:
                continue
            variants.append(_blank_variant("radarr", r, "movie", [u["unseeded_key"] for u in files], None, mid))
            urls[variants[-1]["key"]] = r.get("downloadUrl") or ""
        paths = [e["path"] for e in app_get("radarr", "moviefile", movieId=str(mid)) if e.get("path")]
    sources: list[FileLink] = []
    for p in sorted(paths):
        st = _lstat(p)
        if st is not None and stat.S_ISREG(st.st_mode):
            sources.append({"path": p, "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": st.st_nlink,
                            "mtime_ns": st.st_mtime_ns, "complete": True})
    return variants, urls, sources


def _live_match(v: Variant, t: Torrent) -> list[FileLink] | None:
    """The live files of an in-client variant, in layout order; None when they do not match the layout."""
    out = []
    for f in v["files"]:
        m = [x for x in t["files"] if x["size"] == f["size"] and (x["path"].endswith("/" + f["path"]) or posixpath.basename(x["path"]) == f["path"])]
        if len(m) != 1:
            return None
        out.append(m[0])
    return out if len({x["path"] for x in out}) == len(out) == _listed_count(t) else None


def _fetch_variant(v: Variant, url: str, sources: list[FileLink], inventory: Inventory, claims: Claims, out_dir: str,
                   extra: ExtraFiles) -> None:
    if not url:
        raise TorcleanError(f"variant {v['key']}: the app returned no downloadUrl")
    data = _fetch(url)
    os.makedirs(os.path.join(out_dir, "variants"), mode=0o700, exist_ok=True)
    rel = f"variants/{v['key']}.torrent"
    _write_private(os.path.join(out_dir, rel), data)
    v.update(torrent_file=rel, torrent_sha256=_sha(data), infohash=None, name=None, root=None, incomplete_root=None, files=[],
             matched_files=0, matched_bytes=0, in_client=None, extras=[], note="")
    try:
        layout = torrent_layout(data)
        dirname = _layout_dirname(layout)
        v.update(root=safe_dst(DOWNLOADS, dirname), incomplete_root=safe_dst(INCOMPLETE_MOUNT[0], dirname))
    except TorcleanError as e:
        v.update(state="unsupported", note=str(e), root=None, incomplete_root=None)
        return
    files = pair_files(layout, sources)
    v.update(infohash=layout["infohash"], name=layout["name"], files=files)
    v["matched_files"], v["matched_bytes"] = count_matched(layout, files)
    v["state"] = "proven" if prove_layout(layout, files) else "not-proven"
    v["in_client"] = client_usability(layout["infohash"], inventory, claims)
    live = inventory["torrents"].get(layout["infohash"])
    if v["in_client"] == "usable" and _live_match(v, live) is None:
        v.update(in_client="unusable", note="in the client with another file layout")
    if extra["importExtraFiles"]:
        found = set(layout_extras(files, extra["extraFileExtensions"]))
        if live is not None:
            for d in sorted({posixpath.dirname(f["path"]) for f in live["files"]}):
                found |= set(disk_extras(d, extra["extraFileExtensions"]))
        v["extras"] = sorted(found)


def _fit(v: Variant) -> bool:
    return v["state"] in ("not-proven", "proven") and v["in_client"] != "unusable" and not v["extras"]


def find_variants(unseeded: list[Unseeded], inventory: Inventory, out_dir: str, kind: Kind, sonarr: SonarrNaming, radarr: RadarrNaming,
                  extra_files: dict[App, ExtraFiles], fetch: list[str]) -> tuple[VariantsFile, int, int]:
    claims = active_claims(STATE_DIR, out_dir)
    supported = [u for u in unseeded if u["search"] != "unsupported"]
    groups: dict[tuple, list[Unseeded]] = {}
    for u in supported:
        groups.setdefault(_group(u), []).append(u)
    searches = fetches = 0
    if fetch:
        vf, _ = load_variants(out_dir)
        variants = vf["variants"]
        vmap = {v["key"]: v for v in variants}
        for key in fetch:
            v = vmap.get(key)
            if v is None:
                raise TorcleanError(f"--fetch {key}: no such variant in {out_dir}/variants.json")
            g = _group(v)
            fresh, urls, sources = _search(g, [u for u in vf["unseeded"] if u["search"] != "unsupported" and _group(u) == g])
            searches += 1
            if key not in urls:
                raise TorcleanError(f"--fetch {key}: the app no longer lists that release; run a new scan")
            _fetch_variant(v, urls[key], sources, inventory, claims, out_dir, vf["extra_files"][v["app"]])
            fetches += 1
        vf["variants"] = variants
    else:
        variants: list[Variant] = []
        urls_all: dict[str, str] = {}
        sources_of: dict[tuple, list[FileLink]] = {}
        for g, files in groups.items():
            found, urls, sources = _search(g, files)
            searches += 1
            for v in found:
                if v["key"] not in urls_all:
                    variants.append(v)
                    urls_all[v["key"]] = urls[v["key"]]
                    sources_of[v["key"]] = sources
        reg_sizes = {t["size"] for t in inventory["torrents"].values() if t["status"] == "registered"}

        def get(v: Variant) -> None:
            nonlocal fetches
            _fetch_variant(v, urls_all[v["key"]], sources_of[v["key"]], inventory, claims, out_dir, extra_files[v["app"]])
            fetches += 1
        for u in supported:
            k = _rank_kind(u, kind)
            cover = [v for v in variants if u["unseeded_key"] in v["covers"] and v["kind"] == k]
            first = [v for v in cover if u["releaseGroup"] and v["releaseGroup"] == u["releaseGroup"]]
            first += [v for v in cover if v["size"] in reg_sizes and v not in first]
            for v in first:
                if v["state"] == "not-fetched":
                    get(v)
            if u["companions"]:
                continue
            n = 0
            for v in rank_variants(u, variants, kind):
                if v["state"] == "not-fetched":
                    if n >= MAX_FETCHES_PER_FILE:
                        break
                    get(v)
                    n += 1
                if _fit(v):
                    break
        vf = {"variant_kind": kind, "sonarr": sonarr, "radarr": radarr, "extra_files": extra_files, "unseeded": unseeded, "variants": variants}
    _write_private(os.path.join(out_dir, "variants.json"), _dump(vf))
    return vf, searches, fetches


def load_variants(out_dir: str) -> tuple[VariantsFile, str]:
    data = _read_bytes(os.path.join(out_dir, "variants.json"))
    vf = json.loads(data)
    for k in ("sonarr", "radarr", "extra_files"):
        if k not in vf:
            raise TorcleanError(f"{out_dir}/variants.json has no {k} snapshot; run a new scan: {shell_line(['scan'])}")
    return vf, _sha(data)


# ---------------------------------------------------------------- C1b: successors and blocked files

class _FetchFirst(TorcleanError):
    def __init__(self, key: str):
        super().__init__(f"--pick {key}: that variant was not fetched; fetch it first")
        self.key = key


def _has_src(v: Variant, u: Unseeded) -> bool:
    return any(f["src"] and f["dev"] == u["dev"] and f["ino"] == u["ino"] for f in v["files"])


def select_variants(unseeded: list[Unseeded], variants: list[Variant], kind: Kind, policy: Policy) -> tuple[list[Unseeded], list[Variant]]:
    us = [dict(u) for u in unseeded]
    vs = [dict(v, action="none", mode=None, unseeded=[]) for v in variants]
    vmap = {v["key"]: v for v in vs}
    picked: dict[str, str] = {}
    for key in policy["picks"]:
        v = vmap.get(key)
        if v is None:
            raise TorcleanError(f"--pick {key}: no such variant")
        files = [u for u in us if u["unseeded_key"] in v["covers"] and u["search"] != "unsupported"]
        wrong = [u for u in files if v["kind"] != _rank_kind(u, kind)]
        if wrong:                                        # the scan's kind decides; plan never switches it
            raise TorcleanError(f"--pick {key}: it is a {v['kind']} variant and this listing ranks {_rank_kind(wrong[0], kind)} variants; "
                                f"for {v['kind']} run a new scan: " + shell_line(["scan", "--variant-kind", v["kind"]]))
        if v["state"] == "not-fetched":
            raise _FetchFirst(key)
        if v["state"] == "proven":
            raise TorcleanError(f"--pick {key}: it is proven to be the same file; it is used without --pick")
        if v["state"] == "unsupported":
            raise TorcleanError(f"--pick {key}: its metainfo is unsupported ({v['note']})")
        if v["in_client"] == "unusable":
            raise TorcleanError(f"--pick {key}: it is in the client but not usable")
        if v["extras"]:
            raise TorcleanError(f"--pick {key}: it carries files the app would import with it")
        if not files:
            raise TorcleanError(f"--pick {key}: it covers no unseeded file")
        for u in files:
            if u["companions"]:
                raise TorcleanError(f"--pick {key}: the file has other files beside it in its library folder; only a hardlink reseed of the same file is accepted for it, and that needs no --pick")
            if u["unseeded_key"] in picked:
                raise TorcleanError(f"--pick {key}: another --pick ({picked[u['unseeded_key']]}) already names that file")
            picked[u["unseeded_key"]] = key
    for u in us:
        if u["search"] == "unsupported":
            continue
        ranked = rank_variants(u, vs, kind)
        comp = bool(u["companions"])
        r1 = [v for v in ranked if v["state"] == "proven" and _has_src(v, u)
              and (v["in_client"] is None or (not comp and v["in_client"] == "usable" and not v["extras"]))]
        succ, why = None, ""
        if r1:
            succ = min(r1, key=lambda v: (-sum(_has_src(v, x) for x in us), v["infohash"] or ""))
            why = "the same file on another tracker"
        elif not comp:
            if u["unseeded_key"] in picked:
                succ, why = vmap[picked[u["unseeded_key"]]], "picked"
            else:
                succ = next((v for v in ranked if v["state"] == "not-proven" and v["in_client"] != "unusable" and not v["extras"]), None)
                why = "first usable in the app's order"
        if succ is not None:
            mode = "reuse" if succ["in_client"] == "usable" else ("link" if succ["state"] == "proven" else "download")
            succ.update(action="replace", mode=mode)
            succ["unseeded"].append(u["unseeded_key"])
            u.update(search="selected", variant=succ["key"], action="link" if mode == "link" else "swap",
                     reason=f"{succ['kind']}, {succ['resolution']}p, {mode}: {why}")
        else:
            s: Search = "exhausted" if not ranked else ("no-import" if comp else "not-fetched")
            u.update(search=s, variant=None, action="keep", reason=_SEARCH_WORDS[s])
    for v in vs:                                         # C2: the fields each mode carries
        if v["mode"] == "link":
            v["incomplete_root"] = None
        elif v["mode"] == "download":
            v["files"] = [dict(x, src=None, dev=None, ino=None, mtime_ns=None) for x in v["files"]]
    return us, vs


_SEARCH_WORDS: Final = {"exhausted": "searched, no variant", "not-fetched": "variants exist, none fetched",
                        "no-import": "searched: no eligible hardlink reseed was selected; no import will run, because its library folder holds other files",
                        "blocked": "a variant exists, but one of its torrents is not replaced"}


def settle_blocked(inventory: Inventory, unseeded: list[Unseeded], variants: list[Variant], policy: Policy) -> tuple[list[Row], list[Unseeded], list[Variant]]:
    torrents = inventory["torrents"]
    us = [dict(u) for u in unseeded]
    umap = {u["unseeded_key"]: u for u in us}
    rowh = sorted(h for h, t in torrents.items() if t["status"] == "unregistered")
    files_of = {h: sorted(u["unseeded_key"] for u in us if h in u["rows"]) for h in rowh}

    def decide(h: str) -> tuple[int, str]:
        return decide_row(torrents[h], inventory, policy, [umap[k]["search"] for k in files_of[h]], set())
    dec = {h: decide(h) for h in rowh}
    changed = True
    while changed:
        changed = False
        for u in us:
            if u["search"] != "selected":
                continue
            bad = sorted(h for h in u["rows"] if h in dec and dec[h][0] != 2)
            if not bad:
                continue
            other = next(k for k in files_of[bad[0]] if umap[k]["search"] != "selected")
            u.update(search="blocked", action="keep", variant=None, blocked_by={"row": bad[0], "unseeded_key": other},
                     reason=f"a variant exists, but torrent {bad[0]} is not replaced because of {umap[other]['path']}")
            for h in u["rows"]:
                if h in dec:
                    dec[h] = decide(h)
            changed = True
    vs = [dict(v) for v in variants]
    for v in vs:
        v["unseeded"] = sorted(u["unseeded_key"] for u in us if u["variant"] == v["key"])
        if not v["unseeded"]:
            v.update(action="none", mode=None)
    vmap = {v["key"]: v for v in vs}
    for key in policy["picks"]:
        if key in vmap and vmap[key]["action"] == "none":
            b = next((u for u in us if u["unseeded_key"] in vmap[key]["covers"] and u["search"] == "blocked"), None)
            if b is not None:
                raise TorcleanError(f"--pick {key}: its file {b['path']} is blocked: torrent {b['blocked_by']['row']} is not replaced "
                                    f"because of {umap[b['blocked_by']['unseeded_key']]['path']}")
    rows: list[Row] = []
    for h in rowh:
        t = torrents[h]
        line, action = dec[h]
        held = holders(inventory, h, set())
        uks = [] if line == 1 else files_of[h]
        vks = sorted({umap[k]["variant"] for k in uks if umap[k]["variant"]}) if line == 2 else []
        rows.append({"hash": h, "name": t["name"], "category": t["category"], "tags": t["tags"], "size": t["size"],
                     "evidence": t["evidence"], "is_cross_seed": is_cross_seed(t), "line": line, "files": t["files"],
                     "registered_holders": sorted({x for v in held.values() for x in v}),
                     "unregistered_siblings": [s for s in siblings(inventory, h) if torrents[s]["status"] == "unregistered"],
                     "action": action, "unseeded": uks, "variants": vks, "reason": _row_reason(line, action, vks)})
    return rows, us, vs


def _row_reason(line: int, action: str, vks: list[str]) -> str:
    if line == 1:
        return "registered torrents seed every one of its files"
    if line == 2:
        return "no registered torrent seeds a file of it; successors " + ", ".join(vks)
    if line == 3:
        return "a file of it was not searched"
    return "a file of it has no successor" + (" (--no-variant drop)" if action == "drop" else "")


# ---------------------------------------------------------------- C1c: leftovers

def reserved_from(inventory: Inventory) -> Reserved:
    ts = inventory["torrents"]
    complete = all(t["save_path"] and t["reserved"] for t in ts.values()) and all(t["content_path"] for t in ts.values() if t["progress"] < 1)
    return {"complete": bool(complete), "paths": {h: t["reserved"] for h, t in ts.items()},
            "prefixes": {h: t["content_path"] for h, t in ts.items() if t["progress"] < 1}}


def read_reserved(under: str | None) -> Reserved:
    torrents = qbt_get("torrents/info")
    complete = True
    prefixes: dict[str, str] = {}
    for t in torrents:                          # the whole summary, before any filter
        if not t.get("save_path"):
            complete = False
        if (t.get("progress") or 0) < 1:
            prefixes[t["hash"]] = t.get("content_path") or ""
            if not prefixes[t["hash"]]:
                complete = False
    paths: dict[str, list[str]] = {}
    for t in torrents:
        sp, dp = t.get("save_path") or "", t.get("download_path") or ""
        if under is not None and not (sp and _under(under, sp)) and not (dp and _under(under, dp)):
            continue
        files = qbt_get("torrents/files", hash=t["hash"])
        if not files:
            complete = False
        paths[t["hash"]] = reserved_paths(t, files or [])
    return {"complete": complete, "paths": paths, "prefixes": prefixes}


def is_reserved(path: str, reserved: Reserved, ignore: set[str]) -> bool:
    if any(h not in ignore and path in ps for h, ps in reserved["paths"].items()):
        return True
    return any(h not in ignore and p and _under(path, p) for h, p in reserved["prefixes"].items())


def entry_key(entry: str) -> str:
    return _sha(entry.encode("utf-8"))[:12]


def find_leftovers(reserved: Reserved, rows: list[Row], unseeded: list[Unseeded], variants: list[Variant],
                   library: dict[tuple[int, int], list[str]], claims: Claims, now: float) -> tuple[list[Leftover], dict[str, int]]:
    counts = {"leftover_excluded": 0, "leftover_recent": 0, "leftover_ownership_unknown": 0, "empty_dirs": 0}
    dropped = {r["hash"] for r in rows if r["action"] == "drop"}
    owners: dict[str, set[str]] = {}
    for h, ps in reserved["paths"].items():
        for p in ps:
            owners.setdefault(p, set()).add(h)
    prefixes = [(p, h) for h, p in reserved["prefixes"].items() if p]
    protected = {a for u in unseeded if u["action"] in ("link", "swap") for a in u["aliases"]}
    roots = []
    for v in variants:
        if v["action"] == "replace" and v["mode"] in ("link", "download"):
            protected |= {f["dst"] for f in v["files"]}
            roots.append(v["root"])
    root_h = host_path(DOWNLOADS)
    held_paths: dict[tuple[int, int], list[str]] = {}
    cands: list[tuple[str, os.stat_result, set[str]]] = []
    for d, dirs, names in os.walk(root_h):
        rel = os.path.relpath(d, root_h)
        hidden = rel != "." and any(p.startswith((".", "@")) for p in rel.split(os.sep))
        if d != root_h and not dirs and not names:
            counts["empty_dirs"] += 1
        counts["leftover_excluded"] += sum(os.path.islink(os.path.join(d, n)) for n in dirs)
        for n in names:
            hp = os.path.join(d, n)
            c = _container(hp)
            try:
                st = os.lstat(hp)
            except FileNotFoundError:
                continue
            own = set(owners.get(c, ())) | {h for p, h in prefixes if _under(c, p)}
            if own - dropped:
                if stat.S_ISREG(st.st_mode):
                    held_paths.setdefault((st.st_dev, st.st_ino), []).append(c)
                continue
            if c in protected or c in claims["paths"] or any(_under(c, r) for r in roots):
                continue
            if hidden or n.startswith((".", "@")) or n.endswith((".!qB", ".parts")) or not stat.S_ISREG(st.st_mode):
                counts["leftover_excluded"] += 1
                continue
            if max(st.st_mtime, st.st_ctime) > now - LEFTOVER_MIN_AGE_S:
                counts["leftover_recent"] += 1
                continue
            cands.append((c, st, own & dropped))
    if not reserved["complete"]:
        bad = {h for h, ps in reserved["paths"].items() if not ps} | {h for h, p in reserved["prefixes"].items() if not p}
        counts["leftover_ownership_unknown"] = max(1, len(bad))
        return [], counts
    out: list[Leftover] = []
    for c, st, freers in sorted(cands, key=lambda x: x[0]):
        k = (st.st_dev, st.st_ino)
        surv = sorted(set(library.get(k, [])) | {p for p in held_paths.get(k, []) if p != c})
        cls = "only-copy" if st.st_nlink == 1 else ("linked" if surv else "unknown-link")
        entry = posixpath.relpath(c, DOWNLOADS).split("/")[0]
        origin = "freed" if freers else "existing"
        reason = {"only-copy": "only copy", "linked": "another name holds the data", "unknown-link": "linked, but no other name was found"}[cls]
        out.append({"path": c, "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": st.st_nlink, "mtime_ns": st.st_mtime_ns,
                    "entry": entry, "entry_key": entry_key(entry), "leftover_class": cls, "origin": origin,
                    "freed_by": sorted(freers) if freers else [], "survivors": surv if cls == "linked" else [], "action": "keep",
                    "reason": ("only torrents this go drops reserve it; " if freers else "no torrent reserves it; ") + reason})
    return out, counts


def _leftover_action(left: Leftover, policy: Policy) -> Literal["remove", "keep"]:
    if left["entry_key"] in policy["keep_leftovers"]:
        return "keep"
    if left["leftover_class"] == "linked":
        return "remove" if policy["leftovers"] == "all" else "keep"
    if left["leftover_class"] == "only-copy" and left["origin"] == "existing":
        return "remove" if policy["leftovers"] in ("all", "only-copy") else "keep"
    return "keep"


# ---------------------------------------------------------------- C5b: progress, ownership, claims

def _journal_records(out_dir: str) -> list[dict]:
    try:
        with open(os.path.join(out_dir, "apply.log"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except FileNotFoundError:
        return []


def load_progress(out_dir: str, sha256: str) -> Progress:
    p: Progress = {"applied": False, "variants": {}, "deferred": [], "dropped": [], "intent": {}, "command": {}, "imported": [],
                   "done": [], "closed": {}, "removed": [], "counted": []}
    for r in _journal_records(out_dir):
        if r.get("mode") != "execute" or r.get("sha256") != sha256:
            continue
        kind, target, step, result = r.get("kind"), r.get("target"), r.get("step"), r.get("result")
        if r.get("stage") == "apply" and kind == "start":
            p["applied"] = True
        if kind == "outcome":
            if step == "variant" and result in ("added", "reused") and r.get("stage") == "apply":
                p["variants"][target] = result
            elif step == "row" and result == "deferred":
                p["deferred"].append(target)
            elif step == "row" and result == "dropped" and target not in p["dropped"]:
                p["dropped"].append(target)
        elif kind == "progress":
            if step == "intent":
                p["intent"][target] = result
            elif step == "command":
                p["command"][target] = result
            elif step == "dropped" and target not in p["dropped"]:
                p["dropped"].append(target)
            elif step in ("imported", "done", "removed", "counted") and target not in p[step]:
                p[step].append(target)
            elif step == "closed":
                p["closed"].setdefault(target, result)
    return p


def is_bound(unseeded: Unseeded, progress: Progress) -> str | None:
    if progress["variants"].get(unseeded["variant"] or "") not in ("added", "reused"):
        return "variant not applied"
    if any(h not in progress["deferred"] and h not in progress["dropped"] for h in unseeded["rows"]):
        return "row not deferred"
    return None


def closes(outcome: str) -> bool:
    return outcome.startswith(("skipped:", "failed:"))


def open_files(manifest: Manifest, progress: Progress) -> list[str]:
    return [u["unseeded_key"] for u in manifest["unseeded"] if u["action"] in ("link", "swap") and is_bound(u, progress) is None
            and u["unseeded_key"] not in progress["done"] and u["unseeded_key"] not in progress["closed"]]


def _read_run(out: str) -> tuple[Manifest, str] | None:
    try:
        with open(os.path.join(out, "manifest.json"), "rb") as fh:
            data = fh.read()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return json.loads(data), _sha(data)


def _applied_runs(state_dir: str) -> list[tuple[str, Manifest, str, Progress]]:
    if not os.path.isdir(state_dir):
        return []
    out = []
    for name in sorted(os.listdir(state_dir)):
        d = os.path.join(state_dir, name)
        run = _read_run(d) if os.path.isdir(d) else None
        if run is None:
            continue
        p = load_progress(d, run[1])
        if p["applied"]:
            out.append((d, run[0], run[1], p))
    return out


def find_unfinished(state_dir: str = STATE_DIR) -> list[tuple[str, str]]:
    return [(d, sha) for d, m, sha, p in _applied_runs(state_dir) if open_files(m, p)]


def active_claims(state_dir: str, exclude_out: str | None) -> Claims:
    claims = _empty_claims()
    skip = os.path.realpath(exclude_out) if exclude_out else None
    for d, m, _, p in _applied_runs(state_dir):
        if os.path.realpath(d) == skip:
            continue
        keys = set(open_files(m, p))
        vmap = {v["key"]: v for v in m["variants"]}
        for u in m["unseeded"]:
            if u["unseeded_key"] not in keys:
                continue
            claims["files"][u["unseeded_key"]] = d
            claims["inodes"][f"{u['dev']}:{u['ino']}"] = d
            for h in u["rows"]:
                claims["rows"][h] = d
            for a in u["aliases"] + ([u["library_path"]] if u["library_path"] else []):
                claims["paths"][a] = d
            v = vmap.get(u["variant"] or "")
            if v:
                if v["infohash"]:
                    claims["infohashes"][v["infohash"]] = d
                for x in [v["root"]] + [f["dst"] for f in v["files"]]:
                    if x:
                        claims["paths"][x] = d
            it = p["intent"].get(u["unseeded_key"])
            if it:
                claims["paths"][it["destination"]] = d
    return claims


def claimed_by(manifest: Manifest, claims: Claims) -> str | None:
    for r in manifest["rows"]:
        if r["action"] in ("drop", "replace") and r["hash"] in claims["rows"]:
            return claims["rows"][r["hash"]]
    for u in manifest["unseeded"]:
        if u["action"] not in ("link", "swap"):
            continue
        hits = [claims["files"].get(u["unseeded_key"]), claims["inodes"].get(f"{u['dev']}:{u['ino']}")]
        hits += [claims["paths"].get(a) for a in u["aliases"] + ([u["library_path"]] if u["library_path"] else [])]
        if any(hits):
            return next(x for x in hits if x)
    for v in manifest["variants"]:
        if v["action"] != "replace":
            continue
        if v["infohash"] in claims["infohashes"]:
            return claims["infohashes"][v["infohash"]]
        for x in [v["root"]] + [f["dst"] for f in v["files"]]:
            if x in claims["paths"]:
                return claims["paths"][x]
    for left in manifest["leftovers"]:
        if left["action"] == "remove" and left["path"] in claims["paths"]:
            return claims["paths"][left["path"]]
    return None


# ---------------------------------------------------------------- plan

def _reuse_layout(v: Variant, inventory: Inventory) -> Variant:
    t = inventory["torrents"].get(v["infohash"] or "")
    live = _live_match(v, t) if t else None
    if live is None:
        raise TorcleanError(f"variant {v['key']}: its torrent in the client no longer matches its layout; run a new scan")
    files = [{"path": f["path"], "size": f["size"], "dst": x["path"], "src": None, "dev": x["dev"], "ino": x["ino"], "mtime_ns": x["mtime_ns"]}
             for f, x in zip(v["files"], live)]
    return dict(v, root=t["save_path"], incomplete_root=None, files=files)


def derive_actions(inventory: Inventory, variants_file: VariantsFile, variants_sha256: str, claims: Claims, policy: Policy, now: float) -> Manifest:
    torrents = inventory["torrents"]
    claimed_rows = {h for h, t in torrents.items() if t["status"] == "unregistered" and h in claims["rows"]}
    us, claimed_files = [], 0
    for u in variants_file["unseeded"]:
        if (u["unseeded_key"] in claims["files"] or f"{u['dev']}:{u['ino']}" in claims["inodes"]
                or all(h in claimed_rows for h in u["rows"])):
            claimed_files += 1
            continue
        us.append(dict(u, rows=[h for h in u["rows"] if h not in claimed_rows]))
    inv: Inventory = {"generated_at": inventory["generated_at"], "torrents": {h: t for h, t in torrents.items() if h not in claimed_rows}}
    vs = [dict(v, in_client="unusable") if v["infohash"] and v["infohash"] in claims["infohashes"] else dict(v)
          for v in variants_file["variants"]]
    kind = variants_file["variant_kind"]
    us, vs = select_variants(us, vs, kind, policy)
    vs = [_reuse_layout(v, inv) if v["mode"] == "reuse" else v for v in vs]
    rows, us, vs = settle_blocked(inv, us, vs, policy)
    leftovers, counts = find_leftovers(reserved_from(inventory), rows, us, vs, library_index(), claims, now)
    entries = {left["entry_key"] for left in leftovers}
    for key in policy["keep_leftovers"]:
        if key not in entries:
            raise TorcleanError(f"--keep-leftover {key}: no leftover entry has that key")
    for left in leftovers:
        left["action"] = _leftover_action(left, policy)
    dl = sum(v["size"] for v in vs if v["mode"] == "download")
    deleted = sum(u["size"] for u in us if u["action"] == "swap" and not u["aliases_unresolved"])
    deleted += sum(x["size"] for x in leftovers if x["leftover_class"] == "only-copy" and x["action"] == "remove")
    unresolved = sum(u["size"] for u in us if u["action"] == "swap" and u["aliases_unresolved"])
    disk: Disk = {"download_gib": _gib(dl), "deleted_gib": _gib(deleted), "unresolved_gib": _gib(unresolved),
                  "net_gib": round(_gib(dl) - _gib(deleted), 3)}
    search = {s: sum(u["search"] == s for u in us) for s in SEARCH_VALUES}
    stopped = sum(str(t["state"]).startswith("stopped") for t in torrents.values())
    other = sum(t["status"] == "unknown" and not str(t["state"]).startswith("stopped") for t in torrents.values())
    return {"schema": 13, "generated_at": _iso(), "variants_sha256": variants_sha256, "variant_kind": kind,
            "sonarr": variants_file["sonarr"], "radarr": variants_file["radarr"], "extra_files": variants_file["extra_files"],
            "policy": policy, "not_classified": {"stopped": stopped, "other": other, "claimed_torrents": len(claimed_rows),
                                                 "claimed_files": claimed_files, **counts},
            "search": search, "disk": disk, "rows": rows, "unseeded": us, "variants": vs, "leftovers": leftovers}


def policy_flags(policy: Policy) -> list[str]:
    out: list[str] = []
    for k in policy["picks"]:
        out += ["--pick", k]
    if policy["no_variant"] != "keep":
        out += ["--no-variant", policy["no_variant"]]
    if policy["leftovers"] != "all":
        out += ["--leftovers", policy["leftovers"]]
    for k in policy["keep_leftovers"]:
        out += ["--keep-leftover", k]
    return out


def shell_line(argv: list[str]) -> str:
    return shlex.join(argv)


# ---------------------------------------------------------------- C6: rendered files

def _what(u: Unseeded) -> str:
    if u["seriesTitle"] is not None:
        return f"{u['seriesTitle']} S{u['seasonNumber'] or 0:02d}" + "".join(f"E{n:02d}" for n in u["episodeNumbers"])
    return u["movieTitle"] or "-"


def _file_words(u: Unseeded, manifest: Manifest) -> list[str]:
    s = u["search"]
    if s == "unsupported":
        if u["unsupported_reason"] == "several library names":
            return [f"not searched: it has {len(u['library_names'])} library names", *[f"  {n}" for n in u["library_names"]]]
        return [_NOT_SEARCHED[u["unsupported_reason"] or "not in a library"]]
    if s == "no-import":
        lines = [_SEARCH_WORDS["no-import"], *[f"  {c}" for c in u["companions"]]]
        cands = [v for v in manifest["variants"] if u["unseeded_key"] in v["covers"]]
        cands = rank_variants(u, cands, manifest["variant_kind"])
        nf = sum(v["state"] == "not-fetched" for v in cands)
        if nf:
            lines.append(f"{nf} of its {len(cands)} candidates were not fetched and not compared — see variants.txt")
        return lines
    if s == "blocked":
        b = u["blocked_by"] or {"row": "?", "unseeded_key": ""}
        other = next((x for x in manifest["unseeded"] if x["unseeded_key"] == b["unseeded_key"]), None)
        why = f"{other['path']} ({_file_words(other, manifest)[0]})" if other else b["unseeded_key"]
        return [f"a variant exists, but torrent {b['row']} is not replaced because of {why}"]
    return [_SEARCH_WORDS.get(s, s)]


def _torrent_lines(u: Unseeded, manifest: Manifest, indent: str) -> list[str]:
    rows = {r["hash"]: r for r in manifest["rows"]}
    lines, remain = [], 0
    for h in u["rows"]:
        if rows.get(h, {}).get("action") == "keep":
            lines.append(f"{indent}torrent {h}: kept")
            remain += 1
        else:
            lines.append(f"{indent}torrent {h}: this entry is removed by this go (--no-variant drop); the file stays")
    lines.append(f"{indent}after this go {remain} of its {len(u['rows'])} unregistered torrent entries remain")
    return lines


def _keep_block(u: Unseeded, manifest: Manifest, indent: str = "  ") -> list[str]:
    return [f"{indent}{u['path']}", f"{indent}  the file stays; no registered torrent seeds it",
            *[f"{indent}  {w}" for w in _file_words(u, manifest)], *_torrent_lines(u, manifest, indent + "  ")]


def _counts(manifest: Manifest) -> dict[str, Any]:
    rows, us, vs, lv = manifest["rows"], manifest["unseeded"], manifest["variants"], manifest["leftovers"]

    def size(xs: list) -> float:
        return _gib(sum(x["size"] for x in xs))
    return {"rows": rows, "drop": [r for r in rows if r["action"] == "drop"], "dup": [r for r in rows if r["action"] == "drop" and r["line"] == 1],
            "nv": [r for r in rows if r["action"] == "drop" and r["line"] == 4], "replace": [r for r in rows if r["action"] == "replace"],
            "keep": [r for r in rows if r["action"] == "keep"], "size": size,
            "swap": [u for u in us if u["action"] == "swap"], "link": [u for u in us if u["action"] == "link"],
            "kept": [u for u in us if u["action"] == "keep"], "succ": [v for v in vs if v["action"] == "replace"],
            "only": [x for x in lv if x["leftover_class"] == "only-copy" and x["action"] == "remove"],
            "linked": [x for x in lv if x["leftover_class"] == "linked" and x["action"] == "remove"]}


def render_summary(manifest: Manifest, sha256: str) -> str:
    c = _counts(manifest)
    us, size = manifest["unseeded"], c["size"]
    s = manifest["search"]
    apps = {"TV": sum(u["app"] == "sonarr" for u in us), "movie": sum(u["app"] == "radarr" for u in us), "none": sum(u["app"] is None for u in us)}
    nc, d = manifest["not_classified"], manifest["disk"]
    lines = [f"unregistered torrents found: {len(c['rows'])}",
             f"rows drop: {len(c['drop'])} ({size(c['drop'])} GiB) — duplicates={len(c['dup'])}, no variant, file stays={len(c['nv'])}",
             f"rows replace: {len(c['replace'])} ({size(c['replace'])} GiB)",
             f"rows keep: {len(c['keep'])} ({size(c['keep'])} GiB)",
             f"unseeded files: selected={s['selected']}, exhausted={s['exhausted']}, not-fetched={s['not-fetched']}",
             f"unseeded files: no-import (other files beside it: no hardlink reseed selected, no import)={s['no-import']}",
             f"unseeded files: blocked (a variant exists, one of its torrents is not replaced)={s['blocked']}",
             f"unseeded files: unsupported (not searched)={s['unsupported']}",
             f"unseeded files per action: link={len(c['link'])} swap={len(c['swap'])} keep={len(c['kept'])}",
             f"unseeded files per app: TV={apps['TV']} movie={apps['movie']} none={apps['none']}"]
    for mode in ("link", "download", "reuse"):
        vs = [v for v in c["succ"] if v["mode"] == mode]
        lines.append(f"successors {mode}: {len(vs)} ({size(vs)} GiB)")
    for cls in ("only-copy", "linked", "unknown-link"):
        xs = [x for x in manifest["leftovers"] if x["leftover_class"] == cls]
        rm = [x for x in xs if x["action"] == "remove"]
        freed = size(rm) if cls == "only-copy" else 0.0
        lines.append(f"leftovers {cls}: remove={len(rm)} keep={len(xs) - len(rm)} ({size(rm)} GiB nominal, {freed} GiB freed)")
    lines.append("leftovers: removing a linked name frees nothing, seeds nothing; only an only-copy removal frees bytes")
    lines.append(f"in work by an earlier run, left out: {nc['claimed_torrents']} torrents, {nc['claimed_files']} files")
    lines.append(f"disk (estimate): download {d['download_gib']} GiB, deleted {d['deleted_gib']} GiB, unresolved {d['unresolved_gib']} GiB, net {d['net_gib']} GiB")
    lines.append("not classified: " + " ".join(f"{k}={v}" for k, v in nc.items()))
    lines.append(f"kind={manifest['variant_kind']} flags={shell_line(policy_flags(manifest['policy'])) or '(none)'}")
    lines.append("full lists: report.md, approval.txt, variants.txt, leftovers.txt")
    lines.append(f"sha256={sha256}")
    return "\n".join(lines) + "\n"


def render_approval(manifest: Manifest, sha256: str, out_dir: str) -> str:
    c = _counts(manifest)
    size = c["size"]
    vmap = {v["key"]: v for v in manifest["variants"]}
    lines = [f"sha256={sha256}", f"deleted for good — {len(c['only'])} files, {size(c['only'])} GiB:"]
    lines += [f"  {_gib(x['size'])} GiB  {x['path']}" for x in c["only"]]
    if c["swap"]:
        lines.append(f"replaced, old file deleted once its successor is registered and in the library — {len(c['swap'])} files:")
        for u in c["swap"]:
            v = vmap[u["variant"]]
            lines.append(f"  old: {u['path']} ({_gib(u['size'])} GiB, {u['quality']}, {u['releaseGroup']})")
            lines += [f"    alias: {a}" for a in u["aliases"]]
            lines.append(f"    library: {u['library_path']}")
            if u["aliases_unresolved"]:
                lines.append("    links not found")
            lines.append(f"    → successor {v['key']} {v['mode']} {v['tracker']} {_gib(v['size'])} GiB {v['quality']} {v['releaseGroup']} "
                         f"seeders={v['seeders']} {v['title']}")
            lines.append(f"    new file goes to: {destination_dir(u)}")
    if c["link"]:
        lines.append(f"same file, new torrent — {len(c['link'])} files:")
        for u in c["link"]:
            v = vmap[u["variant"]]
            lines.append(f"  {u['path']} → successor {v['key']} link {v['tracker']} {_gib(v['size'])} GiB {v['title']}")
    lines.append(f"names removed, data stays, no seed gained — {len(c['linked'])} paths, {size(c['linked'])} GiB nominal, 0 freed "
                 f"(each removal frees nothing, seeds nothing)")
    lines.append(f"torrent entries dropped — {len(c['drop'])} now, {len(c['replace'])} after their successor is registered")
    if c["nv"]:
        lines.append(f"of those dropped now, {len(c['nv'])} hold a file that no registered torrent seeds; each such file stays on disk:")
        for r in c["nv"]:
            lines.append(f"  {r['hash']} {r['name']}")
            lines += [f"    {f['path']}" for f in r["files"]]
    if c["kept"]:
        lines.append(f"not replaced — {len(c['kept'])} files:")
        for u in c["kept"]:
            lines += _keep_block(u, manifest)
    if c["succ"]:
        lines.append(f"successors — {len(c['succ'])}:")
        for v in c["succ"]:
            replaces = sorted({h for u in manifest["unseeded"] if u["variant"] == v["key"] for h in u["rows"]})
            lines.append(f"  {v['key']} {v['mode']} {_gib(v['size'])} GiB {v['tracker']} {v['title']} — replaces {', '.join(replaces)}")
    d = manifest["disk"]
    lines.append(f"disk (estimate): download {d['download_gib']} GiB, deleted {d['deleted_gib']} GiB, unresolved {d['unresolved_gib']} GiB, net {d['net_gib']} GiB")
    lines.append("this go covers:")
    lines.append(shell_line(["apply", "--out", out_dir, "--sha256", sha256, "--execute"]))
    lines.append(shell_line(["finish", "--out", out_dir, "--sha256", sha256, "--execute", "--wait"]))
    lines.append(shell_line(["finish", "--out", out_dir, "--sha256", sha256, "--execute"]))
    return "\n".join(lines) + "\n"


def _pick_mark(v: Variant, u: Unseeded, kind: Kind) -> str:
    if u["search"] == "blocked":
        return "no — the file is blocked"
    if v["kind"] != _rank_kind(u, kind):
        return f"no — a {v['kind']} variant; this listing ranks {_rank_kind(u, kind)} variants (scan --variant-kind {v['kind']})"
    if v["state"] == "not-fetched":
        return "fetch first"
    if v["state"] == "unsupported":
        return "no — unsupported"
    if u["companions"]:
        if v["key"] == u["variant"]:
            return "no — used without it"
        if v["state"] == "proven" and _has_src(v, u) and v["in_client"] == "usable":
            return "no — the same file, but in the client on its own copy: using it would need an import"
        if v["in_client"] == "unusable":
            return "no — in the client, not usable"
        if v["state"] == "proven":
            return "no — used without it" if _has_src(v, u) else "no — proven on other files"
        return "no — not the same file: using it would need an import"
    if v["in_client"] == "unusable":
        return "no — in the client, not usable"
    if v["state"] == "proven":
        return "no — used without it" if (_has_src(v, u) or v["key"] == u["variant"]) else "no — proven on other files"
    if v["extras"]:
        return "no — it carries files the app would import with it"
    return "ready"


def render_variants(manifest: Manifest) -> str:
    rows = {r["hash"]: r for r in manifest["rows"]}
    lines: list[str] = []
    for u in manifest["unseeded"]:
        rs = ", ".join(f"{h} {rows[h]['action'] if h in rows else 'claimed'}" for h in u["rows"])
        lines.append(f"{u['unseeded_key']} app={u['app']} {_what(u)} {u['quality']} {u['releaseGroup']} {_gib(u['size'])} GiB search={u['search']}")
        lines.append(f"  path: {u['path']}")
        lines.append(f"  rows: {rs}")
        if u["search"] == "unsupported":
            lines += [f"  {w}" for w in _file_words(u, manifest)]
            continue
        if u["search"] == "blocked" and u["blocked_by"]:
            other = next((x for x in manifest["unseeded"] if x["unseeded_key"] == u["blocked_by"]["unseeded_key"]), None)
            lines.append(f"  not replaced: torrent {u['blocked_by']['row']} is not replaced because of {other['path'] if other else '?'}")
        if u["companions"]:
            lines.append("  other files beside it in the library: only a hardlink reseed of the same file is accepted; no import will run")
            lines += [f"    {c}" for c in u["companions"]]
        cover = sorted((v for v in manifest["variants"] if u["unseeded_key"] in v["covers"]),
                       key=lambda v: (v["releaseWeight"], -(v["seeders"] or 0), v["key"]))
        for v in cover:
            mark = "*" if v["key"] == u["variant"] else " "
            lines.append(f"  {mark} {v['key']} {v['kind']} {_gib(v['size'])} GiB {v['quality']} {v['releaseGroup']} {v['tracker']} "
                         f"seeders={v['seeders']} state={v['state']} in_client={v['in_client']} {v['title']} pick: {_pick_mark(v, u, manifest['variant_kind'])}")
        if not cover:
            lines.append("  no variant covers it")
    return "\n".join(lines) + ("\n" if lines else "")


def render_leftovers(manifest: Manifest) -> str:
    entries: dict[str, list[Leftover]] = {}
    for x in manifest["leftovers"]:
        entries.setdefault(x["entry"], []).append(x)
    out = []
    for entry, xs in sorted(entries.items(), key=lambda kv: -sum(x["size"] for x in kv[1])):
        acts = {x["action"] for x in xs}
        freed = sum(x["size"] for x in xs if x["leftover_class"] == "only-copy" and x["action"] == "remove")
        newest = datetime.fromtimestamp(max(x["mtime_ns"] for x in xs) / 1e9, timezone.utc).strftime("%Y-%m-%d")
        out.append(f"{xs[0]['entry_key']} files={len(xs)} {_gib(sum(x['size'] for x in xs))} GiB freed={_gib(freed)} GiB "
                   f"classes={','.join(sorted({x['leftover_class'] for x in xs}))} action={acts.pop() if len(acts) == 1 else 'mixed'} "
                   f"newest={newest} {entry}")
    return "\n".join(out) + ("\n" if out else "")


def render_report(manifest: Manifest, sha256: str) -> str:
    vmap = {v["key"]: v for v in manifest["variants"]}
    lines = ["# torclean report", "", "## Summary", "", "```", render_summary(manifest, sha256).rstrip("\n"), "```", "", "## Rows", ""]
    for r in manifest["rows"]:
        lines.append(f"- {r['hash']} line {r['line']} {r['action']} holders: {', '.join(r['registered_holders']) or '-'} — {r['name']}")
    lines += ["", "## Unseeded files", ""]
    for u in manifest["unseeded"]:
        lines.append(f"- {u['unseeded_key']} {u['path']} search={u['search']}")
        lines += [f"  - alias: {a}" for a in u["aliases"]]
        lines += [f"  - library: {n}" for n in u["library_names"]]
        lines += [f"  - companion: {c}" for c in u["companions"]]
        if u["variant"]:
            v = vmap[u["variant"]]
            lines.append(f"  - successor: {v['key']} {v['mode']} {v['tracker']} {_gib(v['size'])} GiB {v['title']}")
            lines.append(f"  - destination directory: {destination_dir(u) if u['app'] else '-'}")
        else:
            lines += [f"  {x}" for x in _keep_block(u, manifest, "  ")[1:]]
    lines += ["", "## Claimed by earlier runs", ""]
    claims = active_claims(STATE_DIR, None)
    per: dict[str, int] = {}
    for d in claims["files"].values():
        per[d] = per.get(d, 0) + 1
    lines += [f"- {d}: {n} files" for d, n in sorted(per.items())] or ["- none"]
    lines += ["", "## Leftovers", ""]
    entries: dict[str, list[Leftover]] = {}
    for x in manifest["leftovers"]:
        entries.setdefault(x["entry"], []).append(x)
    for entry, xs in sorted(entries.items()):
        lines.append(f"- {xs[0]['entry_key']} {entry}: {len(xs)} files, {_gib(sum(x['size'] for x in xs))} GiB")
        lines += [f"  - only copy, {x['action']}: {x['path']}" for x in xs if x["leftover_class"] == "only-copy"]
    lines += ["", "## Not classified", ""]
    lines += [f"- {k}: {v}" for k, v in manifest["not_classified"].items()]
    lines += ["", f"Empty directories found (reported, not removed): {manifest['not_classified'].get('empty_dirs', 0)}", "", f"sha256={sha256}"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- C5: checks

def check_row(row: Row, live: Inventory, manifest: Manifest) -> str | None:
    t = live["torrents"].get(row["hash"])
    if t is None:
        return "gone"
    if t["state"].startswith("stopped"):
        return "stopped"
    if t["status"] == "registered":
        return "registered again"
    ev = t["evidence"]
    if t["status"] != "unregistered" or ev is None or (ev["tracker"], ev["msg"]) != (row["evidence"]["tracker"], row["evidence"]["msg"]):
        return "evidence changed"
    have = {f["path"]: f for f in t["files"]}
    for f in row["files"]:
        x = have.get(f["path"])
        if x is None or (x["dev"], x["ino"], x["size"], x["mtime_ns"]) != (f["dev"], f["ino"], f["size"], f["mtime_ns"]):
            return "file changed"
    vmap = {v["key"]: v for v in manifest["variants"]}
    ignore = {vmap[k]["infohash"] for k in row["variants"] if k in vmap and vmap[k]["infohash"]}
    searches = [u["search"] for u in manifest["unseeded"] if row["hash"] in u["rows"]]
    if decide_row(t, live, manifest["policy"], searches, ignore) != (row["line"], row["action"]):
        return "decision changed"
    approved = {(u["dev"], u["ino"]) for u in manifest["unseeded"] if u["unseeded_key"] in row["unseeded"]}
    uncovered = {k for k, held in holders(live, row["hash"], ignore).items() if not held}
    if uncovered != approved:                        # a file that lost its holder is no approved unseeded file of this row
        return "decision changed"
    return None


def _artifact_changed(variant: Variant, out_dir: str) -> bool:
    try:
        data = _read_bytes(os.path.join(out_dir, variant["torrent_file"] or ""))
        layout = torrent_layout(data)
    except TorcleanError:
        return True
    return (_sha(data) != variant["torrent_sha256"] or layout["infohash"] != variant["infohash"]
            or [list(x) for x in layout["files"]] != [[f["path"], f["size"]] for f in variant["files"]])


def check_variant(variant: Variant, live: Inventory, manifest: Manifest, out_dir: str) -> str | None:
    if _artifact_changed(variant, out_dir):
        return "artifact changed"
    if variant["mode"] in ("link", "download"):
        if variant["infohash"] in live["torrents"]:
            return "already in client"
        roots = [variant["root"]] + ([variant["incomplete_root"]] if variant["mode"] == "download" and variant["incomplete_root"] else [])
        if any(os.path.lexists(host_path(r)) for r in roots):
            return "destination exists"
        for t in live["torrents"].values():
            if any(_under(p, r) for p in t["reserved"] + [t["save_path"], t["download_path"], t["content_path"]] if p for r in roots):
                return "destination exists"
        if variant["mode"] == "link":
            for f in variant["files"]:
                st = _lstat(f["src"] or "")
                if st is None or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (f["dev"], f["ino"], f["size"], f["mtime_ns"]):
                    return "source changed"
        else:
            for mount in (host_path(DOWNLOADS), INCOMPLETE_MOUNT[1]):
                if shutil.disk_usage(mount).free < variant["size"]:
                    return "no space"
    else:
        t = live["torrents"].get(variant["infohash"] or "")
        if (t is None or t["status"] != "registered" or t["save_path"].rstrip("/") != (variant["root"] or "").rstrip("/")
                or not _under(t["save_path"], DOWNLOADS) or set(_listed_paths(t)) != {f["dst"] for f in variant["files"]}
                or len(t["files"]) != _listed_count(t) or not all(f["complete"] for f in t["files"])):
            return "not usable"
        have = {f["path"]: f for f in t["files"]}
        for f in variant["files"]:
            x = have.get(f["dst"])
            if x is None or (x["dev"], x["ino"], x["size"], x["mtime_ns"]) != (f["dev"], f["ino"], f["size"], f["mtime_ns"]):
                return "not usable"
    for r in manifest["rows"]:
        if variant["key"] in r["variants"]:
            reason = check_row(r, live, manifest)
            if reason:
                return f"row drifted:{r['hash']}:{reason}"
    return None


def check_leftover(leftover: Leftover, reserved: Reserved, ignore: set[str]) -> str | None:
    if not reserved["complete"]:
        return "ownership unknown"
    hp = host_path(leftover["path"])
    try:
        st = os.lstat(hp)
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    if not _under(os.path.realpath(os.path.dirname(hp)), os.path.realpath(host_path(DOWNLOADS))):
        return "outside downloads"
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (leftover["dev"], leftover["ino"], leftover["size"], leftover["mtime_ns"]):
        return "file changed"
    if is_reserved(leftover["path"], reserved, ignore):
        return "in use"
    if leftover["leftover_class"] == "linked" and not any(_same_inode(_lstat(s), leftover["dev"], leftover["ino"]) for s in leftover["survivors"]):
        return "last link"
    if leftover["leftover_class"] == "only-copy" and st.st_nlink != 1:
        return "link count changed"
    return None


# ---------------------------------------------------------------- C5b: checks and import predicates

def check_layout(variant: Variant, live: Inventory) -> str | None:
    t = live["torrents"].get(variant["infohash"] or "")
    if t is None:
        return "successor gone"
    if t["save_path"].rstrip("/") != (variant["root"] or "").rstrip("/") or set(_listed_paths(t)) != {f["dst"] for f in variant["files"]}:
        return "successor layout changed"
    if t["progress"] == 1:
        have = {f["path"]: f for f in t["files"]}
        for f in variant["files"]:
            x = have.get(f["dst"])
            if x is None:
                return "successor layout changed"
            if variant["mode"] == "link" and x["ino"] != f["ino"]:
                return "successor layout changed"
            if variant["mode"] == "reuse" and (x["dev"], x["ino"], x["size"], x["mtime_ns"]) != (f["dev"], f["ino"], f["size"], f["mtime_ns"]):
                return "successor layout changed"
            if variant["mode"] == "download" and x["size"] != f["size"]:
                return "successor layout changed"
    return None


def successor_ready(variant: Variant, live_torrent: dict | None, live_files: list[dict]) -> str | None:
    if live_torrent is None:
        return "not registered"
    if live_torrent.get("progress") != 1 or not live_files or any(f.get("progress") != 1 for f in live_files):
        return "downloading"
    present = len(file_links(live_torrent, live_files)) == len(live_files)
    return None if classify(live_torrent, present) == "registered" else "not registered"


def kept_copy(unseeded: Unseeded) -> str | None:
    return next((a for a in unseeded["aliases"] if _same_inode(_lstat(a), unseeded["dev"], unseeded["ino"])), None)


def _file_records(app: App, what: dict) -> list[dict]:
    """C1d "the app's file record": the records the app holds for the episodes or the movie a file stands for.
    Every requested episode must exist and have a file; one that does not adds a record with no id or path, so a
    partial mapping is never "one file"."""
    if app == "sonarr":
        sid = str(what["seriesId"])
        by_id = {e.get("id"): e.get("episodeFileId") for e in app_get("sonarr", "episode", seriesId=sid)}
        fids = [by_id.get(i) for i in what["episodeIds"]]
        recs = [{"id": f["id"], "path": f.get("path")} for f in app_get("sonarr", "episodefile", seriesId=sid) if f.get("id") in set(fids)]
        if not what["episodeIds"] or any(not x for x in fids) or len(recs) != len(set(fids)):
            recs.append({"id": None, "path": None})
        return recs
    return [{"id": f["id"], "path": f.get("path")} for f in app_get("radarr", "moviefile", movieId=str(what["movieId"]))]


def swap_destination(unseeded: Unseeded, source: str, manifest: Manifest, progress: Progress, claims: Claims) -> tuple[str, bool]:
    dest = posixpath.join(destination_dir(unseeded), posixpath.basename(source))
    replaces = dest == unseeded["library_path"]
    if replaces:
        if not _same_inode(_lstat(dest), unseeded["dev"], unseeded["ino"]):
            raise TorcleanError("library destination exists")
    elif os.path.lexists(host_path(dest)):
        raise TorcleanError("library destination exists")
    mine = set(open_files(manifest, progress))
    if any(k != unseeded["unseeded_key"] and k in mine and it["destination"] == dest for k, it in progress["intent"].items()):
        raise TorcleanError("library name in use")
    if dest in claims["paths"]:
        raise TorcleanError("library name in use")
    res = read_reserved(dest)
    if not res["complete"] or is_reserved(dest, res, set()):
        raise TorcleanError("library name in use")
    return dest, replaces


def import_verified(intent: ImportIntent) -> str | None:
    recs = _file_records(intent["app"], intent)
    for r in recs:
        if r["path"] and r["path"] != intent["destination"] and _same_inode(_lstat(r["path"]), intent["dev"], intent["ino"]):
            return "destination"
    src, dst = _lstat(intent["source"]), _lstat(intent["destination"])
    if (_same_inode(src, intent["dev"], intent["ino"]) and src.st_nlink >= 2 and _same_inode(dst, intent["dev"], intent["ino"])
            and len(recs) == 1 and recs[0]["path"] == intent["destination"]):
        return None
    return "verify"


def poll_command(app: App, command_id: int, wait_s: float = COMMAND_WAIT_S) -> str:
    global _DEADLINE
    outer = _DEADLINE
    deadline = _clock() + wait_s if outer is None else min(outer, _clock() + wait_s)
    _DEADLINE = deadline                     # one deadline for each request's timeout, each sleep and the end of the loop
    status = "queued"                        # an acknowledged command that was not read in time counts as still active
    try:
        while deadline - _clock() >= 1.0:    # a GET starts only when its whole timeout (at least 1 s) ends by the deadline
            try:
                status = (_status_get(app, f"command/{command_id}") or {}).get("status") or "unknown"
            except TorcleanError as e:
                if getattr(e, "http_status", None) == 404:
                    return "unknown"
                raise
            now = _clock()
            if status not in ACTIVE or now >= deadline:
                break
            _sleep(min(5.0, deadline - now))
        return status                        # after the deadline: the last status read, never another GET
    finally:
        _DEADLINE = outer


def reconcile_import(intent: ImportIntent, progress: Progress) -> str:
    app, key = intent["app"], intent["unseeded_key"]
    if key in progress["command"]:
        status = poll_command(app, progress["command"][key], _remaining(COMMAND_WAIT_S))
        if status in ACTIVE:
            return "running"
        v = import_verified(intent)
        if v is None:
            return "imported"
        if v == "destination":
            return "failed:import:destination"
        if status == "unknown":
            return "unresolved"
        return "failed:import:verify" if status == "completed" else f"failed:import:{status}"
    for c in app_get(app, "command") or []:
        files = (c.get("body") or {}).get("files") or []
        if c.get("name") == "ManualImport" and c.get("status") in ACTIVE and any(f.get("path") == intent["source"] for f in files):
            return "running"
    return "imported" if import_verified(intent) is None else "unresolved"


def journaled_names(manifest: Manifest, progress: Progress, unseeded_key: str) -> list[str]:
    out = []
    for g in manifest["unseeded"]:
        it = progress["intent"].get(g["unseeded_key"])
        if g["unseeded_key"] == unseeded_key or not it:
            continue
        if g["library_path"] and _same_inode(_lstat(g["library_path"]), g["dev"], g["ino"]):
            out.append(g["library_path"])
        if _same_inode(_lstat(it["destination"]), it["dev"], it["ino"]):
            out.append(it["destination"])
    return sorted(set(out))


def check_swap(unseeded: Unseeded, variant: Variant, live: Inventory, manifest: Manifest, progress: Progress) -> str | None:
    u = unseeded
    st = _lstat(u["path"])
    if st is None or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_nlink) != (u["dev"], u["ino"], u["size"], u["mtime_ns"], u["nlink"]):
        return "old file changed"
    lp = u["library_path"] or ""
    if not _same_inode(_lstat(lp), u["dev"], u["ino"]):
        return "library changed"
    if any(n != lp for n in library_index().get((u["dev"], u["ino"]), [])):
        return "library changed"
    recs = _file_records(u["app"], u)
    file_id = u["episodeFileId"] if u["app"] == "sonarr" else u["movieFileId"]
    if len(recs) != 1 or recs[0]["id"] != file_id or recs[0]["path"] != lp:
        return "library changed"
    naming = app_get(u["app"], "config/naming")
    if u["app"] == "sonarr":
        snap = manifest["sonarr"]
        if bool(naming.get("renameEpisodes")) != snap["renameEpisodes"] or naming.get("seasonFolderFormat") != snap["seasonFolderFormat"]:
            return "destination changed"
        series = app_get("sonarr", f"series/{u['seriesId']}")
        try:
            want = season_dir(series.get("path") or "", bool(series.get("seasonFolder")), snap["seasonFolderFormat"], u["seasonNumber"] or 0)
        except TorcleanError:
            return "destination changed"
        if want != posixpath.dirname(lp):
            return "destination changed"
    else:
        if bool(naming.get("renameMovies")) != manifest["radarr"]["renameMovies"]:
            return "destination changed"
        if (app_get("radarr", f"movie/{u['movieId']}") or {}).get("path") != u["moviePath"]:
            return "destination changed"
    if companions(u, library_videos(u), journaled_names(manifest, progress, u["unseeded_key"])):
        return "companion files"
    if extra_file_settings(u["app"]) != manifest["extra_files"][u["app"]]:
        return "extra files"
    res = read_reserved(lp)
    if not res["complete"] or is_reserved(lp, res, set()):
        return "library name in use"
    for h, t in live["torrents"].items():
        if h != variant["infohash"] and t["status"] == "registered" and any(
                f["complete"] and (f["dev"], f["ino"]) == (u["dev"], u["ino"]) for f in t["files"]):
            return "now seeded"
    for r in manifest["rows"]:
        if r["hash"] in u["rows"]:
            reason = check_row(r, live, manifest)
            if reason:
                return f"row drifted:{r['hash']}:{reason}"
    return None


def import_item(unseeded: Unseeded, variant: Variant) -> dict:
    u, found = unseeded, []
    for f in variant["files"]:
        for item in app_get(u["app"], "manualimport", folder=f["dst"], filterExistingFiles="false") or []:
            if item.get("path") != f["dst"]:
                continue
            if u["app"] == "sonarr":
                if (item.get("series") or {}).get("id") == u["seriesId"] and sorted(e.get("id") for e in item.get("episodes") or []) == sorted(u["episodeIds"]):
                    found.append({"path": item["path"], "seriesId": u["seriesId"], "episodeIds": sorted(u["episodeIds"]),
                                  "quality": item.get("quality"), "languages": item.get("languages") or [],
                                  "releaseGroup": item.get("releaseGroup"), "releaseType": item.get("releaseType")})
            elif (item.get("movie") or {}).get("id") == u["movieId"]:
                found.append({"path": item["path"], "movieId": u["movieId"], "quality": item.get("quality"),
                              "languages": item.get("languages") or [], "releaseGroup": item.get("releaseGroup")})
    if len(found) != 1:
        raise TorcleanError("import mapping")
    return found[0]


# ---------------------------------------------------------------- journal

class _Journal:
    def __init__(self, out_dir: str, stage: Stage, mode: Mode, sha256: str):
        self.run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + f"-{os.getpid()}"
        self.stage, self.mode, self.sha = stage, mode, sha256
        fd = os.open(os.path.join(out_dir, "apply.log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self.fh = os.fdopen(fd, "a", encoding="utf-8")

    def rec(self, kind: str, target: str = "", step: str = "", result: Any = None) -> None:
        self.fh.write(json.dumps({"ts": _iso(), "run": self.run, "stage": self.stage, "mode": self.mode, "sha256": self.sha,
                                  "kind": kind, "target": target, "step": step, "result": result}, ensure_ascii=False) + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())

    def close(self) -> None:
        self.fh.close()


def _gates(manifest: Manifest, sha256: str, out_dir: str) -> None:
    data = _read_bytes(os.path.join(out_dir, "manifest.json"))
    if _sha(data) != sha256:
        raise TorcleanError(f"{out_dir}/manifest.json does not have sha256 {sha256}; use the sha256= line the last plan printed")
    if json.loads(data) != manifest:                 # the manifest acted on is the one parsed from the checked bytes
        raise TorcleanError(f"{out_dir}/manifest.json changed while it was read; run the command again")
    if _sha(_read_bytes(os.path.join(out_dir, "variants.json"))) != manifest["variants_sha256"]:
        raise TorcleanError("variants.json changed since this manifest was made (variants_sha256); run: "
                            + shell_line(["plan", "--out", out_dir, *policy_flags(manifest["policy"])]))


def _finish_line(out_dir: str, sha256: str, wait: bool) -> str:
    return shell_line(["finish", "--out", out_dir, "--sha256", sha256, "--execute"] + (["--wait"] if wait else []))


def _overlap_gate(manifest: Manifest, out_dir: str) -> None:
    other = claimed_by(manifest, active_claims(STATE_DIR, out_dir))
    if other:
        run = _read_run(other)
        raise TorcleanError(f"this manifest touches work that the unfinished run {other} still owns; finish that run first: "
                            + _finish_line(other, run[1] if run else "?", False))


def _post_state(check: Any, outcomes: Any) -> str:
    """A post-state whose reads fail is a mismatch; the outcomes are already journaled."""
    try:
        return check(outcomes)
    except (TorcleanError, OSError):
        return "mismatch"


def _end_unread(j: _Journal, targets: list[tuple[str, str]], e: Exception) -> None:
    """A read outside every target failed before the first one: each target is recorded not-attempted, the run ends failed."""
    for kind, target in targets:
        j.rec("outcome", target, kind, "not-attempted")
    j.rec("end", "", "", {"post_state": None, "failed": True, "error": str(e)})
    j.close()
    raise TorcleanError(f"{e}; the run stopped before its first target, every target is not-attempted (log: apply.log, run {j.run})") from None


def _redirected(container_path: str, root: str) -> bool:
    """True when a directory on the way to the name is a symlink or leads outside root: the name is never unlinked then."""
    parent = os.path.dirname(host_path(container_path))
    root_h = host_path(root)
    rel = os.path.relpath(parent, root_h)
    return rel.startswith("..") or os.path.realpath(parent) != os.path.normpath(os.path.join(os.path.realpath(root_h), rel))


def _prune(path_h: str, j: _Journal, target: str, pruned: list[str]) -> None:
    root = host_path(DOWNLOADS).rstrip("/")
    d = os.path.dirname(path_h)
    while d != root and _under(d, root):
        try:
            if os.listdir(d):
                return
            j.rec("write", target, "rmdir", _container(d))
            os.rmdir(d)
        except OSError:
            return
        j.rec("write", target, "rmdir", "ok")
        pruned.append(_container(d))
        d = os.path.dirname(d)


# ---------------------------------------------------------------- C5: apply

def apply_manifest(manifest: Manifest, sha256: str, out_dir: str, *, execute: bool) -> ApplyRun:
    _gates(manifest, sha256, out_dir)
    lock = writer_lock(out_dir) if execute else None
    try:
        _overlap_gate(manifest, out_dir)
        return _Apply(manifest, sha256, out_dir, execute).run()
    finally:
        if lock is not None:          # the CLI ends right after; a crash ends the process and releases it the same way
            lock.close()


class _Apply:
    def __init__(self, manifest: Manifest, sha256: str, out_dir: str, execute: bool):
        self.m, self.sha, self.out, self.execute = manifest, sha256, out_dir, execute
        self.j = _Journal(out_dir, "apply", "execute" if execute else "dry-run", sha256)
        self.pruned: list[str] = []

    def run(self) -> ApplyRun:
        m, j = self.m, self.j
        j.rec("start")
        variants = [v for v in m["variants"] if v["action"] == "replace"]
        rows = [r for r in m["rows"] if r["action"] in ("drop", "replace")]
        lefts = [x for x in m["leftovers"] if x["action"] == "remove"]
        drops = {r["hash"] for r in rows if r["action"] == "drop"}
        try:
            live = _live_inventory()
            reserved = read_reserved(None)
            vreason = {v["key"]: check_variant(v, live, m, self.out) for v in variants}
            rreason = {r["hash"]: check_row(r, live, m) for r in rows}
            lreason = {x["path"]: check_leftover(x, reserved, drops) for x in lefts}
        except (TorcleanError, OSError) as e:
            _end_unread(j, [("variant", v["key"]) for v in variants] + [("row", r["hash"]) for r in rows]
                        + [("leftover", x["path"]) for x in lefts], e)
        for kind, d in (("variant", vreason), ("row", rreason), ("leftover", lreason)):
            for target, reason in d.items():
                j.rec("precheck", target, kind, reason)
        deferrable = {r["hash"] for r in rows if r["action"] == "replace" and rreason[r["hash"]] is None
                      and all(vreason.get(k) is None for k in r["variants"])}
        for v in variants:
            if vreason[v["key"]] is None and not any(v["key"] in r["variants"] and r["hash"] in deferrable for r in rows):
                vreason[v["key"]] = "no row to replace"
        out: dict[tuple[str, str], str] = {}
        state = {"failed": False}

        def decide(kind: str, target: str, act: Any) -> str:
            """One outcome per target, journaled the moment it is known; a handled error fails this target and stops the rest."""
            if state["failed"]:
                o = "not-attempted"
            else:
                try:
                    o = act()
                except (TorcleanError, OSError) as e:
                    o = f"failed:{e}"
            state["failed"] = state["failed"] or o.startswith("failed:")
            out[(kind, target)] = o
            j.rec("outcome", target, kind, o)
            return o
        for v in variants:
            k = v["key"]
            decide("variant", k, lambda v=v, k=k: f"skipped:{vreason[k]}" if vreason[k] else
                   (("would-reuse" if v["mode"] == "reuse" else "would-add") if not self.execute else self.add_variant(v)))
        vout = {k: o for (kind, k), o in out.items()}

        def row_outcome(r: Row) -> str:
            if rreason[r["hash"]]:
                return f"skipped:{rreason[r['hash']]}"
            if r["action"] == "replace":
                ok = all(vout.get(k) in (("added", "reused") if self.execute else ("would-add", "would-reuse")) for k in r["variants"])
                return ("deferred" if self.execute else "would-defer") if ok else "skipped:variant not applied"
            return "would-drop" if not self.execute else self.drop_row(r)
        for r in rows:
            decide("row", r["hash"], lambda r=r: row_outcome(r))
        rout = {k: o for (kind, k), o in out.items() if kind == "row"}

        def leftover_outcome(x: Leftover) -> str:
            if x["origin"] == "freed" and any(rout.get(h) not in ("dropped", "would-drop") for h in x["freed_by"]):
                return "skipped:freed row not dropped"
            if lreason[x["path"]]:
                return f"skipped:{lreason[x['path']]}"
            return "would-remove" if not self.execute else self.remove_leftover(x)
        for x in lefts:
            decide("leftover", x["path"], lambda x=x: leftover_outcome(x))
        results: list[ApplyResult] = [{"kind": kind, "target": target, "outcome": o} for (kind, target), o in out.items()]
        post = _post_state(self.post_state, out) if self.execute else None
        j.rec("end", "", "", {"post_state": post, "failed": state["failed"]})
        j.close()
        return {"run": j.run, "stage": "apply", "mode": j.mode, "sha256": self.sha, "results": results,
                "pruned_dirs": self.pruned, "post_state": post}

    def add_variant(self, v: Variant) -> str:
        j, k = self.j, v["key"]
        reason = check_variant(v, _live_inventory(), self.m, self.out)
        if reason:
            return f"skipped:{reason}"
        if v["mode"] == "reuse":
            return "reused"
        data = _read_bytes(os.path.join(self.out, v["torrent_file"]))           # the very bytes that are checked and uploaded
        if _sha(data) != v["torrent_sha256"] or torrent_layout(data)["infohash"] != v["infohash"]:
            return "skipped:artifact changed"
        made_dirs: list[str] = []
        made_links: list[tuple[str, int, int]] = []
        added = False                                    # set only once this run's own torrents/add returned success
        try:
            if v["mode"] == "link":
                root_h = host_path(v["root"])
                j.rec("write", k, "mkdir", v["root"])
                try:
                    os.mkdir(root_h)                     # C5 2.3: must not exist; someone else's directory is never linked into
                except FileExistsError:
                    j.rec("write", k, "mkdir", "exists")
                    return "skipped:destination exists"
                made_dirs.append(root_h)
                j.rec("write", k, "mkdir", "ok")
                for f in v["files"]:
                    dst_h = host_path(f["dst"])
                    chain = []
                    d = os.path.dirname(dst_h)
                    while not os.path.isdir(d) and _under(d, root_h):
                        chain.append(d)
                        d = os.path.dirname(d)
                    for d in reversed(chain):
                        j.rec("write", k, "mkdir", _container(d))
                        os.mkdir(d)
                        made_dirs.append(d)
                        j.rec("write", k, "mkdir", "ok")
                    j.rec("write", k, "link", f["dst"])
                    os.link(host_path(f["src"]), dst_h)
                    made_links.append((dst_h, f["dev"], f["ino"]))
                    j.rec("write", k, "link", "ok")
            fields = {"savepath": v["root"], "contentLayout": "NoSubfolder", "category": CROSS_CATEGORY[v["app"]], "tags": CROSS_SEED_TAG,
                      "stopped": "true", "skip_checking": "false", "autoTMM": "false"}
            if v["mode"] == "link":
                fields["useDownloadPath"] = "false"
            else:
                fields.update(useDownloadPath="true", downloadPath=v["incomplete_root"])
            j.rec("write", k, "torrents/add", v["infohash"])
            qbt_post("torrents/add", fields, {f"{k}.torrent": data})
            added = True                                 # qBittorrent answers "Fails." (TorcleanError) when the hash is already there
            j.rec("write", k, "torrents/add", "ok")
            t, files = self.wait(v["infohash"], lambda t: True, 30)
            if t is None:
                raise TorcleanError("added torrent not found")
            names = sorted(f["name"] for f in files)
            if (t.get("category") != CROSS_CATEGORY[v["app"]] or (t.get("save_path") or "").rstrip("/") != v["root"].rstrip("/")
                    or names != sorted(f["path"] for f in v["files"])
                    or (v["mode"] == "download" and (t.get("download_path") or "").rstrip("/") != (v["incomplete_root"] or "").rstrip("/"))):
                raise TorcleanError("added torrent differs from the approved layout")
            if v["mode"] == "link":
                j.rec("write", k, "torrents/recheck", v["infohash"])
                qbt_post("torrents/recheck", {"hashes": v["infohash"]})
                j.rec("write", k, "torrents/recheck", "ok")
                t, files = self.wait(v["infohash"], lambda t: not str(t.get("state", "")).startswith(("checking", "queuedForChecking", "moving")) , 6 * 3600)
                if (t is None or t.get("progress") != 1 or t.get("amount_left") != 0 or t.get("state") != "stoppedUP"
                        or any(f.get("progress") != 1 for f in files)):
                    raise TorcleanError("recheck did not end complete")
            j.rec("write", k, "torrents/start", v["infohash"])
            qbt_post("torrents/start", {"hashes": v["infohash"]})
            j.rec("write", k, "torrents/start", "ok")
            if v["mode"] == "link":
                t, _ = self.wait(v["infohash"], lambda t: t.get("state") in SEEDING_STATES, 60)
                if t is None or t.get("state") not in SEEDING_STATES:
                    raise TorcleanError("started torrent is not seeding")
                for f in v["files"]:
                    st = _lstat(f["src"])
                    if st is None or (st.st_size, st.st_mtime_ns) != (f["size"], f["mtime_ns"]):
                        raise TorcleanError("source changed after start")
            else:
                t, _ = _live_torrent(v["infohash"])
                if t is None or str(t.get("state", "")).startswith("stopped") or t.get("state") in ("error", "missingFiles"):
                    raise TorcleanError("started torrent is stopped or in error")
            return "added"
        except (TorcleanError, OSError) as e:
            note = self.rollback(v, made_dirs, made_links, added)
            return f"failed:{e}{note}"

    def wait(self, infohash: str, done: Any, limit_s: float) -> tuple[dict | None, list[dict]]:
        deadline = _clock() + limit_s
        while True:
            t, files = _live_torrent(infohash)
            if (t is not None and done(t)) or _clock() >= deadline:
                return t, files
            _sleep(2)

    def rollback(self, v: Variant, made_dirs: list[str], made_links: list[tuple[str, int, int]], added: bool) -> str:
        """Undo only what this run provably made; whenever the torrent's state or a link's reservation is unknown, links stay."""
        j, k, ih = self.j, v["key"], v["infohash"] or ""
        note = ""
        try:
            present = _live_torrent(ih)[0] is not None
            if present and added:
                j.rec("write", k, "rollback torrents/delete", ih)
                qbt_post("torrents/delete", {"hashes": ih, "deleteFiles": "false"})
                j.rec("write", k, "rollback torrents/delete", "ok")
                if _live_torrent(ih)[0] is not None:
                    note = f"; torrent {ih} is still in the client after the rollback delete"
            elif present:                                # not proven to be this run's: left alone and reported
                note = f"; torrent {ih} left in the client: this run cannot prove it added it"
                j.rec("write", k, "rollback torrents/delete", "left: not added by this run")
        except TorcleanError as e:
            j.rec("write", k, "rollback torrents/delete", f"failed:{e}")
            note = f"; rollback cannot tell whether torrent {ih} is gone: {e}"
        if note:                                         # its files may be the links this run made; leave them too
            return note + "; links left at " + v["root"] if made_links else note
        left = False
        for dst_h, dev, ino in reversed(made_links):
            try:
                st = os.lstat(dst_h)
                if (st.st_dev, st.st_ino) != (dev, ino):
                    continue
                name = _container(dst_h)
                res = read_reserved(name)                # uncached: a torrent that uses the link now keeps it
                if not res["complete"] or is_reserved(name, res, set()):
                    left = True
                    continue
                if not _same_inode(os.lstat(dst_h), dev, ino) or _redirected(name, DOWNLOADS):
                    left = True                          # replaced during the read: not this run's file any more
                    continue
                j.rec("write", k, "rollback unlink", name)
                os.unlink(dst_h)
                j.rec("write", k, "rollback unlink", "ok")
            except FileNotFoundError:
                pass
            except (OSError, TorcleanError):
                left = True
        for d in reversed(made_dirs):
            try:
                if not os.listdir(d):
                    j.rec("write", k, "rollback rmdir", _container(d))
                    os.rmdir(d)
                    j.rec("write", k, "rollback rmdir", "ok")
            except OSError:
                pass
        return "; links left at " + v["root"] if left else ""

    def drop_row(self, r: Row) -> str:
        reason = check_row(r, _live_inventory(), self.m)
        if reason:
            return f"skipped:{reason}"
        return _drop_entry(self.j, self.out, r)

    def remove_leftover(self, x: Leftover) -> str:
        j, p = self.j, x["path"]
        reason = check_leftover(x, read_reserved(p), set())
        if reason:
            return f"skipped:{reason}"
        hp = host_path(p)
        try:
            j.rec("write", p, "unlink", p)
            os.unlink(hp)
            j.rec("write", p, "unlink", "ok")
        except OSError as e:
            return f"failed:{e}"
        if os.path.lexists(hp):
            return "failed:still on disk"
        if x["leftover_class"] == "linked" and not any(_same_inode(_lstat(s), x["dev"], x["ino"]) for s in x["survivors"]):
            return "failed:no survivor holds the data"
        _prune(hp, j, p, self.pruned)
        return "removed"

    def post_state(self, out: dict[tuple[str, str], str]) -> str:
        live = _live_inventory()
        ok = True
        rmap = {r["hash"]: r for r in self.m["rows"]}
        for (kind, target), o in out.items():
            if kind == "row" and o == "dropped":
                ok &= target not in live["torrents"]
                if rmap[target]["line"] == 1:
                    for f in rmap[target]["files"]:
                        ok &= any(t["status"] == "registered" and any(x["complete"] and (x["dev"], x["ino"]) == (f["dev"], f["ino"]) for x in t["files"])
                                  for t in live["torrents"].values())
            elif kind == "row" and o == "deferred":
                ok &= target in live["torrents"]
            elif kind == "variant" and o == "added":
                v = next(x for x in self.m["variants"] if x["key"] == target)
                t = live["torrents"].get(v["infohash"])
                ok &= (t is not None and t["category"] == CROSS_CATEGORY[v["app"]] and CROSS_SEED_TAG in t["tags"]
                       and t["save_path"].rstrip("/") == v["root"].rstrip("/") and not t["state"].startswith("stopped"))
                if v["mode"] == "link":
                    for f in v["files"]:
                        st = _lstat(f["src"])
                        ok &= st is not None and (st.st_size, st.st_mtime_ns) == (f["size"], f["mtime_ns"])
            elif kind == "leftover" and o == "removed":
                x = next(y for y in self.m["leftovers"] if y["path"] == target)
                ok &= not os.path.lexists(host_path(target))
                if x["leftover_class"] == "linked":
                    ok &= any(_same_inode(_lstat(s), x["dev"], x["ino"]) for s in x["survivors"])
        result = "ok" if ok else "mismatch"
        self.j.rec("verify", "", "post-state", result)
        return result


def _drop_entry(j: _Journal, out_dir: str, r: Row) -> str:
    h = r["hash"]
    try:
        data = qbt_get("torrents/export", hash=h)
        os.makedirs(os.path.join(out_dir, "dropped"), mode=0o700, exist_ok=True)
        _write_private(os.path.join(out_dir, "dropped", f"{h}.torrent"), data if isinstance(data, bytes) else json.dumps(data).encode())
        j.rec("write", h, "torrents/delete", h)
        qbt_post("torrents/delete", {"hashes": h, "deleteFiles": "false"})
        j.rec("write", h, "torrents/delete", "ok")
        if qbt_get("torrents/info", hashes=h):
            return "failed:still in the client after delete"
        for f in r["files"]:
            if not _same_inode(_lstat(f["path"]), f["dev"], f["ino"]):
                return f"failed:file gone after delete: {f['path']}"
    except (TorcleanError, OSError) as e:
        return f"failed:{e}"
    return "dropped"


# ---------------------------------------------------------------- C5b: finish

def finish_manifest(manifest: Manifest, sha256: str, out_dir: str, *, execute: bool, wait_hours: float) -> ApplyRun:
    _gates(manifest, sha256, out_dir)
    if not load_progress(out_dir, sha256)["applied"]:
        raise TorcleanError("run apply first: " + shell_line(["apply", "--out", out_dir, "--sha256", sha256, "--execute"]))
    lock = writer_lock(out_dir) if execute else None
    try:
        return _Finish(manifest, sha256, out_dir, execute).run(wait_hours)
    finally:
        if lock is not None:
            lock.close()


class _Finish:
    def __init__(self, manifest: Manifest, sha256: str, out_dir: str, execute: bool):
        self.m, self.sha, self.out, self.execute = manifest, sha256, out_dir, execute
        self.j = _Journal(out_dir, "finish", "execute" if execute else "dry-run", sha256)
        self.files = [u for u in manifest["unseeded"] if u["action"] in ("link", "swap")]
        self.vmap = {v["key"]: v for v in manifest["variants"]}
        self.final: dict[str, str] = {}           # file key or row hash -> an outcome no later pass of this run changes
        self.failed = False
        self.pruned: list[str] = []
        self.bound: set[str] = set()

    def prog(self) -> Progress:
        return load_progress(self.out, self.sha)

    def keep(self, target: str, outcome: str) -> str:
        if closes(outcome) or outcome in ("swapped", "linked", "dropped"):
            self.final[target] = outcome
        if outcome.startswith("failed:"):
            self.failed = True
        return outcome

    def guard(self, target: str, act: Any) -> Any:
        """A handled error fails this target; the run then stops and every remaining target gets not-attempted."""
        try:
            return act()
        except (TorcleanError, OSError) as e:
            return self.keep(target, f"failed:{e}")

    def run(self, wait_hours: float) -> ApplyRun:
        global _DEADLINE
        self.j.rec("start")
        deadline = _clock() + wait_hours * 3600 if wait_hours > 0 else None
        _DEADLINE = deadline                             # polls and HTTP reads of this run never wait past it
        error: Exception | None = None
        try:
            while True:
                try:
                    fo, ro = self.one_pass()
                except (TorcleanError, OSError) as e:    # a read outside every target, such as a pass's first inventory read
                    error, self.failed = e, True
                    p = self.prog()
                    fo = {f["unseeded_key"]: self.final.get(f["unseeded_key"], "not-attempted") for f in self.files}
                    ro = {r["hash"]: self.final.get(r["hash"], "not-attempted") for r in self.m["rows"] if r["hash"] in p["deferred"]}
                    break
                if not self.execute or self.failed or deadline is None or not any(o in WAITABLE for o in fo.values()):
                    break
                now = _clock()
                if now >= deadline:
                    break
                _sleep(min(FINISH_POLL_S, deadline - now))
                if _clock() >= deadline:                 # the wait ended during the sleep: no pass after the deadline
                    break
        finally:
            _DEADLINE = None
        results: list[ApplyResult] = []
        for k, o in fo.items():
            self.j.rec("outcome", k, "file", o)
            results.append({"kind": "file", "target": k, "outcome": o})
        for h, o in ro.items():
            self.j.rec("outcome", h, "row", o)
            results.append({"kind": "row", "target": h, "outcome": o})
        if self.execute:
            p = self.prog()
            for k, o in fo.items():
                if closes(o) and not o.startswith("skipped:closed:") and k in self.bound and k not in p["closed"]:
                    self.j.rec("progress", k, "closed", o)
        post = _post_state(self.post_state, fo) if self.execute and error is None else None
        self.j.rec("end", "", "", {"post_state": post, "failed": self.failed} | ({"error": str(error)} if error else {}))
        self.j.close()
        if error is not None:
            raise TorcleanError(f"{error}; the run stopped, every target without an outcome is not-attempted (log: apply.log, run {self.j.run})")
        return {"run": self.j.run, "stage": "finish", "mode": self.j.mode, "sha256": self.sha, "results": results,
                "pruned_dirs": self.pruned, "post_state": post}

    def one_pass(self) -> tuple[dict[str, str], dict[str, str]]:
        p = self.prog()
        mine = set(open_files(self.m, p))
        inv, raw = _live_read()
        fo: dict[str, str | None] = {}
        ready: list[tuple[Unseeded, Variant]] = []
        for f in self.files:                                            # step 1: reconcile, read-only
            k = f["unseeded_key"]
            if self.failed:
                fo[k] = "not-attempted"
                continue
            if k in self.final:
                fo[k] = self.final[k]
                continue
            if k in p["closed"]:
                c = p["closed"][k]
                fo[k] = self.keep(k, "skipped:closed:" + (c[len("skipped:"):] if c.startswith("skipped:") else c))
                continue
            if k not in mine:
                if k in p["done"]:
                    fo[k] = self.keep(k, "swapped" if f["action"] == "swap" else "linked")
                else:
                    fo[k] = self.keep(k, f"skipped:{is_bound(f, p) or 'not open'}")
                continue
            self.bound.add(k)
            fo[k] = self.guard(k, lambda f=f: self.reconcile_one(f, p, inv, raw, ready))
        for f, v in ready:                                              # step 2: import
            k = f["unseeded_key"]
            fo[k] = "not-attempted" if self.failed else self.guard(k, lambda f=f, v=v: self.import_one(f, v))
        ro: dict[str, str] = {}
        p = self.prog()
        for r in self.m["rows"]:                                        # step 3: drop rows
            h = r["hash"]
            if h not in p["deferred"]:
                continue
            ro[h] = self.final.get(h, "not-attempted") if self.failed else self.guard(h, lambda r=r: self.drop_one(r, fo, mine, p))
        p = self.prog()
        for f in self.files:                                            # step 4: clean
            k = f["unseeded_key"]
            if fo.get(k) is not None:
                continue
            if self.failed:
                fo[k] = "not-attempted"
                continue
            if not self.execute:
                fo[k] = "would-swap" if f["action"] == "swap" else "would-link"
                continue
            fo[k] = self.guard(k, lambda f=f: self.clean_one(f, ro, p))
        return {k: o or "not-attempted" for k, o in fo.items()}, ro

    def reconcile_one(self, f: Unseeded, p: Progress, inv: Inventory, raw: dict, ready: list) -> str | None:
        k = f["unseeded_key"]
        v = self.vmap[f["variant"]]
        imported = False
        if f["action"] == "swap" and k in p["intent"]:
            try:
                r = reconcile_import(p["intent"][k], p)
            except (TorcleanError, OSError):             # the command, the library or an inode cannot be read now
                r = "unresolved"                         # no evidence the import ended: the intent and claim stay
            if r in ("running", "unresolved"):
                return "pending:import running" if r == "running" else "pending:import unresolved"
            if r != "imported":
                return self.keep(k, r)
            imported = True
            if self.execute and k not in p["imported"]:
                self.j.rec("progress", k, "imported")
        reason = check_layout(v, inv)
        if reason:
            return self.keep(k, f"skipped:{reason}")
        t, files = raw[v["infohash"]]
        reason = successor_ready(v, t, files)
        if reason:
            return f"pending:{reason}"
        if f["action"] == "swap" and not imported:
            ready.append((f, v))
        return None

    def import_one(self, f: Unseeded, v: Variant) -> str | None:
        k = f["unseeded_key"]
        live, raw = _live_read()                                         # (a) fresh: layout, readiness and every check_swap read
        reason = check_layout(v, live)
        if reason:
            return self.keep(k, f"skipped:{reason}")
        t, files = raw[v["infohash"]]
        reason = successor_ready(v, t, files)
        if reason:
            return f"pending:{reason}"
        reason = check_swap(f, v, live, self.m, self.prog())
        if reason:
            return self.keep(k, f"skipped:{reason}")
        try:                                                            # (b)
            body = import_item(f, v)
        except TorcleanError as e:
            return self.keep(k, f"failed:{e}")
        ef = self.m["extra_files"][f["app"]]
        if ef["importExtraFiles"] and disk_extras(posixpath.dirname(body["path"]), ef["extraFileExtensions"]):
            return self.keep(k, "skipped:extra files")
        try:                                                            # (c)
            dest, replaces = swap_destination(f, body["path"], self.m, self.prog(), active_claims(STATE_DIR, self.out))
        except TorcleanError as e:
            return self.keep(k, f"skipped:{e}")
        kept = kept_copy(f)                                             # (d)
        if kept is None:
            return self.keep(k, "skipped:no kept copy")
        if not self.execute:
            return "would-swap"
        st = os.lstat(host_path(body["path"]))
        intent: ImportIntent = {"unseeded_key": k, "app": f["app"], "source": body["path"], "dev": st.st_dev, "ino": st.st_ino,
                                "destination": dest, "kept": kept, "seriesId": f["seriesId"], "episodeIds": list(f["episodeIds"]),
                                "movieId": f["movieId"], "replaces_old_name": replaces}
        self.j.rec("progress", k, "intent", intent)                      # (e)
        try:                                                            # (f)
            resp = app_post(intent["app"], "command", {"name": "ManualImport", "importMode": "copy", "files": [body]})
        except TorcleanError:
            return "pending:import unresolved"       # submission unknown; the intent stands and the next pass reconciles
        if not isinstance(resp, dict) or not isinstance(resp.get("id"), int):
            return "pending:import unresolved"
        self.j.rec("progress", k, "command", resp["id"])
        try:
            status = poll_command(intent["app"], resp["id"], _remaining(COMMAND_WAIT_S))
            if status in ACTIVE:
                return "pending:import running"
            verdict = import_verified(intent)                            # (g)
        except (TorcleanError, OSError):
            return "pending:import unresolved"           # acknowledged, but its state cannot be read: the intent and claim stay
        if verdict is None:
            self.j.rec("progress", k, "imported")
            return None
        if verdict != "destination" and status == "unknown":
            return "pending:import unresolved"       # as reconcile_import: no evidence that the command ended, the claim stays
        src_h, dst_h = host_path(intent["source"]), host_path(dest)
        if not os.path.lexists(src_h) and _same_inode(_lstat(dest), intent["dev"], intent["ino"]):
            self.j.rec("write", k, "link back", intent["source"])
            os.link(dst_h, src_h)
            self.j.rec("write", k, "link back", "ok")
            outcome = "failed:import moved the file"
        else:
            outcome = "failed:import:" + ("destination" if verdict == "destination" else ("verify" if status == "completed" else status))
        lib = _lstat(f["library_path"] or "")                            # (h)
        kst = _lstat(kept)
        self.j.rec("verify", k, "partial effect", {
            "library_path": f["library_path"], "library_inode": [lib.st_dev, lib.st_ino] if lib else None,
            "app_records": _file_records(f["app"], f), "kept": kept, "kept_inode": [kst.st_dev, kst.st_ino] if kst else None})
        print(f"old file kept at {kept}" if _same_inode(kst, f["dev"], f["ino"]) else f"old file not found at {kept}")
        return self.keep(k, outcome)

    def drop_one(self, r: Row, fo: dict[str, str | None], mine: set[str], p: Progress) -> str:
        h = r["hash"]
        if h in self.final:
            return self.final[h]
        if h in p["dropped"]:
            return self.keep(h, "dropped")
        fs = [f for f in self.files if h in f["rows"]]
        if any(f["unseeded_key"] in p["closed"] or closes(fo.get(f["unseeded_key"]) or "") for f in fs):
            return self.keep(h, "skipped:file closed")
        for f in fs:
            k = f["unseeded_key"]
            if k not in mine and k not in p["done"]:
                return "pending"
            if (fo.get(k) or "").startswith("pending:"):                 # a pending outcome of this pass vetoes the drop
                return "pending"
            v = self.vmap[f["variant"]]
            t, files = _live_torrent(v["infohash"])
            if t is None or check_layout(v, build_inventory([t], {t["hash"]: files})) or successor_ready(v, t, files):
                return "pending"
            if f["action"] == "swap" and (k not in p["intent"] or import_verified(p["intent"][k]) is not None):
                return "pending"                         # the import is judged now, never by an earlier journal mark
        reason = check_row(r, _live_inventory(), self.m)
        if reason:
            return self.keep(h, f"skipped:{reason}")
        if not self.execute:
            return "would-drop"
        o = _drop_entry(self.j, self.out, r)
        if o == "dropped":
            self.j.rec("progress", h, "dropped")
        return self.keep(h, o)

    def clean_one(self, f: Unseeded, ro: dict[str, str], p: Progress) -> str:
        k = f["unseeded_key"]
        present = {t["hash"] for t in qbt_get("torrents/info", hashes="|".join(f["rows"]))} if f["rows"] else set()
        if present:
            return "pending:rows" if any(ro.get(h) == "pending" for h in present) else self.keep(k, "skipped:row not dropped")
        v = self.vmap[f["variant"]]                      # the survivor, read again now that the other rows were processed
        t, files = _live_torrent(v["infohash"])
        reason = "successor gone" if t is None else check_layout(v, build_inventory([t], {t["hash"]: files}))
        if reason:
            return self.keep(k, f"skipped:{reason}")
        reason = successor_ready(v, t, files)
        if reason:
            return f"pending:{reason}"
        if f["action"] == "link" and not _same_inode(_lstat(f["library_path"] or ""), f["dev"], f["ino"]):
            return self.keep(k, "skipped:library changed")   # a link file's data must stay at its library name
        return self.keep(k, self.clean(f, p))

    def clean(self, f: Unseeded, p: Progress) -> str:
        """C5b step 4: one name at a time, each with its own uncached reservation read and inode check right before its unlink."""
        k, j = f["unseeded_key"], self.j
        names: list[tuple[str, str]] = []
        if f["action"] == "swap":
            it = p["intent"][k]
            if import_verified(it) is not None:
                return "failed:import:verify"
            lp = f["library_path"] or ""
            if lp != it["destination"] and _same_inode(_lstat(lp), f["dev"], f["ino"]):
                if lp in library_videos(f):              # a library video the app lists there, for any episode, stays
                    return "failed:import:verify"
                names.append((lp, MEDIA_ROOT))
        names += [(a, DOWNLOADS) for a in f["aliases"]]
        reasons: list[str] = []
        for name, root in names:
            st = _lstat(name)
            if st is None:
                continue
            if not _same_inode(st, f["dev"], f["ino"]):
                reasons.append("file changed")
                continue
            if _redirected(name, root):
                reasons.append("outside downloads" if root == DOWNLOADS else "file changed")
                continue
            res = read_reserved(name)
            if not res["complete"]:
                reasons.append("ownership unknown")
                continue
            if is_reserved(name, res, set()):
                reasons.append("in use")
                continue
            st = _lstat(name)                            # the inode is checked again after the read, right before the unlink
            if not _same_inode(st, f["dev"], f["ino"]) or _redirected(name, root):
                reasons.append("file changed")
                continue
            others = [n for n, _ in names if n != name and _same_inode(_lstat(n), f["dev"], f["ino"])]
            count = (f["action"] == "swap" and not others and not reasons and k not in p["counted"]
                     and not f["aliases_unresolved"] and st.st_nlink == 1)   # F's last known name, and the data has no other link
            hp = host_path(name)
            j.rec("write", k, "unlink", name)
            os.unlink(hp)
            j.rec("write", k, "unlink", "ok")
            if root == DOWNLOADS:
                j.rec("progress", name, "removed")
                _prune(hp, j, k, self.pruned)
            if count:
                j.rec("progress", k, "counted")
        if reasons:
            return f"pending:old name:{reasons[0]}"
        j.rec("progress", k, "done")
        return "swapped" if f["action"] == "swap" else "linked"

    def post_state(self, fo: dict[str, str]) -> str:
        p = self.prog()
        ok = True
        for f in self.files:
            k, o = f["unseeded_key"], fo.get(f["unseeded_key"])
            if o not in ("swapped", "linked"):
                continue
            v = self.vmap[f["variant"]]
            t, files = _live_torrent(v["infohash"])
            ok &= t is not None and successor_ready(v, t, files) is None
            ok &= not any(_lstat(a) is not None for a in f["aliases"])
            if o == "swapped":
                it = p["intent"][k]
                ok &= import_verified(it) is None
                lp = _lstat(f["library_path"] or "")
                ok &= lp is None or (it["destination"] == f["library_path"] and _same_inode(lp, it["dev"], it["ino"]))
                ok &= not (qbt_get("torrents/info", hashes="|".join(f["rows"])) if f["rows"] else [])
            else:                                        # the recorded inodes, not just names that exist
                ok &= all(_same_inode(_lstat(x["dst"]), x["dev"], x["ino"]) for x in v["files"])
                ok &= _same_inode(_lstat(f["library_path"] or ""), f["dev"], f["ino"])
        result = "ok" if ok else "mismatch"
        self.j.rec("verify", "", "post-state", result)
        return result


# ---------------------------------------------------------------- CLI

def _policy(args: argparse.Namespace) -> Policy:
    return {"picks": list(args.pick), "no_variant": args.no_variant, "leftovers": args.leftovers, "keep_leftovers": list(args.keep_leftover)}


def _plan(out: str, policy: Policy, kind_arg: str | None, searches: int, fetches: int) -> int:
    if _applied(out):
        raise TorcleanError(f"{out} was already applied; a new listing needs a new scan: {shell_line(['scan', *policy_flags(policy)])}")
    vf, vsha = load_variants(out)
    if kind_arg and kind_arg != vf["variant_kind"]:
        raise TorcleanError(f"this listing was made with --variant-kind {vf['variant_kind']}; for {kind_arg} run a new scan: "
                            + shell_line(["scan", "--variant-kind", kind_arg, *policy_flags(policy)]))
    claims = active_claims(STATE_DIR, out)
    inventory = json.loads(_read_bytes(os.path.join(out, "inventory.json")))
    try:
        manifest = derive_actions(inventory, vf, vsha, claims, policy, _clock())
    except _FetchFirst as e:
        raise TorcleanError(f"--pick {e.key}: that variant was not fetched; run: {shell_line(['variants', '--out', out, '--fetch', e.key])}") from None
    data = _dump(manifest)
    sha = _sha(data)
    _write_private(os.path.join(out, "manifest.json"), data)
    for name, text in (("report.md", render_report(manifest, sha)), ("summary.txt", render_summary(manifest, sha)),
                       ("approval.txt", render_approval(manifest, sha, out)), ("variants.txt", render_variants(manifest)),
                       ("leftovers.txt", render_leftovers(manifest))):
        _write_private(os.path.join(out, name), text.encode())
    run = apply_manifest(manifest, sha, out, execute=False)
    _print_apply(run, manifest, out)
    print(render_summary(manifest, sha), end="")
    print(f"out={out}")
    print(f"report={out}/report.md")
    print(f"approval={out}/approval.txt")
    print(f"variants={out}/variants.txt")
    print(f"leftovers={out}/leftovers.txt")
    print(f"searches={searches}")
    print(f"fetches={fetches}")
    print("replan=" + shell_line(["plan", "--out", out, *policy_flags(policy)]))
    print(f"sha256={sha}")
    return 0


def _count(results: list[ApplyResult], kind: str) -> dict[str, int]:
    c: dict[str, int] = {}
    for r in results:
        if r["kind"] == kind:
            key = r["outcome"].split(":", 1)[0]
            c[key] = c.get(key, 0) + 1
    return c


def _print_apply(run: ApplyRun, manifest: Manifest, out: str) -> int:
    res = run["results"]
    for r in res:
        if r["outcome"].startswith(("skipped:", "failed:")):
            print(f"{r['outcome'].split(':', 1)[0]} {r['kind']} {r['target']} {r['outcome'].split(':', 1)[1]}")
    rows = {r["hash"]: r for r in manifest["rows"]}
    vs = {v["key"]: v for v in manifest["variants"]}
    lv = {x["path"]: x for x in manifest["leftovers"]}
    rc, vc, lc = _count(res, "row"), _count(res, "variant"), _count(res, "leftover")
    if run["mode"] == "dry-run":
        print(f"rows would-drop={rc.get('would-drop', 0)} would-defer={rc.get('would-defer', 0)} skipped={rc.get('skipped', 0)}")
        print(f"variants would-add={vc.get('would-add', 0)} would-reuse={vc.get('would-reuse', 0)} skipped={vc.get('skipped', 0)}")
        print(f"leftovers would-remove={lc.get('would-remove', 0)} skipped={lc.get('skipped', 0)}")
        print(f"run={run['run']}")
        print(f"log={out}/apply.log")
        return 0
    outc = {(r["kind"], r["target"]): r["outcome"] for r in res}
    dropped = [rows[t] for (k, t), o in outc.items() if k == "row" and o == "dropped"]
    added = [vs[t] for (k, t), o in outc.items() if k == "variant" and o in ("added", "reused")]
    unused = [v for v in added if not all(outc.get(("row", r["hash"])) == "deferred" for r in manifest["rows"] if v["key"] in r["variants"])]
    removed = [lv[t] for (k, t), o in outc.items() if k == "leftover" and o == "removed"]
    pending = sum(1 for u in manifest["unseeded"] if u["action"] in ("link", "swap") and outc.get(("variant", u["variant"])) in ("added", "reused")
                  and all(outc.get(("row", h)) == "deferred" for h in u["rows"]))
    print(f"rows dropped={len(dropped)} deferred={rc.get('deferred', 0)} nominal_gib={_gib(sum(r['size'] for r in dropped))} "
          f"skipped={rc.get('skipped', 0)} failed={rc.get('failed', 0)} not_attempted={rc.get('not-attempted', 0)}")
    print(f"variants added={vc.get('added', 0)} reused={vc.get('reused', 0)} unused={len(unused)} "
          f"download_gib={_gib(sum(v['size'] for v in added if v['mode'] == 'download'))} skipped={vc.get('skipped', 0)} "
          f"failed={vc.get('failed', 0)} not_attempted={vc.get('not-attempted', 0)}")
    for v in unused:
        print(f"unused variant {v['key']} {v['title']}")
    print(f"leftovers removed={len(removed)} nominal_gib={_gib(sum(x['size'] for x in removed))} "
          f"freed_gib={_gib(sum(x['size'] for x in removed if x['leftover_class'] == 'only-copy'))} skipped={lc.get('skipped', 0)} "
          f"failed={lc.get('failed', 0)} not_attempted={lc.get('not-attempted', 0)}")
    print(f"pruned_dirs={len(run['pruned_dirs'])}")
    print(f"post_state={run['post_state']}")
    print(f"pending={pending}")
    if pending:
        print("finish=" + _finish_line(out, run["sha256"], True))
    print(f"run={run['run']}")
    print(f"log={out}/apply.log")
    return 1 if rc.get("failed") or vc.get("failed") or lc.get("failed") or run["post_state"] == "mismatch" else 0


def _print_finish(run: ApplyRun, manifest: Manifest, out: str) -> int:
    res = run["results"]
    for r in res:
        if r["outcome"].startswith(("skipped:", "failed:", "pending:")):
            print(f"{r['outcome'].split(':', 1)[0]} {r['kind']} {r['target']} {r['outcome'].split(':', 1)[1]}")
    fc, rc = _count(res, "file"), _count(res, "row")
    pending = fc.get("pending", 0)                       # files that wait; the rows line counts its own pending
    if run["mode"] == "dry-run":
        print(f"files would-swap={fc.get('would-swap', 0)} would-link={fc.get('would-link', 0)} pending={fc.get('pending', 0)} skipped={fc.get('skipped', 0)}")
        print(f"rows would-drop={rc.get('would-drop', 0)} pending={rc.get('pending', 0)} skipped={rc.get('skipped', 0)}")
        print(f"run={run['run']}")
        print(f"log={out}/apply.log")
        return 0
    p = load_progress(out, run["sha256"])
    sizes = {u["unseeded_key"]: u["size"] for u in manifest["unseeded"]}
    swaps = {u["unseeded_key"] for u in manifest["unseeded"] if u["action"] == "swap"}
    deleted = sum(sizes[k] for k in p["counted"])
    unresolved = sum(sizes[k] for k in p["done"] if k in swaps and k not in p["counted"])
    print(f"files swapped={fc.get('swapped', 0)} linked={fc.get('linked', 0)} pending={fc.get('pending', 0)} skipped={fc.get('skipped', 0)} "
          f"failed={fc.get('failed', 0)} not_attempted={fc.get('not-attempted', 0)} deleted_gib={_gib(deleted)} unresolved_gib={_gib(unresolved)}")
    print(f"rows dropped={rc.get('dropped', 0)} pending={rc.get('pending', 0)} skipped={rc.get('skipped', 0)} failed={rc.get('failed', 0)} "
          f"not_attempted={rc.get('not-attempted', 0)}")
    print(f"pruned_dirs={len(run['pruned_dirs'])}")
    print(f"post_state={run['post_state']}")
    print(f"pending={pending}")
    if pending:
        print("finish=" + _finish_line(out, run["sha256"], True))
    print(f"run={run['run']}")
    print(f"log={out}/apply.log")
    return 1 if fc.get("failed") or rc.get("failed") or run["post_state"] == "mismatch" else 0


def _load_manifest(out: str) -> Manifest:
    return json.loads(_read_bytes(os.path.join(out, "manifest.json")))


def _inventory_stage(out: str) -> Inventory:
    inv = _live_inventory()
    _write_private(os.path.join(out, "inventory.json"), _dump(inv))
    return inv


def _variants_stage(out: str, inv: Inventory, kind: Kind, naming: tuple[SonarrNaming, RadarrNaming]) -> tuple[int, int]:
    sonarr, radarr = naming
    extra = {"sonarr": extra_file_settings("sonarr"), "radarr": extra_file_settings("radarr")}
    unseeded = find_unseeded(inv, downloads_index(DOWNLOADS), library_index(MEDIA_ROOT))
    _, searches, fetches = find_variants(unseeded, inv, out, kind, sonarr, radarr, extra, [])
    return searches, fetches


def _pickable(v: Variant, vf: VariantsFile) -> bool:
    files = [u for u in vf["unseeded"] if u["unseeded_key"] in v["covers"] and u["search"] != "unsupported"]
    return (v["state"] == "not-proven" and v["in_client"] != "unusable" and not v["extras"] and bool(files)
            and not any(u["companions"] for u in files) and all(v["kind"] == _rank_kind(u, vf["variant_kind"]) for u in files))


def _applied(out: str) -> bool:
    return any(r.get("mode") == "execute" and r.get("stage") == "apply" for r in _journal_records(out))


def _out_lock(out: str) -> int:
    """An exclusive lock on the OUT directory itself for the life of one command: no two commands change one run's files."""
    fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise TorcleanError(f"another torclean command is working on {out}; wait until it ends") from None
    return fd


def _out_dir(path: str) -> str:
    if not os.path.isdir(path):
        raise TorcleanError(f"--out {path}: no such directory")
    return os.path.abspath(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="torclean.py", description="Replace or drop unregistered torrents and remove leftover download files. Dry-run unless --execute.")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="{status,scan,inventory,variants,plan,apply,finish}")
    sub.add_parser("status", help="unfinished runs and the writer lock; no network")

    def policy_args(p: argparse.ArgumentParser, kind_default: str | None) -> None:
        p.add_argument("--variant-kind", choices=["episode", "pack"], default=kind_default)
        p.add_argument("--pick", action="append", default=[], metavar="KEY")
        p.add_argument("--no-variant", choices=["keep", "drop"], default="keep")
        p.add_argument("--leftovers", choices=["all", "only-copy", "none"], default="all")
        p.add_argument("--keep-leftover", action="append", default=[], metavar="KEY")
    policy_args(sub.add_parser("scan", help="preflight, inventory, variants, plan and a dry-run into a new OUT"), "episode")
    p = sub.add_parser("inventory", help="inventory only, into DIR")
    p.add_argument("--out", required=True, metavar="DIR")
    p = sub.add_parser("variants", help="search and fetch variants into DIR; --fetch KEY fetches one more")
    p.add_argument("--out", required=True, metavar="DIR")
    p.add_argument("--fetch", action="append", default=[], metavar="KEY")
    p = sub.add_parser("plan", help="derive the manifest from DIR without network, then a dry-run")
    p.add_argument("--out", required=True, metavar="DIR")
    policy_args(p, None)
    p = sub.add_parser("apply", help="stage 1 (dry-run unless --execute)")
    p.add_argument("--out", required=True, metavar="DIR")
    p.add_argument("--sha256", required=True, metavar="HEX")
    p.add_argument("--execute", action="store_true")
    p = sub.add_parser("finish", help="stage 2 (dry-run unless --execute)")
    p.add_argument("--out", required=True, metavar="DIR")
    p.add_argument("--sha256", required=True, metavar="HEX")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--wait-hours", type=float, default=12.0, metavar="N")
    args = ap.parse_args(argv)
    held: int | None = None
    try:
        if args.cmd == "status":
            writer = lock_holder()
            unfinished = find_unfinished(STATE_DIR)
            print(f"running={1 if writer else 0}")
            if writer:
                print(f"out={writer[1]}")
                print(f"pid={writer[0]}")
            print(f"unfinished={len(unfinished)}")
            if not writer:
                for out, sha in unfinished:
                    print("finish=" + _finish_line(out, sha, False))
            return 0
        if args.cmd == "inventory":
            out = _out_dir(args.out)
            held = _out_lock(out)
            if _applied(out):                  # an applied run's inputs are fixed, as for variants
                raise TorcleanError(f"{out} was already applied; its inventory cannot change; a new listing needs a new scan: {shell_line(['scan'])}")
            inv = _inventory_stage(out)
            print(f"unregistered={sum(t['status'] == 'unregistered' for t in inv['torrents'].values())}")
            return 0
        if args.cmd == "variants":
            out = _out_dir(args.out)
            held = _out_lock(out)
            if _applied(out):                  # an applied run's inputs are fixed: finish needs their digests
                raise TorcleanError(f"{out} was already applied; its variants cannot change; a new listing needs a new scan: {shell_line(['scan'])}")
            inv = json.loads(_read_bytes(os.path.join(out, "inventory.json")))
            if args.fetch:
                vf, _ = load_variants(out)
                vf, searches, fetches = find_variants(vf["unseeded"], inv, out, vf["variant_kind"], vf["sonarr"], vf["radarr"], vf["extra_files"], args.fetch)
                vmap = {v["key"]: v for v in vf["variants"]}
                for key in args.fetch:
                    print(f"key={key} state={vmap[key]['state']} in_client={vmap[key]['in_client']}")
            else:
                vpath = os.path.join(out, "variants.json")
                kind = json.loads(_read_bytes(vpath))["variant_kind"] if os.path.exists(vpath) else "episode"
                searches, fetches = _variants_stage(out, inv, kind, preflight())
                vf, _ = load_variants(out)
            print(f"searches={searches}")
            print(f"fetches={fetches}")
            mpath = os.path.join(out, "manifest.json")
            policy = json.loads(_read_bytes(mpath))["policy"] if os.path.exists(mpath) else {"picks": [], "no_variant": "keep", "leftovers": "all", "keep_leftovers": []}
            vmap = {v["key"]: v for v in vf["variants"]}
            extra = [k for k in args.fetch if _pickable(vmap[k], vf) and k not in policy["picks"]][:1]
            if extra:                  # the new pick replaces an earlier pick for the same file
                covers = set(vmap[extra[0]]["covers"])
                policy = dict(policy, picks=[k for k in policy["picks"] if not covers & set(vmap.get(k, {}).get("covers", []))] + extra)
            print("next=" + shell_line(["plan", "--out", out, *policy_flags(policy)]))
            return 0
        if args.cmd == "plan":
            out = _out_dir(args.out)
            held = _out_lock(out)
            return _plan(out, _policy(args), args.variant_kind, 0, 0)
        if args.cmd == "scan":
            naming = preflight()
            out = new_out_dir()
            held = _out_lock(out)
            inv = _inventory_stage(out)
            searches, fetches = _variants_stage(out, inv, args.variant_kind, naming)
            return _plan(out, _policy(args), None, searches, fetches)
        out = _out_dir(args.out)
        held = _out_lock(out)
        manifest = _load_manifest(out)                   # the gates compare it with the bytes whose sha256 they check
        if args.cmd == "apply":
            return _print_apply(apply_manifest(manifest, args.sha256, out, execute=args.execute), manifest, out)
        wait_hours = args.wait_hours if args.wait else 0.0
        return _print_finish(finish_manifest(manifest, args.sha256, out, execute=args.execute, wait_hours=wait_hours), manifest, out)
    except TorcleanError as e:
        print(f"torclean: {e}", file=sys.stderr)
        return 1
    finally:
        if held is not None:
            os.close(held)


if __name__ == "__main__":
    sys.exit(main())
