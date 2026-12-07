#!/usr/bin/env python3
# Offline unittest suite for torclean (plan v18 § 7, S1.0 cases 1-15): fake qBittorrent, Sonarr, Radarr and metainfo fetches; temp directories only.
# Usage: python3 -B -m unittest -v test_torclean   (or ./test.sh)
import contextlib
import copy
import fcntl
import hashlib
import http.client
import io
import json
import os
import posixpath
import shlex
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "bin"))
import torclean as T  # noqa: E402

TV = "/data/media/tv"
MOVIES = "/data/media/movies"
DL = "/data/downloads"
DEFAULT_POLICY = {"picks": [], "no_variant": "keep", "leftovers": "all", "keep_leftovers": []}


# ---------------------------------------------------------------- bencode and torrents built in the tests

def benc(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(benc(i) for i in x) + b"e"
    items = sorted(((k.encode() if isinstance(k, str) else k), v) for k, v in x.items())
    return b"d" + b"".join(benc(k) + benc(v) for k, v in items) + b"e"


def make_torrent(name, files, piece_length=16, single=False):
    data = b"".join(c for _, c in files)
    pieces = b"".join(hashlib.sha1(data[i:i + piece_length]).digest() for i in range(0, len(data), piece_length))
    info = {"name": name, "piece length": piece_length, "pieces": pieces}
    if single:
        info["length"] = len(files[0][1])
    else:
        info["files"] = [{"length": len(c), "path": rel.split("/")} for rel, c in files]
    return benc({"announce": "https://tracker.example/announce?passkey=secret", "info": info}), benc(info)


def content_for(name, size):
    seed = name.encode()
    return (seed * (size // len(seed) + 1))[:size]


class Clock:
    def __init__(self):
        self.t = time.time() + 3 * 86400
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


# ---------------------------------------------------------------- fake qBittorrent

class FakeQbt:
    def __init__(self, w):
        self.w = w
        self.t = {}
        self.calls = []
        self.on_get = None
        self.on_post = None
        self.fail_delete = False
        self.recheck_complete = True
        self.add_hook = None

    def add(self, h, name, save_path, files, *, state="stalledUP", progress=1.0, trackers=None, category="tv-sonarr", tags="",
            download_path="", content_path=None, data=None):
        self.t[h] = {"hash": h, "name": name, "category": category, "tags": tags, "state": state, "progress": progress,
                     "size": sum(f["size"] for f in files), "amount_left": 0, "save_path": save_path, "download_path": download_path,
                     "content_path": content_path if content_path is not None else posixpath.join(save_path, files[0]["name"].split("/")[0]) if files else save_path,
                     "trackers": trackers if trackers is not None else [], "files": files, "data": data or benc({"info": {"name": name}})}
        return h

    def get(self, path, **params):
        self.calls.append(("GET", path, dict(params)))
        self.w.events.append(("qbt", path, dict(params)))
        if self.on_get:
            self.on_get(path, params)
        if path == "app/version":
            return b"v5.2.4"
        if path == "torrents/info":
            hs = params.get("hashes")
            sel = [t for h, t in self.t.items() if not hs or h in hs.split("|")]
            return [{k: copy.deepcopy(v) for k, v in t.items() if k not in ("files", "data") and (k != "trackers" or params.get("includeTrackers"))}
                    for t in sel]
        if path == "torrents/files":
            if params["hash"] not in self.t:
                raise T.TorcleanError("qBittorrent GET torrents/files: HTTP 404")
            return copy.deepcopy(self.t[params["hash"]]["files"])
        if path == "torrents/export":
            return self.t[params["hash"]]["data"]
        raise AssertionError(f"unexpected qBittorrent GET {path}")

    def post(self, path, fields, files=None):
        self.calls.append(("POST", path, dict(fields)))
        self.w.events.append(("qbt POST", path, dict(fields)))
        if self.on_post:
            self.on_post(path, fields)
        if path == "torrents/add":
            data = list(files.values())[0]
            lay = T.torrent_layout(data)
            h = lay["infohash"]
            dl = fields.get("downloadPath", "") if fields.get("useDownloadPath") == "true" else ""
            fl = [{"name": rel, "size": size, "progress": 0, "priority": 1} for rel, size in lay["files"]]
            self.add(h, lay["name"], fields["savepath"], fl, state="stoppedDL", progress=0, category=fields["category"], tags=fields["tags"],
                     download_path=dl, content_path=fields["savepath"], data=data,
                     trackers=[{"url": "https://succ.example/announce", "status": 1, "msg": ""}])
            if self.add_hook:
                self.add_hook(self.t[h])
            return "Ok."
        if path == "torrents/recheck":
            for h in fields["hashes"].split("|"):
                t = self.t[h]
                ok = True
                for f in t["files"]:
                    hp = T.host_path(posixpath.join(t["save_path"], f["name"]))
                    good = os.path.isfile(hp) and os.path.getsize(hp) == f["size"] and self.recheck_complete
                    f["progress"] = 1 if good else 0.5
                    ok &= good
                t.update(progress=1 if ok else 0.5, state="stoppedUP" if ok else "stoppedDL", amount_left=0 if ok else t["size"])
            return ""
        if path == "torrents/start":
            for h in fields["hashes"].split("|"):
                t = self.t[h]
                t["state"] = "stalledUP" if t["progress"] == 1 else "downloading"
            return ""
        if path == "torrents/delete":
            if self.fail_delete:
                raise T.TorcleanError("qBittorrent POST torrents/delete: HTTP 500")
            assert fields["deleteFiles"] == "false"
            for h in fields["hashes"].split("|"):
                self.t.pop(h, None)
            return ""
        raise AssertionError(f"unexpected qBittorrent POST {path}")

    def posts(self, path=None):
        return [c for c in self.calls if c[0] == "POST" and (path is None or c[1] == path)]

    def register(self, h):
        t = self.t[h]
        t["trackers"] = [{"url": "https://succ.example/announce", "status": 2, "msg": ""}]
        if t["progress"] == 1:
            t["state"] = "stalledUP"

    def complete(self, h, contents):
        t = self.t[h]
        for rel, data in contents:
            hp = T.host_path(posixpath.join(t["save_path"], rel))
            os.makedirs(os.path.dirname(hp), exist_ok=True)
            with open(hp, "wb") as fh:
                fh.write(data)
        for f in t["files"]:
            f["progress"] = 1
        t.update(progress=1, state="stalledUP", amount_left=0)


# ---------------------------------------------------------------- fake Sonarr / Radarr

class FakeApp:
    def __init__(self, w, app):
        self.w, self.app = w, app
        self.calls, self.posts = [], []
        self.series, self.efiles, self.episodes, self.movies = {}, {}, {}, {}
        self.naming = {"renameEpisodes": False, "seasonFolderFormat": "Season {season}"} if app == "sonarr" else {"renameMovies": False}
        self.mm = {"importExtraFiles": False, "extraFileExtensions": "srt"}
        self.releases = {}
        self.mi = {}
        self.commands = {}
        self.list_extra = []
        self.next_id = 7000
        self.down = False
        self.post_status = "completed"
        self.poll_script = []
        self.effect = None          # callable(body) replacing the default import
        self.dest_override = None
        self.keep_old_name = False
        self.move = False
        self.fail_after_effect = False
        self.effect_at_post = False      # the library changes at once while the command still reports post_status
        self.applied = set()

    # -- reads
    def get(self, path, **params):
        self.calls.append((path, dict(params)))
        self.w.events.append((self.app, path, dict(params)))
        if self.down:
            raise T.TorcleanError(f"{self.app} GET {path}: connection refused")
        if path == "config/naming":
            return dict(self.naming)
        if path == "config/mediamanagement":
            return dict(self.mm)
        if path == "series":
            return copy.deepcopy(list(self.series.values()))
        if path.startswith("series/"):
            return copy.deepcopy(self.series[int(path.split("/")[1])])
        if path == "episodefile":
            return copy.deepcopy([e for e in self.efiles.values() if e["seriesId"] == int(params["seriesId"])])
        if path == "episode":
            return copy.deepcopy([e for e in self.episodes.values() if e["seriesId"] == int(params["seriesId"])])
        if path == "movie":
            return copy.deepcopy(list(self.movies.values()))
        if path.startswith("movie/"):
            return copy.deepcopy(self.movies[int(path.split("/")[1])])
        if path == "moviefile":
            m = self.movies[int(params["movieId"])]
            return [copy.deepcopy(m["movieFile"])] if m.get("movieFile") else []
        if path == "release":
            key = (int(params["seriesId"]), int(params["seasonNumber"])) if self.app == "sonarr" else int(params["movieId"])
            return copy.deepcopy(self.releases.get(key, []))
        if path == "manualimport":
            return copy.deepcopy(self.mi.get(params["folder"], []))
        if path == "command":
            return copy.deepcopy(list(self.commands.values()) + self.list_extra)
        if path.startswith("command/"):
            cid = int(path.split("/")[1])
            if cid not in self.commands:
                e = T.TorcleanError(f"{self.app} GET {path}: HTTP 404")
                e.http_status = 404
                raise e
            if self.poll_script:
                s = self.poll_script.pop(0)
                if s == "completed":
                    self.apply(cid)
                self.commands[cid]["status"] = s
            return copy.deepcopy(self.commands[cid])
        raise AssertionError(f"unexpected {self.app} GET {path}")

    def post(self, path, body):
        assert path == "command" and body["name"] == "ManualImport" and body["importMode"] == "copy", body
        self.posts.append(copy.deepcopy(body))
        self.w.events.append((self.app + " POST", path, copy.deepcopy(body)))
        cid = self.next_id
        self.next_id += 1
        self.commands[cid] = {"id": cid, "name": "ManualImport", "status": self.post_status, "body": copy.deepcopy(body)}
        if self.post_status == "completed" or self.fail_after_effect or self.effect_at_post:
            self.apply(cid)
        return {"id": cid, "name": "ManualImport", "status": self.post_status}

    def complete(self, cid, status="completed"):
        if status == "completed":
            self.apply(cid)
        self.commands[cid]["status"] = status

    def apply(self, cid):
        if cid in self.applied:
            return
        self.applied.add(cid)
        body = self.commands[cid]["body"]
        if self.effect:
            self.effect(body)
        else:
            self.default_import(body)
        if self.fail_after_effect:
            self.commands[cid]["status"] = "failed"

    def default_import(self, body):
        f = body["files"][0]
        src = f["path"]
        h = T.host_path
        if self.app == "sonarr":
            eps = set(f["episodeIds"])
            old_ids = {e["episodeFileId"] for e in self.episodes.values() if e["id"] in eps}
            old = self.efiles[old_ids.pop()]
            folder = posixpath.dirname(old["path"])
        else:
            m = self.movies[f["movieId"]]
            old = m["movieFile"]
            folder = m["path"]
        dest = self.dest_override or posixpath.join(folder, posixpath.basename(src))
        copied = set()
        if self.app == "radarr" and self.mm["importExtraFiles"]:     # it copies every listed-extension file under the source's directory
            exts = self.mm["extraFileExtensions"].split(",")
            for d, _, names in os.walk(h(posixpath.dirname(src))):
                for n in names:
                    if n.rsplit(".", 1)[-1].lower() in exts:
                        shutil.copy(os.path.join(d, n), h(posixpath.join(folder, n)))
                        copied.add(posixpath.join(folder, n))
        if dest == old["path"]:
            os.unlink(h(dest))
            os.link(h(src), h(dest))
        else:
            os.link(h(src), h(dest))
            if not self.keep_old_name:
                os.unlink(h(old["path"]))
        if self.app == "radarr":
            for n in os.listdir(h(folder)):           # replacing the old file, it removes every other entry of the movie's folder
                p = posixpath.join(folder, n)
                if p != dest and p not in copied and not (self.keep_old_name and p == old["path"]):
                    if os.path.isdir(h(p)):
                        shutil.rmtree(h(p))
                    else:
                        os.unlink(h(p))
        new_id = self.next_id + 500
        self.next_id += 1
        if self.app == "sonarr":
            del self.efiles[old["id"]]
            self.efiles[new_id] = dict(old, id=new_id, path=dest)
            for e in self.episodes.values():
                if e["id"] in eps:
                    e["episodeFileId"] = new_id
        else:
            m["movieFile"] = dict(old, id=new_id, path=dest)
            m["movieFileId"] = new_id
        if self.move:
            os.unlink(h(src))


# ---------------------------------------------------------------- the world: mounts, state, fakes, builders

class World:
    def __init__(self, tc):
        self.tc = tc
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="torclean-test-"))
        tc.addCleanup(shutil.rmtree, self.tmp, True)
        self.cinema, self.inc, self.state = (os.path.join(self.tmp, x) for x in ("cinema", "inc", "state"))
        for d in (self.cinema + "/downloads", self.cinema + "/media/tv", self.cinema + "/media/movies", self.inc, self.state):
            os.makedirs(d)
        self.clock = Clock()
        self.qbt = FakeQbt(self)
        self.apps = {"sonarr": FakeApp(self, "sonarr"), "radarr": FakeApp(self, "radarr")}
        self.fetches = {}
        self.fetch_calls = []
        self.events = []
        self.contents = {}
        self.n = 0
        for name, value in (("DATA_MOUNT", ("/data", self.cinema)), ("INCOMPLETE_MOUNT", ("/incomplete", self.inc)), ("STATE_DIR", self.state),
                            ("COMMAND_WAIT_S", 10), ("qbt_get", self.qbt.get), ("qbt_post", self.qbt.post),
                            ("app_get", lambda app, path, **p: self.apps[app].get(path, **p)),
                            ("app_post", lambda app, path, body: self.apps[app].post(path, body)),
                            ("_fetch", self.fetch), ("_clock", self.clock.now), ("_sleep", self.clock.sleep)):
            patcher = mock.patch.object(T, name, value)
            patcher.start()
            tc.addCleanup(patcher.stop)

    # -- filesystem
    def h(self, c):
        return T.host_path(c)

    def write(self, c, data):
        os.makedirs(os.path.dirname(self.h(c)), exist_ok=True)
        with open(self.h(c), "wb") as fh:
            fh.write(data)

    def link(self, a, b):
        os.makedirs(os.path.dirname(self.h(b)), exist_ok=True)
        os.link(self.h(a), self.h(b))

    def exists(self, c):
        return os.path.lexists(self.h(c))

    def ino(self, c):
        st = os.lstat(self.h(c))
        return (st.st_dev, st.st_ino)

    def age(self, c, days=10):
        t = self.clock.t - days * 86400
        os.utime(self.h(c), (t, t), follow_symlinks=False)

    def fetch(self, url):
        self.fetch_calls.append(url)
        return self.fetches[url]

    # -- builders
    def nid(self):
        self.n += 1
        return self.n

    def series(self, sid=1, title="Show", season_folder=True, path=None):
        s = self.apps["sonarr"]
        if sid not in s.series:
            s.series[sid] = {"id": sid, "title": title, "path": path or f"{TV}/{title}", "seasonFolder": season_folder}
        return s.series[sid]

    def unreg_torrent(self, h, name, save_path, files, msg="Torrent has been deleted.", host="old.example", category="tv-sonarr", tags=""):
        return self.qbt.add(h, name, save_path, files, category=category, tags=tags,
                            trackers=[{"url": "** [DHT] **", "status": 2, "msg": ""}, {"url": f"https://{host}/announce", "status": 4, "msg": msg}])

    def reg_torrent(self, h, save_path, files, *, progress=None, state="stalledUP", category="tv-sonarr", tags=""):
        fl = [dict(f, progress=f.get("progress", 1), priority=f.get("priority", 1)) for f in files]
        return self.qbt.add(h, h, save_path, fl, state=state, progress=1.0 if progress is None else progress, category=category, tags=tags,
                            trackers=[{"url": "https://reg.example/announce", "status": 2, "msg": ""}])

    def tv(self, ep=1, season=1, sid=1, title="Show", size=64, group="OLD", res=1080, name=None, h=None, alias=True, torrent=True,
           msg="Torrent has been deleted.", host="old.example", library=True, extra_files=()):
        s = self.series(sid, title)
        name = name or f"{title}.S{season:02d}E{ep:02d}.{group}.mkv"
        data = content_for(name, size)
        folder = T.season_dir(s["path"], s["seasonFolder"], "Season {season}", season)
        lib = posixpath.join(folder, name)
        al = f"{DL}/{name}" if alias else None
        if library:
            self.write(lib, data)
            if al:
                self.link(lib, al)
        else:
            self.write(al, data)
        efid = 100 * sid + 10 * season + ep
        eid = 10000 * sid + 100 * season + ep
        app = self.apps["sonarr"]
        if library:
            app.efiles[efid] = {"id": efid, "seriesId": sid, "seasonNumber": season, "path": lib, "releaseGroup": group,
                                "quality": {"quality": {"name": f"WEBDL-{res}p", "resolution": res}}}
        app.episodes[eid] = {"id": eid, "seriesId": sid, "seasonNumber": season, "episodeNumber": ep, "episodeFileId": efid if library else 0}
        h = h or hashlib.sha1(name.encode()).hexdigest()
        save = DL if alias else folder
        if torrent:
            self.unreg_torrent(h, name, save, [{"name": name, "size": size, "progress": 1, "priority": 1}] + list(extra_files), msg=msg, host=host)
        return types.SimpleNamespace(name=name, lib=lib, alias=al, path=al or lib, hash=h, data=data, size=size, sid=sid, season=season, ep=ep,
                                     eid=eid, efid=efid, folder=folder, key=T._unseeded_key(al or lib), group=group, res=res)

    def movie(self, mid=1, title="Film", size=64, group="OLD", res=1080, name=None, h=None, alias=True, torrent=True, quality="Bluray-1080p"):
        name = name or f"{title}.{res}p.{group}.mkv"
        data = content_for(name, size)
        path = f"{MOVIES}/{title} (2020)"
        lib = f"{path}/{name}"
        al = f"{DL}/{name}" if alias else None
        self.write(lib, data)
        if al:
            self.link(lib, al)
        mf = {"id": 500 + mid, "movieId": mid, "path": lib, "relativePath": name, "size": size, "releaseGroup": group,
              "quality": {"quality": {"name": quality, "resolution": res}}}
        self.apps["radarr"].movies[mid] = {"id": mid, "title": title, "path": path, "movieFileId": mf["id"], "movieFile": mf}
        h = h or hashlib.sha1(name.encode()).hexdigest()
        if torrent:
            self.unreg_torrent(h, name, DL if alias else path, [{"name": name, "size": size, "progress": 1, "priority": 1}], category="radarr")
        return types.SimpleNamespace(name=name, lib=lib, alias=al, path=al or lib, hash=h, data=data, size=size, mid=mid, movie_path=path,
                                     efid=mf["id"], key=T._unseeded_key(al or lib), group=group, res=res)

    def release(self, f, *, group="NEW", name=None, size=None, seeders=5, weight=0, res=None, same=False, tracker=None, files=None,
                single=True, kind="episode", url=None, app="sonarr", eps=None, map_import=True, data=None, quality=None):
        """A release covering file f; same=True gives the very bytes (a proven variant)."""
        n = self.nid()
        tracker = tracker or f"tr{n}.example"
        if same:
            name, contents = f.name, [(f.name, f.data)]
        else:
            name = name or (f"{f.name.rsplit('.', 2)[0]}.{group}.mkv" if single else f"Pack.{group}")
            contents = files or [(name, content_for(name + str(n), size or f.size + 7))]
        if single and files is None:
            tor, _ = make_torrent(name, contents, single=True)
        else:
            tor, _ = make_torrent(name, contents)
        tor = data or tor
        try:
            lay = T.torrent_layout(tor)
        except T.TorcleanError:                 # junk metainfo: the tool records it as unsupported
            lay = {"infohash": None, "name": name, "files": [(name, 0)]}
        self.contents[lay["infohash"]] = contents
        url = url or f"https://prowlarr.example/dl/{n}?apikey=SECRET"
        info = f"https://{tracker}/torrents/{n}"
        r = {"guid": f"guid-{n}-token", "title": name, "indexer": f"Idx{n}", "infoUrl": info, "downloadUrl": url, "protocol": "torrent",
             "size": sum(len(c) for _, c in contents), "seeders": seeders, "releaseWeight": weight, "releaseGroup": group if not same else f.group,
             "rejections": ["Existing file meets cutoff"], "quality": {"quality": {"name": quality or f"WEBDL-{res or f.res}p", "resolution": res or f.res}},
             "languages": [{"id": 1, "name": "English"}]}
        if app == "sonarr":
            r.update(mappedSeriesId=f.sid, mappedSeasonNumber=f.season, fullSeason=(kind == "pack"),
                     mappedEpisodeNumbers=[] if kind == "pack" else (eps or [f.ep]))
            self.apps["sonarr"].releases.setdefault((f.sid, f.season), []).append(r)
        else:
            r.update(mappedMovieId=f.mid)
            self.apps["radarr"].releases.setdefault(f.mid, []).append(r)
        self.fetches[url] = tor
        dirname = T._layout_dirname(lay)
        root = f"{DL}/{dirname}"
        if map_import and app == "sonarr" and single:
            dst = f"{root}/{lay['files'][0][0]}"
            self.apps["sonarr"].mi[dst] = [self.mi_item(dst, f)]
        if map_import and app == "radarr":
            dst = f"{root}/{lay['files'][0][0]}"
            self.apps["radarr"].mi[dst] = [{"path": dst, "movie": {"id": f.mid}, "quality": r["quality"], "languages": [], "releaseGroup": group}]
        return types.SimpleNamespace(key=T._sha(info.encode())[:12], infohash=lay["infohash"], root=root, url=url, r=r, tor=tor, name=name,
                                     contents=contents, dst=f"{root}/{lay['files'][0][0]}")

    def mi_item(self, dst, f, eids=None):
        return {"path": dst, "series": {"id": f.sid}, "seasonNumber": f.season, "episodes": [{"id": e} for e in (eids or [f.eid])],
                "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}}, "languages": [{"id": 1}], "releaseGroup": "NEW",
                "releaseType": "singleEpisode"}

    # -- running the CLI
    def run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = T.main(list(argv))
        return types.SimpleNamespace(rc=rc, out=out.getvalue(), err=err.getvalue(), kv=parse_kv(out.getvalue()))

    def scan(self, *flags):
        r = self.run("scan", *flags)
        self.tc.assertEqual(r.rc, 0, r.err + r.out)
        return r

    def plan(self, out, *flags, ok=True):
        r = self.run("plan", "--out", out, *flags)
        if ok:
            self.tc.assertEqual(r.rc, 0, r.err + r.out)
        return r

    def apply(self, out, sha, execute=False):
        return self.run("apply", "--out", out, "--sha256", sha, *(["--execute"] if execute else []))

    def finish(self, out, sha, execute=True, wait=False, hours=None):
        return self.run("finish", "--out", out, "--sha256", sha, *(["--execute"] if execute else []), *(["--wait"] if wait else []),
                        *(["--wait-hours", str(hours)] if hours is not None else []))

    def manifest(self, out):
        return json.loads(self.text(out, "manifest.json"))

    def text(self, out, name):
        with open(os.path.join(out, name), encoding="utf-8") as fh:
            return fh.read()

    def journal(self, out):
        return [json.loads(x) for x in self.text(out, "apply.log").splitlines()]

    def outcomes(self, out, run=None, stage=None):
        recs = [r for r in self.journal(out) if r["kind"] == "outcome" and (stage is None or r["stage"] == stage)]
        if run is None and recs:
            run = recs[-1]["run"]
        return {r["target"]: r["result"] for r in recs if r["run"] == run}

    def go(self, *flags):
        """scan, apply --execute; returns (out, sha)."""
        r = self.scan(*flags)
        out, sha = r.kv["out"], r.kv["sha256"]
        a = self.apply(out, sha, execute=True)
        self.tc.assertEqual(a.rc, 0, a.err + a.out)
        return out, sha


def parse_kv(text):
    kv = {}
    for line in text.splitlines():
        if "=" in line and " " not in line.split("=", 1)[0]:
            k, v = line.split("=", 1)
            kv[k] = v
    return kv


def raw(h, *, progress=1, state="stalledUP", trackers=None, save_path=DL, download_path="", files=None, content_path=None):
    """A torrent summary as qBittorrent's torrents/info gives it."""
    return {"hash": h, "name": h, "category": "", "tags": "", "state": state, "progress": progress, "size": 1, "save_path": save_path,
            "download_path": download_path, "content_path": content_path or save_path, "trackers": trackers or []}


def tr(host, status, msg=""):
    return {"url": f"https://{host}/announce", "status": status, "msg": msg}


# ================================================================ case 1
class Case01Classification(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def t(self, *trackers, state="stalledUP", progress=1):
        return raw("a", trackers=list(trackers), state=state, progress=progress)

    def test_live_messages_are_unregistered(self):
        for msg in ("Torrent has been deleted.", "Torrent not registered with this tracker."):
            self.assertEqual(T.classify(self.t(tr("x.net", 4, msg)), True), "unregistered", msg)

    def test_other_messages_are_not(self):
        for msg in ("Host not found (authoritative)", "timed out", "User not registered", "IP not registered", "passkey not found"):
            self.assertIsNone(T.unregistered_evidence(self.t(tr("x.net", 4, msg))), msg)
            self.assertEqual(T.classify(self.t(tr("x.net", 4, msg)), True), "unknown", msg)

    def test_stopped_and_missing_file_are_unknown(self):
        dead = tr("x.net", 4, "Torrent has been deleted.")
        self.assertEqual(T.classify(self.t(dead, state="stoppedUP"), True), "unknown")
        self.assertEqual(T.classify(self.t(dead), False), "unknown")
        self.w.write(f"{DL}/a.mkv", b"x" * 4)
        inv = T.build_inventory([self.t(dead)], {"a": [{"name": "a.mkv", "size": 4, "progress": 1}, {"name": "gone.mkv", "size": 4, "progress": 1}]})
        self.assertEqual(inv["torrents"]["a"]["status"], "unknown")

    def test_evidence_is_the_matching_tracker(self):
        t = self.t(tr("a.org", 4, "timed out"), tr("b.org", 4, "Torrent has been deleted."))
        self.assertEqual(T.unregistered_evidence(t)["tracker"], "b.org")
        self.assertEqual(T.classify(t, True), "unregistered")

    def test_same_site(self):
        self.assertTrue(T.same_site("x.net", "x.net"))
        self.assertTrue(T.same_site("t.x.net", "x.net"))
        self.assertFalse(T.same_site("a.co.uk", "b.co.uk"))
        self.assertFalse(T.same_site("x.net", "notx.net"))

    def test_evidence_on_two_sites_is_unknown(self):
        msg = "Torrent has been deleted."
        self.assertEqual(T.classify(self.t(tr("x.net", 4, msg), tr("y.org", 4, msg)), True), "unknown")
        both = self.t(tr("t.x.net", 4, msg), tr("x.net", 4, msg))
        self.assertEqual(T.classify(both, True), "unregistered")
        self.assertEqual(T.unregistered_evidence(both)["tracker"], "x.net")

    def test_working_tracker_needs_a_seeding_state(self):
        for st in ("checkingUP", "moving", "missingFiles", "error"):
            self.assertEqual(T.classify(self.t(tr("x.net", 2), state=st), True), "unknown", st)
        self.assertEqual(T.classify(self.t(tr("x.net", 2)), True), "registered")


# ================================================================ case 2
class Case02HoldersAndCompletion(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.dead = [tr("x.net", 4, "Torrent has been deleted.")]
        self.ok = [tr("y.net", 2)]

    def f(self, name, size=10, **kw):
        return dict({"name": name, "size": size, "progress": 1, "priority": 1}, **kw)

    def test_shared_path_and_hardlinks(self):
        self.w.write(f"{DL}/a.mkv", b"x" * 10)
        self.w.link(f"{DL}/a.mkv", f"{DL}/b.mkv")
        inv = T.build_inventory([raw("u", trackers=self.dead), raw("r1", trackers=self.ok), raw("r2", trackers=self.ok)],
                                {"u": [self.f("a.mkv")], "r1": [self.f("a.mkv")], "r2": [self.f("b.mkv")]})
        self.assertEqual(T.siblings(inv, "u"), ["r1", "r2"])
        self.assertEqual(list(T.holders(inv, "u", set()).values()), [["r1", "r2"]])

    def test_holders_per_file(self):
        for n in ("a.mkv", "b.mkv"):
            self.w.write(f"{DL}/pack/{n}", n.encode() * 5)
        inv = T.build_inventory([raw("u", trackers=self.dead), raw("r1", trackers=self.ok), raw("r2", trackers=self.ok)],
                                {"u": [self.f("pack/a.mkv"), self.f("pack/b.mkv")], "r1": [self.f("pack/a.mkv")], "r2": [self.f("pack/b.mkv")]})
        held = T.holders(inv, "u", set())
        self.assertEqual(sorted(held.values()), [["r1"], ["r2"]])
        self.assertEqual(T.siblings(inv, "u"), [])

    def test_ignored_stopped_and_checking_are_no_holders(self):
        self.w.write(f"{DL}/a.mkv", b"x" * 10)
        ts = [raw("u", trackers=self.dead), raw("r1", trackers=self.ok), raw("r2", trackers=self.ok, state="stoppedUP"),
              raw("r3", trackers=self.ok, state="checkingUP")]
        inv = T.build_inventory(ts, {h: [self.f("a.mkv")] for h in ("u", "r1", "r2", "r3")})
        self.assertEqual(list(T.holders(inv, "u", {"r1"}).values()), [[]])
        self.assertEqual(list(T.holders(inv, "u", set()).values()), [["r1"]])

    def test_file_links_complete_from_progress(self):
        for n in ("a", "b", "c"):
            self.w.write(f"{DL}/{n}", b"z")
        links = T.file_links(raw("t"), [{"name": "a", "progress": 1}, {"name": "b", "progress": 0.4}, {"name": "c"}, {"name": "missing", "progress": 1}])
        self.assertEqual([(posixpath.basename(x["path"]), x["complete"]) for x in links], [("a", True), ("b", False), ("c", False)])

    def test_skipped_file_of_a_complete_pack(self):
        self.w.write(f"{DL}/P/a.mkv", b"a" * 10)
        self.w.write(f"{DL}/P/b.mkv", b"b" * 10)
        self.w.link(f"{DL}/P/a.mkv", f"{DL}/a.mkv")
        self.w.link(f"{DL}/P/b.mkv", f"{DL}/b.mkv")
        p_files = [self.f("P/a.mkv"), self.f("P/b.mkv", priority=0, progress=0.4)]
        inv = T.build_inventory([raw("u", trackers=self.dead), raw("p", trackers=self.ok)],
                                {"u": [self.f("a.mkv"), self.f("b.mkv")], "p": p_files})
        held = T.holders(inv, "u", set())
        self.assertEqual(held[self.w.ino(f"{DL}/a.mkv")], ["p"])
        self.assertEqual(held[self.w.ino(f"{DL}/b.mkv")], [])
        self.assertIn(f"{DL}/P/b.mkv", T.reserved_paths(raw("p"), p_files))


# ================================================================ case 4
class Case04Layout(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_infohash_is_sha1_of_info(self):
        tor, info = make_torrent("Pack", [("a.mkv", b"a" * 20), ("Sub/b.mkv", b"b" * 9)])
        lay = T.torrent_layout(tor)
        self.assertEqual(lay["infohash"], hashlib.sha1(info).hexdigest())
        self.assertEqual(lay["files"], [("a.mkv", 20), ("Sub/b.mkv", 9)])

    def test_safe_dst(self):
        for bad in ("../x", "a/../b", "/abs", "a//b", "", "a/\0b"):
            with self.assertRaises(T.TorcleanError, msg=bad):
                T.safe_dst("/data/downloads/r", bad)
        self.assertEqual(T.safe_dst("/r", "a/b.mkv"), "/r/a/b.mkv")
        tor, _ = make_torrent("Pack", [("../evil.mkv", b"e" * 4)])
        with self.assertRaisesRegex(T.TorcleanError, "unsupported"):
            T.torrent_layout(tor)

    def test_roots_and_paths(self):
        f = self.w.tv()
        multi = self.w.release(f, single=False, name="Show.S01.Pack", files=[("E01.mkv", b"1" * 30), ("E02.mkv", b"2" * 30)])
        single = self.w.release(f, name="Show.S01E01.NEW.mkv")
        for rel, root, files in ((multi, f"{DL}/Show.S01.Pack", ["E01.mkv", "E02.mkv"]), (single, f"{DL}/Show.S01E01.NEW", ["Show.S01E01.NEW.mkv"])):
            lay = T.torrent_layout(rel.tor)
            dirname = T._layout_dirname(lay)
            self.assertEqual(T.safe_dst(DL, dirname), root)
            self.assertEqual(T.safe_dst("/incomplete", dirname), "/incomplete" + root[len(DL):])
            self.assertEqual([p for p, _ in lay["files"]], files)
            self.assertEqual([x["dst"] for x in T.pair_files(lay, [])], [f"{root}/{n}" for n in files])

    def test_season_dir(self):
        self.assertEqual(T.season_dir("/tv/S", True, "Season {season}", 3), "/tv/S/Season 3")
        self.assertEqual(T.season_dir("/tv/S", True, "Season {season:00}", 3), "/tv/S/Season 03")
        self.assertEqual(T.season_dir("/tv/S", False, "Season {season}", 3), "/tv/S")
        with self.assertRaises(T.TorcleanError):
            T.season_dir("/tv/S", True, "S{season:000}", 3)

    def test_destination_dir(self):
        u = {"app": "sonarr", "library_path": f"{TV}/S/Season 1/x.mkv", "moviePath": None}
        self.assertEqual(T.destination_dir(u), f"{TV}/S/Season 1")
        u = {"app": "radarr", "library_path": f"{MOVIES}/F (2020)/f.mkv", "moviePath": f"{MOVIES}/F (2020)"}
        self.assertEqual(T.destination_dir(u), f"{MOVIES}/F (2020)")

    def test_preflight(self):
        self.assertEqual(T.preflight(), ({"renameEpisodes": False, "seasonFolderFormat": "Season {season}"}, {"renameMovies": False}))
        cases = [("sonarr", {"renameEpisodes": True}, "renameEpisodes"), ("radarr", {"renameMovies": True}, "renameMovies"),
                 ("sonarr", {"seasonFolderFormat": "Season {season:000}"}, "seasonFolderFormat")]
        for app, change, word in cases:
            old = dict(self.w.apps[app].naming)
            self.w.apps[app].naming.update(change)
            with self.assertRaisesRegex(T.TorcleanError, word):
                T.preflight()
            self.w.apps[app].naming = old
        self.w.apps["radarr"].down = True
        with self.assertRaisesRegex(T.TorcleanError, "Radarr does not answer"):
            T.preflight()


# ================================================================ case 5
class Case05Proof(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def layout(self, files, plen=16):
        tor, _ = make_torrent("P", files, piece_length=plen)
        return T.torrent_layout(tor)

    def src(self, name, data):
        self.w.write(f"{TV}/S/{name}", data)
        st = os.lstat(self.w.h(f"{TV}/S/{name}"))
        return {"path": f"{TV}/S/{name}", "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": 1, "mtime_ns": st.st_mtime_ns, "complete": True}

    def test_exact_files_prove(self):
        a, b = b"A" * 20, b"B" * 13
        lay = self.layout([("a.mkv", a), ("b.mkv", b)])
        files = T.pair_files(lay, [self.src("a.mkv", a), self.src("b.mkv", b)])
        self.assertTrue(T.prove_layout(lay, files))
        self.assertEqual(T.count_matched(lay, files), (2, 33))

    def test_boundary_piece_mismatch(self):
        a, b = b"A" * 20, b"B" * 13              # piece 2 spans bytes 16..31: the end of a and the start of b
        lay = self.layout([("a.mkv", a), ("b.mkv", b)])
        files = T.pair_files(lay, [self.src("a.mkv", a), self.src("b.mkv", b"X" + b[1:])])
        self.assertFalse(T.prove_layout(lay, files))

    def test_small_file_differs(self):
        a, b = b"A" * 32, b"tiny"
        lay = self.layout([("a.mkv", a), ("b.srt", b)])
        files = T.pair_files(lay, [self.src("a.mkv", a), self.src("b.srt", b"tinx")])
        self.assertFalse(T.prove_layout(lay, files))

    def test_unpaired_file(self):
        a, b = b"A" * 20, b"B" * 13
        lay = self.layout([("a.mkv", a), ("b.mkv", b)])
        files = T.pair_files(lay, [self.src("a.mkv", a)])
        self.assertIsNone(files[1]["src"])
        self.assertFalse(T.prove_layout(lay, files))


class Smoke(unittest.TestCase):
    def test_scan_one_download(self):
        w = World(self)
        f = w.tv()
        rel = w.release(f)
        r = w.scan()
        m = w.manifest(r.kv["out"])
        self.assertEqual([u["action"] for u in m["unseeded"]], ["swap"])
        self.assertEqual(m["variants"][0]["mode"], "download")


# ================================================================ case 3
DEAD = [tr("old.example", 4, "Torrent has been deleted.")]
OK = [tr("reg.example", 2)]


def lines_naming(text, h):
    return [ln for ln in text.splitlines() if h in ln]


class Case03Rows(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def inv(self, spec):
        """spec: hash -> (trackers, [(name, progress)], state)"""
        ts, files = [], {}
        for h, (trs, fl, *st) in spec.items():
            ts.append(raw(h, trackers=trs, state=st[0] if st else "stalledUP"))
            files[h] = [{"name": n, "size": os.path.getsize(self.w.h(f"{DL}/{n}")), "progress": p} for n, p in fl]
        return T.build_inventory(ts, files)

    def put(self, *names):
        for n in names:
            self.w.write(f"{DL}/{n}", n.encode() * 3)

    def test_cross_seed_and_original_covered(self):
        self.put("a.mkv")
        self.w.reg_torrent("r", DL, [{"name": "a.mkv", "size": 15}])
        self.w.unreg_torrent("u1", "a", DL, [{"name": "a.mkv", "size": 15, "progress": 1}], category="tv-sonarr.cross")
        self.w.unreg_torrent("u2", "a", DL, [{"name": "a.mkv", "size": 15, "progress": 1}], tags="cross-seed, x")
        self.w.unreg_torrent("u3", "a", DL, [{"name": "a.mkv", "size": 15, "progress": 1}])
        m = self.w.manifest(self.w.scan().kv["out"])
        rows = {r["hash"]: r for r in m["rows"]}
        self.assertEqual({h: (r["line"], r["action"], r["is_cross_seed"]) for h, r in rows.items()},
                         {"u1": (1, "drop", True), "u2": (1, "drop", True), "u3": (1, "drop", False)})
        self.assertEqual(m["unseeded"], [])

    def test_split_coverage(self):
        self.put("P/a.mkv", "P/b.mkv")
        inv = self.inv({"u": (DEAD, [("P/a.mkv", 1), ("P/b.mkv", 1)]), "r1": (OK, [("P/a.mkv", 1)]), "r2": (OK, [("P/b.mkv", 1)])})
        self.assertEqual(T.decide_row(inv["torrents"]["u"], inv, DEFAULT_POLICY, [], set()), (1, "drop"))
        self.assertEqual(T.find_unseeded(inv, {}, {}), [])
        rows, _, _ = T.settle_blocked(inv, [], [], DEFAULT_POLICY)
        self.assertEqual(rows[0]["registered_holders"], ["r1", "r2"])
        inv = self.inv({"u": (DEAD, [("P/a.mkv", 1), ("P/b.mkv", 1)]), "r1": (OK, [("P/a.mkv", 1)])})
        self.assertNotEqual(T.decide_row(inv["torrents"]["u"], inv, DEFAULT_POLICY, ["exhausted"], set())[0], 1)
        self.assertEqual([u["path"] for u in T.find_unseeded(inv, {}, {})], [f"{DL}/P/b.mkv"])

    def test_incomplete_would_be_holder(self):
        self.put("a.mkv")
        inv = self.inv({"u": (DEAD, [("a.mkv", 1)]), "r": (OK, [("a.mkv", 0.9)])})
        self.assertNotEqual(T.decide_row(inv["torrents"]["u"], inv, DEFAULT_POLICY, ["exhausted"], set())[0], 1)
        self.assertEqual(len(T.find_unseeded(inv, {}, {})), 1)

    def test_table(self):
        self.put("a.mkv", "b.mkv")
        inv = self.inv({"u": (DEAD, [("a.mkv", 1), ("b.mkv", 1)])})
        u = inv["torrents"]["u"]
        drop = dict(DEFAULT_POLICY, no_variant="drop")
        self.assertNotEqual(T.decide_row(u, inv, DEFAULT_POLICY, [], set())[0], 2)
        self.assertEqual(T.decide_row(u, inv, DEFAULT_POLICY, ["selected", "selected"], set()), (2, "replace"))
        self.assertEqual(T.decide_row(u, inv, DEFAULT_POLICY, ["selected", "exhausted"], set()), (4, "keep"))
        self.assertEqual(T.decide_row(u, inv, drop, ["selected", "exhausted"], set()), (4, "drop"))
        self.assertEqual(T.decide_row(u, inv, DEFAULT_POLICY, ["unsupported", "selected"], set()), (3, "keep"))
        self.assertEqual(T.decide_row(u, inv, drop, ["unsupported", "exhausted"], set()), (3, "keep"))
        self.assertEqual(T.decide_row(u, inv, drop, ["blocked", "selected"], set()), (4, "drop"))

    def test_ignore(self):
        self.put("a.mkv")
        inv = self.inv({"u": (DEAD, [("a.mkv", 1)]), "s": (OK, [("a.mkv", 1)]), "o": (OK, [("a.mkv", 1)])})
        u = inv["torrents"]["u"]
        self.assertEqual(T.decide_row(u, inv, DEFAULT_POLICY, ["selected"], {"s", "o"}), (2, "replace"))
        self.assertEqual(T.decide_row(u, inv, DEFAULT_POLICY, ["selected"], {"s"}), (1, "drop"))

    def test_two_torrents_on_one_unseeded_file(self):
        f = self.w.tv(h="a" * 40)
        self.w.unreg_torrent("b" * 40, f.name, DL, [{"name": f.name, "size": f.size, "progress": 1}], category="tv-sonarr.cross")
        self.w.release(f)
        m = self.w.manifest(self.w.scan().kv["out"])
        self.assertEqual([(r["line"], r["action"], r["unseeded"]) for r in m["rows"]], [(2, "replace", [f.key])] * 2)
        self.assertEqual(m["unseeded"][0]["rows"], ["a" * 40, "b" * 40])


H = "e" * 40


class Case03Blocked(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def with_unsupported(self, h=H, other_rows=()):
        w = self.w
        f = w.tv(h=h, extra_files=[{"name": "Show.S01E01.nfo", "size": 5, "progress": 1, "priority": 1}])
        w.write(f"{DL}/Show.S01E01.nfo", b"nfo!!")
        w.release(f)
        return f, types.SimpleNamespace(path=f"{DL}/Show.S01E01.nfo", key=T._unseeded_key(f"{DL}/Show.S01E01.nfo"))

    def with_exhausted(self, h=H):
        w = self.w
        f = w.tv(ep=1, torrent=False)
        g = w.tv(ep=2, torrent=False)
        w.unreg_torrent(h, "Show.S01.two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        w.release(f)
        return f, g

    def test_unsupported_second_file(self):
        f, x = self.with_unsupported()
        m = self.w.manifest(self.w.scan().kv["out"])
        row = m["rows"][0]
        self.assertEqual((row["line"], row["action"]), (3, "keep"))
        u = {u["unseeded_key"]: u for u in m["unseeded"]}
        self.assertEqual((u[f.key]["search"], u[f.key]["action"], u[f.key]["variant"]), ("blocked", "keep", None))
        self.assertEqual(u[f.key]["blocked_by"], {"row": H, "unseeded_key": x.key})
        self.assertEqual([(v["action"], v["unseeded"]) for v in m["variants"]], [("none", [])])

    def test_exhausted_second_file(self):
        f, g = self.with_exhausted()
        for flags, action in (((), "keep"), (("--no-variant", "drop"), "drop")):
            m = self.w.manifest(self.w.scan(*flags).kv["out"])
            self.assertEqual((m["rows"][0]["line"], m["rows"][0]["action"]), (4, action))
            self.assertEqual({u["unseeded_key"]: u["search"] for u in m["unseeded"]}, {f.key: "blocked", g.key: "exhausted"})

    def test_rendering_and_apply_one_torrent(self):
        f, g = self.with_exhausted()
        w = self.w
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        self.assertEqual(m["rows"][0]["action"], "keep")
        appr = w.text(out, "approval.txt")
        for path in (f.path, g.path):
            block = appr.split(path, 1)[1].split("after this go", 1)[0]
            self.assertIn(f"torrent {H}: kept", block)
        self.assertEqual(appr.count("after this go 1 of its 1 unregistered torrent entries remain"), 2)
        for name in ("approval.txt", "report.md", "variants.txt"):
            for ln in lines_naming(w.text(out, name), H):
                self.assertNotIn("removed", ln, name)
                self.assertNotIn("dropped", ln, name)
        a = w.apply(out, sha, execute=True)
        self.assertEqual(a.rc, 0, a.err)
        self.assertNotIn(H, w.outcomes(out))
        self.assertIn(H, w.qbt.t)
        # --no-variant drop
        r2 = w.scan("--no-variant", "drop")
        out2, sha2 = r2.kv["out"], r2.kv["sha256"]
        self.assertNotEqual(sha, sha2)
        self.assertTrue(w.text(out, "approval.txt").startswith(f"sha256={sha}\n"))
        self.assertTrue(w.text(out2, "approval.txt").startswith(f"sha256={sha2}\n"))
        m2 = w.manifest(out2)
        self.assertEqual(m2["rows"][0]["action"], "drop")
        appr2 = w.text(out2, "approval.txt")
        self.assertEqual(appr2.count(f"torrent {H}: this entry is removed by this go (--no-variant drop); the file stays"), 2)
        self.assertEqual(appr2.count("after this go 0 of its 1 unregistered torrent entries remain"), 2)
        for name in ("approval.txt", "report.md", "variants.txt"):
            for ln in lines_naming(w.text(out2, name), H):
                self.assertNotIn("kept", ln, name)
        dropped = appr2.split("torrent entries dropped", 1)[1].split("not replaced", 1)[0]
        for s in (H, "Show.S01.two", f.path, g.path):
            self.assertIn(s, dropped)
        self.assertIn("no variant, file stays=1", w.text(out2, "summary.txt"))
        self.assertEqual(w.outcomes(out2)[H], "would-drop")
        a = w.apply(out2, sha2, execute=True)
        self.assertEqual(a.rc, 0, a.err + a.out)
        self.assertEqual(w.outcomes(out2)[H], "dropped")
        self.assertTrue(all(c[2]["deleteFiles"] == "false" for c in w.qbt.posts("torrents/delete")))
        for x in (f, g):         # the data stays; the freed download name is a linked leftover of this go
            self.assertTrue(w.exists(x.lib))
            self.assertEqual(os.lstat(w.h(x.lib)).st_size, x.size)

    def test_two_torrents_one_kept_one_dropped(self):
        w = self.w
        t1, t2 = "1" * 40, "2" * 40
        f, x = self.with_unsupported(h=t1)
        w.unreg_torrent(t2, f.name, DL, [{"name": f.name, "size": f.size, "progress": 1, "priority": 1}])
        ino = w.ino(f.path)
        r = w.scan("--no-variant", "drop")
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        self.assertEqual({r["hash"]: (r["line"], r["action"]) for r in m["rows"]}, {t1: (3, "keep"), t2: (4, "drop")})
        block = w.text(out, "approval.txt").split(f"  {f.path}\n", 1)[1].split("remain", 1)[0]
        for s in ("the file stays; no registered torrent seeds it", f"torrent {t1}: kept",
                  f"torrent {t2}: this entry is removed by this go (--no-variant drop); the file stays",
                  "after this go 1 of its 2 unregistered torrent entries"):
            self.assertIn(s, block)
        for name in ("approval.txt", "report.md", "variants.txt", "summary.txt", "leftovers.txt"):
            self.assertNotIn("without a torrent", w.text(out, name))
        self.assertEqual(w.apply(out, sha, execute=True).rc, 0)
        self.assertEqual([c[2]["hash"] for c in w.qbt.calls if c[1] == "torrents/export"], [t2])
        self.assertEqual([c[2]["hashes"] for c in w.qbt.posts("torrents/delete")], [t2])
        self.assertIn(t1, w.qbt.t)
        self.assertIn(f.name, [x["name"] for x in w.qbt.t[t1]["files"]])
        self.assertEqual(w.ino(f.path), ino)
        # default policy: both kept
        r = w.scan()
        appr = w.text(r.kv["out"], "approval.txt")
        self.assertIn(f"torrent {t1}: kept", appr)
        self.assertNotIn("removed by this go", appr)
        self.assertEqual(w.manifest(r.kv["out"])["rows"][0]["action"], "keep")
        self.assertEqual(w.apply(r.kv["out"], r.kv["sha256"], execute=True).rc, 0)
        self.assertEqual(w.outcomes(r.kv["out"]), {})

    def test_chain(self):
        w = self.w
        f = w.tv(ep=1, torrent=False)
        g = w.tv(ep=2, torrent=False)
        w.write(f"{DL}/x.nfo", b"nfo")
        fl = lambda *xs: [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in xs]
        w.unreg_torrent("1" * 40, "t1", DL, fl(f) + [{"name": "x.nfo", "size": 3, "progress": 1}])
        w.unreg_torrent("2" * 40, "t2", DL, fl(f, g))
        w.unreg_torrent("3" * 40, "t3", DL, fl(g))
        w.release(f)
        w.release(g)
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual({u["path"]: u["search"] for u in m["unseeded"] if u["path"] != f"{DL}/x.nfo"}, {f.path: "blocked", g.path: "blocked"})
        self.assertFalse([r for r in m["rows"] if r["line"] == 2])
        del w.qbt.t["1" * 40]
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual({u["search"] for u in m["unseeded"]}, {"selected"})
        self.assertEqual({r["line"] for r in m["rows"]}, {2})
        self.assertEqual(len(m["rows"]), 2)

    def test_blocked_manifest_details(self):
        w = self.w
        f, x = self.with_unsupported()
        rel = self.w.apps["sonarr"].releases[(1, 1)][0]
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        self.assertEqual(m["disk"]["download_gib"], 0)
        appr = w.text(out, "approval.txt")
        self.assertNotIn("replaced, old file deleted", appr)
        self.assertNotIn("successors —", appr)
        block = appr.split(f"  {f.path}\n", 1)[1]
        self.assertIn(f"a variant exists, but torrent {H} is not replaced because of {x.path}", block)
        self.assertIn(f"torrent {H}: kept", block)
        key = m["variants"][0]["key"]
        vline = [ln for ln in w.text(out, "variants.txt").splitlines() if key in ln]
        self.assertTrue(vline and all(ln.endswith("pick: no — the file is blocked") for ln in vline))
        for execute in (False, True):
            w.apply(out, sha, execute=execute)
            self.assertNotIn(key, w.outcomes(out))
        self.assertFalse(w.qbt.posts("torrents/add"))
        self.assertNotIn("no row to replace", w.text(out, "apply.log"))
        # --pick of the blocked file's only variant: fetch it, make it pickable, then pick
        w.apps["sonarr"].releases[(1, 1)][0]["releaseGroup"] = f.group
        r = w.scan()
        r2 = w.plan(r.kv["out"], "--pick", key, ok=False)
        self.assertEqual(r2.rc, 1)
        self.assertIn(H, r2.err)
        self.assertIn(x.path, r2.err)


# ================================================================ case 6
def client_copy(w, rel, save=f"{DL}/copies", state="stalledUP", progress=None, registered=True, file_progress=1):
    """Put a variant into the fake client as its own copy (own inodes) under save."""
    lay = T.torrent_layout(rel.tor)
    single = len(lay["files"]) == 1 and lay["files"][0][0] == lay["name"]
    names = [lay["name"]] if single else [f"{lay['name']}/{p}" for p, _ in lay["files"]]
    for n, (_, data) in zip(names, rel.contents):
        w.write(f"{save}/{n}", data)
    files = [{"name": n, "size": s, "progress": file_progress, "priority": 1} for n, (_, s) in zip(names, lay["files"])]
    w.qbt.add(rel.infohash, lay["name"], save, files, state=state, progress=1.0 if progress is None else progress, data=rel.tor,
              trackers=[tr("succ.example", 2 if registered else 4, "" if registered else "Torrent has been deleted.")])
    return [f"{save}/{n}" for n in names]


def replace_library_name(w, f, data):
    """Put another inode at f's library name; a link outside both walks keeps the old file's st_nlink as listed."""
    os.makedirs(os.path.join(w.cinema, "elsewhere"), exist_ok=True)
    os.link(w.h(f.lib), os.path.join(w.cinema, "elsewhere", f"keep-{f.key}"))
    os.unlink(w.h(f.lib))
    w.write(f.lib, data)


def var(m, key):
    return next(v for v in m["variants"] if v["key"] == key)


def calls(w, app, path):
    return [c for c in w.apps[app].calls if c[0] == path]


class Case06Unseeded(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_mapped_to_its_episode(self):
        f = self.w.tv(ep=3, season=2, sid=7, title="War")
        self.w.release(f)
        u = self.w.manifest(self.w.scan().kv["out"])["unseeded"][0]
        self.assertEqual((u["app"], u["seriesId"], u["seasonNumber"], u["episodeIds"], u["episodeNumbers"], u["episodeFileId"], u["library_path"]),
                         ("sonarr", 7, 2, [f.eid], [3], f.efid, f.lib))
        self.assertIsNone(u["movieId"])

    def test_not_in_a_library(self):
        w = self.w
        w.write(f"{DL}/book.epub", b"book" * 4)
        w.unreg_torrent("b" * 40, "book", DL, [{"name": "book.epub", "size": 16, "progress": 1}], category="books")
        w.write(f"{TV}/Show/Season 1/never.mkv", b"never" * 4)                     # a video Sonarr never imported
        w.link(f"{TV}/Show/Season 1/never.mkv", f"{DL}/never.mkv")
        w.unreg_torrent("c" * 40, "never", DL, [{"name": "never.mkv", "size": 20, "progress": 1}])
        r = w.scan("--no-variant", "drop")
        m = w.manifest(r.kv["out"])
        self.assertEqual({(u["app"], u["search"], u["unsupported_reason"], u["action"]) for u in m["unseeded"]},
                         {(None, "unsupported", "not in a library", "keep")})
        self.assertEqual({(x["line"], x["action"]) for x in m["rows"]}, {(3, "keep")})
        self.assertFalse(calls(w, "sonarr", "release") or calls(w, "radarr", "release"))
        summary = w.text(r.kv["out"], "summary.txt")
        self.assertIn("unsupported (not searched)=2", summary)
        self.assertIn("exhausted=0", summary)

    def test_torrent_saved_inside_the_library(self):
        w = self.w
        f = w.tv(alias=False)
        w.release(f)
        r = w.scan()
        u = w.manifest(r.kv["out"])["unseeded"][0]
        self.assertEqual((u["aliases"], u["search"], u["unsupported_reason"], u["action"]), ([], "unsupported", "no alias", "keep"))
        self.assertFalse(calls(w, "sonarr", "release"))
        self.assertIn("not searched: its torrent is saved inside the library", w.text(r.kv["out"], "approval.txt"))

    def test_aliases_and_unresolved_links(self):
        w = self.w
        f = w.tv()
        w.link(f.alias, f"{DL}/other/second.mkv")
        w.write(f"{DL}/x", b"")
        os.makedirs(os.path.join(w.cinema, "elsewhere"))
        os.link(w.h(f.alias), os.path.join(w.cinema, "elsewhere", "third.mkv"))   # a link neither walk finds
        w.release(f)
        m = w.manifest(w.scan().kv["out"])
        u = m["unseeded"][0]
        self.assertEqual(u["aliases"], sorted([f.alias, f"{DL}/other/second.mkv"]))
        self.assertNotIn(f.lib, u["aliases"])
        self.assertTrue(u["aliases_unresolved"])
        self.assertEqual(u["action"], "swap")
        self.assertEqual(m["disk"]["unresolved_gib"], T._gib(f.size))
        self.assertEqual(m["disk"]["deleted_gib"], 0)

    def test_several_library_names(self):
        w = self.w
        f = w.tv()
        mv = f"{MOVIES}/Film (2020)/Film.mkv"
        w.link(f.lib, mv)
        w.apps["radarr"].movies[1] = {"id": 1, "title": "Film", "path": f"{MOVIES}/Film (2020)", "movieFileId": 9,
                                      "movieFile": {"id": 9, "path": mv, "quality": {"quality": {"name": "x", "resolution": 1080}}}}
        w.release(f)
        r = w.scan("--no-variant", "drop")
        m = w.manifest(r.kv["out"])
        u = m["unseeded"][0]
        self.assertEqual((u["app"], u["library_path"], u["library_names"], u["unsupported_reason"]), (None, None, sorted([f.lib, mv]), "several library names"))
        self.assertFalse(calls(w, "sonarr", "release") or calls(w, "radarr", "release") or calls(w, "sonarr", "series") or calls(w, "radarr", "movie"))
        self.assertEqual([(x["line"], x["action"]) for x in m["rows"]], [(3, "keep")])
        appr = w.text(r.kv["out"], "approval.txt")
        self.assertIn(f.lib, appr)
        self.assertIn(mv, appr)
        inv = json.loads(w.text(r.kv["out"], "inventory.json"))
        lib = T.library_index()
        rev = {k: list(reversed(v)) for k, v in lib.items()}
        self.assertEqual(T.find_unseeded(inv, T.downloads_index(), lib), T.find_unseeded(inv, T.downloads_index(), rev))
        os.unlink(w.h(mv))
        w.link(f.lib, f"{TV}/Show/Season 1/again.mkv")                              # two names in one library
        u = w.manifest(w.scan().kv["out"])["unseeded"][0]
        self.assertEqual((u["app"], u["unsupported_reason"]), (None, "several library names"))

    def subtitle(self, f, kind):
        if kind == "srt":
            self.w.write(posixpath.join(f.folder, f.name[:-4] + ".en.srt"), b"1\n00:00 sub")
            return posixpath.join(f.folder, f.name[:-4] + ".en.srt")
        self.w.write(posixpath.join(f.folder, "Subs", "a.srt"), b"sub")
        return posixpath.join(f.folder, "Subs")

    def test_companions_link_and_no_import(self):
        for kind in ("srt", "Subs"):
            with self.subTest(kind=kind):
                w = self.w = World(self)
                f = w.tv()
                w.tv(ep=2, torrent=False)
                comp = self.subtitle(f, kind)
                same = w.release(f, same=True, tracker="other.example", weight=3)
                w.release(f, weight=0)                                          # a higher-ranked other release
                r = w.scan()
                m = w.manifest(r.kv["out"])
                u = m["unseeded"][0]
                self.assertEqual(u["companions"], [comp])
                self.assertEqual((u["search"], u["action"], u["variant"]), ("selected", "link", same.key))
                self.assertEqual(var(m, same.key)["mode"], "link")
                self.assertEqual(len(w.fetch_calls), 1)

    def test_companions_no_import(self):
        for kind in ("srt", "Subs"):
            with self.subTest(kind=kind):
                w = self.w = World(self)
                f = w.tv()
                comp = self.subtitle(f, kind)
                other = w.release(f, group=f.group)                             # fetched (same group), different bytes
                unfetched = w.release(f, group="ZZZ", weight=0)
                for flags, action in (((), "keep"), (("--no-variant", "drop"), "drop")):
                    w.fetch_calls.clear()
                    r = w.scan(*flags)
                    m = w.manifest(r.kv["out"])
                    u = m["unseeded"][0]
                    self.assertEqual((u["search"], u["action"], u["variant"]), ("no-import", "keep", None))
                    self.assertEqual(var(m, other.key)["state"], "not-proven")
                    self.assertEqual(var(m, unfetched.key)["state"], "not-fetched")
                    self.assertEqual(w.fetch_calls, [other.url])                # nothing from the ranking
                    self.assertEqual([(x["line"], x["action"]) for x in m["rows"]], [(4, action)])
                    appr = w.text(r.kv["out"], "approval.txt")
                    self.assertIn(comp, appr)
                    self.assertIn("no eligible hardlink reseed was selected; no import will run", appr)
                    self.assertIn("1 of its 2 candidates were not fetched and not compared", appr)
                    self.assertIn(f"torrent {f.hash}: " + ("kept" if action == "keep" else "this entry is removed by this go"), appr)
                    vt = w.text(r.kv["out"], "variants.txt")
                    self.assertIn(f"{unfetched.key} episode", vt)
                    self.assertIn("pick: fetch first", [ln for ln in vt.splitlines() if unfetched.key in ln][0])
                    self.assertTrue([ln for ln in vt.splitlines() if other.key in ln][0].endswith("pick: no — not the same file: using it would need an import"))
                    for name in ("approval.txt", "summary.txt", "report.md", "variants.txt"):
                        self.assertNotIn("no tracker has", w.text(r.kv["out"], name))
                r2 = w.plan(r.kv["out"], "--pick", other.key, ok=False)
                self.assertEqual(r2.rc, 1)
                self.assertIn("only a hardlink reseed", r2.err)

    def test_companions_proven_but_in_client(self):
        w = self.w
        f = w.tv()
        self.subtitle(f, "srt")
        same = w.release(f, same=True)
        client_copy(w, same)
        r = w.scan()
        m = w.manifest(r.kv["out"])
        u = m["unseeded"][0]
        self.assertEqual((var(m, same.key)["state"], var(m, same.key)["in_client"]), ("proven", "usable"))
        self.assertEqual((u["search"], u["variant"]), ("no-import", None))
        line = [ln for ln in w.text(r.kv["out"], "variants.txt").splitlines() if same.key in ln][0]
        self.assertTrue(line.endswith("pick: no — the same file, but in the client on its own copy: using it would need an import"))
        self.assertIn("no eligible hardlink reseed was selected; no import will run", w.text(r.kv["out"], "approval.txt"))
        for name in ("approval.txt", "summary.txt", "report.md", "variants.txt"):
            self.assertNotIn("no tracker has", w.text(r.kv["out"], name))

    def test_companions_explicit_fetch(self):
        w = self.w
        f = w.tv()
        self.subtitle(f, "srt")
        other = w.release(f, group=f.group, weight=0)
        exact = w.release(f, same=True, weight=1)
        exact.r["releaseGroup"] = "OTHERGRP"
        w.apps["sonarr"].releases[(1, 1)][1]["releaseGroup"] = "OTHERGRP"
        r = w.scan()
        out = r.kv["out"]
        self.assertEqual(var(w.manifest(out), exact.key)["state"], "not-fetched")
        self.assertIn("pick: fetch first", [ln for ln in w.text(out, "variants.txt").splitlines() if exact.key in ln][0])
        self.assertIn("1 of its 2 candidates were not fetched and not compared", w.text(out, "approval.txt"))
        naming = {k: json.loads(w.text(out, "variants.json"))[k] for k in ("sonarr", "radarr", "extra_files")}
        v = w.run("variants", "--out", out, "--fetch", exact.key)
        self.assertEqual(v.rc, 0, v.err)
        self.assertIn(f"key={exact.key} state=proven in_client=None", v.out)
        self.assertNotIn("--pick", v.kv["next"])
        self.assertEqual({k: json.loads(w.text(out, "variants.json"))[k] for k in naming}, naming)
        p = w.run(*shlex.split(v.kv["next"]))
        self.assertEqual(p.rc, 0, p.err)
        m = w.manifest(out)
        u = m["unseeded"][0]
        self.assertEqual((u["search"], u["action"], var(m, exact.key)["mode"]), ("selected", "link", "link"))
        a = w.apply(out, p.kv["sha256"], execute=True)
        self.assertEqual(a.rc, 0, a.err + a.out)
        w.qbt.register(exact.infohash)
        fin = w.finish(out, p.kv["sha256"])
        self.assertEqual(fin.rc, 0, fin.err + fin.out)
        for app in ("sonarr", "radarr"):
            self.assertFalse(calls(w, app, "manualimport") or w.apps[app].posts)
        # the same fetch of other bytes
        w2 = self.w = World(self)
        f = w2.tv()
        self.subtitle(f, "srt")
        w2.release(f, group=f.group, weight=0)
        exact = w2.release(f, weight=1, group="OTHERGRP")
        r = w2.scan()
        v = w2.run("variants", "--out", r.kv["out"], "--fetch", exact.key)
        self.assertIn("state=not-proven", v.out)
        self.assertNotIn("--pick", v.kv["next"])
        w2.run(*shlex.split(v.kv["next"]))
        self.assertEqual(w2.manifest(r.kv["out"])["unseeded"][0]["search"], "no-import")

    def test_companions_exhausted_and_none(self):
        w = self.w
        f = w.tv()
        self.subtitle(f, "srt")
        w.release(f, res=2160)
        self.assertEqual(w.manifest(w.scan().kv["out"])["unseeded"][0]["search"], "exhausted")
        w2 = self.w = World(self)
        f = w2.tv()
        w2.tv(ep=2, torrent=False)
        w2.release(f)
        u = w2.manifest(w2.scan().kv["out"])["unseeded"][0]
        self.assertEqual((u["companions"], u["search"]), ([], "selected"))

    def test_search_values(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        x = w.tv(ep=3)
        w.release(f, res=2160)
        w.release(f, seeders=0)
        for i in range(3):
            w.release(g, weight=i, data=b"not bencode")
        w.release(g, weight=9)
        w.release(x)
        m = w.manifest(w.scan().kv["out"])
        s = {u["unseeded_key"]: u["search"] for u in m["unseeded"]}
        self.assertEqual(s, {f.key: "exhausted", g.key: "not-fetched", x.key: "selected"})
        self.assertEqual(sum(v["state"] == "unsupported" for v in m["variants"]), 3)

    def test_successor_order(self):
        w = self.w
        f = w.tv()
        w.release(f, weight=0)
        proven = w.release(f, same=True, weight=5, tracker="another.example")
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual((m["unseeded"][0]["variant"], var(m, proven.key)["mode"]), (proven.key, "link"))
        w2 = self.w = World(self)
        f = w2.tv()
        w2.release(f, weight=0, res=2160)
        w2.release(f, weight=1, seeders=0)
        first = w2.release(f, weight=2)
        second = w2.release(f, weight=3, group=f.group)
        later = w2.release(f, weight=4)
        r = w2.scan()
        m = w2.manifest(r.kv["out"])
        self.assertEqual((m["unseeded"][0]["variant"], var(m, first.key)["mode"]), (first.key, "download"))
        self.assertEqual(var(m, later.key)["state"], "not-fetched")
        p = w2.plan(r.kv["out"], "--pick", second.key)
        self.assertEqual(w2.manifest(r.kv["out"])["unseeded"][0]["variant"], second.key)
        bad = w2.plan(r.kv["out"], "--pick", later.key, ok=False)
        self.assertEqual(bad.rc, 1)
        self.assertIn(shlex.join(["variants", "--out", r.kv["out"], "--fetch", later.key]), bad.err)
        for flags, word in ((["--pick", "000000000000"], "no such variant"), (["--pick", first.key, "--pick", second.key], "already names that file")):
            bad = w2.plan(r.kv["out"], *flags, ok=False)
            self.assertEqual(bad.rc, 1)
            self.assertIn(word, bad.err)

    def test_pick_errors_on_states(self):
        w = self.w
        f = w.tv()
        proven = w.release(f, same=True, weight=5)
        unsup = w.release(f, group=f.group, data=b"junk", weight=6)
        r = w.scan()
        out = r.kv["out"]
        for key, word in ((proven.key, "used without --pick"), (unsup.key, "unsupported")):
            bad = w.plan(out, "--pick", key, ok=False)
            self.assertIn(word, bad.err)
        vf = json.loads(w.text(out, "variants.json"))
        vf["variants"][0].update(covers=["nothing"], state="not-proven")
        vf["variants"][1].update(in_client="unusable", state="not-proven")
        with open(os.path.join(out, "variants.json"), "w") as fh:
            json.dump(vf, fh)
        self.assertIn("covers no unseeded file", w.plan(out, "--pick", vf["variants"][0]["key"], ok=False).err)
        self.assertIn("not usable", w.plan(out, "--pick", vf["variants"][1]["key"], ok=False).err)

    def extras_world(self, on=True):
        w = self.w = World(self)
        w.apps["sonarr"].mm = {"importExtraFiles": on, "extraFileExtensions": "srt"}
        return w

    def test_extras(self):
        for on in (True, False):
            with self.subTest(on=on):
                w = self.extras_world(on)
                f = w.tv()
                subs = w.release(f, weight=0, single=False, name="Rel.A", files=[("ep.mkv", b"x" * 70), ("Subs/x.SRT", b"sub")])
                nxt = w.release(f, weight=1)
                r = w.scan()
                m = w.manifest(r.kv["out"])
                self.assertEqual(var(m, subs.key)["extras"], ["Subs/x.SRT"] if on else [])
                self.assertEqual(m["unseeded"][0]["variant"], nxt.key if on else subs.key)
                if on:
                    self.assertEqual(var(m, nxt.key)["state"], "not-proven")
                    line = [ln for ln in w.text(r.kv["out"], "variants.txt").splitlines() if subs.key in ln][0]
                    self.assertTrue(line.endswith("pick: no — it carries files the app would import with it"))
                    self.assertIn("carries files", w.plan(r.kv["out"], "--pick", subs.key, ok=False).err)

    def test_extras_all_three_and_in_client(self):
        w = self.extras_world()
        f = w.tv()
        for i in range(3):
            w.release(f, weight=i, single=False, name=f"Rel.{i}", files=[("ep.mkv", bytes([65 + i]) * 70), ("x.srt", b"s")])
        u = w.manifest(w.scan().kv["out"])["unseeded"][0]
        self.assertEqual((u["search"], u["action"]), ("not-fetched", "keep"))
        w = self.extras_world()
        f = w.tv()
        usable = w.release(f, weight=0)
        paths = client_copy(w, usable, save=DL)
        w.write(f"{DL}/Other.Movie.en.srt", b"foreign subtitle")
        m = w.manifest(w.scan().kv["out"])
        v = var(m, usable.key)
        self.assertEqual((v["in_client"], v["extras"]), ("usable", [f"{DL}/Other.Movie.en.srt"]))
        self.assertNotEqual(m["unseeded"][0]["variant"], usable.key)
        self.assertTrue(paths)

    def test_proven_link_ignores_extras(self):
        u = {"unseeded_key": "k" * 12, "dev": 1, "ino": 2, "companions": [], "search": "not-fetched", "resolution": 1080, "app": "sonarr"}
        v = {"key": "v" * 12, "kind": "episode", "covers": ["k" * 12], "resolution": 1080, "seeders": 3, "releaseWeight": 0, "state": "proven",
             "in_client": None, "extras": ["Subs/x.srt"], "infohash": "a" * 40, "files": [{"src": "/x", "dev": 1, "ino": 2}]}
        us, vs = T.select_variants([u], [v], "episode", DEFAULT_POLICY)
        self.assertEqual((us[0]["action"], vs[0]["mode"]), ("link", "link"))

    def test_usability(self):
        w = self.w
        f = w.tv()
        proven = w.release(f, same=True, weight=0)
        client_copy(w, proven, registered=False)
        nxt = w.release(f, weight=1)
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual(var(m, proven.key)["in_client"], "unusable")
        self.assertEqual((m["unseeded"][0]["variant"], var(m, nxt.key)["mode"]), (nxt.key, "download"))
        # proven, registered, own copy -> reuse with the live paths
        w = self.w = World(self)
        f = w.tv()
        proven = w.release(f, same=True)
        paths = client_copy(w, proven)
        m = w.manifest(w.scan().kv["out"])
        v = var(m, proven.key)
        self.assertEqual((v["mode"], m["unseeded"][0]["action"], v["root"], [x["dst"] for x in v["files"]]), ("reuse", "swap", f"{DL}/copies", paths))
        # not-proven in the client, size equals -> fetched first, reuse
        w = self.w = World(self)
        f = w.tv()
        later = w.release(f, weight=0, group="LATE", size=f.size + 11)
        w.release(f, weight=1)
        client_copy(w, later)
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual(w.fetch_calls, [later.url])
        self.assertEqual((m["unseeded"][0]["variant"], var(m, later.key)["mode"]), (later.key, "reuse"))

    def test_unusable_variations(self):
        for how in ("outside", "checking", "incomplete", "claimed"):
            with self.subTest(how=how):
                w = self.w = World(self)
                f = w.tv()
                later = w.release(f, weight=7, group="LATE")
                if how == "outside":
                    os.makedirs(os.path.join(w.cinema, "elsewhere"), exist_ok=True)
                    client_copy(w, later, save="/data/elsewhere")
                else:
                    client_copy(w, later, state="checkingUP" if how == "checking" else "stalledUP",
                                file_progress=0.5 if how == "incomplete" else 1)
                if how == "claimed":
                    fake_open_run(w, infohash=later.infohash)
                m = w.manifest(w.scan().kv["out"])
                self.assertEqual(var(m, later.key)["in_client"], "unusable")

    def test_kind(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        h2 = w.tv(ep=1, season=2)
        w.release(f)
        w.release(g)
        w.release(h2)
        pack = w.release(f, kind="pack", single=False, name="Show.S01.Pack", files=[(f.name, b"p" * 80), (g.name, b"q" * 80)])
        pack2 = w.release(h2, kind="pack", single=False, name="Show.S02.Pack", files=[(h2.name, b"r" * 80)])
        r = w.scan()
        out = r.kv["out"]
        self.assertNotIn(pack.url, w.fetch_calls)
        before = {k: v for k, v in w.manifest(out).items() if k != "generated_at"}
        w.plan(out, "--variant-kind", "episode")
        self.assertEqual({k: v for k, v in w.manifest(out).items() if k != "generated_at"}, before)
        bad = w.plan(out, "--variant-kind", "pack", "--no-variant", "drop", ok=False)
        self.assertEqual(bad.rc, 1)
        line = bad.err.split("run a new scan: ", 1)[1].strip()
        argv = shlex.split(line)
        self.assertEqual(argv, ["scan", "--variant-kind", "pack", "--no-variant", "drop"])
        w.qbt.calls.clear()
        r = w.scan(*argv[1:])
        m = w.manifest(r.kv["out"])
        self.assertIn(pack.url, w.fetch_calls)
        s1 = [u for u in m["unseeded"] if u["seasonNumber"] == 1]
        self.assertEqual({u["variant"] for u in s1}, {pack.key})
        s2 = [u for u in m["unseeded"] if u["seasonNumber"] == 2]
        self.assertEqual([u["variant"] for u in s2], [pack2.key])
        self.assertIn(pack.key, w.text(r.kv["out"], "approval.txt"))
        self.assertEqual(w.apply(r.kv["out"], r.kv["sha256"], execute=True).rc, 0)
        self.assertEqual(sorted(T.torrent_layout(w.qbt.t[h]["data"])["name"] for h in (pack.infohash, pack2.infohash)),
                         ["Show.S01.Pack", "Show.S02.Pack"])
        self.assertEqual(len(w.qbt.posts("torrents/add")), 2)      # the season 1 pack is added once for its two files

    def test_offline_replan(self):
        w = self.w
        f, x = Case03Blocked.with_unsupported(types.SimpleNamespace(w=w))
        r = w.scan()
        out = r.kv["out"]
        vf = json.loads(w.text(out, "variants.json"))
        self.assertEqual(set(vf) >= {"sonarr", "radarr", "extra_files"}, True)
        self.assertTrue(all("library_names" in u and "companions" in u for u in vf["unseeded"]))
        os.unlink(os.path.join(out, "manifest.json"))
        mpath = os.path.join(out, "manifest.json")

        def guard(real):
            def g(*a, **k):
                if not os.path.exists(mpath):
                    raise AssertionError(f"network before manifest.json: {a}")
                return real(*a, **k)
            return g
        with mock.patch.object(T, "app_get", guard(T.app_get)), mock.patch.object(T, "qbt_get", guard(T.qbt_get)):
            p = w.run("plan", "--out", out)
        self.assertEqual(p.rc, 0, p.err)
        m = w.manifest(out)
        self.assertEqual({k: m[k] for k in ("sonarr", "radarr", "extra_files")}, {k: vf[k] for k in ("sonarr", "radarr", "extra_files")})
        self.assertIn("blocked", {u["search"] for u in m["unseeded"]})
        for k in ("sonarr", "radarr", "extra_files"):
            bad = dict(vf)
            del bad[k]
            with open(os.path.join(out, "variants.json"), "w") as fh:
                json.dump(bad, fh)
            p = w.plan(out, ok=False)
            self.assertEqual(p.rc, 1)
            self.assertIn(k, p.err)
            self.assertIn("scan", p.err)

    def test_not_fetched_becomes_proven(self):
        w = self.w
        f = w.tv()
        w.release(f, weight=0, data=b"junk")
        w.release(f, weight=1, data=b"junk")
        w.release(f, weight=2, data=b"junk")
        proven = w.release(f, same=True, weight=3, group="DIFF")
        w.apps["sonarr"].releases[(1, 1)][-1]["releaseGroup"] = "DIFF"
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        self.assertEqual((m["unseeded"][0]["search"], var(m, proven.key)["state"]), ("not-fetched", "not-fetched"))
        naming = json.loads(w.text(out, "variants.json"))["sonarr"]
        v = w.run("variants", "--out", out, "--fetch", proven.key)
        self.assertIn(f"key={proven.key} state=proven", v.out)
        self.assertNotIn("--pick", v.kv["next"])
        self.assertEqual(json.loads(w.text(out, "variants.json"))["sonarr"], naming)
        a = w.apply(out, sha)
        self.assertEqual(a.rc, 1)
        self.assertIn("variants_sha256", a.err)
        w.run(*shlex.split(v.kv["next"]))
        m = w.manifest(out)
        self.assertEqual((m["unseeded"][0]["variant"], var(m, proven.key)["mode"]), (proven.key, "link"))

    def test_digest_of_bytes(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        path = os.path.join(out, "variants.json")
        with open(path, "rb") as fh:
            orig = fh.read()
        with open(path, "w") as fh:
            json.dump(json.loads(orig), fh, indent=4, sort_keys=True)
        self.assertIn("variants_sha256", w.apply(out, sha).err)
        self.assertIn("variants_sha256", w.finish(out, sha).err)
        with open(path, "wb") as fh:
            fh.write(orig)
        self.assertEqual(w.apply(out, sha, execute=True).rc, 0)
        fin = w.finish(out, sha)
        self.assertEqual(fin.rc, 0, fin.err)


def fake_open_run(w, infohash="f" * 40, rows=("9" * 40,), key="k" * 12, aliases=(), library_path=None, root=None, dst=(), dev=1, ino=1,
                  intent_dest=None):
    """An earlier run directory with one open file (applied, bound, not finished)."""
    out = os.path.join(w.state, "20000101T000000Z")
    os.makedirs(out)
    vk = "v" * 12
    u = {"unseeded_key": key, "path": aliases[0] if aliases else f"{DL}/x", "dev": dev, "ino": ino, "aliases": list(aliases), "library_path": library_path,
         "rows": list(rows), "action": "swap", "variant": vk}
    v = {"key": vk, "infohash": infohash, "root": root, "files": [{"dst": d} for d in dst], "action": "replace"}
    m = {"unseeded": [u], "variants": [v], "rows": [{"hash": h, "action": "replace"} for h in rows], "leftovers": []}
    data = json.dumps(m).encode()
    with open(os.path.join(out, "manifest.json"), "wb") as fh:
        fh.write(data)
    sha = T._sha(data)
    recs = [{"run": "r", "stage": "apply", "mode": "execute", "sha256": sha, "kind": "start", "target": "", "step": "", "result": None},
            {"run": "r", "stage": "apply", "mode": "execute", "sha256": sha, "kind": "outcome", "target": vk, "step": "variant", "result": "added"}]
    recs += [{"run": "r", "stage": "apply", "mode": "execute", "sha256": sha, "kind": "outcome", "target": h, "step": "row", "result": "deferred"} for h in rows]
    if intent_dest:
        recs.append({"run": "r", "stage": "finish", "mode": "execute", "sha256": sha, "kind": "progress", "target": key, "step": "intent",
                     "result": {"destination": intent_dest}})
    with open(os.path.join(out, "apply.log"), "w") as fh:
        fh.write("".join(json.dumps(x) + "\n" for x in recs))
    return out, sha


# ================================================================ case 7
class Case07NotFetchedAndDisk(unittest.TestCase):
    def test_not_fetched_variant_and_disk_estimate(self):
        w = World(self)
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        x = w.tv(ep=3)
        w.release(f)
        for i in range(4):
            w.release(g, weight=i, data=b"junk")
        w.write(f"{DL}/only.mkv", b"o" * 100)
        w.age(f"{DL}/only.mkv")
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        nf = [v for v in m["variants"] if v["state"] == "not-fetched"]
        self.assertTrue(nf)
        self.assertTrue(all(v["action"] == "none" for v in nf))
        outs = w.outcomes(out)
        self.assertFalse(any(v["key"] in outs for v in nf))
        swap = [u for u in m["unseeded"] if u["action"] == "swap"]
        dl = sum(v["size"] for v in m["variants"] if v["mode"] == "download")
        deleted = sum(u["size"] for u in swap) + sum(x["size"] for x in m["leftovers"] if x["leftover_class"] == "only-copy" and x["action"] == "remove")
        d = m["disk"]
        self.assertEqual((d["download_gib"], d["deleted_gib"], d["unresolved_gib"]), (T._gib(dl), T._gib(deleted), 0.0))
        self.assertEqual(d["net_gib"], round(d["download_gib"] - d["deleted_gib"], 3))
        for name in ("summary.txt", "approval.txt"):
            self.assertIn("disk (estimate): download", w.text(out, name))
        self.assertTrue(x)


# ================================================================ case 8
class Case08Leftovers(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def old(self, c, data=b"left"):
        self.w.write(c, data)
        self.w.age(c)
        return c

    def leftovers(self, rows=(), unseeded=(), variants=(), claims=None):
        inv = T._live_inventory()
        return T.find_leftovers(T.reserved_from(inv), list(rows), list(unseeded), list(variants), T.library_index(), claims or T._empty_claims(),
                                self.w.clock.t)

    def test_incomplete_torrent_reserves_by_name_and_content_path(self):
        w = self.w
        w.qbt.add("i" * 40, "Big", DL, [{"name": "Big/a.mkv", "size": 9, "progress": 0.5}], state="downloading", progress=0.5,
                  download_path="/data/downloads/incomplete", content_path=f"{DL}/Big")
        self.old(f"{DL}/Big/stray.part.mkv")
        self.old(f"{DL}/a.mkv")
        reserved = T.reserved_from(T._live_inventory())
        self.assertEqual(reserved["paths"]["i" * 40], [f"{DL}/Big/a.mkv", f"{DL}/incomplete/Big/a.mkv"])
        lv, _ = self.leftovers()
        self.assertEqual([x["path"] for x in lv], [f"{DL}/a.mkv"])

    def test_empty_file_list(self):
        self.w.qbt.add("e" * 40, "E", DL, [])
        self.old(f"{DL}/a.mkv")
        lv, counts = self.leftovers()
        self.assertFalse(T.reserved_from(T._live_inventory())["complete"])
        self.assertEqual((lv, counts["leftover_ownership_unknown"]), ([], 1))

    def test_classes_and_exclusions(self):
        w = self.w
        w.reg_torrent("r" * 40, DL, [{"name": "held.mkv", "size": 4}])
        self.old(f"{DL}/held.mkv")
        self.old(f"{DL}/only.mkv")
        self.old(f"{TV}/S/lib.mkv")
        w.link(f"{TV}/S/lib.mkv", f"{DL}/linked.mkv")
        w.link(f"{DL}/held.mkv", f"{DL}/other/heldlink.mkv")
        self.old(f"{DL}/u1.mkv")
        w.link(f"{DL}/u1.mkv", f"{DL}/u2.mkv")
        for c in (f"{DL}/.hidden.mkv", f"{DL}/@eaDir/x.mkv", f"{DL}/a.mkv.!qB", f"{DL}/b.parts"):
            self.old(c)
        os.symlink(w.h(f"{DL}/only.mkv"), w.h(f"{DL}/sym.mkv"))
        w.write(f"{DL}/fresh.mkv", b"new")
        os.utime(w.h(f"{DL}/fresh.mkv"), (w.clock.t - 60, w.clock.t - 60))
        lv, counts = self.leftovers()
        got = {x["path"]: (x["leftover_class"], x["survivors"]) for x in lv}
        self.assertEqual(got, {f"{DL}/only.mkv": ("only-copy", []), f"{DL}/linked.mkv": ("linked", [f"{TV}/S/lib.mkv"]),
                               f"{DL}/other/heldlink.mkv": ("linked", [f"{DL}/held.mkv"]),
                               f"{DL}/u1.mkv": ("unknown-link", []), f"{DL}/u2.mkv": ("unknown-link", [])})
        self.assertEqual((counts["leftover_excluded"], counts["leftover_recent"]), (5, 1))

    def test_alias_with_successor_and_claimed_path(self):
        w = self.w
        f = w.tv()
        w.release(f)
        w.age(f.alias)
        out = w.scan().kv["out"]
        self.assertEqual(w.manifest(out)["leftovers"], [])
        self.old(f"{DL}/claimed.mkv")
        claims = T._empty_claims()
        claims["paths"][f"{DL}/claimed.mkv"] = "/x"
        lv, _ = self.leftovers(claims=claims)
        self.assertNotIn(f"{DL}/claimed.mkv", [x["path"] for x in lv])


# ================================================================ case 9
class Case09LeftoverPolicy(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_action_table_and_keep_keys(self):
        w = self.w
        w.write(f"{TV}/S/lib.mkv", b"lib")
        w.link(f"{TV}/S/lib.mkv", f"{DL}/Season 2/linked.mkv")
        w.write(f"{DL}/It's \"quoted\"/only.mkv", b"only")
        w.write(f"{DL}/u1.mkv", b"u")
        w.link(f"{DL}/u1.mkv", f"{DL}/u2.mkv")
        for c in (f"{DL}/Season 2/linked.mkv", f"{DL}/It's \"quoted\"/only.mkv", f"{DL}/u1.mkv"):
            w.age(c)
        out = w.scan().kv["out"]
        table = {"all": ("remove", "remove", "keep"), "only-copy": ("keep", "remove", "keep"), "none": ("keep", "keep", "keep")}
        for value, want in table.items():
            w.plan(out, "--leftovers", value)
            got = {x["leftover_class"]: x["action"] for x in w.manifest(out)["leftovers"]}
            self.assertEqual((got["linked"], got["only-copy"], got["unknown-link"]), want, value)
        keys = {x["entry"]: x["entry_key"] for x in w.manifest(out)["leftovers"]}
        self.assertEqual(keys["It's \"quoted\""], hashlib.sha256("It's \"quoted\"".encode()).hexdigest()[:12])
        w.plan(out, "--keep-leftover", keys["Season 2"], "--keep-leftover", keys["It's \"quoted\""])
        self.assertEqual({x["action"] for x in w.manifest(out)["leftovers"]}, {"keep"})
        bad = w.plan(out, "--keep-leftover", "abcdefabcdef", ok=False)
        self.assertEqual(bad.rc, 1)
        self.assertIn("abcdefabcdef", bad.err)

    def test_freed_paths(self):
        w = self.w
        w.write(f"{DL}/shared.mkv", b"s" * 9)
        w.reg_torrent("r" * 40, DL, [{"name": "shared.mkv", "size": 9}])
        w.unreg_torrent("d" * 40, "dup", DL, [{"name": "shared.mkv", "size": 9, "progress": 1}])
        w.write(f"{DL}/held/own.mkv", b"o" * 9)
        w.reg_torrent("q" * 40, DL, [{"name": "held/own.mkv", "size": 9}])
        w.link(f"{DL}/held/own.mkv", f"{DL}/mine/own.mkv")
        w.unreg_torrent("m" * 40, "mine", DL, [{"name": "mine/own.mkv", "size": 9, "progress": 1}])
        for c in (f"{DL}/shared.mkv", f"{DL}/held/own.mkv"):
            w.age(c)
        m = w.manifest(w.scan().kv["out"])
        self.assertEqual({r["hash"]: r["action"] for r in m["rows"]}, {"d" * 40: "drop", "m" * 40: "drop"})
        self.assertEqual([(x["path"], x["leftover_class"], x["origin"], x["freed_by"]) for x in m["leftovers"]],
                         [(f"{DL}/mine/own.mkv", "linked", "freed", ["m" * 40])])

    def test_freed_only_copy_and_three_rows(self):
        w = self.w
        f = w.tv(ep=1)
        mv = w.movie()
        w.write(f"{DL}/book.epub", b"book")
        w.unreg_torrent("b" * 40, "book", DL, [{"name": "book.epub", "size": 4, "progress": 1}], category="books")
        for c in (f.alias, mv.alias, f"{DL}/book.epub"):
            w.age(c)
        r = w.scan("--no-variant", "drop")
        out = r.kv["out"]
        m = w.manifest(out)
        self.assertEqual({x["hash"]: x["action"] for x in m["rows"]}, {f.hash: "drop", mv.hash: "drop", "b" * 40: "keep"})
        self.assertNotIn(f"{DL}/book.epub", [x["path"] for x in m["leftovers"]])
        appr = w.text(out, "approval.txt")
        block = appr.split(f"  {DL}/book.epub\n", 1)[1].split("remain", 1)[0]
        self.assertIn("not searched: neither a Sonarr episode nor a Radarr movie", block)
        self.assertIn(f"torrent {'b' * 40}: kept", block)
        os.unlink(w.h(f.lib))                                     # the freed name is now the only copy
        w.plan(out, "--no-variant", "drop")
        x = next(x for x in w.manifest(out)["leftovers"] if x["path"] == f.alias)
        self.assertEqual((x["leftover_class"], x["origin"], x["action"]), ("only-copy", "freed", "keep"))


# ================================================================ case 10
class Case10Checks(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def live(self):
        return T._live_inventory()

    def test_check_row_reasons(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        m = w.manifest(r.kv["out"])
        row = m["rows"][0]
        self.assertIsNone(T.check_row(row, self.live(), m))
        t = w.qbt.t[f.hash]
        for change, reason in ((lambda: t.update(state="stoppedUP"), "stopped"),
                               (lambda: t["trackers"].__setitem__(1, tr("old.example", 2)), "registered again"),
                               (lambda: t["trackers"].__setitem__(1, tr("old.example", 4, "Torrent not registered with this tracker.")), "evidence changed"),
                               (lambda: os.utime(w.h(f.alias), (1, 1)), "file changed")):
            saved = copy.deepcopy(t)
            st = os.lstat(w.h(f.alias))
            change()
            self.assertEqual(T.check_row(row, self.live(), m), reason)
            w.qbt.t[f.hash] = t = saved
            os.utime(w.h(f.alias), ns=(st.st_atime_ns, st.st_mtime_ns))
        w.reg_torrent("n" * 40, DL, [{"name": f.name, "size": f.size}])
        self.assertEqual(T.check_row(row, self.live(), m), "decision changed")
        del w.qbt.t["n" * 40]
        del w.qbt.t[f.hash]
        self.assertEqual(T.check_row(row, self.live(), m), "gone")

    def test_check_row_replace_with_successor(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        out, sha = w.go()
        m = w.manifest(out)
        row = m["rows"][0]
        self.assertIsNone(T.check_row(row, self.live(), m))
        w.qbt.register(rel.infohash)
        live = self.live()
        self.assertEqual(live["torrents"][rel.infohash]["status"], "registered")
        self.assertIsNone(T.check_row(row, live, m))
        w.reg_torrent("n" * 40, DL, [{"name": f.name, "size": f.size}])
        self.assertEqual(T.check_row(row, self.live(), m), "decision changed")

    def test_check_row_line1_holders(self):
        w = self.w
        w.write(f"{DL}/P/a.mkv", b"a" * 9)
        w.write(f"{DL}/P/b.mkv", b"b" * 9)
        w.unreg_torrent("u" * 40, "P", DL, [{"name": "P/a.mkv", "size": 9, "progress": 1}, {"name": "P/b.mkv", "size": 9, "progress": 1}])
        w.reg_torrent("1" * 40, DL, [{"name": "P/a.mkv", "size": 9}, {"name": "P/b.mkv", "size": 9}])
        m = w.manifest(w.scan().kv["out"])
        row = m["rows"][0]
        self.assertEqual((row["line"], row["registered_holders"]), (1, ["1" * 40]))
        t = w.qbt.t["1" * 40]
        for change in (lambda: w.qbt.t.pop("1" * 40), lambda: t.update(state="checkingUP"), lambda: t["files"][0].update(progress=0.9)):
            saved = copy.deepcopy(t)
            change()
            self.assertEqual(T.check_row(row, self.live(), m), "decision changed")
            w.qbt.t["1" * 40] = t = saved
        del w.qbt.t["1" * 40]
        w.reg_torrent("2" * 40, DL, [{"name": "P/a.mkv", "size": 9}])
        w.reg_torrent("3" * 40, DL, [{"name": "P/b.mkv", "size": 9}])
        m = w.manifest(w.scan().kv["out"])
        row = m["rows"][0]
        self.assertEqual(row["registered_holders"], ["2" * 40, "3" * 40])
        self.assertIsNone(T.check_row(row, self.live(), m))
        for h in ("2" * 40, "3" * 40):
            saved = w.qbt.t.pop(h)
            self.assertEqual(T.check_row(row, self.live(), m), "decision changed")
            w.qbt.t[h] = saved

    def variant_world(self, mode):
        w = self.w
        f = w.tv()
        if mode == "link":
            rel = w.release(f, same=True)
        elif mode == "reuse":
            rel = w.release(f, same=True)
            client_copy(w, rel)
        else:
            rel = w.release(f)
        r = w.scan()
        out = r.kv["out"]
        m = w.manifest(out)
        v = var(m, rel.key)
        self.assertEqual(v["mode"], mode)
        return f, rel, out, m, v

    def test_check_variant_reasons(self):
        w = self.w
        f, rel, out, m, v = self.variant_world("download")
        self.assertIsNone(T.check_variant(v, self.live(), m, out))
        os.makedirs(w.h(v["root"]))
        self.assertEqual(T.check_variant(v, self.live(), m, out), "destination exists")
        os.rmdir(w.h(v["root"]))
        os.makedirs(T.host_path(v["incomplete_root"]))
        self.assertEqual(T.check_variant(v, self.live(), m, out), "destination exists")
        os.rmdir(T.host_path(v["incomplete_root"]))
        w.qbt.add("o" * 40, "o", f"{v['root']}/deeper", [{"name": "x", "size": 1, "progress": 0}], progress=0)
        self.assertEqual(T.check_variant(v, self.live(), m, out), "destination exists")
        del w.qbt.t["o" * 40]
        with mock.patch.object(T.shutil, "disk_usage", return_value=types.SimpleNamespace(free=1)):
            self.assertEqual(T.check_variant(v, self.live(), m, out), "no space")
        w.qbt.add(v["infohash"], "x", DL, [])
        self.assertEqual(T.check_variant(v, self.live(), m, out), "already in client")
        del w.qbt.t[v["infohash"]]
        w.qbt.t[f.hash]["state"] = "stoppedUP"
        self.assertEqual(T.check_variant(v, self.live(), m, out), f"row drifted:{f.hash}:stopped")
        w.qbt.t[f.hash]["state"] = "stalledUP"
        with open(os.path.join(out, v["torrent_file"]), "ab") as fh:
            fh.write(b"x")
        self.assertEqual(T.check_variant(v, self.live(), m, out), "artifact changed")

    def test_check_variant_link_source(self):
        w = self.w
        f, rel, out, m, v = self.variant_world("link")
        self.assertIsNone(T.check_variant(v, self.live(), m, out))
        os.utime(w.h(f.lib), (5, 5))
        self.assertEqual(T.check_variant(v, self.live(), m, out), "source changed")

    def test_check_variant_reuse_not_usable(self):
        w = self.w
        f, rel, out, m, v = self.variant_world("reuse")
        self.assertIsNone(T.check_variant(v, self.live(), m, out))
        t = w.qbt.t[rel.infohash]
        for change in (lambda: t.update(state="stoppedUP"), lambda: t["files"][0].update(name="renamed.mkv"),
                       lambda: t["files"][0].update(progress=0.5)):
            saved = copy.deepcopy(t)
            change()
            self.assertEqual(T.check_variant(v, self.live(), m, out), "not usable")
            w.qbt.t[rel.infohash] = t = saved

    def leftover(self, path, data=b"left", cls="only-copy"):
        w = self.w
        w.write(path, data)
        st = os.lstat(w.h(path))
        return {"path": path, "size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "nlink": st.st_nlink, "mtime_ns": st.st_mtime_ns,
                "entry": "x", "entry_key": "k", "leftover_class": cls, "origin": "existing", "freed_by": [], "survivors": [], "action": "remove", "reason": ""}

    def test_check_leftover_reasons(self):
        w = self.w
        full = {"complete": True, "paths": {}, "prefixes": {}}
        x = self.leftover(f"{DL}/a.mkv")
        self.assertIsNone(T.check_leftover(x, full, set()))
        self.assertEqual(T.check_leftover(x, dict(full, complete=False), set()), "ownership unknown")
        self.assertEqual(T.check_leftover(x, dict(full, paths={"t": [x["path"]]}), set()), "in use")
        self.assertIsNone(T.check_leftover(x, dict(full, paths={"t": [x["path"]]}), {"t"}))
        self.assertEqual(T.check_leftover(x, dict(full, prefixes={"t": DL}), set()), "in use")
        w.link(x["path"], f"{DL}/second")
        self.assertEqual(T.check_leftover(x, full, set()), "link count changed")
        y = self.leftover(f"{DL}/b.mkv", cls="linked")
        w.link(y["path"], f"{TV}/S/b.mkv")
        y["survivors"] = [f"{TV}/S/b.mkv"]
        self.assertIsNone(T.check_leftover(y, full, set()))
        os.unlink(w.h(f"{TV}/S/b.mkv"))
        self.assertEqual(T.check_leftover(y, full, set()), "last link")
        os.utime(w.h(x["path"]), (3, 3))
        self.assertEqual(T.check_leftover(x, full, set()), "file changed")
        os.unlink(w.h(x["path"]))
        self.assertEqual(T.check_leftover(x, full, set()), "gone")
        os.mkdir(w.h(x["path"]))
        self.assertEqual(T.check_leftover(x, full, set()), "not a regular file")
        outside = os.path.join(w.tmp, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "z.mkv"), "wb") as fh:
            fh.write(b"z")
        os.symlink(outside, w.h(f"{DL}/link-out"))
        st = os.lstat(os.path.join(outside, "z.mkv"))
        z = dict(x, path=f"{DL}/link-out/z.mkv", dev=st.st_dev, ino=st.st_ino, size=1, mtime_ns=st.st_mtime_ns)
        self.assertEqual(T.check_leftover(z, full, set()), "outside downloads")

    def swap_world(self, mode="download", extra=None):
        """A swap file whose successor is applied, complete and registered."""
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        if mode == "reuse":
            rel = w.release(f, same=False, group=f.group)
            client_copy(w, rel)
        else:
            rel = w.release(f)
        out, sha = w.go()
        if mode == "download":
            w.qbt.complete(rel.infohash, rel.contents)
            w.qbt.register(rel.infohash)
        m = w.manifest(out)
        return types.SimpleNamespace(f=f, g=g, rel=rel, out=out, sha=sha, m=m, u=m["unseeded"][0] if m["unseeded"][0]["path"] == f.path else m["unseeded"][1],
                                     v=var(m, rel.key))

    def check_swap(self, s):
        return T.check_swap(s.u, s.v, self.live(), s.m, T.load_progress(s.out, s.sha))

    def test_check_swap_reasons(self):
        w = self.w
        s = self.swap_world()
        self.assertIsNone(self.check_swap(s))
        sonarr = w.apps["sonarr"]
        sonarr.naming["renameEpisodes"] = True
        self.assertEqual(self.check_swap(s), "destination changed")
        sonarr.naming["renameEpisodes"] = False
        sonarr.series[1]["path"] = f"{TV}/Moved"
        self.assertEqual(self.check_swap(s), "destination changed")
        sonarr.series[1]["path"] = f"{TV}/Show"
        second = posixpath.join(s.f.folder, "second-name.mkv")              # a second library name since the listing
        w.link(s.f.lib, second)
        self.assertEqual(self.check_swap(s), "old file changed")
        os.unlink(w.h(second))
        w.write(posixpath.join(s.f.folder, "x.nfo"), b"nfo")
        self.assertEqual(self.check_swap(s), "companion files")
        os.unlink(w.h(posixpath.join(s.f.folder, "x.nfo")))
        sonarr.mm["importExtraFiles"] = True
        self.assertEqual(self.check_swap(s), "extra files")
        sonarr.mm = {"importExtraFiles": False, "extraFileExtensions": "srt,nfo"}
        self.assertEqual(self.check_swap(s), "extra files")
        sonarr.mm = {"importExtraFiles": False, "extraFileExtensions": "srt"}
        w.qbt.add("s" * 40, "stopped", s.f.folder, [{"name": s.f.name, "size": 1, "progress": 0}], state="stoppedDL", progress=0)
        self.assertEqual(self.check_swap(s), "library name in use")
        del w.qbt.t["s" * 40]
        w.reg_torrent("n" * 40, DL, [{"name": s.f.name, "size": s.f.size}])
        self.assertEqual(self.check_swap(s), "now seeded")
        del w.qbt.t["n" * 40]
        w.qbt.t[s.f.hash]["state"] = "stoppedUP"
        self.assertEqual(self.check_swap(s), f"row drifted:{s.f.hash}:stopped")
        w.qbt.t[s.f.hash]["state"] = "stalledUP"
        sonarr.efiles[s.f.efid]["id"] = 999
        sonarr.efiles[999] = sonarr.efiles.pop(s.f.efid)
        self.assertEqual(self.check_swap(s), "library changed")

    def test_check_layout_reasons(self):
        w = self.w
        s = self.swap_world()
        self.assertIsNone(T.check_layout(s.v, self.live()))
        t = w.qbt.t[s.rel.infohash]
        for change in (lambda: t.update(save_path=f"{DL}/elsewhere"), lambda: t["files"][0].update(name="other.mkv"),
                       lambda: os.unlink(w.h(s.v["files"][0]["dst"]))):
            saved = copy.deepcopy(t)
            change()
            self.assertEqual(T.check_layout(s.v, self.live()), "successor layout changed")
            w.qbt.t[s.rel.infohash] = t = saved
        v2 = dict(s.v, files=[dict(s.v["files"][0], size=1)])
        self.assertEqual(T.check_layout(v2, self.live()), "successor layout changed")
        del w.qbt.t[s.rel.infohash]
        self.assertEqual(T.check_layout(s.v, self.live()), "successor gone")

    def test_journaled_names(self):
        w = self.w
        s = self.swap_world()
        m = s.m
        g_key = s.g.key
        prog = T.load_progress(s.out, s.sha)
        self.assertEqual(T.journaled_names(m, prog, s.u["unseeded_key"]), [])
        # pretend G (ep 2) is a file of this manifest with an intent
        gu = dict(s.u, unseeded_key=g_key, path=s.g.path, library_path=s.g.lib, dev=w.ino(s.g.lib)[0], ino=w.ino(s.g.lib)[1])
        dest = posixpath.join(s.f.folder, "G.new.mkv")
        w.write(dest, b"new g")
        m2 = dict(m, unseeded=m["unseeded"] + [gu])
        prog["intent"][g_key] = {"destination": dest, "dev": w.ino(dest)[0], "ino": w.ino(dest)[1]}
        self.assertEqual(T.journaled_names(m2, prog, s.u["unseeded_key"]), sorted([s.g.lib, dest]))
        self.assertNotIn(s.u["library_path"], T.journaled_names(m2, prog, s.u["unseeded_key"]))
        self.assertEqual(T.journaled_names(m2, prog, g_key), [])                    # its own key is never in its own list
        os.unlink(w.h(s.g.lib))
        w.write(s.g.lib, b"another inode")
        self.assertEqual(T.journaled_names(m2, prog, s.u["unseeded_key"]), [dest])
        del prog["intent"][g_key]
        self.assertEqual(T.journaled_names(m2, prog, s.u["unseeded_key"]), [])
        other = fake_open_run(w, key=g_key, intent_dest=dest)                         # a file of another manifest
        self.assertEqual(T.journaled_names(m, T.load_progress(s.out, s.sha), s.u["unseeded_key"]), [])
        self.assertTrue(other)


# ================================================================ case 11
def rewrite_manifest(out, m):
    data = T._dump(m)
    with open(os.path.join(out, "manifest.json"), "wb") as fh:
        fh.write(data)
    return T._sha(data)


def nth_info(w, n, action):
    """Run action just before the n-th torrents/info call that includes trackers (a full live read)."""
    state = {"n": 0}

    def hook(path, params):
        if path == "torrents/info" and params.get("includeTrackers") and not params.get("hashes"):
            state["n"] += 1
            if state["n"] == n:
                action()
    w.qbt.on_get = hook


class Case11Apply(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def dup_on_own_link(self, h="d" * 40, reg="r" * 40, name="dup"):
        w = self.w
        w.write(f"{DL}/held/{name}.mkv", name.encode() * 4)
        w.reg_torrent(reg, DL, [{"name": f"held/{name}.mkv", "size": len(name) * 4}])
        w.link(f"{DL}/held/{name}.mkv", f"{DL}/mine/{name}.mkv")
        w.unreg_torrent(h, name, DL, [{"name": f"mine/{name}.mkv", "size": len(name) * 4, "progress": 1}])
        w.age(f"{DL}/held/{name}.mkv")
        return f"{DL}/mine/{name}.mkv"

    def test_dry_run_then_execute(self):
        w = self.w
        freed = self.dup_on_own_link()
        f = w.tv()
        rel = w.release(f, same=True)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        self.assertEqual(w.outcomes(out), {"d" * 40: "would-drop", rel.key: "would-add", f.hash: "would-defer", freed: "would-remove"})
        self.assertFalse(w.qbt.posts())
        self.assertFalse(os.path.exists(os.path.join(w.state, "execute.lock")))
        self.assertTrue(w.exists(freed))
        self.assertFalse(os.path.exists(os.path.join(out, "dropped")))
        a = w.apply(out, sha, execute=True)
        self.assertEqual(a.rc, 0, a.err + a.out)
        self.assertEqual(w.outcomes(out), {"d" * 40: "dropped", rel.key: "added", f.hash: "deferred", freed: "removed"})
        self.assertIn(f.hash, w.qbt.t)
        self.assertEqual(a.kv["pending"], "1")
        self.assertEqual(shlex.split(a.kv["finish"]), ["finish", "--out", out, "--sha256", sha, "--execute", "--wait"])
        self.assertEqual(a.kv["post_state"], "ok")
        self.assertTrue(os.path.exists(os.path.join(out, "dropped", "d" * 40 + ".torrent")))

    def split_pack(self):
        w = self.w
        w.write(f"{DL}/P/a.mkv", b"a" * 9)
        w.write(f"{DL}/P/b.mkv", b"b" * 9)
        w.unreg_torrent("u" * 40, "P", DL, [{"name": "P/a.mkv", "size": 9, "progress": 1}, {"name": "P/b.mkv", "size": 9, "progress": 1}])
        w.reg_torrent("1" * 40, DL, [{"name": "P/a.mkv", "size": 9}])
        w.reg_torrent("2" * 40, DL, [{"name": "P/b.mkv", "size": 9}])

    def test_split_coverage(self):
        w = self.w
        self.split_pack()
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        self.assertEqual(w.outcomes(out), {"u" * 40: "would-drop"})
        a = w.apply(out, sha, execute=True)
        self.assertEqual(w.outcomes(out), {"u" * 40: "dropped"})
        self.assertEqual((a.kv["pending"], "finish" in a.kv), ("0", False))
        self.assertEqual([c[2]["deleteFiles"] for c in w.qbt.posts("torrents/delete")], ["false"])

    def test_split_coverage_drift_before_the_row(self):
        for change in ("unregister 1", "unregister 2", "progress"):
            with self.subTest(change=change):
                w = self.w = World(self)
                self.split_pack()
                r = w.scan()
                out, sha = r.kv["out"], r.kv["sha256"]
                if change == "progress":
                    act = lambda: w.qbt.t["1" * 40]["files"][0].update(progress=0.4)
                else:
                    h = change[-1] * 40
                    act = lambda: w.qbt.t[h]["trackers"].__setitem__(0, tr("reg.example", 4, "Torrent has been deleted."))
                nth_info(w, 2, act)
                w.apply(out, sha, execute=True)
                self.assertEqual(w.outcomes(out), {"u" * 40: "skipped:decision changed"})
                self.assertFalse([c for c in w.qbt.calls if c[1] in ("torrents/export", "torrents/delete")])

    def test_fresh_read_between_rows(self):
        w = self.w
        self.split_pack()
        w.write(f"{DL}/c.mkv", b"c" * 9)
        w.reg_torrent("3" * 40, DL, [{"name": "c.mkv", "size": 9}])
        w.unreg_torrent("v" * 40, "c", DL, [{"name": "c.mkv", "size": 9, "progress": 1}])
        r = w.scan()
        w.qbt.calls.clear()
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        seq = [(c[1], c[2].get("hash") or c[2].get("hashes")) for c in w.qbt.calls]
        first_delete = seq.index(("torrents/delete", "u" * 40))
        second_export = seq.index(("torrents/export", "v" * 40))
        between = seq[first_delete:second_export]
        self.assertIn(("torrents/info", None), between)
        self.assertIn(("torrents/files", "3" * 40), between)

    def test_overlap_gate(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        relf = w.release(f)
        w.release(g)
        rb = w.scan()                                   # B is listed before A runs: it names X (f) too
        out_b, sha_b = rb.kv["out"], rb.kv["sha256"]
        w.clock.t += 2
        time.sleep(1.1)
        ra = w.scan()
        out_a = ra.kv["out"]
        ma = w.manifest(out_a)
        ma["rows"] = [r for r in ma["rows"] if r["hash"] == f.hash]
        ma["unseeded"] = [u for u in ma["unseeded"] if u["path"] == f.path]
        ma["variants"] = [v for v in ma["variants"] if v["key"] == relf.key]
        sha_a = rewrite_manifest(out_a, ma)
        self.assertEqual(w.apply(out_a, sha_a, execute=True).rc, 0)
        self.assertIn(f.key, T.open_files(w.manifest(out_a), T.load_progress(out_a, sha_a)))
        mb = w.manifest(out_b)
        finish_a = shlex.join(["finish", "--out", out_a, "--sha256", sha_a, "--execute"])
        for execute in (False, True):
            w.qbt.calls.clear()
            a = w.apply(out_b, sha_b, execute=execute)
            self.assertEqual(a.rc, 1)
            self.assertIn(out_a, a.err)
            self.assertIn(finish_a, a.err)
            self.assertFalse(w.qbt.posts() or [c for c in w.qbt.calls if c[1] == "torrents/export"])
        # each kind of touch, by hand-made variations of B
        claims = T.active_claims(w.state, out_b)
        for name, change in (
                ("row", lambda m: m["unseeded"].clear() or m["variants"].clear() or [r for r in m["rows"] if r["hash"] == f.hash]),
                ("file", lambda m: m["rows"].clear() or m["variants"].clear()),
                ("leftover", lambda m: m["rows"].clear() or m["unseeded"].clear() or m["variants"].clear() or m["leftovers"].append(
                    {"path": f.alias, "action": "remove"})),
                ("variant", lambda m: m["rows"].clear() or m["unseeded"].clear() or m["variants"].__setitem__(
                    slice(None), [dict(var(m, relf.key), action="replace")]))):
            m = copy.deepcopy(mb)
            kept = change(m)
            if name == "row":
                m["rows"] = kept
            m["unseeded"] = [u for u in m["unseeded"] if u["path"] == f.path] if name == "file" else m["unseeded"]
            self.assertEqual(T.claimed_by(m, claims), out_a, name)
        m = copy.deepcopy(mb)
        m["rows"] = [r for r in m["rows"] if r["hash"] == g.hash]
        m["unseeded"] = [u for u in m["unseeded"] if u["path"] == g.path]
        m["variants"] = [v for v in m["variants"] if v["key"] in m["unseeded"][0]["variant"]]
        self.assertIsNone(T.claimed_by(m, claims))
        sha2 = rewrite_manifest(out_b, m)
        a = w.apply(out_b, sha2, execute=True)
        self.assertEqual(a.rc, 0, a.err + a.out)
        # a plan made while A is open leaves X out
        p = w.scan()
        mp = w.manifest(p.kv["out"])
        self.assertNotIn(f.hash, [r["hash"] for r in mp["rows"]])
        self.assertNotIn(f.key, [u["unseeded_key"] for u in mp["unseeded"]])
        self.assertEqual((mp["not_classified"]["claimed_torrents"], mp["not_classified"]["claimed_files"]), (2, 2))   # A's X and B's g
        self.assertEqual(mp["unseeded"], [])

    def test_writer_lock(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        with open(os.path.join(w.state, "execute.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(f"4242\n/some/other/out\n")
            fh.flush()
            w.qbt.calls.clear()
            a = w.apply(r.kv["out"], r.kv["sha256"], execute=True)
            self.assertEqual(a.rc, 1)
            self.assertIn("pid=4242 out=/some/other/out", a.err)
            self.assertEqual(w.qbt.calls, [])
            self.assertEqual(w.apply(r.kv["out"], r.kv["sha256"]).rc, 0)

    def mixed(self):
        w = self.w
        f = w.tv(ep=1, torrent=False)
        g = w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        return f, g, w.release(f), w.release(g)

    def test_mixed_row_at_precheck(self):
        w = self.w
        f, g, a_rel, b_rel = self.mixed()
        r = w.scan()
        os.makedirs(w.h(b_rel.root))
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(w.outcomes(r.kv["out"]), {a_rel.key: "skipped:no row to replace", b_rel.key: "skipped:destination exists",
                                                   H: "skipped:variant not applied"})
        self.assertFalse(w.qbt.posts("torrents/add"))

    def test_mixed_row_after_precheck(self):
        w = self.w
        f, g, a_rel, b_rel = self.mixed()
        r = w.scan()
        w.qbt.add_hook = lambda t: os.makedirs(w.h(b_rel.root), exist_ok=True)
        a = w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(w.outcomes(r.kv["out"]), {a_rel.key: "added", b_rel.key: "skipped:destination exists", H: "skipped:variant not applied"})
        self.assertIn(" unused=1 ", a.out)

    def test_download_successor(self):
        w = self.w
        f = w.tv()
        rel = w.release(f)
        r = w.scan()
        a = w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(a.rc, 0, a.err)
        add = w.qbt.posts("torrents/add")[0][2]
        self.assertEqual((add["savepath"], add["contentLayout"], add["useDownloadPath"], add["downloadPath"]),
                         (rel.root, "NoSubfolder", "true", "/incomplete" + rel.root[len(DL):]))
        self.assertFalse(w.exists(rel.root))
        for hook in (lambda t: t.update(download_path="/incomplete/other"), lambda t: t["files"][0].update(name="renamed.mkv")):
            w2 = self.w = World(self)
            f = w2.tv()
            w2.release(f)
            r = w2.scan()
            w2.qbt.add_hook = hook
            a = w2.apply(r.kv["out"], r.kv["sha256"], execute=True)
            self.assertEqual(a.rc, 1)
            o = w2.outcomes(r.kv["out"])
            self.assertTrue(list(o.values())[0].startswith("failed:"))
            self.assertFalse(w2.qbt.posts("torrents/start"))
            self.assertEqual([c[2]["deleteFiles"] for c in w2.qbt.posts("torrents/delete")], ["false"])
            self.assertEqual(list(o.values())[1], "not-attempted")

    def test_reuse_successor(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, group=f.group)
        client_copy(w, rel)
        r = w.scan()
        self.assertEqual(var(w.manifest(r.kv["out"]), rel.key)["mode"], "reuse")
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(w.outcomes(r.kv["out"]), {rel.key: "reused", f.hash: "deferred"})
        self.assertFalse(w.qbt.posts("torrents/add"))
        w2 = self.w = World(self)
        f = w2.tv()
        rel = w2.release(f, group=f.group)
        client_copy(w2, rel)
        r = w2.scan()
        nth_info(w2, 2, lambda: w2.qbt.t[rel.infohash]["trackers"].__setitem__(0, tr("succ.example", 4, "Torrent has been deleted.")))
        w2.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(w2.outcomes(r.kv["out"]), {rel.key: "skipped:not usable", f.hash: "skipped:variant not applied"})

    def test_already_in_client_and_destination(self):
        w = self.w
        f = w.tv()
        rel = w.release(f)
        r = w.scan()
        w.qbt.add(rel.infohash, "x", f"{DL}/x", [{"name": "x", "size": 1, "progress": 0}], progress=0)
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(w.outcomes(r.kv["out"]), {rel.key: "skipped:already in client", f.hash: "skipped:variant not applied"})
        self.assertFalse(w.qbt.posts())
        for root in ("root", "incomplete"):
            w2 = self.w = World(self)
            f = w2.tv()
            rel = w2.release(f)
            r = w2.scan()
            os.makedirs(w2.h(rel.root) if root == "root" else T.host_path("/incomplete" + rel.root[len(DL):]))
            w2.apply(r.kv["out"], r.kv["sha256"], execute=True)
            self.assertEqual(w2.outcomes(r.kv["out"])[rel.key], "skipped:destination exists")

    def test_link_recheck_incomplete(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        r = w.scan()
        w.qbt.recheck_complete = False
        with open(w.h(f.lib), "rb") as fh:
            before = (hashlib.sha256(fh.read()).hexdigest(), os.lstat(w.h(f.lib)).st_mtime_ns)
        a = w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertEqual(a.rc, 1)
        self.assertTrue(w.outcomes(r.kv["out"])[rel.key].startswith("failed:"))
        self.assertFalse(w.qbt.posts("torrents/start"))
        self.assertEqual([(c[2]["hashes"], c[2]["deleteFiles"]) for c in w.qbt.posts("torrents/delete")], [(rel.infohash, "false")])
        self.assertFalse(w.exists(rel.root))
        self.assertIn(f.hash, w.qbt.t)
        with open(w.h(f.lib), "rb") as fh:
            self.assertEqual((hashlib.sha256(fh.read()).hexdigest(), os.lstat(w.h(f.lib)).st_mtime_ns), before)
        self.assertFalse(w.apps["sonarr"].posts or w.apps["radarr"].posts)

    def test_replace_rows_are_never_deleted(self):
        w = self.w
        f = w.tv()
        w.release(f, same=True)
        w.apply(*(lambda r: (r.kv["out"], r.kv["sha256"]))(w.scan()), execute=True)
        self.assertFalse(w.qbt.posts("torrents/delete"))
        self.assertFalse(w.apps["sonarr"].posts or w.apps["radarr"].posts)

    def test_leftover_removal_and_pruning(self):
        w = self.w
        for c in (f"{DL}/E/sub/a.mkv", f"{DL}/F/b.mkv", f"{DL}/F/keep.mkv", f"{DL}/top.mkv"):
            w.write(c, c.encode())
            w.age(c)
        w.write(f"{TV}/S/l.mkv", b"lib")
        w.link(f"{TV}/S/l.mkv", f"{DL}/linked.mkv")
        w.age(f"{DL}/linked.mkv")
        r = w.scan()
        out = r.kv["out"]
        m = w.manifest(out)
        keep_key = T.entry_key("F")
        m["leftovers"] = [x for x in m["leftovers"] if x["path"] != f"{DL}/F/keep.mkv"]
        sha = rewrite_manifest(out, m)
        os.unlink(w.h(f"{TV}/S/l.mkv"))
        a = w.apply(out, sha, execute=True)
        o = w.outcomes(out)
        self.assertEqual(o[f"{DL}/linked.mkv"], "skipped:last link")
        self.assertEqual({k: v for k, v in o.items() if v == "removed"}, {f"{DL}/E/sub/a.mkv": "removed", f"{DL}/F/b.mkv": "removed",
                                                                          f"{DL}/top.mkv": "removed"})
        self.assertTrue(w.exists(f"{DL}/F/keep.mkv"))
        self.assertFalse(w.exists(f"{DL}/E"))
        self.assertTrue(w.exists(f"{DL}/F"))
        self.assertTrue(os.path.isdir(w.h(DL)))
        rmdirs = [x["result"] for x in w.journal(out) if x["step"] == "rmdir" and x["result"] != "ok"]
        self.assertEqual(rmdirs, [f"{DL}/E/sub", f"{DL}/E"])
        self.assertEqual(a.kv["pruned_dirs"], "2")
        self.assertTrue(keep_key)

    def test_leftover_ownership_read_before_each_unlink(self):
        injections = {
            "new torrent": lambda w, p: w.qbt.add("n" * 40, "n", DL, [{"name": posixpath.basename(p), "size": 1, "progress": 1}]),
            "stopped": lambda w, p: w.qbt.add("n" * 40, "n", DL, [{"name": posixpath.basename(p), "size": 1, "progress": 1}], state="stoppedUP"),
            "old torrent lists it": lambda w, p: w.qbt.t["o" * 40]["files"].append({"name": posixpath.basename(p), "size": 1, "progress": 1}),
            "dropped row back": lambda w, p: w.qbt.add("d" * 40, "d", DL, [{"name": posixpath.basename(p), "size": 1, "progress": 1}]),
            "empty paths": lambda w, p: w.qbt.add("n" * 40, "n", "", [{"name": "x", "size": 1}], content_path="x"),
            "no content path": lambda w, p: w.qbt.add("n" * 40, "n", "/data/x", [{"name": "x", "size": 1, "progress": 0}], progress=0, content_path=""),
        }
        want = {"empty paths": "skipped:ownership unknown", "no content path": "skipped:ownership unknown"}
        for name, inject in injections.items():
            with self.subTest(name=name):
                w = self.w = World(self)
                w.write(f"{DL}/o.mkv", b"o")
                w.reg_torrent("o" * 40, DL, [{"name": "o.mkv", "size": 1}])
                first, second = f"{DL}/a1.mkv", f"{DL}/a2.mkv"
                for c in (first, second):
                    w.write(c, c.encode())
                    w.age(c)
                r = w.scan()
                done = {"x": False}

                def hook(path, params, w=w, inject=inject):
                    if path == "torrents/info" and not params.get("includeTrackers") and not w.exists(first) and not done["x"]:
                        done["x"] = True
                        inject(w, second)
                w.qbt.on_get = hook
                w.apply(r.kv["out"], r.kv["sha256"], execute=True)
                o = w.outcomes(r.kv["out"])
                self.assertEqual((o[first], o[second]), ("removed", want.get(name, "skipped:in use")))
                self.assertTrue(w.exists(second))

    def test_reads_before_every_unlink(self):
        w = self.w
        w.write(f"{DL}/o.mkv", b"o")
        w.reg_torrent("o" * 40, DL, [{"name": "o.mkv", "size": 1}])
        w.qbt.add("x" * 40, "x", "/data/other", [{"name": "x.mkv", "size": 1, "progress": 1}])
        for c in (f"{DL}/a1.mkv", f"{DL}/a2.mkv"):
            w.write(c, c.encode())
            w.age(c)
        r = w.scan()
        real_unlink = os.unlink

        def unlink(p, *a, **k):
            w.qbt.calls.append(("UNLINK", p, {}))
            return real_unlink(p, *a, **k)
        w.qbt.calls.clear()
        with mock.patch.object(T.os, "unlink", unlink):
            w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        seq = w.qbt.calls
        idx = [i for i, c in enumerate(seq) if c[0] == "UNLINK"]
        self.assertEqual(len(idx), 2)
        prev = 0
        for i in idx:
            window = seq[prev:i]
            last_info = max(j for j, c in enumerate(window) if c[1] == "torrents/info" and not c[2].get("includeTrackers"))
            after = window[last_info:]
            self.assertIn(("GET", "torrents/files", {"hash": "o" * 40}), after)
            self.assertNotIn(("GET", "torrents/files", {"hash": "x" * 40}), after)
            prev = i


# ================================================================ case 12
class journal_as:
    """Appends records to a run's journal as the tool would (each record flushed, file closed)."""
    def __init__(self, out, sha, stage="finish", mode="execute"):
        self.args = (out, stage, mode, sha)

    def rec(self, *args):
        j = T._Journal(*self.args)
        j.rec(*args)
        j.close()


def only(w, out, keep_paths):
    """Cut a scanned manifest down to the files at keep_paths (and their rows and successors); returns the new sha."""
    m = w.manifest(out)
    m["unseeded"] = [u for u in m["unseeded"] if u["path"] in keep_paths]
    rows = {h for u in m["unseeded"] for h in u["rows"]}
    m["rows"] = [r for r in m["rows"] if r["hash"] in rows]
    m["variants"] = [v for v in m["variants"] if v["key"] in {u["variant"] for u in m["unseeded"]}]
    m["leftovers"] = []
    return rewrite_manifest(out, m)


class Case12Journal(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_failure_journal(self):
        w = self.w
        for n in ("a", "b"):
            w.write(f"{DL}/{n}.mkv", n.encode() * 3)
            w.reg_torrent(n * 40, DL, [{"name": f"{n}.mkv", "size": 3}])
            w.unreg_torrent(chr(ord(n) + 2) * 40, n, DL, [{"name": f"{n}.mkv", "size": 3, "progress": 1}])
        w.write(f"{DL}/left.mkv", b"l")
        w.age(f"{DL}/left.mkv")
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        os.utime(w.h(f"{DL}/left.mkv"), (7, 7))
        d = w.apply(out, sha)
        self.assertIn("skipped leftover", d.out)
        w.age(f"{DL}/left.mkv")
        st = os.lstat(w.h(f"{DL}/left.mkv"))
        m = w.manifest(out)
        m["leftovers"][0]["mtime_ns"] = st.st_mtime_ns
        sha = rewrite_manifest(out, m)
        w.qbt.fail_delete = True
        a = w.apply(out, sha, execute=True)
        self.assertEqual(a.rc, 1)
        recs = w.journal(out)
        self.assertTrue(all({"run", "stage", "mode", "sha256", "kind", "target", "step", "result", "ts"} <= set(x) for x in recs))
        ex = [x for x in recs if x["mode"] == "execute"]
        self.assertTrue(all(x["sha256"] == sha and x["stage"] == "apply" for x in ex))
        self.assertEqual(len({x["run"] for x in ex}), 1)
        outs = [(x["target"], x["result"]) for x in ex if x["kind"] == "outcome"]
        self.assertEqual(len(outs), 3)
        self.assertTrue(outs[0][1].startswith("failed:"))
        self.assertEqual([o for _, o in outs[1:]], ["not-attempted", "not-attempted"])

    def test_load_progress_and_closes(self):
        w = self.w
        f = w.tv()
        w.release(f)
        out, sha = w.go()
        intent = {"unseeded_key": f.key, "app": "sonarr", "source": "/data/downloads/x/y.mkv", "dev": 1, "ino": 2, "destination": f.lib,
                  "kept": f.alias, "seriesId": 1, "episodeIds": [f.eid], "movieId": None, "replaces_old_name": False}
        journal_as(out, sha).rec("progress", f.key, "intent", intent)
        journal_as(out, sha, mode="dry-run").rec("progress", "other", "intent", {"x": 1})
        journal_as(out, "0" * 64).rec("progress", "third", "intent", {"x": 1})
        p = T.load_progress(out, sha)
        self.assertEqual(p["intent"], {f.key: intent})
        self.assertTrue(p["applied"])
        self.assertFalse(T.load_progress(out, "0" * 64)["applied"])
        for o in ("skipped:successor gone", "skipped:library changed", "skipped:library name in use", "failed:import:verify",
                  "failed:import:destination", "failed:import mapping"):
            self.assertTrue(T.closes(o), o)
        for o in ("pending:downloading", "pending:import running", "pending:import unresolved", "pending:rows", "pending:old name:in use", "not-attempted"):
            self.assertFalse(T.closes(o), o)

    def run_a(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        rf, rg = w.release(f), w.release(g)
        out, sha = w.go()
        return f, g, rf, rg, out, sha

    def test_open_files_single_run(self):
        w = self.w
        f, g, rf, rg, out, sha = self.run_a()
        m = w.manifest(out)
        self.assertEqual(sorted(T.open_files(m, T.load_progress(out, sha))), sorted([f.key, g.key]))
        j = journal_as(out, sha)
        j.rec("progress", f.hash, "dropped")
        j.rec("progress", f.alias, "removed")
        self.assertIn(f.key, T.open_files(m, T.load_progress(out, sha)))
        j.rec("progress", g.key, "intent", {"destination": f"{TV}/Show/Season 1/new.mkv", "dev": 0, "ino": 0})
        self.assertIn(g.key, T.open_files(m, T.load_progress(out, sha)))
        self.assertIn(f"{TV}/Show/Season 1/new.mkv", T.active_claims(w.state, None)["paths"])
        self.assertEqual(T.find_unfinished(w.state), [(out, sha)])
        j.rec("progress", f.key, "done")
        j.rec("progress", g.key, "closed", "failed:import:verify")
        self.assertEqual(T.open_files(m, T.load_progress(out, sha)), [])
        self.assertEqual(T.find_unfinished(w.state), [])

    def test_independence(self):
        w = self.w
        f, g, rf, rg, out_a, sha_a = self.run_a()
        m = w.manifest(out_a)
        before = sorted(T.open_files(m, T.load_progress(out_a, sha_a)))
        claims = T.active_claims(w.state, "/elsewhere")
        lib_names = {f.lib, g.lib}
        for x, rel in ((f, rf), (g, rg)):
            self.assertEqual(claims["rows"][x.hash], out_a)
            self.assertEqual(claims["files"][x.key], out_a)
            self.assertIn(":".join(map(str, w.ino(x.alias))), claims["inodes"])
            self.assertEqual(claims["paths"][x.alias], out_a)
            self.assertEqual(claims["infohashes"][rel.infohash], out_a)
            self.assertEqual(claims["paths"][rel.root], out_a)
            self.assertEqual(claims["paths"][rel.dst], out_a)
        self.assertTrue(lib_names <= set(claims["paths"]))
        # other run directories: planned only, applied with open files of its own
        w.clock.t += 2
        time.sleep(1.1)
        h = w.tv(ep=3)
        w.release(h)
        w.scan()
        time.sleep(1.1)
        w.go()
        self.assertEqual(sorted(T.open_files(m, T.load_progress(out_a, sha_a))), before)
        st = w.run("status")
        self.assertIn(out_a, st.out)
        dest = f"{TV}/Show/Season 1/dest.mkv"
        j = journal_as(out_a, sha_a)
        j.rec("progress", f.key, "intent", {"destination": dest, "dev": 0, "ino": 0})
        self.assertFalse(w.exists(dest))
        self.assertEqual(T.active_claims(w.state, "/elsewhere")["paths"][dest], out_a)
        j.rec("progress", f.key, "closed", "skipped:successor gone")
        claims = T.active_claims(w.state, "/elsewhere")
        self.assertNotIn(f.key, claims["files"])
        self.assertNotIn(dest, claims["paths"])
        self.assertEqual(claims["files"][g.key], out_a)


# ================================================================ case 13
class Case13Output(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_listing_files(self):
        w = self.w
        only_copies = []
        for i in range(21):
            c = f"{DL}/Entry {i}/file{i}.mkv"
            w.write(c, b"o" * (i + 1))
            w.age(c)
            only_copies.append(c)
        files = [w.tv(ep=i) for i in (1, 2, 3)]
        for f in files:
            w.release(f)
            w.release(f, weight=4, group="ALT")
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        appr = w.text(out, "approval.txt")
        for c in only_copies + [f.path for f in files]:
            self.assertIn(c, appr)
        summary = w.text(out, "summary.txt")
        for c in only_copies + [f.path for f in files]:
            self.assertNotIn(posixpath.basename(c), summary)
        tail = appr.rstrip("\n").splitlines()[-4:]
        self.assertEqual(tail[0], "this go covers:")
        self.assertEqual([shlex.split(x) for x in tail[1:]],
                         [["apply", "--out", out, "--sha256", sha, "--execute"], ["finish", "--out", out, "--sha256", sha, "--execute", "--wait"],
                          ["finish", "--out", out, "--sha256", sha, "--execute"]])
        m = w.manifest(out)
        vt = w.text(out, "variants.txt")
        for u in m["unseeded"]:
            block = vt.split(u["unseeded_key"] + " ", 1)[1].split("\n\n")[0]
            self.assertIn("app=sonarr", block)
            self.assertIn(f"search={u['search']}", block)
            for v in m["variants"]:
                if u["unseeded_key"] in v["covers"]:
                    line = [ln for ln in vt.splitlines() if v["key"] in ln][0]
                    self.assertIn(f" {v['kind']} ", line)
                    self.assertIn(" pick: ", line)
                    self.assertEqual(line.lstrip().startswith("*"), v["key"] == u["variant"])
        lt = w.text(out, "leftovers.txt")
        for x in m["leftovers"]:
            self.assertIn(x["entry_key"], lt)
        for name in ("summary.txt", "approval.txt"):
            self.assertIn("frees nothing, seeds nothing", w.text(out, name))
        self.assertIn("in work by an earlier run, left out: 0 torrents, 0 files", summary)
        self.assertIn("TV=3 movie=0", summary)
        self.assertLessEqual(len(summary.splitlines()), 30)
        keys = [ln.split("=", 1)[0] for ln in r.out.rstrip("\n").splitlines()[-9:]]
        self.assertEqual(keys, ["out", "report", "approval", "variants", "leftovers", "searches", "fetches", "replan", "sha256"])
        self.assertFalse(w.qbt.posts() or w.apps["sonarr"].posts or w.apps["radarr"].posts)
        self.assertEqual(r.kv["searches"], "1")

    def test_status(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        w.release(f)
        w.release(g)
        outs = []
        for x in (f, g):
            r = w.scan()
            sha = only(w, r.kv["out"], {x.path})
            self.assertEqual(w.apply(r.kv["out"], sha, execute=True).rc, 0)
            outs.append((r.kv["out"], sha))
            time.sleep(1.1)
        st = w.run("status")
        self.assertEqual((st.kv["running"], st.kv["unfinished"]), ("0", "2"))
        fins = [ln[len("finish="):] for ln in st.out.splitlines() if ln.startswith("finish=")]
        self.assertEqual([shlex.split(x) for x in fins], [["finish", "--out", o, "--sha256", s, "--execute"] for o, s in outs])
        with open(os.path.join(w.state, "execute.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(f"{os.getpid()}\n{outs[0][0]}\n")
            fh.flush()
            st = w.run("status")
        self.assertEqual((st.kv["running"], st.kv["out"], st.kv["pid"]), ("1", outs[0][0], str(os.getpid())))
        self.assertNotIn("finish=", st.out)

    def test_shell_lines_with_odd_out(self):
        w = self.w
        odd = os.path.join(w.tmp, "st ate'q\"x")
        os.makedirs(odd)
        with mock.patch.object(T, "STATE_DIR", odd):
            f = w.tv()
            w.release(f, group=f.group)
            nf = w.release(f, weight=5, group="NF")
            w.write(f"{DL}/Entry Name/x.mkv", b"x")
            w.age(f"{DL}/Entry Name/x.mkv")
            r = w.scan()
            out = r.kv["out"]
            self.assertIn("'", out)
            ek = w.manifest(out)["leftovers"][0]["entry_key"]
            pick = w.manifest(out)["unseeded"][0]["variant"]
            flags = ["--pick", pick, "--no-variant", "drop", "--leftovers", "only-copy", "--keep-leftover", ek]
            p = w.plan(out, *flags)
            self.assertEqual(shlex.split(p.kv["replan"]), ["plan", "--out", out, *flags])
            policy = w.manifest(out)["policy"]
            again = w.run(*shlex.split(p.kv["replan"]))
            self.assertEqual(again.rc, 0, again.err)
            self.assertEqual(w.manifest(out)["policy"], policy)
            v = w.run("variants", "--out", out, "--fetch", nf.key)
            self.assertEqual(shlex.split(v.kv["next"])[:3], ["plan", "--out", out])
            a = w.apply(out, again.kv["sha256"], execute=True)
            self.assertIn("variants_sha256", a.err)
            p = w.run(*shlex.split(v.kv["next"]))
            a = w.apply(out, p.kv["sha256"], execute=True)
            self.assertEqual(shlex.split(a.kv["finish"]), ["finish", "--out", out, "--sha256", p.kv["sha256"], "--execute", "--wait"])
            for line in (p.kv["replan"], v.kv["next"], a.kv["finish"]):
                self.assertNotIn("Entry Name", line)

    def test_first_use(self):
        w = self.w
        fresh = os.path.join(w.tmp, "new-state")
        with mock.patch.object(T, "STATE_DIR", fresh):
            out = T.new_out_dir()
        self.assertEqual(os.listdir(fresh), [os.path.basename(out)])
        self.assertEqual(os.listdir(out), [])
        for d in (fresh, out):
            self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertRegex(os.path.basename(out), r"^\d{8}T\d{6}Z$")


# ================================================================ case 14
class FinishBase(unittest.TestCase):
    allow_repost = False

    def setUp(self):
        self.w = World(self)
        self.worlds = getattr(self, "worlds", []) + [self.w]
        real_rec = T._Journal.rec
        w = self.w

        def rec(j, kind, target="", step="", result=None):
            w.events.append(("rec", kind, step, target))
            return real_rec(j, kind, target, step, result)
        real_kept = T.kept_copy

        def kept(u):
            w.events.append(("kept_copy", u["unseeded_key"]))
            return real_kept(u)
        real_unlink = os.unlink

        def unlink(p, *a, **k):
            w.events.append(("unlink", p))
            return real_unlink(p, *a, **k)
        for target, name, value in ((T._Journal, "rec", rec), (T, "kept_copy", kept), (T.os, "unlink", unlink)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    quiet_app = None               # the app a scenario's files never belong to: only stack-wide reads may reach it

    def tearDown(self):
        for w in self.worlds:
            if self.quiet_app and not getattr(self, "mixed", False):
                self.assertEqual({c[0] for c in w.apps[self.quiet_app].calls} - {"config/naming", "config/mediamanagement"}, set())
            if self.allow_repost:
                continue
            for app in ("sonarr", "radarr"):
                seen = {}
                for b in w.apps[app].posts:
                    f = b["files"][0]
                    key = tuple(f.get("episodeIds") or [f.get("movieId")])
                    seen[key] = seen.get(key, 0) + 1
                    self.assertEqual(b["name"], "ManualImport")
                self.assertTrue(all(n <= 1 for n in seen.values()), seen)

    # -- helpers
    def fresh(self):
        """A new world (fakes, mounts, event log) inside the same test."""
        FinishBase.setUp(self)
        return self.w

    def ready(self, rel):
        self.w.qbt.complete(rel.infohash, rel.contents)
        self.w.qbt.register(rel.infohash)

    def setup(self, n=1, ready=True, **kw):
        w = self.w
        fs = [w.tv(ep=ep) for ep in range(1, n + 1)]
        rels = [w.release(f, **kw) for f in fs]
        out, sha = w.go()
        if ready:
            for rel in rels:
                self.ready(rel)
        return fs, rels, out, sha

    def fin(self, out, sha, **kw):
        r = self.w.finish(out, sha, **kw)
        r.o = self.w.outcomes(out, stage="finish")
        return r

    def prog(self, out, sha):
        return T.load_progress(out, sha)

    def intent(self, f, src, dest=None, kept=None):
        st = os.lstat(self.w.h(src))
        return {"unseeded_key": f.key, "app": "sonarr", "source": src, "dev": st.st_dev, "ino": st.st_ino,
                "destination": dest or posixpath.join(f.folder, posixpath.basename(src)), "kept": kept or f.alias,
                "seriesId": f.sid, "episodeIds": [f.eid], "movieId": None, "replaces_old_name": False}

    def truncate_after(self, out, step):
        path = os.path.join(out, "apply.log")
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines(True)
        idx = max(i for i, ln in enumerate(lines) if json.loads(ln)["kind"] == "progress" and json.loads(ln)["step"] == step)
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines[:idx + 1])

    def manual_import(self, f, src, dest, keep_old=False):
        """What an import outside this run would leave: the successor's inode at dest, listed by Sonarr."""
        s = self.w.apps["sonarr"]
        self.w.link(src, dest)
        if os.path.lexists(self.w.h(f.lib)) and dest != f.lib and not keep_old:
            os.unlink(self.w.h(f.lib))
        old = s.efiles.pop(f.efid)
        s.efiles[f.efid + 5000] = dict(old, id=f.efid + 5000, path=dest)
        s.episodes[f.eid]["episodeFileId"] = f.efid + 5000

    def posts(self, app="sonarr"):
        return self.w.apps[app].posts

    def mi_calls(self, app="sonarr"):
        return [c for c in self.w.apps[app].calls if c[0] == "manualimport"]


class Case14FinishA(FinishBase):
    quiet_app = "radarr"

    def test_gates(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        self.assertIn("run apply first", w.finish(out, sha).err)
        w.apply(out, sha)
        self.assertIn("run apply first", w.finish(out, sha).err)
        self.assertEqual(w.apply(out, sha, execute=True).rc, 0)
        with open(os.path.join(w.state, "execute.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write("1\n/x\n")
            fh.flush()
            n_q, n_s = len(w.qbt.calls), len(w.apps["sonarr"].calls)
            fin = w.finish(out, sha)
            self.assertEqual(fin.rc, 1)
            self.assertIn("holds the lock", fin.err)
            self.assertEqual((len(w.qbt.calls), len(w.apps["sonarr"].calls)), (n_q, n_s))

    def test_bound_to_variants(self):
        w = self.w
        f, g = w.tv(ep=1), w.tv(ep=2)
        rf, rg = w.release(f), w.release(g)
        r = w.scan()
        client_copy(w, rg, save=rg.root)                         # g's successor is in the client before stage 1
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        out, sha = r.kv["out"], r.kv["sha256"]
        self.assertEqual(w.outcomes(out)[rg.key], "skipped:already in client")
        self.ready(rf)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("swapped", "skipped:variant not applied"))
        self.assertTrue(w.exists(g.alias) and w.exists(g.lib))
        self.assertIn(g.hash, w.qbt.t)
        self.assertEqual([c[1]["folder"] for c in self.mi_calls()], [rf.dst])

    def test_bound_to_rows(self):
        w = self.w
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        x = w.tv(ep=3)
        rf, rg, rx = w.release(f), w.release(g), w.release(x)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        w.qbt.add_hook = lambda t: t["hash"] == rf.infohash and os.makedirs(w.h(rg.root), exist_ok=True)
        w.apply(out, sha, execute=True)
        self.assertEqual(w.outcomes(out)[H], "skipped:variant not applied")
        self.assertEqual(w.outcomes(out)[x.hash], "deferred")
        self.ready(rf)
        self.ready(rx)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:row not deferred")
        self.assertNotIn(rf.dst, [c[1]["folder"] for c in self.mi_calls()])
        self.assertNotIn([f.eid], [b["files"][0]["episodeIds"] for b in self.posts()])
        self.assertTrue(w.exists(f.alias) and w.exists(f.lib) and H in w.qbt.t)
        self.assertEqual(fin.o[x.key], "swapped")

    def test_ownership(self):
        for bind in (True, False):
            with self.subTest(bind=bind):
                w = self.fresh()
                fx, fy = w.tv(ep=1), w.tv(ep=2)
                rx, ry = w.release(fx), w.release(fy)
                rb = w.scan()
                sha_b0 = only(w, rb.kv["out"], {fx.path})
                time.sleep(1.1)
                out_a, sha_a = w.go()
                a = w.apply(rb.kv["out"], sha_b0, execute=True)                       # (i)
                self.assertEqual(a.rc, 1)
                self.assertIn(out_a, a.err)
                fin = self.fin(out_a, sha_a)
                self.assertEqual((fin.o[fx.key], fin.o[fy.key]), ("pending:downloading", "pending:downloading"))
                del w.qbt.t[rx.infohash]                                               # (ii)
                fin = self.fin(out_a, sha_a)
                self.assertEqual((fin.o[fx.key], fin.o[fy.key]), ("skipped:successor gone", "pending:downloading"))
                self.assertEqual(self.prog(out_a, sha_a)["closed"], {fx.key: "skipped:successor gone"})
                self.assertIn(out_a, w.run("status").out)
                # (iii) B for X, made after X closed in A
                w.apps["sonarr"].releases[(1, 1)] = [r for r in w.apps["sonarr"].releases[(1, 1)] if r["downloadUrl"] != rx.url]
                rx2 = w.release(fx, group="SECOND")
                time.sleep(1.1)
                rb2 = w.scan()
                out_b = rb2.kv["out"]
                sha_b = only(w, out_b, {fx.path})
                if not bind:
                    os.makedirs(w.h(rx2.root))
                self.assertEqual(w.apply(out_b, sha_b, execute=True).rc, 0)
                self.assertEqual(w.outcomes(out_b)[rx2.key], "added" if bind else "skipped:destination exists")
                client_copy(w, rx, save=rx.root)                                       # A's old successor is back, complete, registered
                w.events.clear()
                fin = self.fin(out_a, sha_a)
                self.assertEqual(fin.o[fx.key], "skipped:closed:successor gone")
                # mandatory global reads (the step-1 inventory, the fresh read before Y's import) list every torrent's files;
                # no read targets X's old successor: no torrents/info?hashes= for it, and its file list is read only as part of
                # a full listing
                self.assertFalse([e for e in w.events if e[0] == "qbt" and rx.infohash in (e[2].get("hashes") or "")])
                full = sum(1 for e in w.events if e[:2] == ("qbt", "torrents/info") and e[2].get("includeTrackers") and not e[2].get("hashes"))
                reads = sum(1 for e in w.events if e[:2] == ("qbt", "torrents/files") and e[2].get("hash") == rx.infohash)
                self.assertEqual(reads, full)
                self.assertNotIn(rx.dst, [c[1]["folder"] for c in self.mi_calls()])
                self.assertFalse(self.posts())
                self.assertFalse([e for e in w.events if e[1] in ("torrents/delete", "torrents/export")])
                self.assertFalse([e for e in w.events if e[0] == "unlink" and fx.name in e[1]])
                st = w.run("status").out
                self.assertIn(out_a, st)
                self.assertEqual(out_b in st, bind)
                self.ready(ry)
                fin = self.fin(out_a, sha_a)
                self.assertEqual(fin.o[fy.key], "swapped")

    def test_closed_file_row(self):
        w = self.w
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        rf, rg = w.release(f), w.release(g)
        out, sha = w.go()
        del w.qbt.t[rf.infohash]
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[H]), ("skipped:successor gone", "skipped:file closed"))
        self.ready(rg)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H]), ("skipped:closed:successor gone", "skipped:row not dropped", "skipped:file closed"))
        self.assertIn(H, w.qbt.t)
        self.assertFalse([e for e in w.events if e[1] in ("torrents/export", "torrents/delete")])

    def test_link_successor(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        out, sha = w.go()
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("pending:not registered", "pending"))
        self.assertTrue(w.exists(f.alias) and f.hash in w.qbt.t)
        w.qbt.register(rel.infohash)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("linked", "dropped"))
        self.assertFalse(w.exists(f.alias))
        self.assertEqual(w.ino(rel.dst), w.ino(f.lib))
        self.assertEqual(fin.kv["post_state"], "ok")
        w2 = self.fresh()
        f = w2.tv()
        rel = w2.release(f, same=True)
        out, sha = w2.go()
        w2.qbt.register(rel.infohash)
        w2.reg_torrent("n" * 40, DL, [{"name": f.name, "size": f.size}])
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.hash], "skipped:decision changed")
        self.assertTrue(w2.exists(f.alias))

    def test_download_pending(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup(ready=False)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash], fin.rc), ("pending:downloading", "pending", 0))
        self.assertIn("--wait", fin.kv["finish"])
        w.qbt.complete(rel.infohash, rel.contents)
        self.assertEqual(self.fin(out, sha).o[f.key], "pending:not registered")
        w.qbt.register(rel.infohash)
        w.qbt.t[rel.infohash]["files"][0]["progress"] = 0.99
        self.assertEqual(self.fin(out, sha).o[f.key], "pending:downloading")
        self.assertFalse(self.posts())
        self.assertTrue(w.exists(f.alias) and w.exists(f.lib) and f.hash in w.qbt.t)
        w.qbt.t[rel.infohash].update(progress=0.5)
        n = len(w.qbt.posts())
        before = set(os.listdir(w.h(DL)))
        d = w.finish(out, sha, execute=False)
        self.assertEqual(d.rc, 0)
        self.assertEqual((len(w.qbt.posts()), set(os.listdir(w.h(DL)))), (n, before))

    def test_readiness_read_again(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()

        def unregister():
            w.qbt.t[rel.infohash]["trackers"] = [tr("succ.example", 4, "Torrent has been deleted.")]
        nth_info(w, 2, unregister)                       # registered in step 1's inventory, not in the fresh read before the import
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:not registered")
        self.assertFalse(self.posts())
        w.qbt.on_get = None
        w.qbt.register(rel.infohash)
        s = w.apps["sonarr"]
        s.effect = lambda body: (s.default_import(body), w.qbt.t[rel.infohash].update(trackers=[tr("succ.example", 3)]))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("pending:rows", "pending"))
        self.assertIn(f.key, self.prog(out, sha)["imported"])
        self.assertFalse(w.qbt.posts("torrents/delete"))

    def test_success_order(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        w.events.clear()
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash], fin.kv["post_state"]), ("swapped", "dropped", "ok"))
        ev = w.events

        def at(pred, start=0):
            return next(i for i in range(start, len(ev)) if pred(ev[i]))
        i1 = at(lambda e: e[0] == "sonarr" and e[1] == "manualimport" and e[2]["folder"] == rel.dst)
        i2 = at(lambda e: e[0] == "kept_copy", i1)
        i3 = at(lambda e: e[:3] == ("rec", "progress", "intent"), i2)
        i4 = at(lambda e: e[0] == "sonarr POST", i3)
        self.assertEqual(ev[i4][2]["importMode"], "copy")
        i5 = at(lambda e: e[:3] == ("rec", "progress", "command"), i4)
        i6 = at(lambda e: e[0] == "sonarr" and e[1].startswith("command/"), i5)
        i7 = at(lambda e: e[:3] == ("rec", "progress", "imported"), i6)
        i8 = at(lambda e: e[0] == "qbt" and e[1] == "torrents/info" and e[2].get("hashes") == rel.infohash, i7)
        i9 = at(lambda e: e[1] == "torrents/export", i8)
        i10 = at(lambda e: e[1] == "torrents/delete" and e[2]["deleteFiles"] == "false", i9)
        i11 = at(lambda e: e[0] == "unlink" and e[1] == w.h(f.alias), i10)
        i12 = at(lambda e: e[:3] == ("rec", "progress", "counted"), i11)
        at(lambda e: e[:3] == ("rec", "progress", "done"), i12)
        it = self.prog(out, sha)["intent"][f.key]
        self.assertEqual((it["source"], it["kept"], it["episodeIds"], it["destination"]), (rel.dst, f.alias, [f.eid], posixpath.join(f.folder, posixpath.basename(rel.dst))))
        self.assertEqual(w.ino(it["destination"]), w.ino(rel.dst))
        files_line = next(ln for ln in fin.out.splitlines() if ln.startswith("files swapped="))
        self.assertIn(f"deleted_gib={T._gib(f.size)} ", files_line)
        again = self.fin(out, sha)
        self.assertEqual((again.o[f.key], again.o[f.hash]), ("swapped", "dropped"))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(len(w.qbt.posts("torrents/delete")), 1)
        self.assertEqual(next(ln for ln in again.out.splitlines() if ln.startswith("files swapped=")), files_line)

    def test_reuse_success(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, group=f.group)
        paths = client_copy(w, rel)
        w.apps["sonarr"].mi[paths[0]] = [w.mi_item(paths[0], f)]
        out, sha = w.go()
        self.assertFalse(w.qbt.posts("torrents/add"))
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "swapped")
        self.assertEqual(self.prog(out, sha)["intent"][f.key]["source"], paths[0])

    def test_no_kept_copy(self):
        w = self.w
        for how in ("no alias", "alias deleted", "alias is a symlink"):
            with self.subTest(how=how):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                m = w.manifest(out)
                u = m["unseeded"][0]
                extra = f"{DL}/extra/{f.name}"                       # hand-made: the one alias is a separate download name
                w.link(f.lib, extra)
                u["aliases"] = [] if how == "no alias" else [extra]
                if how == "alias deleted":
                    os.unlink(w.h(extra))
                elif how == "alias is a symlink":
                    os.unlink(w.h(extra))
                    os.symlink(w.h(f.lib), w.h(extra))
                st = os.lstat(w.h(f.lib))
                u.update(path=f.lib, nlink=st.st_nlink)              # hand-made: the old file is listed at its library name
                sha2 = rewrite_manifest(out, m)
                jr = [json.loads(x) for x in w.text(out, "apply.log").splitlines()]
                with open(os.path.join(out, "apply.log"), "a") as fh:
                    for x in jr:
                        if x["mode"] == "execute":
                            fh.write(json.dumps(dict(x, sha256=sha2)) + "\n")
                fin = self.fin(out, sha2)
                self.assertEqual(fin.o[f.key], "skipped:no kept copy")
                self.assertFalse(self.posts() or self.prog(out, sha2)["intent"])
                self.assertTrue(w.exists(f.lib))

    def test_library_name_in_use(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        w.qbt.add("s" * 40, "s", f.folder, [{"name": f.name, "size": 1, "progress": 0}], state="stoppedDL", progress=0)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:library name in use")
        self.assertFalse(self.posts() or self.prog(out, sha)["intent"])
        w = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        dest = posixpath.join(f.folder, posixpath.basename(rel.dst))
        w.qbt.add("s" * 40, "s", f.folder, [{"name": posixpath.basename(dest), "size": 1, "progress": 0}], state="stoppedDL", progress=0)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:library name in use")
        self.assertFalse(self.posts() or w.exists(dest))
        w = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.keep_old_name = True
        s.effect = lambda body: (s.default_import(body), w.qbt.add("s" * 40, "s", f.folder, [{"name": f.name, "size": 1, "progress": 0}],
                                                                   state="stoppedDL", progress=0))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("pending:old name:in use", 0))
        self.assertTrue(w.exists(f.lib))
        self.assertIn(f.key, T.open_files(w.manifest(out), self.prog(out, sha)))

    def same_name_pair(self):
        w = self.w
        f, g = w.tv(ep=1), w.tv(ep=2)
        ra = w.release(f, single=False, name="Rel.A", files=[("Episode.mkv", b"a" * 70)])
        rb = w.release(g, single=False, name="Rel.B", files=[("Episode.mkv", b"b" * 70)])
        w.apps["sonarr"].mi[ra.dst] = [w.mi_item(ra.dst, f)]
        w.apps["sonarr"].mi[rb.dst] = [w.mi_item(rb.dst, g)]
        out, sha = w.go()
        self.ready(ra)
        self.ready(rb)
        return f, g, ra, rb, out, sha

    def test_destination_held_by_another_import(self):
        w = self.w
        f, g, ra, rb, out, sha = self.same_name_pair()
        w.apps["sonarr"].post_status = "queued"
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("pending:import running", "skipped:library name in use"))
        self.assertEqual(len(self.posts()), 1)
        self.assertNotIn(g.key, self.prog(out, sha)["intent"])
        self.assertIn(g.key, self.prog(out, sha)["closed"])
        self.assertFalse(w.exists(posixpath.join(f.folder, "Episode.mkv")))
        # A unresolved, no command listed
        w = self.fresh()
        f, g, ra, rb, out, sha = self.same_name_pair()
        journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, ra.dst))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("pending:import unresolved", "skipped:library name in use"))
        self.assertFalse(self.posts())
        # A belongs to an earlier run; B to a new manifest
        w = self.fresh()
        f, g = w.tv(ep=1), w.tv(ep=2)
        ra = w.release(f, single=False, name="Rel.A", files=[("Episode.mkv", b"a" * 70)])
        rb = w.release(g, single=False, name="Rel.B", files=[("Episode.mkv", b"b" * 70)])
        w.apps["sonarr"].mi[rb.dst] = [w.mi_item(rb.dst, g)]
        r1 = w.scan()
        sha1 = only(w, r1.kv["out"], {f.path})
        w.apply(r1.kv["out"], sha1, execute=True)
        self.ready(ra)
        journal_as(r1.kv["out"], sha1).rec("progress", f.key, "intent", self.intent(f, ra.dst))
        time.sleep(1.1)
        r2 = w.scan()
        out2 = r2.kv["out"]
        sha2 = only(w, out2, {g.path})
        w.apply(out2, sha2, execute=True)
        self.ready(rb)
        order = []
        real_claims = T.active_claims
        with mock.patch.object(T, "active_claims", lambda *a: (order.append("claims"), real_claims(*a))[1]):
            fin = self.fin(out2, sha2)
        self.assertEqual(fin.o[g.key], "skipped:library name in use")
        self.assertFalse(self.posts())
        # A's file already at the destination
        w = self.fresh()
        f, g, ra, rb, out, sha = self.same_name_pair()
        w.apps["sonarr"].poll_script = []
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("swapped", "skipped:library destination exists"))
        # A closed after its command failed, nothing at the path -> B is posted
        w = self.fresh()
        f, g, ra, rb, out, sha = self.same_name_pair()
        w.apps["sonarr"].post_status = "failed"
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "failed:import:failed")
        w.apps["sonarr"].post_status = "completed"
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[g.key], "swapped")
        self.assertEqual(len(self.posts()), 2)
        # different destinations, A still queued -> both posted once
        w = self.fresh()
        (f, g), (ra, rb), out, sha = self.setup(n=2)
        w.apps["sonarr"].post_status = "queued"
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("pending:import running", "pending:import running"))
        self.assertEqual(len(self.posts()), 2)

    def test_old_file_own_name(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, name=f.name, group=f.group)
        paths = client_copy(w, rel)
        w.apps["sonarr"].mi[paths[0]] = [w.mi_item(paths[0], f)]
        out, sha = w.go()
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.kv["post_state"]), ("swapped", "ok"))
        it = self.prog(out, sha)["intent"][f.key]
        self.assertEqual((it["destination"], it["replaces_old_name"]), (f.lib, True))
        self.assertEqual(w.ino(f.lib), w.ino(paths[0]))
        self.assertFalse(w.exists(f.alias))
        w = self.fresh()
        f = w.tv()
        rel = w.release(f, name=f.name, group=f.group)
        paths = client_copy(w, rel)
        w.apps["sonarr"].mi[paths[0]] = [w.mi_item(paths[0], f)]
        out, sha = w.go()
        replace_library_name(w, f, b"third inode")
        self.assertEqual(self.fin(out, sha).o[f.key], "skipped:library changed")
        self.assertFalse(self.posts())

    def test_unrelated_occupant(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2, torrent=False)
        rel = w.release(f, name=g.name)                               # the successor's file has another episode's library name
        out, sha = w.go()
        self.ready(rel)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:library destination exists")
        self.assertFalse(self.posts() or self.prog(out, sha)["intent"])
        self.assertTrue(w.exists(g.lib))

    def test_layout_bound(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        w.qbt.t[rel.infohash]["files"][0]["name"] = "renamed.mkv"
        self.assertEqual(self.fin(out, sha).o[f.key], "skipped:successor layout changed")
        self.assertFalse(self.mi_calls() or self.posts())
        w = self.fresh()
        f = w.tv()
        rel = w.release(f, group=f.group)
        paths = client_copy(w, rel)
        out, sha = w.go()
        os.utime(w.h(paths[0]), (9, 9))
        self.assertEqual(self.fin(out, sha).o[f.key], "skipped:successor layout changed")
        w = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        foreign = posixpath.join(rel.root, "Foreign.S01E01.mkv")
        w.write(foreign, b"foreign")
        w.apps["sonarr"].mi[foreign] = [w.mi_item(foreign, f)]
        self.assertEqual(self.fin(out, sha).o[f.key], "swapped")
        self.assertEqual([c[1]["folder"] for c in self.mi_calls()], [rel.dst])
        self.assertEqual(self.posts()[0]["files"][0]["path"], rel.dst)

    def test_bounded_import(self):
        def world(**kw):
            self.fresh()
            return self.setup(**kw)
        cases = []
        (f,), (rel,), out, sha = world()
        self.w.apps["sonarr"].mi[rel.dst] = []
        cases.append((f, out, sha, "failed:import mapping"))
        for case, (f, out, sha, want) in enumerate(cases):
            fin = self.fin(out, sha)
            self.assertEqual(fin.o[f.key], want)
        w = self.fresh()
        f = w.tv()
        rel = w.release(f, single=False, name="Rel.Two", files=[("ep.mkv", b"e" * 70), ("sample.mkv", b"s" * 20)])
        for rel_path in ("ep.mkv", "sample.mkv"):
            dst = f"{rel.root}/{rel_path}"
            w.apps["sonarr"].mi[dst] = [w.mi_item(dst, f)]
        out, sha = w.go()
        self.ready(rel)
        self.assertEqual(self.fin(out, sha).o[f.key], "failed:import mapping")
        self.assertFalse(self.posts() or self.prog(out, sha)["intent"])
        changes = {
            "library changed": lambda w, f, rel: replace_library_name(w, f, b"x" * f.size),
            "destination changed": lambda w, f, rel: w.apps["sonarr"].naming.update(seasonFolderFormat="Season {season:00}"),
            "destination changed ": lambda w, f, rel: w.apps["sonarr"].series[1].update(path=f"{TV}/Elsewhere"),
            "now seeded": lambda w, f, rel: w.reg_torrent("n" * 40, DL, [{"name": f.name, "size": f.size}]),
            "old file changed": lambda w, f, rel: os.utime(w.h(f.alias), (4, 4)),
            "old file changed ": lambda w, f, rel: w.link(f.lib, posixpath.join(f.folder, "second.mkv")),
            "companion files": lambda w, f, rel: w.write(posixpath.join(f.folder, f.name[:-4] + ".en.srt"), b"sub"),
            "extra files": lambda w, f, rel: w.apps["sonarr"].mm.update(importExtraFiles=True),
        }
        for want, change in changes.items():
            with self.subTest(want=want):
                (f,), (rel,), out, sha = world()
                change(self.w, f, rel)
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], "skipped:" + want.strip())
                self.assertFalse(self.posts() or self.prog(out, sha)["intent"])
                self.assertIn(f.hash, self.w.qbt.t)
                if want == "companion files":
                    self.assertTrue(self.w.exists(posixpath.join(f.folder, f.name[:-4] + ".en.srt")))


class Case14FinishB(FinishBase):
    quiet_app = "radarr"

    def test_queued_one_pass_then_completed(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc, fin.kv["pending"]), ("pending:import running", 0, "1"))
        cid = self.prog(out, sha)["command"][f.key]
        self.assertIn(cid, s.commands)
        self.assertTrue(w.clock.t > 0 and sum(w.clock.sleeps) <= T.COMMAND_WAIT_S)
        with open(os.path.join(w.state, "execute.lock"), "w") as fh:     # another process can take the lock now
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:import running")
        self.assertEqual(len(s.posts), 1)
        self.assertIn(("command/%d" % cid, {}), s.calls)
        s.complete(cid)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("swapped", "dropped"))
        w2 = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        w2.apps["sonarr"].post_status = "queued"
        fin = self.fin(out, sha, wait=True, hours=0.2)
        self.assertEqual((fin.o[f.key], fin.rc), ("pending:import running", 0))
        self.assertEqual(len(w2.apps["sonarr"].posts), 1)
        self.assertIn("--wait", fin.kv["finish"])
        with open(os.path.join(w2.state, "execute.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_wrong_destination_same_run(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        w.apps["sonarr"].dest_override = posixpath.join(f.folder, "Elsewhere.mkv")
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("failed:import:destination", 1))
        p = self.prog(out, sha)
        self.assertNotIn(f.key, p["imported"])
        self.assertTrue([x for x in w.journal(out) if x["kind"] == "verify" and x["target"] == f.key])
        self.assertIn(f.hash, w.qbt.t)
        self.assertTrue(w.exists(f.alias))

    def test_wrong_destination_interrupted(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        self.fin(out, sha)
        self.truncate_after(out, "command")
        s.dest_override = posixpath.join(f.folder, "Elsewhere.mkv")
        s.complete(self.prog(out, sha)["command"][f.key])
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "failed:import:destination")
        self.assertEqual(len(s.posts), 1)
        self.assertNotIn(f.key, self.prog(out, sha)["imported"])
        self.assertFalse(w.qbt.posts("torrents/delete"))
        self.assertTrue(w.exists(f.alias) and f.hash in w.qbt.t)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:closed:failed:import:destination")
        self.assertEqual(w.run("status").kv["unfinished"], "0")

    def test_failure_after_library_changed(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.fail_after_effect = True
        s.post_status = "started"
        s.effect = lambda body: os.unlink(w.h(f.lib))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("failed:import:failed", 1))
        v = [x for x in w.journal(out) if x["kind"] == "verify" and x["target"] == f.key][0]["result"]
        self.assertEqual((v["library_path"], v["library_inode"], v["kept"]), (f.lib, None, f.alias))
        self.assertIsNotNone(v["kept_inode"])
        self.assertIn(f"old file kept at {f.alias}", fin.out)
        self.assertTrue(w.exists(f.alias) and f.hash in w.qbt.t)
        w = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.fail_after_effect = True
        s.post_status = "started"
        s.effect = lambda body: (os.unlink(w.h(f.lib)), os.unlink(w.h(f.alias)))
        fin = self.fin(out, sha)
        self.assertIn(f"old file not found at {f.alias}", fin.out)
        self.assertNotIn("old file kept", fin.out)
        w = self.fresh()
        (f,), (rel,), out, sha = self.setup()
        w.apps["sonarr"].move = True
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "failed:import moved the file")
        self.assertTrue(w.exists(rel.dst))

    def test_intent_only(self):
        w = self.w
        (f, g), (rf, rg), out, sha = self.setup(n=2)
        journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rf.dst))
        first = self.fin(out, sha)
        self.assertEqual((first.o[f.key], first.o[g.key], first.rc), ("pending:import unresolved", "swapped", 0))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
        self.assertEqual([b["files"][0]["episodeIds"] for b in self.posts()], [[g.eid]])
        self.assertIn(f.key, T.active_claims(w.state, None)["files"])
        s = w.apps["sonarr"]
        s.list_extra = [{"id": 1, "name": "ManualImport", "status": "started", "body": {"files": [{"path": rf.dst}]}}]
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:import running")
        self.assertNotIn(f.key, self.prog(out, sha)["command"])
        s.list_extra[0]["status"] = "completed"
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:import unresolved")
        self.manual_import(f, rf.dst, posixpath.join(f.folder, posixpath.basename(rf.dst)))
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "swapped")
        self.assertEqual(len(self.posts()), 1)

    def test_source_path_is_not_a_command_id(self):
        for order in ("old first", "new first"):
            with self.subTest(order=order):
                w = self.fresh()
                (f,), (rf,), out, sha = self.setup()
                journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rf.dst))
                old = {"id": 1, "name": "ManualImport", "status": "failed", "body": {"files": [{"path": rf.dst}]}}
                new = {"id": 2, "name": "ManualImport", "status": "queued", "body": {"files": [{"path": rf.dst}]}}
                w.apps["sonarr"].list_extra = [old, new] if order == "old first" else [new, old]
                fin = self.fin(out, sha)
                p = self.prog(out, sha)
                self.assertEqual(fin.o[f.key], "pending:import running")
                self.assertEqual((p["command"], p["closed"]), ({}, {}))
                self.assertFalse(self.posts() or w.qbt.posts("torrents/delete"))
                self.assertIn(f.key, T.active_claims(w.state, None)["files"])
                w.apps["sonarr"].list_extra = [old]
                self.assertEqual(self.fin(out, sha).o[f.key], "pending:import unresolved")
                elsewhere = posixpath.join(f.folder, "Elsewhere.mkv")
                self.manual_import(f, rf.dst, elsewhere)
                self.assertEqual(self.fin(out, sha).o[f.key], "pending:import unresolved")
                self.assertEqual(self.prog(out, sha)["closed"], {})
                os.unlink(w.h(elsewhere))
                s = w.apps["sonarr"]
                rec = next(e for e in s.efiles.values() if e["path"] == elsewhere)
                rec["path"] = posixpath.join(f.folder, posixpath.basename(rf.dst))
                w.link(rf.dst, rec["path"])
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], "swapped")

    def test_command_running_interrupted(self):
        for status in ("started", "failed", "unknown"):
            with self.subTest(status=status):
                w = self.fresh()
                (f,), (rf,), out, sha = self.setup()
                s = w.apps["sonarr"]
                s.post_status = "queued"
                self.fin(out, sha)
                self.truncate_after(out, "command")
                cid = self.prog(out, sha)["command"][f.key]
                if status == "started":
                    s.poll_script = ["started", "completed"]
                    fin = self.fin(out, sha)
                    self.assertEqual(fin.o[f.key], "swapped")
                elif status == "failed":
                    s.commands[cid]["status"] = "failed"
                    fin = self.fin(out, sha)
                    self.assertEqual(fin.o[f.key], "failed:import:failed")
                    self.assertIn(f.key, self.prog(out, sha)["closed"])
                else:
                    del s.commands[cid]
                    self.assertEqual(self.fin(out, sha).o[f.key], "pending:import unresolved")
                self.assertEqual(len(s.posts), 1)

    def test_queued_import_and_vanished_torrent(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        self.fin(out, sha)
        del w.qbt.t[rf.infohash]
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:import running")
        self.assertEqual(self.prog(out, sha)["closed"], {})
        self.assertIn(f.key, T.active_claims(w.state, None)["files"])
        s.complete(self.prog(out, sha)["command"][f.key])
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "skipped:successor gone")
        self.assertIn(f.key, self.prog(out, sha)["imported"])
        self.assertTrue(f.hash in w.qbt.t and w.exists(f.alias))
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup()
        journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rf.dst))
        del w.qbt.t[rf.infohash]
        for _ in range(2):
            self.assertEqual(self.fin(out, sha).o[f.key], "pending:import unresolved")
        self.assertIn(f.key, T.active_claims(w.state, None)["files"])
        self.assertFalse(self.posts())

    def test_command_completes_during_the_pass(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "started"
        s.poll_script = ["started", "completed"]
        self.assertEqual(self.fin(out, sha).o[f.key], "swapped")
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "started"
        s.poll_script = ["started", "completed"]
        s.effect = lambda body: None
        self.assertEqual(self.fin(out, sha).o[f.key], "failed:import:verify")

    def test_destination_shows_before_the_command_ends(self):
        for where in ("right", "wrong", "right, torrent gone"):
            with self.subTest(where=where):
                w = self.fresh()
                (f,), (rf,), out, sha = self.setup()
                s = w.apps["sonarr"]
                s.post_status = "started"
                s.effect_at_post = True
                if where == "wrong":
                    s.dest_override = posixpath.join(f.folder, "Elsewhere.mkv")
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], "pending:import running")
                if where == "right, torrent gone":
                    del w.qbt.t[rf.infohash]
                fin = self.fin(out, sha)
                p = self.prog(out, sha)
                self.assertEqual((fin.o[f.key], p["imported"], p["closed"]), ("pending:import running", [], {}))
                self.assertFalse(w.qbt.posts("torrents/delete"))
                self.assertTrue(w.exists(f.alias))
                self.assertIn(f.key, T.active_claims(w.state, None)["files"])
                s.commands[p["command"][f.key]]["status"] = "completed"
                want = {"right": "swapped", "wrong": "failed:import:destination", "right, torrent gone": "skipped:successor gone"}[where]
                self.assertEqual(self.fin(out, sha).o[f.key], want)
                self.assertEqual(len(s.posts), 1)

    def test_interrupted_after_completed(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        self.fin(out, sha)
        self.truncate_after(out, "command")
        s.complete(self.prog(out, sha)["command"][f.key])
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("swapped", "dropped"))
        self.assertEqual((len(s.posts), self.prog(out, sha)["counted"]), (1, [f.key]))
        self.assertFalse(w.exists(f.alias))
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup()
        self.manual_import(f, rf.dst, posixpath.join(f.folder, posixpath.basename(rf.dst)), keep_old=True)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("skipped:library changed", "skipped:file closed"))
        self.assertTrue(w.exists(f.alias) and f.hash in w.qbt.t)

    def test_row_with_two_files_in_separate_runs(self):
        w = self.w
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        rf, rg = w.release(f), w.release(g)
        out, sha = w.go()
        self.ready(rf)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H]), ("pending:rows", "pending:downloading", "pending"))
        self.assertTrue(w.exists(f.alias))
        self.assertEqual(w.ino(posixpath.join(f.folder, posixpath.basename(rf.dst))), w.ino(rf.dst))
        self.ready(rg)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H]), ("swapped", "swapped", "dropped"))
        self.assertEqual(len(w.qbt.posts("torrents/delete")), 1)
        self.assertFalse(w.exists(f.alias) or w.exists(g.alias))

    def test_alias_reserved_at_clean(self):
        w = self.w
        (f, g), (rf, rg), out, sha = self.setup(n=2)
        w.qbt.on_post = lambda path, fields: path == "torrents/delete" and fields["hashes"] == f.hash and w.qbt.add(
            "z" * 40, "z", DL, [{"name": f.name, "size": 1, "progress": 1}], state="stoppedUP")
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash], fin.o[g.key], fin.rc), ("pending:old name:in use", "dropped", "swapped", 0))
        self.assertTrue(w.exists(f.alias))
        self.assertNotIn(f.key, self.prog(out, sha)["done"])
        self.assertEqual(T.find_unfinished(w.state), [(out, sha)])

    def test_two_run_directories(self):
        w = self.w
        x, y = w.tv(ep=1), w.tv(ep=2)
        z = w.tv(ep=3)
        rx, ry, rz = w.release(x), w.release(y), w.release(z)
        r1 = w.scan()
        sha1 = only(w, r1.kv["out"], {x.path})
        w.apply(r1.kv["out"], sha1, execute=True)
        self.ready(rx)
        journal_as(r1.kv["out"], sha1).rec("progress", x.key, "intent", self.intent(x, rx.dst))
        time.sleep(1.1)
        r2 = w.scan()
        sha2 = only(w, r2.kv["out"], {y.path})
        w.apply(r2.kv["out"], sha2, execute=True)
        self.ready(ry)
        st = w.run("status")
        fins = [ln for ln in st.out.splitlines() if ln.startswith("finish=")]
        self.assertEqual(len(fins), 2)
        self.assertIn(r1.kv["out"], fins[0])
        a = w.run(*shlex.split(fins[0][len("finish="):]))
        self.assertEqual(a.rc, 0)
        self.assertFalse(self.posts())
        b = w.run(*shlex.split(fins[1][len("finish="):]))
        self.assertEqual(w.outcomes(r2.kv["out"], stage="finish")[y.key], "swapped")
        time.sleep(1.1)
        p = w.scan()
        m = w.manifest(p.kv["out"])
        self.assertNotIn(x.key, [u["unseeded_key"] for u in m["unseeded"]])
        self.assertIn(z.key, [u["unseeded_key"] for u in m["unseeded"]])
        self.assertEqual(m["not_classified"]["claimed_files"], 1)
        self.assertEqual(w.apply(p.kv["out"], p.kv["sha256"], execute=True).rc, 0)
        self.assertTrue(b)

    def test_confirmed_bytes(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        os.makedirs(os.path.join(w.cinema, "elsewhere"))
        w.qbt.on_post = lambda path, fields: path == "torrents/delete" and os.link(w.h(f.alias), os.path.join(w.cinema, "elsewhere", "late"))
        fin = self.fin(out, sha)
        line = next(ln for ln in fin.out.splitlines() if ln.startswith("files swapped="))
        self.assertIn("deleted_gib=0.0 ", line)
        self.assertIn(f"unresolved_gib={T._gib(f.size)}", line)
        self.assertEqual(self.prog(out, sha)["counted"], [])
        self.assertFalse(w.exists(f.alias))
        w = self.fresh()
        f = w.tv()
        rf = w.release(f)
        os.makedirs(os.path.join(w.cinema, "elsewhere"))
        os.link(w.h(f.alias), os.path.join(w.cinema, "elsewhere", "hidden"))
        out, sha = w.go()
        self.assertTrue(w.manifest(out)["unseeded"][0]["aliases_unresolved"])
        self.ready(rf)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], self.prog(out, sha)["counted"]), ("swapped", []))
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup()
        os.makedirs(os.path.join(w.cinema, "elsewhere"))
        os.link(w.h(f.alias), os.path.join(w.cinema, "elsewhere", "early"))
        self.assertEqual(self.fin(out, sha).o[f.key], "skipped:old file changed")
        self.assertFalse(self.posts())

    def test_old_library_name_survives(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        w.apps["sonarr"].keep_old_name = True
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "swapped")
        self.assertFalse(w.exists(f.lib))
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup()
        s = w.apps["sonarr"]

        def still_listed(body):
            dest = posixpath.join(f.folder, posixpath.basename(rf.dst))
            w.link(rf.dst, dest)
            s.efiles[999] = dict(s.efiles[f.efid], id=999, path=dest)
            s.episodes[f.eid + 1] = dict(s.episodes[f.eid], id=f.eid + 1, episodeFileId=999)
        s.effect = still_listed
        s.episodes[f.eid]["episodeFileId"] = f.efid
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "failed:import:verify")
        self.assertTrue(w.exists(f.lib))

    def retained_pair(self, ready_b=True):
        w = self.w
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        ra, rb = w.release(f), w.release(g)
        out, sha = w.go()
        self.ready(ra)
        if ready_b:
            self.ready(rb)
        w.apps["sonarr"].keep_old_name = True
        return f, g, ra, rb, out, sha

    def test_retained_old_name_one_pass(self):
        w = self.w
        f, g, ra, rb, out, sha = self.retained_pair()
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H], fin.kv["post_state"]), ("swapped", "swapped", "dropped", "ok"))
        self.assertEqual(len(self.posts()), 2)
        self.assertFalse(w.exists(f.lib) or w.exists(g.lib) or w.exists(f.alias) or w.exists(g.alias))

    def test_retained_old_name_two_passes(self):
        w = self.w
        f, g, ra, rb, out, sha = self.retained_pair(ready_b=False)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("pending:rows", "pending:downloading"))
        self.ready(rb)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H], fin.kv["post_state"]), ("swapped", "swapped", "dropped", "ok"))

    def test_retained_while_command_runs(self):
        w = self.w
        f, g, ra, rb, out, sha = self.retained_pair()
        s = w.apps["sonarr"]
        s.keep_old_name = False
        first = {"n": 0}

        def effect(body):                       # A's new file is on disk before Sonarr lists it; its command stays started
            first["n"] += 1
            src = body["files"][0]["path"]
            if first["n"] == 1:
                w.link(src, posixpath.join(f.folder, posixpath.basename(src)))
            else:
                s.default_import(body)
        s.effect = effect
        s.post_status = "started"
        s.effect_at_post = True
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("pending:import running", "pending:import running"))
        self.assertEqual(len(s.posts), 2)

    def test_retained_variations(self):
        def nfo(w, f, g, rb):
            w.write(posixpath.join(f.folder, "x.nfo"), b"nfo")
        def mkv(w, f, g, rb):
            w.write(posixpath.join(f.folder, "unlisted.mkv"), b"mkv")
        def other_inode(w, f, g, rb):
            os.unlink(w.h(f.lib))
            w.write(f.lib, b"another")
        for change in (nfo, mkv, other_inode):
            with self.subTest(change=change.__name__):
                w = self.fresh()
                f, g, ra, rb, out, sha = self.retained_pair()
                s = w.apps["sonarr"]
                s.effect = lambda body, s=s, w=w, f=f, g=g, rb=rb, change=change: (s.default_import(body), change(w, f, g, rb)) \
                    if body["files"][0]["episodeIds"] == [f.eid] else s.default_import(body)
                fin = self.fin(out, sha)
                self.assertEqual((fin.o[f.key], fin.o[g.key], fin.o[H]), ("skipped:row not dropped", "skipped:companion files", "skipped:file closed"))
                self.assertEqual(len(s.posts), 1)
                self.assertNotIn(g.key, self.prog(out, sha)["intent"])
        w = self.fresh()
        f, g, ra, rb, out, sha = self.retained_pair()
        s = w.apps["sonarr"]
        dest_b = posixpath.join(g.folder, posixpath.basename(rb.dst))
        s.effect = lambda body: (s.default_import(body), w.qbt.add("s" * 40, "s", g.folder, [{"name": posixpath.basename(dest_b), "size": 1, "progress": 0}],
                                                                   state="stoppedDL", progress=0)) if body["files"][0]["episodeIds"] == [f.eid] else None
        self.assertEqual(self.fin(out, sha).o[g.key], "skipped:library name in use")

    def test_wait_with_fake_clock(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup(ready=False)
        state = {"n": 0}

        def hook(path, params):
            if path == "torrents/info" and params.get("includeTrackers") and not params.get("hashes"):
                state["n"] += 1
                if state["n"] == 3:
                    self.ready(rf)
        w.qbt.on_get = hook
        fin = self.fin(out, sha, wait=True)
        self.assertEqual((fin.o[f.key], fin.o[f.hash], fin.rc), ("swapped", "dropped", 0))
        runs = {x["run"] for x in w.journal(out) if x["stage"] == "finish"}
        self.assertEqual(len(runs), 1)
        self.assertEqual(len([x for x in w.journal(out) if x["kind"] == "outcome" and x["stage"] == "finish"]), 2)
        self.assertEqual(w.clock.sleeps[:2], [T.FINISH_POLL_S, T.FINISH_POLL_S])
        w = self.fresh()
        (f,), (rf,), out, sha = self.setup(ready=False)
        fin = self.fin(out, sha, wait=True, hours=0.5)
        self.assertEqual((fin.rc, fin.o[f.key], fin.kv["pending"]), (0, "pending:downloading", "1"))
        self.assertIn(" pending=1 ", next(ln for ln in fin.out.splitlines() if ln.startswith("rows ")))   # the row's own count
        self.assertIn("--wait", fin.kv["finish"])

    def test_wait_with_an_unresolved_import(self):
        w = self.w
        (f,), (rf,), out, sha = self.setup()
        journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rf.dst))
        fin = self.fin(out, sha, wait=True)
        self.assertEqual((fin.rc, fin.o[f.key], fin.o[f.hash]), (0, "pending:import unresolved", "pending"))
        self.assertEqual(w.clock.sleeps, [])
        self.assertIn(f.key, T.active_claims(w.state, None)["files"])
        with open(os.path.join(w.state, "execute.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        w = self.fresh()
        (f, g), (rf, rg), out, sha = self.setup(n=2)
        journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rf.dst))
        w.qbt.t[rg.infohash].update(progress=0.5)
        w.qbt.t[rg.infohash]["files"][0]["progress"] = 0.5
        state = {"n": 0}

        def hook(path, params):
            if path == "torrents/info" and params.get("includeTrackers") and not params.get("hashes"):
                state["n"] += 1
                if state["n"] == 2:
                    self.ready(rg)
        w.qbt.on_get = hook
        fin = self.fin(out, sha, wait=True)
        self.assertEqual((fin.o[f.key], fin.o[f.hash], fin.o[g.key]), ("pending:import unresolved", "pending", "swapped"))
        self.assertEqual(w.clock.sleeps, [T.FINISH_POLL_S])


