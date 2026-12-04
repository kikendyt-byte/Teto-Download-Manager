"""T Download Manager - launcher (pywebview window + Python download engine + desktop pet)."""
import json, os, random, webbrowser, subprocess, sys, threading, time
# let the singing start without a click first (WebView2 blocks autoplay otherwise)
os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--autoplay-policy=no-user-gesture-required")
import webview
from downloader import Manager, DATA_DIR
import pet as petmod
from bridge import Bridge

SONGS = DATA_DIR / "songs"      # put the songs Teto should sing here
SONG_EXT = (".mp3", ".ogg", ".wav", ".m4a", ".flac", ".opus")

FRAMELESS = True      # False = use the normal Windows title bar (the UI hides its own window buttons)
PET = "--nopet" not in sys.argv            # True = when the window is minimized / closed Teto comes out and walks on the taskbar (Windows only)
BG_START = "--bg" in sys.argv     # start straight in the background (only the pet, no window)


def resource(p):
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), p)


class VoiceStore:
    """Where Teto's voice clips are (ui/voice) and the sound + graphics settings (%APPDATA%\\TetoDM\\voice.json).
    Both windows (main + desktop pet) use it, so a change made in Settings (Sound / Graphics tabs) reaches the pet too."""
    DEFAULTS = {"on": True, "vol": 85, "chat": True, "talk": 50, "freq": 70, "met": False, "mute": False,
                "wing": 100, "shot": 100,                     # extra volumes (wing sound / shot sound)
                "gq": 2, "gchar": True, "ganim": True,       # graphics: character quality 0-2, character on/off, animations on/off
                "ext_seen": False}                              # the browser-extension guide popup was already shown once (never again)

    def __init__(self, folder, data_dir):
        self.folder = folder
        self.file = data_dir / "voice.json"
        self.lock = threading.Lock()
        self._cfg = dict(self.DEFAULTS)
        try: self._cfg.update(json.loads(self.file.read_text("utf-8")))
        except Exception: pass

    def base(self):
        from pathlib import Path
        return Path(self.folder).resolve().as_uri() + "/"

    def native(self, clip, reason="", vol=85):
        """The page could not play a clip: play it from Python (Windows MCI, wav) and log why to voice_debug.log."""
        import re
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            lg = DATA_DIR / "voice_debug.log"
            if lg.exists() and lg.stat().st_size > 100000: lg.unlink()
            with open(lg, "a", encoding="utf-8") as f:
                f.write("%s  page could not play %s: %s\n" % (time.strftime("%H:%M:%S"), clip, reason))
        except Exception: pass
        if sys.platform != "win32" or not re.fullmatch(r"[A-Za-z]+_\d+_\w+", str(clip)): return 0
        try:
            from pathlib import Path
            hits = list(Path(self.folder).glob("*/OKVP1_%s.wav" % clip))
            if not hits: return 0
            import ctypes, wave
            try:
                with wave.open(str(hits[0]), "rb") as wf: dur = wf.getnframes() / float(wf.getframerate()) + 0.2
            except Exception: dur = 4.0
            mci = ctypes.windll.winmm.mciSendStringW
            mci("close tetovoice", None, 0, 0)             # only one clip at a time
            mci('open "%s" type waveaudio alias tetovoice' % str(hits[0]), None, 0, 0)
            mci("setaudio tetovoice volume to %d" % (max(0, min(100, int(vol))) * 10), None, 0, 0)
            mci("play tetovoice", None, 0, 0)
            return dur                                     # the page counts her as "talking" for this long
        except Exception as e:
            print("native voice failed:", repr(e))
        return 0

    def stop_native(self):
        if sys.platform != "win32": return
        try:
            import ctypes
            ctypes.windll.winmm.mciSendStringW("close tetovoice", None, 0, 0)
        except Exception: pass

    def get(self):
        with self.lock:
            try:                                           # the other window may have changed it
                self._cfg.update(json.loads(self.file.read_text("utf-8")))
            except Exception: pass
            return dict(self._cfg)

    def set(self, d):
        if not isinstance(d, dict): return
        with self.lock:
            for k, dv in self.DEFAULTS.items():
                if k in d:
                    try:
                        if k == "ext_seen":                    # one-way flag: once shown it stays shown (a stale copy of the settings must not reset it)
                            self._cfg[k] = bool(self._cfg.get(k)) or bool(d[k]); continue
                        self._cfg[k] = bool(d[k]) if isinstance(dv, bool) else max(0, min(100, int(d[k])))
                    except Exception: pass
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                self.file.write_text(json.dumps(self._cfg), "utf-8")
            except Exception: pass


