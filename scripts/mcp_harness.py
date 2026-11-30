#!/usr/bin/env python3
"""Shep native desktop MCP server. Standard-library-only, newline-delimited JSON-RPC.

Real X11 mouse/keyboard input; no application actions are invoked through test hooks.
The inspection file is a read-only oracle, enabled only in a test-support build.
"""
import atexit
import base64
import ctypes
import ctypes.util
import html
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
# CI points this at tmpfs for the functional suite: fixture SQLite commits on the
# runner's rotational pool can stall for tens of seconds under shared load.
ARTIFACTS = Path(os.environ.get("SHEP_E2E_ARTIFACTS") or ROOT / "artifacts" / "e2e")
_profile_spec = importlib.util.spec_from_file_location("profile_drive_fixture", ROOT / "scripts/profile_drive_fixture.py")
_profile_fixture = importlib.util.module_from_spec(_profile_spec)
_profile_spec.loader.exec_module(_profile_fixture)
_tray_spec = importlib.util.spec_from_file_location("tray_fixture", ROOT / "scripts/tray_fixture.py")
_tray_fixture = importlib.util.module_from_spec(_tray_spec)
_tray_spec.loader.exec_module(_tray_fixture)

# In-memory fixtures start without disk writes. A file-backed workspace
# (--persist-demo) first commits a fresh schema with full syncs, about 150 of
# them before the first page: 6.4 s at 40 and 25.4 s at 15 write IOPS in the
# CI image, against 0.5 s on an idle NVMe host.
MEMORY_START_SECONDS = 20
FILE_WORKSPACE_START_SECONDS = 60
KILLED_EXIT_SECONDS = 30
# A cold Zenity maps its picker in about 0.5 s when idle but can take over 5 s on
# a loaded runner. Each picker step waits on an observed condition up to this bound.
PICKER_SECONDS = 30


LIVE_VARIABLES = ("SHEP_LIVE_IMAP_HOST", "SHEP_LIVE_IMAP_PORT", "SHEP_LIVE_IMAP_USER",
                  "SHEP_LIVE_IMAP_PASSWORD", "SHEP_LIVE_SMTP_HOST", "SHEP_LIVE_SMTP_PORT")


def live_variables_missing(environ):
    """The live launch variables that are unset or blank; the password value is never inspected further."""
    return [name for name in LIVE_VARIABLES if not environ.get(name, "").strip()]


def live_launch_args(binary, state_path):
    """A live launch takes the production path: no --demo and no fixture flags, only observation."""
    return [str(binary), "--live-imap", "--test-state", str(state_path)]


def google_sign_in_env(client):
    """A fictional sign-in client, or an empty override that simulates a build without one.

    Always set both so a real client in the caller's environment never reaches a fixture.
    """
    if client == "fixture":
        return {"SHEP_GOOGLE_CLIENT_ID": "fixture-desktop-client.apps.googleusercontent.com",
                "SHEP_GOOGLE_CLIENT_SECRET": "fixture-desktop-secret"}
    return {"SHEP_GOOGLE_CLIENT_ID": "", "SHEP_GOOGLE_CLIENT_SECRET": ""}


FUNCTION_KEY = re.compile(r"key <FK(\d\d)> \{[^}]*\};")


def single_level_function_keys(keymap):
    """Gives each F key one plain level.

    Newer xkeyboard-config adds Ctrl+Alt VT-switch levels to F keys, and xdotool
    3.20160805 then holds Alt for every F key, so F3 arrives as Alt+F3.
    """
    return FUNCTION_KEY.sub(lambda m: f"key <FK{m.group(1)}> {{ [ F{int(m.group(1))} ] }};", keymap)


def pin_function_keys(env):
    """Loads single-level F keys into the owned display's keymap."""
    keymap = subprocess.run(["xkbcomp", "-xkb", env["DISPLAY"], "-"], env=env, capture_output=True,
                            text=True, check=True, timeout=10).stdout
    subprocess.run(["xkbcomp", "-w", "0", "-", env["DISPLAY"]], env=env, input=single_level_function_keys(keymap),
                   capture_output=True, text=True, check=True, timeout=10)


def request_window_close(display_name, window):
    """ICCCM WM_DELETE_WINDOW, including on hosts with pre-windowquit xdotool."""
    class Data(ctypes.Union):
        _fields_ = [("b", ctypes.c_char * 20), ("s", ctypes.c_short * 10), ("l", ctypes.c_long * 5)]
    class ClientMessage(ctypes.Structure):
        _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                    ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                    ("format", ctypes.c_int), ("data", Data)]
    class Event(ctypes.Union):
        _fields_ = [("client", ClientMessage), ("pad", ctypes.c_long * 24)]
    x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ctypes.c_void_p
    x11.XInternAtom.argtypes, x11.XInternAtom.restype = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int], ctypes.c_ulong
    x11.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(Event)]
    x11.XSendEvent.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XSetErrorHandler.argtypes, x11.XSetErrorHandler.restype = [ctypes.c_void_p], ctypes.c_void_p
    display = x11.XOpenDisplay(display_name.encode())
    if not display:
        raise RuntimeError("The owned fixture display is unavailable.")
    errors = []
    @ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    def on_error(_display, _event):
        errors.append(True)
        return 0
    previous = x11.XSetErrorHandler(on_error)
    try:
        event = Event()
        event.client.type = 33  # ClientMessage
        event.client.display = display
        event.client.window = int(window)
        event.client.message_type = x11.XInternAtom(display, b"WM_PROTOCOLS", False)
        event.client.format = 32
        event.client.data.l[0] = x11.XInternAtom(display, b"WM_DELETE_WINDOW", False)
        if not x11.XSendEvent(display, int(window), False, 0, ctypes.byref(event)):
            raise RuntimeError("Could not send the native close request.")
        x11.XSync(display, False)
        if errors:
            raise RuntimeError("The owned window no longer accepts close requests.")
    finally:
        x11.XCloseDisplay(display)
        x11.XSetErrorHandler(previous)


def print_browser_executable():
    return next((path for path in (shutil.which("google-chrome"), shutil.which("chromium"), "/opt/google/chrome/chrome")
                 if path and Path(path).is_file()), None)


def print_profile(directory):
    """A fresh browser profile whose print preview saves PDFs into directory/printed."""
    profile = directory / "print-profile"
    (profile / "Default").mkdir(parents=True)
    output = directory / "printed"
    output.mkdir()
    settings = {"version": 2, "recentDestinations": [{"id": "Save as PDF", "origin": "local", "account": ""}],
                "selectedDestinationId": "Save as PDF", "isHeaderFooterEnabled": False, "isCssBackgroundEnabled": True}
    (profile / "Default" / "Preferences").write_text(json.dumps({
        "printing": {"print_preview_sticky_settings": {"appState": json.dumps(settings)}},
        "savefile": {"default_directory": str(output)}, "download": {"default_directory": str(output)}}))
    return profile, output


