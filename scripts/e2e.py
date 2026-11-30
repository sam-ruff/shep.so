#!/usr/bin/env python3
"""Deterministic, non-AI equivalents of the native MCP interaction scenarios."""
import base64
import argparse
import datetime
import fnmatch
import functools
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
import math
import sqlite3
import shutil
import zipfile

ROOT = Path(__file__).resolve().parents[1]
_live_spec = importlib.util.spec_from_file_location("live_mailbox", ROOT / "scripts/live_mailbox.py")
live_mailbox = importlib.util.module_from_spec(_live_spec)
_live_spec.loader.exec_module(live_mailbox)


class McpClient:
    def __init__(self):
        self.process = subprocess.Popen([sys.executable, str(ROOT / "scripts/mcp_harness.py")],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.serial = 0
        self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "shep-automated-e2e", "version": "1"}})
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.process.stdin.flush()

    def rpc(self, method, params=None):
        self.serial += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.serial, "method": method, "params": params or {}}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("MCP server exited unexpectedly")
        response = json.loads(line)
        if "error" in response:
            raise RuntimeError(response["error"])
        result = response["result"]
        if result.get("isError"):
            raise AssertionError(result["content"][0]["text"])
        return result

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        return result.get("structuredContent", result)

    def batch(self, *actions):
        return self.call("desktop.batch", actions=list(actions))

    def close(self):
        if self.process.poll() is None:
            self.call("desktop.stop")
            self.process.stdin.close()
            self.process.wait(timeout=10)
            self.process.stdout.close()


def click(x, y): return {"type": "click", "x": x, "y": y}
def double_click(x, y): return {"type": "double_click", "x": x, "y": y}
def drag(x, y, end_x, end_y): return {"type": "drag", "x": x, "y": y, "end_x": end_x, "end_y": end_y, "duration_ms": 200}
def key(value): return {"type": "key", "key": value}
def keys(*values): return {"type": "key_sequence", "keys": list(values)}
def type_text(value): return {"type": "type", "text": value}
def paste_text(value): return {"type": "paste", "text": value}
def wait(ms=150): return {"type": "wait", "ms": ms}
def check(path, value, op="eq"): return {"type": "wait_for", "path": path, "value": value, "op": op}
def shot(name): return {"type": "screenshot", "name": name}
# Markers for NativeFlows.profile_batch; they never reach the harness.
def job(action): return {**action, "profile_job": True}
def background(action): return {**action, "background": True}


@functools.cache
def kiosk_pdf_printing():
    from mcp_harness import kiosk_pdf_printing_works
    return kiosk_pdf_printing_works()


def require_kiosk_pdf_printing(test):
    """Skip when the browser cannot kiosk-print a trivial page to PDF on Xvfb.

    The probe runs without Shep, so an app printing fault still fails wherever
    the browser can print.
    """
    if not kiosk_pdf_printing():
        test.skipTest("The available browser never saved a kiosk-printed PDF of a trivial page on Xvfb")


def require_gnome_x11_session(test):
    """Skip unless GNOME Shell can run its X11 session on the owned Xvfb display.

    GNOME Shell 50 removed that session, so newer desktops cannot host these
    scenarios; the CI image's GNOME Shell 46 still runs them.
    """
    if not shutil.which("gnome-shell"):
        test.skipTest("Actual GNOME Shell is required")
    try:
        # Slow storage delays the first load of the shell's libraries; that is
        # not evidence of a missing X11 session, so a timeout fails instead.
        probe = subprocess.run(["gnome-shell", "--x11", "--version"], capture_output=True, timeout=60)
    except OSError as error:
        test.skipTest(f"GNOME Shell could not be probed: {error}")
    except subprocess.TimeoutExpired as error:
        test.fail(f"GNOME Shell did not report its version: {error}")
    if probe.returncode != 0:
        test.skipTest("This GNOME Shell has no X11 session for the owned Xvfb display")


# Background waits, sized from runner evidence. They cover work that finishes
# after the visible feedback, never the feedback itself.
# A 120-message group archive: on the runner (PR #10 run 35828455404) only 10 to
# 27 steps finished within 5 s, about 0.2 to 0.5 s per durable step, while this
# host takes about 0.05 s. 30 s allows 0.25 s per step for 120 steps.
GROUP_ARCHIVE_SECONDS = 30
# A Shift range rebases a 100,000-message selection in SQLite: 0.9 s at load 3
# and 2.6 s at load 9 on the lane host, and more than 3 s on the runner.
LARGE_SELECTION_SECONDS = 20
# Profile discovery, joins, check passes and review choices sync several SQLite
# journals through the owned loopback Drive. The automatic join after login took
# 2.5 s at 40 and 14.5 s at 15 write IOPS in the CI image (0.06 s here), and the
# runner's shared VM storage passed the 3 s wait_for (PR #14 run 36316026621).
PROFILE_SYNC_SECONDS = 30


def state_value(state, path):
    value = state
    for part in path.split("."):
        if isinstance(value, list):
            index = int(part)
            value = value[index] if index < len(value) else None
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def state_matches(state, action):
    """The harness wait_for comparison, applied to an observed state."""
    value, expected = state_value(state, action["path"]), action.get("value")
    op = action.get("op", "eq")
    if op == "eq":
        return value == expected
    if op == "ne":
        return value != expected
    if value is None:
        return False
    return {"contains": lambda: expected in value, "gte": lambda: value >= expected,
            "lte": lambda: value <= expected}[op]()


def mail_row_y(index, state=None):
    """Center an intended metadata row using observed logical scroll and scale."""
    state = state or {}
    scale = state.get("interface_scale", 100) / 100
    return round((194 + (index + .5) * 60 - state.get("inbox_scroll", 0)) * scale)


def day_view():
    """The calendar's Day view, scrolled to 08:00, through its own shortcut."""
    return [key("d"), check("calendar_grid.view", "Day"), wait(150)]


def calendar_event_point(utc_hour, compact=False):
    """A point inside today's fixture event starting at `utc_hour` in the Day view.

    The hours are 48 px apart and 09:00 sits at y=259 (y=303 at 900x640)."""
    local_hour = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=utc_hour, minute=0, second=0, microsecond=0).astimezone().hour
    nine = 303 if compact else 259
    return (468 if compact else 720, nine + 48 * (local_hour - 9) + 16)


def fixture_when(utc_hour, minutes=45):
    """The `calendar_grid` observation of a fixture event today at `utc_hour`."""
    start = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=utc_hour, minute=0, second=0, microsecond=0).astimezone()
    end = start + datetime.timedelta(minutes=minutes)
    return f"{start:%Y-%m-%d %H:%M}-{end:%H:%M}"


# The event form at 1440x920 keeps one layout whether or not All day is set.
NEW_EVENT, EVENT_TITLE, EVENT_SAVE, EVENT_DELETE = (1363, 45), (720, 307), (510, 713), (925, 712)
# The delete confirmation's Keep event and Delete event buttons at 1440x920.
DELETE_KEEP, DELETE_CONFIRM = (510, 547), (926, 547)
# An empty half hour in today's Day view, after both fixture events.
EMPTY_SLOT = (720, 620)


STORE_SCREENSHOTS = ("mail-light", "calendar-light", "mail-dark", "compose-dark")


def store_screenshot_tour():
    """Real-input tour behind the Flathub screenshots, using fictional fixture mail and events only."""
    away = {"type": "hover", "x": 1430, "y": 910}
    return [
        check("selected", "A little more room to think"), check("loaded_message_id", None, "ne"),
        away, wait(400), shot("mail-light"),
        key("ctrl+2"), check("tab", "Calendar"), away, wait(400), shot("calendar-light"),
        key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(690, 366), check("dark", True),
        key("ctrl+1"), check("tab", "Mail"), check("selected", "A little more room to think"),
        away, wait(400), shot("mail-dark"),
        key("r"), check("composer.visible", True), check("focused_input", "compose-body"), wait(80),
        type_text("Thanks Maya, these look lovely. Thursday works for me."),
        check("editor", "Thursday works for me.", "contains"), check("composer.pending", None),
        check("composer.saved_revision", None, "ne"), away, wait(300), shot("compose-dark"),
    ]


class NativeFlows(unittest.TestCase):
    def test_common_activity_reviews_backup_failure_from_another_selected_destination(self):
        self.mcp.call("desktop.start", backup_run="recover")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"),
                       check("backup_run.1.status.Failed", "acknowledgment was lost", "contains"),
                       key("ctrl+1"), check("tab", "Mail"), check("activity.label", "Activity · attention"),
                       click(85, 830), check("dialog", "Activity"),
                       shot("activity-backup-other-destination"), click(530, 454), wait(100),
                       check("activity.refreshing", False), check("activity.review_error", None),
                       click(945, 322),
                       check("dialog", "ActivityBackup"), shot("activity-backup-exact-destination"))
        state = self.mcp.call("desktop.state")
        target = state["backup_run"][1]
        self.assertNotEqual(state["backup_selected"], target["id"])
        self.mcp.batch(click(560, 555), check("tab", "Preferences"),
                       check("settings_tab", "Backups"), check("backup_selected", target["id"]),
                       check("backup_activity.open", True),
                       check("backup_activity.entries.0.name", "Second copy"),
                       check("backup_activity.entries.0.outcome", "NeedsReview"),
                       {"type":"hover", "x":1300, "y":760}, {"type":"scroll", "amount":30},
                       {"type":"scroll", "amount":-3},
                       wait(100), shot("activity-backup-recovery-controls"))

    def test_common_activity_opens_older_folder_and_exact_removed_backup_destination(self):
        self.mcp.call("desktop.start", activity_history=True, held_provider_slots=True)
        self.mcp.batch(check("activity.label", "Activity · attention"))
        state = self.mcp.call("desktop.state")
        self.assertEqual(len(state["folder_creation"]["saved"]), 32)
        self.assertNotIn("activity-folder-00", [job["id"] for job in state["folder_creation"]["saved"]])
        self.mcp.batch(click(85, 830), check("dialog", "Activity"),
                       shot("activity-older-attention"), click(945, 322),
                       check("dialog", "FolderCreation"),
                       check("folder_creation.review.id", "activity-folder-00"),
                       shot("activity-exact-older-folder"), key("Escape"),
                       click(85, 830), check("dialog", "Activity"),
                       click(945, 376), check("dialog", "ActivityBackup"),
                       shot("activity-exact-retired-backup"))

    def test_common_activity_retains_journal_attention_navigation_restart_and_keyboard(self):
        self.mcp.call("desktop.start", persistent=True, outgoing_mail=True, held_provider_slots=True)
        self.mcp.batch(check("activity.label", "Activity · attention"),
                       key("Tab"), check("sidebar_focus", True))
        state = self.mcp.call("desktop.state")
        self.mcp.batch(keys(*(["Down"] * len(state["sidebar_rows"]))),
                       check("dialog", None),
                       key("Return"), check("dialog", "Activity"),
                       shot("activity-native-tab-arrow-enter"), key("Escape"))
        self.mcp.batch(check("activity.label", "Activity · attention"),
                       click(85, 830), check("dialog", "Activity"), wait(100),
                       shot("activity-outgoing-light"), {"type":"hover", "x":945, "y":322},
                       {"type":"mouse_down"}, wait(1200), {"type":"mouse_up"}, check("dialog", "Outbox"),
                       check("outgoing_rows.0.delivery", "Uncertain"), shot("activity-outbox-recovery"), key("Escape"),
                       key("ctrl+2"), check("tab", "Calendar"),
                       check("activity.label", "Activity · attention"),
                       click(85, 830), check("dialog", "Activity"),
                       shot("activity-retained-after-navigation"), key("Escape"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(645, 156), check("settings_tab", "Shortcuts"),
                       {"type": "hover", "x": 1190, "y": 760},
                       {"type": "scroll", "amount": 30}, wait(120),
                       click(905, 780), key("F8"), check("shortcuts.Activity", "F8"),
                       check("preferences_saved", True), key("ctrl+1"),
                       key("F8"), check("dialog", "Activity"),
                       shot("activity-keyboard-open"), key("Escape"))
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("activity.label", "Activity · attention"),
                       key("F8"), check("dialog", "Activity"),
                       shot("activity-retained-after-restart"))

    def test_common_activity_dark_compact_attention(self):
        self.mcp.call("desktop.start", outgoing_mail=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(690, 366), check("dark", True),
                       {"type": "resize", "width": 900, "height": 640},
                       key("ctrl+1"), check("tab", "Mail"),
                       check("activity.label", "Activity · attention"),
                       click(85, 550), check("dialog", "Activity"),
                       wait(100), shot("activity-outgoing-dark-compact"))

    def setUp(self):
        self.mcp = McpClient()
        result = self.mcp.call("desktop.start")
        self.addCleanup(self.mcp.close)
        self.artifacts = Path(result["artifacts"])
        print(f"\nEvidence: {result['artifacts']}", flush=True)

    def hold_mail_over(self, source_x, source_y, target_x, target_y):
        self.mcp.batch({"type":"hover","x":source_x,"y":source_y},{"type":"mouse_down"},
                       {"type":"hover","x":target_x,"y":target_y},check("mail_drag.active",True))

    def test_spam_shortcut_mouse_keyboard_move_and_undo(self):
        self.mcp.batch(click(85, 482), check("folder", "Junk"), check("total", 0),
                       check("sidebar_focus", True), shot("spam-empty-light"),
                       key("Up"), key("Return"), check("folder", "Trash"),
                       key("Down"), key("Return"), check("folder", "Junk"),
                       key("ctrl+1"), check("folder", "INBOX"), check("total", 120),
                       click(400, mail_row_y(0)), key("m"), check("dialog", "Move"),
                       check("focused_input", "folder-search"), type_text("Junk"),
                       key("Return"), check("dialog", None), check("total", 119),
                       click(85, 482), check("folder", "Junk"), check("total", 1),
                       shot("spam-moved-message"), click(1308, 874), check("total", 0),
                       key("ctrl+1"), check("total", 120))

    def test_move_toast_names_the_special_use_folder_the_server_acknowledged(self):
        started = self.mcp.call("desktop.start", special_use_folders=True, mail_actions="slow")
        print(f"Special-use destination evidence: {started['artifacts']}", flush=True)
        self.hold_mail_over(402, mail_row_y(1), 85, 477)
        self.mcp.batch(check("mail_drag.target", "Junk"), check("mail_drag.valid", True),
                       {"type": "mouse_up"}, check("total", 119), check("mail_pending", 1),
                       check("action_toast.label", "Moved 1 message to Junk"),
                       shot("special-use-move-pending"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       check("action_toast.label", "Moved 1 message to Junk Mail"),
                       shot("special-use-move-acknowledged"),
                       click(1390, 874), check("action_toast", None),
                       click(85, 482), check("folder", "Junk"), check("total", 1),
                       key("ctrl+1"), check("folder", "INBOX"), check("total", 119))
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True), key("ctrl+1"),
                       {"type": "resize", "width": 900, "height": 640}, wait(180),
                       check("tab", "Mail"))
        self.hold_mail_over(402, mail_row_y(0), 85, 477)
        self.mcp.batch(check("mail_drag.target", "Junk"), {"type": "mouse_up"},
                       check("total", 118), check("action_toast.label", "Moved 1 message to Junk"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       check("action_toast.label", "Moved 1 message to Junk Mail"),
                       shot("special-use-move-acknowledged-compact-dark"))

    def test_spam_shortcut_compact_dark_context_menu(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]), wait(180),
                       click(85, 482), check("folder", "Junk"), check("total", 0),
                       shot("spam-empty-compact-dark"), key("shift+F10"),
                       check("folder_changes.menu.source", "Junk"),
                       shot("spam-context-compact-dark"), key("Escape"),
                       check("folder_changes.menu", None))

    def test_text_context_input_keyboard_cut_paste_and_focus(self):
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("alpha bravo"),
                       key("ctrl+a"),key("shift+F10"),check("text_menu.clipboard_ready",True),
                       check("context_menu",None),check("text_menu.cut",True),shot("text-menu-input-selected"),
                       key("Return"),check("query",""),key("Menu"),check("text_menu.clipboard_ready",True),
                       shot("text-menu-input-empty"),key("Down"),key("Down"),key("Return"),
                       check("query","alpha bravo"),key("ctrl+a"),
                       {"type":"click","x":360,"y":153,"button":3},check("text_menu.clipboard_ready",True),
                       click(410,213),key("ctrl+a"),key("BackSpace"),key("ctrl+v"),
                       check("query","alpha bravo"),key("ctrl+a"),key("BackSpace"),
                       key("Escape"),check("total",120),
                       {"type":"click","x":400,"y":224,"button":3},
                       check("context_menu",None,"ne"),shot("message-menu-outside-text"),key("Escape"))

    def test_text_context_plain_reader_and_composer(self):
        self.mcp.batch(check("reader_text_ready",True),drag(701,333,765,333),
                       check("reader_selected_text","Hey Alex","contains"),
                       {"type":"click","x":730,"y":333,"button":3},check("text_menu.clipboard_ready",True),
                       shot("text-menu-plain-selected"),{"type":"hover","x":770,"y":356},
                       {"type":"mouse_down"},wait(1200),{"type":"mouse_up"},check("text_menu.open",False),
                       key("ctrl+k"),check("focused_input","search"),key("ctrl+v"),
                       check("query","Hey Alex","contains"),key("ctrl+a"),key("BackSpace"),
                       key("Escape"),check("total",120),check("selected","A little more room to think"),
                       key("r"),check("focused_input","compose-body"),
                       type_text("Context menu draft"),key("ctrl+a"),key("shift+F10"),
                       check("text_menu.clipboard_ready",True),check("text_menu.cut",True),
                       check("context_menu",None),shot("text-menu-composer"),key("Return"),check("editor",""),
                       key("Menu"),check("text_menu.clipboard_ready",True),key("Down"),key("Down"),key("Return"),
                       check("draft_body","Context menu draft"),shot("text-menu-composer-restored"))

    def test_text_context_formatted_reader_light_dark_compact(self):
        for dark, compact in [(False,False),(True,False),(True,True)]:
            with self.subTest(dark=dark,compact=compact):
                result = self.mcp.call("desktop.start",reading_mail=True)
                print(f"Text menu evidence: {result['artifacts']}",flush=True)
                if dark:
                    self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),
                                   click(690,366),check("dark",True),key("ctrl+1"),check("tab","Mail"))
                self.mcp.batch(click(400,mail_row_y(1)),check("selected","Reading style HTML letter"),
                               check("html_view_current",True))
                if compact:
                    self.mcp.batch({"type":"resize","width":900,"height":640},check("window_size",[900,640]),
                                   check("html_view_current",True))
                state = self.mcp.call("desktop.state")
                x,y,width,_ = state["html_body_bounds"]
                left = round(x+max(0,(width-48*state["reader_size"])/2)+20)
                top = round(y+28)
                self.mcp.batch(drag(left,top,left+150,top),check("html_selected_text","Column marker"),
                               {"type":"click","x":left+60,"y":top,"button":3},check("text_menu.clipboard_ready",True),
                               check("html_selected_text","Column marker"),shot("text-menu-html-selected"),
                               key("Escape"),check("text_menu.open",False),key("shift+F10"),check("text_menu.clipboard_ready",True),
                               check("context_menu",None),check("folder_changes.menu",None),shot("text-menu-html-keyboard"),
                               key("Return"),key("ctrl+k"),check("focused_input","search"),
                               key("ctrl+v"),check("query","Column marker"))

    def test_text_context_secure_field_disables_cut_and_copy(self):
        self.mcp.call("desktop.start",empty_calendars=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),click(467,156),
                       check("settings_tab","Calendars"),click(365,335),check("dialog","Calendar"),
                       click(690,489),type_text("clipboard sentinel"),key("ctrl+a"),key("ctrl+c"),
                       click(690,569),type_text("fixture-password"),key("ctrl+a"),
                       {"type":"click","x":690,"y":569,"button":3},check("text_menu.clipboard_ready",True),
                       check("text_menu.cut",False),check("text_menu.copy",False),
                       shot("text-menu-password-disabled"),click(730,592),check("text_menu.open",True),
                       click(730,628),check("text_menu.open",True),
                       key("Escape"),key("ctrl+c"),click(690,489),key("ctrl+a"),key("ctrl+v"),
                       check("fields.username","clipboard sentinel"),shot("text-menu-password-clipboard-preserved"))

    def selected_mail_subject(self):
        # Action identity is ready with metadata. The reader's `selected`
        # subject can still be None while its body loads independently.
        state = self.mcp.call("desktop.state")
        mail = next((mail for mail in state["mail_rows"] if mail["id"] == state["selected_id"]), None)
        self.assertIsNotNone(mail, "The selected action target must exist in the metadata page")
        return mail["subject"]

    def open_new_folder_with_keyboard(self):
        self.mcp.batch({"type": "hover", "x": 100, "y": 400},
                       {"type": "scroll", "amount": -30}, wait(120),
                       click(85, 278), check("sidebar_focus", True))
        state = self.mcp.call("desktop.state")
        destination = state["sidebar_labels"].index("New folder")
        self.mcp.batch(keys(*(["Down"] * (destination - state["sidebar_index"]))),
                       check("sidebar_index", destination), check("dialog", None),
                       shot("new-folder-sidebar-keyboard"), key("Return"),
                       check("dialog", "FolderCreation"), check("focused_input", "new-folder-name"))

    def new_folder_mouse_actions(self):
        return ({"type": "hover", "x": 100, "y": 700},
                {"type": "scroll", "amount": 30}, wait(120), click(85, 752))

    def open_saved_folder_with_keyboard(self, label):
        self.mcp.batch(key("ctrl+1"), check("tab", "Mail"), {"type": "hover", "x": 100, "y": 400},
                       {"type": "scroll", "amount": -30}, wait(120), click(85, 278),
                       check("sidebar_focus", True))
        state = self.mcp.call("desktop.state")
        destination = state["sidebar_labels"].index(label)
        distance = destination - state["sidebar_index"]
        self.mcp.batch(keys(*(["Down" if distance >= 0 else "Up"] * abs(distance))),
                       check("sidebar_index", destination), key("Return"),
                       check("dialog", "FolderCreation"))

    def test_new_folder_keyboard_root_validation_and_restart(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True)
        print(f"New folder evidence: {result['artifacts']}", flush=True)
        self.open_new_folder_with_keyboard()
        self.mcp.batch(check("folder_creation.account", "preview-personal"),
                       check("folder_creation.parent", ""), shot("new-folder-root-form"),
                       key("Return"), check("folder_creation.error", "Enter a folder name", "contains"),
                       type_text("Receipts"), key("ctrl+a"), key("shift+F10"),
                       check("text_menu.clipboard_ready", True), check("text_menu.cut", True),
                       check("context_menu", None), shot("new-folder-text-menu"),
                       key("Return"), check("folder_creation.name", ""),
                       key("Menu"), check("text_menu.clipboard_ready", True),
                       check("text_menu.paste", True), key("Return"),
                       check("folder_creation.name", "Receipts"),
                       key("Return"), check("dialog", None),
                       check("folder_creation.busy", False), check("sidebar_labels", "Receipts", "contains"),
                       check("folder_creation.saved", []), shot("new-folder-root-created"),
                       key("Return"), check("dialog", "FolderCreation"),
                       check("folder_creation.name", ""), key("Escape"),
                       {"type": "restart"}, check("sidebar_labels", "Receipts", "contains"),
                       check("folder_creation.saved", []), shot("new-folder-root-restarted"))

    def test_new_folder_admission_with_held_capacity_closes_and_survives_normal_exit(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, held_provider_slots=True)
        print(f"Queued folder evidence: {result['artifacts']}", flush=True)
        self.open_new_folder_with_keyboard()
        self.mcp.batch(type_text("Saved receipts"), key("Return"), check("dialog", None),
                       check("folder_creation.busy", False), check("folder_creation.saved.0.stage", "queued"),
                       check("sidebar_labels", "Saved receipts · Saved", "contains"), shot("folder-saved-before-provider-capacity"))
        original = self.mcp.call("desktop.state")["folder_creation"]["saved"][0]
        self.assertIsNone(original["target"])
        self.assertIsNone(original["receipt"])
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("folder_creation.saved.0.stage", "queued"),
                       check("folder_creation.saved.0.id", original["id"]),
                       check("sidebar_labels", "Saved receipts · Saved", "contains"), shot("folder-saved-after-restart"))
        self.open_saved_folder_with_keyboard("Saved receipts · Saved")
        self.mcp.batch(shot("folder-saved-cancel-review"), click(540, 516),
                       check("folder_creation.saved", []), shot("folder-cancelled-before-provider"), key("Escape"),
                       {"type": "restart"}, check("folder_creation.saved", []))
        self.assertNotIn("Saved receipts", self.mcp.call("desktop.state")["sidebar_labels"])

    def test_new_folder_mouse_nested_unicode(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True)
        print(f"New nested folder evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(*self.new_folder_mouse_actions(), check("dialog", "FolderCreation"),
                       check("folder_creation.account", "preview-work"),
                       click(720, 492), shot("new-folder-parent-choices"), click(650, 307),
                       check("folder_creation.parent", "Projects/Design/&ZeVnLIqe-"),
                       click(650, 568), paste_text("Résumé"), shot("new-folder-unicode-request"),
                       click(920, 620), check("dialog", None), check("folder_creation.busy", False),
                       check("sidebar_labels", "Résumé", "contains"),
                       check("expanded_folders.preview-work", "Projects/Design/&ZeVnLIqe-", "contains"),
                       shot("new-folder-unicode-created"), {"type": "restart"},
                       check("sidebar_labels", "Résumé", "contains"), shot("new-folder-unicode-restarted"))

    def test_new_folder_nonselectable_parent_retains_exact_wire_path(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True)
        print(f"New container child evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(*self.new_folder_mouse_actions(), check("dialog", "FolderCreation"), click(720, 492),
                       click(650, 389), check("folder_creation.parent", "Teams/"),
                       click(650, 568), type_text("Planning"), shot("new-folder-container-request"),
                       key("Return"), check("dialog", None), check("sidebar_labels", "Planning", "contains"),
                       check("expanded_folders.preview-work", "Teams", "contains"),
                       shot("new-folder-container-created"))

    def test_new_folder_pop3_local_mouse_compact_dark(self):
        result = self.mcp.call("desktop.start", nested_folders=True, pop3_account=True, persistent=True)
        print(f"New local folder evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(100),
                       click(690, 366), check("dark", True), key("ctrl+1"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]),
                       {"type": "hover", "x": 100, "y": 400}, {"type": "scroll", "amount": 30},
                       wait(120), click(85, 472), check("dialog", "FolderCreation"),
                       click(450, 276), click(450, 357), check("folder_creation.account", "preview-personal"),
                       check("folder_creation.parent", ""), click(450, 429), type_text("Local receipts"),
                       shot("new-folder-local-compact-dark"), click(650, 480), check("dialog", None),
                       check("sidebar_labels", "Local receipts", "contains"),
                       shot("new-folder-local-created"), {"type": "restart"},
                       check("sidebar_labels", "Local receipts", "contains"),
                       check("folder_creation.saved", []), shot("new-folder-local-restarted"))

    def test_new_folder_failed_request_resumes_after_restart(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, folder_actions="fail")
        print(f"New folder retry evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(*self.new_folder_mouse_actions(), check("dialog", "FolderCreation"),
                       check("focused_input", "new-folder-name"),
                       type_text("Reports"), key("Return"), check("dialog", None),
                       check("folder_creation.saved.0.stage", "rejected"), shot("new-folder-rejected"))
        saved = self.mcp.call("desktop.state")["folder_creation"]["saved"][0]
        self.mcp.batch({"type": "restart"}, check("folder_creation.saved.0.id", saved["id"]),
                       check("folder_creation.saved.0.target", saved["target"]))
        self.open_saved_folder_with_keyboard("Reports · Needs attention")
        self.mcp.batch(shot("new-folder-rejected-review"), key("Escape"), key("ctrl+comma"),
                       check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+1"), {"type": "resize", "width": 980, "height": 760})
        self.open_saved_folder_with_keyboard("Reports · Needs attention")
        self.mcp.batch(shot("new-folder-retry-compact-dark"), click(305, 439),
                       check("folder_creation.saved", []), key("Escape"),
                       check("sidebar_labels", "Reports", "contains"), shot("new-folder-retry-complete"))
        self.assertEqual(self.mcp.call("desktop.state")["sidebar_labels"].count("Reports"), 1)

    def test_new_folder_lost_reply_completes_while_mail_navigation_remains_available(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, folder_actions="uncertain")
        print(f"New folder acknowledgement evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(*self.new_folder_mouse_actions(), check("dialog", "FolderCreation"), check("focused_input", "new-folder-name"), type_text("Receipts"),
                       key("Return"), check("dialog", None), shot("new-folder-pending"),
                       key("ctrl+2"), check("tab", "Calendar"),
                       check("folder_creation.saved.0.stage", "uncertain"), check("tab", "Calendar"))
        saved = self.mcp.call("desktop.state")["folder_creation"]["saved"][0]
        self.mcp.batch({"type": "restart"}, check("folder_creation.saved.0.id", saved["id"]),
                       check("folder_creation.saved.0.target", saved["target"]))
        self.open_saved_folder_with_keyboard("Receipts · Needs attention")
        self.mcp.batch(shot("new-folder-unconfirmed-review"),
                       click(535, 584),
                       check("folder_creation.saved", []), key("Escape"),
                       check("sidebar_labels", "Receipts", "contains"), shot("new-folder-lost-reply-confirmed"))
        self.assertEqual(self.mcp.call("desktop.state")["sidebar_labels"].count("Receipts"), 1)

    def test_new_folder_graceful_close_waits_for_accepted_creation(self):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, folder_actions="slow")
        print(f"New folder close evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(*self.new_folder_mouse_actions(), check("dialog", "FolderCreation"), check("focused_input", "new-folder-name"), type_text("Before closing"),
                       key("Return"), check("dialog", None), check("folder_creation.saved.0.stage", "running"),
                       {"type": "restart"}, check("sidebar_labels", "Before closing", "contains"),
                       check("folder_creation.saved", []), wait(150), shot("new-folder-close-confirmed"))

    def test_folder_controls_move_review(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True,folder_actions="slow")
        print(f"Folder controls evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(95,580),check("folder","Projects"),check("selected","Project overview"),
                       {"type":"click","x":95,"y":580,"button":3},check("folder_changes.menu.source","Projects"),
                       shot("folder-context-menu"),key("Return"),check("dialog","FolderChange"),
                       check("folder_changes.loading",False),check("focused_input","folder-parent-search"),shot("folder-destinations"),
                       type_text("Archive"),key("Return"),check("folder_changes.review.folders",4),
                       check("folder_changes.review.messages",4),shot("folder-move-review"),key("Return"),
                       check("dialog",None),check("folder_changes.pending",1),check("folder","Projects"),
                       shot("folder-move-pending"),key("ctrl+2"),check("tab","Calendar"),
                       check("folder_changes.pending",0),check("folder_changes.jobs.0.status","Completed"),
                       key("ctrl+1"),check("tab","Mail"),click(85,664),check("folder","Archive/Projects"),
                       check("selected","Project overview"),shot("folder-move-complete"),
                       {"type":"restart"},check("folder_changes.jobs.0.status","Completed"),shot("folder-move-restarted"))

    def test_folder_controls_combined_choices_during_pending_rename(self):
        for mode in ("slow", "fail"):
            result = self.mcp.call("desktop.start", nested_folders=True, folder_actions=mode)
            print(f"Combined folder evidence: {result['artifacts']}", flush=True)
            self.mcp.batch(click(95, 580), check("selected", "Project overview"),
                           click(176, 580), check("sidebar_labels", "Design", "contains"),
                           {**click(95, 624), "modifiers": ["ctrl"]}, check("total", 2),
                           {**click(95, 580), "button": 3}, check("folder_changes.menu.source", "Projects"),
                           key("Return"), check("dialog", "FolderChange"),
                           check("focused_input", "folder-parent-search"),
                           check("folder_changes.loading", False), type_text("Archive"), key("Return"),
                           check("folder_changes.review.folders", 4), key("Return"),
                           check("dialog", None), check("folder_changes.pending", 1), wait(80),
                           {**click(95, 664), "modifiers": ["ctrl"]}, check("total", 1),
                           check("selected_folders", [{"account": "preview-work", "folder": "Projects/Design", "sent_only": False}]),
                           check("mail_rows.0.subject", "Design brief"),
                           {"type": "assert", "path": "folder_changes.pending", "value": 1},
                           shot(f"folder-combined-pending-{mode}"),
                           {**click(95, 664), "modifiers": ["ctrl"]}, check("total", 2),
                           {"type": "assert", "path": "folder_changes.pending", "value": 1},
                           check("folder_changes.pending", 0))
            prefix = "Archive/Projects" if mode == "slow" else "Projects"
            self.mcp.batch(check("selected_folders", [
                               {"account": "preview-work", "folder": f"{prefix}/Design", "sent_only": False},
                               {"account": "preview-work", "folder": prefix, "sent_only": False}]),
                           check("total", 2),
                           check("folder_changes.jobs.0.status", "Completed" if mode == "slow" else "Could not finish"),
                           shot(f"folder-combined-result-{mode}"))
            self.assertEqual({mail["subject"] for mail in self.mcp.call("desktop.state")["mail_rows"]},
                             {"Project overview", "Design brief"})

    def aggregate_folder_setup(self, mode):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, folder_actions=mode)
        print(f"Aggregate folder evidence: {result['artifacts']}", flush=True)
        # Populate both accounts through ordinary native mail actions.
        for subject in ("A little more room to think", "Coffee next Thursday?"):
            state = self.mcp.call("desktop.state")
            index = next(index for index, mail in enumerate(state["mail_rows"]) if mail["subject"] == subject)
            self.mcp.batch(click(400, mail_row_y(index)), check("selected", subject),
                           key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                           type_text("Archive"), key("Return"), check("dialog", None), check("mail_pending", 0))
        self.mcp.batch(click(90, 400), check("folder", "Archive"), check("total", 2),
                       click(400, mail_row_y(0)), check("selected", "A little more room to think"))
        return result, self.mcp.call("desktop.state")

    def test_folder_controls_aggregate_account_mouse_delete_restart(self):
        result, before = self.aggregate_folder_setup("slow")
        self.mcp.batch({**click(95, 400), "button": 3}, check("folder_changes.menu.source", "Archive"),
                       click(170, 460), check("dialog", "FolderChange"),
                       check("folder_changes.choosing_account", True), check("folder_changes.account_choices.0.account", "preview-work"),
                       check("folder_changes.account_choices.1.account", "preview-personal"), shot("aggregate-account-picker"),
                       click(710, 475), check("folder_changes.account", "preview-work"),
                       check("folder_changes.review.messages", 1), shot("aggregate-first-account-review"),
                       click(915, 450), check("folder_changes.choosing_account", True),
                       check("folder_changes.review", None), click(710, 540),
                       check("folder_changes.account", "preview-personal"), check("folder_changes.review.messages", 1),
                       shot("aggregate-changed-account-review"), click(925, 583), check("dialog", None),
                       check("folder_changes.pending", 1), check("total", 1),
                       check("mail_rows.0.account_id", "preview-work"), check("selected_id", before["selected_id"]),
                       shot("aggregate-one-account-delete-pending"), check("folder_changes.jobs.0.status", "Completed"),
                       check("folder_changes.jobs.0.account", "preview-personal"), check("total", 1),
                       check("loaded_message_id", before["selected_id"]), {"type": "restart"},
                       check("folder_changes.jobs.0.status", "Completed"), click(90, 400), check("total", 1),
                       check("selected", "A little more room to think"), shot("aggregate-one-account-delete-restarted"),
                       {**click(95, 400), "button": 3}, click(170, 460), check("folder_changes.review.messages", 1),
                       check("folder_changes.account", "preview-work"), check("folder_changes.choosing_account", False),
                       key("Escape"), check("dialog", None))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect((Path(result["artifacts"]) / "fixture.sqlite").as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT account,count(*) FROM messages WHERE folder='Archive' GROUP BY account").fetchall(), [("preview-work", 1)])

    def test_folder_controls_aggregate_account_keyboard_failure_retry(self):
        result, before = self.aggregate_folder_setup("fail")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type": "resize", "width": 900, "height": 640},
                       click(90, 400), key("shift+F10"), check("folder_changes.menu.source", "Archive"),
                       key("Down"), key("Return"), check("folder_changes.choosing_account", True),
                       key("y"), check("folder_changes.choosing_account", True), check("folder_changes.pending", 0),
                       shot("aggregate-compact-keyboard-accounts"), key("Down"), check("folder_changes.account_index", 1),
                       key("Return"), check("folder_changes.account", "preview-personal"),
                       check("folder_changes.review.messages", 1), shot("aggregate-compact-keyboard-review"),
                       key("y"), check("dialog", None), check("folder_changes.pending", 1), check("total", 1),
                       check("selected_id", before["selected_id"]), click(90, 278), check("folder", "INBOX"), check("total", 118))
        state = self.mcp.call("desktop.state")
        index, reader = next((index, mail) for index, mail in enumerate(state["mail_rows"]) if not mail["unread"])
        self.mcp.batch(click(400, mail_row_y(index, state)), check("selected_id", reader["id"]),
                       {"type": "assert", "path": "folder_changes.pending", "value": 1},
                       check("folder_changes.jobs.0.status", "Could not finish"), check("folder_changes.jobs.0.account", "preview-personal"),
                       check("folder", "INBOX"), check("total", 118), check("loaded_message_id", reader["id"]),
                       shot("aggregate-failure-keeps-newer-reader"), {"type": "resize", "width": 1440, "height": 920},
                       click(90, 517), check("dialog", "FolderHistory"), check("folder_changes.loading", False),
                       shot("aggregate-account-history-retry"), click(490, 541), check("folder_changes.jobs.0.status", "Completed"),
                       check("folder_changes.jobs.0.account", "preview-personal"), key("Escape"), check("dialog", None),
                       check("folder", "INBOX"), check("total", 118), {"type": "restart"},
                       check("folder_changes.jobs.0.status", "Completed"), click(90, 400), check("total", 1),
                       check("selected", "A little more room to think"), shot("aggregate-account-retry-restarted"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect((Path(result["artifacts"]) / "fixture.sqlite").as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT account,count(*) FROM messages WHERE folder='Archive' GROUP BY account").fetchall(), [("preview-work", 1)])

    def test_folder_controls_aggregate_account_move_and_sent_scope(self):
        result, before = self.aggregate_folder_setup("slow")
        self.mcp.batch(click(90, 400), key("shift+F10"), check("folder_changes.menu.source", "Archive"),
                       key("Return"), check("folder_changes.choosing_account", True), key("Down"), key("Return"),
                       check("folder_changes.account", "preview-personal"), check("focused_input", "folder-parent-search"),
                       check("folder_changes.loading", False), type_text("Home"), key("Return"),
                       check("folder_changes.review.messages", 1), shot("aggregate-personal-move-review"),
                       key("Return"), check("dialog", None), check("folder_changes.pending", 1),
                       check("selected_id", before["selected_id"]), check("folder_changes.jobs.0.status", "Completed"),
                       check("folder_changes.jobs.0.account", "preview-personal"), check("total", 1),
                       check("mail_rows.0.account_id", "preview-work"), check("loaded_message_id", before["selected_id"]),
                       shot("aggregate-other-account-remains-after-move"), {"type": "restart"},
                       check("folder_changes.jobs.0.status", "Completed"),
                       check("expanded_folders.preview-personal", "Home", "contains"),
                       {"type":"hover","x":100,"y":700},{"type":"scroll","amount":30},wait(120),
                       shot("aggregate-personal-folders-after-restart"),click(95, 629), check("folder", "Home.Archive"), check("account", "preview-personal"),
                       check("selected", "Coffee next Thursday?"), shot("aggregate-personal-move-restarted"),
                       {"type":"hover","x":100,"y":700},{"type":"scroll","amount":-30},wait(120),
                       {**click(95, 360), "button": 3}, key("Return"),
                       check("folder_changes.choosing_account", False), check("folder_changes.account", "preview-personal"),
                       check("folder_changes.source", "Sent"), check("focused_input", "folder-parent-search"),
                       shot("aggregate-selected-account-sent"), key("Escape"), check("dialog", None),
                       click(90, 278), check("folder", "INBOX"), {**click(95, 360), "button": 3}, key("Return"),
                       check("folder_changes.choosing_account", True), check("folder_changes.account_choices.0.folder", "Sent"),
                       check("folder_changes.account_choices.1.folder", "Sent"), shot("aggregate-common-sent-accounts"),
                       key("Down"), key("Return"), check("folder_changes.account", "preview-personal"),
                       check("folder_changes.source", "Sent"), check("focused_input", "folder-parent-search"),
                       key("Escape"), check("dialog", None))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect((Path(result["artifacts"]) / "fixture.sqlite").as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT account,folder,count(*) FROM messages WHERE folder IN ('Archive','Home.Archive') GROUP BY account,folder ORDER BY account").fetchall(),
                             [("preview-personal", "Home.Archive", 1), ("preview-work", "Archive", 1)])

    def combined_delete_setup(self, mode, dark=False):
        result = self.mcp.call("desktop.start", nested_folders=True, persistent=True, folder_actions=mode)
        print(f"Combined deletion evidence: {result['artifacts']}", flush=True)
        if dark:
            self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                           click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"))
        self.mcp.batch(click(95, 580), check("selected", "Project overview"),
                       click(176, 580), check("sidebar_labels", "Design", "contains"),
                       {**click(95, 624), "modifiers": ["ctrl"]}, check("total", 2),
                       {**click(95, 278), "modifiers": ["ctrl"]}, check("total", 122))
        state = self.mcp.call("desktop.state")
        index, reader = next((index, mail) for index, mail in enumerate(state["mail_rows"])
                             if mail["folder"] == "INBOX" and not mail["unread"])
        self.mcp.batch(click(400, mail_row_y(index, state)), check("loaded_message_id", reader["id"]))
        before = self.mcp.call("desktop.state")
        self.mcp.batch({**click(95, 580), "button": 3}, check("folder_changes.menu.source", "Projects"),
                       key("Down"), key("Return"), check("folder_changes.review.folders", 4),
                       check("folder_changes.review.messages", 4), key("Return"), check("dialog", None),
                       check("folder_changes.pending", 1), check("total", 120),
                       check("selected_folders", [{"account": None, "folder": "INBOX", "sent_only": False}]),
                       check("selected_id", reader["id"]), check("loaded_message_id", reader["id"]),
                       shot(f"folder-combined-delete-pending-{mode}"))
        return result, before, reader

    def test_folder_controls_combined_delete_slow_success_restart(self):
        result, before, reader = self.combined_delete_setup("slow")
        self.mcp.batch(check("folder_changes.jobs.0.steps.0.status", "Done"),
                       check("folder_changes.jobs.0.steps.1.status", "Done"),
                       check("folder_changes.jobs.0.steps.2.status", "Done"),
                       check("folder_changes.jobs.0.status", "Completed"), check("folder_changes.pending", 0),
                       check("total", 120), check("selected_id", reader["id"]),
                       check("loaded_message_id", reader["id"]), shot("folder-combined-delete-confirmed"),
                       {"type": "restart"}, check("folder_changes.jobs.0.status", "Completed"),
                       check("total", 120), shot("folder-combined-delete-restarted"))
        self.assertNotIn("Projects", self.mcp.call("desktop.state")["sidebar_labels"])
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        database = Path(result["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder LIKE 'Projects%'").fetchone()[0], 0)
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder='INBOX'").fetchone()[0], 120)

    def test_folder_controls_combined_delete_failure_preserves_newer_intent(self):
        for newer in (False, True):
            result, before, reader = self.combined_delete_setup("fail", dark=newer)
            if newer:
                # Keep the remaining Inbox and explicitly add another folder
                # while the rejected deletion is still running.
                self.mcp.batch({**click(95, 362), "modifiers": ["ctrl"]},
                               check("selected_folders", [
                                   {"account": None, "folder": "INBOX", "sent_only": False},
                                   {"account": None, "folder": "Sent", "sent_only": True}]))
                state = self.mcp.call("desktop.state")
                index, reader = next((index, mail) for index, mail in enumerate(state["mail_rows"])
                                     if mail["folder"] == "INBOX" and not mail["unread"] and mail["id"] != reader["id"])
                self.mcp.batch(click(400, mail_row_y(index, state)), check("loaded_message_id", reader["id"]),
                               {"type": "assert", "path": "folder_changes.pending", "value": 1})
                expected = self.mcp.call("desktop.state")
            else:
                expected = before
            self.mcp.batch(check("folder_changes.pending", 0), check("folder_changes.jobs.0.status", "Could not finish"),
                           check("selected_folders", expected["selected_folders"]), check("total", expected["total"]),
                           check("page_unread", expected["page_unread"]), check("selected_id", reader["id"]),
                           check("loaded_message_id", reader["id"]), check("notice", "needs attention", "contains"),
                           shot(f"folder-combined-delete-restored-{newer}"),
                           {"type": "restart"}, check("folder_changes.jobs.0.status", "Could not finish"),
                           click(95, 620), check("folder", "Projects"), check("selected", "Project overview"),
                           shot(f"folder-combined-delete-rejected-restart-{newer}"))

    def test_folder_controls_combined_delete_uncertainty_keeps_cache_after_acceptance(self):
        result, before, reader = self.combined_delete_setup("uncertain")
        self.mcp.batch(check("folder_changes.pending", 0), check("folder_changes.jobs.0.status", "Needs review"),
                       check("selected_folders", before["selected_folders"]), check("total", 122),
                       check("page_unread", before["page_unread"]), check("loaded_message_id", reader["id"]),
                       click(90, 517), check("dialog", "FolderHistory"), check("folder_changes.loading", False),
                       shot("folder-combined-delete-uncertain-review"), click(610, 563),
                       check("folder_changes.jobs.0.status", "Needs review"), check("folder_changes.accepted", False),
                       click(470, 525), check("folder_changes.accepted", True), click(610, 563),
                       check("folder_changes.jobs.0.status", "Stopped · unconfirmed"),
                       check("notice", "Unconfirmed cached mail is kept", "contains"), key("Escape"), check("dialog", None),
                       check("total", 122), check("loaded_message_id", reader["id"]),
                       shot("folder-combined-delete-accepted-cache-retained"),
                       {"type": "restart"}, check("folder_changes.jobs.0.status", "Stopped · unconfirmed"),
                       click(95, 620), check("folder", "Projects"), check("selected", "Project overview"),
                       shot("folder-combined-delete-accepted-restart"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        database = Path(result["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder LIKE 'Projects%'").fetchone()[0], 4)

    def test_folder_controls_delete_failure_review(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True,folder_actions="fail")
        print(f"Folder delete failure evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(95,580),check("folder","Projects"),
                       {"type":"click","x":95,"y":580,"button":3},check("folder_changes.menu.source","Projects"),
                       key("Down"),key("Return"),check("dialog","FolderChange"),
                       check("folder_changes.review.folders",4),shot("folder-delete-review"),
                       key("n"),check("dialog",None),check("folder","Projects"),
                       {"type":"click","x":95,"y":580,"button":3},key("Down"),key("Return"),
                       check("folder_changes.review.folders",4),key("y"),check("dialog",None),
                       check("folder","INBOX"),check("folder_changes.pending",1),shot("folder-delete-pending"),
                       check("folder_changes.pending",0),check("folder_changes.jobs.0.status","Could not finish"),
                       check("folder","Projects"),click(90,517),check("dialog","FolderHistory"),
                       check("folder_changes.loading",False),shot("folder-delete-history"),
                       click(490,541),check("folder_changes.jobs.0.steps.0.status","Done"),
                       check("folder_changes.jobs.0.steps.1.status","Done"),
                       check("folder_changes.jobs.0.steps.2.status","Done"),
                       check("folder_changes.jobs.0.closed",True),check("folder_changes.jobs.0.status","Completed"),
                       shot("folder-delete-retry-complete"),key("Escape"),check("dialog",None),
                       {"type":"restart"},check("folder_changes.jobs.0.closed",True),
                       shot("folder-delete-restart"))
        self.assertNotIn("Projects",self.mcp.call("desktop.state")["sidebar_labels"])

    def test_folder_controls_uncertain_move_requires_review(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True,folder_actions="uncertain")
        print(f"Folder uncertainty evidence: {result['artifacts']}",flush=True)
        self.mcp.batch({"type":"click","x":95,"y":580,"button":3},key("Return"),
                       check("dialog","FolderChange"),check("focused_input","folder-parent-search"),
                       check("folder_changes.loading",False),type_text("Archive"),key("Return"),
                       check("folder_changes.review.folders",4),key("Return"),check("dialog",None),
                       check("folder_changes.jobs.0.status","Needs review"),
                       {"type":"restart"},check("folder_changes.jobs.0.status","Needs review"),
                       click(90,517),check("dialog","FolderHistory"),check("folder_changes.loading",False),
                       shot("folder-uncertain-history"),click(490,563),click(610,563),
                       check("folder_changes.jobs.0.status","Needs review"),check("folder_changes.accepted",False),
                       click(470,525),check("folder_changes.accepted",True),click(610,563),
                       check("folder_changes.jobs.0.status","Stopped · unconfirmed"),
                       check("folder_changes.jobs.0.closed",True),shot("folder-uncertain-accepted"),
                       key("Escape"),check("dialog",None),click(95,620),check("folder","Projects"),
                       check("selected","Project overview"),shot("folder-uncertain-cache-kept"),
                       {"type":"restart"},check("folder_changes.jobs.0.status","Stopped · unconfirmed"))

    def test_folder_controls_graceful_close_saves_receipt_and_resumes_remaining_deletes(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True,folder_actions="slow")
        print(f"Folder graceful close evidence: {result['artifacts']}",flush=True)
        self.mcp.batch({"type":"click","x":95,"y":580,"button":3},key("Down"),key("Return"),
                       check("folder_changes.review.folders",4),key("Return"),check("dialog",None),
                       check("folder_changes.jobs.0.steps.0.status","Running"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        database=Path(result["artifacts"])/"fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro",uri=True) as cache:
            self.assertEqual([json.loads(row[0]) for row in cache.execute("SELECT status FROM folder_steps ORDER BY position")],
                             ["Done","Queued","Queued","Queued"])
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder LIKE 'Projects%'").fetchone()[0],3)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("folder_changes.jobs.0.steps.1.status","Done"),
                       check("folder_changes.jobs.0.steps.2.status","Done"),
                       check("folder_changes.jobs.0.status","Completed"),shot("folder-graceful-restart-complete"))

    def test_folder_controls_failed_close_keeps_window_open_and_retry_can_close(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True,folder_actions="fail")
        print(f"Folder failed close evidence: {result['artifacts']}",flush=True)
        self.mcp.batch({"type":"click","x":95,"y":580,"button":3},key("Return"),
                       check("dialog","FolderChange"),check("focused_input","folder-parent-search"),
                       check("folder_changes.loading",False),type_text("Archive"),key("Return"),
                       check("folder_changes.review.folders",4),key("Return"),check("dialog",None),
                       check("folder_changes.jobs.0.steps.0.status","Running"))
        with self.assertRaisesRegex(AssertionError,"has not closed"):
            self.mcp.call("desktop.close")
        self.mcp.batch(check("folder_changes.jobs.0.status","Could not finish"),
                       key("ctrl+2"),check("tab","Calendar"),key("ctrl+1"),check("tab","Mail"),
                       click(90,517),check("dialog","FolderHistory"),check("folder_changes.loading",False),
                       shot("folder-close-error-recovery"))
        # The review's Retry is an ordinary native button; close again while its
        # wire command is running, proving the cancelled barrier can be reused.
        self.mcp.batch(click(490,541),check("folder_changes.jobs.0.steps.0.status","Running"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("folder_changes.jobs.0.status","Completed"),shot("folder-close-retried-restart"))

    def test_folder_controls_pop3_local_move_retains_mail_across_restart(self):
        result=self.mcp.call("desktop.start",pop3_account=True,persistent=True)
        print(f"POP3 folder controls evidence: {result['artifacts']}",flush=True)
        self.hold_mail_over(402,mail_row_y(2),95,676)
        self.mcp.batch({"type":"mouse_up"},check("total",119),check("mail_pending",0),
                       click(95,676),check("folder","Projects"),check("selected","Coffee next Thursday?"),
                       {"type":"click","x":95,"y":676,"button":3},key("Return"),
                       check("dialog","FolderChange"),check("focused_input","folder-parent-search"),
                       check("folder_changes.loading",False),type_text("Archive"),key("Return"),
                       check("folder_changes.review.folders",1),check("folder_changes.review.messages",1),
                       shot("folder-pop3-move-review"),key("Return"),check("dialog",None),
                       check("folder_changes.jobs.0.status","Completed"),check("folder","Archive/Projects"),
                       check("selected","Coffee next Thursday?"),shot("folder-pop3-move-complete"),
                       {"type":"restart"},check("folder_changes.jobs.0.status","Completed"))
        # The fixture database is read-only here: native controls did the move.
        database=Path(result["artifacts"])/"fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro",uri=True) as cache:
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE account='preview-personal' AND folder='Archive/Projects'").fetchone()[0],1)

    def test_folder_controls_compact_dark_keyboard_and_inbox_protection(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True)
        print(f"Folder compact controls evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(690,366),check("dark",True),
                       key("ctrl+1"),check("tab","Mail"),click(95,580),check("folder","Projects"),
                       key("shift+F10"),check("folder_changes.menu.source","Projects"),key("Down"),key("Return"),
                       check("folder_changes.review.folders",4),{"type":"resize","width":900,"height":640},
                       shot("folder-delete-dark-compact"),key("n"),check("dialog",None),
                       {"type":"resize","width":1440,"height":920},check("window_size",[1440,920]),wait(100),
                       click(185,280),check("inbox_expanded",True),wait(80),
                       {"type":"click","x":105,"y":323,"button":3},check("folder_changes.menu.source","INBOX"),
                       shot("folder-inbox-protected"),key("Down"),key("Return"),check("dialog",None),
                       check("notice","cannot be changed","contains"),check("folder_changes.jobs",[]))

    def test_native_keys_move_escape_and_repeated_navigation_stay_ordered(self):
        self.mcp.batch(check("reader_text_ready",True),keys(*(["m","Escape"]*8)),
                       wait(100),check("dialog",None),key("m"),check("dialog","Move"),
                       key("Escape"),check("dialog",None),keys("Down","Down","Down"),
                       check("selected","Spaces for slower living"),keys("s","s","s"),
                       check("mail_rows.3.starred",True),check("mail_pending",0),
                       keys("m","Escape","ctrl+2"),check("tab","Calendar"),check("dialog",None),
                       key("ctrl+1"),check("tab","Mail"),keys("m","Escape","m"),
                       check("dialog","Move"),wait(100),check("dialog","Move"),
                       shot("native-key-order-last-move"),key("Escape"),check("dialog",None))

    def test_native_escape_precedes_later_recovery_click_without_intermediate_wait(self):
        result=self.mcp.call("desktop.start",move_recovery="unconfirmed")
        print(f"Native key/click ordering evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),
                       check("selected","Recovered keepsake"),check("total",1),check("reader_text_ready",True))
        for _ in range(6):
            # Deliberately no focus/state wait between the earlier key and click.
            self.mcp.batch(key("Escape"),click(1340,192),check("dialog","MoveRecovery"),
                           wait(80),check("dialog","MoveRecovery"),key("Escape"),check("dialog",None),
                           key("ctrl+k"),check("focused_input","search"))
        self.mcp.batch(key("Escape"),click(1340,192),check("dialog","MoveRecovery"),
                       shot("native-escape-before-review"))

    def test_native_text_field_chords_cannot_mutate_a_later_clicked_message(self):
        self.mcp.batch(check("reader_text_ready",True))
        for shortcut,field in (("ctrl+k","search"),("ctrl+f","find-message")):
            for y,subject in ((mail_row_y(1),"Your weekly workspace digest"),(mail_row_y(0),"A little more room to think"))*2:
                # Alternate rows so repeated clicks cannot become a double-click
                # that replaces the inbox with the full-window reader.
                self.mcp.batch(key(shortcut),check("focused_input",field),
                               key("ctrl+d"),click(400,y),check("selected",subject),
                               wait(80),check("full_reader",False),check("total",120),check("mail_pending",0))
        self.mcp.batch(shot("native-search-find-delete-isolation"),key("Escape"),check("find_open",False))
        self.mcp.batch(double_click(400,mail_row_y(0)),check("full_reader",True),key("ctrl+f"),
                       check("find_open",True),check("focused_input","find-message"))
        for _ in range(4):
            self.mcp.batch(click(400,150),key("ctrl+d"),click(700,400),wait(80),
                           check("full_reader",True),check("total",120),check("mail_pending",0))
        self.mcp.batch(shot("native-full-reader-find-delete-isolation"),key("Escape"),check("find_open",False))

    def assert_dropdown_dismissed(self, directory, closed, opened, dismissed, region):
        """The open menu changes its region; after Escape it matches the closed capture."""
        from PIL import Image, ImageChops
        crops = [Image.open(Path(directory) / f"{name}.webp").convert("RGB").crop(region)
                 for name in (closed, opened, dismissed)]
        def changed(a, b):
            return sum(max(pixel) > 40 for pixel in ImageChops.difference(a, b).getdata())
        area = (region[2] - region[0]) * (region[3] - region[1])
        self.assertGreater(changed(crops[0], crops[1]), area // 50, f"{opened} did not show the menu")
        self.assertLess(changed(crops[0], crops[2]), area // 500, f"{dismissed} still shows the menu")

    def test_dropdown_escape_keeps_event_dialog_and_frees_the_covered_control(self):
        for compact in (False, True):
            started = self.mcp.call("desktop.start", width=900 if compact else 1440, height=640 if compact else 920)
            print(f"Dropdown dismissal evidence: {started['artifacts']}", flush=True)
            label = "compact-dark" if compact else "light"
            # Calendar picker and the All day checkbox under its first menu row.
            # The event form keeps its height when All day changes.
            picker, checkbox = ((450, 257), (200, 301)) if compact else ((720, 384), (470, 427))
            timed_picker, timed_checkbox = picker, checkbox
            timed_home = (450, 337) if compact else (720, 464)
            region = (192, 279, 708, 355) if compact else (462, 407, 978, 482)
            if compact:
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True))
            self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), wait(80),
                           click(823, 45) if compact else click(1363, 45), check("dialog", "Event"),
                           check("fields.source", "preview-calendar"), check("event_form.all_day", True),
                           wait(150), shot(f"dropdown-dialog-closed-{label}"),
                           click(*picker), wait(250), shot(f"dropdown-dialog-open-{label}"),
                           key("Escape"), wait(250), check("dialog", "Event"), shot(f"dropdown-dialog-dismissed-{label}"),
                           # The menu row that covered the checkbox is gone: the checkbox takes the click.
                           click(*checkbox), check("event_form.all_day", False), check("fields.source", "preview-calendar"),
                           check("dialog", "Event"))
            self.assert_dropdown_dismissed(started["artifacts"], f"dropdown-dialog-closed-{label}",
                                           f"dropdown-dialog-open-{label}", f"dropdown-dialog-dismissed-{label}", region)
            # Mouse choices still work and Tab also closes the menu without leaving the dialog.
            self.mcp.batch(click(*timed_picker), wait(250), click(*timed_home), check("fields.source", "preview-home-calendar"),
                           click(*timed_picker), wait(250), key("Tab"), wait(250), check("dialog", "Event"),
                           click(*timed_checkbox), check("event_form.all_day", True),
                           check("fields.source", "preview-home-calendar"), shot(f"dropdown-dialog-after-choices-{label}"),
                           # A second Escape reaches the dialog once the first has closed the menu.
                           click(*picker), wait(250), keys("Escape", "Escape"), check("dialog", None))

    def test_dropdown_escape_in_mail_keeps_find_and_blocks_mail_shortcuts(self):
        self.mcp.batch(check("reader_text_ready", True), check("mail_rows.0.starred", True))
        state = self.mcp.call("desktop.state")
        first, second = state["mail_rows"][0]["id"], state["mail_rows"][1]["id"]
        self.mcp.batch(check("selected_id", first), key("ctrl+f"), check("find_open", True),
                       check("focused_input", "find-message"), shot("dropdown-mail-closed"),
                       click(350, 100), wait(250), shot("dropdown-mail-open"),
                       # Mail shortcuts and Escape belong to the open menu, not the reader.
                       keys("s", "ctrl+d", "Delete", "Escape"), wait(250),
                       check("find_open", True), check("full_reader", False), check("filter", "All"),
                       check("mail_rows.0.starred", True), check("selected_id", first), check("total", 120),
                       check("mail_pending", 0), shot("dropdown-mail-dismissed"))
        self.assert_dropdown_dismissed(self.artifacts, "dropdown-mail-closed", "dropdown-mail-open",
                                       "dropdown-mail-dismissed", (262, 180, 425, 280))
        # The Attachments row covered the second message; that row now takes the click.
        self.mcp.batch(click(300, 265), check("selected_id", second), check("filter", "All"),
                       check("find_open", True), check("total", 120),
                       # Once the menu is closed, Escape reaches Find again.
                       key("Escape"), check("find_open", False), shot("dropdown-mail-after"))

    def test_dropdown_escape_keeps_composer_and_frees_the_covered_field(self):
        self.mcp.batch(check("ready", True), click(110, 218), check("composer.visible", True),
                       check("focused_input", "to"), type_text("dropdown@example.com"),
                       click(1040, 278), type_text("Plans"), check("compose_fields.subject", "Plans"),
                       wait(150), shot("dropdown-composer-closed"),
                       click(1040, 182), wait(250), shot("dropdown-composer-open"),
                       key("Escape"), wait(250), check("composer.visible", True), shot("dropdown-composer-dismissed"),
                       # The first account row covered the To field, which now takes the click and typing.
                       # Leaving To made the typed address a chip, so new text starts a second one.
                       click(900, 229), type_text(".uk"), check("compose_recipients.to.chips.0", "dropdown@example.com"),
                       check("compose_fields.to", "dropdown@example.com, .uk"),
                       check("compose_fields.subject", "Plans"), check("composer.visible", True))
        self.assert_dropdown_dismissed(self.artifacts, "dropdown-composer-closed", "dropdown-composer-open",
                                       "dropdown-composer-dismissed", (697, 202, 1389, 252))
        # With the menu closed, Escape in the field closes the composer as usual.
        self.mcp.batch(key("Escape"), check("composer.visible", False))

    def test_nested_folder_roots_mouse_selection_and_restart(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True)
        print(f"Nested folder persistence evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(check("expanded_folders",{}),check("sidebar_labels","Projects","contains"),
                       check("sidebar_labels","Teams","contains"),check("sidebar_labels","Notes/flat.name","contains"),
                       shot("nested-folder-roots"),click(85,580),check("folder","Projects"),
                       check("selected","Project overview"),check("expanded_folders",{}),
                       click(176,580),check("expanded_folders.preview-work","Projects","contains"),
                       check("sidebar_labels","Design","contains"),check("folder","Projects"),
                       shot("nested-projects-expanded"),click(176,624),
                       check("expanded_folders.preview-work","Projects/Design","contains"),
                       check("sidebar_labels","日本語","contains"),click(110,666),
                       check("folder","Projects/Design/&ZeVnLIqe-"),check("selected","Japanese folder note"),
                       shot("nested-japanese-folder-open"),click(176,580),
                       check("expanded_folders.preview-work",["Projects/Design"]),
                       check("folder","Projects/Design/&ZeVnLIqe-"),check("preferences_saved",True),
                       check("saved_expanded_folders.preview-work",["Projects/Design"]),shot("nested-parent-collapsed"),
                       {"type":"restart"},check("expanded_folders.preview-work",["Projects/Design"]),
                       click(176,580),check("sidebar_labels","日本語","contains"),
                       shot("nested-expansion-restored"))

    def test_nested_folder_keyboard_containers_and_literal_delimiters(self):
        result=self.mcp.call("desktop.start",nested_folders=True)
        print(f"Nested folder keyboard evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(85,624),check("expanded_folders.preview-work","Teams","contains"),
                       check("folder","INBOX"),check("sidebar_index",8),key("Right"),check("sidebar_index",9),
                       key("Return"),check("expanded_folders.preview-work","Teams/Remote","contains"),
                       check("folder","INBOX"),key("Right"),check("sidebar_index",10),key("Return"),
                       check("folder","Teams/Remote/Meetings"),check("selected","Remote team agenda"),
                       shot("nested-container-keyboard-open"),key("Left"),check("sidebar_index",9),key("Left"),
                       check("expanded_folders.preview-work",["Teams"]),key("Left"),check("sidebar_index",8),key("Left"),
                       check("expanded_folders.preview-work",[]),click(85,767),
                       check("expanded_folders.preview-personal",["Home"]),key("Right"),check("sidebar_index",12),
                       key("Return"),check("folder","Home.Plans"),check("selected","Home plans"),
                       key("Right"),check("sidebar_labels","2026","contains"),key("Right"),key("Return"),
                       check("folder","Home.Plans.2026"),check("selected","Plans for 2026"),shot("nested-dot-delimiter"),
                       key("Left"),key("Left"),key("Left"),key("Left"),
                       check("expanded_folders.preview-personal",[]),
                       {"type":"hover","x":100,"y":700},{"type":"scroll","amount":30},wait(120),click(85,713),
                       check("folder","Notes/flat.name"),check("selected","A flat folder"),
                       click(85,570),check("folder","Notes/flat.name"),shot("nested-literal-flat-and-disabled-container"))

    def test_nested_folder_drag_reveals_containers_and_undo(self):
        result=self.mcp.call("desktop.start",nested_folders=True,mail_actions="slow")
        print(f"Nested folder drag evidence: {result['artifacts']}",flush=True)
        self.hold_mail_over(402,mail_row_y(1),85,624)
        self.mcp.batch(check("expanded_folders.preview-work","Teams","contains"),
                       check("mail_drag.target",None),shot("nested-drag-container-expanded"),
                       {"type":"hover","x":95,"y":666},
                       check("expanded_folders.preview-work","Teams/Remote","contains"),
                       check("mail_drag.target",None),{"type":"hover","x":110,"y":708},
                       check("mail_drag.target","Teams/Remote/Meetings"),check("mail_drag.valid",True),
                       shot("nested-drag-leaf-target"),{"type":"mouse_up"},check("total",119),check("mail_pending",1),
                       check("action_toast.label","Moved 1 message to Teams/Remote/Meetings"),
                       click(1340,874),check("total",120),{**check("mail_pending",0),"timeout_ms":5000},
                       check("mail_rows.1.subject","Your weekly workspace digest"),shot("nested-drag-restored"))

    def test_nested_folder_unicode_move_review_and_combined_selection(self):
        result=self.mcp.call("desktop.start",nested_folders=True)
        print(f"Nested folder Move evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(402,mail_row_y(1)),key("m"),check("dialog","Move"),check("focused_input","folder-search"),paste_text("日本語"),
                       check("move_enter_destination","Projects/Design/&ZeVnLIqe-"),shot("nested-unicode-move-search"),
                       key("Return"),check("total",119),check("mail_pending",0),
                       check("action_toast.label","Moved 1 message to Projects/Design/日本語"),shot("nested-unicode-move-toast"),
                       click(1340,874),check("total",120),check("mail_pending",0),
                       click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,mail_row_y(0)),click(274,mail_row_y(1)),check("mail_selection.count",2),check("mail_selection.pending",False),
                       key("m"),check("dialog","Move"),check("focused_input","folder-search"),paste_text("日本語"),
                       check("move_enter_destination","Projects/Design/&ZeVnLIqe-"),key("Return"),
                       check("dialog","BulkReview"),check("bulk.action","Move to Projects/Design/日本語"),
                       shot("nested-unicode-bulk-review"),key("n"),check("dialog",None),check("total",120),
                       click(85,580),check("folder","Projects"),click(176,580),
                       check("sidebar_labels","Design","contains"),
                       {**click(95,624),"modifiers":["ctrl"]},check("total",2),
                       check("selected_folders",[{"account":"preview-work","folder":"Projects","sent_only":False},
                                                 {"account":"preview-work","folder":"Projects/Design","sent_only":False}]),
                       {**click(95,708),"modifiers":["ctrl"]},check("expanded_folders.preview-work","Teams","contains"),
                       check("total",2),shot("nested-parent-child-combined-inbox"))

    def test_move_foreign_folder_badge_confirmation_keyboard_and_mouse(self):
        # The personal fixture account has Home.Plans, which the work account
        # lacks, so typing "plans" only matches another account's folders.
        result=self.mcp.call("desktop.start",nested_folders=True)
        print(f"Foreign folder Move evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),
                       click(286,773),check("cross_account_moves",True),
                       click(286,848),check("foreign_move_folders",True),check("preferences_saved",True),
                       wait(150),shot("foreign-folders-preference"),
                       key("ctrl+1"),check("tab","Mail"),wait(80),check("total",120),
                       check("selected","A little more room to think"),
                       key("m"),check("dialog","Move"),check("focused_input","folder-search"),
                       check("move_enter_account","preview-work"),check("move_candidates.0.foreign",False),
                       type_text("plans"),check("move_enter_destination","Home.Plans"),
                       check("move_enter_account","preview-personal"),check("move_candidates.0.foreign",True),
                       check("move_candidates.1.folder","Home.Plans.2026"),wait(150),shot("move-foreign-badge"),
                       key("Return"),check("dialog","MoveConfirm"),check("move_confirm.account","preview-personal"),
                       check("move_confirm.folder","Home.Plans"),wait(200),check("dialog","MoveConfirm"),
                       check("total",120),shot("move-foreign-confirm"),
                       key("Escape"),check("dialog","Move"),check("fields.folder_search","plans"),
                       check("focused_input","folder-search"),check("move_enter_destination","Home.Plans"),
                       check("total",120),check("mail_pending",0),
                       key("Return"),check("dialog","MoveConfirm"),key("Return"),check("dialog",None),
                       check("total",119),{**check("mail_pending",0),"timeout_ms":5000},
                       check("action_toast.label","Moved 1 message to Home.Plans"),shot("move-foreign-moved"),
                       click(85,767),check("expanded_folders.preview-personal",["Home"]),key("Right"),
                       check("sidebar_index",12),key("Return"),check("folder","Home.Plans"),check("total",2),
                       check("mail_rows.1.subject","A little more room to think"),
                       check("mail_rows.1.account_id","preview-personal"),shot("move-foreign-destination"))
        # The keyboard reveal scrolled the sidebar; I returns to Inbox from it.
        self.mcp.batch(key("i"),check("folder","INBOX"),check("total",119),
                       click(402,mail_row_y(0)),check("selected","Your weekly workspace digest"),
                       key("m"),check("dialog","Move"),check("focused_input","folder-search"),type_text("plans"),
                       check("move_enter_destination","Home.Plans"),click(600,542),check("dialog","MoveConfirm"),
                       check("move_confirm.folder","Home.Plans"),click(495,559),check("dialog","Move"),
                       check("fields.folder_search","plans"),check("focused_input","folder-search"),check("total",119),
                       click(600,542),check("dialog","MoveConfirm"),click(943,559),check("dialog",None),
                       check("total",118),{**check("mail_pending",0),"timeout_ms":5000},
                       check("action_toast.label","Moved 2 messages to Home.Plans"),
                       click(85,749),check("folder","Home.Plans"),check("total",3),
                       check("mail_rows.0.account_id","preview-personal"),shot("move-foreign-mouse-destination"))

    def test_nested_folder_compact_dark_keyboard_reveal_and_saved_size(self):
        result=self.mcp.call("desktop.start",nested_folders=True,persistent=True)
        print(f"Compact folder tree evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(690,366),check("dark",True),
                       key("ctrl+1"),check("tab","Mail"),click(176,580),check("sidebar_labels","Design","contains"),
                       click(176,624),check("sidebar_labels","日本語","contains"),click(110,666),
                       check("selected","Japanese folder note"),{"type":"resize","width":900,"height":640},
                       check("window_size",[900,640]),key("Left"),check("sidebar_index",8),
                       key("Right"),check("sidebar_index",9),key("Return"),check("selected","Japanese folder note"),
                       shot("nested-compact-dark-keyboard-revealed"),
                       click(100,529),check("folder","Projects/Design/&ZeVnLIqe-"),
                       check("saved_window_size",{"width":900.,"height":640.}),check("preferences_saved",True),
                       {"type":"restart"},check("dark",True),check("window_size",[900,640]),
                       check("sidebar_labels","日本語","contains"),shot("nested-compact-dark-restarted"))
        self.mcp.batch({"type":"resize","width":1440,"height":920},key("ctrl+comma"),
                       check("tab","Preferences"),wait(120),click(1145,623),wait(80),click(1140,509),
                       check("interface_scale",120),check("preferences_saved",True),key("ctrl+1"),
                       check("tab","Mail"),wait(120),click(105,696),check("folder","Projects"),
                       key("Right"),check("sidebar_index",8),key("Right"),check("sidebar_index",9),
                       key("Return"),check("selected","Japanese folder note"),shot("nested-dark-large-scale"))

    def test_drag_single_message_uses_the_source_row_and_immediate_undo(self):
        started=self.mcp.call("desktop.start",mail_actions="slow")
        print(f"Single mail drag evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("selected","A little more room to think"))
        self.hold_mail_over(402,mail_row_y(1),85,399)
        self.mcp.batch(check("mail_drag.count",1),check("mail_drag.target","Archive"),check("mail_drag.valid",True),
                       shot("drag-single-archive-hover"),{"type":"mouse_up"},check("total",119),
                       check("selected","A little more room to think"),check("mail_pending",1),
                       check("action_toast.label","Archived 1 message"),shot("drag-archive-saving"),
                       click(1340,874),check("total",120),{**check("mail_pending",0),"timeout_ms":5000},
                       check("mail_rows.1.subject","Your weekly workspace digest"),shot("drag-archive-restored"))

    def test_drag_group_review_cancel_and_mixed_account_trash(self):
        self.mcp.batch(click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,mail_row_y(0)),click(274,mail_row_y(2)),check("mail_selection.count",2),check("mail_selection.pending",False))
        self.hold_mail_over(402,mail_row_y(0),85,399)
        self.mcp.batch(check("mail_drag.count",2),check("mail_drag.valid",True),shot("drag-group-archive-hover"),
                       {"type":"mouse_up"},check("dialog","BulkReview"),check("bulk.review_count",2),
                       check("total",120),shot("drag-group-review"),key("n"),check("dialog",None),
                       check("mail_selection.count",2),check("mail_rows.0.unread",True),check("mail_rows.2.unread",True))
        self.hold_mail_over(402,mail_row_y(0),85,438)
        self.mcp.batch(check("mail_drag.target","Trash"),{"type":"mouse_up"},check("dialog","BulkReview"),
                       check("bulk.review_count",2),shot("drag-group-trash-review"),key("y"),
                       check("total",118),check("bulk.jobs.0.completed",2),shot("drag-group-trash-complete"))

    def test_drag_escape_outside_and_same_folder_preserve_selection(self):
        self.mcp.batch(click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,mail_row_y(0)),click(274,mail_row_y(1)),check("mail_selection.count",2),check("mail_selection.pending",False))
        self.hold_mail_over(402,mail_row_y(0),85,399)
        self.mcp.batch(key("Escape"),check("mail_drag.active",False),check("mail_selection.count",2),
                       {"type":"mouse_up"},check("total",120),check("dialog",None))
        self.hold_mail_over(402,mail_row_y(0),402,255)
        self.mcp.batch({"type":"click","x":402,"y":mail_row_y(0),"button":3},check("mail_drag.active",False),
                       check("context_menu",None),{"type":"mouse_up"},check("mail_selection.count",2))
        self.hold_mail_over(402,mail_row_y(0),800,500)
        self.mcp.batch(check("mail_drag.target",None),{"type":"mouse_up"},check("mail_selection.count",2),check("total",120))
        self.hold_mail_over(402,mail_row_y(0),85,278)
        self.mcp.batch(check("mail_drag.target","INBOX"),check("mail_drag.valid",False),
                       check("mail_drag.reason","already","contains"),shot("drag-already-in-inbox"),
                       {"type":"mouse_up"},check("notice","already","contains"),check("dialog",None),
                       check("total",120),check("mail_selection.count",2),check("mail_pending",0))

    def test_drag_cross_account_preference_rejection_and_enabled_transfer(self):
        self.hold_mail_over(402,mail_row_y(0),95,673)
        self.mcp.batch(check("mail_drag.account","preview-personal"),check("mail_drag.valid",False),
                       check("mail_drag.reason","Preferences","contains"),shot("drag-cross-account-disabled"),
                       {"type":"mouse_up"},check("total",120),check("mail_pending",0),check("notice","Preferences","contains"),
                       key("ctrl+comma"),check("tab","Preferences"),wait(80),click(286,773),
                       check("cross_account_moves",True),key("ctrl+1"),check("tab","Mail"),wait(80))
        self.hold_mail_over(402,mail_row_y(0),95,673)
        self.mcp.batch(check("mail_drag.valid",True),shot("drag-cross-account-enabled"),{"type":"mouse_up"},
                       check("total",119),check("mail_pending",0),click(95,673),check("folder","Projects"),
                       check("selected","A little more room to think"),check("mail_rows.0.account_id","preview-personal"),
                       shot("drag-cross-account-destination"))

    def test_drag_hover_expands_accounts_and_unified_inbox(self):
        self.mcp.batch(click(85,536),check("collapsed_accounts","preview-work","contains"),wait(80))
        self.hold_mail_over(402,mail_row_y(0),85,536)
        self.mcp.batch(check("collapsed_accounts",[]),shot("drag-account-expanded"),
                       {"type":"hover","x":85,"y":575},check("mail_drag.target","Projects"),
                       check("mail_drag.account","preview-work"),check("mail_drag.valid",True),
                       {"type":"mouse_up"},check("total",119),check("mail_pending",0),
                       click(85,576),check("folder","Projects"),check("selected","A little more room to think"))
        self.hold_mail_over(402,mail_row_y(0),85,278)
        self.mcp.batch(check("inbox_expanded",True),check("mail_drag.target","INBOX"),
                       check("mail_drag.valid",True),shot("drag-unified-expanded"),{"type":"mouse_up"},
                       check("total",0),check("mail_pending",0),click(85,278),check("folder","INBOX"),check("total",120))

    def test_drag_failure_rolls_back_and_keeps_other_navigation_usable(self):
        self.mcp.call("desktop.start",mail_actions="fail")
        self.hold_mail_over(402,mail_row_y(1),85,399)
        self.mcp.batch({"type":"mouse_up"},check("total",119),check("mail_pending",1),
                       check("action_toast.label","Archived 1 message"),
                       key("ctrl+comma"),check("tab","Preferences"),shot("drag-failure-preferences-usable"),
                       {**check("mail_pending",0),"timeout_ms":5000},check("notice","Open History","contains"),
                       key("ctrl+1"),check("tab","Mail"),check("total",120),
                       check("mail_rows.1.subject","Your weekly workspace digest"),shot("drag-failure-restored"))

    def test_drag_pop3_rejects_cross_account_but_allows_local_folder_moves(self):
        self.mcp.call("desktop.start",pop3_account=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(286,773),
                       check("cross_account_moves",True),key("ctrl+1"),check("tab","Mail"),wait(80))
        self.hold_mail_over(402,mail_row_y(0),95,673)
        self.mcp.batch(check("mail_drag.valid",False),check("mail_drag.reason","IMAP","contains"),
                       shot("drag-pop3-cross-account-rejected"),{"type":"mouse_up"},check("total",120),check("mail_pending",0))
        self.hold_mail_over(402,mail_row_y(2),95,673)
        self.mcp.batch(check("mail_drag.valid",True),shot("drag-pop3-local-folder"),{"type":"mouse_up"},
                       check("total",119),check("mail_pending",0),click(95,673),check("folder","Projects"),
                       check("selected","Coffee next Thursday?"),shot("drag-pop3-local-moved"))

    def test_drag_compact_dark_and_large_interface_scale(self):
        self.mcp.call("desktop.start",mail_actions="slow")
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(690,366),check("dark",True),
                       key("ctrl+1"),check("tab","Mail"),{"type":"resize","width":900,"height":640},
                       check("window_size",[900,640]),wait(120))
        self.hold_mail_over(370,mail_row_y(0),85,399)
        self.mcp.batch(check("mail_drag.valid",True),shot("drag-compact-dark-hover"),{"type":"mouse_up"},
                       check("total",119),check("mail_pending",1),click(800,594),check("total",120),
                       {**check("mail_pending",0),"timeout_ms":5000},{"type":"resize","width":1440,"height":920},
                       check("window_size",[1440,920]),key("ctrl+comma"),check("tab","Preferences"),wait(120),click(1145,623),wait(80),click(1140,509),
                       check("interface_scale",120),check("preferences_saved",True),key("ctrl+1"),check("tab","Mail"),wait(120))
        self.hold_mail_over(480,295,102,478)
        self.mcp.batch(check("mail_drag.target","Archive"),check("mail_drag.valid",True),shot("drag-large-scale-hover"),
                       {"type":"mouse_up"},check("total",119),{**check("mail_pending",0),"timeout_ms":5000},shot("drag-large-scale-moved"))

    def test_drag_can_scroll_to_a_folder_while_holding_the_message(self):
        result = self.mcp.call("desktop.start",width=900,height=640,long_folders=True)
        directory = Path(result["artifacts"])
        print(f"Scrolled drag rendering evidence: {directory}", flush=True)
        self.hold_mail_over(370,mail_row_y(0),110,470)
        self.mcp.batch({"type":"scroll","amount":4},wait(120),shot("drag-scrolled-folder-list"),
                       {"type":"hover","x":85,"y":335},check("mail_drag.target","家族のカレンダーと旅行の計画と写真"),
                       check("mail_drag.valid",True),shot("drag-unicode-folder-hover"))
        # A previous label sat above the Activity footer. Its shadow must be
        # erased when the pointer moves, without needing a full-window repaint.
        pixels = subprocess.check_output(["convert",str(directory / "drag-unicode-folder-hover.webp"),
                                          "-crop","48x8+130+524","+repage","-colorspace","Gray","-depth","8","gray:-"])
        self.assertLessEqual(max(pixels)-min(pixels),16,"Moving the drag label left a shadow trail")
        self.mcp.batch({"type":"mouse_up"},
                       check("total",119),check("mail_pending",0),click(85,335),
                       check("folder","家族のカレンダーと旅行の計画と写真"),check("total",2),shot("drag-unicode-folder-moved"))

    def test_drag_selection_across_pages_moves_the_entire_reviewed_group(self):
        self.mcp.batch(click(402,mail_row_y(0)),key("ctrl+a"),check("mail_selection.count",120),
                       check("mail_selection.pending",False),click(583,884),check("offset",50),
                       check("mail_selection.pending",False),wait(80))
        self.hold_mail_over(402,mail_row_y(0),85,399)
        self.mcp.batch(check("mail_drag.count",120),check("mail_drag.valid",True),shot("drag-all-pages-hover"),
                       {"type":"mouse_up"},check("dialog","BulkReview"),check("bulk.review_count",120),
                       shot("drag-all-pages-review"),key("Return"),check("total",0))
        self.wait_for_group_archive(120)
        self.mcp.batch(click(85,399),check("folder","Archive"),check("total",120),shot("drag-all-pages-archived"))

    def archive_two_for_recovery(self):
        self.mcp.batch(click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,218),click(274,270),check("mail_selection.count",2),
                       check("mail_selection.pending",False),key("Delete"),check("dialog","BulkReview"),
                       key("Return"),check("dialog",None),check("bulk.jobs.0.running",1))

    def test_close_during_held_readonly_sync_commits_read_on_leave(self):
        started = self.mcp.call("desktop.start", persistent=True, held_account_sync=True)
        print(f"Close during held sync: {started['artifacts']}", flush=True)
        self.mcp.batch(check("account_sync_waiting", True), click(350,230),
                       check("reader_text_ready", True), check("mail_rows.0.unread", True),
                       shot("close-while-readonly-sync-is-held"))
        message = self.mcp.call("desktop.state")["selected_id"]
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT COALESCE(e.unread,m.unread) FROM messages m LEFT JOIN bulk_effects e ON e.id=m.id WHERE m.id=?", (message,)).fetchone(), (0,))
            saved = cache.execute("SELECT i.status FROM bulk_items i JOIN bulk_jobs j ON j.id=i.job WHERE i.id=? AND json_extract(j.action,'$.Flags.unread')=0", (message,)).fetchall()
            self.assertTrue(saved, "Read-on-leave must be durably admitted before close")
            self.assertTrue(all(status in ("queued", "done", "repair") for (status,) in saved), saved)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("mail_rows.0.id", message), check("mail_rows.0.unread", False),
                       shot("closed-read-projection-survives-restart"))

    def test_flag_completes_beside_held_readonly_sync_without_interrupting_it(self):
        started = self.mcp.call("desktop.start", held_account_sync=True)
        print(f"Interactive flag beside held sync: {started['artifacts']}", flush=True)
        # The held provider keeps its download; the flag lands on its own.
        self.mcp.batch(check("account_sync_waiting", True), check("mail_rows.0.starred",True),
                       click(570,215), check("mail_rows.0.starred",False), check("mail_pending",0),
                       check("account_sync_waiting",True), wait(500), check("account_sync_waiting",True),
                       check("mail_rows.0.starred",False), shot("flag-beside-held-readonly-sync"))

    def test_failed_flag_beside_held_sync_restores_state_and_accepts_retry(self):
        started = self.mcp.call("desktop.start", held_account_sync=True, mail_actions="fail")
        print(f"Failed flag beside held sync: {started['artifacts']}", flush=True)
        self.mcp.batch(check("account_sync_waiting", True), check("mail_rows.0.starred",True),
                       click(570,215), check("mail_rows.0.starred",False), check("mail_pending",1),
                       check("mail_pending",0), check("account_sync_waiting",True),
                       check("mail_rows.0.starred",True), check("notice","Open History","contains"),
                       shot("held-sync-write-failure"), click(570,215),
                       check("mail_rows.0.starred",False), check("mail_pending",1),
                       check("mail_pending",0), check("mail_rows.0.starred",True),
                       check("account_sync_waiting",True), check("notice","Open History","contains"),
                       shot("held-sync-retry-failure"))

    def open_color_preferences(self, compact=False):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(650 if compact else 1150,88), key("ctrl+a"), type_text("palette"),
                       check("settings_matches", ["Colors"]), click(450,289), check("settings_group", "Colors"))

    def test_palette_native_light_edit_validation_and_restart(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Palette light evidence: {started['artifacts']}", flush=True)
        self.open_color_preferences()
        self.mcp.batch(check("palettes.light.primary", "#7356BD"), shot("palette-light-before-edit"),
                       click(1100,436), key("ctrl+a"), type_text("#notrgb"),
                       check("palette_editor.error", "Use six hex digits, for example #7356BD."),
                       click(1120,779), check("palettes.light.primary", "#7356BD"), shot("palette-invalid"),
                       click(385,491), check("palette_editor.draft.light.primary", "#007F73"),
                       click(1120,779), check("saved_palettes.light.primary", "#007F73"), check("saved_toast", True),
                       click(600,436), shot("palette-role-picker"), click(450,600),
                       check("palette_editor.role", "Background"), click(1100,436), key("ctrl+a"), type_text("#EFF6F2"),
                       check("palette_editor.draft.light.background", "#EFF6F2"), check("palettes.light.background", "#F7F7F9"),
                       click(1120,779), check("saved_palettes.light.background", "#EFF6F2"), shot("palette-applied-light"),
                       key("ctrl+1"), check("tab", "Mail"), shot("palette-custom-inbox"),
                       {"type":"restart"}, check("palettes.light.primary", "#007F73"), check("palettes.light.background", "#EFF6F2"),
                       check("palettes.dark.primary", "#7356BD"))
        self.open_color_preferences()
        self.mcp.batch(check("palette_editor.role", "Primary · buttons"), shot("palette-light-restarted"))

    def test_palette_native_dark_compact_reset_and_undo(self):
        started = self.mcp.call("desktop.start", persistent=True, width=900, height=640)
        print(f"Palette dark evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563,366), check("dark", True))
        self.open_color_preferences(compact=True)
        self.mcp.batch(click(442,382), check("palette_editor.dark", True), shot("palette-compact-dark"),
                       click(365,491), check("palette_editor.draft.dark.primary", "#007F73"),
                       {"type":"hover","x":720,"y":530}, {"type":"scroll","amount":20}, shot("palette-compact-actions"),
                       click(552,570), check("saved_palettes.dark.primary", "#007F73"), check("saved_palettes.light.primary", "#7356BD"),
                       check("preferences_saved", True), shot("palette-dark-applied"), {"type":"restart"}, check("dark", True),
                       check("palettes.dark.primary", "#007F73"))
        self.open_color_preferences(compact=True)
        self.mcp.batch(click(442,382), check("palette_editor.dark", True),
                       {"type":"hover","x":720,"y":530}, {"type":"scroll","amount":20},
                       click(310,570), check("palette_editor.draft.dark.primary", "#7356BD"),
                       click(432,570), check("palette_editor.draft", None), check("palettes.dark.primary", "#007F73"),
                       click(310,570), click(552,570), check("saved_palettes.dark.primary", "#7356BD"),
                       shot("palette-dark-reset"), {"type":"restart"}, check("dark", True), check("palettes.dark.primary", "#7356BD"))

    def test_palette_native_save_and_navigation_while_provider_is_held(self):
        started = self.mcp.call("desktop.start", held_account_sync=True)
        print(f"Palette held-provider evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("account_sync_waiting", True))
        self.open_color_preferences()
        self.mcp.batch(click(343,491), check("palette_editor.draft.light.primary", "#2563EB"),
                       click(1120,779), check("saved_palettes.light.primary", "#2563EB"),
                       check("preferences_saved", True), check("account_sync_waiting", True), shot("palette-save-during-sync"),
                       key("ctrl+2"), check("tab", "Calendar"), shot("palette-calendar-during-sync"),
                       key("ctrl+1"), check("tab", "Mail"), check("account_sync_waiting", True))

    def test_palette_native_header_save_applies_staged_colors_and_rejects_invalid_input(self):
        self.open_color_preferences()
        self.mcp.batch(click(1100,436), key("ctrl+a"), type_text("#007F73"),
                       check("palette_editor.draft.light.primary", "#007F73"),
                       click(1350,88), check("saved_palettes.light.primary", "#007F73"), check("saved_toast", True),
                       check("palette_editor.draft", None), shot("palette-header-saved"),
                       click(1100,436), key("ctrl+a"), type_text("#bad-input"), click(1350,88),
                       check("notice", "Use six hex digits", "contains"), check("saved_toast", False), check("saved_palettes.light.primary", "#007F73"),
                       shot("palette-header-invalid"))
        # Recover through the actual color control and the same global save button.
        self.mcp.batch(click(1100,436), key("ctrl+a"), type_text("#2563EB"), click(1350,88),
                       check("saved_palettes.light.primary", "#2563EB"), check("notice", None), shot("palette-header-recovered"))

    def test_palette_native_low_contrast_warning_keeps_reset_readable(self):
        self.open_color_preferences()
        self.mcp.batch(click(600,436), click(450,682), check("palette_editor.role", "Text"),
                       click(1100,436), key("ctrl+a"), type_text("#FFFFFF"),
                       check("palette_editor.draft.light.text", "#FFFFFF"), shot("palette-low-contrast-preview"),
                       click(1120,779), check("saved_palettes.light.text", "#FFFFFF"), shot("palette-low-contrast-reset-visible"),
                       click(330,779), check("palette_editor.draft.light.text", "#292830"), click(1120,779),
                       check("saved_palettes.light.text", "#292830"), shot("palette-low-contrast-restored"))

    def open_tray_preferences(self, compact=False):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(650 if compact else 1150,88), type_text("system tray"), check("settings_matches", ["System tray"]),
                       click(450,289), check("settings_group", "System tray"))

    def disable_close_to_tray(self, compact=False):
        """Close to tray is on by default; the temporary saving tray needs it off."""
        self.open_tray_preferences(compact)
        self.mcp.batch(check("tray.enabled", True), click(288,342), check("tray.saved_enabled", False),
                       key("ctrl+1"), check("tab", "Mail"))

    def test_gnome_launcher_restores_one_owner_and_retains_draft(self):
        require_gnome_x11_session(self)
        from gnome_activation import run
        self.mcp.call("desktop.stop")
        run(ROOT / "target/test-ui/shep")

    def test_gnome_background_arrival_details_private_and_muted(self):
        require_gnome_x11_session(self)
        from gnome_notifications import run
        self.mcp.call("desktop.stop")
        for mode in ("details", "private", "muted"):
            run(ROOT / "target/test-ui/shep", mode=mode)

    def test_tray_native_light_icon_matches_launcher_in_both_host_themes(self):
        started = self.mcp.call("desktop.start", tray="available")
        print(f"Tray icon evidence: {started['artifacts']}", flush=True)
        self.assertIn("so.shep.Shep", started["window_class"])
        self.mcp.batch(check("tray.available", True), check("tray_host.icon_name", "so.shep.Shep-tray"),
                       check("tray_host.icon_themed", True), check("tray_host.dark", False),
                       check("tray_host.icon_sizes", [16,18,20,22,24,32,36,40,44,48,64]))
        self.mcp.batch(check("tray.enabled", True), {"type":"close_request"},
                       check("tray.visible", False), {"type":"tray_menu"}, key("Escape"),
                       {"type":"wait","ms":150}, shot("light-dog-tray-light"),
                       {"type":"tray_theme"}, check("tray_host.dark",True),
                       {"type":"wait","ms":150}, shot("light-dog-tray-dark"),
                       {"type":"tray_menu"}, key("Down"), key("Return"),
                       check("tray.visible",True), {"type":"focus_app"}, shot("transparent-logo-restored"))

    def test_tray_native_hide_restore_quit_and_saved_preference(self):
        started = self.mcp.call("desktop.start", tray="available", persistent=True)
        self.mcp.batch(check("tray.available", True))
        self.open_tray_preferences()
        self.mcp.batch(check("tray.enabled", True), check("tray.saved_enabled", True), shot("tray-preferences-light"),
                       key("ctrl+1"), check("tab", "Mail"), {"type":"close_request"},
                       check("tray.visible", False), check("close_pending", False), shot("tray-hidden"),
                       {"type":"tray_menu"}, check("tray_host.entries.0.label", "Open Shep"),
                       check("tray_host.entries.1.label", "Quit Shep"), shot("tray-native-menu"),
                       key("Down"), key("Return"), check("tray.visible", True), {"type":"focus_app"},
                       check("tab", "Mail"), shot("tray-restored"),
                       {"type":"tray_menu"}, key("End"), key("Return"), {"type":"wait_exit"})
        restarted = self.mcp.call("desktop.restart")
        self.assertNotEqual(started["pid"], restarted["pid"])
        self.mcp.batch(check("tray.enabled", True), check("tray.available", True))
        # An explicit off is kept across restart, and closing then quits.
        self.open_tray_preferences()
        report = self.mcp.batch(click(288,342), check("tray.saved_enabled", False), shot("tray-preferences-off-light"),
                                {"type":"close_request"}, {"type":"wait_exit"})
        self.assertEqual(report["actions"][-1]["result"]["returncode"], 0)
        again = self.mcp.call("desktop.restart")
        self.assertNotEqual(restarted["pid"], again["pid"])
        self.mcp.batch(check("tray.available", True), check("tray.enabled", False), check("tray.saved_enabled", False))

    def hide_to_tray(self):
        self.mcp.batch(check("tray.available", True), check("tray.enabled", True),
                       {"type": "close_request"}, check("tray.visible", False), check("close_pending", False))

    def test_activation_native_same_build_launch_restores_hidden_owner(self):
        started = self.mcp.call("desktop.start", tray="available", persistent=True)
        print(f"Same-build launch evidence: {started['artifacts']}", flush=True)
        self.hide_to_tray()
        second = self.mcp.call("desktop.launch_second")
        self.assertEqual(second["outcome"], "exited", second)
        self.assertEqual(second["returncode"], 0)
        self.assertTrue(second["owner_running"])
        self.mcp.batch(check("tray.visible", True), check("tray.exiting", False), {"type": "focus_app"},
                       check("total", 120), shot("same-build-launch-restored-owner"))
        self.assertEqual(self.mcp.call("desktop.state")["pid"], started["pid"])

    def test_activation_native_newer_build_restarts_hidden_owner_and_takes_over(self):
        started = self.mcp.call("desktop.start", tray="available", persistent=True)
        print(f"Newer build over hidden owner evidence: {started['artifacts']}", flush=True)
        self.hide_to_tray()
        self.mcp.batch(shot("stale-owner-hidden-before-launch"))
        second = self.mcp.call("desktop.launch_second", identity="2")
        self.assertEqual(second["outcome"], "took_over", second)
        self.assertEqual(second["previous_process"], {"pid": started["pid"], "returncode": 0})
        self.assertNotEqual(second["pid"], started["pid"])
        self.mcp.batch(check("ready", True), check("tray.visible", True), check("tray.available", True),
                       check("total", 120), shot("stale-owner-replaced-by-newer-build"))
        self.assertEqual(self.mcp.call("desktop.state")["pid"], second["pid"])
        # The replacement serves later launches of its own build as before.
        again = self.mcp.call("desktop.launch_second", identity="2")
        self.assertEqual(again["outcome"], "exited", again)
        self.assertEqual(again["returncode"], 0)
        self.mcp.batch(check("tray.visible", True), check("tray.exiting", False))

    def test_activation_native_newer_build_restarts_visible_owner(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Newer build over visible owner evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(click(400, mail_row_y(0)), check("selected", None, "ne"), shot("visible-owner-before-launch"))
        second = self.mcp.call("desktop.launch_second", identity="3")
        self.assertEqual(second["outcome"], "took_over", second)
        self.assertEqual(second["previous_process"]["returncode"], 0)
        self.mcp.batch(check("ready", True), check("total", 120), shot("visible-owner-replaced"))

    def test_activation_native_owner_ignoring_restart_shows_plain_notice(self):
        started = self.mcp.call("desktop.start", activation="hold-restart")
        print(f"Ignored restart notice evidence: {started['artifacts']}", flush=True)
        before = time.monotonic()
        second = self.mcp.call("desktop.launch_second", identity="2")
        self.assertEqual(second["outcome"], "notice", second)
        self.assertTrue(second["owner_running"])
        self.assertLess(time.monotonic() - before, 12, "the notice follows a short bound")
        self.assertTrue(Path(second["screenshot"]).is_file())
        closed = self.mcp.call("desktop.close_second")
        self.assertEqual(closed["returncode"], 0)
        self.assertTrue(closed["owner_running"])
        self.mcp.batch(check("ready", True), check("tray.exiting", False), check("close_pending", False),
                       check("total", 120), shot("owner-kept-after-ignored-restart"))
        self.assertEqual(self.mcp.call("desktop.state")["pid"], started["pid"])

    def test_activation_native_owner_from_before_identities_shows_notice_at_once(self):
        started = self.mcp.call("desktop.start", activation="legacy")
        print(f"Pre-identity owner notice evidence: {started['artifacts']}", flush=True)
        before = time.monotonic()
        second = self.mcp.call("desktop.launch_second")
        self.assertEqual(second["outcome"], "notice", second)
        self.assertLess(time.monotonic() - before, 5, "no restart request is worth waiting for")
        closed = self.mcp.call("desktop.close_second")
        self.assertEqual(closed["returncode"], 0)
        self.assertTrue(closed["owner_running"])
        self.mcp.batch(check("ready", True), check("tray.exiting", False))

    def test_tray_native_compact_dark_layout_and_background_arrival(self):
        self.mcp.call("desktop.start", tray="available", width=900, height=640, background_sync=True)
        self.mcp.batch(check("tray.available", True), key("ctrl+comma"), check("tab", "Preferences"),
                       click(563,366), check("dark", True))
        self.open_tray_preferences(compact=True)
        self.mcp.batch(check("tray.saved_enabled", True), shot("tray-preferences-dark-compact"),
                       {"type":"close_request"}, check("tray.visible", False), check("close_pending", False),
                       check("total", 121), check("notifications.sent", 1), check("tray.visible", False),
                       {"type":"tray_menu"}, key("Down"), key("Return"), check("tray.visible", True),
                       {"type":"focus_app"}, key("ctrl+1"), check("tab", "Mail"),
                       check("window_size", [900,640]), check("dark", True), shot("tray-background-arrival-dark"))

    def test_tray_native_missing_host_and_host_loss_keep_app_accessible(self):
        self.mcp.call("desktop.start", tray="missing")
        self.open_tray_preferences()
        self.mcp.batch(check("tray.available", False), check("tray.saved_enabled", True),
                       shot("tray-missing-host"), {"type":"tray_host_start"},
                       {**check("tray.available", True), "timeout_ms":5000},
                       {"type":"close_request"}, check("tray.visible", False),
                       {"type":"tray_host_stop"}, check("tray.available", False), check("tray.visible", True),
                       {"type":"focus_app"}, check("notice", "reopened", "contains"), shot("tray-host-loss-reopened"))
        # With no tray host the default still leaves a way out: close quits.
        report = self.mcp.batch({"type":"close_request"}, {"type":"wait_exit"})
        self.assertEqual(report["actions"][-1]["result"]["returncode"], 0)

    def test_tray_native_attachment_picker_stays_accessible_then_save_hides_and_recovers(self):
        started = self.mcp.call("desktop.start", tray="available", mail_actions="fail")
        fixture = Path(started["artifacts"]) / "tray attachment.txt"
        fixture.write_text("Fixture bytes to retain through a failed save")
        self.disable_close_to_tray()
        self.mcp.batch(check("tray.available", True), key("c"), check("composer.visible", True),
                       check("focused_input", "to"), click(850,279), type_text("Keep my attachment draft"), click(750,633), check("draft_io", True),
                       {"type":"close_request"}, check("close_pending", True), check("tray.visible", True),
                       {"type":"choose_file", "path":str(fixture)}, check("tray.visible", False),
                       check("tray.temporary", True), check("tray_host.notifications.0.title", "Shep is finishing your changes"),
                       check("notice", "Choose the attachment again", "contains"), check("tray.visible", True),
                       check("close_pending", False), {"type":"focus_app"},
                       check("compose_fields.subject", "Keep my attachment draft"), shot("tray-attachment-failure-reopened"))

    def test_tray_native_ordinary_hide_reopens_when_pending_send_fails(self):
        for quit_after_hiding in (False, True):
            with self.subTest(quit_after_hiding=quit_after_hiding):
                started = self.mcp.call("desktop.start", tray="available", mail_actions="slow")
                print(f"Ordinary tray failure ({quit_after_hiding}): {started['artifacts']}", flush=True)
                self.mcp.batch(check("tray.available", True), check("tray.saved_enabled", True), key("r"),
                               check("focused_input", "compose-body"), type_text("Keep this hidden reply after failure."))
                draft = self.mcp.call("desktop.state")["composer"]["id"]
                self.mcp.batch(click(675,564), check("busy", "send:"+draft, "contains"),
                               {"type":"close_request"}, check("tray.visible", False),
                               check("tray.temporary", False), check("close_pending", False))
                if quit_after_hiding:
                    self.mcp.batch({"type":"tray_menu"}, key("End"), key("Return"), check("close_pending", True))
                self.mcp.batch(check("notice", "Sending is disabled in preview", "contains"),
                               check("tray.visible", True), check("close_pending", False),
                               {"type":"focus_app"}, check("editor", "Keep this hidden reply", "contains"),
                               shot("tray-ordinary-hide-write-failure"))

    def test_tray_native_background_sync_failure_does_not_reopen_pending_send(self):
        started = self.mcp.call("desktop.start", tray="available", background_sync=True,
                                sync_failure_once=True, mail_actions="slow")
        print(f"Tray sync and send overlap: {started['artifacts']}", flush=True)
        self.mcp.batch(check("tray.available", True), key("r"),
                       check("focused_input", "compose-body"),
                       type_text("Keep this fictional reply while checking mail."))
        draft = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(675, 564), check("busy", "send:" + draft, "contains"),
                       {"type": "close_request"}, check("tray.visible", False),
                       check("tray.temporary", False), check("background_sync", True),
                       {**check("background_sync_failures", 1), "timeout_ms": 5000},
                       check("tray.visible", False), check("notice", None),
                       shot("tray-hidden-after-sync-failure"),
                       check("notice", "Sending is disabled in preview", "contains"),
                       check("tray.visible", True), check("editor", "Keep this fictional reply", "contains"),
                       wait(200),
                       shot("tray-write-failure-recovered"))

    def test_tray_native_automatic_backup_failure_stays_hidden_until_opened(self):
        # The engine's own timer starts the backup after the window is hidden;
        # its lost acknowledgment is journaled, so the tray must not reopen.
        for compact in (False, True):
            with self.subTest(compact=compact):
                started = self.mcp.call("desktop.start", tray="available", backup_run="automatic",
                                        **({"width": 900, "height": 640} if compact else {}))
                directory = Path(started["artifacts"])
                print(f"Automatic backup failure while hidden ({'compact dark' if compact else 'light'}): {directory}", flush=True)
                self.mcp.batch(check("tray.available", True), check("tray.saved_enabled", True))
                if compact:
                    self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366),
                                   check("dark", True), key("ctrl+1"), check("tab", "Mail"))
                self.mcp.batch({"type": "close_request"}, check("tray.visible", False),
                               check("tray.temporary", False), check("close_pending", False))
                # The backup key names the harness-owned folder, so poll the
                # observation for it rather than an exact wait_for value.
                deadline = time.monotonic() + 5
                while True:
                    busy = self.mcp.call("desktop.state")["busy"]
                    if any(k.startswith("backup:") and k.endswith('/second")') for k in busy):
                        break
                    self.assertLess(time.monotonic(), deadline, f"the automatic backup runs while hidden: {busy}")
                    time.sleep(0.1)
                # Home archive may already have reported its own success; the
                # held second copy's failure must not have been shown yet.
                notice = self.mcp.call("desktop.state")["notice"]
                self.assertTrue(notice is None or "acknowledgment was lost" not in notice, notice)
                self.mcp.batch(wait(2000), wait(2000),
                               {**check("notice", "acknowledgment was lost", "contains"), "timeout_ms": 5000},
                               wait(500), check("tray.visible", False), check("close_pending", False),
                               shot("tray-hidden-after-automatic-backup-failure"),
                               {"type": "tray_menu"}, key("Down"), key("Return"),
                               check("tray.visible", True), {"type": "focus_app"},
                               check("notice", "acknowledgment was lost", "contains"),
                               wait(200), shot("tray-opened-shows-automatic-backup-failure"))

    def test_tray_native_temporary_saving_notifies_and_failure_reopens_draft(self):
        self.mcp.call("desktop.start", tray="available", mail_actions="slow")
        self.disable_close_to_tray()
        self.mcp.batch(check("tray.available", True), key("r"), check("focused_input", "compose-body"),
                       type_text("Keep this reply when sending fails."))
        draft = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(675,564), check("busy", "send:"+draft, "contains"),
                       {"type":"close_request"}, check("tray.temporary", True), check("tray.visible", False),
                       check("tray_host.notifications.0.title", "Shep is finishing your changes"), shot("tray-temporary-saving"),
                       check("notice", "Sending is disabled in preview", "contains"), check("tray.visible", True),
                       check("tray.temporary", False), check("close_pending", False),
                       {"type":"focus_app"}, check("editor", "Keep this reply", "contains"), shot("tray-save-failure-reopened"))

    def test_tray_native_temporary_saving_quits_after_durable_receipt(self):
        started = self.mcp.call("desktop.start", tray="available", persistent=True, mail_actions="slow")
        self.mcp.batch(check("tray.available", True))
        self.disable_close_to_tray()
        self.archive_two_for_recovery()
        self.mcp.batch({"type":"close_request"}, check("tray.temporary", True), check("tray.visible", False),
                       check("tray_host.notifications.0.title", "Shep is finishing your changes"),
                       shot("tray-receipt-saving"), {"type":"wait_exit"})
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT status FROM bulk_items ORDER BY position").fetchall(), [("done",),("queued",)])

    def test_tray_native_open_while_saving_cancels_quit(self):
        self.mcp.call("desktop.start", tray="available", mail_actions="slow")
        self.disable_close_to_tray()
        self.mcp.batch(check("tray.available", True), key("r"), check("focused_input", "compose-body"),
                       type_text("Continue working after reopening."))
        draft = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(675,564), check("busy", "send:"+draft, "contains"),
                       {"type":"close_request"}, check("tray.temporary", True),
                       {"type":"tray_menu"}, key("Down"), key("Return"), check("tray.visible", True),
                       {"type":"focus_app"}, check("close_pending", False), check("tray.temporary", False),
                       check("notice", "Sending is disabled in preview", "contains"),
                       check("tray.visible", True), check("editor", "Continue working", "contains"), shot("tray-open-cancels-quit"))

    def test_tray_native_open_cancels_queued_notice_and_next_close_waits_for_delivery(self):
        started = self.mcp.call("desktop.start", tray="available", backup_run="held", notification_delivery="slow")
        print(f"Queued notification cancellation: {started['artifacts']}", flush=True)
        self.mcp.batch(check("tray.available", True))
        self.disable_close_to_tray()
        self.start_backup_all()
        self.open_notification_preferences()
        self.mcp.batch(click(350,499), check("notifications.testing", True), wait(200),
                       {"type":"close_request"}, check("tray.temporary", True),
                       {"type":"tray_menu"}, key("Down"), key("Return"),
                       check("tray.visible", True), check("close_pending", False),
                       {"type":"focus_app"}, {"type":"close_request"},
                       check("tray.temporary", True), check("tray.visible", False),
                       check("notifications.sent", 1),
                       check("tray_host.notifications.0.title", "Shep is finishing your changes"),
                       check("close_pending", True), check("tray.visible", False),
                       shot("tray-queued-notice-fresh-close"),
                       {"type":"tray_menu"}, key("Down"), key("Return"),
                       check("tray.visible", True), check("close_pending", False))
        state = self.mcp.call("desktop.state")
        self.assertEqual(len(state["tray_host"]["notifications"]), 1, "Cancelled close must not notify")

    def start_backup_all(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"), check("backup_run.1.status", "Uploading"))

    def test_tray_native_close_during_slow_backup_upload_notifies_then_exits_when_saved(self):
        started = self.mcp.call("desktop.start", tray="available", backup_run="ready")
        directory = Path(started["artifacts"])
        print(f"Close during slow backup upload: {directory}", flush=True)
        self.mcp.batch(check("tray.available", True))
        self.disable_close_to_tray()
        self.start_backup_all()
        report = self.mcp.batch({"type": "close_request"}, check("close_pending", True),
                                check("tray.temporary", True), check("tray.visible", False),
                                check("tray_host.notifications.0.title", "Shep is finishing your changes"),
                                check("tray_host.notifications.0.body", "Quit Shep", "contains"),
                                shot("tray-backup-upload-saving"), {"type": "wait_exit"})
        self.assertEqual(report["actions"][-1]["result"]["returncode"], 0)
        self.assertEqual(len(list((directory / "backup-targets" / "first").glob("*.shepbackup"))), 1)
        self.assertEqual(len(list((directory / "backup-targets" / "second").glob("*.shepbackup"))), 1)
        with sqlite3.connect(f"file:{directory / 'backup-uploads.sqlite'}?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 0)

    def test_tray_native_quit_leaves_held_backup_upload_journaled_and_process_exits(self):
        started = self.mcp.call("desktop.start", tray="available", backup_run="held")
        directory = Path(started["artifacts"])
        print(f"Quit during held backup upload: {directory}", flush=True)
        self.mcp.batch(check("tray.available", True))
        self.disable_close_to_tray()
        self.start_backup_all()
        # The stalled transfer never acknowledges: the first close waits in the
        # tray with a notice, and the tray menu's Quit leaves at once because the
        # reserved copy is journaled. wait_exit bounds the actual process exit.
        report = self.mcp.batch({"type": "close_request"}, check("close_pending", True),
                                check("tray.temporary", True), check("tray.visible", False),
                                check("tray_host.notifications.0.title", "Shep is finishing your changes"),
                                shot("tray-held-upload-saving"), {"type": "wait", "ms": 1500},
                                check("close_pending", True), check("tray.exiting", False),
                                {"type": "tray_menu"}, key("End"), key("Return"), {"type": "wait_exit"})
        self.assertEqual(report["actions"][-1]["result"]["returncode"], 0)
        self.assertEqual(len(list((directory / "backup-targets" / "first").glob("*.shepbackup"))), 1)
        self.assertEqual(list((directory / "backup-targets" / "second").glob("*.shepbackup")), [])
        with sqlite3.connect(f"file:{directory / 'backup-uploads.sqlite'}?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 1)
        restarted = self.mcp.call("desktop.restart")
        self.assertNotEqual(started["pid"], restarted["pid"])
        self.mcp.batch(check("ready", True), key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), shot("held-upload-retained-after-restart"))
        with sqlite3.connect(f"file:{directory / 'backup-uploads.sqlite'}?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 1)

    def test_tray_native_repeated_quit_with_pending_send_shows_reason_and_keeps_reply(self):
        for compact in (False, True):
            started = self.mcp.call("desktop.start", tray="available", mail_actions="slow",
                                    **({"width": 900, "height": 640} if compact else {}))
            print(f"Repeated Quit during pending send ({'compact dark' if compact else 'light'}): {started['artifacts']}", flush=True)
            self.mcp.batch(check("tray.available", True))
            if compact:
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                               key("ctrl+1"), check("tab", "Mail"))
            self.disable_close_to_tray(compact)
            self.mcp.batch(key("r"), check("focused_input", "compose-body"), type_text("Keep this reply through a repeated Quit."))
            draft = self.mcp.call("desktop.state")["composer"]["id"]
            # A send is not journaled until the server answers, so Quit cannot
            # abandon it: the window returns with the reason and close intent stays.
            self.mcp.batch(click(581, 563) if compact else click(675, 564), check("busy", "send:"+draft, "contains"),
                           {"type": "close_request"}, check("tray.temporary", True), check("tray.visible", False),
                           {"type": "tray_menu"}, key("End"), key("Return"), check("tray.visible", True),
                           check("close_pending", True), check("tray.temporary", False),
                           check("notice", "Shep will quit as soon as this is saved", "contains"),
                           {"type": "focus_app"}, shot("tray-repeated-quit-reason-dark-compact" if compact else "tray-repeated-quit-reason-light"),
                           check("notice", "Sending is disabled in preview", "contains"), check("close_pending", False),
                           check("tray.exiting", False), check("editor", "Keep this reply", "contains"))

    def test_tray_native_quit_during_held_readonly_sync_exits_and_keeps_cache(self):
        started = self.mcp.call("desktop.start", tray="available", persistent=True, held_account_sync=True)
        directory = Path(started["artifacts"])
        print(f"Quit during held read-only sync: {directory}", flush=True)
        self.mcp.batch(check("tray.available", True), check("account_sync_waiting", True))
        report = self.mcp.batch(check("tray.saved_enabled", True), {"type": "close_request"}, check("tray.visible", False), check("close_pending", False),
                                check("account_sync_waiting", True), shot("tray-hidden-during-held-sync"),
                                {"type": "tray_menu"}, key("End"), key("Return"), {"type": "wait_exit"})
        self.assertEqual(report["actions"][-1]["result"]["returncode"], 0)
        with sqlite3.connect(f"file:{directory / 'fixture.sqlite'}?mode=ro", uri=True) as cache:
            before = cache.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertGreater(before, 0)
        restarted = self.mcp.call("desktop.restart")
        self.assertNotEqual(started["pid"], restarted["pid"])
        self.mcp.batch(check("ready", True), check("total", before), check("tray.saved_enabled", True))

    def test_close_during_send_failure_reopens_work_without_losing_the_reply(self):
        started = self.mcp.call("desktop.start", persistent=True, mail_actions="slow")
        print(f"Close during rejected send: {started['artifacts']}", flush=True)
        self.mcp.batch(check("reader_text_ready",True), key("r"), check("composer.visible",True), check("focused_input","compose-body"),
                       type_text("Preserve this reply after failed delivery."))
        draft = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(675,564), check("busy","send:"+draft,"contains"),
                       {"type":"close_request"}, check("close_pending",True),
                       shot("close-waits-for-send"),
                       check("notice","Sending is disabled in preview","contains"),
                       check("close_pending",False), check("editor","Preserve this reply","contains"),
                       shot("close-cancelled-after-send-failure"),
                       click(350,330), check("composer.visible",False), click(350,230),
                       check("composer.id",draft), check("editor","Preserve this reply","contains"))
        restarted = self.mcp.call("desktop.restart")
        self.assertNotEqual(started["pid"], restarted["pid"])
        self.mcp.batch(check("reader_text_ready",True), key("r"), check("composer.id",draft),
                       check("editor","Preserve this reply","contains"), shot("failed-send-reply-after-restart"))

    def test_close_with_all_provider_slots_held_preserves_unstarted_group(self):
        started = self.mcp.call("desktop.start", persistent=True, held_provider_slots=True)
        print(f"Close with occupied provider capacity: {started['artifacts']}", flush=True)
        self.mcp.batch(click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       click(274,218), click(274,322), check("mail_selection.count",2),
                       check("mail_selection.pending",False), key("Delete"), check("dialog","BulkReview"),
                       key("Return"), check("dialog",None), check("bulk.jobs.0.remaining",2),
                       check("bulk.jobs.0.running",0), shot("provider-capacity-before-close"))
        closed = self.mcp.call("desktop.close")
        self.assertEqual(closed["returncode"], 0)
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT status FROM bulk_items ORDER BY position").fetchall(), [("queued",),("queued",)])
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder='Archive'").fetchone()[0], 0)

    def test_bulk_graceful_close_preserves_current_receipt_and_resumes_queued_mail(self):
        started=self.mcp.call("desktop.start",persistent=True,mail_actions="slow")
        print(f"Graceful group restart evidence: {started['artifacts']}",flush=True)
        self.archive_two_for_recovery()
        closed=self.mcp.call("desktop.close")
        self.assertEqual(closed["returncode"],0)
        # Read-only inspection while the owned app is closed proves its close
        # handler saved one receipt and left the other queued for the next process.
        database=Path(started["artifacts"])/"fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro",uri=True) as cache:
            self.assertEqual(cache.execute("SELECT status FROM bulk_items ORDER BY position").fetchall(),[("done",),("queued",)])
            self.assertEqual(cache.execute("SELECT count(*) FROM messages WHERE folder='Archive'").fetchone()[0],1)
        restarted=self.mcp.call("desktop.restart")
        self.assertNotEqual(started["pid"],restarted["pid"])
        self.mcp.batch({**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.completed",2),check("bulk.jobs.0.uncertain",0),check("total",118),
                       click(1330,36),check("dialog","BulkHistory"),wait(80),click(700,490),
                       check("bulk.items.1.status","done"),shot("bulk-graceful-restart-receipts"))

    def test_bulk_crash_restart_keeps_unconfirmed_results_for_review(self):
        started=self.mcp.call("desktop.start",persistent=True,mail_actions="slow")
        print(f"Crash group restart evidence: {started['artifacts']}",flush=True)
        self.archive_two_for_recovery()
        self.mcp.batch({"type":"restart","crash":True},
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       # The unconfirmed archive keeps looking archived until it is reviewed.
                       check("bulk.jobs.0.uncertain",1),check("bulk.jobs.0.completed",1),check("total",118),
                       click(1330,36),check("dialog","BulkHistory"),wait(80),click(700,490),
                       check("bulk.items.0.status","uncertain"),check("bulk.items.1.status","done"),
                       shot("bulk-crash-unconfirmed-review"),click(550,480),check("bulk.resolving",None,"ne"),
                       shot("bulk-resolution-confirmation"),key("n"),check("bulk.resolving",None),
                       check("bulk.jobs.0.uncertain",1),wait(80),click(550,480),check("bulk.resolving",None,"ne"),
                       key("Escape"),check("bulk.resolving",None),check("dialog","BulkHistory"),
                       wait(80),click(550,480),check("bulk.resolving",None,"ne"),key("y"),
                       check("bulk.jobs.0.uncertain",0),check("bulk.jobs.0.cancelled",1),check("total",119),
                       check("bulk.items.0.status","cancelled"),shot("bulk-accepted-current-state"),
                       {"type":"restart"},check("bulk.jobs.0.cancelled",1),check("bulk.jobs.0.uncertain",0),
                       click(1330,36),check("dialog","BulkHistory"),wait(80),click(700,490),
                       check("bulk.items.1.status","done"),wait(80),click(560,440),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},check("bulk.jobs.0.restored",1),
                       check("bulk.jobs.0.cancelled",1),check("total",120),shot("bulk-review-retains-other-undo"))

    def test_bulk_flag_receipt_repair_without_provider_capacity(self):
        started = self.mcp.call("desktop.start", bulk_history="flag-repair",
                                held_provider_slots=True, persistent=True)
        print(f"Flag receipt repair evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("bulk.jobs.0.id", "flag-repair-fixture"),
                       check("starred", False),
                       click(1330, 36), check("dialog", "BulkHistory"),
                       wait(80), click(700, 490),
                       check("bulk.selected_job", "flag-repair-fixture"),
                       check("bulk.items.0.status", "repair"), wait(80),
                       shot("bulk-flag-cache-repair-paused"),
                       {"type": "restart"},
                       check("bulk.jobs.0.paused", True),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       wait(80), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"),
                       click(1330, 36), check("dialog", "BulkHistory"),
                       wait(80), click(700, 490),
                       check("bulk.items.0.status", "repair"), wait(80),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       shot("bulk-flag-cache-repair-compact-dark"),
                       {"type": "resize", "width": 1440, "height": 920}, wait(150),
                       click(640, 486), check("bulk.jobs.0.completed", 1),
                       check("bulk.jobs.0.remaining", 0),
                       check("starred", False),
                       check("bulk.items.0.status", "done"), wait(80),
                       shot("bulk-flag-cache-repair-completed"))

    def test_bulk_history_header_icon_mouse_escape_and_compact_dark(self):
        started = self.mcp.call("desktop.start", bulk_history=True)
        print(f"History icon evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("bulk.jobs.0.id", "paused-fixture"),
                       {"type": "hover", "x": 1348, "y": 36}, wait(500),
                       shot("history-header-icon-light-tooltip"),
                       click(1348, 36), check("dialog", "BulkHistory"),
                       key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       wait(80), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       {"type": "hover", "x": 808, "y": 36}, wait(500),
                       shot("history-header-icon-compact-dark-tooltip"),
                       click(808, 36), check("dialog", "BulkHistory"),
                       shot("history-header-icon-compact-dark-open"))

    def test_bulk_history_retry_undo_after_restart(self):
        started=self.mcp.call("desktop.start",persistent=True,mail_actions="slow",undo_failure_once=True)
        print(f"History Undo restart evidence: {started['artifacts']}",flush=True)
        self.archive_two_for_recovery()
        self.mcp.batch({**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},check("bulk.jobs.0.completed",2),
                       click(1330,36),check("dialog","BulkHistory"),wait(80),click(700,490),
                       check("bulk.items.1.status","done"),wait(80),click(560,440),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",1),check("bulk.jobs.0.restored",1),
                       shot("bulk-history-undo-failure"),{"type":"restart"},
                       click(1330,36),check("dialog","BulkHistory"),check("bulk.jobs.0.failed",1),
                       wait(80),click(700,490),check("bulk.items.0.status","failed"),
                       wait(80),shot("bulk-history-retry-after-restart"),click(560,440),
                       check("bulk.jobs.0.failed",0),{**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.restored",2),check("total",120),shot("bulk-history-retry-complete"))

    def test_bulk_parallel_account_undo_fails_once_and_retries_its_receipt(self):
        started = self.mcp.call("desktop.start", persistent=True, mail_actions="slow",
                                undo_failure_once=True)
        print(f"Parallel group Undo evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(click(584,164), check("mail_selection.mode",True),
                       check("mail_selection.drawn",True), click(274,218), click(274,322),
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       key("Delete"), check("dialog","BulkReview"), key("Return"),
                       check("dialog",None), check("bulk.jobs.0.running",2),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.completed",2), click(1340,874),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",1), check("bulk.jobs.0.restored",1),
                       check("bulk.jobs.0.uncertain",0), shot("parallel-undo-one-failure"),
                       {"type":"restart"}, check("bulk.jobs.0.failed",1),
                       click(1330,36), check("dialog","BulkHistory"), wait(80),
                       click(700,490), wait(80), click(560,440),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",0), check("bulk.jobs.0.restored",2),
                       check("bulk.jobs.0.uncertain",0), check("total",120),
                       shot("parallel-undo-retry-complete"))

    def test_bulk_history_continue_and_job_pages(self):
        started=self.mcp.call("desktop.start",bulk_history=True)
        print(f"History pagination evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("bulk.jobs.0.id","paused-fixture"),click(1330,36),check("dialog","BulkHistory"),
                       check("bulk.history_jobs.0","paused-fixture"),check("bulk.jobs.0.paused",True),
                       wait(80),shot("bulk-history-many-groups"),click(700,165),
                       check("bulk.selected_job","paused-fixture"),check("bulk.items.1.status","queued"),
                       wait(80),shot("bulk-history-paused-group"),click(640,440),
                       check("bulk.jobs.0.paused",False),check("bulk.jobs.0.remaining",0),
                       check("bulk.jobs.0.completed",2),shot("bulk-history-continued-group"),click(490,440),
                       check("bulk.selected_job",None),check("bulk.history_loading",False))
        self.scroll_history_to_end()
        self.mcp.batch(shot("bulk-history-before-older"),click(950,840),check("bulk.jobs_offset",20),
                       check("bulk.history_jobs.0","history-05"),check("bulk.history_loading",False),
                       shot("bulk-history-older-groups"),click(490,735),check("bulk.jobs_offset",0),
                       check("bulk.history_jobs.0","paused-fixture"),check("bulk.history_loading",False),
                       shot("bulk-history-newer-groups"))

    def scroll_history_to_end(self):
        self.mcp.batch({"type":"hover","x":960,"y":760},
                       {"type":"scroll","amount":30},{"type":"scroll","amount":30},
                       {"type":"scroll","amount":30},wait(100))

    def test_bulk_history_message_pages_return_to_the_first_row(self):
        started=self.mcp.call("desktop.start",bulk_history=True)
        print(f"History receipt pages evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("bulk.jobs.0.id","paused-fixture"),click(1330,36),check("dialog","BulkHistory"),
                       check("bulk.history_jobs.1","paged-fixture"),wait(80),click(700,242),
                       check("bulk.selected_job","paged-fixture"),check("bulk.items.49.position",49),
                       shot("bulk-receipts-first-page"))
        self.scroll_history_to_end()
        self.mcp.batch(click(950,840),check("bulk.items_after",49),check("bulk.items.0.position",50),
                       check("bulk.items.49.position",99),wait(80),shot("bulk-receipts-second-page"))
        self.scroll_history_to_end()
        self.mcp.batch(click(950,840),check("bulk.items_after",99),check("bulk.items.0.position",100),
                       check("bulk.items.19.position",119),wait(80),shot("bulk-receipts-last-page"))
        self.scroll_history_to_end()
        self.mcp.batch(click(510,840),check("bulk.items_after",None),check("bulk.items.0.position",0),
                       wait(80),shot("bulk-receipts-returned-to-first"))

    def test_bulk_crash_resolution_mouse_in_compact_dark(self):
        started=self.mcp.call("desktop.start",persistent=True,mail_actions="slow")
        print(f"Compact group resolution evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(690,366),
                       check("dark",True),check("preferences_saved",True),key("ctrl+1"),check("tab","Mail"),wait(80))
        self.archive_two_for_recovery()
        self.mcp.batch({"type":"restart","crash":True},check("dark",True),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},check("bulk.jobs.0.uncertain",1),
                       click(1330,36),check("dialog","BulkHistory"),wait(80),click(700,490),
                       check("bulk.items.0.status","uncertain"),{"type":"resize","width":900,"height":640},
                       wait(120),shot("bulk-resolution-dark-compact"),click(280,340),
                       check("bulk.resolving",None,"ne"),wait(80),shot("bulk-confirmation-dark-compact"),
                       click(640,417),check("bulk.jobs.0.uncertain",0),check("bulk.jobs.0.cancelled",1),
                       check("total",119),shot("bulk-resolution-mouse-complete"))

    def test_formatted_reader_and_preferences_survive_graceful_restart(self):
        started=self.mcp.call("desktop.start",persistent=True,html_mail=True)
        print(f"Formatted restart evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("html_view_current",True),key("ctrl+comma"),check("tab","Preferences"),
                       wait(80),click(690,366),check("dark",True),check("preferences_saved",True),
                       key("ctrl+1"),check("tab","Mail"),check("html_view_current",True),
                       shot("formatted-before-close"),{"type":"restart"},check("dark",True),
                       check("selected","Styled sign-in sample"),check("html_view_current",True),
                       shot("formatted-after-restart"))

    def test_empty_inbox_survives_graceful_restart_and_retains_archived_mail(self):
        started=self.mcp.call("desktop.start",persistent=True)
        print(f"Empty Inbox restart evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(click(390,245),key("ctrl+a"),check("mail_selection.count",120),
                       check("mail_selection.pending",False),key("Delete"),check("dialog","BulkReview"),
                       check("bulk.review_count",120),key("Return"),check("total",0))
        self.wait_for_group_archive(120)
        self.mcp.batch({"type":"restart"},check("page_loaded",True),check("total",0),check("selected",None),
                       shot("empty-inbox-after-restart"),click(82,399),check("folder","Archive"),check("total",120),
                       check("mail_rows.0.subject","A little more room to think"),shot("archived-mail-after-restart"))

    def toggle_html_quotes(self, hidden):
        # Bounds are in parent content coordinates; reset its scroll before use.
        self.mcp.batch({"type":"hover","x":1050,"y":500}, {"type":"scroll","amount":-30},
                       check("html_view_current", True), wait(80))
        x, y, _, height = self.mcp.call("desktop.state")["html_body_bounds"]
        self.mcp.batch(click(int(x+65), int(y+height+34)),
                       check("html_quotes_hidden", hidden), check("html_view_current", True))

    def test_recent_image_heavy_mail_keeps_final_pixels_during_slow_renderer_reopen(self):
        result = self.mcp.call("desktop.start", html_mail=True, html_delay_ms=1200)
        print(f"Visited HTML evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(85,355), check("selected","Dispatch update"), check("html_view_current",True),
                       click(1115,376), check("images_allowed",True), check("html_rendered_images",12),
                       check("html_view_current",True), wait(100), shot("visited-dispatch"),
                       click(400,mail_row_y(1)), check("selected","Delivery update"), check("html_view_current",True))
        if not self.mcp.call("desktop.state")["images_allowed"]:
            self.mcp.batch(click(1115,376),check("images_allowed",True))
        self.mcp.batch(check("html_rendered_images",12),check("html_view_current",True),wait(100),shot("visited-delivery"))
        for index in range(4):
            before = self.mcp.call("desktop.state")["html_cache_hits"]
            self.mcp.batch(click(400,mail_row_y(index % 2)),
                           {**check("html_cache_hits",before+1,"gte"),"timeout_ms":700},
                           {"type":"assert","path":"html_rendered_images","op":"eq","value":12},
                           check("html_view_current",True),shot(f"visited-images-reopen-{index}"))
        self.mcp.batch(check("html_cache_bytes",33554432,"lte"),click(850,500),key("ctrl+a"),
                       check("html_selected_text","Fictional workshop supplies","contains"),
                       key("ctrl+f"),check("focused_input","find-message"),type_text("Quantity"),check("find_count",12))

    def assert_letter_column_pixels(self, directory, name):
        from PIL import Image
        state = self.mcp.call("desktop.state")
        x,y,width,_ = state["html_body_bounds"]
        capture = Image.open(Path(directory)/(name+".webp")).convert("RGB")
        ink = [px for py in range(int(y+16),int(y+40))
               for px in range(int(x),int(x+width))
               if max(capture.getpixel((px,py))) < 100]
        self.assertTrue(ink,"Expected visible letter text below its top padding")
        expected = x + max(0,(width-48*state["reader_size"])/2) + 20
        self.assertAlmostEqual(min(ink),expected,delta=4)

    def test_reader_standard_word_selection_and_copyable_titles(self):
        for dark in (False, True):
            started = self.mcp.call("desktop.start", reading_mail=True)
            print(f"Standard reader selection evidence: {started['artifacts']}", flush=True)
            if dark:
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                               click(690,366), check("dark", True), key("ctrl+1"), check("tab", "Mail"))
            self.mcp.batch(double_click(400,mail_row_y(1)), check("selected", "Reading style HTML letter"),
                           check("full_reader", True), check("html_view_current", True), check("reader_title_ready", True),
                           double_click(80,175), check("reader_selected_title", "Reading"),
                           key("ctrl+a"), check("reader_selected_title", "Reading style HTML letter"),
                           shot(f"title-native-selection-full-{dark}"),
                           key("ctrl+c"), key("ctrl+f"), check("focused_input", "find-message"),
                           key("ctrl+v"), check("find_query", "Reading style HTML letter"),
                           key("Escape"), check("find_open", False))
            state = self.mcp.call("desktop.state")
            x, y, width, _ = state["html_body_bounds"]
            left = round(x + max(0, (width - 48 * state["reader_size"]) / 2) + 20)
            top = round(y + 28)
            self.mcp.batch(double_click(left+20,top), check("html_selected_text", "Column"),
                           shot(f"html-native-word-{dark}"), key("ctrl+c"), key("ctrl+f"),
                           check("focused_input", "find-message"), key("ctrl+a"), key("ctrl+v"),
                           check("find_query", "Column"), key("Escape"), check("find_open", False),
                           {"type":"resize", "width":900, "height":640}, check("html_view_current", True),
                           double_click(80,151), check("reader_selected_title", "Reading"),
                           key("ctrl+a"), check("reader_selected_title", "Reading style HTML letter"),
                           shot(f"title-native-selection-compact-{dark}"))

    def test_reading_columns_plain_html_selection_find_and_resize(self):
        started=self.mcp.call("desktop.start",reading_mail=True)
        print(f"Reading column evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("selected","Reading style plain letter"),check("reader_text_ready",True),
                       double_click(400,mail_row_y(0)),check("full_reader",True),wait(120),shot("plain-letter-full"),
                       click(500,410),key("ctrl+a"),check("reader_selected_text","Column marker","contains"),
                       key("ctrl+f"),check("focused_input","find-message"),key("ctrl+a"),type_text("selectable"),check("find_count",1),
                       key("Escape"),check("find_open",False),key("Escape"),check("full_reader",False),
                       double_click(400,mail_row_y(1)),check("selected","Reading style HTML letter"),check("full_reader",True),
                       check("html_view_current",True),wait(120),shot("html-letter-full"))
        self.assert_letter_column_pixels(started["artifacts"],"html-letter-full")
        state=self.mcp.call("desktop.state")
        x,y,width,_=state["html_body_bounds"]
        self.mcp.batch(click(int(x+width/2),int(y+30)),key("ctrl+a"),
                       check("html_selected_text","Column marker","contains"),
                       key("ctrl+f"),check("focused_input","find-message"),key("ctrl+a"),type_text("selectable"),check("find_count",1),
                       key("Escape"),check("find_open",False),
                       {"type":"resize","width":900,"height":640},check("html_view_current",True),wait(150),shot("html-letter-compact"))
        self.assert_letter_column_pixels(started["artifacts"],"html-letter-compact")
        self.mcp.batch(key("Escape"),check("full_reader",False),click(400,mail_row_y(0)),
                       check("selected","Reading style plain letter"),check("reader_text_ready",True),shot("plain-letter-compact"))

    def test_conversation_surfaces_follow_each_message_background_without_losing_scroll(self):
        from PIL import Image
        for dark in (False,True):
            started=self.mcp.call("desktop.start",reading_mail=True)
            print(f"Conversation surface evidence: {started['artifacts']}",flush=True)
            if dark:
                self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),click(690,366),
                               check("dark",True),key("ctrl+1"),check("tab","Mail"))
            self.mcp.batch(click(400,mail_row_y(2)),check("conversation_total",2),check("html_view_current",True),
                           check("html_background",[255,255,255,255]),wait(120),shot(f"conversation-white-{dark}"))
            state=self.mcp.call("desktop.state")
            x,y,_,height=state["html_body_visible"]
            capture=Image.open(Path(started["artifacts"])/f"conversation-white-{dark}.webp").convert("RGB")
            self.assertTrue(all(v>=247 for v in capture.getpixel((int(x-8),int(y+min(25,height/2))))))
            self.mcp.batch(click(1322,258),check("conversation_collapsed",True),
                           click(800,344),check("loaded_message_id","preview-work:Archive:reading-2"),
                           check("html_background",[23,42,58,255]),check("html_view_current",True),wait(120),shot(f"conversation-navy-{dark}"))
            state=self.mcp.call("desktop.state")
            x,y,_,height=state["html_body_visible"]
            capture=Image.open(Path(started["artifacts"])/f"conversation-navy-{dark}.webp").convert("RGB")
            pixel=capture.getpixel((int(x-8),int(y+min(25,height/2))))
            self.assertTrue(all(abs(a-b)<=6 for a,b in zip(pixel,(23,42,58))),pixel)
            for _ in range(2):
                self.mcp.batch(click(800,258),check("loaded_message_id","preview-work:INBOX:reading-3"),
                               check("html_background",[255,255,255,255]),check("html_view_current",True),
                               click(1322,258),check("conversation_collapsed",True),
                               click(800,344),check("loaded_message_id","preview-work:Archive:reading-2"),
                               check("html_background",[23,42,58,255]),check("html_view_current",True))
            before=self.mcp.call("desktop.state")["conversation_scroll"]
            self.mcp.batch(key("ctrl+r"),check("refreshing",True),check("refreshing",False),
                           check("conversation_scroll",before),check("html_view_current",True),
                           {"type":"resize","width":900,"height":640},check("html_view_current",True),wait(150),shot(f"conversation-surface-compact-{dark}"))

    def test_html_background_matches_document_surround_in_both_themes(self):
        from PIL import Image
        for dark in (False, True):
            result = self.mcp.call("desktop.start", html_mail=True)
            if dark:
                self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),click(690,366),check("dark",True),
                               key("ctrl+1"),check("tab","Mail"))
            self.mcp.batch(click(85,355),check("selected","Dispatch update"),check("html_view_current",True),
                           check("html_background",[255,255,255,255]),wait(100),shot(f"html-white-surround-{dark}"))
            state = self.mcp.call("desktop.state")
            x,y,w,h = state["html_body_visible"]
            capture = Image.open(Path(result["artifacts"])/f"html-white-surround-{dark}.webp").convert("RGB")
            pixel = capture.getpixel((int(x-20),int(y+30)))
            self.assertTrue(all(v >= 247 for v in pixel),pixel)
            self.mcp.batch(click(85,282),check("folder","INBOX"),check("html_view_current",True),
                           check("html_background",[16,16,16,255]),wait(100),shot(f"html-dark-document-{dark}"))

    def test_html_transparent_newsletter_gets_readable_paper_in_both_themes(self):
        from PIL import Image
        for dark in (False, True):
            result = self.mcp.call("desktop.start", html_mail=True)
            print(f"Transparent newsletter evidence ({'dark' if dark else 'light'}): {result['artifacts']}", flush=True)
            if dark:
                self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),click(690,366),check("dark",True),
                               key("ctrl+1"),check("tab","Mail"))
            self.mcp.batch(click(85,477),check("selected","Confirm your fictional lesson"),check("html_view_current",True),
                           check("html_background",[255,255,255,255]),wait(100),shot(f"html-transparent-paper-{dark}"))
            state = self.mcp.call("desktop.state")
            x,y,w,h = state["html_body_visible"]
            capture = Image.open(Path(result["artifacts"])/f"html-transparent-paper-{dark}.webp").convert("RGB")
            surround = capture.getpixel((int(x-20),int(y+30)))
            self.assertTrue(all(v >= 247 for v in surround), surround)
            # The dark body text must sit on light paper, never on the dark app theme.
            body = capture.crop((int(x), int(y), int(x+w), int(y+h)))
            darkest = min(sum(p)/3 for p in body.getdata())
            lightest = max(sum(p)/3 for p in body.getdata())
            self.assertGreater(lightest - darkest, 150, (darkest, lightest))

    def test_conversation_refresh_preserves_scrolled_position(self):
        self.mcp.call("desktop.start",conversation_mail=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("Long project review"),
                       check("total",25),key("Escape"),check("conversation_total",25),wait(100),
                       check("conversation_offset",0),wait(100),
                       {"type":"hover","x":1050,"y":600},{"type":"scroll","amount":12},
                       check("conversation_scroll",400,"gte"),shot("thread-before-refresh"))
        before = self.mcp.call("desktop.state")["conversation_scroll"]
        self.mcp.batch(key("ctrl+r"),check("busy","sync","contains"),check("busy",[],"eq"),
                       check("conversation_scroll",before),wait(100),shot("thread-after-refresh"))

    def test_sender_copy_icons_and_list_selection_icon(self):
        self.mcp.call("desktop.start",html_mail=True)
        self.mcp.batch(check("html_view_current",True),click(574,155),check("mail_selection.mode",True),
                       shot("square-select-active"),click(574,155),check("mail_selection.mode",False),
                       click(740,243),check("dialog","Sender"),shot("sender-copy-icons"),
                       click(958,490),key("Escape"),check("dialog",None),key("ctrl+k"),
                       check("focused_input","search"),key("ctrl+v"),check("query","support@example.test"),
                       key("ctrl+a"),key("BackSpace"),check("total",124),key("Escape"),
                       check("html_view_current",True),click(740,243),check("dialog","Sender"),
                       click(958,570),key("Escape"),key("ctrl+k"),check("focused_input","search"),
                       key("ctrl+v"),check("query","example.test"),shot("sender-domain-copied"))

    def test_html_loading_keeps_body_origin_stable_with_css_images_and_horizontal_controls(self):
        result = self.mcp.call("desktop.start", html_mail=True, html_delay_ms=1200)
        print(f"HTML layout evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_view_current", True), click(85,398),
                       check("selected", "CSS background report"), check("html_body_bounds", None, "ne"),
                       check("html_ready", False), check("images_allowed", False), shot("html-css-loading"))
        loading = self.mcp.call("desktop.state")
        self.mcp.batch(check("html_view_current",True), check("html_width",1000,"gte"),
                       wait(120), shot("html-css-ready"))
        ready = self.mcp.call("desktop.state")
        self.assertEqual(loading["html_body_bounds"][1], ready["html_body_bounds"][1], "Rendering must not insert controls above the body")
        x, y, width, height = ready["html_body_visible"]
        self.mcp.batch(drag(int(x+100), int(y+height-8), int(x+width-4), int(y+height-8)),
                       check("html_pan",100,"gte"), check("html_view_current",True), wait(100), shot("html-css-panned"),
                       click(int(x+140),int(y+35)), key("Left"), check("html_view_current",True),
                       key("ctrl+f"), check("focused_input","find-message"), type_text("Last report column"),
                       check("find_count",1), check("html_view_current",True))
        pan = self.mcp.call("desktop.state")["html_pan"]
        self.mcp.batch(key("Left"), key("Right"), wait(80), check("html_pan",pan), shot("html-css-find"),
                       key("Escape"), check("find_open",False))

    def test_html_image_arrival_keeps_the_reading_position(self):
        result = self.mcp.call("desktop.start", html_mail=True, image_delay_ms=2000)
        print(f"Image reflow evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(85,440), check("selected","Delayed illustrated report"),
                       check("html_view_current",True), click(1115,376), check("images_allowed",True),
                       check("html_view_current",True), check("html_loaded_images",0),
                       click(850,450), key("Next"), key("Next"), check("html_scroll",500,"gte"),
                       check("html_view_current",True), shot("html-before-image-arrival"))
        before = self.mcp.call("desktop.state")
        self.mcp.batch(check("html_loaded_images",2), check("html_height",before["html_height"]+400,"gte"),
                       check("html_view_current",True), wait(120), shot("html-after-image-arrival"))
        after = self.mcp.call("desktop.state")
        self.assertAlmostEqual(after["html_scroll"]-before["html_scroll"],
                               after["html_height"]-before["html_height"], delta=2.,
                               msg="Images above the viewport must not displace the paragraph being read")

    def test_html_compact_preview_preserves_readable_body_and_all_attachment_controls(self):
        result = self.mcp.call("desktop.start", width=900, height=640)
        print(f"Compact HTML evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab","Preferences"), wait(100), click(563,366), check("dark",True),
                       key("ctrl+1"), check("tab","Mail"), key("ctrl+k"), check("focused_input","search"),
                       type_text("prototype"), check("total",1), key("Escape"), check("html_view_current",True),
                       check("attachment_count",4), wait(120), shot("html-compact-reading-space"))
        state = self.mcp.call("desktop.state")
        self.assertGreaterEqual(state["html_body_visible"][3], min(120.,state["html_body_bounds"][3]))
        self.mcp.batch(key("f"), check("composer.visible", True), check("draft_attachments.3.name",None,"ne"),
                       key("Escape"), check("dialog",None))

    def test_html_image_arrival_keeps_compact_dark_find_and_reading_position(self):
        result = self.mcp.call("desktop.start", width=900, height=640, html_mail=True, image_delay_ms=3000)
        print(f"Compact image reflow evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab","Preferences"), wait(100), click(563,366), check("dark",True),
                       key("ctrl+1"), check("tab","Mail"), click(85,440), check("selected","Delayed illustrated report"),
                       check("html_view_current",True), click(807,296), wait(80), click(800,328), check("images_allowed",True),
                       check("html_view_current",True), key("ctrl+f"), check("focused_input","find-message"),
                       type_text("Reading paragraph 30"), check("find_count",1), check("html_scroll",500,"gte"),
                       check("html_view_current",True), check("html_loaded_images",0), shot("html-dark-before-image-arrival"))
        before = self.mcp.call("desktop.state")
        self.mcp.batch(check("html_loaded_images",2), check("html_height",before["html_height"]+400,"gte"),
                       check("html_view_current",True), check("find_count",1), wait(120), shot("html-dark-after-image-arrival"))
        after = self.mcp.call("desktop.state")
        self.assertAlmostEqual(after["html_scroll"]-before["html_scroll"],400.,delta=2.)
        self.mcp.batch(key("Escape"), check("find_open",False), click(700,450), key("Home"),
                       check("html_scroll",0), check("html_view_current",True), shot("html-images-at-start"))

    def test_html_late_images_do_not_scroll_a_different_message(self):
        result = self.mcp.call("desktop.start", html_mail=True, image_delay_ms=2000)
        print(f"Late image navigation evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(85,440), check("selected","Delayed illustrated report"), check("html_view_current",True),
                       click(1115,376), check("images_allowed",True), check("remote_image_pending",2),
                       click(850,450), key("Next"), check("html_scroll",100,"gte"),
                       click(85,278), check("selected","Styled sign-in sample"), check("html_view_current",True),
                       check("remote_image_pending",0), check("remote_image_cached",2,"gte"),
                       check("html_scroll",0), check("images_allowed",False), check("html_view_current",True),
                       wait(120), shot("html-navigation-after-late-images"))

    def test_html_render_failure_has_a_working_native_retry(self):
        result = self.mcp.call("desktop.start", html_mail=True, html_failure_once=True)
        print(f"HTML recovery evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_error",None,"ne"), wait(100), shot("html-render-failure"),
                       click(733,468), check("html_error",None), check("html_view_current",True),
                       check("selected","Styled sign-in sample"), wait(100), shot("html-render-retried"),
                       click(772,320), check("html_formatted",False), check("reader_text_ready",True),
                       click(685,320), check("html_view_current",True), check("html_error",None))

    def test_refresh_icons_in_mail_calendar_and_compact_dark(self):
        self.mcp.batch(check("reader_text_ready", True), wait(150), shot("refresh-mail-light"),
                       click(1400,36), check("refreshing",True), {"type":"hover","x":1100,"y":35},
                       shot("refresh-mail-light-busy"), key("ctrl+2"), check("tab","Calendar"),
                       wait(120), shot("refresh-calendar-light"), check("busy",[]),
                       key("ctrl+comma"), check("tab","Preferences"), wait(80),
                       click(690,366), check("dark",True), key("ctrl+1"), check("tab","Mail"),
                       {"type":"resize","width":900,"height":640}, wait(150), shot("refresh-mail-dark-compact"),
                       click(852,34), check("refreshing",True), {"type":"hover","x":750,"y":35},
                       shot("refresh-mail-dark-compact-busy"), key("ctrl+2"), check("tab","Calendar"),
                       wait(150), shot("refresh-calendar-dark-compact"), check("busy",[]))

    def assert_refresh_pixels_change(self, directory, first, second, center, changed):
        from PIL import Image, ImageChops
        x,y=center
        region=(x-12,y-12,x+12,y+12)
        before=Image.open(Path(directory)/(first+".webp")).convert("RGB").crop(region)
        after=Image.open(Path(directory)/(second+".webp")).convert("RGB").crop(region)
        difference=ImageChops.difference(before,after)
        count=sum(max(pixel)>24 for pixel in difference.getdata())
        if changed:
            self.assertGreater(count,15,"Manual refresh must visibly rotate, not only change its state")
        else:
            self.assertLessEqual(count,5,"The idle/background refresh icon must remain unchanged")

    def test_refresh_animation_mouse_failure_retry_and_hidden_panels(self):
        for compact in (False,True):
            result=self.mcp.call("desktop.start",sync_failure_once=True,
                                 width=900 if compact else 1440,height=640 if compact else 920)
            print(f"Refresh animation evidence: {result['artifacts']}",flush=True)
            if compact:
                self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),
                               click(563,366),check("dark",True),key("ctrl+1"),check("tab","Mail"))
            x,y=(860,36) if compact else (1400,36)
            self.mcp.batch(check("refresh_animation.running",False),check("refresh_animation.angle",0),
                           shot("refresh-idle"),click(x,y),check("refresh_animation.running",True),
                           {"type":"hover","x":x-150,"y":y},shot("refresh-turn-one"),wait(80),
                           shot("refresh-turn-two"),check("refreshing",True),
                           check("refresh_animation.angle",0.05,"gte"),
                           check("notice","temporarily unavailable","contains"),check("refreshing",False),
                           check("refresh_animation.running",False),check("refresh_animation.angle",0),
                           shot("refresh-stopped-after-failure"))
            self.assert_refresh_pixels_change(result["artifacts"],"refresh-turn-one","refresh-turn-two",(x,y),True)
            self.assert_refresh_pixels_change(result["artifacts"],"refresh-idle","refresh-stopped-after-failure",(x,y),False)
            self.mcp.batch(key("F5"),check("refresh_animation.running",True),
                           click(300 if compact else 400,mail_row_y(1)),check("selected","Your weekly workspace digest"),
                           key("ctrl+2"),check("tab","Calendar"),check("refresh_animation.running",False),
                           check("refreshing",True),key("ctrl+1"),check("tab","Mail"),
                           check("refresh_animation.running",True),check("refreshing",False),
                           check("notice",None),check("refresh_animation.angle",0),shot("refresh-retry-finished"))

    def test_refresh_secondary_remap_clear_and_restart(self):
        result=self.mcp.call("desktop.start",persistent=True)
        print(f"Refresh shortcut evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(check("shortcut_secondary.Sync","F5"),key("F5"),check("refreshing",True),
                       check("refreshing",False),key("ctrl+r"),check("refreshing",True),check("refreshing",False),
                       key("ctrl+comma"),check("tab","Preferences"),click(645,156),
                       check("settings_tab","Shortcuts"),wait(80),shot("refresh-shortcuts-default"),
                       click(1070,710),key("F6"),check("shortcut_secondary.Sync","F6"),
                       check("preferences_saved",True),key("ctrl+1"),check("tab","Mail"),
                       key("F5"),wait(100),check("refreshing",False),key("F6"),check("refreshing",True),
                       check("refreshing",False))
        self.mcp.batch({"type":"restart"},check("shortcut_secondary.Sync","F6"),
                       key("F6"),check("refreshing",True),check("refreshing",False),
                       key("ctrl+comma"),check("tab","Preferences"),click(645,156),
                       check("settings_tab","Shortcuts"),wait(80),click(1157,710),
                       check("shortcut_secondary.Sync",""),check("preferences_saved",True),shot("refresh-secondary-disabled"),
                       {"type":"restart"},check("shortcut_secondary.Sync",""),
                       key("F5"),key("F6"),wait(100),check("refreshing",False),
                       click(1400,36),check("refreshing",True),check("refreshing",False))

    def test_refresh_icons_and_html_at_larger_interface_scale(self):
        result = self.mcp.call("desktop.start", html_mail=True)
        print(f"Scaled refresh evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_view_current",True), key("ctrl+comma"), check("tab","Preferences"),
                       wait(120), click(1145,623), wait(80), shot("interface-scale-menu"),
                       click(1140,509), check("interface_scale",120), check("preferences_saved",True),
                       key("ctrl+1"), check("tab","Mail"), check("html_view_current",True),
                       wait(150), shot("refresh-html-scaled"), click(1392,43), check("refreshing",True),
                       {"type":"hover","x":1000,"y":43}, shot("refresh-scaled-busy"),
                       key("ctrl+2"), check("tab","Calendar"), wait(120), shot("refresh-calendar-scaled"))

    def test_html_prepared_neighbors_rapid_navigation_and_resize(self):
        result = self.mcp.call("desktop.start", html_mail=True)
        print(f"HTML preparation evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_view_current",True))
        state = self.mcp.call("desktop.state")
        second = state["mail_rows"][1]["id"]
        self.mcp.batch(check("html_cache_ids",second,"contains"),
                       click(400,mail_row_y(1)), check("selected","Mislabeled XHTML request"),
                       check("html_cache_hits",state["html_cache_hits"] + 1,"gte"),
                       check("html_view_current",True), wait(120), shot("html-prepared-neighbor"),
                       click(400,mail_row_y(2)), check("selected","Escaped HTML request"),
                       click(400,mail_row_y(3)), check("selected","Long formatted letter"),
                       click(400,mail_row_y(0)), check("selected","Styled sign-in sample"),
                       click(400,mail_row_y(3)),
                       check("selected","Long formatted letter"), check("html_view_current",True),
                       check("html_height",6000,"gte"), wait(100),
                       click(850,440), key("ctrl+a"), check("html_selected_text","Last visible paragraph.","contains"),
                       key("End"), check("html_scroll",5000,"gte"), check("html_view_current",True),
                       wait(120), shot("html-current-bottom"), key("Home"), check("html_scroll",0),
                       drag(616,500,750,500), check("reader_split",.4,"gte"), check("html_view_current",True),
                       wait(120), shot("html-current-narrower"),
                       {"type":"resize","width":900,"height":640}, check("window_size",[900,640]),
                       check("html_view_current",True), wait(120), shot("html-current-compact"),
                       check("html_error",None), check("html_cache_bytes",33554432,"lte"))

    def test_print_formatted_plain_and_long_messages_to_real_browser_pdfs(self):
        require_kiosk_pdf_printing(self)
        result = self.mcp.call("desktop.start", html_mail=True, print_browser="pdf")
        print(f"Print evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_ready", True), wait(150), shot("print-reader-control"),
                       click(797,830), check("print_revision", 1),
                       {"type":"print_output", "text":"Styled sign-in sample", "name":"print-styled"},
                       check("print_pending",False), click(772,320), check("html_formatted",False),
                       key("ctrl+p"), check("print_revision",2),
                       {"type":"print_output", "count":2, "text":"This is the plain text alternative.", "name":"print-plain"},
                       click(400,mail_row_y(3)), check("selected","Long formatted letter"), check("html_ready",True),
                       key("ctrl+p"), check("print_revision",3),
                       {"type":"print_output", "count":3, "text":"Last visible paragraph.", "pages":3, "name":"print-long"},
                       check("print_pending",False), shot("print-returned-to-mail"))

    def test_print_pending_navigation_and_failure_retry_keep_the_original_target(self):
        require_kiosk_pdf_printing(self)
        result = self.mcp.call("desktop.start", html_mail=True, print_browser="pdf", mail_actions="fail")
        print(f"Print evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("html_ready",True), key("ctrl+p"), check("print_pending",True),
                       click(400,mail_row_y(1)), check("selected","Mislabeled XHTML request"),
                       check("print_pending",False), check("notice","Try Print again","contains"),
                       check("html_ready",True), key("ctrl+p"), check("print_pending",True),
                       click(400,mail_row_y(3)), check("selected","Long formatted letter"),
                       {"type":"print_output", "text":"Mislabeled XHTML request", "name":"print-original-target"},
                       check("print_pending",False), check("selected","Long formatted letter"), check("notice","could not be confirmed","contains"))

    def test_print_shortcuts_remap_disable_and_text_input_isolation(self):
        self.mcp.call("desktop.start", print_browser="fail")
        self.mcp.batch(key("ctrl+k"), check("focused_input","search"), key("ctrl+p"), wait(80),
                       check("print_revision",0), key("Escape"), key("ctrl+p"), check("print_revision",1),
                       check("print_pending",False), check("notice","isolated print browser","contains"),
                       click(1400,895), check("notice",None), key("ctrl+comma"), check("tab","Preferences"),
                       click(645,156), check("settings_tab","Shortcuts"), {"type":"hover","x":1110,"y":690},
                       {"type":"scroll","amount":30}, wait(100), click(905,720), key("F6"),
                       check("shortcuts.Print","F6"), click(1070,720), key("alt+p"), check("shortcut_secondary.Print","Alt+P"),
                       check("preferences_saved",True), shot("print-shortcuts"),
                       key("ctrl+1"), check("tab","Mail"), key("ctrl+p"), wait(80), check("print_revision",1),
                       key("F6"), check("print_revision",2), check("print_pending",False),
                       click(1400,895), check("notice",None), key("alt+p"), check("print_revision",3), check("print_pending",False),
                       click(1400,895), check("notice",None), key("ctrl+comma"), check("tab","Preferences"),
                       {"type":"hover","x":1110,"y":690}, {"type":"scroll","amount":30}, wait(100),
                       click(988,720), check("shortcuts.Print",""), click(1157,720), check("shortcut_secondary.Print",""),
                       key("ctrl+1"), check("tab","Mail"), key("F6"), key("alt+p"), wait(80), check("print_revision",3))

    def test_print_cancel_and_compact_dark_attachment_layout(self):
        result = self.mcp.call("desktop.start", print_browser="dialog")
        print(f"Print evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab","Preferences"), wait(80), click(690,366), check("dark",True),
                       key("ctrl+1"), check("tab","Mail"), key("ctrl+k"), check("focused_input","search"),
                       type_text("prototype"), check("total",1), key("Escape"), check("html_ready",True),
                       {"type":"resize","width":900,"height":640}, wait(250), shot("print-compact-dark-controls"),
                       key("ctrl+p"), check("print_revision",1), check("print_pending",False), wait(1000),
                       {"type":"browser_screenshot","name":"print-native-dialog"}, {"type":"cancel_print"},
                       check("total",1), check("dialog",None), shot("print-cancel-return"),
                       key("ctrl+p"), check("print_revision",2), check("print_pending",False), wait(700),
                       {"type":"cancel_print"}, check("notice",None), check("total",1))
        self.assertEqual(list((Path(result["artifacts"])/"printed").glob("*.pdf")), [])

    def test_forward_mouse_preserves_attachments_and_reopens_as_an_independent_draft(self):
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("prototype"),
                       check("total", 1), key("Escape"), check("html_ready", True), wait(100),
                       shot("forward-reader-actions"), click(749,784), check("composer.visible", True),
                       check("draft_forward", True), check("draft_forward_html", True), check("compose_fields.subject", "Fwd: Re: A few thoughts on the prototype"),
                       check("compose_fields.to", ""), check("compose_fields.cc", ""), check("compose_fields.bcc", ""),
                       check("draft_in_reply_to", None), check("draft_attachments.3.name", "review-checklist.txt"),
                       check("editor", "Can you send the updated prototype?", "contains"),
                       check("focused_input", "to"), type_text("reviewer@example.test"), wait(250),
                       shot("forward-composer-files"), key("Escape"), check("dialog", None), check("draft_count", 1),
                       click(98,555), check("composer.visible", True), check("compose_fields.to", "reviewer@example.test"),
                       check("draft_forward", True), check("draft_forward_html", True), check("draft_attachments.3.name", "review-checklist.txt"),
                       shot("forward-reopened"))

    def test_forward_preparation_keeps_navigation_available_and_does_not_replace_newer_edits(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(key("f"), check("forward_pending", True), check("dialog", None),
                       key("f"), click(400,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850,279), type_text("A different draft"),
                       {**check("forward_pending", False), "timeout_ms":5000},
                       check("composer.visible", True), check("compose_fields.subject", "A different draft"),
                       check("draft_forward", False), check("notice", "Forward saved in Drafts.", "contains"),
                       check("draft_count", 2), shot("forward-pending-preserves-editor"),
                       key("Escape"), check("dialog", None), check("draft_count", 2))

    def test_forward_failure_retry_and_compact_dark_layout(self):
        self.mcp.call("desktop.start", mail_actions="fail")
        self.mcp.batch(key("f"), check("forward_pending", True),
                       {**check("forward_pending", False), "timeout_ms":5000}, check("dialog", None),
                       check("draft_count", 0), check("notice", "Try Forward again", "contains"),
                       key("f"), check("forward_pending", True),
                       {**check("composer.visible", True), "timeout_ms":5000}, check("draft_count", 1),
                       check("compose_fields.subject", "Fwd: A little more room to think"), key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(690,366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type":"resize", "width":900, "height":640}, wait(150),
                       {"type":"hover","x":100,"y":400}, {"type":"scroll","amount":1}, wait(120),
                       click(98,435), check("composer.visible", True), check("draft_forward", True),
                       check("compose_fields.to", ""), shot("forward-dark-compact"))

    def test_close_during_forward_failure_keeps_retry_available(self):
        self.mcp.call("desktop.start", mail_actions="fail")
        self.mcp.batch(key("f"), check("forward_pending", True),
                       {"type":"close_request"}, check("close_pending", True),
                       {**check("forward_pending", False), "timeout_ms":5000},
                       check("close_pending", False), check("notice", "Try Forward again", "contains"),
                       check("draft_count", 0), shot("close-forward-failure"),
                       key("f"), check("forward_pending", True),
                       {**check("composer.visible", True), "timeout_ms":5000},
                       check("draft_count", 1), shot("close-forward-retried"))

    def test_close_during_attachment_failure_keeps_draft_and_retry_available(self):
        result = self.mcp.call("desktop.start", mail_actions="fail")
        fixture = Path(result["artifacts"]) / "close attachment.txt"
        fixture.write_text("Owned attachment for close failure recovery")
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850,279), type_text("Keep attachment draft"),
                       click(750,633), {"type":"choose_file", "path":str(fixture)},
                       check("draft_io", True), {"type":"close_request"}, check("close_pending", True),
                       {**check("draft_io", False), "timeout_ms":5000},
                       check("close_pending", False), check("notice", "Choose the attachment again", "contains"),
                       check("compose_fields.subject", "Keep attachment draft"), shot("close-attachment-failure"),
                       click(750,633), {"type":"choose_file", "path":str(fixture)},
                       check("draft_io", False), check("draft_attachments.0.name", fixture.name),
                       shot("close-attachment-retried"))

    def test_close_during_discard_failure_keeps_review_and_draft(self):
        self.mcp.call("desktop.start", discard_failure_once=True)
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850,279), type_text("Keep failed discard"), check("draft_count", 1),
                       click(820,633), check("dialog", "DiscardDraft"), key("y"),
                       check("discard_pending", True), {"type":"close_request"}, check("close_pending", True),
                       {**check("discard_pending", False), "timeout_ms":5000},
                       check("close_pending", False), check("dialog", "DiscardDraft"),
                       check("notice", "Preview storage failure", "contains"),
                       check("draft_count", 1), shot("close-discard-failure"), key("n"),
                       check("composer.visible", True), check("compose_fields.subject", "Keep failed discard"),
                       click(820,633), check("dialog", "DiscardDraft"), key("y"),
                       check("draft_count", 0), check("dialog", None), shot("close-discard-retried"))

    def test_forward_targets_the_expanded_message_in_a_conversation(self):
        self.mcp.call("desktop.start", conversation_mail=True)
        self.mcp.batch(check("conversation_total",3), check("loaded_message_id","preview-work:INBOX:launch-2"),
                       wait(100), click(1322,258), check("conversation_collapsed",True),
                       click(800,344), check("loaded_message_id","preview-work:Sent:launch-1"),
                       check("selected_id","preview-work:INBOX:launch-2"), check("attachment_count",1),
                       key("f"), check("composer.visible", True), check("compose_fields.subject","Launch schedule","contains"),
                       check("draft_attachments.0.size",1,"gte"), check("compose_fields.to",""), check("draft_in_reply_to",None),
                       shot("forward-conversation-target"))

    def test_forward_shortcuts_remap_disable_and_text_input_isolation(self):
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("f"), check("dialog", None),
                       key("ctrl+a"), key("BackSpace"), check("total",120), key("Escape"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(645,156), check("settings_tab", "Shortcuts"),
                       {"type":"hover","x":1110,"y":690}, {"type":"scroll","amount":30}, wait(100),
                       click(905,660), key("F4"), check("shortcuts.Forward", "F4"),
                       click(1070,660), key("alt+f"), check("shortcut_secondary.Forward", "Alt+F"), check("preferences_saved",True),
                       key("ctrl+1"), check("tab", "Mail"), key("ctrl+k"), check("focused_input","search"),
                       key("F4"), key("alt+f"), check("dialog",None), check("query", "f"),
                       key("ctrl+a"), key("BackSpace"),
                       check("query",""), check("selected","A little more room to think"), key("Escape"), wait(80),
                       key("F4"), check("composer.visible", True),
                       key("Escape"), check("dialog",None), key("alt+f"), check("composer.visible", True),
                       key("Escape"), check("composer.visible",False), check("draft_count",2), key("ctrl+comma"), check("tab","Preferences"),
                       click(645,156), check("settings_tab","Shortcuts"), {"type":"hover","x":1110,"y":690},
                       {"type":"scroll","amount":30}, wait(100), click(988,660), check("shortcuts.Forward",""),
                       click(1157,660), check("shortcut_secondary.Forward",""), check("preferences_saved",True),
                       key("ctrl+1"), check("tab","Mail"), key("F4"), key("alt+f"), key("f"), check("dialog",None),
                       check("draft_count",2))

    def test_find_formatted_message_navigation_and_keyboard_isolation(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(click(400,mail_row_y(3)), check("selected", "Long formatted letter"), check("html_ready", True),
                       key("ctrl+f"), check("find_open", True), check("focused_input", "find-message"),
                       type_text("Paragraph"), check("find_count", 201), check("find_pending", False),
                       check("find_active", 0), shot("find-html-first"),
                       click(1261,158), check("find_match_case", True), check("find_count", 200),
                       click(1261,158), check("find_match_case", False), check("find_count", 201),
                       click(1344,158), check("find_active", 1), click(1300,158), check("find_active", 0),
                       key("Return"), check("find_active", 1), key("shift+Return"), check("find_active", 0),
                       key("shift+Return"), check("find_active", 200), check("html_scroll", 5000, "gte"),
                       shot("find-html-last"), key("ctrl+d"), check("total", 124),
                       key("Escape"), check("find_open", False), check("full_reader", False),
                       double_click(400,mail_row_y(3)), check("full_reader", True), key("ctrl+f"),
                       check("find_open", True), check("find_count", 201), key("Escape"),
                       check("find_open", False), check("full_reader", True), key("Escape"), check("full_reader", False))

    def test_find_plain_message_and_switching_messages_discards_old_results(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(click(400,mail_row_y(3)), check("selected", "Long formatted letter"), check("html_ready", True),
                       click(770,320), check("html_formatted", False), check("reader_text_ready", True),
                       key("ctrl+f"), check("focused_input", "find-message"), type_text("Paragraph"),
                       check("find_count", 201), check("find_pending", False), check("find_error", None),
                       shot("find-plain-first"), key("shift+Return"), check("find_active", 200),
                       shot("find-plain-last"), click(400,mail_row_y(2)), check("selected", "Escaped HTML request"), check("focused_input", None),
                       check("find_count", 0), check("find_pending", False), key("ctrl+f"),
                       check("focused_input", "find-message"), key("ctrl+a"), type_text("Readable content"),
                       check("find_count", 1), check("find_pending", False), shot("find-new-message"),
                       key("ctrl+a"), type_text("[not.*present]"), check("find_count", 0),
                       check("find_pending", False), check("find_error", None), shot("find-no-results"),
                       key("Escape"), check("find_open", False))

    def test_find_wide_message_reveals_match_in_dark_compact_reader(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(690,366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), click(100,575), check("folder", "Projects"),
                       check("selected", "Wide HTML report"), check("html_ready", True),
                       click(828,100), check("find_open", True), check("focused_input", "find-message"),
                       type_text("Right report column"), check("find_count", 1), shot("find-wide-dark"),
                       {"type":"resize","width":900,"height":640}, check("window_size", [900,640]),
                       check("html_pan", 100, "gte"), check("find_count", 1), {"type":"hover","x":230,"y":40}, wait(100), shot("find-wide-dark-compact"),
                       double_click(380,245), check("full_reader", True), check("find_count", 1),
                       shot("find-wide-dark-full"), key("Escape"), check("find_open", False),
                       check("full_reader", True), key("Escape"), check("full_reader", False))

    def test_find_remap_secondary_binding_disable_and_mouse_close(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(645,156), check("settings_tab", "Shortcuts"),
                       {"type":"hover","x":1200,"y":700}, {"type":"scroll","amount":30}, wait(150), shot("find-shortcut-settings"),
                       click(905,600), key("F3"), check("shortcuts.Find", "F3"), check("preferences_saved", True),
                       click(1070,600), key("ctrl+f"), check("shortcut_secondary.Find", "Mod+F"), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), key("F3"), check("find_open", True), check("focused_input", "find-message"),
                       type_text("conversation"), check("find_query", "conversation"), check("find_pending", False),
                       shot("find-remapped-open"), click(1388,158), check("find_open", False),
                       key("ctrl+f"), check("find_open", True), key("Escape"), check("find_open", False),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       {"type":"hover","x":1200,"y":700}, {"type":"scroll","amount":30}, wait(100),
                       click(988,600), check("shortcuts.Find", ""), click(1157,600), check("shortcut_secondary.Find", ""),
                       check("preferences_saved", True), key("ctrl+1"), check("tab", "Mail"),
                       key("F3"), wait(80), check("find_open", False), key("ctrl+f"), wait(80), check("find_open", False))

    def test_find_respects_html_and_plain_quoted_history(self):
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("prototype"), check("total", 1),
                       key("Escape"), check("html_ready", True), check("html_quotes_hidden", True),
                       key("ctrl+f"), check("focused_input", "find-message"), type_text("updated"),
                       check("find_pending", False), check("find_count", 0), key("Escape"), check("find_open", False))
        self.toggle_html_quotes(False)
        self.mcp.batch(key("ctrl+f"), check("focused_input", "find-message"),
                       check("find_count", 1), shot("find-html-quote"), key("Escape"), check("find_open", False))
        self.toggle_html_quotes(True)
        self.mcp.batch(key("ctrl+f"), check("find_open", True), check("focused_input", "find-message"), check("find_pending", False),
                       check("find_count", 0), key("Escape"), check("find_open", False), wait(80),
                       {"type":"hover","x":1050,"y":500}, {"type":"scroll","amount":-30}, wait(100), click(770,320), check("html_formatted", False), check("reader_text_ready", True),
                       key("ctrl+f"), check("find_open", True), check("focused_input", "find-message"), check("find_pending", False), check("find_count", 0), key("Escape"), check("find_open", False), wait(80),
                       click(740,419), check("expanded_replies", [0]), key("ctrl+f"), check("find_count", 1),
                       shot("find-plain-quote"), key("Escape"), check("find_open", False))

    def test_html_styled_message_plain_alternative_and_raw_xhtml(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(check("selected", "Styled sign-in sample"), check("html_ready", True),
                       check("html_error", None), check("html_formatted", True),
                       check("images_allowed", False), wait(200), shot("html-styled-blocked"),
                       click(772, 320), check("html_formatted", False), check("reader_text_ready", True),
                       shot("html-plain-alternative"), click(685, 320), check("html_ready", True),
                       click(400,mail_row_y(1)), check("selected", "Mislabeled XHTML request"), check("html_ready", True),
                       wait(100), shot("html-mislabeled-xhtml"), click(800, 402), key("ctrl+a"),
                       check("html_selected_text", "SAMPLE-ONLY", "contains"), key("ctrl+c"),
                       key("ctrl+k"), check("focused_input", "search"), key("ctrl+v"),
                       check("query", "SAMPLE-ONLY", "contains"), key("ctrl+a"), key("BackSpace"),
                       check("total", 124), key("Escape"), click(400,mail_row_y(2)),
                       check("selected", "Escaped HTML request"), check("html_ready", True), wait(100),
                       shot("html-escaped-tags"))

    def test_html_drag_selection_has_visible_pixels_and_copies(self):
        from PIL import Image, ImageChops

        for dark, compact in [(False, False), (True, False), (True, True)]:
            with self.subTest(dark=dark, compact=compact):
                started = self.mcp.call("desktop.start", reading_mail=True)
                directory = Path(started["artifacts"])
                print(f"HTML drag selection evidence: {directory}", flush=True)
                if dark:
                    self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                                   click(690,366), check("dark", True), key("ctrl+1"), check("tab", "Mail"))
                self.mcp.batch(click(400,mail_row_y(1)), check("selected", "Reading style HTML letter"),
                               check("html_view_current", True))
                if compact:
                    self.mcp.batch({"type":"resize", "width":900, "height":640},
                                   check("window_size", [900,640]), check("html_view_current", True))
                self.mcp.batch(wait(150), shot("html-drag-before"))
                state = self.mcp.call("desktop.state")
                x, y, width, _ = state["html_body_bounds"]
                left = round(x + max(0, (width - 48 * state["reader_size"]) / 2) + 20)
                top = round(y + 20)
                self.mcp.batch(drag(left,top+8,left+150,top+8),
                               check("html_selected_text", "Column marker"),
                               {"type":"hover", "x":230, "y":40}, wait(100), shot("html-drag-selected"))
                region = (left, top, left+150, top+22)
                before = Image.open(directory/"html-drag-before.webp").convert("RGB").crop(region)
                after = Image.open(directory/"html-drag-selected.webp").convert("RGB").crop(region)
                changed = sum(max(pixel) > 20 for pixel in ImageChops.difference(before, after).getdata())
                self.assertGreater(changed, 500, "Selected text must visibly highlight above the HTML image")
                self.mcp.batch(key("ctrl+c"), key("ctrl+k"), check("focused_input", "search"),
                               key("ctrl+v"), check("query", "Column marker"))

    def test_html_selection_scrolling_and_pending_mail_actions(self):
        self.mcp.call("desktop.start", html_mail=True, mail_actions="slow")
        self.mcp.batch(check("html_ready", True), click(400,mail_row_y(3)), check("selected", "Long formatted letter"),
                       check("html_ready", True), check("html_height", 6000, "gte"),
                       wait(100), {"type": "hover", "x": 1100, "y": 600}, {"type": "scroll", "amount": 12},
                       check("html_scroll", 1, "gte"), wait(100), shot("html-long-scrolled"),
                       click(850, 480), key("ctrl+a"), check("html_selected_text", "Last visible paragraph.", "contains"),
                       shot("html-long-selected"), click(784, 100), check("starred", True),
                       check("mail_pending", 1, "gte"), check("html_ready", True),
                       click(652, 100), check("action_toast.label", "Archived 1 message"), check("mail_pending", 1, "gte"),
                       shot("html-archive-immediate-toast"))

    def test_html_dark_full_reader_and_compact_layout(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       check("html_ready", True), wait(120), shot("html-dark-preview"),
                       double_click(400, 245), check("full_reader", True), check("html_ready", True),
                       wait(150), shot("html-dark-full-reader"),
                       {"type": "hover", "x": 1100, "y": 600}, {"type": "scroll", "amount": 12}, wait(100),
                       shot("html-dark-full-bottom"), click(150, 598), check("html_link", "https://example.test/help"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900,640]),
                       check("html_error", None), wait(150), shot("html-dark-compact-full"),
                       key("Escape"), check("full_reader", False), wait(150), shot("html-dark-compact-preview"),
                       click(807,296), wait(100), shot("html-compact-image-menu"),
                       click(800,328), check("images_allowed", True), check("html_loaded_images", 1),
                       wait(100), shot("html-compact-images-allowed"),
                       {"type": "hover", "x": 750, "y": 460}, {"type": "scroll", "amount": 8},
                       check("html_scroll", 1, "gte"), wait(100), shot("html-dark-compact-body"))

    def test_html_wide_table_can_scroll_horizontally_and_select_its_right_column(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(click(100, 575), check("folder", "Projects"), check("selected", "Wide HTML report"),
                       check("html_view_current", True), check("html_width", 1000, "gte"), wait(100), shot("html-wide-table"))
        x, y, width, height = self.mcp.call("desktop.state")["html_body_visible"]
        self.mcp.batch(drag(int(x+150),int(y+height-8),int(x+width-4),int(y+height-8)),
                       check("html_pan", 100, "gte"), check("html_view_current",True), wait(100), shot("html-wide-table-right"),
                       drag(904,int(y+32),1061,int(y+32)), check("html_selected_text", "Right report column"),
                       key("ctrl+a"), check("html_selected_text", "Right report column", "contains"),
                       shot("html-wide-table-selection"))

    def test_html_keyboard_scroll_is_scoped_to_the_focused_reader(self):
        self.mcp.call("desktop.start", html_mail=True)
        self.mcp.batch(click(400,mail_row_y(3)), check("selected", "Long formatted letter"), check("html_ready", True),
                       wait(100), click(850,440), key("Next"), check("html_scroll", 1, "gte"),
                       key("Down"), check("selected", "Long formatted letter"), key("End"),
                       check("html_scroll", 5000, "gte"), wait(100), shot("html-keyboard-bottom"),
                       key("Home"), check("html_scroll", 0), check("selected", "Long formatted letter"),
                       click(400,mail_row_y(3)), key("Up"), check("selected", "Escaped HTML request"),
                       check("html_ready", True), wait(100), shot("html-inbox-arrows-after-reader-focus"))

    def test_search_comparison_exact_phrase_typo_numbers_and_folder_abbreviation(self):
        started = self.mcp.call("desktop.start", search_mail=True)
        print(f"Search comparison evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                       type_text("project review"), check("sort", "Relevance"),
                       check("selected", "Roadmap agenda"),
                       shot("comparison-exact-body-light"),
                       key("ctrl+a"), type_text("release planning"),
                       check("total", 2, "gte"), shot("comparison-phrase-light"),
                       key("ctrl+a"), type_text("confernece"),
                       check("selected", "Conference booking"),
                       shot("comparison-transposition-light"),
                       key("ctrl+a"), type_text("invoice 2026"),
                       check("total", 1), check("selected", "Invoice 2026"),
                       key("Escape"), key("m"), check("dialog", "Move"),
                       check("focused_input", "folder-search"), type_text("pjarch"),
                       check("move_enter_destination", "Projects/Archive"),
                       shot("comparison-folder-abbreviation"), key("Escape"),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"),
                       {"type": "resize", "width": 900, "height": 640},
                       key("ctrl+k"), check("focused_input", "search"),
                       key("ctrl+a"), type_text("invoice 2027"), check("total", 1),
                       check("selected", "Invoice 2027"),
                       shot("comparison-exact-number-compact-dark"))

    def test_search_best_match_beats_newer_mail_and_sort_can_be_overridden(self):
        self.mcp.call("desktop.start", search_mail=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("test"),
                       check("sort", "Relevance"), check("selected", "Quick note"),
                       check("mail_rows.0.subject", "Quick note"), shot("search-exact-body-first"),
                       click(531, 100), wait(100), shot("search-sort-menu"), click(531, 155),
                       check("sort", "Newest"), check("selected", "Testing checklist"), check("focused_input", None),
                       key("ctrl+k"), check("focused_input", "search"), wait(80), key("ctrl+a"), type_text("testing"), check("query", "testing"), check("sort", "Newest"),
                       key("ctrl+a"), key("BackSpace"), check("query", ""), check("sort", "Newest"),
                       type_text("test"), check("sort", "Relevance"), check("selected", "Quick note"),
                       key("Escape"), key("ctrl+r"), check("refreshing", True),
                       check("refreshing", False), check("selected", "Quick note"), shot("search-relevance-after-sync"))

    def scroll_reader_to_end(self):
        # Overscrolling clamps at the end, so generous batches are safe.
        for _ in range(3):
            self.mcp.batch({"type": "hover", "x": 1000, "y": 500}, *[{"type": "scroll", "amount": 30}] * 95)
        self.mcp.batch(wait(150))

    def test_large_incoming_attachment_opens_moves_and_undoes(self):
        started = self.mcp.call("desktop.start", large_incoming=True, persistent=True)
        print(f"Large attachment evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                       type_text("Large incoming attachment"), check("total", 1), key("Escape"),
                       check("selected", "Large incoming attachment"), check("html_ready", True),
                       check("html_error", None), check("attachment_count", 1),
                       wait(150), shot("large-incoming-attachment"),
                       key("m"), check("focused_input", "folder-search"), type_text("Archive"),
                       key("Return"), check("dialog", None), check("mail_pending", 0),
                       check("mail_rows.0.folder", "Archive"), shot("large-incoming-moved"),
                       click(1308, 874), check("mail_pending", 0), check("mail_rows.0.folder", "INBOX"),
                       {"type": "restart"}, key("ctrl+k"), check("focused_input", "search"),
                       type_text("Large incoming attachment"), check("total", 1), key("Escape"),
                       check("selected", "Large incoming attachment"), check("attachment_count", 1),
                       check("html_ready", True), shot("large-incoming-restarted"))
        with sqlite3.connect((Path(started["artifacts"]) / "fixture.sqlite").as_uri() + "?mode=ro", uri=True) as cache:
            self.assertGreater(cache.execute("SELECT length(raw) FROM messages WHERE subject=?", ("Large incoming attachment",)).fetchone()[0], 25 * 1024 * 1024)

    def test_attachment_preview_shows_image_text_and_file_then_opens_a_temporary_copy(self):
        started = self.mcp.call("desktop.start", attachment_mail=True)
        print(f"Attachment preview evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("selected", "Site visit photos and notes"), check("attachment_count", 7),
                       wait(150), shot("attachment-reader"),
                       click(977, 784), check("dialog", "Attachment"), check("attachment_preview.loading", False),
                       check("attachment_preview.kind", "Image"), check("attachment_preview.image", [640, 400]),
                       wait(150), shot("attachment-preview-image"),
                       click(1153, 786), check("attachment_preview.index", 1),
                       check("attachment_preview.kind", "Text"), check("attachment_preview.loading", False),
                       check("attachment_preview.text_bytes", 70), wait(150), shot("attachment-preview-text"),
                       click(311, 786), check("attachment_preview.opening", False),
                       check("attachment_preview.opened", None, "ne"), check("notice", "temporary copy", "contains"),
                       shot("attachment-opened"),
                       click(1153, 786), check("attachment_preview.index", 2),
                       check("attachment_preview.kind", "PDF document"), check("attachment_preview.openable", True),
                       check("attachment_preview.loading", False), check("attachment_preview.pages", [1, 2]),
                       wait(150), shot("attachment-preview-pdf"),
                       click(779, 732), check("attachment_preview.pages", [2, 2]),
                       check("attachment_preview.loading", False), wait(150), shot("attachment-preview-pdf-page-two"),
                       click(1153, 786), check("attachment_preview.index", 3),
                       check("attachment_preview.kind", "Excel spreadsheet"), check("attachment_preview.loading", False),
                       check("attachment_preview.sheets.0.first_row", ["Room", "Width"]),
                       check("attachment_preview.sheets.0.truncated", True),
                       wait(150), shot("attachment-preview-sheet"),
                       click(364, 225), check("attachment_preview.sheet", 1), wait(150),
                       shot("attachment-preview-second-sheet"),
                       click(1153, 797), check("attachment_preview.index", 4),
                       check("attachment_preview.kind", "Word document"), check("attachment_preview.loading", False),
                       check("attachment_preview.blocks.0", "# Site survey"),
                       check("attachment_preview.sheet", 0), wait(150), shot("attachment-preview-document"),
                       click(1153, 786), check("attachment_preview.index", 5),
                       check("attachment_preview.loading", False),
                       check("attachment_preview.refusal", "ActiveContent"), check("attachment_preview.openable", False),
                       wait(150), shot("attachment-preview-macros"),
                       # The disabled Open is clicked; Escape is handled after it, so a
                       # sent request would already show as opening.
                       click(311, 801), key("Escape"), check("dialog", None),
                       check("attachment_preview.opening", False))
        opened = Path(self.mcp.call("desktop.state")["attachment_preview"]["opened"])
        self.assertEqual(opened.name, "measurements.csv")
        self.assertTrue(opened.read_bytes().startswith(b"Room,Width (m)"))
        # The temporary-copy notice moves the reader up by its height.
        self.mcp.batch(click(1162, 783), check("attachment_preview.index", 6),
                       check("attachment_preview.loading", False),
                       check("attachment_preview.refusal", "Program"), wait(150), shot("attachment-preview-script"),
                       click(311, 666), key("Escape"), check("dialog", None),
                       check("attachment_preview.opening", False), check("attachment_preview.source", None),
                       check("selected", "Site visit photos and notes"))

    def test_attachment_preview_is_prepared_for_the_open_and_nearby_unread_messages(self):
        site, quote = "preview-work:INBOX:attachments-0", "preview-work:INBOX:attachments-1"
        started = self.mcp.call("desktop.start", attachment_mail=True)
        print(f"Prepared attachment preview evidence: {started['artifacts']}", flush=True)
        # The quote is prepared while it is only a nearby unread row.
        self.mcp.batch(check("selected", "Site visit photos and notes"),
                       check("attachment_preview.prepared", [site, 2], "contains"),
                       check("attachment_preview.prepared", [quote, 0], "contains"),
                       check("selected", "Site visit photos and notes"),
                       click(1277, 784), check("dialog", "Attachment"),
                       check("attachment_preview.from_cache", True), check("attachment_preview.loading", False),
                       check("attachment_preview.pages", [1, 2]), shot("attachment-prepared-open-message"),
                       key("Escape"), check("dialog", None),
                       key("Down"), check("selected", "Kitchen quote"),
                       click(900, 830), check("dialog", "Attachment"),
                       check("attachment_preview.name", "kitchen-quote.pdf"),
                       check("attachment_preview.from_cache", True), check("attachment_preview.loading", False),
                       check("attachment_preview.pages", [1, 2]), wait(150), shot("attachment-prepared-nearby-unread"),
                       key("Escape"), check("dialog", None))

    def test_attachment_preview_full_screen_keeps_controls_and_escape_steps_back(self):
        started = self.mcp.call("desktop.start", attachment_mail=True)
        print(f"Full-screen attachment preview evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("selected", "Site visit photos and notes"),
                       click(1277, 784), check("dialog", "Attachment"), check("attachment_preview.loading", False),
                       click(1105, 133), check("attachment_preview.full_screen", True),
                       check("attachment_preview.pages", [1, 2]), wait(150), shot("attachment-full-screen-pdf"),
                       # Full screen keeps every control in one bar along the top.
                       click(977, 27), check("attachment_preview.pages", [2, 2]),
                       check("attachment_preview.loading", False),
                       click(1107, 27), check("attachment_preview.index", 3),
                       check("attachment_preview.full_screen", True), check("attachment_preview.loading", False),
                       wait(150), shot("attachment-full-screen-sheet"),
                       # Escape leaves full screen first, then closes the preview.
                       key("Escape"), check("attachment_preview.full_screen", False),
                       check("dialog", "Attachment"), wait(150), shot("attachment-full-screen-left"),
                       key("Escape"), check("dialog", None),
                       click(1277, 784), check("dialog", "Attachment"), check("attachment_preview.full_screen", False),
                       click(1105, 133), check("attachment_preview.full_screen", True),
                       click(1366, 27), check("attachment_preview.full_screen", False),
                       key("Escape"), check("dialog", None))
        # Compact and dark: the toggle still fits beside the close button.
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]),
                       wait(300), click(615, 511), check("attachment_preview.kind", "PDF document"),
                       check("attachment_preview.loading", False), wait(150), shot("attachment-compact-before-full-screen"),
                       click(761, 133), check("attachment_preview.full_screen", True), wait(150),
                       shot("attachment-compact-full-screen"),
                       key("Escape"), check("attachment_preview.full_screen", False), key("Escape"), check("dialog", None))

    def test_reader_download_all_saves_every_attachment_as_one_zip(self):
        started = self.mcp.call("desktop.start", attachment_mail=True)
        print(f"Download all evidence: {started['artifacts']}", flush=True)
        target = Path(started["artifacts"]) / "site-visit.zip"
        self.mcp.batch(check("selected", "Site visit photos and notes"), check("attachment_count", 7),
                       {"type": "hover", "x": 701, "y": 784}, wait(900), shot("reader-reply-all-tooltip"),
                       click(845, 784), check("dialog", "Export"),
                       check("fields.path", "Site visit photos and notes attachments.zip", "contains"),
                       wait(150), shot("reader-download-all-dialog"),
                       click(719, 458), key("ctrl+a"), paste_text(str(target)), check("fields.path", str(target)),
                       click(503, 574), check("dialog", None),
                       check("notice", "7 attachments saved as a zip", "contains"))
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), [
                "site-photo.png", "measurements.csv", "floor-plan.pdf", "room-schedule.xlsx",
                "survey-notes.docx", "budget-tool.docx", "install.sh",
            ])
        # A message with one attachment has no Download all control.
        self.mcp.batch(click(400, mail_row_y(1)), check("selected", "Kitchen quote"), check("attachment_count", 1),
                       wait(150), shot("reader-single-attachment-footer"))

    def test_attachment_preview_steps_opens_and_saves_from_the_prototype_reply(self):
        started = self.mcp.call("desktop.start")
        print(f"Prototype attachment evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(click(400, mail_row_y(4)), check("selected", "Re: A few thoughts on the prototype"),
                       check("attachment_count", 4),
                       click(990, 783), check("dialog", "Attachment"), check("attachment_preview.kind", "Text"),
                       click(1153, 786), check("attachment_preview.name", "schedule.txt"),
                       check("attachment_preview.loading", False),
                       click(311, 786), check("attachment_preview.opened", None, "ne"),
                       click(430, 786), check("dialog", "Export"), check("fields.path", "schedule.txt", "contains"),
                       shot("attachment-save-from-preview"))
        opened = Path(self.mcp.call("desktop.state")["attachment_preview"]["opened"])
        self.assertEqual(opened.read_bytes(), b"Review material.")

    def test_attachment_preview_compact_dark_layout(self):
        started = self.mcp.call("desktop.start", attachment_mail=True)
        print(f"Compact attachment preview evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), check("selected", "Site visit photos and notes"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]),
                       wait(300), shot("attachment-compact-reader"),
                       click(615, 469), check("dialog", "Attachment"), check("attachment_preview.image", [640, 400]),
                       wait(150), shot("attachment-compact-image"), key("Escape"), check("dialog", None),
                       click(767, 469), check("attachment_preview.kind", "Text"),
                       check("attachment_preview.loading", False), wait(150), shot("attachment-compact-text"),
                       key("Escape"), check("dialog", None),
                       click(615, 511), check("attachment_preview.kind", "PDF document"),
                       check("attachment_preview.loading", False), check("attachment_preview.pages", [1, 2]),
                       wait(150), shot("attachment-compact-pdf"),
                       click(509, 452), check("attachment_preview.pages", [2, 2]),
                       check("attachment_preview.loading", False), key("Escape"), check("dialog", None),
                       click(767, 511), check("attachment_preview.kind", "Excel spreadsheet"),
                       check("attachment_preview.loading", False), wait(150), shot("attachment-compact-sheet"),
                       key("Escape"), check("dialog", None),
                       click(615, 553), check("attachment_preview.kind", "Word document"),
                       check("attachment_preview.loading", False), wait(150), shot("attachment-compact-document"),
                       key("Escape"), check("dialog", None), key("Down"), check("selected", "Site visit photos and notes", "ne"))

    def test_large_incoming_plain_text_pages_without_size_error(self):
        started = self.mcp.call("desktop.start", large_incoming=True)
        print(f"Large plain message evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                       type_text("Large incoming plain text"), check("total", 1), key("Escape"),
                       check("selected", "Large incoming plain text"), check("reader_text_ready", True),
                       check("body_chars", 32000), check("body_truncated", True),
                       shot("large-incoming-plain-first-page"))
        self.scroll_reader_to_end()
        self.mcp.batch(shot("large-incoming-show-more"), click(1008, 732),
                       check("body_chars", 64000), check("body_truncated", True),
                       check("reader_text_ready", True), shot("large-incoming-plain-next-page"))

    def test_long_message_show_more_loads_every_part(self):
        started = self.mcp.call("desktop.start", long_mail=True)
        print(f"Long message evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("selected", "Long quarterly report"), check("body_chars", 32000),
                       check("body_truncated", True))
        self.scroll_reader_to_end()
        self.mcp.batch(shot("long-message-first-part"), click(1008, 732),
                       check("body_chars", 64000), check("body_truncated", True))
        # A background refresh reloads the reader without collapsing it.
        self.mcp.batch(key("ctrl+r"), check("refreshing", True), check("refreshing", False),
                       check("selected", "Long quarterly report"), check("body_chars", 64000))
        self.scroll_reader_to_end()
        self.mcp.batch(click(1008, 732), check("body_truncated", False), check("body_chars", 64001, "gte"))
        # The whole message takes longer to present; scrolling to the end proves the last line is readable.
        self.scroll_reader_to_end()
        self.mcp.batch(shot("long-message-complete"))

    def test_move_library_matches_accents_and_fast_typo_enter(self):
        self.mcp.call("desktop.start", search_mail=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("test"),
                       check("selected", "Quick note"), key("Escape"), key("m"),
                       check("focused_input", "folder-search"), type_text("cafe"),
                       check("move_enter_destination", "Café"), shot("move-accent-match-highlight"),
                       key("Return"), check("dialog", None), check("mail_pending", 0),
                       click(100, 653), check("folder", "Café"), check("total", 5),
                       key("ctrl+k"), check("focused_input", "search"), key("ctrl+a"), key("BackSpace"),
                       check("query", ""), check("total", 1), check("selected", "Quick note"), key("Escape"),
                       check("focused_input", None),
                       click(85, 115), check("folder", "INBOX"), check("query", ""),
                       check("total", 123), check("selected", None, "ne"))
        subject = self.selected_mail_subject()
        self.mcp.batch(key("m"), check("dialog", "Move"), check("focused_input", "folder-search"), type_text("archvie"), key("Return"),
                       check("dialog", None), check("mail_pending", 0),
                       click(85, 398), check("folder", "Archive"), check("total", 1),
                       check("selected", subject), shot("move-transposition-enter-result"))

    def test_background_mail_arrives_without_refresh_and_manual_clicks_queue(self):
        result=self.mcp.call("desktop.start", background_sync="held")
        self.mcp.batch(check("background_sync", True), check("refreshing", False),
                       check("refresh_animation.running",False),check("refresh_animation.angle",0),
                       check("mail_check_seconds", 5), shot("background-sync-refresh-idle"),
                       wait(100),shot("background-sync-refresh-still"),check("background_sync",True))
        self.assert_refresh_pixels_change(result["artifacts"],"background-sync-refresh-idle",
                                          "background-sync-refresh-still",(1400,36),False)
        self.mcp.batch(click(1400, 36), click(1400, 36), key("F5"),
                       check("refreshing", True), check("background_sync", True),
                       check("refresh_animation.running",True),
                       {"type":"hover","x":1100,"y":36},shot("background-queued-turn-one"),wait(80),
                       shot("background-queued-turn-two"),
                       {"type":"release_background_sync"},
                       check("sync_round", 1), check("total", 121),
                       check("background_sync", False), check("refreshing", True),
                       check("refresh_animation.running",True),
                       shot("manual-refresh-queued-after-background"),
                       {"type":"release_background_sync"},
                       check("sync_round", 2), check("refreshing", False),
                       check("refresh_animation.running",False),check("refresh_animation.angle",0),
                       check("total", 121), click(420, 247),
                       check("selected", "New mail from the background"), shot("background-arrival-readable"))
        self.assert_refresh_pixels_change(result["artifacts"],"background-queued-turn-one",
                                          "background-queued-turn-two",(1400,36),True)

    def open_notification_preferences(self, compact=False):
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),
                       click(650 if compact else 1150,88),type_text("notifications"),
                       check("settings_matches",["Notifications"]),click(450,289),
                       check("settings_group","Notifications"),shot("notification-preferences"))

    def test_notifications_preferences_privacy_independent_sound_and_restart(self):
        result=self.mcp.call("desktop.start",persistent=True)
        print(f"Notification preferences evidence: {result['artifacts']}",flush=True)
        enabled={"popups":True,"sound":True,"show_details":True}
        self.mcp.batch(check("notifications.settings",enabled),check("notifications.requested",0))
        self.open_notification_preferences()
        self.mcp.batch(click(350,499),check("notifications.sent",1),check("notifications.testing",False),
                       check("notifications.last.popups",True),check("notifications.last.sound",True),
                       check("notifications.last.body","Your notification settings are working."),
                       click(288,452),check("notifications.settings.show_details",False),
                       click(350,499),check("notifications.sent",2),
                       check("notifications.last.title","New email"),
                       check("notifications.last.body","You have a new message in your Inbox."),
                       click(288,374),check("notifications.settings.popups",False),
                       click(350,499),check("notifications.sent",3),
                       check("notifications.last.popups",False),check("notifications.last.sound",True),
                       click(288,413),check("notifications.settings.sound",False),
                       click(350,499),check("notifications.requested",3),check("notifications.testing",False),
                       check("preferences_saved",True),shot("notifications-muted"),
                       {"type":"restart"},check("notifications.settings",{"popups":False,"sound":False,"show_details":False}))
        self.open_notification_preferences()
        self.mcp.batch(click(288,374),check("notifications.settings.popups",True),
                       click(350,499),check("notifications.sent",1),check("notifications.last.sound",False),
                       check("preferences_saved",True),shot("notifications-popup-only"))

    def test_notifications_new_arrivals_once_through_sync_read_flag_and_restart(self):
        result=self.mcp.call("desktop.start",persistent=True,background_sync=True)
        print(f"Notification arrival evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(check("background_sync",True),check("notifications.requested",0),
                       check("total",121),check("notifications.sent",1),
                       check("notifications.last.body","New mail from the background"),
                       click(1400,36),{**check("sync_round",2),"timeout_ms":5000},
                       check("refreshing",False),check("notifications.sent",1),
                       click(420,247),check("selected","New mail from the background"),
                       key("s"),check("mail_pending",0),key("u"),check("mail_pending",0),
                       check("notifications.sent",1),shot("notification-arrival-once"),
                       {"type":"restart"},{**check("sync_round",3,"gte"),"timeout_ms":5000},
                       check("background_sync",False),check("total",121),check("notifications.requested",0),
                       check("notifications.sent",0),shot("notification-restart-no-repeat"))

    def test_notifications_slow_failure_keeps_navigation_available_and_retries(self):
        result=self.mcp.call("desktop.start",notification_delivery="fail-once")
        print(f"Notification recovery evidence: {result['artifacts']}",flush=True)
        self.open_notification_preferences()
        self.mcp.batch(click(350,499),check("notifications.testing",True),
                       key("ctrl+2"),check("tab","Calendar"),check("notifications.testing",True),
                       key("ctrl+1"),check("tab","Mail"),click(420,mail_row_y(1)),
                       check("selected","Your weekly workspace digest"),
                       check("notifications.error","Fixture notification service unavailable","contains"),
                       check("notifications.testing",False),check("notifications.sent",0),
                       key("ctrl+comma"),check("tab","Preferences"),shot("notification-service-error"),
                       click(350,499),check("notifications.testing",True),
                       check("notifications.sent",1),check("notifications.error",None),
                       check("notifications.testing",False),shot("notification-service-recovered"))

    def test_notifications_compact_dark_settings_and_test(self):
        result=self.mcp.call("desktop.start",width=900,height=640)
        print(f"Compact notifications evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),click(563,366),check("dark",True))
        self.open_notification_preferences(compact=True)
        self.mcp.batch(click(350,499),check("notifications.sent",1),
                       check("notifications.testing",False),check("notifications.error",None),
                       shot("notifications-compact-dark"))

    def test_desktop_badge_tracks_read_changes_after_switching_folders(self):
        self.mcp.call("desktop.start", desktop_badges=True, mail_actions="slow")
        self.mcp.batch(check("unread", True), check("desktop_badge.visible", True))
        initial = self.mcp.call("desktop.state")
        count = initial["desktop_badge"]["count"]
        self.mcp.batch(click(740,100), check("mail_pending",1), check("desktop_badge.count",count-1),
                       click(85,398), check("folder","Archive"),
                       check("count_observed_ids",initial["selected_id"],"contains"),check("mail_pending",1),
                       check("desktop_badge.count",count-1),
                       {**check("mail_pending",0), "timeout_ms":5000}, check("desktop_badge.count",count-1),
                       shot("badge-read-after-folder-navigation"))
        history = self.mcp.call("desktop.state")["desktop_badge"]["history"]
        self.assertTrue(all(n == count-1 for n in history[history.index(count-1):]), history)

    def test_desktop_badge_preference_clears_and_restores_the_native_count(self):
        self.mcp.call("desktop.start", desktop_badges=True)
        self.mcp.batch(check("desktop_badge.visible",True))
        count = self.mcp.call("desktop.state")["desktop_badge"]["count"]
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(1150,88),key("ctrl+a"),type_text("badge"),
                       check("settings_matches",["Mail & performance"]),wait(80),click(500,289),
                       check("settings_group","Mail & performance"), shot("badge-preference"),
                       click(340,431),check("desktop_badge.count",0),check("desktop_badge.visible",False),
                       check("preferences_saved",True),key("ctrl+1"),check("tab","Mail"),key("ctrl+comma"),check("tab","Preferences"),wait(80),
                       click(1150,88),key("ctrl+a"),type_text("badge"),check("settings_matches",["Mail & performance"]),wait(80),click(500,289),wait(),click(340,431),
                       check("desktop_badge.count",count),check("desktop_badge.visible",True),
                       click(300,239),check("settings_group",None),click(286,737),check("unified",False),
                       key("ctrl+1"),check("account","preview-work"),check("desktop_badge.count",count),
                       shot("badge-count-spans-account-inboxes"))
        self.mcp.call("desktop.start",desktop_badges=True,width=900,height=640)
        self.mcp.batch(check("desktop_badge.visible",True),key("ctrl+comma"),check("tab","Preferences"),
                       click(563,366),check("dark",True),click(650,88),type_text("badge"),
                       check("settings_search","badge"),check("settings_matches",["Mail & performance"]),wait(80),
                       click(450,289),check("settings_group","Mail & performance"),
                       shot("badge-preference-compact-dark"),click(310,431),
                       check("desktop_badge.visible",False),check("saved_unread_badge",False))

    def test_filtered_preferences_do_not_leave_pixels_outside_scroll_view(self):
        result = self.mcp.call("desktop.start", width=900, height=640)
        directory = Path(result["artifacts"])
        print(f"Preferences clipping evidence: {directory}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(563,366), check("dark", True), shot("preferences-before-filter"),
                       click(650,88), type_text("badge"), check("settings_search", "badge"),
                       check("settings_matches", ["Mail & performance"]), wait(80),
                       click(450,289), check("settings_group", "Mail & performance"),
                       shot("preferences-filtered"),
                       {"type":"resize", "width":901, "height":640}, check("window_size", [901,640]),
                       {"type":"resize", "width":900, "height":640}, check("window_size", [900,640]),
                       shot("preferences-filtered-repainted"))
        for name in ("preferences-filtered", "preferences-filtered-repainted"):
            # This is the empty bottom margin, below the scroll viewport. The old
            # scale picker's cached text escaped its clip and survived filtering.
            pixels = subprocess.check_output(["convert", str(directory / f"{name}.webp"),
                                              "-crop", "80x17+780+614", "-depth", "8", "rgb:-"])
            self.assertLessEqual(max(pixels)-min(pixels), 16, f"Stray control pixels in {name}")

    def test_desktop_badge_archive_delete_move_and_undo(self):
        for action in ("archive", "delete", "move"):
            with self.subTest(action=action):
                self.mcp.call("desktop.start", desktop_badges=True, mail_actions="slow")
                self.mcp.batch(check("unread",True),check("desktop_badge.visible",True))
                count = self.mcp.call("desktop.state")["desktop_badge"]["count"]
                if action == "archive":
                    self.mcp.batch(click(652,100))
                elif action == "delete":
                    self.mcp.batch(key("ctrl+d"))
                else:
                    self.mcp.batch(key("m"),check("focused_input","folder-search"),type_text("Projects"),key("Return"),check("dialog",None))
                self.mcp.batch(check("mail_pending",1),check("desktop_badge.count",count-1),
                               click(85,398),check("folder","Archive"),
                               {**check("mail_pending",0),"timeout_ms":5000},check("desktop_badge.count",count-1),
                               click(1340,874),check("bulk.jobs.0.undo_requested",True),check("desktop_badge.count",count),
                               {**check("bulk.jobs.0.restored",1),"timeout_ms":5000},check("mail_pending",0),
                               check("desktop_badge.count",count),
                               shot("badge-"+action+"-undo"))

    def test_desktop_badge_background_arrival_and_failed_action(self):
        self.mcp.call("desktop.start",desktop_badges=True,background_sync="held")
        self.mcp.batch(check("desktop_badge.visible",True),check("background_sync",True))
        count = self.mcp.call("desktop.state")["desktop_badge"]["count"]
        self.mcp.batch({"type":"release_background_sync"},check("total",121),
                       check("desktop_badge.count",count+1),shot("badge-new-arrival"))
        self.mcp.call("desktop.start",desktop_badges=True,mail_actions="fail")
        self.mcp.batch(check("desktop_badge.visible",True),check("unread",True))
        count = self.mcp.call("desktop.state")["desktop_badge"]["count"]
        self.mcp.batch(click(652,100),check("mail_pending",1),check("desktop_badge.count",count-1),
                       {**check("mail_pending",0),"timeout_ms":5000},check("notice","Open History","contains"),
                       check("desktop_badge.count",count),shot("badge-failed-archive"))

    def test_background_sync_failure_allows_manual_retry(self):
        self.mcp.call("desktop.start", background_sync=True, sync_failure_once=True)
        self.mcp.batch(check("background_sync", True), check("refreshing", False),
                       check("background_sync_failures", 1),
                       check("notice", None), check("total", 120), shot("background-sync-grace"),
                       click(1400, 36), check("refreshing", True),
                       check("sync_round", 2), check("total", 121), check("refreshing", False),
                       check("notice", None),
                       click(420, 247), check("selected", "New mail from the background"),
                       shot("background-sync-retry-arrival"))

    def test_mail_check_interval_uses_seconds_and_validates_before_saving(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(1150, 88), type_text("mail check interval"), check("settings_matches.0", "Mail & performance"),
                       click(500, 289), check("settings_group", "Mail & performance"), shot("mail-check-seconds-setting"),
                       click(1110, 364), key("ctrl+a"), type_text("0"), click(1350, 88),
                       check("notice", "5–3600 seconds", "contains"), check("mail_check_seconds", 5),
                       click(1110, 364), key("ctrl+a"), type_text("15"), click(1350, 88),
                       check("mail_check_seconds", 15), check("preferences_saved", True), check("notice", None),
                       shot("mail-check-seconds-saved"), key("ctrl+1"), key("ctrl+comma"),
                       check("fields.mail_check_seconds", "15"))

    def test_read_unread_and_flags_show_immediately_during_slow_save(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(check("unread",None,"ne"), check("starred",None,"ne"))
        state = self.mcp.call("desktop.state")
        initial, starred = state["unread"], state["starred"]
        self.mcp.batch(click(740, 100), check("unread", not initial), check("mail_pending", 1),
                       shot("read-change-pending"), click(784, 100), check("starred", not starred),
                       click(740, 100), check("unread", initial), check("mail_pending", 2, "gte"),
                       key("ctrl+r"), check("busy", "sync", "contains"),
                       # Each field decision is its own ordered write; a dispatched read cannot be recalled.
                       {**check("mail_pending", 1, "lte"), "timeout_ms": 5000},
                       {**check("mail_pending", 0), "timeout_ms": 5000}, check("unread", initial), check("starred", not starred),
                       shot("read-and-flag-committed"),
                       click(740, 100), check("unread", not initial), {**check("mail_pending", 0), "timeout_ms": 5000},
                       click(416, 349), click(416, 247), check("unread", not initial))

    def test_failed_read_and_flag_restore_state_without_blocking_navigation(self):
        self.mcp.call("desktop.start", mail_actions="fail")
        self.mcp.batch(check("unread",None,"ne"), check("starred",None,"ne"))
        state = self.mcp.call("desktop.state")
        initial, starred = state["unread"], state["starred"]
        self.mcp.batch(click(740, 100), check("unread", not initial), check("mail_pending", 1),
                       {**check("mail_pending", 0), "timeout_ms": 5000}, check("unread", initial),
                       check("bulk.jobs.0.failed", 1), check("bulk.jobs.0.uncertain", 0),
                       check("notice", "Open History", "contains"), shot("failed-read-restored"), click(784, 100), check("starred", not starred),
                       click(420,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       {**check("mail_pending", 0), "timeout_ms": 5000}, click(420,mail_row_y(0)), check("starred", starred),
                       shot("failed-flag-restored"))

    def test_compact_mail_rows_appearance_and_resizing(self):
        result = self.mcp.call("desktop.start")
        print(f"Compact rows evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(shot("compact-rows-light"),
                       drag(616, 500, 1000, 500), check("reader_split", .60, "gte"),
                       shot("compact-rows-wide-light"),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(100),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       shot("compact-rows-wide-dark"),
                       {"type":"resize", "width":900, "height":640}, check("window_size", [900,640]),
                       shot("compact-rows-small-dark"))

    def test_compact_mail_rows_flag_read_selection_and_double_click(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Compact row controls evidence: {result['artifacts']}", flush=True)
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(575,224), check("mail_rows.0.starred",False),
                       check("selected_id",rows[0]["id"]), click(575,284),
                       check("mail_rows.1.starred",True), check("selected_id",rows[0]["id"]),
                       click(420,284), check("selected_id",rows[1]["id"]),
                       click(740,100), check("mail_rows.1.unread",False),
                       click(740,100), check("mail_rows.1.unread",True),
                       shot("compact-row-flags-unread"),
                       click(575,154),check("mail_selection.mode",True),
                       click(270,224),check("mail_selection.count",1),
                       click(270,284),check("mail_selection.count",2),
                       click(420,344),check("mail_selection.count",3),
                       click(420,284),check("mail_selection.count",2),
                       shot("compact-row-additive-selection"),
                       key("Escape"),check("mail_selection.mode",False),
                       double_click(420,344),check("full_reader",True),
                       check("selected_id",rows[2]["id"]),key("Escape"),check("full_reader",False),
                       shot("compact-row-return-from-full-reader"))

    def test_deletion_selection_keeps_scrolled_neighbors_through_repeated_saves(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Delete neighbor evidence: {result['artifacts']}", flush=True)
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(420, 524), check("selected_id", rows[5]["id"]), keys(*(["Down"] * 15)),
                       check("selected_id", rows[20]["id"]), check("selected", rows[20]["subject"]),
                       check("inbox_scroll", 400, "gte"), shot("delete-scrolled-before-action"))
        scroll = self.mcp.call("desktop.state")["inbox_scroll"]
        self.mcp.batch(click(696, 100), check("selected_id", rows[21]["id"]),
                       check("inbox_scroll", scroll), check("action_toast.label", "Deleted 1 message"),
                       key("ctrl+d"), check("selected_id", rows[22]["id"]),
                       check("inbox_scroll", scroll), check("action_toast.label", "Deleted 2 messages"),
                       shot("delete-scrolled-neighbors-pending"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       check("selected_id", rows[22]["id"]), check("inbox_scroll", scroll),
                       shot("delete-scrolled-neighbors-saved"))

    def test_deletion_selection_failure_retains_newer_reader_and_scroll(self):
        result = self.mcp.call("desktop.start", mail_actions="fail")
        print(f"Delete failure neighbor evidence: {result['artifacts']}", flush=True)
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(420, 524), check("selected_id", rows[5]["id"]), keys(*(["Down"] * 15)),
                       check("selected_id", rows[20]["id"]), key("ctrl+d"),
                       check("selected_id", rows[21]["id"]), key("Down"),
                       check("selected_id", rows[22]["id"]))
        # The selected ID is projected before iced finishes revealing its row.
        # Observe that reveal while the write is still pending, then require the
        # failure rollback to preserve both the newer reader and its position.
        state = self.mcp.call("desktop.state")
        index = next(i for i, row in enumerate(state["mail_rows"])
                     if row["id"] == rows[22]["id"])
        self.assertGreater(state["inbox_reveal_height"], 0)
        self.mcp.batch(check("inbox_scroll", max(0, (index + 1) * 60 - state["inbox_reveal_height"] - .01), "gte"),
                       check("mail_pending", 1, "gte"))
        scroll = self.mcp.call("desktop.state")["inbox_scroll"]
        self.mcp.batch({**check("mail_pending", 0), "timeout_ms": 5000},
                       check("selected_id", rows[22]["id"]), check("total", 120),
                       check("inbox_scroll", scroll), check("notice", "Open History", "contains"),
                       shot("delete-failure-keeps-new-reader"))

    def test_deletion_selection_follows_filtered_order_then_clears_empty_reader(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(click(350, 100), wait(100), click(350, 155), check("filter", "Unread"),
                       click(531, 100), wait(100), click(531, 155), check("sort", "Oldest"),
                       check("total", 4))
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(420, 284), check("selected_id", rows[1]["id"]), key("ctrl+d"),
                       check("selected_id", rows[2]["id"]), shot("delete-filtered-oldest-next"),
                       {**check("mail_pending", 0), "timeout_ms": 5000})
        # Programmatic next selection is not read-on-leave; explicit clicks are.
        # Remove the remaining displayed rows using the ordinary delete chord.
        while self.mcp.call("desktop.state")["total"]:
            before = self.mcp.call("desktop.state")["total"]
            self.mcp.batch(key("ctrl+d"), check("total", before - 1),
                           {**check("mail_pending", 0), "timeout_ms": 5000})
        self.mcp.batch(check("selected_id", None), check("selected", None), shot("delete-filtered-empty"))

    def test_deletion_selection_fetches_the_next_row_across_a_page_boundary(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Delete page boundary evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(583, 884), check("offset", 50))
        following = self.mcp.call("desktop.state")["mail_rows"][0]
        self.mcp.batch(click(273, 884), check("offset", 0), wait(100))
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(420, 524), check("selected_id", rows[5]["id"]),
                       keys(*(["Down"] * 25)), check("selected_id", rows[30]["id"]),
                       keys(*(["Down"] * 19)), check("selected_id", rows[49]["id"]))
        state = self.mcp.call("desktop.state")
        self.assertEqual(state["selected_id"], state["mail_rows"][-1]["id"])
        # Selection is immediate; the layout operation then reveals the row.
        # Capture the actual final-row position, not an earlier rapid key's offset.
        self.assertGreater(state["inbox_reveal_height"], 0)
        self.mcp.batch(check("inbox_scroll", len(rows) * 60 - state["inbox_reveal_height"] - .01, "gte"))
        scroll = self.mcp.call("desktop.state")["inbox_scroll"]
        self.mcp.batch(key("ctrl+d"), check("selected_id", following["id"]), check("offset", 0),
                       check("inbox_scroll", scroll), shot("delete-next-page-row"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       check("selected_id", following["id"]), check("inbox_scroll", scroll))

    def test_deletion_selection_last_page_returns_to_previous_row(self):
        result = self.mcp.call("desktop.start")
        print(f"Delete final page evidence: {result['artifacts']}", flush=True)
        first = self.mcp.call("desktop.state")["mail_rows"][0]["id"]
        self.mcp.batch(click(583, 884), check("offset", 50), check("mail_rows.0.id", first, "ne"))
        rows = self.mcp.call("desktop.state")["mail_rows"]
        previous = rows[-1]["id"]
        self.mcp.batch(click(583, 884), check("offset", 100), check("mail_rows.0.id", rows[0]["id"], "ne"))
        rows = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(420, 247), keys(*(["Down"] * (len(rows) - 1))),
                       check("selected_id", rows[-1]["id"]), shot("delete-final-page-start"))
        for index in reversed(range(len(rows))):
            expected = rows[index - 1]["id"] if index else previous
            self.mcp.batch(key("ctrl+d"), check("selected_id", expected),
                           check("total", 119 - (len(rows) - 1 - index)),
                           {**check("mail_pending", 0), "timeout_ms": 5000})
        self.mcp.batch(check("offset", 50), check("inbox_scroll", 400, "gte"),
                       check("selected_id", previous), shot("delete-final-page-previous-last"))

    def test_archive_hides_immediately_and_commits_while_other_mail_is_readable(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(click(652, 100), check("total", 119), check("mail_pending", 1),
                       check("selected", "Your weekly workspace digest"), shot("archive-pending-next-mail"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       click(84, 398), check("folder", "Archive"), check("total", 1),
                       check("selected", "A little more room to think"), shot("archive-committed"),
                       key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                       type_text("inbox"), key("Return"), check("total", 0), check("mail_pending", 1),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       click(84, 278), check("folder", "INBOX"), check("total", 120))

    def test_failed_archive_restores_source_without_changing_navigation(self):
        self.mcp.call("desktop.start", mail_actions="fail")
        self.mcp.batch(key("BackSpace"), check("total", 119), check("mail_pending", 1),
                       shot("archive-optimistic-before-failure"),
                       {**check("mail_pending", 0), "timeout_ms": 5000}, check("total", 120),
                       check("notice", "Open History", "contains"), shot("archive-rollback"),
                       click(420, 246), click(652, 100), check("total", 119),
                       click(84, 398), check("folder", "Archive"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       check("folder", "Archive"), check("total", 0),
                       click(84, 278), check("folder", "INBOX"), check("total", 120))

    def test_refused_archive_completes_on_this_device_and_retry_finishes_it(self):
        # "refuse" is a definite server NO; the row moves locally, is marked, and a
        # retry through the reader's recovery controls finishes the server move.
        self.mcp.call("desktop.start", mail_actions="refuse")
        self.mcp.batch(key("BackSpace"), check("total", 119), check("mail_pending", 1),
                       {**check("mail_pending", 0), "timeout_ms": 5000}, check("total", 119),
                       check("notice", "this device only", "contains"), check("move_recovery.total", 1),
                       shot("archive-refused-device-only"),
                       click(84, 398), check("folder", "Archive"), check("total", 1),
                       check("mail_rows.0.subject", "A little more room to think"),
                       check("mail_rows.0.local_only", True), shot("archive-refused-marker"),
                       click(402, mail_row_y(0)), check("selected", "A little more room to think"),
                       check("reader_text_ready", True), click(1340, 192), check("dialog", "MoveRecovery"),
                       check("move_recovery.stage", "Local"), wait(100), shot("archive-refused-review"),
                       key("Return"), check("move_recovery.pending", 1),
                       {**check("move_recovery.pending", 0), "timeout_ms": 5000}, check("dialog", None),
                       check("notice", "Move completed.", "contains"), check("move_recovery.total", 0),
                       check("mail_rows.0.local_only", False), shot("archive-refused-retried"),
                       click(84, 278), check("folder", "INBOX"), check("total", 119))

    def test_action_toasts_count_immediately_and_dismiss_before_saving(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(click(652,100), check("total",119), check("mail_pending",1),
                       check("action_toast.label","Archived 1 message"),
                       key("Delete"), check("total",118), check("mail_pending",2),
                       check("action_toast.label","Archived 2 messages"), shot("counted-archive-pending"),
                       click(1390,874), check("action_toast",None),
                       {**check("mail_pending",0),"timeout_ms":5000}, check("action_toast",None),
                       key("ctrl+d"), check("total",117), check("mail_pending",1),
                       check("action_toast.label","Deleted 1 message"),
                       key("ctrl+d"), check("total",116), check("mail_pending",2),
                       check("action_toast.label","Deleted 2 messages"), shot("counted-delete-pending"),
                       {**check("mail_pending",0),"timeout_ms":5000}, check("total",116))

    def test_move_toast_counts_and_failing_actions_remove_their_feedback(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        for count in (1,2):
            self.mcp.batch(key("m"), check("dialog","Move"), check("focused_input","folder-search"),
                           type_text("Projects"), key("Return"), check("dialog",None),
                           check("action_toast.label",f"Moved {count} message{'s' if count>1 else ''} to Projects"),
                           check("total",120-count))
        self.mcp.batch(check("mail_pending",2), shot("counted-move-pending"),
                       {**check("mail_pending",0),"timeout_ms":5000})
        self.mcp.call("desktop.start",mail_actions="fail")
        self.mcp.batch(key("BackSpace"), check("action_toast.label","Archived 1 message"),
                       key("ctrl+d"), check("action_toast.label","Deleted 1 message"),
                       check("total",118), check("mail_pending",2), shot("latest-action-before-failure"),
                       {**check("mail_pending",0),"timeout_ms":5000}, check("total",120),
                       check("action_toast",None), check("notice","Open History","contains"), shot("action-toast-failure"))

    def test_compact_dark_action_toast_and_cross_account_slow_failure(self):
        self.mcp.call("desktop.start",mail_actions="fail")
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),
                       click(690,366),check("dark",True),
                       click(286,773),check("cross_account_moves",True),
                       key("ctrl+1"),check("tab","Mail"),wait(80),
                       key("m"),check("dialog","Move"),wait(80),
                       click(710,294),wait(80),click(710,370),check("fields.move_account","preview-personal"),
                       click(670,353),type_text("Archive"),key("Return"),check("dialog",None),
                       check("total",119),check("mail_pending",1),check("action_toast.label","Archived 1 message"),
                       shot("cross-account-toast-pending"),
                       {**check("mail_pending",0),"timeout_ms":5000},check("total",120),check("action_toast",None),
                       check("notice","Open History","contains"),
                       click(1390,900),
                       {"type":"resize","width":900,"height":640},wait(150),
                       key("ctrl+d"),check("total",119),check("action_toast.label","Deleted 1 message"),
                       shot("dark-compact-toast"),
                       {**check("mail_pending",0),"timeout_ms":5000},check("action_toast",None))

    def test_grouped_archive_undo_is_immediate_while_both_moves_are_pending(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        initial = self.mcp.call("desktop.state")["mail_rows"]
        self.mcp.batch(click(652, 100), key("Delete"), check("total", 118),
                       check("action_toast.label", "Archived 2 messages"), check("action_toast.undo", True),
                       click(1340, 874), check("action_toast.label", "Restored 2 messages"),
                       check("action_toast.undo", False), check("total", 120),
                       check("mail_pending", 1, "gte"), shot("undo-group-before-provider-ack"),
                       key("ctrl+2"), check("tab", "Calendar"),
                       {**check("mail_pending", 1, "lte"), "timeout_ms": 5000},
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       key("ctrl+1"), check("tab", "Mail"), check("total", 120), wait(150),
                       shot("undo-group-restored-inbox"))
        restored = self.mcp.call("desktop.state")["mail_rows"]
        self.assertEqual([m["subject"] for m in restored[:2]], [m["subject"] for m in initial[:2]])
        self.mcp.batch(click(85, 398), check("folder", "Archive"), check("total", 0))

    def test_delete_undo_failure_has_persistent_retry_and_restores_after_retry(self):
        started = self.mcp.call("desktop.start", persistent=True, mail_actions="slow", undo_failure_once=True)
        print(f"Individual Undo history evidence: {started['artifacts']}", flush=True)
        subject = self.selected_mail_subject()
        self.mcp.batch(key("ctrl+d"), check("action_toast.label", "Deleted 1 message"),
                       {**check("mail_pending", 0), "timeout_ms": 5000}, check("total", 119),
                       click(1340, 874), check("total", 120), check("action_toast.label", "Restored 1 message"),
                       shot("undo-delete-pending"),
                       {**check("bulk.jobs.0.failed", 1), "timeout_ms": 5000}, check("total", 119),
                       check("bulk.jobs.0.uncertain", 0), check("mail_pending", 0),
                       shot("undo-failed-history-recovery"), {"type": "restart"},
                       check("total", 119), check("bulk.jobs.0.failed", 1),
                       click(1330, 36), check("dialog", "BulkHistory"), wait(80), click(700, 490),
                       check("bulk.items.0.status", "failed"), shot("undo-failed-retry-control"))
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            failed = cache.execute("SELECT job,position,receipt,undo,status FROM bulk_items WHERE undo=1").fetchall()
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0][3:], (1, "failed"))
            self.assertIsNotNone(failed[0][2])
        self.mcp.batch(wait(80), click(575, 486),
                       check("bulk.jobs.0.failed", 0),
                       {**check("bulk.jobs.0.restored", 1), "timeout_ms": 5000},
                       check("bulk.jobs.0.remaining", 0), check("total", 120),
                       shot("undo-delete-retried"), key("Escape"), {"type": "restart"},
                       check("total", 120), check("bulk.jobs.0.restored", 1))
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            restored = cache.execute("SELECT job,position,receipt,undo,status FROM bulk_items WHERE undo=1").fetchall()
            self.assertEqual(restored, [(*failed[0][:4], "done")])
        self.assertIn(subject, [m["subject"] for m in self.mcp.call("desktop.state")["mail_rows"]])
        self.mcp.batch(click(85, 438), check("folder", "Trash"), check("total", 0))

    def test_move_undo_from_destination_and_compact_dark_feedback(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        subject = self.selected_mail_subject()
        self.mcp.batch(key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                       type_text("Projects"), key("Return"), check("dialog", None),
                       check("action_toast.label", "Moved 1 message to Projects"),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       click(95, 577), check("folder", "Projects"), check("total", 1),
                       click(1340, 874), check("total", 0), check("bulk.jobs.0.undo_requested", True),
                       check("action_toast.label", "Restored 1 message"),
                       {**check("bulk.jobs.0.restored", 1), "timeout_ms": 5000}, check("mail_pending", 0),
                       check("total", 0), check("notice", None),
                       click(85, 115), check("folder", "INBOX"), check("total", 120),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(80),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       key("ctrl+d"), check("action_toast.label", "Deleted 1 message"),
                       shot("undo-dark-compact-control"), click(800, 594),
                       check("action_toast.label", "Restored 1 message"), check("total", 120),
                       shot("undo-dark-compact-restoring"),
                       {**check("mail_pending", 0), "timeout_ms": 7000}, check("total", 120))
        self.assertIn(subject, [m["subject"] for m in self.mcp.call("desktop.state")["mail_rows"]])

    def test_cross_account_undo_returns_to_original_account_while_settings_remain_usable(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(286, 773), check("cross_account_moves", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(80),
                       key("m"), check("dialog", "Move"), wait(80),
                       click(710, 294), wait(80), click(710, 370), check("fields.move_account", "preview-personal"),
                       click(670, 353), type_text("Archive"), key("Return"), check("dialog", None),
                       check("total", 119), check("action_toast.label", "Archived 1 message"),
                       click(1340, 874), check("total", 120), check("mail_pending", 1),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(286, 773), check("cross_account_moves", False),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       key("ctrl+1"), check("tab", "Mail"), check("total", 120),
                       check("mail_rows.0.account_id", "preview-work"), check("notice", None), shot("undo-cross-account-restored"),
                       click(85, 398), check("folder", "Archive"), check("total", 0))

    def test_read_on_leave_updates_immediately_and_preserves_explicit_unread(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), key("ctrl+1"), check("tab", "Mail"), wait(80),
                       check("mail_rows.0.unread", True), check("mail_pending", 0),
                       click(420,mail_row_y(0)), check("selected", "A little more room to think"), check("unread", True), check("read_candidate", "A little more room to think"),
                       click(420,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       check("mail_rows.0.unread", False), check("mail_rows.1.unread", True),
                       check("mail_pending", 1), shot("read-on-leave-before-save"),
                       {**check("mail_pending", 0), "timeout_ms":5000},
                       click(420,mail_row_y(0)), check("selected", "A little more room to think"),
                       {**check("mail_pending", 0), "timeout_ms":5000},
                       click(740,100), check("unread", True), check("mail_pending",1),
                       click(420,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       {**check("mail_pending", 0), "timeout_ms":5000}, check("mail_rows.0.unread",True),
                       key("ctrl+r"), check("refreshing", True), check("refreshing", False),
                       check("mail_rows.0.unread",True), shot("explicit-unread-survives-leaving"))

    def test_read_on_leave_failure_preserves_folder_and_unread(self):
        self.mcp.call("desktop.start", mail_actions="fail")
        self.mcp.batch(click(420,246), check("selected", "A little more room to think"),
                       click(84,398), check("folder", "Archive"), check("mail_pending",1),
                       {**check("mail_pending",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",1), check("bulk.jobs.0.uncertain",0),
                       check("notice","Open History","contains"), check("folder","Archive"),
                       shot("read-on-leave-failure"), click(84,278), check("folder","INBOX"),
                       check("mail_rows.0.unread",True), check("mail_pending",0))

    def test_read_on_leave_with_arrows_in_unread_filter_keeps_next_selection(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch(click(350,100), wait(100), click(350,155), check("filter","Unread"), check("total",4),
                       click(420,246), check("selected","A little more room to think"), key("Down"),
                       check("selected","Your weekly workspace digest"), check("total",3),
                       check("mail_rows.0.subject","Your weekly workspace digest"), check("mail_pending",1),
                       key("Down"), check("selected","Coffee next Thursday?"), check("total",2),
                       {**check("mail_pending",0),"timeout_ms":5000},
                       check("selected","Coffee next Thursday?"), check("total",2), shot("read-on-leave-unread-navigation"))

    def test_context_read_and_inbox_flag_use_the_clicked_message_during_slow_save(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        self.mcp.batch({"type": "click", "x": 403, "y": mail_row_y(2), "button": 3},
                       check("context_subject", "Coffee next Thursday?"),
                       key("Down"), key("Down"), key("Down"), key("Return"),
                       check("mail_rows.2.unread", False), check("mail_pending", 1),
                       check("mail_rows.0.unread", True), shot("context-read-pending-correct-row"),
                       click(568, mail_row_y(2)), check("mail_rows.2.starred", True),
                       {**check("mail_pending", 0), "timeout_ms": 5000},
                       click(420, mail_row_y(2)), check("selected", "Coffee next Thursday?"),
                       check("unread", False), check("starred", True),
                       shot("context-read-row-flag-committed"))

    def test_shortcut_clear_primary_secondary_and_cancel_capture(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(645, 156),
                       check("settings_tab", "Shortcuts"), shot("shortcut-clear-controls"),
                       click(988, 350), check("shortcuts.Move", ""), check("preferences_saved", True),
                       click(1070, 350), key("alt+m"), check("shortcut_secondary.Move", "Alt+M"),
                       click(1157, 350), check("shortcut_secondary.Move", ""), check("preferences_saved", True),
                       click(905, 350), click(988, 350), key("q"), check("shortcuts.Move", ""),
                       key("ctrl+1"), check("tab", "Mail"), key("m"), wait(80), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), click(905, 350), key("m"),
                       check("shortcuts.Move", "M"), check("preferences_saved", True),
                       key("ctrl+1"), key("m"), check("dialog", "Move"), key("Escape"))

    def test_sidebar_resize_window_size_and_contacts_toast(self):
        # Ready precedes the initial body/layout presentation. Begin the native
        # drag after that presentation, as in the other panel-resize flows.
        self.mcp.batch(check("reader_text_ready", True), wait(150),
                       drag(222, 500, 310, 500), check("sidebar_width", 305, "gte"),
                       check("preferences_saved", True), check("saved_sidebar_width", 305, "gte"),
                       shot("resized-sidebar-light"),
                       {"type": "resize", "width": 1200, "height": 800}, check("window_size", [1200.0, 800.0]),
                       check("preferences_saved", True), check("saved_window_size.width", 1200.0),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(906, 156), check("settings_tab", "Contacts"), shot("contacts-section"),
                       click(590, 323), type_text("friend@example.com, alex@example.com"),
                       click(430, 380), check("contacts", ["friend@example.com", "alex@example.com"]),
                       check("saved_toast", True), check("preferences_saved", True), shot("contacts-saved-toast"),
                       click(1162, 756), check("saved_toast", False),
                       click(400, 156), check("settings_tab", "General"), click(693, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), shot("resized-sidebar-dark"))

    def test_context_menu_survives_mouse_release_and_sync_refresh(self):
        self.mcp.batch(key("ctrl+r"), check("busy", "sync", "contains"),
                       {"type": "click", "x": 403, "y": mail_row_y(2), "button": 3}, check("context_subject", "Coffee next Thursday?"),
                       wait(100), check("context_subject", "Coffee next Thursday?"), check("busy", []),
                       check("context_subject", "Coffee next Thursday?"), shot("context-after-background-refresh"),
                       click(485, 528), check("context_menu", None), check("starred", True),
                       {"type": "click", "x": 403, "y": mail_row_y(2), "button": 3}, check("context_subject", "Coffee next Thursday?"),
                       key("Escape"), check("context_menu", None),
                       {"type": "click", "x": 403, "y": mail_row_y(2), "button": 3}, check("context_subject", "Coffee next Thursday?"),
                       click(1380, 730), check("context_menu", None))

    def open_shared_profiles(self, search_x=1150):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(search_x, 88), key("ctrl+a"), type_text("shared profile"),
                       check("settings_matches.0", "Profiles and sync"), click(480, 289),
                       check("settings_group", "Profiles and sync"),
                       check("profile_sync.loaded", True), wait(100))

    def open_removed_shared_account(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-removal", profile_login=True, empty_profile=True)
        print(f"Shared account removal evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1, "gte"), check("profile_sync.working", False),
                       job(click(375, 665)), check("profile_sync.account_reviews.0.removed", True), check("profile_sync.working", False),
                       {"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":12}, wait(100), shot("profile-account-removed-review"))
        return started

    def test_profile_account_removal_native_keep_is_durable_and_stops_repeated_reviews(self):
        started = self.open_removed_shared_account()
        self.profile_batch(job(click(350, 698)), check("profile_sync.account_reviews", []), check("account_count", 1),
                       check("profile_sync.working", False), shot("profile-removed-account-kept"), {"type":"restart"})
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 0), check("account_count", 1), shot("profile-removed-account-restarted"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(checkpoint["suppressed"], ["50000000-0000-4000-8000-000000000001"])
        self.assertEqual(len(checkpoint["accounts"]), 1)

    def test_profile_account_removal_native_reviews_local_data_and_cancel_keeps_account(self):
        self.open_removed_shared_account()
        self.mcp.batch(click(500, 698), check("dialog", "Removal"), check("removal.messages", 0),
                       check("account_count", 1), shot("profile-removed-account-local-data-review"), key("Escape"),
                       check("dialog", None), check("account_count", 1), shot("profile-removed-account-cancelled"))

    def test_profile_account_removal_native_removes_only_after_confirmation_and_stays_removed(self):
        started = self.open_removed_shared_account()
        self.mcp.batch(click(500, 698), check("dialog", "Removal"), check("removal.messages", 0),
                       check("account_count", 1), shot("profile-removed-account-confirmation"),
                       click(890, 562), check("account_count", 0), check("dialog", None), check("profile_sync.account_reviews", None),
                       shot("profile-removed-account-local-removed"), {"type":"restart"}, check("account_count", 0))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 0), check("account_count", 0), shot("profile-removed-account-stays-removed"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.assertEqual(self.profile_checkpoint(started)["suppressed"], ["50000000-0000-4000-8000-000000000001"])

    def duplicate_address_account_setup(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-connections", profile_login=True, empty_profile=True)
        print(f"Duplicate-address sidebar evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(375, 665)), check("profile_sync.account_reviews.0.name", "Cloud account"), check("profile_sync.working", False),
                       {"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":8}, wait(100),
                       job(click(368, 698)), check("account_count", 2), check("profile_sync.account_reviews", []),
                       check("profile_sync.working", False), key("ctrl+1"), check("tab", "Mail"),
                       check("sidebar_labels", "Cloud account (previous setup)", "contains"),
                       check("sidebar_labels", "Cloud account", "contains"), wait(100))
        return started

    def test_sidebar_duplicate_addresses_distinguish_saved_names_and_controls(self):
        self.duplicate_address_account_setup()
        self.mcp.batch(shot("duplicate-address-account-headings"), click(185, 278), wait(100), shot("duplicate-address-expanded-inboxes"),
                       click(110, 335), check("account", None, "ne"), check("folder", "INBOX"),
                       check("sidebar_focus", True), check("sidebar_index", 1))
        previous = self.mcp.call("desktop.state")["account"]
        self.mcp.batch(click(110, 393), check("account", previous, "ne"), check("sidebar_index", 2))
        current = self.mcp.call("desktop.state")["account"]
        self.mcp.batch(key("Up"), check("sidebar_index", 1), check("account", previous),
                       key("Down"), check("sidebar_index", 2), check("account", current),
                       click(110, 666), check("collapsed_accounts", [previous]), check("sidebar_index", 8),
                       click(110, 666), check("collapsed_accounts", []),
                       key("Down"), check("sidebar_index", 9), key("Return"), check("collapsed_accounts", [current]),
                       key("Return"), check("collapsed_accounts", []), key("Up"), check("sidebar_index", 8),
                       key("Return"), check("collapsed_accounts", [previous]), shot("duplicate-address-keyboard-collapse"),
                       key("Return"), check("collapsed_accounts", []),
                       drag(222, 500, 100, 500), check("sidebar_width", 160), check("preferences_saved", True),
                       check("saved_sidebar_width", 160), wait(100), shot("duplicate-address-narrow-sidebar"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]),
                       check("sidebar_width", 160), wait(150), shot("duplicate-address-compact"))

    def test_profile_account_review_native_adds_shared_connection_and_preserves_previous_setup(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-connections", profile_login=True, empty_profile=True)
        print(f"Account connection review evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(375, 665)), check("profile_sync.account_reviews.0.name", "Cloud account"), check("profile_sync.working", False),
                       {"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":8}, wait(100), shot("profile-account-review-choices"),
                       job(click(368, 698)), check("account_count", 2), check("profile_sync.account_reviews", []),
                       check("profile_sync.working", False), shot("profile-account-review-added"),
                       {"type":"restart"}, check("account_count", 2))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 0), check("profile_sync.cycle.remaining", False), shot("profile-account-review-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        with sqlite3.connect((Path(started["artifacts"])/"fixture.sqlite").as_uri()+"?mode=ro", uri=True) as cache:
            accounts = json.loads(cache.execute("SELECT value FROM kv WHERE key='accounts'").fetchone()[0])
        previous = next(a for a in accounts if a["name"].endswith("(previous setup)"))
        current = next(a for a in accounts if a["id"] != previous["id"])
        self.assertEqual(previous["host"], "imap.example.test")
        self.assertEqual(current["host"], "incoming-new.example.test")
        self.assertIn(previous["id"], checkpoint["local_only"])
        self.assertEqual(list(checkpoint["accounts"]), [current["id"]])
        self.assertIsNone(checkpoint["pending"])

    def test_profile_account_review_native_keeps_local_connection_in_compact_window(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-connections", profile_login=True, empty_profile=True)
        print(f"Compact account connection review evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(375, 665)), check("profile_sync.account_reviews.0.name", "Cloud account"), check("profile_sync.working", False),
                       {"type":"resize", "width":900, "height":640}, wait(100),
                       {"type":"hover", "x":780, "y":500}, {"type":"scroll", "amount":14}, wait(100), shot("profile-account-review-compact-dark"),
                       {"type":"scroll", "amount":-2}, wait(100), shot("profile-account-review-compact-current"),
                       click(550, 490), wait(80), shot("profile-account-review-compact-versions"),
                       click(470, 452), wait(80), shot("profile-account-review-second-version"),
                       job(click(365, 445)), check("profile_sync.account_reviews", []), check("account_count", 1),
                       check("profile_sync.working", False), shot("profile-account-review-local-saved"),
                       {"type":"restart"}, check("account_count", 1))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        connection = next(value for target, value in checkpoint["fields"].items() if target.endswith(":connection"))
        self.assertEqual(connection["remote"]["account"]["host"], "imap.example.test")
        self.assertIsNone(checkpoint["pending"])

    LINK_STUDIO = "80000000-0000-4000-8000-000000000002"
    LINK_PERSONAL = "80000000-0000-4000-8000-000000000003"

    def open_link_reviews(self, dark=False):
        """Populated device imports Home, then two later definitions arrive: one
        exactly matching Design studio and one sharing Personal's address only."""
        started = self.mcp.call("desktop.start", profile_sync="existing-link")
        print(f"Post-enrollment account link evidence: {started['artifacts']}", flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370, 442)), check("profile_sync.profiles.0.name", "Home"),
                       job(click(1130, 494)), check("profile_sync.join_review.name", "Home"),
                       check("profile_sync.join_review.page.0.matches", []), job(click(340, 603)),
                       check("profile_sync.enrollment.selection.ready", True), check("account_count", 3),
                       check("account_reconnect_count", 1), check("profile_sync.working", False), check("dark", False))
        if dark:
            # A local appearance edit after import; the next check publishes it.
            self.mcp.batch(click(292, 156), check("settings_tab", "General"), click(725, 360), check("dark", True),
                           check("preferences_saved", True))
            self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 2), check("profile_sync.working", False),
                       check("account_count", 3), job(click(375, 665)),
                       check("profile_sync.account_reviews.0.link.linkable", True),
                       check("profile_sync.account_reviews.0.link.matches.0.id", "preview-work"),
                       check("profile_sync.account_reviews.1.link.linkable", False),
                       check("profile_sync.account_reviews.1.link.matches.0.id", "preview-personal"),
                       check("profile_sync.working", False), {"type":"hover", "x":1000, "y":780},
                       {"type":"scroll", "amount":6}, wait(100))
        return started

    def test_profile_account_link_native_links_existing_account_and_keeps_mail(self):
        started = self.open_link_reviews()
        total = self.mcp.call("desktop.state")["total"]
        self.profile_batch(shot("profile-account-link-choices"), job(click(365, 456)),
                       check("profile_sync.account_reviews.0.link.matches.0.id", "preview-personal"),
                       check("profile_sync.working", False), check("account_count", 3), check("account_reconnect_count", 1),
                       shot("profile-account-link-linked"), {"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":12},
                       wait(100), shot("profile-account-link-address-only"), job(click(389, 697)),
                       check("profile_sync.account_reviews", []), check("profile_sync.working", False),
                       check("account_count", 3), shot("profile-account-link-kept-local"), {"type":"restart"},
                       check("account_count", 3), key("ctrl+1"), check("tab", "Mail"), check("total", total))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 0), check("profile_sync.cycle.published", 1),
                       check("account_count", 3), check("account_reconnect_count", 1), shot("profile-account-link-restarted"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(checkpoint["accounts"]["preview-work"], self.LINK_STUDIO)
        self.assertEqual(checkpoint["suppressed"], [self.LINK_PERSONAL])
        self.assertEqual(checkpoint["local_only"], ["preview-personal"])
        self.assertIsNone(checkpoint["pending"])
        self.assertEqual(checkpoint["fields"][f"account:{self.LINK_STUDIO}:name"]["remote"]["name"], "Design studio")

    def test_profile_account_link_native_adds_new_account_once_across_restart(self):
        started = self.open_link_reviews()
        self.profile_batch(job(click(360, 501)), check("profile_sync.account_reviews.0.link.matches.0.id", "preview-personal"),
                       check("profile_sync.working", False), check("account_count", 4), check("account_reconnect_count", 2),
                       shot("profile-account-link-added"), {"type":"restart"}, check("account_count", 4),
                       check("account_reconnect_count", 2))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 1), check("account_count", 4), shot("profile-account-link-added-restarted"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        with sqlite3.connect((Path(started["artifacts"])/"fixture.sqlite").as_uri()+"?mode=ro", uri=True) as cache:
            accounts = json.loads(cache.execute("SELECT value FROM kv WHERE key='accounts'").fetchone()[0])
        added = next(a for a in accounts if a["name"] == "Studio (shared)")
        self.assertEqual(added["host"], "imap.example")
        self.assertEqual(checkpoint["accounts"][added["id"]], self.LINK_STUDIO)
        self.assertEqual(sorted(checkpoint["local_only"]), ["preview-personal", "preview-work"])
        self.assertEqual(checkpoint["suppressed"], [])

    def test_profile_account_link_native_keep_local_in_compact_dark_window(self):
        started = self.open_link_reviews(dark=True)
        self.profile_batch(check("profile_sync.cycle.published", 1), {"type":"resize", "width":900, "height":640}, wait(100), {"type":"hover", "x":780, "y":500},
                       {"type":"scroll", "amount":-20}, wait(100), {"type":"scroll", "amount":7}, wait(100),
                       shot("profile-account-link-compact-dark"), {"type":"scroll", "amount":1}, wait(100),
                       job(click(367, 306)), check("profile_sync.working", False),
                       check("profile_sync.account_reviews.0.link.matches.0.id", "preview-personal"), check("account_count", 3),
                       shot("profile-account-link-compact-kept"), {"type":"restart"}, check("account_count", 3))
        self.open_shared_profiles(search_x=650)
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 1), check("account_count", 3), check("account_reconnect_count", 1))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(checkpoint["suppressed"], [self.LINK_STUDIO])
        self.assertEqual(list(checkpoint["accounts"].values()), ["50000000-0000-4000-8000-000000000001"])
        self.assertEqual(sorted(checkpoint["local_only"]), ["preview-personal", "preview-work"])


    def test_profile_setting_review_native_chooses_shared_conflict_and_keeps_choice_after_restart(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-conflict", profile_login=True, empty_profile=True)
        print(f"Profile setting review evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("dark", True),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(370, 607)), check("profile_sync.setting_reviews.0.label", "Appearance"),
                       check("profile_sync.working", False), shot("profile-setting-review-dark"))
        self.profile_batch({"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":4}, wait(100),
                       shot("profile-setting-review-choices"), job(click(355, 643)),
                       check("profile_sync.setting_reviews", []), check("dark", False),
                       check("profile_sync.working", False), shot("profile-setting-review-saved-light"),
                       {"type":"restart"}, check("dark", False), check("account_count", 1))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_sync.cycle.review", 0), check("profile_sync.cycle.remaining", False),
                       shot("profile-setting-review-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(checkpoint["fields"]["setting:appearance"]["remote"]["value"], "Light")
        self.assertEqual(checkpoint["fields"]["setting:appearance"]["remote"]["peer_hint"], "Light")
        self.assertIsNone(checkpoint["pending"])
        self.assertEqual(checkpoint["deferred"], {})

    def test_profile_setting_review_native_keeps_local_choice_in_compact_window(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-conflict", profile_login=True, empty_profile=True)
        print(f"Compact profile setting evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("dark", True),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(370, 607)), check("profile_sync.setting_reviews.0.label", "Appearance"), check("profile_sync.working", False),
                       {"type":"resize", "width":900, "height":640}, wait(100),
                       {"type":"hover", "x":780, "y":500}, {"type":"scroll", "amount":12}, wait(100),
                       shot("profile-setting-review-compact-dark"),
                       click(530, 317), wait(80), click(510, 243), shot("profile-setting-review-dropdown"),
                       job(click(350, 273)), check("profile_sync.setting_reviews", []), check("dark", True),
                       check("profile_sync.working", False), shot("profile-setting-review-local-saved"),
                       {"type":"restart"}, check("dark", True))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(checkpoint["fields"]["setting:appearance"]["remote"]["value"], "Dark")
        self.assertIsNone(checkpoint["pending"])

    def test_profile_setting_review_native_rejects_a_newer_local_preference(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-conflict", profile_login=True, empty_profile=True)
        print(f"Stale native profile review evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("dark", True),
                           background(check("profile_sync.working", False)))
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_sync.cycle.review", 1), check("profile_sync.working", False),
                       job(click(370, 607)), check("profile_sync.setting_reviews.0.label", "Appearance"), check("profile_sync.working", False),
                       click(1150, 88), type_text("appearance"), check("settings_matches.0", "Appearance"),
                       click(480, 289), check("settings_group", "Appearance"), wait(100),
                       click(410, 410), check("dark", False), check("preferences_saved", True))
        self.open_shared_profiles()
        self.profile_batch(check("profile_sync.setting_reviews.0.local", "Dark"),
                       {"type":"hover", "x":1000, "y":780}, {"type":"scroll", "amount":4}, wait(100),
                       job(click(355, 643)), check("profile_sync.error", None, "ne"), check("profile_sync.working", False),
                       check("dark", False), check("notice", "This preference changed while the review was open. Refresh it to keep your newer choice."),
                       shot("profile-setting-review-newer-local-kept"))
        self.assertIn("changed while the review was open", self.mcp.call("desktop.state")["profile_sync"]["error"])
        self.profile_batch(job(click(370, 387)), check("profile_sync.setting_reviews.0.local", "Light"),
                       check("profile_sync.working", False), shot("profile-setting-review-refreshed"),
                       job(click(355, 643)), check("profile_sync.setting_reviews", []),
                       check("profile_sync.error", None), check("dark", False))

    def test_profile_continuous_native_reuses_verified_downloads_after_restart(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-single", profile_login=True, empty_profile=True)
        print(f"Profile cache evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)),
                           background(check("profile_sync.working", False)), check("account_count", 1))
        self.open_shared_profiles()
        before = self.mcp.call("desktop.state")["profile_drive_requests"]
        self.assertGreater(before["media"], 0)
        # Enrolled checks poll the saved change token: no listing, no downloads.
        self.profile_batch(job(click(340, 548)), check("profile_drive_requests.changes", before["changes"] + 1, "gte"),
                       check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_drive_requests.lists", before["lists"]),
                       check("profile_drive_requests.media", before["media"]),
                       check("profile_drive_requests.metadata", before["metadata"]),
                       shot("profile-cache-manual-check"), {"type": "restart"},
                       background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1))
        self.open_shared_profiles()
        reopened = self.mcp.call("desktop.state")["profile_drive_requests"]
        self.profile_batch(job(click(340, 548)), check("profile_drive_requests.changes", reopened["changes"] + 1, "gte"),
                       check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_drive_requests.lists", before["lists"]),
                       check("profile_drive_requests.media", before["media"]),
                       check("profile_drive_requests.metadata", before["metadata"]),
                       check("account_reconnect_count", 1), shot("profile-cache-reopened-check"))

    def test_profile_continuous_native_expired_change_token_falls_back_to_one_full_listing(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-token-expired", profile_login=True, empty_profile=True)
        print(f"Incremental fallback evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 1),
                           check("tab", "Mail"), background(check("account_count", 2)),
                           check("account_reconnect_count", 2), check("tooltips", True),
                           background(check("profile_sync.working", False)), check("profile_sync.error", None))
        recovered = self.mcp.call("desktop.state")["profile_drive_requests"]
        # Discovery listed once; the rejected token forced exactly one more.
        self.assertEqual(recovered["lists"] - recovered["scoped_lists"], 2)
        self.assertEqual(recovered["scoped_lists"], 1)
        self.assertGreaterEqual(recovered["changes"], 3)
        self.open_shared_profiles()
        self.profile_batch(job(click(340, 548)), check("profile_drive_requests.changes", recovered["changes"] + 1, "gte"),
                       check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_drive_requests.lists", recovered["lists"]),
                       check("profile_drive_requests.media", recovered["media"]),
                       check("profile_drive_requests.metadata", recovered["metadata"]),
                       check("account_count", 2), shot("profile-incremental-fallback-check"), {"type": "restart"},
                       background(check("profile_sync.enrollment.selection.ready", True)), check("account_count", 2))
        self.open_shared_profiles()
        reopened = self.mcp.call("desktop.state")["profile_drive_requests"]
        self.profile_batch(job(click(340, 548)), check("profile_drive_requests.changes", reopened["changes"] + 1, "gte"),
                       check("profile_sync.working", False), check("profile_sync.error", None),
                       check("profile_drive_requests.lists", recovered["lists"]),
                       check("profile_drive_requests.media", recovered["media"]),
                       check("tooltips", True), shot("profile-incremental-fallback-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        checkpoint = self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]), 2)
        self.assertEqual(checkpoint["fields"]["setting:tooltips"]["remote"]["value"], True)

    def test_profile_continuous_native_receives_new_account_and_preferences_in_background(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-updates",profile_login=True,empty_profile=True)
        print(f"Continuous remote evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready",True)),check("dark",True),
                           check("account_count",1),check("tab","Mail"),shot("profile-continuous-before"))
        self.open_shared_profiles()
        self.profile_batch(shot("profile-continuous-controls"),key("ctrl+1"),check("tab","Mail"),
                       background(check("account_count",2)),check("account_reconnect_count",2),check("tooltips",True),
                       background(check("profile_sync.working",False)),check("profile_sync.error",None),
                       check("profile_sync.cycle.review",0),check("tab","Mail"),shot("profile-continuous-received"),{"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("account_count",2),check("tooltips",True),shot("profile-continuous-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),2)
        self.assertEqual(checkpoint["fields"]["setting:tooltips"]["remote"]["value"],True)

    def test_profile_continuous_native_publishes_local_settings_and_retains_them_on_restart(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-single",profile_login=True,empty_profile=True)
        print(f"Continuous local evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready",True)),check("tooltips",False),
                       key("ctrl+comma"),check("tab","Preferences"),wait(80),click(1150,88),
                       type_text("tooltip"),check("settings_matches",["Tooltips"]),click(500,289),
                       check("settings_group","Tooltips"),wait(100),click(288,342),
                       check("tooltips",True),check("preferences_saved",True))
        self.open_shared_profiles()
        self.profile_batch(job(click(340,548)),check("profile_sync.cycle.published",1),
                       check("profile_sync.working",False),check("profile_sync.cycle.review",0),
                       shot("profile-continuous-local-published"),{"type":"restart"},check("tooltips",True))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(checkpoint["fields"]["setting:tooltips"]["remote"]["value"],True)
        self.assertIsNone(checkpoint["pending"])
        self.assertEqual(checkpoint["deferred"],{})

    def test_profile_continuous_native_received_changes_remain_visible_when_local_upload_fails(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-upload-failure",profile_login=True,empty_profile=True)
        print(f"Continuous partial-failure evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready",True)),key("ctrl+comma"),
                       check("tab","Preferences"),wait(80),click(1150,88),type_text("tooltip"),
                       check("settings_matches",["Tooltips"]),click(500,289),check("settings_group","Tooltips"),
                       wait(100),click(288,342),check("tooltips",True),check("preferences_saved",True))
        self.open_shared_profiles()
        self.profile_batch(job(click(340,548)),check("profile_sync.error",None,"ne"),
                       check("profile_sync.working",False),check("account_count",2),
                       check("account_reconnect_count",2),shot("profile-continuous-partial-failure"),
                       key("ctrl+1"),check("tab","Mail"),check("account_count",2),{"type":"restart"},
                       check("account_count",2),check("tooltips",True))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),2)
        self.assertIsNone(checkpoint["pending"])
        histories=[p for p in (Path(started["artifacts"])/"profile-sync").glob("*.sqlite") if len(p.stem)==64]
        self.assertEqual(len(histories),1)
        with sqlite3.connect(histories[0].as_uri()+"?mode=ro",uri=True) as history:
            self.assertEqual(history.execute("SELECT queued FROM state").fetchone()[0],1)

    def test_profile_continuous_native_offline_check_can_retry_without_losing_local_accounts(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-update-failure",profile_login=True,empty_profile=True)
        print(f"Continuous retry evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready",True)),check("account_count",1))
        self.open_shared_profiles()
        self.profile_batch(job(click(340,548)),check("profile_sync.working",False))
        self.mcp.batch(shot("profile-continuous-offline"),check("account_count",1))
        self.assertIsNotNone(self.mcp.call("desktop.state")["profile_sync"]["error"])
        self.mcp.batch(key("ctrl+1"),check("tab","Mail"))
        self.open_shared_profiles()
        self.profile_batch(job(click(340,548)),check("profile_sync.error",None),check("account_count",2),
                       check("profile_sync.working",False),shot("profile-continuous-retry"))

    def open_synced_passwords(self, search_x=1150):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(search_x, 88), key("ctrl+a"), type_text("synced password"),
                       check("settings_matches", ["Profiles and sync"]), click(480, 289),
                       check("settings_group", "Profiles and sync"),
                       check("profile_sync.loaded", True), wait(100))

    def assert_no_synced_passwords(self, started, secrets, keychain_holds=True):
        """Only the fictional keychain may hold a synced password: never the
        workspace cache, profile journals, logs or harness observations."""
        root = Path(started["artifacts"])
        keychain = root / "fixture-keychain.json"
        held = keychain.read_text(encoding="utf-8")
        self.assertEqual(all(secret in held for secret in secrets), keychain_holds)
        scanned = 0
        for path in root.rglob("*"):
            if not path.is_file() or path == keychain or path.suffix == ".webp":
                continue
            data = path.read_bytes()
            scanned += 1
            for secret in secrets:
                self.assertNotIn(secret.encode(), data, f"{path.relative_to(root)} contains a synced password")
        self.assertTrue((root / "fixture.sqlite").exists() and any(root.glob("app*.log")))
        self.assertGreater(scanned, 5)

    def test_profile_passwords_native_first_device_publishes_and_turning_off_removes_them(self):
        started = self.mcp.call("desktop.start", profile_sync="empty", profile_passwords="ready")
        print(f"Password publication evidence: {started['artifacts']}", flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370, 442)), check("profile_sync.review", 0), click(540, 482), key("ctrl+a"),
                       type_text("Personal"), job(click(360, 570)), check("profile_sync.enrollment.selection.ready", True),
                       check("profile_sync.working", False), check("profile_sync.options.passwords", False),
                       check("profile_drive_credentials.vaults", 0), wait(150), shot("profile-passwords-off-light"),
                       click(288, 735), check("profile_sync.options.passwords", True),
                       # Drive state is durable; a later periodic pass only confirms it.
                       background(check("profile_drive_credentials.vaults", 1)),
                       background(check("profile_sync.working", False)), check("profile_drive_credentials.keys", 1),
                       check("profile_drive_credentials.plaintext", False),
                       check("profile_sync.passwords.failed", 0), wait(150), shot("profile-passwords-published-light"),
                       click(288, 735), check("profile_sync.options.passwords", False),
                       background(check("profile_drive_credentials.vaults", 0)),
                       background(check("profile_sync.working", False)), check("profile_drive_credentials.keys", 0),
                       check("notice", "Passwords from this device were removed from your Google account"),
                       wait(150), shot("profile-passwords-withdrawn-light"), {"type": "restart"})
        self.open_synced_passwords()
        self.mcp.batch(check("profile_sync.options.passwords", False), check("profile_drive_credentials.vaults", 0),
                       check("account_count", 2), shot("profile-passwords-off-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.assert_no_synced_passwords(started, ("fixture-studio-password", "fixture-personal-password"))

    def test_profile_passwords_native_second_device_imports_after_a_connection_test(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-passwords", profile_login=True,
                                empty_profile=True, profile_passwords="ready")
        print(f"Password import evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)),
                       background(check("profile_sync.working", False)),
                       check("account_count", 1), check("account_reconnect_count", 1), check("dark", True),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(1150, 88), key("ctrl+a"),
                       type_text("appearance"), check("settings_matches.0", "Appearance"), click(480, 289),
                       check("settings_group", "Appearance"), wait(100), click(423, 410), check("dark", False),
                       check("preferences_saved", True))
        self.open_synced_passwords()
        self.profile_batch(check("profile_sync.options.passwords", False), wait(100), shot("profile-passwords-import-before-light"),
                       click(288, 788), check("profile_sync.options.passwords", True),
                       background(check("account_reconnect_count", 0)),
                       background(check("profile_sync.working", False)),
                       check("profile_drive_credentials.keys", 1), check("profile_drive_credentials.vaults", 1),
                       check("profile_drive_credentials.plaintext", False),
                       check("notice", "Synced passwords saved for 1 account"),
                       wait(150), shot("profile-passwords-imported-light"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900.0, 640.0]),
                       click(650, 88), key("ctrl+a"), type_text("appearance"), check("settings_matches.0", "Appearance"),
                       click(480, 289), check("settings_group", "Appearance"), wait(100), click(555, 410),
                       check("dark", True), check("preferences_saved", True))
        self.open_synced_passwords(650)
        self.profile_batch({"type": "hover", "x": 600, "y": 400}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("profile-passwords-imported-compact-dark"), {"type": "restart"},
                       background(check("profile_sync.enrollment.selection.ready", True)), check("account_reconnect_count", 0))
        self.open_synced_passwords(650)
        self.mcp.batch(check("profile_sync.options.passwords", True), check("account_reconnect_count", 0),
                       {"type": "hover", "x": 600, "y": 400}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("profile-passwords-imported-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.assert_no_synced_passwords(started, ("fixture-cloud-incoming", "fixture-cloud-smtp"))

    def test_profile_passwords_native_rejected_import_keeps_reconnect_and_offers_retry(self):
        started = self.mcp.call("desktop.start", profile_sync="existing-passwords", profile_login=True,
                                empty_profile=True, profile_passwords="reject")
        print(f"Rejected password import evidence: {started['artifacts']}", flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.ready", True)),
                       background(check("profile_sync.working", False)), check("account_reconnect_count", 1))
        self.open_synced_passwords()
        failed = "A synced password did not connect, so nothing was changed on this device."
        self.profile_batch(click(288, 788), check("profile_sync.options.passwords", True),
                       background(check("notice", failed)),
                       background(check("profile_sync.working", False)), check("account_reconnect_count", 1),
                       # Sync now holds the failed revision instead of testing it again.
                       job(click(340, 548)), check("profile_sync.passwords.held", 2),
                       check("profile_sync.working", False), check("account_reconnect_count", 1),
                       {"type": "hover", "x": 700, "y": 600}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("profile-passwords-rejected"))
        # Only the explicit retry tests the pair again.
        self.profile_batch(click(380, 799), check("profile_sync.working", True),
                       background(check("profile_sync.working", False)),
                       check("profile_sync.passwords.failed", 1), check("account_reconnect_count", 1),
                       check("notice", failed), {"type": "restart"},
                       background(check("profile_sync.enrollment.selection.ready", True)))
        self.open_synced_passwords()
        self.profile_batch(job(click(340, 548)), check("profile_sync.passwords.held", 2),
                       check("profile_sync.working", False), check("account_reconnect_count", 1),
                       {"type": "hover", "x": 700, "y": 600}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("profile-passwords-rejected-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.assert_no_synced_passwords(started, ("fixture-cloud-incoming", "fixture-cloud-smtp"), keychain_holds=False)

    def test_profile_login_native_new_device_automatically_imports_one_complete_profile(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-single",profile_login=True,empty_profile=True)
        print(f"Automatic profile evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.enrollment.selection.name","Home")),
                       background(check("profile_sync.enrollment.selection.ready",True)),
                       background(check("profile_sync.working",False)),
                       check("account_count",1),check("account_reconnect_count",1),check("dark",True),
                       check("tab","Mail"),check("notice","Home imported · 1 account · 2 preferences · reconnect accounts in Preferences"),
                       shot("profile-login-auto-imported"),{"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.enrollment.selection.name","Home"),
                       check("account_count",1),check("account_reconnect_count",1),
                       check("profile_sync.offer",False),check("profile_sync.working",False),
                       shot("profile-login-auto-reopened"))

    def test_profile_login_native_first_setup_can_be_declined_and_enabled_later(self):
        started=self.mcp.call("desktop.start",profile_sync="empty",profile_login=True)
        print(f"Profile login opt-out evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.offer",True)),check("profile_sync.review",0),
                           check("tab","Mail"),shot("profile-login-offer"))
        self.mcp.batch(click(1104,866),check("tab","Preferences"),check("settings_group","Profiles and sync"),wait(100))
        self.mcp.batch(check("profile_sync.review",0),click(490,570),
                       check("profile_sync.options.discover_on_login",False),check("profile_sync.saving",False),
                       check("profile_sync.offer",False),shot("profile-login-declined"),{"type":"restart"},
                       check("profile_sync.loaded",True),check("profile_sync.login_pending",False),
                       check("profile_sync.working",False),check("profile_sync.offer",False))
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.options.discover_on_login",False),
                       click(289,494),check("profile_sync.options.discover_on_login",True),
                       check("profile_sync.review",0),shot("profile-login-enabled-again"))

    def test_profile_login_native_multiple_profiles_require_a_choice_on_empty_device(self):
        started=self.mcp.call("desktop.start",profile_sync="existing",profile_login=True,empty_profile=True)
        print(f"Profile login picker evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.offer",True)),check("profile_sync.profiles.1.name","Work"),
                           check("profile_sync.enrollment.selection",None),check("account_count",0),
                           check("tab","Mail"),shot("profile-login-multiple-offer"))
        self.mcp.batch(click(1240,866),check("tab","Preferences"),check("settings_group","Profiles and sync"),wait(100))
        self.profile_batch(job(click(1130,545)),check("profile_sync.join_review.name","Work"),
                       shot("profile-login-choice-review"),job(click(340,566)),
                       check("profile_sync.enrollment.selection.name","Work"),
                       check("profile_sync.enrollment.selection.ready",True),check("profile_sync.offer",False))

    def test_profile_login_native_existing_workspace_keeps_accounts_until_review(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-single",profile_login=True)
        print(f"Populated profile login evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.offer",True)),check("profile_sync.profiles.0.name","Home"),
                           check("profile_sync.enrollment.selection",None),check("account_count",2),
                           check("dark",False),check("tab","Mail"),shot("profile-login-existing-workspace"))
        self.open_shared_profiles()
        self.profile_batch(job(click(1130,494)),check("profile_sync.join_review.name","Home"),
                       job(click(340,606)),check("profile_sync.enrollment.selection.ready",True),
                       check("account_count",3),check("account_reconnect_count",1),
                       shot("profile-login-reviewed-import"))

    def test_profile_login_native_compact_dark_prompt_dismissal_does_not_interrupt_mail(self):
        started=self.mcp.call("desktop.start",profile_sync="empty",profile_login=True,width=900,height=640)
        print(f"Compact login evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.offer",True)),key("ctrl+comma"),check("tab","Preferences"),
                       click(563,366),check("dark",True),check("preferences_saved",True),
                       key("ctrl+1"),check("tab","Mail"),shot("profile-login-compact-dark"),
                       click(668,586),check("profile_sync.offer",False),
                       check("profile_sync.options.discover_on_login",False),check("profile_sync.saving",False),
                       click(380,mail_row_y(1)),check("selected","Your weekly workspace digest"),
                       shot("profile-login-compact-dismissed"))

    def test_profile_login_native_failure_retry_and_close_during_discovery(self):
        self.mcp.call("desktop.start",profile_sync="fail-once",profile_login=True)
        self.profile_batch(background(check("profile_sync.error","503","contains")),check("profile_sync.working",False),
                           check("profile_sync.offer",True),check("profile_sync.enrollment.selection",None),
                           shot("profile-login-failed"))
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.review",0),check("profile_sync.error",None),
                           shot("profile-login-retried"))
        started=self.mcp.call("desktop.start",profile_sync="hold-list",profile_login=True)
        print(f"Held login discovery evidence: {started['artifacts']}",flush=True)
        self.profile_batch(background(check("profile_sync.working",True)),click(400,mail_row_y(1)),
                       check("selected","Your weekly workspace digest"),shot("profile-login-held-navigation"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)

    def test_profile_join_link_native_reuses_existing_account_and_survives_restart(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-matching")
        print(f"Profile account linking evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       job(click(1130,494)),check("profile_sync.join_review.name","Home"),
                       check("profile_sync.join_review.page.0.matches.0.id","preview-work"),
                       check("account_count",2),shot("profile-account-link-review"),
                       click(580,558),wait(80),shot("profile-account-link-options"),click(580,520),
                       check("profile_sync.join_review.links.50000000-0000-4000-8000-000000000001","preview-work"),
                       shot("profile-account-link-chosen"),job(click(340,664)),
                       check("profile_sync.enrollment.selection.ready",True),check("account_count",2),
                       check("account_reconnect_count",0),check("profile_sync.error",None),
                       check("dark",True),key("ctrl+1"),check("tab","Mail"),
                       check("total",120),shot("profile-account-link-keeps-mail"),{"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.enrollment.selection.name","Home"),check("account_count",2),
                       check("account_reconnect_count",0),shot("profile-account-link-restarted"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(checkpoint["accounts"],{"preview-work":"50000000-0000-4000-8000-000000000001"})
        self.assertEqual(checkpoint["local_only"],["preview-personal"])

    def test_profile_join_link_native_matching_account_can_be_added_separately(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-matching")
        print(f"Separate matching account evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       job(click(1130,494)),check("profile_sync.join_review.page.0.matches.0.id","preview-work"),
                       check("profile_sync.join_review.links",{}),shot("profile-matching-add-separately"),
                       job(click(340,664)),check("profile_sync.enrollment.selection.ready",True),
                       check("account_count",3),check("account_reconnect_count",1),
                       check("profile_sync.error",None),{"type":"restart"},check("account_count",3),
                       check("account_reconnect_count",1))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),1)
        self.assertNotIn("preview-work",checkpoint["accounts"])
        self.assertEqual(checkpoint["local_only"],["preview-personal","preview-work"])

    def test_profile_join_link_native_compact_dark_choices(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-matching",width=900,height=640)
        print(f"Compact account linking evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(80),click(563,366),
                       check("dark",True),check("preferences_saved",True))
        self.open_shared_profiles(search_x=650)
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       job(click(800,494)),check("profile_sync.join_review.name","Home"),
                       {"type":"hover","x":780,"y":500},{"type":"scroll","amount":12},wait(100),
                       shot("profile-account-link-compact-dark"),click(580,414),wait(80),
                       shot("profile-account-link-compact-options"),click(580,376),
                       check("profile_sync.join_review.links.50000000-0000-4000-8000-000000000001","preview-work"),
                       wait(80),shot("profile-account-link-compact-chosen"),job(click(310,518)),
                       check("profile_sync.enrollment.selection.ready",True),check("account_count",2),
                       check("account_reconnect_count",0),check("profile_sync.error",None),
                       shot("profile-account-link-compact-applied"))

    def test_profile_join_link_native_account_pages_keep_reviewed_choices(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-many")
        print(f"Account review pages evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       job(click(1130,494)),check("profile_sync.join_review.accounts",12),
                       click(580,558),wait(80),click(580,520),
                       check("profile_sync.join_review.links.50000000-0000-4000-8000-000000000001","preview-work"),
                       {"type":"hover","x":1050,"y":780},{"type":"scroll","amount":24},wait(100),
                       shot("profile-account-pages-first"),click(550,729),
                       check("profile_sync.join_review.offset",8),
                       check("profile_sync.join_review.page.0.name","Shared account 09"),
                       check("profile_sync.join_review.links.50000000-0000-4000-8000-000000000001","preview-work"),
                       wait(100),shot("profile-account-pages-next"),click(350,711),
                       check("profile_sync.join_review.offset",0),check("profile_sync.join_review.page.0.name","Cloud account"),
                       check("profile_sync.join_review.links.50000000-0000-4000-8000-000000000001","preview-work"),
                       {"type":"hover","x":1050,"y":780},{"type":"scroll","amount":24},wait(100),
                       shot("profile-account-pages-choice-retained"),job(click(340,814)),
                       check("profile_sync.enrollment.selection.ready",True),check("account_count",13),
                       check("account_reconnect_count",11),check("profile_sync.error",None),{"type":"restart"},
                       check("account_count",13),check("account_reconnect_count",11))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),12)
        self.assertEqual(checkpoint["accounts"]["preview-work"],"50000000-0000-4000-8000-000000000001")
        self.assertEqual(checkpoint["local_only"],["preview-personal"])

    def test_profile_sync_native_existing_profile_review_import_and_restart(self):
        started=self.mcp.call("desktop.start",profile_sync="existing")
        print(f"Existing profile evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       check("profile_sync.profiles.1.name","Work"),shot("profile-existing-choices"),
                       job(click(1130,494)),check("profile_sync.join_review.name","Home"),
                       check("profile_sync.join_review.accounts",1),check("account_count",2),
                       shot("profile-existing-review"),job(click(340,619)),
                       check("profile_sync.enrollment.selection.name","Home"),
                       check("profile_sync.enrollment.selection.ready",True),check("account_count",3),
                       check("account_reconnect_count",1),check("dark",True),check("tooltips",False),check("profile_sync.error",None),
                       shot("profile-existing-imported"),{"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.enrollment.selection.name","Home"),check("account_count",3),
                       check("account_reconnect_count",1),check("dark",True),shot("profile-existing-reopened"),
                       click(350,720),check("settings_group","Your accounts"),shot("profile-account-reconnect"),
                       click(1065,520),check("dialog","Account"),check("fields.email","cloud@example.test"),
                       check("fields.host","imap.example.test"),check("fields.smtp_host","smtp.example.test"),
                       check("fields.incoming_security","Tls"),check("fields.smtp_security","StartTls"),
                       shot("profile-account-reconnect-wizard"),key("Escape"),check("dialog",None))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),1)
        self.assertEqual(len(checkpoint["local_only"]),2)
        self.assertEqual(checkpoint["fields"]["setting:appearance"]["local"]["value"],"Dark")
        self.assertIsNone(checkpoint["pending"])

    def profile_checkpoint(self, started):
        database=Path(started["artifacts"])/"fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro",uri=True) as cache:
            row=cache.execute("SELECT value FROM kv WHERE key='profile_replication_v1'").fetchone()
            self.assertIsNotNone(row,"Native enrollment must save its reconciliation checkpoint")
            return json.loads(row[0])

    def test_profile_sync_native_existing_unsupported_account_keeps_local_data_and_allows_other_profile(self):
        started=self.mcp.call("desktop.start",profile_sync="existing-unsupported")
        print(f"Unsupported profile evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       job(click(1130,494)),check("profile_sync.error","additional connection fields","contains"),
                       check("profile_sync.working",False),check("profile_sync.join_review",None),
                       check("profile_sync.enrollment.selection",None),check("account_count",2),check("dark",False),
                       shot("profile-unsupported-account"),key("ctrl+1"),check("tab","Mail"))
        self.open_shared_profiles()
        self.profile_batch(job(click(1130,545)),check("profile_sync.join_review.name","Work"),
                       check("profile_sync.join_review.accounts",0),check("profile_sync.error",None),
                       shot("profile-unsupported-recovery"))

    def profile_not_ready_scenario(self, mode):
        started=self.mcp.call("desktop.start",profile_sync=mode)
        print(f"Profile initialization evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(job(click(370,442)),check("profile_sync.profiles.0.name","Home"),
                       check("profile_sync.profiles.0.initialized",False),
                       check("profile_sync.profiles.1.initialized",True),
                       shot("profile-initialization-required"),click(1130,494),wait(80),
                       check("profile_sync.join_review",None),check("profile_sync.enrollment.selection",None),
                       check("account_count",2),check("dark",False),
                       job(click(1130,545)),check("profile_sync.join_review.name","Work"),
                       shot("profile-complete-alternative"),job(click(340,566)),
                       check("profile_sync.enrollment.selection.name","Work"),
                       check("profile_sync.enrollment.selection.ready",True),check("account_count",2),
                       check("profile_sync.error",None),shot("profile-complete-imported"))

    def test_profile_sync_native_incomplete_setup_cannot_be_imported(self):
        self.profile_not_ready_scenario("existing-incomplete")

    def test_profile_sync_native_legacy_format_requires_review_without_losing_local_data(self):
        self.profile_not_ready_scenario("existing-legacy")

    def test_profile_sync_native_existing_compact_dark_review_and_cancel(self):
        started=self.mcp.call("desktop.start",profile_sync="existing",width=900,height=640)
        print(f"Compact profile evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),click(563,366),
                       check("dark",True),check("preferences_saved",True))
        self.open_shared_profiles(650)
        self.profile_batch(click(288,371),check("profile_sync.options.accounts",False),check("profile_sync.saving",False),
                       job(click(370,442)),check("profile_sync.profiles.1.name","Work"),shot("profile-existing-compact-choices"),
                       job(click(802,545)),check("profile_sync.join_review.name","Work"),check("profile_sync.join_review.accounts",0),
                       shot("profile-existing-compact-review"),click(421,566),
                       check("profile_sync.join_review",None),check("profile_sync.enrollment.selection",None),
                       check("account_count",2),check("dark",True),
                       job(click(370,442)),check("profile_sync.profiles.1.name","Work"),
                       job(click(802,545)),check("profile_sync.join_review.name","Work"),
                       job(click(318,566)),check("profile_sync.enrollment.selection.name","Work"),
                       check("profile_sync.enrollment.selection.ready",True),check("dark",False),
                       check("account_count",2),check("account_reconnect_count",0),shot("profile-existing-settings-imported"),
                       click(266,408),check("profile_sync.options.enabled",False),check("profile_sync.saving",False),
                       {"type":"restart"})
        self.open_shared_profiles(650)
        self.mcp.batch(check("profile_sync.options.enabled",False),check("profile_sync.options.accounts",False),
                       check("profile_sync.enrollment.selection.name","Work"),check("account_count",2),
                       shot("profile-existing-disabled-reopened"))

    def test_profile_sync_native_first_device_review(self):
        started=self.mcp.call("desktop.start", profile_sync="held-upload")
        print(f"First profile checkpoint evidence: {started['artifacts']}",flush=True)
        self.open_shared_profiles()
        self.profile_batch(check("profile_sync.available", True), shot("profile-sync-controls-light"),
                       job(click(370, 442)), check("profile_sync.review", 0),
                       shot("profile-sync-create-review"), click(540, 482), key("ctrl+a"),
                       type_text("Personal M"), check("dialog", None), click(360, 570),
                       check("profile_sync.working", True), check("profile_upload_held", True),
                       key("ctrl+1"), check("tab", "Mail"),
                       check("profile_sync.working", True), key("Down"),
                       {"type":"assert", "path":"profile_upload_held", "value":True},
                       {"type":"release_profile_upload"},
                       check("profile_sync.enrollment.selection.ready", True),
                       check("profile_sync.enrollment.selection.name", "Personal M"),
                       check("profile_sync.error", None), check("tab", "Mail"))
        self.open_shared_profiles()
        self.mcp.batch(shot("profile-sync-first-copy-saved"), {"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.enrollment.selection.name", "Personal M"),
                       check("profile_sync.enrollment.selection.ready", True), shot("profile-sync-reopened"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"],0)
        checkpoint=self.profile_checkpoint(started)
        self.assertEqual(len(checkpoint["accounts"]),2)
        self.assertEqual(checkpoint["local_only"],[])
        # Every key in profile_sync::metadata::SETTINGS.
        self.assertEqual(sorted(t for t in checkpoint["fields"] if t.startswith("setting:")),
                         [f"setting:{key}" for key in ("appearance","cross_account_moves","desktop_badges",
                          "foreign_move_folders","group_conversations","help_icons","image_policy",
                          "reply_display","reply_include_original","tooltips","unified_inbox")])
        self.assertIsNone(checkpoint["pending"])

    def test_profile_sync_native_failure_retry_and_opt_out(self):
        self.mcp.call("desktop.start", profile_sync="fail-once")
        self.open_shared_profiles()
        self.profile_batch(job(click(370, 442)), check("profile_sync.error", "503", "contains"),
                       check("profile_sync.working", False), shot("profile-sync-discovery-failed"),
                       job(click(370, 442)), check("profile_sync.review", 0), check("profile_sync.error", None),
                       click(490, 570), check("profile_sync.review", None),
                       check("profile_sync.enrollment.selection", None), shot("profile-sync-opted-out"))

    def test_profile_sync_native_stop_keeps_options_and_close_interrupts_read(self):
        self.mcp.call("desktop.start", profile_sync="hold-list")
        self.open_shared_profiles()
        self.mcp.batch(click(370, 442), check("profile_sync.working", True),
                       click(288, 371), check("profile_sync.options.accounts", False),
                       check("profile_sync.saving", False), check("profile_sync.working", False),
                       shot("profile-sync-options-stop"), {"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.options.accounts", False),
                       click(370, 442), check("profile_sync.working", True),
                       {"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.options.accounts", False), check("profile_sync.working", False),
                       shot("profile-sync-close-reopened"))

    def test_profile_sync_native_invalid_local_state_keeps_close_and_navigation_available(self):
        self.mcp.call("desktop.start", profile_sync="invalid-local")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(1150, 88), type_text("shared profile"), check("settings_search", "shared profile"),
                       check("settings_matches.0", "Profiles and sync"), click(480, 289),
                       check("profile_sync.error", None, "ne"), check("profile_sync.loaded", False),
                       wait(100), click(288, 371), check("profile_sync.options.accounts", True),
                       check("profile_sync.saving", False), shot("profile-sync-invalid-local"),
                       {"type":"restart"}, check("tab", "Mail"),
                       click(400,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       shot("profile-sync-invalid-reopened-mail"), key("ctrl+comma"),
                       check("tab", "Preferences"), wait(80), click(1150, 88),
                       key("ctrl+a"), type_text("shared profile"), check("settings_search", "shared profile"),
                       check("settings_matches.0", "Profiles and sync"), click(480, 289),
                       check("profile_sync.loaded", False), check("profile_sync.error", None, "ne"),
                       shot("profile-sync-invalid-reopened"))

    def test_profile_sync_native_close_during_upload_resumes_original_profile(self):
        self.mcp.call("desktop.start", profile_sync="slow-upload")
        self.open_shared_profiles()
        self.profile_batch(job(click(370, 442)), check("profile_sync.review", 0),
                       click(360, 570), check("profile_sync.enrollment.options.enabled", True),
                       check("profile_sync.working", True), {"type":"restart"})
        self.open_shared_profiles()
        self.profile_batch(check("profile_sync.enrollment.selection.ready", False),
                       check("profile_sync.working", False), shot("profile-sync-resume-after-close"),
                       job(click(345, 545)), check("profile_sync.enrollment.selection.ready", True),
                       check("profile_sync.error", None), shot("profile-sync-resumed-receipt"),
                       click(288, 408), check("profile_sync.options.enabled", False),
                       check("profile_sync.saving", False), {"type":"restart"})
        self.open_shared_profiles()
        self.mcp.batch(check("profile_sync.options.enabled", False),
                       check("profile_sync.enrollment.selection.ready", True),
                       click(288, 408), check("profile_sync.options.enabled", True),
                       check("profile_sync.saving", False), shot("profile-sync-enabled-again"))

    def test_profile_sync_native_compact_dark_rapid_options(self):
        self.mcp.call("desktop.start", profile_sync="empty", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366),
                       check("dark", True), check("preferences_saved", True))
        self.open_shared_profiles(650)
        self.profile_batch(shot("profile-sync-compact-dark"),
                       click(288, 371), click(288, 371), click(288, 371),
                       check("profile_sync.options.accounts", False), background(check("profile_sync.saving", False)),
                       job(click(370, 442)), check("profile_sync.review", 0),
                       shot("profile-sync-compact-review"), key("ctrl+1"), check("tab", "Mail"),
                       {"type":"restart"})
        self.open_shared_profiles(650)
        self.mcp.batch(check("profile_sync.options.accounts", False), check("dark", True),
                       shot("profile-sync-compact-options-reopened"))

    def open_database_transfer(self, search_x=1150):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(search_x, 88), type_text("database transfer"),
                       check("settings_matches", ["Database transfer"]), click(480, 289),
                       check("settings_group", "Database transfer"), wait(100))

    def exported_database_fixture(self, directory):
        destination = directory / "import-source.sqlite"
        self.mcp.batch(click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(destination)},
                       check("database_transfer.saved", str(destination)), check("database_transfer.phase", None))
        return destination

    def open_profiles(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(1150, 88), key("ctrl+a"), type_text("profile workspace"),
                       check("settings_matches", ["Profiles"]), click(480, 289),
                       check("settings_group", "Profiles"), check("profiles.busy", False), wait(100))

    def test_database_import_profile_review_rename_and_restart_preserve_both_workspaces(self):
        started = self.mcp.call("desktop.start", persistent=True)
        directory = Path(started["artifacts"])
        print(f"Database import profile evidence: {directory}", flush=True)
        self.open_database_transfer()
        source = self.exported_database_fixture(directory)
        self.mcp.batch(key("ctrl+1"), check("tab", "Mail"), key("r"), check("composer.visible", True),
                       check("focused_input", "compose-body"), type_text("Only in the original profile."),
                       check("draft_count", 1), key("ctrl+comma"), check("tab", "Preferences"), wait(100),
                       click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(source)}, check("database_import.phase", "Review"),
                       shot("database-import-review-light"), click(560, 600), key("ctrl+a"), type_text("Work copy"),
                       check("database_import.name", "Work copy"), key("Return"),
                       check("database_import.phase", None), check("database_import.registered", True),
                       check("database_import.error", None), check("profiles.total", 2), shot("database-import-saved"))
        imported = self.mcp.call("desktop.state")["database_import"]["saved"]
        imported_path = directory / "profiles" / imported / "shep.sqlite"
        with sqlite3.connect(f"file:{imported_path}?mode=ro", uri=True) as copied:
            self.assertEqual(copied.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            drafts_row = copied.execute("SELECT value FROM kv WHERE key='drafts'").fetchone()
            drafts = json.loads(drafts_row[0]) if drafts_row else []
            self.assertFalse(any("Only in the original profile." in draft["body"] for draft in drafts))
        self.open_profiles()
        state = self.mcp.call("desktop.state")
        index = next(i for i, profile in enumerate(state["profiles"]["rows"]) if profile["id"] == imported)
        self.mcp.batch(shot("database-profiles-before-switch"), click(465, 437 + index * 78),
                       check("profiles.editing.name", "Work copy"), wait(80), shot("database-profile-rename-editor"), click(570, 412 + index * 78),
                       key("ctrl+a"), type_text("Renamed copy"), check("profiles.editing.name", "Renamed copy"),
                       key("Return"), check("profiles.editing", None), check("profiles.busy", False))
        state = self.mcp.call("desktop.state")
        index = next(i for i, profile in enumerate(state["profiles"]["rows"]) if profile["id"] == imported)
        self.mcp.batch(click(360, 437 + index * 78), check("profiles.next", imported),
                       check("profiles.current", "legacy"), shot("database-profile-next-launch"),
                       {"type":"restart"}, check("profiles.current", imported), check("draft_count", 0),
                       check("total", 120), shot("database-import-reopened"))
        self.open_profiles()
        state = self.mcp.call("desktop.state")
        index = next(i for i, profile in enumerate(state["profiles"]["rows"]) if profile["id"] == "legacy")
        self.mcp.batch(click(360, 437 + index * 78), check("profiles.next", "legacy"),
                       {"type":"restart"}, check("profiles.current", "legacy"), check("draft_count", 1),
                       check("draft_body", "Only in the original profile.", "contains"), shot("database-original-profile-preserved"))

    def test_database_import_cancel_invalid_file_and_review_cleanup(self):
        started = self.mcp.call("desktop.start", persistent=True)
        directory = Path(started["artifacts"])
        print(f"Database import recovery evidence: {directory}", flush=True)
        self.open_database_transfer()
        source = self.exported_database_fixture(directory)
        broken = directory / "broken.sqlite"
        broken.write_bytes(b"This is not a SQLite database.")
        reserved = directory / "reserved-credential.sqlite"
        with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as original, sqlite3.connect(reserved) as invalid:
            original.backup(invalid)
            invalid.execute("UPDATE kv SET value=json_set(value,'$[0].id','google-oauth') WHERE key='accounts'")
        self.mcp.batch(click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file"}, check("database_import.phase", None),
                       click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(broken)}, check("database_import.phase", None),
                       check("database_import.error", "readable SQLite", "contains"), shot("database-import-invalid-file"),
                       click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(reserved)}, check("database_import.phase", None),
                       check("database_import.error", "reserved credential identifier", "contains"),
                       check("profiles.total", 1), shot("database-import-reserved-credential-rejected"),
                       click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(source)}, check("database_import.phase", "Review"),
                       shot("database-import-retry-review"), click(453, 730), check("database_import.phase", None),
                       check("profiles.total", 1), shot("database-import-review-cancelled"))
        self.assertEqual(list(directory.glob(".shep-import-*")), [])
        self.assertEqual(broken.read_bytes(), b"This is not a SQLite database.")
        self.assertTrue(source.exists())

    def test_database_import_pending_delivery_requires_review_and_never_sends_it(self):
        started = self.mcp.call("desktop.start", persistent=True, outgoing_mail=True)
        directory = Path(started["artifacts"])
        print(f"Database import pending actions evidence: {directory}", flush=True)
        self.open_database_transfer()
        source = self.exported_database_fixture(directory)
        self.mcp.batch(click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(source)}, check("database_import.phase", "Review"),
                       shot("database-import-pending-review"), click(560, 600), key("Return"),
                       check("database_import.phase", "Review"), check("database_import.reviewed", False),
                       click(326, 771), check("database_import.phase", "Review"),
                       click(310, 738), check("database_import.reviewed", True),
                       click(360, 771), check("database_import.phase", None), check("database_import.registered", True),
                       shot("database-import-pending-kept"))
        identity = self.mcp.call("desktop.state")["database_import"]["saved"]
        with sqlite3.connect(f"file:{directory / 'profiles' / identity / 'shep.sqlite'}?mode=ro", uri=True) as copied:
            records = [json.loads(row[0]) for row in copied.execute("SELECT data FROM outgoing")]
            self.assertTrue(any(record["delivery"] == "Uncertain" for record in records))
            self.assertFalse(any(record["delivery"] == "Submitting" for record in records))
            self.assertGreater(copied.execute("SELECT count(*) FROM imported_operations WHERE kind='outgoing'").fetchone()[0], 0)

    def test_database_import_held_copy_keeps_mail_usable_and_cleans_up_on_close(self):
        started = self.mcp.call("desktop.start", persistent=True, held_database_import=True)
        directory = Path(started["artifacts"])
        print(f"Database import held-copy evidence: {directory}", flush=True)
        self.open_database_transfer()
        source = self.exported_database_fixture(directory)
        self.mcp.batch(click(373, 527), check("database_import.phase", "Choosing"),
                       {"type":"choose_file", "path":str(source)}, check("database_import.phase", "Copying"),
                       shot("database-import-copying"), key("ctrl+1"), check("tab", "Mail"), wait(100),
                       click(400,mail_row_y(1)), check("selected", "Your weekly workspace digest"), key("r"),
                       check("composer.visible", True), check("focused_input", "compose-body"),
                       type_text("Keep editing while importing."), check("draft_count", 1),
                       check("database_import.phase", "Copying"), shot("database-import-pending-editor"),
                       {"type":"restart"}, check("database_import.phase", None), check("draft_count", 1),
                       check("profiles.total", 1), check("profiles.current", "legacy"), shot("database-import-close-restarted"))
        self.assertEqual(list(directory.glob(".shep-import-*")), [])
        self.assertTrue(source.exists())

    def test_database_import_compact_dark_review_and_catalog_export_protection(self):
        started = self.mcp.call("desktop.start", persistent=True, width=900, height=640)
        directory = Path(started["artifacts"])
        print(f"Database import compact evidence: {directory}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366),
                       check("dark", True), check("preferences_saved", True))
        self.open_database_transfer(650)
        source = self.exported_database_fixture(directory)
        self.mcp.batch(shot("database-import-compact-before"), click(373, 544),
                       check("database_import.phase", "Choosing"), {"type":"choose_file", "path":str(source)},
                       check("database_import.phase", "Review"), shot("database-import-compact-review-top"),
                       {"type":"hover", "x":800, "y":520}, {"type":"scroll", "amount":6}, wait(100),
                       shot("database-import-compact-review-bottom"), click(500, 387), key("ctrl+a"),
                       type_text("Portable dark"), check("database_import.name", "Portable dark"), key("Return"),
                       check("database_import.phase", None), check("database_import.registered", True),
                       check("profiles.total", 2), shot("database-import-compact-saved"),
                       {"type":"hover", "x":800, "y":480}, {"type":"scroll", "amount":-12}, wait(100),
                       click(373, 445), check("database_transfer.phase", "Choosing"),
                       {"type":"choose_file", "save":True, "path":str(directory / "profiles.sqlite")},
                       check("database_transfer.phase", None), check("database_transfer.error", "profile catalog", "contains"),
                       shot("database-import-catalog-protected-dark"))
        with sqlite3.connect(f"file:{directory / 'profiles.sqlite'}?mode=ro", uri=True) as catalog:
            self.assertEqual(catalog.execute("SELECT count(*) FROM profiles WHERE ready=1").fetchone()[0], 2)

    def test_database_export_native_file_picker_and_complete_snapshot(self):
        started = self.mcp.call("desktop.start", persistent=True)
        directory = Path(started["artifacts"])
        destination = directory / "whole-workspace.sqlite"
        print(f"Database export evidence: {directory}", flush=True)
        self.mcp.batch(key("r"), check("composer.visible", True),
                       check("focused_input", "compose-body"), type_text("Unsent database export draft."),
                       check("editor", "Unsent database export draft.", "contains"))
        self.open_database_transfer()
        self.mcp.batch(shot("database-export-light"), click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(destination)},
                       check("database_transfer.saved", str(destination)), check("database_transfer.phase", None),
                       check("database_transfer.error", None), shot("database-export-saved"))
        with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as exported:
            self.assertEqual(exported.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertGreaterEqual(exported.execute("SELECT count(*) FROM messages WHERE length(raw)>0").fetchone()[0], 120)
            accounts = json.loads(exported.execute("SELECT value FROM kv WHERE key='accounts'").fetchone()[0])
            self.assertEqual(len(accounts), 2)
            drafts = json.loads(exported.execute("SELECT value FROM kv WHERE key='drafts'").fetchone()[0])
            self.assertTrue(any("Unsent database export draft." in draft["body"] for draft in drafts))
        self.assertFalse(Path(str(destination) + "-wal").exists())
        self.mcp.batch(key("ctrl+1"), check("tab", "Mail"), shot("database-export-mail-continues"))

    def test_database_export_cancel_picker_and_protect_live_database_compact_dark(self):
        started = self.mcp.call("desktop.start", persistent=True, width=900, height=640)
        directory = Path(started["artifacts"])
        print(f"Database export recovery evidence: {directory}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True))
        self.open_database_transfer(650)
        self.mcp.batch(shot("database-export-compact-dark"), click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file"}, check("database_transfer.phase", None), check("database_transfer.saved", None),
                       click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(directory / "fixture.sqlite")},
                       check("database_transfer.error", "caches", "contains"), check("database_transfer.phase", None),
                       shot("database-export-live-cache-protected"))
        destination = directory / "retry.sqlite"
        self.mcp.batch(click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(destination)},
                       check("database_transfer.saved", str(destination)), check("database_transfer.error", None),
                       shot("database-export-retried-dark"), key("ctrl+1"), check("tab", "Mail"), check("total", 120))
        with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as exported:
            preferences = json.loads(exported.execute("SELECT value FROM kv WHERE key='preferences'").fetchone()[0])
            self.assertEqual(preferences["appearance"], "Dark")

    def test_database_export_cancel_and_close_during_real_copy_keep_mail_usable(self):
        started = self.mcp.call("desktop.start", persistent=True, held_database_export=True)
        directory = Path(started["artifacts"])
        destination = directory / "cancelled.sqlite"
        print(f"Held database export evidence: {directory}", flush=True)
        self.open_database_transfer()
        self.mcp.batch(click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(destination)},
                       check("database_transfer.phase", "Copying"), shot("database-export-pending"),
                       key("ctrl+1"), check("tab", "Mail"), wait(100), click(400,mail_row_y(1)), check("selected", "Your weekly workspace digest"),
                       key("r"), check("composer.visible", True), check("focused_input", "compose-body"),
                       type_text("Keep editing while exporting."), check("draft_count", 1),
                       check("database_transfer.phase", "Copying"), shot("database-export-pending-editor"),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(100),
                       click(449, 436), check("database_transfer.phase", None), check("database_transfer.saved", None),
                       check("notice", "Database export cancelled"), shot("database-export-cancelled"))
        self.assertFalse(destination.exists())
        self.assertEqual(list(directory.glob(".shep-export-*")), [])
        self.mcp.batch(click(379, 433), check("database_transfer.phase", "Choosing"),
                       {"type": "choose_file", "save": True, "path": str(destination)},
                       check("database_transfer.phase", "Copying"), {"type": "restart"},
                       check("database_transfer.phase", None), check("draft_count", 1),
                       check("total", 120), shot("database-export-close-restarted"))
        self.assertFalse(destination.exists())
        self.assertEqual(list(directory.glob(".shep-export-*")), [])

    def search_setting(self, query, section, control, search_x=1150):
        self.mcp.batch(click(search_x, 88), key("ctrl+a"), type_text(query),
                       check("settings_search", query), check("settings_matches.0", section),
                       check("settings_match_controls.0", control))

    def assert_setting_outline(self, name, directory, dismiss=None):
        """The revealed control shows an accent outline that clears on input or after its timeout."""
        self.mcp.batch(check("settings_reveal.outline", None, "ne"), shot(f"{name}-outline"))
        outline = self.mcp.call("desktop.state")["settings_reveal"]["outline"]
        self.mcp.batch(*([dismiss] if dismiss else []), check("settings_reveal.outline", None),
                       wait(120), shot(f"{name}-outline-cleared"))
        if dismiss and dismiss.get("type") == "scroll":
            return
        x, y, width, _ = (round(value) for value in outline)
        # The outline's top edge, away from its rounded corners.
        strip = f"{max(width - 24, 8)}x2+{x + 12}+{y}"
        def pixels(capture):
            return subprocess.check_output(["convert", str(directory / f"{capture}.webp"),
                                            "-crop", strip, "-depth", "8", "rgb:-"])
        shown, cleared = pixels(f"{name}-outline"), pixels(f"{name}-outline-cleared")
        difference = sum(abs(a - b) for a, b in zip(shown, cleared)) / len(shown)
        self.assertGreater(difference, 20, f"No outline drawn in {name}")
        self.assertLessEqual(max(cleared) - min(cleared), 24, f"Outline pixels left behind in {name}")

    def test_settings_search_reveals_and_focuses_individual_controls(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80))
        self.search_setting("check for new mail", "Mail & performance", "Check for new mail")
        self.mcp.batch(shot("settings-control-result"), click(480, 289),
                       check("settings_group", "Mail & performance"), check("settings_search", ""),
                       check("settings_reveal.state", "revealed"), check("settings_reveal.focused", True))
        self.assert_setting_outline("settings-control-field", self.artifacts)
        self.mcp.batch(key("ctrl+a"), type_text("30"), click(1352, 88),
                       check("mail_check_seconds", 30), check("preferences_saved", True),
                       shot("settings-control-field-saved"))
        self.search_setting("print message", "Keyboard shortcuts", "Print message")
        self.mcp.batch(check("settings_reveal", None), click(480, 289),
                       check("settings_group", "Keyboard shortcuts"), check("settings_tab", "Shortcuts"),
                       check("settings_reveal.state", "revealed"), check("settings_reveal.focused", False),
                       check("settings_reveal.top", 200, "gte"), check("settings_reveal.top", 880, "lte"),
                       shot("settings-control-shortcut-row"))
        self.assert_setting_outline("settings-control-shortcut-row", self.artifacts, key("shift"))
        self.search_setting("clear image exceptions", "Privacy", "Clear image exceptions")
        self.mcp.batch(click(480, 289), check("settings_tab", "Privacy"),
                       check("settings_reveal.state", "revealed"), shot("settings-control-privacy"))
        self.assert_setting_outline("settings-control-button", self.artifacts,
                                    {"type": "scroll", "amount": 1})
        # A broader query still names the control that matches most of its words.
        self.search_setting("shared profile", "Profiles and sync", "Check for shared profiles after Google sign-in")
        self.mcp.batch(click(480, 289), check("settings_tab", "Accounts"),
                       check("settings_reveal.state", "revealed"), shot("settings-control-broad"))
        self.search_setting("backups", "Backups", None)
        self.mcp.batch(click(480, 289), check("settings_group", "Backups"), check("settings_reveal", None),
                       click(1150, 88), type_text("qzxvjkwp"), check("settings_matches", []),
                       check("settings_match_controls", []), shot("settings-control-no-results"))

    def test_settings_search_reveal_compact_dark_scrolls_clicks_and_reports_missing(self):
        directory = Path(self.mcp.call("desktop.start", width=900, height=640)["artifacts"])
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       check("backup_accounts", False))
        control = "Include account passwords in the encrypted backup"
        self.search_setting("include account passwords", "Backups", control, search_x=650)
        self.mcp.batch(shot("settings-control-compact-results"), click(450, 289),
                       check("settings_group", "Backups"), check("settings_reveal.control", control),
                       check("settings_reveal.state", "revealed"),
                       check("settings_reveal.top", 200, "gte"), check("settings_reveal.top", 600, "lte"))
        top = round(self.mcp.call("desktop.state")["settings_reveal"]["top"])
        self.assert_setting_outline("settings-control-compact-checkbox", directory)
        self.mcp.batch(shot("settings-control-compact-scrolled"), click(270, top + 8),
                       check("backup_accounts", True), shot("settings-control-compact-clicked"))
        self.search_setting("backup passphrase", "Backups", "Backup passphrase", search_x=650)
        self.mcp.batch(click(450, 289), check("settings_reveal.state", "revealed"),
                       check("settings_reveal.focused", True), check("dark", True),
                       shot("settings-control-compact-focused"))
        self.search_setting("retry google cleanup", "Google connection", "Retry Google cleanup", search_x=650)
        self.mcp.batch(click(450, 289), check("settings_group", "Google connection"),
                       check("settings_reveal.state", "missing"), shot("settings-control-compact-missing"),
                       click(650, 88), type_text("qzxvjkwp"), check("settings_matches", []),
                       shot("settings-control-compact-no-results"))

    def test_preferences_catalogue_ranking_and_cross_tab_navigation(self):
        for dark, compact in [(False, False), (True, False), (True, True)]:
            started = self.mcp.call("desktop.start")
            print(f"Preferences catalogue evidence: {started['artifacts']}", flush=True)
            self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"))
            if dark:
                self.mcp.batch(click(690,366), check("dark", True))
            if compact:
                self.mcp.batch({"type":"resize", "width":900, "height":640}, check("window_size", [900,640]))
            search_x = 650 if compact else 1150
            for query, section in [("apperance", "Appearance"), ("dark mode", "Appearance"),
                                   ("mail check interval", "Mail & performance"), ("reply history", "Reading and layout"),
                                   ("synced passwords", "Profiles and sync"), ("retention", "Backups"),
                                   ("sftp fingerprint", "Backups"), ("S3 region", "Backups"),
                                   ("FTP security", "Backups"), ("SMTP username", "Your accounts")]:
                self.mcp.batch(click(search_x,88), key("ctrl+a"), type_text(query),
                               check("settings_matches.0", section), check("dark", dark))
            self.mcp.batch(click(search_x,88), key("ctrl+a"), type_text("appearance"),
                           check("settings_matches.0", "Appearance"),
                           check("settings_matches", "Profiles and sync", "contains"),
                           shot("settings-ranked-cross-tab"), click(450,289), check("settings_group", "Appearance"),
                           check("settings_search", ""), check("dark", dark), shot("settings-ranked-destination"),
                           click(search_x,88), type_text("qzxvjkwp"), check("settings_matches", []), shot("settings-no-results"))

    def test_search_abbreviations_open_settings_and_prioritise_mail_phrases(self):
        for compact, dark in ((False, False), (True, True)):
            started = self.mcp.call("desktop.start", search_mail=True, persistent=True)
            print(f"Abbreviation demo {compact}/{dark}: {started['artifacts']}", flush=True)
            if dark:
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                               click(690,366), check("dark", True), key("ctrl+1"))
            if compact:
                self.mcp.batch({"type":"resize", "width":900, "height":640}, wait(100))
            self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                           type_text("release planning"), check("query", "release planning"), check("sort", "Relevance"),
                           check("selected", "Release planning notes"),
                           shot(f"abbreviation-phrase-{compact}-{dark}"),
                           key("ctrl+comma"), check("tab", "Preferences"))
            search_x = 650 if compact else 1150
            for query, section in (("ntfctns", "Notifications"), ("prf", "Profiles")):
                self.mcp.batch(click(search_x,88), type_text(query),
                               check("settings_search", query), check("settings_matches.0", section),
                               shot(f"abbreviation-{query}-{compact}-{dark}"),
                               click(450,289), check("settings_group", section),
                               check("settings_search", ""), check("dark", dark))
                if section == "Profiles":
                    self.mcp.batch(check("profiles.busy", False), check("profiles.total", 1, "gte"),
                                   check("profiles.error", None))
                self.mcp.batch(shot(f"abbreviation-{query}-destination-{compact}-{dark}"))

    def test_preferences_search_and_tooltip_options(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(1150, 88), type_text("tooltip"),
                       check("settings_matches", ["Tooltips"]), shot("settings-search-results"),
                       click(500, 289), check("settings_group", "Tooltips"), shot("tooltip-settings"),
                       click(288, 342), check("tooltips", False), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type": "hover", "x": 651, "y": 100}, wait(550), shot("all-tooltips-disabled"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(288, 342), check("tooltips", True),
                       click(288, 379), check("shortcut_tooltips", False), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type": "hover", "x": 651, "y": 100}, wait(550), shot("tooltip-without-shortcut"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(288, 379), check("shortcut_tooltips", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type": "hover", "x": 651, "y": 100}, wait(550), shot("tooltip-primary-only"),
                       {"type": "hover", "x": 90, "y": 112}, wait(550), shot("no-labeled-control-tooltip"))
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(650, 88), type_text("font"), check("settings_matches", ["Reading and layout"]), shot("settings-search-compact-dark"),
                       click(450, 289), check("settings_group", "Reading and layout"), shot("settings-font-search-destination"))

    def help_tip(self, topic, **expected):
        """The drawn help icon for `topic`, once the observed frame matches `expected`."""
        deadline = time.monotonic() + 5
        while True:
            drawn = self.mcp.call("desktop.state").get("help_tips") or []
            entry = next((entry for entry in drawn if entry["id"] == topic), None)
            if entry and all(entry.get(field) == value for field, value in expected.items()):
                return entry
            if time.monotonic() > deadline:
                self.fail(f"{topic} never matched {expected}: {entry}")
            time.sleep(0.05)

    def help_icon_centre(self, topic):
        """Icon bounds are content coordinates, equal to window ones before scrolling."""
        entry = self.help_tip(topic)
        self.assertIsNotNone(entry, f"{topic} is not drawn")
        x, y, width, height = entry["icon"]
        return round(x + width / 2), round(y + height / 2)

    def assert_help_tip_inside(self, topic, width, height):
        entry = self.help_tip(topic)
        if entry["tip"] is None:
            deadline = time.monotonic() + 5
            while entry["tip"] is None and time.monotonic() < deadline:
                time.sleep(0.05)
                entry = self.help_tip(topic)
        self.assertIsNotNone(entry["tip"], f"{topic} tip is not drawn")
        x, y, tip_width, tip_height = entry["tip"]
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + tip_width, width)
        self.assertLessEqual(y + tip_height, height)

    def open_settings_group(self, query, group, search_x=1150):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(search_x, 88), key("ctrl+a"), type_text(query),
                       check("settings_matches.0", group), click(450, 289),
                       check("settings_group", group), wait(100))

    def test_settings_help_mouse_hover_click_and_keyboard_focus_light(self):
        self.open_settings_group("system tray", "System tray")
        self.mcp.batch(check("help_tips.0.id", "help-close-to-tray"), check("help_tips.0.tip", None))
        x, y = self.help_icon_centre("help-close-to-tray")
        self.mcp.batch({"type": "hover", "x": x, "y": y}, check("help_tips.0.hovered", True),
                       check("help_tips.0.tip", None, "ne"), wait(100), shot("help-close-to-tray-hover-light"))
        self.assert_help_tip_inside("help-close-to-tray", 1440, 920)
        self.mcp.batch({"type": "hover", "x": 1300, "y": 820}, check("help_tips.0.tip", None),
                       check("tray.enabled", True),
                       # Clicking pins the help without toggling the setting beside it.
                       click(x, y), {"type": "hover", "x": 1300, "y": 820},
                       check("help_tips.0.focused", True), check("help_tips.0.tip", None, "ne"),
                       check("tray.enabled", True), shot("help-close-to-tray-pinned-light"),
                       click(1300, 820), check("help_tips.0.focused", False), check("help_tips.0.tip", None),
                       # Keyboard: Tab from the settings search reaches the help icon.
                       click(1150, 88), wait(80), key("Tab"),
                       check("help_tips.0.focused", True), check("help_tips.0.tip", None, "ne"),
                       wait(100), shot("help-close-to-tray-keyboard-light"),
                       key("Escape"), check("help_tips.0.focused", False), check("help_tips.0.tip", None))
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), wait(100))
        for topic in ("help-backup-compression", "help-backup-encryption"):
            x, y = self.help_icon_centre(topic)
            self.mcp.batch({"type": "hover", "x": x, "y": y})
            self.help_tip(topic, hovered=True)
            self.assert_help_tip_inside(topic, 1440, 920)
            self.mcp.batch(shot(f"{topic}-hover-light"))

    def test_settings_help_keyboard_reveal_in_compact_dark_general(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       wait(100), click(650, 88), wait(80))
        # General draws these three help icons in this order; Tab reaches each
        # in turn and scrolls it into view. Earlier icons may scroll out of the
        # drawn list, so look each one up by its id.
        for topic in ("help-cross-account-moves", "help-foreign-move-folders", "help-check-interval"):
            self.mcp.batch(key("Tab"))
            self.help_tip(topic, focused=True)
            self.assert_help_tip_inside(topic, 900, 640)
            self.mcp.batch(wait(100), shot(f"{topic}-focus-compact-dark"))
        self.mcp.batch(key("Escape"))
        self.assertIsNone(self.help_tip("help-check-interval", focused=False)["tip"])
        self.open_settings_group("system tray", "System tray", search_x=650)
        x, y = self.help_icon_centre("help-close-to-tray")
        self.mcp.batch({"type": "hover", "x": x, "y": y}, check("help_tips.0.hovered", True),
                       wait(100), shot("help-close-to-tray-hover-compact-dark"))
        self.assert_help_tip_inside("help-close-to-tray", 900, 640)

    def test_settings_help_icons_have_their_own_setting_separate_from_tooltips(self):
        self.mcp.call("desktop.start", persistent=True)
        self.open_settings_group("system tray", "System tray")
        x, y = self.help_icon_centre("help-close-to-tray")
        self.open_settings_group("help icons", "Tooltips")
        self.mcp.batch(check("help_icons", True), shot("help-icons-setting-light"),
                       click(288, 416), check("help_icons", False), check("tooltips", True),
                       check("preferences_saved", True))
        self.open_settings_group("system tray", "System tray")
        self.mcp.batch(check("help_tips", []), {"type": "hover", "x": x, "y": y}, wait(150),
                       check("help_tips", []), click(1150, 88), wait(80), key("Tab"), wait(120),
                       check("help_tips", []), shot("help-hidden-with-help-icons-off"))
        self.mcp.call("desktop.restart")
        self.open_settings_group("system tray", "System tray")
        self.mcp.batch(check("help_icons", False), check("help_tips", []))
        # Turning icon tooltips off leaves the help icons working.
        self.open_settings_group("question mark", "Tooltips")
        self.mcp.batch(click(288, 416), check("help_icons", True), click(288, 342),
                       check("tooltips", False), check("preferences_saved", True))
        self.mcp.call("desktop.restart")
        self.open_settings_group("system tray", "System tray")
        self.mcp.batch(check("tooltips", False), check("help_icons", True),
                       check("help_tips.0.id", "help-close-to-tray"))
        x, y = self.help_icon_centre("help-close-to-tray")
        self.mcp.batch({"type": "hover", "x": x, "y": y})
        self.help_tip("help-close-to-tray", hovered=True)
        self.assert_help_tip_inside("help-close-to-tray", 1440, 920)
        self.mcp.batch(shot("help-shown-with-tooltips-off"))

    def test_settings_help_synced_passwords_hover(self):
        self.mcp.call("desktop.start", profile_sync="empty", profile_passwords="ready")
        self.open_shared_profiles()
        self.profile_batch(job(click(370, 442)), check("profile_sync.review", 0), click(540, 482), key("ctrl+a"),
                           type_text("Personal"), job(click(360, 570)), check("profile_sync.enrollment.selection.ready", True),
                           check("profile_sync.working", False), wait(150))
        x, y = self.help_icon_centre("help-synced-passwords")
        self.mcp.batch({"type": "hover", "x": x, "y": y})
        self.help_tip("help-synced-passwords", hovered=True)
        self.assert_help_tip_inside("help-synced-passwords", 1440, 920)
        self.mcp.batch(shot("help-synced-passwords-hover-light"), check("profile_sync.options.passwords", False))

    def test_inbox_context_menu_targets_clicked_message(self):
        self.mcp.batch({"type": "click", "x": 403, "y": mail_row_y(2), "button": 3},
                       check("context_subject", "Coffee next Thursday?"), shot("inbox-context-light"),
                       click(485, 518), check("context_menu", None),
                       click(403, mail_row_y(2)), check("selected", "Coffee next Thursday?"), check("starred", True),
                       {"type": "click", "x": 403, "y": mail_row_y(2), "button": 3}, check("context_subject", "Coffee next Thursday?"),
                       key("Escape"), check("context_menu", None),
                       key("shift+F10"), check("context_subject", "Coffee next Thursday?"),
                       key("Return"), check("full_reader", True), key("Escape"), check("full_reader", False),
                       {"type": "click", "x": 403, "y": mail_row_y(2), "button": 3}, check("context_subject", "Coffee next Thursday?"),
                       click(486, 558), check("dialog", "Move"), check("focused_input", "folder-search"),
                       type_text("Archive"), key("Return"), check("dialog", None), check("total", 119),
                       click(85, 398), check("folder", "Archive"), check("selected", "Coffee next Thursday?"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), click(403,mail_row_y(0)),
                       check("sidebar_focus",False), key("shift+F10"),
                       check("context_subject", "Coffee next Thursday?"), shot("inbox-context-dark"),
                       click(1400, 700), check("context_menu", None))

    def test_inbox_context_compact_and_reply_target(self):
        self.mcp.call("desktop.stop")
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch({"type": "click", "x": 357, "y": mail_row_y(2), "button": 3},
                       check("context_subject", "Coffee next Thursday?"), shot("inbox-context-compact"),
                       click(442, 275), check("composer.visible", True), check("compose_fields.to", "Sophie Williams <hello2@example.com>"),
                       check("compose_fields.subject", "Re: Coffee next Thursday?"), shot("context-reply-target"),
                       key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), shot("contacts-tabs-compact"))

    def test_email_text_selection_and_copy(self):
        self.mcp.batch(check("reader_text_ready", True),
                       drag(701, 333, 765, 333), check("reader_selected_text", "Hey Alex", "contains"),
                       key("ctrl+c"), shot("selected-email-text"),
                       key("ctrl+k"), check("focused_input", "search"), key("ctrl+v"), check("query", "Hey Alex", "contains"),
                       key("ctrl+a"), key("BackSpace"), check("total", 120), key("Escape"),
                       double_click(420, 243), check("full_reader", True), check("reader_text_ready", True),
                       click(500, 410), key("ctrl+a"), check("reader_selected_text", "Design lead", "contains"),
                       key("ctrl+c"), shot("full-reader-selectable"), key("m"), check("dialog", "Move"),
                       key("Escape"), check("dialog", None), key("Escape"), check("full_reader", False),
                       key("ctrl+comma"), check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), drag(701, 333, 765, 333),
                       check("reader_selected_text", "Hey Alex", "contains"), shot("selected-email-text-dark"))

    def test_documentation_screenshots(self):
        self.mcp.batch(check("selected", "A little more room to think"),
                       {"type": "hover", "x": 1430, "y": 910}, wait(400), shot("docs-mail-light"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(690, 366), check("dark", True),
                       key("ctrl+2"), check("tab", "Calendar"),
                       {"type": "hover", "x": 1430, "y": 910}, wait(400), shot("docs-calendar-dark"))

    def test_layout_gallery(self):
        self.mcp.batch(shot("compact-mail-header"), key("ctrl+comma"), check("tab", "Preferences"), shot("preferences-general"),
                       click(645, 156), check("settings_tab", "Shortcuts"), shot("shortcuts-layout"),
                       key("ctrl+1"), check("tab", "Mail"), key("c"), check("composer.visible", True), shot("compose-layout"), key("Escape"), check("dialog", None),
                       key("m"), check("dialog", "Move"), shot("move-layout"), key("Escape"), check("dialog", None),
                       key("ctrl+2"), check("tab", "Calendar"), click(1340, 45), check("dialog", "Event"), shot("event-layout"), key("Escape"), check("dialog", None),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), key("ctrl+k"), check("focused_input", "search"), type_text("prototype"), check("total", 1), key("Escape"), check("dialog", None),
                       check("reply_count", 1), check("attachment_count", 4), shot("reply-layout"))

    def test_bulk_ten_of_large_mailbox_projects_with_held_provider_capacity(self):
        started = self.mcp.call("desktop.start", selection_mailbox=True, held_provider_slots=True)
        print(f"Large mailbox action evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(check("total", 100000),
                       {"type": "click", "x": 400, "y": mail_row_y(0), "modifiers": ["ctrl"]},
                       check("mail_selection.mode", True), check("mail_selection.drawn", True),
                       {"type": "click", "x": 400, "y": mail_row_y(9), "modifiers": ["shift"]},
                       check("mail_selection.count", 10))
        self.wait_for_background("rebasing the 100,000-message selection",
                                 lambda state: state_value(state, "mail_selection.pending") is False,
                                 LARGE_SELECTION_SECONDS)
        self.mcp.batch(click(696, 100), check("dialog", "BulkReview"), check("bulk.review_count", 10),
                       shot("large-mailbox-review-ready"), key("Return"),
                       check("dialog", None), check("total", 99990),
                       check("action_toast.label", "Deleted 10 messages"),
                       check("bulk.jobs.0.total", 10), check("bulk.jobs.0.completed", 0),
                       shot("large-mailbox-confirmed-before-provider"), click(1327, 872),
                       check("total", 100000), check("bulk.jobs.0.undo_requested", True),
                       check("store_truth.agrees", True), check("drawn_rows.consistent", True),
                       shot("large-mailbox-immediate-undo"))

    def test_bulk_ten_delete_reviews_and_projects_before_pending_read_finishes(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Pending read bulk evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("unread", True), click(740,100), check("unread",False),
                       {"type":"click","x":400,"y":mail_row_y(0),"modifiers":["ctrl"]},
                       check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       {"type":"click","x":400,"y":mail_row_y(9),"modifiers":["shift"]},
                       check("mail_selection.count",10), check("mail_selection.pending",False),
                       key("ctrl+d"), check("dialog","BulkReview"), check("bulk.review_count",10),
                       {"type":"assert","path":"mail_pending","value":1},
                       key("Return"), check("dialog",None), check("total",110),
                       check("action_toast.label","Deleted 10 messages"),
                       {"type":"assert","path":"mail_pending","value":1},
                       check("bulk.staging",None),
                       shot("bulk-ten-delete-before-read-finishes"),
                       {**check("mail_pending",0),"timeout_ms":5000}, check("bulk.staging",None))
        for completed in range(1, 11):
            self.mcp.batch({**check("bulk.jobs.0.completed",completed,"gte"),"timeout_ms":5000})
        self.mcp.batch(check("bulk.jobs.0.remaining",0), check("bulk.jobs.0.failed",0),
                       check("total",110), shot("bulk-ten-delete-background-complete"))

    def test_bulk_pending_read_undo_before_admission_in_dark(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Deferred bulk Undo evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab","Preferences"), wait(80),
                       click(690,366), check("dark",True), key("ctrl+1"), check("tab","Mail"),
                       check("unread",True), click(740,100), check("unread",False),
                       {"type":"click","x":400,"y":mail_row_y(0),"modifiers":["ctrl"]},
                       check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       {"type":"click","x":400,"y":mail_row_y(1),"modifiers":["shift"]},
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       key("ctrl+d"), check("dialog","BulkReview"), check("bulk.review_count",2),
                       key("Return"), check("dialog",None), check("total",118),
                       {"type":"assert","path":"mail_pending","value":1},
                       check("bulk.staging",None),
                       click(1340,874), check("total",120), check("action_toast.label","Restored 2 messages"),
                       {"type":"assert","path":"mail_pending","value":1}, check("bulk.staging",None),
                       shot("bulk-dark-undo-before-admission"),
                       {**check("mail_pending",0),"timeout_ms":5000},
                       check("mail_rows.0.unread",False), check("total",120),
                       {"type":"resize","width":900,"height":640}, wait(150),
                       shot("bulk-dark-undo-before-admission-compact"))
        state = self.wait_state(lambda s: any(job["cancelled"] == 2 for job in s["bulk"]["jobs"]))
        self.assertTrue(any(job["cancelled"] == 2 for job in state["bulk"]["jobs"]))

    def test_individual_actions_admit_and_undo_before_provider_capacity_survive_restart(self):
        result = self.mcp.call("desktop.start", held_provider_slots=True, persistent=True)
        print(f"Durable individual admission evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("unread", True), click(740, 100), check("unread", False),
                       check("mail_rows.0.starred", True),
                       click(570, mail_row_y(0)), check("mail_rows.0.starred", False),
                       click(570, mail_row_y(0)), check("mail_rows.0.starred", True),
                       key("ctrl+d"), check("total", 119), check("action_toast.label", "Deleted 1 message"),
                       click(1340, 874), check("total", 120), check("action_toast.label", "Restored 1 message"),
                       check("mail_rows.0.unread", False), check("mail_rows.0.starred", True),
                       shot("individual-admission-held-capacity-undo"))
        self.wait_state(lambda s: len(s["bulk"]["jobs"]) == 4 and any(job["cancelled"] == 1 for job in s["bulk"]["jobs"]))
        with sqlite3.connect((Path(result["artifacts"]) / "fixture.sqlite").as_uri() + "?mode=ro", uri=True) as cache:
            self.assertEqual(cache.execute("SELECT COUNT(*) FROM bulk_jobs").fetchone()[0], 4)
            self.assertEqual(cache.execute("SELECT COUNT(*) FROM bulk_items WHERE status='running'").fetchone()[0], 0)
            self.assertEqual(cache.execute("SELECT COUNT(*) FROM bulk_items i JOIN bulk_jobs j ON j.id=i.job WHERE i.status='cancelled' AND json_extract(j.action,'$.Move.folder')='Trash'").fetchone()[0], 1)
        self.mcp.call("desktop.restart", crash=True)
        self.mcp.batch(check("total", 120), check("mail_rows.0.unread", False),
                       check("mail_rows.0.starred", True), shot("individual-admission-after-crash"),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True), key("ctrl+1"),
                       {"type":"resize", "width":900, "height":640}, wait(150),
                       shot("individual-admission-compact-dark"))

    def test_bulk_pending_read_failure_keeps_delete_recovery_visible(self):
        result = self.mcp.call("desktop.start", mail_actions="fail")
        print(f"Deferred bulk failure evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("unread",True), click(740,100), check("unread",False),
                       {"type":"click","x":400,"y":mail_row_y(0),"modifiers":["ctrl"]},
                       check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       {"type":"click","x":400,"y":mail_row_y(1),"modifiers":["shift"]},
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       key("ctrl+d"), check("dialog","BulkReview"), check("bulk.review_count",2),
                       key("Return"), check("dialog",None), check("total",118), check("action_toast.count",2),
                       {"type":"assert","path":"mail_pending","value":1},
                       shot("bulk-delete-before-read-failure"),
                       {**check("mail_pending",0),"timeout_ms":5000}, check("bulk.staging",None),
                       {**check("bulk.jobs.0.failed",2),"timeout_ms":5000},
                       check("bulk.jobs.0.remaining",0), check("total",120), check("mail_rows.0.unread",True),
                       check("notice","2 messages could not be confirmed","contains"),
                       shot("bulk-delete-after-read-failure"), click(1330,36), check("dialog","BulkHistory"),
                       shot("bulk-delete-after-read-failure-history"))

    def test_bulk_archive_review_cancellation_immediate_undo_and_delete_review(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Bulk review and Undo evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(584,164), check("mail_selection.mode",True),
                       key("ctrl+a"), check("mail_selection.count",120),
                       check("mail_selection.pending",False),
                       key("BackSpace"), check("dialog","BulkReview"),
                       check("bulk.review_count",120), check("bulk.action","Archive"),
                       shot("bulk-archive-review"), key("n"), check("dialog",None),
                       check("total",120), check("mail_selection.count",120),
                       key("ctrl+d"), check("dialog","BulkReview"),
                       check("bulk.action","Move to Trash"), shot("bulk-delete-review"),
                       key("Escape"), check("dialog",None), check("total",120),
                       key("BackSpace"), check("dialog","BulkReview"),
                       check("bulk.review_count",120), key("y"), check("dialog",None),
                       check("total",0), check("action_toast.count",120),
                       shot("bulk-archive-immediate"), check("bulk.jobs.0.running",2), click(1340,874),
                       check("action_toast.label","Restored 120 messages"), check("total",120),
                       shot("bulk-undo-immediate"), {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",0), check("bulk.jobs.0.uncertain",0),
                       check("total",120), shot("bulk-undo-complete"))

    def test_bulk_flags_read_and_move_use_the_selected_messages(self):
        self.mcp.batch(click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True), click(274,mail_row_y(0)), click(274,mail_row_y(1)),
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       key("s"), check("dialog","BulkReview"), check("bulk.action","Flag"),
                       check("bulk.review_count",2), key("Return"), check("dialog",None),
                       check("bulk.jobs.0.remaining",0), check("mail_rows.0.starred",True),
                       check("mail_rows.1.starred",True), shot("bulk-flagged"),
                       click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True), click(274,mail_row_y(0)), click(274,mail_row_y(1)),
                       check("mail_selection.pending",False), click(732,100),
                       check("dialog","BulkReview"), check("bulk.action","Mark as read"),
                       key("Return"), check("dialog",None), check("bulk.jobs.0.remaining",0),
                       check("mail_rows.0.unread",False), check("mail_rows.1.unread",False),
                       check("inbox_unread.preview-work",1), check("inbox_unread.preview-personal",1), shot("bulk-read"),
                       click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True), click(274,mail_row_y(0)), click(274,mail_row_y(1)),
                       check("mail_selection.pending",False), click(732,100),
                       check("dialog","BulkReview"), check("bulk.action","Mark as unread"),
                       key("Return"), check("dialog",None), check("bulk.jobs.0.remaining",0),
                       check("inbox_unread.preview-work",3), click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True), click(274,mail_row_y(0)), click(274,mail_row_y(2)),
                       check("mail_selection.count",2), check("mail_selection.pending",False), key("m"), check("dialog","Move"),
                       check("focused_input","folder-search"), type_text("Projects"),
                       key("Return"), check("dialog","BulkReview"), check("bulk.review_count",2),
                       shot("bulk-move-review"), key("Return"), check("dialog",None),
                       check("total",118), check("action_toast.label","Moved 2 messages to Projects"),
                       check("bulk.jobs.0.remaining",0), click(80,575), check("folder","Projects"),
                       check("total",1), shot("bulk-move-destination"), click(1340,874),
                       check("action_toast.label","Restored 2 messages"),
                       check("bulk.jobs.0.remaining",0), check("total",0),
                       click(80,278), check("folder","INBOX"), check("total",120))

    def test_bulk_failures_restore_rows_and_keep_reviewable_results(self):
        result=self.mcp.call("desktop.start",mail_actions="fail")
        print(f"Bulk failure evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(584,164), check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       click(274,218), click(274,322),
                       check("mail_selection.pending",False), key("ctrl+d"),
                       check("dialog","BulkReview"), check("bulk.review_count",2),
                       key("Return"), check("dialog",None), check("total",118),
                       check("action_toast.count",2), check("bulk.jobs.0.running",2),
                       shot("bulk-delete-pending"), {**check("bulk.jobs.0.failed",2),"timeout_ms":5000},
                       check("bulk.jobs.0.remaining",0), check("total",120),
                       check("notice","2 messages could not be confirmed","contains"),
                       shot("bulk-delete-failed"), click(1330,36), check("dialog","BulkHistory"),
                       wait(100), shot("bulk-failure-history"), click(700,490),
                       check("bulk.items.0.status","failed"), check("bulk.items.1.status","failed"),
                       wait(100), shot("bulk-failure-items"), {"type":"resize","width":900,"height":640},
                       wait(150), shot("bulk-failure-items-compact"))

    def test_bulk_reviews_and_pending_undo_in_compact_dark(self):
        result=self.mcp.call("desktop.start",mail_actions="slow")
        print(f"Compact bulk evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),
                       click(690,366),check("dark",True),key("ctrl+1"),check("tab","Mail"),wait(100),
                       click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,218),click(274,322),check("mail_selection.count",2),
                       check("mail_selection.pending",False),
                       {"type":"resize","width":900,"height":640},wait(150),
                       key("ctrl+d"),check("dialog","BulkReview"),check("bulk.review_count",2),
                       shot("bulk-dark-delete-review"),key("n"),check("dialog",None),check("total",120),
                       key("Delete"),check("dialog","BulkReview"),check("bulk.action","Archive"),
                       key("Return"),check("dialog",None),check("total",118),
                       check("action_toast.count",2),check("bulk.jobs.0.running",2),
                       shot("bulk-dark-archive-pending"),click(800,594),
                       check("action_toast.label","Restored 2 messages"),check("total",120),
                       shot("bulk-dark-undo-immediate"),
                       {**check("bulk.jobs.0.remaining",0),"timeout_ms":5000},
                       check("bulk.jobs.0.failed",0),check("total",120),shot("bulk-dark-undo-complete"))

    def test_bulk_pending_rows_accept_newer_row_and_context_field_choices(self):
        result=self.mcp.call("desktop.start", held_provider_slots=True)
        print(f"Bulk newer field evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(click(584,164),check("mail_selection.mode",True),check("mail_selection.drawn",True),
                       click(274,mail_row_y(1)),click(274,mail_row_y(2)),check("mail_selection.count",2),
                       check("mail_selection.pending",False),key("s"),check("dialog","BulkReview"),
                       key("Return"),check("dialog",None),check("bulk.jobs.0.remaining",2),
                       check("mail_rows.1.starred",True),check("selected","A little more room to think"),
                       click(568,mail_row_y(1)),check("mail_rows.1.starred",False),check("selected","A little more room to think"),
                       {"type":"click","x":400,"y":mail_row_y(1),"button":3},check("context_menu",None,"ne"),
                       key("Down"),key("Down"),key("Down"),key("Return"),check("context_menu",None),
                       check("mail_rows.1.unread",False),check("mail_rows.1.starred",False),
                       check("mail_rows.2.starred",True),check("mail_pending",2),
                       shot("bulk-row-newer-field-choices-held"))

    def test_selection_mode_row_clicks_toggle_without_clearing_other_pages(self):
        self.mcp.batch(check("selected", "A little more room to think"),
                       click(574,155), check("mail_selection.mode",True),
                       check("mail_selection.drawn",True),
                       click(400,mail_row_y(0)), click(400,mail_row_y(2)),
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       click(400,mail_row_y(0)), check("mail_selection.count",1),
                       click(400,mail_row_y(1)), check("mail_selection.count",2),
                       {"type":"click","x":400,"y":mail_row_y(0),"modifiers":["shift"]},
                       check("mail_selection.count",3), check("mail_selection.pending",False),
                       check("selected", "A little more room to think"),
                       shot("selection-additive-row-range"),
                       click(586,884), check("offset",50), check("mail_selection.pending",False),
                       click(400,mail_row_y(0)), check("mail_selection.count",4),
                       click(400,mail_row_y(2)), check("mail_selection.count",5),
                       click(400,mail_row_y(0)), check("mail_selection.count",4),
                       check("mail_selection.pending",False),
                       key("BackSpace"), check("dialog","BulkReview"),
                       check("bulk.review_count",4), shot("selection-additive-cross-page-review"),
                       key("Escape"), check("dialog",None),
                       key("Escape"), check("mail_selection.mode",False),
                       click(400,mail_row_y(1)), check("mail_selection.mode",False))

    def test_mail_selection_mouse_ranges_and_focus(self):
        self.mcp.batch(click(400, mail_row_y(0)), check("selected", "A little more room to think"),
                       {"type":"click", "x":400, "y":mail_row_y(1), "modifiers":["ctrl"]},
                       check("mail_selection.count", 2), check("mail_selection.pending", False),
                       {"type":"click", "x":400, "y":mail_row_y(3), "modifiers":["shift"]},
                       check("mail_selection.count", 4), check("mail_selection.pending", False),
                       shot("selection-range"),
                       {"type":"click", "x":400, "y":mail_row_y(2), "modifiers":["ctrl"]},
                       check("mail_selection.count", 3),
                       {"type":"click", "x":400, "y":mail_row_y(2), "modifiers":["ctrl"]},
                       check("mail_selection.count", 4), check("full_reader", False),
                       double_click(400, mail_row_y(0)), check("full_reader", True),
                       key("Escape"), check("full_reader", False), key("ctrl+a"),
                       check("mail_selection.count", 120), check("mail_selection.pending", False),
                       key("Escape"), check("mail_selection.mode", False),
                       key("ctrl+k"), check("focused_input", "search"), type_text("Coffee next Thursday"),
                       check("total", 1), key("ctrl+a"), type_text("prototype"), check("total", 1),
                       check("mail_selection.mode", False), shot("selection-text-focus"))

    def test_mail_selection_checkbox_can_include_an_arrival_without_losing_prior_choices(self):
        result=self.mcp.call("desktop.start", background_sync="held")
        print(f"Arrival checkbox evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("background_sync", True), click(584,164),
                       check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       click(274,mail_row_y(0)), check("mail_selection.count",1), check("mail_selection.pending",False),
                       {"type":"release_background_sync"}, check("total",121), check("mail_rows.0.subject","New mail from the background"),
                       check("mail_selection.count",1), check("mail_selection.pending",False),
                       shot("selection-arrival-unselected"), click(274,mail_row_y(0)),
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       check("mail_selection.available",2), shot("selection-arrival-checkbox"),
                       key("BackSpace"), check("dialog","BulkReview"), check("bulk.review_count",2),
                       key("Escape"), check("dialog",None), check("mail_selection.count",2))

    def test_mail_selection_ctrl_click_and_shift_range_follow_arrivals(self):
        result=self.mcp.call("desktop.start", background_sync="held")
        print(f"Arrival range evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("background_sync",True), click(584,164),
                       check("mail_selection.mode",True), check("mail_selection.drawn",True),
                       click(274,mail_row_y(0)), check("mail_selection.count",1), check("mail_selection.pending",False),
                       {"type":"release_background_sync"}, check("total",121), check("mail_rows.0.subject","New mail from the background"),
                       check("mail_selection.count",1),
                       {"type":"click","x":400,"y":mail_row_y(0),"modifiers":["ctrl"]},
                       check("mail_selection.count",2), check("mail_selection.pending",False),
                       shot("selection-arrival-ctrl"),
                       {"type":"click","x":400,"y":mail_row_y(2),"modifiers":["shift"]},
                       check("mail_selection.count",3), check("mail_selection.pending",False),
                       check("mail_selection.available",3), shot("selection-arrival-range"),
                       key("m"), check("dialog","Move"), key("Escape"), check("dialog",None),
                       check("mail_selection.count",3))

    def test_mail_selection_checkboxes_pages_scope_and_compact(self):
        self.mcp.batch(click(584, 164), check("mail_selection.mode", True), check("mail_selection.drawn", True),
                       click(274, mail_row_y(0)), check("mail_selection.count", 1),
                       click(274, mail_row_y(1)), check("mail_selection.count", 2),
                       check("mail_selection.pending", False),
                       click(260, 218), check("mail_selection.count", 1),
                       click(274, mail_row_y(0)), check("mail_selection.count", 2),
                       check("selected", "A little more room to think"), shot("selection-checkboxes"),
                       key("ctrl+a"), check("mail_selection.count", 120),
                       check("mail_selection.pending", False), click(586, 884), check("offset", 50),
                       check("mail_selection.pending", False), shot("selection-next-page"),
                       {"type":"resize", "width":900, "height":640}, wait(150),
                       shot("selection-compact"), click(80, 398), check("folder", "Archive"),
                       check("mail_selection.mode", False))

    def test_mail_selection_remap_reader_isolation_and_dark(self):
        self.mcp.batch(click(950, 325), check("mail_selection.list_focus", False), key("ctrl+a"), wait(80), check("mail_selection.mode", False),
                       click(400, mail_row_y(0)), key("Tab"), check("sidebar_focus", True),
                       key("ctrl+a"), wait(80), check("mail_selection.mode", False),
                       key("Tab"), check("sidebar_focus", False), key("ctrl+a"),
                       check("mail_selection.count", 120), check("mail_selection.pending", False),
                       click(571, 104), check("mail_selection.count", 0),
                       check("mail_selection.mode", True), key("Escape"), check("mail_selection.mode", False),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True), click(645, 156), check("settings_tab", "Shortcuts"),
                       {"type":"hover", "x":1200, "y":700}, {"type":"scroll", "amount":30}, wait(150),
                       click(920, 420), key("alt+a"), check("shortcuts.SelectAll", "Alt+A"),
                       check("preferences_saved", True), shot("selection-shortcut-remapped"),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), click(400, mail_row_y(0)),
                       key("ctrl+a"), check("mail_selection.mode", False), key("alt+a"),
                       check("mail_selection.count", 120), check("mail_selection.pending", False),
                       shot("selection-dark"), {"type":"resize", "width":900, "height":640},
                       wait(150), shot("selection-compact-dark"))

    def test_read_search_preload_and_mouse_navigation(self):
        self.mcp.batch(check("selected", "A little more room to think"), check("cache_entries", 3, "gte"),
                       check("page_prefetched", True), shot("mail-light"),
                       click(403,mail_row_y(2)), check("selected", "Coffee next Thursday?"),
                       key("ctrl+k"), check("focused_input", "search"), type_text("prototype"), check("total", 1),
                       check("selected", "Re: A few thoughts on the prototype"), shot("search-results"),
                       key("ctrl+a"), type_text("no-match-938481"), check("total", 0),
                       key("ctrl+a"), key("BackSpace"), check("total", 120), key("Escape"))

    def test_search_finds_other_folders_moves_results_and_returns_to_browsing_folder(self):
        started=self.mcp.call("desktop.start",long_folders=True,mail_actions="slow")
        print(f"Across-folder search evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(check("folder","INBOX"),check("total",120),key("ctrl+k"),check("focused_input","search"),
                       type_text("Sidebar fixture"),check("total",4),key("Escape"),check("reader_text_ready",True),shot("search-other-folders"))
        state=self.mcp.call("desktop.state")
        self.assertTrue(all(row["folder"]!="INBOX" for row in state["mail_rows"]))
        subject=state["selected"]
        self.mcp.batch(key("m"),check("focused_input","folder-search"),type_text("Projects"),check("move_enter_destination","Projects"),key("Return"),
                       check("dialog",None),check("mail_pending",1),check("total",4),check("selected",subject),
                       shot("search-result-move-pending"),check("mail_pending",0),check("reader_text_ready",True))
        state=self.mcp.call("desktop.state")
        moved=next(row for row in state["mail_rows"] if row["subject"]==subject)
        self.assertEqual(moved["folder"],"Projects")
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),key("ctrl+a"),key("BackSpace"),
                       check("query",""),check("folder","INBOX"),check("total",120),key("Escape"),
                       click(85,576),check("folder","Projects"),check("total",2),shot("search-cleared-browsing-restored"))
        self.assertIn(subject,[row["subject"] for row in self.mcp.call("desktop.state")["mail_rows"]])

    def test_search_bulk_selection_includes_matches_in_all_result_folders(self):
        started=self.mcp.call("desktop.start",long_folders=True)
        print(f"Across-folder selection evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("Sidebar fixture"),check("total",4),key("Escape"),
                       click(400,245),key("ctrl+a"),check("mail_selection.count",4),check("mail_selection.pending",False),
                       key("Delete"),check("dialog","BulkReview"),check("bulk.review_count",4),shot("search-all-folders-bulk-review"),
                       key("Return"),check("dialog",None),check("bulk.jobs.0.completed",4),check("total",4))
        self.assertTrue(all(row["folder"]=="Archive" for row in self.mcp.call("desktop.state")["mail_rows"]))
        self.mcp.batch(key("Escape"),key("ctrl+k"),check("focused_input","search"),key("ctrl+a"),key("BackSpace"),
                       check("query",""),check("total",120),key("Escape"),click(85,399),check("folder","Archive"),check("total",4),shot("search-bulk-archive-verified"))

    def test_search_respects_account_scope_and_shows_folder_labels_in_compact_dark_layout(self):
        started=self.mcp.call("desktop.start",long_folders=True)
        print(f"Search account scope evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("Coffee next Thursday"),check("total",1),
                       key("Escape"),check("mail_rows.0.account_id","preview-personal"),
                       key("ctrl+comma"),check("tab","Preferences"),wait(100),click(690,366),check("dark",True),
                       click(286,737),check("unified",False),key("ctrl+1"),check("tab","Mail"),
                       key("ctrl+k"),check("focused_input","search"),type_text("Coffee next Thursday"),check("total",0),
                       key("ctrl+a"),type_text("Sidebar fixture"),check("total",4),key("Escape"),
                       {"type":"resize","width":900,"height":640},wait(120),shot("search-folders-dark-compact"))
        self.assertTrue(all(row["account_id"]=="preview-work" for row in self.mcp.call("desktop.state")["mail_rows"]))

    def test_move_retry_completes_from_reader_without_opening_review(self):
        for mode in ("copied", "unconfirmed", "missing-destination"):
            result = self.mcp.call("desktop.start", move_recovery=mode, persistent=True)
            print(f"Direct move retry {mode}: {result['artifacts']}", flush=True)
            self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                           type_text("keepsake"), check("total", 1), key("Escape"),
                           check("reader_text_ready", True), wait(150))
            if mode != "copied":
                self.mcp.batch(key("m"), check("dialog", "Move"), shot("pending-original-move-menu"),
                               key("Escape"), check("dialog", None))
            self.mcp.batch(click(1245,192), check("move_recovery.pending", 1),
                           check("dialog", None), shot("move-retry-without-review"),
                           key("ctrl+2"), check("tab", "Calendar"),
                           check("move_recovery.pending", 0),
                           check("notice", "Move completed.", "contains"),
                           key("ctrl+1"), check("tab", "Mail"),
                           check("move_recovery.total", 0), shot("move-retry-completed"),
                           {"type": "restart"}, check("move_recovery.total", 0))
            database = Path(result["artifacts"]) / "fixture.sqlite"
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
                row = cache.execute("SELECT value FROM kv WHERE key='fixture_move_submission'").fetchone()
                self.assertEqual(json.loads(row[0]) if row else 0, 1 if mode == "missing-destination" else 0)

    def test_unconfirmed_individual_move_shows_moved_and_retry_frees_it(self):
        # An individual move whose acknowledgement timed out once left its group
        # step and move record waiting on each other, so Retry was refused.
        result = self.mcp.call("desktop.start", move_recovery="group-unconfirmed", persistent=True)
        print(f"Unconfirmed individual move: {result['artifacts']}", flush=True)
        self.mcp.batch(check("folder", "INBOX"), click(85,576), check("folder", "Projects"),
                       check("total", 1), check("selected", "Recovered keepsake"),
                       check("reader_text_ready", True), wait(150), shot("unconfirmed-move-shown-moved"),
                       click(1245,192), check("move_recovery.pending", 1), check("dialog", None),
                       check("move_recovery.pending", 0), check("move_recovery.total", 0),
                       check("notice", "Move completed.", "contains"), check("mail_pending", 0),
                       shot("unconfirmed-move-retried"), key("ctrl+d"),
                       {**check("total", 0), "timeout_ms": 5000}, check("mail_pending", 0),
                       shot("unconfirmed-move-deleted"), {"type": "restart"},
                       check("move_recovery.total", 0), click(85,576), check("folder", "Projects"),
                       check("total", 0))

    def test_move_retry_compact_dark_reader(self):
        result = self.mcp.call("desktop.start", move_recovery="missing-destination", persistent=True)
        print(f"Compact direct retry: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(150),
                       click(690,366), check("dark", True), key("ctrl+1"),
                       key("ctrl+k"), check("focused_input", "search"),
                       type_text("keepsake"), check("total", 1), key("Escape"),
                       check("reader_text_ready", True), {"type": "resize", "width": 900, "height": 640},
                       wait(150), shot("move-retry-compact-dark"), click(728,170),
                       check("move_recovery.pending", 1), check("dialog", None),
                       check("move_recovery.pending", 0), check("move_recovery.total", 0),
                       check("notice", "Move completed.", "contains"), shot("move-retry-compact-completed"))

    def test_move_recovery_review_preserves_original_and_requires_explicit_choice(self):
        for mode in ("committed", "copied", "unconfirmed"):
            result=self.mcp.call("desktop.start",move_recovery=mode,persistent=True)
            print(f"Move review {mode}: {result['artifacts']}",flush=True)
            if mode=="committed":
                self.mcp.batch(click(85,576),check("folder","Projects"))
            else:
                self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),check("total",1),key("Escape"),check("focused_input",None))
            self.mcp.batch(check("selected","Recovered keepsake"),check("reader_text_ready",True),
                           click(1340,192),check("dialog","MoveRecovery"),
                           check("move_recovery.stage",{"committed":"Committed","copied":"Copied","unconfirmed":"Started"}[mode]),
                           wait(100),shot("move-review-"+mode))
            if mode=="unconfirmed":
                self.mcp.batch(key("Return"),key("y"),wait(100),check("move_recovery.pending",0),
                               check("dialog","MoveRecovery"),check("move_recovery.confirmed",False))
            self.mcp.batch(key("Escape"),check("dialog",None),check("selected","Recovered keepsake"),
                           check("reader_text_ready",True),check("move_recovery.total",1))

    def test_move_recovery_finishes_verified_copy_and_keeps_navigation_available(self):
        for mode in ("copied", "unconfirmed"):
            result=self.mcp.call("desktop.start",move_recovery=mode,persistent=True)
            print(f"Move recovery completion {mode}: {result['artifacts']}",flush=True)
            self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),check("total",1),key("Escape"),
                           check("selected","Recovered keepsake"),check("reader_text_ready",True),click(1340,192),check("dialog","MoveRecovery"),wait(100))
            if mode=="unconfirmed":
                self.mcp.batch(click(470,571),check("move_recovery.confirmed",True))
            self.mcp.batch(key("y"),check("move_recovery.pending",1),shot("move-recovery-running"),
                           key("Escape"),check("dialog",None),key("ctrl+2"),check("tab","Calendar"),
                           check("move_recovery.pending",0),check("notice","Move completed.","contains"),
                           key("ctrl+1"),check("tab","Mail"),click(85,676 if mode=="copied" else 576),
                           check("folder","Projects"),check("selected","Recovered keepsake"),check("reader_text_ready",True),
                           check("mail_rows.0.group_pending",False),check("move_recovery.total",0),
                           shot("move-recovery-finished"),{"type":"restart"},
                           click(85,676 if mode=="copied" else 576),check("selected","Recovered keepsake"),
                           check("reader_text_ready",True),check("mail_rows.0.group_pending",False),shot("move-recovery-finished-restarted"))

    def test_move_recovery_failure_keeps_cached_reader_and_can_retry(self):
        result=self.mcp.call("desktop.start",move_recovery="fail-once",persistent=True)
        print(f"Move recovery failure evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(85,576),check("selected","Recovered keepsake"),check("reader_text_ready",True),
                       click(1340,192),check("dialog","MoveRecovery"),wait(100),click(920,588),
                       check("move_recovery.pending",1),key("Escape"),check("dialog",None),
                       key("ctrl+2"),check("tab","Calendar"),check("move_recovery.pending",0),
                       check("notice","temporarily unavailable","contains"),key("ctrl+1"),check("tab","Mail"),
                       click(85,576),check("selected","Recovered keepsake"),check("reader_text_ready",True),
                       # After the tab switch the state can precede the drawn banner; let it settle.
                       check("mail_rows.0.group_pending",True),wait(150),click(1340,192),check("dialog","MoveRecovery"),
                       wait(100),shot("move-recovery-retry-error"),key("Return"),check("move_recovery.pending",1),
                       check("move_recovery.pending",0),check("dialog",None),check("move_recovery.total",0),
                       check("selected","Recovered keepsake"),check("mail_rows.0.group_pending",False),
                       check("notice","Move completed.","contains"),shot("move-recovery-retry-complete"))

    def test_move_recovery_rediscovered_original_moves_without_targeting_local_copy(self):
        result = self.mcp.call("desktop.start", move_recovery="kept-rediscovered", persistent=True)
        print(f"Rediscovered original controls: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("keepsake"),
                       check("total", 2), key("Escape"), check("move_recovery.total", 0))
        state = self.mcp.call("desktop.state")
        original_index = next(i for i, mail in enumerate(state["mail_rows"]) if mail["remote_id"] == "42.700")
        original_id = state["mail_rows"][original_index]["id"]
        local_id = next(mail["id"] for mail in state["mail_rows"] if mail["remote_id"].startswith("local-recovered-"))
        self.mcp.batch(click(400, mail_row_y(original_index, state)), check("selected_id", original_id),
                       check("reader_text_ready", True), key("ctrl+r"), check("sync_round", 1),
                       check("refreshing", False), check("selected_id", original_id),
                       shot("rediscovered-original-reader"), key("m"), check("focused_input", "folder-search"),
                       type_text("Archive"), key("Return"), check("dialog", None), check("mail_pending", 0),
                       check("total", 2))
        for destination in ("Archive", "Trash"):
            self.mcp.batch(wait(100))
            state = self.mcp.call("desktop.state")
            moved_index = next(i for i, mail in enumerate(state["mail_rows"]) if mail["id"] != local_id)
            moved = state["mail_rows"][moved_index]
            self.assertEqual(moved["folder"], destination)
            self.assertFalse(moved["remote_id"].startswith("local-recovered-"))
            self.assertEqual(next(mail for mail in state["mail_rows"] if mail["id"] == local_id)["folder"], "INBOX")
            self.mcp.batch(click(400, mail_row_y(moved_index, state)), check("selected_id", moved["id"]),
                           check("reader_text_ready", True), shot(f"rediscovered-original-{destination.lower()}"))
            if destination == "Archive":
                self.mcp.batch(key("ctrl+d"), check("action_toast.label", "Deleted 1 message"),
                               check("mail_pending", 0), check("total", 2))

    def test_move_recovery_local_copy_has_confirmation_and_survives_sync_restart(self):
        result=self.mcp.call("desktop.start",move_recovery="unconfirmed",persistent=True)
        print(f"Move recovery local evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),check("total",1),key("Escape"),
                       check("focused_input",None),
                       check("selected","Recovered keepsake"),check("reader_text_ready",True),
                       click(1340,192),check("dialog","MoveRecovery"),wait(100),click(720,485),
                       check("move_recovery.action","KeepLocal"),check("move_recovery.confirmed",False),
                       key("Return"),wait(80),check("move_recovery.pending",0),shot("move-recovery-keep-local-review"),
                       click(470,560),check("move_recovery.confirmed",True),key("Return"),check("dialog",None),
                       check("move_recovery.total",0),check("notice","Local copy kept","contains"),
                       check("selected_id","local-recovered-","contains"),check("reader_text_ready",True),
                       check("mail_rows.0.group_pending",False),shot("move-recovery-local-copy"),
                       click(568,218),check("mail_rows.0.starred",True),check("mail_pending",0),
                       click(1400,36),check("refreshing",True),check("refreshing",False),check("selected_id","local-recovered-","contains"),
                       {"type":"restart"},key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),check("total",1),key("Escape"),
                       check("selected_id","local-recovered-","contains"),check("reader_text_ready",True),
                       check("mail_rows.0.starred",True),shot("move-recovery-local-after-restart"))

    def test_move_recovery_preferences_entry_and_compact_dark_local_review(self):
        result=self.mcp.call("desktop.start",move_recovery="unconfirmed",persistent=True)
        print(f"Move recovery compact Preferences evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),click(690,366),check("dark",True),
                       click(383,156),check("settings_tab","Accounts"),shot("move-recovery-accounts-entry"),
                       click(380,598),check("dialog","MoveRecovery"),check("move_recovery.stage","Started"),
                       {"type":"resize","width":900,"height":640},wait(120),shot("move-recovery-review-dark-compact"),
                       click(450,345),check("move_recovery.action","KeepLocal"),wait(80),shot("move-recovery-local-dark-compact"),
                       key("Return"),check("move_recovery.pending",0),click(200,420),check("move_recovery.confirmed",True),
                       key("y"),check("dialog",None),check("move_recovery.total",0),
                       check("notice","Local copy kept","contains"),shot("move-recovery-accounts-completed"),
                       key("ctrl+1"),check("tab","Mail"),key("ctrl+k"),check("focused_input","search"),
                       type_text("keepsake"),check("total",1),key("Escape"),check("selected_id","local-recovered-","contains"),
                       check("reader_text_ready",True),shot("move-recovery-local-reader-dark-compact"))

    def test_move_recovery_graceful_close_observes_receipt_before_exit(self):
        started=self.mcp.call("desktop.start",move_recovery="copied",persistent=True)
        print(f"Move recovery close evidence: {started['artifacts']}",flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("keepsake"),check("total",1),key("Escape"),
                       check("reader_text_ready",True),click(1340,192),check("dialog","MoveRecovery"),wait(80),
                       key("y"),check("move_recovery.pending",1))
        closed=self.mcp.call("desktop.close")
        self.assertEqual(closed["returncode"],0)
        database=Path(started["artifacts"])/"fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro",uri=True) as cache:
            rows=cache.execute("SELECT stage,cache_id,data FROM mail_moves").fetchall()
            self.assertEqual(len(rows),1)
            stage,cache_id,data=rows[0]
            self.assertEqual(stage,"located")
            self.assertIsNone(cache_id)
            receipt=json.loads(data)["receipt"]
            self.assertEqual(receipt["current"]["remote_id"],"91.701")
            self.assertEqual(cache.execute("SELECT COUNT(*) FROM messages WHERE id=?",(receipt["current"]["id"],)).fetchone()[0],1)
        self.mcp.call("desktop.restart")
        self.mcp.batch(click(85,676),check("folder","Projects"),check("selected","Recovered keepsake"),
                       check("reader_text_ready",True),check("move_recovery.total",0),shot("move-recovery-after-graceful-close"))

    def test_moved_cache_is_readable_after_restart_and_refresh_rekeys_the_open_reader(self):
        result=self.mcp.call("desktop.start",move_recovery=True,persistent=True)
        print(f"Move recovery native evidence: {result['artifacts']}",flush=True)
        self.mcp.batch(click(85,576),check("folder","Projects"),check("total",1),
                       check("selected","Recovered keepsake"),check("reader_text_ready",True),
                       check("mail_rows.0.group_pending",True),shot("move-recovery-cold-cache"))
        original=self.mcp.call("desktop.state")["selected_id"]
        self.mcp.batch({"type":"restart"},click(85,576),check("folder","Projects"),
                       check("total",1),check("selected","Recovered keepsake"),
                       check("reader_text_ready",True),check("selected_id",original),
                       check("mail_rows.0.group_pending",True),shot("move-recovery-after-restart"),
                       click(1400,36),check("refreshing",True),check("selected","Recovered keepsake"),
                       check("refreshing",False),check("selected_id",original,"ne"),
                       check("selected","Recovered keepsake"),check("reader_text_ready",True),
                       check("total",1),check("mail_rows.0.group_pending",False),check("notice",None),shot("move-recovery-located"))

    def test_move_shows_destination_before_server_acknowledgment(self):
        self.mcp.call("desktop.start", mail_actions="slow")
        subject = self.selected_mail_subject()
        source_id = self.mcp.call("desktop.state")["selected_id"]
        self.mcp.batch(key("m"), check("focused_input", "folder-search"), type_text("Projects"),
                       key("Return"), check("dialog", None), check("total", 119),
                       click(85, 575), check("folder", "Projects"), check("total", 1),
                       {"type": "assert", "path": "mail_pending", "value": 1, "op": "gte"},
                       check("mail_rows.0.subject", subject), check("selected", subject),
                       check("mail_rows.0.group_pending", True), shot("move-visible-while-pending"),
                       check("mail_pending", 0), check("total", 1), check("mail_rows.0.subject", subject),
                       check("mail_rows.0.group_pending", False), check("selected_id", source_id, "ne"),
                       shot("move-visible-after-acknowledgment"),
                       key("m"), check("focused_input", "folder-search"), type_text("Inbox"), key("Return"),
                       check("dialog", None), check("total", 0), click(85, 115), check("folder", "INBOX"),
                       check("total", 120), check("mail_pending", 0), check("total", 120))

    def test_move_destination_failure_and_pending_undo_restore_source(self):
        for outcome in ("fail", "undo"):
            result = self.mcp.call("desktop.start", mail_actions="fail" if outcome == "fail" else "slow")
            print(f"Destination {outcome}: {result['artifacts']}", flush=True)
            self.mcp.batch(key("m"), check("focused_input", "folder-search"), type_text("Projects"),
                           key("Return"), check("dialog", None), check("total", 119),
                           click(85, 575), check("folder", "Projects"), check("total", 1),
                           {"type":"assert", "path":"mail_pending", "value":1, "op":"gte"},
                           check("mail_rows.0.group_pending", True))
            if outcome == "undo":
                self.mcp.batch(click(1340, 874), check("total", 0),
                               check("action_toast.label", "Restored 1 message"),
                               shot("pending-destination-undone"),
                               {**check("mail_pending", 0), "timeout_ms":5000})
            else:
                self.mcp.batch(check("mail_pending", 0), check("total", 0),
                               check("bulk.jobs.0.failed", 1), check("bulk.jobs.0.uncertain", 0),
                               check("notice", "Open History", "contains"), shot("destination-failure"))
            self.mcp.batch(check("total", 0), click(85, 115), check("folder", "INBOX"), check("total", 120))

    def test_cross_account_destination_is_visible_during_transfer(self):
        result = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Cross-account destination: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(286, 773),
                       check("cross_account_moves", True), key("ctrl+1"), check("tab", "Mail"), wait(80))
        self.hold_mail_over(402, 245, 95, 673)
        self.mcp.batch(check("mail_drag.valid", True), {"type":"mouse_up"}, check("total", 119),
                       click(95, 673), check("folder", "Projects"), check("total", 1),
                       {"type":"assert", "path":"mail_pending", "value":1, "op":"gte"},
                       check("mail_rows.0.account_id", "preview-personal"),
                       check("mail_rows.0.group_pending", True), shot("cross-account-pending-destination"),
                       check("mail_pending", 0), check("total", 1), check("mail_rows.0.group_pending", False),
                       check("mail_rows.0.account_id", "preview-personal"), shot("cross-account-confirmed-destination"))

    def test_move_mouse_and_keyboard_and_typing_protection(self):
        self.mcp.batch(key("m"), check("dialog", "Move"), shot("move-dialog"), key("Escape"), check("dialog", None),
                       key("ctrl+k"), check("focused_input", "search"), type_text("m"), check("query", "m"), check("dialog", None), key("ctrl+a"), key("BackSpace"), check("query", ""),
                       check("total", 120), check("selected", "A little more room to think"), key("Escape"), wait(80), key("m"), check("dialog", "Move"),
                       click(600, 374), check("dialog", None), check("total", 119),
                       click(85, 398), check("folder", "Archive"), check("total", 1), shot("archived-message"))

    def test_text_editing_keys_in_fields(self):
        # Undo/redo, clipboard, word and line keys edit text; Backspace, Delete
        # and other mail shortcuts never act on mail while a field has focus.
        untouched = (check("dialog", None), check("folder", "INBOX"), check("mail_pending", 0), check("total", 120))
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       key("Tab"), check("native_focus", "subject"),
                       key("Tab"), check("native_focus", "compose-body"), type_text("alpha beta gamma"),
                       check("editor", "alpha beta gamma"),
                       key("ctrl+BackSpace"), check("editor", "alpha beta "),
                       key("ctrl+z"), check("editor", "alpha beta gamma"), key("ctrl+y"), check("editor", "alpha beta "),
                       key("ctrl+z"), key("ctrl+shift+z"), check("editor", "alpha beta "),
                       key("ctrl+z"), check("editor", "alpha beta gamma"),
                       key("ctrl+Home"), key("ctrl+Delete"), check("editor", " beta gamma"),
                       key("ctrl+End"), key("ctrl+shift+Left"), type_text("G"), check("editor", " beta G"),
                       key("ctrl+Home"), key("ctrl+Right"), type_text("s"), check("editor", " betas G"),
                       key("ctrl+shift+Left"), type_text("B"), check("editor", " B G"),
                       key("ctrl+End"), key("Return"), type_text("second line"), check("editor", " B G\nsecond line"),
                       key("Home"), type_text("> "), key("End"), type_text("."), check("editor", " B G\n> second line."),
                       key("ctrl+Home"), key("shift+End"), type_text("First"), key("ctrl+End"), type_text("!"),
                       check("editor", "First\n> second line.!"),
                       key("ctrl+shift+Home"), key("BackSpace"), check("editor", ""),
                       key("ctrl+z"), check("editor", "First\n> second line.!"),
                       key("ctrl+a"), key("ctrl+x"), check("editor", ""), key("ctrl+v"), check("editor", "First\n> second line.!"),
                       key("Delete"), key("BackSpace"), check("composer.visible", True), *untouched,
                       shot("text-editing-body"))
        self.mcp.batch(key("shift+Tab"), check("native_focus", "subject"),
                       type_text("Quarterly plans draft"), key("ctrl+BackSpace"),
                       check("compose_fields.subject", "Quarterly plans "),
                       key("ctrl+z"), check("compose_fields.subject", "Quarterly plans draft"),
                       key("ctrl+y"), check("compose_fields.subject", "Quarterly plans "),
                       # An input shows restored text only after it redraws, so wait for it.
                       key("ctrl+z"), check("compose_fields.subject", "Quarterly plans draft"),
                       key("Home"), key("ctrl+Delete"), check("compose_fields.subject", " plans draft"),
                       key("ctrl+a"), key("ctrl+x"), check("compose_fields.subject", ""),
                       key("ctrl+v"), check("compose_fields.subject", " plans draft"),
                       key("ctrl+a"), key("Delete"), check("compose_fields.subject", ""), *untouched,
                       key("Escape"), check("composer.visible", False))
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("invoice march"),
                       check("query", "invoice march"), key("ctrl+BackSpace"), check("query", "invoice "),
                       key("ctrl+z"), check("query", "invoice march"), key("ctrl+y"), check("query", "invoice "),
                       key("ctrl+z"), check("query", "invoice march"), key("Home"), key("ctrl+Delete"), check("query", " march"),
                       key("ctrl+z"), check("query", "invoice march"),
                       key("End"), key("ctrl+shift+Left"), type_text("april"), check("query", "invoice april"),
                       key("ctrl+a"), key("BackSpace"), check("query", ""), key("ctrl+z"), check("query", "invoice april"),
                       key("ctrl+a"), key("Delete"), check("query", ""), *untouched,
                       shot("text-editing-search"))
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(1150, 88), type_text("dark theme"),
                       check("settings_search", "dark theme"), key("ctrl+BackSpace"), check("settings_search", "dark "),
                       key("ctrl+z"), check("settings_search", "dark theme"),
                       key("ctrl+shift+z"), check("settings_search", "dark "),
                       key("ctrl+a"), key("Delete"), check("settings_search", ""),
                       key("ctrl+z"), check("settings_search", "dark "), check("tab", "Preferences"))
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), double_click(700, 474),
                       check("dialog", "Event"), check("focused_input", "event-title"),
                       type_text("Team lunch Friday"), key("ctrl+BackSpace"), check("event_form.title", "Team lunch "),
                       key("ctrl+z"), check("event_form.title", "Team lunch Friday"),
                       key("ctrl+y"), check("event_form.title", "Team lunch "),
                       key("ctrl+z"), check("event_form.title", "Team lunch Friday"), key("Home"), key("ctrl+shift+Right"), type_text("S"), check("event_form.title", "S lunch Friday"),
                       key("ctrl+z"), check("event_form.title", "Team lunch Friday"),
                       key("End"), type_text(" yn"), check("event_form.title", "Team lunch Friday yn"), check("dialog", "Event"),
                       shot("text-editing-event"))

    def test_compose_formatting_toolbar(self):
        # Toolbar centres at 1440x920 sit on one row above the body; the size
        # menu opens below its control with Large as its third row.
        size, large = (685, 328), (698, 432)
        bold, italic, underline, strike = (769, 328), (805, 328), (841, 328), (877, 328)
        bullets, numbers, link, clear = (926, 328), (962, 328), (1011, 328), (1047, 328)
        # A toolbar press clears focused_input until the body has focus again.
        def tool(at): return (click(*at), check("focused_input", "compose-body"))
        plain = "Hello *team* today"
        for dark in (False, True):
            if dark:
                self.mcp.call("desktop.start")
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80), click(690, 366),
                               check("dark", True), key("ctrl+1"), check("tab", "Mail"))
            theme = "dark" if dark else "light"
            self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                           key("ctrl+b"), check("compose_recipients.to.entry", ""),
                           key("Tab"), check("native_focus", "subject"), type_text("Formatting check"),
                           key("ctrl+i"), key("ctrl+u"), check("compose_fields.subject", "Formatting check"),
                           key("Tab"), check("native_focus", "compose-body"),
                           type_text("Hello "), key("ctrl+b"), check("compose_format.active", ["Bold"]),
                           type_text("team"), key("ctrl+b"), check("compose_format.active", []), type_text(" today"),
                           # The text has no marks; they appear only in the plain alternative.
                           check("editor", "Hello team today"), check("compose_format.plain", plain),
                           check("compose_format.html", "<strong>team</strong>", "contains"),
                           key("ctrl+a"), *tool(italic), check("compose_format.plain", f"_{plain}_"),
                           key("ctrl+z"), check("compose_format.plain", plain),
                           *tool(bullets), check("compose_format.bullets", True),
                           key("ctrl+End"), key("Return"), type_text("second"),
                           check("compose_format.plain", f"- {plain}\n- second"),
                           *tool(bullets), *tool(numbers), check("compose_format.plain", f"- {plain}\n1. second"),
                           key("shift+Home"), click(*size), wait(100), shot(f"compose-format-size-menu-{theme}"),
                           *tool(large), check("compose_format.size", "Large"),
                           *tool(strike), *tool(underline),
                           check("compose_format.active", ["Underline", "Strikethrough"]),
                           check("compose_format.plain", f"- {plain}\n1. _second_"),
                           key("End"), key("Return"), type_text("plain line"),
                           {"type": "hover", "x": 1200, "y": 140}, wait(100), shot(f"compose-format-toolbar-{theme}"),
                           {"type": "hover", "x": bold[0], "y": bold[1]}, wait(600), shot(f"compose-format-tooltip-{theme}"))
            # The new item carried the formatting on; Clear takes it off both lines.
            self.mcp.batch(key("shift+Home"), *tool(clear), check("compose_format.size", "Normal"),
                           key("Up"), key("Home"), key("shift+End"), *tool(clear),
                           check("compose_format.plain", f"- {plain}\n1. second\n2. plain line"),
                           key("ctrl+End"), key("Return"), type_text("docs"), key("shift+Home"), click(*link),
                           check("compose_format.link", ""),
                           check("focused_input", "iced-cube-formatting-link"), type_text("example.test/docs"),
                           # Mail shortcuts never run from the address field.
                           key("ctrl+d"), shot(f"compose-format-link-{theme}"), key("Return"),
                           check("compose_format.link", None),
                           check("compose_format.plain",
                                 f"- {plain}\n1. second\n2. plain line\n3. docs <https://example.test/docs>"),
                           check("compose_format.saved_html", "<a href=\"https://example.test/docs\">docs</a>", "contains"),
                           key("ctrl+k"), check("focused_input", "search"), key("ctrl+b"), check("query", ""),
                           check("dialog", None), check("total", 120), check("mail_pending", 0))
        self.mcp.call("desktop.start", width=900, height=640)
        # At 900x640 the lists, link and clear move into the More menu.
        compact_underline = (749, 328)
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       key("Tab"), check("native_focus", "subject"), key("Tab"), check("native_focus", "compose-body"),
                       type_text("Short note"), key("ctrl+a"), *tool(compact_underline),
                       check("compose_format.plain", "_Short note_"), check("compose_format.active", ["Underline"]),
                       key("End"), type_text("!"), check("editor", "Short note!"),
                       key("ctrl+u"), key("ctrl+i"), type_text(" slanted"), check("editor", "Short note! slanted"),
                       check("compose_format.html", "<em> slanted</em>", "contains"),
                       {"type": "hover", "x": 800, "y": 140}, wait(100), shot("compose-format-compact"))

    def test_appearance_toggle_and_calendar_with_mouse(self):
        # These are settled visual captures, not input-to-paint timing evidence.
        # First-paint scheduling after appearance changes remains R15/R63 work.
        self.mcp.batch(click(187, 867), check("tab", "Preferences"), wait(150), shot("preferences-light"),
                       click(690, 366), check("dark", True), wait(150), shot("preferences-dark"),
                       click(90, 159), check("tab", "Calendar"), wait(2000), shot("calendar-dark"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(399, 366), check("dark", False),
                       click(90, 159), check("tab", "Calendar"), wait(2000), shot("calendar-light"))

    def test_calendar_navigation_repaints_after_preferences(self):
        # Disable the periodic UI tick in one fixture: pixels must update from
        # navigation itself, without a following mouse move/resize to wake it.
        # This is a correctness regression, not an idle-host latency benchmark.
        for idle in (False, True):
            result = self.mcp.call("desktop.start", idle_navigation=idle)
            directory = Path(result["artifacts"])
            print(f"Navigation pixels (timer disabled={idle}): {directory}", flush=True)
            for dark, x in ((True, 690), (False, 399)):
                with self.subTest(idle_navigation=idle, dark=dark):
                    name = "dark" if dark else "light"
                    self.mcp.batch(click(187, 867), check("tab", "Preferences"), wait(150),
                                   click(x, 366), check("dark", dark), check("preferences_saved", True),
                                   wait(200), shot(f"before-calendar-{name}"),
                                   click(90, 159), check("tab", "Calendar"), wait(150),
                                   shot(f"after-calendar-{name}"))
                    def pixels(prefix):
                        return subprocess.check_output([
                            "convert", str(directory / f"{prefix}-calendar-{name}.webp"),
                            "-crop", "900x650+250+210", "+repage", "-depth", "8", "rgb:-"])
                    before, after = pixels("before"), pixels("after")
                    self.assertEqual(len(before), len(after))
                    self.assertGreater(sum(abs(a-b) for a,b in zip(before,after))/len(before), 1.,
                                       "Calendar state changed but Preferences remained visible")

    def test_remapping_persists_and_works(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(645, 156),
                       check("settings_tab", "Shortcuts"), click(946, 350), key("alt+m"),
                       check("shortcuts.Move", "Alt+M"), shot("remapped-shortcut"),
                       key("ctrl+1"), check("tab", "Mail"), key("m"), wait(), check("dialog", None),
                       key("alt+m"), check("dialog", "Move"), key("Escape"))

    def test_delete_archive_defaults_and_mail_returns_to_inbox(self):
        self.mcp.batch(check("shortcuts.Delete", "Mod+D"), check("shortcuts.Archive", "Backspace"),
                       check("shortcut_secondary.Archive", "Delete"),
                       key("BackSpace"), check("total", 119), key("Delete"), check("total", 118),
                       key("ctrl+d"), check("total", 117),
                       click(85, 398), check("folder", "Archive"), check("total", 2),
                       click(85, 115), check("folder", "INBOX"), check("total", 117),
                       key("ctrl+k"), check("focused_input", "search"), type_text("invoice"), check("query", "invoice"), check("total", 1),
                       key("ctrl+d"), check("folder", "INBOX"), check("query", "invoice"), check("total", 1),
                       key("ctrl+a"), key("BackSpace"), check("total", 117), key("Escape"),
                       click(85, 438), check("folder", "Trash"), check("total", 1), shot("trash-shortcut-result"),
                       click(85, 115), check("folder", "INBOX"), check("total", 117),
                       key("ctrl+comma"), check("tab", "Preferences"), click(286, 737), check("unified", False),
                       key("ctrl+1"), check("tab", "Mail"), click(85, 358), check("folder", "Archive"),
                       click(85, 115), check("folder", "INBOX"), check("account", "preview-work"), shot("account-inbox-unread-count"))

    def test_search_mouse_focus_blocks_default_and_remapped_delete_chords(self):
        self.mcp.batch(click(415,154), type_text("invoice"), check("total",1), key("ctrl+d"),
                       key("ctrl+a"), key("BackSpace"), check("total",120), check("action_toast",None),
                       key("Escape"), key("ctrl+comma"), check("tab","Preferences"), wait(80),
                       click(645,156), check("settings_tab","Shortcuts"),
                       {"type":"hover","x":1200,"y":700},{"type":"scroll","amount":30},wait(150),
                       click(920,480),key("alt+d"),check("shortcuts.Delete","Alt+D"),check("preferences_saved",True),
                       key("ctrl+1"),check("tab","Mail"),wait(80),
                       click(415,154),type_text("invoice"),check("total",1),key("alt+d"),
                       key("ctrl+a"),key("BackSpace"),check("total",120),check("action_toast",None),
                       key("Escape"),key("alt+d"),check("total",119),check("action_toast.label","Deleted 1 message"),
                       shot("remapped-delete-respects-search-focus"))

    def test_sidebar_inbox_shortcut_and_highlighted_return_move(self):
        self.mcp.call("desktop.start", long_folders=True)
        self.mcp.batch(click(100, 577), check("folder", "Projects"), check("sidebar_focus", True),
                       key("i"), check("folder", "INBOX"),
                       click(100, 577), check("folder", "Projects"), click(420, 244), check("sidebar_focus", False),
                       key("i"), check("folder", "Projects"), key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                       type_text("inbox"), check("move_enter_destination", "INBOX"), shot("move-inbox-enter-highlight"),
                       key("Return"), check("dialog", None), check("total", 0),
                       click(85, 115), check("folder", "INBOX"), check("total", 121),
                       key("ctrl+comma"), check("tab", "Preferences"), click(645, 156), check("settings_tab", "Shortcuts"),
                       {"type": "hover", "x": 1200, "y": 700}, {"type": "scroll", "amount": 30}, wait(150), shot("sidebar-inbox-key-settings"),
                       click(988, 540), check("shortcuts.Inbox", ""), check("shortcuts.Delete", "Mod+D"), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), click(100, 577), check("folder", "Projects"),
                       key("i"), wait(80), check("folder", "Projects"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       {"type": "hover", "x": 1200, "y": 700}, {"type": "scroll", "amount": 30}, wait(120),
                       click(920, 540), key("alt+i"), check("shortcuts.Inbox", "Alt+I"), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), click(100, 577), check("folder", "Projects"), key("alt+i"), check("folder", "INBOX"))

    def test_mail_navigation_clears_old_folder_highlight(self):
        for unified, appearance, dark in ((True, 399, False), (False, 690, True)):
            self.mcp.call("desktop.start", long_folders=True)
            self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(150),
                           click(appearance, 366), check("dark", dark))
            if not unified:
                self.mcp.batch(click(286, 737), check("unified", False))
            self.mcp.batch(check("preferences_saved", True), key("ctrl+1"), check("tab", "Mail"), wait(150),
                           click(100, 575 if unified else 530), check("folder", "Projects"),
                           check("sidebar_focus", True), shot(f"folder-focused-{dark}"),
                           click(85, 115), check("folder", "INBOX"),
                           check("account", None if unified else "preview-work"),
                           check("sidebar_focus", False), check("mail_selection.list_focus", True), wait(150),
                           shot(f"mail-clears-folder-focus-{dark}"),
                           key("Tab"), check("sidebar_focus", True), key("Return"), check("folder", "INBOX"),
                           shot(f"inbox-focus-after-mail-{dark}"))

    def test_secondary_shortcut_remap_conflict_and_disable(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(645, 156),
                       check("settings_tab", "Shortcuts"), shot("two-shortcut-slots"),
                       click(1100, 350), key("Delete"), check("notice", "assigned more than once", "contains"),
                       key("alt+m"), check("shortcut_secondary.Move", "Alt+M"), check("preferences_saved", True),
                       key("ctrl+1"), check("tab", "Mail"), key("alt+m"), check("dialog", "Move"), check("focused_input", "folder-search"), key("Escape"), check("dialog", None),
                       key("m"), check("dialog", "Move"), check("focused_input", "folder-search"), key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), click(645, 156),
                       click(1157, 353), check("shortcut_secondary.Move", ""), check("preferences_saved", True),
                       shot("secondary-shortcut-disabled"))
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(620, 156), check("settings_tab", "Shortcuts"), shot("shortcuts-compact-dark"),
                       {"type": "hover", "x": 800, "y": 500}, {"type": "scroll", "amount": 20}, wait(120), shot("shortcuts-compact-trash-default"))

    def test_preferences_and_resize_keep_latest_changes(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(690, 366), check("dark", True),
                       click(286, 737), check("unified", False),
                       click(286, 773), check("cross_account_moves", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(150), shot("preferences-return-before-resize"),
                       drag(616, 500, 785, 500), check("reader_split", .44, "gte"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(399, 366), check("dark", False),
                       check("preferences_saved", True), check("saved_appearance", "Light"),
                       check("saved_reader_split", .44, "gte"), check("unified", False),
                       check("cross_account_moves", True), shot("latest-preferences-saved"),
                       key("ctrl+1"), check("tab", "Mail"), check("reader_split", .44, "gte"),
                       shot("latest-resize-preserved"))

    def test_preference_save_failure_retains_local_choice_and_retry_status(self):
        for compact in (False, True):
            started = self.mcp.call("desktop.start", persistent=True,
                                    preference_save_failure_once=True,
                                    width=900 if compact else 1440,
                                    height=640 if compact else 920)
            print(f"Preference save evidence: {started['artifacts']}", flush=True)
            label = "compact" if compact else "desktop"
            self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                           click(563 if compact else 690, 366), check("dark", True),
                           check("preferences_saved", False), shot(f"preferences-saving-{label}"),
                           check("preferences_save_error", "Preview storage failure", "contains"),
                           check("dark", True), shot(f"preferences-save-failed-{label}"),
                           click(870 if compact else 1410, 618 if compact else 898),
                           check("notice", None), key("ctrl+1"), check("tab", "Mail"),
                           key("ctrl+comma"), check("tab", "Preferences"),
                           check("preferences_save_error", "Preview storage failure", "contains"),
                           shot(f"preferences-error-after-navigation-{label}"),
                           click(812 if compact else 1353, 79),
                           check("preferences_saved", True), check("preferences_save_error", None),
                           check("saved_appearance", "Dark"), shot(f"preferences-retry-saved-{label}"))
            self.mcp.call("desktop.restart")
            self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                           check("dark", True), check("preferences_save_error", None),
                           check("saved_appearance", "Dark"), shot(f"preferences-save-restart-{label}"))

    def test_inline_reply_pages_the_original_without_replacing_its_text(self):
        started = self.mcp.call("desktop.start",conversation_mail=True)
        print(f"Inline conversation paging: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+k"),check("focused_input","search"),type_text("Long project review"),
                       check("total",25),key("Escape"),check("conversation_total",25),check("conversation_offset",0),
                       key("r"),check("composer.visible",True),check("focused_input","compose-body"),
                       type_text("Reply while reviewing earlier messages."),shot("inline-thread-paging-controls"),
                       click(1380,654),check("conversation_offset",20),check("loaded_message_id","preview-work:Projects:long-4"),
                       check("editor","Reply while reviewing earlier messages.","contains"),
                       click(1290,654),check("conversation_offset",0),check("loaded_message_id","preview-work:INBOX:long-24"),
                       check("editor","Reply while reviewing earlier messages.","contains"),shot("inline-thread-newer-page"))

    def test_inline_reply_find_scroll_and_switch_preserve_draft_focus(self):
        started = self.mcp.call("desktop.start",html_mail=True)
        print(f"Inline Find and scrolling: {started['artifacts']}", flush=True)
        self.mcp.batch(click(400,mail_row_y(3)),check("selected","Long formatted letter"),check("html_ready",True),
                       key("r"),check("composer.visible",True),check("focused_input","compose-body"),
                       type_text("A reply above the long original."), key("ctrl+f"),check("focused_input","find-message"),
                       type_text("Paragraph"),check("find_count",201),check("find_pending",False),key("Return"),
                       check("find_active",1),check("html_view_current",True),shot("inline-find-original"),
                       key("Escape"),check("find_open",False),check("composer.visible",True),
                       click(350,mail_row_y(0)),check("composer.visible",False),key("r"),check("composer.visible",True),
                       check("focused_input","compose-body"),type_text("A second draft starts at its editor."),
                       check("editor","A second draft starts at its editor.","contains"),shot("inline-switch-resets-reader-scroll"),
                       click(350,mail_row_y(3)),check("selected","Long formatted letter"),check("composer.visible",True),
                       check("editor","A reply above the long original.","contains"),shot("inline-long-reply-restored"))

    def test_queued_send_closes_composer_while_providers_are_held_and_survives_restart(self):
        self.mcp.call("desktop.start", persistent=True, held_provider_slots=True)
        self.mcp.batch(key("r"), check("composer.visible", True),
                       check("focused_input", "compose-body"), type_text("Keep this queued reply."),
                       click(675, 564), check("composer.visible", False),
                       check("outgoing_pending", 1), check("busy", []),
                       click(91, 516), check("dialog", "Outbox"),
                       check("outgoing_rows.0.delivery", "Queued"), shot("queued-send-held-providers"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("outgoing_pending", 1), click(91, 516), check("dialog", "Outbox"),
                       check("outgoing_rows.0.delivery", "Queued"), shot("queued-send-after-restart"),
                       click(532, 562), check("outgoing_pending", 0), check("busy", []),
                       check("draft_count", 1), shot("queued-send-returned-to-drafts"))

    def test_send_preparation_closes_editor_before_mime_and_cancel_fences_late_bytes(self):
        self.mcp.call("desktop.start", persistent=True, held_provider_slots=True, mail_actions="slow")
        self.mcp.batch(key("r"), check("composer.visible", True),
                       check("focused_input", "compose-body"), type_text("Cancel before MIME is ready."),
                       click(675, 564), check("composer.visible", False),
                       check("outgoing_pending", 1), check("busy", []),
                       click(91, 516), check("dialog", "Outbox"),
                       check("outgoing_rows.0.delivery", "Preparing"), shot("send-preparing-editor-closed"),
                       click(532, 562), check("outgoing_pending", 0), check("busy", []),
                       wait(1800), check("outgoing_pending", 0), check("draft_count", 1),
                       shot("send-preparing-cancelled"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("outgoing_pending", 0), check("draft_count", 1),
                       shot("send-preparing-cancelled-restarted"))

    def test_inline_composer_send_preparation_allows_another_reply_and_preserves_failure(self):
        started = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Inline send navigation: {started['artifacts']}", flush=True)
        self.mcp.batch(key("r"),check("composer.visible",True),check("focused_input","compose-body"),
                       type_text("First reply awaiting send."))
        first = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(675,564),check("busy","send:"+first,"contains"),
                       click(350,330),check("composer.visible",False),key("r"),
                       check("composer.visible",True),check("focused_input","compose-body"),
                       type_text("Second reply stays editable."),check("busy","send:"+first,"contains"),
                       shot("inline-browsing-during-send"),
                       check("notice","Sending is disabled in preview","contains"),
                       check("editor","Second reply stays editable.","contains"),shot("inline-send-failure-keeps-other-reply"),
                       click(350,230),check("composer.id",first),check("editor","First reply awaiting send.","contains"),
                       shot("inline-failed-send-draft-reopened"))

    def test_inline_composer_collapse_focus_and_selection_do_not_mutate_mail(self):
        self.mcp.batch(key("r"), check("composer.visible",True), check("focused_input","compose-body"),
                       type_text("First line\nSecond line"), key("ctrl+a"), type_text("Replacement reply"),
                       key("ctrl+d"), key("BackSpace"), check("editor","Replacement repl", "contains"),
                       check("total",120), check("mail_pending",0), check("mail_selection.mode",False),
                       click(1324,119), check("composer.minimized",True), check("focused_input",None), shot("inline-collapsed-reply"),
                       click(1324,119), check("composer.minimized",False), check("focused_input","compose-body"),
                       key("ctrl+End"), type_text("y retained"), check("editor","Replacement reply retained","contains"),
                       click(575,155), check("mail_selection.mode",True), check("composer.visible",False),
                       click(350,230), click(350,330), check("mail_selection.count",2),
                       shot("inline-draft-parked-for-selection"))

    def test_inline_composer_opens_in_reader_and_reply_keeps_original_below(self):
        self.mcp.batch(key("c"), check("composer.visible", True), check("dialog", None),
                       wait(100), shot("inline-new-message"), key("Escape"),
                       check("composer.visible", False), key("r"), check("composer.visible", True),
                       check("composer.reply.mail_id", None, "ne"), check("dialog", None),
                       check("editor", ""), wait(100), shot("inline-reply-original-below"))

    def test_reply_include_original_preference_override_and_restart(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Reply quote preference: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(1150, 88), type_text("include original"),
                       check("settings_matches.0", "Composing"), click(500, 289),
                       check("settings_group", "Composing"), check("reply_include_original", True),
                       wait(100), shot("reply-quote-preference-default"),
                       click(288, 342), check("reply_include_original", False),
                       check("saved_reply_include_original", False), check("preferences_saved", True),
                       wait(100), shot("reply-quote-preference-off"),
                       key("ctrl+1"), check("tab", "Mail"), wait(80),
                       key("r"), check("composer.visible", True), check("focused_input", "compose-body"),
                       check("composer.reply.include_quote", False), wait(100),
                       shot("reply-quote-starts-unchecked"),
                       click(652, 525), check("composer.reply.include_quote", True),
                       check("reply_include_original", False), wait(100),
                       shot("reply-quote-overridden-for-this-reply"))
        overridden = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(key("Escape"), check("composer.visible", False), check("draft_count", 1),
                       {"type": "restart"}, check("reply_include_original", False),
                       check("saved_reply_include_original", False),
                       key("r"), check("composer.visible", True), check("composer.id", overridden),
                       check("composer.reply.include_quote", True), wait(100),
                       shot("reply-quote-saved-draft-kept-after-restart"),
                       key("Escape"), check("composer.visible", False),
                       click(400, mail_row_y(1)), check("selected_id", "preview-work:INBOX:1.0", "ne"),
                       key("r"), check("composer.visible", True), check("composer.id", overridden, "ne"),
                       check("composer.reply.include_quote", False), wait(100),
                       shot("reply-quote-new-reply-after-restart"), key("Escape"),
                       check("composer.visible", False),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690, 366), check("dark", True),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       click(650, 88), key("ctrl+a"), type_text("quote"),
                       check("settings_matches.0", "Composing"), click(450, 289),
                       check("settings_group", "Composing"), wait(150),
                       shot("reply-quote-preference-compact-dark"),
                       key("ctrl+1"), check("tab", "Mail"), wait(150),
                       click(400, mail_row_y(2)), key("r"), check("composer.visible", True),
                       check("composer.reply.include_quote", False), wait(150),
                       shot("reply-quote-composer-compact-dark"))

    def test_inline_composer_switches_two_replies_with_attachments_and_restarts(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Inline reply sessions: {started['artifacts']}", flush=True)
        fixture = Path(started["artifacts"]) / "reply attachment.txt"
        fixture.write_text("Original attachment bytes survive draft switching and restart.")
        self.mcp.batch(key("r"), check("composer.visible", True), check("focused_input", "compose-body"),
                       type_text("Reply for the first conversation."),
                       check("editor", "Reply for the first conversation.", "contains"))
        first = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(click(350, 330), check("composer.visible", False), key("r"),
                       check("composer.visible", True), check("focused_input", "compose-body"),
                       type_text("Reply for the second conversation."),
                       check("editor", "Reply for the second conversation.", "contains"))
        second = self.mcp.call("desktop.state")["composer"]["id"]
        self.assertNotEqual(first, second)
        self.mcp.batch(click(350, 230), check("composer.id", first),
                       check("editor", "Reply for the first conversation.", "contains"),
                       click(350, 330), check("composer.id", second),
                       check("editor", "Reply for the second conversation.", "contains"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       key("ctrl+1"), check("tab", "Mail"), check("composer.id", second),
                       check("editor", "Reply for the second conversation.", "contains"), wait(100),
                       shot("inline-two-replies-restored"),
                       click(750, 564), {"type":"choose_file", "path":str(fixture)},
                       check("draft_io", False), check("draft_attachments.0.name", fixture.name),
                       click(350, 230), check("composer.id", first),
                       check("draft_attachments", []), click(350, 330), check("composer.id", second),
                       check("draft_attachments.0.name", fixture.name), shot("inline-file-retained"))
        fixture.unlink()
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("draft_count", 2), click(350, 330), check("composer.id", second),
                       check("editor", "Reply for the second conversation.", "contains"),
                       check("draft_attachments.0.name", fixture.name), shot("inline-reply-after-restart"))

    def test_compose_save_and_reopen_draft(self):
        self.mcp.batch(click(101, 214), check("composer.visible", True), check("focused_input", "to"),
                       shot("compose"))
        # Actual typing, including M, must remain in the input field.
        self.mcp.batch(click(850, 230), type_text("friend@example.com"),
                       click(850, 279), type_text("Meet me Monday"), check("composer.visible", True),
                       click(850, 400), type_text("A message written with the mouse and keyboard."),
                       click(925, 633), check("draft_count", 1), check("composer.visible", True), shot("saved-draft"), key("Escape"), check("composer.visible", False),
                       click(98, 555), check("composer.visible", True),
                       check("compose_fields.to", "friend@example.com"), check("compose_fields.subject", "Meet me Monday"),
                       check("editor", "A message written with the mouse and keyboard.", "contains"), shot("reopened-draft"))

    def recipient_target(self, field, chips, chip=None):
        """A chip's remove button, or a point in the field's own padding.

        Waits for a frame drawn with `chips` chips, since removing one can shrink
        the box. Bounds are content coordinates, equal to window ones before scrolling."""
        deadline = time.monotonic() + 5
        while True:
            drawn = self.mcp.call("desktop.state").get("recipient_fields") or []
            entry = next((entry for entry in drawn if entry["field"] == field), None)
            if entry and len(entry["remove"]) == chips:
                break
            if time.monotonic() > deadline:
                self.fail(f"{field} is not drawn with {chips} chips: {entry}")
            time.sleep(0.05)
        if chip is None:
            x, y, width, height = entry["bounds"]
            return round(x + width - 2), round(y + height - 2)
        x, y, width, height = entry["remove"][chip]
        return round(x + width / 2), round(y + height / 2)

    def test_recipient_chips_paste_remove_and_undo(self):
        for compact in (False, True):
            started = self.mcp.call("desktop.start", width=900 if compact else 1440, height=640 if compact else 920)
            print(f"Recipient chip evidence: {started['artifacts']}", flush=True)
            label = "compact-dark" if compact else "light"
            if compact:
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                               key("ctrl+1"), check("tab", "Mail"))
            self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                           type_text("alex@example.com; sam"),
                           check("compose_recipients.to.chips", ["alex@example.com"]),
                           check("compose_recipients.to.entry", "sam"), check("focused_input", "to"),
                           type_text("@example.com "), check("compose_recipients.to.chips.1", "sam@example.com"),
                           paste_text("a@x.io\nb@x.io;c@x.io, d@x.io"),
                           check("compose_recipients.to.chips",
                                 ["alex@example.com", "sam@example.com", "a@x.io", "b@x.io", "c@x.io"]),
                           check("compose_recipients.to.entry", "d@x.io"), key("Return"),
                           check("compose_recipients.to.entry", ""), type_text("nobody"),
                           # Leaving the field makes the rest a chip, marked because Send rejects it.
                           key("Tab"), check("compose_recipients.to.invalid", ["nobody"]),
                           check("compose_fields.to", "alex@example.com, sam@example.com, a@x.io, b@x.io, c@x.io, d@x.io, nobody"),
                           wait(150), shot(f"recipient-chips-{label}"))
            x, y = self.recipient_target("to", 7, 1)
            self.mcp.batch(click(x, y), check("compose_recipients.to.chips.1", "a@x.io"),
                           check("compose_fields.to", "alex@example.com, a@x.io, b@x.io, c@x.io, d@x.io, nobody"))
            # A press in the field's empty space focuses its entry for Ctrl+Z.
            x, y = self.recipient_target("to", 6)
            self.mcp.batch(click(x, y), check("native_focus", "to"), wait(100), shot(f"recipient-chips-focused-{label}"),
                           key("ctrl+z"), check("compose_recipients.to.chips.1", "sam@example.com"),
                           key("ctrl+shift+z"), check("compose_recipients.to.chips.1", "a@x.io"),
                           key("ctrl+z"), check("compose_recipients.to.chips.1", "sam@example.com"),
                           # Backspace in the empty entry reopens the last chip for editing.
                           key("BackSpace"), check("compose_recipients.to.entry", "nobody"),
                           type_text("@example.com"), key("Return"), check("compose_recipients.to.invalid", []),
                           # Subject and body keep their own histories; mail shortcuts never run.
                           # Tab moves focus through a widget operation, so let it apply before typing.
                           key("Tab"), wait(80), type_text("Plans"), check("compose_fields.subject", "Plans"),
                           key("Tab"), wait(80), type_text("Hello there"), check("editor", "Hello there"),
                           key("ctrl+z"), check("editor", "Hello "), key("ctrl+y"), check("editor", "Hello there"),
                           check("compose_fields.subject", "Plans"), key("shift+Tab"), wait(80), key("ctrl+z"),
                           check("compose_fields.subject", ""), check("editor", "Hello there"),
                           check("tab", "Mail"), check("total", 120), check("dialog", None),
                           check("compose_fields.to",
                                 "alex@example.com, sam@example.com, a@x.io, b@x.io, c@x.io, d@x.io, nobody@example.com"),
                           wait(150), shot(f"recipient-chips-undone-{label}"))

    def test_compose_session_preserves_fields_through_preferences_and_graceful_restart(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Composer session restart evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 230), type_text("friend@example.test"), click(1350, 230), wait(80),
                       click(850, 278), type_text("copy@example.test"),
                       click(850, 327), type_text("private@example.test"),
                       click(850, 376), type_text("A saved session"),
                       click(850, 470), type_text("Keep this text through Preferences."),
                       key("Escape"), check("composer.visible", False), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), check("dialog", None),
                       check("draft_count", 1),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       click(98, 555), check("composer.visible", True),
                       check("compose_fields.to", "friend@example.test"), check("compose_fields.cc", "copy@example.test"),
                       check("compose_fields.bcc", "private@example.test"), check("compose_fields.subject", "A saved session"),
                       check("editor", "Keep this text through Preferences.", "contains"),
                       shot("composer-session-after-preferences"),
                       click(850, 470), key("ctrl+End"), type_text(" Saved before close."))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("draft_count", 1), click(98, 555), check("composer.visible", True),
                       check("compose_fields.to", "friend@example.test"), check("compose_fields.cc", "copy@example.test"),
                       check("compose_fields.bcc", "private@example.test"), check("compose_fields.subject", "A saved session"),
                       check("editor", "Saved before close.", "contains"),
                       shot("composer-session-after-restart"))

    def test_drafts_collapse_context_cancel_and_discard(self):
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 279), type_text("First draft to keep"), check("draft_count", 1),
                       key("Escape"), check("composer.visible", False), check("dialog", None),
                       key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 279), type_text("Second draft to discard"), check("draft_count", 2),
                       key("Escape"), check("composer.visible", False), check("dialog", None), wait(80), shot("drafts-expanded"),
                       click(98, 516), check("drafts_collapsed", True), check("saved_drafts_collapsed", True),
                       shot("drafts-collapsed"), key("ctrl+2"), check("tab", "Calendar"),
                       key("ctrl+1"), check("tab", "Mail"), check("drafts_collapsed", True),
                       click(98, 516), check("drafts_collapsed", False), check("saved_drafts_collapsed", False),
                       click(1400, 36), check("busy", "sync", "contains"), {"type":"click", "x":100,"y":592,"button":3},
                       check("draft_context", None, "ne"), check("busy", []),
                       check("draft_context", None, "ne"), shot("draft-context-after-refresh"),
                       key("Down"), key("Return"), check("dialog", "DiscardDraft"), shot("discard-review-light"),
                       key("n"), check("dialog", None), check("draft_count", 2),
                       {"type":"click", "x":100,"y":592,"button":3}, check("draft_context", None,"ne"),
                       click(190, 649), check("dialog", "DiscardDraft"), key("Return"),
                       check("dialog", None), check("draft_count", 1),
                       check("draft_rows.0.1", "First draft to keep"), shot("draft-discarded"),
                       click(98, 555), check("composer.visible", True), check("compose_fields.subject", "First draft to keep"))

    def test_draft_bin_cancel_failure_retry_and_compact_dark_review(self):
        result = self.mcp.call("desktop.start", discard_failure_once=True)
        fixture = Path(result["artifacts"]) / "discard attachment.txt"
        fixture.write_text("Cached bytes to remove with the draft")
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850,279), type_text("Draft with an attachment"),
                       click(850,400), type_text("Do not lose this on a failed discard."),
                       click(750,633), {"type":"choose_file","path":str(fixture)},
                       check("draft_attachments.0.name", fixture.name), check("draft_io",False), wait(150),
                       click(820,675), check("dialog","DiscardDraft"), shot("discard-attachment-review"),
                       key("Escape"), check("composer.visible", True),
                       check("editor","Do not lose this on a failed discard.","contains"),
                       click(820,675), check("dialog","DiscardDraft"), key("y"),
                       check("notice","Preview storage failure","contains"), check("discard_pending",False),
                       check("draft_count",1), shot("discard-failure-keeps-draft"), key("Escape"),
                       check("composer.visible", True), check("draft_attachments.0.name",fixture.name), wait(80),
                       click(820,675), check("dialog","DiscardDraft"), key("Return"),
                       check("draft_count",0), check("dialog",None), check("draft_attachments",[]))
        self.mcp.call("desktop.start", width=900,height=640)
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"), click(563,366),check("dark",True),
                       key("ctrl+1"),check("tab","Mail"), key("c"),check("composer.visible", True),check("focused_input", "to"),
                       click(680,279),type_text("Compact draft"),check("draft_count",1),
                       click(729,543),check("dialog","DiscardDraft"),shot("discard-review-dark-compact"),
                       key("Escape"),check("composer.visible", True),check("compose_fields.subject","Compact draft"))

    def test_composer_preferences_shortcut_preserves_focused_body(self):
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 400), type_text("Keep comma, and words"),
                       check("editor", "Keep comma, and words"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       key("ctrl+1"), check("tab", "Mail"), check("composer.visible", True),
                       check("editor", "Keep comma, and words"),
                       click(850, 400), key("ctrl+a"), type_text("Normal comma, still works"),
                       check("editor", "Normal comma, still works"),
                       shot("composer-shortcut-preserves-body"))

    def test_draft_save_feedback_survives_switch_and_retries_latest_text(self):
        result = self.mcp.call("desktop.start", draft_save_failure_once=True, persistent=True)
        print(f"Draft save evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 279), type_text("A retained draft"),
                       check("composer.pending", None, "ne"), shot("draft-saving-light"))
        original = self.mcp.call("desktop.state")["composer"]["id"]
        self.mcp.batch(key("Escape"), check("composer.visible", False),
                       key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 279), type_text("B independent draft"),
                       check(f"composer.save_errors.{original}", "Preview storage failure", "contains"),
                       check("draft_count", 1), shot("draft-parked-error-light"),
                       click(98, 555), check("composer.id", original),
                       check("composer.save_error", "Preview storage failure", "contains"),
                       check("compose_fields.subject", "A retained draft"), shot("draft-retry-light"),
                       click(98, 879), check("tab", "Preferences"),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       # The parked composer is already current; wait for the click's own body
                       # focus so a queued click cannot land on the compact layout.
                       click(98, 555), check("composer.id", original), check("focused_input", "compose-body"),
                       {"type": "resize", "width": 900, "height": 640}, check("window_size", [900, 640]),
                       check("composer.save_error", "Preview storage failure", "contains"), shot("draft-retry-dark-compact"),
                       {"type": "resize", "width": 1440, "height": 920}, check("window_size", [1440, 920]),
                       wait(80),
                       click(890, 633), check("composer.save_error", None),
                       check("composer.saved_revision", None, "ne"), check("draft_count", 2),
                       shot("draft-retry-saved-dark"),
                       click(98, 879), check("tab", "Preferences"),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       click(98, 555), check("composer.id", original), check("focused_input", "compose-body"),
                       shot("draft-saved-dark"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("draft_count", 2), click(98, 555), check("composer.visible", True),
                       check("compose_fields.subject", "A retained draft"),
                       check("composer.save_error", None), check("composer.saved_revision", None, "ne"),
                       shot("draft-saved-after-restart"))

    def test_compose_autosaves_and_move_accepts_typed_folder(self):
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 279), type_text("Autosaved thought"),
                       check("draft_count", 1), key("Escape"), check("composer.visible", False), check("dialog", None),
                       key("m"), check("dialog", "Move"), check("focused_input", "folder-search"), type_text("Archive"), key("Return"),
                       check("dialog", None), check("total", 119), shot("keyboard-move-complete"))

    def test_compose_recipients_and_native_file_picker(self):
        fixture = self.artifacts / "planning notes.txt"
        fixture.write_text("These exact bytes must survive reopening the draft.")
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"),
                       click(850, 230), type_text("friend@example.com"), click(1350, 230), wait(80), shot("compose-recipients"),
                       click(850, 278), type_text("copy@example.com"), click(850, 327), type_text("hidden@example.com"),
                       click(850, 376), type_text("Planning with attachments"),
                       click(850, 470), type_text("Please read the attached notes."),
                       click(750, 731), {"type": "choose_file", "path": str(fixture)},
                       check("draft_io", False), check("draft_attachments.0.name", fixture.name), wait(400), shot("compose-attached-file"))
        second = self.artifacts / "review checklist with a long name.txt"
        third = self.artifacts / "project reference materials.bin"
        second.write_text("Second attachment")
        third.write_bytes(bytes([0, 255, 1, 128]))
        self.mcp.batch(click(750, 773), {"type": "choose_file", "path": str(second)},
                       check("draft_io", False), check("draft_attachments.1.name", second.name), wait(400),
                       click(750, 773), {"type": "choose_file", "path": str(third)},
                       check("draft_io", False), check("draft_attachments.2.name", third.name), wait(400), shot("compose-wrapped-attachments"))
        self.mcp.batch(click(812, 726), check("draft_io", False), check("draft_attachments.0.name", second.name),
                       check("draft_attachments.1.name", third.name), wait(150), click(925, 773), key("Escape"), check("composer.visible", False))
        fixture.unlink(); second.unlink(); third.unlink()
        self.mcp.batch(click(98, 555), check("composer.visible", True), check("compose_fields.cc", "copy@example.com"),
                       check("compose_fields.bcc", "hidden@example.com"), check("draft_attachments.0.name", second.name),
                       check("editor", "Please read the attached notes.", "contains"), shot("reopened-attachments"),
                       click(680, 773), check("notice", "Sending is disabled in preview", "contains"),
                       check("composer.visible", True), check("draft_attachments.1.name", third.name), shot("send-failure-keeps-draft"),
                       key("Escape"), check("composer.visible", False), check("dialog", None), key("ctrl+comma"), check("tab", "Preferences"),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       click(98, 555), check("composer.visible", True), shot("composer-dark-attachments"),
                       click(750, 773), {"type": "choose_file"}, check("draft_io", False),
                       check("draft_attachments.1.name", third.name), key("Escape"), check("composer.visible", False), check("dialog", None))


    def test_reply_all_mouse_and_remappable_shortcut(self):
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("prototype"),
                       check("total", 1), key("Escape"), check("html_ready", True), wait(100), click(701, 784), check("composer.visible", True),
                       check("compose_fields.to", "Daniel Park <team@example.com>, colleague@example.com"),
                       check("compose_fields.cc", "copy@example.com"), check("compose_fields.bcc", ""),
                       check("draft_in_reply_to", "<prototype@example.com>"), shot("reply-all-mouse"),
                       key("Escape"), check("dialog", None), key("r"), check("composer.visible", True),
                       check("compose_fields.to", "Daniel Park <team@example.com>"), check("compose_fields.cc", ""),
                       key("Escape"), check("dialog", None), key("shift+r"), check("composer.visible", True),
                       check("compose_fields.cc", "copy@example.com"), shot("reply-all-keyboard"))

    def test_composer_typing_does_not_leave_glyphs_below_editor(self):
        from PIL import Image, ImageChops
        for dark in (False, True):
            result = self.mcp.call("desktop.start",width=900,height=640)
            if dark:
                self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(100),click(563,366),check("dark",True),key("ctrl+1"))
            self.mcp.batch(key("r"),check("composer.visible", True),click(700,370),key("ctrl+a"),
                           {"type":"paste","text":"Hello,\n\nHere is my reply.\n\n" + "\n".join(f"> Quoted message line {i:02}: keep the editor edge clean." for i in range(40))},
                           key("ctrl+Home"),type_text("My reply"),key("Return"),type_text("Thank you"),key("Return"),
                           key("Return"),key("Return"),wait(100),shot(f"composer-typed-edge-{dark}"),
                           {"type":"resize","width":901,"height":640},check("window_size",[901.,640.]),
                           {"type":"resize","width":900,"height":640},check("window_size",[900.,640.]),
                           wait(100),shot(f"composer-repainted-edge-{dark}"))
            directory = Path(result["artifacts"])
            before = Image.open(directory/f"composer-typed-edge-{dark}.webp").convert("RGB")
            after = Image.open(directory/f"composer-repainted-edge-{dark}.webp").convert("RGB")
            # Bottom editor padding and the gap above the compose action bar.
            region = (552,488,848,517)
            difference = ImageChops.difference(before.crop(region),after.crop(region))
            changed = sum(max(p)>32 for p in difference.getdata())
            self.assertLess(changed,60,f"Editor left {changed} stale pixels under its text viewport")
            padding = before.crop((567,498,833,505))
            background = before.getpixel((841,502))
            escaped = sum(max(abs(p[i]-background[i]) for i in range(3))>40 for p in padding.getdata())
            self.assertLess(escaped,8,f"{escaped} glyph pixels escaped into the editor's bottom padding")

    def test_compact_composer_layout(self):
        result = self.mcp.call("desktop.start", width=900, height=640)
        print(f"Compact composer: {result['artifacts']}", flush=True)
        self.mcp.batch(key("c"), check("composer.visible", True), check("focused_input", "to"), shot("compose-compact"),
                       type_text("friend@example.com"), click(820,230), wait(80),
                       click(680,278), type_text("copy@example.com"), click(680,327), type_text("hidden@example.com"),
                       # The body starts below the formatting toolbar.
                       click(680,376), type_text("Compact composer"), click(680,480), type_text("Room to write."),
                       check("compose_fields.to","friend@example.com"), check("compose_fields.cc","copy@example.com"),
                       check("compose_fields.bcc","hidden@example.com"), check("editor","Room to write.","contains"),
                       shot("compose-compact-recipients"), {"type":"hover","x":855,"y":510}, {"type":"scroll","amount":5}, wait(100),
                       shot("compose-compact-actions"), key("Escape"), check("composer.visible",False), check("draft_count",1))

    def test_conversation_footer_reply_remains_visible_after_scrolling(self):
        for layout in ("preview", "compact", "full"):
            for dark in (False, True):
                started = self.mcp.call("desktop.start", conversation_mail=True)
                print(f"Conversation footer {layout}/{dark}: {started['artifacts']}", flush=True)
                if dark:
                    self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(100),
                                   click(690,366), check("dark", True), key("ctrl+1"))
                self.mcp.batch(key("ctrl+k"), check("focused_input", "search"),
                               type_text("Long project review"), check("total",25), key("Escape"),
                               check("conversation_total",25), check("loaded_message_id","preview-work:INBOX:long-24"))
                if layout == "compact":
                    self.mcp.batch({"type":"resize","width":900,"height":640}, wait(150))
                elif layout == "full":
                    self.mcp.batch(double_click(400,mail_row_y(0)), check("full_reader",True), wait(150))
                x, y = (562,552) if layout == "compact" else ((56,834) if layout == "full" else (654,834))
                self.mcp.batch({"type":"hover","x":x+100,"y":400}, {"type":"scroll","amount":12},
                               check("conversation_scroll",300,"gte"),
                               shot(f"conversation-footer-scrolled-{layout}-{dark}"),
                               click(x,y), check("composer.visible",True),
                               check("draft_in_reply_to","<long-24@example.com>"),
                               shot(f"conversation-footer-replied-{layout}-{dark}"))

    def test_conversation_footer_actions_keep_the_collapsed_older_target(self):
        for action_name, x in (("reply-all",701), ("forward",749), ("print",797)):
            self.mcp.call("desktop.start", conversation_mail=True, print_browser="fail")
            self.mcp.batch(check("conversation_total",3), wait(150),
                           click(1322,258), check("conversation_collapsed",True),
                           click(800,344), check("loaded_message_id","preview-work:Sent:launch-1"),
                           check("attachment_count",1), click(1322,344), check("conversation_collapsed",True),
                           check("selected_id","preview-work:INBOX:launch-2"),
                           shot(f"conversation-footer-collapsed-{action_name}"), click(x,834))
            if action_name == "forward":
                self.mcp.batch(check("composer.visible",True), check("draft_in_reply_to",None), check("draft_attachments.0.size",1,"gte"),
                               check("compose_fields.to",""), shot("conversation-footer-forward-target"))
            elif action_name == "print":
                self.mcp.batch(check("print_source","preview-work:Sent:launch-1"),
                               check("print_pending",False), check("composer.visible",False),
                               shot("conversation-footer-print-target"))
            else:
                self.mcp.batch(check("composer.visible",True), check("draft_in_reply_to","<launch-1@example.com>"),
                               check("compose_fields.to","maya@example.com"), shot("conversation-footer-reply-all-target"))

    def test_conversation_footer_uses_older_target_during_html_preparation(self):
        self.mcp.call("desktop.start", conversation_mail=True, html_delay_ms=1200)
        self.mcp.batch(check("conversation_total",3),
                       check("loaded_message_id","preview-work:INBOX:launch-2"), wait(100),
                       click(1322,258), check("conversation_collapsed",True),
                       click(800,430), check("loaded_message_id","preview-work:Archive:launch-0"),
                       check("selected_id","preview-work:INBOX:launch-2"),
                       {"type":"assert","path":"html_ready","value":False},
                       shot("conversation-footer-html-preparing"),
                       click(690,834), check("composer.visible",True),
                       check("composer.reply.mail_id","preview-work:Archive:launch-0"),
                       shot("conversation-footer-html-reply-target"))

    def test_conversation_footer_leaves_the_last_html_line_accessible(self):
        for dark in (False, True):
            self.mcp.call("desktop.start", reading_mail=True)
            if dark:
                # iced dispatches a click queued with Ctrl+1 to the old Preferences tree, where
                # this row's position is the Light card, so wait for Mail before clicking.
                self.mcp.batch(key("ctrl+comma"), check("tab","Preferences"), wait(100),
                               click(690,366), check("dark",True), key("ctrl+1"), check("tab","Mail"))
            self.mcp.batch(click(400,mail_row_y(2)), check("conversation_total",2),
                           check("html_view_current",True), wait(100),
                           click(1322,258), check("conversation_collapsed",True),
                           click(800,344), check("loaded_message_id","preview-work:Archive:reading-2"),
                           check("html_view_current",True),
                           {"type":"resize","width":900,"height":640}, check("html_view_current",True), wait(150),
                           {"type":"hover","x":750,"y":400}, {"type":"scroll","amount":30},
                           check("conversation_scroll",1,"gte"), wait(100),
                           shot(f"conversation-footer-last-html-line-{dark}"))
            state = self.mcp.call("desktop.state")
            _, y, _, height = state["html_body_visible"]
            self.assertGreater(height, 0)
            self.assertLessEqual(y + height - state["conversation_scroll"], 534,
                                 "HTML must end above the reserved footer")
            self.mcp.batch(click(590,554), check("composer.visible",True),
                           check("composer.reply.mail_id","preview-work:Archive:reading-2"))

    def test_conversation_newest_first_survives_reply_parking_and_refresh(self):
        self.mcp.call("desktop.start", conversation_mail=True)
        self.mcp.batch(check("conversation_total", 3),
                       check("conversation_rows.0.remote_id", "launch-2"),
                       check("conversation_rows.1.remote_id", "launch-1"),
                       check("conversation_rows.2.remote_id", "launch-0"),
                       check("loaded_message_id", "preview-work:INBOX:launch-2"),
                       shot("conversation-newest-first-reader"),
                       key("r"), check("composer.visible", True), check("focused_input", "compose-body"), wait(80),
                       type_text("Keep this newest-first reply."),
                       check("editor", "Keep this newest-first reply.", "contains"),
                       check("conversation_rows.0.remote_id", "launch-2"),
                       shot("conversation-newest-first-composer"),
                       click(400, mail_row_y(1)), check("composer.visible", False),
                       click(400, mail_row_y(0)), check("composer.visible", True),
                       check("editor", "Keep this newest-first reply.", "contains"),
                       key("Escape"), check("composer.visible", False),
                       key("ctrl+r"), check("refreshing", True), check("refreshing", False),
                       check("conversation_rows.0.remote_id", "launch-2"),
                       check("loaded_message_id", "preview-work:INBOX:launch-2"),
                       shot("conversation-newest-first-refreshed"))

    def test_conversation_reader_keeps_messages_separate(self):
        self.mcp.call("desktop.start", conversation_mail=True)
        self.mcp.batch(check("selected", "Re: Launch schedule"), check("conversation_total", 3),
                       check("loaded_message_id", "preview-work:INBOX:launch-2"), wait(150), shot("conversation-overview"),
                       click(1322, 258), check("conversation_collapsed", True),
                       click(800, 344), check("loaded_message_id", "preview-work:Sent:launch-1"),
                       check("selected_id", "preview-work:INBOX:launch-2"), check("attachment_count", 1), shot("conversation-sent-message"),
                       key("r"), check("composer.visible", True), check("compose_fields.to", "maya@example.com"),
                       check("draft_in_reply_to", "<launch-1@example.com>"), shot("conversation-reply-target"),
                       key("Escape"), check("dialog", None), check("composer.visible", False), wait(80),
                       click(1366, 343),
                       check("conversation_rows.1.starred", True), check("starred", True),
                       check("loaded_message_id", "preview-work:Sent:launch-1"), shot("conversation-flagged-message"),
                       key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                       type_text("Projects"), key("Return"), check("dialog", None),
                       check("conversation_rows.1.folder", "Projects"), check("loaded_message_id", "preview-work:INBOX:launch-2"),
                       click(1322, 258), check("conversation_collapsed", True), shot("conversation-collapsed"),
                       click(800, 258), check("conversation_collapsed", False),
                       key("ctrl+comma"), check("tab", "Preferences"), click(286, 809), check("group_conversations", False),
                       key("ctrl+1"), check("tab", "Mail"), check("loaded_message_id", "preview-work:INBOX:launch-2"), shot("individual-message-reading"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(286, 809), check("group_conversations", True),
                       click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"),
                       check("conversation_total", 3), shot("conversation-dark"),
                       double_click(400,mail_row_y(0)), check("full_reader", True), shot("conversation-full-reader"),
                       key("Escape"), check("full_reader", False))

    def test_conversation_move_keeps_anchor_after_slow_success_or_failure(self):
        for mode in ("slow", "fail"):
            for newer_focus in (False, True):
                self.mcp.call("desktop.start", conversation_mail=True, mail_actions=mode)
                anchor = "preview-work:INBOX:launch-2"
                older = "preview-work:Sent:launch-1"
                first = "preview-work:Archive:launch-0"
                self.mcp.batch(check("loaded_message_id", anchor), check("conversation_total", 3),
                               wait(150), click(1322, 258), check("conversation_collapsed", True),
                               click(800, 344), check("loaded_message_id", older),
                               key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                               type_text("Projects"), key("Return"), check("dialog", None),
                               {"type":"assert", "path":"mail_pending", "value":1},
                               {"type":"assert", "path":"reader_message_id", "value":older},
                               check("selected_id", anchor))
                if newer_focus:
                    self.mcp.batch(click(1322, 344), check("conversation_collapsed", True),
                                   click(800, 430), check("loaded_message_id", first),
                                   {"type":"assert", "path":"mail_pending", "value":1})
                expected = first if newer_focus else (anchor if mode == "slow" else older)
                self.mcp.batch(check("mail_pending", 0), check("loaded_message_id", expected),
                               check("selected_id", anchor),
                               check("conversation_rows.1.folder", "Projects" if mode == "slow" else "Sent"),
                               shot(f"conversation-move-{mode}-newer-{newer_focus}"))
                if mode == "fail":
                    self.mcp.batch(check("notice", "Open History", "contains"))


    def test_conversation_paging(self):
        self.mcp.call("desktop.start", conversation_mail=True)
        self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("Long project review"),
                       check("total", 25), key("Escape"), check("conversation_total", 25),
                       check("conversation_offset", 0), check("conversation_rows.0.remote_id", "long-24"),
                       wait(150), shot("conversation-latest-page"),
                       click(1377, 194), check("conversation_offset", 20), check("loaded_message_id", "preview-work:Projects:long-4"),
                       check("conversation_rows.4.remote_id", "long-0"), shot("conversation-older-page"),
                       click(1288, 194), check("conversation_offset", 0), check("loaded_message_id", "preview-work:INBOX:long-24"),
                       check("conversation_rows.19.remote_id", "long-5"), shot("conversation-newer-page"),
                       click(1400, 36), check("busy", "sync", "contains"),
                       check("loaded_message_id", "preview-work:INBOX:long-24"), shot("conversation-during-sync"))

    def test_conversation_compact_layout(self):
        self.mcp.call("desktop.start", width=900, height=640, conversation_mail=True)
        self.mcp.batch(check("conversation_total", 3), check("loaded_message_id", "preview-work:INBOX:launch-2"),
                       wait(150), shot("conversation-compact"))

    def test_outbox_delivery_review_and_copy_recovery(self):
        self.mcp.call("desktop.start", outgoing_mail=True)
        self.mcp.batch(check("outgoing_pending", 2), click(91, 516), check("dialog", "Outbox"),
                       check("outgoing_rows.0.subject", "Delivery needs review"),
                       check("outgoing_rows.0.delivery", "Uncertain"), shot("outbox-delivery-review-light"),
                       click(650, 600), check("outgoing_pending", 2), check("outgoing_confirmed", False),
                       click(538, 522), check("notice", "Checking server copies is disabled in preview", "contains"),
                       check("busy", []), wait(150), shot("outbox-after-server-check"),
                       click(482, 532), check("outgoing_confirmed", True), click(650, 570),
                       check("outgoing_pending", 1), check("outgoing_rows.0.subject", "Sent copy needs review"),
                       check("outgoing_confirmed", False), check("busy", []), wait(150), shot("outbox-copy-recovery-light"),
                       click(671, 614), check("outgoing_confirmed", False), check("outgoing_pending", 1),
                       click(482, 574), check("outgoing_confirmed", True), click(671, 614),
                       check("notice", "disabled in preview", "contains"), check("busy", []),
                       check("outgoing_pending", 1), wait(150), shot("outbox-copy-retry-error"),
                       click(799, 584), check("outgoing_pending", 0), check("outgoing_rows", []),
                       shot("outbox-empty-light"), key("Escape"), check("dialog", None),
                       click(100, 555), check("composer.visible", True),
                       check("compose_fields.subject", "Delivery needs review"),
                       check("editor", "A saved message for the outgoing recovery flow.", "contains"),
                       check("draft_count", 1), shot("reviewed-delivery-returned-draft"))

    def test_outbox_compact_dark(self):
        self.mcp.call("desktop.start", width=900, height=640, outgoing_mail=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), {"type": "hover", "x": 100, "y": 400},
                       {"type": "scroll", "amount": 1}, wait(120), click(91, 396), check("dialog", "Outbox"),
                       check("outgoing_rows.0.delivery", "Uncertain"), shot("outbox-delivery-review-dark-compact"),
                       click(260, 462), check("outgoing_pending", 2), check("outgoing_confirmed", False),
                       click(212, 423), check("outgoing_confirmed", True), click(260, 462),
                       check("outgoing_rows.0.delivery", "Accepted"), check("outgoing_confirmed", False),
                       check("draft_count", 0), check("busy", []), wait(150), shot("outbox-recorded-sent-compact"),
                       click(529, 390), check("outgoing_pending", 1),
                       check("outgoing_rows.0.subject", "Sent copy needs review"),
                       check("busy", []), wait(150), shot("outbox-copy-recovery-compact"),
                       click(529, 474), check("outgoing_pending", 0), check("outgoing_rows", []),
                       shot("outbox-empty-compact"), key("Escape"), check("dialog", None),
                       {"type": "hover", "x": 100, "y": 400}, {"type": "scroll", "amount": -1}, wait(120),
                       click(87, 359), check("folder", "Sent"), check("total", 2), shot("local-sent-copies-compact"))

    def test_google_requested_permissions_are_saved_separately_from_the_active_grant(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(375, 156), check("settings_tab", "Accounts"),
                       # The Google card sits above the profile cards: scroll to the
                       # deterministic end, then a fixed distance back up.
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12},
                       wait(150), {"type": "scroll", "amount": -2}, wait(150),
                       check("google_services.drive", False),
                       check("google_services.calendar", "Off"), shot("google-consent-initial-light"),
                       click(350, 504), check("busy", []), check("notice", None),
                       click(288, 389), check("google_services.drive", True), check("saved_google_services.drive", True),
                       click(365, 426), shot("google-consent-calendar-menu-light"),
                       click(355, 497), check("google_services.calendar", "ReadOnly"),
                       check("saved_google_services.calendar", "ReadOnly"),
                       click(288, 389), check("google_services.drive", False), check("saved_google_services.drive", False),
                       wait(80), shot("google-consent-readonly-light"), click(350, 504),
                       check("notice", "Google sign-in is disabled in preview.", "contains"), check("busy", []),
                       key("ctrl+1"), check("tab", "Mail"), key("Down"), check("selected", "Your weekly workspace digest"),
                       key("ctrl+comma"), check("tab", "Preferences"), check("google_services.calendar", "ReadOnly"),
                       check("google_services.drive", False), check("calendar_count", 2),
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("google-consent-saved-light"))

    def test_google_requested_permissions_compact_dark_keep_existing_readonly_access(self):
        result = self.mcp.call("desktop.start", width=900, height=640, google_permissions="read-only")
        print(f"Consent evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(375, 156), check("settings_tab", "Accounts"),
                       {"type": "hover", "x": 760, "y": 550}, {"type": "scroll", "amount": 12}, wait(150),
                       {"type": "scroll", "amount": -4}, wait(150),
                       check("google_services.calendar", "ReadOnly"), check("google_services.drive", False),
                       check("google_grant.access.calendar_write", False), shot("google-consent-initial-dark"),
                       click(266, 302), check("google_services.drive", True),
                       click(340, 339), click(340, 303), check("google_services.calendar", "ReadWrite"),
                       check("saved_google_services.drive", True), check("saved_google_services.calendar", "ReadWrite"),
                       check("google_grant.access.calendar_write", False), check("google_grant.access.drive", False),
                       wait(80), shot("google-consent-requested-both-dark"), key("ctrl+2"), check("tab", "Calendar"),
                       wait(150), shot("google-consent-compact-calendar"),
                       *day_view(), double_click(*calendar_event_point(9, compact=True)),
                       check("dialog", "Event"), check("event_access.update", False), check("event_form.read_only", True),
                       shot("google-consent-existing-readonly-event"), key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       wait(150), click(375, 156), check("settings_tab", "Accounts"),
                       {"type": "hover", "x": 760, "y": 550}, {"type": "scroll", "amount": 12}, wait(150),
                       check("google_services.calendar", "ReadWrite"), check("google_services.drive", True),
                       shot("google-consent-saved-dark"), key("ctrl+1"), check("tab", "Mail"),
                       key("Down"), check("selected", "Your weekly workspace digest"))

    def test_google_partial_permissions(self):
        for mode in ("drive", "calendar", "read-only"):
            self.mcp.call("desktop.start", google_permissions=mode)
            self.mcp.batch(check("google_connected", True), check("google_grant.access.known", True),
                           check("google_grant.access.drive", mode == "drive"),
                           check("google_grant.access.calendar_read", mode != "drive"),
                           key("ctrl+comma"), check("tab", "Preferences"),
                           click(470, 156), check("settings_tab", "Calendars"),
                           click(1240, 820), {"type": "scroll", "amount": 8}, wait(150), shot("google-permissions-" + mode),
                           key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                           double_click(*calendar_event_point(13)), check("dialog", "Event"),
                           check("event_access.update", mode == "calendar"), shot("google-event-" + mode),
                           key("Escape"), check("dialog", None), key("ctrl+comma"),
                           check("tab", "Preferences"), wait(80),
                           click(559, 156), check("settings_tab", "Backups"), shot("google-backup-" + mode),
                           key("ctrl+1"), check("tab", "Mail"), key("Down"),
                           check("selected", "Your weekly workspace digest"))

    def test_google_readonly_permissions_compact_dark(self):
        self.mcp.call("desktop.start", width=900, height=640, google_permissions="read-only")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(470, 156), check("settings_tab", "Calendars"),
                       click(764, 549), {"type": "scroll", "amount": 12}, wait(150),
                       check("google_grant.access.calendar_read", True), check("google_grant.access.calendar_write", False),
                       shot("google-permissions-compact-dark"), key("ctrl+1"), check("tab", "Mail"),
                       key("Down"), check("selected", "Your weekly workspace digest"))

    def test_google_disconnect_preserves_cached_calendars(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(470, 156), check("settings_tab", "Calendars"),
                       check("google_lifecycle.disconnected", False), check("events", 5),
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("google-connection-light"),
                       click(490, 762), check("dialog", "GoogleDisconnect"), shot("google-disconnect-review-light"),
                       click(664, 553), check("dialog", None), check("google_lifecycle.disconnected", False),
                       click(490, 762), check("dialog", "GoogleDisconnect"), key("Escape"), check("dialog", None),
                       click(490, 762), check("dialog", "GoogleDisconnect"), click(545, 553),
                       check("dialog", None), check("google_lifecycle.disconnected", True),
                       check("google_lifecycle.cleanup_pending", False), check("google_connected", False),
                       check("google_archived", "preview-calendar", "contains"), check("calendar_count", 2),
                       check("account_count", 2), check("events", 5), shot("google-disconnected-light"),
                       key("ctrl+2"), check("tab", "Calendar"), shot("google-calendar-offline"),
                       *day_view(), double_click(*calendar_event_point(13)), check("dialog", "Event"),
                       check("event_access.update", False), check("event_access.delete", False),
                       check("event_form.read_only", True), shot("google-offline-event-read-only"),
                       key("Escape"), check("dialog", None), key("ctrl+1"), check("tab", "Mail"),
                       check("total", 120), key("Down"), check("selected", "Your weekly workspace digest"))

    def test_google_disconnect_compact_dark(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(470, 156), check("settings_tab", "Calendars"), shot("google-connection-compact-dark"))
        self.mcp.batch(click(764, 549), {"type": "scroll", "amount": 9}, wait(150), shot("google-connection-controls-compact"),
                       click(480, 482), check("dialog", "GoogleDisconnect"), shot("google-disconnect-review-compact"),
                       click(269, 412), check("dialog", None), check("google_lifecycle.disconnected", True),
                       check("google_lifecycle.cleanup_pending", False), check("events", 5),
                       shot("google-disconnected-compact"), key("ctrl+1"), check("tab", "Mail"),
                       key("Down"), check("selected", "Your weekly workspace digest"), shot("mail-after-google-disconnect"))

    def test_google_sign_in_button_replaces_client_fields(self):
        # The harness gives this build a fictional client; nothing is pasted or shown.
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(470, 156), check("settings_tab", "Calendars"),
                       check("google_sign_in.available", True), check("google_sign_in.label", "Sign in with Google"),
                       check("google_sign_in.enabled", False), check("google_sign_in.legacy_client", False),
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("google-sign-in-button-light"),
                       click(288, 660), check("google_services.drive", True), check("saved_google_services.drive", True),
                       check("google_sign_in.enabled", True), wait(80), shot("google-sign-in-ready-light"),
                       click(352, 775), check("notice", "Google sign-in is disabled in preview.", "contains"),
                       check("busy", []), check("google_sign_in.waiting", False),
                       key("ctrl+1"), check("tab", "Mail"), key("Down"), check("selected", "Your weekly workspace digest"))

    def test_google_sign_in_button_compact_dark(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(470, 156), check("settings_tab", "Calendars"), click(764, 549),
                       {"type": "scroll", "amount": 9}, wait(150), check("google_sign_in.available", True),
                       check("google_sign_in.label", "Sign in with Google"), shot("google-sign-in-button-compact-dark"),
                       click(266, 380), check("google_services.drive", True), check("google_sign_in.enabled", True),
                       wait(80), shot("google-sign-in-ready-compact-dark"),
                       key("ctrl+1"), check("tab", "Mail"), key("Down"), check("selected", "Your weekly workspace digest"))

    def test_google_sign_in_unconfigured_build_explains_the_disabled_button(self):
        result = self.mcp.call("desktop.start", google_client="none")
        print(f"Unconfigured sign-in evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(470, 156), check("settings_tab", "Calendars"),
                       check("google_sign_in.available", False), check("google_sign_in.enabled", False),
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12}, wait(150),
                       click(288, 670), check("google_services.drive", True), check("saved_google_services.drive", True),
                       check("google_sign_in.enabled", False), wait(80),
                       # The disabled button ignores a real click: no save, sign-in or notice.
                       click(352, 785), wait(150), check("notice", None), check("busy", []),
                       check("google_sign_in.waiting", False), shot("google-sign-in-unconfigured-light"),
                       key("ctrl+1"), check("tab", "Mail"), key("Down"), check("selected", "Your weekly workspace digest"))
        result = self.mcp.call("desktop.start", width=900, height=640, google_client="none")
        print(f"Unconfigured compact evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(470, 156), check("settings_tab", "Calendars"), click(764, 549),
                       {"type": "scroll", "amount": 9}, wait(150), check("google_sign_in.available", False),
                       check("google_sign_in.enabled", False), shot("google-sign-in-unconfigured-compact-dark"))

    def test_google_sign_in_legacy_client_keeps_working_with_a_switch_note(self):
        result = self.mcp.call("desktop.start", google_permissions="calendar", google_legacy_client=True)
        print(f"Legacy client evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(check("google_connected", True), check("google_sign_in.legacy_client", True),
                       check("google_sign_in.label", "Reconnect Google"), check("google_sign_in.enabled", True),
                       check("google_grant.client_id", "fixture-own-client.apps.googleusercontent.com"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(470, 156), check("settings_tab", "Calendars"),
                       {"type": "hover", "x": 1220, "y": 790}, {"type": "scroll", "amount": 12}, wait(150),
                       shot("google-sign-in-legacy-client-light"),
                       key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       double_click(*calendar_event_point(13)), check("dialog", "Event"),
                       check("event_access.update", True), key("Escape"), check("dialog", None),
                       key("ctrl+1"), check("tab", "Mail"), key("Down"), check("selected", "Your weekly workspace digest"))
        result = self.mcp.call("desktop.start", width=900, height=640, google_permissions="calendar",
                               google_legacy_client=True)
        print(f"Legacy client compact evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       click(470, 156), check("settings_tab", "Calendars"), click(764, 549),
                       {"type": "scroll", "amount": 12}, wait(150), check("google_sign_in.legacy_client", True),
                       shot("google-sign-in-legacy-client-compact-dark"))

    def test_connection_removal_review_and_cancel(self):
        self.mcp.batch(key("c"), check("composer.visible", True),
                       click(850, 279), type_text("A draft to review before removal"),
                       check("draft_count", 1), key("Escape"), check("dialog", None),
                       key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), shot("accounts-removal-controls"),
                       click(1150, 334), check("dialog", "Removal"), check("removal.messages", 118),
                       check("removal.drafts", 1), shot("account-removal-light"), key("Escape"),
                       check("dialog", None), check("account_count", 2), check("draft_count", 1),
                       click(290, 156), check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(383, 156), check("settings_tab", "Accounts"), click(1150, 334),
                       check("removal.messages", 118), check("removal.drafts", 1), shot("account-removal-dark"),
                       click(890, 555), check("dialog", None), check("account_count", 1), check("draft_count", 0),
                       check("credential_cleanup", 0), shot("account-removed"),
                       key("ctrl+1"), check("tab", "Mail"), check("total", 2),
                       check("selected", "Coffee next Thursday?"), key("Down"),
                       check("selected", "Weekend plans"), shot("remaining-account-mail"))

    def test_account_removal_admission_survives_close_beside_held_sync(self):
        started = self.mcp.call("desktop.start", persistent=True, held_account_sync=True)
        print(f"Durable removal beside held sync: {started['artifacts']}", flush=True)
        self.mcp.batch(check("account_sync_waiting", True), key("ctrl+comma"),
                       check("tab", "Preferences"), wait(80),
                       click(383, 156), check("settings_tab", "Accounts"),
                       click(1150, 334), check("dialog", "Removal"),
                       check("removal.messages", 118), click(890, 555),
                       check("dialog", None), check("account_count", 1),
                       shot("account-removal-background-admitted"),
                       key("ctrl+1"), check("total", 2))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri()+"?mode=ro", uri=True) as cache:
            rows = cache.execute("SELECT id,json_extract(pending,'$.id'),json_extract(pending,'$.stage') FROM connection_tombstones WHERE kind='account' AND pending IS NOT NULL").fetchall()
            self.assertEqual(len(rows), 1)
            account, removal_id, stage = rows[0]
            self.assertTrue(removal_id)
            self.assertIn(stage, ("queued", "cleanup", "succeeded"))
            accounts = json.loads(cache.execute("SELECT value FROM kv WHERE key='accounts'").fetchone()[0])
            self.assertNotIn(account, [row["id"] for row in accounts])
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("account_count", 1), check("total", 2),
                       shot("account-removal-projection-after-restart"))

    def test_account_removal_shows_saved_progress_before_slow_mail_finishes(self):
        started = self.mcp.call("desktop.start", mail_actions="slow")
        print(f"Removal queued behind owned mail write: {started['artifacts']}", flush=True)
        self.mcp.batch(click(570, 215), check("mail_pending", 1),
                       key("ctrl+comma"), check("tab", "Preferences"), click(383, 156), check("settings_tab", "Accounts"),
                       click(1150, 334), check("dialog", "Removal"),
                       check("removal.transfers", 1, "gte"), click(482, 570),
                       check("removal_cancel_transfers", True), click(890, 627),
                       check("dialog", None), check("account_count", 1),
                       check("removal_jobs.0.stage", "queued"),
                       shot("account-removal-waiting-for-owned-write"),
                       check("removal_jobs", []), key("ctrl+1"), check("total", 2),
                       shot("account-removal-owned-write-drained"))

    def test_account_removal_cleanup_failure_survives_restart_and_retries_from_preferences(self):
        started = self.mcp.call("desktop.start", persistent=True)
        print(f"Local removal cleanup recovery: {started['artifacts']}", flush=True)
        database = Path(started["artifacts"]) / "fixture.sqlite"
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect(database) as cache:
            cache.execute("CREATE TRIGGER removal_fixture_failure BEFORE DELETE ON messages BEGIN SELECT RAISE(ABORT,'fixture cleanup unavailable'); END")
        self.mcp.call("desktop.restart")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156), check("settings_tab", "Accounts"),
                       click(1150, 334), check("removal.messages", 118), click(890, 555),
                       check("dialog", None), check("account_count", 1),
                       check("removal_jobs.0.stage", "failed"),
                       shot("account-removal-cleanup-failed"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect(database) as cache:
            original = cache.execute("SELECT json_extract(pending,'$.id') FROM connection_tombstones WHERE kind='account'").fetchone()[0]
            self.assertEqual(cache.execute("SELECT count(*) FROM messages").fetchone()[0], 120)
            cache.execute("DROP TRIGGER removal_fixture_failure")
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("account_count", 1), key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("removal_jobs.0.stage", "failed"),
                       shot("account-removal-cleanup-recovery-after-restart"), click(355, 625),
                       check("removal_jobs", []), key("ctrl+1"), check("total", 2),
                       shot("account-removal-cleanup-retried"))
        with sqlite3.connect(database.as_uri()+"?mode=ro", uri=True) as cache:
            saved = cache.execute("SELECT json_extract(pending,'$.id'),json_extract(pending,'$.stage') FROM connection_tombstones WHERE kind='account'").fetchone()
            self.assertEqual(saved, (original, "succeeded"))

    def test_calendar_removal_review_and_reconnect(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(445, 156),
                       check("settings_tab", "Calendars"), shot("calendar-removal-controls"),
                       click(1150, 334), check("dialog", "Removal"), check("removal.target.id", "preview-calendar"),
                       check("removal.events", 4), shot("calendar-removal-light"),
                       click(495, 550), check("dialog", None), check("calendar_count", 2), check("events", 5),
                       click(1150, 334), check("removal.events", 4), click(890, 550),
                       check("dialog", None), check("calendar_count", 1), check("events", 1),
                       check("removed_google_calendars", 1), check("credential_cleanup", 0), shot("calendar-removed"),
                       click(420, 493), check("calendar_count", 2), check("removed_google_calendars", 0),
                       check("events", 1), shot("calendar-restored"))

    def test_connection_removal_compact(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), click(834, 334), check("dialog", "Removal"),
                       check("removal.messages", 118), shot("account-removal-compact"),
                       key("Escape"), check("dialog", None), check("account_count", 2),
                       click(290, 156), check("settings_tab", "General"), click(563, 366), check("dark", True),
                       click(445, 156), check("settings_tab", "Calendars"), click(834, 334),
                       check("removal.events", 4), shot("calendar-removal-dark-compact"),
                       key("Escape"), check("dialog", None), check("calendar_count", 2),
                       click(834, 334), check("removal.events", 4), click(620, 412),
                       check("dialog", None), check("calendar_count", 1), check("events", 1),
                       shot("calendar-removal-admitted-dark-compact"))

    def test_account_removal_with_unfinished_move(self):
        self.mcp.call("desktop.start", pending_transfer=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), click(1150, 334), check("dialog", "Removal"),
                       check("removal.transfers", 1), shot("account-removal-pending-move"),
                       click(890, 602), wait(80), check("dialog", "Removal"), check("account_count", 2),
                       click(482, 548), check("removal_cancel_transfers", True), shot("account-removal-move-confirmed"),
                       click(890, 602), check("dialog", None), check("account_count", 1),
                       key("ctrl+1"), check("tab", "Mail"), check("total", 2),
                       shot("remaining-account-after-cancelled-move"))

    def test_calendar_connection_discovery(self):
        self.mcp.call("desktop.start", empty_calendars=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(467, 156),
                       check("settings_tab", "Calendars"), shot("calendar-connections-empty"), click(365, 335), check("dialog", "Calendar"), shot("calendar-connection-form"),
                       click(690, 410), type_text("https://calendar.example.test/"), click(690, 489), type_text("alex"),
                       click(690, 569), type_text("fixture-password"), click(520, 625),
                       check("calendar_discovering", False), check("calendar_choices.0.name", "Personal plans"),
                       check("calendar_choices.1.access.create", False), check("calendar_selected", 2), shot("calendar-discovered-choices"),
                       click(482, 438), click(482, 510), check("calendar_selected", 0), click(932, 610),
                       check("dialog", "Calendar"), check("calendar_saving", False),
                       click(482, 438), click(482, 510), check("calendar_selected", 2), click(932, 610),
                       check("dialog", None), check("calendar_sources.0.name", "Personal plans"),
                       check("calendar_sources.1.name", "Team holidays"), check("calendar_sources.1.access.create", False),
                       shot("calendar-connected-choices"))
        self.mcp.batch(click(365, 474), check("dialog", "Calendar"), click(520, 625),
                       check("calendar_error", "Preview connection failed", "contains"), shot("calendar-connection-error"),
                       key("Escape"), check("dialog", None), click(293, 156), check("settings_tab", "General"),
                       click(690, 366), check("dark", True), click(467, 156), check("settings_tab", "Calendars"),
                       click(365, 474), check("dialog", "Calendar"), shot("calendar-connection-dark"),
                       click(690, 410), type_text("https://calendar.example.test/"), click(690, 489), type_text("alex"),
                       click(690, 569), type_text("fixture-password"), click(520, 625),
                       check("calendar_choices.0.name", "Personal plans"), shot("calendar-choices-dark"),
                       click(932, 610), check("dialog", None), check("calendar_saving", False))
        self.assertEqual(len(self.mcp.call("desktop.state")["calendar_sources"]), 2)

    def test_calendar_discovery_compact(self):
        self.mcp.call("desktop.start", width=900, height=640, empty_calendars=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(445, 156),
                       check("settings_tab", "Calendars"), click(343, 335), check("dialog", "Calendar"),
                       shot("calendar-connection-compact"), click(450, 270), type_text("https://calendar.example.test/"),
                       click(450, 349), type_text("alex"), click(450, 429), type_text("fixture-password"),
                       click(250, 485), check("calendar_choices.0.name", "Personal plans"), shot("calendar-choices-compact"))

    def test_calendar_read_only_event(self):
        self.mcp.call("desktop.start", readonly_calendars=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       check("calendar_grid.by_title.A little time outside.locked", True),
                       double_click(*calendar_event_point(13)),
                       check("dialog", "Event"), check("fields.source", "preview-home-calendar"),
                       check("event_form.read_only", True),
                       check("event_access.update", False), check("event_access.delete", False), shot("calendar-read-only-event"),
                       key("Escape"), check("dialog", None), double_click(*EMPTY_SLOT), check("dialog", "Event"),
                       check("event_form.read_only", False),
                       check("fields.source", "preview-calendar"), check("event_access.create", True), shot("calendar-writable-default"))

    def test_calendar_event_creation(self):
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), wait(80), click(*NEW_EVENT),
                       check("dialog", "Event"), check("event_form.all_day", True), shot("new-calendar-event"),
                       click(*EVENT_TITLE), wait(80), type_text("A real calendar flow"),
                       check("event_form.title", "A real calendar flow"),
                       click(*EVENT_SAVE), check("dialog", None), check("events", 6), shot("saved-calendar-event"),
                       *day_view(), double_click(*EMPTY_SLOT), check("dialog", "Event"),
                       check("event_form.all_day", False), check("focused_input", "event-title"),
                       type_text("A timed calendar flow"), click(*EVENT_SAVE), check("dialog", None),
                       check("events", 7), check("calendar_grid.by_title.A timed calendar flow.title", "A timed calendar flow"),
                       wait(150), shot("saved-timed-calendar-event"))

    def test_calendar_views_switch_with_menu_and_keys(self):
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), check("calendar_grid.view", "Week"), wait(150),
                       shot("calendar-week"), key("d"), check("calendar_grid.view", "Day"),
                       key("a"), check("calendar_grid.view", "Schedule"), wait(150), shot("calendar-schedule"),
                       # M stays Move: it neither changes the view nor opens a dialog here.
                       key("m"), wait(150), check("calendar_grid.view", "Schedule"), check("dialog", None),
                       click(1072, 121), wait(250), shot("calendar-view-menu"), click(1072, 228),
                       check("calendar_grid.view", "Month"), wait(150), shot("calendar-month"),
                       click(402, 121), check("calendar_grid.outside_sync_window", False),
                       # The whole year reaches outside the -90/+365 day sync window.
                       key("y"), check("calendar_grid.view", "Year"),
                       check("calendar_grid.outside_sync_window", True), wait(150), shot("calendar-outside-sync-window"),
                       key("w"), check("calendar_grid.view", "Week"),
                       check("calendar_grid.outside_sync_window", False))

    def test_calendar_drag_reschedules_with_pending_projection(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True)
        print(f"Calendar drag evidence: {started['artifacts']}", flush=True)
        quiet = "calendar_grid.by_title.A quiet start"
        x, y = calendar_event_point(9)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       check(quiet + ".when", fixture_when(9)), check(quiet + ".movable", True),
                       drag(x, y, x, y + 96), check(quiet + ".when", fixture_when(11)),
                       check("dialog", None), check("events", 5),
                       check("calendar_actions.0.title", "A quiet start"),
                       check("calendar_actions.0.acknowledged", False),
                       check(quiet + ".emphasis", "Outlined"), check(quiet + ".movable", False),
                       wait(150), shot("calendar-drag-pending"),
                       # A second drag waits for the first change to finish. The
                       # pending-change row above the grid moves it down 33 px.
                       drag(x, y + 129, x, y + 225), wait(150), check(quiet + ".when", fixture_when(11)),
                       check("dialog", None),
                       key("ctrl+1"), check("tab", "Mail"), key("ctrl+2"), check("tab", "Calendar"),
                       check(quiet + ".when", fixture_when(11)), check(quiet + ".emphasis", "Outlined"))
        self.assertEqual(len(self.mcp.call("desktop.state")["calendar_actions"]), 1)

    def test_calendar_read_only_drag_is_refused(self):
        self.mcp.call("desktop.start", readonly_calendars=True)
        outside = "calendar_grid.by_title.A little time outside"
        x, y = calendar_event_point(13)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       check(outside + ".when", fixture_when(13)), check(outside + ".locked", True),
                       drag(x, y, x, y + 96), wait(250), check(outside + ".when", fixture_when(13)),
                       check("calendar_actions", []), check("dialog", None),
                       click(x, y), check("calendar_grid.selected.title", "A little time outside"),
                       key("Delete"), wait(150), check("events", 5), check("calendar_actions", []),
                       shot("calendar-read-only-drag-refused"))

    def test_calendar_delete_key_removes_the_selected_event(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True)
        print(f"Calendar grid delete evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       click(*calendar_event_point(9)), check("calendar_grid.selected.title", "A quiet start"),
                       # A confirmation names the event; Escape and N keep it.
                       key("Delete"), check("dialog", "DeleteEvent"), wait(150), shot("calendar-delete-confirm-light"),
                       key("Escape"), check("dialog", None), check("events", 5), check("calendar_actions", []),
                       key("Delete"), check("dialog", "DeleteEvent"), key("n"), check("dialog", None),
                       check("events", 5), check("calendar_actions", []),
                       key("Delete"), check("dialog", "DeleteEvent"), key("Return"), check("dialog", None),
                       check("events", 4), check("calendar_actions.0.deleting", True),
                       check("calendar_actions.0.acknowledged", False), wait(150), shot("calendar-grid-delete-pending"))
        state = self.mcp.call("desktop.state")
        self.assertNotIn("A quiet start", state["calendar_grid"]["by_title"])
        self.assertIn("A little time outside", state["calendar_grid"]["by_title"])

    def test_calendar_layouts_dark_and_compact(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       key("ctrl+2"), check("tab", "Calendar"), wait(150), shot("calendar-week-dark-compact"),
                       *day_view(), shot("calendar-day-dark-compact"),
                       double_click(*calendar_event_point(9, compact=True)), check("dialog", "Event"),
                       check("event_form.title", "A quiet start"), wait(150), shot("calendar-editor-dark-compact"),
                       key("Escape"), check("dialog", None), check("calendar_grid.selected.title", "A quiet start"),
                       key("Delete"), check("dialog", "DeleteEvent"), wait(150), shot("calendar-delete-confirm-dark-compact"),
                       key("n"), check("dialog", None), check("events", 5),
                       key("a"), check("calendar_grid.view", "Schedule"),
                       wait(150), shot("calendar-schedule-dark-compact"))
        self.mcp.call("desktop.start")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(690, 366), check("dark", True),
                       key("ctrl+2"), check("tab", "Calendar"), wait(150), shot("calendar-week-dark"),
                       *day_view(), double_click(*calendar_event_point(9)), check("dialog", "Event"),
                       wait(150), shot("calendar-editor-dark"), key("Escape"), check("dialog", None),
                       key("Delete"), check("dialog", "DeleteEvent"), wait(150), shot("calendar-delete-confirm-dark"),
                       click(*DELETE_KEEP), check("dialog", None), check("events", 5))

    def test_calendar_save_projects_while_provider_capacity_is_held(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True)
        print(f"Calendar immediate feedback evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), wait(80), click(*NEW_EVENT),
                       check("dialog", "Event"), click(*EVENT_TITLE), wait(80), type_text("Visible before the server"),
                       click(*EVENT_SAVE), check("dialog", None), check("events", 6),
                       check("calendar_actions.0.title", "Visible before the server"),
                       check("calendar_actions.0.acknowledged", False),
                       shot("calendar-pending-save"), key("ctrl+1"), check("tab", "Mail"),
                       key("ctrl+2"), check("tab", "Calendar"), check("events", 6),
                       check("calendar_actions.0.acknowledged", False), shot("calendar-pending-save-after-navigation"),
                       key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(690,366), check("dark", True), key("ctrl+2"), check("tab", "Calendar"),
                       {"type":"resize","width":900,"height":640}, wait(150),
                       check("events", 6), shot("calendar-pending-save-compact-dark"))

    def test_calendar_same_uid_in_different_calendars_edits_and_deletes_correct_event(self):
        outside, quiet = calendar_event_point(13), calendar_event_point(9)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       double_click(*outside), check("dialog", "Event"),
                       check("event_form.title", "A little time outside"), check("fields.source", "preview-home-calendar"),
                       shot("calendar-duplicate-id-edit"), click(*EVENT_TITLE), key("ctrl+a"), type_text("More time outside"),
                       click(*EVENT_SAVE), check("dialog", None), check("events", 5),
                       double_click(*outside), check("dialog", "Event"), check("event_form.title", "More time outside"),
                       check("fields.source", "preview-home-calendar"), click(*EVENT_DELETE), check("dialog", "DeleteEvent"),
                       key("y"), check("dialog", None), check("events", 4),
                       shot("calendar-scoped-deletion"), double_click(*quiet), check("dialog", "Event"),
                       check("event_form.title", "A quiet start"), check("fields.source", "preview-calendar"),
                       key("Escape"), check("dialog", None))

    def test_calendar_queued_save_survives_close_and_crash_with_provider_capacity_held(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True, persistent=True)
        print(f"Calendar durable admission evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(), double_click(*EMPTY_SLOT),
                       check("dialog", "Event"), check("focused_input", "event-title"), type_text("Retained across restart"),
                       click(*EVENT_SAVE), check("dialog", None), check("events", 6),
                       check("calendar_actions.0.admitted", True), check("calendar_actions.0.status", "queued"),
                       shot("calendar-durable-queued"))
        self.mcp.call("desktop.restart")
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), check("events", 6),
                       check("calendar_actions.0.title", "Retained across restart"),
                       check("calendar_actions.0.status", "queued"), shot("calendar-durable-normal-restart"))
        self.mcp.call("desktop.restart", crash=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), check("events", 6),
                       check("calendar_actions.0.title", "Retained across restart"),
                       check("calendar_actions.0.status", "queued"), shot("calendar-durable-crash-restart"))

    def test_calendar_delete_projects_while_provider_capacity_is_held(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True)
        print(f"Calendar immediate delete evidence: {started['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(),
                       double_click(*calendar_event_point(13)), check("dialog", "Event"),
                       check("event_form.title", "A little time outside"),
                       # Keep event returns to the form; the confirmation's own button deletes.
                       click(*EVENT_DELETE), check("dialog", "DeleteEvent"), wait(150), shot("calendar-delete-confirm-from-form"),
                       key("Escape"), check("dialog", "Event"), check("event_form.title", "A little time outside"),
                       check("calendar_actions", []), click(*EVENT_DELETE), check("dialog", "DeleteEvent"),
                       click(*DELETE_CONFIRM), check("dialog", None), check("events", 4),
                       check("calendar_actions.0.deleting", True),
                       check("calendar_actions.0.acknowledged", False), shot("calendar-pending-delete"),
                       key("ctrl+1"), check("tab", "Mail"), key("ctrl+2"), check("tab", "Calendar"),
                       check("events", 4), check("calendar_actions.0.acknowledged", False))

    def test_calendar_authentication_wait_survives_restart_with_visible_recovery(self):
        started = self.mcp.call("desktop.start", held_provider_slots=True, persistent=True)
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), *day_view(), double_click(*EMPTY_SLOT),
                       check("dialog", "Event"), check("focused_input", "event-title"), type_text("Waiting for reconnect"),
                       click(*EVENT_SAVE), check("dialog", None), check("calendar_actions.0.admitted", True))
        self.mcp.call("desktop.close")
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database) as cache:
            identity, data = cache.execute("SELECT id,data FROM calendar_actions").fetchone()
            job = json.loads(data)
            job.update(status="waiting", attempts=1, wait_reason="Authentication", retry_at=None,
                       error="Reconnect or unlock this calendar, then retry")
            cache.execute("UPDATE calendar_actions SET status='waiting',data=? WHERE id=?",
                          (json.dumps(job), identity))
        self.mcp.call("desktop.restart")
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), check("events", 6),
                       check("calendar_actions.0.title", "Waiting for reconnect"),
                       check("calendar_actions.0.status", "waiting"),
                       shot("calendar-authentication-wait-recovery"))
        self.mcp.call("desktop.close")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            stored = json.loads(cache.execute("SELECT data FROM calendar_actions WHERE id=?", (identity,)).fetchone()[0])
        self.assertEqual(stored["status"], "waiting")
        self.assertEqual(stored["attempts"], 1)

    def test_keyboard_pane_navigation_and_full_reader(self):
        self.mcp.batch(key("Down"), check("selected", "Your weekly workspace digest"),
                       key("Up"), check("selected", "A little more room to think"),
                       double_click(420,mail_row_y(0)), check("full_reader", True), shot("full-reader"),
                       key("Escape"), check("full_reader", False),
                       key("Tab"), check("sidebar_focus", True), key("Down"), check("filter", "Flagged"),
                       key("Tab"), check("sidebar_focus", False), click(80, 278), check("filter", "All"),
                       check("selected", "A little more room to think"), click(420,mail_row_y(0)), check("sidebar_focus", False))
        for _ in range(12): self.mcp.batch(key("Down"), wait(25))
        self.mcp.batch(check("inbox_scroll", 1, "gte"), shot("keyboard-scrolled-inbox"))
        state = self.mcp.call("desktop.state")
        index = next(i for i, row in enumerate(state["mail_rows"]) if row["id"] == state["selected_id"])
        self.assertEqual(index, 12)
        self.assertGreaterEqual(index * 60, state["inbox_scroll"])
        self.assertLessEqual((index + 1) * 60, state["inbox_scroll"] + state["inbox_reveal_height"])

    def test_keyboard_inbox_reveal_uses_compact_and_scaled_native_bounds(self):
        self.mcp.batch(key("ctrl+comma"),check("tab","Preferences"),wait(120),
                       click(690,366),check("dark",True),click(1145,623),wait(80),click(1140,509),
                       check("interface_scale",120),check("preferences_saved",True),
                       key("ctrl+1"),check("tab","Mail"),wait(120),
                       {"type":"resize","width":900,"height":640},check("window_size.0",750),check("window_size.1",534,"lte"),wait(120))
        for _ in range(14): self.mcp.batch(key("Down"),wait(25))
        self.mcp.batch(check("inbox_scroll",1,"gte"),shot("keyboard-compact-scaled-row-visible"))
        state=self.mcp.call("desktop.state")
        index=next(i for i,row in enumerate(state["mail_rows"]) if row["id"]==state["selected_id"])
        self.assertEqual(index,14)
        self.assertGreaterEqual(index*60,state["inbox_scroll"])
        self.assertLessEqual((index+1)*60,state["inbox_scroll"]+state["inbox_reveal_height"]+.01)
        for _ in range(14): self.mcp.batch(key("Up"),wait(25))
        self.mcp.batch(check("selected_id",state["mail_rows"][0]["id"]),check("inbox_scroll",0),
                       shot("keyboard-compact-scaled-first-row"))

    def test_sidebar_combined_folders_and_account_collapse(self):
        self.mcp.call("desktop.start", long_folders=True)
        long_folder = "Mailspring/Snoozed/Worldwide correspondence and scheduled delivery"
        self.mcp.batch(shot("sidebar-long-labels-light"), click(100, 577), check("folder", "Projects"), check("total", 1),
                       {"type": "click", "x": 100, "y": 616, "modifiers": ["ctrl"]}, check("total", 2),
                       check("selected_folders.1.folder", long_folder), shot("sidebar-combined-folders"),
                       {"type": "click", "x": 100, "y": 577, "modifiers": ["ctrl"]}, check("total", 1),
                       check("selected_folders.0.folder", long_folder),
                       click(100, 655), check("folder", "WWW MMM WWW MMM WWW MMM WWW MMM"), check("selected_folders", None),
                       {"type": "click", "x": 100, "y": 655, "modifiers": ["ctrl"]}, check("selected_folders", []), check("total", 0),
                       click(100, 538), check("collapsed_accounts", ["preview-work"]), check("preferences_saved", True), shot("sidebar-account-collapsed"),
                       click(100, 538), check("collapsed_accounts", []), check("preferences_saved", True),
                       {"type": "hover", "x": 125, "y": 616}, wait(600), shot("sidebar-long-name-truncation"),
                       click(78, 278), check("folder", "INBOX"), check("selected_folders", None), check("total", 120))

    def test_sidebar_long_labels_compact_dark(self):
        self.mcp.call("desktop.start", width=900, height=640, long_folders=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(563, 366), check("dark", True),
                       key("ctrl+1"), check("tab", "Mail"), shot("sidebar-compact-dark"),
                       {"type": "hover", "x": 110, "y": 520}, {"type": "scroll", "amount": 4}, wait(120),
                       shot("sidebar-compact-dark-folders"), {"type": "scroll", "amount": -20}, wait(100),
                       click(155, 278), check("inbox_expanded", True), shot("sidebar-compact-expanded"))

    def test_mouse_flagging_and_unified_expansion(self):
        self.mcp.batch(click(570, 215), check("starred", False), click(570, 215), check("starred", True), shot("flagged-message-red-outline"),
                       click(186, 278), check("inbox_expanded", True), shot("expanded-unified-inbox"),
                       click(104, 357), check("account", "preview-personal"), check("total", 2),
                       click(186, 278), check("inbox_expanded", False), shot("account-inbox"))

    def test_empty_calendar_offers_connection(self):
        self.mcp.call("desktop.start", empty_calendars=True)
        # Without a calendar that accepts events the grid offers no new ones; the
        # visible New event button explains how to connect one.
        self.mcp.batch(key("ctrl+2"), check("tab", "Calendar"), wait(80), check("calendar_grid.create", False),
                       double_click(700, 474), wait(150), check("dialog", None),
                       click(*NEW_EVENT), check("dialog", "Event"), check("calendar_connected", False),
                       shot("empty-calendar-event"))

    def test_reply_history_sender_attachments_and_image_exceptions(self):
        for index, x in enumerate([1115, 1218, 1324]):
            if index: self.mcp.call("desktop.start")
            self.mcp.batch(key("ctrl+k"), check("focused_input", "search"), type_text("prottoype"), check("total", 1), key("Escape"),
                           check("reply_count", 1), check("attachment_count", 4), check("images_allowed", False),
                           check("html_ready", True), wait(100), shot("prototype-html-layout"))
            self.toggle_html_quotes(False)
            self.mcp.batch(wait(100), shot("expanded-html-reply"))
            self.toggle_html_quotes(True)
            self.mcp.batch(click(740, 243), check("dialog", "Sender"), shot("sender-details"), key("Escape"), check("dialog", None),
                           click(x, 376), check("images_allowed", True), wait(100), shot(f"image-exception-{index}"))
        self.mcp.batch(click(770,320), check("html_formatted", False), check("reader_text_ready", True),
                       wait(100), shot("plain-quoted-history"), click(740,419), check("expanded_replies", 0, "contains"),
                       wait(100), shot("plain-quoted-history-expanded"))
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(730, 156), check("settings_tab", "Privacy"), shot("privacy-preferences"))

    def test_reading_preferences_and_cross_account_move(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(286, 737), check("unified", False), click(286, 737), check("unified", True),
                       click(286, 773), check("cross_account_moves", True),
                       click(1145, 566), wait(80), shot("font-size-menu"), click(1140, 173), check("reader_size", 11),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), key("m"), check("dialog", "Move"), shot("cross-account-destination"),
                       click(710, 294), wait(80), click(710, 370), check("fields.move_account", "preview-personal"),
                       click(670, 353), type_text("archvie"), key("Return"), check("dialog", None), check("total", 119),
                       click(183, 278), check("inbox_expanded", True), click(104, 357), check("account", "preview-personal"), click(183, 278), check("inbox_expanded", False), click(85, 399), check("folder", "Archive"),
                       check("total", 1), check("selected", "A little more room to think"), shot("transferred-message"))

    def test_account_wizard_security_and_connection_testing(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156), check("settings_tab", "Accounts"), shot("account-settings-before-add"), click(354, 474), check("dialog", "Account"), shot("account-identity"),
                       click(674, 444), type_text("Fastmail"), check("fields.name", "Fastmail"), click(664, 524), type_text("test@example.com"), check("fields.email", "test@example.com"),
                       click(572, 580), check("fields.host", "imap.fastmail.com"), click(936, 635), check("fields.setup_step", "1"), shot("account-incoming"),
                       click(690, 408), wait(80), click(690, 482), check("fields.incoming_security", "StartTls"), check("fields.port", "143"),
                       click(560, 701), check("fields.test_incoming", "Test workspaces do not connect", "contains"), shot("tested-incoming"), click(683, 179), check("fields.setup_step", "2"), shot("account-smtp"), click(686, 347), wait(80), click(686, 420),
                       check("fields.smtp_security", "StartTls"), check("fields.smtp_port", "587"),
                       click(544, 598), check("fields.test_smtp", "Test workspaces do not connect", "contains"), shot("tested-smtp"),
                       click(700, 772), type_text("Sent Mail"), check("fields.sent_folder", "Sent Mail"),
                       click(704, 692), wait(100), shot("sent-copy-policy-menu"),
                       click(664, 620), check("fields.sent_copy", "ServerManaged"),
                       click(704, 692), wait(100), click(664, 655), check("fields.sent_copy", "LocalOnly"),
                       check("fields.sent_folder", "Sent Mail"), shot("local-sent-policy"),
                       click(923, 788), check("notice", "Account changes are disabled in preview", "contains"),
                       check("dialog", "Account"), check("fields.sent_copy", "LocalOnly"),
                       check("fields.sent_folder", "Sent Mail"), check("account_count", 2))

    def fill_saved_connection(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), click(354, 474), check("dialog", "Account"),
                       click(674, 444), type_text("Saved connection"), click(664, 524), type_text("fixture@example.test"),
                       click(936, 635), check("fields.setup_step", "1"),
                       click(650, 352), type_text("imap.example.test"), click(650, 668), type_text("fixture-cloud-incoming"),
                       click(935, 780), check("fields.setup_step", "2"), click(650, 268), type_text("smtp.example.test"),
                       click(472, 550), check("fields.smtp_separate", "true"), click(650, 591), type_text("fixture-cloud-smtp"),
                       click(923, 861), check("dialog", None), check("account_count", 2))

    def saved_connection_attempts(self, started):
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            return [json.loads(row[0]) for row in cache.execute("SELECT data FROM account_setup_attempts ORDER BY id")]

    def wait_saved_connection_stage(self, started, stage):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            attempts = self.saved_connection_attempts(started)
            if any(item["stage"] == stage for item in attempts):
                return next(item for item in attempts if item["stage"] == stage)
            self.mcp.batch(wait(25))
        self.fail(f"Connection did not reach {stage}: {attempts}")

    def test_account_setup_admission_and_close_with_all_provider_slots_held(self):
        started = self.mcp.call("desktop.start", profile_sync="empty", profile_passwords="ready",
                                persistent=True, held_provider_slots=True)
        print(f"Account admission evidence: {started['artifacts']}", flush=True)
        self.fill_saved_connection()
        attempts = self.saved_connection_attempts(started)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["stage"], "Admitted")
        self.mcp.batch(shot("account-admitted-before-provider-capacity"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        saved = self.saved_connection_attempts(started)
        self.assertEqual(saved[0]["id"], attempts[0]["id"])
        self.assertEqual(saved[0]["stage"], "Interrupted")
        self.mcp.call("desktop.restart")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), check("account_count", 2), shot("account-interrupted-after-restart"),
                       click(350, 657), check("dialog", "Account"), check("fields.name", "Saved connection"),
                       check("fields.host", "imap.example.test"), shot("account-interrupted-review"))
        self.assertEqual(self.saved_connection_attempts(started)[0]["stage"], "Interrupted")

    def test_account_setup_probe_close_recovery_and_checked_activation(self):
        started = self.mcp.call("desktop.start", profile_sync="empty", profile_passwords="ready",
                                persistent=True, mail_actions="slow")
        print(f"Account checked activation evidence: {started['artifacts']}", flush=True)
        self.fill_saved_connection()
        first = self.wait_saved_connection_stage(started, "Staged")
        self.assertEqual(first["stage"], "Staged")
        self.mcp.batch(shot("account-probing-with-old-accounts-active"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.assertEqual(self.saved_connection_attempts(started)[0]["stage"], "Interrupted")
        self.mcp.call("desktop.restart")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(383, 156),
                       check("settings_tab", "Accounts"), click(350, 657), check("dialog", "Account"),
                       check("fields.name", "Saved connection"), click(936, 635), check("fields.setup_step", "1"),
                       shot("account-recovery-requires-credentials"), click(650, 668), type_text("fixture-cloud-incoming"),
                       click(935, 780), check("fields.setup_step", "2"), click(650, 591), type_text("fixture-cloud-smtp"),
                       click(923, 861), check("dialog", None), check("account_count", 2),
                       {**check("account_count", 3), "timeout_ms": 8000}, shot("account-checked-activation"))
        attempts = self.saved_connection_attempts(started)
        self.assertEqual(len(attempts), 2)
        active = next(item for item in attempts if item["stage"] == "Activated")
        self.assertNotEqual(active["id"], first["id"])
        self.assertEqual(next(item for item in attempts if item["id"] == first["id"])["stage"], "Cancelled")
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("account_count", 3), key("ctrl+comma"), check("tab", "Preferences"),
                       click(383, 156), check("settings_tab", "Accounts"), shot("account-active-after-restart"))
        database = Path(started["artifacts"]) / "fixture.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cache:
            binding = cache.execute("SELECT attempt,data FROM account_credential_slots WHERE account=?", (active["account"]["id"],)).fetchone()
        self.assertEqual(binding[0], active["id"])
        self.assertEqual(json.loads(binding[1]), active["slots"])

    def test_account_setup_rejection_remains_actionable_in_compact_dark_preferences(self):
        started = self.mcp.call("desktop.start", profile_sync="empty", profile_passwords="reject",
                                persistent=True, mail_actions="slow")
        print(f"Account rejection evidence: {started['artifacts']}", flush=True)
        self.fill_saved_connection()
        self.mcp.batch(key("ctrl+1"), check("tab", "Mail"),
                       {**check("notice", "Account setup needs attention", "contains"), "timeout_ms": 8000},
                       check("account_count", 2), key("ctrl+comma"), check("tab", "Preferences"),
                       click(290, 156), check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(383, 156), check("settings_tab", "Accounts"),
                       {"type": "resize", "width": 980, "height": 760}, check("window_size", [980, 760]),
                       shot("account-failed-compact-dark"))
        self.assertEqual(self.saved_connection_attempts(started)[0]["stage"], "Failed")
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        self.mcp.call("desktop.restart")
        self.mcp.batch(check("account_count", 2), check("dark", True),
                       {"type": "resize", "width": 1440, "height": 920}, check("window_size", [1440, 920]),
                       key("ctrl+comma"), check("tab", "Preferences"), click(383, 156), check("settings_tab", "Accounts"),
                       shot("account-failure-after-restart"), click(350, 657), check("dialog", "Account"),
                       check("fields.name", "Saved connection"), check("fields.host", "imap.example.test"))
        self.assertEqual(self.saved_connection_attempts(started)[0]["stage"], "Failed")

    def test_background_sync_keeps_navigation_responsive(self):
        for appearance in ("light", "dark"):
            if appearance == "dark":
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                               click(690, 366), check("dark", True),
                               key("ctrl+1"), check("tab", "Mail"))
            self.mcp.batch(shot(f"compact-header-{appearance}"),
                           click(1400, 36), check("busy", "sync", "contains"),
                           shot(f"compact-header-syncing-{appearance}"),
                           click(87, 159), check("tab", "Calendar"),
                           shot(f"responsive-during-sync-{appearance}"), check("busy", []))

    def test_ftp_backup_security_setup_retry_and_restart(self):
        result = self.mcp.call("desktop.start", persistent=True)
        print(f"FTP backup evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       click(1100, 339), wait(80), click(1080, 523),
                       check("backup_destination", "Ftp"), check("saved_backup_ftp.security", "ExplicitTls"),
                       shot("ftp-secure-default"), click(385, 711),
                       check("notice", "FTP hostname", "contains"),
                       click(440, 414), type_text("backup.example.test"),
                       click(440, 574), type_text("fixture-user"),
                       click(900, 574), type_text("/archive"),
                       click(1100, 494), wait(80), shot("ftp-security-menu"), click(1080, 417),
                       check("saved_backup_ftp.security", "ImplicitTls"), check("fields.ftp_port", "990"),
                       click(1100, 414), key("ctrl+a"), type_text("2121"),
                       click(1100, 494), wait(80), click(1080, 455),
                       check("saved_backup_ftp.security", "Plain"), check("fields.ftp_port", "2121"),
                       shot("ftp-plain-connection-warning"),
                       click(1100, 494), wait(80), click(1080, 380),
                       check("saved_backup_ftp.security", "ExplicitTls"), check("fields.ftp_port", "2121"),
                       click(440, 654), type_text("fixture-ftp-password"), shot("ftp-masked-password"),
                       click(385, 711), check("ftp_connection.error", "disabled in preview", "contains"),
                       check("ftp_connection.pending", False), check("preferences_saved", True),
                       check("saved_backup_ftp.username", "fixture-user"), check("saved_backup_ftp.directory", "/archive"),
                       click(440, 414), key("ctrl+a"), type_text("retry.example.test"),
                       check("ftp_connection", None), click(440, 654), type_text("fixture-ftp-password"),
                       click(385, 711), check("ftp_connection.error", "disabled in preview", "contains"),
                       check("preferences_saved", True), shot("ftp-connection-retry"))
        self.assertNotIn("fixture-ftp-password", json.dumps(self.mcp.call("desktop.state")))
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       check("saved_backup_ftp.host", "retry.example.test"), check("saved_backup_ftp.security", "ExplicitTls"),
                       check("saved_backup_ftp.port", 2121), key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"), check("ftp_connection", None),
                       check("fields.ftp_username", "fixture-user"), shot("ftp-settings-reopened"),
                       click(290, 156), check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640}, wait(150), shot("ftp-compact-dark"),
                       {"type": "hover", "x": 780, "y": 510}, {"type": "scroll", "amount": 3},
                       wait(100), shot("ftp-compact-dark-credentials"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect(f"file:{Path(result['artifacts']) / 'fixture.sqlite'}?mode=ro", uri=True) as saved:
            values = " ".join(str(row) for row in saved.execute("SELECT value FROM kv"))
            self.assertNotIn("fixture-ftp-password", values)

    def test_sftp_backup_host_identity_setup_and_restart(self):
        result = self.mcp.call("desktop.start", persistent=True)
        print(f"SFTP backup evidence: {result['artifacts']}", flush=True)
        first = "SHA256:" + base64.b64encode(bytes([1] * 32)).decode().rstrip("=")
        changed = "SHA256:" + base64.b64encode(bytes([2] * 32)).decode().rstrip("=")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       click(1100, 339), wait(80), click(1080, 484),
                       check("backup_destination", "Sftp"), shot("sftp-backup-setup"),
                       click(440, 414), type_text("offline.example.test"),
                       click(440, 494), type_text("fixture-user"),
                       click(900, 494), type_text("/archive"),
                       click(385, 630), check("sftp_host_key.error", "unavailable", "contains"),
                       shot("sftp-host-retry"), click(440, 414), key("ctrl+a"),
                       type_text("backup.example.test"), click(385, 630),
                       check("sftp_host_key.fingerprint", "SHA256:", "contains"),
                       check("sftp_host_key.verified", False), shot("sftp-host-review"),
                       click(390, 836), check("fields.sftp_fingerprint", ""),
                       click(1135, 730), click(440, 494), key("ctrl+a"), key("ctrl+v"),
                       check("fields.sftp_username", first), key("ctrl+a"), type_text("fixture-user"),
                       click(302, 798), check("sftp_host_key.verified", True),
                       click(390, 836), check("sftp_host_key", None),
                       check("preferences_saved", True), check("saved_backup_sftp.fingerprint", first),
                       click(440, 710), type_text("fixture-sftp-password"),
                       click(385, 767), check("sftp_connection.error", "disabled in preview", "contains"),
                       check("sftp_connection.pending", False), check("preferences_saved", True),
                       check("saved_backup_sftp.username", "fixture-user"),
                       check("saved_backup_sftp.directory", "/archive"), shot("sftp-connection-settings-saved"),
                       click(440, 414), key("ctrl+a"), type_text("changed.example.test"),
                       click(385, 630), check("sftp_host_key.fingerprint", changed),
                       check("sftp_host_key.verified", False), check("fields.sftp_fingerprint", first),
                       shot("sftp-host-changed-review"), click(390, 836),
                       check("fields.sftp_fingerprint", first), click(302, 798),
                       check("sftp_host_key.verified", True), click(390, 836),
                       check("sftp_host_key", None), check("preferences_saved", True),
                       check("saved_backup_sftp.fingerprint", changed),
                       check("saved_backup_sftp.host", "changed.example.test"),
                       check("backup_ready", False), shot("sftp-host-change-saved"))
        self.assertNotIn("fixture-sftp-password", json.dumps(self.mcp.call("desktop.state")))
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       check("saved_backup_sftp.fingerprint", changed),
                       check("saved_backup_sftp.host", "changed.example.test"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       check("sftp_host_key", None), check("sftp_connection", None),
                       check("fields.sftp_username", "fixture-user"), shot("sftp-settings-reopened"),
                       click(290, 156), check("settings_tab", "General"),
                       click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       shot("sftp-compact-dark"), {"type": "hover", "x": 780, "y": 510},
                       {"type": "scroll", "amount": 3}, wait(100), shot("sftp-compact-dark-credentials"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect(f"file:{Path(result['artifacts']) / 'fixture.sqlite'}?mode=ro", uri=True) as saved:
            values = " ".join(str(row) for row in saved.execute("SELECT value FROM kv"))
            self.assertNotIn("fixture-sftp-password", values)


    def test_s3_backup_setup_native_validation_and_saved_target(self):
        result = self.mcp.call("desktop.start", persistent=True)
        print(f"S3 backup evidence: {result['artifacts']}", flush=True)
        # Cross-lane save regression: backup setup must keep the palette saved
        # through the global header, including after the failed fixture test.
        self.open_color_preferences()
        self.mcp.batch(click(1100,436), key("ctrl+a"), type_text("#007F73"),
                       click(1350,88), check("saved_palettes.light.primary", "#007F73"),
                       click(1150,88), key("ctrl+a"), key("BackSpace"), check("settings_search", ""))
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       click(1100, 339), wait(80), shot("s3-backup-provider-menu"),
                       click(1080, 445), check("backup_destination", "S3"),
                       click(375, 744), check("notice", "valid S3 bucket", "contains"),
                       click(430, 494), type_text("shep-fixture-bucket"),
                       click(500, 414), key("ctrl+a"), type_text("http://s3.example.test"),
                       click(375, 744), check("notice", "HTTPS", "contains"),
                       click(500, 414), key("ctrl+a"), type_text("https://s3.example.test"),
                       click(500, 574), key("ctrl+a"), type_text("desktop/backups/"),
                       click(288, 619), click(420, 689), type_text("fixture-access-key"),
                       click(375, 744), check("notice", "Enter both", "contains"),
                       click(900, 689), type_text("fixture-secret-key"),
                       shot("s3-backup-setup"), click(375, 744),
                       check("s3_connection.error", "disabled in preview", "contains"),
                       check("s3_connection.pending", False), check("preferences_saved", True),
                       check("notice", None),
                       check("saved_backup_s3.bucket", "shep-fixture-bucket"),
                       check("saved_backup_s3.endpoint", "https://s3.example.test"),
                       check("saved_backup_s3.prefix", "desktop/backups/"),
                       check("saved_backup_s3.path_style", False), shot("s3-backup-test-recovery"))
        # Secrets are never exposed through the observation-only MCP state.
        encoded = json.dumps(self.mcp.call("desktop.state"))
        self.assertNotIn("fixture-access-key", encoded)
        self.assertNotIn("fixture-secret-key", encoded)
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       check("backup_destination", "S3"),
                       check("saved_backup_s3.bucket", "shep-fixture-bucket"),
                       check("saved_backup_s3.prefix", "desktop/backups/"),
                       check("saved_backup_s3.path_style", False),
                       check("palettes.light.primary", "#007F73"),
                       check("saved_palettes.light.primary", "#007F73"),
                       check("s3_connection", None), shot("s3-backup-reopened"),
                       click(290, 156), check("settings_tab", "General"),
                       click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       shot("s3-backup-compact-dark"),
                       {"type": "hover", "x": 780, "y": 510}, {"type": "scroll", "amount": 3},
                       wait(100), shot("s3-backup-compact-dark-credentials"))
        self.assertEqual(self.mcp.call("desktop.close")["returncode"], 0)
        with sqlite3.connect(f"file:{Path(result['artifacts']) / 'fixture.sqlite'}?mode=ro", uri=True) as saved:
            values = " ".join(str(row) for row in saved.execute("SELECT value FROM kv"))
            self.assertNotIn("fixture-access-key", values)
            self.assertNotIn("fixture-secret-key", values)

    def test_backup_all_native_independent_progress_exclusion_and_restart(self):
        result = self.mcp.call("desktop.start", backup_run="ready")
        root = Path(result["artifacts"]) / "backup-targets"
        print(f"Combined backup evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), shot("backup-all-ready"),
                       click(1080, 334), click(1080, 334),
                       check("backup_run.0.status", "Saved"),
                       check("backup_run.1.status", "Uploading"),
                       shot("backup-all-independent-progress"),
                       click(82, 110), check("tab", "Mail"),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       check("backup_run.1.status", "Saved"), shot("backup-all-saved"))
        first = list((root / "first").glob("*.shepbackup"))
        second = list((root / "second").glob("*.shepbackup"))
        self.assertEqual((len(first), len(second)), (1, 1))
        for copy in first + second:
            self.assertTrue(copy.read_bytes().startswith((b"SHEPBK01", b"SHEPBK02")))
            self.assertNotIn(b"A little more room to think", copy.read_bytes())
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(327, 439),
                       check("saved_backup_destinations.1.included", False),
                       click(1080, 334), check("backup_run.0.status", "Saved"))
        self.assertEqual(len(self.mcp.call("desktop.state")["backup_run"]), 1)
        self.assertEqual(len(list((root / "first").glob("*.shepbackup"))), 2)
        self.assertEqual(list((root / "second").glob("*.shepbackup")), second)
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       check("saved_backup_destinations.1.included", False),
                       key("ctrl+comma"), check("tab", "Preferences"), click(290, 156), check("settings_tab", "General"),
                       click(690, 366), check("dark", True), click(559, 156),
                       check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640},
                       shot("backup-all-compact-dark"))

    def test_backup_all_native_unfinished_destination_keeps_setup_explicit(self):
        result = self.mcp.call("desktop.start", backup_run="ready")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(340, 334),
                       check("backup_destinations.2.name", "Backup 3"),
                       check("preferences_saved", True), click(1080, 334),
                       check("backup_run.2.status.NeedsSetup", "first copy", "contains"),
                       check("backup_run.0.status", "Saved"), check("backup_run.1.status", "Saved"),
                       shot("backup-all-unfinished-setup"))
        state = self.mcp.call("desktop.state")
        third = state["backup_destinations"][2]["id"]
        first = state["backup_destinations"][0]["id"]
        self.mcp.batch(click(420, 389), check("backup_selected", first),
                       click(1125, 617), check("backup_selected", third),
                       shot("backup-all-setup-selected"))
        self.assertFalse(self.mcp.call("desktop.state")["backup_ready"])
        self.assertEqual(len(list((Path(result["artifacts"]) / "backup-targets").glob("*/*.shepbackup"))), 2)

    def test_backup_all_native_close_waits_for_receipts(self):
        result = self.mcp.call("desktop.start", backup_run="ready")
        directory = Path(result["artifacts"])
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"),
                       check("backup_run.1.status", "Uploading"),
                       {"type": "close_request"}, check("close_pending", True),
                       shot("backup-all-closing-pending-receipt"), {"type": "wait_exit"})
        self.assertEqual(len(list((directory / "backup-targets" / "first").glob("*.shepbackup"))), 1)
        self.assertEqual(len(list((directory / "backup-targets" / "second").glob("*.shepbackup"))), 1)
        with sqlite3.connect(f"file:{directory / 'fixture.sqlite'}?mode=ro", uri=True) as db:
            prefs = json.loads(db.execute("SELECT value FROM kv WHERE key='preferences'").fetchone()[0])
            self.assertTrue(all(d["last_backup"] and d["ready"] for d in prefs["backup_destinations"]))
        with sqlite3.connect(f"file:{directory / 'backup-uploads.sqlite'}?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 0)

    def test_backup_all_native_lost_ack_retry_and_restart(self):
        result = self.mcp.call("desktop.start", backup_run="recover")
        root = Path(result["artifacts"]) / "backup-targets"
        print(f"Combined backup recovery evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"),
                       check("backup_run.1.status.Failed", "acknowledgment was lost", "contains"),
                       shot("backup-all-recoverable-error"))
        first = list((root / "first").glob("*.shepbackup"))
        second = list((root / "second").glob("*.shepbackup"))
        self.assertEqual((len(first), len(second)), (1, 1))
        original = second[0].read_bytes()
        self.mcp.batch(click(1050, 535), check("backup_run.1.status", "Saved"),
                       check("backup_run.0.status", "Saved"), shot("backup-all-retried-only-failed"))
        self.assertEqual(list((root / "first").glob("*.shepbackup")), first)
        self.assertEqual(list((root / "second").glob("*.shepbackup")), second)
        self.assertEqual(second[0].read_bytes(), original)
        self.mcp.batch({"type": "restart"}, check("ready", True))
        self.assertEqual(list((root / "second").glob("*.shepbackup")), second)

    def test_backup_all_native_restart_recovers_same_reserved_copy(self):
        result = self.mcp.call("desktop.start", backup_run="recover")
        root = Path(result["artifacts"]) / "backup-targets"
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"),
                       check("backup_run.1.status.Failed", "acknowledgment was lost", "contains"),
                       shot("backup-all-before-recovery-restart"))
        first = list((root / "first").glob("*.shepbackup"))
        second = list((root / "second").glob("*.shepbackup"))
        self.assertEqual((len(first), len(second)), (1, 1))
        original = second[0].read_bytes()
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(327, 389),
                       check("saved_backup_destinations.0.included", False),
                       click(1080, 334), check("backup_run.0.status", "Saved"),
                       shot("backup-all-recovered-after-restart"))
        self.assertEqual(list((root / "first").glob("*.shepbackup")), first)
        self.assertEqual(list((root / "second").glob("*.shepbackup")), second)
        self.assertEqual(second[0].read_bytes(), original)

    def test_multiple_backup_destinations_setup_and_restart(self):
        result = self.mcp.call("desktop.start", persistent=True)
        print(f"Multiple backup evidence: {result['artifacts']}", flush=True)
        first = str(Path(result["artifacts"]) / "first-backup")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       click(500, 414), type_text(first), click(1340, 87),
                       check("preferences_saved", True), check("saved_backup_folder", first),
                       click(375, 882), check("backup_destinations.1.name", "Backup 2"),
                       check("preferences_saved", True),
                       check("backup_destinations.0.folder", first),
                       shot("multiple-backup-new-destination"))
        state = self.mcp.call("desktop.state")
        self.assertEqual(len(state["backup_destinations"]), 2)
        first_id = state["backup_destinations"][0]["id"]
        second_id = state["backup_selected"]
        self.assertNotEqual(first_id, second_id)
        second = str(Path(result["artifacts"]) / "second-backup")
        self.mcp.batch(click(500, 657), type_text(first), click(1340, 87),
                       check("notice", "already configured", "contains"),
                       shot("multiple-backup-duplicate"),
                       click(500, 657), key("ctrl+a"), type_text(second),
                       click(500, 520), key("ctrl+a"), type_text("Home archive"),
                       click(400, 737), key("ctrl+a"), type_text("13"),
                       click(1340, 87), check("preferences_saved", True),
                       check("saved_backup_destinations.1.name", "Home archive"),
                       check("saved_backup_destinations.1.copies", 13),
                       click(420, 389), check("backup_selected", first_id),
                       check("saved_backup_folder", first), check("preferences_saved", True),
                       click(420, 439), check("backup_selected", second_id),
                       check("saved_backup_folder", second), check("saved_backup_copies", 13),
                       shot("multiple-backup-switched"),
                       {"type": "restart"}, check("ready", True),
                       check("backup_destinations.0.folder", first),
                       check("backup_destinations.1.name", "Home archive"),
                       check("backup_selected", second_id),
                       key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       click(490, 334), check("dialog", "RemoveBackup"),
                       shot("multiple-backup-remove-review"), key("Escape"), check("dialog", None),
                       check("backup_destinations.1.name", "Home archive"),
                       click(490, 334), check("dialog", "RemoveBackup"),
                       shot("multiple-backup-remove-confirm"),
                       click(675, 546), check("dialog", None),
                       check("preferences_saved", True), check("backup_selected", first_id),
                       check("saved_backup_folder", first), check("saved_backup_copies", 7),
                       shot("multiple-backup-removed"))
        self.assertEqual(len(self.mcp.call("desktop.state")["backup_destinations"]), 1)
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       check("backup_selected", first_id), check("saved_backup_folder", first))
        self.assertEqual(len(self.mcp.call("desktop.state")["backup_destinations"]), 1)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(290, 156), check("settings_tab", "General"),
                       click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640}, wait(150),
                       shot("multiple-backup-compact-dark"),
                       click(420, 389), check("backup_selected", first_id),
                       click(450, 465), key("ctrl+a"), type_text("Home safety copy"),
                       click(820, 87), check("preferences_saved", True),
                       check("saved_backup_destinations.0.name", "Home safety copy"),
                       shot("multiple-backup-compact-dark-edited"))

    def backup_history_recovery(self, mode):
        result = self.mcp.call("desktop.start", backup_run=mode)
        print(f"Backup history {mode} evidence: {result['artifacts']}", flush=True)
        index = 1 if mode == "recover" else 0
        outcome = "NeedsReview" if mode == "recover" else "SavedWithWarning"
        root = Path(result["artifacts"]) / "backup-targets" / ("second" if index else "first")
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.1.status.Failed" if index else "backup_run.0.status.SavedWithWarning",
                             "acknowledgment was lost" if index else "cleanup", "contains"),
                       check("busy", []), click(420, 479 if index else 389),
                       check("preferences_saved", True), {"type": "restart"}, check("ready", True),
                       key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), check("backup_activity.entries.0.outcome", outcome),
                       {"type": "hover", "x": 1000, "y": 750}, {"type": "scroll", "amount": 4}, wait(100))
        original = list(root.glob("*.shepbackup"))
        self.assertEqual(len(original), 1)
        original_bytes = original[0].read_bytes()
        if mode == "warning":
            self.mcp.batch(click(520, 440), type_text(f"fixture passphrase for {root}"))
        self.mcp.batch(click(675, 560), check("backup_activity.open", True),
                       check("backup_activity.loading", False),
                       {"type": "hover", "x": 1000, "y": 750}, {"type": "scroll", "amount": 2},
                       wait(100), shot(f"backup-history-{mode}-after-restart"))
        self.assertEqual(original[0].read_bytes(), original_bytes)
        self.mcp.batch(click(1130, 594), check("backup_activity.entries.0.outcome", "Saved"),
                       check("backup_activity.entries.1.outcome", "Recovered" if index else "SavedWithWarning"),
                       check("notice", "Second copy: Encrypted backup saved." if index else "Home archive: Encrypted backup saved.", "contains"),
                       shot(f"backup-history-{mode}-recovered"))
        self.assertEqual(list(root.glob("*.shepbackup")), original)
        self.assertEqual(original[0].read_bytes(), original_bytes)
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), check("backup_activity.entries.0.outcome", "Saved"),
                       check("backup_activity.entries.1.outcome", "Recovered" if index else "SavedWithWarning"),
                       click(290, 156), check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "hover", "x": 1000, "y": 750}, {"type": "scroll", "amount": 4},
                       click(675, 560), check("backup_activity.open", True),
                       {"type": "resize", "width": 900, "height": 640},
                       {"type": "hover", "x": 760, "y": 515}, {"type": "scroll", "amount": 3},
                       wait(100), shot(f"backup-history-{mode}-compact-dark"))

    def test_backup_history_native_unconfirmed_restart_retry_keeps_reserved_copy(self):
        self.backup_history_recovery("recover")

    def test_backup_history_native_confirmed_warning_stays_distinct_after_restart(self):
        self.backup_history_recovery("warning")

    def test_backup_formats_native_options_restore_and_restart(self):
        result = self.mcp.call("desktop.start", backup_run="ready")
        print(f"Backup format evidence: {result['artifacts']}", flush=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "hover", "x": 1000, "y": 750}, {"type": "scroll", "amount": 4},
                       wait(100), shot("backup-format-options"),
                       click(288, 370), check("backup_accounts", True),
                       click(456, 336), check("backup_format.protection", "None"),
                       check("backup_accounts", False), shot("backup-format-unencrypted"),
                       click(288, 336), check("backup_format.compression", "None"),
                       click(525, 471), check("notice", "Unencrypted backup saved.", "contains"),
                       check("saved_backup_format.protection", "None"), check("backup_ready", True),
                       shot("backup-format-plain-saved"),
                       click(1130, 724), check("dialog", "Restore"), shot("backup-format-plain-restore"),
                       click(605, 570), check("dialog", None),
                       check("notice", "Backup restored:", "contains"), check("account_count", 2),
                       click(456, 336), check("backup_format.protection", "Passphrase"),
                       click(288, 336), check("backup_format.compression", "Zstd"),
                       click(520, 440), type_text("a native format passphrase"),
                       click(525, 560), check("notice", "Encrypted backup saved.", "contains"),
                       check("backup_ready", True), shot("backup-format-encrypted-saved"))
        copies = list((Path(result["artifacts"]) / "backup-targets" / "first").glob("*.shepbackup"))
        self.assertEqual(len(copies), 2)
        self.assertEqual({copy.read_bytes()[8] for copy in copies}, {0, 3})
        oldest_plain = next(copy for copy in copies if copy.read_bytes()[8] == 0)
        self.mcp.batch(click(1130, 822), check("dialog", "Restore"),
                       click(520, 460), key("ctrl+a"), type_text("the wrong passphrase"),
                       click(605, 570), check("dialog", None),
                       check("notice", "Incorrect passphrase", "contains"),
                       shot("backup-format-wrong-password"),
                       click(1130, 822), check("dialog", "Restore"), shot("backup-format-retry-dialog"),
                       click(520, 434), key("ctrl+a"), type_text("a native format passphrase"),
                       click(605, 542), check("dialog", None),
                       check("notice", "Backup restored:", "contains"), check("account_count", 2),
                       click(456, 336), check("backup_format.protection", "None"),
                       click(288, 336), check("backup_format.compression", "None"),
                       click(1340, 87), check("preferences_saved", True), check("backup_ready", False),
                       click(525, 471), check("notice", "Unencrypted backup saved.", "contains"),
                       check("backup_ready", True), shot("backup-format-retained-two"))
        retained = list((Path(result["artifacts"]) / "backup-targets" / "first").glob("*.shepbackup"))
        self.assertEqual(len(retained), 2)
        self.assertEqual({copy.read_bytes()[8] for copy in retained}, {0, 3})
        self.assertFalse(oldest_plain.exists(), "Successful third copy must prune the oldest of two rolling copies")
        self.mcp.batch({"type": "restart"}, check("ready", True),
                       check("saved_backup_format.protection", "None"), check("saved_backup_format.compression", "None"),
                       check("backup_ready", True), check("backup_destinations.1.format.protection", "Passphrase"),
                       key("ctrl+comma"), check("tab", "Preferences"), click(559, 156),
                       check("settings_tab", "Backups"), click(1080, 334),
                       check("backup_run.0.status", "Saved"), check("backup_run.1.status", "Saved"),
                       shot("backup-format-mixed-combined"), click(290, 156),
                       check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"),
                       {"type": "resize", "width": 900, "height": 640},
                       {"type": "hover", "x": 760, "y": 515}, {"type": "scroll", "amount": 4},
                       wait(100), shot("backup-format-compact-dark"),
                       {"type": "scroll", "amount": 1}, wait(100), shot("backup-format-compact-dark-actions"),
                       click(434, 296), check("backup_format.protection", "Passphrase"),
                       shot("backup-format-compact-dark-passphrase"),
                       click(820, 87), check("preferences_saved", True), check("backup_ready", False))

    def test_backup_preferences_and_setup(self):
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"),
                       click(559, 156), check("settings_tab", "Backups"), shot("backup-setup"),
                       click(525, 797), check("notice", "at least 12 characters", "contains"),
                       click(520, 676), type_text("a fixture backup passphrase"),
                       click(500, 414), type_text("relative-folder"), click(525, 797),
                       check("notice", "absolute backup folder", "contains"),
                       click(500, 414), key("ctrl+a"), type_text("/tmp/shep-e2e-backup-preview"),
                       click(400, 494), key("ctrl+a"), type_text("12"), click(525, 797),
                       check("notice", "Backup is disabled in preview.", "contains"),
                       check("preferences_saved", True), check("saved_backup_folder", "/tmp/shep-e2e-backup-preview"),
                       check("saved_backup_copies", 12), shot("backup-settings-saved-before-action"),
                       click(288, 539), check("auto_backup", True), click(1340, 87),
                       check("preferences_saved", True), check("saved_auto_backup", True), check("backup_ready", False),
                       shot("automatic-backup-needs-first-copy"),
                       click(290, 156), check("settings_tab", "General"), click(690, 366), check("dark", True),
                       click(559, 156), check("settings_tab", "Backups"), shot("backup-setup-dark"))

    def test_native_navigation_performance_gate(self):
        timings = []
        for index in range(30):
            started = time.monotonic()
            expected = "Calendar" if index % 2 == 0 else "Mail"
            self.mcp.batch(key("ctrl+2" if index % 2 == 0 else "ctrl+1"), check("tab", expected))
            timings.append((time.monotonic() - started) * 1000)
        timings.sort()
        p95 = timings[math.ceil(len(timings) * .95) - 1]
        state = self.mcp.call("desktop.state")
        report = {"samples": len(timings), "metrics_ms": {
            "ui_handler_p95": state["update_p95_ms"], "native_navigation_p95": p95}}
        directory = ROOT / "artifacts" / "performance"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "ui.json").write_text(json.dumps(report, indent=2))
        self.assertLess(p95, 150, f"Native navigation p95 was {p95:.2f} ms")
        self.assertLess(state["update_p95_ms"], 8)

    def test_resize_divider_with_mouse_and_persist(self):
        # Ready observes the backend state before the first laid-out frame. Let
        # that frame settle before pressing on the narrow divider, as on return
        # from Calendar below. This is not a responsiveness measurement.
        self.mcp.batch(check("ready", True), wait(150),
                       drag(616, 500, 785, 500), check("reader_split", .44, "gte"),
                       check("saved_reader_split", .44, "gte"), shot("resized-inbox"),
                       key("ctrl+2"), check("tab", "Calendar"), key("ctrl+1"), check("tab", "Mail"),
                       check("reader_split", .44, "gte"),
                       wait(400), drag(785, 500, 450, 500), check("reader_split", .3, "lte"), shot("narrow-inbox"))

    def test_combined_filtered_unread_count_during_slow_flag_success_or_failure(self):
        for mode in ("slow", "fail"):
            result = self.mcp.call("desktop.start", mail_actions=mode)
            print(f"Combined flag evidence: {result['artifacts']}", flush=True)
            if mode == "fail":
                self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                               click(690, 366), check("dark", True), key("ctrl+1"), check("tab", "Mail"))
            self.mcp.batch({**click(95, 575), "modifiers": ["ctrl"]},
                           check("selected_folders", [
                               {"account": None, "folder": "INBOX", "sent_only": False},
                               {"account": "preview-work", "folder": "Projects", "sent_only": False}]),
                           click(350, 100), wait(100), click(350, 233), check("filter", "Flagged"),
                           # The filter changes before its page arrives; wait for the two flagged rows.
                           check("total", 2), check("mail_rows.0.starred", True), check("mail_rows.0.unread", True))
            before = self.mcp.call("desktop.state")
            self.mcp.batch(click(570, mail_row_y(0)), check("mail_pending", 1),
                           check("total", before["total"] - 1), check("page_unread", before["page_unread"] - 1),
                           check("inbox_unread", before["inbox_unread"]),
                           shot(f"combined-flag-pending-{mode}"),
                           {**click(95, 575), "modifiers": ["ctrl"]},
                           check("selected_folders", [{"account": None, "folder": "INBOX", "sent_only": False}]),
                           check("page_unread", before["page_unread"] - 1),
                           {"type": "assert", "path": "mail_pending", "value": 1},
                           check("mail_pending", 0))
            delta = 1 if mode == "slow" else 0
            self.mcp.batch(check("total", before["total"] - delta),
                           check("page_unread", before["page_unread"] - delta),
                           check("inbox_unread", before["inbox_unread"]),
                           check("selected_folders", [{"account": None, "folder": "INBOX", "sent_only": False}]),
                           shot(f"combined-flag-result-{mode}"))
            if mode == "fail":
                self.mcp.batch(check("notice", "Open History", "contains"))

    def test_flag_filter_sort_and_paging(self):
        self.mcp.batch(key("s"), check("starred", False), key("s"), check("starred", True), shot("flagged-message"),
                       click(84, 320), check("filter", "Flagged"), check("total", 1, "gte"),
                       click(80, 278), check("folder", "INBOX"),
                       click(350, 100), wait(250), shot("filter-menu"), click(350, 155), check("filter", "Unread"),
                       shot("unread-filter"),
                       click(350, 100), wait(250), click(350, 125), check("filter", "All"),
                       click(531, 100), wait(250), shot("sort-menu"), click(531, 155), check("sort", "Oldest"),
                       shot("oldest-first"),
                       click(583, 884), check("offset", 50), shot("next-page"))

    def test_compact_window_layout(self):
        self.mcp.call("desktop.start", width=900, height=640)
        self.mcp.batch(check("ready", True), shot("mail-compact"),
                       click(852, 34), check("busy", "sync", "contains"), shot("mail-compact-syncing"),
                       click(400, 245), check("selected", "A little more room to think"),
                       key("Down"), check("selected", "Your weekly workspace digest"),
                       key("ctrl+2"), check("tab", "Calendar"), shot("calendar-compact"),
                       key("ctrl+comma"), check("tab", "Preferences"), shot("preferences-compact"),
                       click(559, 156), check("settings_tab", "Backups"), shot("backups-compact"))

    # Rapid move and undo sequences against store truth. Every step drains the
    # pending writes, then requires the store's own page, counts and the drawn
    # rows (test-support `store_truth` and `drawn_rows` observations) to agree
    # with the controller before the next input. Undo is the toast control: the
    # app has no keyboard binding for it.
    UNDO = click(1340, 874)
    ARCHIVE_ICON = click(652, 100)
    TRASH_ICON = click(696, 100)
    SIDEBAR_INBOX = click(85, 278)
    SIDEBAR_ARCHIVE = click(85, 399)
    SIDEBAR_TRASH = click(85, 438)
    SIDEBAR_WORK_PROJECTS = click(95, 575)
    SIDEBAR_PERSONAL_PROJECTS = click(95, 673)

    def settled(self, slow=False):
        drain = [{**check("mail_pending", 0), "timeout_ms": 5000}]
        if slow:
            # Serialised 1.8 s fixture acknowledgements: several forwards and
            # their reversals can be queued behind one another.
            drain = [wait(2000), wait(2000), wait(2000),
                     {**check("mail_pending", 1, "lte"), "timeout_ms": 5000}] + drain
        # mail_pending leaves out a journaled Undo, whose restored row stays a
        # placeholder (no drag, no flag) until the store reconciles its bulk
        # effect. Agreeing first means the count is not read from a store answer
        # that predates the Undo.
        return drain + [{**check("store_truth.agrees", True), "timeout_ms": 5000},
                        {**check("store_truth.truth.bulk_effects", 0), "timeout_ms": 5000},
                        {**check("store_truth.agrees", True), "timeout_ms": 5000},
                        {**check("drawn_rows.consistent", True), "timeout_ms": 5000}]

    def page_refilled(self, total):
        """A full page pulls the next row in while the move is still pending, well before a slow acknowledgement."""
        if total < 50:
            return []
        return [{**check("mail_rows.49.id", None, "ne"), "timeout_ms": 1000}]

    def wait_for_background(self, description, predicate, seconds):
        """Wait for background provider or cache work with a measured allowance."""
        state = self.wait_state(predicate, timeout=seconds)
        self.assertTrue(predicate(state), f"{description} did not finish within {seconds} s")
        return state

    def wait_for_group_archive(self, count):
        self.wait_for_background(
            f"archiving {count} messages",
            lambda state: any(job.get("total") == count and job.get("completed") == count
                              and job.get("remaining") == 0 for job in state["bulk"]["jobs"]),
            GROUP_ARCHIVE_SECONDS)

    def wait_state(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            state = self.mcp.call("desktop.state")
            if predicate(state) or time.monotonic() >= deadline:
                return state
            time.sleep(0.02)

    def profile_batch(self, *actions):
        """Run a batch, waiting with PROFILE_SYNC_SECONDS where profile work runs.

        job(input) waits until that input's profile job has finished, counted by
        the app, so a working flag read before the input landed cannot pass.
        background(check) waits for background profile work to reach a state."""
        pending = []

        def flush():
            if pending:
                self.mcp.batch(*pending)
                pending.clear()

        for action in actions:
            if action.get("profile_job"):
                flush()
                before = self.mcp.call("desktop.state")["profile_sync"]["finished"]
                self.mcp.batch({k: v for k, v in action.items() if k != "profile_job"})
                self.wait_for_background(f"profile work after {action['type']} at ({action.get('x')}, {action.get('y')})",
                                         lambda state: state["profile_sync"]["finished"] > before,
                                         PROFILE_SYNC_SECONDS)
            elif action.get("background"):
                flush()
                expected = {k: v for k, v in action.items() if k != "background"}
                self.wait_for_background(
                    f"{expected['path']} {expected.get('op', 'eq')} {expected.get('value')!r}",
                    lambda state: state_matches(state, expected), PROFILE_SYNC_SECONDS)
            else:
                pending.append(action)
        flush()

    def assert_store_matches(self, total=None, folder=None):
        """The list, counts, reader, sidebar count and badge equal what the store holds."""
        state = self.wait_state(lambda s: s["store_truth"]["agrees"] and s["loaded_message_id"] == s["selected_id"])
        ids = [mail["id"] for mail in state["mail_rows"]]
        self.assertEqual(len(ids), len(set(ids)), f"duplicate list rows: {ids}")
        truth = state["store_truth"]
        self.assertTrue(truth["fresh"] and truth["agrees"], json.dumps(truth)[:800])
        facts = truth["truth"]
        self.assertEqual(ids, facts["page_ids"])
        self.assertEqual(state["total"], facts["total"])
        self.assertEqual(state["page_unread"], facts["unread"])
        self.assertEqual({k: v for k, v in state["inbox_unread"].items() if v}, facts["inbox_unread"])
        self.assertEqual(state["mail_pending"], 0)
        self.assertEqual(facts["pending_moves"], 0, "no journal record keeps a cache row")
        self.assertEqual(state["loaded_message_id"], state["selected_id"], "the reader shows the selected message")
        if state["selected_id"] is not None:
            self.assertIn(state["selected_id"], ids)
        unread_total = sum(facts["inbox_unread"].values())
        self.assertEqual(state["sidebar_labels"][0], f"Inbox ({unread_total})" if unread_total else "Inbox")
        if state["folder"] == "INBOX" and not state["account"]:
            self.assertEqual(sum(f["total"] for f in facts["folders"] if f["folder"] == "INBOX"), state["total"])
        drawn = state["drawn_rows"]
        self.assertTrue(drawn["consistent"], json.dumps(drawn)[:800])
        badge = state.get("desktop_badge")
        if isinstance(badge, dict) and badge.get("count") is not None:
            self.assertEqual(badge["count"], truth["badge"], "the published badge equals the store's unread Inbox total")
        if total is not None:
            self.assertEqual(state["total"], total)
        if folder is not None:
            self.assertEqual(state["folder"], folder)
        self.assertIsNone(state["notice"])
        return state

    def rapid_single_actions(self, count, slow=False, undo_every=3, shots=()):
        """Alternate archive and trash through keyboard and mouse, Undo after every third action."""
        total = self.mcp.call("desktop.state")["total"]
        moved = []
        for step in range(count):
            archive = step % 2 == 0
            mouse = step % 4 in (1, 2)
            before = self.mcp.call("desktop.state")
            selected = before["selected_id"]
            subject = next(mail["subject"] for mail in before["mail_rows"] if mail["id"] == selected)
            if archive:
                action = self.ARCHIVE_ICON if mouse else key("Delete")
            else:
                action = self.TRASH_ICON if mouse else key("ctrl+d")
            self.mcp.batch(action, check("total", total - 1), check("action_toast.undo", True),
                           check("action_toast.label", "Archived 1 message" if archive else "Deleted 1 message"),
                           *self.page_refilled(total - 1))
            total -= 1
            moved.append((subject, "Archive" if archive else "Trash"))
            after = self.mcp.call("desktop.state")
            ids = [mail["id"] for mail in after["mail_rows"]]
            self.assertNotIn(selected, ids, "the acted row leaves the list immediately")
            self.assertEqual(len(ids), len(set(ids)), f"duplicate list rows: {ids}")
            if (step + 1) % undo_every == 0:
                self.mcp.batch(self.UNDO, check("total", total + 1),
                               check("action_toast.label", "Restored 1 message"), *self.settled(slow))
                total += 1
                moved.pop()
                restored = self.assert_store_matches(total=total, folder="INBOX")
                self.assertIn(subject, [mail["subject"] for mail in restored["mail_rows"]])
            elif not slow:
                self.mcp.batch(*self.settled())
                self.assert_store_matches(total=total, folder="INBOX")
            if step in shots:
                self.mcp.batch(shot(f"rapid-single-step-{step}"))
        self.mcp.batch(*self.settled(slow))
        self.assert_store_matches(total=total, folder="INBOX")
        return total, moved

    def assert_folder_contents(self, moved, inbox_total):
        """Archive and Trash hold exactly the moved subjects; Inbox holds the rest."""
        for folder, control in (("Archive", self.SIDEBAR_ARCHIVE), ("Trash", self.SIDEBAR_TRASH)):
            subjects = sorted(subject for subject, destination in moved if destination == folder)
            self.mcp.batch(control, check("folder", folder), check("total", len(subjects)), *self.settled())
            state = self.assert_store_matches(total=len(subjects), folder=folder)
            self.assertEqual(sorted(mail["subject"] for mail in state["mail_rows"]), subjects)
        self.mcp.batch(self.SIDEBAR_INBOX, check("folder", "INBOX"), check("total", inbox_total), *self.settled())
        self.assert_store_matches(total=inbox_total, folder="INBOX")

    def restart_and_verify(self, total, name):
        self.mcp.batch({"type": "restart"}, check("ready", True), check("page_loaded", True),
                       check("folder", "INBOX"), check("total", total), *self.settled(), shot(name))
        return self.assert_store_matches(total=total, folder="INBOX")

    def test_rapid_archive_and_trash_alternate_input_with_undo_every_third_action(self):
        self.mcp.call("desktop.start", persistent=True, desktop_badges=True)
        self.mcp.batch(check("selected", "A little more room to think"), check("desktop_badge.visible", True), *self.settled())
        self.assert_store_matches(total=120, folder="INBOX")
        total, moved = self.rapid_single_actions(24, shots=(2, 11, 23))
        self.assertEqual(total, 120 - len(moved))
        self.assert_folder_contents(moved, total)
        self.restart_and_verify(total, "rapid-single-after-restart")
        self.assert_folder_contents(moved, total)

    def rapid_move_dialog_sequence(self, slow=False, shots=(), destination="Projects"):
        """Move rows to a folder through the dialog, Undo groups mid-sequence, then move the same and neighbouring rows again."""
        total = self.mcp.call("desktop.state")["total"]
        moved = []
        plan = [("move", 1), ("move", 1), ("undo", None), ("move", 0), ("move", 2), ("move", 2),
                ("undo", None), ("move", 1), ("move", 0), ("undo", None), ("move", 3), ("move", 3)]
        for index, (kind, row) in enumerate(plan):
            if kind == "move":
                before = self.mcp.call("desktop.state")
                target = before["mail_rows"][row]
                self.mcp.batch(click(400, mail_row_y(row, before)), check("selected_id", target["id"]),
                               key("m"), check("dialog", "Move"), check("focused_input", "folder-search"),
                               type_text(destination), check("move_enter_destination", destination), key("Return"),
                               check("dialog", None), check("total", total - 1), check("action_toast.undo", True),
                               *self.page_refilled(total - 1))
                total -= 1
                moved.append(target)
                after = self.mcp.call("desktop.state")
                ids = [mail["id"] for mail in after["mail_rows"]]
                self.assertNotIn(target["id"], ids, "the moved row leaves the list immediately")
                self.assertEqual(len(ids), len(set(ids)), f"duplicate list rows: {ids}")
                if not slow:
                    self.mcp.batch(*self.settled())
                    self.assert_store_matches(total=total, folder="INBOX")
            else:
                count = self.mcp.call("desktop.state")["action_toast"]["count"]
                self.mcp.batch(self.UNDO, check("total", total + count),
                               check("action_toast.label", f"Restored {count} message{'s' if count > 1 else ''}"),
                               *self.settled(slow))
                total += count
                restored, moved = moved[-count:], moved[:-count]
                state = self.assert_store_matches(total=total, folder="INBOX")
                subjects = [mail["subject"] for mail in state["mail_rows"]]
                for mail in restored:
                    self.assertIn(mail["subject"], subjects)
            if index in shots:
                self.mcp.batch(shot(f"rapid-move-step-{index}"))
        self.mcp.batch(*self.settled(slow))
        self.assert_store_matches(total=total, folder="INBOX")
        return total, moved

    def assert_projects_contents(self, moved, inbox_total):
        for account, control in (("preview-work", self.SIDEBAR_WORK_PROJECTS), ("preview-personal", self.SIDEBAR_PERSONAL_PROJECTS)):
            subjects = sorted(mail["subject"] for mail in moved if mail["account_id"] == account)
            self.mcp.batch(control, check("folder", "Projects"), check("account", account),
                           check("total", len(subjects)), *self.settled())
            state = self.assert_store_matches(total=len(subjects), folder="Projects")
            self.assertEqual(sorted(mail["subject"] for mail in state["mail_rows"]), subjects)
        self.mcp.batch(self.SIDEBAR_INBOX, check("folder", "INBOX"), check("total", inbox_total), *self.settled())
        self.assert_store_matches(total=inbox_total, folder="INBOX")

    def test_rapid_move_dialog_undo_and_neighbouring_rows(self):
        self.mcp.call("desktop.start", persistent=True)
        self.mcp.batch(check("selected", "A little more room to think"), *self.settled())
        total, moved = self.rapid_move_dialog_sequence(shots=(2, 6, 11))
        self.assert_projects_contents(moved, total)
        self.restart_and_verify(total, "rapid-move-after-restart")
        self.assert_projects_contents(moved, total)

    def rapid_bulk_sequence(self, slow=False):
        """Bulk archive three rows and Undo, then bulk trash a different set and Undo while the batch is still running."""
        total = self.mcp.call("desktop.state")["total"]
        for action, rows, review_key, label in (("archive", (0, 1, 2), "BackSpace", "Archived 3 messages"),
                                                 ("trash", (1, 3, 5), "ctrl+d", "Deleted 3 messages")):
            before = self.mcp.call("desktop.state")
            chosen = [before["mail_rows"][row] for row in rows]
            self.mcp.batch(click(584, 164), check("mail_selection.mode", True), check("mail_selection.drawn", True),
                           *[click(274, mail_row_y(row, before)) for row in rows],
                           check("mail_selection.count", 3), check("mail_selection.pending", False),
                           key(review_key), check("dialog", "BulkReview"), check("bulk.review_count", 3),
                           key("y"), check("dialog", None), check("total", total - 3),
                           check("action_toast.label", label), shot(f"rapid-bulk-{action}-immediate"))
            after = self.mcp.call("desktop.state")
            ids = [mail["id"] for mail in after["mail_rows"]]
            for mail in chosen:
                self.assertNotIn(mail["id"], ids, "selected rows leave the list immediately")
            self.assertEqual(len(ids), len(set(ids)))
            if action == "archive" and not slow:
                self.mcp.batch({**check("bulk.jobs.0.remaining", 0), "timeout_ms": 5000}, *self.settled())
                self.assert_store_matches(total=total - 3, folder="INBOX")
            elif slow:
                # The delayed fixture keeps the batch running so Undo lands mid-job.
                self.mcp.batch(check("bulk.jobs.0.running", 1, "gte"))
            self.mcp.batch(self.UNDO, check("action_toast.label", "Restored 3 messages"), check("total", total),
                           {**check("bulk.jobs.0.remaining", 0), "timeout_ms": 5000},
                           check("bulk.jobs.0.failed", 0), check("bulk.jobs.0.uncertain", 0), *self.settled(slow),
                           shot(f"rapid-bulk-{action}-restored"))
            state = self.assert_store_matches(total=total, folder="INBOX")
            subjects = [mail["subject"] for mail in state["mail_rows"]]
            for mail in chosen:
                self.assertIn(mail["subject"], subjects)
            self.mcp.batch(key("Delete"), check("total", total - 1), check("action_toast.label", "Archived 1 message"),
                           self.UNDO, check("total", total), *self.settled(slow))
            self.assert_store_matches(total=total, folder="INBOX")
        return total

    def test_rapid_bulk_selection_archive_undo_then_trash_undo(self):
        self.mcp.call("desktop.start", persistent=True)
        self.mcp.batch(check("selected", "A little more room to think"), *self.settled())
        total = self.rapid_bulk_sequence()
        self.restart_and_verify(total, "rapid-bulk-after-restart")

    def test_rapid_slow_acknowledgements_land_late_during_further_actions(self):
        self.mcp.call("desktop.start", mail_actions="slow", persistent=True)
        self.mcp.batch(check("selected", "A little more room to think"), *self.settled())
        total, moved = self.rapid_single_actions(9, slow=True, shots=(1, 8))
        total, projects = self.rapid_move_dialog_sequence(slow=True, shots=(1, 5))
        total = self.rapid_bulk_sequence(slow=True)
        self.assert_folder_contents(moved, total)
        self.assert_projects_contents(projects, total)
        self.restart_and_verify(total, "rapid-slow-after-restart")

    def test_rapid_restart_while_slow_moves_are_still_pending(self):
        self.mcp.call("desktop.start", mail_actions="slow", persistent=True)
        before = self.assert_store_matches(total=120, folder="INBOX")
        first, second = before["mail_rows"][0], before["mail_rows"][1]
        self.mcp.batch(key("Delete"), check("total", 119), check("selected_id", second["id"]),
                       key("ctrl+d"), check("total", 118), check("mail_pending", 2),
                       shot("rapid-restart-pending"), {"type": "restart"}, check("ready", True),
                       check("page_loaded", True), check("total", 118), *self.settled(), shot("rapid-restart-landed"))
        state = self.assert_store_matches(total=118, folder="INBOX")
        subjects = [mail["subject"] for mail in state["mail_rows"]]
        self.assertNotIn(first["subject"], subjects)
        self.assertNotIn(second["subject"], subjects)
        self.assert_folder_contents([(first["subject"], "Archive"), (second["subject"], "Trash")], 118)

    def test_rapid_actions_while_background_checks_land_mid_sequence(self):
        self.mcp.call("desktop.start", background_sync=True, desktop_badges=True, persistent=True)
        self.mcp.batch(check("desktop_badge.visible", True), check("total", 121), check("notice", None),
                       check("mail_rows.0.subject", "New mail from the background"), *self.settled())
        self.assert_store_matches(total=121, folder="INBOX")
        total, moved = self.rapid_single_actions(12, shots=(5, 11))
        total, projects = self.rapid_move_dialog_sequence(shots=(3,))
        # Keep acting until further checks have landed inside the sequence.
        while self.mcp.call("desktop.state")["sync_round"] < 3:
            total, more = self.rapid_single_actions(3)
            moved.extend(more)
        self.mcp.batch(check("refreshing", False), *self.settled())
        self.assert_folder_contents(moved, total)
        self.assert_projects_contents(projects, total)
        self.restart_and_verify(total, "rapid-background-after-restart")

    def test_rapid_cross_account_move_undo_and_move_again(self):
        self.mcp.call("desktop.start", persistent=True)
        self.mcp.batch(key("ctrl+comma"), check("tab", "Preferences"), wait(80),
                       click(286, 773), check("cross_account_moves", True),
                       key("ctrl+1"), check("tab", "Mail"), wait(80), *self.settled())
        for attempt in range(3):
            before = self.assert_store_matches(total=120, folder="INBOX")
            target = before["mail_rows"][0]
            self.assertEqual(target["account_id"], "preview-work")
            self.mcp.batch(click(400, mail_row_y(0, before)), check("selected_id", target["id"]),
                           key("m"), check("dialog", "Move"), wait(80),
                           click(710, 294), wait(80), click(710, 370), check("fields.move_account", "preview-personal"),
                           click(670, 353), type_text("Archive"), key("Return"), check("dialog", None),
                           check("total", 119), check("action_toast.label", "Archived 1 message"))
            if attempt < 2:
                self.mcp.batch(self.UNDO, check("total", 120), check("action_toast.label", "Restored 1 message"),
                               *self.settled(), shot(f"rapid-cross-account-restored-{attempt}"))
                state = self.assert_store_matches(total=120, folder="INBOX")
                self.assertEqual(state["mail_rows"][0]["subject"], target["subject"])
                self.assertEqual(state["mail_rows"][0]["account_id"], "preview-work")
            else:
                self.mcp.batch(*self.settled())
                self.assert_store_matches(total=119, folder="INBOX")
        self.mcp.batch(self.SIDEBAR_ARCHIVE, check("folder", "Archive"), check("total", 1),
                       check("mail_rows.0.account_id", "preview-personal"), *self.settled(),
                       shot("rapid-cross-account-destination"))
        state = self.assert_store_matches(total=1, folder="Archive")
        self.assertEqual(state["mail_rows"][0]["subject"], target["subject"])
        self.mcp.batch(self.SIDEBAR_INBOX, check("folder", "INBOX"), check("total", 119), *self.settled())
        self.restart_and_verify(119, "rapid-cross-account-after-restart")
        self.mcp.batch(self.SIDEBAR_ARCHIVE, check("folder", "Archive"), check("total", 1),
                       check("mail_rows.0.account_id", "preview-personal"), *self.settled())
        self.assert_store_matches(total=1, folder="Archive")

    def test_rapid_drag_moves_interleaved_with_undo_and_keyboard_actions(self):
        self.mcp.call("desktop.start", persistent=True)
        self.mcp.batch(check("selected", "A little more room to think"), *self.settled())
        total = 120
        moved = []
        for step in range(6):
            before = self.assert_store_matches(total=total, folder="INBOX")
            target = before["mail_rows"][1]
            destination = "Archive" if step % 2 == 0 else "Trash"
            self.hold_mail_over(402, mail_row_y(1, before), 85, 399 if destination == "Archive" else 438)
            self.mcp.batch(check("mail_drag.count", 1), check("mail_drag.target", destination), check("mail_drag.valid", True),
                           {"type": "mouse_up"}, check("total", total - 1), check("action_toast.undo", True))
            total -= 1
            moved.append((target["subject"], destination))
            after = self.mcp.call("desktop.state")
            self.assertNotIn(target["id"], [mail["id"] for mail in after["mail_rows"]])
            selected = after["selected_id"]
            keyboard = key("Delete") if destination == "Archive" else key("ctrl+d")
            self.mcp.batch(keyboard, check("total", total - 1), check("action_toast.count", 2))
            total -= 1
            moved.append((next(mail["subject"] for mail in after["mail_rows"] if mail["id"] == selected), destination))
            if step % 3 == 2:
                self.mcp.batch(*self.settled(), shot(f"rapid-drag-step-{step}"))
                self.assert_store_matches(total=total, folder="INBOX")
            else:
                self.mcp.batch(self.UNDO, check("total", total + 2), check("action_toast.label", "Restored 2 messages"), *self.settled())
                total += 2
                state = self.assert_store_matches(total=total, folder="INBOX")
                subjects = [mail["subject"] for mail in state["mail_rows"]]
                for subject, _ in moved[-2:]:
                    self.assertIn(subject, subjects)
                del moved[-2:]
        self.assert_folder_contents(moved, total)
        self.restart_and_verify(total, "rapid-drag-after-restart")
        self.assert_folder_contents(moved, total)

    # Live variant of the rapid family against the disposable e2e mailbox.
    # Skipped unless the SHEP_LIVE_* variables are set; never a personal mailbox.
    LIVE_SYNC_TIMEOUT = 120
    LIVE_SETTLE_TIMEOUT = 30
    LIVE_ARRIVAL_TIMEOUT = 5

    def live_start(self, name):
        settings = live_mailbox.settings_from_environment(os.environ)
        if settings is None:
            self.skipTest("Set the SHEP_LIVE_* variables to run against the disposable e2e mailbox")
        started = time.monotonic()
        self.addCleanup(lambda: print(f"\nLive timing {name}: {time.monotonic() - started:.1f}s", flush=True))
        self.live = live_mailbox.Mailbox(settings)
        self.addCleanup(self.live.close)
        # The shared mailbox is left wiped, never with a run's Archive or user folders.
        self.addCleanup(self.live.wipe)
        seeded = self.live.reset()
        self.assertEqual(seeded["INBOX"]["total"], live_mailbox.INBOX_COUNT)
        self.assertEqual(seeded[live_mailbox.DELETED_FOLDER]["total"], live_mailbox.DELETED_COUNT)
        self.assertFalse(self.live.has_folder("Archive"), "each run starts without an Archive folder")
        print(f"\nLive seed {name}: {time.monotonic() - started:.1f}s", flush=True)
        result = self.mcp.call("desktop.start", live_imap=True, desktop_badges=True)
        print(f"Live evidence {name}: {result['artifacts']}", flush=True)
        state = self.wait_state(lambda s: s["total"] == live_mailbox.INBOX_COUNT and s["mail_pending"] == 0
                                and s["store_truth"]["agrees"], timeout=self.LIVE_SYNC_TIMEOUT)
        self.assertEqual(state["total"], live_mailbox.INBOX_COUNT, f"first sync did not finish: {json.dumps(state['store_truth'])[:600]}")
        self.assertIsNone(state["notice"])
        print(f"Live first sync {name}: {time.monotonic() - started:.1f}s", flush=True)
        newest = state["mail_rows"][0]
        self.mcp.batch(click(400, mail_row_y(0, state)), check("selected_id", newest["id"]), *self.settled(), shot(f"live-{name}-synced"))
        return self.assert_live_matches(total=live_mailbox.INBOX_COUNT, folder="INBOX")

    def live_sidebar_click(self, label):
        """Click a sidebar row by its current label: rows sit 39 px apart below Inbox at y=278, with a 20 px gap before the account header."""
        labels = self.mcp.call("desktop.state")["sidebar_labels"]
        index = next(i for i, value in enumerate(labels) if value == label or value.startswith(label + " ("))
        account = labels.index(self.live.settings.user)
        return click(85, 278 + 39 * index + (20 if index >= account else 0))

    def assert_live_matches(self, total=None, folder=None):
        """Store truth, drawn rows, the badge and the server's folder totals all agree."""
        self.wait_state(lambda s: s["mail_pending"] == 0 and s["store_truth"]["agrees"] and s["drawn_rows"]["consistent"],
                        timeout=self.LIVE_SETTLE_TIMEOUT)
        state = self.assert_store_matches(total=total, folder=folder)
        server = self.live.all_counts()
        held = {}
        for entry in state["store_truth"]["truth"]["folders"]:
            held[entry["folder"]] = held.get(entry["folder"], 0) + entry["total"]
        for name, counts in server.items():
            self.assertEqual(held.get(name, 0), counts["total"], f"{name}: store holds {held.get(name, 0)}, server {counts}")
        for name in held:
            self.assertIn(name, server, f"the store lists {name}, which the server does not have")
        badge = self.wait_state(lambda s: (s.get("desktop_badge") or {}).get("count") == server["INBOX"]["unread"],
                                timeout=self.LIVE_SETTLE_TIMEOUT).get("desktop_badge") or {}
        self.assertEqual(badge.get("count"), server["INBOX"]["unread"], f"badge {badge} vs server unread {server['INBOX']}")
        return state

    def assert_live_folder(self, label, subjects, inbox_total, server_name=None):
        """The sidebar folder, the store and the server folder hold exactly these subjects."""
        expected = sorted(subjects)
        server_name = server_name or label
        self.mcp.batch(self.live_sidebar_click(label), check("folder", label), check("total", len(expected)), *self.settled())
        state = self.assert_live_matches(total=len(expected), folder=label)
        self.assertEqual(sorted(mail["subject"] for mail in state["mail_rows"]), expected)
        held = sorted(self.live.subjects(server_name)) if self.live.has_folder(server_name) else []
        self.assertEqual(held, expected, f"server folder {server_name} differs from the list")
        self.mcp.batch(self.SIDEBAR_INBOX, check("folder", "INBOX"), check("total", inbox_total), *self.settled())
        return self.assert_live_matches(total=inbox_total, folder="INBOX")

    def assert_live_special_folders(self, moved, inbox_total):
        """Archive holds the archived subjects; Deleted Items the trashed ones plus the seeded four."""
        archived = [subject for subject, destination in moved if destination == "Archive"]
        trashed = [subject for subject, destination in moved if destination == "Trash"]
        seeded = [message.subject for message in live_mailbox.deleted_messages()]
        self.assert_live_folder("Archive", archived, inbox_total)
        return self.assert_live_folder("Trash", trashed + seeded, inbox_total, live_mailbox.DELETED_FOLDER)

    def test_live_archive_and_trash_alternate_with_undo_every_third_action(self):
        state = self.live_start("single")
        first = state["mail_rows"][0]
        self.mcp.batch(key("Delete"), check("total", 119), check("action_toast.label", "Archived 1 message"), *self.settled())
        self.assert_live_matches(total=119, folder="INBOX")
        self.assertTrue(self.live.has_folder("Archive"), "the first archive creates Archive on the server")
        self.assertEqual(self.live.subjects("Archive"), [first["subject"]])
        second = self.mcp.call("desktop.state")["mail_rows"][0]
        self.mcp.batch(key("ctrl+d"), check("total", 118), check("action_toast.label", "Deleted 1 message"), *self.settled())
        self.assert_live_matches(total=118, folder="INBOX")
        self.assertIn(second["subject"], self.live.subjects(live_mailbox.DELETED_FOLDER), "delete lands in Deleted Items")
        total, moved = self.rapid_single_actions(12, shots=(2, 7, 11))
        moved = [(first["subject"], "Archive"), (second["subject"], "Trash")] + moved
        self.assertEqual(total, 120 - len(moved))
        self.assert_live_special_folders(moved, total)
        self.restart_and_verify(total, "live-single-after-restart")
        self.assert_live_special_folders(moved, total)

    def test_live_move_dialog_to_a_sidebar_created_folder_with_undo(self):
        self.live_start("move")
        self.open_new_folder_with_keyboard()
        self.mcp.batch(check("folder_creation.account", "live-e2e"), type_text("Receipts"), key("Return"),
                       check("dialog", None), {**check("folder_creation.busy", False), "timeout_ms": 5000},
                       {**check("sidebar_labels", "Receipts", "contains"), "timeout_ms": 5000},
                       check("folder_creation.saved", []), shot("live-move-folder-created"))
        self.assertTrue(self.live.has_folder("Receipts"), "the sidebar creates the folder on the server")
        # The "Folder created." confirmation is a success notice that clears itself after 7 s.
        self.assertIsNone(self.wait_state(lambda s: s["notice"] is None, timeout=12)["notice"])
        self.mcp.batch(self.SIDEBAR_INBOX, check("folder", "INBOX"), check("total", 120), *self.settled())
        self.assert_live_matches(total=120, folder="INBOX")
        total, moved = self.rapid_move_dialog_sequence(shots=(2, 6, 11), destination="Receipts")
        subjects = [mail["subject"] for mail in moved]
        self.assert_live_folder("Receipts", subjects, total)
        self.restart_and_verify(total, "live-move-after-restart")
        self.assert_live_folder("Receipts", subjects, total)

    def test_live_bulk_archive_and_trash_with_undo_mid_batch(self):
        self.live_start("bulk")
        total = self.rapid_bulk_sequence()
        self.assert_live_matches(total=total, folder="INBOX")
        self.assert_live_special_folders([], total)
        self.restart_and_verify(total, "live-bulk-after-restart")
        self.assert_live_special_folders([], total)

    def test_live_restart_while_moves_are_in_flight(self):
        state = self.live_start("restart")
        rows = state["mail_rows"]
        self.mcp.batch(key("Delete"), check("total", 119), check("selected_id", rows[1]["id"]),
                       key("ctrl+d"), check("total", 118), check("selected_id", rows[2]["id"]),
                       key("Delete"), check("total", 117), shot("live-restart-pending"),
                       {"type": "restart"}, check("ready", True), check("page_loaded", True),
                       check("total", 117), *self.settled(), shot("live-restart-landed"))
        moved = [(rows[0]["subject"], "Archive"), (rows[1]["subject"], "Trash"), (rows[2]["subject"], "Archive")]
        state = self.assert_live_matches(total=117, folder="INBOX")
        subjects = [mail["subject"] for mail in state["mail_rows"]]
        for subject, _ in moved:
            self.assertNotIn(subject, subjects)
        self.assert_live_special_folders(moved, 117)

    def test_live_idle_arrival_updates_the_list_and_badge_within_five_seconds(self):
        self.live_start("idle")
        # The owned bus has no desktop notification service, so switch popups
        # and sound off through Preferences before real mail arrives.
        self.open_notification_preferences()
        self.mcp.batch(click(288, 374), check("notifications.settings.popups", False),
                       click(288, 413), check("notifications.settings.sound", False),
                       {**check("preferences_saved", True), "timeout_ms": 5000},
                       key("ctrl+1"), check("tab", "Mail"), wait(120), *self.settled())
        self.assert_live_matches(total=120, folder="INBOX")
        before = self.live.counts("INBOX")
        subject = self.live.deliver(1000)
        delivered = time.monotonic()
        state = self.wait_state(lambda s: s["mail_rows"] and s["mail_rows"][0]["subject"] == subject,
                                timeout=self.LIVE_ARRIVAL_TIMEOUT)
        elapsed = time.monotonic() - delivered
        print(f"\nLive arrival visible after {elapsed:.2f}s", flush=True)
        self.assertEqual(state["mail_rows"][0]["subject"], subject, f"the appended message did not arrive within {self.LIVE_ARRIVAL_TIMEOUT}s")
        self.assertLess(elapsed, self.LIVE_ARRIVAL_TIMEOUT)
        self.mcp.batch(*self.settled(), shot("live-idle-arrived"))
        state = self.assert_live_matches(total=121, folder="INBOX")
        self.assertEqual(self.live.counts("INBOX"), {"total": before["total"] + 1, "unread": before["unread"] + 1})
        self.assertTrue(state["mail_rows"][0]["unread"])
        # Reading it on the real server drops the unread count and the badge.
        self.mcp.batch(click(400, mail_row_y(0, state)), check("selected", subject), check("read_candidate", subject),
                       click(400, mail_row_y(1, state)), check("mail_rows.0.unread", False), *self.settled())
        self.assert_live_matches(total=121, folder="INBOX")
        self.assertEqual(self.live.counts("INBOX")["unread"], before["unread"])
        # A second arrival while acting, then archive and Undo the arrival.
        second = self.live.deliver(1001)
        self.mcp.batch(click(400, mail_row_y(0, state)), key("Delete"), check("total", 121, "lte"), check("action_toast.label", "Archived 1 message"))
        state = self.wait_state(lambda s: s["mail_rows"] and s["mail_rows"][0]["subject"] == second, timeout=self.LIVE_ARRIVAL_TIMEOUT)
        self.assertEqual(state["mail_rows"][0]["subject"], second)
        self.mcp.batch(*self.settled(), self.UNDO, check("action_toast.label", "Restored 1 message"), *self.settled(), shot("live-idle-second-arrival"))
        state = self.assert_live_matches(total=122, folder="INBOX")
        self.assertEqual([mail["subject"] for mail in state["mail_rows"][:2]], [second, subject])
        self.assertEqual(self.live.subjects("Archive") if self.live.has_folder("Archive") else [], [])

    def test_store_screenshots_tour_fixture_mail_calendar_and_reply(self):
        self.mcp.batch(check("test_badge", True))
        self.artifacts = Path(self.mcp.call("desktop.start", store_capture=True)["artifacts"])
        self.mcp.batch(check("test_badge", False), *store_screenshot_tour())
        for name in STORE_SCREENSHOTS:
            self.assertTrue((self.artifacts / f"{name}.webp").is_file(), name)


def matches_patterns(name, arguments):
    """Apply unittest's -k substring/glob selection to a functional-only run."""
    patterns = [value for flag, value in zip(arguments, arguments[1:]) if flag == "-k"]
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(name, pattern if "*" in pattern else f"*{pattern}*")
               for pattern in patterns)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture-only", action="store_true")
    parser.add_argument("--functional-only", action="store_true", help="Defer performance measurements on a busy machine")
    args, rest = parser.parse_known_args()
    if args.capture_only:
        client = McpClient()
        try:
            print(json.dumps(client.call("desktop.start"), indent=2))
            print(json.dumps(client.batch(wait(400), shot("initial")), indent=2))
        finally:
            client.close()
    elif args.functional_only:
        names = [name for name in unittest.defaultTestLoader.getTestCaseNames(NativeFlows)
                 if "performance" not in name and matches_patterns(name, rest)]
        suite = unittest.TestSuite(NativeFlows(name) for name in names)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)
    else:
        unittest.main(argv=[sys.argv[0], *rest], verbosity=2)


if __name__ == "__main__":
    main()
