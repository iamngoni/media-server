"""dubgraft web app: pick episodes from Jellyfin, ask for a dub language,
and the worker finds a donor release, downloads just that episode, grafts the
dub onto your file, installs it and rescans Jellyfin."""
import json
import os
import subprocess
import re
import shutil
import sqlite3
import threading
import time
import traceback
import unicodedata
from contextlib import closing
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

import graft

JELLYFIN = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096")
JF_KEY = os.environ["JELLYFIN_KEY"]
PROWLARR = os.environ.get("PROWLARR_URL", "http://127.0.0.1:9696")
PR_KEY = os.environ["PROWLARR_KEY"]
QBIT = os.environ.get("QBIT_URL", "http://127.0.0.1:8080")
WORK = os.environ.get("WORK_DIR", "/downloads/dubgraft")      # qBittorrent's view too
DATA = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA, "dubgraft.db")
CATEGORY = "dubgraft"
STATIC = os.path.join(os.path.dirname(__file__), "static")

LANGS = {"eng": "English", "jpn": "Japanese", "spa": "Spanish", "por": "Portuguese",
         "fra": "French", "deu": "German", "ita": "Italian", "kor": "Korean",
         "zho": "Chinese", "hin": "Hindi", "ara": "Arabic", "rus": "Russian"}
VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm")
SKIP_DIRS = re.compile(r"(^|/)(nc|ncop|nced|extras?|bonus|specials?|ova|movies?|menus?|pv|cm|trailers?)(/|$)", re.I)

app = FastAPI(title="dubgraft")
wake = threading.Event()
jf_headers = {"Authorization": f'MediaBrowser Token="{JF_KEY}"'}