def print_browser_command(chrome, profile):
    return [chrome, f"--user-data-dir={profile}", "--ozone-platform=x11", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-component-update", "--disable-sync"]


def kiosk_pdf_printing_works(timeout=15):
    """Whether the available browser saves a kiosk-printed PDF of a trivial page.

    This uses the print fixture's own profile and flags on an owned Xvfb display,
    without Shep, so a failure describes the browser environment, not the app.
    """
    chrome = print_browser_executable()
    if not chrome or not shutil.which("Xvfb"):
        return False
    with tempfile.TemporaryDirectory(prefix="shep-kiosk-probe-") as name:
        directory = Path(name)
        profile, output = print_profile(directory)
        page = directory / "probe.html"
        page.write_text("<h1>Kiosk print probe</h1><script>setTimeout(() => print(), 300)</script>")
        read_fd, write_fd = os.pipe()
        xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "1024x768x24", "-nolisten", "tcp"],
                                pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(write_fd)
        browser = None
        try:
            with os.fdopen(read_fd) as display:
                number = display.readline().strip()
            if not number:
                return False
            env = {**os.environ, "DISPLAY": f":{number}",
                   "DBUS_SESSION_BUS_ADDRESS": f"unix:path={directory / 'no-session-bus'}"}
            browser = subprocess.Popen([*print_browser_command(chrome, profile), "--kiosk-printing", page.as_uri()],
                                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and browser.poll() is None:
                if any(output.glob("*.pdf")):
                    return True
                time.sleep(.1)
            return any(output.glob("*.pdf"))
        finally:
            if browser is not None and browser.poll() is None:
                os.killpg(browser.pid, signal.SIGKILL)
                browser.wait(timeout=10)
            xvfb.terminate()
            xvfb.wait(timeout=10)


class Desktop:
    def __init__(self, binary=None):
        self.binary = Path(binary).resolve() if binary is not None else None
        self.app = None
        self.profile_drive = None
        self.background_release = None
        self.clipboard = None
        self.xvfb = None
        self.window = None
        self.pixel_baseline = None
        self.env = os.environ.copy()
        self.directory = None
        self.log = None
        self.xvfb_log = None
        self.browser = None
        self.browser_log = None
        self.tray_fixture = None
        self.badge_bus = None
        self.badge_alias = None
        self.badge_monitor = None
        self.badge_log = None
        self.badge_events = None
        self.persistent = False
        self.launch_args = None
        self.launch_size = None
        self.restarts = 0
        self.mouse_held = False
        self.second = None
        self.second_log = None
        self.second_launches = 0
        atexit.register(self.stop)

    def stop(self):
        self.pixel_baseline = None
        if self.tray_fixture:
            self.tray_fixture.close()
            self.tray_fixture = None
        if self.profile_drive:
            self.profile_drive.close()
            self.profile_drive = None
        if self.mouse_held and self.xvfb and self.xvfb.poll() is None:
            try:
                self.command("xdotool", "mouseup", "1")
            except subprocess.SubprocessError:
                pass
        self.mouse_held = False
        if self.browser and self.browser.poll() is None:
            os.killpg(self.browser.pid, signal.SIGTERM)
            try:
                self.browser.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.browser.pid, signal.SIGKILL)
                self.browser.wait(timeout=3)
        self.browser = None
        if self.browser_log:
            self.browser_log.close()
            self.browser_log = None
        self.env.pop("SHEP_TEST_PRINT_BROWSER", None)
        self.env.pop("SHEP_TEST_BINARY_IDENTITY", None)
        for process in (self.clipboard, self.app, self.second, self.badge_monitor, self.badge_bus, self.xvfb):
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    # A killed process still finishes a sync already in the kernel.
                    process.wait(timeout=KILLED_EXIT_SECONDS)
        self.app = self.xvfb = self.second = None
        if self.second_log:
            self.second_log.close()
            self.second_log = None
        self.persistent = False
        self.launch_args = None
        self.clipboard = None
        self.badge_bus = self.badge_monitor = None
        if self.badge_alias:
            self.badge_alias.cleanup()
            self.badge_alias = None
        for stream in (self.badge_log, self.badge_events):
            if stream:
                stream.close()
        self.badge_log = self.badge_events = None
        if self.log:
            self.log.close()
            self.log = None
        if self.xvfb_log:
            self.xvfb_log.close()
            self.xvfb_log = None
        return {"stopped": True}

    def mouse_button(self, pressed):
        if not self.app or self.app.poll() is not None or not self.xvfb or self.xvfb.poll() is not None:
            raise RuntimeError("Start an owned fixture before holding the mouse.")
        if self.mouse_held == pressed:
            raise RuntimeError("The left mouse button is already held." if pressed else "The left mouse button is not held.")
        self.command("xdotool", "mousedown" if pressed else "mouseup", "1")
        self.mouse_held = pressed

    def command(self, *args):
        return subprocess.run(args, env=self.env, capture_output=True, text=True,
                              check=True, timeout=10).stdout.strip()

    def reclaim_app_focus(self, settle=.3, timeout=3.):
        """Raises and focuses Shep until focus has stayed on it for `settle` seconds.

        Xvfb has no window manager, so an owned browser that activates its own
        window after a dialog closes takes keyboard input until Shep is refocused.
        """
        deadline = time.monotonic() + timeout
        held_since = None
        while True:
            if self.command("xdotool", "getwindowfocus").strip() == self.window:
                held_since = held_since or time.monotonic()
                if time.monotonic() - held_since >= settle:
                    return
            else:
                held_since = None
                self.command("xdotool", "windowraise", self.window)
                self.command("xdotool", "windowfocus", self.window)
            if time.monotonic() >= deadline:
                raise RuntimeError("The owned Shep window did not keep keyboard focus.")
            time.sleep(.02)

    def paste_text(self, text):
        """Native clipboard paste on the owned display, including Unicode input."""
        if not isinstance(text, str) or len(text) > 10000:
            raise ValueError("Paste text must be a string of at most 10,000 characters.")
        if not self.app or self.app.poll() is not None or not self.xvfb or self.xvfb.poll() is not None:
            raise RuntimeError("Start an owned fixture before pasting text.")
        if self.clipboard and self.clipboard.poll() is None:
            self.clipboard.terminate()
            self.clipboard.wait(timeout=3)
        self.clipboard = subprocess.Popen(["xclip", "-selection", "clipboard", "-quiet"],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log)
        self.clipboard.stdin.write(text.encode())
        self.clipboard.stdin.close()
        deadline = time.monotonic() + 3
        while True:
            try:
                # Do not trim: leading/trailing spaces and newlines are input.
                value = subprocess.run(["xclip", "-selection", "clipboard", "-out"],
                    env=self.env, capture_output=True, check=True, timeout=1).stdout
                if value == text.encode():
                    break
            except subprocess.SubprocessError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("The isolated clipboard did not accept the text.")
            time.sleep(.02)
        self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "ctrl+v")

    def start(self, width=1440, height=920, move_recovery=False, notification_delivery=None, empty_calendars=False, conversation_mail=False, reading_mail=False, attachment_mail=False, readonly_calendars=False, pending_transfer=False, outgoing_mail=False, google_permissions=None, long_folders=False, mail_actions=None, background_sync=False, sync_failure_once=False, search_mail=False, long_mail=False, html_mail=False, discard_failure_once=False, undo_failure_once=False, print_browser=None, html_delay_ms=0, image_delay_ms=0, html_failure_once=False, desktop_badges=False, persistent=False, bulk_history=False, pop3_account=False, nested_folders=False, special_use_folders=False, idle_navigation=False, folder_actions=None, held_account_sync=False, held_provider_slots=False, held_database_export=False, held_database_import=False, profile_sync=None, profile_login=False, empty_profile=False, tray=None, backup_run=None, google_client="fixture", google_legacy_client=False, profile_passwords=None, large_incoming=False, live_imap=False, activation=None, draft_save_failure_once=False, preference_save_failure_once=False, selection_mailbox=False, store_truth=True, activity_history=False, store_capture=False):
        self.stop()
        if type(draft_save_failure_once) is not bool:
            raise ValueError("Draft save failure fixture must be a boolean.")
        if type(preference_save_failure_once) is not bool:
            raise ValueError("Preference save failure fixture must be a boolean.")
        if type(live_imap) is not bool:
            raise ValueError("Live IMAP launch must be a boolean.")
        if activation not in (None, "hold-restart", "legacy"):
            raise ValueError("Unknown activation fixture.")
        if live_imap:
            missing = live_variables_missing(os.environ)
            if missing:
                raise RuntimeError("Live IMAP launch needs " + ", ".join(missing) + " in the environment.")
            if tray is not None or print_browser is not None or profile_sync is not None:
                raise ValueError("A live IMAP launch takes no tray, print or profile fixtures.")
            persistent = True
        if google_client not in ("fixture", "none"):
            raise ValueError("Unknown Google sign-in client fixture.")
        if type(google_legacy_client) is not bool:
            raise ValueError("Legacy Google client fixture must be a boolean.")
        if type(activity_history) is not bool:
            raise ValueError("Activity history fixture must be a boolean.")
        if activity_history and (live_imap or not held_provider_slots):
            raise ValueError("Activity history needs isolated held provider capacity.")
        if google_legacy_client and google_permissions is None:
            raise ValueError("A legacy Google client fixture needs google_permissions.")
        if profile_passwords not in (None, "ready", "reject"):
            raise ValueError("Unknown profile password fixture.")
        if profile_passwords is not None and profile_sync is None:
            raise ValueError("Profile password fixtures require an owned Drive server.")
        if backup_run not in (None, "ready", "recover", "warning", "held", "automatic"):
            raise ValueError("Unknown backup run fixture.")
        if backup_run is not None:
            persistent = True
        if tray not in (None, "available", "missing"):
            raise ValueError("Unknown native tray fixture.")
        if tray is not None and desktop_badges:
            raise ValueError("Tray and badge fixtures require separate owned buses.")
        if profile_sync is not None and profile_sync not in _profile_fixture.MODES:
            raise ValueError("Unknown profile sync fixture.")
        if type(profile_login) is not bool or type(empty_profile) is not bool:
            raise ValueError("Profile login/workspace fixtures must be booleans.")
        if (profile_login or empty_profile) and profile_sync is None:
            raise ValueError("Profile login/workspace fixtures require an owned Drive server.")
        if profile_sync is not None:
            persistent = True
        if type(move_recovery) is not bool and move_recovery not in ("committed", "copied", "unconfirmed", "fail-once", "missing-destination", "kept-rediscovered", "group-unconfirmed"):
            raise ValueError("Unknown move recovery fixture.")
        if type(held_database_import) is not bool:
            raise ValueError("Held database import fixture must be a boolean.")
        if type(held_database_export) is not bool:
            raise ValueError("Held database export fixture must be a boolean.")
        if type(held_provider_slots) is not bool:
            raise ValueError("Held provider slots fixture must be a boolean.")
        if type(held_account_sync) is not bool:
            raise ValueError("Held account sync fixture must be a boolean.")
        if type(background_sync) is not bool and background_sync != "held":
            raise ValueError("Background sync fixture must be a boolean or 'held'.")
        if type(large_incoming) is not bool:
            raise ValueError("Large incoming fixture must be a boolean.")
        if type(selection_mailbox) is not bool:
            raise ValueError("Selection mailbox fixture must be a boolean.")
        if type(store_truth) is not bool:
            raise ValueError("Store truth observation must be a boolean.")
        if type(reading_mail) is not bool:
            raise ValueError("Reading mail fixture must be a boolean.")
        if type(attachment_mail) is not bool:
            raise ValueError("Attachment mail fixture must be a boolean.")
        if type(persistent) is not bool:
            raise ValueError("Persistent fixture must be a boolean.")
        if type(idle_navigation) is not bool:
            raise ValueError("Idle navigation fixture must be a boolean.")
        if type(store_capture) is not bool:
            raise ValueError("Store capture fixture must be a boolean.")
        if folder_actions not in (None, "slow", "fail", "uncertain"):
            raise ValueError("Unknown folder action fixture.")
        if type(nested_folders) is not bool:
            raise ValueError("Nested folder fixture must be a boolean.")
        if type(pop3_account) is not bool:
            raise ValueError("POP3 fixture must be a boolean.")
        if type(special_use_folders) is not bool:
            raise ValueError("Special-use folder fixture must be a boolean.")
        if type(bulk_history) is not bool and bulk_history != "flag-repair":
            raise ValueError("Bulk history fixture must be a boolean or flag-repair.")
        self.persistent = persistent
        self.restarts = 0
        self.launch_size = (width, height)
        if type(desktop_badges) is not bool:
            raise ValueError("Desktop badge fixture must be a boolean.")
        if type(html_delay_ms) is not int or not 0 <= html_delay_ms <= 2000:
            raise ValueError("HTML fixture delay must be 0–2000 milliseconds.")
        if type(html_failure_once) is not bool:
            raise ValueError("HTML failure fixture must be a boolean.")
        if type(image_delay_ms) is not int or not 0 <= image_delay_ms <= 5000:
            raise ValueError("Image fixture delay must be 0–5000 milliseconds.")
        if print_browser not in (None, "pdf", "dialog", "fail"):
            raise ValueError("Unknown print browser fixture.")
        if notification_delivery not in (None, "slow", "fail-once", "native"):
            raise ValueError("Unknown notification delivery fixture.")
        if notification_delivery == "native" and tray != "missing":
            raise ValueError("Native notifications require an owned bus with an actual desktop service.")
        if mail_actions not in (None, "slow", "fail", "refuse"):
            raise ValueError("Unknown mail actions fixture.")
        if google_permissions not in (None, "drive", "calendar", "read-only"):
            raise ValueError("Unknown Google permissions fixture.")
        if not 900 <= width <= 2560 or not 640 <= height <= 1600:
            raise ValueError("Test window must be 900–2560 × 640–1600.")
        for tool in ("Xvfb", "xkbcomp", "xdotool", "import", "zenity", "xclip"):
            if not shutil.which(tool):
                raise RuntimeError(f"Install {tool}; this native harness currently supports Linux/X11.")
        binary = self.binary or ROOT / "target" / "test-ui" / "shep"
        if not binary.exists():
            raise RuntimeError("Run cargo build --profile test-ui --features test-support before starting the harness.")
        self.directory = ARTIFACTS / uuid.uuid4().hex[:12]
        self.directory.mkdir(parents=True)
        self.xvfb_log = (self.directory / "xvfb.log").open("w")
        read_fd, write_fd = os.pipe()
        self.xvfb = subprocess.Popen(
            ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", f"{width}x{height}x24", "-nolisten", "tcp", "-noreset"],
            pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=self.xvfb_log)
        os.close(write_fd)
        with os.fdopen(read_fd) as display:
            number = display.readline().strip()
        if not number.isdigit():
            raise RuntimeError("Xvfb did not allocate a display.")
        self.env.update(DISPLAY=f":{number}", WINIT_UNIX_BACKEND="x11")
        self.wait_display()
        pin_function_keys(self.env)
        # Keep native file selection on our display, never the user's portal.
        # rfd falls back to the real GTK/Zenity picker when no portal is available.
        self.env.update(DBUS_SESSION_BUS_ADDRESS=f"unix:path={self.directory}/no-session-bus",
                        # The owned Xvfb has no hardware GPU. Keep the GTK picker
                        # on its CPU renderer; production GTK preferences are untouched.
                        GDK_BACKEND="x11", GSK_RENDERER="cairo", GTK_USE_PORTAL="0", GSETTINGS_BACKEND="memory",
                        XDG_DATA_HOME=str(self.directory / "data"),
                        XDG_CONFIG_HOME=str(self.directory / "config"),
                        XDG_CACHE_HOME=str(self.directory / "cache"))
        self.env["SHEP_TEST_HTML_DELAY_MS"] = str(html_delay_ms)
        self.env["SHEP_TEST_IMAGE_DELAY_MS"] = str(image_delay_ms)
        self.env["SHEP_TEST_HTML_FAILURE_ONCE"] = "1" if html_failure_once else "0"
        if "RUST_LOG" in os.environ:
            self.env["RUST_LOG"] = os.environ["RUST_LOG"]
        else:
            self.env.pop("RUST_LOG", None)
        self.env.update(google_sign_in_env(google_client))
        self.env.pop("WAYLAND_DISPLAY", None)
        if desktop_badges:
            self.start_badge_bus()
        if tray:
            self.tray_fixture = _tray_fixture.TrayFixture(self, tray == "available")
        if print_browser:
            self.start_print_browser(print_browser)
        self.launch_args = [str(binary), "--demo", *(["--backup-run=" + backup_run] if backup_run else []), *(["--tray-fixture"] if tray else []), *(["--held-provider-slots"] if held_provider_slots else []), *(["--hold-database-import"] if held_database_import else []), *(["--hold-database-export"] if held_database_export else []), *(["--held-account-sync", "--background-sync"] if held_account_sync else []), *(["--folder-actions=" + folder_actions] if folder_actions else []), *(["--move-recovery=" + ("committed" if move_recovery is True else move_recovery)] if move_recovery else []), *(["--notification-delivery=" + notification_delivery] if notification_delivery else []), *(["--idle-navigation"] if idle_navigation else []), *(["--store-capture"] if store_capture else []), *(["--nested-folders"] if nested_folders else []), *(["--special-use-folders"] if special_use_folders else []), *(["--pop3-personal"] if pop3_account else []), *(["--persist-demo"] if persistent else []), *(["--bulk-flag-repair"] if bulk_history == "flag-repair" else ["--bulk-history"] if bulk_history else []), "--test-state", str(self.directory / "state.json"), *(["--empty-calendars"] if empty_calendars else []), *(["--conversation-mail"] if conversation_mail else []), *(["--reading-mail"] if reading_mail else []), *(["--attachment-mail"] if attachment_mail else []), *(["--readonly-calendars"] if readonly_calendars else []), *(["--pending-transfer"] if pending_transfer else []), *(["--outgoing-mail"] if outgoing_mail else []), *(["--long-folders"] if long_folders else []), *(["--discard-failure-once"] if discard_failure_once else []), *(["--undo-failure-once"] if undo_failure_once else []), *(["--search-mail"] if search_mail else []), *(["--long-mail"] if long_mail else []), *(["--html-mail"] if html_mail else []), *(["--background-sync"] if background_sync else []), *(["--background-sync-release=" + str(self.directory / "background-release")] if background_sync == "held" else []), *(["--sync-failure-once"] if sync_failure_once else []), *(["--mail-actions=" + mail_actions] if mail_actions in ("slow", "fail", "refuse") else []), *(["--google-permissions=" + google_permissions] if google_permissions else []), *(["--google-legacy-client"] if google_legacy_client else [])]
        self.background_release = self.directory / "background-release" if background_sync == "held" else None
        if draft_save_failure_once:
            self.launch_args.append("--draft-save-failure-once")
        if activity_history:
            self.launch_args.append("--activity-history")
        if preference_save_failure_once:
            self.launch_args.append("--preference-save-failure-once")
        if large_incoming:
            self.launch_args.append("--large-incoming")
        if selection_mailbox:
            self.launch_args.append("--selection-mailbox")
        if not store_truth:
            self.launch_args.append("--no-store-truth")
        if activation == "hold-restart":
            self.launch_args.append("--hold-restart-requests")
        elif activation == "legacy":
            # An owner from before binary identities publishes none.
            self.env["SHEP_TEST_BINARY_IDENTITY"] = "none"
        if self.tray_fixture:
            self.launch_args[self.launch_args.index("--test-state") + 1] = str(self.tray_fixture.owned_dir / "state.json")
        if profile_sync is not None:
            self.profile_drive = _profile_fixture.ProfileDriveFixture(profile_sync)
            self.launch_args.append("--profile-drive-url=" + self.profile_drive.url)
            if profile_login:
                self.launch_args.append("--profile-login")
            if empty_profile:
                self.launch_args.append("--profile-empty-workspace")
            if profile_sync == "invalid-local":
                self.launch_args.append("--invalid-profile-enrollment")
            if profile_passwords:
                # A fictional keychain beside the owned workspace and a fixture
                # connection tester; no real keychain or mail server is used.
                # Debug logs give the password scans real log output to check.
                self.launch_args.append("--profile-passwords=" + profile_passwords)
                self.env["RUST_LOG"] = "debug"
        if live_imap:
            fixture_flags = [arg for arg in self.launch_args[1:] if arg.startswith("--")
                             and arg not in ("--demo", "--test-state", "--persist-demo")]
            if fixture_flags:
                raise ValueError("A live IMAP launch takes no fixture options: " + ", ".join(fixture_flags))
            # The production data root lands under the owned XDG_DATA_HOME set above.
            self.launch_args = live_launch_args(binary, self.directory / "state.json")
        return self.launch_app()

    def launch_app(self):
        width, height = self.launch_size
        self.window = None
        if self.log:
            self.log.close()
        name = "app.log" if self.restarts == 0 else f"app-restart-{self.restarts}.log"
        self.log = (self.directory / name).open("w")
        self.app = subprocess.Popen(self.launch_args, cwd=ROOT, env=self.env, stdout=self.log, stderr=self.log)
        return self.wait_ready(self.app, self.directory / "app.log")

    def wait_ready(self, process, log, deadline=None):
        """The owned process must show the main window and write its own state."""
        width, height = self.launch_size
        seconds = FILE_WORKSPACE_START_SECONDS if "--persist-demo" in self.launch_args else MEMORY_START_SECONDS
        deadline = deadline or time.monotonic() + seconds
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Shep exited. See {log}")
            try:
                windows = self.command("xdotool", "search", "--name", "Shep.*Mail")
                if windows:
                    self.window = windows.splitlines()[-1]
                    self.command("xdotool", "windowsize", self.window, str(width), str(height))
                    self.command("xdotool", "windowmove", self.window, "0", "0")
                    self.command("xdotool", "windowfocus", self.window)
                    state = self.state()
                    if state.get("ready") and state.get("page_loaded") and state.get("pid") == process.pid:
                        return {"pid": process.pid, "window": self.window, "size": [width, height], "state": state,
                                "artifacts": str(self.directory),
                                "window_class": self.command("xprop", "-id", self.window, "WM_CLASS").strip() if self.tray_fixture else None}
            except (subprocess.SubprocessError, FileNotFoundError, json.JSONDecodeError):
                pass
            time.sleep(0.05)
        raise RuntimeError("Shep was not ready before its start deadline; check the app log and test-support feature.")

    def launch_second(self, identity=None):
        """Launch the same fixture again, as a launcher click would, and report what the two processes did.

        identity spoofs the second copy's executable identity (an inode number),
        so a newer install can be simulated with one binary. The owner must
        never be killed: the outcome is observed from real process exits and
        native windows only."""
        if not self.app or self.app.poll() is not None or not self.launch_args:
            raise RuntimeError("Start an owned fixture before launching a second copy.")
        if self.second and self.second.poll() is None:
            raise RuntimeError("Close the previous second copy first.")
        if identity is not None and (type(identity) is not str or not re.fullmatch(r"[0-9]{1,18}", identity)):
            raise ValueError("A spoofed identity is a decimal inode number.")
        env = self.env.copy()
        if identity is None:
            env.pop("SHEP_TEST_BINARY_IDENTITY", None)
        else:
            env["SHEP_TEST_BINARY_IDENTITY"] = identity
        self.second_launches += 1
        if self.second_log:
            self.second_log.close()
        log = self.directory / f"second-launch-{self.second_launches}.log"
        self.second_log = log.open("w")
        self.second = subprocess.Popen(self.launch_args, cwd=ROOT, env=env, stdout=self.second_log, stderr=self.second_log)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if self.second.poll() is not None:
                second, self.second = self.second, None
                return {"outcome": "exited", "returncode": second.returncode, "owner_pid": self.app.pid,
                        "owner_running": self.app.poll() is None, "log": str(log)}
            if self.app.poll() is not None:
                previous = {"pid": self.app.pid, "returncode": self.app.returncode}
                if self.log:
                    self.log.close()
                self.app, self.second = self.second, None
                self.log, self.second_log = self.second_log, None
                self.restarts += 1
                # The replacement's revisions start again from one; the old
                # owner's higher revision would otherwise mask its state.
                state = self.directory / "state.json"
                if state.exists():
                    state.replace(self.directory / f"state-before-restart-{self.restarts}.json")
                result = self.wait_ready(self.app, log, deadline)
                result.update(outcome="took_over", previous_process=previous)
                return result
            try:
                windows = self.command("xdotool", "search", "--all", "--onlyvisible", "--pid", str(self.second.pid), "--name", "^Shep$")
            except subprocess.CalledProcessError:
                windows = ""
            if windows:
                window = windows.splitlines()[-1]
                time.sleep(0.3)
                path = self.directory / f"second-launch-{self.second_launches}-notice.webp"
                self.command("import", "-window", "root", "-quality", "90", str(path))
                return {"outcome": "notice", "pid": self.second.pid, "window": window, "screenshot": str(path),
                        "owner_pid": self.app.pid, "owner_running": self.app.poll() is None, "log": str(log)}
            time.sleep(0.05)
        raise RuntimeError("The second copy neither exited, took over nor showed a notice within 40 seconds.")

    def close_second(self):
        """Close the second copy's notice window natively and wait for its exit."""
        if not self.second or self.second.poll() is not None:
            raise RuntimeError("No second copy is running.")
        windows = self.command("xdotool", "search", "--all", "--pid", str(self.second.pid), "--name", "^Shep$")
        request_window_close(self.env["DISPLAY"], windows.splitlines()[-1])
        self.second.wait(timeout=10)
        second, self.second = self.second, None
        return {"closed": True, "pid": second.pid, "returncode": second.returncode,
                "owner_running": self.app is not None and self.app.poll() is None}

    def close_app(self, crash=False):
        if type(crash) is not bool:
            raise ValueError("Crash restart must be a boolean.")
        if not self.app or not self.xvfb or self.xvfb.poll() is not None:
            raise RuntimeError("Start an owned fixture before closing.")
        if self.app.poll() is None:
            if crash:
                self.app.kill()
            else:
                request_window_close(self.env["DISPLAY"], self.window)
            try:
                self.app.wait(timeout=10)
            except subprocess.TimeoutExpired as error:
                if self.directory:
                    try:
                        self.command("xdotool", "getwindowname", self.window)
                        window_present = True
                    except subprocess.SubprocessError:
                        window_present = False
                    (self.directory / "close-timeout.json").write_text(json.dumps({"pid":self.app.pid,"window_present":window_present}))
                raise RuntimeError("Shep has not closed; inspect its confirmation or pending work. No replacement was launched.") from error
        if not crash and self.app.returncode != 0:
            raise RuntimeError("Shep did not exit successfully after its native close request.")
        return {"closed": True, "pid": self.app.pid, "returncode": self.app.returncode}

    def restart(self, crash=False):
        self.pixel_baseline = None
        if not self.persistent or not self.launch_args:
            raise RuntimeError("Start an owned persistent fixture before restarting.")
        previous = self.close_app(crash)
        state = self.directory / "state.json"
        self.restarts += 1
        if state.exists():
            state.replace(self.directory / f"state-before-restart-{self.restarts}.json")
        result = self.launch_app()
        result["previous_process"] = previous
        return result

    def start_badge_bus(self):
        for tool in ("dbus-daemon", "busctl"):
            if not shutil.which(tool):
                raise RuntimeError(f"Install {tool} for isolated desktop badge tests.")
        socket_directory = self.directory
        if len(os.fsencode(str(socket_directory / "badge-bus"))) >= 100:
            # Long worktree paths exceed AF_UNIX's limit; keep all files under
            # the owned artifact directory through a short, cleaned-up alias.
            self.badge_alias = tempfile.TemporaryDirectory(prefix="shep-badge-")
            socket_directory = Path(self.badge_alias.name) / "owned"
            socket_directory.symlink_to(self.directory, target_is_directory=True)
        address = f"unix:path={socket_directory}/badge-bus"
        self.env["DBUS_SESSION_BUS_ADDRESS"] = address
        runtime = self.directory / "runtime"
        runtime.mkdir(mode=0o700, exist_ok=True)
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        # A normal --session config loads the host's service directories and can
        # activate portals/keyrings. This fixture bus has no activatable services.
        config = self.directory / "badge-bus.conf"
        config.write_text(f'''<busconfig>
  <type>session</type><listen>{html.escape(address)}</listen><auth>EXTERNAL</auth>
  <policy user="{os.getuid()}">
    <allow own="*"/><allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
  </policy>
</busconfig>''')
        self.badge_log = (self.directory / "badge-bus.log").open("w")
        self.badge_events = (self.directory / "badge-events.jsonl").open("w")
        self.badge_bus = subprocess.Popen(
            ["dbus-daemon", f"--config-file={config}", "--nofork", "--nopidfile"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=self.badge_log)
        deadline = time.monotonic() + 5
        while not (self.directory / "badge-bus").exists():
            if self.badge_bus.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("Isolated badge bus did not start.")
            time.sleep(0.02)
        self.badge_monitor = subprocess.Popen(
            ["busctl", f"--address={address}", "--json=short",
             "--match=type='signal',interface='com.canonical.Unity.LauncherEntry'", "monitor"],
            env=self.env, stdout=self.badge_events, stderr=self.badge_log)
        while "became a monitor" not in (self.directory / "badge-bus.log").read_text():
            if self.badge_monitor.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("Isolated badge observer did not start: " + (self.directory / "badge-bus.log").read_text())
            time.sleep(0.02)

    def badge_state(self):
        if self.badge_monitor is None:
            return None
        latest = None
        history = []
        for line in (self.directory / "badge-events.jsonl").read_text().splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # The monitor may still be writing its final line.
            if event.get("member") != "Update":
                continue
            payload = event.get("payload", {})
            if payload.get("type") != "sa{sv}":
                continue
            uri, properties = payload["data"]
            if uri != "application://so.shep.Shep.desktop":
                continue
            latest = {"count": properties["count"]["data"],
                      "visible": properties["count-visible"]["data"],
                      "sender": event["sender"], "uri": uri}
            history.append(latest["count"])
        if latest:
            latest["history"] = history[-128:]
        return latest

    def start_print_browser(self, mode):
        """A fresh browser profile on the owned display; never the personal browser."""
        launcher = self.directory / "print-browser.py"
        if mode == "fail":
            launcher.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n")
        else:
            chrome = print_browser_executable()
            if not chrome or not all(shutil.which(tool) for tool in ("pdftotext", "pdfinfo", "pdftoppm", "convert")):
                raise RuntimeError("Print E2E needs Chrome/Chromium, Poppler tools and ImageMagick.")
            profile, _ = print_profile(self.directory)
            common = print_browser_command(chrome, profile)
            flags = ["--kiosk-printing"] if mode == "pdf" else []
            self.browser_log = (self.directory / "browser.log").open("w")
            self.browser = subprocess.Popen([*common, *flags, "about:blank"], env=self.env, stdout=self.browser_log, stderr=self.browser_log, start_new_session=True)
            # A fresh profile took more than 10 s to map its window on the loaded runner.
            deadline = time.monotonic() + 30
            while True:
                try:
                    self.command("xdotool", "search", "--onlyvisible", "--pid", str(self.browser.pid))
                    break
                except subprocess.SubprocessError:
                    if self.browser.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(f"The isolated X11 print browser did not open. See {self.directory / 'browser.log'}")
                    time.sleep(.05)
            launcher.write_text(f"#!{sys.executable}\nimport subprocess, sys\nwith open({str(self.directory / 'browser.log')!r}, 'a') as log:\n    result = subprocess.run({common!r} + ['--new-window', sys.argv[1]], stdout=log, stderr=log, timeout=10)\nraise SystemExit(result.returncode)\n")
        launcher.chmod(0o700)
        self.env["SHEP_TEST_PRINT_BROWSER"] = str(launcher)

    def print_output(self, count=1, text="", pages=1, name="printed-message"):
        """Read actual browser-produced PDF output and capture its first page."""
        if not 1 <= int(count) <= 20 or not 1 <= int(pages) <= 1000 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise ValueError("Invalid print output assertion.")
        # The external browser can take the full 5 s to write a PDF on a loaded host.
        deadline = time.monotonic() + 15
        while True:
            files = sorted((self.directory / "printed").glob("*.pdf"), key=lambda p: p.stat().st_mtime_ns)
            try:
                if len(files) < count:
                    raise AssertionError(f"Expected {count} PDF(s), found {len(files)}")
                path = files[count - 1]
                info = self.command("pdfinfo", str(path))
                actual_pages = int(re.search(r"^Pages:\s+(\d+)", info, re.M)[1])
                content = self.command("pdftotext", "-layout", str(path), "-")
                if actual_pages < pages or text not in content:
                    raise AssertionError(f"PDF must contain {text!r} and at least {pages} pages; got {actual_pages} pages")
                break
            except (AssertionError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        raster = self.directory / name
        self.command("pdftoppm", "-f", "1", "-singlefile", "-scale-to", "1200", "-png", str(path), str(raster))
        self.command("convert", str(raster.with_suffix(".png")), "-quality", "90", str(raster.with_suffix(".webp")))
        raster.with_suffix(".png").unlink()
        self.command("xdotool", "windowraise", self.window)
        self.command("xdotool", "windowfocus", self.window)
        return {"pdf": str(path), "pages": actual_pages, "text": content, "screenshot": str(raster.with_suffix(".webp"))}

    def wait_display(self):
        deadline = time.monotonic() + 5
        while self.xvfb.poll() is None:
            try:
                self.command("xdotool", "getdisplaygeometry")
                return
            except subprocess.SubprocessError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(.05)
        raise RuntimeError(f"Isolated X display is unavailable. See {self.directory / 'xvfb.log'}")

    def state(self):
        if not self.directory:
            raise RuntimeError("Call desktop.start first.")
        state = json.loads((self.directory / "state.json").read_text())
        state["desktop_badge"] = self.badge_state()
        if self.profile_drive:
            state["profile_drive_requests"] = dict(self.profile_drive.requests)
            state["profile_drive_credentials"] = self.profile_drive.credential_state()
            state["profile_upload_held"] = self.profile_drive.upload_held.is_set() and not self.profile_drive.release.is_set()
        if self.tray_fixture:
            state["tray_host"] = self.tray_fixture.state()
            if state.get("tray", {}).get("visible") and self.app and self.app.poll() is None:
                try:
                    self.window = self.command("xdotool", "search", "--onlyvisible", "--name", "Shep.*Mail").splitlines()[-1]
                except (subprocess.SubprocessError, IndexError):
                    pass
        return state

    def screenshot(self, name="screenshot"):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise ValueError("Screenshot name must use letters, numbers, hyphens or underscores.")
        # State is emitted before presentation; allow the compositor one short settling interval.
        time.sleep(0.15)
        path = self.directory / f"{name}.webp"
        target = "root" if self.tray_fixture and not self.state().get("tray", {}).get("visible") else self.window
        self.command("import", "-window", target, "-quality", "90", str(path))
        return path

    def choose_file(self, path=None, save=False):
        """Select an isolated fixture through the actual native picker, or cancel it."""
        if type(save) is not bool:
            raise ValueError("Save-file choice must be a boolean.")
        if path is not None:
            path = Path(path).resolve(strict=not save)
            if (not path.is_relative_to(self.directory.resolve())
                    or not path.parent.is_dir()
                    or (not path.is_file() and (not save or path.exists()))):
                raise ValueError("Choose a fixture file inside this run's artifact directory.")
        deadline = time.monotonic() + PICKER_SECONDS
        while True:
            try:
                windows = self.command("xdotool", "search", "--onlyvisible", "--class", "zenity")
                if windows:
                    window = windows.splitlines()[-1]
                    break
            except subprocess.CalledProcessError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("The native file picker did not open on the isolated display.")
            time.sleep(.05)
        self.command("xdotool", "windowfocus", "--sync", window)
        time.sleep(.15)
        if path is None:
            self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "Escape")
        else:
            self.enter_picker_path(window, path)
            self.command("import", "-window", "root", "-quality", "90", str(self.directory / "native-file-picker.webp"))
        deadline = time.monotonic() + PICKER_SECONDS
        confirm_after = time.monotonic()
        while True:
            try:
                visible = self.command("xdotool", "search", "--onlyvisible", "--class", "zenity").splitlines()
            except subprocess.CalledProcessError:
                visible = []
            if window not in visible:
                break
            if path is not None and time.monotonic() >= confirm_after:
                # GTK validates the entered file asynchronously. Return may
                # initially complete its path without accepting the dialog.
                # Target only this picker so a close cannot send a key to Shep.
                try:
                    target = window
                    if save and path.exists():
                        # GTK replacement confirmation is a separate Zenity
                        # window. A Save choice explicitly permits replacing
                        # this owned fixture, never an unrelated application.
                        focused = self.command("xdotool", "getwindowfocus").strip()
                        if focused in visible:
                            target = focused
                    self.command("xdotool", "key", "--window", target, "--clearmodifiers", "--delay", "1", "Return")
                except subprocess.CalledProcessError:
                    pass  # It may have closed after the visibility check.
                confirm_after = time.monotonic() + .3
            if time.monotonic() >= deadline:
                self.command("import", "-window", "root", "-quality", "90", str(self.directory / "native-file-picker-failed.webp"))
                raise RuntimeError("The native file picker did not accept the selected file.")
            time.sleep(.05)
        # Xvfb has no window manager to return focus after closing a native dialog.
        # A requested close may now hide Shep as soon as attachment saving starts.
        if not (self.tray_fixture and self.state().get("close_pending")):
            self.command("xdotool", "windowfocus", "--sync", self.window)
        return {"selected": str(path) if path else None}

    def enter_picker_path(self, window, path):
        # A mapped GTK picker can still ignore its first location shortcut.
        # Verify text copied back by GTK before Return; the old clipboard owner
        # must exit, otherwise reading our own pasted value proves nothing.
        deadline = time.monotonic() + PICKER_SECONDS
        while time.monotonic() < deadline:
            self.command("xdotool", "windowfocus", "--sync", window)
            self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "ctrl+l")
            self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "ctrl+a")
            if self.clipboard and self.clipboard.poll() is None:
                self.clipboard.terminate()
                self.clipboard.wait(timeout=3)
            self.clipboard = subprocess.Popen(["xclip", "-selection", "clipboard", "-quiet"],
                env=self.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log)
            self.clipboard.stdin.write(str(path).encode())
            self.clipboard.stdin.close()
            while True:
                try:
                    if self.command("xclip", "-selection", "clipboard", "-out") == str(path):
                        break
                except subprocess.CalledProcessError:
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("The isolated clipboard did not accept the fixture path.")
                time.sleep(.02)
            self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "ctrl+v")
            self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "ctrl+a", "ctrl+c")
            copied_deadline = min(deadline, time.monotonic() + .3)
            while time.monotonic() < copied_deadline:
                if self.clipboard.poll() is not None:
                    try:
                        if self.command("xclip", "-selection", "clipboard", "-out") == str(path):
                            return
                    except subprocess.CalledProcessError:
                        pass
                    break
                time.sleep(.02)
        raise RuntimeError("The native file picker's location field did not accept the fixture path.")

    def assertion(self, action):
        value = self.state()
        for key in action["path"].split("."):
            try:
                value = value[key] if isinstance(value, dict) else value[int(key)]
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise AssertionError(f"{action['path']}: not present in the current state") from error
        expected = action.get("value")
        op = action.get("op", "eq")
        passed = {"eq": lambda: value == expected,
                  "ne": lambda: value != expected,
                  "contains": lambda: value is not None and expected in value,
                  "gte": lambda: value is not None and value >= expected,
                  "lte": lambda: value is not None and value <= expected}[op]()
        if not passed:
            raise AssertionError(f"{action['path']}: expected {op} {expected!r}; got {value!r}")
        return value

    def batch(self, actions):
        if not self.app or self.app.poll() is not None:
            raise RuntimeError("Call desktop.start first.")
        if not 1 <= len(actions) <= 100:
            raise ValueError("Batch size must be 1–100 actions.")
        waits = sum(a.get("ms", 0) for a in actions if a.get("type") == "wait")
        if waits > 10000:
            raise ValueError("Explicit waits are limited to 10 seconds per batch.")
        results = []
        for index, action in enumerate(actions):
            started = time.monotonic()
            kind = action["type"]
            try:
                result = None
                if kind in ("pixel_baseline", "changed_pixel_reference"):
                    from native_pixels import Window, changed_reference_points
                    probe = Window(self.env["DISPLAY"], self.window)
                    try:
                        width, height = probe.dimensions()
                        identity = (self.env["DISPLAY"], self.window, width, height)
                        if kind == "pixel_baseline":
                            token = uuid.uuid4().hex
                            self.pixel_baseline = (token, identity, probe.rgb(width, height))
                            result = {"baseline": token, "width": width, "height": height}
                        else:
                            baseline = self.pixel_baseline
                            if not baseline or baseline[:2] != (action.get("baseline"), identity):
                                raise ValueError("Pixel baseline expired or belongs to another window geometry.")
                            result = {"points": changed_reference_points(baseline[2], probe.rgb(width, height),
                                      width, height, action["regions"]), "regions": action["regions"]}
                    finally:
                        probe.close()
                elif kind == "pixel_reference":
                    from native_pixels import Window, reference_points
                    state = self.state()
                    if not state.get("html_ready") or not state.get("html_body_visible"):
                        raise ValueError("Open a formatted message before capturing its reference pixels.")
                    probe = Window(self.env["DISPLAY"], self.window)
                    try:
                        width, height = probe.dimensions()
                        result = {"points": reference_points(probe.rgb(width, height), width, height, state["html_body_visible"]),
                                  "selected": state.get("selected"), "bounds": state["html_body_visible"]}
                    finally:
                        probe.close()
                elif kind == "measure_pixels":
                    from native_pixels import Window, validate_points
                    points = action["points"]
                    x, y = action["x"], action["y"]
                    probe = Window(self.env["DISPLAY"], self.window)
                    try:
                        width, height = probe.dimensions()
                        validate_points(points, width, height)
                        if type(x) is not int or type(y) is not int or not 0 <= x < width or not 0 <= y < height:
                            raise ValueError("The measured click must be inside the owned window.")
                        self.command("xdotool", "mousemove", "--window", self.window, str(x), str(y))
                        result = probe.click_until_visible(points, action.get("timeout_ms", 5000),
                                                           action.get("require_change", False))
                    finally:
                        probe.close()
                elif kind in ("click", "double_click"):
                    modifiers = action.get("modifiers", [])
                    if not isinstance(modifiers, list) or any(m not in ("ctrl", "shift", "alt", "super") for m in modifiers):
                        raise ValueError("Click modifiers must be ctrl, shift, alt or super.")
                    self.command("xdotool", "mousemove", "--window", self.window,
                                 str(int(action["x"])), str(int(action["y"])))
                    try:
                        for modifier in modifiers:
                            self.command("xdotool", "keydown", modifier)
                        if modifiers:
                            time.sleep(.04)
                        self.command("xdotool", "click", "--repeat", "2" if kind == "double_click" else "1", "--delay", "90", str(action.get("button", 1)))
                        if modifiers:
                            time.sleep(.04)
                    finally:
                        for modifier in reversed(modifiers):
                            self.command("xdotool", "keyup", modifier)
                elif kind == "resize":
                    width, height = int(action["width"]), int(action["height"])
                    if not 900 <= width <= 2560 or not 640 <= height <= 1600:
                        raise ValueError("Test window must be 900–2560 × 640–1600.")
                    self.command("xdotool", "windowsize", self.window, str(width), str(height))
                    self.launch_size = (width,height)
                elif kind in ("tray_menu", "tray_host_stop", "tray_host_start", "tray_theme"):
                    if not self.tray_fixture:
                        raise RuntimeError("Start an owned tray fixture first")
                    {"tray_menu": self.tray_fixture.menu, "tray_host_stop": self.tray_fixture.stop_host,
                     "tray_host_start": self.tray_fixture.start_host, "tray_theme": self.tray_fixture.theme}[kind]()
                elif kind == "wait_exit":
                    if not self.app:
                        raise RuntimeError("Start an owned fixture first")
                    self.app.wait(timeout=10)
                    result = {"exited": True, "returncode": self.app.returncode}
                elif kind == "close_request":
                    request_window_close(self.env["DISPLAY"], self.window)
                    result = {"requested": True}
                elif kind == "restart":
                    result = self.restart(crash=action.get("crash",False))
                elif kind in ("mouse_down", "mouse_up"):
                    self.mouse_button(kind == "mouse_down")
                elif kind == "hover":
                    self.command("xdotool", "mousemove", "--window", self.window, str(int(action["x"])), str(int(action["y"])))
                elif kind == "drag":
                    if self.mouse_held:
                        raise RuntimeError("Release the held mouse before starting another drag.")
                    duration = int(action.get("duration_ms", 200))
                    if not 0 <= duration <= 2000:
                        raise ValueError("Drag duration must be 0–2,000 ms")
                    x, y = int(action["x"]), int(action["y"])
                    dx, dy = int(action["end_x"]) - x, int(action["end_y"]) - y
                    self.command("xdotool", "mousemove", "--window", self.window, str(x), str(y))
                    time.sleep(0.04)
                    self.command("xdotool", "mousedown", "1")
                    time.sleep(0.04)
                    try:
                        for step in range(1, 11):
                            self.command("xdotool", "mousemove", "--window", self.window,
                                         str(round(x + dx * step / 10)), str(round(y + dy * step / 10)))
                            time.sleep(duration / 10000)
                    finally:
                        self.command("xdotool", "mouseup", "1")
                elif kind == "type":
                    if len(action["text"]) > 10000:
                        raise ValueError("Text is limited to 10,000 characters per action.")
                    self.command("xdotool", "type", "--clearmodifiers", "--delay", "1", "--", action["text"])
                elif kind == "paste":
                    self.paste_text(action["text"])
                elif kind == "key":
                    self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "--", action["key"])
                elif kind == "key_sequence":
                    keys = action.get("keys")
                    if not isinstance(keys,list) or not 1 <= len(keys) <= 32 or any(
                            not isinstance(key,str) or not 1 <= len(key) <= 80 or any(c.isspace() for c in key)
                            for key in keys):
                        raise ValueError("Key sequence requires 1–32 nonempty chords, each at most 80 characters without spaces.")
                    self.command("xdotool", "key", "--clearmodifiers", "--delay", "1", "--", *keys)
                elif kind == "choose_file":
                    result = self.choose_file(action.get("path"), save=action.get("save", False))
                elif kind == "print_output":
                    result = self.print_output(action.get("count", 1), action.get("text", ""), action.get("pages", 1), action.get("name", "printed-message"))
                elif kind == "focus_app":
                    if self.tray_fixture:
                        deadline = time.monotonic() + 5
                        while True:
                            try:
                                self.window = self.command("xdotool", "search", "--onlyvisible", "--name", "Shep.*Mail").splitlines()[-1]
                                break
                            except (subprocess.SubprocessError, IndexError):
                                if time.monotonic() > deadline:
                                    raise RuntimeError("The owned Shep window did not reopen")
                                time.sleep(.02)
                    self.command("xdotool", "windowraise", self.window)
                    self.command("xdotool", "windowfocus", self.window)
                elif kind == "cancel_print":
                    if not self.browser or self.browser.poll() is not None:
                        raise RuntimeError("No owned print browser is running.")
                    # Native Escape cancels the browser dialog; no app state is injected.
                    windows = self.command("xdotool", "search", "--onlyvisible", "--class", "[Cc]hrom")
                    self.command("xdotool", "windowfocus", windows.splitlines()[-1])
                    self.command("xdotool", "key", "--clearmodifiers", "Escape")
                    # The browser can activate its own window after the dialog
                    # closes, so one refocus can be undone before the next key.
                    self.reclaim_app_focus()
                elif kind == "browser_screenshot":
                    if not self.browser or self.browser.poll() is not None:
                        raise RuntimeError("No owned print browser is running.")
                    name = action.get("name", "browser")
                    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
                        raise ValueError("Invalid browser screenshot name.")
                    path = self.directory / f"{name}.webp"
                    self.command("import", "-window", "root", "-quality", "90", str(path))
                    result = str(path)
                elif kind == "scroll":
                    amount = int(action.get("amount", 3))
                    if not 1 <= abs(amount) <= 30:
                        raise ValueError("Scroll amount must be between 1 and 30 in either direction.")
                    self.command("xdotool", "click", "--repeat", str(abs(amount)), "--delay", "20", "5" if amount > 0 else "4")
                elif kind == "wait":
                    ms = int(action["ms"])
                    if not 0 <= ms <= 2000:
                        raise ValueError("Individual waits must be between 0 and 2,000 ms.")
                    time.sleep(ms / 1000)
                elif kind in ("assert", "wait_for"):
                    deadline = time.monotonic() + (min(action.get("timeout_ms", 3000), 5000) / 1000 if kind == "wait_for" else 0)
                    while True:
                        try:
                            result = self.assertion(action)
                            break
                        except (AssertionError, FileNotFoundError, json.JSONDecodeError):
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.005)
                elif kind == "screenshot":
                    result = str(self.screenshot(action.get("name", f"step-{index}")))
                elif kind == "release_profile_upload":
                    fixture = self.profile_drive
                    if fixture is None or fixture.mode != "held-upload" or not fixture.upload_held.is_set() or fixture.release.is_set():
                        raise ValueError("No owned profile upload is held.")
                    fixture.release.set()
                elif kind == "release_background_sync":
                    # The held fixture server answers one more mail check per line.
                    if self.background_release is None:
                        raise ValueError("Mail checks are not held; start with background_sync='held'.")
                    with self.background_release.open("a") as release:
                        release.write("released\n")
                elif kind == "state":
                    result = self.state()
                else:
                    raise ValueError(f"Unknown action type: {kind}")
                results.append({"index": index, "type": kind, "elapsed_ms": round((time.monotonic() - started) * 1000, 2), "result": result})
            except Exception as error:
                try:
                    self.screenshot(f"failure-{index}")
                except Exception:
                    pass
                raise RuntimeError(f"Batch stopped at action {index} ({kind}): {error}") from error
        report = {"actions": results, "state": self.state()}
        (self.directory / f"batch-{time.time_ns()}.json").write_text(json.dumps(report, indent=2))
        return report


