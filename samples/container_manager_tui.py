#!/usr/bin/env python3
#
# Proot-Distro - manage proot containers.
#
# Created by Sylirre <sylirre@termux.dev> for Termux project.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

"""Interactive terminal container manager built with the Python API.

This sample combines most of the public API in one application. Three
views list the installed containers, the cached images and the running
sessions. From them you can install, rename, back up, reset and remove
containers, open a shell in one, remove cached images, delete orphan
layers, and stop sessions.

Run it from the project root::

    python samples/container_manager_tui.py

Controls::

    Tab, 1, 2, 3     Switch between Containers, Images and Sessions
    Up/Down or j/k   Select an entry
    Esc or Ctrl-C    Cancel the running operation
    r                Refresh every view
    ?                Show help
    q                Quit

    Containers   Enter or s: shell   i: install   n: rename   b: back up
                 R: reset   d or x: remove
    Images       d or x: remove the image   c: delete orphan layers
    Sessions     t: stop (SIGTERM)   x: kill (SIGKILL)

The interface uses only :mod:`curses` from Python's standard library. It is
intended for Linux and Termux terminals. A working ``proot`` executable is
required only when launching a shell.

Unless a ``RuntimeConfig`` is supplied when adapting this example, the API
uses the same containers, cache and sessions as the ``proot-distro``
command-line tool, so every action changes real local state. Existing
containers are never overwritten, and everything destructive asks first.

Operations run in a background thread, one at a time, so the screen stays
alive while an install downloads: it shows the progress the API reports,
and Esc cancels the operation through its cancel_event. The background
thread only calls the API and queues what it learns; everything that
touches curses happens in the main thread, which polls that queue. Ctrl-C
raises KeyboardInterrupt in the main thread only (see "Threads" in
API.md), so the interface turns it into a cancellation as well, and quits
on it when nothing is running. A guest shell needs the terminal, so it
runs in the main thread, with curses suspended until the shell exits.

Image references and architectures come from a container's metadata, which
the container can rewrite. Session command lines are what other programs
gave them. Event and error text can quote a registry. curses does not make
such text harmless, so everything the interface shows passes through
_printable() first. See its docstring for what curses would do.
"""

import curses
import os
from pathlib import Path
import queue
import shlex
import sys
import threading
import time
import unicodedata
from typing import Callable, Dict, List, Optional, Sequence

# --- Sample preamble: the same in every sample, a test keeps it so. ---
# Run from a source checkout, a sample imports the package beside it, so it
# exercises that checkout rather than an installed copy. A sample copied
# anywhere else adds nothing to the import path: the folder above it could
# hold any module (a json.py, say) that would then shadow Python's own.
_CHECKOUT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if __package__ in (None, "") and os.path.isfile(
    os.path.join(_CHECKOUT, "proot_distro", "api", "__init__.py")
):
    sys.path.insert(0, _CHECKOUT)

# Say what is missing instead of failing with a traceback. A new major API
# version may change what the sample relies on, so stop before using one.
try:
    from proot_distro.api import API_VERSION
except ModuleNotFoundError as exc:
    if exc.name not in ("proot_distro", "proot_distro.api"):
        raise
    raise SystemExit(
        "This sample needs a proot-distro package with the Python API: "
        "install it, or run the sample from a source checkout."
    ) from None
if API_VERSION.split(".")[0] != "1":
    raise SystemExit(
        "This sample is written for PRoot-Distro API 1.x, but the installed "
        f"package provides API {API_VERSION}."
    )
# --- End of the sample preamble. ---

from proot_distro.api import (
    ContainerInfo,
    ImageInfo,
    OperationCancelledError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
    SessionInfo,
)


# Color-pair numbers are local to this application. Terminals without color
# support simply use the fallback text attributes supplied by _style().
_HEADER_PAIR = 1
_SELECTED_PAIR = 2
_STATUS_PAIR = 3
_ERROR_PAIR = 4

_TABS = ("containers", "images", "sessions")
_TITLES = {"containers": "Containers", "images": "Images",
           "sessions": "Sessions"}
_FOOTERS = {
    "containers": (
        "Up/Down: select   Enter/s: shell   i: install   d/x: remove",
        "r: refresh   ?: help   q: quit",
    ),
    "images": (
        "Up/Down: select   d/x: remove image   c: delete orphan layers",
        "Tab: next view   r: refresh   ?: help   q: quit",
    ),
    "sessions": (
        "Up/Down: select   t: stop (TERM)   x: kill (KILL)",
        "Tab: next view   r: refresh   ?: help   q: quit",
    ),
}
_ESCAPE = 27
# How often the main thread looks at the queue when no key is pressed.
_POLL_MS = 100
# How long quitting waits for a cancelled operation. The API kills its
# worker ten seconds after a cancel it ignores, so this is never reached
# while the API keeps its word.
_LEAVE_SECONDS = 30.0
_SPINNER = "|/-\\"


