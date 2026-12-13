"""Absolutna pot do dpkg-query (ne iscemo po PATH, Suricode)."""
import os
import shutil

POTI = ("/usr/bin/dpkg-query", "/bin/dpkg-query")
#: Pot na gostitelju za flatpak-spawn --host (tam je ne moremo preveriti).
GOSTITELJ = POTI[0]
#: V Flatpaku orodja ni v peskovniku: ovoj v /app/host-bin (packaging/flatpak_host_wrappers.sh) ga zazene na gostitelju.
OVOJ_FLATPAK = "/app/host-bin/dpkg-query"


def dpkg_query():
    """Pot do dpkg-query ali None (ne Debian)."""
    if os.environ.get("FLATPAK_ID"):
        return OVOJ_FLATPAK if os.path.exists(OVOJ_FLATPAK) else shutil.which("dpkg-query")
    return next((p for p in POTI if os.path.exists(p)), None)
