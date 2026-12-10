"""Terminal dashboard for the watcher.

The whole capture-side experience runs in here:

    connect screen -> session screen -> dashboard

The connect screen holds the app URL and capture token (pasted from the
app's CAPTURE button) and writes them to config.json, so the file never
needs hand-editing. When the saved settings already work it connects by
itself and goes straight to the session list, which leads with the
Switches of any running tournament: pick one and the watcher follows
it from heat to heat without a restart. The dashboard shows
status, the player-colour roster, an event log, and the tunable
settings, adjustable with the arrow keys while the watcher runs.

The video itself stays in the OpenCV preview window; a terminal is the
wrong place for 1080p30. Both surfaces accept the same q/s/r keys.
"""

import json
import threading
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Footer, Input, OptionList, Static
from textual.widgets.option_list import Option

from config import ConfigError, load_config
from flask_client import CaptureClientError, FlaskClient
from watch import (UILink, build_flow, follow_choices, pick_follow,
                   run_preview)
from vision import VisionError

# Rich/hex versions of the players' fixed colours (P1-P4).
PLAYER_HEX = {1: "#f5b81d", 2: "#2b6bf3", 3: "#e8442a", 4: "#27b76d"}

STATE_STYLE = {"STABLE": "bold green", "MOTION": "bold dark_orange",
               "WAITING": "grey62", "IDLE": "grey62"}

# key, label, step, minimum, maximum. A step of None is an on/off toggle.
SETTINGS = [
    ("stable_fraction", "Still fraction to trigger", 0.05, 0.10, 0.95),
    ("stable_seconds",  "Seconds still before capture", 0.25, 0.25, 5.0),
    ("notify_sound",    "Beep when a race posts", None, None, None),
    ("save_captures",   "Save captured frames", None, None, None),
    ("show_preview",    "Show the preview window", None, None, None),
]
DETECTOR_KEYS = {"stable_fraction", "stable_seconds"}
UI_KEYS = {"show_preview"}   # live on the UI link, not the flow

PREVIEW_ONLY = "Preview only, just show the feed, capture nothing"