def _printable(text: object) -> str:
    """Return *text* with every character a terminal would act on replaced.

    curses draws other text unchanged, but not these characters:

    * A NUL makes it raise ValueError, and the interface stops.
    * A newline, carriage return or backspace moves the cursor. The rest
      of the text then lands on other rows and columns, for example as a
      fake container row.
    * Format characters, such as a right-to-left override, reach the
      terminal as they are.

    Whitespace becomes a space. Any other character that is not printable
    becomes "?". Each character left takes the columns that _cell_width()
    gives it.
    """
    return "".join(
        char if char.isprintable() else " " if char.isspace() else "?"
        for char in str(text)
    )


def _cell_width(char: str) -> int:
    """Return how many terminal columns a printable *char* occupies."""
    # Combining and enclosing marks are drawn over the previous character.
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _clip(text: object, width: int) -> str:
    """Return *text*, made printable, cut to at most *width* columns.

    A wide character that would cross the limit is left out whole.
    """
    out = []
    used = 0
    for char in _printable(text):
        step = _cell_width(char)
        if used + step > width:
            break
        out.append(char)
        used += step
    return "".join(out)


def _fit(text: object, width: int) -> str:
    """Make *text* printable and cut or pad it to exactly *width* columns.

    ``str.format`` counts code points, which misaligns columns for wide
    (East Asian) and combining characters.
    """
    clipped = _clip(text, width)
    return clipped + " " * (width - sum(map(_cell_width, clipped)))


def _size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TiB"


class _Operation:
    """An API call running in the background thread."""

    def __init__(self, label: str, done: Callable[[object], None]) -> None:
        self.label = label
        # Set from the main thread; the API checks it about ten times a
        # second in the background thread.
        self.cancel = threading.Event()
        self.done = done
        self.thread: Optional[threading.Thread] = None


