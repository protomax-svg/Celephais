"""The Gate overlay: a black layer over the running desktop, on every monitor.

Deliberately plain tkinter, which ships with Python, so the one-file build
gains no dependency.

One real window per physical monitor, each one fullscreen on its own screen.
That is the whole trick, and it was learned the hard way. The first version
used a single `overrideredirect` window stretched across the virtual desktop.
`overrideredirect` hides a window from the window manager, and KWin, like most
managers, then refuses it the keyboard and claws focus back to the window
underneath. `focus_force` does not survive that: Tk believes it holds the
focus while X disagrees, so nothing typed and Esc never fired. A managed
window gets the keyboard normally, Alt+Tab still works, and the overlay can
never trap the desktop.

Controls are drawn once per monitor, so nothing lands on the seam between two
screens. The copies share one password variable, so typing into whichever copy
holds the keyboard fills them all.

Three screens: the vault key, the Realms, then a sign-in for the Realm itself.
The last one exists so the RDP client never raises its own small dialog in the
middle of the desktop the overlay is covering. Slow work (the tailnet coming up, a
Realm booting) runs in a worker thread and reports back through `after`, so the
overlay never freezes.

`hooks` is supplied by the Gate:
  unlock(password)        -> opens the vault and brings the tailnet up
  realms()                -> list of {realm, vmid, power, seat, ip}
  open_remote(name, say, hide, user, password)
                          -> starts it, waits for READY, launches RDP.
                             It calls hide() just before the RDP window opens.
  stored_password()       -> the vault password this machine keeps, or ""
  rdp_login(realm)        -> (user, password) already known; password may be ""
  devices()               -> [ {id, name, usb, action, present}, ... ]
  set_device(id, action)  -> "seat", "never" or "forget" for that device
  take_seat(name, say, confirmed)
                          -> hands it the physical monitors. Returns the
                             warning dict instead when Core wants telling twice
  park(name, say, confirmed)
                          -> saves its session to disk and frees its RAM
  stop(name, say, confirmed)
                          -> shuts it down
  release(name, say, confirmed)
                          -> takes the RTX and the monitors back off it
"""
import math
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont

import celephais_net                 # for redact(), below

# --- the look ------------------------------------------------------------
# The soft graphite of TS-Drop, kept dark and kept flat. One colour for the
# ground; cards and fields are a faint lift off it with a hairline round them;
# every control is a pill; and one inverted pill per screen marks the thing the
# screen is for - unlock, open, go on. Small print is monospace. Colour only
# ever sits beside a word: the dot by a Realm, a refusal in brick red.
BG = "#131416"
FG = "#f2f2f0"
WHITE = "#ffffff"
INV, ON_INV = "#ecebe8", "#141414"
BAD, OK, WARN = "#d9a19a", "#a8c59a", "#d6c07f"

SANS = ("Inter", "Inter Variable", "Segoe UI Variable Text", "Segoe UI",
        "Noto Sans", "Cantarell", "DejaVu Sans")
MONO = ("JetBrains Mono", "JetBrainsMono Nerd Font", "JetBrainsMono NF",
        "Cascadia Mono", "Consolas", "Noto Sans Mono", "DejaVu Sans Mono")


def _rgb(colour):
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def _hex(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(v))) for v in rgb)


def mix(a, b, amount):
    """`amount` of colour b laid over colour a, as one solid colour.

    Tk has no translucency, so a "4% white" card is worked out here against
    whatever it sits on.
    """
    return _hex(tuple(x + (y - x) * amount for x, y in zip(_rgb(a), _rgb(b))))


DIM = mix(BG, FG, .64)
FAINT = mix(BG, FG, .42)


def lift(ground, amount):
    """A surface `amount` lighter than the ground it sits on."""
    return mix(ground, WHITE, amount)


def rounded(width, height, radius, fill, border, outer, ring=None, margin=0,
            stroke=1.0):
    """The pixels of a smooth rounded rectangle, ready for PhotoImage.put.

    Tk's canvas draws no smooth edges on X11 or Windows, and a pill with
    stair-stepped ends looks broken, so shapes are painted here instead: each
    edge pixel is mixed by how much of it the shape covers. The image is
    opaque - it is painted onto `outer`, the colour it will sit on - so nothing
    needs alpha. `ring` is a soft halo in the margin, which is how focus shows.

    Only one corner is worked out. Past the corner every row (and column) is
    the same as the last one in it, and the other three corners are mirrors.
    """
    full_w, full_h = width + 2 * margin, height + 2 * margin
    radius = max(1.5, min(radius, width / 2, height / 2))
    cx, cy = full_w / 2, full_h / 2
    hx, hy = width / 2 - radius, height / 2 - radius
    f, b, o = _rgb(fill), _rgb(border or fill), _rgb(outer)
    g = _rgb(ring) if ring else None

    def lerp(p, q, t):
        return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t,
                p[2] + (q[2] - p[2]) * t)

    def pixel(x, y):
        qx = abs(x + .5 - cx) - hx
        qy = abs(y + .5 - cy) - hy
        d = (math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0)
             - radius)                     # signed distance to the edge
        ground = o
        if g and d < margin + .5:
            ground = lerp(o, g, min(1.0, margin + .5 - d))
        cover = .5 - d
        if cover <= 0:
            return _hex(ground)
        inside = lerp(b, f, max(0.0, min(1.0, -d - stroke + .5)))
        return _hex(lerp(ground, inside, min(1.0, cover)))

    half_w, half_h = (full_w + 1) // 2, (full_h + 1) // 2
    edge = math.ceil(margin + radius)
    kx, ky = min(edge, half_w - 1), min(edge, half_h - 1)
    corner = [[pixel(x, y) for x in range(kx + 1)] for y in range(ky + 1)]
    rows = []
    for y in range(full_h):
        line = corner[min(y, full_h - 1 - y, ky)]
        rows.append("{" + " ".join(line[min(x, full_w - 1 - x, kx)]
                                   for x in range(full_w)) + "}")
    return " ".join(rows)


