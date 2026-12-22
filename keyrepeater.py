import ctypes
import json
import os
import queue
import threading
import time
import tkinter as tk

from pynput import keyboard, mouse

APP_NAME = "KeyRepeater"
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS = {
    "delay_ms": 10,
    "trigger": {"mods": [], "vk": 0x45, "name": "E"},
    "press": {"mods": [], "vk": 0x45, "name": "E"},
    "toggle": {"mods": [], "vk": 0x74, "name": "F5"},
    "active": True,
}

C = {
    "bg": "#0f1115",
    "card": "#181b21",
    "hover": "#21252d",
    "border": "#2a2f39",
    "text": "#e6e8ec",
    "muted": "#7c828d",
    "accent": "#6ee7a8",
    "danger": "#f87171",
}
FONT = "Segoe UI"
HINT = ("Нажми на бинд, затем клавишу, кнопку мыши или сочетание "
        "(Ctrl, Shift, Alt, Win отдельно или вместе с ними). "
        "Esc или ✕ - очистить бинд.")

# ---------- модификаторы ----------
MOD_ORDER = ["ctrl", "shift", "alt", "win"]
MOD_LABEL = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "win": "Win"}
MOD_BY_VK = {
    0x10: "shift", 0xA0: "shift", 0xA1: "shift",
    0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
    0x12: "alt", 0xA4: "alt", 0xA5: "alt",
    0x5B: "win", 0x5C: "win",
}
MOD_KEYS = {
    "ctrl": keyboard.Key.ctrl,
    "shift": keyboard.Key.shift,
    "alt": keyboard.Key.alt,
    "win": keyboard.Key.cmd,
}
VK_ESC = 0x1B

# ---------- кнопки мыши (используют коды Windows VK 1, 2, 4, 5, 6) ----------
MOUSE_NAMES = {0x01: "ЛКМ", 0x02: "ПКМ", 0x04: "СКМ", 0x05: "Мышь 4", 0x06: "Мышь 5"}
MOUSE_BUTTONS = {}
for _vk, _attr in ((0x01, "left"), (0x02, "right"), (0x04, "middle"),
                   (0x05, "x1"), (0x06, "x2")):
    _b = getattr(mouse.Button, _attr, None)
    if _b is not None:
        MOUSE_BUTTONS[_vk] = _b
VK_BY_BUTTON = {b: v for v, b in MOUSE_BUTTONS.items()}
CAPTURE_GRACE = 0.3  # сек: игнорировать клик, которым запускают запись бинда

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)  # чёткий текст на HiDPI
except Exception:
    pass
try:
    ctypes.windll.winmm.timeBeginPeriod(1)  # точный таймер ~1 мс
except Exception:
    pass


# ---------- конфиг ----------
def is_empty(b):
    return not b["mods"] and b["vk"] is None


def clean_bind(b):
    if not isinstance(b, dict):
        return None
    mods = b.get("mods", [])
    vk = b.get("vk")
    name = b.get("name")
    if not isinstance(mods, list) or any(m not in MOD_ORDER for m in mods):
        return None
    if vk is not None and not isinstance(vk, int):
        return None
    if not isinstance(name, str):
        return None
    return {"mods": [m for m in MOD_ORDER if m in mods], "vk": vk, "name": name}


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        for name in ("trigger", "press", "toggle"):
            b = clean_bind(data.get(name))
            if b:
                cfg[name] = b
        d = data.get("delay_ms")
        if isinstance(d, (int, float)):
            cfg["delay_ms"] = max(1, min(1000, int(d)))
        if isinstance(data.get("active"), bool):
            cfg["active"] = data["active"]
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------- имена клавиш ----------
def _build_special_names():
    names = {}
    for k in keyboard.Key:
        vk = getattr(k.value, "vk", None)
        if vk is not None:
            names.setdefault(vk, k.name.replace("_", " ").upper())
    return names


SPECIAL_NAMES = _build_special_names()
OEM_NAMES = {
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
    0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
    0x6A: "NUM *", 0x6B: "NUM +", 0x6D: "NUM -", 0x6E: "NUM .", 0x6F: "NUM /",
}


def key_vk(key):
    if isinstance(key, keyboard.KeyCode):
        return key.vk
    return getattr(getattr(key, "value", None), "vk", None)


def key_name(key, vk):
    if vk in MOUSE_NAMES:
        return MOUSE_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"NUM {vk - 0x60}"
    if vk in OEM_NAMES:
        return OEM_NAMES[vk]
    if vk in SPECIAL_NAMES:
        return SPECIAL_NAMES[vk]
    return f"KEY {vk}"


def bind_label(mods, vk, key=None):
    parts = [MOD_LABEL[m] for m in MOD_ORDER if m in mods]
    if vk is not None:
        parts.append(key_name(key, vk))
    return "+".join(parts)