class App:
    """Ties the main window, the desktop pet and the tray icon together."""
    def __init__(self, mgr):
        self.mgr = mgr
        self.win = None
        self.pet = None
        self.tray = None
        self.quitting = False
        self._shut = False
        self.main_visible = not BG_START        # is the main window on screen? (decides which window talks)
        self.voice = None                       # VoiceStore, set in main()
        self.bridge = None                      # Bridge (browser extension), set in main()

    def char_on(self):
        """Settings > Graphics > Show Teto. Off = she is removed completely (no pet on the taskbar either)."""
        try: return bool(self.voice.get().get("gchar", True)) if self.voice else True
        except Exception: return True

    def pet_ok(self):
        return bool(self.pet) and self.char_on()

    def say(self, event):
        """Let Teto say something in the main window (it talks with the page's own voice engine)."""
        def work():
            try: self.win.evaluate_js("window.TetoVoice&&window.TetoVoice.say(%s)" % json.dumps(event))
            except Exception: pass
        threading.Thread(target=work, daemon=True).start()

    def on_download_event(self, kind, more=False):
        """A file finished or failed (called from the download threads): she reacts where you can see her."""
        ev = "alldone" if (kind == "done" and not more) else kind
        if self.quitting: return
        if self.main_visible: self.say(ev)
        elif self.pet: self.pet.push_event(ev)

    def on_bridge_add(self, n, show=True):
        """The browser extension sent links (called from the bridge thread): bring the window up if wanted, and she reacts."""
        if self.quitting: return
        was_hidden = not self.main_visible
        if show: self.open_main()                 # (she says "okaerinasai" herself when the window comes back)
        if show and was_hidden: return
        if self.main_visible: self.say("newdl")
        elif self.pet: self.pet.push_event("newdl")

    def stop_voice(self, which):
        """Cut off whatever the main window ("main") or the desktop pet ("pet") is saying, so the two never talk at once."""
        def work():
            try:
                w = self.win if which == "main" else getattr(self.pet, "_window", None)
                if w: w.evaluate_js("window.TetoVoice&&window.TetoVoice.stop()")
            except Exception: pass
        threading.Thread(target=work, daemon=True).start()

    def page_active(self, on):
        """Tell the page of the main window whether it is on screen: hidden / minimized it stops drawing and polling."""
        if bool(on) != self.main_visible:
            self.stop_voice("pet" if on else "main")       # the window that goes away stops talking
        self.main_visible = bool(on)
        def work():
            try: self.win.evaluate_js("window.__setActive&&window.__setActive(%s)" % ("true" if on else "false"))
            except Exception: pass
        threading.Thread(target=work, daemon=True).start()

    # --- the window goes away, the pet comes out
    def to_background(self):
        if not (self.pet_ok() or self.tray):     # nothing could bring the window back: really close
            return self.quit()
        origin = petmod.window_rect(petmod.MAIN_TITLE)
        self.main_visible = False
        try: self.win.hide()
        except Exception: pass
        self.page_active(False)
        if self.pet_ok(): self.pet.emerge(origin)

    def on_minimized(self):
        if not self.quitting: self.page_active(False)
        if self.quitting or not self.pet_ok(): return
        self.pet.emerge(petmod.window_rect(petmod.MAIN_TITLE))

    def on_maximized(self):
        self.page_active(True)

    def on_restored(self):
        was_hidden = not self.main_visible
        self.page_active(True)
        if self.pet: self.pet.go_home()
        if was_hidden: self.say("welcome")

    def on_closing(self):
        """Closing the window (X / Alt+F4 / taskbar) only sends the app to the background."""
        if self.quitting or petmod.shutting_down(): return True
        if not (self.pet_ok() or self.tray): return True
        # not on this thread: the GUI thread is waiting for our answer, hiding the window needs that same thread
        threading.Thread(target=self.to_background, daemon=True).start()
        return False                              # cancel the real close

    def open_main(self):
        was_hidden = not self.main_visible
        try: self.win.show()
        except Exception: pass
        try: self.win.restore()
        except Exception: pass
        self.page_active(True)
        if self.pet: self.pet.go_home()
        if was_hidden: self.say("welcome")          # "okaerinasai!"

    def shutdown_engine(self):
        if self._shut: return
        self._shut = True
        try:
            if self.bridge: self.bridge.stop()
        except Exception: pass
        try: self.mgr.shutdown()
        except Exception: pass

    def quit(self):
        if self.quitting: return
        self.quitting = True
        if self.pet: self.pet.stop()
        if self.tray:
            try: self.tray.stop()
            except Exception: pass
        self.shutdown_engine()
        for w in list(webview.windows):
            try: w.destroy()
            except Exception: pass

    # --- random chatter while the main window is minimized / hidden
    def chat_now(self):
        """Say one random friendly clip, where she can be seen: the desktop pet, or (no pet) the main page itself."""
        p = self.pet
        if p:
            if p.shown and not p.fs_hidden:
                p.push_event("chat")             # the pet page plays it (see pet_ctl.js)
            return                               # pet not on screen yet / a full-screen game is running: stay quiet
        def work():
            try: self.win.evaluate_js("window.TetoVoice&&!window.__talk&&window.TetoVoice.say('chat',{force:true})")
            except Exception: pass
        threading.Thread(target=work, daemon=True).start()

    def _chat_loop(self):
        """Python decides WHEN she talks on her own while the main window is not visible, so it does not depend on any
        page timer or on what the pet is doing. Same settings as the dialog: on / chat / freq (0 = never, 100 = about every 10 s)."""
        due = None
        while not self.quitting:
            time.sleep(1.0)
            if self.main_visible or not self.char_on():       # window on screen (the page talks itself) / character switched off
                due = None
                continue
            try: c = self.voice.get() if self.voice else {}
            except Exception: c = {}
            f = max(0, min(100, int(c.get("freq", 70))))
            if not (c.get("on", True) and not c.get("mute") and c.get("chat", True) and c.get("vol", 85) > 0 and f > 0):
                due = None
                continue
            now = time.time()
            if due is None:                       # just minimized: she says something soon
                due = now + random.uniform(6, 12)
                continue
            if now >= due:
                self.chat_now()
                due = now + (120 - 1.1 * f) * random.uniform(0.5, 1.5)

    def start_chatter(self):
        threading.Thread(target=self._chat_loop, name="TetoChat", daemon=True).start()

    # --- tray icon (optional: needs `pip install pystray pillow`)
    def start_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            return
        try:
            try:
                img = Image.open(resource("ui/icon.png")).convert("RGBA")      # same red T as the browser extension
            except Exception:
                img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                d = ImageDraw.Draw(img)
                d.ellipse((3, 3, 61, 61), fill=(226, 0, 60, 255))
                d.rectangle((17, 15, 47, 24), fill="white")
                d.rectangle((27, 15, 37, 49), fill="white")
            menu = pystray.Menu(pystray.MenuItem("Open T DM", lambda *a: self.open_main(), default=True),
                                pystray.MenuItem("Quit", lambda *a: self.quit()))
            self.tray = pystray.Icon("TetoDM", img, "T Download Manager", menu)
            self.tray.run_detached()
        except Exception as e:
            self.tray = None
            print("tray icon unavailable:", repr(e))

    def boot(self):
        """Runs in a thread once the GUI loop is up."""
        if self.pet: self.pet.start()
        self.start_tray()
        self.start_chatter()
        if BG_START:
            self.page_active(False)
            if self.pet_ok(): self.pet.emerge(None)