# ── storage ──────────────────────────────────────────────────────────────
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    os.makedirs(DATA, exist_ok=True)
    with closing(db()) as con, con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
          id INTEGER PRIMARY KEY, item_id TEXT, series_id TEXT, series_name TEXT,
          label TEXT, lang TEXT, status TEXT, message TEXT, progress REAL DEFAULT 0,
          donor_hash TEXT, report TEXT, created TEXT, updated TEXT);
        CREATE TABLE IF NOT EXISTS donors (
          series_id TEXT, lang TEXT, info_hash TEXT, title TEXT, source TEXT,
          bad INTEGER DEFAULT 0, PRIMARY KEY (series_id, lang, info_hash));
        """)
        con.execute("UPDATE jobs SET status='queued', message='restarted' "
                    "WHERE status NOT IN ('queued','done','failed','skipped','cancelled')")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def job_update(job_id, **kw):
    kw["updated"] = now()
    cols = ", ".join(f"{k}=?" for k in kw)
    with closing(db()) as con, con:
        con.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), job_id))


# ── Jellyfin ─────────────────────────────────────────────────────────────
def jf(path, method="GET", **params):
    r = httpx.request(method, f"{JELLYFIN}{path}", params=params, headers=jf_headers, timeout=60)
    r.raise_for_status()
    return r.json() if r.content else None


def audio_of(item):
    out = []
    for s in item.get("MediaStreams") or []:
        if s.get("Type") != "Audio":
            continue
        fake = {"tags": {"language": s.get("Language") or "", "title": s.get("Title") or ""}}
        out.append(graft.stream_lang(fake) or "und")
    return out


def ep_view(i):
    return {"id": i["Id"], "name": i.get("Name"), "series": i.get("SeriesName"),
            "seriesId": i.get("SeriesId"), "season": i.get("ParentIndexNumber"),
            "episode": i.get("IndexNumber"), "episodeEnd": i.get("IndexNumberEnd"),
            "audio": audio_of(i), "path": i.get("Path")}


def rescan():
    """Every dub change ends with a Jellyfin library rescan."""
    try:
        httpx.post(f"{JELLYFIN}/Library/Refresh", headers=jf_headers, timeout=30).raise_for_status()
    except Exception as e:
        print("jellyfin rescan failed:", e)


# ── TVDB absolute numbers (via Sonarr's public metadata mirror) ──────────
_tvdb_cache = {}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def tvdb_episodes(tvdb_id):
    if tvdb_id not in _tvdb_cache:
        r = httpx.get(f"https://skyhook.sonarr.tv/v1/tvdb/shows/en/{tvdb_id}", timeout=30)
        r.raise_for_status()
        _tvdb_cache[tvdb_id] = [e for e in r.json().get("episodes", []) if e.get("seasonNumber", 0) > 0]
    return _tvdb_cache[tvdb_id]


def episode_numbers(item, series):
    """All the ways a release might number this episode."""
    nums = {"se": set(), "abs": None}
    if item.get("ParentIndexNumber") is not None and item.get("IndexNumber") is not None:
        nums["se"].add((item["ParentIndexNumber"], item["IndexNumber"]))
    tvdb_id = (series.get("ProviderIds") or {}).get("Tvdb")
    if tvdb_id:
        try:
            eps = tvdb_episodes(tvdb_id)
            name, date = norm(item.get("Name")), (item.get("PremiereDate") or "")[:10]
            fname = norm(os.path.splitext(os.path.basename(item.get("Path") or ""))[0])
            hit = next((e for e in eps if name and norm(e.get("title")) == name), None)
            if not hit:
                # title embedded in the Jellyfin name or file name; longest title wins
                inside = [e for e in eps if len(norm(e.get("title"))) >= 6
                          and (norm(e.get("title")) in name or norm(e.get("title")) in fname)]
                hit = max(inside, key=lambda e: len(norm(e.get("title"))), default=None)
            if not hit and date:
                same = [e for e in eps if e.get("airDate") == date]
                hit = same[0] if len(same) == 1 else None
            if hit:
                # Jellyfin's direct numbering is authoritative for S/E matches.
                # TVDB title matching is useful only for absolute numbering;
                # its season/episode order can differ (e.g. Naruto filler arcs).
                nums["abs"] = hit.get("absoluteEpisodeNumber")
        except Exception as e:
            print("tvdb lookup failed:", e)
    if nums["abs"] is None and item.get("ParentIndexNumber") == 1:
        nums["abs"] = item.get("IndexNumber")
    return nums


def norm_series_hint(base):
    # nothing to strip by default; kept separate so a show whose name contains
    # digits (e.g. "86") can be handled later
    return ""


def match_files(files, nums):
    """Indexes of donor files that look like this episode, best first."""
    se_res = [re.compile(rf"(?<![a-z0-9])s0*{s}\s*e0*{e}(?!\d)", re.I) for s, e in nums["se"]]
    se_res += [re.compile(rf"(?<!\d){s}x0*{e}(?!\d)", re.I) for s, e in nums["se"]]
    strong, weak = [], []
    for f in files:
        name = f["name"]
        if not name.lower().endswith(VIDEO_EXT) or SKIP_DIRS.search(os.path.dirname(name)):
            continue
        base = os.path.basename(name)
        if any(r.search(base) for r in se_res):
            strong.append(f["index"])
            continue
        if nums["abs"] is not None and not re.search(r"s\d+\s*e\d+", base, re.I):
            stripped = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", base)
            stripped = re.sub(r"\b(\d{3,4}p|[xh]\.?26[45]|10.?bit|8.?bit|\d+ch|ddp?\d\.\d|aac\d\.\d)\b", " ", stripped, flags=re.I)
            stripped = re.sub(r"^\D*?" + re.escape(norm_series_hint(base)), " ", stripped, flags=re.I)
            tokens = [int(t) for t in re.findall(r"(?<![\d.])(\d{1,4})(?![\d.])", stripped)]
            # the episode number is the first number after the show name
            if tokens and tokens[0] == nums["abs"]:
                weak.append(f["index"])
    return strong + weak


# ── Prowlarr + qBittorrent ───────────────────────────────────────────────
def prowlarr_search(series_name, lang):
    lname = LANGS[lang]
    queries = [f"{series_name} dual audio", f"{series_name} {lname} dub", f"{series_name} multi audio"]
    seen, results = set(), []
    for q in queries:
        try:
            r = httpx.get(f"{PROWLARR}/api/v1/search", params={"query": q, "type": "search"},
                          headers={"X-Api-Key": PR_KEY}, timeout=120)
            r.raise_for_status()
        except Exception as e:
            print("prowlarr search failed:", q, e)
            continue
        for x in r.json():
            h = (x.get("infoHash") or "").lower()
            key = h or x.get("guid")
            if key in seen:
                continue
            seen.add(key)
            results.append(x)
    return results


def rank_releases(results, series_name, lang, other_series):
    want = norm(series_name)
    lang_words = [w for w in graft.LANG_ALIASES.get(lang, []) if len(w) > 2]
    ranked = []
    for x in results:
        t = norm(x.get("title"))
        if want not in t or not (x.get("infoHash") or x.get("magnetUrl") or x.get("downloadUrl")):
            continue
        rest = t.replace(want, " ", 1)
        if any(o and o in rest for o in other_series):
            continue
        if not re.search(r"\b(dual|multi|dub|dubbed)\b", t) and not any(w in t for w in lang_words):
            continue
        seeders = x.get("seeders") or 0
        if seeders < 1:
            continue
        score = seeders + (200 if re.search(r"\b(complete|batch|1 \d+|001)\b", t) else 0)
        ranked.append((score, x))
    ranked.sort(key=lambda r: -r[0])
    return [x for _, x in ranked]


def qb(path, data=None, params=None):
    url = f"{QBIT}/api/v2/{path}"
    r = httpx.post(url, data=data, timeout=60) if data is not None else httpx.get(url, params=params, timeout=60)
    r.raise_for_status()
    try:
        return r.json()
    except ValueError:
        return r.text


def magnet_for(x):
    if x.get("magnetUrl", "").startswith("magnet:"):
        return x["magnetUrl"]
    h = x.get("infoHash")
    if h:
        trackers = ["udp://tracker.opentrackr.org:1337/announce", "udp://open.stealth.si:80/announce",
                    "http://nyaa.tracker.wf:7777/announce", "udp://exodus.desync.com:6969/announce"]
        from urllib.parse import quote
        return f"magnet:?xt=urn:btih:{h}" + "".join(f"&tr={quote(t, safe='')}" for t in trackers)
    return x.get("downloadUrl")


def ensure_torrent(info_hash, source):
    """Make sure the donor torrent is loaded with metadata and nothing selected."""
    info_hash = info_hash.lower()
    if not qb("torrents/info", params={"hashes": info_hash}):
        qb("torrents/add", data={"urls": source, "category": CATEGORY,
                                 "savepath": WORK, "stopped": "true", "paused": "true"})
    qb("torrents/start", data={"hashes": info_hash})
    files = []
    for _ in range(120):
        files = qb("torrents/files", params={"hash": info_hash}) or []
        if files:
            break
        time.sleep(1)
    if not files:
        raise RuntimeError("couldn't get the torrent's file list (no peers?)")
    wanted = [str(f["index"]) for f in files if f.get("priority", 0) > 0]
    if wanted:
        qb("torrents/filePrio", data={"hash": info_hash, "id": "|".join(wanted), "priority": "0"})
    return files


def drop_torrent(info_hash):
    try:
        qb("torrents/delete", data={"hashes": info_hash, "deleteFiles": "true"})
    except Exception as e:
        print("couldn't remove torrent:", e)


def find_donor(job, item, series, nums):
    """Return (info_hash, file) for a donor containing this episode in the dub."""
    with closing(db()) as con:
        known = con.execute("SELECT * FROM donors WHERE series_id=? AND lang=? AND bad=0",
                            (job["series_id"], job["lang"])).fetchall()
    tried = set()
    for d in known:
        tried.add(d["info_hash"])
        files = ensure_torrent(d["info_hash"], d["source"])
        idx = match_files(files, nums)
        if idx:
            return d["info_hash"], next(f for f in files if f["index"] == idx[0])
    job_update(job["id"], status="searching", message="searching indexers for a dub release")
    others = [norm(s["Name"]).replace(norm(series["Name"]), " ").strip()
              for s in jf("/Items", Recursive="true", IncludeItemTypes="Series",
                          searchTerm=series["Name"]).get("Items", [])
              if s["Id"] != series["Id"] and norm(series["Name"]) in norm(s["Name"])]
    releases = rank_releases(prowlarr_search(clean_name(series["Name"]), job["lang"]),
                             clean_name(series["Name"]), job["lang"], others)
    for x in releases[:6]:
        h = (x.get("infoHash") or "").lower()
        if h in tried:
            continue
        source = magnet_for(x)
        job_update(job["id"], message=f"checking release: {x['title'][:90]}")
        try:
            if not h:
                qb("torrents/add", data={"urls": source, "category": CATEGORY, "savepath": WORK,
                                         "stopped": "true", "paused": "true"})
                time.sleep(5)
                cand = [t for t in qb("torrents/info", params={"category": CATEGORY})
                        if norm(t["name"])[:30] == norm(x["title"])[:30]]
                if not cand:
                    continue
                h = cand[0]["hash"]
            files = ensure_torrent(h, source)
        except Exception as e:
            print("release failed:", x.get("title"), e)
            continue
        idx = match_files(files, nums)
        with closing(db()) as con, con:
            con.execute("INSERT OR REPLACE INTO donors VALUES (?,?,?,?,?,?)",
                        (job["series_id"], job["lang"], h, x["title"], source, 0 if idx else 1))
        if idx:
            return h, next(f for f in files if f["index"] == idx[0])
        drop_torrent(h)
    raise RuntimeError(f"no {LANGS[job['lang']]} release containing this episode was found")


def clean_name(name):
    return re.sub(r"\s*\(\d{4}\)\s*$", "", name or "").strip()


def download(job, info_hash, f):
    qb("torrents/filePrio", data={"hash": info_hash, "id": str(f["index"]), "priority": "7"})
    qb("torrents/start", data={"hashes": info_hash})
    last, last_change = -1, time.time()
    while True:
        cur = next(x for x in qb("torrents/files", params={"hash": info_hash}) if x["index"] == f["index"])
        p = cur["progress"]
        if p >= 1.0:
            # partial torrents stay in qBittorrent's incomplete folder
            t = qb("torrents/info", params={"hashes": info_hash})[0]
            roots = [t.get("download_path"), t.get("save_path"), WORK, "/downloads/incomplete"]
            path = next((os.path.join(r, f["name"]) for r in roots
                         if r and os.path.exists(os.path.join(r, f["name"]))), None)
            if path:
                break
        if p > last:
            last, last_change = p, time.time()
            job_update(job["id"], status="downloading", progress=round(p * 100, 1),
                       message=f"downloading {os.path.basename(f['name'])} ({f['size'] / 1e6:.0f} MB)")
        if time.time() - last_change > 1800:
            raise RuntimeError("download stalled for 30 minutes")
        if job_cancelled(job["id"]):
            raise RuntimeError("cancelled")
        time.sleep(4)
    qb("torrents/stop", data={"hashes": info_hash})
    return path


def job_cancelled(job_id):
    with closing(db()) as con:
        r = con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
    return r and r["status"] == "cancelled"


# ── multi-episode files ──────────────────────────────────────────────────
def multi_episode_numbers(item, series):
    """For a file spanning several episodes (e.g. S01E26-E27), the numbers of each one, in order."""
    start, end = item.get("IndexNumber"), item.get("IndexNumberEnd")
    if start is None or not end or end <= start:
        return None
    out = []
    for e in range(start, end + 1):
        sub = dict(item, IndexNumber=e, IndexNumberEnd=None, Name="", PremiereDate="", Path="")
        nums = episode_numbers(sub, series)
        if nums["abs"] is not None and e != start:
            # keep absolute numbering consistent with the first episode's
            first = out[0]["abs"] if out and out[0]["abs"] is not None else None
            if first is not None:
                nums["abs"] = first + (e - start)
        out.append(nums)
    return out


def concat_donors(paths, dst):
    """Join the donor episodes end to end (all audio streams) so they line up with the combined file."""
    lst = dst + ".txt"
    with open(lst, "w") as fh:
        for p in paths:
            fh.write("file '" + p.replace("'", "'\\''") + "'\n")
    base = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
            "-map", "0:a", "-map_metadata", "0"]
    try:
        r = subprocess.run(base + ["-c", "copy", dst], capture_output=True, text=True)
        if r.returncode != 0:
            r = subprocess.run(base + ["-c:a", "flac", dst], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("couldn't join the donor episodes: " + r.stderr.strip()[-300:])
    finally:
        os.remove(lst)
    return dst


def multi_episode_donor(job, item, series, multi, info_hash, first_file, out_dir):
    """Download every episode the file covers and join them into one donor track."""
    parts = [download(job, info_hash, first_file)]
    for nums in multi[1:]:
        files = qb("torrents/files", params={"hash": info_hash})
        idx = [i for i in match_files(files, nums) if i != first_file["index"]]
        if idx:
            h, f = info_hash, next(x for x in files if x["index"] == idx[0])
        else:
            h, f = find_donor(dict(job), item, series, nums)
            if h != info_hash:
                with closing(db()) as con, con:
                    con.execute("UPDATE jobs SET donor_hash=? WHERE id=?", (h, job["id"]))
        parts.append(download(job, h, f))
    if len(set(parts)) == 1:
        # the release already ships these episodes as one file
        return parts[0]
    job_update(job["id"], status="preparing",
               message=f"joining {len(parts)} episodes from the dub release")
    return concat_donors(parts, os.path.join(out_dir, f"job{job['id']}-donor.mkv"))


# ── install ──────────────────────────────────────────────────────────────
def install(target, output, series_name):
    backup_dir = os.path.join(WORK, "originals", clean_name(series_name))
    os.makedirs(backup_dir, exist_ok=True)
    backup = os.path.join(backup_dir, os.path.basename(target))
    if not os.path.exists(backup):
        shutil.copy2(target, backup)
    if os.path.getsize(backup) != os.path.getsize(target):
        raise RuntimeError("backup size mismatch; original left untouched")
    need = os.path.getsize(output) - os.path.getsize(target) + 512 * 1024 ** 2
    if shutil.disk_usage(os.path.dirname(target)).free < need:
        raise RuntimeError("not enough free space on the media drive")
    final = os.path.splitext(target)[0] + ".mkv"
    tmp = final + ".dubgraft-tmp"
    shutil.copyfile(output, tmp)
    os.replace(tmp, final)
    if final != target:
        os.remove(target)
    return final


# ── worker ───────────────────────────────────────────────────────────────
def next_job():
    with closing(db()) as con:
        return con.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()


def donor_still_needed(info_hash):
    with closing(db()) as con:
        return con.execute("SELECT 1 FROM jobs WHERE donor_hash=? AND status='queued'",
                           (info_hash,)).fetchone() is not None


def process(job):
    jid = job["id"]
    job_update(jid, status="preparing", message="looking up episode", progress=0)
    found = jf("/Items", Ids=job["item_id"], Fields="Path,MediaStreams,ProviderIds,PremiereDate")["Items"]
    if not found:
        raise RuntimeError("episode no longer exists in Jellyfin")
    item = found[0]
    target = item["Path"]
    if not os.path.exists(target):
        raise RuntimeError(f"file not found: {target}")
    if graft.has_language(target, job["lang"]):
        job_update(jid, status="skipped", message=f"already has {LANGS[job['lang']]} audio")
        return
    series = jf("/Items", Ids=item["SeriesId"], Fields="ProviderIds")["Items"][0]
    nums = episode_numbers(item, series)
    out_dir = os.path.join(WORK, "out")
    os.makedirs(out_dir, exist_ok=True)
    output = os.path.join(out_dir, f"job{jid}.mkv")

    multi = multi_episode_numbers(item, series)
    info_hash, f = find_donor(dict(job), item, series, multi[0] if multi else nums)
    job_update(jid, donor_hash=info_hash)
    # tag queued jobs for this series so the donor isn't deleted between them
    with closing(db()) as con, con:
        con.execute("UPDATE jobs SET donor_hash=? WHERE series_id=? AND lang=? AND status='queued'",
                    (info_hash, job["series_id"], job["lang"]))
    if multi:
        donor = multi_episode_donor(job, item, series, multi, info_hash, f, out_dir)
    else:
        donor = download(job, info_hash, f)

    try:
        job_update(jid, status="aligning", progress=0, message="analysing audio")
        try:
            report = graft.graft(target, donor, output, job["lang"],
                                 progress=lambda m: job_update(jid, message=m))
        except graft.GraftError:
            if multi:
                raise
            # maybe we picked the wrong file in the release: try the other candidates
            files = qb("torrents/files", params={"hash": info_hash})
            alts = [i for i in match_files(files, nums) if i != f["index"]][:2]
            if not alts:
                raise
            last_err = None
            for i in alts:
                alt = next(x for x in files if x["index"] == i)
                donor = download(job, info_hash, alt)
                try:
                    report = graft.graft(target, donor, output, job["lang"],
                                         progress=lambda m: job_update(jid, message=m))
                    break
                except graft.GraftError as e:
                    last_err = e
            else:
                raise last_err
        job_update(jid, status="installing", message="installing", report=json.dumps(report))
        final = install(target, output, job["series_name"])
        rescan()
        sync = report.get("sync") or {}
        note = (f"done · aligned {report['coverage']:.0%}"
                + (f" · {sync['in_sync']:.0%} in sync" if sync.get("in_sync") is not None else ""))
        job_update(jid, status="done", progress=100, message=note)
        print(f"job {jid}: installed {final}")
    finally:
        for leftover in (output, os.path.join(out_dir, f"job{jid}-donor.mkv")):
            if os.path.exists(leftover):
                os.remove(leftover)
        if not donor_still_needed(info_hash):
            drop_torrent(info_hash)


def worker():
    while True:
        job = next_job()
        if not job:
            wake.wait(30)
            wake.clear()
            continue
        try:
            process(job)
        except Exception as e:
            traceback.print_exc()
            if not job_cancelled(job["id"]):
                job_update(job["id"], status="failed", message=str(e)[:400])
            if job["donor_hash"] and not donor_still_needed(job["donor_hash"]):
                drop_torrent(job["donor_hash"])


# ── API ──────────────────────────────────────────────────────────────────
class JobRequest(BaseModel):
    item_ids: list[str]
    lang: str


@app.on_event("startup")
def startup():
    init_db()
    threading.Thread(target=worker, daemon=True).start()


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/api/languages")
def languages():
    return [{"code": k, "name": v} for k, v in LANGS.items()]


@app.get("/api/search")
def search(q: str):
    if len(q.strip()) < 2:
        return {"series": [], "episodes": []}
    series = jf("/Items", Recursive="true", IncludeItemTypes="Series", searchTerm=q, Limit=12,
                Fields="ProductionYear")["Items"]
    eps = jf("/Items", Recursive="true", IncludeItemTypes="Episode", searchTerm=q, Limit=25,
             Fields="Path,MediaStreams")["Items"]
    return {"series": [{"id": s["Id"], "name": s["Name"], "year": s.get("ProductionYear")} for s in series],
            "episodes": [ep_view(e) for e in eps]}


@app.get("/api/series/{series_id}")
def series_episodes(series_id: str):
    s = jf("/Items", Ids=series_id, Fields="ProductionYear")["Items"]
    if not s:
        raise HTTPException(404)
    eps = jf("/Items", ParentId=series_id, Recursive="true", IncludeItemTypes="Episode",
             Fields="Path,MediaStreams", SortBy="ParentIndexNumber,IndexNumber")["Items"]
    return {"id": series_id, "name": s[0]["Name"], "year": s[0].get("ProductionYear"),
            "episodes": [ep_view(e) for e in eps if e.get("LocationType") != "Virtual"]}


@app.get("/api/image/{item_id}")
def image(item_id: str):
    r = httpx.get(f"{JELLYFIN}/Items/{item_id}/Images/Primary", params={"maxHeight": 360, "quality": 85},
                  headers=jf_headers, timeout=30)
    if r.status_code != 200:
        raise HTTPException(404)
    return Response(r.content, media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "max-age=86400"})


@app.post("/api/jobs")
def create_jobs(req: JobRequest):
    if req.lang not in LANGS:
        raise HTTPException(400, "unknown language")
    items = jf("/Items", Ids=",".join(req.item_ids), Fields="Path")["Items"]
    created = 0
    with closing(db()) as con, con:
        for i in sorted(items, key=lambda i: (i.get("ParentIndexNumber") or 0, i.get("IndexNumber") or 0)):
            dup = con.execute("SELECT 1 FROM jobs WHERE item_id=? AND lang=? AND status NOT IN "
                              "('failed','cancelled','skipped','done')", (i["Id"], req.lang)).fetchone()
            if dup:
                continue
            label = f"S{i.get('ParentIndexNumber') or 0:02d}E{i.get('IndexNumber') or 0:02d} · {i.get('Name')}"
            con.execute("INSERT INTO jobs (item_id, series_id, series_name, label, lang, status, message,"
                        " created, updated) VALUES (?,?,?,?,?,?,?,?,?)",
                        (i["Id"], i.get("SeriesId"), i.get("SeriesName"), label, req.lang,
                         "queued", "waiting", now(), now()))
            created += 1
    wake.set()
    return {"created": created}


@app.get("/api/jobs")
def list_jobs():
    with closing(db()) as con:
        rows = con.execute("SELECT id, item_id, series_name, label, lang, status, message, progress, "
                           "created, updated FROM jobs ORDER BY id DESC LIMIT 300").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/jobs/{job_id}/retry")
def retry(job_id: int):
    job_update(job_id, status="queued", message="waiting", progress=0)
    wake.set()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: int):
    job_update(job_id, status="cancelled", message="cancelled")
    return {"ok": True}


@app.post("/api/jobs/clear")
def clear():
    with closing(db()) as con, con:
        con.execute("DELETE FROM jobs WHERE status IN ('done','skipped','cancelled','failed')")
    return {"ok": True}


@app.get("/healthz")
def health():
    return {"ok": True}