class Case14OnlySonarr(unittest.TestCase):
    """Case 14's frame: in a TV-only finish, Radarr is asked nothing but the stack-wide reads of preflight and the snapshot."""
    def test_radarr_untouched_by_tv_scenarios(self):
        w = World(self)
        f = w.tv()
        rel = w.release(f)
        out, sha = w.go()
        w.qbt.complete(rel.infohash, rel.contents)
        w.qbt.register(rel.infohash)
        self.assertEqual(w.finish(out, sha).rc, 0)
        self.assertEqual({c[0] for c in w.apps["radarr"].calls} - {"config/naming", "config/mediamanagement"}, set())


# ================================================================ case 15
class Case15Movies(FinishBase):
    quiet_app = "sonarr"

    def film(self, **kw):
        w = self.w
        m = w.movie(**kw)
        r2160 = w.release(m, app="radarr", name="Film.2160p.REMUX.mkv", group="REMUX", res=2160, quality="Remux-2160p", weight=0, size=m.size * 4)
        r1080 = w.release(m, app="radarr", name="Film.1080p.REMUX.mkv", group="REMUX", quality="Remux-1080p", weight=1, size=m.size * 3)
        rbd = w.release(m, app="radarr", name="Film.1080p.BD.mkv", group="BD", quality="Bluray-1080p", weight=2)
        return m, r2160, r1080, rbd

    def no_sonarr_for_movies(self):
        self.assertEqual({c[0] for c in self.w.apps["sonarr"].calls} - {"config/naming", "config/mediamanagement"}, set())

    def go_movie(self, extra=None):
        m, r2160, r1080, rbd = self.film()
        out, sha = self.w.go()
        self.ready(r1080)
        return m, r1080, out, sha

    def folder(self, m):
        return sorted(os.listdir(self.w.h(m.movie_path)))

    def test_mapping(self):
        w = self.w
        m, *_ = self.film()
        r = w.scan()
        u = w.manifest(r.kv["out"])["unseeded"][0]
        self.assertEqual((u["app"], u["movieId"], u["moviePath"], u["movieFileId"], u["quality"], u["resolution"]),
                         ("radarr", 1, m.movie_path, m.efid, "Bluray-1080p", 1080))
        self.assertEqual((u["seriesId"], u["episodeIds"], u["seasonNumber"]), (None, [], None))
        self.no_sonarr_for_movies()
        w = self.fresh()
        w.write(f"{MOVIES}/Other (2001)/other.mkv", b"other")
        w.link(f"{MOVIES}/Other (2001)/other.mkv", f"{DL}/other.mkv")
        w.unreg_torrent("o" * 40, "other", DL, [{"name": "other.mkv", "size": 5, "progress": 1}], category="radarr")
        mv = w.movie(alias=False)
        w.release(mv, app="radarr")
        us = {u["path"]: u for u in w.manifest(w.scan().kv["out"])["unseeded"]}
        self.assertEqual((us[f"{DL}/other.mkv"]["app"], us[f"{DL}/other.mkv"]["unsupported_reason"]), (None, "not in a library"))
        self.assertEqual(us[mv.lib]["unsupported_reason"], "no alias")
        self.assertFalse([c for c in w.apps["radarr"].calls if c[0] == "release"])

    def two_libraries(self):
        w = self.w
        m, *_ = self.film()
        special = f"{TV}/Show/Season 0/Show.S00E01.mkv"
        w.series(1, "Show")
        w.link(m.lib, special)
        s = w.apps["sonarr"]
        s.efiles[900] = {"id": 900, "seriesId": 1, "seasonNumber": 0, "path": special, "releaseGroup": "X", "quality": {"quality": {"name": "x", "resolution": 1080}}}
        s.episodes[900] = {"id": 900, "seriesId": 1, "seasonNumber": 0, "episodeNumber": 1, "episodeFileId": 900}
        return m, special

    def test_two_libraries(self):
        w = self.w
        m, special = self.two_libraries()
        r = w.scan("--no-variant", "drop")
        out, sha = r.kv["out"], r.kv["sha256"]
        mf = w.manifest(out)
        u = mf["unseeded"][0]
        self.assertEqual((u["unsupported_reason"], u["library_names"]), ("several library names", sorted([m.lib, special])))
        appr = w.text(out, "approval.txt")
        self.assertIn(m.lib, appr)
        self.assertIn(special, appr)
        self.assertFalse([c for app in ("sonarr", "radarr") for c in w.apps[app].calls if c[0] == "release"])
        self.assertEqual([(x["line"], x["action"]) for x in mf["rows"]], [(3, "keep")])
        w.apply(out, sha, execute=True)
        self.assertEqual(w.finish(out, sha).rc, 0)
        self.assertIn(m.hash, w.qbt.t)

    def test_two_libraries_hand_made_swap(self):
        for late in (False, True):
            with self.subTest(late=late):
                w = self.fresh()
                m, r2160, r1080, rbd = self.film()
                r = w.scan()
                out = r.kv["out"]
                special = f"{TV}/Show/Season 0/Show.S00E01.mkv"
                w.link(m.lib, special)
                mf = w.manifest(out)
                if not late:
                    mf["unseeded"][0]["nlink"] = os.lstat(w.h(m.lib)).st_nlink       # the file's real st_nlink, only the movie name recorded
                sha = rewrite_manifest(out, mf)
                w.apply(out, sha, execute=True)
                self.ready(r1080)
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[m.key], "skipped:old file changed" if late else "skipped:library changed")
                self.assertFalse(self.posts("radarr") or self.posts("sonarr") or self.prog(out, sha)["intent"])
                self.assertIn(m.hash, w.qbt.t)

    def test_search(self):
        w = self.w
        self.mixed = True
        m, r2160, r1080, rbd = self.film()
        bad1 = w.release(m, app="radarr", name="Film.other.mkv")
        bad1.r["mappedMovieId"] = 99
        w.apps["radarr"].releases[1][-1]["mappedMovieId"] = 99
        bad2 = w.release(m, app="radarr", name="Film.usenet.mkv")
        w.apps["radarr"].releases[1][-1]["protocol"] = "usenet"
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual(len([c for c in w.apps["radarr"].calls if c[0] == "release"]), 1)
        self.no_sonarr_for_movies()
        keys = {v["key"] for v in mf["variants"]}
        self.assertNotIn(bad1.key, keys)
        self.assertNotIn(bad2.key, keys)
        self.assertEqual({(v["kind"], v["app"]) for v in mf["variants"]}, {("movie", "radarr")})
        f = w.tv()
        pack = w.release(f, kind="pack", single=False, name="Show.S01.Pack", files=[(f.name, b"p" * 80)])
        w.fetch_calls.clear()
        w.scan("--variant-kind", "pack")
        self.assertIn(pack.url, w.fetch_calls)
        self.assertIn(r1080.url, w.fetch_calls)

    def test_ranking_and_selection(self):
        w = self.w
        m, r2160, r1080, rbd = self.film()
        r = w.scan()
        mf = w.manifest(r.kv["out"])
        self.assertNotIn(r2160.key, [v["key"] for v in T.rank_variants(mf["unseeded"][0], mf["variants"], "episode")])
        self.assertEqual((mf["unseeded"][0]["variant"], var(mf, r1080.key)["mode"]), (r1080.key, "download"))
        appr = w.text(r.kv["out"], "approval.txt")
        self.assertIn(f"old: {m.path} ({T._gib(m.size)} GiB, Bluray-1080p, OLD)", appr)
        self.assertIn(f"→ successor {r1080.key} download {var(mf, r1080.key)['tracker']} {T._gib(m.size * 3)} GiB Remux-1080p", appr)
        w.release(m, app="radarr", same=True, weight=5)
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual(var(mf, mf["unseeded"][0]["variant"])["mode"], "link")
        w = self.fresh()
        m, r2160, r1080, rbd = self.film()
        client_copy(w, r1080)
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual((mf["unseeded"][0]["variant"], var(mf, r1080.key)["mode"]), (r1080.key, "reuse"))
        w = self.fresh()
        m = w.movie()
        w.release(m, app="radarr", res=2160, quality="Remux-2160p")
        self.assertEqual(w.manifest(w.scan().kv["out"])["unseeded"][0]["search"], "exhausted")
        w = self.fresh()
        m, r2160, r1080, rbd = self.film()
        old_group = w.release(m, app="radarr", name="Film.1080p.OLDGRP.mkv", group="OLD", weight=7)
        r = w.scan()
        w.plan(r.kv["out"], "--pick", old_group.key)
        self.assertEqual(w.manifest(r.kv["out"])["unseeded"][0]["variant"], old_group.key)

    def test_rows(self):
        w = self.w
        m = w.movie()
        w.reg_torrent("r" * 40, DL, [{"name": m.name, "size": m.size}], category="radarr")
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual((mf["rows"][0]["line"], mf["rows"][0]["action"]), (1, "drop"))
        w = self.fresh()
        self.film()
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual((mf["rows"][0]["line"], mf["rows"][0]["action"]), (2, "replace"))
        w = self.fresh()
        w.movie()
        for flags, action in (((), "keep"), (("--no-variant", "drop"), "drop")):
            mf = w.manifest(w.scan(*flags).kv["out"])
            self.assertEqual((mf["rows"][0]["line"], mf["rows"][0]["action"]), (4, action))

    def test_torrent_with_more_than_the_video(self):
        w = self.w
        m, r2160, r1080, rbd = self.film(torrent=False)
        w.write(f"{DL}/Film.nfo", b"nfo")
        h = "f" * 40
        w.unreg_torrent(h, "Film", DL, [{"name": m.name, "size": m.size, "progress": 1}, {"name": "Film.nfo", "size": 3, "progress": 1}], category="radarr")
        for flags in ((), ("--no-variant", "drop")):
            r = w.scan(*flags)
            out, sha = r.kv["out"], r.kv["sha256"]
            mf = w.manifest(out)
            us = {u["path"]: u for u in mf["unseeded"]}
            self.assertEqual(us[f"{DL}/Film.nfo"]["unsupported_reason"], "not in a library")
            self.assertEqual((mf["rows"][0]["line"], mf["rows"][0]["action"]), (3, "keep"))
            u = us[m.path]
            self.assertEqual((u["search"], u["action"], u["variant"], u["blocked_by"]),
                             ("blocked", "keep", None, {"row": h, "unseeded_key": T._unseeded_key(f"{DL}/Film.nfo")}))
            self.assertEqual(var(mf, r1080.key)["action"], "none")
            self.assertEqual(mf["disk"]["download_gib"], 0)
            appr = w.text(out, "approval.txt")
            self.assertNotIn("replaced, old file deleted", appr)
            self.assertNotIn("successors —", appr)
            block = appr.split(f"  {m.path}\n", 1)[1].split("remain", 1)[0]
            self.assertIn(f"{DL}/Film.nfo", block)
            self.assertIn(f"torrent {h}: kept", block)
            w.apply(out, sha)
            w.apply(out, sha, execute=True)
            self.assertNotIn(r1080.key, w.outcomes(out))
            self.assertFalse(w.qbt.posts("torrents/add"))
            fin = w.finish(out, sha)
            self.assertEqual((fin.rc, w.outcomes(out, stage="finish")), (0, {}))
            self.assertTrue(h in w.qbt.t and w.exists(m.path) and w.exists(f"{DL}/Film.nfo"))

    def test_snapshot(self):
        w = self.w
        w.apps["radarr"].mm = {"importExtraFiles": True, "extraFileExtensions": "srt"}
        m, r1080, out, sha = self.go_movie()
        vf = json.loads(w.text(out, "variants.json"))
        mf = w.manifest(out)
        for doc in (vf, mf):
            self.assertEqual(doc["radarr"], {"renameMovies": False})
            self.assertEqual(doc["extra_files"]["radarr"], {"importExtraFiles": True, "extraFileExtensions": ["srt"]})
        w.apps["radarr"].naming["renameMovies"] = True
        self.assertEqual(self.fin(out, sha).o[m.key], "skipped:destination changed")
        bad = w.run("scan")
        self.assertEqual(bad.rc, 1)
        self.assertIn("renameMovies", bad.err)

    def test_apply_categories(self):
        w = self.w
        self.mixed = True
        m, r2160, r1080, rbd = self.film()
        f = w.tv()
        rt = w.release(f)
        r = w.scan()
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        adds = {c[2]["category"]: c[2]["tags"] for c in w.qbt.posts("torrents/add")}
        self.assertEqual(adds, {"radarr.cross": "cross-seed", "tv-sonarr.cross": "cross-seed"})
        self.assertEqual(w.outcomes(r.kv["out"])[m.hash], "deferred")
        self.assertFalse(self.posts("radarr") or self.posts("sonarr"))
        self.assertTrue(rt)

    def test_finish_success(self):
        w = self.w
        m, rel, out, sha = self.go_movie()
        w.events.clear()
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[m.key], fin.o[m.hash]), ("swapped", "dropped"))
        ev = w.events

        def at(pred, start=0):
            return next(i for i in range(start, len(ev)) if pred(ev[i]))
        i1 = at(lambda e: e[0] == "radarr" and e[1] == "manualimport" and e[2]["folder"] == rel.dst)
        i2 = at(lambda e: e[0] == "kept_copy", i1)
        i3 = at(lambda e: e[:3] == ("rec", "progress", "intent"), i2)
        i4 = at(lambda e: e[0] == "radarr POST", i3)
        body = ev[i4][2]
        self.assertEqual((body["name"], body["importMode"], sorted(body["files"][0])), ("ManualImport", "copy",
                                                                                         ["languages", "movieId", "path", "quality", "releaseGroup"]))
        i5 = at(lambda e: e[:3] == ("rec", "progress", "command"), i4)
        i6 = at(lambda e: e[0] == "radarr" and e[1].startswith("command/"), i5)
        i7 = at(lambda e: e[0] == "radarr" and e[1] == "moviefile", i6)
        i8 = at(lambda e: e[:3] == ("rec", "progress", "imported"), i7)
        i9 = at(lambda e: e[1] == "torrents/delete", i8)
        i10 = at(lambda e: e[0] == "unlink" and e[1] == w.h(m.alias), i9)
        at(lambda e: e[:3] == ("rec", "progress", "done"), i10)
        it = self.prog(out, sha)["intent"][m.key]
        self.assertEqual((it["app"], it["movieId"], it["destination"], it["kept"]), ("radarr", 1, f"{m.movie_path}/{posixpath.basename(rel.dst)}", m.alias))
        self.assertEqual(self.folder(m), [posixpath.basename(rel.dst)])
        self.no_sonarr_for_movies()
        self.assertEqual(self.fin(out, sha).o[m.key], "swapped")
        self.assertEqual(len(self.posts("radarr")), 1)

    def test_bounded_import(self):
        w = self.w
        m, r2160, r1080, rbd = self.film()
        two = w.release(m, app="radarr", single=False, name="Film.Two", files=[("Film.mkv", b"f" * 90), ("Sample.mkv", b"s" * 9)], weight=0)
        for rel in ("Film.mkv", "Sample.mkv"):
            dst = f"{two.root}/{rel}"
            w.apps["radarr"].mi[dst] = [{"path": dst, "movie": {"id": 1}, "quality": {}, "languages": [], "releaseGroup": "X"}]
        w.apps["radarr"].releases[1] = [x for x in w.apps["radarr"].releases[1] if x["downloadUrl"] == two.url]
        out, sha = w.go()
        self.ready(two)
        self.assertEqual(self.fin(out, sha).o[m.key], "failed:import mapping")
        self.assertFalse(self.posts("radarr") or self.prog(out, sha)["intent"])
        changes = {
            "library changed": lambda w, m: w.apps["radarr"].movies[1]["movieFile"].update(id=777),
            "library changed ": lambda w, m: replace_library_name(w, m, b"z" * m.size),
            "destination changed": lambda w, m: w.apps["radarr"].movies[1].update(path=f"{MOVIES}/Moved"),
            "library name in use": lambda w, m: w.qbt.add("s" * 40, "s", m.movie_path, [{"name": m.name, "size": 1, "progress": 0}], state="stoppedDL", progress=0),
        }
        for want, change in changes.items():
            with self.subTest(want=want):
                self.fresh()
                m, rel, out, sha = self.go_movie()
                change(self.w, m)
                self.assertEqual(self.fin(out, sha).o[m.key], "skipped:" + want.strip())
                self.assertFalse(self.posts("radarr") or self.prog(out, sha)["intent"])
        w = self.fresh()
        m, rel, out, sha = self.go_movie()
        dest = f"{m.movie_path}/{posixpath.basename(rel.dst)}"
        w.qbt.add("s" * 40, "s", m.movie_path, [{"name": posixpath.basename(dest), "size": 1, "progress": 0}], state="stoppedDL", progress=0)
        self.assertEqual(self.fin(out, sha).o[m.key], "skipped:library name in use")
        self.assertFalse(w.exists(dest) or self.posts("radarr"))
        w = self.fresh()
        m, rel, out, sha = self.go_movie()
        w.write(dest, b"occupant")
        mf = w.manifest(out)
        with self.assertRaisesRegex(T.TorcleanError, "library destination exists"):
            T.swap_destination(mf["unseeded"][0], rel.dst, mf, self.prog(out, sha), T._empty_claims())

    def test_old_file_own_name(self):
        w = self.w
        m = w.movie()
        rel = w.release(m, app="radarr", name=m.name, group="NEW")
        out, sha = w.go()
        self.ready(rel)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[m.key], "swapped")
        self.assertEqual(self.prog(out, sha)["intent"][m.key]["destination"], m.lib)
        self.assertEqual(w.ino(m.lib), w.ino(rel.dst))
        self.assertEqual(self.folder(m), [m.name])

    def test_successor_with_subtitle(self):
        w = self.w
        w.apps["radarr"].mm = {"importExtraFiles": True, "extraFileExtensions": "srt"}
        m = w.movie()
        subs = w.release(m, app="radarr", single=False, name="Film.Subs", files=[("Film.mkv", b"f" * 90), ("Film.en.srt", b"sub")], weight=0)
        plain = w.release(m, app="radarr", name="Film.Plain.mkv", weight=1)
        mf = w.manifest(w.scan().kv["out"])
        self.assertEqual(var(mf, subs.key)["extras"], ["Film.en.srt"])
        self.assertEqual(mf["unseeded"][0]["variant"], plain.key)
        w.apps["radarr"].releases[1] = [x for x in w.apps["radarr"].releases[1] if x["downloadUrl"] == subs.url]
        r = w.scan()
        mf = w.manifest(r.kv["out"])
        self.assertEqual((mf["unseeded"][0]["search"], mf["unseeded"][0]["action"]), ("not-fetched", "keep"))
        self.assertNotIn("replaced, old file deleted", w.text(r.kv["out"], "approval.txt"))

    def test_existing_subtitle(self):
        w = self.w
        m = w.movie()
        sub = f"{m.movie_path}/Old.en.srt"
        w.write(sub, b"subtitle")
        st0 = os.lstat(w.h(sub))
        same = w.release(m, app="radarr", same=True, weight=3)
        w.release(m, app="radarr", weight=0)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        mf = w.manifest(out)
        self.assertEqual((mf["unseeded"][0]["companions"], mf["unseeded"][0]["action"], var(mf, same.key)["mode"]), ([sub], "link", "link"))
        before = self.folder(m)
        self.assertEqual(w.apply(out, sha, execute=True).rc, 0)
        self.assertEqual(w.qbt.posts("torrents/add")[0][2]["category"], "radarr.cross")
        self.assertEqual(w.ino(same.dst), w.ino(m.lib))
        self.assertEqual(self.fin(out, sha).o[m.key], "pending:not registered")
        w.qbt.register(same.infohash)
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[m.key], fin.o[m.hash]), ("linked", "dropped"))
        self.assertFalse(w.exists(m.alias))
        self.assertFalse(self.mi_calls("radarr") or self.posts("radarr"))
        st1 = os.lstat(w.h(sub))
        with open(w.h(sub), "rb") as fh:
            self.assertEqual((st1.st_ino, st1.st_mtime_ns, fh.read()), (st0.st_ino, st0.st_mtime_ns, b"subtitle"))
        self.assertEqual(w.ino(m.lib), w.ino(same.dst))
        self.assertEqual(self.folder(m), before)
        # only a different encode -> no-import
        w = self.fresh()
        m = w.movie()
        w.write(f"{m.movie_path}/Old.en.srt", b"subtitle")
        w.release(m, app="radarr", group="OLD")
        r = w.scan()
        mf = w.manifest(r.kv["out"])
        self.assertEqual((mf["unseeded"][0]["search"], mf["unseeded"][0]["action"]), ("no-import", "keep"))
        appr = w.text(r.kv["out"], "approval.txt")
        for s in ("no eligible hardlink reseed was selected; no import will run", f"{m.movie_path}/Old.en.srt", f"torrent {m.hash}: kept"):
            self.assertIn(s, appr)
        w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertFalse(w.qbt.posts("torrents/add"))
        # a hand-made swap for that file, and a subtitle put beside a file without companions after the listing
        for late in (False, True):
            with self.subTest(late=late):
                w = self.fresh()
                m, rel, out, sha = self.go_movie()
                sub = f"{m.movie_path}/Old.en.srt"
                w.write(sub, b"subtitle")
                if not late:
                    mf = w.manifest(out)
                    mf["unseeded"][0]["companions"] = [sub]
                    sha = rewrite_manifest(out, mf)
                    with open(os.path.join(out, "apply.log"), "a") as fh:
                        for x in w.journal(out):
                            if x["mode"] == "execute":
                                fh.write(json.dumps(dict(x, sha256=sha)) + "\n")
                ino = w.ino(sub)
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[m.key], "skipped:companion files")
                self.assertFalse(self.posts("radarr") or self.prog(out, sha)["intent"])
                self.assertEqual(w.ino(sub), ino)
                self.assertTrue(w.exists(m.alias) and w.exists(m.lib) and m.hash in w.qbt.t)

    def test_absent_but_reserved_name(self):
        for put in (True, False):
            with self.subTest(put=put):
                w = self.fresh()
                w.apps["radarr"].mm = {"importExtraFiles": True, "extraFileExtensions": "srt"}
                m, rel, out, sha = self.go_movie()
                w.qbt.add("s" * 40, "s", m.movie_path, [{"name": "New.en.srt", "size": 1, "progress": 0}], state="stoppedDL", progress=0)
                if put:
                    w.write(f"{rel.root}/New.en.srt", b"late subtitle")
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[m.key], "skipped:extra files" if put else "swapped")
                self.assertEqual(len(self.posts("radarr")), 0 if put else 1)
                self.assertFalse(w.exists(f"{m.movie_path}/New.en.srt"))

    def test_subtitle_after_listing(self):
        changes = {
            "Subs folder": lambda w, rel: w.write(f"{rel.root}/Subs/a.srt", b"s"),
            "upper case": lambda w, rel: w.write(f"{rel.root}/X.SRT", b"s"),
            "extensions": lambda w, rel: w.apps["radarr"].mm.update(extraFileExtensions="srt,nfo"),
            "switch": lambda w, rel: w.apps["radarr"].mm.update(importExtraFiles=False),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                w = self.fresh()
                w.apps["radarr"].mm = {"importExtraFiles": True, "extraFileExtensions": "srt"}
                m, rel, out, sha = self.go_movie()
                change(w, rel)
                self.assertEqual(self.fin(out, sha).o[m.key], "skipped:extra files")
                self.assertFalse(self.posts("radarr") or self.prog(out, sha)["intent"])

    def test_recovery(self):
        for where in ("right", "wrong"):
            with self.subTest(where=where):
                w = self.fresh()
                m, rel, out, sha = self.go_movie()
                ra = w.apps["radarr"]
                ra.post_status = "started"
                ra.effect_at_post = True
                if where == "wrong":
                    ra.dest_override = f"{m.movie_path}/Elsewhere.mkv"
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[m.key], "pending:import running")
                self.assertIn(m.key, T.active_claims(w.state, None)["files"])
                self.assertIn(m.hash, w.qbt.t)
                ra.commands[self.prog(out, sha)["command"][m.key]]["status"] = "completed"
                self.assertEqual(self.fin(out, sha).o[m.key], "swapped" if where == "right" else "failed:import:destination")
        for order in ("old first", "new first"):
            with self.subTest(order=order):
                w = self.fresh()
                m, rel, out, sha = self.go_movie()
                st = os.lstat(w.h(rel.dst))
                it = {"unseeded_key": m.key, "app": "radarr", "source": rel.dst, "dev": st.st_dev, "ino": st.st_ino,
                      "destination": f"{m.movie_path}/{posixpath.basename(rel.dst)}", "kept": m.alias, "seriesId": None, "episodeIds": [],
                      "movieId": 1, "replaces_old_name": False}
                journal_as(out, sha).rec("progress", m.key, "intent", it)
                old = {"id": 1, "name": "ManualImport", "status": "failed", "body": {"files": [{"path": rel.dst}]}}
                new = {"id": 2, "name": "ManualImport", "status": "queued", "body": {"files": [{"path": rel.dst}]}}
                w.apps["radarr"].list_extra = [old, new] if order == "old first" else [new, old]
                self.assertEqual(self.fin(out, sha).o[m.key], "pending:import running")
                self.assertEqual(self.prog(out, sha)["command"], {})
                w.apps["radarr"].list_extra = []
                fin = self.fin(out, sha, wait=True)
                self.assertEqual((fin.o[m.key], fin.rc), ("pending:import unresolved", 0))
                self.assertEqual(w.clock.sleeps, [])
                self.assertFalse(self.posts("radarr"))

    def test_mixed_manifest(self):
        self.mixed = True
        for unresolved in ("movie", "tv"):
            with self.subTest(unresolved=unresolved):
                w = self.fresh()
                m, r2160, r1080, rbd = self.film()
                f = w.tv()
                rt = w.release(f)
                out, sha = w.go()
                self.ready(r1080)
                self.ready(rt)
                if unresolved == "movie":
                    st = os.lstat(w.h(r1080.dst))
                    journal_as(out, sha).rec("progress", m.key, "intent", {
                        "unseeded_key": m.key, "app": "radarr", "source": r1080.dst, "dev": st.st_dev, "ino": st.st_ino,
                        "destination": f"{m.movie_path}/x.mkv", "kept": m.alias, "seriesId": None, "episodeIds": [], "movieId": 1,
                        "replaces_old_name": False})
                else:
                    journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rt.dst))
                fin = self.fin(out, sha)
                done, waiting = (f, m) if unresolved == "movie" else (m, f)
                self.assertEqual((fin.o[done.key], fin.o[waiting.key]), ("swapped", "pending:import unresolved"))
                for b in self.posts("radarr"):
                    self.assertIn("movieId", b["files"][0])
                for b in self.posts("sonarr"):
                    self.assertIn("episodeIds", b["files"][0])
                self.assertEqual(len(self.posts("radarr")) + len(self.posts("sonarr")), 1)

    def test_claims(self):
        w = self.w
        m, r2160, r1080, rbd = self.film()
        rb = w.scan()
        time.sleep(1.1)
        out_a, sha_a = w.go()
        claims = T.active_claims(w.state, None)
        self.assertEqual(claims["files"][m.key], out_a)
        self.assertIn(m.hash, claims["rows"])
        self.assertIn(m.lib, claims["paths"])
        self.assertIn(m.alias, claims["paths"])
        self.assertIn(r1080.infohash, claims["infohashes"])
        self.assertIn(":".join(map(str, w.ino(m.lib))), claims["inodes"])
        a = w.apply(rb.kv["out"], rb.kv["sha256"])
        self.assertEqual(a.rc, 1)
        self.assertIn(out_a, a.err)
        time.sleep(1.1)
        mp = w.manifest(w.scan().kv["out"])
        self.assertEqual((mp["unseeded"], mp["rows"], mp["not_classified"]["claimed_files"]), ([], [], 1))


