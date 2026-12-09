"""Copy the image files that are no longer tracked in git to a folder outside the repo, and back.

    python tools/preserve_assets.py backup  <dir>   # repo -> <dir>
    python tools/preserve_assets.py restore <dir>   # <dir> -> repo

Covers every image under tests/fixtures, ksbot/templates, templates/ and private/ (git-ignored, so a pull does
not touch it, but it is cheap to keep in the backup). It only copies: nothing is ever
deleted, and a file is skipped (and reported) when the destination already has a different, newer copy,
unless --force is given. Use it around the one `git pull` that removes the images from git (the pull
deletes them from the working folder): back up before, restore after, before restarting the bot.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSET_DIRS = ("tests/fixtures", "ksbot/templates", "templates", "private")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


def find_images(base: Path) -> list[Path]:
    """Image files under the asset folders of `base`, as paths relative to `base`."""
    found: list[Path] = []
    for d in ASSET_DIRS:
        root = base / d
        if root.is_dir():
            found += [p.relative_to(base) for p in root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    return sorted(found)


def _same(a: Path, b: Path) -> bool:
    return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()


def copy_assets(src: Path, dst: Path, force: bool = False) -> tuple[int, int, list[Path]]:
    """Copy images from `src` to `dst`. Returns (copied, identical, skipped-because-destination-is-newer)."""
    copied = identical = 0
    skipped: list[Path] = []
    for rel in find_images(src):
        s, d = src / rel, dst / rel
        if d.exists():
            if _same(s, d):
                identical += 1
                continue
            if not force and d.stat().st_mtime > s.stat().st_mtime:
                skipped.append(rel)
                continue
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        copied += 1
    return copied, identical, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["backup", "restore"])
    ap.add_argument("directory", type=Path, help="a folder outside the repository")
    ap.add_argument("--force", action="store_true", help="overwrite even when the destination copy is newer")
    ap.add_argument("--repo", type=Path, default=ROOT, help="the checkout to use (default: the one this script is in)")
    a = ap.parse_args(argv)
    repo, other = a.repo.resolve(), a.directory.resolve()
    if other == repo or repo in other.parents:
        print("error: the backup folder must be outside the repository", file=sys.stderr)
        return 2
    if a.action == "backup":
        copied, same, skipped = copy_assets(repo, other, a.force)
    else:
        if not other.is_dir():
            print(f"error: {other} does not exist", file=sys.stderr)
            return 2
        copied, same, skipped = copy_assets(other, repo, a.force)
    print(f"{a.action}: {copied} copied, {same} already identical, {len(skipped)} skipped (destination newer)")
    for rel in skipped:
        print(f"  skipped {rel.as_posix()} (use --force to overwrite)")
    return 1 if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