TOOLS = [
    {"name": "desktop.start", "description": "Launch an isolated Shep fixture workspace on Xvfb. Requires cargo build --profile test-ui --features test-support. No real credentials or cloud writes. live_imap=true instead runs the production sync path against the disposable account named by the SHEP_LIVE_* environment variables, with a fresh data root and a memory-only keychain.",
     "inputSchema": {"type": "object", "properties": {"live_imap":{"type":"boolean","default":False}, "activation":{"type":"string","enum":["hold-restart","legacy"]}, "profile_passwords":{"type":"string","enum":["ready","reject"]}, "backup_run":{"type":"string","enum":["ready","recover","warning","held","automatic"]}, "tray":{"type":"string","enum":["available","missing"]}, "profile_login":{"type":"boolean","default":False}, "empty_profile":{"type":"boolean","default":False}, "profile_sync":{"type":"string","enum":list(_profile_fixture.MODES)}, "held_database_import":{"type":"boolean","default":False}, "held_database_export":{"type":"boolean","default":False}, "held_provider_slots":{"type":"boolean","default":False}, "held_account_sync":{"type":"boolean","default":False}, "folder_actions":{"type":"string","enum":["slow","fail","uncertain"]}, "move_recovery": {"oneOf":[{"type":"boolean"},{"type":"string","enum":["committed","copied","unconfirmed","fail-once","missing-destination","kept-rediscovered","group-unconfirmed"]}],"default":False}, "notification_delivery": {"type":"string", "enum":["slow","fail-once","native"]}, "idle_navigation": {"type":"boolean","default":False}, "store_capture": {"type":"boolean","default":False}, "pop3_account": {"type":"boolean","default":False}, "nested_folders": {"type":"boolean","default":False}, "special_use_folders": {"type":"boolean","default":False}, "bulk_history": {"oneOf": [{"type": "boolean"}, {"type": "string", "enum": ["flag-repair"]}], "default": False}, "persistent": {"type": "boolean", "default": False}, "desktop_badges": {"type": "boolean", "default": False}, "html_failure_once": {"type": "boolean", "default": False}, "image_delay_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 0}, "html_delay_ms": {"type": "integer", "minimum": 0, "maximum": 2000, "default": 0}, "print_browser": {"type": "string", "enum": ["pdf", "dialog", "fail"]}, "empty_calendars": {"type": "boolean", "default": False}, "conversation_mail": {"type": "boolean", "default": False}, "reading_mail": {"type":"boolean", "default":False}, "attachment_mail": {"type":"boolean", "default":False}, "large_incoming": {"type":"boolean", "default":False}, "readonly_calendars": {"type": "boolean", "default": False}, "pending_transfer": {"type": "boolean", "default": False}, "outgoing_mail": {"type": "boolean", "default": False}, "long_folders": {"type": "boolean", "default": False}, "mail_actions": {"type": "string", "enum": ["slow", "fail", "refuse"]}, "search_mail": {"type": "boolean", "default": False}, "long_mail": {"type": "boolean", "default": False}, "html_mail": {"type": "boolean", "default": False}, "background_sync": {"oneOf": [{"type": "boolean"}, {"type": "string", "enum": ["held"]}], "default": False}, "sync_failure_once": {"type": "boolean", "default": False}, "undo_failure_once": {"type": "boolean", "default": False}, "draft_save_failure_once": {"type": "boolean", "default": False}, "preference_save_failure_once": {"type": "boolean", "default": False}, "discard_failure_once": {"type": "boolean", "default": False}, "google_permissions": {"type": "string", "enum": ["drive", "calendar", "read-only"]}, "google_client": {"type": "string", "enum": ["fixture", "none"], "default": "fixture"}, "google_legacy_client": {"type": "boolean", "default": False}, "width": {"type": "integer", "default": 1440}, "height": {"type": "integer", "default": 920}}}},
    {"name": "desktop.close", "description": "Close only the owned fixture app, keeping its Xvfb display and persistent fixture cache available for restart. Normally sends WM_DELETE_WINDOW; crash=true kills only the owned process for recovery tests.", "inputSchema": {"type": "object", "properties": {"save": {"type": "boolean", "default": False}, "crash": {"type": "boolean", "default": False}}}},
    {"name": "desktop.restart", "description": "Restart only the owned persistent fixture app on its existing Xvfb display. Normally sends a native window-close request; crash=true kills that owned process to exercise journal recovery. Retains the fixture SQLite cache and never changes app state directly.", "inputSchema": {"type": "object", "properties": {"save": {"type": "boolean", "default": False}, "crash": {"type": "boolean", "default": False}}}},
    {"name": "desktop.batch", "description": "Run 1–100 real mouse/keyboard actions in order, including held left-button mouse_down/mouse_up, short waits, state assertions and WebP screenshots. Stops at first failure and captures evidence. Prefer batches to one call per action.",
     "inputSchema": {"type": "object", "required": ["actions"], "properties": {"actions": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "required": ["type"], "properties": {"save": {"type": "boolean", "default": False}, "crash": {"type": "boolean", "default": False}, "type": {"enum": ["pixel_reference", "measure_pixels", "close_request", "tray_menu", "tray_host_stop", "tray_host_start", "tray_theme", "wait_exit", "restart", "click", "double_click", "mouse_down", "mouse_up", "hover", "resize", "drag", "type", "paste", "key", "key_sequence", "choose_file", "print_output", "cancel_print", "release_profile_upload", "release_background_sync", "focus_app", "browser_screenshot", "scroll", "wait", "assert", "wait_for", "screenshot", "state"]}, "points": {"type": "array", "minItems": 8, "maxItems": 128, "items": {"type": "array", "minItems": 5, "maxItems": 5, "items": {"type": "integer"}}}, "count": {"type": "integer"}, "pages": {"type": "integer"}, "x": {"type": "integer"}, "y": {"type": "integer"}, "width": {"type": "integer"}, "height": {"type": "integer"}, "button": {"type": "integer", "enum": [1, 2, 3]}, "modifiers": {"type": "array", "items": {"type": "string", "enum": ["ctrl", "shift", "alt", "super"]}}, "end_x": {"type": "integer"}, "end_y": {"type": "integer"}, "duration_ms": {"type": "integer", "maximum": 2000}, "text": {"type": "string"}, "key": {"type": "string"}, "keys": {"type":"array","minItems":1,"maxItems":32,"items":{"type":"string","minLength":1,"maxLength":80}}, "ms": {"type": "integer", "maximum": 2000}, "path": {"type": "string"}, "op": {"enum": ["eq", "ne", "contains", "gte", "lte"]}, "value": {}, "name": {"type": "string"}, "amount": {"type": "integer"}, "timeout_ms": {"type": "integer", "maximum": 5000}}}}}}},
    {"name": "desktop.launch_second", "description": "Launch the owned fixture a second time, as a launcher click would. identity spoofs the second copy's executable identity (a decimal inode) so a newer install can be simulated with one binary. Reports exited (same build handed over), took_over (the older owner quit and the second copy is now the owned app) or notice (the second copy shows the stale-owner notice window). Never kills the owner.",
     "inputSchema": {"type": "object", "properties": {"identity": {"type": "string", "pattern": "^[0-9]{1,18}$"}}}},
    {"name": "desktop.close_second", "description": "Close the second copy's notice window with a native close request and wait for that process to exit.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "desktop.state", "description": "Read observed UI state, cache counts, shortcuts and handler timings; does not change app state.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "desktop.screenshot", "description": "Capture the actual iced window as WebP. Returns image and artifact path.", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}}},
    {"name": "desktop.stop", "description": "Stop only the isolated app and Xvfb processes created by this harness.", "inputSchema": {"type": "object", "properties": {}}},
]


