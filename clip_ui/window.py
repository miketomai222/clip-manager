"""GTK4 popup window for clipboard history."""

import json
import logging
import subprocess
import time

import dbus
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from clip_common.html_utils import strip_html
from clip_common.types import DBUS_BUS_NAME, DBUS_INTERFACE, DBUS_OBJECT_PATH

logger = logging.getLogger(__name__)

# Width in pixels of the invisible grab zone along each window edge
RESIZE_BORDER = 6
MIN_WIDTH = 300
MIN_HEIGHT = 200

_EDGE_CURSORS = {
    Gdk.SurfaceEdge.NORTH_WEST: "nw-resize",
    Gdk.SurfaceEdge.NORTH: "n-resize",
    Gdk.SurfaceEdge.NORTH_EAST: "ne-resize",
    Gdk.SurfaceEdge.WEST: "w-resize",
    Gdk.SurfaceEdge.EAST: "e-resize",
    Gdk.SurfaceEdge.SOUTH_WEST: "sw-resize",
    Gdk.SurfaceEdge.SOUTH: "s-resize",
    Gdk.SurfaceEdge.SOUTH_EAST: "se-resize",
}


def _get_daemon_proxy():
    """Get a D-Bus proxy to the clip-manager daemon."""
    bus = dbus.SessionBus()
    proxy = bus.get_object(DBUS_BUS_NAME, DBUS_OBJECT_PATH)
    return dbus.Interface(proxy, DBUS_INTERFACE)


def _format_timestamp(ts: float) -> str:
    """Format a timestamp as a relative or absolute time string."""
    delta = time.time() - ts
    if delta < 60:
        return "just now"
    elif delta < 3600:
        mins = int(delta / 60)
        return f"{mins}m ago"
    elif delta < 86400:
        hours = int(delta / 3600)
        return f"{hours}h ago"
    else:
        return time.strftime("%b %d", time.localtime(ts))


TOOLTIP_MAX_CHARS = 500


def _tooltip_preview(content: str, limit: int = TOOLTIP_MAX_CHARS) -> str:
    """Return up to `limit` chars of content for a hover tooltip."""
    text = content.strip()
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


class ClipRow(Gtk.Box):
    """A single row in the clip list."""

    def __init__(self, clip_data: dict):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.clip_data = clip_data

        self.set_margin_start(8)
        self.set_margin_end(8)
        self.set_margin_top(4)
        self.set_margin_bottom(4)

        # Pin indicator
        if clip_data.get("pinned"):
            pin_label = Gtk.Label(label="*")
            pin_label.add_css_class("pin-indicator")
            self.append(pin_label)

        # Content preview
        content = clip_data.get("content", "")
        if clip_data.get("content_type") == "html":
            content = strip_html(content)
        # Truncate for display
        preview = content[:200].replace("\n", " ").strip()
        if len(content) > 200:
            preview += "..."

        content_label = Gtk.Label(label=preview)
        content_label.set_xalign(0)
        content_label.set_hexpand(True)
        content_label.set_ellipsize(Pango.EllipsizeMode.END)
        content_label.set_max_width_chars(80)
        self.append(content_label)

        # Hover tooltip with a longer preview (newlines preserved)
        tooltip = _tooltip_preview(content)
        if tooltip:
            self.set_tooltip_text(tooltip)

        # Timestamp
        ts = clip_data.get("timestamp", 0)
        time_label = Gtk.Label(label=_format_timestamp(ts))
        time_label.add_css_class("dim-label")
        self.append(time_label)


