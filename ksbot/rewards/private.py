"""Private (never committed) image assets of the reward finders.

the User's rule: no image files go into the repository for the reward screens. Templates and native
captures live in a private folder instead:

  $KSBOT_PRIVATE_FIXTURES   if set, otherwise  <project root>/private   (gitignored)
      templates/<name>.png  grayscale-matched templates, cut by `tools/cut_templates.py`
      fixtures/<name>.png   native 720x1280 captures that the reward tests read

A finder whose template is absent returns None (so nothing is tapped) and logs that once.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger("ksbot.rewards")
ROOT = Path(__file__).resolve().parent.parent.parent
_missing: set[str] = set()
_cache: dict[str, np.ndarray] = {}


def private_dir() -> Path:
    env = os.environ.get("KSBOT_PRIVATE_FIXTURES")
    return Path(env) if env else ROOT / "private"


def template_path(name: str) -> Path:
    return private_dir() / "templates" / f"{name}.png"


def fixture_path(name: str) -> Path:
    return private_dir() / "fixtures" / f"{name}.png"


def template(name: str) -> np.ndarray | None:
    """The grayscale template, or None (logged once) when it has not been cut on this machine."""
    if name not in _cache:
        img = cv2.imread(str(template_path(name)), cv2.IMREAD_GRAYSCALE)
        if img is None:
            if name not in _missing:
                _missing.add(name)
                log.warning("private template %s not found at %s (finder disabled; run "
                            "tools/cut_templates.py with the private captures)", name,
                            template_path(name))
            return None
        _cache[name] = img
    return _cache[name]