_batch_action = next(tool for tool in TOOLS if tool["name"] == "desktop.batch")["inputSchema"]["properties"]["actions"]["items"]["properties"]
_batch_action["type"]["enum"].extend(["pixel_baseline", "changed_pixel_reference"])
_batch_action.update({
    "baseline": {"type": "string"},
    "require_change": {"type": "boolean", "default": False},
    "regions": {"type": "array", "minItems": 1, "maxItems": 4,
                "items": {"type": "array", "minItems": 4, "maxItems": 4,
                          "items": {"type": "integer"}}},
})
next(tool for tool in TOOLS if tool["name"] == "desktop.start")["inputSchema"]["properties"]["selection_mailbox"] = {
    "type": "boolean", "default": False,
    "description": "Seed exactly 100,000 fictional Inbox messages for selection latency tests.",
}
next(tool for tool in TOOLS if tool["name"] == "desktop.start")["inputSchema"]["properties"]["store_truth"] = {
    "type": "boolean", "default": True,
    "description": "Run the full database comparison oracle; disable only for isolated pixel timing.",
}
next(tool for tool in TOOLS if tool["name"] == "desktop.start")["inputSchema"]["properties"]["activity_history"] = {
    "type": "boolean", "default": False,
    "description": "Seed retained folder and backup recovery beyond the workspace page.",
}