class ContainerManager:
    """State and event loop for the interactive container manager.

    ``api`` is optional so the class can be reused with a specially configured
    ``ProotDistro`` instance. The normal sample path creates an instance whose
    event handler queues progress messages for this TUI.

    Only the main thread touches curses and this object's state. The
    background thread runs one API call at a time and puts what it learns
    into ``inbox``: ``("event", OperationEvent)`` while it works, then
    ``("done", result)`` or ``("failed", exception)``. _drain() applies
    those in the main thread.
    """

    def __init__(self, screen, api: Optional[ProotDistro] = None) -> None:
        """Initialize terminal state and an optional injectable API facade."""
        self.screen = screen
        self.containers: List[ContainerInfo] = []
        self.images: List[ImageInfo] = []
        self.sessions: List[SessionInfo] = []
        self.tab = "containers"
        self.cursor: Dict[str, int] = {tab: 0 for tab in _TABS}
        self.offset: Dict[str, int] = {tab: 0 for tab in _TABS}
        self.status = "Loading containers..."
        self.status_is_error = False
        self.terminal_suspended = False
        self.inbox: "queue.Queue[tuple]" = queue.Queue()
        self.operation: Optional[_Operation] = None
        # (current, total) of the last progress event that had a total.
        self.progress: Optional[tuple] = None

        # Configure input once. curses.wrapper() is responsible for restoring
        # the original terminal settings after run() returns. getch() waits
        # at most _POLL_MS, so the queue is looked at even with no key.
        self.screen.keypad(True)
        self.screen.timeout(_POLL_MS)
        try:
            curses.curs_set(0)
        except curses.error:
            # Some small or unusual terminals cannot change cursor visibility.
            pass
        try:
            # Esc otherwise waits a second to tell itself apart from the
            # start of an arrow key's escape sequence.
            curses.set_escdelay(25)
        except (AttributeError, curses.error):
            pass
        self._initialize_colors()

        # The handler may run in the background thread, so it only queues.
        self.api = api or ProotDistro(event_handler=self._queue_event)

    # --- Selection, per view ------------------------------------------

    @property
    def selected(self) -> int:
        """Index of the selected entry in the current view."""
        return self.cursor[self.tab]

    @selected.setter
    def selected(self, value: int) -> None:
        self.cursor[self.tab] = value

    @property
    def top(self) -> int:
        """Index of the first entry shown in the current view."""
        return self.offset[self.tab]

    @top.setter
    def top(self, value: int) -> None:
        self.offset[self.tab] = value

    def _entries(self) -> list:
        return {
            "containers": self.containers,
            "images": self.images,
            "sessions": self.sessions,
        }[self.tab]

    def _selected_entry(self):
        """Return the selected entry of the current view, if any."""
        if not self._entries():
            return None
        self._keep_selection_visible()
        return self._entries()[self.selected]

    def _selected_container(self) -> Optional[ContainerInfo]:
        """Return the selected container, if the inventory is non-empty."""
        if not self.containers:
            return None
        tab, self.tab = self.tab, "containers"
        try:
            return self._selected_entry()
        finally:
            self.tab = tab

    def _visible_rows(self) -> int:
        """Return the number of list rows available in the current terminal."""
        height, _ = self.screen.getmaxyx()
        return max(1, height - 6)

    def _keep_selection_visible(self) -> None:
        """Clamp the selection and scroll offset to the current inventory."""
        entries = self._entries()
        if not entries:
            self.selected = 0
            self.top = 0
            return
        self.selected = min(max(0, self.selected), len(entries) - 1)
        rows = self._visible_rows()
        if self.selected < self.top:
            self.top = self.selected
        elif self.selected >= self.top + rows:
            self.top = self.selected - rows + 1
        maximum_top = max(0, len(entries) - rows)
        self.top = min(max(0, self.top), maximum_top)

    def _move_selection(self, change: int) -> None:
        """Move the selection by *change* rows and clamp it to the inventory."""
        if self._entries():
            self.selected += change
            self._keep_selection_visible()

    def _replace(self, tab: str, entries: Sequence, key: Callable,
                 preferred=None) -> None:
        """Show new *entries* in *tab*, keeping a named or current selection."""
        current, self.tab = self.tab, tab
        try:
            old = self._entries()
            if preferred is None and old:
                preferred = key(old[min(self.selected, len(old) - 1)])
            setattr(self, tab, list(entries))
            new = self._entries()
            for index, entry in enumerate(new):
                if key(entry) == preferred:
                    self.selected = index
                    break
            else:
                self.selected = min(self.selected, max(0, len(new) - 1))
            self._keep_selection_visible()
        finally:
            self.tab = current

    def _set_containers(self, containers, preferred=None) -> None:
        self._replace("containers", containers, lambda c: c.name, preferred)

    def _set_images(self, images) -> None:
        self._replace("images", images,
                      lambda i: (i.identifier, i.architecture))

    def _set_sessions(self, sessions) -> None:
        self._replace("sessions", sessions, lambda s: s.pid)

    def _reload_containers(self, preferred_name: Optional[str] = None) -> None:
        """Reload the container inventory now, in this thread."""
        # list_containers() returns a deterministic tuple of immutable records.
        # A list is used internally because selection is index-based.
        self._set_containers(self.api.list_containers(), preferred_name)

    # --- Status and events ---------------------------------------------

    def _initialize_colors(self) -> None:
        """Define optional colors while remaining usable on monochrome TTYs."""
        if not curses.has_colors():
            return
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(_HEADER_PAIR, curses.COLOR_CYAN, -1)
            curses.init_pair(_SELECTED_PAIR, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(_STATUS_PAIR, curses.COLOR_GREEN, -1)
            curses.init_pair(_ERROR_PAIR, curses.COLOR_RED, -1)
        except curses.error:
            # Color setup is cosmetic. Text attributes remain as fallbacks.
            pass

    @staticmethod
    def _style(pair: int, fallback: int = 0) -> int:
        """Return a color attribute when available, otherwise *fallback*."""
        if curses.has_colors():
            try:
                return curses.color_pair(pair)
            except curses.error:
                pass
        return fallback

    def _set_status(self, message: str, *, error: bool = False) -> None:
        """Store one status message for the next screen redraw."""
        self.status = message
        self.status_is_error = error

    def _queue_event(self, event: OperationEvent) -> None:
        """The API's event handler. It may run in the background thread,
        so it does nothing but queue the event for the main thread."""
        self.inbox.put(("event", event))

    def _apply_event(self, event: OperationEvent) -> None:
        """Show structured API events without parsing their message text."""
        context = event.phase or event.operation
        progress = ""
        if event.current is not None:
            progress = f" {event.current}"
            if event.total is not None:
                progress += f"/{event.total}"
            if event.unit:
                progress += f" {event.unit}"
            if event.total:
                self.progress = (event.current, event.total)
        self._set_status(f"{context}{progress}: {event.message}")

    def _handle_event(self, event: OperationEvent) -> None:
        """Apply one event and redraw at once."""
        self._apply_event(event)
        # A shell may own the terminal. Never let curses overwrite it.
        if not self.terminal_suspended:
            try:
                self._draw()
            except curses.error:
                # A failed redraw (for instance mid-resize) must not stop
                # the interface.
                pass

    # --- Background operations -----------------------------------------

    def _busy(self) -> bool:
        """Refuse to start a second operation while one runs."""
        if self.operation is None:
            return False
        self._set_status(
            f"Busy: {self.operation.label}. Wait, or press Esc to cancel it.",
            error=True,
        )
        return True

    def _begin(self, label: str, work: Callable[[threading.Event], object],
               done: Callable[[object], None]) -> bool:
        """Run ``work(cancel_event)`` in the background thread.

        *work* calls the API and returns what *done* needs; it must not
        touch curses or this object's state. *done* runs later in the main
        thread with that value. A failure is shown in the status line.
        """
        if self._busy():
            return False
        operation = _Operation(label, done)

        def run() -> None:
            try:
                outcome = ("done", work(operation.cancel))
            except BaseException as exc:
                # Whatever it is, the main thread must learn that the
                # operation is over, or the interface stays busy forever.
                outcome = ("failed", exc)
            self.inbox.put(outcome)

        operation.thread = threading.Thread(
            target=run, name=f"pd-tui: {label}", daemon=True,
        )
        self.operation = operation
        self.progress = None
        self._set_status(f"{label}...")
        operation.thread.start()
        return True

    def _drain(self) -> None:
        """Apply what the background thread reported. Main thread only."""
        while True:
            try:
                kind, payload = self.inbox.get_nowait()
            except queue.Empty:
                return
            if kind == "event":
                self._apply_event(payload)
                continue
            operation, self.operation = self.operation, None
            self.progress = None
            if operation is None:
                continue
            if kind == "failed":
                self._report_failure(operation.label, payload)
                continue
            try:
                operation.done(payload)
            except Exception as exc:
                # Showing a result must not take the interface down.
                self._set_status(f"{operation.label}: cannot show the "
                                 f"result: {type(exc).__name__}: {exc}",
                                 error=True)

    def _report_failure(self, label: str, exc: BaseException) -> None:
        if isinstance(exc, OperationCancelledError):
            self._set_status(f"{label}: cancelled.", error=True)
        elif isinstance(exc, ProotDistroError):
            self._set_status(f"{exc.operation or label} failed: {exc}",
                             error=True)
        else:
            self._set_status(f"{label} failed: {type(exc).__name__}: {exc}",
                             error=True)

    def _cancel(self) -> bool:
        """Ask the running operation to stop. False when nothing runs."""
        if self.operation is None:
            return False
        if not self.operation.cancel.is_set():
            self.operation.cancel.set()
            self._set_status(f"Cancelling: {self.operation.label}...")
        return True

    def _settle(self, timeout: float = _LEAVE_SECONDS) -> None:
        """Wait for the running operation to end, then apply its outcome."""
        operation = self.operation
        if operation is not None and operation.thread is not None:
            operation.thread.join(timeout)
        self._drain()

    def _wait_for_operation(self) -> None:
        """Keep the screen alive until a cancelled operation has stopped."""
        deadline = time.monotonic() + _LEAVE_SECONDS
        while self.operation is not None and time.monotonic() < deadline:
            try:
                self._drain()
                if self.operation is None:
                    return
                self._set_status(f"Waiting for {self.operation.label} to "
                                 "stop and clean up...")
                self._draw()
                self.screen.getch()
            except KeyboardInterrupt:
                # The cancel is on its way; leaving now would orphan the
                # API's worker before it has cleaned up.
                continue
            except curses.error:
                time.sleep(_POLL_MS / 1000)

    # --- Drawing -------------------------------------------------------

    def _safe_addstr(
        self,
        y: int,
        x: int,
        text: str,
        attribute: int = 0,
        width: Optional[int] = None,
    ) -> None:
        """Draw *text* within row *y*, in at most *width* columns.

        Everything the interface draws goes through here, and _clip() makes
        it printable first. addnstr() would count code points rather than
        columns, so wide characters could run onto the next row. Errors
        at the terminal edge are ignored.
        """
        height, screen_width = self.screen.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= screen_width:
            return
        available = screen_width - x
        if width is not None:
            available = min(available, max(0, width))
        if available <= 0:
            return
        try:
            self.screen.addstr(y, x, _clip(text, available), attribute)
        except curses.error:
            # Writing the lower-right terminal cell may report an error even
            # when the character was displayed. A TUI should keep running.
            pass

    def _draw_tabs(self, width: int) -> None:
        """Row 1: the views, and what runs in the background."""
        x = 0
        for number, tab in enumerate(_TABS, 1):
            label = f" {number}:{_TITLES[tab]} "
            attribute = (
                self._style(_SELECTED_PAIR, curses.A_REVERSE)
                if tab == self.tab else 0
            )
            self._safe_addstr(1, x, label, attribute)
            x += len(label) + 1
        if self.operation is None:
            return
        spinner = _SPINNER[int(time.monotonic() * 8) % len(_SPINNER)]
        busy = f"{spinner} {self.operation.label}"
        if self.progress is not None:
            current, total = self.progress
            done = max(0.0, min(1.0, current / total))
            filled = int(done * 10)
            busy += f" [{'#' * filled}{'-' * (10 - filled)}] {int(done * 100)}%"
        busy += "  Esc: cancel"
        start = max(x + 1, width - sum(map(_cell_width, _printable(busy))))
        self._safe_addstr(1, start, busy, curses.A_BOLD, width - start)

    def _container_rows(self, width: int) -> tuple:
        name_width = min(26, max(14, width // 4))
        arch_width = 14
        source_width = max(1, width - name_width - arch_width - 5)
        heading = (
            f"  {'NAME':<{name_width}} "
            f"{'ARCHITECTURE':<{arch_width}} SOURCE"
        )
        rows = [
            f"{_fit(container.name, name_width)} "
            f"{_fit(container.architecture or 'unknown', arch_width)} "
            f"{_fit(container.image_reference or 'local archive', source_width)}"
            for container in self.containers
        ]
        return heading, rows, "No containers are installed."

    def _image_rows(self, width: int) -> tuple:
        arch_width, size_width = 10, 9
        name_width = max(1, width - arch_width - size_width - 16)
        heading = (
            f"  {'IMAGE':<{name_width}} {'ARCH':<{arch_width}} "
            f"{'SIZE':>{size_width}} LAYERS"
        )
        rows = []
        for image in self.images:
            state = (
                f"{image.layer_count}" if image.complete
                else f"{image.missing_layers} missing"
            )
            rows.append(
                f"{_fit(image.reference or image.identifier, name_width)} "
                f"{_fit(image.architecture or '?', arch_width)} "
                f"{_size(image.size_bytes):>{size_width}} {state}"
            )
        return heading, rows, "No cached images."

    def _session_rows(self, width: int) -> tuple:
        name_width = min(20, max(10, width // 5))
        heading = f"  {'PID':>8} {'CONTAINER':<{name_width}} {'MODE':<14} COMMAND"
        rows = []
        for session in self.sessions:
            mode = f"{session.kind}, {'detached' if session.detached else 'here'}"
            command = shlex.join(session.command) or "(login shell)"
            rows.append(
                f"{session.pid:>8} {_fit(session.container, name_width)} "
                f"{_fit(mode, 14)} {command}"
            )
        return heading, rows, "No sessions are running."

    def _draw(self) -> None:
        """Render the complete interface from current in-memory state."""
        self.screen.erase()
        height, width = self.screen.getmaxyx()

        # A compact warning is more useful than malformed columns on a tiny
        # terminal. Resize events cause the regular interface to be redrawn.
        if height < 10 or width < 50:
            self._safe_addstr(0, 0, "Terminal is too small (minimum 50x10).")
            self._safe_addstr(1, 0, "Resize it, or press q to quit.")
            self.screen.refresh()
            return

        header = f" PRoot-Distro API {API_VERSION} - Container Manager "
        self._safe_addstr(
            0,
            0,
            header.ljust(width),
            self._style(_HEADER_PAIR, curses.A_BOLD),
        )
        self._draw_tabs(width)

        heading, rows, empty = {
            "containers": self._container_rows,
            "images": self._image_rows,
            "sessions": self._session_rows,
        }[self.tab](width)
        self._safe_addstr(2, 0, heading, curses.A_UNDERLINE)

        self._keep_selection_visible()
        visible = rows[self.top:self.top + self._visible_rows()]
        if not visible:
            self._safe_addstr(3, 2, empty, curses.A_DIM)
        for offset, row in enumerate(visible):
            index = self.top + offset
            marker = ">" if index == self.selected else " "
            attribute = 0
            if index == self.selected:
                attribute = self._style(_SELECTED_PAIR, curses.A_REVERSE)
            self._safe_addstr(3 + offset, 0, f"{marker} {row}", attribute,
                              width)

        status_attribute = self._style(
            _ERROR_PAIR if self.status_is_error else _STATUS_PAIR,
            curses.A_BOLD if self.status_is_error else 0,
        )
        self._safe_addstr(height - 3, 0, f"Status: {self.status}", status_attribute)
        first, second = _FOOTERS[self.tab]
        self._safe_addstr(height - 2, 0, first, curses.A_DIM)
        self._safe_addstr(height - 1, 0, second, curses.A_DIM)
        self.screen.refresh()

    # --- Input ---------------------------------------------------------

    def _prompt(self, label: str) -> Optional[str]:
        """Read one line from the footer, returning None when interrupted."""
        height, width = self.screen.getmaxyx()
        if height < 4 or width <= len(label) + 2:
            self._set_status("Terminal is too small for input.", error=True)
            return None

        y = height - 2
        try:
            self.screen.move(y, 0)
            self.screen.clrtoeol()
            self._safe_addstr(y, 0, label, curses.A_BOLD)
            self.screen.refresh()
            # Typing has no time limit, unlike the polling getch().
            self.screen.timeout(-1)
            curses.echo()
            try:
                curses.curs_set(1)
            except curses.error:
                pass
            maximum = min(4096, max(1, width - len(label) - 2))
            raw = self.screen.getstr(y, len(label), maximum)
            # os.fsdecode uses the host filesystem encoding and preserves bytes
            # that are valid in a local archive path but not valid UTF-8.
            return os.fsdecode(raw)
        except (KeyboardInterrupt, curses.error):
            return None
        finally:
            try:
                curses.noecho()
            except curses.error:
                pass
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.screen.timeout(_POLL_MS)

    def _confirm(self, question: str) -> bool:
        """Ask a conservative yes/no question; only an explicit y confirms."""
        answer = self._prompt(f"{question} [y/N]: ")
        return answer is not None and answer.strip().lower() in ("y", "yes")

    # --- Container actions ---------------------------------------------

    def _install_container(self) -> None:
        """Prompt for an install source and optional local container name."""
        if self._busy():
            return
        source = self._prompt("Image, URL, or archive path: ")
        if source is None or not source.strip():
            self._set_status("Installation cancelled.")
            return
        source = source.strip()

        name = self._prompt("Container name (blank = derive from image): ")
        if name is None:
            self._set_status("Installation cancelled.")
            return
        name = name.strip()

        def work(cancel):
            # A relative local path should begin with ./ so the API can
            # distinguish it from an OCI image reference.
            container = self.api.install(source, name=name or None,
                                         cancel_event=cancel)
            return container, self.api.list_containers()

        def done(result):
            container, containers = result
            self._set_containers(containers, container.name)
            self._set_status(f"Installed {container.name}.")

        self._begin(f"Installing {source}", work, done)

    def _remove_container(self) -> None:
        """Confirm and permanently remove the selected container."""
        if self._busy():
            return
        container = self._selected_container()
        if container is None:
            self._set_status("There is no container to remove.", error=True)
            return
        if not self._confirm(f"Permanently remove {container.name}?"):
            self._set_status("Removal cancelled.")
            return

        def work(cancel):
            self.api.remove_container(container.name, cancel_event=cancel)
            return self.api.list_containers()

        def done(containers):
            self._set_containers(containers)
            self._set_status(f"Removed {container.name}.")

        self._begin(f"Removing {container.name}", work, done)

    def _rename_container(self) -> None:
        """Prompt for a new name for the selected container."""
        if self._busy():
            return
        container = self._selected_container()
        if container is None:
            self._set_status("There is no container to rename.", error=True)
            return
        new_name = self._prompt(f"New name for {container.name}: ")
        if new_name is None or not new_name.strip():
            self._set_status("Renaming cancelled.")
            return
        new_name = new_name.strip()

        def work(cancel):
            renamed = self.api.rename_container(container.name, new_name,
                                                cancel_event=cancel)
            return renamed, self.api.list_containers()

        def done(result):
            renamed, containers = result
            self._set_containers(containers, renamed.name)
            self._set_status(f"Renamed {container.name} to {renamed.name}.")

        self._begin(f"Renaming {container.name}", work, done)

    def _backup_container(self) -> None:
        """Prompt for a host path and back the selected container up there."""
        if self._busy():
            return
        container = self._selected_container()
        if container is None:
            self._set_status("There is no container to back up.", error=True)
            return
        default = f"{container.name}.tar.gz"
        answer = self._prompt(f"Back up to (blank = ./{default}): ")
        if answer is None:
            self._set_status("Backup cancelled.")
            return
        # A Path is always a host path. The suffix picks the compression,
        # and the API refuses to overwrite an existing file.
        target = Path(os.path.expanduser(answer.strip() or default))

        def work(cancel):
            return self.api.backup(container.name, target,
                                   cancel_event=cancel)

        def done(result):
            self._set_status(
                f"Backed up {result.container} to {result.output} "
                f"({_size(result.size_bytes)})."
            )

        self._begin(f"Backing up {container.name}", work, done)

    def _reset_container(self) -> None:
        """Confirm and reinstall the selected container from its image."""
        if self._busy():
            return
        container = self._selected_container()
        if container is None:
            self._set_status("There is no container to reset.", error=True)
            return
        if not self._confirm(f"Reset {container.name}? Everything changed in "
                             "it is lost."):
            self._set_status("Reset cancelled.")
            return

        def work(cancel):
            self.api.reset_container(container.name, cancel_event=cancel)
            return self.api.list_containers()

        def done(containers):
            self._set_containers(containers, container.name)
            self._set_status(f"Reset {container.name}.")

        self._begin(f"Resetting {container.name}", work, done)

    def _restore_terminal(self) -> Optional[str]:
        """Restore curses after a child shell; return an error message if any."""
        try:
            curses.reset_prog_mode()
            curses.noecho()
            curses.cbreak()
            self.screen.keypad(True)
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.screen.clear()
            self.screen.refresh()
            return None
        except curses.error as exc:
            return f"cannot restore the terminal interface: {exc}"

    def _launch_shell(self) -> None:
        """Suspend curses and run an interactive login shell in the selection."""
        if self.operation is not None:
            # The shell would take the terminal while the other thread
            # still reports progress for it.
            self._set_status("Wait for the running operation to finish, or "
                             "press Esc to cancel it.", error=True)
            return
        container = self._selected_container()
        if container is None:
            self._set_status("There is no container to open.", error=True)
            return

        self._set_status(f"Opening a shell in {container.name}...")
        self._draw()
        returncode = None
        failure = None
        restore_failure = None

        try:
            # Save the TUI mode, then end curses so the guest receives a normal
            # cooked terminal with inherited stdin, stdout, and stderr.
            curses.def_prog_mode()
            curses.endwin()
            self.terminal_suspended = True
            # This is printed outside curses, so it is cleaned here. The API
            # validates names, but an adapted copy may use another source.
            print(
                f"Opening shell in {_printable(container.name)}. "
                "Exit it to return to the TUI."
            )

            # Calling start() without a command starts the container's login
            # shell. It runs in this thread: it needs the terminal. The
            # SessionProcess context reaps the tracked process tree.
            with self.api.start(container.name) as process:
                returncode = process.wait()
        except ProotDistroError as exc:
            operation = exc.operation or "start"
            failure = f"{operation} failed: {exc}"
        except KeyboardInterrupt:
            failure = "Shell interrupted after PRoot-Distro cleanup."
        except curses.error as exc:
            failure = f"cannot suspend the terminal interface: {exc}"
        finally:
            self.terminal_suspended = False
            restore_failure = self._restore_terminal()

        if restore_failure is not None:
            self._set_status(restore_failure, error=True)
        elif failure is not None:
            self._set_status(failure, error=True)
        elif returncode:
            self._set_status(
                f"Shell in {container.name} exited with status {returncode}.",
                error=True,
            )
        else:
            self._set_status(f"Shell in {container.name} closed.")

    # --- Image and session actions ---------------------------------------

    def _remove_image(self) -> None:
        """Confirm and remove the selected cached image."""
        if self._busy():
            return
        image = self._selected_entry()
        if image is None:
            self._set_status("There is no image to remove.", error=True)
            return
        label = image.reference or image.identifier
        # Without an architecture, remove_image() takes every variant.
        what = (
            f"the cached image {label} ({image.architecture})"
            if image.architecture else f"every cached variant of {label}"
        )
        if not self._confirm(f"Remove {what}?"):
            self._set_status("Removal cancelled.")
            return

        def work(cancel):
            self.api.remove_image(image.identifier,
                                  architecture=image.architecture,
                                  cancel_event=cancel)
            return self.api.list_images()

        def done(images):
            self._set_images(images)
            self._set_status(f"Removed {label}. Containers installed from it "
                             "keep working.")

        self._begin(f"Removing {label}", work, done)

    def _clear_orphans(self) -> None:
        """Confirm and delete the cached layers no image uses."""
        if self._busy():
            return
        if not self._confirm("Delete the cached layers no image uses?"):
            self._set_status("Nothing was deleted.")
            return

        def work(cancel):
            # orphan=True: clear_cache() with no flag empties the cache.
            result = self.api.clear_cache(orphan=True, cancel_event=cancel)
            return result, self.api.list_images()

        def done(outcome):
            result, images = outcome
            self._set_images(images)
            self._set_status(f"Freed {_size(result.bytes_reclaimed)}.")

        self._begin("Deleting orphan layers", work, done)

    def _signal_session(self, signal_name: str) -> None:
        """Confirm and signal the selected session's process tree."""
        if self._busy():
            return
        session = self._selected_entry()
        if session is None:
            self._set_status("There is no session to stop.", error=True)
            return
        if not self._confirm(f"Send SIG{signal_name} to session "
                             f"{session.pid} ({session.container})?"):
            self._set_status("Nothing was sent.")
            return

        def work(cancel):
            # A terminating signal is followed through: the API waits for
            # the tree to exit and escalates if it does not.
            result = self.api.kill_session(session.pid,
                                           signal_name=signal_name,
                                           cancel_event=cancel)
            return result, self.api.list_sessions()

        def done(outcome):
            result, sessions = outcome
            self._set_sessions(sessions)
            if result.pids:
                self._set_status(f"Sent {result.signal} to session "
                                 f"{session.pid}.")
            else:
                self._set_status(f"Session {session.pid} had already ended.")

        self._begin(f"Signalling {session.pid}", work, done)

    def _refresh(self) -> None:
        """Reload every view in the background."""
        if self._busy():
            return

        def work(cancel):
            return (
                self.api.list_containers(cancel_event=cancel),
                self.api.list_images(cancel_event=cancel),
                self.api.list_sessions(cancel_event=cancel),
            )

        def done(result):
            containers, images, sessions = result
            self._set_containers(containers)
            self._set_images(images)
            self._set_sessions(sessions)
            self._set_status(
                f"Loaded {len(containers)} container(s), {len(images)} "
                f"image(s), {len(sessions)} session(s)."
            )

        self._begin("Loading", work, done)

    def _show_help(self) -> None:
        """Display a modal help page and wait for one key press."""
        lines = [
            "PRoot-Distro API container manager",
            "",
            "Tab, 1, 2, 3   Switch between Containers, Images, Sessions",
            "Up/Down, j/k   Move the selection",
            "Esc, Ctrl-C    Cancel the running operation",
            "r              Reload every view",
            "q              Quit",
            "",
            "Containers     Enter or s: shell   i: install   n: rename",
            "               b: back up   R: reset   d or x: remove",
            "Images         d or x: remove   c: delete orphan layers",
            "Sessions       t: stop (TERM)   x: kill (KILL)",
            "",
            "Local archive paths should start with ./, ../, or /.",
            "Press any key to return.",
        ]
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        for y, line in enumerate(lines[:height]):
            attribute = curses.A_BOLD if y == 0 else 0
            self._safe_addstr(y, 1 if width > 2 else 0, line, attribute)
        self.screen.refresh()
        self.screen.timeout(-1)
        try:
            self.screen.getch()
        finally:
            self.screen.timeout(_POLL_MS)

    # --- The loop --------------------------------------------------------

    def _switch(self, tab: str) -> None:
        self.tab = tab
        self._keep_selection_visible()

    def _quit(self) -> bool:
        """Return False to leave the loop, after cancelling what runs."""
        if self.operation is None:
            return False
        if not self._confirm(f"{self.operation.label} is still running. "
                             "Cancel it and quit?"):
            return True
        self._cancel()
        self._wait_for_operation()
        return False

    def _dispatch(self, key: int) -> bool:
        """Act on one key; return False to quit."""
        if key in (ord("q"), ord("Q")):
            return self._quit()
        if key == _ESCAPE:
            if not self._cancel():
                self._set_status("Nothing is running.")
        elif key in (ord("\t"), curses.KEY_RIGHT):
            self._switch(_TABS[(_TABS.index(self.tab) + 1) % len(_TABS)])
        elif key in (curses.KEY_BTAB, curses.KEY_LEFT):
            self._switch(_TABS[(_TABS.index(self.tab) - 1) % len(_TABS)])
        elif key in (ord("1"), ord("2"), ord("3")):
            self._switch(_TABS[key - ord("1")])
        elif key in (curses.KEY_UP, ord("k"), ord("K")):
            self._move_selection(-1)
        elif key in (curses.KEY_DOWN, ord("j"), ord("J")):
            self._move_selection(1)
        elif key == curses.KEY_PPAGE:
            self._move_selection(-self._visible_rows())
        elif key == curses.KEY_NPAGE:
            self._move_selection(self._visible_rows())
        elif key == curses.KEY_HOME:
            self.selected = 0
            self._keep_selection_visible()
        elif key == curses.KEY_END and self._entries():
            self.selected = len(self._entries()) - 1
            self._keep_selection_visible()
        elif key == ord("r"):
            self._refresh()
        elif key == ord("?"):
            self._show_help()
        elif self.tab == "containers":
            self._container_key(key)
        elif self.tab == "images":
            if key in (ord("d"), ord("D"), ord("x"), ord("X")):
                self._remove_image()
            elif key in (ord("c"), ord("C")):
                self._clear_orphans()
        elif key in (ord("t"), ord("T")):
            self._signal_session("TERM")
        elif key in (ord("x"), ord("X")):
            self._signal_session("KILL")
        return True

    def _container_key(self, key: int) -> None:
        if key in (10, 13, curses.KEY_ENTER, ord("s"), ord("S")):
            self._launch_shell()
        elif key in (ord("i"), ord("I")):
            self._install_container()
        elif key in (ord("d"), ord("D"), ord("x"), ord("X")):
            self._remove_container()
        elif key in (ord("n"), ord("N")):
            self._rename_container()
        elif key in (ord("b"), ord("B")):
            self._backup_container()
        elif key == ord("R"):
            self._reset_container()

    def run(self) -> None:
        """Load state and process keyboard commands until the user quits."""
        self._refresh()
        try:
            while True:
                try:
                    self._drain()
                    self._draw()
                    key = self.screen.getch()
                except KeyboardInterrupt:
                    # Ctrl-C reaches this thread only; turn it into a
                    # cancel of the operation in the other one. With
                    # nothing running, it quits.
                    if self._cancel():
                        continue
                    raise
                if key in (-1, curses.KEY_RESIZE):
                    # No key within _POLL_MS, or a resize: the next loop
                    # drains the queue and redraws.
                    continue
                if not self._dispatch(key):
                    return
        finally:
            if self.operation is not None:
                # Leaving on an error: still let the worker clean up.
                self.operation.cancel.set()
                self._settle()


def _curses_main(screen) -> None:
    """Create and run the application inside curses.wrapper()."""
    ContainerManager(screen).run()


def main() -> int:
    """Start the TUI and convert expected failures into concise messages."""
    # curses needs a real terminal on both ends; with redirected streams it
    # fails with a confusing low-level error, so say what is wrong instead.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "This interface needs an interactive terminal; standard input "
            "and output must not be redirected.",
            file=sys.stderr,
        )
        return 2
    try:
        # wrapper() initializes curses and always restores the terminal before
        # propagating an exception to this boundary. The messages below go
        # straight to the terminal, so their text is cleaned too.
        curses.wrapper(_curses_main)
    except ProotDistroError as exc:
        operation = exc.operation or "initialize"
        print(_printable(f"{operation} failed: {exc}"), file=sys.stderr)
        return 1
    except curses.error as exc:
        print(_printable(f"terminal interface failed: {exc}"), file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(
            _printable(f"cannot start terminal interface: {exc}"),
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("Interrupted after terminal cleanup.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