# ================================================================ remaining variations of cases 6, 14 and 15
def rebind(w, out, m):
    """Rewrite a hand-made manifest and copy the run's execute records to its new sha256, as if apply had run on it."""
    sha = rewrite_manifest(out, m)
    recs = [x for x in w.journal(out) if x["mode"] == "execute"]
    with open(os.path.join(out, "apply.log"), "a") as fh:
        for x in recs:
            fh.write(json.dumps(dict(x, sha256=sha)) + "\n")
    return sha


class Case06Subs(unittest.TestCase):
    def test_subs_folder_in_each_case(self):
        for kind in ("srt", "Subs"):
            with self.subTest(kind=kind, case="proven but in the client"):
                w = World(self)
                f = w.tv()
                Case06Unseeded.subtitle(types.SimpleNamespace(w=w), f, kind)
                same = w.release(f, same=True)
                client_copy(w, same)
                m = w.manifest(w.scan().kv["out"])
                self.assertEqual((m["unseeded"][0]["search"], var(m, same.key)["in_client"]), ("no-import", "usable"))
            with self.subTest(kind=kind, case="explicit fetch"):
                w = World(self)
                f = w.tv()
                Case06Unseeded.subtitle(types.SimpleNamespace(w=w), f, kind)
                w.release(f, group=f.group, weight=0)
                exact = w.release(f, same=True, weight=1)
                w.apps["sonarr"].releases[(1, 1)][1]["releaseGroup"] = "OTHERGRP"
                r = w.scan()
                v = w.run("variants", "--out", r.kv["out"], "--fetch", exact.key)
                self.assertIn("state=proven in_client=None", v.out)
                p = w.run(*shlex.split(v.kv["next"]))
                self.assertEqual(w.manifest(r.kv["out"])["unseeded"][0]["action"], "link")
                w.apply(r.kv["out"], p.kv["sha256"], execute=True)
                w.qbt.register(exact.infohash)
                self.assertEqual(w.finish(r.kv["out"], p.kv["sha256"]).rc, 0)
                for app in ("sonarr", "radarr"):
                    self.assertFalse([c for c in w.apps[app].calls if c[0] in ("manualimport", "command") or c[0].startswith("command/")])
                    self.assertFalse(w.apps[app].posts)


