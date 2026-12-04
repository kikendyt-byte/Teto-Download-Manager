"""T Download Manager - download engine.

Multi-connection downloads (HTTP Range), pause / resume, speed limit, persistent list.
Pure Python + requests; no GUI code in here.
"""
import datetime, json, os, re, socket, threading, time, urllib.parse
from pathlib import Path
import requests

CHUNK = 128 * 1024
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TetoDM/1.0"

# One shared session: connections to the same server are reused (no new TCP / TLS handshake for every segment or retry).
# "identity": the file is sent as it is. A compressed answer would be decoded in Python (CPU) and byte ranges would not match.
SESSION = requests.Session()
SESSION.headers.update({"Accept-Encoding": "identity"})
_ad = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=64, max_retries=0)
SESSION.mount("http://", _ad); SESSION.mount("https://", _ad)
DATA_DIR = Path(os.environ.get("APPDATA") or Path.home() / ".config") / "TetoDM"
DEFAULTS = {"dir": str(Path.home() / "Downloads"), "oneAtATime": True, "maxActive": 1, "segments": 16, "limitOn": False, "limitKB": 1024,
            "schedOn": False, "schedStart": "01:00", "schedEnd": "07:00",
            "autoRetry": True, "retryMin": 10}      # autoRetry: when the internet drops, wait and carry on by itself. retryMin: how long to wait on normal days (with the schedule on she never gives up)


class HttpErr(Exception):
    pass


class NetErr(Exception):
    """No answer from the server (internet down / server busy): worth waiting for, not a real failure."""


def transient(msg):
    msg = str(msg)
    return msg == "Connection failed" or msg.startswith("HTTP 5") or msg.startswith("HTTP 429")


def safe_name(n):
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", n).strip(" .")
    return n or "file"


def name_from_headers(r, url):
    cd = r.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=(?:UTF-8|utf-8)''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
    if m:
        return safe_name(urllib.parse.unquote(m.group(1)))
    p = urllib.parse.urlparse(r.url or url)
    return safe_name(urllib.parse.unquote(p.path.rstrip("/").split("/")[-1]) or p.hostname or "file")


def unique(path):
    p, i = Path(path), 1
    while p.exists() or Path(str(p) + ".part").exists():
        p = Path(path).with_name(f"{Path(path).stem} ({i}){Path(path).suffix}")
        i += 1
    return p


class Limiter:
    """One global speed limit shared by every connection."""
    def __init__(self):
        self.rate, self.nxt, self.lock = 0, 0.0, threading.Lock()

    def wait(self, n):
        if not self.rate:
            return
        with self.lock:
            now = time.monotonic()
            t = max(self.nxt, now)
            self.nxt = t + n / self.rate
        if t > now:
            time.sleep(t - now)


class Item:
    def __init__(self, d):
        self.id = d["id"]; self.url = d["url"]; self.name = d.get("name", "file")
        self.path = d.get("path", ""); self.size = d.get("size", 0); self.state = d.get("state", "queued")
        self.error = d.get("error", ""); self.added = d.get("added", time.time() * 1000)
        self.segs = d.get("segs", []); self.ranged = d.get("ranged", False); self.final = d.get("final", "")
        self.speed = 0.0; self.stop = None; self.worker = None; self._last = (time.monotonic(), self.done)

    @property
    def done(self):
        return self.size if self.state == "done" else sum(max(0, s[2] - s[0]) for s in self.segs)

    def save_dict(self):
        return {k: getattr(self, k) for k in ("id", "url", "name", "path", "size", "state", "error", "added", "segs", "ranged", "final")}

    def view(self):
        return {"id": self.id, "url": self.url, "name": self.name, "size": self.size, "done": self.done,
                "speed": self.speed if self.state == "active" else 0, "state": self.state, "error": self.error,
                "added": self.added}