def reason(error):
    """What this screen may say about a failure: the message, with any secret
    taken out of it.

    The last stop before an exception becomes text across every monitor. The
    hooks reach a long way down - Core, Tailscale, an RDP client - and one of
    them quoting a command line back is all it takes to put an auth key on the
    screen, so nothing is rendered that did not come through here.
    """
    return celephais_net.redact(str(error)).strip()


# How long the dark screen covers the hand-over to an RDP client before it
# withdraws from under - or, where the window manager stacked it wrong, from
# in front of - the client's window. See Overlay.step_aside.
STEP_ASIDE_MS = 6000


def _wayland():
    return bool(os.environ.get("WAYLAND_DISPLAY")) and sys.platform != "win32"


def screens(root):
    """Every physical monitor as (x, y, width, height), in desktop pixels.

    Empty when the platform will not say, which is the signal to fall back to
    a single window and let the window manager fullscreen it wherever it
    already is. One correct screen beats a window stretched across the whole
    desktop with its controls sitting on the seam between two monitors.
    """
    rects = []
    if _wayland():
        # A Wayland client is not allowed to place its own windows, and
        # Hyprland puts each new XWayland window on the active workspace. One
        # window per monitor came out as a 626x335 box floating on the laptop
        # screen and a fullscreen window on the other one, with the third
        # monitor untouched. So ask for nothing: one window, and the
        # compositor fullscreens it where it already is, which is the screen
        # the person is looking at.
        return rects
    try:
        if sys.platform == "win32":
            import ctypes

            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                      ctypes.c_void_p, ctypes.POINTER(RECT),
                                      ctypes.c_double)

            def collect(_monitor, _dc, box, _data):
                r = box.contents
                rects.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
                return 1

            ctypes.windll.user32.EnumDisplayMonitors(None, None, proc(collect), 0)
        else:
            out = subprocess.run(["xrandr", "--listmonitors"], timeout=5,
                                 capture_output=True, text=True).stdout
            for w, h, x, y in re.findall(r"(\d+)/\d+x(\d+)/\d+\+(-?\d+)\+(-?\d+)",
                                         out):
                rects.append((int(x), int(y), int(w), int(h)))
    except Exception:                      # no xrandr, no Windows, no display
        pass
    return rects


def _crisp():
    """Ask Windows for real pixels before any window exists.

    A window that has not said it understands display scaling is drawn small
    and then stretched by the compositor, which turns every letter soft. Tk
    has no setting for this; it has to be declared on the process, and before
    the first window. Nothing to do anywhere else: X11 hands out real pixels
    already.
    """
    if os.name != "nt":
        return
    import ctypes
    for call in (lambda: ctypes.windll.shcore.SetProcessDpiAwareness(1),
                 lambda: ctypes.windll.user32.SetProcessDPIAware()):
        try:
            call()
            return
        except Exception:                 # old Windows, or already set
            continue


