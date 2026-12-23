"""The version of Cuvero, shown in the window title and in «О программе»; the build
script puts it into the executable. Two numbers: major.minor."""

from __future__ import annotations

import importlib

__all__ = ["LABEL", "VERSION"]

VERSION = "0.5"


def _flavor() -> str:
    """Marker of a test build; empty for a release build or running from sources."""
    try:
        module = importlib.import_module("_build_flavor")
    except ImportError:
        return ""
    return str(getattr(module, "FLAVOR", ""))


#: How the version is shown to the user (window title and «О программе»).
LABEL = f"{VERSION}-{_flavor()}" if _flavor() else VERSION
