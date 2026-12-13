"""Gesla in zetoni kanalov: samo v sistemski zbirki skrivnosti.

Linux: libsecret (GNOME Keyring / KWallet). Windows: Upravitelj poverilnic (Credential Manager).

Nikoli v nastavitveni datoteki, bazi ali dnevniku. Brez zbirke skrivnosti ostane skrivnost samo v
pomnilniku, dokler Safeer OS tece - ob naslednjem zagonu jo Sporocila vprasajo znova.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Callable, Optional

STORITEV = "safeer-sporocila"
_SHEMA = None


def _secret():
    global _SHEMA
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret  # noqa: WPS433
    if _SHEMA is None:
        _SHEMA = Secret.Schema.new("si.safeer.Sporocila", Secret.SchemaFlags.NONE,
                                   {"application": Secret.SchemaAttributeType.STRING,
                                    "key": Secret.SchemaAttributeType.STRING})
    return Secret


# ------------------------------------------------------------------ Flatpak: Secret Service neposredno prek D-Bus
# libsecret v Flatpaku uporablja svojo zbirko (portal, ~/.var/app) in ne vidi gesel, ki jih je shranil Safeer OS iz
# paketa .deb (izmerjeno na testnem PC: lookup False, neposreden SearchItems pa gesla najde). Flatpak je glavna pot
# distribucije, zato v Flatpaku govorimo s sistemsko zbirko (GNOME Keyring) neposredno: isti vnosi kot libsecret.
_SHEMA_IME = "si.safeer.Sporocila"
_SS = ("org.freedesktop.secrets", "/org/freedesktop/secrets", "org.freedesktop.Secret.Service")


def _v_flatpaku() -> bool:
    import os
    return bool(os.environ.get("FLATPAK_ID")) and os.path.exists("/.flatpak-info")


def _ss():
    """(Gio, GLib, vodilo, seja) ali izjema. Seja »plain«: skrivnost potuje po lokalnem vodilu seje, kot pri libsecret
    brez sifriranja seje; vodilo je dosegljivo samo temu uporabniku."""
    from gi.repository import Gio, GLib  # noqa: WPS433
    vodilo = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    r = vodilo.call_sync(_SS[0], _SS[1], _SS[2], "OpenSession", GLib.Variant("(sv)", ("plain", GLib.Variant("s", ""))),
                         None, Gio.DBusCallFlags.NONE, 5000, None)
    return Gio, GLib, vodilo, r.unpack()[1]


def _ss_atributi(kljuc: str) -> dict:
    return {"application": STORITEV, "key": kljuc, "xdg:schema": _SHEMA_IME}


def _ss_klic(vodilo, Gio, GLib, pot, vmesnik, metoda, argumenti):
    return vodilo.call_sync(_SS[0], pot, vmesnik, metoda, argumenti, None, Gio.DBusCallFlags.NONE, 5000, None).unpack()


def _ss_poisci(kljuc: str):
    Gio, GLib, vodilo, seja = _ss()
    odklenjeni, zaklenjeni = _ss_klic(vodilo, Gio, GLib, _SS[1], _SS[2], "SearchItems",
                                     GLib.Variant("(a{ss})", (_ss_atributi(kljuc),)))
    return Gio, GLib, vodilo, seja, list(odklenjeni), list(zaklenjeni)


def _ss_preberi(kljuc: str) -> Optional[str]:
    Gio, GLib, vodilo, seja, odklenjeni, zaklenjeni = _ss_poisci(kljuc)
    if not odklenjeni and zaklenjeni:
        # Zaklenjena zbirka (samodejna prijava: GNOME Keyring se ob prijavi brez gesla ne odklene - testni PC,
        # 14. 10. 2026). libsecret zunaj Flatpaka ob branju sam vprasa za odklep; tu sprozimo isti sistemski poziv
        # (geslo za prijavo v racunalnik). Odgovor pride pozneje: naslednje branje (sinhronizacija, Poslji) uspe.
        global zbirka_zaklenjena
        zbirka_zaklenjena = True
        _ss_odkleni(vodilo, Gio, GLib, zaklenjeni)
        return None
    zbirka_zaklenjena = False
    if not odklenjeni:
        return None
    skrivnosti_ = _ss_klic(vodilo, Gio, GLib, _SS[1], _SS[2], "GetSecrets", GLib.Variant("(aoo)", (odklenjeni[:1], seja)))[0]
    for _pot, (_seja, _param, vrednost, _vrsta) in skrivnosti_.items():
        return bytes(vrednost).decode("utf-8")
    return None


#: Zadnje branje je naslo samo zaklenjene vnose (sporocilo uporabniku pove, kaj naj naredi).
zbirka_zaklenjena = False
_odklep_zahtevan = 0.0


def _ss_odkleni(vodilo, Gio, GLib, predmeti) -> None:
    """Sistemski poziv za odklep zbirke - najvec enkrat na 10 minut (ce uporabnik poziv zapre, ga ne vsiljujemo)."""
    import time
    global _odklep_zahtevan
    if time.monotonic() - _odklep_zahtevan < 600 and _odklep_zahtevan:
        return
    _odklep_zahtevan = time.monotonic()
    try:
        _odklenjeni, poziv = _ss_klic(vodilo, Gio, GLib, _SS[1], _SS[2], "Unlock", GLib.Variant("(ao)", (list(predmeti),)))
        if poziv and poziv != "/":
            vodilo.call(_SS[0], poziv, "org.freedesktop.Secret.Prompt", "Prompt", GLib.Variant("(s)", ("",)),
                        None, Gio.DBusCallFlags.NONE, -1, None, None, None)
    except Exception:  # noqa: BLE001 - brez poziva ostane rocni vnos gesla
        pass


def _ss_shrani(kljuc: str, vrednost: str) -> bool:
    Gio, GLib, vodilo, seja = _ss()
    zbirka = _ss_klic(vodilo, Gio, GLib, _SS[1], _SS[2], "ReadAlias", GLib.Variant("(s)", ("default",)))[0]
    if not zbirka or zbirka == "/":
        return False
    lastnosti = {"org.freedesktop.Secret.Item.Label": GLib.Variant("s", "Safeer Sporočila"),
                 "org.freedesktop.Secret.Item.Attributes": GLib.Variant("a{ss}", _ss_atributi(kljuc))}
    skrivnost = (seja, b"", vrednost.encode("utf-8"), "text/plain; charset=utf8")
    predmet, poziv = _ss_klic(vodilo, Gio, GLib, zbirka, "org.freedesktop.Secret.Collection", "CreateItem",
                              GLib.Variant("(a{sv}(oayays)b)", (lastnosti, skrivnost, True)))
    return bool(predmet and predmet != "/" and poziv == "/")


def _ss_pozabi(kljuc: str) -> None:
    Gio, GLib, vodilo, seja, odklenjeni, zaklenjeni = _ss_poisci(kljuc)
    for pot in odklenjeni + zaklenjeni:
        try:
            _ss_klic(vodilo, Gio, GLib, pot, "org.freedesktop.Secret.Item", "Delete", None)
        except Exception:
            pass


# ------------------------------------------------------------------ Windows: Credential Manager
def _win():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]
    return ctypes, wintypes, CREDENTIAL, ctypes.WinDLL("advapi32", use_last_error=True)


def _win_cilj(kljuc: str) -> str:
    return STORITEV + ":" + kljuc


def _win_shrani(kljuc: str, vrednost: str) -> bool:
    ctypes, wintypes, CREDENTIAL, adv = _win()
    podatki = vrednost.encode("utf-16-le")
    blob = (ctypes.c_ubyte * len(podatki)).from_buffer_copy(podatki)
    c = CREDENTIAL(Type=1, TargetName=_win_cilj(kljuc), CredentialBlobSize=len(podatki),
                   CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte)), Persist=2,
                   UserName="Safeer")
    return bool(adv.CredWriteW(ctypes.byref(c), 0))


def _win_preberi(kljuc: str) -> Optional[str]:
    ctypes, wintypes, CREDENTIAL, adv = _win()
    kazalec = ctypes.POINTER(CREDENTIAL)()
    if not adv.CredReadW(_win_cilj(kljuc), 1, 0, ctypes.byref(kazalec)):
        return None
    try:
        c = kazalec.contents
        return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
    finally:
        adv.CredFree(kazalec)


def _win_pozabi(kljuc: str) -> None:
    ctypes, wintypes, CREDENTIAL, adv = _win()
    adv.CredDeleteW(_win_cilj(kljuc), 1, 0)


# ------------------------------------------------------------------ Linux: zrcalo v datoteki 0600
# Lastnik 29. 11. 2026: zbirka gesel se po samodejni prijavi ne sme zakleniti in kanali (IDLE: ManjkaSkrivnost) ne
# smejo obstati; kar velja za lastnika, velja za vsakega uporabnika. Kopija skrivnosti je v datoteki samo za lastnika
# (kot zbirka brez gesla); Safeer jo bere pred zbirko, vsako shranjevanje in pozabljanje pa jo posodobi.
ZRCALO_POT: Optional[str] = None


def _zrcalo_pot() -> str:
    if ZRCALO_POT:
        return ZRCALO_POT
    osnova = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(osnova, "safeer-os", "zrcalo-sporocila.json")


def _oznaka_stroja() -> bytes:
    """Oznaka stroja in uporabnika za kljuc zrcala; prazno = zrcala ni mogoce zasifrirati."""
    try:
        with open("/etc/machine-id", "rb") as f:
            mid = f.read().strip()
    except OSError:
        return b""
    return mid + b":" + str(os.getuid() if hasattr(os, "getuid") else 0).encode() if mid else b""


def _zrcalo_kljuc() -> Optional[bytes]:
    oznaka = _oznaka_stroja()
    if not oznaka:
        return None
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError:
        return None                 # brez knjiznice zrcala ni (skrivnosti ostanejo v zbirki), nikoli golo besedilo
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"safeer-zrcalo-sporocila-v2").derive(oznaka)


def _zrcalo_odpri(d: dict) -> Optional[dict]:
    """Sifrirano zrcalo {"v":2,"n":..,"c":..} (AES-GCM) -> slovar; None ob napaki ali napacnem kljucu."""
    import base64
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        return None
    try:
        kljuc = _zrcalo_kljuc()
        if kljuc is None:
            return None
        golo = AESGCM(kljuc).decrypt(base64.b64decode(d["n"]), base64.b64decode(d["c"]), b"safeer-zrcalo-v2")
        r = json.loads(golo.decode("utf-8"))
        return r if isinstance(r, dict) else None
    except (InvalidTag, KeyError, TypeError, ValueError):
        return None


def _zrcalo_beri_x(strogo: bool = False):
    """(slovar, staro): staro=True ob zrcalu v cistem JSON (pred 9. 12. 2026); se preseli ob naslednjem branju/pisanju.
    Brez sledenja simlinkom (O_NOFOLLOW + S_ISREG + lastnik, kot v os_katalog). `strogo=True` ob napaki vrne None,
    da zapis ne prepise vseh ostalih skrivnosti (PREGLED-137 #4)."""
    import stat
    fd = None
    try:
        fd = os.open(_zrcalo_pot(), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            return (None if strogo else {}), False
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = None
            d = json.load(f)
        if not isinstance(d, dict):
            return (None if strogo else {}), False
        if d.get("v") == 2:             # ovojnica z verzijo: samo popolna; nepopolna je poskodovana, ne staro zrcalo
            r = _zrcalo_odpri(d) if set(d) == {"v", "n", "c"} else None
            return (r if r is not None else (None if strogo else {})), False
        return d, True
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return (None if strogo else {}), False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _zrcalo_beri(strogo: bool = False) -> Optional[dict]:
    return _zrcalo_beri_x(strogo)[0]


def _zrcalo_stanje() -> str:
    """Zakaj zrcala ni mogoce prebrati: "ovojnica" = veljavna sifrirana ovojnica, ki je ta proces ne odpre (drug stroj ali
    uporabnik, manjka knjiznica): NE brisati, skrivnosti so lahko cele; "poskodovano" = navaden regularen JSON/besedilo brez
    veljavne ovojnice: varno ga je odmakniti; "drugo" = simlink, tuj lastnik, ni datoteke ipd.: ne dotikaj se."""
    import stat
    try:
        fd = os.open(_zrcalo_pot(), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return "drugo"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            return "drugo"
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            d = json.load(f)
    except (OSError, ValueError):
        return "poskodovano"
    finally:
        if fd >= 0:
            os.close(fd)
    return "ovojnica" if isinstance(d, dict) and d.get("v") == 2 and set(d) == {"v", "n", "c"} else "poskodovano"


def _zrcalo_pisi(d: dict) -> bool:
    import base64
    pot = _zrcalo_pot()
    try:
        kljuc = _zrcalo_kljuc()
        if kljuc is None:
            return False            # brez oznake stroja ali knjiznice ne zapisemo nesifriranega zrcala
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        n = os.urandom(12)
        c = AESGCM(kljuc).encrypt(n, json.dumps(d).encode("utf-8"), b"safeer-zrcalo-v2")
        os.makedirs(os.path.dirname(pot), mode=0o700, exist_ok=True)
        from core import shramba_json
        with shramba_json.atomsko_odpri(pot, sinhrono=True) as f:   # 0600 od nastanka, edinstveno zacasno ime, fsync
            json.dump({"v": 2, "n": base64.b64encode(n).decode(), "c": base64.b64encode(c).decode()}, f)
        return True
    except OSError:
        return False


def _zrcalo_preseli() -> None:
    """Staro zrcalo v cistem JSON ponovno zapise sifrirano (skrivnosti ostanejo, datoteka ni vec berljiva)."""
    from core import shramba_json
    try:
        with shramba_json.zaklep_zapisa(_zrcalo_pot()) as drzi:
            if not drzi:
                return
            d, staro = _zrcalo_beri_x(strogo=True)
            if staro and d:
                _zrcalo_pisi(d)
    except OSError:
        pass


_ZRCALO_POZABLJENO: set = set()
_ZRCALO_PRESELITEV = [False]


def _zrcalo_shrani(kljuc: str, vrednost: str) -> bool:
    from core import shramba_json
    try:
        os.makedirs(os.path.dirname(_zrcalo_pot()), mode=0o700, exist_ok=True)
        with shramba_json.zaklep_zapisa(_zrcalo_pot()) as drzi:
            if not drzi:
                return False
            d = _zrcalo_beri(strogo=True)
            if d is None:
                return False        # poskodovano ali tu neodprto zrcalo: ne prepisi ostalih skrivnosti (PREGLED-137 #4)
            if d.get(kljuc) == vrednost:
                _ZRCALO_POZABLJENO.discard(kljuc)
                return True
            d[kljuc] = vrednost
            if _zrcalo_pisi(d):
                _ZRCALO_POZABLJENO.discard(kljuc)
                return True
            return False
    except OSError:
        return False


def _zrcalo_pozabi(kljuc: str) -> None:
    from core import shramba_json
    _ZRCALO_POZABLJENO.add(kljuc)
    pot = _zrcalo_pot()
    try:
        if not os.path.isdir(os.path.dirname(pot) or "."):
            return                  # ne ustvarjaj manjkajoce mape (umask) ali prazne .lock datoteke (PREGLED-138 N2)
        with shramba_json.zaklep_zapisa(pot) as drzi:
            if not drzi or not os.path.exists(pot):
                return
            d = _zrcalo_beri(strogo=True)
            if d is None:
                if _zrcalo_stanje() == "ovojnica":
                    return          # veljavno sifrirano zrcalo, ki ga tu ne odpremo: skrivnosti ostalih kanalov ostanejo cele
                os.unlink(pot)      # poskodovanega zrcala ne pustimo z izbrisano skrivnostjo
                return
            if kljuc in d:
                del d[kljuc]
                if not _zrcalo_pisi(d):
                    os.unlink(pot)
    except OSError:
        pass


def shrani(kljuc: str, vrednost: str) -> bool:
    """True, ce je skrivnost shranjena (zbirka ali zrcalo); False = samo v pomnilniku."""
    if sys.platform == "win32":
        try:
            return _win_shrani(kljuc, vrednost)
        except Exception:
            return False
    v_zrcalu = _zrcalo_shrani(kljuc, vrednost)
    if _v_flatpaku():
        try:
            return _ss_shrani(kljuc, vrednost) or v_zrcalu
        except Exception:
            return v_zrcalu
    try:
        Secret = _secret()
        return bool(Secret.password_store_sync(_SHEMA, {"application": STORITEV, "key": kljuc},
                                               Secret.COLLECTION_DEFAULT, "Safeer Sporočila", vrednost, None)) or v_zrcalu
    except Exception:
        return v_zrcalu


def preberi(kljuc: str) -> Optional[str]:
    if sys.platform == "win32":
        try:
            return _win_preberi(kljuc)
        except Exception:
            return None
    if kljuc not in _ZRCALO_POZABLJENO:
        zr, staro = _zrcalo_beri_x()
        if staro and zr and not _ZRCALO_PRESELITEV[0]:
            _ZRCALO_PRESELITEV[0] = True        # enkrat na proces: brez knjiznice bi vsako branje cakalo na zaklep
            _zrcalo_preseli()
        v_zrcalu = zr.get(kljuc)
        if v_zrcalu:
            return v_zrcalu         # brez iskanja v zbirki: zaklenjena zbirka bi vprasala za geslo ali obvisela
    vrednost = None
    if _v_flatpaku():
        try:
            vrednost = _ss_preberi(kljuc)
        except Exception:
            vrednost = None
    else:
        try:
            Secret = _secret()
            vrednost = Secret.password_lookup_sync(_SHEMA, {"application": STORITEV, "key": kljuc}, None)
        except Exception:
            vrednost = None
    if vrednost:
        _zrcalo_shrani(kljuc, vrednost)
    return vrednost


def pozabi(kljuc: str) -> None:
    if sys.platform == "win32":
        try:
            _win_pozabi(kljuc)
        except Exception:
            pass
        return
    _zrcalo_pozabi(kljuc)
    if _v_flatpaku():
        try:
            _ss_pozabi(kljuc)
        except Exception:
            pass
        return
    try:
        Secret = _secret()
        Secret.password_clear_sync(_SHEMA, {"application": STORITEV, "key": kljuc}, None)
    except Exception:
        pass


class ManjkaSkrivnost(RuntimeError):
    """Kanal potrebuje geslo ali zeton, ki ga ni (ni zbirke skrivnosti ali je bil pozabljen)."""


def zahtevaj(kljuc: str, v_pomnilniku: Optional[str] = None,
             vnos: Optional[Callable[[], str]] = None) -> str:
    vrednost = v_pomnilniku or preberi(kljuc)
    if not vrednost and vnos is not None:
        vrednost = vnos()
    if not vrednost:
        if zbirka_zaklenjena:
            raise ManjkaSkrivnost("Zbirka gesel je zaklenjena. Odkleni jo v oknu, ki se je odprlo (geslo za prijavo v "
                                  "računalnik), in poskusi znova.")
        raise ManjkaSkrivnost("Za povezavo je treba vnesti geslo ali žeton.")
    return vrednost
