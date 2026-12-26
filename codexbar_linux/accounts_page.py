"""Settings → Accounts: extra accounts of a provider.

Nothing is written while the user edits. Keys typed here stay in memory until
Save; Cancel leaves no file and no session behind.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from . import accounts as store
from .accounts import ACCOUNT_KINDS, FOLDER, SECRET, SIGN_IN, Account
from .desktop import private_file_status
from .providers import PROVIDER_SPECS

logger = logging.getLogger("codexbar-linux")

LOGIN_FILES = {"codex": "auth.json", "claude": ".credentials.json", "grok": "auth.json"}
LOGIN_COMMANDS = {
    "codex": "mkdir -p ~/.codex-work && CODEX_HOME=~/.codex-work codex login",
    "claude": "CLAUDE_CONFIG_DIR=~/.claude-work claude auth login",
    "grok": "GROK_HOME=~/.grok-work grok login",
}
SECRET_NAMES = {
    "openai-api": "Admin key",
    "claude-api": "Admin key",
    "glm": "API key",
    "zen": "Cookie",
    "cursor": "Cookie",
}
NAMES = {spec.id: spec.display_name for spec in PROVIDER_SPECS}


class AccountsPage:
    """*ui* is the settings dialog: it owns the page helpers and the sign-in thread."""

    def __init__(self, ui, accounts: list[Account]):
        self.ui = ui
        self.accounts = list(accounts)
        self._saved = {account.key: account for account in accounts}
        self._secrets: dict[str, str] = {}
        self._editing: Optional[Account] = None
        self._attempt: Optional[threading.Event] = None
        self._attempt_key = ""
        self._progress = ""
        self._closed = False
        self.widget = self._build()
        self._rebuild()
        self._show_form()

    # ── layout ────────────────────────────────────────────────────────────

    def _build(self) -> Gtk.Widget:
        ui = self.ui
        box = ui._page_box(
            "Accounts",
            "The account you already use needs no entry here. Add the other ones, each with "
            "its own name; they get their own reading, ring segment and alerts.",
        )
        box.pack_start(ui._text("EXTRA ACCOUNTS", "ql-group-title"), False, False, 10)
        self._empty = ui._text("No extra accounts yet.", "dim-label")
        self._empty.set_no_show_all(True)
        box.pack_start(self._empty, False, False, 0)
        self._list = Gtk.ListBox()
        self._list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._list.get_style_context().add_class("ql-boxed")
        self._list.set_no_show_all(True)
        box.pack_start(self._list, False, False, 0)
        self._message = ui._text("", "ql-row-title")
        self._message.set_selectable(True)
        box.pack_start(self._message, False, False, 0)

        self._form_title = ui._text("", "ql-group-title")
        box.pack_start(self._form_title, False, False, 10)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.provider = Gtk.ComboBoxText()
        for provider in ACCOUNT_KINDS:
            self.provider.append(provider, NAMES.get(provider, provider))
        self.provider.set_active(0)
        self.provider.connect("changed", lambda *_: self._show_form())
        self.name = self._entry("Work")
        self.name.set_max_length(store.MAX_NAME)
        self.path = self._entry("~/.codex-work")
        self.browse = Gtk.Button(label="Browse…")
        self.browse.connect("clicked", self._browse)
        folder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        folder.pack_start(self.path, True, True, 0)
        folder.pack_start(self.browse, False, False, 0)
        self.workspace = self._entry("wrk_…")
        self.secret = self._entry("")
        self.secret.set_visibility(False)
        self.secret.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        self._rows = {}
        fields = (
            ("provider", "Provider", self.provider), ("name", "Name", self.name),
            ("path", "Login folder", folder), ("workspace", "Workspace ID", self.workspace),
            ("secret", "Key", self.secret),
        )
        for index, (key, title, control) in enumerate(fields):
            label = ui._text(title, "ql-row-title", wrap=False)
            control.set_hexpand(True)
            grid.attach(label, 0, index, 1, 1)
            grid.attach(control, 1, index, 1, 1)
            control.show_all()
            for widget in (label, control):
                widget.set_no_show_all(True)
            self._rows[key] = (label, control)
        box.pack_start(grid, False, False, 0)
        self._help = ui._text("", "dim-label", "ql-hint")
        self._help.set_selectable(True)
        box.pack_start(self._help, False, False, 0)
        self._error = ui._text("", "ql-error-text")
        box.pack_start(self._error, False, False, 0)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.apply = Gtk.Button(label="Add account")
        self.apply.connect("clicked", lambda *_: self.submit())
        self.cancel_edit = Gtk.Button(label="Cancel edit")
        self.cancel_edit.set_no_show_all(True)
        self.cancel_edit.connect("clicked", lambda *_: self._edit(None))
        buttons.pack_start(self.apply, False, False, 0)
        buttons.pack_start(self.cancel_edit, False, False, 0)
        box.pack_start(buttons, False, False, 0)
        box.pack_start(
            ui._text(
                "Gemini and Kiro keep a single login per desktop, so they support one account.",
                "dim-label", "ql-hint",
            ),
            False, False, 8,
        )
        return box

    def _entry(self, placeholder: str) -> Gtk.Entry:
        entry = Gtk.Entry()
        entry.set_placeholder_text(placeholder)
        entry.connect("activate", lambda *_: self.submit())
        return entry

    def _show_form(self) -> None:
        """Show only the fields the chosen provider needs."""
        provider = self.provider.get_active_id()
        kind = ACCOUNT_KINDS[provider]
        visible = {
            "provider": True, "name": True, "path": kind == FOLDER,
            "workspace": provider == "zen", "secret": kind == SECRET,
        }
        for key, widgets in self._rows.items():
            for widget in widgets:
                widget.set_visible(visible[key])
        self.path.set_placeholder_text(f"~/.{provider}-work")
        self._rows["secret"][0].set_text(SECRET_NAMES.get(provider, "Key"))
        editing = self._editing
        self.secret.set_placeholder_text("Leave empty to keep the current one" if editing else "")
        self.provider.set_sensitive(editing is None)
        self.cancel_edit.set_visible(editing is not None)
        self.apply.set_label("Apply changes" if editing else "Add account")
        self._form_title.set_text(f"EDIT {self._title(editing).upper()}" if editing else "ADD AN ACCOUNT")
        self._help.set_text({
            FOLDER: f"Sign in once with another folder, then choose it here:\n{LOGIN_COMMANDS.get(provider, '')}",
            SECRET: "Saved in a separate file readable only by you, when you press Save.",
            SIGN_IN: "Add the account, then press Sign in on its row.",
        }[kind])
        self._error.set_text("")

    @staticmethod
    def _title(account: Account) -> str:
        return f"{NAMES.get(account.provider, account.provider)} · {account.name}"

    def _status(self, account: Account) -> tuple[str, str]:
        kind = ACCOUNT_KINDS[account.provider]
        if kind == SIGN_IN:
            status = self.ui.opencode_login_status(account.location)
            return {
                "connected": ("Connected", "ok"), "disconnected": ("Not connected", ""),
            }.get(status, ("Reconnect required", "stale"))
        if account.key in self._secrets:
            return "Not saved yet", "stale"
        target = account.location / LOGIN_FILES[account.provider] if kind == FOLDER else account.location
        status = private_file_status(target)
        if not status["present"]:
            return ("No login found" if kind == FOLDER else "Missing"), "stale"
        return ("✓ Private", "ok") if status["private"] else (f"! Mode {status['mode']}", "error")

    def _rebuild(self) -> None:
        for child in self._list.get_children():
            child.destroy()
        for account in self.accounts:
            self._add_row(account)
        self._list.set_visible(bool(self.accounts))
        self._empty.set_visible(not self.accounts)
        self._message.set_text(self._progress)

    def _add_row(self, account: Account) -> None:
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pill = Gtk.Label()
        pill.get_style_context().add_class("ql-pill")
        text, kind = self._status(account)
        self.ui._set_pill(pill, text, kind)
        controls.pack_start(pill, False, False, 0)
        busy = self._attempt is not None

        def button(label: str, action: Callable[[], None], sensitive: bool = True) -> None:
            widget = Gtk.Button(label=label)
            widget.set_sensitive(sensitive)
            widget.connect("clicked", lambda *_: action())
            controls.pack_start(widget, False, False, 0)

        if ACCOUNT_KINDS[account.provider] == SIGN_IN:
            if busy and self._attempt_key == account.key:
                button("Cancel sign-in", self.cancel_sign_in, not self._attempt.is_set())
            else:
                label = "Sign in" if text == "Not connected" else "Reconnect"
                button(label, lambda: self.sign_in(account), not busy)
        mine = busy and self._attempt_key == account.key
        button("Edit", lambda: self._edit(account))
        button("Remove", lambda: self.remove(account), not mine)
        hint = account.path or account.workspace
        if not self.ui.provider_enabled(account.provider):
            hint = " · ".join(filter(None, (hint, "turned off in Providers")))
        self.ui._row(self._list, self._title(account), hint, controls)
        for child in self._list.get_children():
            child.show_all()

    # ── editing ───────────────────────────────────────────────────────────

    def _browse(self, _button: Gtk.Button) -> None:
        chooser = Gtk.FileChooserDialog(
            title="Login folder", transient_for=self.ui.dialog, modal=True,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Choose", Gtk.ResponseType.OK)
        chooser.set_show_hidden(True)
        chooser.connect("response", self._on_folder)
        chooser.show()

    def _on_folder(self, chooser: Gtk.FileChooserDialog, response: int) -> None:
        chosen = chooser.get_filename() if response == Gtk.ResponseType.OK else None
        if chosen:
            self.path.set_text(chosen)
        chooser.destroy()

    def _edit(self, account: Optional[Account]) -> None:
        self._editing = account
        if account:
            self.provider.set_active_id(account.provider)
        self.name.set_text(account.name if account else "")
        self.path.set_text(account.path if account else "")
        self.workspace.set_text(account.workspace if account else "")
        self.secret.set_text("")
        self._show_form()
        if account:
            self.name.grab_focus()

    def _pending(self) -> bool:
        """The form holds something the user has not added yet."""
        current = self._editing
        fields = ((self.name, "name"), (self.path, "path"), (self.workspace, "workspace"))
        return bool(self.secret.get_text().strip()) or any(
            entry.get_text().strip() != (getattr(current, attribute) if current else "")
            for entry, attribute in fields
            if self._rows[attribute][1].get_visible()
        )

    def submit(self) -> bool:
        provider = self.provider.get_active_id()
        kind = ACCOUNT_KINDS[provider]
        current = self._editing
        others = [account for account in self.accounts if account is not current]
        name = store.clean_name(self.name.get_text())
        values = {
            "name": name,
            "path": self.path.get_text().strip() if kind == FOLDER else "",
            "workspace": self.workspace.get_text().strip() if provider == "zen" else "",
        }
        if current:
            account = replace(current, **values)
        else:
            taken = [other.id for other in self.accounts]
            account = Account(provider=provider, id=store.new_id(name, taken), **values)
        secret = self.secret.get_text().strip() if kind == SECRET else ""
        try:
            reason = store.problem(account, others)
        except (OSError, RuntimeError, ValueError):
            reason = "This folder cannot be used"
        if not reason and kind == SECRET and not secret and not current:
            reason = f"Paste the {SECRET_NAMES[provider].lower()} of this account"
        if not reason and not current and len(self.accounts) >= store.MAX_ACCOUNTS:
            reason = f"Up to {store.MAX_ACCOUNTS} extra accounts are supported"
        if reason:
            self._error.set_text(f"{reason}.")
            return False
        if secret:
            self._secrets[account.key] = secret
        if current:
            self.accounts[self.accounts.index(current)] = account
        else:
            self.accounts.append(account)
        self._edit(None)
        self._rebuild()
        return True

    def remove(self, account: Account) -> None:
        self.accounts.remove(account)
        self._secrets.pop(account.key, None)
        if account.key not in self._saved:
            self._discard(account)
        if self._editing is account:
            self._edit(None)
        self._rebuild()

    # ── sign-in ───────────────────────────────────────────────────────────

    def sign_in(self, account: Account) -> None:
        if self._closed or self._attempt is not None:
            return
        self._attempt = cancel = threading.Event()
        self._attempt_key = account.key
        self._progress = "Starting sign-in…"
        self._rebuild()
        self.ui.run_opencode_login(
            cancel, account.location, self._show_code,
            lambda _cancel, success, error: self._signed_in(account, cancel, success, error),
        )

    def cancel_sign_in(self) -> None:
        if self._attempt is not None:
            self._attempt.set()
            self._progress = "Cancelling sign-in…"
            self._rebuild()

    def _show_code(self, cancel: threading.Event, user_code: str) -> bool:
        if not self._closed and self._attempt is cancel and not cancel.is_set():
            self._progress = f"Enter code {user_code} in the OpenCode browser page.\nWaiting for authorization…"
            self._rebuild()
        return False

    def _signed_in(
        self, account: Account, cancel: threading.Event, success: bool, error: Optional[str],
    ) -> bool:
        """Runs on the main loop, also after the dialog closed."""
        if self._closed:
            if success and account.key not in self._saved:
                self._discard(account)
            return False
        self._attempt = None
        self._progress = "" if success else ("Sign-in cancelled." if cancel.is_set() else (error or ""))
        self._rebuild()
        if success and account.key in self._saved and self.ui.on_refresh:
            self.ui.on_refresh()
        return False

    # ── save and close ────────────────────────────────────────────────────

    def finish_editing(self) -> bool:
        """Take what is still typed in the form; False when it needs attention."""
        return self.submit() if self._pending() else True

    def commit(self) -> bool:
        """Write keys and drop removed credentials, once the settings are saved.

        Returns whether a stored key changed. Raises OSError or ValueError when
        a key could not be written; what is still pending can be saved again.
        """
        changed = False
        kept = {account.key: account for account in self.accounts}
        removed = [account for key, account in self._saved.items() if key not in kept]
        self._saved = kept
        for account in removed:
            self._discard(account)
        for key in list(self._secrets):
            store.write_secret(kept[key], self._secrets[key])
            del self._secrets[key]
            changed = True
        return changed

    def _discard(self, account: Account) -> None:
        """Remove what QuotaLantern itself stored; login folders are never touched."""
        try:
            if ACCOUNT_KINDS[account.provider] == SIGN_IN:
                self.ui.opencode_disconnect(account.location)
            else:
                store.delete_secret(account)
        except Exception as exc:
            logger.warning("Could not remove the credential of %s (%s)", account.key, type(exc).__name__)

    def close(self) -> None:
        """Cancel, or the end of Save: sessions of accounts never saved are removed."""
        if self._closed:
            return
        self._closed = True
        if self._attempt is not None:
            self._attempt.set()
        self._secrets.clear()
        for account in self.accounts:
            if account.key not in self._saved and ACCOUNT_KINDS[account.provider] == SIGN_IN:
                self._discard(account)
