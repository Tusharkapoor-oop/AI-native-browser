from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Import the package from this repository's own ``src`` directory first, so a
# green suite always exercises the code in this checkout and never a stale
# installed copy.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_CANONICAL_SRC = _REPO_ROOT / "src"

_s = str(_CANONICAL_SRC)
while _s in sys.path:
    sys.path.remove(_s)
sys.path.insert(0, _s)


# --- tempdir fix (Phase 0) ---------------------------------------------------
# Python 3.14 on this box cannot use the default temp locations:
#   * every candidate (AppData\Local\Temp, C:\Windows\Temp, ...) raises
#     FileNotFoundError from tempfile._get_default_tempdir(), and
#   * the sandboxed interpreter token cannot mkdir under AppData\Local\Temp\opencode
#     (PermissionError WinError 5).
# pytest_asyncio then crashes while setting up fixtures, which made ~300 tests
# look like failures. Point tempfile at a repo-local directory that the
# interpreter can actually write, before pytest's tmp_path factory uses it.
def _usable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, delete=True):
            pass
        return True
    except OSError:
        return False


def _install_tempdir() -> Path | None:
    candidates = [
        Path(os.environ["WEBLENS_TEST_TMP"]) if os.environ.get("WEBLENS_TEST_TMP") else None,
        _REPO_ROOT / ".pytest_tmp",
        _REPO_ROOT,
    ]
    for candidate in candidates:
        if candidate is not None and _usable(candidate):
            tempfile.tempdir = str(candidate)
            os.environ["TMPDIR"] = str(candidate)
            os.environ["TEMP"] = str(candidate)
            os.environ["TMP"] = str(candidate)
            return candidate
    return None


_INSTALLED_TMP = _install_tempdir()

import pytest  # noqa: E402 - tempdir must be configured before pytest imports weblens

from weblens.cache import Cache  # noqa: E402
from weblens.config import Settings  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    return Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        allow_browser=False,
        search_providers="ddg",
    )


@pytest.fixture
def cache(settings):
    c = Cache(settings)
    yield c
    c.close()
