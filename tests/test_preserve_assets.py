import importlib.util
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location("preserve_assets", Path(__file__).parent.parent / "tools" / "preserve_assets.py")
pa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pa)


def make_repo(root: Path) -> Path:
    for rel, data in {"tests/fixtures/a.png": b"A", "tests/fixtures/derived/b.PNG": b"B",
                      "ksbot/templates/t.png": b"T", "templates/startup/s.jpg": b"S", "private/fixtures/p.png": b"P",
                      "tests/fixtures/README.md": b"text", "ksbot/vision.py": b"code"}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def test_find_images_only_images_in_asset_dirs(tmp_path):
    found = [p.as_posix() for p in pa.find_images(make_repo(tmp_path / "repo"))]
    assert found == ["ksbot/templates/t.png", "private/fixtures/p.png", "templates/startup/s.jpg", "tests/fixtures/a.png", "tests/fixtures/derived/b.PNG"]


def test_backup_then_restore_roundtrip_deletes_nothing(tmp_path):
    repo, bak = make_repo(tmp_path / "repo"), tmp_path / "bak"
    assert pa.main(["backup", str(bak), "--repo", str(repo)]) == 0
    assert (bak / "tests/fixtures/derived/b.PNG").read_bytes() == b"B"
    assert not (bak / "tests/fixtures/README.md").exists()
    for p in pa.find_images(repo):  # the pull removes the images from the repo
        (repo / p).unlink()
    assert (repo / "tests/fixtures/README.md").exists()
    assert pa.main(["restore", str(bak), "--repo", str(repo)]) == 0
    assert (repo / "ksbot/templates/t.png").read_bytes() == b"T"
    assert (bak / "ksbot/templates/t.png").exists()  # the backup is untouched


def test_newer_destination_is_not_overwritten_without_force(tmp_path):
    repo, bak = make_repo(tmp_path / "repo"), tmp_path / "bak"
    pa.main(["backup", str(bak), "--repo", str(repo)])
    newer = bak / "tests/fixtures/a.png"
    newer.write_bytes(b"NEWER")
    os.utime(newer, (4_000_000_000, 4_000_000_000))
    assert pa.main(["backup", str(bak), "--repo", str(repo)]) == 1
    assert newer.read_bytes() == b"NEWER"
    assert pa.main(["backup", str(bak), "--repo", str(repo), "--force"]) == 0
    assert newer.read_bytes() == b"A"


def test_refuses_a_folder_inside_the_repo(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert pa.main(["backup", str(repo / "inside"), "--repo", str(repo)]) == 2