class Manager:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.limiter = Limiter()
        self.settings = dict(DEFAULTS)
        self.on_event = None                 # optional callback(kind, more): kind = "done" | "error", more = other files still waiting / running
        self.items = []
        self.dying = []                      # workers of removed items that are still finishing their last chunk
        self._saved = 0.0
        try:
            self.settings.update(json.loads((DATA_DIR / "settings.json").read_text("utf-8")))
        except Exception:
            pass
        self.settings["oneAtATime"], self.settings["maxActive"] = True, 1     # always exactly ONE file at a time
        self.apply_settings()
        try:
            for d in json.loads((DATA_DIR / "items.json").read_text("utf-8")):
                it = Item(d)
                if it.state in ("active",):
                    it.state = "queued" if self.settings.get("schedOn") else "paused"
                self.items.append(it)
        except Exception:
            pass
        self.pump()
        threading.Thread(target=self._scheduler, daemon=True).start()

    # ---------- settings ----------
    def apply_settings(self):
        s = self.settings
        self.limiter.rate = int(s["limitKB"]) * 1024 if s.get("limitOn") else 0

    # ---------- schedule (download only between schedStart and schedEnd) ----------
    @staticmethod
    def _mins(t, fallback):
        try:
            h, m = str(t).split(":")[:2]
            return (int(h) % 24) * 60 + int(m) % 60
        except Exception:
            return fallback

    def in_window(self, now=None):
        s = self.settings
        if not s.get("schedOn"):
            return True
        a, b = self._mins(s.get("schedStart"), 60), self._mins(s.get("schedEnd"), 420)
        n = now if now is not None else datetime.datetime.now().hour * 60 + datetime.datetime.now().minute
        if a == b:
            return True                      # same start and end = no restriction
        return a <= n < b if a < b else (n >= a or n < b)   # a > b means the window crosses midnight

    def _tick(self):
        """Called every few seconds: stop active downloads when the window closes, start queued ones when it opens."""
        with self.lock:
            if not self.in_window():
                changed = False
                for it in self.items:
                    if it.state == "active":
                        if it.stop: it.stop.set()
                        it.state = "queued"; it.speed = 0; changed = True   # waits for the next window, resumes by itself
                if changed:
                    self.save()
                return
            if self.settings.get("schedOn"):
                # Schedule mode: a file that failed because of the network / a busy server is queued again by itself
                # (at most once a minute per file). Permanent errors (404, access denied ...) stay as they are.
                now = time.monotonic()
                for it in self.items:
                    if it.state == "error" and self._retryable(it.error) and now >= getattr(it, "_retry_at", 0.0):
                        it.state, it.error = "queued", ""
                        it._retry_at = now + 60
        self.pump()

    @staticmethod
    def _retryable(err):
        e = str(err or "")
        if e in ("Not Found", "Access Denied", "Server stopped supporting resume"): return False
        if e.startswith("HTTP 4") and e != "HTTP 429": return False
        return True

    def _scheduler(self):
        while True:
            time.sleep(2)
            try:
                self._tick()
            except Exception:
                pass

    def set_settings(self, d):
        for k in DEFAULTS:
            if k in d:
                self.settings[k] = type(DEFAULTS[k])(d[k]) if not isinstance(DEFAULTS[k], bool) else bool(d[k])
        for k in ("schedStart", "schedEnd"):
            if not re.match(r"^\d{1,2}:\d{2}$", str(self.settings[k])):
                self.settings[k] = DEFAULTS[k]
        self.settings["oneAtATime"], self.settings["maxActive"] = True, 1
        self.settings["retryMin"] = max(1, min(1440, int(self.settings["retryMin"])))
        self.apply_settings()
        (DATA_DIR / "settings.json").write_text(json.dumps(self.settings), "utf-8")
        self._tick()

    # ---------- list ----------
    def save(self):
        with self.lock:
            tmp = DATA_DIR / "items.tmp"
            tmp.write_text(json.dumps([i.save_dict() for i in self.items]), "utf-8")
            os.replace(tmp, DATA_DIR / "items.json")
        self._saved = time.monotonic()

    def snapshot(self):
        now = time.monotonic()
        with self.lock:
            for it in self.items:
                if it.state == "active":
                    t0, d0 = it._last
                    if now - t0 >= 0.4:
                        sp = (it.done - d0) / (now - t0)
                        it.speed = sp if it.speed == 0 else it.speed * 0.5 + sp * 0.5
                        it._last = (now, it.done)
                else:
                    it.speed = 0; it._last = (now, it.done)
            out = [i.view() for i in self.items]
            waiting = [i.id for i in reversed(self.items) if i.state == "queued"]   # oldest first = next to start
            pos = {iid: n + 1 for n, iid in enumerate(waiting)}
            for v in out:
                v["qpos"] = pos.get(v["id"], 0)
            if any(i.state == "active" for i in self.items) and now - self._saved > 3:
                self.save()
        return out

    def get(self, id):
        return next((i for i in self.items if i.id == id), None)

    # ---------- control ----------
    def add_many(self, urls):
        """Add several links at once. The first link is the oldest in the queue, so it downloads first."""
        made = []
        base = time.time() * 1000
        with self.lock:
            for url in urls:
                url = str(url).strip()
                if not re.match(r"^https?://", url, re.I):
                    continue
                nid = max([i.id for i in self.items] + [0]) + 1
                p = urllib.parse.urlparse(url)
                name = safe_name(urllib.parse.unquote(p.path.rstrip("/").split("/")[-1]) or p.hostname)
                it = Item({"id": nid, "url": url, "name": name, "state": "queued", "added": base - len(made)})   # link 1 looks newest, so it is listed first
                self.items.insert(0, it)
                made.append(it)
        self.pump(); self.save()
        return [i.view() for i in made]

    def add(self, url):
        r = self.add_many([url])
        if not r:
            raise ValueError("Only http(s) links are supported")
        return r[0]

    # A "slot" is taken while a file is active OR while its worker thread is still alive (a just-paused worker may need a moment
    # to notice the stop).  This is what guarantees that two files are never downloaded at the same time.
    @staticmethod
    def _alive(it):
        return it.worker is not None and it.worker.is_alive()

    def _busy(self):
        self.dying = [t for t in self.dying if t.is_alive()]
        return sum(1 for i in self.items if i.state == "active" or self._alive(i)) + len(self.dying)

    def pump(self):
        with self.lock:
            if not self.in_window():
                return                       # outside the scheduled hours: everything waits in the queue
            if self._busy() >= 1:
                return                       # exactly one download at a time
            for it in reversed(self.items):          # oldest first: link 1, then link 2, ...
                if it.state == "queued" and not self._alive(it):
                    it.state = "active"; it.error = ""
                    it.stop = threading.Event()
                    t = threading.Thread(target=self._run, args=(it, it.stop), daemon=True)
                    it.worker = t; t.start()
                    break

    def _pause_one(self, it):
        if it and it.state in ("active", "queued"):
            if it.stop: it.stop.set()
            it.state = "paused"; it.speed = 0

    def _resume_one(self, it):
        if it and it.state in ("paused", "error", "added"):
            it.state = "queued"; it.error = ""

    def pause_many(self, ids):
        with self.lock:
            for i in ids:
                self._pause_one(self.get(i))
        self.pump(); self.save()

    def resume_many(self, ids):
        with self.lock:
            for i in ids:
                self._resume_one(self.get(i))
        self.pump(); self.save()

    def pause(self, id): self.pause_many([id])
    def resume(self, id): self.resume_many([id])
    def pause_all(self): self.pause_many([i.id for i in list(self.items)])
    def resume_all(self): self.resume_many([i.id for i in list(self.items)])

    def remove(self, id, delete_files=False):
        with self.lock:
            it = self.get(id)
            if not it:
                return
            if it.stop: it.stop.set()
            self.items.remove(it)
            w = it.worker
            if w is not None and w.is_alive():
                self.dying.append(w)
        if delete_files:
            def cleanup():                       # wait until the worker has released the file, then delete it
                if w: w.join(45)
                for p in (it.path, it.path + ".part"):
                    try: os.remove(p)
                    except OSError: pass
            threading.Thread(target=cleanup, daemon=True).start()
        self.pump(); self.save()

    def shutdown(self):
        for it in self.items:
            if it.stop: it.stop.set()
        time.sleep(0.4); self.save()

    # ---------- the actual download ----------
    def _probe(self, it, stop):
        r = None
        for attempt in range(4):                 # busy servers (429 / 5xx) and short network hiccups are retried
            try:
                r = SESSION.get(it.url, headers={"User-Agent": UA, "Range": "bytes=0-"}, stream=True, timeout=(15, 30), allow_redirects=True)
            except requests.RequestException:
                r = None
            if stop.is_set():
                if r is not None: r.close()
                return False
            if r is not None and r.status_code not in (429, 500, 502, 503, 504):
                break
            if r is not None: r.close(); r = None
            if attempt < 3 and stop.wait(2 * (attempt + 1)):
                return False
        if r is None:
            raise NetErr("Connection failed")
        try:
            if r.status_code in (401, 403): raise HttpErr("Access Denied")
            if r.status_code == 404: raise HttpErr("Not Found")
            if r.status_code not in (200, 206): raise HttpErr(f"HTTP {r.status_code}")
            it.final = r.url
            it.ranged = r.status_code == 206
            if it.ranged:
                m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
                total = int(m.group(1)) if m else 0
            else:
                total = int(r.headers.get("Content-Length") or 0)
            it.size = total
            it.name = name_from_headers(r, it.url)
        finally:
            r.close()
        folder = Path(self.settings["dir"]); folder.mkdir(parents=True, exist_ok=True)
        it.path = str(unique(folder / it.name)); it.name = Path(it.path).name
        with open(it.path + ".part", "wb"):
            pass
        n = 1
        if it.ranged and total > 0:
            n = max(1, min(int(self.settings["segments"]), total // (1024 * 1024) or 1))
        if total > 0:
            step = total // n
            it.segs = [[k * step, (k + 1) * step - 1 if k < n - 1 else total - 1, k * step] for k in range(n)]
        else:
            it.segs = [[0, -1, 0]]
        return True

    def _seg(self, it, seg, stop, abort, errs):
        tries, part, last = 0, it.path + ".part", ""
        while not stop.is_set() and not abort.is_set() and (seg[1] < 0 or seg[2] <= seg[1]):
            try:
                h = {"User-Agent": UA}
                if not it.ranged:
                    seg[2] = seg[0]              # server can't resume: start this file again from the beginning
                if it.ranged:
                    h["Range"] = f"bytes={seg[2]}-{seg[1] if seg[1] >= 0 else ''}"
                with SESSION.get(it.final or it.url, headers=h, stream=True, timeout=(15, 30)) as r:
                    if r.status_code in (401, 403): raise HttpErr("Access Denied")
                    if r.status_code in (404, 410): raise HttpErr("Not Found")
                    if r.status_code not in (200, 206): raise RuntimeError(f"HTTP {r.status_code}")      # 429 / 5xx: wait and try again
                    if it.ranged and r.status_code != 206: raise HttpErr("Server stopped supporting resume")
                    with open(part, "r+b") as f:
                        f.seek(seg[2])
                        if not it.ranged: f.truncate(seg[0])
                        for chunk in r.iter_content(CHUNK):
                            if stop.is_set() or abort.is_set(): return
                            if seg[1] >= 0: chunk = chunk[: seg[1] - seg[2] + 1]
                            if it.error: it.error = ""            # data flows again: no more "waiting" label
                            f.write(chunk); seg[2] += len(chunk)
                            self.limiter.wait(len(chunk))
                            if seg[1] >= 0 and seg[2] > seg[1]: break
                if seg[1] < 0:
                    seg[1] = seg[2] - 1          # unknown length: finished when the stream ends
                tries = 0
            except HttpErr as e:
                errs.append(str(e)); abort.set(); return      # a fatal error: stop the other connections of this file too
            except Exception as e:
                last = str(e) if str(e).startswith("HTTP ") else "Connection failed"
                if self.settings.get("autoRetry", True): it.error = "Waiting for internet..."      # shown at once, not only after the retries
                tries += 1
                if tries > 6:
                    errs.append(last); abort.set(); return
                stop.wait(min(2 * tries, 8))

    def _mine(self, it, stop):
        """True only while this worker is still the one that owns the item (it was not paused / replaced / removed)."""
        return it.stop is stop and not stop.is_set() and it in self.items

    def _emit(self, kind, it):
        cb = self.on_event
        if not cb: return
        try:
            with self.lock:
                more = any(i is not it and i.state in ("queued", "active") for i in self.items)
            cb(kind, more)
        except Exception:
            pass

    def _fail(self, it, stop, text):
        hit = False
        with self.lock:
            if self._mine(it, stop):
                it.state, it.error = "error", text
                hit = True
        if hit: self._emit("error", it)

    # ---------- internet drops: wait, then carry on with the SAME file (the queue order is kept) ----------
    def _patience(self):
        """How long (seconds) one internet outage may last before the file fails. None = never give up (schedule on = nobody is watching)."""
        s = self.settings
        if not s.get("autoRetry", True): return 0
        if s.get("schedOn"): return None
        return max(1, int(s.get("retryMin", 10))) * 60

    @staticmethod
    def _reachable(it):
        try:
            p = urllib.parse.urlparse(it.final or it.url)
            socket.create_connection((p.hostname, p.port or (443 if p.scheme == "https" else 80)), timeout=4).close()
            return True
        except Exception:
            return False

    def _wait_net(self, it, stop, outage):
        """Sleep until the server can be reached again. True = try again now, False = stopped or out of patience."""
        pat = self._patience()
        if outage["since"] is None: outage["since"] = time.monotonic()
        outage["n"] += 1
        late = lambda: pat is not None and time.monotonic() - outage["since"] > pat
        if late(): return False
        it.error = "Waiting for internet..."
        t_end = time.monotonic() + min(3 * outage["n"], 20)         # short pause first, a little longer each time
        while True:
            if stop.wait(1.0): return False
            if late(): return False
            if time.monotonic() >= t_end and self._reachable(it):
                return True
            if time.monotonic() >= t_end: t_end = time.monotonic() + 2

    def _run(self, it, stop):
        try:
            outage = {"since": None, "n": 0}
            if not it.segs or not os.path.exists(it.path + ".part"):
                it.segs = []
                while True:
                    try:
                        ok = self._probe(it, stop)
                        break
                    except NetErr as e:                  # could not even connect: wait for the internet, then ask again
                        if stop.is_set(): return
                        if not self._wait_net(it, stop, outage):
                            if stop.is_set(): return
                            raise HttpErr(str(e))
                if not ok:
                    return                       # paused / removed while connecting
                outage = {"since": None, "n": 0}
            if stop.is_set():
                return
            while True:
                it.error = ""
                before = it.done
                errs, abort = [], threading.Event()
                ts = [threading.Thread(target=self._seg, args=(it, s, stop, abort, errs), daemon=True) for s in it.segs]
                [t.start() for t in ts]; [t.join() for t in ts]
                if errs and transient(errs[0]) and not stop.is_set() and self._mine(it, stop):
                    if it.done > before or outage["since"] is None:
                        outage = {"since": None, "n": 0}     # it moved since the last try: this is a NEW outage
                    if self._wait_net(it, stop, outage):
                        continue                     # internet is back: the segments go on from where they stopped
                    if stop.is_set(): return
                break
            kind = None
            with self.lock:
                if not self._mine(it, stop):
                    return                       # paused / removed: pause() already set the state, do not overwrite it
                if errs:
                    it.state, it.error = "error", errs[0]
                    kind = "error"
                else:
                    it.error = ""
                    if not it.size: it.size = it.done
                    os.replace(it.path + ".part", it.path)
                    it.state = "done"
                    kind = "done"
            if kind: self._emit(kind, it)
        except HttpErr as e:
            self._fail(it, stop, str(e))
        except Exception as e:
            self._fail(it, stop, (str(e) or "Error")[:80])
        finally:
            it.speed = 0
            with self.lock:                      # free the slot, then start the next file in the queue
                me = threading.current_thread()
                if it.worker is me: it.worker = None
                if me in self.dying: self.dying.remove(me)
            self.pump(); self.save()