# ---------- движок ----------
class Engine:
    def __init__(self, cfg, ui_queue):
        self.cfg = cfg
        self.q = ui_queue
        self.kb = keyboard.Controller()
        self.ms = mouse.Controller()
        self.capture_t = 0.0
        self.ui_rects = []  # области кнопок окна, их клики не считаются при записи
        self.held = threading.Event()
        self.enabled = threading.Event()
        self.stop = threading.Event()

        self.phys_mod_vks = set()   # физически зажатые модификаторы
        self.phys_keys = set()      # физически зажатые обычные клавиши
        self.toggle_prev = False

        self.capture = None         # какой бинд сейчас записывается
        self.cap_peak = set()       # модификаторы, замеченные во время записи

        if cfg["active"]:
            self.enabled.set()

        self.listener = keyboard.Listener(
            on_press=lambda k, inj: self.on_press(k, inj),
            on_release=lambda k, inj: self.on_release(k, inj),
        )
        self.listener.daemon = True
        self.listener.start()

        self.mouse_listener = mouse.Listener(
            on_click=lambda x, y, b, pressed, *rest:
                self.on_click(x, y, b, pressed, rest[0] if rest else False))
        self.mouse_listener.daemon = True
        self.mouse_listener.start()

        threading.Thread(target=self.loop, daemon=True).start()

    # --- состояние ---
    def current_mods(self):
        return {MOD_BY_VK[v] for v in tuple(self.phys_mod_vks)}

    def matches(self, bind):
        if is_empty(bind):
            return False
        if set(bind["mods"]) != self.current_mods():
            return False
        return bind["vk"] is None or bind["vk"] in self.phys_keys

    def set_enabled(self, state):
        if state:
            self.enabled.set()
        else:
            self.enabled.clear()
        self.cfg["active"] = state
        save_config(self.cfg)
        self.q.put(("enabled", state))

    def toggle(self):
        self.set_enabled(not self.enabled.is_set())

    def update(self):
        if self.matches(self.cfg["trigger"]):
            self.held.set()
        else:
            self.held.clear()
        t = self.matches(self.cfg["toggle"])
        if t and not self.toggle_prev:
            self.toggle()
        self.toggle_prev = t

    # --- нажатия ---
    def send(self, bind):
        if is_empty(bind):
            return
        held_mods = self.current_mods()
        ours = [m for m in bind["mods"] if m not in held_mods]
        try:
            for m in ours:
                self.kb.press(MOD_KEYS[m])
            vk = bind["vk"]
            if vk in MOUSE_BUTTONS:
                self.ms.click(MOUSE_BUTTONS[vk])
            elif vk is not None:
                self.kb.tap(keyboard.KeyCode.from_vk(vk))
        finally:
            for m in reversed(ours):
                self.kb.release(MOD_KEYS[m])

    def loop(self):
        while not self.stop.is_set():
            if self.held.wait(timeout=0.1):
                if self.enabled.is_set():
                    try:
                        self.send(self.cfg["press"])
                    except Exception:
                        pass
                    time.sleep(self.cfg["delay_ms"] / 1000)
                else:
                    time.sleep(0.01)

    # --- запись бинда ---
    def begin_capture(self, name):
        self.phys_mod_vks.clear()
        self.phys_keys.clear()
        self.held.clear()
        self.cap_peak = set()
        self.capture_t = time.monotonic()
        self.capture = name

    def clear_bind(self, name):
        self.cfg[name] = {"mods": [], "vk": None, "name": ""}
        save_config(self.cfg)
        self.capture = None
        self.cap_peak = set()
        self.held.clear()
        self.toggle_prev = self.matches(self.cfg["toggle"])
        self.q.put(("refresh", None))

    def end_capture(self):
        self.capture = None
        self.cap_peak = set()
        self.held.clear()
        self.toggle_prev = self.matches(self.cfg["toggle"])
        self.q.put(("refresh", None))

    def finish_capture(self, mods, vk, key):
        name = self.capture
        mods = set(mods)
        other = {"trigger": "toggle", "toggle": "trigger"}.get(name)
        if other:
            o = self.cfg[other]
            if o["vk"] == vk and set(o["mods"]) == mods:
                self.q.put(("error", "Это сочетание уже занято"))
                self.end_capture()
                return
        self.cfg[name] = {
            "mods": [m for m in MOD_ORDER if m in mods],
            "vk": vk,
            "name": bind_label(mods, vk, key),
        }
        save_config(self.cfg)
        self.end_capture()

    def capture_press(self, key, vk):
        if vk == VK_ESC:  # Esc во время записи очищает бинд
            self.clear_bind(self.capture)
            return
        if vk in MOD_BY_VK:
            self.cap_peak |= self.current_mods()
            return
        self.finish_capture(self.current_mods(), vk, key)

    # --- события клавиатуры ---
    def on_press(self, key, injected):
        if injected:  # нажатия самой программы игнорируем
            return
        vk = key_vk(key)
        if vk is None:
            return
        if vk in MOD_BY_VK:
            self.phys_mod_vks.add(vk)
        else:
            self.phys_keys.add(vk)
        if self.capture:
            self.capture_press(key, vk)
            return
        self.update()

    def on_release(self, key, injected):
        if injected:
            return
        vk = key_vk(key)
        if vk is None:
            return
        self.phys_mod_vks.discard(vk)
        self.phys_keys.discard(vk)
        if self.capture:
            # отпустили модификатор, не нажав обычную клавишу -> бинд из одних модификаторов
            if vk in MOD_BY_VK and self.cap_peak:
                self.finish_capture(self.cap_peak, None, None)
            return
        self.update()

    def on_click(self, x, y, button, pressed, injected):
        if injected:  # клики самой программы игнорируем
            return
        vk = VK_BY_BUTTON.get(button)
        if vk is None:
            return
        if not pressed:
            self.phys_keys.discard(vk)
            if not self.capture:
                self.update()
            return
        if self.capture:
            # клик, которым нажали на кнопку бинда в окне, не считается
            if time.monotonic() - self.capture_t < CAPTURE_GRACE:
                return
            for x0, y0, x1, y1 in self.ui_rects:  # клик по кнопке окна не считается
                if x0 <= x < x1 and y0 <= y < y1:
                    return
            self.phys_keys.add(vk)
            self.capture_press(None, vk)
            return
        self.phys_keys.add(vk)
        self.update()

    def shutdown(self):
        self.stop.set()
        self.listener.stop()
        self.mouse_listener.stop()