class ClipManagerWindow(Gtk.ApplicationWindow):
    """Main popup window for clipboard history."""

    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="Clip Manager")

        self._daemon = None
        self._clips: list[dict] = []
        self._search_timeout_id = None
        self._focus_check_id = None
        self._closed = False
        # True while the compositor owns an edge-drag resize; focus loss
        # during that grab must not close the popup.
        self._resizing = False

        # Window setup - popup style
        self.set_default_size(600, 450)
        self.set_resizable(True)
        self.set_decorated(False)
        self.set_size_request(MIN_WIDTH, MIN_HEIGHT)

        # Main vertical box
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(vbox)

        # Search entry
        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text("Search clips...")
        self._search_entry.set_margin_start(8)
        self._search_entry.set_margin_end(8)
        self._search_entry.set_margin_top(8)
        self._search_entry.set_margin_bottom(4)
        self._search_entry.connect("search-changed", self._on_search_changed)
        self._search_entry.connect("activate", self._on_search_activate)
        # stop-search is dead code — key controller (CAPTURE phase) consumes Escape first
        vbox.append(self._search_entry)

        # Scrolled window for clip list
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        vbox.append(scrolled)

        # List box
        self._listbox = Gtk.ListBox()
        self._listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._listbox.connect("row-activated", self._on_row_activated)
        scrolled.set_child(self._listbox)

        # Key controller for keyboard navigation
        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_controller)

        # Edge-drag resizing (window is undecorated, so no built-in handles)
        resize_click = Gtk.GestureClick()
        resize_click.set_button(Gdk.BUTTON_PRIMARY)
        resize_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        resize_click.connect("pressed", self._on_resize_pressed)
        self.add_controller(resize_click)

        resize_motion = Gtk.EventControllerMotion()
        resize_motion.connect("enter", self._on_pointer_returned)
        resize_motion.connect("motion", self._on_resize_motion)
        resize_motion.connect("leave", lambda _c: self.set_cursor(None))
        self.add_controller(resize_motion)

        # Focus controller - close on focus loss
        focus_controller = Gtk.EventControllerFocus()
        focus_controller.connect("leave", self._on_focus_leave)
        self.add_controller(focus_controller)

        # Load CSS
        self._load_css()

        # Load clips
        GLib.idle_add(self._load_clips)

        # Focus the search entry (wrap in lambda: grab_focus returns True, which
        # would cause idle_add to re-schedule it on every main loop iteration)
        GLib.idle_add(lambda: self._search_entry.grab_focus() and False)

    def _load_css(self):
        css = b"""
        window {
            background-color: @theme_bg_color;
            border: 1px solid @borders;
            border-radius: 8px;
        }
        .dim-label {
            opacity: 0.6;
            font-size: 0.85em;
        }
        .pin-indicator {
            color: @accent_color;
            font-weight: bold;
        }
        listbox row:selected {
            background-color: alpha(@accent_color, 0.2);
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _edge_at(self, x: float, y: float):
        """Return the Gdk.SurfaceEdge under (x, y) in window coords, or None."""
        w, h = self.get_width(), self.get_height()
        b = RESIZE_BORDER
        left, right = x < b, x >= w - b
        top, bottom = y < b, y >= h - b
        if top and left:
            return Gdk.SurfaceEdge.NORTH_WEST
        if top and right:
            return Gdk.SurfaceEdge.NORTH_EAST
        if bottom and left:
            return Gdk.SurfaceEdge.SOUTH_WEST
        if bottom and right:
            return Gdk.SurfaceEdge.SOUTH_EAST
        if top:
            return Gdk.SurfaceEdge.NORTH
        if bottom:
            return Gdk.SurfaceEdge.SOUTH
        if left:
            return Gdk.SurfaceEdge.WEST
        if right:
            return Gdk.SurfaceEdge.EAST
        return None

    def _on_pointer_returned(self, *_args):
        """Pointer events reach us again, so any compositor resize grab is over."""
        self._end_resize()

    def _end_resize(self):
        if not self._resizing:
            return
        self._resizing = False
        # Focus may really have moved elsewhere during the resize; re-check.
        if not self._closed and self._focus_check_id is None and not self.is_active():
            self._focus_check_id = GLib.timeout_add(100, self._check_focus)

    def _on_resize_motion(self, controller, x, y):
        self._end_resize()
        edge = self._edge_at(x, y)
        self.set_cursor_from_name(_EDGE_CURSORS[edge] if edge is not None else None)

    def _on_resize_pressed(self, gesture, n_press, x, y):
        edge = self._edge_at(x, y)
        if edge is None:
            return
        surface = self.get_surface()
        if surface is None:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self._resizing = True
        sx, sy = self.get_surface_transform()
        surface.begin_resize(
            edge,
            gesture.get_current_event_device(),
            gesture.get_current_button(),
            x + sx,
            y + sy,
            gesture.get_current_event_time(),
        )

    def _get_daemon(self):
        if self._daemon is None:
            try:
                self._daemon = _get_daemon_proxy()
            except Exception:
                logger.error("Cannot connect to clip-manager daemon")
        return self._daemon

    def _load_clips(self):
        """Load recent clips from the daemon."""
        daemon = self._get_daemon()
        if not daemon:
            return False

        try:
            result = daemon.GetRecent(dbus.UInt32(50))
            self._clips = json.loads(str(result))
            self._populate_list(self._clips)
        except Exception:
            logger.exception("Failed to load clips")
        return False  # Never repeat

    def _search_clips(self, query: str):
        """Search clips via daemon."""
        daemon = self._get_daemon()
        if not daemon:
            return

        try:
            if query:
                result = daemon.Search(query)
            else:
                result = daemon.GetRecent(dbus.UInt32(50))
            clips = json.loads(str(result))
            self._populate_list(clips)
        except Exception:
            logger.exception("Failed to search clips")

    def _populate_list(self, clips: list[dict]):
        """Populate the list box with clip rows."""
        # Remove existing rows
        while True:
            row = self._listbox.get_row_at_index(0)
            if row is None:
                break
            self._listbox.remove(row)

        for clip in clips:
            row = ClipRow(clip)
            self._listbox.append(row)

        # Select first row
        first_row = self._listbox.get_row_at_index(0)
        if first_row:
            self._listbox.select_row(first_row)

    def _on_search_changed(self, entry):
        """Handle search text changes with debounce."""
        if self._search_timeout_id:
            GLib.source_remove(self._search_timeout_id)
        self._search_timeout_id = GLib.timeout_add(
            150, self._do_search, entry.get_text()
        )

    def _on_search_activate(self, entry):
        """Handle Enter in the search entry — select the highlighted clip."""
        selected = self._listbox.get_selected_row()
        if selected:
            self._on_row_activated(self._listbox, selected)

    def _do_search(self, query: str):
        self._search_timeout_id = None
        self._search_clips(query)
        return False  # Don't repeat

    def _on_row_activated(self, listbox, row):
        """Handle row activation (Enter or click)."""
        if row is None:
            return
        clip_row = row.get_child()
        if isinstance(clip_row, ClipRow):
            self._select_clip(clip_row.clip_data)

    def _close_window(self):
        """Mark the window closed and destroy it."""
        self._closed = True
        self.close()

    def _set_clipboard(self, clip_data: dict):
        """Set the clipboard to the given clip's content."""
        if clip_data.get("content_type") == "html":
            html_content = clip_data.get("content", "")
            plain_text = strip_html(html_content)
            self._set_html_clipboard(html_content, plain_text)
        else:
            daemon = self._get_daemon()
            if daemon:
                try:
                    daemon.SelectEntry(dbus.UInt32(clip_data["id"]))
                except Exception:
                    logger.exception("Failed to select clip")

    def _set_html_clipboard(self, html_content: str, plain_text: str):
        """Set the GDK clipboard to offer both text/html and text/plain."""
        try:
            html_bytes = GLib.Bytes.new(html_content.encode("utf-8"))
            text_bytes = GLib.Bytes.new(plain_text.encode("utf-8"))
            html_provider = Gdk.ContentProvider.new_for_bytes("text/html", html_bytes)
            text_provider = Gdk.ContentProvider.new_for_bytes(
                "text/plain;charset=utf-8", text_bytes
            )
            union_provider = Gdk.ContentProvider.new_union([html_provider, text_provider])
            Gdk.Display.get_default().get_clipboard().set_content(union_provider)
        except Exception:
            logger.exception("Failed to set HTML clipboard")

    def _select_clip(self, clip_data: dict):
        """Select a clip: set clipboard and paste."""
        self._set_clipboard(clip_data)

        if clip_data.get("content_type") == "html":
            # GDK clipboard requires this window to remain alive as owner
            # until the target app reads the clipboard after Ctrl+V.
            # Hide instead of destroying; destroy 2s later once paste completes.
            self._closed = True  # prevent focus-leave from closing early
            self.set_visible(False)
            GLib.timeout_add(150, self._simulate_paste)
            GLib.timeout_add(2000, self._do_destroy)
        else:
            self._close_window()
            GLib.timeout_add(150, self._simulate_paste)

    def _do_destroy(self):
        self.destroy()
        return False

    def _simulate_paste(self):
        """Simulate Ctrl+V using wtype."""
        try:
            subprocess.Popen(
                ["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            logger.error("wtype not found. Install wtype for paste simulation.")
        return False  # Don't repeat

    def _on_key_pressed(self, controller, keyval, keycode, state):
        """Handle keyboard shortcuts."""
        if keyval == Gdk.KEY_Escape:
            self._close_window()
            return True

        if keyval == Gdk.KEY_c and state & Gdk.ModifierType.CONTROL_MASK:
            selected = self._listbox.get_selected_row()
            if selected:
                clip_row = selected.get_child()
                if isinstance(clip_row, ClipRow):
                    self._set_clipboard(clip_row.clip_data)
            self._close_window()
            return True

        # Arrow keys move selection in list
        if keyval in (Gdk.KEY_Down, Gdk.KEY_Up):
            selected = self._listbox.get_selected_row()
            if selected is None:
                idx = 0
            else:
                idx = selected.get_index()
                if keyval == Gdk.KEY_Down:
                    idx += 1
                else:
                    idx -= 1

            target_row = self._listbox.get_row_at_index(idx)
            if target_row:
                self._listbox.select_row(target_row)
                target_row.grab_focus()
            return True

        # Enter on selected row
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            selected = self._listbox.get_selected_row()
            if selected:
                self._on_row_activated(self._listbox, selected)
            return True

        return False

    def _on_focus_leave(self, controller):
        """Close window when it loses focus."""
        if self._closed:
            return
        # Guard against multiple pending checks
        if self._focus_check_id is not None:
            return
        self._focus_check_id = GLib.timeout_add(100, self._check_focus)

    def _check_focus(self):
        if self._closed:
            self._focus_check_id = None
            return False
        if self._resizing:
            # Compositor resize grab in progress: keep polling until it ends.
            if self.is_active():
                self._resizing = False
                self._focus_check_id = None
                return False
            return True
        self._focus_check_id = None
        if not self.is_active():
            self._close_window()
        return False