class Case14Extra(FinishBase):
    quiet_app = "radarr"

    def test_retained_name_kept_copy_and_occupant(self):
        w = self.w
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        ra, rb = w.release(f), w.release(g)
        r = w.scan()
        out = r.kv["out"]
        m = w.manifest(out)
        ub = next(u for u in m["unseeded"] if u["unseeded_key"] == g.key)
        extra = f"{DL}/extra/{g.name}"
        w.link(g.lib, extra)
        os.unlink(w.h(extra))
        ub.update(path=g.lib, aliases=[extra], nlink=os.lstat(w.h(g.lib)).st_nlink)          # hand-made: B's one alias is gone
        sha = rewrite_manifest(out, m)
        self.assertEqual(w.apply(out, sha, execute=True).rc, 0)
        self.ready(ra)
        self.ready(rb)
        w.apps["sonarr"].keep_old_name = True
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key]), ("skipped:row not dropped", "skipped:no kept copy"))
        w = self.fresh()
        f, g = w.tv(ep=1, torrent=False), w.tv(ep=2, torrent=False)
        x3 = w.tv(ep=3, torrent=False)
        w.unreg_torrent(H, "two", DL, [{"name": x.name, "size": x.size, "progress": 1, "priority": 1} for x in (f, g)])
        ra, rb = w.release(f), w.release(g, name=x3.name)                                    # B's file name is a listed video there
        out, sha = w.go()
        self.ready(ra)
        self.ready(rb)
        w.apps["sonarr"].keep_old_name = True
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[g.key], "skipped:library destination exists")
        self.assertEqual(len(self.posts()), 1)

    def test_claims_read_under_the_lock_before_the_intent(self):
        w = self.w
        f, g = w.tv(ep=1), w.tv(ep=2)
        ra = w.release(f, single=False, name="Rel.A", files=[("Episode.mkv", b"a" * 70)])
        rb = w.release(g, single=False, name="Rel.B", files=[("Episode.mkv", b"b" * 70)])
        w.apps["sonarr"].mi[rb.dst] = [w.mi_item(rb.dst, g)]
        r1 = w.scan()
        sha1 = only(w, r1.kv["out"], {f.path})
        w.apply(r1.kv["out"], sha1, execute=True)
        self.ready(ra)
        journal_as(r1.kv["out"], sha1).rec("progress", f.key, "intent", self.intent(f, ra.dst))
        time.sleep(1.1)
        r2 = w.scan()
        out2 = r2.kv["out"]
        sha2 = only(w, out2, {g.path})
        w.apply(out2, sha2, execute=True)
        self.ready(rb)
        order = []
        real_lock, real_claims = T.writer_lock, T.active_claims
        with mock.patch.object(T, "writer_lock", lambda o: (order.append("lock"), real_lock(o))[1]), \
                mock.patch.object(T, "active_claims", lambda *a: (order.append("claims"), real_claims(*a))[1]):
            fin = self.fin(out2, sha2)
        self.assertEqual(fin.o[g.key], "skipped:library name in use")
        self.assertEqual(order[0], "lock")
        self.assertIn("claims", order)
        self.assertFalse([e for e in w.events if e[:3] == ("rec", "progress", "intent") and e[3] == g.key])

    def test_wait_unresolved_releases_the_lock_for_another_run(self):
        w = self.w
        x, y = w.tv(ep=1), w.tv(ep=2)
        rx, ry = w.release(x), w.release(y)
        r1 = w.scan()
        sha1 = only(w, r1.kv["out"], {x.path})
        w.apply(r1.kv["out"], sha1, execute=True)
        self.ready(rx)
        journal_as(r1.kv["out"], sha1).rec("progress", x.key, "intent", self.intent(x, rx.dst))
        fin = self.fin(r1.kv["out"], sha1, wait=True)
        self.assertEqual((fin.rc, fin.o[x.key]), (0, "pending:import unresolved"))
        time.sleep(1.1)
        r2 = w.scan()
        sha2 = only(w, r2.kv["out"], {y.path})
        a = w.apply(r2.kv["out"], sha2, execute=True)
        self.assertEqual(a.rc, 0, a.err)
        self.assertEqual(w.outcomes(r2.kv["out"])[y.hash], "deferred")


