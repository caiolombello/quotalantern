"""Extra accounts of a provider. No GTK, no network and no environment changes.

The main account of each provider keeps its usual place (the official tool's
folder, an environment variable or the key file) and is never listed here. An
extra account reads only its own place, so two accounts are never mixed up.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger("codexbar-linux")

FOLDER = "folder"  # login folder of the official tool
SECRET = "secret"  # one key or cookie file kept by QuotaLantern
SIGN_IN = "sign-in"  # OAuth session kept by QuotaLantern

# Gemini and Kiro are absent on purpose: their official tools keep one login
# per desktop, so a second account would silently show the first one's quota.
ACCOUNT_KINDS: dict[str, str] = {
    "codex": FOLDER,
    "claude": FOLDER,
    "grok": FOLDER,
    "opencode-go": SIGN_IN,
    "openai-api": SECRET,
    "claude-api": SECRET,
    "glm": SECRET,
    "zen": SECRET,
    "cursor": SECRET,
}
_MAIN_FOLDERS = {
    "codex": ("CODEX_HOME", ".codex"),
    "claude": ("CLAUDE_CONFIG_DIR", ".claude"),
    "grok": ("GROK_HOME", ".grok"),
}
ACCOUNTS_DIR = Path.home() / ".local/share/codexbar-linux/accounts"
MAX_ACCOUNTS = 24
MAX_NAME = 32
MAX_SECRET_BYTES = 65_536
_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
WORKSPACE = re.compile(r"wrk_[A-Za-z0-9]{1,64}")


@dataclass(frozen=True)
class Account:
    """One extra account. *path* is for login folders, *workspace* for Zen."""

    provider: str
    id: str
    name: str
    path: str = ""
    workspace: str = ""

    @property
    def key(self) -> str:
        return f"{self.provider}@{self.id}"

    @property
    def location(self) -> Path:
        if ACCOUNT_KINDS.get(self.provider) == FOLDER:
            return Path(self.path).expanduser()
        return ACCOUNTS_DIR / self.provider / self.id


def main_folder(provider: str) -> Path:
    """Login folder of the main account, as the official tool resolves it."""
    variable, default = _MAIN_FOLDERS[provider]
    configured = os.environ.get(variable, "").strip()
    return Path(configured).expanduser() if configured else Path.home() / default


def login_folder(provider: str, account: Optional[Account] = None) -> Path:
    return account.location if account else main_folder(provider)


def clean_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in value)
    return re.sub(r"\s+", " ", printable).strip()[:MAX_NAME].strip()


def new_id(name: str, taken: Iterable[str]) -> str:
    """Readable id for a new account.

    The random end keeps an account added again under an old name from
    inheriting the readings and history of the removed one.
    """
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24].strip("-") or "account"
    used = set(taken)
    while True:
        candidate = f"{base}-{secrets.token_hex(2)}"
        if candidate not in used:
            return candidate


def problem(account: Account, others: Iterable[Account] = ()) -> str:
    """Why this account cannot be used next to *others*, or an empty string."""
    kind = ACCOUNT_KINDS.get(account.provider)
    if kind is None:
        return "This provider supports one account"
    if not _ID.fullmatch(account.id):
        return "Invalid account id"
    if not account.name:
        return "Give the account a name"
    same = [other for other in others if other.provider == account.provider]
    if any(other.id == account.id for other in same):
        return "This account is already listed"
    if any(other.name.casefold() == account.name.casefold() for other in same):
        return "Another account of this provider has the same name"
    if kind == FOLDER:
        if not account.path.strip():
            return "Choose the login folder of this account"
        if not account.location.is_absolute():
            return "Use the full path of the login folder"
        folder = account.location.resolve()
        if folder == main_folder(account.provider).resolve():
            return "This folder belongs to the main account"
        if any(other.location.resolve() == folder for other in same):
            return "Another account already uses this folder"
    if account.provider == "zen" and not WORKSPACE.fullmatch(account.workspace):
        return "Enter the workspace ID of this account (wrk_…)"
    return ""


def parse_accounts(value: Any) -> list[Account]:
    """Valid accounts from config.json; anything else is ignored with a warning."""
    if not isinstance(value, list):
        return []
    accounts: list[Account] = []
    for item in value:
        if len(accounts) == MAX_ACCOUNTS:
            logger.warning("Only the first %d extra accounts are used", MAX_ACCOUNTS)
            break
        if not isinstance(item, dict):
            continue
        texts = {key: item.get(key, "") for key in ("provider", "id", "path", "workspace")}
        if not all(isinstance(text, str) for text in texts.values()):
            continue
        account = Account(name=clean_name(item.get("name")) or texts["id"], **texts)
        try:
            reason = problem(account, accounts)
        except (OSError, RuntimeError, ValueError) as exc:
            reason = f"unusable folder ({type(exc).__name__})"
        if reason:
            logger.warning("Ignoring account %r of %r: %s", account.id, account.provider, reason)
            continue
        accounts.append(account)
    return accounts


def account_to_dict(account: Account) -> dict[str, str]:
    values = {
        "provider": account.provider,
        "id": account.id,
        "name": account.name,
        "path": account.path,
        "workspace": account.workspace,
    }
    return {key: value for key, value in values.items() if value}


# Key and cookie files -----------------------------------------------------


def read_secret(account: Account) -> Optional[str]:
    """Key or cookie of an extra account; None if absent or readable by others."""
    try:
        fd = os.open(account.location, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            logger.warning("The credential file of %s is not private", account.key)
            return None
        raw = handle.read(MAX_SECRET_BYTES + 1)
    if len(raw) > MAX_SECRET_BYTES:
        return None
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return None if not text or "\r" in text or "\n" in text else text


def write_secret(account: Account, text: str) -> None:
    """Save the key or cookie of an extra account in its own private file."""
    value = text.strip()
    if not value or "\r" in value or "\n" in value or len(value.encode("utf-8")) > MAX_SECRET_BYTES:
        raise ValueError("Paste the key or cookie as a single line")
    target = account.location
    for folder in (ACCOUNTS_DIR, target.parent):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.chmod(0o700)
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def delete_secret(account: Account) -> None:
    if ACCOUNT_KINDS.get(account.provider) == SECRET:
        account.location.unlink(missing_ok=True)


# Identity -----------------------------------------------------------------


def fingerprint(identity: Optional[str]) -> Optional[str]:
    """Short digest that tells whether the signed-in account is still the same."""
    if not isinstance(identity, str) or not identity.strip():
        return None
    return hashlib.sha256(identity.strip().casefold().encode("utf-8")).hexdigest()[:16]


def claude_identity(folder: Path, oauth: dict[str, Any], default: bool) -> Optional[str]:
    """Stable Claude account id: from the credentials, else from Claude Code's settings."""
    value = oauth.get("accountUuid")
    if isinstance(value, str) and value:
        return value
    settings = Path.home() / ".claude.json" if default else folder / ".claude.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
        value = data["oauthAccount"]["accountUuid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) and value else None