class Api:
    """Every public method here can be called from the page as pywebview.api.<name>()."""
    def __init__(self, mgr, app=None, voice=None, bridge=None):
        self._m = mgr
        self._app = app
        self._voice = voice
        self._bridge = bridge
        self._win = None
        self._maxed = False

    def get_env(self): return {"frameless": FRAMELESS}
    def voice_base(self): return self._voice.base()
    def voice_get(self): return self._voice.get()
    def voice_set(self, d): self._voice.set(d)
    def voice_native(self, clip, reason="", vol=85): return self._voice.native(clip, reason, vol)
    def voice_native_stop(self): self._voice.stop_native()
    def list(self): return self._m.snapshot()
    def add(self, url): return self._m.add(url)
    def add_many(self, urls): return self._m.add_many(urls)
    def pause(self, id): self._m.pause(id)
    def resume(self, id): self._m.resume(id)
    def pause_many(self, ids): self._m.pause_many(list(ids))
    def resume_many(self, ids): self._m.resume_many(list(ids))
    def pause_all(self): self._m.pause_all()
    def resume_all(self): self._m.resume_all()
    def remove(self, id, delete_files=False): self._m.remove(id, delete_files)
    def get_settings(self): return self._m.settings
    def set_settings(self, d): self._m.set_settings(d)

    def pick_folder(self):
        kind = getattr(webview, "FileDialog", None)
        kind = kind.FOLDER if kind else webview.FOLDER_DIALOG
        r = self._win.create_file_dialog(kind, directory=self._m.settings["dir"])
        return r[0] if r else None

    def _open(self, path):
        if sys.platform == "win32": os.startfile(path)
        elif sys.platform == "darwin": subprocess.Popen(["open", path])
        else: subprocess.Popen(["xdg-open", path])

    def open_item(self, id):
        it = self._m.get(id)
        if it and it.state == "done" and os.path.exists(it.path): self._open(it.path)

    def open_folder(self): self._open(self._m.settings["dir"])

    def show_item(self, id):
        """Right-click > Show in folder: opens Explorer with the file selected (or just the download folder)."""
        it = self._m.get(id)
        try:
            if it and sys.platform == "win32" and os.path.exists(it.path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(it.path)])
            else:
                self._open(self._m.settings["dir"])
        except Exception:
            self._open(self._m.settings["dir"])

    def open_url(self, url):
        """Open the creator's GitHub page in the default browser (only that address is allowed)."""
        if isinstance(url, str) and (url == "https://github.com/kikendyt-byte" or url.startswith("https://github.com/kikendyt-byte/")):
            webbrowser.open(url)
            return True
        return False

    # --- browser extension (Settings > Extension)
    def ext_status(self):
        return self._bridge.status() if self._bridge else {"running": False}

    def ext_connect(self):
        """\"Connect to Chrome\" (one click): store page if the extension is published, otherwise folder + clipboard + chrome://extensions."""
        if not self._bridge: return {"ok": False, "error": "bridge missing"}
        try:
            r = self._bridge.connect()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if r.get("mode") == "manual":
            try: self._open(os.path.dirname(r["folder"]))   # shows the folder named "extension" so it can be dragged
            except Exception: pass
        return r

    def ext_open_folder(self):
        if not self._bridge: return {"ok": False}
        try:
            folder = self._bridge.prepare(); self._open(folder)
            return {"ok": True, "folder": folder}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def songs(self):
        SONGS.mkdir(parents=True, exist_ok=True)
        return [str(p) for p in sorted(SONGS.iterdir()) if p.suffix.lower() in SONG_EXT]

    def open_songs(self):
        SONGS.mkdir(parents=True, exist_ok=True)
        self._open(str(SONGS))

    def drag_begin(self):
        """The title bar was pressed: follow the mouse with the window until the button is released."""
        threading.Thread(target=self._drag, daemon=True).start()

    def _drag(self):
        try:
            e = petmod.get_env()
            h = e.find(petmod.MAIN_TITLE) if e else 0
            if not h or self._maxed: return
            r = e.rect(h); cx, cy = e.cursor(); ox, oy = cx - r[0], cy - r[1]
            while e.primary_down():
                x, y = e.cursor()
                e.u.SetWindowPos(h, None, x - ox, y - oy, 0, 0, 0x1 | 0x4 | 0x10 | 0x4000)   # NOSIZE|NOZORDER|NOACTIVATE|ASYNC
                time.sleep(1 / 120)
        except Exception as ex:
            print("drag failed:", repr(ex))

    def to_background(self): self._app.to_background()
    def quit_app(self): self._app.quit()

    def window(self, action):
        w = self._win
        if action == "min": w.minimize()
        elif action == "max":
            (w.restore if self._maxed else w.maximize)(); self._maxed = not self._maxed
        elif action == "close": self._app.to_background()      # the pet comes out; real exit = pet menu / tray > Quit