class Case15Extra(FinishBase):
    quiet_app = "sonarr"

    def test_folder_holds_only_the_destination_after_a_swap(self):
        w = self.w
        w.apps["radarr"].mm = {"importExtraFiles": True, "extraFileExtensions": "srt"}
        m, r2160, r1080, rbd = Case15Movies.film(self)
        out, sha = w.go()
        self.ready(r1080)
        w.qbt.add("s" * 40, "s", m.movie_path, [{"name": "New.en.srt", "size": 1, "progress": 0}], state="stoppedDL", progress=0)
        self.assertEqual(self.fin(out, sha).o[m.key], "swapped")
        self.assertEqual(sorted(os.listdir(w.h(m.movie_path))), [posixpath.basename(r1080.dst)])

    def test_recovered_import_leaves_only_the_destination(self):
        w = self.w
        m, r2160, r1080, rbd = Case15Movies.film(self)
        out, sha = w.go()
        self.ready(r1080)
        ra = w.apps["radarr"]
        ra.post_status = "started"
        ra.effect_at_post = True
        self.assertEqual(self.fin(out, sha).o[m.key], "pending:import running")
        ra.commands[self.prog(out, sha)["command"][m.key]]["status"] = "completed"
        self.assertEqual(self.fin(out, sha).o[m.key], "swapped")
        self.assertEqual(sorted(os.listdir(w.h(m.movie_path))), [posixpath.basename(r1080.dst)])

    def test_no_alias_on_disk(self):
        w = self.w
        m, r2160, r1080, rbd = Case15Movies.film(self)
        out, sha = w.go()
        self.ready(r1080)
        mf = w.manifest(out)
        extra = f"{DL}/extra/{m.name}"
        w.link(m.lib, extra)
        os.unlink(w.h(extra))
        mf["unseeded"][0].update(path=m.lib, aliases=[extra], nlink=os.lstat(w.h(m.lib)).st_nlink)
        sha2 = rebind(w, out, mf)
        self.assertEqual(self.fin(out, sha2).o[m.key], "skipped:no kept copy")
        self.assertFalse(self.posts("radarr") or self.prog(out, sha2)["intent"])