def _read_raw_config(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


class ConnectScreen(Screen):
    """Where the app lives and how to authenticate to it."""

    def __init__(self, base_url, token, note=""):
        super().__init__()
        self._base_url = base_url
        self._token = token
        self._note = note
        self.last_note = note

    def compose(self) -> ComposeResult:
        yield Static(
            "Beeriocam needs the Beerio Kart Pro app. The capture token "
            "is shown behind the app's [b]CAPTURE[/b] button (log in as "
            "admin).", id="connect-help")
        yield Static("App address", classes="field-label")
        yield Input(value=self._base_url, id="base_url",
                    placeholder="http://192.168.1.50:5001")
        yield Static("Capture token", classes="field-label")
        yield Input(value=self._token, id="token",
                    placeholder="paste it from the app's CAPTURE button")
        yield Horizontal(Button("Connect", variant="success", id="connect"),
                         id="connect-row")
        yield Static(self._note, id="connect-note")
        yield Footer()

    def on_mount(self):
        # Working settings connect on their own; the screen just flashes
        # past on a normal start.
        if self._base_url and self._token and not self._note:
            self._go()
        elif not self._base_url:
            self.query_one("#base_url").focus()
        else:
            self.query_one("#token").focus()

    def note(self, message):
        self.last_note = message
        self.query_one("#connect-note", Static).update(message)

    def _go(self):
        base_url = self.query_one("#base_url", Input).value.strip()
        token = self.query_one("#token", Input).value.strip()
        if not base_url or not token:
            self.note("Both fields are needed.")
            return
        self.note(f"Connecting to {base_url} ...")
        self.app.attempt_connect(base_url, token)

    def on_button_pressed(self, event):
        if event.button.id == "connect":
            self._go()

    def on_input_submitted(self, event):
        self._go()


class SessionScreen(Screen):
    """Pick what captured races attach to: a Switch to follow through
    a tournament (listed first), or a single session."""

    def __init__(self, sessions, tournaments=None):
        super().__init__()
        self.sessions = sessions
        self.follows = follow_choices(tournaments)

    def compose(self) -> ComposeResult:
        help_text = ("Pick the session for tonight (newest first). "
                     "Enter selects.")
        if self.follows:
            help_text = ("Follow a Switch and the watcher moves from heat "
                         "to heat by itself, or pick one session (newest "
                         "first). Enter selects.")
        yield Static(help_text, id="session-help")
        options = [Option(label) for label, _ in self.follows]
        for s in self.sessions:
            roster = ", ".join(
                f"P{n} {name}"
                for n, name in enumerate(s.get("players") or [], 1))
            options.append(Option(f"{s['name']}  ({roster or 'no players'})"))
        options.append(Option(PREVIEW_ONLY))
        yield OptionList(*options, id="session-list")
        yield Footer()

    def on_mount(self):
        self.query_one("#session-list").focus()

    def on_option_list_option_selected(self, event):
        index = event.option_index
        if index < len(self.follows):
            follow = self.follows[index][1]
            self.app.start_session(follow["target"], follow=follow)
            return
        index -= len(self.follows)
        if index >= len(self.sessions):
            self.app.exit("preview")
        else:
            self.app.start_session(self.sessions[index])


class DashboardScreen(Screen):
    """Live status, the roster, the event log, and tunable settings."""

    BINDINGS = [
        Binding("q", "quit_watcher", "Quit"),
        Binding("s", "screenshot", "Screenshot"),
        Binding("v", "record", "Record clip"),
        Binding("r", "capture_now", "Capture now"),
        Binding("w", "save_config", "Save config"),
        Binding("up", "select(-1)", "Setting", show=False),
        Binding("down", "select(1)", "Setting", show=False),
        Binding("left", "adjust(-1)", "Adjust", show=False),
        Binding("right", "adjust(1)", "Adjust", show=False),
    ]

    def __init__(self):
        super().__init__()
        self.selected = 0
        self.dirty = False

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        yield Static(id="players")
        yield Static(id="config")
        yield Static(id="events")
        yield Footer()

    def on_mount(self):
        self.query_one("#status").border_title = "watcher"
        self.query_one("#players").border_title = "players"
        self.query_one("#config").border_title = "settings"
        self.query_one("#events").border_title = "events"
        self.set_interval(0.25, self.refresh_panels)
        self.refresh_panels()

    # ── panels ────────────────────────────────────────────────
    def refresh_panels(self):
        if self.app.ui.stop.is_set():
            self.app.exit()
            return
        self.query_one("#status", Static).update(self._status_text())
        self.query_one("#players", Static).update(self._players_text())
        self.query_one("#config", Static).update(self._config_text())
        self.query_one("#events", Static).update(self._events_text())

    def _status_text(self):
        flow, ui = self.app.flow, self.app.ui
        state = flow.detector.state()
        style = STATE_STYLE.get(state.split()[0], "white")
        text = Text()
        text.append(f"device    {self.app.device_name}  "
                    f"{ui.mode_line}  {ui.fps:4.1f} fps")
        if ui.recording:
            text.append("  ● REC", style="bold red")
        text.append("\n")
        if flow.follower is not None:
            text.append(f"following {flow.follower.label}\n")
        text.append(f"session   {flow.session_name}\n")
        text.append("detector  ")
        text.append(f"{state}  "
                    f"({flow.detector.static_fraction * 100:.0f}% still)\n",
                    style=style)
        text.append(f"capture   {flow.status}")
        return text

    def _players_text(self):
        text = Text()
        for n in sorted(self.app.flow.number_map):
            name = self.app.flow.number_map[n]
            text.append(f" P{n} {name} ",
                        style=f"bold black on {PLAYER_HEX.get(n, 'grey50')}")
            text.append("  ")
        if not text and self.app.flow.session is None:
            return Text("no heat on this Switch right now", style="grey62")
        return text or Text("no players in this session")

    def _config_text(self):
        text = Text()
        text.append("arrows: pick and adjust, takes effect immediately\n",
                    style="grey62")
        for i, (key, label, step, _, _) in enumerate(SETTINGS):
            value = self._get(key)
            shown = ("on" if value else "off") if step is None else f"{value:.2f}"
            line = f" {label:<30} {shown:>6} "
            text.append(line + "\n",
                        style="black on white" if i == self.selected else "")
        text.append("w saves to config.json"
                    + ("  (unsaved changes)" if self.dirty else ""),
                    style="bold yellow" if self.dirty else "grey62")
        return text

    def _events_text(self):
        height = max(1, self.query_one("#events").size.height - 2)
        lines = list(self.app.ui.events)[-height:]
        return Text("\n".join(f"{ts}  {msg}" for ts, msg in lines))

    # ── settings plumbing ─────────────────────────────────────
    def _get(self, key):
        if key in DETECTOR_KEYS:
            return getattr(self.app.flow.detector, key)
        if key in UI_KEYS:
            return getattr(self.app.ui, key)
        return getattr(self.app.flow, key)

    def _set(self, key, value):
        if key in DETECTOR_KEYS:
            setattr(self.app.flow.detector, key, value)
        elif key in UI_KEYS:
            setattr(self.app.ui, key, value)
        else:
            setattr(self.app.flow, key, value)
        self.dirty = True

    # ── actions ───────────────────────────────────────────────
    def action_select(self, delta: int):
        self.selected = (self.selected + delta) % len(SETTINGS)
        self.refresh_panels()

    def action_adjust(self, direction: int):
        key, _, step, low, high = SETTINGS[self.selected]
        if step is None:
            self._set(key, not self._get(key))
        else:
            value = min(high, max(low, self._get(key) + direction * step))
            self._set(key, round(value, 2))
        self.refresh_panels()

    def action_save_config(self):
        flow = self.app.flow
        data = _read_raw_config(self.app.config_path)
        detector = data.setdefault("detector", {})
        for key in DETECTOR_KEYS:
            detector[key] = getattr(flow.detector, key)
        data["notify_sound"] = flow.notify_sound
        data["save_captures"] = flow.save_captures
        data["show_preview"] = self.app.ui.show_preview
        self.app.config_path.write_text(json.dumps(data, indent=2) + "\n",
                                        encoding="utf-8")
        self.dirty = False
        self.app.ui.log(f"settings saved to {self.app.config_path.name}")
        self.refresh_panels()

    def action_screenshot(self):
        self.app.ui.request_screenshot = True

    def action_record(self):
        self.app.ui.request_record_toggle = True

    def action_capture_now(self):
        self.app.ui.request_capture = True

    def action_quit_watcher(self):
        self.app.ui.stop.set()
        self.app.exit()


class WatcherTUI(App):
    """Owns the connect -> session -> dashboard sequence and the
    capture thread that feeds it."""

    CSS = """
    #connect-help { margin: 1 2 0 2; }
    .field-label  { margin: 1 2 0 2; color: $text-muted; }
    Input         { margin: 0 2; }
    #connect-row  { height: 3; margin: 1 2 0 2; }
    #connect-note { margin: 1 2; color: $warning; }
    #session-help { margin: 1 2; }
    #session-list { margin: 0 2; }
    #status  { height: 7; border: round $primary; padding: 0 1; }
    #players { height: 3; border: round $primary; padding: 0 1; }
    #config  { height: 10; border: round $primary; padding: 0 1; }
    #events  { height: 1fr; border: round $primary; padding: 0 1; }
    """

    def __init__(self, cap, device_name, args, config_path):
        super().__init__()
        self.cap = cap
        self.device_name = device_name
        self.args = args
        self.config_path = Path(config_path)
        self.client = None
        self.config = None
        self.flow = None
        self.ui = None
        self.thread = None

    def on_mount(self):
        self.title = "Beeriocam"
        raw = _read_raw_config(self.config_path).get("flask") or {}
        self.push_screen(ConnectScreen(raw.get("base_url", ""),
                                       raw.get("capture_token", "")))

    # ── connect ───────────────────────────────────────────────
    def attempt_connect(self, base_url, token):
        self._connect_worker(base_url.rstrip("/"), token)

    @work(thread=True, exclusive=True)
    def _connect_worker(self, base_url, token):
        client = FlaskClient(base_url, token)
        try:
            sessions = client.list_sessions()
        except CaptureClientError as exc:
            self.call_from_thread(self._connect_failed, str(exc))
            return
        tournaments = client.list_targets()
        self.call_from_thread(self._connected, client, base_url, token,
                              sessions, tournaments)

    def _connect_failed(self, message):
        screen = self.screen
        if isinstance(screen, ConnectScreen):
            screen.note(message)

    def _connected(self, client, base_url, token, sessions, tournaments):
        self.client = client
        self._save_flask(base_url, token)
        try:
            self.config = load_config(self.config_path)
        except ConfigError as exc:
            self._connect_failed(str(exc))
            return

        if self.args.tournament is not None:
            follow = pick_follow(tournaments, self.args.tournament,
                                 self.args.switch)
            if follow is None:
                self._connect_failed(
                    f"Tournament {self.args.tournament} has no Switch "
                    f"{self.args.switch or 1} to follow (or it is over).")
                return
            self.start_session(follow["target"], follow=follow)
            return
        wanted = self.args.session
        if wanted is not None:
            match = [s for s in sessions if s["id"] == wanted]
            if match:
                self.start_session(match[0])
                return
            self._connect_failed(f"Session {wanted} was not found.")
            return
        self.push_screen(SessionScreen(sessions, tournaments))

    def _save_flask(self, base_url, token):
        data = _read_raw_config(self.config_path)
        flask = data.setdefault("flask", {})
        if (flask.get("base_url"), flask.get("capture_token")) == (base_url,
                                                                   token):
            return
        flask["base_url"] = base_url
        flask["capture_token"] = token
        self.config_path.write_text(json.dumps(data, indent=2) + "\n",
                                    encoding="utf-8")

    # ── capture ───────────────────────────────────────────────
    def start_session(self, session, follow=None):
        try:
            self.flow = build_flow(self.config, self.client, session,
                                   self.args, log=lambda *_: None,
                                   follow=follow)
        except VisionError as exc:
            self._connect_failed(str(exc))
            return
        self.ui = UILink()
        self.ui.show_preview = self.config.get("show_preview", True)
        self.flow.log = self.ui.log
        if follow is not None:
            self.ui.log(f"capture on, following {self.flow.follower.label}")
            self.ui.log(f"capturing '{session['name']}'" if session
                        else self.flow.follower.idle_status())
        else:
            self.ui.log(f"capture on, session '{session['name']}'")

        def worker():
            try:
                run_preview(self.cap, self.device_name, self.args.mirror,
                            flow=self.flow, ui=self.ui)
            except Exception as exc:  # surfaced after the dashboard closes
                self.ui.error = exc
            finally:
                self.ui.stop.set()

        self.thread = threading.Thread(target=worker, daemon=True)
        self.thread.start()
        self.push_screen(DashboardScreen())


def run_watcher(cap, device_name, args, config_path):
    """Run the full TUI. Returns "preview" if the user chose the plain
    preview-only mode; raises whatever killed the capture thread."""
    app = WatcherTUI(cap, device_name, args, config_path)
    try:
        result = app.run()
    finally:
        if app.ui:
            app.ui.stop.set()
        if app.thread:
            app.thread.join(timeout=5)
    if app.ui and app.ui.error:
        raise app.ui.error
    return result
