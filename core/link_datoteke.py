"""Deljene mape Safeer Controla za televizor (Safeer OS) in druge naprave v Safeer Linku.

Uporabnik na racunalniku izbere mape, ki jih sme videti televizor (privzeto nobene). Seznam map
gre prek Safeer Linka (ukaz daljinca `files.list`), same datoteke pa neposredno z racunalnika po
HTTPS: Control ima majhen streznik datotek s samopodpisanim potrdilom, katerega odtis dobi
naprava skupaj z naslovom in enkratnim zetonom v odgovoru na `files.list`. Streznik se zazene
sele ob prvi zahtevi in poslusa na nakljucnih vratih; brez zetona ne vrne nicesar.

Naprava nikoli ne vidi poti na racunalniku: mape in datoteke imajo navidezne oznake
`share:<st. mape>:<relativna pot>` (zamisel iz PoC-ja Safeer OS). Pot se vedno razresi znotraj
izbrane mape (simbolne povezave navzven ne pridejo skozi), skrite datoteke se ne kazejo.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import http.client
import io
import http.server
import json
import mimetypes
import os
import re
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time
import unicodedata
import urllib.parse
from typing import Dict, List, Optional, Tuple

from core import link_tls, link_urejanje

NAJVEC_VNOSOV = 500
NAJVEC_TELESA = 64 * 1024
#: Kaj naprava sme narediti z datoteko racunalnika (POST /d/<id>, telo JSON {"op": ...}).
UKAZI = ("delete", "rename", "move", "rotate")
VELIKOST_KOSA = 256 * 1024
#: Zeton za prenos velja 12 ur od zadnje rabe; nato mora naprava znova po seznam.
ZETON_VELJA_S = 12 * 3600.0
NAJVEC_ZETONOV_NA_NAPRAVO = 8
#: Zgornja meja zivljenja zetona, tudi ce ga naprava ves cas rabi.
NAJDLJE_S = 7 * 24 * 3600.0


def _umaknjena_iz_kroga(id_naprave: str) -> bool:
    try:
        from core import link_krog
        return link_krog.je_umaknjen(id_naprave)
    except Exception:
        return False


def _zeton_zivi(izdan: float, rabljen: float, zdaj: float) -> bool:
    return zdaj - rabljen < ZETON_VELJA_S and zdaj - izdan < NAJDLJE_S
TLS_MAPA = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "safeer-control", "tls")

# Kaj televizor zna predvajati ali pokazati; drugo se kaze kot navadna datoteka.
VRSTE = {
    "video": {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp"},
    "audio": {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".wma"},
    "image": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"},
}


def vrsta_datoteke(ime: str) -> str:
    k = os.path.splitext(ime)[1].lower()
    for vrsta, koncnice in VRSTE.items():
        if k in koncnice:
            return vrsta
    return "file"


def _besede(s: str) -> List[str]:
    """Besede za iskanje: male crke brez sumnikov in locil (»Čudežna_Šola« -> ["cudezna", "sola"])."""
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return [b for b in "".join(c if c.isalnum() else " " for c in s).split() if b]


def _xdg_mape_medijev() -> List[str]:
    """Uporabnikove mape Glasba, Videoposnetki in Prejemi (~/.config/user-dirs.dirs, kot jih ima Mint)."""
    doma = os.path.expanduser("~")
    mape = {"XDG_MUSIC_DIR": "Music", "XDG_VIDEOS_DIR": "Videos", "XDG_DOWNLOAD_DIR": "Downloads"}
    najdene = {}
    try:
        with open(os.path.join(doma, ".config", "user-dirs.dirs"), encoding="utf-8") as d:
            for vrstica in d:
                k, _, v = vrstica.strip().partition("=")
                if k in mape:
                    najdene[k] = v.strip().strip('"').replace("$HOME", doma)
    except OSError:
        pass
    poti = [najdene.get(k) or os.path.join(doma, privzeto) for k, privzeto in mape.items()]
    return [os.path.realpath(p) for p in poti if os.path.isdir(p) and os.path.realpath(p) != doma]


def _ujema(beseda: str, besede: List[str]) -> bool:
    return any(b == beseda or (len(beseda) >= 3 and b.startswith(beseda)) for b in besede)


def _skrita(pot: str) -> bool:
    """Ali pot vodi skozi skrito mapo ali do skrite datoteke (`.ssh`, `.gnupg`, `.mozilla` ...).

    Seznam jih ne kaze; tudi ce naprava ime ugane, jih ne damo: tam so kljuci, gesla in piskotki."""
    return any(del_.startswith(".") for del_ in pot.replace(os.sep, "/").split("/") if del_)


#: Mape pod domaco mapo, kjer so podatki programov (kljuci, zetoni, piskotki - tudi Safeerjevi); kjerkoli v poti.
_APPDATA = frozenset({"appdata", "application data", "local settings"})
#: Sistemske mape (prva komponenta za crko diska ali korenom): niso za uporabnika, so pa obcutljive.
_SISTEMSKE_WIN = frozenset({"windows", "winnt", "program files", "program files (x86)", "programdata",
                            "$recycle.bin", "system volume information", "recovery", "perflogs", "msocache",
                            "config.msi", "$winreagent", "$sysreset", "documents and settings"})
_SISTEMSKE_NIX = frozenset({"proc", "sys", "dev", "run", "etc", "root", "lost+found"})
#: Registrski panji in podobne obcutljive datoteke po imenu (kjerkoli).
_OBCUTLJIVE_DATOTEKE = frozenset({"ntuser.dat", "ntuser.ini", "ntuser.man", "usrclass.dat", "pagefile.sys",
                                  "swapfile.sys", "hiberfil.sys", "bootmgr", "bootnxt"})


def _je_unc(pot: str) -> bool:
    """Omrezna (UNC) ali razsirjena/naprava pot: nikoli krajevni disk, zato je ne damo (zunanji pregled 8.10.2026, F2).

    Pri taki poti (dve locili na zacetku) sistemska mapa ni prva komponenta za crko diska, ampak sele za imenom
    streznika in deljene mape, zato preverjanje po prvi komponenti ne ujame npr. \\host\\C$\\Windows\\System32\\config\\SAM.
    Poleg tega bi os.path.realpath nad UNC potjo segel v omrezje. Zajame tudi oblike \\?\\ in \\.\\.
    """
    return str(pot or "").replace("\\", "/").startswith("//")


def _komponente(pot: str):
    """Komponente poti z malimi crkami, brez crke diska (»c:«), locilo / ali \\ - neodvisno od sistema."""
    deli = [d for d in str(pot).replace("\\", "/").split("/") if d and d not in (".", "..")]
    if deli and len(deli[0]) == 2 and deli[0][1] == ":" and deli[0][0].isalpha():
        deli = deli[1:]        # »C:« iz C:/...
    return [d.strip().lower() for d in deli]


def _obcutljiva(pot: str) -> bool:
    """Ali razresena pot vodi v podatke programov, sistemsko mapo ali obcutljivo datoteko (ne damo je ne pri »ves disk«
    ne v deljeni mapi). Neodvisna od locila, da jo preverimo tudi na Linuxu."""
    if _je_unc(pot):
        return True
    deli = _komponente(pot)
    if not deli:
        return False
    if deli[0] in _SISTEMSKE_WIN or deli[0] in _SISTEMSKE_NIX:
        return True
    if any(d in _APPDATA for d in deli):
        return True
    if deli[-1] in _OBCUTLJIVE_DATOTEKE:
        return True
    return False


#: Datoteke s skrivnostmi, ki jih domaca mapa in ves disk ne dajata napravam (zasebni kljuci SSH, potrdila s kljucem,
#: zbirke gesel) - tudi, ce niso v skriti mapi. Isti seznam kot Safeer-linux core/link_datoteke._skrivnost (a26daa2).
#: Sedmi pregled (naloga 6, Safeer-linux eebfe57): tudi kopije in drugace poimenovani kljuci, zbirke gesel in piskotkov
#: brskalnikov z znanimi imeni (Login Data, Cookies, logins.json, key4.db), izvozi gesel in vsebina
#: (_vsebina_skrivnost).
_SKRIVNOSTI_IMENA = frozenset(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk",
                               "wallet.dat", "credentials", "credentials.json", "client_secret.json", "deploy_key",
                               "netrc", "_netrc", "pgpass", "git-credentials", "login data", "login data for account",
                               "web data", "cookies", "local state", "key3.db", "key4.db", "logins.json",
                               "signons.sqlite", "cookies.sqlite", "cert9.db", "accesskeys.csv", "credentials.csv",
                               "krb5.keytab", "secrets.json", "secrets.yaml", "secrets.yml"))
_SKRIVNOSTI_KONCNICE = frozenset((".pem", ".key", ".p12", ".pfx", ".kdbx", ".kdb", ".jks", ".keystore", ".ppk",
                                  ".gpg", ".pgp", ".asc", ".ovpn", ".kbx", ".keychain", ".keychain-db", ".opvault",
                                  ".1pif", ".psafe3", ".keytab", ".p8", ".pkcs8", ".pkcs12", ".jwk", ".tfstate",
                                  ".tfvars", ".env"))
#: Kljuc SSH s pripono ali kopija (id_rsa.bak, id_ed25519_delo, github_rsa, deploy_ed25519~); javni (.pub) ni skrivnost.
_KLJUC_SSH = re.compile(r"^(?:id_(?:rsa|dsa|ecdsa|ed25519)|.+_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?(?:[._~-].*)?$)")
#: Izvozi gesel (Chrome Passwords.csv, bitwarden_export_*.json, gesla.txt): ime + vrsta besedila ali tabele.
_IZVOZ_GESEL = re.compile(r"password|passwort|mot.de.passe|contrase|geslo|gesla|bitwarden|lastpass|1password|keepass|"
                          r"dashlane|nordpass|enpass")
_KONCNICE_IZVOZA = frozenset((".csv", ".json", ".txt", ".xml", ".xlsx", ".ods", ".tsv"))
#: Zacetek datoteke s skrivnostjo, ne glede na ime (prvih nekaj KB).
_GLAVE_SKRIVNOSTI = (b"PuTTY-User-Key-File", b"\x03\xd9\xa2\x9a", b"openssh-key-v1")
#: FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM: Raziskovalec jih ne kaze (AppData, NTUSER.DAT, stare povezave).
_SKRITA_ATRIBUT = 0x2 | 0x4


def _vsebina_skrivnost(pot: str) -> bool:
    """Ali je datoteka po vsebini skrivnost: zasebni kljuc PEM/OpenSSH/PuTTY, zbirka KeePass, kljuci AWS. Datoteke, ki
    je ni mogoce prebrati, ne damo itak (razresi/prenos pade) - tu ni skrivnost."""
    try:
        if not stat.S_ISREG(os.stat(pot).st_mode):
            return False
        with open(pot, "rb") as f:
            glava = f.read(4096)
    except (OSError, ValueError):
        return False
    if glava.startswith(_GLAVE_SKRIVNOSTI):
        return True
    if b"-----BEGIN" in glava and (b"PRIVATE KEY" in glava or b"PGP PRIVATE KEY BLOCK" in glava):
        return True
    return b"aws_secret_access_key" in glava.lower()


def _skrivnost(pot: str) -> bool:
    """Datoteka s skrivnostjo po imenu (kljuc, potrdilo s kljucem, zbirka gesel, nastavitve VPN s kljucem, izvoz gesel)
    in - kadar je `pot` absolutna pot do datoteke - po vsebini (_vsebina_skrivnost). Kot Safeer-linux eebfe57."""
    pot = str(pot or "")
    ime = os.path.basename(pot).lower()
    koncnica = os.path.splitext(ime)[1]
    if ime in _SKRIVNOSTI_IMENA or koncnica in _SKRIVNOSTI_KONCNICE:
        return True
    if not ime.endswith(".pub") and _KLJUC_SSH.match(ime):
        return True
    if koncnica in _KONCNICE_IZVOZA and _IZVOZ_GESEL.search(ime):
        return True
    if ime.startswith("krb5cc"):
        return True
    return os.path.isabs(pot) and _vsebina_skrivnost(pot)


#: Mape s profili programov brez pike v imenu (gesla, piskotki); Windows: profili programov, kos, zacasne mape
#: namestitve - ne glede na atribut Skrito. Registri uporabnika (NTUSER.DAT) in sistema (Windows/System32/config).
_ZASEBNE_MAPE_DOMA = frozenset(("snap",))
_ZASEBNE_WINDOWS = frozenset(("appdata", "programdata", "$recycle.bin", "system volume information", "config.msi",
                              "$windows.~bt", "$windows.~ws", "$sysreset"))
_ZASEBNA_IMENA_WINDOWS = ("ntuser.dat", "usrclass.dat")
_SISTEMSKE_DATOTEKE_WINDOWS = frozenset(("pagefile.sys", "hiberfil.sys", "swapfile.sys"))


def _zasebna(pot: str) -> bool:
    """Ali absolutna (razresena) pot vodi skozi mapo s profili programov ali zasebni del Windows (Linux eebfe57)."""
    deli = [d.lower() for d in str(pot or "").replace("\\", "/").replace(os.sep, "/").split("/") if d]
    if any(d in _ZASEBNE_WINDOWS for d in deli):
        return True
    if any(deli[i:i + 3] == ["windows", "system32", "config"] for i in range(len(deli))):
        return True
    if deli and (deli[-1] in _SISTEMSKE_DATOTEKE_WINDOWS or deli[-1].startswith(_ZASEBNA_IMENA_WINDOWS)):
        return True
    dom = os.path.realpath(os.path.expanduser("~"))
    if pot != dom and str(pot).startswith(dom + os.sep):
        prvi = os.path.relpath(pot, dom).split(os.sep)[0]
        return prvi.lower() in _ZASEBNE_MAPE_DOMA
    return False


#: Ime domace mape v seznamu za naprave: nevtralno, ne ime mape (to je navadno uporabnisko ime; Linux eebfe57).
IME_DOMA = {"sl": "Domača mapa", "en": "Home", "de": "Persönlicher Ordner", "es": "Carpeta personal",
            "fr": "Dossier personnel", "it": "Cartella home"}


def ime_doma(jezik: Optional[str]) -> str:
    return IME_DOMA.get(str(jezik or "en")[:2].lower(), IME_DOMA["en"])


def _skrita_atribut(pot: str, koren: str = "") -> bool:
    """Windows: pot (ali katera koli mapa med `koren` in njo) ima atribut Skrito ali Sistem. Drugje False."""
    if os.name != "nt":
        return False
    pot = os.path.abspath(pot)
    koren = os.path.abspath(koren) if koren else ""
    while True:
        try:
            if getattr(os.stat(pot, follow_symlinks=False), "st_file_attributes", 0) & _SKRITA_ATRIBUT:
                return True
        except OSError:
            return True                      # ne vemo - ne damo
        starsa = os.path.dirname(pot)
        if not koren or pot == koren or starsa == pot or not pot.startswith(koren + os.sep):
            return False
        pot = starsa


#: Kratko ime 8.3 (APPDAT~1, SKRITA~1.TXT): Windows ga odpre kot dolgo ime.
_KRATKO_IME_83 = re.compile(r"[^.~\\/]{1,6}~[0-9]{1,6}(\.[^.\\/]{1,3})?", re.IGNORECASE)


def _preusmerjeno_ime(rel: str) -> bool:
    """Komponenta oznake, ki jo Windows tiho preslika v drugo ime (pregled Grok W7, 25. 10. 2026): kratko ime 8.3,
    koncna pika ali presledek (»AppData.« odpre AppData), dvopicje (tok ADS ali crka diska). Naprava jih ne
    potrebuje - seznam ji da prava imena -, zato oznako s takim imenom zavrnemo ze pred razresevanjem poti.
    Samo Windows: na Linuxu so »ime.« in »a:b« navadna imena datotek."""
    if os.name != "nt":
        return False
    for d in str(rel or "").replace("\\", "/").split("/"):
        if not d or d in (".", ".."):
            continue
        if ":" in d or d.endswith((".", " ")) or _KRATKO_IME_83.fullmatch(d):
            return True
    return False


class DeljeneMape:
    """Izbrane mape (absolutne poti) in navidezne oznake.

    Poleg izbranih map zna - **samo ce uporabnik to izrecno vklopi** - pokazati tudi cel
    datotecni sistem tega racunalnika (oznake `disk:<absolutna pot>`). Privzeto je izklopljeno:
    televizor brez te izbire vidi natanko tiste mape, ki mu jih je uporabnik dal.
    """

    #: Mape, ki na korenu niso za uporabnika (jedro, naprave, sistem, podatki programov) in jih ne damo.
    SISTEMSKE = _SISTEMSKE_WIN | _SISTEMSKE_NIX | _APPDATA

    def __init__(self, poti: Optional[List[str]] = None, ves_disk: bool = False, dom: bool = False) -> None:
        self.poti: List[str] = []
        self.ves_disk = bool(ves_disk)
        #: Uporabnikove mape za ozji krog (oznake `dom:<rel>`, kot Safeer-linux a26daa2): ena privolitev v Linku
        #: (lastnik 25. 10. 2026 10:49) da napravi v ozjem krogu uporabniski profil (Namizje, Dokumenti, Slike,
        #: Prenosi, Glasba, Videoposnetki ...) - BREZ AppData, map z zacetno piko, datotek in map z atributom Skrito
        #: ali Sistem, datotek s skrivnostmi in povezav (simbolnih, junction) ven iz profila ali v AppData.
        self.dom = bool(dom)
        #: Jezik vmesnika tega racunalnika (ime domace mape v seznamu); nastavi ga Control.
        self.jezik: Optional[str] = None
        self.nastavi(poti or [])

    @staticmethod
    def _domaca() -> str:
        return os.path.realpath(os.path.expanduser("~"))

    def _v_domu(self, pot: str) -> Optional[str]:
        """Razresena pot v domaci mapi, ce jo ozji krog sme videti, sicer None."""
        koren = self._domaca()
        if pot != koren and not pot.startswith(koren + os.sep):
            return None              # .. ali povezava ven iz domace mape
        if pot != koren and (_skrita(os.path.relpath(pot, koren)) or _skrita_atribut(pot, koren)
                             or _skrivnost(pot) or _zasebna(pot)):
            return None
        if _obcutljiva(pot):
            return None              # AppData, sistemska mapa, registrski panj, UNC
        return pot

    def nastavi(self, poti: List[str]) -> None:
        cista: List[str] = []
        for p in poti:
            p = os.path.realpath(os.path.expanduser(str(p)))
            if os.path.isdir(p) and p not in cista:
                cista.append(p)
        self.poti = cista

    def koren(self) -> List[dict]:
        vnosi = [{"id": f"share:{i}:", "name": os.path.basename(p) or p, "type": "folder"}
                 for i, p in enumerate(self.poti)]
        if self.ves_disk:
            dom = os.path.realpath(os.path.expanduser("~"))
            vnosi.append({"id": "disk:" + dom, "name": ime_doma(self.jezik), "type": "folder"})
            if os.name == "nt":
                # Windows nima enega korena: pokažemo vse dejansko priklopljene črke diskov.
                for crka in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    disk = crka + ":\\"
                    if os.path.exists(disk) and os.path.realpath(disk) != dom:
                        vnosi.append({"id": "disk:" + disk, "name": disk, "type": "folder"})
            else:
                vnosi.append({"id": "disk:/", "name": "/", "type": "folder"})
        elif self.dom:
            vnosi.append({"id": "dom:", "name": ime_doma(self.jezik), "type": "folder"})
        return vnosi

    def razresi(self, oznaka: str) -> Optional[Tuple[int, str]]:
        """`share:<i>:<rel>` -> (i, absolutna pot) ali None, ce oznaka ni veljavna ali kaze ven iz mape.

        `disk:<absolutna pot>` -> (-1, pot), a samo kadar je brskanje po celem racunalniku
        vklopljeno; sicer oznaka ne pomeni nicesar.
        """
        oznaka = str(oznaka or "")
        if oznaka.startswith("disk:"):
            if not self.ves_disk:
                return None
            surova = oznaka[len("disk:"):] or "/"
            if _je_unc(surova):
                return None   # UNC/omrezna ali razsirjena pot: ni krajevni disk; realpath UNC bi segel v omrezje
            try:
                pot = os.path.realpath(surova)
            except (OSError, ValueError):
                return None
            if _skrita(pot) or _obcutljiva(pot) or _skrivnost(pot) or _zasebna(pot):
                return None
            return (-1, pot) if os.path.exists(pot) else None
        if oznaka.startswith("dom:"):
            if not self.dom:
                return None
            rel = oznaka[len("dom:"):].replace("\\", "/").lstrip("/")
            if _je_unc(rel) or (len(rel) > 1 and rel[1] == ":") or _preusmerjeno_ime(rel):
                return None          # absolutna pot (C:...), UNC, kratko ime 8.3, »AppData.«, tok ADS
            try:
                pot = os.path.realpath(os.path.join(self._domaca(), rel)) if rel else self._domaca()
            except (OSError, ValueError):
                return None
            pot = self._v_domu(pot)
            return (-2, pot) if pot is not None and os.path.exists(pot) else None
        deli = str(oznaka or "").split(":", 2)
        if len(deli) != 3 or deli[0] != "share":
            return None
        try:
            i = int(deli[1])
            koren = self.poti[i]
        except (ValueError, IndexError):
            return None
        rel = deli[2].replace("\\", "/").lstrip("/")
        if _preusmerjeno_ime(rel):
            return None
        try:
            pot = os.path.realpath(os.path.join(koren, rel)) if rel else koren
        except (OSError, ValueError):
            return None
        if pot != koren and not pot.startswith(koren + os.sep):
            return None
        if pot != koren and _skrita(os.path.relpath(pot, koren)):
            return None
        # Tudi v izbrani deljeni mapi ne damo skrivnosti in profilov programov (kot domaca mapa; Linux eebfe57, U13) -
        # razen ce je uporabnik delil prav tako mapo (koren sam).
        if pot != koren and (_skrivnost(pot) or (_zasebna(pot) and not _zasebna(koren))):
            return None
        if _obcutljiva(pot):
            return None
        return (i, pot) if os.path.exists(pot) else None

    def oznaka_poti(self, pot: str) -> str:
        """Obratno od `razresi`: absolutna pot -> `share:<i>:<rel>` (ali `disk:<pot>`, ce je ves disk vklopljen)."""
        pot = os.path.realpath(pot)
        for i, koren in enumerate(self.poti):
            if pot == koren:
                return f"share:{i}:"
            if pot.startswith(koren + os.sep):
                return f"share:{i}:" + os.path.relpath(pot, koren).replace(os.sep, "/")
        if self.ves_disk:
            return "disk:" + pot
        dom = self._domaca()
        if self.dom and (pot == dom or pot.startswith(dom + os.sep)) and self._v_domu(pot) is not None:
            return "dom:" + ("" if pot == dom else os.path.relpath(pot, dom).replace(os.sep, "/"))
        return ""

    def podnapisi(self, oznaka_videa: str) -> List[dict]:
        """Podnapisi ob videu (ista mapa ali podmapa Subs), vsak s svojo oznako znotraj deljene mape."""
        from core import podnapisi as pn
        r = self.razresi(oznaka_videa)
        if r is None or not os.path.isfile(r[1]):
            return []
        izid = []
        for pot in pn.podnapisi_mape(r[1]):
            oz = self.oznaka_poti(pot)
            if oz and self.razresi(oz) is not None:
                izid.append(pn.opis(r[1], pot, oz))
        return izid

    def dodaj_podnapise(self, vnosi: List[dict]) -> List[dict]:
        """Videom v seznamu pripne `subtitles` (starejše naprave polje preprosto prezrejo)."""
        for v in vnosi:
            if v.get("type") == "video":
                try:
                    p = self.podnapisi(v["id"])
                except OSError:
                    p = []
                if p:
                    v["subtitles"] = p
        return vnosi

    def seznam(self, oznaka: str) -> Optional[List[dict]]:
        if oznaka in ("", "root"):
            return self.koren()
        r = self.razresi(oznaka)
        if r is None:
            return None
        i, pot = r
        if not os.path.isdir(pot):
            return None
        if i == -2:
            return self._seznam_doma(pot)
        if i < 0:
            return self._seznam_diska(pot)
        koren = self.poti[i]
        try:
            imena = sorted(os.listdir(pot), key=lambda s: s.lower())
        except OSError:
            return None
        vnosi: List[dict] = []
        zasebni_koren = _zasebna(koren)
        for ime in imena:
            if ime.startswith(".") or _skrivnost(ime):
                continue
            cela = os.path.join(pot, ime)
            try:
                mapa = os.path.isdir(cela)
                if not mapa and not os.path.isfile(cela):
                    continue
                realna = os.path.realpath(cela)
                if _obcutljiva(realna):
                    continue  # podatki programov, sistemska mapa ali omrezna (UNC) pot
                if _skrivnost(realna) or (_zasebna(realna) and not zasebni_koren):
                    continue  # razresi je tudi ne da
                try:
                    rel = os.path.relpath(realna, koren).replace(os.sep, "/")
                except ValueError:
                    continue  # drug (npr. omrezni) disk - ni znotraj deljene mape
                if rel.startswith(".."):
                    continue  # povezava ven iz deljene mape
                v = {"id": f"share:{i}:{rel}", "name": ime, "type": "folder" if mapa else vrsta_datoteke(ime)}
                if not mapa:
                    st = os.stat(cela)
                    v["size"] = st.st_size
                    v["modified"] = int(st.st_mtime * 1000)     # ms, kot Android (razvrscanje in datum na napravi)
                    v["mime"] = mimetypes.guess_type(ime)[0] or "application/octet-stream"
                vnosi.append(v)
            except OSError:
                continue
        # Mape najprej, potem datoteke; najvec NAJVEC_VNOSOV.
        vnosi.sort(key=lambda v: (v["type"] != "folder", v["name"].lower()))
        return vnosi[:NAJVEC_VNOSOV]

    def isci(self, poizvedba: str, najvec: int = 30, rok_s: float = 3.0, najvec_pregledanih: int = 60000) -> List[dict]:
        """Glasba in videi v deljenih mapah, v katerih poti (mape + ime) so vse besede poizvedbe.

        Enotno iskanje Safeer Media (`files.search`): televizor isce »Pink Floyd Time« in najde
        `Glasba/Pink Floyd/04 - Time.flac`. Samo deljene mape (ne ves disk), brez skritih map in
        povezav ven; omejeno s casom in stevilom pregledanih datotek, da racunalnik ne obremeni.
        Najboljsi najprej: besede v imenu datoteke stejejo vec kot besede v imenih map.
        """
        iscem = [b for b in _besede(str(poizvedba or ""))]
        # Ves racunalnik za TV: poleg deljenih map se uporabnikove mape z mediji (ne cel disk - prepocasno).
        korenine = [(i, k) for i, k in enumerate(self.poti)]
        if self.ves_disk:
            korenine += [(-1, k) for k in _xdg_mape_medijev() if not any(k == p or k.startswith(p + os.sep) for p in self.poti)]
        if not iscem or not korenine:
            return []
        konec = time.monotonic() + rok_s
        pregledanih = 0
        zadetki = []
        for i, koren in korenine:
            for mapa, podmape, datoteke in os.walk(koren, followlinks=False):
                podmape[:] = [d for d in podmape if not d.startswith(".")]
                rel_mapa = os.path.relpath(mapa, koren)
                rel_mapa = "" if rel_mapa == "." else rel_mapa.replace(os.sep, "/")
                besede_mape = _besede(rel_mapa)
                for ime in datoteke:
                    pregledanih += 1
                    if pregledanih > najvec_pregledanih or time.monotonic() > konec:
                        break
                    if ime.startswith("."):
                        continue
                    vrsta = vrsta_datoteke(ime)
                    if vrsta not in ("audio", "video"):
                        continue
                    besede_imena = _besede(os.path.splitext(ime)[0])
                    if not all(_ujema(b, besede_imena) or _ujema(b, besede_mape) for b in iscem):
                        continue
                    cela = os.path.join(mapa, ime)
                    rel = os.path.relpath(os.path.realpath(cela), koren).replace(os.sep, "/")
                    if rel.startswith("..") or _skrita(rel):
                        continue  # simbolna povezava ven iz deljene mape ali v skrito mapo
                    ocena = sum(1.0 if _ujema(b, besede_imena) else 0.8 for b in iscem)
                    try:
                        velikost = os.path.getsize(cela)
                    except OSError:
                        continue
                    zadetki.append((-ocena, ime.lower(), {
                        "id": f"share:{i}:{rel}" if i >= 0 else "disk:" + os.path.realpath(cela), "name": ime, "type": vrsta, "size": velikost,
                        "mime": mimetypes.guess_type(ime)[0] or "application/octet-stream", "path": rel_mapa}))
                else:
                    continue
                break
        zadetki.sort(key=lambda z: (z[0], z[1]))
        return [z[2] for z in zadetki[:najvec]]

    def _seznam_doma(self, pot: str) -> Optional[List[dict]]:
        """Vsebina mape v domaci mapi (oznake `dom:`): brez skritih, brez skrivnosti, brez povezav ven in v AppData."""
        koren = self._domaca()
        try:
            imena = sorted(os.listdir(pot), key=lambda s: s.lower())
        except OSError:
            return None
        vnosi: List[dict] = []
        for ime in imena:
            if ime.startswith(".") or _skrivnost(ime):
                continue
            cela = os.path.join(pot, ime)
            try:
                if _skrita_atribut(cela):
                    continue
                mapa = os.path.isdir(cela)
                if not mapa and not os.path.isfile(cela):
                    continue
                realna = self._v_domu(os.path.realpath(cela))
                if realna is None:
                    continue
                rel = os.path.relpath(realna, koren).replace(os.sep, "/")
                v = {"id": "dom:" + rel, "name": ime, "type": "folder" if mapa else vrsta_datoteke(ime)}
                if not mapa:
                    st = os.stat(cela)
                    v["size"] = st.st_size
                    v["modified"] = int(st.st_mtime * 1000)
                    v["mime"] = mimetypes.guess_type(ime)[0] or "application/octet-stream"
                vnosi.append(v)
            except (OSError, ValueError):
                continue
        vnosi.sort(key=lambda v: (v["type"] != "folder", v["name"].lower()))
        return vnosi[:NAJVEC_VNOSOV]

    def _seznam_diska(self, pot: str) -> Optional[List[dict]]:
        """Vsebina mape kjerkoli na racunalniku (oznake `disk:`). Skrite datoteke ostanejo skrite,
        na korenu pa izpustimo mape jedra in naprav - tam za uporabnika ni nicesar."""
        try:
            imena = sorted(os.listdir(pot), key=lambda s: s.lower())
        except OSError:
            return None
        na_korenu = os.path.realpath(pot) == os.sep
        vnosi: List[dict] = []
        for ime in imena:
            if ime.startswith("."):
                continue
            if na_korenu and ime in self.SISTEMSKE:
                continue
            cela = os.path.join(pot, ime)
            try:
                mapa = os.path.isdir(cela)
                if not mapa and not os.path.isfile(cela):
                    continue
                realna = os.path.realpath(cela)
                if _obcutljiva(realna):
                    continue  # AppData, sistemska mapa ali registrski panj: ne damo je tudi ne na vmesni ravni
                v = {"id": "disk:" + realna, "name": ime,
                     "type": "folder" if mapa else vrsta_datoteke(ime)}
                if not mapa:
                    st = os.stat(cela)
                    v["size"] = st.st_size
                    v["modified"] = int(st.st_mtime * 1000)
                    v["mime"] = mimetypes.guess_type(ime)[0] or "application/octet-stream"
                vnosi.append(v)
            except OSError:
                continue
        vnosi.sort(key=lambda v: (v["type"] != "folder", v["name"].lower()))
        return vnosi[:NAJVEC_VNOSOV]


# ------------------------------------------------------------------ TLS

def zagotovi_potrdilo(mapa: str = TLS_MAPA) -> Tuple[str, str, str]:
    """Samopodpisano potrdilo Controla (kljuc, potrdilo, odtis SHA-256 DER). Ustvari ga ob prvi rabi (core.link_kripto)."""
    os.makedirs(mapa, exist_ok=True)
    try:
        os.chmod(mapa, 0o700)
    except OSError:
        pass
    kljuc, potrdilo = os.path.join(mapa, "kljuc.pem"), os.path.join(mapa, "potrdilo.pem")
    if not (os.path.isfile(kljuc) and os.path.isfile(potrdilo)):
        ime = socket.gethostname().split(".")[0] or "safeer-control"
        from core import link_kripto
        link_kripto.ustvari_kljuc_in_potrdilo(kljuc, potrdilo, ime)
        try:
            os.chmod(kljuc, 0o600)
        except OSError:
            pass
    with open(potrdilo, "rb") as d:
        der = ssl.PEM_cert_to_DER_cert(d.read().decode("ascii"))
    return kljuc, potrdilo, hashlib.sha256(der).hexdigest()


# ------------------------------------------------------------------ streznik

class _Obravnava(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SafeerControl"
    sys_version = ""

    def log_message(self, oblika, *argumenti):  # noqa: D401 - tiho
        return

    def _zeton(self) -> Optional[str]:
        # Samo glava: zeton v naslovu (?t=) bi ostal v dnevnikih, zgodovini in glavi Referer.
        z = self.headers.get("X-Safeer-Token")
        return z.strip() if z else None

    def do_HEAD(self):  # noqa: N802
        self._datoteka(samo_glava=True)

    def do_GET(self):  # noqa: N802
        self._datoteka(samo_glava=False)

    def do_POST(self):  # noqa: N802
        """Urejanje datoteke z naprave: `{"op": "delete"|"rename"|"move"|"rotate", ...}` z istim zetonom kot prenos."""
        streznik: StreznikDatotek = self.server.streznik  # type: ignore[attr-defined]
        u = urllib.parse.urlparse(self.path)
        if not u.path.startswith("/d/"):
            self._napaka(404, "ni take poti")
            return
        if not streznik.zeton_velja(self._zeton()):
            self._napaka(401, "manjka ali napacen zeton")
            return
        try:
            dolzina = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            dolzina = -1
        if dolzina < 0 or dolzina > NAJVEC_TELESA:
            self._napaka(413, "predolgo telo")
            self._zavrzi_telo(dolzina)
            return
        try:
            zahteva = json.loads(self.rfile.read(dolzina).decode("utf-8") or "{}")
            if not isinstance(zahteva, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._napaka(400, "telo ni JSON")
            return
        oznaka = urllib.parse.unquote(u.path[3:])
        koda, odgovor = streznik.uredi(oznaka, zahteva)
        telo = json.dumps(odgovor).encode("utf-8")
        self.send_response(koda)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(telo)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(telo)

    def _zavrzi_telo(self, dolzina: int, najvec: int = 4 * NAJVEC_TELESA, rok_s: float = 1.0) -> None:
        """Po zavrnitvi prevelikega telesa prebere in zavrze, kar odjemalec se posilja - najvec `najvec` bajtov in
        `rok_s` sekund. Brez tega zaprtje povezave med posiljanjem odjemalcu unici odgovor (RST): namesto »413«
        vidi prekinjeno povezavo."""
        ostane = min(max(int(dolzina), 0), najvec)
        konec = time.monotonic() + rok_s
        try:
            while ostane > 0 and time.monotonic() < konec:
                self.connection.settimeout(max(0.05, konec - time.monotonic()))
                kos = self.rfile.read1(min(ostane, 16384)) if hasattr(self.rfile, "read1") else self.rfile.read(min(ostane, 16384))
                if not kos:
                    break
                ostane -= len(kos)
        except (OSError, ValueError):
            pass

    def _napaka(self, koda: int, besedilo: str) -> None:
        telo = json.dumps({"napaka": besedilo}).encode("utf-8")
        self.send_response(koda)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(telo)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(telo)

    def _datoteka(self, samo_glava: bool) -> None:
        streznik: StreznikDatotek = self.server.streznik  # type: ignore[attr-defined]
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/m/"):
            # Torrent, ki ga za napravo (npr. televizor) prenasa in pretaka ta racunalnik.
            posreduj_tok(self, streznik, u.path.split("/")[2] if len(u.path.split("/")) > 2 else "", samo_glava)
            return
        if u.path.startswith("/live/"):
            # Sprotno pretvorjeni tok za napravo, ki izvirnika ne zna predvajati (link_sprotno): zeton kot pri datotekah.
            z = self.headers.get("X-Safeer-Token")
            if not streznik.zeton_velja(z.strip() if z else None):
                self._napaka(401, "manjka ali napacen zeton")
                return
            from core import link_sprotno
            (getattr(streznik, "sprotno", None) or link_sprotno.sprotno()).postrezi(self, u.path[6:].split("/")[0], samo_glava)
            return
        if u.path.startswith("/thumb/"):
            # Slicica slike ali videa (mreza na telefonu, televizorju ali drugem racunalniku): isti zeton in ista
            # pravila kot datoteka - kar naprava sme prenesti, sme videti tudi pomanjsano (kot Linux in Android).
            postrezi_slicico(self, streznik, urllib.parse.unquote(u.path[7:]), samo_glava)
            return
        if not u.path.startswith("/d/"):
            self._napaka(404, "ni take poti")
            return
        postrezi_datoteko(self, streznik, urllib.parse.unquote(u.path[3:]), samo_glava)


def _napaka_http(obravnava, koda: int, besedilo: str) -> None:
    telo = json.dumps({"napaka": besedilo}).encode("utf-8")
    obravnava.send_response(koda)
    obravnava.send_header("Content-Type", "application/json")
    obravnava.send_header("Content-Length", str(len(telo)))
    obravnava.send_header("Connection", "close")
    obravnava.end_headers()
    if getattr(obravnava, "command", "") != "HEAD":
        obravnava.wfile.write(telo)


def postrezi_datoteko(obravnava, streznik: "StreznikDatotek", oznaka: str, samo_glava: bool) -> None:
    """Datoteka deljene mape z zetonom v glavi in podporo za `Range` (previjanje v predvajalniku).

    Isto za lastni streznik datotek (/d/<id>) in za Hub (/cast/d/<id>), prek katerega gre tok tudi
    po Global Linku: rele prinese samo povezavo do vrat Huba."""
    z = obravnava.headers.get("X-Safeer-Token")
    if not streznik.zeton_velja(z.strip() if z else None):
        _napaka_http(obravnava, 401, "manjka ali napacen zeton")
        return
    r = streznik.mape.razresi(oznaka)
    if r is None or not os.path.isfile(r[1]):
        _napaka_http(obravnava, 404, "datoteke ni")
        return
    zeton = z.strip() if z else None
    _poslji_datoteko(obravnava, r[1], samo_glava, se_velja=lambda: streznik.zeton_velja(zeton))


#: Med posiljanjem datoteke ali toka tako pogosto preverimo, ali zeton naprave se velja: odvzem dostopa (umik iz
#: ozjega kroga) konca tudi prenos, ki ze tece - ne sele naslednjo zahtevo (Safeer-linux eebfe57, sedmi pregled U9).
PREVERI_MED_POSILJANJEM_S = 1.0


class _Straza:
    """Med posiljanjem: `se_velja()` najvec enkrat na PREVERI_MED_POSILJANJEM_S."""

    def __init__(self, se_velja) -> None:
        self._se_velja = se_velja
        self._naslednja = time.monotonic() + PREVERI_MED_POSILJANJEM_S

    def velja(self) -> bool:
        if self._se_velja is None or time.monotonic() < self._naslednja:
            return True
        self._naslednja = time.monotonic() + PREVERI_MED_POSILJANJEM_S
        try:
            return bool(self._se_velja())
        except Exception:  # noqa: BLE001 - »ne vem« ni »da«
            return False


def _poslji_datoteko(obravnava, pot: str, samo_glava: bool, se_velja=None) -> None:
    """Datoteka z diska s podporo za `Range` (zeton je ze preverjen). `se_velja()`: ali naprava datoteko se sme dobiti
    (preverba med posiljanjem, _Straza); ko ne vec, se posiljanje prekine in povezava zapre."""
    velikost = os.path.getsize(pot)
    vrsta = mimetypes.guess_type(pot)[0] or "application/octet-stream"
    zacetek, konec = 0, velikost - 1
    obseg = obravnava.headers.get("Range")
    delni = False
    if obseg and obseg.startswith("bytes="):
        try:
            a, b = obseg[6:].split(",", 1)[0].split("-", 1)
            if a == "" and b:
                zacetek = max(0, velikost - int(b))
            else:
                zacetek = int(a)
                if b:
                    konec = min(velikost - 1, int(b))
            delni = True
        except ValueError:
            delni = False
        if delni and (zacetek > konec or zacetek >= velikost):
            obravnava.send_response(416)
            obravnava.send_header("Content-Range", f"bytes */{velikost}")
            obravnava.send_header("Content-Length", "0")
            obravnava.end_headers()
            return
    dolzina = konec - zacetek + 1
    obravnava.send_response(206 if delni else 200)
    obravnava.send_header("Content-Type", vrsta)
    obravnava.send_header("Accept-Ranges", "bytes")
    obravnava.send_header("Content-Length", str(dolzina))
    if delni:
        obravnava.send_header("Content-Range", f"bytes {zacetek}-{konec}/{velikost}")
    obravnava.send_header("Cache-Control", "private, max-age=0")
    obravnava.end_headers()
    if samo_glava:
        return
    straza = _Straza(se_velja)
    try:
        with open(pot, "rb") as d:
            d.seek(zacetek)
            ostane = dolzina
            while ostane > 0:
                if not straza.velja():
                    print("[SafeerDatoteke] prenos prekinjen: naprava nima vec dostopa", flush=True)
                    obravnava.close_connection = True
                    break
                kos = d.read(min(VELIKOST_KOSA, ostane))
                if not kos:
                    break
                obravnava.wfile.write(kos)
                ostane -= len(kos)
    except (BrokenPipeError, ConnectionResetError, ssl.SSLError, socket.timeout):
        # Predvajalnik na napravi med predvajanjem zapira povezave sredi obsega (nov Range): ni napaka,
        # prej je vsaka taka pustila sled v dnevniku (SSLEOFError).
        pass


# ------------------------------------------------------------------ slicice (/thumb/<id>, kot Linux core/link_datoteke)
#: Daljsa stranica slicice (dovolj za ploscico na televizorju), kakovost JPEG in koliko slicic drzimo v pomnilniku.
SLICICA_ROB = 512
SLICICA_KAKOVOST = 85
NAJVEC_SLICIC = 300
#: Najvec hkratnih slicic iz videa (ffmpeg) in iz slik (Pillow razsiri sliko v pomnilnik): mapa s sto zahtevami ne
#: zasede vseh jeder in pomnilnika. Na mesto zahteva caka najvec CAKAJ_NA_SLICICO_S, nato 404 (naprava pokaze ikono).
_SLICICE_VIDEA = threading.BoundedSemaphore(2)
_SLICICE_SLIK = threading.BoundedSemaphore(2)
CAKAJ_NA_SLICICO_S = 30.0
NAJVEC_PIK_SLICICE = 50_000_000
#: Za slike brez pomanjsanega dekodiranja (PNG, WebP, GIF ...) nizja meja (Linux eebfe57, pregled 6 U8).
NAJVEC_PIK_SLICICE_BREZ_DRAFT = 24_000_000
#: Formati, ki jih Pillow za slicico sploh poskusi odpreti - po VSEBINI, ne po koncnici: brez EPS/PS (Ghostscript,
#: CVE-2023-36664, CVE-2024-29510) in redkih dekodirnikov (Linux eebfe57, U4).
FORMATI_SLICIC = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "HEIF", "AVIF")
_slicice: "collections.OrderedDict[tuple, bytes]" = collections.OrderedDict()
_slicice_kljuc = threading.Lock()
#: Datoteke, za katere slicice ni bilo mogoce narediti (pokvarjena, prevelika, ffmpeg obstane): v tej seji je ne
#: poskusamo znova - mreza na napravi sicer ob vsakem ogledu znova caka do 2 x 15 s (pregled 25. 10. 2026, S6).
_brez_slicice: "collections.OrderedDict[tuple, bool]" = collections.OrderedDict()
NAJVEC_BREZ_SLICICE = 2000
#: Rezerva za slike brez Pillow (paket Windows je zgrajen brez PIL): funkcija (pot, rob) -> JPEG ali None. Windows jo
#: nastavi na safeer_windows/slicice_win.slika_qt (Qt QImageReader); na Linuxu je Pillow vedno in rezerva ni potrebna.
REZERVA_SLIKE = None
#: Kako se zazene ffmpeg (Windows: v Job Object, da ob izhodu ne ostane - slicice_win.zazeni_v_poslu); None = run.
ZAZENI_FFMPEG = None


def _slicica_slike(pot: str, rob: int) -> Optional[bytes]:
    try:
        from PIL import Image, ImageOps
    except Exception:  # noqa: BLE001 - brez Pillow: rezerva platforme (Qt) ali slicice ni; naprava si pomaga sama
        if REZERVA_SLIKE is None:
            return None
        if not _SLICICE_SLIK.acquire(timeout=CAKAJ_NA_SLICICO_S):
            return None
        try:
            return REZERVA_SLIKE(pot, rob)
        except Exception:  # noqa: BLE001
            return None
        finally:
            _SLICICE_SLIK.release()
    if not _SLICICE_SLIK.acquire(timeout=CAKAJ_NA_SLICICO_S):
        return None
    try:
        Image.init()
        with Image.open(pot, formats=[f for f in FORMATI_SLICIC if f in Image.OPEN]) as im:
            try:
                im.draft("RGB", (rob * 2, rob * 2))      # JPEG se dekodira ze pomanjsan
            except Exception:  # noqa: BLE001
                pass
            meja = NAJVEC_PIK_SLICICE if im.format == "JPEG" else NAJVEC_PIK_SLICICE_BREZ_DRAFT
            if im.size[0] * im.size[1] > meja:
                return None
            # Najprej pomanjsaj, nato obrni po EXIF: obrat v polni locljivosti bi naredil kopijo velikosti cele slike
            # (pregled N3). Meja je kvadratna, zato vrstni red izida ne spremeni.
            im.thumbnail((rob, rob))
            im = ImageOps.exif_transpose(im)             # pokoncna fotografija ostane pokoncna
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            izhod = io.BytesIO()
            im.save(izhod, "JPEG", quality=SLICICA_KAKOVOST)
            return izhod.getvalue()
    except Exception:  # noqa: BLE001 - pokvarjena ali nepodprta slika: slicice ni
        return None
    finally:
        _SLICICE_SLIK.release()


def _pot_ffmpeg() -> str:
    """ffmpeg na poti ali nas paket na Windows (%LOCALAPPDATA%\\SafeerOS\\ffmpeg, safeer_windows/ffmpeg_win.py)."""
    p = shutil.which("ffmpeg")
    if p:
        return p
    if os.name == "nt":
        nas = os.path.join(os.environ.get("LOCALAPPDATA") or "", "SafeerOS", "ffmpeg", "bin", "ffmpeg.exe")
        if os.path.isfile(nas):
            return nas
    return ""


def _slicica_videa(pot: str, rob: int) -> Optional[bytes]:
    ffmpeg = _pot_ffmpeg()
    if not ffmpeg:
        return None
    if not _SLICICE_VIDEA.acquire(timeout=CAKAJ_NA_SLICICO_S):
        return None
    try:
        for zamik in ("3", "0"):                         # zacetek je pogosto crn; kratek posnetek da prvo sliko
            ukaz = ukaz_slicice_videa(ffmpeg, pot, zamik, rob)
            try:
                if ZAZENI_FFMPEG is not None:
                    koda, izhod = ZAZENI_FFMPEG(ukaz, 15)
                else:
                    r = subprocess.run(ukaz, stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                                       creationflags=0x08000000 if os.name == "nt" else 0)   # CREATE_NO_WINDOW
                    koda, izhod = r.returncode, r.stdout
            except Exception:  # noqa: BLE001
                return None
            if koda == 0 and len(izhod or b"") > 200:
                return izhod
        return None
    finally:
        _SLICICE_VIDEA.release()


def ukaz_slicice_videa(ffmpeg: str, pot: str, zamik: str, rob: int) -> List[str]:
    """Ukaz ffmpeg za eno sliko iz videa. `-protocol_whitelist file`: datoteka, ki je v resnici seznam predvajanja
    (HLS, concat), ne sme racunalnika pripraviti do branja URL-jev; meja velja za obe stranici (pokoncen video ni visji
    od roba) - pregled N4."""
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-protocol_whitelist", "file",
            "-ss", zamik, "-i", pot, "-frames:v", "1",
            "-vf", "scale=%d:%d:force_original_aspect_ratio=decrease" % (rob, rob),
            "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-"]


def naredi_slicico(pot: str, rob: int = SLICICA_ROB) -> Optional[bytes]:
    """Pomanjsan JPEG slike (obrnjen po EXIF) ali slike iz videa; None, ce je ni mogoce narediti. Za isto datoteko
    (pot, cas spremembe, velikost) se naredi enkrat in ostane v pomnilniku (najvec NAJVEC_SLICIC)."""
    try:
        s = os.stat(pot)
    except OSError:
        return None
    kljuc = (pot, int(s.st_mtime), s.st_size, rob)
    with _slicice_kljuc:
        znana = _slicice.get(kljuc)
        if znana is not None:
            _slicice.move_to_end(kljuc)
            return znana
        if kljuc in _brez_slicice:
            return None                                   # v tej seji ze ni uspelo
    vrsta = vrsta_datoteke(pot)
    slicica = _slicica_slike(pot, rob) if vrsta == "image" else _slicica_videa(pot, rob) if vrsta == "video" else None
    with _slicice_kljuc:
        if slicica:
            _slicice[kljuc] = slicica
            while len(_slicice) > NAJVEC_SLICIC:
                _slicice.popitem(last=False)
        elif vrsta in ("image", "video"):
            _brez_slicice[kljuc] = True
            while len(_brez_slicice) > NAJVEC_BREZ_SLICICE:
                _brez_slicice.popitem(last=False)
    return slicica


def postrezi_slicico(obravnava, streznik: "StreznikDatotek", oznaka: str, samo_glava: bool) -> None:
    """Slicica datoteke deljene mape (`/thumb/<id>`) z istim zetonom in istimi pravili kot datoteka. 404, kadar
    datoteke ni ali slicice ni mogoce narediti."""
    z = obravnava.headers.get("X-Safeer-Token")
    if not streznik.zeton_velja(z.strip() if z else None):
        _napaka_http(obravnava, 401, "manjka ali napacen zeton")
        return
    r = streznik.mape.razresi(oznaka)
    if r is None or not os.path.isfile(r[1]):
        _napaka_http(obravnava, 404, "datoteke ni")
        return
    if samo_glava:
        # HEAD: brez izdelave slicice (pregled N7) - samo, ali je datoteka slika ali video.
        obravnava.send_response(200 if vrsta_datoteke(r[1]) in ("image", "video") else 404)
        obravnava.send_header("Content-Type", "image/jpeg")
        obravnava.send_header("Content-Length", "0")
        obravnava.end_headers()
        return
    slicica = naredi_slicico(r[1])
    if not slicica:
        _napaka_http(obravnava, 404, "slicice ni")
        return
    obravnava.send_response(200)
    obravnava.send_header("Content-Type", "image/jpeg")
    obravnava.send_header("Content-Length", str(len(slicica)))
    obravnava.send_header("Cache-Control", "private, max-age=0")
    obravnava.end_headers()
    if samo_glava:
        return
    try:
        obravnava.wfile.write(slicica)
    except (BrokenPipeError, ConnectionResetError, ssl.SSLError, socket.timeout):
        pass


def posreduj_tok(obravnava, streznik: "StreznikDatotek", skrivnost: str, samo_glava: bool) -> None:
    """Tok torrenta, ki ga prenasa racunalnik, za napravo v krogu: zeton v glavi, `Range` gre naprej.

    Naprava (televizor s sibkim pomnilnikom) tako nicesar ne prenasa in ne shranjuje: dobi le
    sproten tok, kot pri spletnem videu. Lokalni tok (127.0.0.1) je dosegljiv samo prek tega
    posrednika in samo s skrivnostjo, ki jo je racunalnik izdal za ta tok."""
    z = obravnava.headers.get("X-Safeer-Token")
    if not streznik.zeton_velja(z.strip() if z else None):
        _napaka_http(obravnava, 401, "manjka ali napacen zeton")
        return
    cilj = streznik.lokalni_tok(skrivnost)
    if cilj is None:
        _napaka_http(obravnava, 404, "toka ni")
        return
    zeton = z.strip() if z else None

    def se_velja() -> bool:
        return streznik.lokalni_tok(skrivnost) is not None and streznik.zeton_velja(zeton)
    if cilj.startswith("file://"):
        # Film je na tem racunalniku ze v celoti (npr. prenesen v Safeer OS): postrezemo ga z diska.
        pot = cilj[len("file://"):]
        if not os.path.isfile(pot):
            _napaka_http(obravnava, 404, "datoteke ni")
            return
        _poslji_datoteko(obravnava, pot, samo_glava, se_velja=se_velja)
        return
    u = urllib.parse.urlparse(cilj)
    glave = {"Range": obravnava.headers["Range"]} if obravnava.headers.get("Range") else {}
    povezava = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port or 80, timeout=120)
    try:
        povezava.request("HEAD" if samo_glava else "GET", u.path, headers=glave)
        r = povezava.getresponse()
        obravnava.send_response(r.status)
        for ime in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.getheader(ime):
                obravnava.send_header(ime, r.getheader(ime))
        obravnava.send_header("Cache-Control", "no-store")
        obravnava.send_header("Connection", "close")
        obravnava.end_headers()
        if samo_glava:
            return
        straza = _Straza(se_velja)
        while True:
            if not straza.velja():
                print("[SafeerDatoteke] tok prekinjen: naprava nima vec dostopa", flush=True)
                obravnava.close_connection = True
                break
            kos = r.read(VELIKOST_KOSA)
            if not kos:
                break
            obravnava.wfile.write(kos)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        povezava.close()


class _Streznik(link_tls.RokovanjeVNiti, http.server.ThreadingHTTPServer):
    daemon_threads = True
    #: Predvajalnik, ki obstane (pavza), ne drzi niti v nedogled.
    rok_po_rokovanju = 120.0
    allow_reuse_address = True


#: Najvec toliko objavljenih tokov hkrati (film in njegovi podnapisi so vsak svoj tok); najstarejsi izpadejo.
NAJVEC_TOKOV = 256
#: Najvec toliko podnapisov ponudimo napravi ob enem filmu.
NAJVEC_PODNAPISOV_TOKA = 12


class StreznikDatotek:
    """HTTPS streznik datotek Controla: zazene se ob prvi rabi, na nakljucnih vratih, samo za naprave z zetonom."""

    def __init__(self, mape: DeljeneMape, tls_mapa: str = TLS_MAPA) -> None:
        self.mape = mape
        self.tls_mapa = tls_mapa
        self.odtis = ""
        self.vrata = 0
        self._zetoni: Dict[str, Tuple[str, float, float]] = {}   # zeton -> (id naprave, izdan, zadnja raba)
        #: Ali je naprava umaknjena iz kroga zaupanja: njeni zetoni takoj prenehajo veljati (ne sele po 12 h).
        self.umaknjena = _umaknjena_iz_kroga
        self._streznik: Optional[_Streznik] = None
        self._nit: Optional[threading.Thread] = None
        self._kljucavnica = threading.Lock()
        #: Torrenti, ki jih racunalnik pretaka napravam: skrivnost -> lokalni naslov toka (127.0.0.1).
        self._tokovi: Dict[str, str] = {}

    def tece(self) -> bool:
        return self._streznik is not None

    def zazeni(self) -> None:
        with self._kljucavnica:
            if self._streznik is not None:
                return
            kljuc, potrdilo, self.odtis = zagotovi_potrdilo(self.tls_mapa)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(potrdilo, kljuc)
            s = _Streznik(("0.0.0.0", 0), _Obravnava)
            s.socket = ctx.wrap_socket(s.socket, server_side=True, do_handshake_on_connect=False)
            s.streznik = self  # type: ignore[attr-defined]
            self.vrata = s.server_address[1]
            self._streznik = s
            self._nit = threading.Thread(target=s.serve_forever, name="safeer-datoteke", daemon=True)
            self._nit.start()

    def ustavi(self) -> None:
        with self._kljucavnica:
            s = self._streznik
            self._streznik = None
        if s is not None:
            try:
                s.shutdown()
                s.server_close()
            except Exception:
                pass
        self._zetoni.clear()
        self._tokovi.clear()
        self.vrata = 0

    def zeton_za(self, id_naprave: str, zdaj: Optional[float] = None) -> str:
        """Zeton naprave za prenos in predvajanje.

        Velja ZETON_VELJA_S od zadnje rabe (tok, ki tece, ga drzi pri zivljenju - album s ponavljanjem ali
        dolga pavza ne padeta), a najvec NAJDLJE_S od izdaje. Naprava, ki znova vpraša za seznam, po polovici
        roka dobi novega; prejsnji velja naprej do svojega roka."""
        zdaj = time.monotonic() if zdaj is None else zdaj
        with self._kljucavnica:
            for z, (n, izdan, rabljen) in list(self._zetoni.items()):
                if not _zeton_zivi(izdan, rabljen, zdaj):
                    self._zetoni.pop(z, None)
                elif n == id_naprave and zdaj - izdan < ZETON_VELJA_S / 2:
                    return z
            z = secrets.token_urlsafe(24)
            self._zetoni[z] = (id_naprave, zdaj, zdaj)
            njeni = [k for k, v in self._zetoni.items() if v[0] == id_naprave]
            while len(njeni) > NAJVEC_ZETONOV_NA_NAPRAVO:
                star = min(njeni, key=lambda k: self._zetoni[k][2])
                njeni.remove(star)
                self._zetoni.pop(star, None)
            return z

    def zeton_velja(self, zeton: Optional[str], zdaj: Optional[float] = None) -> bool:
        # Primerjava v stalnem casu: iz casa odgovora se ne da uganiti, koliko znakov se ujema.
        if not zeton:
            return False
        zdaj = time.monotonic() if zdaj is None else zdaj
        with self._kljucavnica:
            for z, (n, izdan, rabljen) in list(self._zetoni.items()):
                if hmac.compare_digest(zeton.encode(), z.encode()) and _zeton_zivi(izdan, rabljen, zdaj):
                    if self.umaknjena(n):
                        self._zetoni.pop(z, None)
                        return False
                    self._zetoni[z] = (n, izdan, zdaj)
                    return True
        return False

    def preklici(self, id_naprave: str) -> int:
        """Preklice vse zetone naprave (npr. ko ji vzamemo dostop do celega diska). Vrne stevilo."""
        with self._kljucavnica:
            stari = [z for z, v in self._zetoni.items() if v[0] == id_naprave]
            for z in stari:
                self._zetoni.pop(z, None)
        return len(stari)

    def preklici_jedro(self, jedro_naprave: str) -> int:
        """Preklice zetone VSEH oznak naprave s tem jedrom (Safeer OS, Control, brskalnik na njej): odvzem dostopa ali
        umik iz kroga (Linux eebfe57). Prenosi in tokovi, ki tecejo, se koncajo ob naslednji preverbi (_Straza)."""
        if not jedro_naprave:
            return 0
        try:
            from core import link_dostop
            jedro = link_dostop.jedro
        except Exception:  # noqa: BLE001
            return 0
        with self._kljucavnica:
            stari = [z for z, v in self._zetoni.items() if jedro(v[0]) == jedro_naprave]
            for z in stari:
                self._zetoni.pop(z, None)
        return len(stari)

    def dodaj_tok(self, lokalni_url: str) -> str:
        """Lokalni tok (samo 127.0.0.1) objavi za naprave z zetonom; vrne pot `/m/<skrivnost>/<ime>`."""
        u = urllib.parse.urlparse(lokalni_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("samo lokalni tok")
        skrivnost = secrets.token_urlsafe(18)
        with self._kljucavnica:
            self._tokovi[skrivnost] = lokalni_url
            while len(self._tokovi) > NAJVEC_TOKOV:
                self._tokovi.pop(next(iter(self._tokovi)))
        return "/m/%s/%s" % (skrivnost, u.path.rsplit("/", 1)[-1])

    def pozabi_tokove(self) -> None:
        with self._kljucavnica:
            self._tokovi.clear()

    def dodaj_datoteko_toka(self, pot: str) -> str:
        """Ze preneseno datoteko (samo pot, ki jo poda racunalnik sam) objavi kot tok `/m/<skrivnost>/<ime>`."""
        pot = os.path.realpath(pot)
        if not os.path.isfile(pot):
            raise ValueError("ni datoteke")
        skrivnost = secrets.token_urlsafe(18)
        with self._kljucavnica:
            self._tokovi[skrivnost] = "file://" + pot
            while len(self._tokovi) > NAJVEC_TOKOV:
                self._tokovi.pop(next(iter(self._tokovi)))
        return "/m/%s/%s" % (skrivnost, urllib.parse.quote(os.path.basename(pot)))

    def lokalni_tok(self, skrivnost: str) -> Optional[str]:
        with self._kljucavnica:
            for k, v in self._tokovi.items():
                if hmac.compare_digest(k.encode(), str(skrivnost or "").encode()):
                    return v
        return None

    def osnova(self, naslov_racunalnika: str) -> str:
        return f"https://{naslov_racunalnika}:{self.vrata}"

    def uredi(self, oznaka: str, zahteva: dict) -> Tuple[int, dict]:
        """Izvede ukaz nad datoteko; vrne (HTTP koda, odgovor). Napake so kratke kode za napravo."""
        ukaz = str(zahteva.get("op") or "")
        if ukaz not in UKAZI:
            return 400, {"ok": False, "napaka": "neznan_ukaz"}
        r = self.mape.razresi(oznaka)
        if r is None:
            return 404, {"ok": False, "napaka": "ni_datoteke"}
        i, pot = r
        if i >= 0 and pot == self.mape.poti[i]:
            return 403, {"ok": False, "napaka": "ni_dovoljeno"}  # deljene mape same ne brisemo in ne preimenujemo
        dom = os.path.realpath(os.path.expanduser("~"))
        if i < 0 and pot in (os.sep, dom):
            return 403, {"ok": False, "napaka": "ni_dovoljeno"}
        if i < 0 and os.path.isdir(pot) and os.path.dirname(pot) == dom:
            # Mape neposredno v domaci mapi (Dokumenti, Slike, Prenosi ...) so mape uporabnika: naprava jih ne brise,
            # ne preimenuje in ne premika - njihovo vsebino pa ureja (Linux eebfe57, pregled 6 U5).
            return 403, {"ok": False, "napaka": "ni_dovoljeno"}
        try:
            if ukaz == "delete":
                link_urejanje.v_smeti(pot)
                return 200, {"ok": True, "op": ukaz}
            if ukaz == "rename":
                novo_ime = str(zahteva.get("name") or "")
                if _ime_za_zagon(novo_ime):
                    return 403, {"ok": False, "napaka": "nevarna_vrsta"}
                nova = link_urejanje.preimenuj(pot, novo_ime)
            elif ukaz == "move":
                cilj = self.mape.razresi(str(zahteva.get("folder") or ""))
                if cilj is None:
                    return 404, {"ok": False, "napaka": "ni_mape"}
                if os.path.realpath(cilj[1]) == dom or _ime_za_zagon(os.path.basename(pot)):
                    return 403, {"ok": False, "napaka": "ni_dovoljeno"}
                nova = link_urejanje.premakni(pot, cilj[1])
            else:
                if os.path.isdir(pot) or vrsta_datoteke(pot) != "image":
                    return 400, {"ok": False, "napaka": "ni_slike"}
                nacin = link_urejanje.zavrti(pot, int(zahteva.get("degrees") or 0))
                return 200, {"ok": True, "op": ukaz, "id": oznaka, "how": nacin, "size": os.path.getsize(pot)}
        except link_urejanje.NapakaUrejanja as e:
            return 409 if str(e) == "obstaja" else 400, {"ok": False, "napaka": str(e)}
        except (ValueError, TypeError):
            return 400, {"ok": False, "napaka": "napacna_zahteva"}
        return 200, {"ok": True, "op": ukaz, "id": self.mape.oznaka_poti(nova), "name": os.path.basename(nova)}


def _ime_za_zagon(ime: str) -> bool:
    """Ime, ki ga naprava ne sme dati: skrita datoteka ali mapa (.ssh ...) ali ime s skrivnostjo (Linux eebfe57 U5)."""
    ime = os.path.basename(str(ime or "").strip())
    return not ime or ime.startswith(".") or _skrivnost(ime)


class Datoteke:
    """Vse, kar Safeer Control potrebuje za deljenje datotek: izbrane mape, streznik, odgovor na `files.list`."""

    ZMOZNOST = "files"

    def __init__(self, poti: Optional[List[str]] = None, tls_mapa: str = TLS_MAPA,
                 ves_disk: bool = False, dom: bool = False) -> None:
        self.mape = DeljeneMape(poti, ves_disk=ves_disk, dom=dom)
        self.streznik = StreznikDatotek(self.mape, tls_mapa)
        # Klicatelj (Control) ga nastavi, da spremembo map shrani in stran osvezi.
        self.ob_spremembi: Optional[callable] = None
        #: Knjiznica kroga: gledanje() vrne prenose, ki jih je Safeer OS na tem racunalniku zaradi gledanja prenesel
        #: sam (core/knjiznica_kroga.lokalni), odstrani_gledanje(hash) tak prenos odstrani. Nastavi ju Control.
        self.gledanje: Optional[callable] = None
        self.odstrani_gledanje: Optional[callable] = None
        #: »Obdrži« za prenos Safeer OS: obdrzi_gledanje(hash, bool) -> bool (core/knjiznica_kroga.nastavi_obdrzi).
        self.obdrzi_gledanje: Optional[callable] = None

    def poti(self) -> List[str]:
        return list(self.mape.poti)

    def nastavi(self, poti: List[str]) -> None:
        self.mape.nastavi(poti)
        if self.ob_spremembi is not None:
            try:
                self.ob_spremembi(self.poti())
            except Exception:
                pass

    def dodaj(self, pot: str) -> None:
        self.nastavi(self.poti() + [pot])

    def odstrani(self, i: int) -> None:
        p = self.poti()
        if 0 <= i < len(p):
            del p[i]
            self.nastavi(p)

    def odpri(self, oznaka: str) -> bool:
        """Odpre datoteko ali mapo **na racunalniku**, s programom, ki ga ima uporabnik zanjo
        (xdg-open). Dovoljene so samo oznake, ki jih naprava ze sme videti - drugega ne odpremo,
        in nikoli ne izvajamo ukazov, ki bi jih naprava poslala."""
        r = self.mape.razresi(str(oznaka or ""))
        if r is None:
            return False
        pot = r[1]
        if not os.path.exists(pot):
            return False
        odpiralnik = shutil.which("xdg-open") or shutil.which("gio")
        if not odpiralnik:
            return False
        ukaz = [odpiralnik, pot] if odpiralnik.endswith("xdg-open") else [odpiralnik, "open", pot]
        try:
            subprocess.Popen(ukaz, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return True
        except Exception:
            return False

    def nastavi_ves_disk(self, vklopljeno: bool) -> None:
        """Televizor sme (ali ne sme vec) brskati po celem racunalniku. Velja takoj."""
        self.mape.ves_disk = bool(vklopljeno)

    def ustavi(self) -> None:
        self.streznik.ustavi()

    def preklici_napravo(self, jedro_naprave: str) -> int:
        """Napravi je bil dostop vzet (core/link_dostop.ob_odvzemu): zetoni vseh njenih oznak ne veljajo vec, tekoci
        prenosi in tokovi se prekinejo (Linux eebfe57)."""
        n = self.streznik.preklici_jedro(jedro_naprave)
        if n:
            print(f"[SafeerDatoteke] odvzem dostopa: {n} zetonov preklicanih", flush=True)
        return n

    def seznam(self, oznaka: str, id_naprave: str, hub_url: str = "") -> dict:
        """Odgovor na ukaz `files.list` (podatki v `control.result`).

        `items` je seznam vnosov (mape najprej), `folder` oznaka mape, `shared` pove, ali je
        na racunalniku sploh izbrana kaksna mapa; `server` (naslov, odtis, zeton) je tu samo,
        ce je kaj datotek za prenasati - streznik se zazene sele takrat.
        """
        oznaka = str(oznaka or "")
        # Brez izbranih map in brez dovoljenja za cel racunalnik ni kaj pokazati.
        if not self.mape.poti and not self.mape.ves_disk:
            return {"items": [], "folder": "", "shared": False}
        vnosi = self.mape.seznam(oznaka)
        if vnosi is None:
            raise FileNotFoundError("Te mape ni (vec) med deljenimi")
        self.mape.dodaj_podnapise(vnosi)
        # `edit`: naprava sme datoteke te mape brisati (v Smeti), preimenovati, premakniti in vrteti slike (POST /d/<id>).
        o: dict = {"items": vnosi, "folder": oznaka if oznaka != "root" else "", "shared": True, "edit": oznaka not in ("", "root")}
        if any(v.get("type") != "folder" for v in vnosi):
            return _odgovor_z_streznikom(self, o, id_naprave, hub_url)
        return o

    def isci(self, poizvedba: str, id_naprave: str, hub_url: str = "") -> dict:
        """Odgovor na `files.search`: ista oblika kot `files.list` (items, shared, server)."""
        if not self.mape.poti and not self.mape.ves_disk:
            return {"items": [], "shared": False}
        o: dict = {"items": self.mape.isci(poizvedba), "shared": True}
        if o["items"]:
            return _odgovor_z_streznikom(self, o, id_naprave, hub_url)
        return o


    def tok_torrenta(self, uri: str, id_naprave: str, hub_url: str = "", datoteka: Optional[int] = None,
                     torrenti=None, zmogljivost=None, mape_stanja=None, pot_rabe: Optional[str] = None,
                     opis_naprave: Optional[dict] = None) -> dict:
        """`magnet.stream`: racunalnik prenasa torrent in ga pretaka napravi (televizorju), ki tako
        nicesar ne shranjuje. Vrne {server, path, name, file} ali vrze os_torrent.NapakaTorrenta.

        `opis_naprave` (opis_iz_parametrov): naslov in plakat, ki ju pove naprava - za polico »Preneseno« na vseh napravah.

        Izbere zahtevano datoteko ali najvecji video; programov (nevarno) nikoli ne predvaja."""
        from core import os_torrent
        m = os_torrent.razcleni_magnet(uri)
        if m is None:
            raise os_torrent.NapakaTorrenta("ni_magnet")
        # Nadzornik: film, ki je na tem racunalniku ze v celoti prenesen (Safeer OS ali prej za drugo
        # napravo), postrezemo takoj z diska - brez zagona torrenta in brez ponovnega prenosa.
        # Zapis o zadnji rabi (za samodejno ciscenje): v preizkusih z vstavljenimi torrenti samo, ce je pot podana.
        if pot_rabe is None and torrenti is None and mape_stanja is None:
            pot_rabe = privzeta_pot_rabe()
        obstojeca, indeks = ze_preneseno(m["hash"], datoteka, mape_stanja)
        if obstojeca:
            zabelezi_rabo(m["hash"], pot_rabe)
            zabelezi_opis(m["hash"], opis_naprave, id_naprave, pot_rabe)
            _osvezi_rabo_gledanja(m["hash"], pot_rabe)
            self.streznik.zazeni()
            naslov = naslov_do_huba(hub_url) if hub_url else krajevni_naslov()
            return {"server": {"base_url": self.streznik.osnova(naslov), "fp": self.streznik.odtis,
                               "token": self.streznik.zeton_za(id_naprave or "naprava")},
                    "path": self.streznik.dodaj_datoteko_toka(obstojeca), "name": os.path.basename(obstojeca),
                    "file": indeks, "size": os.path.getsize(obstojeca), "local": True,
                    "subs": self._podnapisi_z_diska(obstojeca)}
        if torrenti is None:
            if not os_torrent.program_na_voljo():
                os_torrent.prenesi_program()
            torrenti = torrenti_za_naprave()
        torrenti.zazeni()
        opis = torrenti.preberi(uri)
        videi = [d for d in opis["datoteke"] if d.get("vrsta") == "video"]
        if datoteka is not None:
            izbrana = next((d for d in opis["datoteke"] if d["i"] == int(datoteka) and d.get("vrsta") in ("video", "audio")), None)
        else:
            izbrana = max(videi, key=lambda d: int(d.get("velikost") or 0)) if videi else None
        if izbrana is None:
            raise os_torrent.NapakaTorrenta("ni_predvajljivo")
        # Solidarnost brez preobremenitve: racunalnik pomaga, kolikor zmore - ce je sam zaseden ali nima
        # prostora, to pove in naprava vprasa naslednjega v Linku.
        # Pretakanje torrenta je delo omrezja in diska, ne procesorja: racunalnik ga zmore tudi med prevajanjem
        # (tablica 1. 10. 2026: med gradnjo aplikacije je dobila "preobremenjen" in filma ni bilo).
        # Kar je racunalnik prenesel za naprave in tega 12 ur nihce ni predvajal, odstranimo (lastnik, 3. 10. 2026:
        # "ce uporabnik torrenta ne uporablja vec, ga naprava samodejno odstrani"). Film, ki ga pravkar hocejo, ostane.
        pot_rabe = pot_rabe or _pot_rabe_za(torrenti)
        zabelezi_rabo(m["hash"], pot_rabe)
        zabelezi_opis(m["hash"], opis_naprave, id_naprave, pot_rabe)
        pocisti_neuporabljene(torrenti, pot_rabe)
        mapa_diska = os.path.dirname(getattr(torrenti, "mapa_prenosov", "") or "") or os.path.expanduser("~")
        preveri = zmogljivost or zmogljivost_za_tok
        razlog = preveri(mapa_diska, int(izbrana.get("velikost") or 0))
        if razlog == "ni_prostora":
            # Prostor za nov film naredimo sami: najdlje neuporabljeni prenosi za naprave gredo prvi.
            pocisti_neuporabljene(torrenti, pot_rabe, dovolj=lambda: preveri(mapa_diska, int(izbrana.get("velikost") or 0)) != "ni_prostora",
                                  obdrzi=m["hash"])
            razlog = preveri(mapa_diska, int(izbrana.get("velikost") or 0))
        if razlog:
            raise os_torrent.NapakaTorrenta(razlog)
        tid = torrenti.dodaj(uri, [izbrana["i"]])
        pot = self.streznik.dodaj_tok(torrenti.tok(tid, izbrana["i"]))
        self.streznik.zazeni()
        naslov = naslov_do_huba(hub_url) if hub_url else krajevni_naslov()
        return {"server": {"base_url": self.streznik.osnova(naslov), "fp": self.streznik.odtis,
                           "token": self.streznik.zeton_za(id_naprave or "naprava")},
                "path": pot, "name": os.path.basename(str(izbrana.get("ime") or "")), "file": izbrana["i"],
                "size": int(izbrana.get("velikost") or 0),
                "subs": self._podnapisi_torrenta(torrenti, tid, izbrana["i"]) if izbrana.get("vrsta") == "video" else []}

    def _podnapisi_z_diska(self, pot_videa: str) -> List[dict]:
        """Podnapisi ob filmu, ki je ze na disku (ista mapa ali podmapa Subs): vsak svoj tok, kot film."""
        izid: List[dict] = []
        try:
            from core import podnapisi as pn
            for p in pn.podnapisi_mape(pot_videa)[:NAJVEC_PODNAPISOV_TOKA]:
                izid.append({"path": self.streznik.dodaj_datoteko_toka(p), "name": os.path.basename(p)})
        except Exception:  # noqa: BLE001 - podnapisi niso nujni za predvajanje
            pass
        return izid

    def _podnapisi_torrenta(self, torrenti, tid: int, indeks: int) -> List[dict]:
        """Podnapisi iz istega torrenta kot film (`subs` v odgovoru `magnet.stream`): naprava, ki film samo gleda, jih
        dobi kot tokove z istega streznika. Ime pove jezik (Film.en.srt) - razbere ga naprava."""
        izid: List[dict] = []
        try:
            for j, pot_p in list(torrenti.podnapisi_za(tid, indeks))[:NAJVEC_PODNAPISOV_TOKA]:
                ime = os.path.basename(str(pot_p))
                izid.append({"path": self.streznik.dodaj_tok(torrenti.tok(tid, j)), "name": ime})
        except Exception:  # noqa: BLE001 - podnapisi niso nujni za predvajanje
            pass
        return izid


    def prenosi_za_naprave(self, torrenti=None, pot_rabe: Optional[str] = None, id_naprave: str = "") -> dict:
        """`magnet.list`: kar racunalnik hrani za naprave - knjiznica kroga (polica »Preneseno« na vseh napravah) in
        seznam, s katerega uporabnik prenos odstrani. Kjer je naprava povedala naslov in plakat, ju vrnemo zraven;
        zaseben prenos dobi samo naprava, ki ga je prosila (`id_naprave`)."""
        torrenti = torrenti if torrenti is not None else torrenti_za_naprave()
        pot_opisov = _pot_opisov(pot_rabe or _pot_rabe_za(torrenti))
        opisi = _beri_opise(pot_opisov) if pot_opisov else {}
        zivi = set()
        izid = []
        if not torrenti.tece():
            torrenti.seznam()   # zazene rqbit, ce ima shranjeno stanje
        odstranjeni = set(pocisti_neuporabljene(torrenti, pot_rabe))
        for t in torrenti.seznam():
            if str(t.get("hash") or "").lower() in odstranjeni:
                continue
            videi = [d for d in t.get("datoteke") or [] if d.get("vkljucena") and d.get("vrsta") == "video"]
            try:
                magnet = torrenti.magnet(int(t["id"]))
            except Exception:  # noqa: BLE001
                magnet = ""
            vnos = {"id": int(t["id"]), "name": t.get("ime") or "", "size": int(t.get("skupaj") or 0),
                    "done": int(t.get("preneseno") or 0), "finished": bool(t.get("koncano")),
                    "speed_mibs": t.get("hitrost_mibs") or 0, "magnet": magnet,
                    "file": videi[0]["i"] if videi else None}
            hash_ = _hash_torrenta(torrenti, t) if opisi else ""
            opis = opisi.get(hash_) or {}
            zivi.add(hash_)
            # »Obdrži«: prenos ne potece (polje je vedno tu - naprava po njem ve, da racunalnik zna `magnet.keep`).
            vnos["keep"] = bool(opis.get("keep"))
            if opis.get("private"):
                if not id_naprave or id_naprave not in (opis.get("narocniki") or []):
                    continue                    # zasebno: samo napravi, ki je prenos prosila
                vnos["private"] = True
            elif opis.get("title"):
                vnos.update({k: opis[k] for k in ("title", "poster", "kind", "ref") if opis.get(k)})
            izid.append(vnos)
        # Kar je Safeer OS na tem racunalniku zaradi gledanja prenesel sam in je ze v celoti na disku: ena naprava
        # hrani, vse predvajajo. Zasebnih in tistih brez naslova tu ni (core/knjiznica_kroga.lokalni).
        if self.gledanje is not None:
            try:
                for v in self.gledanje():
                    if not v.get("finished") or v.get("hash") in zivi:
                        continue
                    vnos = {"id": oznaka_gledanja(v["hash"]), "name": v.get("name") or "", "size": int(v.get("size") or 0),
                            "done": int(v.get("size") or 0), "finished": True, "speed_mibs": 0, "magnet": v.get("magnet") or "",
                            "file": v.get("file")}
                    if self.obdrzi_gledanje is not None:
                        vnos["keep"] = bool(v.get("keep"))
                    vnos.update({k: v[k] for k in ("title", "poster", "kind", "ref") if v.get(k)})
                    izid.append(vnos)
            except Exception:  # noqa: BLE001 - polica Controla ne sme pasti zaradi zapisov Safeer OS
                pass
        # Opisi prenosov, ki jih ni vec (odstranjeni rocno ali s ciscenjem), ne ostajajo.
        odvec = [h for h in opisi if h not in zivi]
        if odvec and pot_opisov:
            with _RABA_ZAKLEP:
                sveze = _beri_opise(pot_opisov)
                for h in odvec:
                    sveze.pop(h, None)
                _pisi_rabo(pot_opisov, sveze)
        return {"items": izid}

    def odstrani_prenos(self, tid: int, torrenti=None) -> bool:
        """`magnet.remove`: torrent in njegove prenesene datoteke z racunalnika (samo iz mape prenosov za naprave).
        Negativna oznaka: prenos, ki ga je Safeer OS zaradi gledanja prenesel sam ([oznaka_gledanja])."""
        if int(tid) < 0:
            if self.gledanje is None or self.odstrani_gledanje is None:
                return False
            hash_ = next((str(v.get("hash") or "") for v in self.gledanje() if oznaka_gledanja(str(v.get("hash") or "")) == int(tid)), "")
            if not hash_:
                return False
            self.streznik.pozabi_tokove()
            return bool(self.odstrani_gledanje(hash_))
        torrenti = torrenti if torrenti is not None else torrenti_za_naprave()
        if not torrenti.tece():
            torrenti.seznam()   # zazene rqbit, ce ima shranjeno stanje
        self.streznik.pozabi_tokove()
        return torrenti.odstrani(int(tid), z_datotekami=True)

    def obdrzi_prenos(self, tid: int, obdrzi: bool, torrenti=None, pot_rabe: Optional[str] = None,
                      id_naprave: str = "") -> bool:
        """`magnet.keep`: prenos, ki ga uporabnik hoce obdrzati, ne potece po 12 urah in ne gre ob pomanjkanju prostora
        (odstrani ga samo uporabnik). Zasebnega sme oznaciti le naprava, ki ga je prosila."""
        if int(tid) < 0:
            if self.gledanje is None or self.obdrzi_gledanje is None:
                return False
            hash_ = next((str(v.get("hash") or "") for v in self.gledanje() if oznaka_gledanja(str(v.get("hash") or "")) == int(tid)), "")
            return bool(hash_ and self.obdrzi_gledanje(hash_, bool(obdrzi)))
        torrenti = torrenti if torrenti is not None else torrenti_za_naprave()
        if not torrenti.tece():
            torrenti.seznam()   # zazene rqbit, ce ima shranjeno stanje
        t = next((x for x in torrenti.seznam() if int(x.get("id", -1)) == int(tid)), None)
        hash_ = _hash_torrenta(torrenti, t) if t is not None else ""
        pot_opisov = _pot_opisov(pot_rabe or _pot_rabe_za(torrenti))
        if not hash_ or not pot_opisov or t.get("lastna"):
            return False
        opis = _beri_opise(pot_opisov).get(hash_) or {}
        if opis.get("private") and (not id_naprave or id_naprave not in (opis.get("narocniki") or [])):
            return False
        return nastavi_obdrzi(pot_opisov, hash_, bool(obdrzi))


def _odgovor_z_streznikom(datoteke: "Datoteke", o: dict, id_naprave: str, hub_url: str) -> dict:
    datoteke.streznik.zazeni()
    naslov = naslov_do_huba(hub_url) if hub_url else krajevni_naslov()
    o["server"] = {"base_url": datoteke.streznik.osnova(naslov), "fp": datoteke.streznik.odtis,
                   "token": datoteke.streznik.zeton_za(id_naprave or "naprava")}
    return o


def obdrzani(pot_opisov: str) -> set:
    """Hashi prenosov, ki jih je uporabnik oznacil z »Obdrži« (zapis opisov ob zapisu rabe)."""
    return {h for h, o in _beri_opise(pot_opisov).items() if o.get("keep")} if pot_opisov else set()


def nastavi_obdrzi(pot_opisov: str, hash_: str, obdrzi: bool) -> bool:
    """Oznaci (ali odznaci) prenos kot obdrzan. Opis prenosa (naslov, zasebnost, narocniki) ostane, kot je."""
    hash_ = str(hash_ or "").lower()
    if not pot_opisov or not re.fullmatch(r"[0-9a-f]{40}", hash_):
        return False
    with _RABA_ZAKLEP:
        opisi = _beri_opise(pot_opisov)
        vnos = dict(opisi.get(hash_) or {})
        if obdrzi:
            vnos["keep"] = True
        else:
            vnos.pop("keep", None)
        if vnos:
            opisi[hash_] = vnos
        else:
            opisi.pop(hash_, None)
        _pisi_rabo(pot_opisov, opisi)
    return True


def oznaka_gledanja(hash_: str) -> int:
    """Oznaka prenosa Safeer OS v `magnet.list`: negativna (motor za naprave ima oznake od 0 navzgor), ista ob vsakem klicu."""
    try:
        return -1 - int(str(hash_)[:7], 16)
    except ValueError:
        return -1


def _osvezi_rabo_gledanja(hash_: str, pot_rabe_naprave: Optional[str]) -> None:
    """Film, ki ga je prenesel Safeer OS in ga zdaj z diska gleda naprava: rok do samodejne odstranitve tece od tega
    predvajanja (zapis rabe Safeer OS stoji ob zapisu rabe Controla)."""
    if not pot_rabe_naprave:
        return
    pot = os.path.join(os.path.dirname(pot_rabe_naprave), "raba-gledanje.json")
    with _RABA_ZAKLEP:
        raba = _beri_rabo(pot)
        if str(hash_).lower() in raba:
            raba[str(hash_).lower()] = float(time.time())
            _pisi_rabo(pot, raba)


def _bdekodiraj(b: bytes, i: int = 0):
    """Najmanjsi bencode bralnik (za .torrent iz stanja rqbit). Vrne (vrednost, naslednji indeks)."""
    c = b[i:i + 1]
    if c == b"i":
        k = b.index(b"e", i)
        return int(b[i + 1:k]), k + 1
    if c == b"l":
        i, izid = i + 1, []
        while b[i:i + 1] != b"e":
            v, i = _bdekodiraj(b, i)
            izid.append(v)
        return izid, i + 1
    if c == b"d":
        i, izid = i + 1, {}
        while b[i:i + 1] != b"e":
            k, i = _bdekodiraj(b, i)
            v, i = _bdekodiraj(b, i)
            izid[k] = v
        return izid, i + 1
    d = b.index(b":", i)
    n = int(b[i:d])
    return b[d + 1:d + 1 + n], d + 1 + n


def ze_preneseno(hash_: str, indeks: Optional[int], mape_stanja=None) -> Tuple[str, int]:
    """Nadzornik: pot do datoteke `indeks` torrenta `hash_`, ce jo je rqbit na tem racunalniku ze v celoti
    prenesel (Safeer OS ali pomoc napravam), sicer "". indeks None = najvecji video. Vrne (pot, indeks). Odloca bitno polje kosov (<hash>.bitv), ne velikost
    datoteke - rqbit datoteko vnaprej razsiri, zato velikost sama ne pove, da je prenos koncan."""
    from core import os_torrent
    if not re.fullmatch(r"[0-9a-fA-F]{40}", hash_ or ""):
        return "", -1
    hash_ = hash_.lower()
    if mape_stanja is None:
        osnova = os.path.dirname(os_torrent.mapa_stanja())
        mape_stanja = [os_torrent.mapa_stanja(), os.path.join(osnova, "stanje-naprave")]
    for mapa in mape_stanja:
        try:
            with open(os.path.join(mapa, "session.json"), encoding="utf-8") as d:
                seja = json.load(d)
            izhod = next((str(t.get("output_folder") or "") for t in (seja.get("torrents") or {}).values()
                          if str(t.get("info_hash") or "").lower() == hash_), "")
            if not izhod:
                continue
            with open(os.path.join(mapa, hash_ + ".torrent"), "rb") as d:
                meta, _ = _bdekodiraj(d.read())
            info = meta[b"info"]
            dolzina_kosa = int(info[b"piece length"])
            if b"files" in info:
                datoteke = [(int(f[b"length"]), [x.decode("utf-8", "replace") for x in f[b"path"]]) for f in info[b"files"]]
            else:
                datoteke = [(int(info[b"length"]), [info[b"name"].decode("utf-8", "replace")])]
            if indeks is None:
                videi = [k for k, (_, deli) in enumerate(datoteke) if os_torrent.vrsta_datoteke(deli[-1]) == "video"]
                if not videi:
                    continue
                izbran = max(videi, key=lambda k: datoteke[k][0])
            else:
                izbran = int(indeks)
            if not 0 <= izbran < len(datoteke):
                continue
            zacetek = sum(d for d, _ in datoteke[:izbran])
            dolzina, deli = datoteke[izbran]
            if dolzina <= 0 or any(x in ("", ".", "..") or "/" in x or "\\" in x for x in deli):
                continue
            with open(os.path.join(mapa, hash_ + ".bitv"), "rb") as d:
                biti = d.read()
            prvi, zadnji = zacetek // dolzina_kosa, (zacetek + dolzina - 1) // dolzina_kosa
            if zadnji // 8 >= len(biti) or not all(biti[k // 8] & (0x80 >> (k % 8)) for k in range(prvi, zadnji + 1)):
                continue
            pot = os.path.join(izhod, *deli)
            if os.path.isfile(pot) and os.path.getsize(pot) == dolzina:
                return pot, izbran
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            continue
    return "", -1


#: Meje, nad katerimi racunalnik ne prevzame novega dela za druge naprave (ostane odziven za uporabnika).
NAJVEC_OBREMENITVE_NA_JEDRO = 0.85
NAJMANJ_PROSTEGA_RAM = 512 * 1024 * 1024
REZERVA_DISKA = 2 * 1024 * 1024 * 1024


def prosti_pomnilnik() -> int:
    """Prosti pomnilnik v bajtih ali -1, ce ga sistem ne pove (Linux: MemAvailable, Windows: GlobalMemoryStatusEx)."""
    if os.name == "nt":
        try:
            import ctypes

            class _Stanje(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            stanje = _Stanje()
            stanje.dwLength = ctypes.sizeof(stanje)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stanje)):
                return int(stanje.ullAvailPhys)
        except Exception:  # noqa: BLE001 - brez podatka raje pomagamo, kot zavrnemo
            pass
        return -1
    try:
        with open("/proc/meminfo", encoding="utf-8") as d:
            for v in d:
                if v.startswith("MemAvailable:"):
                    return int(v.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return -1


def prosta_zmogljivost(mapa: str, potrebno: int, procesor: bool = True) -> str:
    """"" ce racunalnik delo zmore brez preobremenitve, sicer kratek razlog (preobremenjen, malo_pomnilnika,
    ni_prostora). Disk: velikost datoteke + rezerva, da uporabniku nikoli ne zapolnimo diska.
    `procesor=False` preskoci obremenitev procesorja (delo, ki ga ne potrebuje: pretakanje torrenta)."""
    try:
        jedra = os.cpu_count() or 1
        if procesor and os.getloadavg()[0] / jedra > NAJVEC_OBREMENITVE_NA_JEDRO:
            return "preobremenjen"
    except (OSError, AttributeError):
        pass
    pomnilnik = prosti_pomnilnik()
    if 0 <= pomnilnik < NAJMANJ_PROSTEGA_RAM:
        return "malo_pomnilnika"
    try:
        os.makedirs(mapa, exist_ok=True)
        # shutil.disk_usage dela na Linuxu in na Windows (os.statvfs na Windows ne obstaja - brez tega bi
        # racunalnik z Windows sprejel film, ki nanj ne gre, in zapolnil disk).
        if shutil.disk_usage(mapa).free < potrebno + REZERVA_DISKA:
            return "ni_prostora"
    except OSError:
        pass
    return ""


def zmogljivost_za_tok(mapa: str, potrebno: int) -> str:
    """Zmogljivost za pretakanje torrenta napravi: samo pomnilnik in disk, procesor ni pogoj."""
    return prosta_zmogljivost(mapa, potrebno, procesor=False)


# Samodejno ciscenje prenosov za naprave: po toliko casu brez predvajanja torrent in njegove datoteke izginejo
# (lastnik 25. 10. 2026: 12 ur po zadnjem predvajanju na vseh napravah - prej 48 ur).
RABA_VELJA_S = 12 * 3600
# Ob pomanjkanju prostora odstranimo tudi mlajse, a ne tistih, ki jih je kdo predvajal v zadnjih urah (film se tece).
RABA_V_TEKU_S = 6 * 3600
_RABA_ZAKLEP = threading.Lock()


def privzeta_pot_rabe() -> str:
    from core import os_torrent
    return os.path.join(os.path.dirname(os_torrent.mapa_stanja()), "raba-naprave.json")


def _pot_rabe_za(torrenti) -> str:
    """Zapis o rabi stoji ob mapi stanja torrentov za naprave; brez nje (preizkus z nadomestkom) ga ni."""
    stanje = str(getattr(torrenti, "mapa_stanja", "") or "")
    return os.path.join(os.path.dirname(stanje), "raba-naprave.json") if stanje else ""


def _beri_rabo(pot: str) -> dict:
    try:
        with open(pot, encoding="utf-8") as d:
            raba = json.load(d)
        return {str(k).lower(): float(v) for k, v in raba.items()} if isinstance(raba, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _pisi_rabo(pot: str, raba: dict) -> None:
    try:
        os.makedirs(os.path.dirname(pot), exist_ok=True)
        zacasna = pot + ".tmp"
        with open(zacasna, "w", encoding="utf-8") as d:
            json.dump(raba, d)
        os.replace(zacasna, pot)
    except OSError:
        pass


def zabelezi_rabo(hash_: str, pot: Optional[str] = None, zdaj: Optional[float] = None) -> None:
    """Naprava je torrent pravkar zahtevala (magnet.stream): od zdaj tece rok do samodejne odstranitve."""
    if not pot or not re.fullmatch(r"[0-9a-fA-F]{40}", hash_ or ""):
        return
    with _RABA_ZAKLEP:
        raba = _beri_rabo(pot)
        raba[hash_.lower()] = float(time.time() if zdaj is None else zdaj)
        _pisi_rabo(pot, raba)


def _hash_torrenta(torrenti, t: dict) -> str:
    h = str(t.get("hash") or "").lower()
    if re.fullmatch(r"[0-9a-f]{40}", h):
        return h
    try:
        m = re.search(r"btih:([0-9a-fA-F]{40})", torrenti.magnet(int(t["id"])) or "")
    except Exception:  # noqa: BLE001
        m = None
    return m.group(1).lower() if m else ""


def v_seji_motorja(torrenti, hash_: str) -> bool:
    """Ali ima motor torrent v svojem shranjenem stanju (session.json), tudi ce ga (se) ne nasteje: takoj po zagonu
    motor stanje se bere (pocasen disk). Dokler je torrent v seji, njegovega zapisa ne zavrzemo."""
    mapa = str(getattr(torrenti, "mapa_stanja", "") or "")
    if not mapa or not hash_:
        return False
    try:
        with open(os.path.join(mapa, "session.json"), encoding="utf-8") as d:
            seja = json.load(d)
        return any(str(t.get("info_hash") or "").lower() == str(hash_).lower() for t in (seja.get("torrents") or {}).values())
    except (OSError, ValueError, AttributeError):
        return False


def pocisti_neuporabljene(torrenti, pot: Optional[str] = None, zdaj: Optional[float] = None,
                          dovolj=None, obdrzi: str = "") -> List[str]:
    """Odstrani prenose za naprave (torrent in datoteke), ki jih [RABA_VELJA_S] nihce ni predvajal. Vrne njihove hashe.

    `dovolj` (klic brez argumentov -> bool): prostora zmanjkuje - dokler ne vrne True, gredo tudi mlajsi prenosi,
    najdlje neuporabljeni prvi, a ne tisti, ki jih je kdo predvajal v zadnjih [RABA_V_TEKU_S], in ne `obdrzi`.
    Torrent, ki ga se ne poznamo (prenesen pred to razlicico), dobi rok od zdaj. Uporabnikovih datotek, ki jih deli
    (`lastna`), se ne dotikamo; rqbita samo zaradi ciscenja ne zaganjamo."""
    pot = pot or _pot_rabe_za(torrenti)
    if not pot:
        return []
    zdaj = float(time.time() if zdaj is None else zdaj)
    try:
        if not torrenti.tece():
            return []
        vsi = torrenti.seznam()
    except Exception:  # noqa: BLE001
        return []
    odstranjeni: List[str] = []
    # Kar je uporabnik oznacil z »Obdrži«, ne potece in ne gre niti ob pomanjkanju prostora.
    drzimo = obdrzani(_pot_opisov(pot))
    with _RABA_ZAKLEP:
        raba = _beri_rabo(pot)
        spremenjeno = False
        znani = []
        zivi_vsi = set()
        for t in vsi:
            h = _hash_torrenta(torrenti, t)
            if not h or t.get("lastna"):
                continue
            if h not in raba:
                raba[h] = zdaj
                spremenjeno = True
            zivi_vsi.add(h)
            if h in drzimo:
                continue
            znani.append((raba[h], h, t))

        def odstrani(h: str, t: dict) -> bool:
            try:
                ok = bool(torrenti.odstrani(int(t["id"]), z_datotekami=True))
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                raba.pop(h, None)
                odstranjeni.append(h)
            return ok

        for cas, h, t in sorted(znani):
            if h != obdrzi.lower() and zdaj - cas > RABA_VELJA_S:
                spremenjeno = odstrani(h, t) or spremenjeno
        if dovolj is not None:
            for cas, h, t in sorted(znani):
                if dovolj():
                    break
                if h in odstranjeni or h == obdrzi.lower() or zdaj - cas < RABA_V_TEKU_S:
                    continue
                spremenjeno = odstrani(h, t) or spremenjeno
        # Zapisi o torrentih, ki jih ni vec (uporabnik jih je odstranil sam), ne ostajajo.
        zivi = zivi_vsi - set(odstranjeni)
        for h in [h for h in raba if h not in zivi and h != obdrzi.lower()]:
            if zdaj - raba[h] > RABA_VELJA_S and not v_seji_motorja(torrenti, h):
                raba.pop(h)
                spremenjeno = True
        if spremenjeno:
            _pisi_rabo(pot, raba)
    return odstranjeni


_CISCENJE_TECE = False


def zazeni_ciscenje(razmik_s: float = 3 * 3600, zamik_s: float = 180) -> None:
    """Control: prenose za naprave pregleda kmalu po zagonu in nato vsake tri ure. Ce je rqbit ugasnjen in ima
    shranjene prenose, ga za pregled prizge in potem spet ugasne (ne ostane v ozadju samo zaradi ciscenja)."""
    global _CISCENJE_TECE
    if _CISCENJE_TECE:
        return
    _CISCENJE_TECE = True

    def zanka() -> None:
        time.sleep(zamik_s)
        while True:
            try:
                t = torrenti_za_naprave()
                tekel = t.tece()
                if not tekel:
                    t.seznam()      # zazene rqbit le, ce ima shranjeno stanje
                odstranjeni = pocisti_neuporabljene(t)
                if odstranjeni:
                    from core import os_stabilnost
                    os_stabilnost.zapisi("safeer-control", f"prenosi za naprave: samodejno odstranjenih {len(odstranjeni)} (12 h brez predvajanja)")
                if not tekel and t.tece():
                    t.ustavi()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(razmik_s)
    threading.Thread(target=zanka, name="safeer-ciscenje-prenosov", daemon=True).start()


_ZA_NAPRAVE = None
_ZA_NAPRAVE_ZAKLEP = threading.Lock()


def torrenti_za_naprave():
    """Lasten rqbit za pomoc napravam: svoja mapa stanja (ne deli in ne ustavlja tistega v Safeer OS)
    in svoja mapa Prejemi/Safeer/Za naprave, da je jasno, kaj je racunalnik prenesel za televizor."""
    global _ZA_NAPRAVE
    from core import os_torrent
    with _ZA_NAPRAVE_ZAKLEP:
        if _ZA_NAPRAVE is None:
            _ZA_NAPRAVE = os_torrent.Torrenti(os.path.join(os_torrent.mapa_prenosov(), "Za naprave"),
                                              os.path.join(os.path.dirname(os_torrent.mapa_stanja()), "stanje-naprave"),
                                              svoj_dht=True)
            # Ob izhodu Controla ustavimo tudi rqbit (sicer ostane do naslednjega zagona, ko ga pocisti _ustavi_sirote).
            import atexit
            atexit.register(_ZA_NAPRAVE.ustavi)
        return _ZA_NAPRAVE


# --- knjiznica kroga: kar je naprava povedala o filmu, ki ga je prosila ------------------------------------------------
#: Najvec toliko naprav si zapomnimo kot narocnike enega prenosa.
NAJVEC_NAROCNIKOV = 16


def opis_iz_parametrov(parametri) -> Optional[dict]:
    """Opis filma iz zahteve `magnet.stream` (title, poster, kind, ref, private) ali None, ce ga naprava ni poslala
    (starejsa razlicica). Zaseben naslov pride brez naslova in plakata: racunalnik ve samo, da ga drugim ne pokaze."""
    if not isinstance(parametri, dict):
        return None
    if parametri.get("private") is True:
        return {"private": True}
    naslov = str(parametri.get("title") or "").strip()[:200]
    if not naslov:
        return None
    plakat = str(parametri.get("poster") or "").strip()[:600]
    vrsta = str(parametri.get("kind") or "")
    return {"title": naslov, "poster": plakat if plakat.startswith("https://") else "",
            "kind": vrsta if vrsta in ("movie", "series") else "", "ref": str(parametri.get("ref") or "")[:400], "private": False}


def _pot_opisov(pot_rabe: Optional[str]) -> str:
    return os.path.join(os.path.dirname(pot_rabe), "opisi-naprave.json") if pot_rabe else ""


def _beri_opise(pot: str) -> dict:
    try:
        with open(pot, encoding="utf-8") as d:
            opisi = json.load(d)
        return {str(k).lower(): v for k, v in opisi.items() if isinstance(v, dict)} if isinstance(opisi, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def zabelezi_opis(hash_: str, opis: Optional[dict], id_naprave: str, pot_rabe: Optional[str]) -> None:
    """Zapomni si, kaj je naprava povedala o prenosu, in kdo ga je prosil. Kar je enkrat zasebno, ostane zasebno."""
    pot = _pot_opisov(pot_rabe)
    if not pot or not opis or not re.fullmatch(r"[0-9a-fA-F]{40}", hash_ or ""):
        return
    with _RABA_ZAKLEP:
        opisi = _beri_opise(pot)
        vnos = dict(opisi.get(hash_.lower()) or {})
        if opis.get("private") or vnos.get("private"):
            vnos = dict({"private": True, "narocniki": vnos.get("narocniki") or []}, **({"keep": True} if vnos.get("keep") else {}))
        else:
            for k in ("title", "poster", "kind", "ref"):
                if opis.get(k):
                    vnos[k] = opis[k]
            vnos["private"] = False
        narocniki = [n for n in (vnos.get("narocniki") or []) if isinstance(n, str) and n != id_naprave]
        if id_naprave:
            narocniki.append(str(id_naprave))
        vnos["narocniki"] = narocniki[-NAJVEC_NAROCNIKOV:]
        opisi[hash_.lower()] = vnos
        _pisi_rabo(pot, opisi)


def krajevni_naslov() -> str:
    """Naslov tega racunalnika v domacem omrezju (tisti, prek katerega pridemo do sredisca)."""
    for cilj in ("192.0.2.1", "10.255.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((cilj, 9))
            naslov = s.getsockname()[0]
            s.close()
            if naslov and not naslov.startswith("127."):
                return naslov
        except OSError:
            continue
    return "127.0.0.1"


def naslov_do_huba(hub_url: str) -> str:
    """Naslov tega racunalnika, kot ga vidi sredisce: vticnica proti hubu pove, kateri vmesnik je pravi."""
    try:
        u = urllib.parse.urlparse(hub_url)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((u.hostname or "127.0.0.1", u.port or 443))
        naslov = s.getsockname()[0]
        s.close()
        if naslov and not naslov.startswith("127."):
            return naslov
    except OSError:
        pass
    return krajevni_naslov()