# ================================================================ phase review v1 and validator v1: one test per fixed behaviour
class Rework1Finish(FinishBase):
    quiet_app = "radarr"

    def on_reserved_read_after(self, gone, act):
        """Run act once, at the first reservation read (torrents/info without trackers) made after path `gone` left the disk."""
        w, done = self.w, {"x": False}

        def hook(path, params):
            if path == "torrents/info" and not params.get("includeTrackers") and not params.get("hashes") and not w.exists(gone) and not done["x"]:
                done["x"] = True
                act()
        w.qbt.on_get = hook

    def two_aliases(self):
        w = self.w
        f = w.tv()
        second = f"{DL}/zz/{f.name}"                       # sorts after the first alias
        w.link(f.alias, second)
        rel = w.release(f)
        out, sha = w.go()
        self.ready(rel)
        return f, second, rel, out, sha

    def test_f1_reservation_read_at_each_unlink(self):
        w = self.w
        f, second, rel, out, sha = self.two_aliases()
        self.on_reserved_read_after(f.alias, lambda: w.qbt.add("n" * 40, "n", f"{DL}/zz", [{"name": f.name, "size": 1, "progress": 1}],
                                                                 state="stoppedUP"))
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:old name:in use")
        self.assertFalse(w.exists(f.alias))
        self.assertTrue(w.exists(second))
        self.assertNotIn(f.key, self.prog(out, sha)["done"])

    def test_f1_inode_checked_after_the_read(self):
        w = self.w
        f, second, rel, out, sha = self.two_aliases()

        def swap_inode():
            os.unlink(w.h(second))
            w.write(second, b"someone else's file")
        self.on_reserved_read_after(f.alias, swap_inode)
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:old name:file changed")
        with open(w.h(second), "rb") as fh:
            self.assertEqual(fh.read(), b"someone else's file")

    def test_f1_redirected_parent(self):
        w = self.w
        f = w.tv(torrent=False)
        os.makedirs(w.h(f"{DL}/sub"))
        w.link(f.lib, f"{DL}/sub/{f.name}")
        w.unreg_torrent("5" * 40, "sub", f"{DL}/sub", [{"name": f.name, "size": f.size, "progress": 1}])
        os.unlink(w.h(f.alias))
        rel = w.release(f)
        out, sha = w.go()
        self.ready(rel)
        elsewhere = os.path.join(w.cinema, "elsewhere")
        os.rename(w.h(f"{DL}/sub"), elsewhere)
        os.symlink(elsewhere, w.h(f"{DL}/sub"))           # the parent now leads outside downloads, to the same inode
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[w.manifest(out)["unseeded"][0]["unseeded_key"]], "pending:old name:outside downloads")
        self.assertTrue(os.path.exists(os.path.join(elsewhere, f.name)))

    def test_f1_old_name_another_episode_uses(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.keep_old_name = True

        def effect(body):
            s.default_import(body)
            s.efiles[4242] = {"id": 4242, "seriesId": 1, "seasonNumber": 1, "path": f.lib, "releaseGroup": "X", "quality": {}}
            s.episodes[4242] = {"id": 4242, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 9, "episodeFileId": 4242}
        s.effect = effect
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "failed:import:verify")
        self.assertTrue(w.exists(f.lib))

    def test_f2_destination_lost_while_another_file_imports(self):
        w = self.w
        (a, b), (ra, rb), out, sha = self.setup(n=2, ready=False)
        self.ready(ra)
        s = w.apps["sonarr"]
        s.effect = lambda body: (s.default_import(body), w.qbt.t[ra.infohash].update(trackers=[tr("succ.example", 3)]))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[a.key], fin.o[a.hash]), ("pending:rows", "pending"))
        self.assertIn(a.key, self.prog(out, sha)["imported"])
        w.qbt.register(ra.infohash)
        self.ready(rb)
        dest_a = self.prog(out, sha)["intent"][a.key]["destination"]
        s.effect = lambda body: (s.default_import(body), os.unlink(w.h(dest_a)))   # A's destination goes while B imports
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[a.hash], "pending")
        self.assertIn(a.hash, w.qbt.t)
        self.assertTrue(w.exists(a.alias))

    def test_f2_unresolved_now_vetoes_an_old_mark(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        jr = journal_as(out, sha)
        jr.rec("progress", f.key, "intent", self.intent(f, rel.dst))
        jr.rec("progress", f.key, "imported")
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[f.hash]), ("pending:import unresolved", "pending"))
        self.assertFalse(w.qbt.posts("torrents/delete"))
        self.assertTrue(w.exists(f.alias))

    def test_f2_fresh_read_before_the_import(self):
        for change, want in (("row stopped", "skipped:row drifted:{h}:stopped"), ("successor moved", "skipped:successor layout changed")):
            with self.subTest(change=change):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                act = (lambda: w.qbt.t[f.hash].update(state="stoppedUP")) if change == "row stopped" else \
                    (lambda: w.qbt.t[rel.infohash].update(save_path=f"{DL}/moved"))
                nth_info(w, 2, act)
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], want.format(h=f.hash))
                self.assertFalse(self.posts())

    def test_f8_unknown_command_right_after_the_post(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        real = s.post

        def post_then_forget(path, body):
            resp = real(path, body)
            del s.commands[resp["id"]]
            return resp
        s.post = post_then_forget
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
        self.assertEqual(self.prog(out, sha)["closed"], {})
        self.assertIn(f.key, T.active_claims(w.state, None)["files"])

    def test_f6_finish_handled_error_fails_the_target(self):
        w = self.w
        (f, g), (rf, rg), out, sha = self.setup(n=2)
        s = w.apps["sonarr"]
        real = s.get

        def get(path, **params):
            if path == "manualimport" and params["folder"] == rf.dst:
                raise T.TorcleanError("sonarr GET manualimport: HTTP 500")
            return real(path, **params)
        s.get = get
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.o[g.key], fin.rc), ("failed:sonarr GET manualimport: HTTP 500", "not-attempted", 1))
        self.assertEqual({x["target"] for x in w.journal(out) if x["kind"] == "outcome" and x["stage"] == "finish"},
                         {f.key, g.key, f.hash, g.hash})

    def test_post_state_compares_inodes(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        out, sha = w.go()
        w.qbt.register(rel.infohash)
        self.assertEqual(self.fin(out, sha).kv["post_state"], "ok")
        replace_library_name(w, f, b"unrelated inode")
        fz = T._Finish(w.manifest(out), sha, out, True)
        self.assertEqual(fz.post_state({f.key: "linked"}), "mismatch")
        fz.j.close()

    def test_wait_deadline_bounds_polls(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        start = w.clock.t
        with mock.patch.object(T, "COMMAND_WAIT_S", 100000):
            fin = self.fin(out, sha, wait=True, hours=0.05)              # 180 s
        self.assertEqual(fin.o[f.key], "pending:import running")
        self.assertLessEqual(w.clock.t - start, 180 + 5)
        self.assertEqual(len(s.posts), 1)

    def test_wait_no_pass_after_the_deadline(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup(ready=False)
        w.events.clear()
        fin = self.fin(out, sha, wait=True, hours=0.1)                   # 360 s: one sleep of 300, one of 60, then the end
        full = sum(1 for e in w.events if e[:2] == ("qbt", "torrents/info") and e[2].get("includeTrackers") and not e[2].get("hashes"))
        self.assertEqual(w.clock.sleeps, [300, 60])
        self.assertEqual(full, 2)
        self.assertEqual(fin.kv["pending"], "1")


class Rework1Apply(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_f4_partially_covered_pack(self):
        w = self.w
        f = w.tv(torrent=False)
        w.write(f"{DL}/extra.mkv", b"e" * 9)
        w.reg_torrent("r" * 40, DL, [{"name": "extra.mkv", "size": 9}])
        w.unreg_torrent(H, "pack", DL, [{"name": f.name, "size": f.size, "progress": 1}, {"name": "extra.mkv", "size": 9, "progress": 1}])
        w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        self.assertEqual((m["rows"][0]["line"], m["rows"][0]["action"]), (2, "replace"))
        self.assertIsNone(T.check_row(m["rows"][0], T._live_inventory(), m))
        del w.qbt.t["r" * 40]                              # the other file loses its holder
        self.assertEqual(T.check_row(m["rows"][0], T._live_inventory(), m), "decision changed")
        w.apply(out, sha)
        self.assertEqual(w.outcomes(out)[H], "skipped:decision changed")

    def test_f5_no_rollback_of_a_torrent_this_run_did_not_add(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        r = w.scan()
        real_link = os.link

        def link_fails(src, dst, *a, **k):            # meanwhile another client adds the same hash
            w.qbt.add(rel.infohash, "theirs", f"{DL}/theirs", [{"name": "x", "size": 1, "progress": 1}])
            raise OSError("link failed")
        with mock.patch.object(T.os, "link", link_fails):
            a = w.apply(r.kv["out"], r.kv["sha256"], execute=True)
        o = w.outcomes(r.kv["out"])[rel.key]
        self.assertTrue(o.startswith("failed:link failed") and "cannot prove it added it" in o, o)
        self.assertFalse(w.qbt.posts("torrents/delete"))
        self.assertIn(rel.infohash, w.qbt.t)
        self.assertEqual(a.rc, 1)
        self.assertTrue(real_link)
        w2 = self.w = World(self)
        f = w2.tv()
        rel = w2.release(f)
        r = w2.scan()
        real_post = w2.qbt.post

        def ambiguous_add(path, fields, files=None):
            if path == "torrents/add":
                real_post(path, fields, files)
                raise T.TorcleanError("qBittorrent POST torrents/add: timed out")
            return real_post(path, fields, files)
        w2.qbt.post = ambiguous_add
        with mock.patch.object(T, "qbt_post", ambiguous_add):
            w2.apply(r.kv["out"], r.kv["sha256"], execute=True)
        self.assertIn("cannot prove it added it", w2.outcomes(r.kv["out"])[rel.key])
        self.assertFalse(w2.qbt.posts("torrents/delete"))
        self.assertIn(rel.infohash, w2.qbt.t)

    def test_f6_outcomes_persist_when_a_later_read_fails(self):
        w = self.w
        f = w.tv()
        rel = w.release(f)
        for c in (f"{DL}/a1.mkv", f"{DL}/a2.mkv"):
            w.write(c, c.encode())
            w.age(c)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        n = {"x": 0}

        def hook(path, params):
            if path == "torrents/info" and not params.get("includeTrackers") and not params.get("hashes"):
                n["x"] += 1
                if n["x"] == 2:                               # 1: the start's read_reserved(None); 2: the first leftover's read
                    raise T.TorcleanError("qBittorrent GET torrents/info: HTTP 502")
        w.qbt.on_get = hook
        a = w.apply(out, sha, execute=True)
        o = w.outcomes(out)
        self.assertEqual((o[rel.key], o[f.hash], o[f"{DL}/a1.mkv"], o[f"{DL}/a2.mkv"]),
                         ("added", "deferred", "failed:qBittorrent GET torrents/info: HTTP 502", "not-attempted"))
        self.assertEqual(a.rc, 1)
        w.qbt.on_get = None
        self.assertEqual(T.open_files(w.manifest(out), T.load_progress(out, sha)), [f.key])
        self.assertIn(out, w.run("status").out)

    def test_f7_applied_run_inputs_are_fixed(self):
        w = self.w
        f = w.tv()
        w.release(f)
        later = w.release(f, weight=5)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        w.apply(out, sha, execute=True)
        with open(os.path.join(out, "variants.json"), "rb") as fh:
            vbytes = fh.read()
        v = w.run("variants", "--out", out, "--fetch", later.key)
        self.assertEqual(v.rc, 1)
        self.assertIn("already applied", v.err)
        with open(os.path.join(out, "variants.json"), "rb") as fh:
            self.assertEqual(fh.read(), vbytes)
        self.assertEqual(w.finish(out, sha, execute=False).rc, 0)

    def test_f7_one_command_per_out(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        fd = os.open(r.kv["out"], os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            for argv in (["plan", "--out", r.kv["out"]], ["apply", "--out", r.kv["out"], "--sha256", r.kv["sha256"]]):
                p = w.run(*argv)
                self.assertEqual(p.rc, 1)
                self.assertIn("another torclean command is working on", p.err)
        finally:
            os.close(fd)
        self.assertEqual(w.plan(r.kv["out"]).rc, 0)

    def test_f7_checked_bytes_are_used(self):
        w = self.w
        f = w.tv()
        rel = w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        m = w.manifest(out)
        with self.assertRaisesRegex(T.TorcleanError, "changed while it was read"):
            T.apply_manifest(dict(m, policy=dict(m["policy"], no_variant="drop")), sha, out, execute=False)
        w.apply(out, sha, execute=True)
        uploaded = w.qbt.t[rel.infohash]["data"]
        self.assertEqual(T._sha(uploaded), var(m, rel.key)["torrent_sha256"])
        w2 = self.w = World(self)
        f = w2.tv()
        rel = w2.release(f)
        r = w2.scan()
        out = r.kv["out"]
        m = w2.manifest(out)
        tf = os.path.join(out, var(m, rel.key)["torrent_file"])
        state = {"n": 0}

        def swap_artifact(path, params):                     # after the precheck's reads, before the variant is written
            if path == "torrents/info" and params.get("includeTrackers") and not params.get("hashes"):
                state["n"] += 1
                if state["n"] == 2:
                    with open(tf, "ab") as fh:
                        fh.write(b"tampered")
        w2.qbt.on_get = swap_artifact
        w2.apply(out, r.kv["sha256"], execute=True)
        self.assertEqual(w2.outcomes(out)[rel.key], "skipped:artifact changed")
        self.assertFalse(w2.qbt.posts("torrents/add"))

    def test_kind_and_mode_fields(self):
        w = self.w
        f = w.tv(ep=1)
        g = w.tv(ep=2)
        same_size = w.release(f, size=f.size)                     # paired by size, not the same bytes
        pack = w.release(f, kind="pack", single=False, name="Show.S01.Pack", files=[(f.name, b"p" * 80), (g.name, b"q" * 80)])
        proven = w.release(g, same=True)
        r = w.scan()
        out = r.kv["out"]
        m = w.manifest(out)
        line = [ln for ln in w.text(out, "variants.txt").splitlines() if pack.key in ln][0]
        self.assertTrue(line.endswith("pick: no — a pack variant; this listing ranks episode variants (scan --variant-kind pack)"), line)
        bad = w.plan(out, "--pick", pack.key, ok=False)
        self.assertEqual(bad.rc, 1)
        self.assertEqual(shlex.split(bad.err.split("run a new scan: ", 1)[1]), ["scan", "--variant-kind", "pack"])
        v = w.run("variants", "--out", out, "--fetch", pack.key)
        self.assertNotIn("--pick", v.kv["next"])
        w.run(*shlex.split(v.kv["next"]))
        m = w.manifest(out)
        dl = var(m, same_size.key)
        self.assertEqual(dl["mode"], "download")
        self.assertEqual({(x["src"], x["dev"], x["ino"], x["mtime_ns"]) for x in dl["files"]}, {(None, None, None, None)})
        self.assertEqual((var(m, proven.key)["mode"], var(m, proven.key)["incomplete_root"]), ("link", None))

    def test_journal_mode_and_lock_device(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        self.assertEqual(os.stat(os.path.join(r.kv["out"], "apply.log")).st_mode & 0o777, 0o600)
        path = os.path.join(w.state, "execute.lock")
        with open(path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(f"{os.getpid()}\n/x\n")
            fh.flush()
            with open("/proc/locks") as pl:
                mine = [ln.split()[5] for ln in pl if f" {os.getpid()} " in ln and "FLOCK" in ln]
            self.assertIn(f"{T._lock_device(path)}:{os.stat(path).st_ino}", mine)
            self.assertEqual(T.lock_holder(), (os.getpid(), "/x"))
            with mock.patch.object(T, "_lock_device", lambda p: "ff:ff"):     # same inode on another device is not this lock
                self.assertIsNone(T.lock_holder())
        self.assertIsNone(T.lock_holder())

    def test_transport_timeout_follows_the_deadline(self):
        seen = []

        class Resp:
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        with mock.patch.object(T.urllib.request, "urlopen", lambda req, timeout: (seen.append(timeout), Resp())[1]):
            T._http(T.urllib.request.Request("http://x/"), "x")
            with mock.patch.object(T, "_DEADLINE", self.w.clock.t + 7):
                T._http(T.urllib.request.Request("http://x/"), "x")
        self.assertEqual(seen, [300, 7])


class Rework1Decisions(FinishBase):
    """Phase review: keep C5b's order; a real missing or replaced alias and an occupied movie path end safe, end to end."""

    def assert_untouched(self, f, out, sha, fin):
        self.assertTrue(fin.o[f.key].startswith("skipped:"), fin.o[f.key])
        self.assertFalse(self.posts("sonarr") or self.posts("radarr"))
        self.assertFalse([e for e in self.w.events if e[0] == "unlink"])
        self.assertFalse(self.w.qbt.posts("torrents/delete"))
        self.assertIn(f.hash, self.w.qbt.t)

    def test_real_alias_missing_or_replaced(self):
        for how in ("deleted", "symlink"):
            with self.subTest(how=how):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                os.unlink(w.h(f.alias))
                if how == "symlink":
                    os.symlink(w.h(f.lib), w.h(f.alias))
                w.events.clear()
                self.assert_untouched(f, out, sha, self.fin(out, sha))
                self.assertTrue(w.exists(f.lib))

    def test_real_occupied_movie_destination(self):
        w = self.w
        m, r2160, r1080, rbd = Case15Movies.film(self)
        out, sha = w.go()
        self.ready(r1080)
        dest = f"{m.movie_path}/{posixpath.basename(r1080.dst)}"
        w.write(dest, b"occupant")
        w.events.clear()
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[m.key], "skipped:companion files")
        self.assert_untouched(m, out, sha, fin)
        with open(w.h(dest), "rb") as fh:
            self.assertEqual(fh.read(), b"occupant")


class Rework1FileRecords(unittest.TestCase):
    def test_f3_every_episode_must_map_to_the_one_file(self):
        w = World(self)
        f = w.tv()
        s = w.apps["sonarr"]
        e2 = f.eid + 1
        s.episodes[e2] = {"id": e2, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": f.efid}
        dest = posixpath.join(f.folder, "new.mkv")
        w.write(f"{DL}/src/new.mkv", b"n" * 10)
        w.link(f"{DL}/src/new.mkv", dest)
        s.efiles[f.efid]["path"] = dest
        st = os.lstat(w.h(dest))
        intent = {"unseeded_key": f.key, "app": "sonarr", "source": f"{DL}/src/new.mkv", "dev": st.st_dev, "ino": st.st_ino,
                  "destination": dest, "kept": f.alias, "seriesId": 1, "episodeIds": [f.eid, e2], "movieId": None, "replaces_old_name": False}
        self.assertIsNone(T.import_verified(intent))
        s.episodes[e2]["episodeFileId"] = 0                       # only one of the two episodes is attached to the new file
        self.assertEqual(T.import_verified(intent), "verify")
        del s.episodes[e2]
        self.assertEqual(T.import_verified(intent), "verify")
        self.assertEqual(len(T._file_records("sonarr", intent)), 2)


# ================================================================ phase review v2: one test per fixed behaviour
def http_error(msg, status=None):
    e = T.TorcleanError(msg)
    if status is not None:
        e.http_status = status
    return e


class Rework2Finish(FinishBase):
    quiet_app = "radarr"

    def failing(self, s, when, err):
        """Make the app's GETs whose path satisfies `when` raise err while self.down_reads is set."""
        real = s.get
        self.down_reads = True

        def get(path, **params):
            if self.down_reads and when(path):
                raise err
            return real(path, **params)
        s.get = get

    def test_r1_unreadable_state_after_an_acknowledged_import(self):
        cases = (("status 503", "queued", lambda p: p.startswith("command/"), http_error("sonarr GET command: HTTP 503", 503)),
                 ("status timeout", "queued", lambda p: p.startswith("command/"), http_error("sonarr GET command: timed out")),
                 ("library 503", "completed", lambda p: p in ("episodefile", "episode"), http_error("sonarr GET episodefile: HTTP 503", 503)))
        for name, status, when, err in cases:
            with self.subTest(name):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                s = w.apps["sonarr"]
                s.post_status = status
                real_post = s.post

                def post(path, body):
                    resp = real_post(path, body)
                    self.failing(s, when, err)               # the app acknowledged the import; from now on its state is unreadable
                    return resp
                s.post = post
                fin = self.fin(out, sha)
                self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
                p = self.prog(out, sha)
                self.assertIn(f.key, p["intent"])
                self.assertIn(f.key, p["command"])
                self.assertEqual(p["closed"], {})
                self.assertIn(f.key, T.active_claims(w.state, None)["files"])
                self.assertIn(p["intent"][f.key]["destination"], T.active_claims(w.state, None)["paths"])
                self.assertTrue(w.exists(f.alias))
                self.down_reads = False
                if status == "queued":
                    s.complete(p["command"][f.key])
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], "swapped")
                self.assertEqual(len(s.posts), 1)                     # a later pass completes without a second POST

    def test_r1_unreadable_state_during_reconciliation(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        self.assertEqual(self.fin(out, sha).o[f.key], "pending:import running")
        for err in (http_error("sonarr GET command: HTTP 503", 503), http_error("sonarr GET command: timed out")):
            self.failing(s, lambda p: p.startswith("command"), err)
            fin = self.fin(out, sha)
            self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
            self.assertEqual(self.prog(out, sha)["closed"], {})
            self.assertIn(f.key, T.active_claims(w.state, None)["files"])
            self.down_reads = False
        s.complete(self.prog(out, sha)["command"][f.key])
        self.assertEqual(self.fin(out, sha).o[f.key], "swapped")
        self.assertEqual(len(s.posts), 1)

    def test_r5_each_status_get_has_the_command_budget(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        real = s.get
        budgets = []

        def get(path, **params):
            if path.startswith("command/"):
                budgets.append(max(1.0, T._remaining(300)))          # the timeout _http gives this request
                w.clock.t += 3                                        # a slow answer
            return real(path, **params)
        s.get = get
        fin = self.fin(out, sha)
        self.assertEqual(fin.o[f.key], "pending:import running")
        self.assertEqual(budgets[0], T.COMMAND_WAIT_S)
        self.assertTrue(all(b <= T.COMMAND_WAIT_S for b in budgets) and budgets == sorted(budgets, reverse=True), budgets)
        self.assertIsNone(T._DEADLINE)

    def drop_hook(self, f, act):
        """Run act when the old row f.hash is deleted in step 3: the survivor changes after the row work, before cleanup."""
        def hook(path, fields):
            if path == "torrents/delete" and fields["hashes"] == f.hash:
                act()
        self.w.qbt.on_post = hook

    def test_r3_survivor_lost_before_cleanup(self):
        for change in ("unregistered", "gone"):
            with self.subTest(change):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                act = (lambda: w.qbt.t[rel.infohash].update(trackers=[tr("succ.example", 4, "Torrent has been deleted.")])) \
                    if change == "unregistered" else (lambda: w.qbt.t.pop(rel.infohash))
                self.drop_hook(f, act)
                fin = self.fin(out, sha)
                self.assertEqual((fin.o[f.hash], fin.o[f.key]),
                                 ("dropped", "pending:not registered" if change == "unregistered" else "skipped:successor gone"))
                self.assertTrue(w.exists(f.alias))
                self.assertFalse([e for e in w.events if e[0] == "unlink" and e[1].startswith(w.h(DL))])   # the app's own import aside
                self.assertNotIn(f.key, self.prog(out, sha)["done"])

    def test_r3_link_survivor_without_its_library_name(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        out, sha = w.go()
        w.qbt.register(rel.infohash)
        self.drop_hook(f, lambda: os.unlink(w.h(f.lib)))
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.hash], fin.o[f.key]), ("dropped", "skipped:library changed"))
        self.assertTrue(w.exists(f.alias))
        self.assertNotIn(f.key, self.prog(out, sha)["done"])
        self.assertEqual(self.fin(out, sha).o[f.key], "skipped:closed:library changed")
        self.assertTrue(w.exists(f.alias))

    def test_r6_finish_global_read_fails(self):
        w = self.w
        (f, g), rels, out, sha = self.setup(n=2)
        w.qbt.on_get = lambda path, params: (_ for _ in ()).throw(http_error("qBittorrent GET torrents/info: HTTP 502", 502)) \
            if path == "torrents/info" and params.get("includeTrackers") and not params.get("hashes") else None
        fin = self.fin(out, sha)
        self.assertEqual(fin.rc, 1)
        self.assertIn("HTTP 502; the run stopped", fin.err)
        recs = [r for r in w.journal(out) if r["stage"] == "finish"]
        self.assertEqual([r["kind"] for r in recs if r["kind"] in ("start", "end")], ["start", "end"])
        self.assertEqual(recs[-1]["result"]["failed"], True)
        self.assertEqual(fin.o, {f.key: "not-attempted", g.key: "not-attempted", f.hash: "not-attempted", g.hash: "not-attempted"})
        self.assertFalse(self.posts())
        w.qbt.on_get = None
        self.assertEqual(set(self.fin(out, sha).o.values()), {"swapped", "dropped"})


class Rework2Apply(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def link_world(self, fail_layout=True):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        r = w.scan()
        if fail_layout:                                          # the added torrent differs: stage 1 rolls back
            w.qbt.add_hook = lambda t: t.update(category="other")
        return f, rel, r.kv["out"], r.kv["sha256"]

    def assert_links_left(self, f, rel, out, why):
        o = self.w.outcomes(out)[rel.key]
        self.assertTrue(o.startswith("failed:added torrent differs") and why in o and "links left at " + rel.root in o, o)
        self.assertEqual(self.w.ino(rel.dst), self.w.ino(f.lib))

    def test_r2_rollback_lookup_fails(self):
        w = self.w
        f, rel, out, sha = self.link_world()
        n = {"x": 0}

        def hook(path, params):
            if path == "torrents/info" and params.get("hashes") == rel.infohash:
                n["x"] += 1
                if n["x"] == 2:                              # 1: the verify after the add; 2: the rollback's lookup
                    raise http_error("qBittorrent GET torrents/info: timed out")
        w.qbt.on_get = hook
        self.assertEqual(w.apply(out, sha, execute=True).rc, 1)
        self.assert_links_left(f, rel, out, "rollback cannot tell whether torrent")
        self.assertFalse(w.qbt.posts("torrents/delete"))

    def test_r2_rollback_delete_fails_or_does_not_remove(self):
        for how in ("error", "no effect"):
            with self.subTest(how):
                w = self.w = World(self)
                f, rel, out, sha = self.link_world()
                if how == "error":
                    w.qbt.fail_delete = True
                    why = "rollback cannot tell whether torrent"
                    a = w.apply(out, sha, execute=True)
                else:
                    real = w.qbt.post
                    why = "still in the client after the rollback delete"
                    with mock.patch.object(T, "qbt_post", lambda path, fields, files=None: "" if path == "torrents/delete" else real(path, fields, files)):
                        a = w.apply(out, sha, execute=True)
                self.assertEqual(a.rc, 1)
                self.assert_links_left(f, rel, out, why)
                self.assertIn(rel.infohash, w.qbt.t)

    def test_r2_rollback_keeps_a_link_another_torrent_reserves(self):
        w = self.w
        f, rel, out, sha = self.link_world(fail_layout=False)

        def hook(t):
            t.update(category="other")
            w.qbt.add("o" * 40, "other", rel.root, [{"name": posixpath.basename(rel.dst), "size": 1, "progress": 1}])
        w.qbt.add_hook = hook
        self.assertEqual(w.apply(out, sha, execute=True).rc, 1)
        o = w.outcomes(out)[rel.key]
        self.assertTrue(o.startswith("failed:added torrent differs") and o.endswith("; links left at " + rel.root), o)
        self.assertNotIn(rel.infohash, w.qbt.t)                         # its own torrent was deleted and is verified gone
        self.assertEqual(w.ino(rel.dst), w.ino(f.lib))
        w2 = self.w = World(self)                                      # nothing reserves it: the rollback removes what it made
        f, rel, out, sha = self.link_world()
        w2.apply(out, sha, execute=True)
        self.assertEqual(w2.outcomes(out)[rel.key], "failed:added torrent differs from the approved layout")
        self.assertFalse(w2.exists(rel.root))

    def test_r4_root_made_by_someone_else(self):
        w = self.w
        f, rel, out, sha = self.link_world(fail_layout=False)
        real, n = T.check_variant, {"x": 0}

        def check(v, live, m, out_dir):
            reason = real(v, live, m, out_dir)
            n["x"] += 1
            if n["x"] == 2:                                   # add_variant's own check passed; then another process makes the root
                os.makedirs(w.h(rel.root))
            return reason
        with mock.patch.object(T, "check_variant", check):
            a = w.apply(out, sha, execute=True)
        self.assertEqual(w.outcomes(out), {rel.key: "skipped:destination exists", f.hash: "skipped:variant not applied"})
        self.assertEqual(a.rc, 0)
        self.assertEqual(os.listdir(w.h(rel.root)), [])               # nothing linked into it, and it is not removed
        self.assertFalse(w.qbt.posts())

    def test_r5_poll_timeout_is_the_smaller_budget(self):
        w, seen = self.w, []

        class Resp:
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b'{"status": "started"}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout):
            seen.append(timeout)
            w.clock.t += 4                                     # each answer takes 4 s
            return Resp()
        with mock.patch.object(T.urllib.request, "urlopen", urlopen), \
                mock.patch.object(T, "app_get", lambda app, path, **p: json.loads(T._http(T.urllib.request.Request("http://x/"), "x")[0])):
            self.assertEqual(T.poll_command("sonarr", 1, 120), "started")
            self.assertEqual(seen[0], 120)
            self.assertTrue(all(1 <= t <= 120 for t in seen) and seen == sorted(seen, reverse=True), seen)
            self.assertIsNone(T._DEADLINE)
            seen.clear()
            outer = w.clock.t + 30
            with mock.patch.object(T, "_DEADLINE", outer):         # a --wait run that ends sooner
                T.poll_command("sonarr", 1, 120)
                self.assertEqual(T._DEADLINE, outer)               # the run's own deadline is restored
            self.assertEqual(seen[0], 30)

    def test_r6_apply_global_read_fails(self):
        w = self.w
        f = w.tv()
        rel = w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        w.qbt.on_get = lambda path, params: (_ for _ in ()).throw(http_error("qBittorrent GET torrents/info: HTTP 502", 502)) \
            if path == "torrents/info" else None
        a = w.apply(out, sha, execute=True)
        self.assertEqual(a.rc, 1)
        self.assertIn("HTTP 502; the run stopped before its first target", a.err)
        recs = [x for x in w.journal(out) if x["mode"] == "execute"]
        self.assertEqual([x["kind"] for x in recs], ["start", "outcome", "outcome", "end"])
        self.assertEqual(w.outcomes(out), {rel.key: "not-attempted", f.hash: "not-attempted"})
        self.assertEqual(recs[-1]["result"], {"post_state": None, "failed": True, "error": "qBittorrent GET torrents/info: HTTP 502"})
        self.assertFalse(w.qbt.posts())
        self.assertEqual(T.open_files(w.manifest(out), T.load_progress(out, sha)), [])

    def test_r7_inventory_out_is_locked_and_fixed_once_applied(self):
        w = self.w
        f = w.tv()
        w.release(f)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            p = w.run("inventory", "--out", out)
            self.assertEqual(p.rc, 1)
            self.assertIn("another torclean command is working on", p.err)
        finally:
            os.close(fd)
        self.assertEqual(w.run("inventory", "--out", out).rc, 0)        # not applied yet: the snapshot may be retaken
        w.apply(out, sha, execute=True)
        with open(os.path.join(out, "inventory.json"), "rb") as fh:
            before = fh.read()
        p = w.run("inventory", "--out", out)
        self.assertEqual(p.rc, 1)
        self.assertIn("already applied; its inventory cannot change", p.err)
        with open(os.path.join(out, "inventory.json"), "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertFalse(os.path.exists(os.path.join(out, "inventory.json.tmp")))


# ================================================================ phase review v3: one test per fixed behaviour
REAL_QBT_GET = T.qbt_get                      # taken before any World patches it: the real API boundary


class JsonResp:
    headers = {"Content-Type": "application/json"}

    def __init__(self, body=None, exc=None):
        self.body, self.exc = body, exc

    def read(self):
        if self.exc:
            raise self.exc
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Rework3Finish(FinishBase):
    quiet_app = "radarr"

    def test_r3_2_inode_unreadable_during_observation(self):
        import errno
        for acknowledged in (False, True):
            with self.subTest(acknowledged=acknowledged):
                w = self.fresh()
                (f,), (rel,), out, sha = self.setup()
                s = w.apps["sonarr"]
                dest = posixpath.join(f.folder, posixpath.basename(rel.dst))
                down = {"on": False}
                real_lstat = os.lstat

                def lstat(p, *a, **k):
                    if down["on"] and p == w.h(dest):
                        raise OSError(errno.EIO, "Input/output error", p)
                    return real_lstat(p, *a, **k)
                if acknowledged:                                   # the app acknowledged and imported; then the disk read fails
                    real_post = s.post

                    def post(path, body):
                        resp = real_post(path, body)
                        down["on"] = True
                        return resp
                    s.post = post
                else:                                              # an intent whose POST may or may not have reached the app
                    journal_as(out, sha).rec("progress", f.key, "intent", self.intent(f, rel.dst))
                    down["on"] = True
                with mock.patch.object(T.os, "lstat", lstat):
                    fin = self.fin(out, sha)
                self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
                p = self.prog(out, sha)
                self.assertEqual(p["closed"], {})
                claims = T.active_claims(w.state, None)
                self.assertIn(f.key, claims["files"])
                self.assertIn(dest, claims["paths"])                   # the destination stays reserved
                self.assertTrue(w.exists(f.alias))
                self.assertEqual(len(s.posts), 1 if acknowledged else 0)
                down["on"] = False
                fin = self.fin(out, sha)
                self.assertEqual(fin.o[f.key], "swapped" if acknowledged else "pending:import unresolved")
                self.assertEqual(len(s.posts), 1 if acknowledged else 0)  # the next pass sends no second POST


class Rework3Apply(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def test_r3_1_replacement_during_the_reservation_read_survives(self):
        w = self.w
        f = w.tv()
        rel = w.release(f, same=True)
        r = w.scan()
        out, sha = r.kv["out"], r.kv["sha256"]
        state = {"added": False, "done": False}

        def add_hook(t):
            t.update(category="other")                      # the layout check fails: stage 1 rolls back
            state["added"] = True
        w.qbt.add_hook = add_hook

        def on_get(path, params):                           # the rollback's reservation read of the link: someone replaces it
            if state["added"] and not state["done"] and path == "torrents/info" and not params.get("includeTrackers") and not params.get("hashes"):
                state["done"] = True
                os.unlink(w.h(rel.dst))
                w.write(rel.dst, b"a replacement")
        w.qbt.on_get = on_get
        self.assertEqual(w.apply(out, sha, execute=True).rc, 1)
        self.assertTrue(state["done"])
        o = w.outcomes(out)[rel.key]
        self.assertTrue(o.startswith("failed:added torrent differs") and o.endswith("; links left at " + rel.root), o)
        with open(w.h(rel.dst), "rb") as fh:
            self.assertEqual(fh.read(), b"a replacement")
        self.assertNotIn(rel.infohash, w.qbt.t)

    def test_r3_3_polling_stops_at_the_one_deadline(self):
        w = self.w
        for wait_s, outer, cost, gets_at, ends in ((12, None, 0, [0, 5, 10], 12), (120, 7, 0, [0, 5], 7), (12, None, 2, [0, 7], 12),
                                                   (0.5, None, 0, [], 0)):
            with self.subTest(wait_s=wait_s, outer=outer, cost=cost):
                t0, seen = w.clock.t, []

                def get(app, path, **p):
                    seen.append((w.clock.t - t0, max(1.0, T._remaining(300))))   # when it starts, and the timeout _http gives it
                    w.clock.t += cost
                    return {"status": "started"}
                with mock.patch.object(T, "app_get", get), mock.patch.object(T, "_DEADLINE", None if outer is None else t0 + outer):
                    status = T.poll_command("sonarr", 1, wait_s)
                self.assertEqual(status, "queued" if not gets_at else "started")   # the last status read; never polled: still active
                self.assertEqual([round(s) for s, _ in seen], gets_at)
                self.assertTrue(all(s + timeout <= ends + 1e-9 for s, timeout in seen), seen)   # no request outlives the deadline
                self.assertAlmostEqual(w.clock.t - t0, ends)                    # it ends at the deadline, with no GET after it

    def test_r3_4_truncated_first_inventory_response(self):
        cases = (("truncated JSON", JsonResp(body=b'[{"hash": "ab')),
                 ("body cut short", JsonResp(exc=http.client.IncompleteRead(b'[{"ha', 4096))))
        for name, resp in cases:
            with self.subTest(name):
                w = self.w = World(self)
                f = w.tv()
                rel = w.release(f)
                r = w.scan()
                out, sha = r.kv["out"], r.kv["sha256"]
                first = {"x": True}

                def qget(path, **params):
                    if first["x"] and path == "torrents/info":
                        first["x"] = False
                        with mock.patch.object(T.urllib.request, "urlopen", lambda req, timeout: resp):
                            return REAL_QBT_GET(path, **params)
                    return w.qbt.get(path, **params)
                with mock.patch.object(T, "qbt_get", qget):
                    a = w.apply(out, sha, execute=True)
                self.assertEqual(a.rc, 1)
                self.assertIn("qBittorrent GET torrents/info", a.err)
                self.assertIn("the run stopped before its first target", a.err)
                recs = [x for x in w.journal(out) if x["mode"] == "execute"]
                self.assertEqual([x["kind"] for x in recs], ["start", "outcome", "outcome", "end"])
                self.assertEqual(w.outcomes(out), {rel.key: "not-attempted", f.hash: "not-attempted"})
                self.assertTrue(recs[-1]["result"]["failed"])
                self.assertFalse(w.qbt.posts())


# ================================================================ phase review v4/v5: only the status GET is bounded; no network
class HeldResp:
    """An in-process response: headers at once, the body only once `release` is set."""

    def __init__(self, body, ctype, release, reading):
        self.body, self.release, self.reading = body, release, reading
        self.headers = {"Content-Type": ctype}

    def read(self):
        self.reading.set()
        self.release.wait()
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Rework5Http(unittest.TestCase):
    def setUp(self):
        self.release, self.reading = threading.Event(), threading.Event()
        self.sent = []
        self.addCleanup(self.release_and_join)

        def urlopen(req, timeout):                               # no socket: every request ends here
            self.sent.append((req.get_method(), req.full_url))
            post = req.get_method() == "POST"
            return HeldResp(b"Ok." if post and "/api/v2/" in req.full_url else b'{"status": "completed", "id": 1}',
                            "text/plain" if post and "/api/v2/" in req.full_url else "application/json", self.release, self.reading)
        for target, name, value in ((T.urllib.request, "urlopen", urlopen), (T, "_API_KEYS", {"sonarr": "k", "radarr": "k"})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def release_and_join(self):
        self.release.set()
        for t in threading.enumerate():
            if t.name.startswith("torclean") or t.name.startswith("fixture"):
                t.join(5)
                self.assertFalse(t.is_alive(), t.name)

    def test_r5_status_caller_returns_before_the_body_is_released(self):
        t0 = time.monotonic()
        with self.assertRaisesRegex(T.TorcleanError, "sonarr GET command/1: no complete answer within"):
            T.poll_command("sonarr", 1, 1.2)                     # headers at once; the body is held past the budget
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(self.reading.is_set())
        self.assertFalse(self.release.is_set())                  # it returned while the body was still held
        self.assertIsNone(T._DEADLINE)
        self.assertEqual(self.sent, [("GET", "http://127.0.0.1:8989/api/v3/command/1")])

    def test_r5_a_timely_status_answer_is_read(self):
        self.release.set()
        self.assertEqual(T.poll_command("sonarr", 1, 1.2), "completed")

    def test_r5_posts_are_never_left_sending(self):
        baseline = set(threading.enumerate())
        results = {}
        body = {"name": "ManualImport", "importMode": "copy", "files": [{"path": "/data/downloads/x.mkv"}]}
        fixtures = [threading.Thread(target=lambda: results.__setitem__("app", T.app_post("sonarr", "command", body)), name="fixture app_post"),
                    threading.Thread(target=lambda: results.__setitem__("qbt", T.qbt_post("torrents/delete", {"hashes": "h", "deleteFiles": "false"})),
                                     name="fixture qbt_post")]
        with mock.patch.object(T, "_DEADLINE", T._clock() + 0.5):    # a bounded call would give up after its 1 s floor
            for t in fixtures:
                t.start()
            self.assertTrue(self.reading.wait(5))
            time.sleep(1.3)
            self.assertTrue(all(t.is_alive() for t in fixtures))    # the callers still wait for their own answers
            self.assertEqual(set(threading.enumerate()) - baseline - set(fixtures), set())   # nothing sends on their behalf
            self.assertEqual(results, {})
            self.release.set()
            for t in fixtures:
                t.join(5)
        self.assertEqual(results, {"app": {"status": "completed", "id": 1}, "qbt": "Ok."})
        self.assertEqual(sorted(m for m, _ in self.sent), ["POST", "POST"])
        self.assertEqual(set(threading.enumerate()) - baseline, set())


class Rework4Finish(FinishBase):
    quiet_app = "radarr"

    def test_r4_expired_status_read_keeps_the_claim(self):
        w = self.w
        (f,), (rel,), out, sha = self.setup()
        s = w.apps["sonarr"]
        s.post_status = "queued"
        real = s.get

        def get(path, **params):                                # what _http raises when the whole answer misses the budget
            if path.startswith("command/"):
                raise T.TorcleanError(f"sonarr GET {path}: no complete answer within 10 s")
            return real(path, **params)
        s.get = get
        fin = self.fin(out, sha)
        self.assertEqual((fin.o[f.key], fin.rc), ("pending:import unresolved", 0))
        p = self.prog(out, sha)
        self.assertEqual(p["closed"], {})
        self.assertIn(p["intent"][f.key]["destination"], T.active_claims(w.state, None)["paths"])
        s.get = real
        s.complete(p["command"][f.key])
        self.assertEqual(self.fin(out, sha).o[f.key], "swapped")
        self.assertEqual(len(s.posts), 1)
