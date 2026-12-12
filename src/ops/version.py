"""Installed build information, without network checks or runtime secrets."""

import os
import re

from ops import __version__


def build_info() -> dict[str, str]:
    revision = os.environ.get("OPS_BUILD_REVISION", "unknown")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", revision):
        revision = "unknown"
    return {"version": __version__, "revision": revision}