def main():
    desktop = Desktop()
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            method = request.get("method")
            if "id" not in request:
                continue
            if method == "initialize":
                result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "shep-native-e2e", "version": "1.0.0"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = request["params"]
                name = params["name"]
                arguments = params.get("arguments", {})
                handlers = {"desktop.start": desktop.start, "desktop.restart": desktop.restart, "desktop.close": desktop.close_app, "desktop.batch": desktop.batch,
                            "desktop.launch_second": desktop.launch_second, "desktop.close_second": desktop.close_second,
                            "desktop.state": desktop.state, "desktop.screenshot": desktop.screenshot,
                            "desktop.stop": desktop.stop}
                try:
                    if name not in handlers:
                        raise ValueError(f"Unknown tool: {name}")
                    value = handlers[name](**arguments)
                    if isinstance(value, Path):
                        result = {"content": [{"type": "text", "text": str(value)},
                                              {"type": "image", "mimeType": "image/webp", "data": base64.b64encode(value.read_bytes()).decode()}]}
                    else:
                        result = {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value}
                except Exception as error:
                    result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
            else:
                response = {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "Method not found"}}
                print(json.dumps(response), flush=True)
                continue
            response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except Exception as error:
            response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                        "error": {"code": -32600, "message": str(error)}}
        print(json.dumps(response), flush=True)
    desktop.stop()


if __name__ == "__main__":
    main()
