"""T DM <-> browser extension bridge.

A tiny HTTP server that listens on 127.0.0.1 ONLY (never on the network). The Chrome / Edge / Brave extension in the
"extension" folder talks to it:

    GET  /ping   -> {"ok": true, "app": "TetoDM", ...}     (the extension uses it to show "connected" / "not connected")
    POST /add    -> {"urls": [...], "show": true}           (the extension sends links, T DM starts downloading them)

Safety:
  * only 127.0.0.1 / localhost is accepted in the Host header (blocks DNS-rebinding),
  * /add needs the custom header "X-TetoDM" - a normal web page cannot send it, because the browser would first send a
    CORS "preflight" and we answer that only for OUR extension (EXT_ID below, fixed by the "key" in extension/manifest.json),
  * only http(s) links are accepted (Manager.add_many already filters them).
"""
import json, os, shutil, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from downloader import DATA_DIR

EXT_ID = "liiljapgiepmlkmdhifdnnbchmikpddl"          # the id of the extension (stable: manifest.json has a fixed "key")
EXT_ORIGIN = "chrome-extension://" + EXT_ID

# ---- Chrome Web Store / Edge Add-ons: the REAL one-click install ------------------------------------------------------
# After you publish the extension (read STORE_PUBLISH.txt) paste the id the store gave you here (32 letters), or put it in
# %APPDATA%\TetoDM\extension_store.json like {"chrome": "abcd...", "edge": "abcd..."} (no rebuild needed).
# While these are empty the app uses the manual "Load unpacked" way, which still works.
STORE_IDS = {"chrome": "", "edge": ""}
STORE_URLS = {"chrome": "https://chromewebstore.google.com/detail/%s",
              "edge": "https://microsoftedge.microsoft.com/addons/detail/%s"}


def load_store_ids():
    ids = dict(STORE_IDS)
    try:
        j = json.loads((DATA_DIR / "extension_store.json").read_text(encoding="utf-8"))
        for k in ("chrome", "edge"):
            if isinstance(j.get(k), str): ids[k] = j[k].strip()
    except Exception:
        pass
    return {k: v for k, v in ids.items() if len(v) == 32 and v.isalpha() and v.islower()}