# ---------- интерфейс ----------
class App:
    def __init__(self):
        self.cfg = load_config()
        self.q = queue.Queue()
        self.engine = Engine(self.cfg, self.q)

        self.root = tk.Tk()
        self.scale = self.root.winfo_fpixels("1i") / 96.0
        self.buttons = {}
        self.ui_widgets = []
        self.build()
        self.dark_titlebar()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    def S(self, x):
        return int(x * self.scale)

    def build(self):
        r, S = self.root, self.S
        r.title(APP_NAME)
        r.configure(bg=C["bg"])
        r.resizable(False, False)
        tk.Frame(r, width=S(420), height=1, bg=C["bg"]).pack()

        body = tk.Frame(r, bg=C["bg"])
        body.pack(fill="x", padx=S(24), pady=S(22))

        # шапка + статус
        head = tk.Frame(body, bg=C["bg"])
        head.pack(fill="x")
        tk.Label(head, text=APP_NAME, font=(FONT, 14, "bold"),
                 bg=C["bg"], fg=C["text"]).pack(side="left")
        self.pill = tk.Label(head, font=(FONT, 10, "bold"), bg=C["card"],
                             padx=S(12), pady=S(4), cursor="hand2")
        self.pill.pack(side="right")
        self.ui_widgets.append(self.pill)
        self.pill.bind("<Button-1>", lambda e: self.engine.toggle())
        self.update_pill()

        # бинды
        self.section(body, "БИНДЫ")
        for name, title in (("trigger", "Удерживать"),
                            ("press", "Нажимать"),
                            ("toggle", "Вкл / Выкл")):
            row = tk.Frame(body, bg=C["bg"])
            row.pack(fill="x", pady=S(5))
            tk.Label(row, text=title, font=(FONT, 10), bg=C["bg"],
                     fg=C["text"]).pack(side="left")
            clear = self.flat(row, "✕", lambda n=name: self.engine.clear_bind(n),
                              width=3)
            clear.config(fg=C["muted"])
            clear.bind("<Enter>", lambda e, w=clear: w.config(bg=C["hover"], fg=C["danger"]))
            clear.bind("<Leave>", lambda e, w=clear: w.config(bg=C["card"], fg=C["muted"]))
            clear.pack(side="right", padx=(S(6), 0))
            btn = self.flat(row, "", lambda n=name: self.start_capture(n),
                            width=20, bold=True, name=name)
            btn.pack(side="right")
            self.buttons[name] = btn
        self.refresh_binds()

        # скорость
        self.section(body, "СКОРОСТЬ")
        sp = tk.Frame(body, bg=C["bg"])
        sp.pack(pady=(S(2), 0))
        self.flat(sp, "−", lambda: self.step(-1), width=3).pack(side="left")
        self.delay_var = tk.StringVar(value=str(self.cfg["delay_ms"]))
        entry = tk.Entry(sp, textvariable=self.delay_var, width=5, justify="center",
                         font=(FONT, 14, "bold"), bg=C["card"], fg=C["text"],
                         insertbackground=C["text"], relief="flat", bd=0,
                         highlightthickness=1, highlightbackground=C["border"],
                         highlightcolor=C["accent"])
        entry.pack(side="left", padx=S(8), ipady=S(4))
        self.ui_widgets.append(entry)
        entry.bind("<Return>", lambda e: (self.commit_delay(), self.root.focus_set()))
        entry.bind("<FocusOut>", lambda e: self.commit_delay())
        self.flat(sp, "+", lambda: self.step(1), width=3).pack(side="left")
        tk.Label(sp, text="мс", font=(FONT, 10), bg=C["bg"],
                 fg=C["muted"]).pack(side="left", padx=(S(10), 0))
        self.rate = tk.Label(body, font=(FONT, 9), bg=C["bg"], fg=C["muted"])
        self.rate.pack(pady=(S(8), 0))
        self.set_delay(self.cfg["delay_ms"])

        # подсказка
        self.hint = tk.Label(body, text=HINT, font=(FONT, 9), bg=C["bg"],
                             fg=C["muted"], wraplength=S(360), justify="center")
        self.hint.pack(pady=(S(22), 0))

        r.bind("<Button-1>", lambda e: r.focus_set() if e.widget is not entry else None)

    def section(self, parent, text):
        tk.Frame(parent, height=1, bg=C["border"]).pack(fill="x", pady=(self.S(18), self.S(12)))
        tk.Label(parent, text=text, font=(FONT, 8, "bold"), bg=C["bg"],
                 fg=C["muted"]).pack(anchor="w", pady=(0, self.S(4)))

    def flat(self, parent, text, command, width=None, bold=False, name=None):
        lbl = tk.Label(parent, text=text, bg=C["card"], fg=C["text"],
                       font=(FONT, 10, "bold" if bold else "normal"),
                       width=width, padx=self.S(8), pady=self.S(6), cursor="hand2",
                       highlightthickness=1, highlightbackground=C["border"])

        def enter(_):
            if not (name and self.engine.capture == name):
                lbl.config(bg=C["hover"])

        lbl.bind("<Enter>", enter)
        lbl.bind("<Leave>", lambda _: lbl.config(bg=C["card"]))
        lbl.bind("<Button-1>", lambda _: command())
        self.ui_widgets.append(lbl)
        return lbl

    # --- бинды ---
    def refresh_binds(self):
        for name, btn in self.buttons.items():
            b = self.cfg[name]
            empty = is_empty(b)
            btn.config(text="—" if empty else b["name"],
                       fg=C["muted"] if empty else C["text"],
                       highlightbackground=C["border"])

    def start_capture(self, name):
        self.refresh_binds()
        self.engine.begin_capture(name)
        self.buttons[name].config(text="нажми клавиши…", fg=C["accent"],
                                  highlightbackground=C["accent"])

    # --- скорость ---
    def set_delay(self, value):
        value = max(1, min(1000, int(value)))
        self.cfg["delay_ms"] = value
        self.delay_var.set(str(value))
        self.rate.config(text=f"до ≈ {1000 // value} нажатий в секунду")
        save_config(self.cfg)

    def commit_delay(self):
        try:
            self.set_delay(float(self.delay_var.get().replace(",", ".")))
        except ValueError:
            self.set_delay(self.cfg["delay_ms"])

    def step(self, sign):
        d = self.cfg["delay_ms"]
        s = 1 if d < 20 else 5 if d < 100 else 10
        self.set_delay(d + sign * s)

    # --- статус ---
    def update_pill(self):
        if self.engine.enabled.is_set():
            self.pill.config(text="●  Активен", fg=C["accent"])
        else:
            self.pill.config(text="●  Неактивен", fg=C["muted"])

    def flash(self, msg):
        self.hint.config(text=msg, fg=C["danger"])
        self.root.after(2200, lambda: self.hint.config(text=HINT, fg=C["muted"]))

    def poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "enabled":
                    self.update_pill()
                elif kind == "refresh":
                    self.refresh_binds()
                elif kind == "error":
                    self.flash(payload)
        except queue.Empty:
            pass
        self.update_rects()
        self.root.after(40, self.poll)

    def update_rects(self):
        rects = []
        for w in self.ui_widgets:
            try:
                x, y = w.winfo_rootx(), w.winfo_rooty()
                rects.append((x, y, x + w.winfo_width(), y + w.winfo_height()))
            except tk.TclError:
                pass
        self.engine.ui_rects = rects

    def dark_titlebar(self):
        try:
            self.root.update()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            val = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
        except Exception:
            pass

    def close(self):
        self.engine.shutdown()
        save_config(self.cfg)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()