class Overlay:
    focus_widgets = ()

    def __init__(self, hooks):
        self.hooks = hooks
        self.events = queue.Queue()
        _crisp()
        self.root = tk.Tk()
        # Real pixels mean a point is no longer 1/72 of an inch to Tk, so the
        # text would come out tiny. Scaling puts the sizes back.
        self.root.tk.call("tk", "scaling",
                          self.root.winfo_fpixels("1i") / 72.0)
        # Shapes and type are laid out in pixels at 96 dpi and grown with the
        # screen, so a 150% Windows laptop gets the same proportions.
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        families = set(tkfont.families(self.root))
        self.sans = next((f for f in SANS if f in families), "TkDefaultFont")
        self.mono = next((f for f in MONO if f in families), "TkFixedFont")
        self.shapes = {}           # painted pills and cards, shared by every window
        self.focus_ticket = 0      # which claim_focus run is the current one
        self.root.title("Celephais")
        # None means "wherever you are": one window, no placing, which is the
        # fallback on a host that will not report its monitors.
        self.rects = screens(self.root) or [None]

        self.windows, self.panes = [], []
        for index, rect in enumerate(self.rects):
            win = self.root if index == 0 else tk.Toplevel(self.root)
            win.title("Celephais")
            win.configure(bg=BG)
            if rect:
                # Place it on the target monitor first; the manager then makes
                # it fullscreen on the screen it is already sitting on.
                x, y, w, h = rect
                win.geometry(f"{w}x{h}+{x}+{y}")
                win.update_idletasks()
            win.attributes("-fullscreen", True)
            win.attributes("-topmost", True)
            win.protocol("WM_DELETE_WINDOW", self.leave)
            content = tk.Frame(win, bg=BG)
            content.place(relx=0.5, rely=0.5, anchor="center")
            self.windows.append(win)
            self.panes.append(content)

        self.rdp = {}              # realm -> (user, password), asked once each
        self.aside = False         # stepped aside for an RDP client
        # None until the realm screen asks the Gate what this machine prefers;
        # the vault is not open yet when this runs.
        self.one_monitor = None
        self.monitor_switches = []
        self.root.bind_all("<Escape>", lambda _e: self.leave())
        self.root.after(80, self._drain)

    # --- plumbing -------------------------------------------------------
    def claim_focus(self, tries=8, ticket=None):
        """Point every window at its own entry, then ask for the keyboard.

        Tk keeps a separate focus for each toplevel. The manager hands the
        keyboard to one window of its choosing, usually the last one mapped,
        so setting the focus on one window's entry is not enough: keys arrive
        at a different window where nothing is focused and vanish. Every
        window gets its own entry focused, and then it does not matter which
        one the manager picks.

        Asking is repeated for about a second, because a desktop that was busy
        starting something else can take a moment to settle.

        The keyboard is forced onto the entry itself, never onto the window.
        `focus -force` on a toplevel makes the toplevel the focus, so the old
        `root.focus_force()` after the entries undid them: keys went to the
        bare window, and nothing could be typed until a field was clicked.
        And an entry somebody has already clicked into is left alone. The
        repeats used to put the cursor back in the password box for a second
        after the sign-in screen appeared, so a click on the username box in
        that second was taken away again and had to be made twice.

        Each call starts a new run and ends any older one, so a run left over
        from the screen before cannot reach into this one.
        """
        if ticket is None:
            self.focus_ticket += 1
            ticket = self.focus_ticket
        elif ticket != self.focus_ticket:
            return
        try:
            if self.root.state() == "withdrawn" or self.aside:
                # Stepped aside, the overlay is still mapped: without this a
                # grab still queued from the realm screen would take the
                # keyboard back from the remote desktop a moment after it
                # opened.
                return
            lead = None
            for widget in self.focus_widgets:
                window = widget.winfo_toplevel()
                chosen = self.chosen_entry(window)
                if chosen is None:
                    widget.focus_set()            # per window, not per app
                    chosen = widget
                if window is self.root:
                    lead = chosen
            (lead or self.root).focus_force()     # prefer the primary monitor
        except tk.TclError:                       # window already gone
            return
        if tries:
            self.root.after(150, self.claim_focus, tries - 1, ticket)

    def chosen_entry(self, window):
        """The entry on that window the cursor was last put in, if it is
        still there; None when nobody has picked one."""
        try:
            widget = self.root.nametowidget(
                str(self.root.tk.call("focus", "-lastfor", window)))
        except (KeyError, tk.TclError):
            return None
        return widget if isinstance(widget, tk.Entry) else None

    def hide(self):
        """Get out of the way of a child window, such as the RDP client."""
        for win in self.windows:
            try:
                win.attributes("-topmost", False)
                win.withdraw()
            except tk.TclError:
                pass

    def step_aside(self):
        """Make way for the RDP client without showing the desktop between.

        hide() withdrew every window before the client was launched, and for
        the second or two until its window appeared the person was looking at
        their own desktop, icons and all, between the Gate and the Realm. Now
        the overlay stays, empty and dark, and only stops being topmost: the
        client's window opens over it, and if the client is shown on fewer
        monitors than there are, the others stay dark rather than showing the
        desktop.

        Then, once the client has had STEP_ASIDE_MS to put its window up, the
        overlay withdraws as before. A new window is normally put above
        everything that is not topmost, but not everywhere - Hyprland opens it
        behind a fullscreen one by default - and a dark screen in front of a
        connected session is far worse than none: Esc on it would close the
        Gate, and the session with it. By then the client's window is up and
        covers the withdrawal; a session that has already ended has called
        show(), and is not withdrawn after the fact.
        """
        self.aside = True
        self.clear()
        for win in self.windows:
            try:
                win.attributes("-topmost", False)
            except tk.TclError:
                pass
        self.root.after(STEP_ASIDE_MS, lambda: self.aside and self.hide())

    def show(self):
        self.aside = False
        for win in self.windows:
            try:
                win.deiconify()
                win.attributes("-topmost", True)
            except tk.TclError:
                pass
        self.claim_focus()

    def leave(self):
        try:
            # Drop the queued callbacks first. Destroying with `after` jobs
            # still pending makes Tcl complain about commands that no longer
            # exist, which reads like a crash and is only litter.
            for job in self.root.tk.call("after", "info"):
                self.root.after_cancel(job)
            self.root.destroy()
        except tk.TclError:
            pass

    def _drain(self):
        """Apply whatever the worker thread sent us. Tk is not thread safe.

        One callback must never stop the loop. A worker that finishes after
        its screen has been replaced writes into widgets that no longer exist,
        and the TclError used to escape here and take the drain with it: from
        then on nothing the workers sent ever arrived, and the overlay sat on
        a dead screen with no word of why.
        """
        while True:
            try:
                fn = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:      # a stale screen, usually
                print(f"overlay: {exc}", file=sys.stderr, flush=True)
        self.root.after(80, self._drain)

    def post(self, fn):
        self.events.put(fn)

    def work(self, job, done):
        def run():
            try:
                result = job()
            except (Exception, SystemExit) as exc:  # show it, never swallow it
                # SystemExit is a BaseException, so `except Exception` let it
                # past. The Gate raises it for a boot timeout and for a missing
                # RDP client, and the thread died silently every time: no
                # message, and the overlay stayed hidden for ever.
                # Python clears the name at the end of the except block, so
                # the callback has to capture it under its own name.
                failure = exc
                self.post(lambda: done(None, failure))
                return
            self.post(lambda: done(result, None))
        threading.Thread(target=run, daemon=True).start()

    def clear(self):
        self.focus_widgets = ()
        for pane in self.panes:
            for child in pane.winfo_children():
                child.destroy()

    # --- widgets --------------------------------------------------------
    # Every control is a real Tk widget - a Button you can invoke, an Entry
    # you can type in - with a painted pill behind it. Nothing is drawn on a
    # canvas and hit-tested by hand, so the keyboard, Tab and the checks in
    # test_ui all see ordinary widgets.
    def px(self, value):
        return int(round(value * self.scale))

    def pad(self, value):
        if isinstance(value, (tuple, list)):
            return tuple(self.px(v) for v in value)
        return self.px(value)

    def font(self, size, mono=False):
        """Sizes are pixels at 96 dpi; a negative size is pixels to Tk."""
        return (self.mono if mono else self.sans, -self.px(size))

    def shape(self, width, height, fill, border, outer, radius=None, ring=None,
              margin=0):
        """A painted rounded rectangle as a PhotoImage, made once and kept.

        The cache also keeps the images alive: Tk drops an image whose last
        Python reference goes, and the widget showing it goes blank.
        """
        if radius is None:
            radius = height / 2                     # a pill
        key = (width, height, fill, border, outer, radius, ring, margin)
        image = self.shapes.get(key)
        if image is None:
            image = tk.PhotoImage(master=self.root, width=width + 2 * margin,
                                  height=height + 2 * margin)
            image.put(rounded(width, height, radius, fill, border, outer,
                              ring, margin))
            self.shapes[key] = image
        return image

    def label(self, parent, text, size=14, colour=FG, pady=4, mono=False,
              wrap=0, anchor=None, padx=0):
        widget = tk.Label(parent, text=text, bg=parent.cget("bg"), fg=colour,
                          font=self.font(size, mono), justify="center",
                          wraplength=self.px(wrap) if wrap else 0)
        widget.pack(pady=self.pad(pady), anchor=anchor, padx=self.pad(padx))
        return widget

    def kicker(self, pane, text):
        """The small mono line above a title: where you are."""
        return self.label(pane, text, 12, FAINT, pady=(0, 6), mono=True)

    def title(self, pane, text, pady=(0, 6)):
        return self.label(pane, text, 28, FG, pady=pady)

    def note(self, pane, text, colour=DIM, pady=(0, 18)):
        return self.label(pane, text, 13.5, colour, pady=pady, wrap=560)

    def status(self, pane, text, colour=DIM, pady=(12, 0)):
        """The line that says what is happening, or what went wrong."""
        return self.label(pane, text, 12, colour, pady=pady, mono=True, wrap=560)

    def caption(self, pane, text):
        """A field's name, lined up with the text inside the field below it
        however wide the rest of the screen is."""
        surface = pane.cget("bg")
        row = tk.Frame(pane, bg=surface, height=self.px(26),
                       width=self.px(self.FIELD_W + 2 * self.HALO))
        row.pack_propagate(False)
        row.pack()
        widget = tk.Label(row, text=text, bg=surface, fg=FAINT,
                          font=self.font(11, mono=True))
        widget.pack(side="left", anchor="s", padx=(self.px(self.FIELD_INSET), 0))
        return widget

    FIELD_W, FIELD_H, FIELD_INSET, HALO = 340, 42, 21, 3

    def button(self, parent, text, command, accent=False, wide=False,
               small=False, ghost=False, fit=()):
        """A pill button. `accent` is the inverted one, the thing the screen
        is for; `ghost` is bare text, for leave and back; `fit` names other
        texts this button will later carry, so it is drawn wide enough."""
        outer = parent.cget("bg")
        size = 12 if ghost else 12.5 if small else 13.5
        font = self.font(size, mono=ghost)
        widget = tk.Button(parent, text=text, command=command, font=font,
                           bg=outer, activebackground=outer, bd=0,
                           relief="flat", overrelief="flat",
                           highlightthickness=0, cursor="hand2", takefocus=1)
        if ghost:
            widget.config(fg=FAINT, activeforeground=FG,
                          padx=self.px(10), pady=self.px(6))
            looks = None
        else:
            measure = tkfont.Font(root=self.root, font=font).measure
            height = self.px(30 if small else self.FIELD_H if wide else 36)
            width = (self.px(self.FIELD_W) if wide else
                     max(measure(t) for t in (text, *fit))
                     + self.px(28 if small else 36))
            halo = self.px(self.HALO)
            if accent:
                fill, hover, border = INV, mix(INV, WHITE, .55), INV
                ink, focus = ON_INV, INV
            else:
                fill, hover = lift(outer, .045), lift(outer, .09)
                border, ink, focus = lift(outer, .14), FG, lift(outer, .5)
            ring = lift(outer, .1)
            looks = {
                "rest": self.shape(width, height, fill, border, outer,
                                   margin=halo),
                "hover": self.shape(width, height, hover, border, outer,
                                    margin=halo),
                "focus": self.shape(width, height, fill, focus, outer,
                                    ring=ring, margin=halo),
            }
            widget.config(image=looks["rest"], compound="center", fg=ink,
                          activeforeground=ink, padx=0, pady=0)
        self._respond(widget, looks)
        return widget

    def _respond(self, widget, looks):
        """Hover and keyboard focus for a pill: swap its painting, and let
        Return press it as well as Space."""
        state = {"hover": False, "focus": False}

        def paint():
            try:
                if looks is None:
                    widget.config(fg=FG if state["hover"] or state["focus"]
                                  else FAINT)
                else:
                    widget.config(image=looks["focus"] if state["focus"] else
                                  looks["hover"] if state["hover"] else
                                  looks["rest"])
            except tk.TclError:                   # gone with its screen
                pass

        def mark(key, value):
            state[key] = value
            paint()

        widget.bind("<Enter>", lambda _e: mark("hover", True), add="+")
        widget.bind("<Leave>", lambda _e: mark("hover", False), add="+")
        widget.bind("<FocusIn>", lambda _e: mark("focus", True), add="+")
        widget.bind("<FocusOut>", lambda _e: mark("focus", False), add="+")
        widget.bind("<Return>", lambda _e: widget.invoke())
        widget.bind("<KP_Enter>", lambda _e: widget.invoke())

    @staticmethod
    def say_on(widgets, text, colour=DIM):
        """Same message on every monitor's copy of a label."""
        for widget in widgets:
            try:
                widget.config(text=text, fg=colour)
            except tk.TclError:
                pass

    def field(self, pane, variable, entries, on_return, secret=False,
              eyes=None):
        """An entry inside a pill. Clicking anywhere on the pill puts the
        cursor in it, and the pill lights up while it has the keyboard.

        The entry stays a direct child of the pane and is only placed over
        the painting, so each monitor's copy is found the same way as before.
        """
        outer = pane.cget("bg")
        width, height = self.px(self.FIELD_W), self.px(self.FIELD_H)
        halo, inset = self.px(self.HALO), self.px(self.FIELD_INSET - self.HALO)
        fill = lift(outer, .04)
        rest = self.shape(width, height, fill, lift(outer, .14), outer,
                          margin=halo)
        lit = self.shape(width, height, fill, lift(outer, .5), outer,
                         ring=lift(outer, .08), margin=halo)
        back = tk.Label(pane, image=rest, bd=0, bg=outer, highlightthickness=0,
                        cursor="xterm")
        back.pack()
        entry = tk.Entry(pane, textvariable=variable,
                         show="•" if secret else "", font=self.font(15),
                         bg=fill, fg=FG, disabledbackground=fill,
                         disabledforeground=DIM, readonlybackground=fill,
                         insertbackground=FG,
                         insertwidth=max(1, self.px(1.5)),
                         selectbackground=lift(fill, .2), selectforeground=FG,
                         relief="flat", bd=0, highlightthickness=0)
        room = self.px(52) if secret else 0
        entry.place(in_=back, x=halo + inset, rely=.5, anchor="w",
                    width=width - 2 * inset - room)
        entry.bind("<Return>", on_return)
        entry.bind("<KP_Enter>", on_return)
        entry.bind("<FocusIn>", lambda _e: back.config(image=lit), add="+")
        entry.bind("<FocusOut>", lambda _e: back.config(image=rest), add="+")

        def to_entry(_event):
            entry.focus_set()
            entry.icursor("end")
        back.bind("<Button-1>", to_entry)
        entries.append(entry)
        if secret:
            self.eye(pane, back, fill, halo, entries, eyes)
        return entry

    def eye(self, pane, back, fill, halo, entries, eyes):
        """The show/hide switch at the end of a hidden field.

        Revealing matters: three keyboard layouts on one machine is normal
        here, and a password typed under the wrong one looks exactly like a
        password typed wrong. Every monitor's copies share one list, so the
        eye works whichever copy you click. It takes no focus, so Tab goes
        from field to field and on to the button.
        """
        def reveal():
            hidden = bool(entries[0].cget("show"))
            for widget in entries:
                widget.config(show="" if hidden else "•")
            for widget in eyes:
                widget.config(text="hide" if hidden else "show")

        eye = tk.Button(pane, text="show", command=reveal,
                        font=self.font(11.5, mono=True), fg=FAINT,
                        activeforeground=FG, bg=fill, activebackground=fill,
                        bd=0, relief="flat", overrelief="flat",
                        highlightthickness=0, padx=self.px(4), pady=0,
                        cursor="hand2", takefocus=0)
        eye.place(in_=back, relx=1, x=-(halo + self.px(14)), rely=.5,
                  anchor="e")
        eye.bind("<Enter>", lambda _e: eye.config(fg=FG), add="+")
        eye.bind("<Leave>", lambda _e: eye.config(fg=FAINT), add="+")
        eyes.append(eye)
        return eye

    def card(self, parent, fill_in, pad=(20, 6)):
        """A rounded card with a hairline round it. `fill_in(inner)` puts
        the rows in; the card is painted to fit once they are there."""
        outer = parent.cget("bg")
        fill = lift(outer, .045)
        holder = tk.Frame(parent, bg=outer)
        inner = tk.Frame(holder, bg=fill)
        fill_in(inner)
        side, top = self.pad(pad)
        # The rows sit at least a corner's width in from the sides, so their
        # square edges never reach the rounding.
        inner.pack(padx=side, pady=top)
        holder.update_idletasks()
        width = inner.winfo_reqwidth() + 2 * side
        height = inner.winfo_reqheight() + 2 * top
        back = tk.Label(holder, bd=0, bg=outer, highlightthickness=0,
                        image=self.shape(width, height, fill, lift(outer, .085),
                                         outer, radius=min(side, self.px(18))))
        back.place(x=0, y=0)
        back.lower()
        return holder

    def rule(self, parent, row, span):
        """A hairline between two rows of a card."""
        tk.Frame(parent, bg=lift(parent.cget("bg"), .06), height=1
                 ).grid(row=row, column=0, columnspan=span, sticky="ew")

    # --- screens --------------------------------------------------------
    def ask_password(self, message=None):
        self.clear()
        self.password = tk.StringVar()            # shared by every copy
        entries, status, eyes = [], [], []

        for pane in self.panes:
            self.kicker(pane, "celephais")
            self.title(pane, "insert the key", pady=(0, 22))
            self.field(pane, self.password, entries, lambda _e: submit(),
                       secret=True, eyes=eyes)
            status.append(self.status(pane, message or "",
                                      BAD if message else DIM))

        def submit(_event=None):
            password = self.password.get()
            if not password:
                return
            for entry in entries:
                entry.config(state="disabled")
            self.say_on(status, "opening the vault…")
            self.work(lambda: self.hooks["unlock"](password), after_unlock)

        def after_unlock(_result, error):
            if error:
                self.ask_password(reason(error))
            else:
                self.show_realms()

        for pane in self.panes:
            self.button(pane, "unlock", submit, accent=True, wide=True
                        ).pack(pady=self.pad((14, 0)))
            self.button(pane, "leave", self.leave, ghost=True
                        ).pack(pady=self.pad((8, 0)))
            self.label(pane, "or press Esc", 11, FAINT, pady=0, mono=True)

        self.submit = submit            # the hidden self-check calls this
        self.focus_widgets = entries
        self.claim_focus()

    def monitor_text(self):
        return ("remote desktop: one monitor" if self.one_monitor
                else "remote desktop: every monitor")

    def flip_monitors(self):
        """Put the remote desktop on one screen, or back on all of them.

        Nothing is reread and nothing is sent: the choice is carried into the
        next connection, so a Realm that is already open is not disturbed by
        it. Every screen's copy of the switch is relabelled, like every other
        control the overlay mirrors.
        """
        self.one_monitor = not self.one_monitor
        for switch in self.monitor_switches:
            try:
                switch.config(text=self.monitor_text())
            except tk.TclError:                   # that screen is gone already
                pass

    @staticmethod
    def power_colour(realm):
        if realm.get("error"):
            return BAD
        return {"READY": OK, "BOOTING": WARN, "ASLEEP": WARN}.get(
            realm.get("power"), FAINT)

    def show_realms(self, note=""):
        self.clear()
        if self.one_monitor is None:
            prefers = self.hooks.get("prefer_one_monitor")
            self.one_monitor = bool(prefers and prefers())
        tables, status = [], []
        self.monitor_switches = []
        for pane in self.panes:
            self.kicker(pane, "celephais")
            self.title(pane, "choose a realm", pady=(0, 18))
            rows = tk.Frame(pane, bg=BG)
            rows.pack()
            tables.append(rows)
            status.append(self.status(pane, note, pady=(14, 0)))
            foot = tk.Frame(pane, bg=BG)
            foot.pack(pady=self.pad((14, 0)))
            switch = self.button(foot, self.monitor_text(), self.flip_monitors,
                                 small=True,
                                 fit=("remote desktop: one monitor",
                                      "remote desktop: every monitor"))
            switch.pack(side="left")
            self.monitor_switches.append(switch)
            self.button(foot, "leave", self.leave, ghost=True
                        ).pack(side="left", padx=self.pad((10, 0)))

        def refresh(realms, error):
            if error:
                self.say_on(status, reason(error), BAD)
                return
            self.say_on(status, note)
            for rows in tables:
                if not rows.winfo_exists():       # the screen moved on meanwhile
                    continue
                self.card(rows, lambda inner: self.realm_rows(inner, realms)
                          ).pack()

        self.say_on(status, "reading the realms…")
        self.work(self.hooks["realms"], refresh)

    def realm_rows(self, inner, realms):
        surface = inner.cget("bg")
        if not realms:
            tk.Label(inner, text="no realms yet", bg=surface, fg=FAINT,
                     font=self.font(13.5)).grid(row=0, column=0,
                                                pady=self.px(14))
            return
        inner.grid_columnconfigure(1, minsize=self.px(110))
        inner.grid_columnconfigure(2, minsize=self.px(200))
        for index, realm in enumerate(realms):
            row = index * 2
            if index:
                self.rule(inner, row - 1, 9)
            seat = " · on the monitors" if realm.get("seat") else ""
            # A Realm Proxmox cannot answer for says only "error" in a column
            # this narrow, which tells nobody anything.
            trouble = realm.get("error")
            tk.Label(inner, text="●", bg=surface,
                     fg=self.power_colour(realm), font=self.font(12)
                     ).grid(row=row, column=0, padx=self.pad((0, 12)),
                            pady=self.px(12))
            tk.Label(inner, text=realm["realm"], bg=surface, fg=FG,
                     font=self.font(15), anchor="w"
                     ).grid(row=row, column=1, sticky="w")
            tk.Label(inner, text=f"{realm['power'].lower()}{seat}", bg=surface,
                     fg=BAD if trouble else FAINT, font=self.font(12, mono=True),
                     anchor="w"
                     ).grid(row=row, column=2, sticky="w", padx=self.pad((12, 12)))
            if trouble:
                tk.Label(inner, text=trouble, bg=surface, fg=BAD, anchor="w",
                         font=self.font(12, mono=True),
                         wraplength=self.px(480), justify="left"
                         ).grid(row=row, column=3, columnspan=6, sticky="w",
                                padx=self.px(4))
                continue
            name = realm["realm"]
            # One row shows only what makes sense for that Realm right now: no
            # parking what is not running, no taking monitors back off a Realm
            # that does not hold them.
            offered = {"open_remote": ("open here", True),
                       "take_seat": ("use the monitors", False)}
            if realm["power"] == "READY":
                offered["park"] = ("park", False)
            # Anything running can be stopped, whatever it looks like from
            # here. Offering stop only when READY left a Realm that never got
            # there - asleep, or with no remote desktop - holding the monitors
            # with no way to get them back.
            if realm["power"] in ("READY", "BOOTING", "ASLEEP"):
                offered["stop"] = ("stop", False)
            if realm.get("seat"):
                offered["release"] = ("give the monitors back", False)
            # Only a Realm that is up can be asked: the choice is kept inside
            # the guest, and the agent answers for nobody when the VM is off.
            if realm["power"] == "READY":
                offered["desktop"] = ("desktop", False)
            # A fixed column per action, so the same button sits under the
            # same button on every row.
            for column, action in enumerate(("open_remote", "take_seat", "park",
                                             "stop", "release", "desktop"),
                                            start=3):
                if action not in offered:
                    continue
                text, accent = offered[action]
                self.button(inner, text,
                            lambda n=name, a=action: self.go(a, n),
                            accent=accent, small=True
                            ).grid(row=row, column=column, padx=self.px(1),
                                   sticky="w")

    def ask_login(self, name, message=None):
        """Sign in to the Realm, in our own screen.

        FreeRDP would ask for this itself, in a small window of its own, after
        the overlay had already stepped aside for it. Asking here keeps the
        whole handover inside one full-screen surface.

        The cursor starts in the username box when there is no username yet,
        and in the password box when there is. Return in the username box moves
        on to the password, and opens only once both are filled.
        """
        self.clear()
        user, password = self.rdp.get(name) or ("", "")
        self.rdp_user = tk.StringVar(value=user)
        self.rdp_password = tk.StringVar(value=password)
        users, secrets, eyes, status = [], [], [], []

        def onward(index):
            if self.rdp_password.get():
                submit()
            else:
                secrets[index].focus_set()

        for index, pane in enumerate(self.panes):
            self.kicker(pane, "sign in")
            self.title(pane, name, pady=(0, 14))
            self.caption(pane, "username")
            self.field(pane, self.rdp_user, users,
                       lambda _e, i=index: onward(i))
            self.caption(pane, "password")
            self.field(pane, self.rdp_password, secrets, lambda _e: submit(),
                       secret=True, eyes=eyes)
            status.append(self.status(pane, message or "",
                                      BAD if message else DIM))

        def submit(_event=None):
            if not self.rdp_user.get().strip():
                # Nothing fills the name in any more, so it can be missing.
                # An empty one is refused by the Realm as a bad password.
                self.say_on(status, "the username is missing", BAD)
                users[0].focus_force()
                return
            if not self.rdp_password.get():
                return
            self.rdp[name] = (self.rdp_user.get().strip(),
                              self.rdp_password.get())
            self.go("open_remote", name)

        for pane in self.panes:
            self.button(pane, "open", submit, accent=True, wide=True
                        ).pack(pady=self.pad((14, 0)))
            self.button(pane, "back", self.show_realms, ghost=True
                        ).pack(pady=self.pad((8, 0)))

        self.submit_login = submit      # the headless self-check calls this
        self.focus_widgets = secrets if self.rdp_user.get() else users
        self.claim_focus()

    def ask_confirm(self, name, warning, proceed):
        """Core answered that going on throws something away. Say what, and
        make it a second, deliberate press rather than a surprise."""
        self.clear()
        for pane in self.panes:
            self.kicker(pane, "one more press")
            self.title(pane, name, pady=(0, 10))
            self.note(pane, warning, BAD, pady=(0, 22))
            self.button(pane, "go on", proceed, accent=True, wide=True
                        ).pack()
            self.button(pane, "back", self.show_realms, ghost=True
                        ).pack(pady=self.pad((8, 0)))
        self.focus_widgets = ()
        self.claim_focus()

    def ask_devices(self, name, devices):
        """What is plugged in that nobody has decided about yet.

        A Realm on the monitors can only use the devices the host hands it, so
        this is the moment to decide: a keyboard nobody approved stays on the
        host and the Realm comes up without one. Decided once, by make and
        model, and it holds in any socket.
        """
        self.clear()
        unknown = [d for d in devices if d.get("present") and not d.get("action")]
        if not unknown:
            return self.go("take_seat", name, checked=True)

        def decide(ident, action):
            self.work(lambda: self.hooks["set_device"](ident, action),
                      lambda _r, error: self.go("take_seat", name)
                      if not error else self.show_realms(reason(error)))

        def rows(inner):
            surface = inner.cget("bg")
            for index, device in enumerate(unknown):
                row = index * 2
                if index:
                    self.rule(inner, row - 1, 4)
                tk.Label(inner, text=device["name"], bg=surface, fg=FG,
                         anchor="w", font=self.font(14.5)
                         ).grid(row=row, column=0, sticky="w", pady=self.px(12))
                about = device["usb"]
                if device.get("role"):
                    about += "   " + device["role"]
                tk.Label(inner, text=about, bg=surface, fg=FAINT, anchor="w",
                         font=self.font(12, mono=True)
                         ).grid(row=row, column=1, sticky="w",
                                padx=self.pad((14, 18)))
                self.button(inner, "with the monitors",
                            lambda i=device["id"]: decide(i, "seat"),
                            accent=True, small=True
                            ).grid(row=row, column=2, padx=self.px(1))
                self.button(inner, "leave it alone",
                            lambda i=device["id"]: decide(i, "never"),
                            small=True
                            ).grid(row=row, column=3, padx=self.px(1))

        for pane in self.panes:
            self.kicker(pane, name)
            self.title(pane, "new devices", pady=(0, 4))
            self.note(pane, "decide before the monitors move")
            self.card(pane, rows).pack()
            self.button(pane, "go on without deciding",
                        lambda: self.go("take_seat", name, checked=True)
                        ).pack(pady=self.pad((20, 0)))
            self.button(pane, "back", self.show_realms, ghost=True
                        ).pack(pady=self.pad((6, 0)))
        self.focus_widgets = ()
        self.claim_focus()

    def ask_desktop(self, name, info):
        """Which desktop this Realm comes up in, and a way to change it.

        The Realm answers for itself: what it boots into, what is installed on
        it, and which of those Celephais can actually serve - a Wayland
        desktop that is not GNOME is listed and refused, with the reason
        where the button would be, because a desktop nobody can connect to is
        worth knowing about before it is chosen rather than after.

        Choosing is not free and the screen says so: the session is logged
        out, so everything open in it closes, and the Realm is away for as
        long as it takes to log back in.
        """
        self.clear()
        choices = info.get("choices") or []
        current = info.get("current", "")

        def rows(inner):
            surface = inner.cget("bg")
            inner.grid_columnconfigure(0, minsize=self.px(170))
            for index, choice in enumerate(choices):
                row = index * 2
                if index:
                    self.rule(inner, row - 1, 4)
                here = choice["name"] == current
                tk.Label(inner, text=choice["label"], bg=surface, anchor="w",
                         fg=FG if choice.get("usable") else FAINT,
                         font=self.font(14.5)
                         ).grid(row=row, column=0, sticky="w", pady=self.px(12))
                tk.Label(inner, text="now" if here else "", bg=surface,
                         fg=OK, font=self.font(12, mono=True), width=4
                         ).grid(row=row, column=1, sticky="w")
                if choice.get("usable"):
                    tk.Label(inner, text=choice.get("backend", ""), bg=surface,
                             fg=FAINT, font=self.font(12, mono=True), width=10,
                             anchor="w"
                             ).grid(row=row, column=2, sticky="w",
                                    padx=self.px(8))
                    if not here:
                        self.button(inner, "boot into this",
                                    lambda c=choice["name"]: self.switch(name, c),
                                    small=True
                                    ).grid(row=row, column=3, sticky="e")
                else:
                    # The reason, where its button would have been: a desktop
                    # that cannot be served is not a choice, and saying only
                    # "no" would send somebody looking for a fault.
                    tk.Label(inner, text=choice.get("why", ""), bg=surface,
                             fg=FAINT, font=self.font(12, mono=True),
                             wraplength=self.px(300), justify="left",
                             anchor="w"
                             ).grid(row=row, column=2, columnspan=2,
                                    sticky="w", padx=self.px(8))

        for pane in self.panes:
            self.kicker(pane, name)
            self.title(pane, f"desktop for {name}", pady=(0, 4))
            self.note(pane, "it boots into this, and comes back into it after "
                            "every restart")
            if choices:
                self.card(pane, rows).pack()
            else:
                self.note(pane, info.get("detail", "this Realm cannot choose "
                                                   "its desktop"), BAD)
            self.status(pane, "switching logs the session out: everything "
                              "open in it closes", FAINT, pady=(16, 0))
            # The agent's desktop is not one of the choices above and must not
            # look like one: nothing switches to it, it is already running
            # beside whichever the Realm boots into, and opening it leaves
            # that one exactly where it was.
            agent = info.get("agent")
            if agent:
                where = agent.get("display", "")
                what = (agent.get("session") or "").title() or "a desktop"
                kind = (agent.get("type") or "").upper()
                self.status(pane, f"this Realm also keeps a desktop of its own "
                                  f"for an agent: {what} on {kind}, at {where}",
                            DIM, pady=(14, 6))
                if agent.get("running"):
                    self.button(pane, "watch the agent",
                                lambda: self.go("open_agent", name), small=True
                                ).pack()
                else:
                    self.status(pane, "it is not running", BAD, pady=0)
            self.button(pane, "back", self.show_realms, ghost=True
                        ).pack(pady=self.pad((14, 0)))
        self.focus_widgets = ()
        self.claim_focus()

    def progress(self, name, first):
        """A Realm's name and one line that keeps saying what it is doing."""
        self.clear()
        lines = []
        for pane in self.panes:
            self.kicker(pane, "celephais")
            self.title(pane, name, pady=(0, 8))
            lines.append(self.label(pane, first, 13.5, DIM))
            self.button(pane, "leave", self.leave, ghost=True
                        ).pack(pady=self.pad((18, 0)))
        return lines

    def switch(self, name, choice):
        """Carry out the change, reporting while the Realm is away."""
        lines = self.progress(name, f"switching to {choice}…")

        def say(text):
            self.post(lambda: self.say_on(lines, text))

        self.work(lambda: self.hooks["set_desktop"](name, choice, say),
                  lambda _result, error: self.show_realms(
                      reason(error) if error else f"{name} boots into {choice} now"))

    def go(self, action, name, confirmed=False, checked=False):
        if action == "take_seat" and not checked:
            # The Realm is about to take the physical machine. Look at what is
            # plugged into it first.
            return self.work(
                self.hooks["devices"],
                lambda result, error: self.go(action, name, confirmed, True)
                if error else self.ask_devices(name, result))
        if action == "desktop":
            # Asked of the Realm itself, and only when somebody wants to know:
            # it goes through the guest agent, which is too slow to put in the
            # list every Realm is drawn from.
            return self.work(
                lambda: self.hooks["desktops"](name),
                lambda result, error: self.show_realms(reason(error))
                if error else self.ask_desktop(name, result))
        if action in ("open_remote", "open_agent"):
            if name not in self.rdp:
                ask = self.hooks.get("rdp_login", lambda _n: ("", ""))
                self.rdp[name] = tuple(ask(name))
            if not all(self.rdp[name]):           # no name, or no password
                return self.ask_login(name)
        lines = self.progress(name, "starting…")

        def say(text):
            self.post(lambda: self.say_on(lines, text))

        def done(result, error):
            if isinstance(result, dict) and result.get("confirm"):
                return self.ask_confirm(
                    name, result.get("warning", "this cannot be undone"),
                    lambda: self.go(action, name, confirmed=True, checked=True))
            self.show_realms(reason(error) if error else "")

        if action in ("open_remote", "open_agent"):
            # Stay visible and keep reporting while the Realm boots. Only the
            # RDP window itself has to be on top of us, and the Gate says when
            # it is about to open one.
            def hide_now():
                """Called from the worker thread, so hand it to the UI one."""
                hidden = threading.Event()
                self.post(lambda: (self.step_aside(), hidden.set()))
                hidden.wait(timeout=5)

            def finished(result, error):
                self.show()
                # A refused password must be asked again, and only a refused
                # one: a boot timeout is not a reason to retype anything.
                if error and "logon" in reason(error).lower():
                    self.rdp.pop(name, None)
                    # Name both fields: each Realm has its own account, and a
                    # wrong username is refused exactly like a wrong password.
                    return self.ask_login(
                        name, "that username and password were refused")
                done(result, error)

            self.work(lambda: self.hooks[action](
                name, say, hide_now, *self.rdp[name],
                one_monitor=bool(self.one_monitor)), finished)
        else:
            self.work(lambda: self.hooks[action](name, say, confirmed), done)

    def run(self):
        self.ask_password()
        # A machine that keeps the key opens the vault by itself, and the
        # screen is only there to say so while it does. A stored key that no
        # longer fits lands back on this same screen with the reason on it,
        # so trying costs nothing.
        stored = self.hooks.get("stored_password", lambda: "")()
        if stored:
            self.password.set(stored)
            self.post(self.submit)
        self.root.mainloop()


def run(hooks):
    Overlay(hooks).run()