def copy_text(text):
    """Put text on the clipboard (so the person can just paste the folder path in Chrome's 'Load unpacked' window)."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
            k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]; k32.GlobalAlloc.restype = ctypes.c_void_p
            k32.GlobalLock.argtypes = [ctypes.c_void_p]; k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            u32.OpenClipboard.argtypes = [wintypes.HWND]
            u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]; u32.SetClipboardData.restype = ctypes.c_void_p
            data = (text + "\0").encode("utf-16-le")
            h = k32.GlobalAlloc(0x0002, len(data))                       # GMEM_MOVEABLE
            ptr = k32.GlobalLock(h); ctypes.memmove(ptr, data, len(data)); k32.GlobalUnlock(h)
            for _ in range(10):                                          # the clipboard can be busy for a moment
                if u32.OpenClipboard(None): break
                time.sleep(0.05)
            else:
                return False
            try:
                u32.EmptyClipboard()
                return bool(u32.SetClipboardData(13, h))                 # CF_UNICODETEXT
            finally:
                u32.CloseClipboard()
        cmd = None
        if sys.platform == "darwin": cmd = ["pbcopy"]
        elif shutil.which("wl-copy"): cmd = ["wl-copy"]
        elif shutil.which("xclip"): cmd = ["xclip", "-selection", "clipboard"]
        if not cmd: return False
        subprocess.run(cmd, input=text.encode("utf-8"), timeout=3, check=True)
        return True
    except Exception as e:
        print("could not copy to the clipboard:", repr(e))
        return False
PORTS = list(range(17652, 17657))                     # the extension looks at all of these (first free one is used)
VERSION = "1.0"
MAX_BODY = 512 * 1024
MAX_URLS = 300


def find_browser():
    """(name, command list start, url) of an installed Chromium browser, or None."""
    if sys.platform == "win32":
        roots = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for name, rel, page in (("Chrome", r"Google\Chrome\Application\chrome.exe", "chrome://extensions"),
                                ("Edge", r"Microsoft\Edge\Application\msedge.exe", "edge://extensions"),
                                ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe", "brave://extensions")):
            for r in roots:
                if r and (Path(r) / rel).exists():
                    return name, [str(Path(r) / rel)], page
        return None
    if sys.platform == "darwin":
        for name, app, page in (("Chrome", "Google Chrome", "chrome://extensions"), ("Edge", "Microsoft Edge", "edge://extensions"),
                                ("Brave", "Brave Browser", "brave://extensions")):
            if Path("/Applications/%s.app" % app).exists():
                return name, ["open", "-a", app, "--args"], page
        return None
    for name, exe, page in (("Chrome", "google-chrome", "chrome://extensions"), ("Chromium", "chromium", "chrome://extensions"),
                            ("Chromium", "chromium-browser", "chrome://extensions"), ("Edge", "microsoft-edge", "edge://extensions"),
                            ("Brave", "brave-browser", "brave://extensions")):
        p = shutil.which(exe)
        if p: return name, [p], page
    return None


class Bridge:
    def __init__(self, mgr, resource, on_add=None):
        self.mgr = mgr
        self.resource = resource            # main.resource(): where the bundled files are (also inside the .exe)
        self.on_add = on_add                # on_add(count, show) is called after links arrived
        self.server = None
        self.port = None
        self.store = load_store_ids()       # {"chrome": id, "edge": id} once the extension is published in the stores
        self.origins = {EXT_ORIGIN} | {"chrome-extension://" + i for i in self.store.values()}
        self.seen = 0.0                     # last time the extension talked to us
        self.added = 0                      # links received from the browser since the program started
        self.error = ""

    # ------------------------------------------------------------------ server
    def start(self):
        bridge = self

        class H(BaseHTTPRequestHandler):
            server_version = "TetoDM"
            def log_message(self, *a): pass

            def _origin(self): return self.headers.get("Origin", "")
            def _host_ok(self): return (self.headers.get("Host") or "").lower() in ("127.0.0.1:%s" % bridge.port, "localhost:%s" % bridge.port)
            def _from_ext(self): return self._origin() in bridge.origins
            def _trusted(self):          # our extension (or a local program that sets the header; a web page cannot)
                return bool(self.headers.get("X-TetoDM")) and (self._origin() == "" or self._origin() in bridge.origins)

            def _send(self, code, obj=None):
                body = json.dumps(obj).encode("utf-8") if obj is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if self._from_ext():
                    self.send_header("Access-Control-Allow-Origin", self._origin())
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, X-TetoDM")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Vary", "Origin")
                self.end_headers()
                if body: self.wfile.write(body)

            def do_OPTIONS(self):
                if not (self._host_ok() and self._from_ext()): return self._send(403, {"ok": False})
                self._send(204)

            def do_GET(self):
                if not self._host_ok(): return self._send(403, {"ok": False})
                if self.path.split("?")[0] == "/ping":
                    if self._trusted(): bridge.seen = time.time()
                    return self._send(200, {"ok": True, "app": "TetoDM", "version": VERSION, "port": bridge.port})
                self._send(404, {"ok": False})

            def do_POST(self):
                if not self._host_ok() or not self._trusted(): return self._send(403, {"ok": False, "error": "forbidden"})
                if self.path.split("?")[0] != "/add": return self._send(404, {"ok": False})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > MAX_BODY: return self._send(413, {"ok": False, "error": "too big"})
                    data = json.loads(self.rfile.read(n) or b"{}")
                    urls = [u for u in (data.get("urls") or []) if isinstance(u, str)][:MAX_URLS]
                    show = bool(data.get("show", True))
                except Exception:
                    return self._send(400, {"ok": False, "error": "bad request"})
                bridge.seen = time.time()
                try:
                    made = bridge.mgr.add_many(urls)
                except Exception as e:
                    return self._send(500, {"ok": False, "error": repr(e)})
                if not made: return self._send(400, {"ok": False, "error": "no valid http(s) link"})
                bridge.added += len(made)
                if bridge.on_add:
                    try: bridge.on_add(len(made), show)
                    except Exception as e: print("bridge on_add failed:", repr(e))
                self._send(200, {"ok": True, "added": len(made), "names": [m.get("name") for m in made][:5]})

        for port in PORTS:
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", port), H)
            except OSError:
                continue
            srv.daemon_threads = True
            self.server, self.port = srv, port
            threading.Thread(target=srv.serve_forever, name="TetoBridge", daemon=True).start()
            return True
        self.error = "ports %d-%d are all in use" % (PORTS[0], PORTS[-1])
        print("browser bridge not started:", self.error)
        return False

    def stop(self):
        srv, self.server = self.server, None
        if srv:
            try: srv.shutdown(); srv.server_close()
            except Exception: pass

    # ------------------------------------------------------------------ for the Settings > Extension tab
    def status(self):
        ago = (time.time() - self.seen) if self.seen else None
        return {"running": bool(self.server), "port": self.port, "id": EXT_ID, "error": self.error,
                "seenAgo": ago, "connected": ago is not None and ago < 75,     # the extension checks every 30 s
                "added": self.added, "folder": str(DATA_DIR / "extension"), "browser": (find_browser() or ("",))[0],
                "oneClick": bool(self.store_url((find_browser() or ("",))[0]))}

    def prepare(self):
        """Copy the extension to %APPDATA%\\TetoDM\\extension (a stable place: the .exe unpacks itself to a temp folder that disappears)."""
        src, dst = Path(self.resource("extension")), DATA_DIR / "extension"
        if not (src / "manifest.json").exists():
            raise FileNotFoundError("extension folder not found: %s" % src)
        if src.resolve() != dst.resolve():
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, dirs_exist_ok=True)
        return str(dst)

    def store_url(self, browser_name):
        """The store page of the extension for this browser, or '' while the extension is not published yet."""
        if browser_name == "Edge" and self.store.get("edge"): return STORE_URLS["edge"] % self.store["edge"]
        if self.store.get("chrome"): return STORE_URLS["chrome"] % self.store["chrome"]     # Chrome, Brave, Chromium (Edge can use it too)
        return ""

    def _launch(self, cmd, arg):
        try:
            flags = 0x08000000 if sys.platform == "win32" else 0         # no console window
            subprocess.Popen(cmd + [arg], creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:
            print("could not open the browser:", repr(e))
            return False

    def connect(self):
        """ONE click. Published in the store -> open its page ("Add to Chrome" = the last click).
        Not published -> prepare the folder, copy its path to the clipboard and open chrome://extensions (manual Load unpacked)."""
        b = find_browser()
        name = b[0] if b else ""
        url = self.store_url(name) if b else ""
        if url and self._launch(b[1], url):
            return {"ok": True, "mode": "store", "browser": name}
        folder = self.prepare()
        copied = copy_text(folder)
        opened = bool(b) and self._launch(b[1], b[2])
        return {"ok": True, "mode": "manual", "browser": name if opened else "", "folder": folder, "copied": copied}

    def open_browser(self):
        """Open the browser's extensions page. Returns the browser's name, or '' if none was found."""
        b = find_browser()
        if not b: return ""
        name, cmd, page = b
        try:
            flags = 0x08000000 if sys.platform == "win32" else 0         # no console window
            subprocess.Popen(cmd + [page], creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return name
        except Exception as e:
            print("could not open the browser:", repr(e))
            return ""
