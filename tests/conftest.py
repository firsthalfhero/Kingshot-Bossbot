import os
import subprocess
from pathlib import Path

import cv2
import pytest

from ksbot.device import ADB, AdbDevice


def _forbid(*_a, **_k):
    raise AssertionError("real ADB input attempted during tests")


def _guard(real):
    def wrapper(args, *a, **k):
        argv = [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])]
        if "input" in argv and any(x == ADB or x.lower().endswith("adb.exe") for x in argv):
            raise AssertionError(f"real ADB input attempted during tests: {argv}")
        return real(args, *a, **k)
    return wrapper


@pytest.fixture(autouse=True)
def no_real_input(monkeypatch):
    monkeypatch.setattr(AdbDevice, "_send_tap", _forbid)
    monkeypatch.setattr(AdbDevice, "_send_back", _forbid)
    monkeypatch.setattr(AdbDevice, "_send_swipe", _forbid)
    monkeypatch.setattr(subprocess, "run", _guard(subprocess.run))
    monkeypatch.setattr(subprocess, "Popen", _guard(subprocess.Popen))


@pytest.fixture
def fixtures_dir() -> Path:
    return Path(__file__).parent / "fixtures"


# Images (test fixtures and the bot's runtime templates) are never tracked in git: they live in a private
# location outside the repository (see CONTRIBUTING.md). A test that needs one skips when it is absent.
REPO = Path(__file__).resolve().parent.parent
IMAGE_ROOTS = (REPO / "tests" / "fixtures", REPO / "ksbot" / "templates", REPO / "templates", REPO / "private")


def _under_image_roots(path: Path) -> bool:
    return any(root == path or root in path.parents for root in IMAGE_ROOTS)


def missing_fixture_reason(path) -> str:
    try:
        shown = Path(path).resolve().relative_to(REPO).as_posix()
    except ValueError:
        shown = str(path)
    return f"fixture not present: {shown} (fixtures are kept outside the repo, see CONTRIBUTING.md)"


def require_fixtures_flag() -> bool:
    """KSBOT_REQUIRE_FIXTURES=1: a missing fixture or template is a failure, not a skip. Set it on a machine
    that has the images when you change a parser, screen or vision code (CI has no images and skips them)."""
    return os.environ.get("KSBOT_REQUIRE_FIXTURES") == "1"


def skip_or_fail(reason: str) -> None:
    if require_fixtures_flag():
        pytest.fail(reason + " [KSBOT_REQUIRE_FIXTURES=1]", pytrace=False)
    pytest.skip(reason)


def require_fixture(path) -> Path:
    """Skip the calling test, with a clear reason, when a fixture or template image is not on disk
    (a failure when KSBOT_REQUIRE_FIXTURES=1)."""
    path = Path(path)
    if not path.exists():
        skip_or_fail(missing_fixture_reason(path))
    return path


def fixture_glob(directory, pattern: str = "*.png") -> list:
    """The fixture files matching `pattern`. Empty means the images are absent: skip (fail with the flag), so a
    loop over them can never pass vacuously."""
    found = sorted(Path(directory).glob(pattern))
    if not found:
        skip_or_fail(f"no fixtures matching {pattern} in {Path(directory)} (fixtures are kept outside the repo, "
                     "see CONTRIBUTING.md)")
    return found


@pytest.fixture(autouse=True)
def skip_when_image_fixture_absent(monkeypatch):
    """Every test reads fixtures and templates through cv2.imread: make a missing one a skip (a failure with
    KSBOT_REQUIRE_FIXTURES=1), not an error."""
    real = cv2.imread

    def imread(filename, *args, **kwargs):
        p = Path(str(filename))
        if not p.is_absolute():
            p = Path.cwd() / p
        if _under_image_roots(p.resolve()) and not p.exists():
            skip_or_fail(missing_fixture_reason(p))
        return real(filename, *args, **kwargs)

    monkeypatch.setattr(cv2, "imread", imread)


@pytest.fixture(autouse=True)
def isolated_supervisor_log(tmp_path_factory, monkeypatch):
    """Tests that run supervisor.main() must not write to the checkout's logs/supervisor.log, which the watchdog
    reads as evidence. Tests load supervisor.py afresh, so the path is set through the environment."""
    monkeypatch.setenv("KSBOT_SUPERVISOR_LOG", str(tmp_path_factory.mktemp("suplog") / "supervisor.log"))


@pytest.fixture(autouse=True)
def isolated_lock_dir(tmp_path_factory, monkeypatch):
    """Lock files go to a temporary folder, never into the real %LOCALAPPDATA% (or a local.yml override)."""
    from ksbot import lock
    base = tmp_path_factory.mktemp("lockbase")
    monkeypatch.setattr(lock, "base_dir", lambda: base)