def one_instance():
    """An older T DM may still be running (closing the window only sends it to the tray / desktop).
    Two of them would fight over the same pet window, so offer to close the old one."""
    others = petmod.other_instances()
    if not others: return True
    try:
        import ctypes
        r = ctypes.windll.user32.MessageBoxW(0, "T DM is already running (maybe an older version that is still in the tray or on the desktop).\n\n"
                                             "Close it and start this one?", "T DM", 0x24)       # Yes / No, question icon
        if r != 6: return False
        for pid in others:
            subprocess.call(["taskkill", "/F", "/PID", str(pid)], creationflags=0x08000000,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
    except Exception as e:
        print("could not close the other instance:", repr(e))
    return True


def main():
    if not one_instance(): return
    mgr = Manager()
    app = App(mgr)
    voice = VoiceStore(resource("ui/voice"), DATA_DIR)
    app.voice = voice
    bridge = Bridge(mgr, resource, on_add=app.on_bridge_add)
    app.bridge = bridge
    api = Api(mgr, app, voice, bridge)
    mgr.on_event = app.on_download_event
    bridge.start()                      # the browser extension talks to this (127.0.0.1 only)
    win = webview.create_window(petmod.MAIN_TITLE, resource("ui/index.html"), js_api=api,
                                width=1280, height=780, min_size=(900, 560), frameless=FRAMELESS,
                                easy_drag=False, background_color="#000000", hidden=BG_START)
    api._win = app.win = win
    win.events.closed += app.shutdown_engine

    # desktop pet: a second, see-through, always-on-top window (Windows only)
    if PET and petmod.IS_WIN:
        try:
            page = petmod.build_pet_page(resource("ui/index.html"), resource("ui/pet_ctl.js"), DATA_DIR / "pet.html", resource("ui/voice.js"))
            app.pet = petmod.Pet(app.open_main, app.quit)
            app.pet.voice = voice
            pw = petmod.create_window(webview, page, petmod.PetApi(app.pet))
            try: app.pet.attach(pw)
            except Exception as e: print("pet attach failed:", repr(e))
        except Exception as e:
            app.pet = None
            print("desktop pet disabled:", repr(e))
    for name, fn in (("closing", app.on_closing), ("minimized", app.on_minimized), ("restored", app.on_restored), ("maximized", app.on_maximized)):
        try: getattr(win.events, name).__iadd__(fn)
        except Exception as e: print("window event", name, "unavailable:", repr(e))
    webview.start(app.boot, storage_path=str(DATA_DIR / "webview"))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        import traceback
        txt = traceback.format_exc()
        print(txt)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / "crash.log").write_text(txt, "utf-8")
        except Exception: pass
        input("T DM crashed (copy the text above, also saved in crash.log). Press Enter to close...")
