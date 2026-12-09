"""Guard: nothing private and no image may be tracked in git.

Fails when a tracked file is an image, or a tracked text file holds a private IPv4 address, an email address,
or a term from the untracked `private_denylist.txt` (one term per line, case-insensitive; the repo root
holds it on the User's PC only, so no private value is ever written in the repository).
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
IMAGE_RE = re.compile(r"\.(png|jpe?g|gif|bmp|webp)$", re.I)
PRIVATE_IP_RE = re.compile(
    r"(?<![\d.])(10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![\d.])")
ALLOWED_IPS = {"10.255.255.255"}  # status_server.py: unroutable probe address used to find the LAN interface
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
ALLOWED_EMAILS = {"noreply@anthropic.com", "noreply@github.com"}
ALLOWED_EMAIL_DOMAINS = {"users.noreply.github.com", "example.com", "example.org", "example.net", "example.invalid"}


def tracked_files(root: Path) -> list[str]:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    r = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True)
    if r.returncode != 0:
        pytest.skip("not a git repository")
    return [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f]


def load_denylist(root: Path) -> list[str]:
    path = root / "private_denylist.txt"
    if not path.exists():
        return []
    return [ln.strip().lower() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def scan(root: Path, denylist: list[str]) -> list[str]:
    """Problems found in the tracked files under `root`, as short messages that never repeat a private value."""
    problems: list[str] = []
    for name in tracked_files(root):
        if IMAGE_RE.search(name):
            problems.append(f"{name}: image files must not be tracked")
            continue
        path = root / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue  # binary
        text = data.decode("utf-8", "replace")
        low = text.lower()
        for m in PRIVATE_IP_RE.finditer(text):
            if m.group(1) not in ALLOWED_IPS:
                problems.append(f"{name}: private IP address")
        for m in EMAIL_RE.finditer(text):
            if m.group(0).lower() not in ALLOWED_EMAILS and m.group(1).lower() not in ALLOWED_EMAIL_DOMAINS:
                problems.append(f"{name}: email address")
        for i, term in enumerate(denylist, 1):
            if term in low:
                problems.append(f"{name}: private_denylist.txt term #{i}")
    return problems


def test_repo_has_no_private_data_or_images():
    problems = scan(REPO, load_denylist(REPO))
    assert not problems, "private data or images are tracked:\n" + "\n".join(problems)


def _tmp_repo(tmp_path, files: dict[str, bytes]) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def test_guard_catches_planted_violations(tmp_path):
    # Violations are assembled from pieces so this file itself holds no private-looking literal.
    lan, lan2, lan3 = "192.168" + ".1.20", "172.20" + ".0.5", "10" + ".1.2.3"
    mail = "someone" + "@corp.test"
    repo = _tmp_repo(tmp_path, {
        "pic.png": bytes([0x89]) + b"PNG fake",
        "a.md": f"status at http://{lan}:8765/ and {lan2} and {lan3}".encode(),
        "b.md": f"mail {mail} please".encode(),
        "c.md": b"the Secret-Word is here",
        "ok.md": b"127.0.0.1 0.0.0.0 172.32.0.1 noreply@anthropic.com a@users.noreply.github.com x@example.com 1.10.1.2.3",
        "blob.bin": bytes([0, 0]) + b" secret-word",
    })
    problems = scan(repo, ["secret-word"])
    assert "pic.png: image files must not be tracked" in problems
    assert problems.count("a.md: private IP address") == 3
    assert "b.md: email address" in problems
    assert "c.md: private_denylist.txt term #1" in problems
    assert not [p for p in problems if p.startswith(("ok.md", "blob.bin"))]


def test_clean_tmp_repo_passes(tmp_path):
    repo = _tmp_repo(tmp_path, {"a.md": b"nothing private here"})
    assert scan(repo, ["secret-word"]) == []
