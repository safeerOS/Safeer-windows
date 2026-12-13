"""Katalog Medijskega centra na Linuxu: filmi, serije, glasba, radio, TV v zivo, seznami predvajanja in dodatki.

Jedro je isto kot v Safeer OS za Windows (core/os_media.py in moduli ob njem - katalog, zdruzevanje dvojnikov, izbira
toka, preverjanje, kaj se da predvajati, seznami predvajanja). Tu je samo most do Safeer OS za Linux:

- metode mostu `media*` imajo ista imena in iste odgovore kot na Windows (assets/os/os.js jih klice enako),
- predvajanje gre v domaci predvajalnik (GStreamer, core/os_predvajalnik.py): neposredni tokovi in datoteke; vdelani
  predvajalniki in spletne strani v lahki medijski pogled; skladbe s seznama predvajanja (YouTube) v vgradnem
  predvajalniku YouTuba v istem lahkem pogledu (locen spletni proces brez mostu Safeer OS - v stran Safeer OS tuje
  vsebine nikoli ne vgradimo, ker so njeni klici mostu dosegljivi vsem okvirjem strani),
- gesla osebnih streznikov hrani sistemska zbirka skrivnosti (libsecret; na Windows Upravitelj poverilnic prek
  core/sporocila/skrivnosti.py); v media.json je samo oznaka.

Modul ne uvaza Gtk: vse, kar potrebuje okno, dobi kot funkcije (glej Katalog.__init__), zato ga preizkusi poganjajo
brez zaslona.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

from . import debrid, jellyfin_vticniki, knjiznica_kroga, media_servers, os_media, os_police, samodejni_seznami, zakoniti_viri
from . import nazadnje_predvajano, os_vgrajeni_viri, plakati_predpomnilnik, skrivni_dodatki, uporabniske_skripte
from . import usenet_vezava
from core import shramba_json

#: Posnetek YouTube: natanko 11 znakov iz te abecede.
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
ZVOK = ("glasba", "radio", "podcast", "podkast")
SHEMA_SKRIVNOSTI = "io.github.memelandfaner.SafeerOS.Media"
NAJVEC_NAPREDKOV = 200


# ---------------------------------------------------------------------------------------------- gesla streznikov

def _zbirka():
    """libsecret prek GObject Introspection; None, ce ga ni (takrat streznikov z geslom ni mogoce dodati)."""
    try:
        import gi
        gi.require_version("Secret", "1")
        from gi.repository import Secret
        shema = Secret.Schema.new(SHEMA_SKRIVNOSTI, Secret.SchemaFlags.NONE, {"id": Secret.SchemaAttributeType.STRING})
        return Secret, shema
    except Exception:  # noqa: BLE001 - brez libsecret (minimalno namizje, preizkusi)
        return None


#: Windows: Upravitelj poverilnic prek core/sporocila/skrivnosti.py (ista shramba kot Sporocila), kljuc s to predpono.
_PREDPONA_WIN = "media-zbirka-"


def _win_skrivnosti():
    from core.sporocila import skrivnosti   # uvoz tu: na Linuxu modul ni potreben, na Windows nima libsecret
    return skrivnosti


#: Zrcalo skrivnosti (Linux): kopija vrednosti iz sistemske zbirke v datoteki samo za lastnika (0600). Lastnik 29. 11. 2026:
#: zbirka gesel se po samodejni prijavi ne sme zakleniti in filmi ne smejo obstati (ni_toka); brez zrcala je po vsakem
#: zagonu s samodejno prijavo ključe (TorBox, Usenet, dodatki) mogoče prebrati šele po ročnem odklepu zbirke.
ZRCALO_POT: Optional[str] = None
_ZRCALO_ZAKLEP = threading.Lock()
_ZRCALO_POZABLJENO: set = set()


def _zrcalo_pot() -> str:
    if ZRCALO_POT:
        return ZRCALO_POT
    osnova = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(osnova, "safeer-os", "media", "zrcalo-skrivnosti.json")


def _zrcalo_beri(strogo: bool = False) -> Optional[dict]:
    """Prebere zrcalo brez sledenja simlinkom (O_NOFOLLOW + S_ISREG + lastnik).
    `strogo=True` ob napaki branja/razclenjevanja vrne None (da zapis ne prepise vseh ostalih skrivnosti)."""
    import stat
    pot = _zrcalo_pot()
    zastavice = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = None
    try:
        fd = os.open(pot, zastavice)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None if strogo else {}
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None if strogo else {}
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = None
            d = json.load(f)
        if not isinstance(d, dict):
            return None if strogo else {}
        return d
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None if strogo else {}
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _zrcalo_pisi(d: dict) -> bool:
    pot = _zrcalo_pot()
    try:
        os.makedirs(os.path.dirname(pot), mode=0o700, exist_ok=True)
        from core import shramba_json
        with shramba_json.atomsko_odpri(pot, sinhrono=True) as f:   # 0600 od nastanka, edinstveno zacasno ime, fsync
            json.dump(d, f)
        return True
    except OSError:
        return False        # zrcalo je pomoč: brez njega ostane samo sistemska zbirka


def _zrcalo_shrani(oznaka: str, geslo: str) -> None:
    from core import shramba_json
    pot = _zrcalo_pot()
    with _ZRCALO_ZAKLEP:
        try:
            os.makedirs(os.path.dirname(pot), mode=0o700, exist_ok=True)
            with shramba_json.zaklep_zapisa(pot) as drzi:
                if not drzi:
                    return          # zaklep ni pridobljen: brez zaklepa ne beremo in ne pisemo (PREGLED-137 #3)
                d = _zrcalo_beri(strogo=True)
                if d is None:
                    return          # poskodovano ali zaklenjeno zrcalo: ne prepisi ostalih skrivnosti
                if d.get(oznaka) == geslo:
                    _ZRCALO_POZABLJENO.discard(oznaka)
                    return
                d[oznaka] = geslo
                if _zrcalo_pisi(d):
                    _ZRCALO_POZABLJENO.discard(oznaka)
        except OSError:
            pass


def _zrcalo_pozabi(oznaka: str) -> None:
    from core import shramba_json
    pot = _zrcalo_pot()
    with _ZRCALO_ZAKLEP:
        _ZRCALO_POZABLJENO.add(oznaka)
        try:
            if not os.path.isdir(os.path.dirname(pot) or "."):
                return              # ne ustvarjaj manjkajoce mape (umask) ali prazne .lock datoteke (PREGLED-138 N2)
            with shramba_json.zaklep_zapisa(pot) as drzi:
                if not drzi:
                    return
                if not os.path.exists(pot):
                    return
                d = _zrcalo_beri(strogo=True)
                if d is None:
                    # Ce zrcala ni mogoce prebrati, ga ne pustimo z morebitno izbrisano skrivnostjo.
                    try:
                        os.unlink(pot)
                    except OSError:
                        pass
                    return
                if oznaka in d:
                    del d[oznaka]
                    if not _zrcalo_pisi(d):
                        try:
                            os.unlink(pot)
                        except OSError:
                            pass
        except OSError:
            try:
                os.unlink(pot)
            except OSError:
                pass


def skrij(skrivnost: str) -> str:
    """Geslo ali zeton shrani v zbirko skrivnosti in vrne oznako zanj. Prazno ostane prazno (dodatki nimajo gesla)."""
    if not skrivnost:
        return ""
    if sys.platform == "win32":
        oznaka = secrets.token_hex(12)
        if not _win_skrivnosti().shrani(_PREDPONA_WIN + oznaka, skrivnost):
            raise RuntimeError("Gesla ni bilo mogoče shraniti.")
        return "zbirka:" + oznaka
    z = _zbirka()
    if z is None:
        raise RuntimeError("Zbirka skrivnosti ni na voljo.")
    Secret, shema = z
    oznaka = secrets.token_hex(12)
    if not Secret.password_store_sync(shema, {"id": oznaka}, Secret.COLLECTION_DEFAULT, "Safeer OS – medijski strežnik",
                                      skrivnost, None):
        raise RuntimeError("Gesla ni bilo mogoče shraniti.")
    _zrcalo_shrani(oznaka, skrivnost)
    return "zbirka:" + oznaka


def razkrij(vrednost: str) -> str:
    if not vrednost:
        return ""
    if not vrednost.startswith("zbirka:"):
        raise RuntimeError("Zaščitene poverilnice niso dostopne v tej napravi.")
    if sys.platform == "win32":
        geslo = _win_skrivnosti().preberi(_PREDPONA_WIN + vrednost[len("zbirka:"):])
        if geslo is None:
            raise RuntimeError("Gesla ni v zbirki skrivnosti.")
        return geslo
    z = _zbirka()
    if z is None:
        raise RuntimeError("Zbirka skrivnosti ni na voljo.")
    Secret, shema = z
    atributi = {"id": vrednost[len("zbirka:"):]}
    oznaka = atributi["id"]
    # Najprej zrcalo: oznaka se nikoli ne ponovi z drugo vrednostjo (skrij naredi novo), zato zrcalo ni nikoli zastarelo,
    # iskanje v zaklenjeni zbirki pa visi na pozivu za geslo (testni PC 29. 11. 2026: 30 s brez odgovora).
    if oznaka not in _ZRCALO_POZABLJENO:
        zrcalo = _zrcalo_beri() or {}
        geslo = zrcalo.get(oznaka)
        if isinstance(geslo, str):
            return geslo
    geslo = Secret.password_lookup_sync(shema, atributi, None)
    if geslo is None and _odkleni_zbirko(Secret):
        geslo = Secret.password_lookup_sync(shema, atributi, None)
    if geslo is not None:
        _zrcalo_shrani(oznaka, geslo)       # naslednji zagon z zaklenjeno zbirko ne sme ostati brez kljuca
    if geslo is None:
        raise RuntimeError("Gesla ni v zbirki skrivnosti.")
    return geslo


def _odkleni_zbirko(Secret) -> bool:
    """Zaklenjena zbirka (samodejna prijava: prijavna zbirka gesel po zagonu ni odklenjena) vrne iskanje brez zadetka,
    brez poziva za geslo: kljuci TorBox/Usenet so videti kot da jih ni (testni PC 29. 11. 2026: filmi »ni_toka«, ceprav
    so kljuci vpisani). Izrecna zahteva za odklep pokaze sistemski poziv za geslo; True, ce je bilo karkoli odklenjeno."""
    try:
        storitev = Secret.Service.get_sync(Secret.ServiceFlags.LOAD_COLLECTIONS, None)
        zaklenjene = [c for c in storitev.get_collections() if c.get_locked()]
        if not zaklenjene:
            return False
        stevilo, _ = storitev.unlock_sync(zaklenjene, None)
        return stevilo > 0
    except Exception:  # noqa: BLE001 - brez poziva ali preklican poziv: kljuc ostane nedosegljiv, ponovno po PONOVNO_PO_S
        return False


def pozabi(vrednost: str) -> None:
    if not str(vrednost or "").startswith("zbirka:"):
        return
    if sys.platform == "win32":
        _win_skrivnosti().pozabi(_PREDPONA_WIN + vrednost[len("zbirka:"):])
        return
    _zrcalo_pozabi(vrednost[len("zbirka:"):])
    z = _zbirka()
    if z is not None:
        try:
            z[0].password_clear_sync(z[1], {"id": vrednost[len("zbirka:"):]}, None)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------------------------- pravila (cista)

def nacin_predvajanja(item: dict, neposredni_zvok: Callable[[str], bool] = lambda _u: False) -> str:
    """Kako Linux predvaja razresen vnos kataloga:

    - "youtube":   skladba s seznama predvajanja - vgradni predvajalnik YouTuba v lahkem medijskem pogledu,
    - "neposredno": tok ali datoteka - domaci predvajalnik (GStreamer),
    - "vdelano":   vdelan predvajalnik ali spletna stran - lahki medijski pogled,
    - "":          nicesar ni mogoce predvajati (naslov ni http(s), datoteka ali DVD).
    """
    url = str(item.get("url") or "")
    if item.get("youtube") and str(item.get("id") or "").startswith("seznam:"):
        return "youtube" if YOUTUBE_ID.match(str(item.get("youtube"))) else ""
    if url.startswith("file:") or item.get("pot"):
        return "neposredno"
    if not url.startswith(("http://", "https://")):
        return ""
    nizko = url.lower()
    vdelano = (item.get("vrsta") == "embed" or "/embed/" in nizko
               or any(x in nizko for x in ("youtube", "vimeo", "dailymotion", "peertube")))
    pot = urllib.parse.urlsplit(url).path.lower()
    # webtor: koncni naslov toka, ki ga je preverila sonda (core/webtor.py) - vedno nas predvajalnik, nikoli brskalnik.
    neposredno = (os.path.splitext(pot)[1] in os_media.MEDIA_EXT or pot.endswith((".m3u8", ".mpd", ".ts"))
                  or bool(item.get("glave")) or bool(item.get("webtor")) or bool(item.get("preverjen")))
    if vdelano and not neposredno:
        return "vdelano"
    if neposredno:
        return "neposredno"
    # Zvocni tok brez koncnice (Jamendo, Icecast): streznik potrdi zvok - sicer je to spletna stran.
    if str(item.get("vrsta") or "") in ZVOK and neposredni_zvok(url):
        return "neposredno"
    return "vdelano"


def vrsta_predvajalnika(item: dict) -> str:
    """Vrsta za domaci predvajalnik: radio in TV sta prenos v zivo (brez premikanja), zvok ne odpre okna."""
    vrsta = str(item.get("vrsta") or "")
    if vrsta == "radio":
        return "radio"
    if vrsta in ("tv-v-zivo", "twitch"):
        return "tv"
    return "medij" if vrsta in ZVOK else "video"


def naslov_za_predvajalnik(item: dict) -> str:
    naslov = str(item.get("naslov") or "").strip()
    if item.get("vrsta") == "serija" and (item.get("sezona") or item.get("epizoda")):
        naslov += " · S%02dE%02d" % (int(item.get("sezona") or 1), int(item.get("epizoda") or 1))
    izvajalec = str(item.get("izvajalec") or "").strip()
    if izvajalec and str(item.get("vrsta") or "") in ("glasba", "podcast", "podkast") and izvajalec.lower() not in naslov.lower():
        naslov = izvajalec + " – " + naslov
    return naslov[:80] or "Safeer"


def tok_za_predvajalnik(item: dict, url: str) -> dict:
    """Glave, ki jih zahteva izbrani tok (dodatek jih poda ob toku - brez njih streznik vrne npr. 429), in druge
    razlicice istega naslova, ki jih predvajalnik tiho poskusi, ce se izbrani tok ne odpre. Prazno = nic od tega."""
    razlicice = [r for r in (item.get("razlicice") or []) if isinstance(r, dict)]
    izbrana = next((r for r in razlicice if str(r.get("url") or "") == url), None)
    glave = (izbrana or {}).get("glave") or item.get("glave") or {}
    # Samo tokovi (datoteka, HLS, tok dodatka z glavami) - spletna stran z vdelanim predvajalnikom ni razlicica toka.
    nadomestni = [(str(r["url"]), r.get("glave") or {}) for r in razlicice
                  if str(r.get("url") or "").startswith(("http://", "https://")) and str(r.get("url")) != url
                  and not skrivni_dodatki.je_nadomestek(str(r.get("url")))
                  and (r.get("tok") or nacin_predvajanja({"url": r["url"], "glave": r.get("glave")}) == "neposredno")][:10]
    tok = {}
    if isinstance(glave, dict) and glave:
        tok["glave"] = dict(glave)
    if nadomestni:
        tok["nadomestni"] = nadomestni
    if item.get("webtor") or item.get("preverjen"):
        # Webtor in tok dodatka s kljucem (pregled Grok U4): sonda je preverila koncni naslov - predvajalnik ne sledi novim
        # preusmeritvam (streznik bi drugi zahtevi lahko odgovoril s preusmeritvijo na http ali v domace omrezje).
        tok["brez_preusmeritev"] = True
    return tok


def podnapisi_vnosa(item: dict) -> tuple:
    """Podnapisi iz dodatka -> ((uri, ime, jezik, oznaka), ...) za os_predvajalnik.Skladba."""
    izhod = []
    for p in (item.get("podnapisi") or [])[:24]:
        if not isinstance(p, dict):
            continue
        url = str(p.get("uri") or p.get("url") or "")
        if skrivni_dodatki.je_nadomestek(url):
            continue            # podnapis dodatka z osebnim kljucem: nadomestek ni naslov (kljuc ne gre v predvajalnik)
        if not url.startswith(("https://", "http://127.0.0.1:", "file://")):
            continue
        jezik = str(p.get("jezik") or p.get("lang") or "")[:12]
        izhod.append((url, str(p.get("ime") or p.get("oznaka") or jezik or "Podnapisi")[:80], jezik, str(p.get("oznaka") or "")[:40]))
    return tuple(izhod)


#: Izvor, s katerim se Safeer predstavi vgradnemu predvajalniku YouTuba (isti kot v Safeer OS za Windows). Brez
#: veljavnega izvora YouTube vgradnje ne dovoli (napaka 153), izvor 127.0.0.1 pa zavrne pri glasbi (napaka 150).
IZVOR_VGRADNJE = "https://safeer.si/"
PREDPONA_VGRADNJE = "https://www.youtube.com/embed/"
#: Nadomestna pot (lastnik, 18. 10. 2026): posnetek, ki vgradnje ne dovoli (napaka 150/101/153), se predvaja na obicajni
#: strani YouTube v istem lahkem pogledu - uporabnik ostane v Medijskem centru in razlike ne obcuti.
PREDPONA_STRANI = "https://www.youtube.com/watch?v="
#: Skript skladbe se vstavi samo na strani vgradnega predvajalnika in na strani posnetka (nadomestna pot).
STRANI_SKRIPTA_SKLADBE = ("https://www.youtube.com/embed/*", "https://www.youtube.com/watch*")


def naslov_vgradnje(posnetek: str, zacetek: int = 0) -> str:
    """Naslov vgradnega predvajalnika za posnetek ali "" (neveljaven ID). zacetek: sekunda, kjer zacne (»Nadaljuj«)."""
    posnetek = str(posnetek or "")
    if not YOUTUBE_ID.match(posnetek):
        return ""
    return PREDPONA_VGRADNJE + posnetek + "?autoplay=1&rel=0&playsinline=1" + ("&start=%d" % int(zacetek) if zacetek > 0 else "")


def naslov_strani(posnetek: str) -> str:
    """Obicajna stran posnetka YouTube (nadomestna pot, ce vgradnja ni dovoljena) ali "" (neveljaven ID)."""
    posnetek = str(posnetek or "")
    return PREDPONA_STRANI + posnetek if YOUTUBE_ID.match(posnetek) else ""


def je_naslov_strani(naslov: str) -> bool:
    naslov = str(naslov or "")
    return naslov.startswith(PREDPONA_STRANI) and bool(YOUTUBE_ID.match(naslov[len(PREDPONA_STRANI):].split("&", 1)[0]))


def je_naslov_vgradnje(naslov: str) -> bool:
    naslov = str(naslov or "")
    if not naslov.startswith(PREDPONA_VGRADNJE):
        return False
    return bool(YOUTUBE_ID.match(naslov[len(PREDPONA_VGRADNJE):].split("?", 1)[0]))


#: Locen svet skript (isolated world) za most skladbe. Pregled 18. 10. 2026: rokovalnik »safeerSkladba« v glavnem svetu
#: je bil dosegljiv VSEM okvirjem strani (tudi oglasnim iframom v vgradnji) - WebKitGTK sporocilu ne doda okvirja
#: (signal script-message-received nosi samo JSCValue, preverjeno na WebKitGTK 2.52). Rokovalnik je zdaj samo v tem
#: svetu, skript tega sveta pa samo v glavnem okvirju strani posnetka (RELE_SKLADBE, TOP_FRAME): skripte strani in
#: drugih okvirjev do njega ne sezejo.
SVET_SKLADBE = "safeer-skladba"

#: Rele v svetu SVET_SKLADBE (glavni okvir, ob zacetku dokumenta): dogodek »safeer-skladba« skripta SKRIPT_SKLADBE
#: (glavni svet, ker potrebuje API predvajalnika YouTube) poslje Safeer OS skupaj z ID posnetka iz naslova strani, kot
#: je bil ob nalaganju (yt_sporocilo zavrne sporocilo drugega posnetka - npr. zakasnjeno s prejsnje strani).
RELE_SKLADBE = """
(function () {
  if (window.__safeerRele) return; window.__safeerRele = true;
  var m = /^\\/embed\\/([A-Za-z0-9_-]{11})(?:[/?#]|$)/.exec(location.pathname);
  var v = m ? m[1] : (location.pathname === "/watch" ? (new URLSearchParams(location.search).get("v") || "") : "");
  if (!/^[A-Za-z0-9_-]{11}$/.test(v)) return;
  document.addEventListener("safeer-skladba", function (e) {
    var o;
    try { o = JSON.parse(String(e.detail).slice(0, 400)); } catch (x) { return; }
    if (!o || typeof o !== "object" || Array.isArray(o)) return;
    o.v = v;
    try { window.webkit.messageHandlers.safeerSkladba.postMessage(JSON.stringify(o)); } catch (x) {}
  });
})();
"""

#: Skript v lahkem medijskem pogledu: stanje predvajalnika (1 igra, 2 premor, 0 konec) in napako javi Safeer OS (prek
#: RELE_SKLADBE), da ta ob koncu skladbe zacne naslednjo; od Safeer OS sprejme samo »predvajaj« in »premor«.
SKRIPT_SKLADBE = """
(function () {
  if (window.__safeerSkladba) return; window.__safeerSkladba = true;
  function javi(o) { try { document.dispatchEvent(new CustomEvent("safeer-skladba", { detail: JSON.stringify(o) })); } catch (e) {} }
  function predvajalnik() { var p = document.getElementById("movie_player"); return p && typeof p.getPlayerState === "function" ? p : null; }
  var zadnje = null, zadnjeZivo = false, zadnjiCas = -1, napaka = false, napakaVidea = 0, zacetek = Date.now();
  function stanje() {
    var p = predvajalnik();
    if (p) { try { return p.getPlayerState(); } catch (e) {} }
    var v = document.querySelector("video");
    if (!v) return null;
    if (v.ended) return 0;
    return v.paused ? (v.currentTime > 0 ? 2 : -1) : (v.readyState > 2 ? 1 : 3);
  }
  function javiNapako(koda) { if (napaka) return; napaka = true; javi({ napaka: true, koda: String(koda).slice(0, 12) }); }
  // Prenos v zivo nima konca (stanje 0 ne pride): Safeer ga v vrsti oznaci »V zivo« in ga samodejni prehod preskoci.
  function vZivo() {
    var p = predvajalnik();
    try { var d = p && typeof p.getVideoData === "function" ? p.getVideoData() : null; if (d && d.isLive) return true; } catch (e) {}
    var v = document.querySelector("video");
    return !!(v && v.duration === Infinity);
  }
  // Mesto v posnetku (sekunde) za »Nadaljuj« na Domov; javi se najvec na 5 s.
  function cas() {
    var p = predvajalnik();
    try { if (p && typeof p.getCurrentTime === "function") return Math.floor(p.getCurrentTime() || 0); } catch (e) {}
    var v = document.querySelector("video");
    return v ? Math.floor(v.currentTime || 0) : 0;
  }
  // Nadomestna pot (stran posnetka): na zaslonu samo predvajalnik cez cel pogled, kot pri vgradnji; ce YouTube sam
  // preide na drug posnetek (samodejno predvajanje), se to steje kot konec skladbe - naslednjo izbere Safeer.
  var stran = location.pathname === "/watch", posnetek = new URLSearchParams(location.search).get("v");
  if (stran) {
    var slog = document.createElement("style");
    slog.textContent = "html,body{overflow:hidden!important;background:#000!important}" +
      "#masthead-container,#secondary,#below,#related,ytd-masthead,tp-yt-app-drawer,#chat,ytd-mini-guide-renderer{display:none!important}" +
      "#movie_player{position:fixed!important;inset:0!important;width:100vw!important;height:100vh!important;z-index:2147483647!important}";
    (document.head || document.documentElement).appendChild(slog);
  }
  document.addEventListener("error", function (e) {
    if (e.target && e.target.tagName === "VIDEO") napakaVidea = Date.now();
  }, true);
  // Koda napake predvajalnika YouTube (2 parameter, 5 HTML5/dekodiranje, 100 ni posnetka, 101/150 vgradnja ni
  // dovoljena, 153 izvor): Safeer po njej loci prepoved vgradnje od napake dekoderja (18. 10. 2026).
  var poslusa = false;
  function poslusajNapake() {
    var p = predvajalnik();
    if (poslusa || !p || typeof p.addEventListener !== "function") return;
    poslusa = true;
    try { p.addEventListener("onError", function (c) { javiNapako("yt" + (c && c.data !== undefined ? c.data : c)); }); } catch (e) {}
  }
  setInterval(function () {
    if (napaka) return;
    poslusajNapake();
    if (stran && posnetek && new URLSearchParams(location.search).get("v") !== posnetek) {
      try { var v0 = document.querySelector("video"); if (v0) v0.pause(); } catch (e) {}
      if (zadnje !== 0) { zadnje = 0; javi({ stanje: 0 }); }
      return;
    }
    var s = stanje(), z = s === 1 && vZivo();
    if (s === 1) napakaVidea = 0;
    if ((s === 0 || s === 1 || s === 2) && (s !== zadnje || z !== zadnjeZivo)) { zadnje = s; zadnjeZivo = z; javi({ stanje: s, zivo: z }); }
    if (s === 1 && !z) { var c = cas(); if (Math.abs(c - zadnjiCas) >= 5) { zadnjiCas = c; javi({ stanje: s, cas: c }); } }
    var e = document.querySelector(".ytp-error");
    if (e && e.offsetParent !== null) { javiNapako("vgradnja"); return; }
    // Posnetek se ne da dekodirati in predvajalnik si v nekaj sekundah ni opomogel.
    if (napakaVidea && zadnje !== 1 && Date.now() - napakaVidea > 6000) javiNapako("dekodiranje");
  }, 400);
  window.safeerUkaz = function (f) {
    if (f !== "playVideo" && f !== "pauseVideo") return;
    var p = predvajalnik();
    try {
      if (p && typeof p[f] === "function") { p[f](); return; }
      var v = document.querySelector("video");
      if (v) { if (f === "playVideo") v.play(); else v.pause(); }
    } catch (e) {}
  };
})();
"""


class Katalog:
    """Most med stranjo Safeer OS (metode media*) in jedrom kataloga.

    Funkcije okna (vse klicane v glavni niti prek `v_glavni`):
      predvajaj(uri, vrsta, ime, zacetek, podnapisi, prikazi) -> bool   domaci predvajalnik
      vdelano(url) -> bool                                             lahki medijski pogled
      youtube(naslov_vgradnje, ime) -> bool                            skladba v lahkem pogledu (vgradni predvajalnik)
      youtube_ukaz("playVideo" | "pauseVideo" | "zapri") -> bool        premor, nadaljuj, zapri pogled
    """

    #: Identiteta (IMDb) vsebine, ki jo Safeer zdaj predvaja iz kataloga; za »Predvajaj na« TV.
    zdaj_identiteta: Optional[dict] = None
    #: Naslov, vrsta in leto iste vsebine (Link media.open: naprava jo odpre v svojem Medijskem centru).
    zdaj_medij: Optional[dict] = None

    def __init__(self, config_dir: str, dogodek: Callable[[str, Any], None], v_glavni: Callable[[Callable[[], Any]], Any],
                 predvajaj: Callable[..., bool], vdelano: Callable[[str], bool], youtube: Callable[[str, str], bool],
                 youtube_ukaz: Callable[[str], bool],
                 jezik: Callable[[], str] = lambda: "sl", visina_zaslona: int = 1080,
                 uskladi_sezname: Optional[Callable[[Callable], bool]] = None,
                 knjiznica: Optional[knjiznica_kroga.Knjiznica] = None, lokalna: Any = None) -> None:
        self.config_dir = Path(config_dir)
        self.dogodek = dogodek
        self.v_glavni = v_glavni
        self._predvajaj = predvajaj
        self._vdelano = vdelano
        self._youtube = youtube
        self._youtube_ukaz = youtube_ukaz
        #: Skladba, ki igra v vgradnem predvajalniku YouTuba: {"id", "igra", "ze_igral"} ali None.
        self._yt: Optional[dict] = None
        self.jezik = jezik
        self.visina_zaslona = int(visina_zaslona or 1080)
        #: Scit: izlocanje oglasov v prenosih Twitch (core/os_scit.Scit.twitch_brez_oglasov); privzeto vklopljeno.
        self.twitch_brez_oglasov: Callable[[], bool] = lambda: True
        self._uskladi_sezname = uskladi_sezname
        #: Polica »Na tvojih napravah« (core/knjiznica_kroga.py); None = brez Linka (preizkusi).
        self._knjiznica = knjiznica
        self._mc: Optional[os_media.MediaCenter] = None
        self._zaklep = threading.Lock()
        #: uri, ki ga igra domaci predvajalnik -> vnos kataloga (za napredek in "naslednja ob koncu").
        self._predvajano: dict[str, dict] = {}
        self._seznami_usklajeni = 0.0
        self._seznami_usklajujem = False
        self._motor_odstotek = -1
        #: Osebne police (core/os_police.py): priljubljene, stevci, ogledano - v isti mapi kot napredek.json.
        self.police = os_police.Police(self.config_dir)
        #: Nazadnje predvajan seznam (core/nazadnje_predvajano.py): Domov »Nadaljuj« in samodejno nadaljevanje.
        self.nazadnje = nazadnje_predvajano.NazadnjePredvajano(self.config_dir)
        #: (id skladbe, sekunde): »Nadaljuj« zacne to skladbo na tem mestu (enkrat, glej _zacetek).
        self._nadaljuj_enkrat: Optional[tuple] = None
        #: Krajevna knjiznica (core/os_knjiznica.py) za police; None = privzeta baza ob prvi rabi.
        self._lokalna = lokalna
        #: Ponujena naslednja epizoda: {"zeton", "cas", "kljuc", "tip", ...} ali None. Zeton porabi prvi pogled, ki
        #: jo zacne ali preklice (Medijski center je lahko odprt v dveh oknih - epizoda se ne sme zaceti dvakrat).
        self._ponudba: Optional[dict] = None
        self._zaklep_ponudbe = threading.Lock()
        #: (tmdb, sezona, epizoda) -> (cas, naslednja epizoda ali None) - glej _naslednja_epizoda_kataloga.
        self._naslednje: dict = {}
        #: Samodejni seznami (core/samodejni_seznami.py): izracunani v ozadju najvec enkrat na 10 minut.
        self._samodejni: dict = {"cas": 0.0, "seznami": [], "racunam": False}
        #: Police odkrivanja na Domov (_odkrivanje): {"vir": {polica: (cas, vnosi)}, "tece": set, ...}.
        self._odkr: dict = {"vir": {}, "tece": set(), "izkljuci": [], "drzava": "", "poslano": ""}
        self._odkr_pogoj = threading.Condition()

    # ------------------------------------------------------------------ jedro
    @property
    def mc(self) -> os_media.MediaCenter:
        with self._zaklep:
            if self._mc is None:
                # Krajevne datoteke ima na Linuxu knjiznica Medijskega centra (core/os_knjiznica.py), zato tu brez map.
                self._mc = os_media.MediaCenter(str(self.config_dir), roots=[], secret_encryptor=skrij, secret_decryptor=razkrij,
                                                secret_forget=pozabi)
                self._mc.visina_zaslona = self.visina_zaslona
                # Pred predvajanjem preverimo, da prvi tok res odgovori (mrtva povezava ne sme biti prva).
                self._mc.preveri_tokove = True
                # Iskanje in katalog: vsak vir najvec 2,5 s, pocasnejsi se doda z dogodkom mediaKatalogOsvezen (meritev
                # 15. 10. 2026: hitri dodatki 0,2-1,6 s, javni viri 1,2-3,4 s, pocasni dodatki 10-20 s).
                self._mc.rok_vira = 2.5
                # Film iz torrenta: branje torrenta traja - stran med tem pove, da ga pripravljamo.
                self._mc.ob_pripravi_torrenta = lambda item: self.dogodek(
                    "mediaTorrent", {"naslov": str(item.get("naslov") or "")})
                # Prvi film iz torrenta: enkratni prenos predvajalnega programa je viden in ga je mogoce preklicati.
                self._mc.preklic_motorja = threading.Event()
                self._mc.ob_prenosu_motorja = self._motor_napredek
                # Moji viri z drugih naprav v Linku (core/viri_sink.py): stran osvezi vire in katalog.
                self._mc.ob_virih = lambda: self.dogodek("mediaViriUsklajeni", None)
                # Preverba kanalov IPTV v ozadju (core/kanali_iptv.py): stran osvezi stevce in nepolno mrezo TV v zivo.
                self._mc.ob_kanalih = lambda: self.dogodek("mediaKanaliPreverjeni", None)
                # Spotify je zacel, ustavil ali zamenjal skladbo (nit strazarja): safeer_os nastavi ob_spotify.
                self._mc.ob_spotify = lambda: (getattr(self, "ob_spotify", None) or (lambda: None))()
                # Twitch: nastavitev Scita »brez oglasov« (safeer_os jo nastavi v twitch_brez_oglasov).
                self._mc.twitch.brez_oglasov = lambda: bool(self.twitch_brez_oglasov())
                # Kategorija »Zasebno« (vsebina za odrasle): privzeto izklopljena.
                self._mc.zasebno = bool(self._nastavitve().get("media_zasebno"))
                # Naloga 114: lasten ponudnik Usenet - ista vezava za okno (mediaUsenetPonudnik) in predvajanje NZB,
                # da velja en film naenkrat in »Pozabi« ustavi tudi predvajanje. Po spremembi se znova zapise
                # viri_za_naprave.json (Safeer Control ga da samo ozjemu krogu, brez gesla).
                vezava = usenet_vezava.za_pot(str(self.config_dir / usenet_vezava.IME_DATOTEKE))
                vezava.ob_spremembi = self._mc._viri_zapisi_izvoz
                self._mc.debrid.lastni_usenet = vezava
                # Lastnik 5. 11. 2026 (zakon solidarnosti): isti Usenet sme brati tudi za napravo v ozjem krogu, ki kodeka
                # izdaje ne zna (TV) - core/link_usenet_pomoc, video.stream s poljem usenet.
                from . import link_usenet_pomoc
                link_usenet_pomoc.nastavi(self._mc.debrid)
            return self._mc

    def _motor_napredek(self, preneseno: int, vse: int) -> None:
        odstotek = int(100 * preneseno / (vse or 1))
        if odstotek != self._motor_odstotek:          # stran dobi dogodek po odstotkih, ne po kosih
            self._motor_odstotek = odstotek
            self.dogodek("mediaMotor", {"n": int(preneseno), "vse": int(vse)})

    def _motor_preklici(self, a: list) -> bool:
        preklic = getattr(self.mc, "preklic_motorja", None)
        if preklic is not None:
            preklic.set()
        return True

    def _drzava(self) -> str:
        return str(self._nastavitve().get("media_watch_country") or "auto")

    def _nastavitve(self) -> dict:
        try:
            d = json.loads((self.config_dir / "nastavitve.json").read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    #: Branje-sprememba-zapis nastavitve.json iz delovnih niti (drzava, skriti meni): brez zaklepa bi hkratni spremembi
    #: druga drugo povozili (pregled 14. 10. 2026).
    _zaklep_nastavitev = threading.Lock()

    def _spremeni_nastavitve(self, sprememba: Callable[[dict], None]) -> None:
        with self._zaklep_nastavitev:
            d = self._nastavitve()
            sprememba(d)
            self._shrani_nastavitve(d)

    def _shrani_nastavitve(self, d: dict) -> None:
        """Atomaren zapis (zacasna datoteka v isti mapi + os.replace): izpad med pisanjem ne pusti pol datoteke."""
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            shramba_json.zapisi_atomsko(self.config_dir / "nastavitve.json", d, indent=None)
        except OSError:  # zapisi_atomsko pobrise zacasno datoteko sam
            pass

    # ------------------------------------------------------------------ most
    def pozna(self, metoda: str) -> bool:
        return metoda in self.METODE

    def izvedi(self, metoda: str, a: list) -> Any:
        """Izvede metodo mostu (v delovni niti - katalog bere omrezje). Neznana metoda: KeyError."""
        return getattr(self, self.METODE[metoda])(a)

    METODE = {
        "mediaZvrsti": "_zvrsti", "mediaRadioDrzave": "_radio_drzave", "mediaKatalog": "_katalog", "mediaPredgrej": "_predgrej", "mediaIsciPredpomnilnik": "_isci_predpomnilnik",
        "mediaPodrobnosti": "_podrobnosti", "mediaWatchSettings": "_watch_settings", "mediaWatchCountry": "_watch_country",
        "mediaSezona": "_sezona", "mediaEpizoda": "_epizoda", "mediaFilm": "_film",
        # Razlicice naslova v podrobnostih (dodatki in strezniki, ki jih je dodal uporabnik): seznam in rocna izbira.
        "mediaRazlicice": "_razlicice", "mediaIzberiRazlicico": "_izberi_razlicico",
        # Drzave in jeziki kanalov javnih seznamov IPTV (core/kanali_iptv.py): [] -> stanje, [drzave, jeziki] -> shrani.
        "mediaTvIzbira": "_tv_izbira",
        "mediaViri": "_viri", "mediaDodajVir": "_dodaj_vir", "mediaDodajStreznik": "_dodaj_streznik",
        "mediaOdstraniVir": "_odstrani_vir", "mediaOsveziVir": "_osvezi_vir", "mediaOdpriVir": "_odpri_vir", "mediaOdpriKategorijo": "_odpri_kategorijo", "mediaOdkrijDlna": "_odkrij_dlna",
        # Seznam IPTV kot javni brezplacni: samo tak (in znani javni viri) se preverja v ozadju (kanali_iptv, pregled 39, I1).
        "mediaJavniSeznam": "_javni_seznam",
        # Opozorilo »geslo vira je bilo deljeno zunaj ozjega kroga« je lastnik prebral (os_media, pregled 46, Ö3).
        "mediaPotrdiOpozorilo": "_potrdi_opozorilo",
        # Splosno opozorilo za izbrisane vire z geslom (os_media.opozorila_virov, pregled 51, Ê2).
        "mediaOpozorilaViri": "_opozorila_virov",
        "mediaSeznami": "_seznami", "mediaSeznam": "_seznam", "mediaUvoziSeznam": "_uvozi_seznam",
        "mediaYtRacun": "_yt_racun", "mediaYtSeznam": "_yt_seznam", "mediaYtShrani": "_yt_shrani",
        "mediaTwitchRacun": "_twitch_racun", "mediaTwitchPosnetki": "_twitch_posnetki", "mediaTwitchKakovost": "_twitch_kakovost",
        # Spotify v skritem Safeer DRM (core/spotify_racun.py)
        "mediaSpStanje": "_sp_stanje", "mediaSpSeznami": "_sp_seznami", "mediaSpSeznam": "_sp_seznam",
        "mediaSpShrani": "_sp_shrani", "mediaSpPrijava": "_sp_prijava", "mediaSpPrijavaSplet": "_sp_prijava_splet", "mediaSpOdjava": "_sp_odjava",
        "mediaSpUkaz": "_sp_ukaz", "mediaSpScit": "_sp_scit",
        "mediaOdstraniSeznam": "_odstrani_seznam", "mediaDodajNaSeznam": "_dodaj_na_seznam",
        "mediaOdstraniSSeznama": "_odstrani_s_seznama", "mediaSeznamZamenjava": "_seznam_zamenjava",
        "mediaPredvajaj": "_predvajaj_vnos", "mediaPreklici": "_preklici_predvajanje", "mediaYtUkaz": "_yt_ukaz",
        "mediaStanje": "_stanje",
        "mediaKnjiznica": "_knjiznica_seznam", "mediaKnjiznicaPredvajaj": "_knjiznica_predvajaj",
        "mediaKnjiznicaOdstrani": "_knjiznica_odstrani", "mediaKnjiznicaObdrzi": "_knjiznica_obdrzi",
        "mediaMotorPreklici": "_motor_preklici", "mediaTokovi": "_tokovi", "mediaDebrid": "_debrid",
        "mediaUsenetPonudnik": "_usenet_ponudnik",
        # Uporabnikov kljuc TMDB (okno Viri): stanje, shrani, odstrani. Odgovor so samo kode, nikoli kljuc.
        "mediaTmdbKljuc": "_tmdb_kljuc",
        "mediaPolice": "_police", "mediaOdkrivanje": "_odkrivanje", "mediaPriljubljena": "_priljubljena", "mediaOgledano": "_ogledano",
        "mediaPolicaPredvajaj": "_polica_predvajaj", "mediaPredvajanTok": "_predvajan_tok",
        "mediaNaslednjaPredvajaj": "_naslednja_predvajaj", "mediaNaslednjaPreklici": "_naslednja_preklici",
        "mediaSkrito": "_skrito", "mediaSkrij": "_skrij", "mediaZasebno": "_zasebno",
        "mediaSamodejniSeznami": "_samodejni_seznami", "mediaSamodejniSeznam": "_samodejni_seznam",
        "mediaSamodejniShrani": "_samodejni_shrani",
        # Nazadnje predvajano (core/nazadnje_predvajano.py): zapomni, nadaljuj, naslednji podoben seznam, prenos v zivo.
        "mediaNazadnje": "_nazadnje",
        # Skripte, ki jih uporabnik sam uvozi (core/uporabniske_skripte.py): JavaScript v strani Spotify, shell na ukaz.
        "mediaPlakat": "_plakat",
        "mediaSkripte": "_skripte_seznam", "mediaSkriptaUvozi": "_skripta_uvozi", "mediaSkriptaPreberi": "_skripta_preberi", "mediaSkriptaVklop": "_skripta_vklop",
        "mediaSkriptaOdstrani": "_skripta_odstrani", "mediaSkriptaZazeni": "_skripta_zazeni",
        "mediaJellyfinVticniki": "_jf_vticniki", "mediaJellyfinVticnik": "_jf_vticnik",
        "mediaJellyfinNamesti": "_jf_namesti", "mediaJellyfinZagon": "_jf_zagon",
        # Lastni vgrajeni viri (core/os_vgrajeni_viri.py): seznam je prazen, vsak vnos doda uporabnik.
        "mediaVgrajeniViri": "_vgr_seznam", "mediaVgrajenVirShrani": "_vgr_shrani",
        "mediaVgrajenVirOdstrani": "_vgr_odstrani", "mediaVgrajenVirPreizkusi": "_vgr_preizkusi",
        "mediaVgrajeniObvestilo": "_vgr_obvestilo", "mediaVgrajeneMoznosti": "_vgr_moznosti",
        "mediaVgrajenaKnjiznica": "_vgr_knjiznica", "mediaVgrajeniOsvezi": "_vgr_osvezi",
        "mediaVgrajenaIzbira": "_vgr_izbira", "mediaVgrajenoPreveri": "_vgr_preveri",
    }

    @staticmethod
    def _niz(a: list, i: int, privzeto: str = "") -> str:
        return str(a[i]) if len(a) > i and a[i] is not None else privzeto

    def _zvrsti(self, a: list) -> Any:
        vrsta = self._niz(a, 0, "glasba")
        self.mc.izbrana_drzava = self._drzava()
        if vrsta == "twitch":
            return self.mc.twitch_kategorije()       # kategorije (igre) Twitcha kot gumbi zvrsti
        return self.mc.tv_drzave() if vrsta == "tv-v-zivo" else zakoniti_viri.zvrsti_za(vrsta)

    def _katalog(self, a: list) -> Any:
        mc = self.mc
        mc.izbrana_drzava = self._drzava()
        stran = int(a[3]) if len(a) > 3 and str(a[3]).isdigit() else 1
        izklopljeni = [str(x) for x in a[5]][:200] if len(a) > 5 and isinstance(a[5], list) else []
        izklopljeni_jeziki = [str(x) for x in a[7]][:100] if len(a) > 7 and isinstance(a[7], list) else []

        if self._niz(a, 1) == "twitch":
            # Zavihek Twitch: priljubljeni prenosi, kategorija (zvrst) ali iskanje kanalov (core/twitch.py).
            return dict(mc.twitch_katalog(self._niz(a, 0), self._niz(a, 2)), zvrsti=True)

        # Lastnik 10. 11. 2026 (kot TV): z izbranim »⚡ Usenet« sta mrezi Filmi in Serije filtrirani - vidno je samo, kar
        # indeksator ponuja v izdaji, ki jo ta naprava predvaja (core/usenet_filter). Mreza = vse razen strani.
        usenet = self._niz(a, 1, "vse") in ("film", "serija") and bool(getattr(mc, "samo_usenet", lambda: False)())
        mreza = json.dumps([a[i] if len(a) > i else None for i in (0, 1, 2, 4, 5, 7, 8)], sort_keys=True, default=str)

        def prikazi(rezultat, od_uporabnika=False):
            # Cesar noben vir ne predvaja, ne kazemo; ostalo iz dodatkov preverimo v ozadju (dogodek mediaNiNaVoljo).
            rezultat = mc.brez_nerazpolozljivih(rezultat)
            if isinstance(rezultat, dict):
                if usenet:
                    # Filter vira namesto preverbe dodatkov: o vidnosti odloci Usenet (TV filtrirani = samo pokazi).
                    rezultat = mc.usenet_filter_mreze.prikazi(
                        mreza, stran, rezultat, od_uporabnika,
                        ob_osvezitvi=lambda r: self.dogodek("mediaKatalogOsvezen", dict(
                            r, zvrsti=mc.zvrsti_filtrirajo(self._niz(a, 1, "vse"), izklopljeni))))
                else:
                    mc.preveri_razpolozljivost(rezultat.get("vnosi"), lambda idji: self.dogodek("mediaNiNaVoljo", {"idji": idji}))
                # Stran pokaze gumbe zvrsti samo, kadar izbira zvrsti katalog res filtrira.
                rezultat = dict(rezultat, zvrsti=mc.zvrsti_filtrirajo(self._niz(a, 1, "vse"), izklopljeni))
            return rezultat

        return prikazi(mc.catalog_hitro(
            self._niz(a, 0), self._niz(a, 1, "vse"), self._niz(a, 2), stran,
            ob_osvezitvi=lambda _kljuc, rezultat: self.dogodek("mediaKatalogOsvezen", prikazi(rezultat)),
            razvrsti=self._niz(a, 4), izklopljeni=izklopljeni, samo_lokalno=False,
            izklopljeni_jeziki=izklopljeni_jeziki,
            # Izbran jezik vsebine (poleg zvrsti); neznana koda v jedru ne velja.
            jezik=self._niz(a, 8)[:8],
            # Izbrana drzava radia (lastnik 15. 10. 2026); jedro sprejme samo kodo ISO s 2 crkama.
            drzava_radia=self._niz(a, 9)[:2]), od_uporabnika=True)

    def _radio_drzave(self, _a: list) -> Any:
        """Drzave za izbiro pri radiu: uporabnikova najprej, nato po stevilu postaj. Imena napise stran (Intl)."""
        drzava = (self.mc._drzava_uporabnika() or "").upper()
        try:
            vse = self.mc._zakoniti_viri.radio_drzave()
        except Exception:  # noqa: BLE001 - brez omrezja: izbira ostane samo »Vse drzave«
            vse = []
        return {"uporabnik": drzava, "drzave": sorted(vse, key=lambda d: d.get("id") != drzava)}

    def _predgrej(self, _a: list) -> Any:
        """Ob odprtju Medijskega centra v ozadju pripravi prve strani glavnih zavihkov (Glasba, Filmi, Serije, Radio,
        TV v zivo), da je klik na zavihek takoj (lastnik 14. 10. 2026: cakanje na katalog filmov in serij). Enkrat na
        10 minut; ze sveze poglede predpomnilnik vrne takoj, brez omrezja."""
        zdaj = time.time()
        if zdaj - getattr(self, "_predgreto", 0) < 600:
            return False
        self._predgreto = zdaj
        mc = self.mc
        mc.izbrana_drzava = self._drzava()

        def delo():
            for vrsta in ("film", "serija", "glasba", "radio", "tv-v-zivo"):
                try:
                    mc.catalog_hitro("", vrsta, "", 1)
                except Exception as napaka:  # noqa: BLE001
                    print("[Katalog] predgrevanje %s: %s" % (vrsta, napaka), flush=True)
        threading.Thread(target=delo, name="katalog-predgrej", daemon=True).start()
        return True

    def _isci_predpomnilnik(self, a: list) -> Any:
        return self.mc.isci_v_predpomnilniku(self._niz(a, 0), 8)

    def _podrobnosti(self, a: list) -> Any:
        return self.mc.details(self._niz(a, 0), self._drzava(), self._niz(a, 1, self.jezik()))

    def _watch_settings(self, a: list) -> Any:
        return self.mc.watch_country_settings(self._drzava(), self._niz(a, 0, self.jezik()))

    def _watch_country(self, a: list) -> Any:
        drzava = self._niz(a, 0, "auto").strip().upper()
        if drzava != "AUTO" and not re.fullmatch(r"[A-Z]{2}", drzava):
            raise ValueError("Neveljavna koda države.")
        self._spremeni_nastavitve(lambda d: d.update(media_watch_country="auto" if drzava == "AUTO" else drzava))
        return True

    def _sezona(self, a: list) -> Any:
        tmdb = int(a[0] or 0) if a else 0
        if not tmdb and len(a) > 2:
            # Serija s seznama M3U (brez TMDB): epizode iz kartice serije.
            return self.mc.season_seznama(self._niz(a, 2), int(a[1]) if len(a) > 1 else 1)
        return self.mc.season(tmdb, int(a[1]) if len(a) > 1 else 1)

    def _epizoda(self, a: list) -> Any:
        tmdb = int(a[0] or 0) if a else 0
        if not tmdb and len(a) > 4:
            return self.mc.epizoda_seznama(self._niz(a, 4), int(a[1]) if len(a) > 1 else 1, int(a[2]) if len(a) > 2 else 1)
        izid = self.mc.episode_item(tmdb, int(a[1]) if len(a) > 1 else 1,
                                    int(a[2]) if len(a) > 2 else 1, self._niz(a, 3))
        if not (isinstance(izid, dict) and izid.get("id")):
            print("[SafeerMedia] epizoda: ni toka", file=sys.stderr, flush=True)    # stran tega ne kaze
        return izid

    def _film(self, a: list) -> Any:
        return self.mc.movie_item(int(a[0]) if a else 0, self._niz(a, 1))

    def _razlicice(self, a: list) -> Any:
        """[id vnosa]: razlicice za seznam v podrobnostih (core/os_media.razlicice_naslova)."""
        return self.mc.razlicice_naslova(self._niz(a, 0))

    def _izberi_razlicico(self, a: list) -> bool:
        """[id vnosa, podpis]: rocna izbira se zapomni za ta naslov; podpis privzete izbiro pobrise."""
        return self.mc.izberi_razlicico(self._niz(a, 0), self._niz(a, 1))

    def _tv_izbira(self, a: list) -> Any:
        """[] -> drzave in jeziki kanalov javnih seznamov (na voljo, izbrano, drzava uporabnika); [drzave, jeziki] ->
        shrani izbiro (lastnik, 25. 10. 2026: privzeto drzava uporabnika in drzave z anglescino, ostalo vklopi v
        Virih)."""
        if len(a) >= 2 and isinstance(a[0], list) and isinstance(a[1], list):
            self.mc.nastavi_tv_izbiro([str(x) for x in a[0]][:300], [str(x) for x in a[1]][:200])
        return self.mc.tv_izbira_na_voljo()

    def _viri(self, _a: list) -> Any:
        # »vticniki«: ta most zna upravljati vticnike strežnika Jellyfin (stran sicer gumba ne pokaze).
        # Zasebnih dodatkov ni nikjer, dokler kategorija »Zasebno« ni vklopljena (stran pokaze le njihovo stevilo).
        # Naslov z geslom ali kljucem ne gre v podatke strani - samo prikaz (os_media.vir_za_stran, pregled 46, Ö8).
        mc = self.mc
        return [os_media.vir_za_stran(dict(v, vticniki=True) if v.get("ponudnik") == "jellyfin" else v)
                for v in mc.sources() if mc.zasebno or not mc.zaseben_streznik(v)]

    def _zasebno(self, a: list) -> dict:
        """Kategorija »Zasebno« (lastnik, 17. 10. 2026): [] -> stanje, [da] -> vklopi ali izklopi. Vrne
        {"vklopljeno", "skriti": stevilo zasebnih dodatkov}. Ob izklopu izginejo tudi shranjeni pogledi kategorije."""
        mc = self.mc
        if a:
            da = bool(a[0])
            self._spremeni_nastavitve(lambda d: d.update(media_zasebno=da))
            mc.zasebno = da
            if not da:
                mc.pozabi_zasebno_v_predpomnilniku()
        n = sum(1 for v in mc.sources() if mc.zaseben_streznik(v))
        return {"vklopljeno": bool(mc.zasebno), "skriti": n}

    def _zaseben_vnos(self, item: Any) -> bool:
        je = getattr(self.mc, "je_zaseben_vnos", None)
        return bool(je is not None and je(item))

    def _je_zaseben_opis(self) -> Callable[[dict], bool]:
        """Preverba za vnose polic: ali je naslov ponudil zaseben dodatek (tudi vnosi, shranjeni pred to izdajo)."""
        mc = self.mc
        if not hasattr(mc, "zaseben_streznik"):
            return lambda _d: False
        with mc._lock:
            strezniki = [s for s in mc._load().get("osebni_strezniki", []) if isinstance(s, dict)]
        zasebni = [s for s in strezniki if mc.zaseben_streznik(s)]
        if not zasebni:
            return lambda _d: False
        idji = tuple("stremio:%s:" % s.get("id") for s in zasebni)
        imena = {str(s.get("ime") or "") for s in zasebni} - {""}
        koreni = mc.zasebni_koreni()

        def je(d: dict) -> bool:
            ident = str(d.get("id") or "")
            if ident.startswith(idji) or str(d.get("vir") or "") in imena:
                return True
            return mc.je_zaseben_vnos(mc._dynamic_items.get(ident), koreni)
        return je

    def _dodaj_vir(self, a: list) -> Any:
        r = self.mc.add_source(self._niz(a, 0), self._niz(a, 1))
        # Cel naslov (geslo) ne gre nazaj strani (pregled 57, V7; enako kot sources()): vir_za_stran pusti samo prikaz.
        return dict(r, vir=os_media.vir_za_stran(r["vir"])) if isinstance(r, dict) and isinstance(r.get("vir"), dict) else r

    def _dodaj_streznik(self, a: list) -> Any:
        vrednosti = [str(v or "") for v in a[:5]] + [""] * 5
        return self.mc.add_server(*vrednosti[:5])

    def _odstrani_vir(self, a: list) -> Any:
        ident = self._niz(a, 0)
        skrivnosti: list = []
        try:   # geslo odstranjenega streznika in sifriran naslov dodatka z zetonom ne ostaneta v zbirki skrivnosti
            zapis = next((s for s in self.mc._load().get("osebni_strezniki", [])
                          if isinstance(s, dict) and s.get("id") == ident), {})
            skrivnosti = [str(zapis.get(k) or "") for k in ("secret_enc", "url_enc") if zapis.get(k)]
        except Exception:  # noqa: BLE001 - zapisa ni mogoce prebrati: ni kaj pozabiti
            skrivnosti = []
        ok = self.mc.remove_source(ident)
        if ok:
            try:   # Grok 19, M1: naslov, ki ga nedokoncan prehod se potrebuje, ostane do konca prehoda
                ohrani = self.mc.skrivnosti_v_prehodu()
            except Exception:  # noqa: BLE001
                ohrani = set()
            for skrivnost in skrivnosti:
                if skrivnost not in ohrani:
                    pozabi(skrivnost)
        return ok

    def _osvezi_vir(self, a: list) -> Any:
        ident = self._niz(a, 0)
        return self.mc.refresh_source(ident) if ident else self.mc.refresh_all()

    def _odpri_kategorijo(self, a: list) -> Any:
        """[vrsta kataloga]: uporabnik je s klikom odprl kategorijo (TV v zivo ...); viri iz ozjega kroga te kategorije se
        prvic povezejo (pregled 68, Ą4). Samo klik na zavihek - ne obnova zaslona ob zagonu."""
        return self.mc.odpri_kategorijo(self._niz(a, 0))

    def _odpri_vir(self, a: list) -> Any:
        """[id vira]: uporabnik je odprl ta vir (vir iz ozjega kroga se prvic poveze samo tako; pregled 68, Ą4)."""
        return self.mc.odpri_vir(self._niz(a, 0))

    def _potrdi_opozorilo(self, a: list) -> Any:
        """[id vira]: opozorila o deljenem geslu vira ne pokazemo vec; `*`: splosnega za izbrisane vire."""
        return self.mc.potrdi_opozorilo_deljeno(self._niz(a, 0))

    def _opozorila_virov(self, _a: list) -> Any:
        """[]: splosna opozorila Virov ({"izbrisani": bool})."""
        return self.mc.opozorila_virov()

    def _javni_seznam(self, a: list) -> Any:
        """[id vira, true/false]: uporabnik oznaci seznam IPTV kot javni brezplacni (brez racuna) ali oznako umakne."""
        return self.mc.nastavi_javni_seznam(self._niz(a, 0), len(a) > 1 and a[1] is True)

    def _odkrij_dlna(self, _a: list) -> Any:
        return media_servers.odkrij_dlna()

    # ------------------------------------------------------------------ vticniki strežnika Jellyfin
    @staticmethod
    def _jf_napaka(napaka: Exception) -> dict:
        if isinstance(napaka, jellyfin_vticniki.NapakaJellyfin):
            koda = napaka.koda
        elif isinstance(napaka, RuntimeError):
            koda = "skrivnost"      # zbirka skrivnosti zaklenjena ali brez gesla (razkrij)
        elif isinstance(napaka, ValueError):
            koda = "neveljavno"     # strežnika ni (vec) med viri
        else:
            koda = "omrezje"
        return {"ok": False, "napaka": koda}

    def _jf_vticniki(self, a: list) -> Any:
        """[id strežnika] -> namesceni vticniki, katalog, repozitoriji, priporoceno (samo branje za ne-skrbnika)."""
        try:
            base, zeton = self.mc.jellyfin_dostop(self._niz(a, 0))
            return jellyfin_vticniki.stanje(base, zeton)
        except Exception as napaka:  # noqa: BLE001 - stran pove razlog, ne sklad klicev
            return self._jf_napaka(napaka)

    def _jf_vticnik(self, a: list) -> Any:
        """[id strežnika, "vklopi" | "izklopi" | "odstrani", id vticnika, razlicica]."""
        dejanje = self._niz(a, 1)
        if dejanje not in ("vklopi", "izklopi", "odstrani"):
            return {"ok": False, "napaka": "neveljavno"}
        try:
            base, zeton = self.mc.jellyfin_dostop(self._niz(a, 0))
            if dejanje == "odstrani":
                return jellyfin_vticniki.odstrani(base, zeton, self._niz(a, 2), self._niz(a, 3))
            return jellyfin_vticniki.preklopi(base, zeton, self._niz(a, 2), self._niz(a, 3), dejanje == "vklopi")
        except Exception as napaka:  # noqa: BLE001
            return self._jf_napaka(napaka)

    def _jf_namesti(self, a: list) -> Any:
        """[id strežnika, ime paketa, guid, naslov repozitorija]."""
        try:
            base, zeton = self.mc.jellyfin_dostop(self._niz(a, 0))
            return jellyfin_vticniki.namesti(base, zeton, self._niz(a, 1), self._niz(a, 2), self._niz(a, 3))
        except Exception as napaka:  # noqa: BLE001
            return self._jf_napaka(napaka)

    def _jf_zagon(self, a: list) -> Any:
        """[id strežnika] -> ponovni zagon; napredek gre strani kot dogodek mediaJellyfinZagon {streznik, faza, sekund}."""
        ident = self._niz(a, 0)
        try:
            base, zeton = self.mc.jellyfin_dostop(ident)
            izid = jellyfin_vticniki.ponovni_zagon(
                base, zeton, lambda faza, sekund: self.dogodek("mediaJellyfinZagon", {"streznik": ident, "faza": faza,
                                                                                      "sekund": sekund}))
        except Exception as napaka:  # noqa: BLE001
            return self._jf_napaka(napaka)
        if izid.get("ok"):
            self.mc.streznik_spremenjen(ident)      # novi vticniki (kanali, metapodatki) se pokazejo v katalogu
        return izid

    # ------------------------------------------------------------------ prilagojen meni (skriti zavihki in viri)
    #: Kljuc skritega predmeta leve navigacije: "kat:<zavihek>", "vir:<id vira>" ali "polica:<id police>" (samodejni, nazadnje) ("vir:mape" = Ta racunalnik).
    _SKRITO = re.compile(r"^(?:kat|vir|polica):[\w:.\-]{1,200}$")
    NAJVEC_SKRITIH = 300

    def _skriti(self) -> list:
        vrednost = self._nastavitve().get("media_skrito")
        if not isinstance(vrednost, list):
            return []
        return sorted({str(k) for k in vrednost if self._SKRITO.match(str(k)) and str(k) != "kat:domov"})[:self.NAJVEC_SKRITIH]

    def _skrito(self, _a: list) -> list:
        """Kaj je uporabnik skril iz leve navigacije Medijskega centra (skupno glavnemu oknu in Safeer Playerju)."""
        return self._skriti()

    # ------------------------------------------------------------------ lastni vgrajeni viri
    def _vgr_meritve(self):
        """Meritve odziva gostiteljev (ista zbirka kot za razlicice toka, core/meritve_virov.py); domen groženj in
        oglasov ne merimo (Scit - za njih velja »ni dosegljiv«)."""
        meritve = self.mc._meritve
        if meritve._blokirano is None:
            from . import adblock

            def blokirano(naslov: str) -> bool:
                try:
                    return adblock.is_threat_domain(naslov) or adblock.is_ad_domain(naslov)
                except Exception:  # noqa: BLE001
                    return False
            meritve._blokirano = blokirano
        return meritve

    def _vgr_izmeri(self, viri: list, samo_zastarele: bool = True) -> None:
        """Meritve virov v ozadju; ko se dosegljivost spremeni, stran osvezi seznam in gumbe (dogodek)."""
        naslovi = [v["url"] for v in viri if v.get("vrsta") == "url" and v.get("vklopljen", True)]
        self._vgr_meritve().izmeri_v_ozadju(naslovi, samo_zastarele=samo_zastarele,
                                            ob_koncu=lambda _sp: self.dogodek("mediaVgrajeniMeritve", None))

    def _vgr_seznam(self, _a: list) -> dict:
        """Ob odprtju Medijskega centra: seznam z meritvami; zastarele meritve se osvezijo v ozadju."""
        d = self._nastavitve()
        viri = os_vgrajeni_viri.seznam(d)
        meritve = self._vgr_meritve()
        self._vgr_izmeri(viri)
        return {"viri": [os_vgrajeni_viri.javni(v, meritve) for v in viri],
                "obvestilo": bool(d.get(os_vgrajeni_viri.KLJUC_OBVESTILA)),
                "ploscice": [p for p in os_vgrajeni_viri.ploscice(viri) if not meritve.nedosegljiv(p["url"])]}

    def _vgr_osvezi(self, a: list) -> bool:
        """[vse]: vsakih 15 min (nedosegljivi) ali ob spremembi omrezja (vse=True) - meritve v ozadju."""
        self._vgr_izmeri(os_vgrajeni_viri.seznam(self._nastavitve()), samo_zastarele=not (a and a[0] is True))
        return True

    def _vgr_shrani(self, a: list) -> dict:
        """[vnos]: doda ali spremeni vir; napaka je koda za besedilo strani (vgrNapaka_<koda>). Gostitelja izmerimo
        takoj v ozadju - ob prvem predvajanju je meritev ze tu."""
        vnos = a[0] if a and isinstance(a[0], dict) else {}
        izid: dict = {}

        def sprememba(d: dict) -> None:
            izid["vir"] = os_vgrajeni_viri.shrani(d, vnos)
        try:
            self._spremeni_nastavitve(sprememba)
        except os_vgrajeni_viri.NapakaVira as napaka:
            return {"ok": False, "napaka": napaka.koda}
        self._vgr_izmeri([izid["vir"]], samo_zastarele=False)
        return {"ok": True, "vir": os_vgrajeni_viri.javni(izid["vir"], self._vgr_meritve())}

    def _vgr_odstrani(self, a: list) -> bool:
        izid = []
        self._spremeni_nastavitve(lambda d: izid.append(os_vgrajeni_viri.odstrani(d, self._niz(a, 0))))
        return bool(izid and izid[0])

    def _vgr_preizkusi(self, a: list) -> dict:
        try:
            return dict(os_vgrajeni_viri.preizkusi(a[0] if a and isinstance(a[0], dict) else {}), ok=True)
        except os_vgrajeni_viri.NapakaVira as napaka:
            return {"ok": False, "napaka": napaka.koda}

    def _vgr_obvestilo(self, _a: list) -> bool:
        """Uporabnik je potrdil obvestilo »na lastno odgovornost« (enkrat, ob prvem viru)."""
        self._spremeni_nastavitve(lambda d: d.update({os_vgrajeni_viri.KLJUC_OBVESTILA: True}))
        return True

    def _vgr_moznosti(self, a: list) -> list:
        """[vnos, sezona, epizoda]: gumbi »Predvajaj prek« za eno (ze zdruzeno) kartico - viri ne dodajo kartic;
        nedosegljivih ni, najhitrejsi (ali rocno izbran) je prvi."""
        item = a[0] if a and isinstance(a[0], dict) else {}
        sezona, epizoda = (a[1] if len(a) > 1 else 0), (a[2] if len(a) > 2 else 0)
        d = self._nastavitve()
        izbire = d.get(os_vgrajeni_viri.KLJUC_IZBIRE) if isinstance(d.get(os_vgrajeni_viri.KLJUC_IZBIRE), dict) else {}
        izbira = str(izbire.get(os_vgrajeni_viri.kljuc_naslova(item, sezona, epizoda)) or "")
        return os_vgrajeni_viri.moznosti_za(os_vgrajeni_viri.seznam(d), item, sezona, epizoda,
                                            self._vgr_meritve(), izbira)

    def _vgr_izbira(self, a: list) -> bool:
        """[vnos, sezona, epizoda, id vira]: uporabnik je rocno izbral vir za ta naslov."""
        item = a[0] if a and isinstance(a[0], dict) else {}
        kljuc = os_vgrajeni_viri.kljuc_naslova(item, a[1] if len(a) > 1 else 0, a[2] if len(a) > 2 else 0)
        vid = self._niz(a, 3)
        if not kljuc or not any(v["id"] == vid for v in os_vgrajeni_viri.seznam(self._nastavitve())):
            return False
        self._spremeni_nastavitve(lambda d: os_vgrajeni_viri.zapomni_izbiro(d, kljuc, vid))
        return True

    def _vgr_preveri(self, a: list) -> bool:
        """[naslov]: hitra preverba tik pred odprtjem (en vzorec). False: stran tiho izbere naslednji najhitrejsi vir."""
        naslov = self._niz(a, 0)
        try:
            os_vgrajeni_viri.preveri_naslov(naslov)
        except os_vgrajeni_viri.NapakaVira:
            return False
        meritve = self._vgr_meritve()
        z = meritve.izmeri(naslov, vzorcev=1)
        if z is None:                       # gostitelja ze meri druga nit: velja zadnja meritev
            return not meritve.nedosegljiv(naslov)
        if not z.get("ok"):
            self.dogodek("mediaVgrajeniMeritve", None)
        return bool(z.get("ok"))

    def _vgr_knjiznica(self, a: list) -> str:
        return os_vgrajeni_viri.knjiznica(self._niz(a, 0))

    def _skrij(self, a: list) -> list:
        """[kljuc, da]: skrij ali spet pokazi zavihek oziroma vir v navigaciji. Samo videz menija - podatki, viri in
        iskanje ostanejo nespremenjeni. Domov se ne da skriti."""
        k, da = self._niz(a, 0), bool(a[1]) if len(a) > 1 else True
        if not self._SKRITO.match(k) or k == "kat:domov":
            raise ValueError("Neveljaven predmet menija.")
        def sprememba(d: dict) -> None:
            # Skriti iz istega branja kot zapis (pod zaklepom): hkraten klic iz druge niti se ne izgubi.
            skrito = {str(x) for x in (d.get("media_skrito") if isinstance(d.get("media_skrito"), list) else [])
                      if self._SKRITO.match(str(x)) and str(x) != "kat:domov"}
            if da:
                skrito.add(k)
            else:
                skrito.discard(k)
            d["media_skrito"] = sorted(skrito)[:self.NAJVEC_SKRITIH]
        self._spremeni_nastavitve(sprememba)
        izid = self._skriti()
        self._sprosti_skrito(set(izid))
        self.dogodek("mediaSkrito", izid)          # drugo okno (glavno ali Safeer Player) se uskladi takoj
        return izid

    def _sprosti_skrito(self, skrito: set) -> None:
        """Skrita polica ne drzi vec podatkov v pomnilniku (samodejni seznami, police odkrivanja); ob ponovnem vklopu se
        nalozijo znova."""
        if "polica:samodejni" in skrito:
            with self._zaklep:
                self._samodejni.update(seznami=[], cas=0.0)
            self._samodejni_vnosi = {}
        with self._odkr_pogoj:
            self._odkr["skrito"] = skrito
            for ime in [k for k in self._odkr["vir"] if self._odkrij_skrita(k, skrito)]:
                self._odkr["vir"].pop(ime, None)

    # ------------------------------------------------------------------ samodejni seznami (core/samodejni_seznami.py)
    _NASLOVNICE = ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")

    def _naslovnica_mape(self, mapa: Path, predpomnilnik: dict) -> str:
        """Prava naslovnica albuma v mapi (cover.jpg, folder.jpg ...), ce obstaja; brez nje kartica pokaze znak."""
        kljuc = str(mapa)
        if kljuc not in predpomnilnik:
            najdeno = ""
            try:
                imena = {p.name.casefold(): p for p in mapa.iterdir() if p.is_file()}
                najdeno = next((imena[i].as_uri() for i in self._NASLOVNICE if i in imena), "")
            except OSError:
                pass
            predpomnilnik[kljuc] = najdeno
        return predpomnilnik[kljuc]

    @staticmethod
    def _oznake_datoteke(pot: str) -> tuple:
        """(izvajalec, zvrst) iz oznak datoteke, ce je mutagen namescen; sicer prazno (izvajalec iz imena datoteke)."""
        try:
            from mutagen import File as MutagenFile
            oznake = MutagenFile(pot, easy=True) or {}
            prvi = lambda *imena: next((str(oznake.get(i)[0]) for i in imena if oznake.get(i)), "")  # noqa: E731
            return prvi("artist", "albumartist"), prvi("genre")
        except Exception:  # noqa: BLE001 - brez mutagena ali pokvarjena datoteka: ime datoteke
            return "", ""

    def _zberi_skladbe(self) -> list:
        """Vsa uporabnikova glasba za samodejne sezname: krajevna knjiznica, skladbe osebnih streznikov (Navidrome,
        Funkwhale, Jellyfin, DLNA ...) in skladbe iz kataloga, ki jih je predvajal. Stevci predvajanj iz knjiznice in
        core/os_police.py. Bere disk in omrezje - samo v ozadni niti."""
        skladbe, vnosi, naslovnice = [], {}, {}
        oznake = getattr(self, "_oznake", {})
        try:
            for v in self.lokalna.glasba(3000):
                if not v["naVoljo"]:
                    continue
                pot = Path(v["pot"])
                try:
                    kljuc_oznak = (str(pot), int(pot.stat().st_mtime))
                except OSError:
                    continue
                if kljuc_oznak not in oznake:
                    oznake[kljuc_oznak] = self._oznake_datoteke(str(pot))
                izvajalec, zanr = oznake[kljuc_oznak]
                ime = str(v.get("ime") or pot.stem)
                izvajalec = izvajalec or samodejni_seznami.izvajalec_iz_imena(pot.name)
                if izvajalec and ime.casefold().startswith(izvajalec.casefold()):
                    ime = re.sub(r"^\s*[-–—]\s*", "", ime[len(izvajalec):]) or ime
                skladbe.append({"id": "pot:" + str(pot), "naslov": ime, "izvajalec": izvajalec, "zanr": zanr,
                                "slika": self._naslovnica_mape(pot.parent, naslovnice), "pot": str(pot), "url": pot.as_uri(),
                                "dodano": v.get("dodano"), "zadnjic": v.get("zadnjic"), "n": v.get("predvajanj"),
                                "sekund": v.get("trajanje")})
        except Exception as e:  # noqa: BLE001 - zaklenjena baza ne ustavi ostalih virov
            print("[SafeerMedia] samodejni seznami (knjiznica): %s" % type(e).__name__, flush=True)
        self._oznake = dict(list(oznake.items())[-5000:])
        stevci = {}
        for k, v in self.police.predvajanja().items():
            m = v.get("m") if isinstance(v.get("m"), dict) else {}
            if str(m.get("vrsta") or "") in os_police.ZVOCNE and m.get("id") and m.get("naslov"):
                stevci[str(m["id"])] = (int(v.get("n") or 0), int(v.get("t") or 0))
                if str(m.get("url") or "").startswith(("http://", "https://")):
                    skladbe.append({"id": str(m["id"]), "naslov": m["naslov"], "izvajalec": m.get("izvajalec"), "slika": m.get("slika"),
                                    "url": m["url"], "n": v.get("n"), "zadnjic": v.get("t")})
                    vnosi[str(m["id"])] = {"id": str(m["id"]), "naslov": m["naslov"], "izvajalec": m.get("izvajalec") or "",
                                           "slika": m.get("slika") or "", "vrsta": "glasba", "url": m["url"]}
        osebni = getattr(self.mc, "_personal_items", None)
        if osebni is not None:
            try:
                for item in osebni(""):
                    if not isinstance(item, dict) or item.get("vrsta") != "glasba" or not item.get("id") or not item.get("url"):
                        continue
                    n, t = stevci.get(str(item["id"]), (0, 0))
                    if str(item["url"]).startswith("stremio:") and not n:
                        # Katalog dodatka Stremio (npr. Flix-Music) ni uporabnikova glasba in pogosto nima toka: na
                        # testnem PC 14. 10. 2026 je bil »Odkrij« iz 25 takih vnosov in nobeden ni zaigral (ni_toka).
                        # Steje samo, kar je uporabnik ze predvajal.
                        continue
                    zanri = item.get("zanri")
                    skladbe.append({"id": str(item["id"]), "naslov": item.get("naslov"), "izvajalec": item.get("izvajalec"),
                                    "zanr": ", ".join(str(z) for z in zanri) if isinstance(zanri, list) else zanri,
                                    "slika": item.get("slika"), "url": item["url"], "n": n, "zadnjic": t,
                                    "sekund": item.get("trajanje")})
                    vnosi[str(item["id"])] = item
            except Exception as e:  # noqa: BLE001 - nedosegljiv streznik ne ustavi knjiznice
                print("[SafeerMedia] samodejni seznami (strezniki): %s" % type(e).__name__, flush=True)
        self._samodejni_vnosi = vnosi
        return skladbe

    def izracunaj_samodejne(self) -> list:
        skladbe = self._zberi_skladbe()
        seznami = samodejni_seznami.sestavi(skladbe, time.time())
        # Zvrsti izvajalcev za »Nazadnje predvajano« (podoben seznam ob koncu): majhen zemljevid, ne vse skladbe.
        self._izvajalci_zvrsti = (time.time(), nazadnje_predvajano.zemljevid_izvajalcev(skladbe))
        with self._zaklep:
            spremenjeno = samodejni_seznami.povzetek(seznami) != samodejni_seznami.povzetek(self._samodejni["seznami"])
            self._samodejni.update(seznami=seznami, cas=time.time())
        if spremenjeno:
            self.dogodek("mediaSamodejniOsvezeni", None)
        return seznami

    def _samodejni_seznami(self, _a: list) -> dict:
        """Povzetek samodejnih seznamov iz predpomnilnika; starejse od 10 minut se v ozadju izracuna znova (stran dobi
        dogodek »mediaSamodejniOsvezeni«, ko so novi)."""
        with self._zaklep:
            star = time.time() - self._samodejni["cas"] >= samodejni_seznami.OSVEZI_S
            racuna = self._samodejni["racunam"]
            if star and not racuna:
                self._samodejni["racunam"] = racuna = True
            else:
                star = False
            seznami = samodejni_seznami.povzetek(self._samodejni["seznami"])

        def delo():
            try:
                self.izracunaj_samodejne()
            except Exception as e:  # noqa: BLE001
                print("[SafeerMedia] samodejni seznami: %s" % e, flush=True)
            finally:
                with self._zaklep:      # tudi po napaki (streznik ne odgovori): naslednji poskus cez 10 minut
                    self._samodejni.update(racunam=False, cas=time.time())
        if star:
            threading.Thread(target=delo, name="samodejni-seznami", daemon=True).start()
        return {"seznami": seznami, "racuna": racuna}

    def _najdi_samodejni(self, ident: str) -> Optional[dict]:
        with self._zaklep:
            return next((x for x in self._samodejni["seznami"] if x["id"] == ident), None)

    @staticmethod
    def _id_lokalne(pot: str) -> str:
        import hashlib
        return "samodejno-lokalno:" + hashlib.sha1(pot.encode("utf-8"), usedforsecurity=False).hexdigest()[:20]

    def _samodejni_seznam(self, a: list) -> dict:
        """Skladbe samodejnega seznama kot vnosi kataloga (vrsta predvajanja na strani, predvajanje kot katalog)."""
        sz = self._najdi_samodejni(self._niz(a, 0))
        if not sz:
            return {"vnosi": []}
        vnosi, mc = [], self.mc
        izvorni = getattr(self, "_samodejni_vnosi", {})
        for s in sz["skladbe"]:
            if s["pot"]:
                vnos = {"id": self._id_lokalne(s["pot"]), "naslov": s["naslov"], "izvajalec": s["izvajalec"], "slika": s["slika"],
                        "vrsta": "glasba", "url": s["url"], "pot": s["pot"], "vir": ""}
            else:
                vnos = dict(izvorni.get(s["id"]) or {"id": s["id"], "naslov": s["naslov"], "izvajalec": s["izvajalec"],
                                                       "slika": s["slika"], "vrsta": "glasba", "url": s["url"]})
            # Bogatejsi vnos kataloga (glave, referer, razlicice) ostane: skrcen vnos s seznama ga ne sme nadomestiti,
            # sicer poznejse predvajanje odpove (pregled 14. 10. 2026).
            vnos = mc._dynamic_items.setdefault(vnos["id"], vnos)
            vnosi.append({k: vnos.get(k) for k in ("id", "naslov", "izvajalec", "slika", "vrsta", "vir")})
        return self._oznaci_zive({"id": sz["id"], "vnosi": vnosi})

    def _samodejni_shrani(self, a: list) -> dict:
        """»Shrani kot seznam«: samodejni seznam postane navaden seznam predvajanja (se ne spreminja vec)."""
        sz = self._najdi_samodejni(self._niz(a, 0))
        if not sz:
            return {"napaka": "ni_mogoce"}
        # Skladba osebnega streznika ima v naslovu prijavo (api_key, u/t/s): seznam hrani id streznika, naslov brez
        # prijave zapise MediaCenter._seznami_pisi, prijavo doda ob predvajanju (MediaCenter.s_prijavo).
        skladbe = [dict({"naslov": s["naslov"], "izvajalec": s["izvajalec"], "slika": s["slika"], "sekund": s["sekund"],
                         "url": s["url"]}, **({"streznik": media_servers.streznik_iz_id(s["id"])}
                                             if media_servers.streznik_iz_id(s["id"]) else {}))
                   for s in sz["skladbe"] if s["url"]]
        return self.mc.shrani_seznam(self._niz(a, 1), skladbe)

    # ------------------------------------------------------------------ nazadnje predvajano (core/nazadnje_predvajano.py)
    def _nazadnje(self, a: list) -> Any:
        """["zapomni", izvor, mesto, skladba, skupaj, red, samodejno] | ["nadaljuj"] | ["naslednji"] | ["zivo", id]."""
        dejanje = self._niz(a, 0)
        if dejanje == "zapomni":
            arg = (list(a) + [None] * 7)[1:7]
            return self.nazadnje.zapomni(arg[0], arg[1], arg[2], arg[3], arg[4], bool(arg[5]))
        if dejanje == "nadaljuj":
            return self._nazadnje_nadaljuj()
        if dejanje == "naslednji":
            return self._nazadnje_naslednji()
        if dejanje == "zivo":
            return self.nazadnje.oznaci_zivo(self._niz(a, 1))
        return None

    def _nazadnje_vnosi(self, izvor: dict) -> list:
        """Skladbe seznama kot vnosi kataloga; prazno, ce seznama ni vec ali ga ni mogoce prebrati (tiho, sled)."""
        try:
            if izvor["tip"] == "seznam":
                sz = self.mc.seznam(izvor["ref"])
            elif izvor["tip"] == "samodejni":
                if not self._samodejni["seznami"]:
                    self.izracunaj_samodejne()        # po zagonu se niso izracunani (Nadaljuj pred odprtjem Glasbe)
                sz = self._samodejni_seznam([izvor["ref"]])
            else:
                sz = self.mc.yt_seznam(izvor["ref"], int(izvor.get("racun") or 0))
        except Exception as e:  # noqa: BLE001 - omrezje, potekla prijava
            print("[SafeerMedia] nazadnje predvajano: seznama ni mogoce prebrati (%s)" % type(e).__name__,
                  file=sys.stderr, flush=True)
            return []
        vnosi = self._oznaci_zive(sz).get("vnosi") if isinstance(sz, dict) else None
        return [v for v in vnosi if isinstance(v, dict) and v.get("id")] if isinstance(vnosi, list) else []

    def _nazadnje_javno(self) -> Optional[dict]:
        """Za Domov: zadnji seznam, ce ga je se mogoce predvajati. Izbrisanega ne kazemo (in ga pozabimo)."""
        z = self.nazadnje.zadnji()
        if not z:
            return None
        izvor = z["izvor"]
        ni_vec = False
        if izvor["tip"] == "seznam":
            try:
                with self.mc._lock:          # samo imena (brez ovitkov in prijav streznikov - Domov se nalaga hitro)
                    ni_vec = izvor["ref"] not in {x.get("ime") for x in self.mc._seznami_beri()}
            except Exception:  # noqa: BLE001 - seznamov ni mogoce prebrati: ne pozabimo
                ni_vec = False
        elif izvor["tip"] == "samodejni":
            with self._zaklep:
                seznami = list(self._samodejni["seznami"])
            ni_vec = bool(seznami) and not any(x["id"] == izvor["ref"] for x in seznami)
        if ni_vec:
            self.nazadnje.pozabi()
            return None
        red = z.get("red") or []
        # poz: kje v vrstnem redu predvajanja je uporabnik ostal (ob »Nakljucno« premesan red, sicer mesto na seznamu).
        return dict({k: z[k] for k in ("izvor", "mesto", "skupaj", "skladba", "pozicija", "cas")},
                    poz=red.index(z["mesto"]) if z["mesto"] in red else z["mesto"])

    def _nazadnje_nadaljuj(self) -> dict:
        """»Nadaljuj« na Domov: skladbe seznama, skladba in mesto v njej, kjer je uporabnik ostal."""
        z = self.nazadnje.zadnji()
        if not z:
            return {}
        vnosi = self._nazadnje_vnosi(z["izvor"])
        if not vnosi:
            # Seznama ni vec: brez sporocila uporabniku (lastnik 18. 10. 2026), Domov ga ne kaze vec.
            print("[SafeerMedia] nazadnje predvajano: seznama ni vec", file=sys.stderr, flush=True)
            self.nazadnje.pozabi()
            return {}
        ident = (z.get("skladba") or {}).get("id")
        mesto = next((i for i, v in enumerate(vnosi) if v["id"] == ident), None)
        pozicija = int(z.get("pozicija") or 0) if mesto is not None else 0
        if mesto is None:
            mesto = min(int(z.get("mesto") or 0), len(vnosi) - 1)
        self._nadaljuj_enkrat = (vnosi[mesto]["id"], pozicija) if pozicija >= 5 else None
        red = z.get("red") if len(z.get("red") or []) == len(vnosi) else []
        return {"izvor": z["izvor"], "vnosi": vnosi, "mesto": mesto, "pozicija": pozicija, "red": red}

    def _nazadnje_naslednji(self) -> dict:
        """Seznam je odigran do konca: najblizji po zvrsti (core/nazadnje_predvajano.izberi), brez ze slisanih skladb."""
        z = self.nazadnje.zadnji()
        if not z:
            return {}
        skrit_samodejni = "polica:samodejni" in set(self._skriti())
        with self._zaklep:
            seznami = list(self._samodejni["seznami"])
            svezi = time.time() - self._samodejni["cas"] < samodejni_seznami.OSVEZI_S
        cas_izv, izvajalci = getattr(self, "_izvajalci_zvrsti", (0.0, {}))
        if not (svezi and time.time() - cas_izv < samodejni_seznami.OSVEZI_S and (seznami or skrit_samodejni)):
            # Ni svezih podatkov (Glasba ali Domov dolgo ni bil odprt): preberemo uporabnikovo glasbo zdaj.
            try:
                vse = self._zberi_skladbe()
            except Exception as e:  # noqa: BLE001 - zaklenjena baza: brez zvrsti odlocajo izvajalci in zgodovina
                print("[SafeerMedia] nazadnje predvajano (zvrsti): %s" % type(e).__name__, file=sys.stderr, flush=True)
                vse = []
            izvajalci = nazadnje_predvajano.zemljevid_izvajalcev(vse)
            self._izvajalci_zvrsti = (time.time(), izvajalci)
            if not skrit_samodejni and vse:
                seznami = samodejni_seznami.sestavi(vse, time.time())
                with self._zaklep:
                    self._samodejni.update(seznami=seznami, cas=time.time())
        kandidati = []
        try:
            with self.mc._lock:
                surovi = list(self.mc._seznami_beri())
            for x in surovi:
                skladbe = [s for s in x["skladbe"] if isinstance(s, dict)]
                slike = [str(s.get("slika") or "") for s in skladbe if s.get("slika")][:4]
                kandidati.append({"kljuc": "seznam:" + x["ime"], "zanr": "", "skladbe": skladbe,
                                  "izvor": {"tip": "seznam", "ref": x["ime"], "ime": x["ime"], "slike": slike}})
        except Exception as e:  # noqa: BLE001
            print("[SafeerMedia] nazadnje predvajano (seznami): %s" % type(e).__name__, file=sys.stderr, flush=True)
        if not skrit_samodejni:
            for x in seznami:
                kandidati.append({"kljuc": "samodejni:" + x["id"], "zanr": x["ime"] if x["vrsta"] == "zanr" else "",
                                  "skladbe": x["skladbe"],
                                  "izvor": {"tip": "samodejni", "ref": x["id"], "vrsta": x["vrsta"], "ime": x["ime"],
                                            "slike": x["slike"]}})
        izteklo = next((dict(k, kljuc=z["kljuc"]) for k in kandidati if k["kljuc"] == z["kljuc"]), None)
        if izteklo is None:                              # seznam racuna YouTube: skladbe iz njegovih vnosov
            izteklo = {"kljuc": z["kljuc"], "zanr": "", "skladbe": self._nazadnje_vnosi(z["izvor"])}
        slisane = {nazadnje_predvajano.kljuc_skladbe(s) for s in izteklo["skladbe"]}
        izkljuci = set(z.get("veriga") or [])
        for _ in range(3):
            izbran = nazadnje_predvajano.izberi(izteklo, kandidati, izvajalci, self.nazadnje.zgodovina(), izkljuci)
            if izbran is None and izkljuci:
                izkljuci = set()                         # veriga je obsla vse sezname: zacne se znova
                izbran = nazadnje_predvajano.izberi(izteklo, kandidati, izvajalci, self.nazadnje.zgodovina())
            if izbran is None:
                return {}
            vnosi = [v for v in self._nazadnje_vnosi(nazadnje_predvajano.cisti_izvor(izbran["izvor"]))
                     if nazadnje_predvajano.kljuc_skladbe(v) not in slisane]
            if vnosi:
                # Dnevnik brez imen seznamov (vsebina ostane na napravi): samo podobnost.
                print("[SafeerMedia] nazadnje predvajano: nadaljujem s podobnim seznamom (podobnost %.2f)"
                      % izbran["podobnost"], file=sys.stderr, flush=True)
                return {"izvor": nazadnje_predvajano.cisti_izvor(izbran["izvor"]), "vnosi": vnosi,
                        "podobnost": izbran["podobnost"]}
            izkljuci.add(izbran["kljuc"])                # seznama ni mogoce prebrati: naslednji najblizji
        return {}

    # ------------------------------------------------------------------ seznami predvajanja
    def _seznami(self, _a: list) -> Any:
        self.uskladi_sezname()
        return self.mc.seznami()

    def _seznam(self, a: list) -> Any:
        return self._oznaci_zive(self.mc.seznam(self._niz(a, 0)))

    def _oznaci_zive(self, sz: Any) -> Any:
        """Skladbe s seznama, ki so se izkazale za prenos v zivo: stran jih oznaci »V zivo«, samodejni prehod preskoci."""
        zivi = self.nazadnje.zivi()
        if zivi and isinstance(sz, dict) and isinstance(sz.get("vnosi"), list):
            sz = dict(sz, vnosi=[dict(v, v_zivo=True) if isinstance(v, dict) and v.get("id") in zivi else v
                                 for v in sz["vnosi"]])
        return sz

    def _uvozi_seznam(self, a: list) -> Any:
        izid = self.mc.uvozi_seznam(self._niz(a, 0))
        if isinstance(izid, dict) and izid.get("ime"):
            # Skladbam brez posnetka (Spotify) posnetke poiscemo v ozadju; ko so, pogled dobi slike skladb.
            self.mc.poisci_posnetke(izid["ime"], ob_koncu=lambda ime: self.dogodek("mediaSeznamOsvezen", {"ime": ime}))
        return izid

    def _yt_racun(self, _a: list) -> Any:
        return self.mc.yt_stanje()

    @staticmethod
    def _racun_iz(a: list, i: int) -> int:
        try:
            return max(0, min(9, int(a[i]))) if len(a) > i else 0
        except (TypeError, ValueError):
            return 0

    def _yt_seznam(self, a: list) -> Any:
        return self._oznaci_zive(self.mc.yt_seznam(self._niz(a, 0), self._racun_iz(a, 1)))

    def _yt_shrani(self, a: list) -> Any:
        return self.mc.yt_shrani(self._niz(a, 0), self._racun_iz(a, 1), self._niz(a, 2))

    def _twitch_racun(self, _a: list) -> Any:
        return self.mc.twitch_stanje()

    def _twitch_posnetki(self, a: list) -> Any:
        return self.mc.twitch_posnetki(self._niz(a, 0))

    def _twitch_kakovost(self, a: list) -> Any:
        """Brez argumenta: trenutna izbira; z argumentom ("auto", "720", "audio_only" ...) jo shrani."""
        tw = self.mc.twitch
        return tw.nastavi_kakovost(self._niz(a, 0)) if a else tw.kakovost()
    def _sp_stanje(self, _a: list) -> Any:
        return self.mc.spotify.stanje()

    def _sp_seznami(self, _a: list) -> Any:
        return self.mc.spotify.seznami()

    def _sp_seznam(self, a: list) -> Any:
        return self.mc.sp_seznam(self._niz(a, 0), self._niz(a, 1)[:60])

    def _sp_shrani(self, a: list) -> Any:
        return self.mc.sp_shrani(self._niz(a, 0))

    def _sp_prijava(self, _a: list) -> Any:
        return self.mc.spotify.prijava()

    def _sp_prijava_splet(self, _a: list) -> Any:
        return self.mc.spotify.prijava_iz_spleta()

    def _sp_odjava(self, _a: list) -> Any:
        return self.mc.spotify.odjava()

    def _sp_ukaz(self, a: list) -> Any:
        vrednost = a[1] if len(a) > 1 and isinstance(a[1], (int, float)) and not isinstance(a[1], bool) else None
        izid = self.mc.spotify.upravljaj(self._niz(a, 0), vrednost)
        if isinstance(izid, dict) and izid.get("napaka"):
            # Stran napak predvajanja ne kaze (lastnik 18. 10. 2026): sled je tu, v stderr (sled.log).
            print("[SafeerMedia] Spotify ukaz %s: napaka %s" % (re.sub(r"\W", "", self._niz(a, 0))[:12], izid["napaka"]),
                  file=sys.stderr, flush=True)
        return izid

    def _plakat(self, a: list) -> Any:
        """Plakat z naslovom http:// prenese Safeer OS (stran dovoli slike samo prek https/file/data)."""
        return {"pot": plakati_predpomnilnik.predpomni(self._niz(a, 0))}

    def _skripte_seznam(self, _a: list) -> Any:
        return {"skripte": uporabniske_skripte.seznam(), "primer": uporabniske_skripte.primer_poti()}

    def _skripta_uvozi(self, a: list) -> Any:
        return uporabniske_skripte.uvozi(a[0] if a else "", a[1] if len(a) > 1 else "", a[2] if len(a) > 2 else "")

    def _skripta_preberi(self, a: list) -> Any:
        return uporabniske_skripte.preberi_pot(self._niz(a, 0))

    def _skripta_vklop(self, a: list) -> Any:
        return uporabniske_skripte.vklopi(self._niz(a, 0), bool(a[1]) if len(a) > 1 else False)

    def _skripta_odstrani(self, a: list) -> Any:
        return uporabniske_skripte.odstrani(self._niz(a, 0))

    def _skripta_zazeni(self, a: list) -> Any:
        return uporabniske_skripte.zazeni_shell(self._niz(a, 0))

    def _sp_scit(self, a: list) -> Any:
        """Brez argumenta: stanje; z bool: nastavitev Scita za Spotify (privzeto vklopljena)."""
        if a and isinstance(a[0], bool):
            return self.mc.spotify.nastavi_scit(a[0])
        return {"scit": self.mc.spotify.scit()}

    def _odstrani_seznam(self, a: list) -> Any:
        return self.mc.odstrani_seznam(self._niz(a, 0))

    def _dodaj_na_seznam(self, a: list) -> Any:
        return self.mc.dodaj_na_seznam(self._niz(a, 0), self._niz(a, 1))

    def _odstrani_s_seznama(self, a: list) -> Any:
        return self.mc.odstrani_s_seznama(self._niz(a, 0), self._niz(a, 1))

    def _seznam_zamenjava(self, a: list) -> Any:
        return self.mc.seznam_posnetek(self._niz(a, 0), zamenjaj=True)

    def uskladi_sezname(self) -> None:
        """Sezname uskladi z napravami v Linku (najvec enkrat na 45 s, v ozadju); ob spremembi dogodek strani."""
        if self._uskladi_sezname is None or self._seznami_usklajujem or time.monotonic() - self._seznami_usklajeni < 45:
            return
        self._seznami_usklajujem = True
        self._seznami_usklajeni = time.monotonic()

        def delo() -> None:
            try:
                if self._uskladi_sezname(self.mc.seznami_uskladi):
                    self.dogodek("mediaSeznamiUsklajeni", None)
            except Exception as e:  # noqa: BLE001
                print("[SafeerOS] seznami:", e, flush=True)
            finally:
                self._seznami_usklajujem = False
        threading.Thread(target=delo, name="safeer-seznami", daemon=True).start()

    # ------------------------------------------------------------------ predvajanje
    def _yt_ukaz(self, a: list) -> bool:
        """Premor/nadaljevanje skladbe v vgradnem predvajalniku ali zapiranje pogleda (stran: vrstica vrste)."""
        ukaz = self._niz(a, 0)
        if ukaz not in ("playVideo", "pauseVideo", "zapri"):
            return False
        if ukaz == "zapri":
            self._yt = None
        return bool(self._v_glavni_pocakaj(lambda: self._youtube_ukaz(ukaz), 4.0))

    def yt_sporocilo(self, besedilo: str) -> None:
        """Stanje vgradnega predvajalnika (skript v lahkem pogledu -> safeer_os.py): konec skladbe sprozi naslednjo iz vrste."""
        yt = self._yt
        if yt is None:
            return
        try:
            d = json.loads(str(besedilo or "")[:400])
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        if d.get("v") != yt.get("posnetek"):
            # Sporocilo drugega posnetka (zakasnjeno s prejsnje strani ali brez ID): ne sme vplivati na to skladbo.
            return
        if d.get("napaka") is True:
            koda = re.sub(r"[^\w.-]", "", str(d.get("koda") or ""))[:12]
            if koda in ("dekodiranje", "yt5") and not yt.get("ponovljen") and naslov_vgradnje(yt.get("posnetek", "")):
                # Napaka dekoderja (18. 10. 2026: strojni dekoder VA-API) ni prepoved vgradnje: isti posnetek se enkrat
                # nalozi znova, preden gre stran naprej. Posnetek se zaradi tega nikoli ne zamenja.
                yt["ponovljen"], yt["igra"] = True, False
                print("[SafeerMedia] napaka dekodiranja, isti posnetek znova", file=sys.stderr, flush=True)
                if self._youtube(naslov_vgradnje(yt["posnetek"]), yt.get("ime", "")):
                    return
            if (not yt.get("stran") and (koda.startswith("vgradnja") or koda in ("yt101", "yt150"))
                    and naslov_strani(yt.get("posnetek", ""))):
                # Lastnik posnetka vgradnje ne dovoli: isti posnetek na obicajni strani YouTube v istem pogledu
                # (lastnik, 18. 10. 2026 - posnetek se ne preskoci, uporabnik ostane v Medijskem centru).
                yt["stran"], yt["igra"] = True, False
                print("[SafeerMedia] vgradnja ni dovoljena, stran posnetka", file=sys.stderr, flush=True)
                if self._youtube(naslov_strani(yt["posnetek"]), yt.get("ime", "")):
                    return
            # Posnetka ni mogoce predvajati niti na strani (izbrisan, zaseben ...): stran gre naprej.
            self._yt = None
            print("[SafeerMedia] vgradni predvajalnik: napaka %s" % re.sub(r"[^\w.-]", "", str(d.get("koda") or ""))[:12],
                  file=sys.stderr, flush=True)
            # Zamenjava z drugim zadetkom iskanja samo, ce posnetka res ni (100) ali ga ni mogoce vgraditi (101/150,
            # tudi stran ni pomagala) - nikoli zaradi napake dekoderja ali nase nastavitve (153).
            self.dogodek("mediaYtNapaka", {"id": yt["id"], "koda": koda,
                                           "zamenjaj": koda.startswith("vgradnja") or koda in ("yt100", "yt101", "yt150")})
            return
        stanje = d.get("stanje")
        if isinstance(d.get("cas"), (int, float)) and not isinstance(d.get("cas"), bool):
            self.nazadnje.pozicija(str(yt.get("id") or ""), max(0, int(d["cas"])))     # »Nadaljuj« seznama na Domov
        zivo = d.get("zivo") is True and not yt.get("zivo")
        if stanje == 1 and (not yt["igra"] or zivo):
            if not yt["igra"] and not yt["ze_igral"] and yt.get("kljuc"):
                # Vgradni predvajalnik ne javlja mesta: skladba s seznama steje, ko res zaigra (prvic v tej izbiri).
                self.police.stej(yt["kljuc"])
            yt["igra"] = True
            yt["zivo"] = yt.get("zivo") or d.get("zivo") is True
            # zivo: posnetek je prenos v zivo (stran ga v vrsti oznaci in ga samodejni prehod preskoci)
            self.dogodek("mediaYt", dict({"id": yt["id"], "igra": True}, **({"zivo": True} if yt["zivo"] else {})))
        elif stanje == 2 and yt["igra"]:
            yt["igra"], yt["ze_igral"] = False, True
            self.dogodek("mediaYt", {"id": yt["id"], "igra": False})
        elif stanje == 0 and (yt["igra"] or yt["ze_igral"]):
            self._yt = None
            self.dogodek("mediaKonec", {"id": yt["id"]})

    def yt_podatki(self) -> Optional[dict]:
        """Skladba v vgradnem predvajalniku YouTuba (None, ce je ni): za namizje in sistem v obliki domacega predvajalnika.
        Dokler skladba prvic ne zaigra, velja za predvajano (stran jo tako tudi kaze); premor sele po pavzi."""
        yt = self._yt
        if yt is None:
            return None
        return {"stanje": "predvaja" if yt["igra"] or not yt["ze_igral"] else "premor", "naslov": yt.get("naslov") or "",
                "izvajalec": yt.get("izvajalec") or "", "slika": yt.get("slika") or "", "izvor": "YouTube", "vrsta": "medij"}

    def yt_zaprt(self) -> None:
        """Uporabnik je zaprl okno s skladbo: vrsta se ustavi."""
        yt, self._yt = self._yt, None
        if yt is not None:
            self.dogodek("mediaYtZaprt", {"id": yt["id"]})

    def _stanje(self, _a: list) -> dict:
        return {"na_voljo": True, "native": True, "predvajalnik": "GStreamer"}

    def _debrid(self, a: list) -> Any:
        """Naloga 131: debrid storitve - stanje, izbira ob zvrsteh, kljuci (core/debrid.most)."""
        return debrid.most(self.mc.debrid, list(a or []))

    def _tmdb_kljuc(self, a: list) -> Any:
        """Kljuc TMDB: [stanje] | [shrani, vnos] | [odstrani]. Vedno slovar s kodo; izjema z naslovom ne sme ven."""
        a = list(a or [])
        dejanje = a[0] if a and isinstance(a[0], str) else ""
        try:
            if dejanje == "stanje":
                return {"ok": True, "koda": "", "stanje": self.mc.tmdb_stanje()}
            if dejanje == "shrani":
                return self.mc.tmdb_shrani(a[1] if len(a) > 1 else None)
            if dejanje == "odstrani":
                return self.mc.tmdb_odstrani()
        except Exception:  # noqa: BLE001
            return {"ok": False, "koda": "napaka"}
        return {"ok": False, "koda": "n_oblika"}

    def _usenet_ponudnik(self, a: list) -> Any:
        """Naloga 114: okno »Moji viri -> Usenet ponudnik« (core/usenet_vezava.most: stanje, shrani, preveri, odstrani).
        safeer_os.py klic po preverbi ZETON_MOSTU izvede v delovni niti - preverba ne sme na glavno nit."""
        return usenet_vezava.most(self.mc.debrid.lastni_usenet, list(a or []))

    def _tokovi(self, a: list) -> Any:
        return self.mc.tokovi_postaje(self._niz(a, 0))

    #: Stevec zahtev predvajanja (M1/M3, pregled 5. 11. 2026): velja samo zadnja zahteva. Razresitev vira (debrid,
    #: torrent) traja do nekaj deset sekund; ce je uporabnik medtem kliknil drugo vsebino ali ustavil vrsto, se starejsa
    #: zahteva po resolve() ne sme odpreti predvajalnika. Na ravni razreda, ker preizkusi gradijo Katalog brez __init__.
    _zahteva_st = 0
    _zaklep_zahteve = threading.Lock()

    def _nova_zahteva(self) -> int:
        with self._zaklep_zahteve:
            Katalog._zahteva_st += 1
            return Katalog._zahteva_st

    def _zahteva_velja(self, moja: Optional[int]) -> bool:
        if moja is None:
            return True
        with self._zaklep_zahteve:
            return moja == Katalog._zahteva_st

    def _preklici_predvajanje(self, _a: list) -> bool:
        """mediaPreklici: stran je opustila ali ustavila vrsto - zahteva v teku po razresitvi ne zacne nicesar."""
        self._nova_zahteva()
        return True

    def _predvajaj_vnos(self, a: list, moja: Optional[int] = None) -> Optional[dict]:
        ident = self._niz(a, 0)
        if moja is None:
            moja = self._nova_zahteva()
        # Uporabnik gleda: preverba kanalov IPTV v ozadju stoji (racun z 1-2 povezavama - core/kanali_iptv, J3). Velja
        # na vseh platformah; Linux jo ob koncu predvajanja sprosti (safeer_os._medijski_tik).
        kanali = getattr(self.mc, "kanali", None)
        if kanali is not None:
            kanali.gleda()
        # ["id", {"p2p": true}]: uporabnik je na strani izbral »Predvajaj neposredno« (naslov IP v roju, os_media.resolve).
        p2p = len(a) > 1 and isinstance(a[1], dict) and a[1].get("p2p") is True
        item = self.mc.resolve(ident, p2p=True) if p2p else self.mc.resolve(ident)
        if not item:
            item = self._razresi_iz_zgodovine(ident, p2p)      # »Nadaljuj«, priljubljeni: kartice ni vec v katalogu
        uporabi = getattr(self.mc, "uporabi_izbiro", None)
        if uporabi is not None:
            item = uporabi(item)            # rocno izbrana razlicica (podrobnosti) najprej
        if not self._zahteva_velja(moja):
            return None       # uporabnik je medtem izbral drugo vsebino ali ustavil: ta ne zaigra (M1)
        if not item:
            print("[SafeerMedia] vnosa ni mogoce razresiti", file=sys.stderr, flush=True)
            return None
        return self._predvajaj_razresen(item, ident, moja)

    def _opis_shranjenega(self, ident: str) -> dict:
        """Opis vnosa, ki ga je Safeer shranil ob predvajanju ali priljubljeni (naslov, vrsta, leto)."""
        najden = self.police.kljuc_za_id(ident)
        if najden:
            return dict(najden[1])
        for x in self.police.priljubljene():
            m = x.get("m") if isinstance(x, dict) else None
            if isinstance(m, dict) and m.get("id") == ident:
                return dict(m)
        return {}

    def _razresi_iz_zgodovine(self, ident: str, p2p: bool = False) -> Optional[dict]:
        """Shranjen film ali serija (Nadaljuj z gledanjem, priljubljeni), ki ga katalog po zagonu nima (kartica je bila
        samo v pomnilniku): isti naslov poiscemo v katalogu (id, sicer naslov in leto) in razresimo. Testni PC
        29. 11. 2026: 2 od 4 shranjenih filmov »vnosa ni mogoce razresiti«, Predvajaj in Nadaljuj nista naredila nic."""
        try:
            m = self._opis_shranjenega(ident)
            naslov, vrsta = str(m.get("naslov") or "").strip(), str(m.get("vrsta") or "")
            if not naslov or vrsta not in ("film", "serija"):
                return None
            vnosi = [v for v in (self.mc.catalog(query=naslov, kind=vrsta).get("vnosi") or []) if isinstance(v, dict)]
            leto = str(m.get("leto") or "")
            najden = next((v for v in vnosi if v.get("id") == ident), None)
            if najden is None:
                najden = next((v for v in vnosi if str(v.get("naslov") or "").casefold() == naslov.casefold()
                               and v.get("vrsta") == vrsta and (not leto or str(v.get("leto") or "") == leto)), None)
            if not najden or not najden.get("id"):
                return None
            return self.mc.resolve(najden["id"], p2p=True) if p2p else self.mc.resolve(najden["id"])
        except Exception as e:  # noqa: BLE001 - iskanje ne sme podreti predvajanja
            print("[SafeerMedia] zgodovina: iskanje po naslovu ni uspelo (%s)" % type(e).__name__, file=sys.stderr, flush=True)
            return None

    def _predvajaj_razresen(self, item: dict, ident: str, moja: Optional[int] = None) -> Optional[dict]:
        if not self._zahteva_velja(moja):
            return None
        if item.get("napaka_koda") or item.get("napaka") or item.get("sporocilo"):
            # Stran napak predvajanja uporabniku ne kaze (lastnik 18. 10. 2026): sled je tu (brez naslova vsebine).
            print("[SafeerMedia] napaka=%s vrsta=%s" % (re.sub(r"[^\w.-]", "", str(item.get("napaka_koda") or "napaka"))[:24],
                                                       item.get("vrsta") or ""), file=sys.stderr, flush=True)
            return item
        if item.get("stran") and str(item.get("url") or "") == str(item.get("stran")):
            return item       # prenos, ki ga izdajatelj ponuja samo na svoji strani: stran ga odpre v Spletu
        if item.get("spotify") and str(item.get("id") or ident).startswith("spotify:"):
            # Skladba racuna Spotify: predvaja skrit Safeer DRM (v kontekstu seznama, da Spotify igra naprej).
            izid = self.mc.spotify.predvajaj(str(item["spotify"]), str(item.get("spotify_kontekst") or ""))
            if izid.get("napaka"):
                print("[SafeerMedia] Spotify predvajanje: napaka %s" % izid["napaka"], file=sys.stderr, flush=True)
                return dict(item, native=True, spotify=True, sp_napaka=izid["napaka"])
            # delno: vrstice skladbe na strani ni bilo, Spotify je zacel seznam od zacetka - stran to pove uporabniku.
            return dict(item, native=True, spotify=True, zvok=True, sp_delno=bool(izid.get("delno")))
        sp = getattr(self.mc, "_spotify", None)        # Spotify je bil v tej seji uporabljen
        if sp is not None and sp.kanal.tece():
            # druga vsebina: Spotify ne igra zraven (v ozadju - zastal Safeer DRM ne sme zadrzati predvajanja)
            threading.Thread(target=sp.upravljaj, args=("ustavi",), daemon=True).start()
        nacin = nacin_predvajanja(item, os_media.je_neposredni_zvok)
        if nacin in ("neposredno", "vdelano") and skrivni_dodatki.je_nadomestek(str(item.get("url") or "")):
            # Nadomestek (tok dodatka s kljucem) ni naslov toka; pravega s kljucem ne damo ne predvajalniku ne pogledu
            # (od tam gre v Link »kaj se predvaja«) - pregled Grok N5.
            return dict(item, native=True, napaka_koda="tok")
        try:
            from core import predvajaj_na_tv
            self.zdaj_identiteta = predvajaj_na_tv.identiteta(item)      # za »Predvajaj na« TV (isti film z lastnimi viri)
        except Exception:  # noqa: BLE001 - brez identitete gre ponudba datoteke
            self.zdaj_identiteta = None
        try:
            kind = str(item.get("vrsta") or "")
            leto = item.get("leto")
            self.zdaj_medij = ({"title": str(item.get("naslov") or "")[:200], "kind": kind if kind in ("film", "serija") else "",
                                "year": int(leto) if str(leto or "").isdigit() else None}
                               if item.get("naslov") and kind in ("film", "serija") else None)
        except Exception:  # noqa: BLE001
            self.zdaj_medij = None
        self._yt = None       # nova izbira: prejsnja skladba v vgradnem predvajalniku ne sprozi vec nicesar
        if nacin:
            self._preklici_ponudbo()  # uporabnik je izbral drugo vsebino: ponujena epizoda se ne zacne sama
        kljuc = os_police.kljuc_vnosa(dict(item, id=str(item.get("id") or ident)))
        if str(item.get("vrsta") or "").startswith("twitch"):
            kljuc = ""        # Twitch ne gre na police (te gredo v Link): kaj kdo gleda, ostane na napravi
        # Odloca kartica iz kataloga (razresen vnos ima namesto naslova dodatka ze naslov toka).
        zaseben = self._zaseben_vnos(item) or self._zaseben_vnos(getattr(self.mc, "_dynamic_items", {}).get(ident))
        if zaseben:
            kljuc = ""        # zasebna vsebina ni na policah (Nadaljuj, Nazadnje, Najvec) - samo v kategoriji Zasebno
        if str(item.get("id") or ident).startswith("samodejno-lokalno:") and item.get("pot"):
            # Datoteka s samodejnega seznama: predvajanje steje krajevna knjiznica (kot klik na skladbo), ne polica -
            # ista skladba ni dvakrat na policah.
            kljuc = ""
            try:
                self.lokalna.predvajano(str(item["pot"]))
            except Exception:  # noqa: BLE001
                pass
        if kljuc and nacin in ("youtube", "neposredno"):
            self.police.zapomni(kljuc, self._opis_vnosa(item, ident))
        # Dnevnik brez naslova vsebine: samo pot predvajanja in gostitelj (za iskanje napak, kot na Windows).
        print("[SafeerMedia] pot=%s vrsta=%s gostitelj=%s" % (nacin or "ni", item.get("vrsta") or "",
              urllib.parse.urlsplit(str(item.get("url") or "")).hostname or ""), flush=True)
        if nacin == "youtube":
            # Skladba s seznama predvajanja: vgradni predvajalnik YouTuba v lahkem medijskem pogledu.
            ident = str(item.get("id") or ident)
            naslov = naslov_za_predvajalnik(item)
            url = naslov_vgradnje(item["youtube"], self._vzemi_nadaljevanje(ident, item))
            # Naslov, izvajalec in slika: za pripomocek »Predvaja se« na namizju in sistem (MPRIS), ki ne poznata strani.
            moj_yt = self._yt = {"id": ident, "igra": False, "ze_igral": False, "kljuc": kljuc, "posnetek": str(item["youtube"]),
                                 "ime": naslov, "stran": False,
                                 "naslov": str(item.get("naslov") or "")[:300], "izvajalec": str(item.get("izvajalec") or "")[:200],
                                 "slika": str(item.get("slika") or "")[:2048]}
            if not url or not self._v_glavni_pocakaj(lambda: self._zahteva_velja(moja) and self._youtube(url, naslov)):
                if self._yt is moj_yt:
                    self._yt = None       # skladbe novejse zahteve ne pozabimo
                return None if not self._zahteva_velja(moja) else dict(item, native=True, napaka_koda="tok")
            return dict(item, native=True, zvok=True, okno_youtube=True)
        if nacin == "neposredno":
            url = str(item.get("url") or "")
            if item.get("pot") and not url.startswith("file:"):
                url = Path(str(item["pot"])).as_uri()
            vrsta = vrsta_predvajalnika(item)
            zacetek = self._zacetek(item, ident, kljuc) if vrsta in ("video", "medij") else 0
            argumenti = [url, vrsta, naslov_za_predvajalnik(item), zacetek, podnapisi_vnosa(item), vrsta in ("video", "tv")]
            tok = tok_za_predvajalnik(item, url)
            if tok:
                argumenti.append(tok)    # glave toka in druge razlicice (samo, ce jih vnos ima)
            ok = self._v_glavni_pocakaj(lambda: self._zahteva_velja(moja) and self._predvajaj(*argumenti))
            if not ok:
                return None if not self._zahteva_velja(moja) else dict(item, native=True, napaka_koda="tok")
            if len(self._predvajano) > 50:
                self._predvajano.clear()
            # izvajalec in slika: za sistem (MPRIS - zvocni applet in medijske tipke pokazejo, kaj igra)
            self._predvajano[url] = {"id": str(item.get("id") or ident), "zvok": vrsta in ("medij", "radio"), "vrsta": vrsta,
                                     "kljuc": kljuc, "zaseben": zaseben,
                                     "izvajalec": str(item.get("izvajalec") or "")[:200], "slika": str(item.get("slika") or "")[:2048]}
            if vrsta == "video":
                # IMDb oznaka za »Poisci podnapise na spletu« v predvajalniku (core/podnapisi_splet.py)
                from . import podnapisi_splet
                self._predvajano[url]["podnapisi_id"] = podnapisi_splet.id_vnosa(item)
            return dict(item, native=True, zvok=vrsta in ("medij", "radio"))
        if nacin == "vdelano":
            ok = self._v_glavni_pocakaj(lambda: self._zahteva_velja(moja) and self._vdelano(str(item.get("url") or "")))
            if not ok and not self._zahteva_velja(moja):
                return None
            return dict(item, native=True) if ok else dict(item, native=True, napaka_koda="tok")
        return dict(item, napaka_koda="ni_toka")

    # ------------------------------------------------------------------ polica »Na tvojih napravah« (knjiznica kroga)
    def _knjiznica_seznam(self, _a: list) -> Any:
        return self._knjiznica.seznam() if self._knjiznica is not None else []

    def predvajanje_ni_uspelo(self, uri: str) -> bool:
        """Domaci predvajalnik ni odprl naslova z nobeno razlicico (vse so vrnile napako). Lastnik: »nimamo
        nedelujocih ikon« - naslov izgine iz kataloga (mediaNiNaVoljo) do ponovne preverbe (NI_NA_VOLJO_VELJA), naslednji
        klic pa tokove vprasa znova (razreseni vnos s starimi povezavami pozabimo)."""
        zapis = self._predvajano.get(str(uri or "")) or {}
        ident = str(zapis.get("id") or "")
        if not ident:
            return False
        mc = self.mc
        item = mc._dynamic_items.get(ident)
        if not isinstance(item, dict) or os_media.lastni_vir(item):   # na lastnem strezniku je vedno na voljo
            return False
        if mc.skrij_kanal(item):
            # Kanal s seznama IPTV ni zaigral: takoj skrit (lastnik, 25. 10. 2026: »kar ne deluje, se naj nikoli vec ne
            # prikaze«), stran pove, zakaj je izginil. Tiha ponovna preverba ga vrne, ko spet oddaja.
            mc._dynamic_items.pop(ident, None)
            self.dogodek("mediaNiNaVoljo", {"idji": [ident], "kanal": str(item.get("naslov") or "")[:120]})
            return True
        mc.oznaci_ni_na_voljo(item)
        if mc.znano_ni_na_voljo(item):
            mc._dynamic_items.pop(ident, None)
            self.dogodek("mediaNiNaVoljo", {"idji": [ident]})
            return True
        return False

    def _knjiznica_predvajaj(self, a: list) -> Optional[dict]:
        """Film s police: prenos motorja Safeer OS naravnost iz torrenta; film na drugi napravi pretaka naprava, ki ga
        hrani - predvajalnik ga bere skozi lokalni pretok (pripeto potrdilo in zeton, core/link_pretok.py)."""
        if self._knjiznica is None:
            return None
        moja = self._nova_zahteva()
        r = self._knjiznica.predvajaj(self._niz(a, 0))
        if not self._zahteva_velja(moja):
            return None
        if not r.get("ok"):
            return {"napaka_koda": str(r.get("koda") or "napaka")}
        if r.get("tukaj"):
            self.mc.knjiznica_vnos(r["tukaj"])
            return self._predvajaj_vnos(["knjiznica:" + r["tukaj"]["kljuc"]], moja)
        from . import link_pretok
        v, tok = r["vnos"], r["tok"]
        vir = link_pretok.vir_toka(tok.get("server"), tok.get("path"), mimetypes.guess_type(str(tok.get("name") or ""))[0] or "")
        if vir is None:
            return {"napaka_koda": "napaka"}
        url = link_pretok.pretok().dodaj(vir)
        # Podnapisi iz istega torrenta: naprava, ki film hrani, jih pretaka kot film (krog 85).
        from . import knjiznica_kroga
        podnapisi = tuple(knjiznica_kroga.podnapisi_toka(tok))
        ident = str(v.get("ref") or "") or "knjiznica:" + v["kljuc"]
        naslov = str(v.get("naslov") or "")
        self._yt = None
        self._preklici_ponudbo()
        print("[SafeerMedia] pot=knjiznica vrsta=%s podnapisov=%d" % (v.get("vrsta") or "", len(podnapisi)), flush=True)
        zacetek = self.napredek_za(ident)
        if not self._v_glavni_pocakaj(lambda: self._zahteva_velja(moja)
                                      and self._predvajaj(url, "video", naslov, zacetek, podnapisi, True)):
            return None if not self._zahteva_velja(moja) else {"napaka_koda": "tok"}
        if len(self._predvajano) > 50:
            self._predvajano.clear()
        kljuc = "id:" + ident
        self.police.zapomni(kljuc, {"id": ident, "naslov": naslov, "vrsta": "film" if v.get("vrsta") != "serija" else "serija",
                                    "slika": v.get("slika") or ""})
        self._predvajano[url] = {"id": ident, "zvok": False, "vrsta": "video", "kljuc": kljuc}
        return {"id": ident, "naslov": naslov, "native": True, "zvok": False}

    def _knjiznica_odstrani(self, a: list) -> bool:
        return bool(self._knjiznica is not None and self._knjiznica.odstrani(self._niz(a, 0)))

    def _knjiznica_obdrzi(self, a: list) -> bool:
        """»Obdrži«: prenos ne potece po 48 urah (oznako hrani naprava, ki film hrani)."""
        return bool(self._knjiznica is not None and self._knjiznica.obdrzi(self._niz(a, 0), bool(a[1]) if len(a) > 1 else True))

    def _v_glavni_pocakaj(self, delo: Callable[[], Any], cas: float = 12.0) -> Any:
        """Delo, ki potrebuje okno (Gtk), izvede v glavni niti in pocaka na izid."""
        konec, izid = threading.Event(), {}

        def naredi():
            try:
                izid["v"] = delo()
            except Exception as e:  # noqa: BLE001
                print("[SafeerOS] katalog predvajanje:", e, flush=True)
                izid["v"] = False
            konec.set()
            return False
        self.v_glavni(naredi)
        konec.wait(cas)
        return izid.get("v", False)

    # ------------------------------------------------------------------ napredek in konec (klice safeer_os.py)
    def vnos_predvajanega(self, uri: str) -> Optional[dict]:
        return self._predvajano.get(str(uri or ""))

    def _napredki(self) -> dict:
        try:
            d = json.loads((self.config_dir / "napredek.json").read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def napredek_za(self, ident: str) -> int:
        v = self._napredki().get(ident)
        return int(v[0]) if isinstance(v, list) and v and isinstance(v[0], (int, float)) and v[0] >= 15 else 0

    def shrani_napredek(self, uri: str, pozicija: float, trajanje: float) -> None:
        """Film ali epizoda iz kataloga (in dolg zvok - podcast): zapomnimo si, kje je uporabnik ostal; ne za skladbe
        in prenose v zivo. Klice se vsakih nekaj sekund med predvajanjem: tu tudi stejemo predvajanje in oznacimo
        video kot ogledan (core/os_police.py)."""
        vnos = self._predvajano.get(str(uri or ""))
        if not vnos:
            return
        self._stej_in_oznaci(vnos, pozicija, trajanje)
        if vnos.get("vrsta") == "medij":
            self.nazadnje.pozicija(str(vnos.get("id") or ""), pozicija)      # »Nadaljuj« seznama na Domov
        dolg_zvok = vnos.get("vrsta") == "medij" and trajanje >= os_police.DOLG_ZVOK_S
        if (vnos.get("vrsta") != "video" and not dolg_zvok) or pozicija < 15 or trajanje <= 0:
            return
        d = self._napredki()
        # Tik pred koncem ali ogledano (90 %, odjavna spica): naslednjic od zacetka, ne »Nadaljuj« pri odjavni spici.
        if trajanje - pozicija < 20 or (vnos.get("vrsta") == "video" and os_police.je_ogledano(pozicija, trajanje)):
            d.pop(vnos["id"], None)
        else:
            d[vnos["id"]] = [int(pozicija), int(trajanje), int(time.time())]
        if len(d) > NAJVEC_NAPREDKOV:
            for k, _ in sorted(d.items(), key=lambda kv: kv[1][2] if isinstance(kv[1], list) and len(kv[1]) > 2 else 0)[:len(d) - NAJVEC_NAPREDKOV]:
                d.pop(k, None)
        self._pisi_napredke(d)

    def _stej_in_oznaci(self, vnos: dict, pozicija: float, trajanje: float) -> None:
        """Predvajanje steje enkrat na izbiro, ko je preteklo dovolj (os_police.prag_stetja); video pri 90 % je ogledan."""
        kljuc = vnos.get("kljuc")
        if not kljuc:
            return
        if not vnos.get("steto") and pozicija >= os_police.prag_stetja(trajanje):
            vnos["steto"] = True
            self.police.stej(kljuc)
        if vnos.get("vrsta") == "video" and not vnos.get("ogledan") and os_police.je_ogledano(pozicija, trajanje):
            vnos["ogledan"] = True
            self.police.nastavi_ogledano(kljuc, True)

    def konec(self, uri: str) -> None:
        """Domaci predvajalnik je vnos odigral do konca: film pozabi napredek in je ogledan, skladba sprozi naslednjo iz
        vrste, po epizodi Safeer ponudi naslednjo (dogodek mediaNaslednja). Datoteka iz krajevne knjiznice ni v
        _predvajano: zanjo velja _konec_lokalne."""
        vnos = self._predvajano.get(str(uri or ""))
        if not vnos:
            if str(uri or "").startswith("file://"):
                # Knjiznica (SQLite) in do 5000 epizod s preverbo datotek na NAS: v ozadju, glavna nit ne zamrzne.
                threading.Thread(target=self._konec_lokalne, args=(str(uri),), name="safeer-konec-lokalne",
                                 daemon=True).start()
            return
        if vnos.get("vrsta") in ("video", "medij"):
            d = self._napredki()
            if d.pop(vnos["id"], None) is not None:
                self._pisi_napredke(d)
        if vnos.get("vrsta") == "video" and vnos.get("kljuc"):
            self.police.nastavi_ogledano(vnos["kljuc"], True)
            epizoda = os_police.razcleni_kljuc_epizode(vnos["kljuc"])
            if epizoda is not None:
                # Naslednjo epizodo pove TMDB (omrezje): v ozadju, glavna nit (predvajalnik) ne caka.
                threading.Thread(target=self._ponudi_naslednjo_kataloga, args=(epizoda, vnos["kljuc"]),
                                 name="safeer-naslednja", daemon=True).start()
        if vnos.get("zvok"):
            self.dogodek("mediaKonec", {"id": vnos["id"]})

    def _pisi_napredke(self, d: dict) -> None:
        """Atomaren zapis napredek.json (zacasna datoteka + os.replace): izpad med pisanjem ne izgubi vseh mest."""
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            shramba_json.zapisi_atomsko(self.config_dir / "napredek.json", d, indent=None)
        except OSError:  # zapisi_atomsko pobrise zacasno datoteko sam
            pass

    def _vzemi_nadaljevanje(self, ident: str, item: dict) -> int:
        """Sekunda iz »Nadaljuj« (enkrat, za skladbo, ki jo je Nadaljuj izbral); 0 za vse drugo."""
        enkrat, self._nadaljuj_enkrat = self._nadaljuj_enkrat, None
        return int(enkrat[1]) if enkrat and enkrat[0] in (ident, str(item.get("id") or "")) else 0

    def _zacetek(self, item: dict, ident: str, kljuc: str) -> int:
        """Kje nadaljevati: napredek po id vnosa; ce ga ni, po id, pod katerim je bil isti naslov (kljuc) predvajan
        prej (epizodo s police Safeer po ponovnem zagonu sestavi znova in ima lahko drug id)."""
        enkrat = self._vzemi_nadaljevanje(ident, item)
        if enkrat:
            return enkrat                 # »Nadaljuj« na Domov: skladba seznama tam, kjer je uporabnik ostal
        zacetek = self.napredek_za(str(item.get("id") or ident))
        if zacetek or not kljuc:
            return zacetek
        prej = str(self.police.opis(kljuc).get("id") or "")
        return self.napredek_za(prej) if prej and prej != str(item.get("id") or ident) else 0

    @staticmethod
    def _opis_vnosa(item: dict, ident: str) -> dict:
        """Kar kartica na polici potrebuje; naslov toka le pri prenosih in skladbah (rezerva, ce ga katalog izgubi)."""
        opis = {p: item.get(p) for p in ("naslov", "vrsta", "slika", "izvajalec", "tmdb_id", "sezona", "epizoda", "leto",
                                          "vir", "ozadje")}
        opis["id"] = str(item.get("id") or ident)
        zanri = item.get("zanri")
        if isinstance(zanri, list) and zanri:
            opis["zanr"] = zanri[0]
        if str(item.get("vrsta") or "") in ("radio", "tv-v-zivo", "glasba", "podcast"):
            opis["url"] = str(item.get("url") or "")
        return os_police.cisti_opis(opis)

    # ------------------------------------------------------------------ osebne police (core/os_police.py)
    @property
    def lokalna(self):
        if self._lokalna is None:
            from . import os_knjiznica
            self._lokalna = os_knjiznica.Knjiznica()
        return self._lokalna

    @staticmethod
    def _vnos_lokalni(v: dict) -> dict:
        return {"kljuc": "pot:" + v["pot"], "tip": "lokalno", "pot": v["pot"], "naslov": v.get("ime") or "",
                "vrsta": v.get("vrsta") or "", "pozicija": int(v.get("pozicija") or 0), "trajanje": int(v.get("trajanje") or 0),
                "ogledano": bool(v.get("ogledano")), "n": int(v.get("predvajanj") or 0), "t": int(v.get("zadnjic") or 0)}

    @staticmethod
    def _vnos_opisa(k: str, m: dict, ogledano: dict) -> dict:
        tip = "tok" if k.startswith("tok:") else "lokalno" if k.startswith("pot:") else "katalog"
        d = {"kljuc": k, "tip": tip, "naslov": str(m.get("naslov") or ""), "vrsta": str(m.get("vrsta") or ""),
             "ogledano": k in ogledano}
        for p in ("slika", "izvajalec", "podnaslov", "id", "url", "tmdb_id", "sezona", "epizoda", "leto", "vir", "ozadje", "zanr"):
            if m.get(p):
                d[p] = m[p]
        if tip == "tok":
            d["url"] = k[4:]
        elif tip == "lokalno":
            d["pot"] = k[4:]
        return d

    def _police(self, a: list) -> dict:
        """Police za zavihek Medijskega centra in stanje kartic (srcki in ogledano) za vse zavihke."""
        zavihek, iskanje = self._niz(a, 0), self._niz(a, 1)
        ogledano = self.police.ogledano()
        izhod = {"priljubljene": self.police.kljuci_priljubljenih(),
                 "ogledano": [k for k, _ in sorted(ogledano.items(), key=lambda kv: -kv[1])[:2000]], "police": []}
        vrste = os_police.POLICE_ZAVIHKOV.get(zavihek, ())
        if not vrste or iskanje.strip():
            return izhod
        # Polica, ki jo je uporabnik skril (Prilagodi meni, »Skrij«), se ne nalozi: ne beremo knjiznice ne kataloga in
        # nicesar ne drzimo v pomnilniku (lastnik 18. 10. 2026). Ob ponovnem vklopu jo stran nalozi znova.
        skrito = set(self._skriti())
        viri = {}
        for ime in vrste:
            if "polica:" + ime in skrito:
                continue
            try:
                viri[ime] = getattr(self, "_polica_" + ime)(zavihek, ogledano)
            except Exception as e:  # noqa: BLE001 - polica, ki ne gre (baza zaklenjena, TMDB), ne podre ostalih
                print("[SafeerMedia] polica %s: %s" % (ime, type(e).__name__), flush=True)
                viri[ime] = []
        try:
            zaseben = self._je_zaseben_opis()
            viri = {ime: [v for v in vnosi if not zaseben(v)] for ime, vnosi in viri.items()}
        except Exception as e:  # noqa: BLE001
            print("[SafeerMedia] police zasebno: %s" % type(e).__name__, flush=True)
        izhod["police"] = os_police.sestavi_police(zavihek, viri)
        self._ovitki_s_prijavo(izhod["police"])
        if zavihek == "domov":
            izhod["nazadnje_seznam"] = self._nazadnje_javno()
        return izhod

    # ------------------------------------------------------------------ police odkrivanja (Domov)
    #: Koliko klic mediaOdkrivanje caka na vire (s): katalog iz predpomnilnika je tu v nekaj ms; kar ni pripravljeno
    #: (omrezje, prvi zagon), pride z dogodkom »mediaOdkrivanje«, Domov se medtem ze pokaze (lastnik 17. 10. 2026).
    ODKRIVANJE_CAKAJ_S = 0.15
    #: Viri brez diskovnega predpomnilnika (Twitch, racuna) ostanejo v pomnilniku toliko sekund; katalog ima svojega.
    ODKRIVANJE_SVEZE_S = {"odkrij_twitch": 180, "odkrij_youtube": 600, "odkrij_spotify": 600}

    def _odkrivanje(self, a: list) -> dict:
        """Police odkrivanja (core/os_police.sestavi_odkrivanje): a = [drzava radia, kljuci osebnih polic]."""
        drzava = self._niz(a, 0)[:2]
        izkljuci = [str(x) for x in a[1]][:400] if len(a) > 1 and isinstance(a[1], list) else []
        self.mc.izbrana_drzava = self._drzava()
        skrito = set(self._skriti())
        # Skrita polica odkrivanja (ali skrit zavihek, kamor vodi) se ne nalozi; kar je ze nalozeno, pozabimo.
        viri = {ime: nalozi for ime, nalozi in self._odkrij_viri(drzava).items() if not self._odkrij_skrita(ime, skrito)}
        zdaj = time.monotonic()
        with self._odkr_pogoj:
            st = self._odkr
            st["skrito"] = skrito
            for ime in [k for k in st["vir"] if self._odkrij_skrita(k, skrito)]:
                st["vir"].pop(ime, None)
            st["izkljuci"] = izkljuci
            if st["drzava"] != drzava:
                st["drzava"] = drzava
                st["vir"].pop("odkrij_radio", None)
            cakam = []
            for ime, nalozi in viri.items():
                cas = (st["vir"].get(ime) or (None,))[0]
                if cas is not None and zdaj - cas < self.ODKRIVANJE_SVEZE_S.get(ime, 0):
                    continue
                cakam.append(ime)
                if ime not in st["tece"]:
                    st["tece"].add(ime)
                    threading.Thread(target=self._odkrij_nalozi, args=(ime, nalozi), name="odkrivanje-" + ime,
                                     daemon=True).start()
            rok = zdaj + self.ODKRIVANJE_CAKAJ_S
            while any(ime in st["tece"] for ime in cakam) and time.monotonic() < rok:
                self._odkr_pogoj.wait(max(0.0, rok - time.monotonic()))
            police = self._odkrij_sestavi()
            st["poslano"] = json.dumps(police, sort_keys=True, default=str)
            return {"police": police, "dopolnjujem": bool(st["tece"])}

    @staticmethod
    def _odkrij_skrita(ime: str, skrito: set) -> bool:
        zavihek = dict(os_police.POLICE_ODKRIVANJA).get(ime, "")
        return "polica:" + ime in skrito or (bool(zavihek) and "kat:" + zavihek in skrito)

    def _odkrij_viri(self, drzava: str) -> dict:
        """Polica -> nalagalnik (v delovni niti). Katalog iz predpomnilnika (catalog_hitro); sveze v ozadju javi
        ob_osvezitvi in polica se dopolni brez ponovnega klica."""
        mc = self.mc

        def katalog(ime: str, vrsta: str, **moznosti):
            def nalozi() -> list:
                r = mc.catalog_hitro("", vrsta, "", 1, ob_osvezitvi=lambda _k, svez: self._odkrij_zapisi(
                    ime, (mc.brez_nerazpolozljivih(svez) or {}).get("vnosi") or [], True), **moznosti)
                return (mc.brez_nerazpolozljivih(r) or {}).get("vnosi") or []
            return nalozi
        return {
            "odkrij_filmi": katalog("odkrij_filmi", "film"),
            "odkrij_serije": katalog("odkrij_serije", "serija"),
            "odkrij_glasba": katalog("odkrij_glasba", "glasba"),
            "odkrij_youtube": self._odkrij_youtube,
            "odkrij_spotify": self._odkrij_spotify,
            "odkrij_twitch": lambda: list(mc.twitch_katalog("", "").get("vnosi") or []),
            "odkrij_radio": katalog("odkrij_radio", "radio", drzava_radia=drzava),
        }

    def _odkrij_youtube(self) -> list:
        """Seznami racuna YouTube (samo, ce je uporabnik v Spletu prijavljen - prijave tu ne sprozimo)."""
        st = self.mc.yt_stanje()
        if not st.get("prijavljen"):
            return []
        racuni = st.get("racuni") or [{"racun": 0, "ime": st.get("ime") or "", "seznami": st.get("seznami") or []}]
        izid = []
        for r in racuni:
            for x in r.get("seznami") or []:
                if not isinstance(x, dict) or not x.get("id"):
                    continue
                izid.append({"tip": "yt-seznam", "id": str(x["id"]), "racun": int(x.get("racun", r.get("racun", 0)) or 0),
                             "posebni": str(x.get("posebni") or ""), "naslov": str(x.get("ime") or x.get("posebni") or ""),
                             "slika": str(x.get("slika") or ""),
                             "podnaslov": "YouTube · %s" % r["ime"] if len(racuni) > 1 and r.get("ime") else "YouTube"})
        return izid

    def _odkrij_spotify(self) -> list:
        """Seznami racuna Spotify - samo, ce Safeer DRM ze tece in je uporabnik prijavljen: Domov ga ne zazene
        (zagon je tezak, ~120 MB; zgodi se ob odprtju razdelka Spotify)."""
        sp = self.mc.spotify
        st = sp.stanje()
        if not (st.get("prijavljen") and st.get("tece") and st.get("drm")):
            return []
        r = sp.seznami()
        if not isinstance(r, dict) or r.get("napaka"):
            return []
        izid = [{"tip": "sp-seznam", "id": "vseckane", "posebni": "vseckane", "naslov": "vseckane", "podnaslov": "Spotify"}]
        for x in r.get("seznami") or []:
            if isinstance(x, dict) and x.get("id") and x.get("ime"):
                izid.append({"tip": "sp-seznam", "id": str(x["id"]), "naslov": str(x["ime"]), "slika": str(x.get("slika") or ""),
                             "stevilo": int(x.get("stevilo") or 0), "podnaslov": "Spotify"})
        return izid

    def _odkrij_nalozi(self, ime: str, nalozi: Callable[[], list]) -> None:
        try:
            vnosi = list(nalozi() or [])
        except Exception as e:  # noqa: BLE001 - vir, ki ne gre (omrezje, potekla prijava), ne podre ostalih polic
            print("[SafeerMedia] odkrivanje %s: %s" % (ime, type(e).__name__), flush=True)
            vnosi = None
        self._odkrij_zapisi(ime, vnosi, False)

    def _odkrij_zapisi(self, ime: str, vnosi: Optional[list], osvezitev: bool) -> None:
        """Vir je nalozen (ali osvezen v ozadju): ko so nalozeni vsi, stran dobi police, ce so drugacne od poslanih."""
        with self._odkr_pogoj:
            st = self._odkr
            if not osvezitev:
                st["tece"].discard(ime)
            if self._odkrij_skrita(ime, st.get("skrito") or set()):
                st["vir"].pop(ime, None)          # medtem skrita (osvezitev v ozadju): ne drzimo je v pomnilniku
            elif vnosi is not None or ime not in st["vir"]:
                st["vir"][ime] = (time.monotonic(), vnosi or [])
            self._odkr_pogoj.notify_all()
            if st["tece"]:
                return                     # se kdo nalaga: stran dobi police enkrat, ko so vse
            police = self._odkrij_sestavi()
            odtis = json.dumps(police, sort_keys=True, default=str)
            if odtis == st["poslano"]:
                return
            st["poslano"] = odtis
        self.dogodek("mediaOdkrivanje", {"police": police, "dopolnjujem": False})

    def _odkrij_sestavi(self) -> list:
        """Klice se pod self._odkr_pogoj. Zasebni dodatki izpadejo dvakrat: katalog jih izloci sam (MediaCenter.
        brez_zasebnih), tu se preverba polic (tudi za vnose iz starega predpomnilnika)."""
        st = self._odkr
        skrito = st.get("skrito") or set()
        vir = {k: v for k, v in st["vir"].items() if not self._odkrij_skrita(k, skrito)}
        try:
            zaseben = self._je_zaseben_opis()
            koreni = self.mc.zasebni_koreni() if hasattr(self.mc, "zasebni_koreni") else set()
            je_vnos = getattr(self.mc, "je_zaseben_vnos", None)
            if koreni and je_vnos is not None:
                prva = zaseben
                zaseben = lambda d: prva(d) or bool(je_vnos(d, koreni))  # noqa: E731
        except Exception as e:  # noqa: BLE001 - brez preverbe ni polic iz katalogov (zasebno nikoli na Domov)
            print("[SafeerMedia] odkrivanje zasebno: %s" % type(e).__name__, flush=True)
            return os_police.sestavi_odkrivanje({k: v[1] for k, v in vir.items()
                                                 if k in ("odkrij_youtube", "odkrij_spotify", "odkrij_twitch")},
                                                st["izkljuci"])
        return os_police.sestavi_odkrivanje({k: v[1] for k, v in vir.items()}, st["izkljuci"], zaseben)

    def _ovitki_s_prijavo(self, police: list) -> None:
        """Ovitek skladbe osebnega streznika (Navidrome, Plex) je na polici shranjen brez prijave (core/os_police.py,
        cisti_opis): za prikaz na tej napravi ga dopolni s prijavo, na disk ne gre."""
        s_prijavo = getattr(self.mc, "s_prijavo", None)
        vnosi = [v for p in police for v in p.get("vnosi") or []
                 if str(v.get("slika") or "").startswith(("http://", "https://")) and v.get("tip") == "katalog"]
        if not vnosi or s_prijavo is None:
            return
        try:
            prijave = self.mc._prijave_streznikov()
            if prijave:
                for v in vnosi:
                    v["slika"] = s_prijavo(v["slika"], media_servers.streznik_iz_id(v.get("id")), prijave)
        except Exception as e:  # noqa: BLE001 - brez zbirke skrivnosti ostane ovitek brez prijave
            print("[SafeerMedia] ovitki polic: %s" % type(e).__name__, flush=True)

    def _polica_nadaljuj(self, zavihek: str, ogledano: dict) -> list:
        """Nedokoncano iz kataloga in knjiznice ter naslednje epizode serij, nazadnje gledano prvo."""
        po_id = {}
        for k, v in self.police.predvajanja().items():
            m = v.get("m") if isinstance(v.get("m"), dict) else {}
            if m.get("id"):
                po_id[m["id"]] = (k, m)
        izhod, serije = [], set()
        for ident, v in self._napredki().items():
            if not (isinstance(v, list) and len(v) >= 2 and ident in po_id):
                continue
            k, m = po_id[ident]
            d = self._vnos_opisa(k, m, ogledano)
            d.update(pozicija=int(v[0] or 0), trajanje=int(v[1] or 0), t=int(v[2] or 0) if len(v) > 2 else 0)
            izhod.append(d)
            if m.get("vrsta") == "serija" and m.get("tmdb_id"):
                serije.add(int(m["tmdb_id"]))
        for v in self.lokalna.nedokoncane():
            izhod.append(self._vnos_lokalni(v))
        if zavihek in ("serije", "video", "domov"):
            for v, cas in os_police.naslednje_lokalne(self.lokalna.epizode()):
                izhod.append(self._vnos_naslednje_lokalne(v, cas))
            izhod += self._naslednje_kataloga(ogledano, serije)
        izhod.sort(key=lambda d: -int(d.get("t") or 0))
        return izhod

    def _vnos_naslednje_lokalne(self, v: dict, cas: int) -> dict:
        ep = os_police.epizoda_datoteke(v["pot"])
        d = dict(self._vnos_lokalni(v), naslednja=True, t=cas)
        if ep:
            d["podnaslov"] = "S%02dE%02d" % (ep[1], ep[2])
        return d

    def _polica_nazadnje(self, zavihek: str, ogledano: dict) -> list:
        """Nazadnje dodano v knjiznico. Glasba po albumih (mapah): nov album je ena kartica, ne dvajset skladb."""
        izhod, albumi = [], set()
        for v in self.lokalna.nazadnje_dodane(200):
            if not os_police.ustreza_zavihku(zavihek, v["vrsta"]):
                continue
            d = self._vnos_lokalni(v)
            if v["vrsta"] == "glasba":
                mapa = str(Path(v["pot"]).parent)
                if mapa in albumi:
                    continue
                albumi.add(mapa)
                d.update(naslov=Path(mapa).name or d["naslov"], podnaslov=d["naslov"], album=True)
            izhod.append(d)
        return izhod

    def _polica_glasba(self, zavihek: str, ogledano: dict) -> list:
        """Nazadnje predvajana glasba (Domov): skladbe z diska po albumih (mapah) in skladbe iz kataloga ali s seznamov,
        nazadnje predvajano prvo. Brez predvajanj police ni (prazne police izpadejo)."""
        izhod, albumi = [], set()
        for v in self.lokalna.nazadnje_predvajana_glasba(200):
            mapa = str(Path(v["pot"]).parent)
            if mapa in albumi:
                continue
            albumi.add(mapa)
            d = self._vnos_lokalni(v)
            d.update(naslov=Path(mapa).name or d["naslov"], podnaslov=d["naslov"], album=True)
            izhod.append(d)
        for k, v in self.police.predvajanja().items():
            m = v.get("m") if isinstance(v.get("m"), dict) else {}
            if str(m.get("vrsta") or "") in os_police.ZVOCNE and m.get("naslov") and int(v.get("t") or 0):
                izhod.append(dict(self._vnos_opisa(k, m, ogledano), t=int(v["t"])))
        izhod.sort(key=lambda d: -int(d.get("t") or 0))
        return izhod

    def _polica_najvec(self, zavihek: str, ogledano: dict) -> list:
        izhod = [self._vnos_lokalni(v) for v in self.lokalna.najveckrat()]
        for k, v in self.police.predvajanja().items():
            n = int(v.get("n") or 0)
            if n >= os_police.NAJMANJ_ZA_NAJVEC and isinstance(v.get("m"), dict) and v["m"].get("naslov"):
                izhod.append(dict(self._vnos_opisa(k, v["m"], ogledano), n=n, t=int(v.get("t") or 0)))
        izhod.sort(key=lambda d: (-int(d.get("n") or 0), -int(d.get("t") or 0)))
        return izhod

    def _polica_priljubljene(self, zavihek: str, ogledano: dict) -> list:
        """Priljubljene; datoteke in postaje le, ce so se v knjiznici (odstranjene ne obljubljajo predvajanja)."""
        izhod = []
        for x in self.police.priljubljene():
            k, m = x["k"], dict(x.get("m") or {})
            if k.startswith("pot:"):
                v = self.lokalna.dobi(k[4:])
                if not v or not v["naVoljo"]:
                    continue
                izhod.append(self._vnos_lokalni(v))
                continue
            if k.startswith("tok:"):
                tok = self.lokalna.dobi_tok(k[4:])
                if not tok:
                    continue
                m.update(naslov=tok["ime"], vrsta=tok["vrsta"])
            if m.get("naslov"):
                izhod.append(self._vnos_opisa(k, m, ogledano))
        return izhod

    def _priljubljena(self, a: list) -> bool:
        """Srcek: [kljuc, da, opis]. Datoteka in postaja morata biti v knjiznici; opis kataloga, ki ga je Safeer
        zapisal ob predvajanju, ima prednost pred opisom s strani."""
        k, da = self._niz(a, 0), bool(a[1]) if len(a) > 1 else True
        opis = a[2] if len(a) > 2 and isinstance(a[2], dict) else {}
        if da and not k.startswith(("pot:", "tok:")) and self._je_zaseben_opis()(opis):
            return False      # zasebna vsebina ne gre med priljubljene (te so na Domov in v drugih kategorijah)
        if da and k.startswith("pot:") and not self.lokalna.dobi(k[4:]):
            return False
        if da and k.startswith("tok:") and not self.lokalna.dobi_tok(k[4:]):
            return False
        if da and not k.startswith(("pot:", "tok:")):
            opis = dict(opis, **self.police.opis(k))
        return self.police.nastavi_priljubljeno(k, da, opis)

    def _ogledano(self, a: list) -> dict:
        """»Oznaci kot ogledano/neogledano«: [kljuc, da, opis] -> {"ok", "ogledano"}. Ogledan naslov pozabi mesto
        (naslednjic od zacetka, kot Jellyfin)."""
        k, da = self._niz(a, 0), bool(a[1]) if len(a) > 1 else True
        opis = os_police.cisti_opis(a[2]) if len(a) > 2 and isinstance(a[2], dict) else {}
        if k.startswith("pot:"):
            ok = bool(self.lokalna.nastavi_ogledano(k[4:], da))
            return {"ok": ok, "ogledano": da if ok else not da}
        if k.startswith("tok:") or not os_police.veljaven_kljuc(k):
            return {"ok": False, "ogledano": False}
        if da:
            ident = str(self.police.opis(k).get("id") or opis.get("id") or "")
            d = self._napredki()
            if ident and d.pop(ident, None) is not None:
                self._pisi_napredke(d)
            if opis and not self.police.opis(k):
                self.police.zapomni(k, opis)      # rocno oznacena epizoda: naslov serije za »Naslednja epizoda«
        return {"ok": True, "ogledano": self.police.nastavi_ogledano(k, da)}

    def _polica_predvajaj(self, a: list, moja: Optional[int] = None) -> Optional[dict]:
        """Vnos s police kataloga: [kljuc, opis s strani]. Najprej isti id kot prej (napredek je pod njim), sicer
        epizodo ali film znova sestavi po TMDB, za postajo ali skladbo pa uporabi shranjeni naslov toka."""
        k = self._niz(a, 0)
        if not os_police.veljaven_kljuc(k) or k.startswith(("pot:", "tok:")):
            return None
        stran = os_police.cisti_opis(a[1]) if len(a) > 1 and isinstance(a[1], dict) else {}
        m = self.police.opis(k) or stran
        ident = str(m.get("id") or "")
        if moja is None:
            moja = self._nova_zahteva()
        if ident:
            izid = self._predvajaj_vnos([ident], moja)
            if izid or not self._zahteva_velja(moja):
                return izid
        epizoda = os_police.razcleni_kljuc_epizode(k)
        item = None
        if epizoda is not None:
            naslov = str(m.get("naslov") or stran.get("naslov") or "")
            item = self.mc.episode_item(epizoda[0], epizoda[1], epizoda[2], naslov)
        elif k.startswith("tmdb:film:") and k[10:].isdigit():
            item = self.mc.movie_item(int(k[10:]), str(m.get("naslov") or ""))
        if not self._zahteva_velja(moja):
            return None
        if item and item.get("id"):
            return self._predvajaj_vnos([str(item["id"])], moja)
        if m.get("url"):
            # Naslov s streznika je na polici brez prijave (cisti_opis): prijavo doda Medijski center zdaj.
            s_prijavo = getattr(self.mc, "s_prijavo", None)
            url = s_prijavo(m["url"], media_servers.streznik_iz_id(ident)) if s_prijavo else m["url"]
            return self._predvajaj_razresen({"id": ident or k, "naslov": m.get("naslov") or "", "vrsta": m.get("vrsta") or "",
                                             "url": url, "izvajalec": m.get("izvajalec") or "",
                                             "slika": m.get("slika") or ""}, ident or k, moja)
        return None

    def _predvajan_tok(self, a: list) -> int:
        """Shranjena postaja (Dodaj > TV/radio tok) se je zacela: steje za »Najveckrat predvajano«.
        Domaci predvajalnik za te postaje knjiznici ne javlja mesta, zato steje zacetek, ki ga je izbral uporabnik."""
        url = self._niz(a, 0)
        tok = self.lokalna.dobi_tok(url) if url else None
        if not tok:
            return 0
        return self.police.stej("tok:" + url, {"naslov": tok["ime"], "vrsta": tok["vrsta"]})

    # ------------------------------------------------------------------ naslednja epizoda
    def _epizod_v_sezoni(self, tmdb: int, predpomnilnik: dict) -> Callable[[int], int]:
        """Stevilo ze predvajanih epizod sezone po TMDB (prihodnje epizode se ne stejejo)."""
        danes = time.strftime("%Y-%m-%d")

        def epizod(s: int) -> int:
            if s not in predpomnilnik:
                epizode = (self.mc.season(tmdb, s) or {}).get("epizode") or []
                predpomnilnik[s] = [e for e in epizode if str(e.get("datum") or "9999") <= danes]
            return len(predpomnilnik[s])
        return epizod

    def _naslednja_epizoda_kataloga(self, tmdb: int, s: int, e: int, ogledano: dict) -> Optional[dict]:
        """Prva naslednja neogledana epizoda (najvec 12 korakov naprej) z naslovom in sliko iz TMDB.

        Izid (tudi »ni je« ali TMDB ni dosegljiv) velja 30 min: polica se nalozi ob vsaki menjavi zavihka in brez
        omrezja ne sme vsakic znova cakati na TMDB."""
        kljuc, zdaj = (tmdb, s, e), time.monotonic()
        prej = self._naslednje.get(kljuc)
        if prej and zdaj - prej[0] < 1800:
            return prej[1]
        izid = self._poisci_naslednjo(tmdb, s, e, ogledano)
        if len(self._naslednje) > 200:
            self._naslednje.clear()
        self._naslednje[kljuc] = (zdaj, izid)
        return izid

    def _poisci_naslednjo(self, tmdb: int, s: int, e: int, ogledano: dict) -> Optional[dict]:
        sezone: dict = {}
        epizod = self._epizod_v_sezoni(tmdb, sezone)
        for _ in range(12):
            naslednja = os_police.naslednja_kataloga(s, e, epizod)
            if naslednja is None:
                return None
            s, e = naslednja
            if "tmdb:tv:%d:%d:%d" % (tmdb, s, e) not in ogledano:
                podatki = next((x for x in sezone.get(s, []) if int(x.get("stevilka") or 0) == e), {})
                return {"sezona": s, "epizoda": e, "naslov": str(podatki.get("naslov") or ""),
                        "slika": str(podatki.get("slika") or "")}
        return None

    def _vnos_naslednje(self, tmdb: int, kljuc_prej: str, nasl: dict) -> dict:
        m = self.police.opis(kljuc_prej)
        serija = str(m.get("naslov") or "").split(" · ")[0]
        oznaka = "S%02dE%02d" % (nasl["sezona"], nasl["epizoda"])
        return {"kljuc": "tmdb:tv:%d:%d:%d" % (tmdb, nasl["sezona"], nasl["epizoda"]), "tip": "katalog",
                "naslov": serija or nasl["naslov"] or oznaka, "vrsta": "serija", "tmdb_id": tmdb,
                "sezona": nasl["sezona"], "epizoda": nasl["epizoda"], "naslednja": True, "ogledano": False,
                "podnaslov": oznaka + (" · " + nasl["naslov"] if nasl["naslov"] else ""),
                "slika": nasl["slika"] or str(m.get("slika") or "")}

    def _naslednje_kataloga(self, ogledano: dict, zasedene: set) -> list:
        """Naslednja epizoda za serije iz kataloga, gledane v zadnjih 180 dneh (najvec 6 - vsaka vprasa TMDB)."""
        zadnje: dict = {}
        meja = time.time() - os_police.NASLEDNJA_DNI * 86400
        for k, cas in ogledano.items():
            r = os_police.razcleni_kljuc_epizode(k)
            if r is None or cas < meja or r[0] in zasedene:
                continue
            if r[0] not in zadnje or (cas, r[1], r[2]) > zadnje[r[0]][0]:
                zadnje[r[0]] = ((cas, r[1], r[2]), k)
        izhod = []
        for tmdb, ((cas, s, e), k) in sorted(zadnje.items(), key=lambda kv: -kv[1][0][0])[:6]:
            nasl = self._naslednja_epizoda_kataloga(tmdb, s, e, ogledano)
            if nasl:
                izhod.append(dict(self._vnos_naslednje(tmdb, k, nasl), t=cas))
        return izhod

    def _ponudi(self, ponudba: dict) -> None:
        ponudba = dict(ponudba, zeton=secrets.token_hex(8), cas=time.monotonic())
        with self._zaklep_ponudbe:
            self._ponudba = ponudba
        self.dogodek("mediaNaslednja", {k: v for k, v in ponudba.items() if k != "cas"})

    def _vzemi_ponudbo(self, zeton: str) -> Optional[dict]:
        with self._zaklep_ponudbe:
            p = self._ponudba
            if not p or not zeton or p["zeton"] != zeton or time.monotonic() - p["cas"] > 600:
                return None
            self._ponudba = None
        self.dogodek("mediaNaslednjaKonec", {"zeton": zeton})
        return p

    def _preklici_ponudbo(self) -> None:
        with self._zaklep_ponudbe:
            p, self._ponudba = self._ponudba, None
        if p:
            self.dogodek("mediaNaslednjaKonec", {"zeton": p["zeton"]})

    def _naslednja_predvajaj(self, a: list) -> Optional[dict]:
        """Ponujeno epizodo zacne prvi pogled, ki to zahteva; datoteko iz knjiznice odpre stran (odpriLokalniMedij)."""
        p = self._vzemi_ponudbo(self._niz(a, 0))
        if p is None:
            return None
        if p.get("tip") == "lokalno":
            return {"tip": "lokalno", "pot": p.get("pot") or ""}
        return self._polica_predvajaj([p["kljuc"], p])

    def _naslednja_preklici(self, a: list) -> bool:
        return self._vzemi_ponudbo(self._niz(a, 0)) is not None

    def ponujena_naslednja(self) -> Optional[dict]:
        """Za okno predvajalnika (safeer_os.py): trenutna ponudba naslednje epizode ali None. Okno jo lahko pokaze samo
        in jo zacne z izvedi("mediaNaslednjaPredvajaj", [zeton]) - zeton jo porabi enkrat za vsa okna."""
        with self._zaklep_ponudbe:
            p = self._ponudba
            return {k: v for k, v in p.items() if k != "cas"} if p else None

    def _ponudi_naslednjo_kataloga(self, epizoda: tuple, kljuc: str) -> None:
        try:
            tmdb, s, e = epizoda
            nasl = self._naslednja_epizoda_kataloga(tmdb, s, e, self.police.ogledano())
            if nasl:
                self._ponudi(self._vnos_naslednje(tmdb, kljuc, nasl))
        except Exception as e:  # noqa: BLE001 - brez TMDB ni ponudbe; predvajanje je ze koncano
            print("[SafeerMedia] naslednja epizoda: %s" % type(e).__name__, flush=True)

    def _konec_lokalne(self, uri: str) -> None:
        """Film ali epizoda iz krajevne knjiznice je odigrana do konca: ogledana; po epizodi ponudimo naslednjo.
        Tece v ozadni niti (konec); ponudba gre na glavno nit (v_glavni)."""
        if not uri.startswith("file://"):
            return
        pot = urllib.parse.unquote(urllib.parse.urlsplit(uri).path)
        try:
            v = self.lokalna.dobi(pot)
            if not v or v["vrsta"] not in ("filmi", "serije"):
                return
            self.lokalna.nastavi_ogledano(pot, True)
            if v["vrsta"] != "serije":
                return
            epizode = {x["pot"]: x for x in self.lokalna.epizode()}
            naslednja = os_police.naslednja_lokalna(pot, epizode.keys())
            x = epizode.get(naslednja or "")
            if x and x["naVoljo"] and not x["ogledano"]:
                ponudba = self._vnos_naslednje_lokalne(x, int(time.time()))
                self.v_glavni(lambda: self._ponudi(ponudba) and False)
        except Exception as e:  # noqa: BLE001 - baza zaklenjena: predvajanje se konca brez ponudbe
            print("[SafeerMedia] konec datoteke: %s" % type(e).__name__, flush=True)

    def zapri(self) -> None:
        self._yt = None
