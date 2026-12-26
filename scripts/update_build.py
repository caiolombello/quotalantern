"""Regenerate BUILD.json from the working tree. Run after any code or asset change.

``version`` comes from ``codexbar_linux/__init__.py``. ``content_sha256`` is the
SHA-256 of the compact, key-sorted JSON of ``file_sha256``; the installer uses
its first 12 characters to name the version directory.
"""
from pathlib import Path
import hashlib, json, re, sys

root = Path(__file__).resolve().parent.parent
COVERED = (("codexbar_linux", "*.py"), ("assets", "*.svg"))


def file_hashes(base=root):
    paths = [p for directory, pattern in COVERED for p in (base / directory).rglob(pattern)]
    return {p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def content_hash(hashes):
    return hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_version(base=root):
    text = (base / "codexbar_linux/__init__.py").read_text()
    return re.search(r'^__version__ = "([^"]+)"$', text, re.M).group(1)


def expected(base=root):
    hashes = file_hashes(base)
    return {
        "name": "QuotaLantern",
        "version": source_version(base),
        "content_sha256": content_hash(hashes),
        "scope": "release source; file_sha256 covers codexbar_linux/ and assets/",
        "selected_logo": "A/Facho",
        "file_sha256": hashes,
    }


if __name__ == "__main__":
    build = expected()
    if "--check" in sys.argv[1:]:
        if json.loads((root / "BUILD.json").read_text()) != build:
            sys.exit("BUILD.json is out of date; run: python3 scripts/update_build.py")
    else:
        (root / "BUILD.json").write_text(json.dumps(build, indent=2) + "\n")
    print(build["version"], build["content_sha256"])
