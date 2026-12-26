"""Remove what the installer created. Settings, history and sign-ins stay unless purged.

Only paths the installer writes are considered, and each must still look like
QuotaLantern's own; anything else is reported and left where it is.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import orla_export
from .launcher import instance_lock

_RELEASE = re.compile(r"\d[\w.+-]*-[0-9a-f]{12}")
_BACKUP = re.compile(r"install-\d+")


def _is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _mentions(path: Path, text: str) -> bool:
    try:
        return text in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def installed_paths(home: Path) -> tuple[list[Path], list[Path]]:
    """(paths to remove, paths left because they are not recognised)."""
    base = home / ".local/share/codexbar-linux"
    remove, keep = [], []
    for path, mark in (
        (home / ".local/bin/codexbar-linux", "codexbar_linux"),
        (home / ".local/bin/quotalantern", "codexbar-linux"),
        (home / ".local/share/applications/codexbar-linux.desktop", "codexbar-linux"),
        (home / ".config/autostart/codexbar-linux.desktop", "codexbar-linux"),
        (home / ".local/share/icons/hicolor/scalable/apps/codexbar-linux.svg", "<svg"),
    ):
        if os.path.lexists(path):
            (remove if _mentions(path, mark) else keep).append(path)
    for folder, pattern in ((base / "releases", _RELEASE), (base / "migration-backups", _BACKUP)):
        if not _is_real_dir(folder):
            continue
        for path in sorted(folder.iterdir()):
            ours = pattern.fullmatch(path.name) and _is_real_dir(path)
            (remove if ours else keep).append(path)
    if _is_real_dir(base / "icons"):
        remove.append(base / "icons")  # drawn again on the next start
    return remove, keep


def data_paths(home: Path) -> list[Path]:
    return [path for path in (home / ".local/share/codexbar-linux", home / ".config/codexbar-linux")
            if os.path.lexists(path)]


def _remove(path: Path) -> None:
    if _is_real_dir(path):
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)  # a link goes; what it points to stays


def _app_is_running() -> bool:
    """Versions before the single-instance lock are only visible in the process list."""
    listing = subprocess.run(
        ["ps", "-u", str(os.getuid()), "-o", "pid=,comm=,args="], capture_output=True, text=True, check=True
    )
    for line in listing.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid != str(os.getpid()) and command.lstrip().startswith("python") and "-m codexbar_linux" in command:
            return True
    return False


def uninstall(purge: bool = False, dry_run: bool = False, assume_yes: bool = False) -> int:
    home = Path.home()
    remove, keep = installed_paths(home)
    if purge:
        remove = [path for path in remove if home / ".local/share/codexbar-linux" not in path.parents]
        remove += data_paths(home)
        keep = [path for path in keep if home / ".local/share/codexbar-linux" not in path.parents]
    if not remove:
        print("QuotaLantern is not installed for this user.")
        return 0
    print("Would remove:" if dry_run else "To remove:")
    for path in remove:
        print(" ", path)
    for path in keep:
        print("  left alone, not created by the installer:", path)
    if purge:
        print("This includes settings, usage history, saved keys and cookies, and the sign-ins of extra")
        print("accounts kept by QuotaLantern. Your main Codex, Claude and other CLI sign-ins are not touched.")
    if dry_run:
        return 0

    with instance_lock() as lock:
        if lock is None or _app_is_running():
            print("QuotaLantern is running. Quit it from the tray menu, then try again.", file=sys.stderr)
            return 1
        if purge and not assume_yes:
            try:
                answer = input("Delete all of this for good? Type yes to continue: ")
            except EOFError:
                answer = ""
            if answer.strip().lower() != "yes":
                print("Nothing was removed.")
                return 1
        failed = False
        try:
            if purge and orla_export.status()["enabled"]:
                orla_export.command("disable")
            else:
                orla_export.remove_export(orla_export.Paths.system())
        except (orla_export.ExportError, OSError) as exc:
            failed = True
            print(f"The Orla export could not be removed: {exc}", file=sys.stderr)
        # Taking the lock may have created the data folder again.
        for path in remove + (data_paths(home) if purge else []):
            try:
                if path.is_symlink() and path.is_dir():
                    print(f"{path} is a link; the files in {path.resolve()} were left there.")
                _remove(path)
            except OSError as exc:
                failed = True
                print(f"Could not remove {path}: {exc.strerror or exc}", file=sys.stderr)
        for folder in ("releases", "migration-backups"):
            try:
                (home / ".local/share/codexbar-linux" / folder).rmdir()
            except OSError:
                pass  # absent, or it still holds something that is not ours
    if failed:
        return 1
    print("QuotaLantern was removed.")
    if not purge:
        for path in data_paths(home):
            print("Kept your data in", path)
    return 0
