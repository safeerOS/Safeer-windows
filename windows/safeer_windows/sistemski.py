"""Sistemski programi Windows z absolutno potjo (listni modul brez odvisnosti: uvozijo ga os_backend_win, namizje_datoteke ...).

Pregled Grok 59 G5 in Suricode 14. 12. 2026: CreateProcess z golim imenom (»cmd«, »explorer.exe«) najprej isce v mapi
programa in v trenutni mapi - tja podtaknjen program bi tekel namesto pravega."""
from __future__ import annotations

import ntpath
import os


def _krajevna_absolutna(pot: str) -> bool:
    """»X:\\...«: crka pogona in locilo. Ne »C:« (glede na pogon), ne »\\Windows« (isabs do 3.12), ne UNC."""
    pogon, ostalo = ntpath.splitdrive(pot or "")
    return len(pogon) == 2 and pogon[0].isascii() and pogon[0].isalpha() and pogon[1] == ":" and ostalo[:1] in ("\\", "/")


def _koren() -> str:
    """%SystemRoot% (rezerva %windir%, nato C:\\Windows), samo krajevna absolutna pot."""
    for kandidat in (os.environ.get("SystemRoot"), os.environ.get("windir")):
        if kandidat and _krajevna_absolutna(kandidat):
            return kandidat
    return r"C:\Windows"


def _sistemski(*deli: str) -> str:
    return ntpath.join(_koren(), *deli)


EXPLORER = _sistemski("explorer.exe")
POWERSHELL = _sistemski("System32", "WindowsPowerShell", "v1.0", "powershell.exe")
CMD = _sistemski("System32", "cmd.exe")
RUNDLL32 = _sistemski("System32", "rundll32.exe")
SHUTDOWN = _sistemski("System32", "shutdown.exe")
NETSH = _sistemski("System32", "netsh.exe")
NETSTAT = _sistemski("System32", "netstat.exe")
WHOAMI = _sistemski("System32", "whoami.exe")
