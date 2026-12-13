"""Skupen preverjevalnik naslovov za prenose po omrezju (L1, Suricode 8548b334).

Pravila (enaka za zacetni naslov in za vsak skok preusmeritve; kot core/os_media.py PreverjenSkok):
- samo ``https``; ``http`` le z ``dovoli_http=True`` (javni seznami in ikone) ali v domacem omrezju;
- poverilnice v naslovu so zavrnjene;
- gostitelj mora imeti same javne naslove (DNS enkrat; povezava gre samo na preverjene naslove);
- domace omrezje (``dovoli_domace=True``) velja samo, ce je zacetni naslov, ki ga je izbral uporabnik, sam domac
  (``dovoli_domace=None``): z javne strani ali preusmeritve nikoli v domace omrezje;
- preusmeritev s ``https`` na ``http`` je zavrnjena;
- na zanko (ta racunalnik) vodi samo naslov, ki ga je uporabnik sam nastavil tja, in preusmeritev z zanke;
- ``gostitelji`` (npr. Twitch) omeji gostitelje na seznam, tudi za vsak skok.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional


class ZavrnjenNaslov(ValueError):
    """Naslov ni dovoljen za prenos po omrezju."""


_LOKALNE_KONCNICE = (".local", ".lan", ".home.arpa")


#: Predponi, kjer so zadnji 32 biti naslov IPv4: NAT64 in opuscena oblika ::a.b.c.d.
_VDELANI_V4 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("::/96"))


def _vdelan_v4(ip):
    """IPv4, ki ga naslov je ali ga nosi v sebi (::ffff:, 6to4, Teredo, NAT64); None, ce ga nima."""
    if ip.version == 4:
        return ip
    v4 = ip.ipv4_mapped or ip.sixtofour or (ip.teredo or (None, None))[1]
    if v4 is None and int(ip) > 1 and any(ip in m for m in _VDELANI_V4):
        v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return v4


def _ni_javen(naslov: str) -> bool:
    """Naslov, ki ni javen (zasebni, zanka, povezavno-lokalni, CGNAT, vecvrstni ...), tudi ce je IPv4 vdelan v IPv6."""
    try:
        ip = ipaddress.ip_address(naslov.split("%", 1)[0])
    except ValueError:
        return True
    ip = getattr(ip, "ipv4_mapped", None) or ip
    v4 = _vdelan_v4(ip)
    return not ip.is_global or ip.is_multicast or (v4 is not None and (not v4.is_global or v4.is_multicast))


def _povezavni_v4(naslov: str) -> bool:
    """169.254.0.0/16 (tudi metapodatki oblaka) - ne velja niti za domace omrezje. fe80:: ostane (naprave .local)."""
    try:
        v4 = _vdelan_v4(ipaddress.ip_address(naslov.split("%", 1)[0]))
    except ValueError:
        return False
    return v4 is not None and v4.is_link_local


def _je_zanka(naslov: str) -> bool:
    """Ta racunalnik: 127.0.0.0/8, ::1, 0.0.0.0 in ::, tudi vdelano v IPv6; imeni localhost in *.localhost."""
    n = str(naslov or "").lower().rstrip(".")
    if n == "localhost" or n.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(n.split("%", 1)[0])
    except ValueError:
        return False
    return any(a is not None and (a.is_loopback or a.is_unspecified) for a in (ip, _vdelan_v4(ip)))


def _je_lokalno_ime(gostitelj: str) -> bool:
    g = (gostitelj or "").lower().rstrip(".")
    return g == "localhost" or g.endswith((".localhost", *_LOKALNE_KONCNICE))


def _naslovi(gostitelj: str, vrata: int) -> list[str]:
    """Vsi naslovi imena (getaddrinfo enkrat), po vrsti in brez ponovitev."""
    try:
        izid: list[str] = []
        for *_x, naslov in socket.getaddrinfo(gostitelj, vrata, type=socket.SOCK_STREAM):
            if naslov[0] not in izid:
                izid.append(naslov[0])
        return izid
    except (OSError, UnicodeError) as napaka:
        raise ZavrnjenNaslov(f"naslova ni mogoce razresiti: {gostitelj}") from napaka


def _privzeta_vrata(deli) -> int:
    return deli.port or (443 if deli.scheme == "https" else 80)


def _prek_posrednika(shema: str, gostitelj: str) -> bool:
    """Ali bo urllib za ta naslov uporabil nastavljeni posrednik (http_proxy, https_proxy)."""
    return bool(urllib.request.getproxies().get(shema)) and not urllib.request.proxy_bypass(gostitelj)


def _preveri(url: str, dovoli_http: bool, dovoli_domace: Optional[bool], gostitelji=None, zavrni=None,
             samo_domaci: bool = False, zanka: bool = True) -> tuple:
    """(gostitelj, vrata, naslovi) dovoljenega naslova; naslovi so natanko tisti, ki so bili preverjeni."""
    try:
        deli = urllib.parse.urlsplit(str(url or "").strip())
        vrata = _privzeta_vrata(deli)  # neveljavna vrata sprozijo ValueError
    except ValueError as napaka:
        raise ZavrnjenNaslov(f"neveljaven naslov: {url!r}") from napaka
    gostitelj = (deli.hostname or "").lower()
    if deli.scheme not in ("http", "https"):
        raise ZavrnjenNaslov(f"shema {deli.scheme!r} ni dovoljena (samo http(s))")
    if not gostitelj or deli.username or deli.password:
        raise ZavrnjenNaslov("naslov brez gostitelja ali s poverilnicami ni dovoljen")
    if "%" in gostitelj and ":" not in gostitelj:  # urllib %XX odkodira: povezal bi se na drugo ime od preverjenega
        raise ZavrnjenNaslov("odstotni zapis v imenu gostitelja ni dovoljen")
    if gostitelji is not None and not any(gostitelj == k[1:] or gostitelj.endswith(k) for k in gostitelji):
        raise ZavrnjenNaslov(f"gostitelj {gostitelj} ni na seznamu dovoljenih")
    if dovoli_domace is False and _je_lokalno_ime(gostitelj):
        raise ZavrnjenNaslov("krajevno ime ni dovoljeno")
    # Posredniku zaupamo (lastnik, 10. 12. 2026): ime, ki ga krajevni DNS ne pozna, razresi on.
    posrednik = _prek_posrednika(deli.scheme, gostitelj)
    try:
        naslovi = _naslovi(gostitelj, vrata)
    except ZavrnjenNaslov:
        if not posrednik:
            raise
        naslovi = []
    # .local z javnim IPv6: po http (tudi ob preverbi in preusmeritvi) samo domaci naslovi, ce jih ima.
    if naslovi and _je_lokalno_ime(gostitelj) and (samo_domaci or deli.scheme == "http"):
        domaci = [n for n in naslovi if _ni_javen(n)]
        if samo_domaci and not domaci:
            raise ZavrnjenNaslov(f"krajevno ime {gostitelj} nima domacega naslova")
        naslovi = domaci or naslovi
    if any(_povezavni_v4(n) for n in naslovi):
        raise ZavrnjenNaslov(f"gostitelj {gostitelj} se razresi v povezavno-lokalni naslov")
    if not zanka and any(_je_zanka(n) for n in (gostitelj, *naslovi)):
        raise ZavrnjenNaslov(f"gostitelj {gostitelj} je ta racunalnik")
    if zavrni is not None and any(zavrni(n) for n in naslovi):
        raise ZavrnjenNaslov(f"gostitelj {gostitelj} se razresi v prepovedan naslov")
    domac = bool(naslovi) and all(_ni_javen(n) for n in naslovi)
    if dovoli_domace is None:  # zacetni naslov uporabnika: odloci ista razresitev, ki se pripne
        dovoli_domace = domac
    if (not naslovi and not posrednik) or (not dovoli_domace and any(_ni_javen(n) for n in naslovi)):
        raise ZavrnjenNaslov(f"gostitelj {gostitelj} se razresi v ne-javen naslov")
    if deli.scheme == "http" and not (dovoli_http or domac):
        raise ZavrnjenNaslov("http na javnega gostitelja ni dovoljen")
    return gostitelj, vrata, naslovi


def preveri_naslov(url: str, *, dovoli_http: bool = False, dovoli_domace: bool = False, gostitelji=None) -> str:
    """Vrne isti naslov, ce je dovoljen, sicer ZavrnjenNaslov."""
    _preveri(url, dovoli_http, dovoli_domace, gostitelji)
    return str(url).strip()


def je_zanka(url: str) -> bool:
    """Ali je uporabnik sam vpisal ta racunalnik (localhost, 127.x, ::1) - samo tedaj smejo na zanko tudi naslovi iz
    njegovih podatkov. Brez DNS: druga razresitev bi bila vrata za DNS rebinding."""
    try:
        return _je_zanka(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        return False


def je_domac(url: str) -> bool:
    """Ali je naslov, ki ga je vpisal uporabnik, v domacem omrezju (vsi naslovi ne-javni ali krajevno ime)."""
    try:
        lokalno = _je_lokalno_ime(urllib.parse.urlsplit(url).hostname or "")  # .local ima lahko tudi javni IPv6
        naslovi = _preveri(url, True, True if lokalno else None)[2]
    except ValueError:  # tudi ZavrnjenNaslov
        return False
    return lokalno or (bool(naslovi) and all(_ni_javen(n) for n in naslovi))


class VarenSkok(urllib.request.HTTPRedirectHandler):
    """Preusmeritev: vsak skok posebej; cilj se preveri in pripne tu, da se povezava ne razresi znova."""

    def __init__(self, *, dovoli_http: bool = False, dovoli_domace: bool = False, gostitelji=None, dovoli_skok=None,
                 zavrni=None, samo_domaci: bool = False):
        super().__init__()
        self._samo_domaci = samo_domaci
        self._dovoli_skok = dovoli_skok
        self._zavrni = zavrni
        self._dovoli_http = dovoli_http
        self._dovoli_domace = dovoli_domace
        self._gostitelji = gostitelji

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self._dovoli_skok is not None and not self._dovoli_skok(req.full_url, newurl):
            return None  # urllib: HTTPError s kodo 3xx
        # Na zanko sme preusmeriti samo skok, ki je ze na zanki (V4).
        prej = getattr(req, "_varen_pripeto", None)
        s_zanke = any(_je_zanka(n) for n in (urllib.parse.urlsplit(req.full_url).hostname or "", *(prej[2] if prej else ())))
        try:
            pripeto = _preveri(newurl, self._dovoli_http, self._dovoli_domace, self._gostitelji, self._zavrni,
                               self._samo_domaci, zanka=s_zanke)
        except ZavrnjenNaslov as napaka:
            raise urllib.error.HTTPError(req.full_url, code, f"preusmeritev zavrnjena: {napaka}",
                                         headers, fp) from napaka
        if urllib.parse.urlsplit(req.full_url).scheme == "https" and urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.HTTPError(req.full_url, code, "preusmeritev s https na http zavrnjena",
                                         headers, fp)
        izid = super().redirect_request(req, fp, code, msg, headers, newurl)
        if izid is not None:
            izid._varen_pripeto = pripeto
            # urllib glavo Authorization prenese na nov naslov: na drug gostitelj ne sme.
            if urllib.parse.urlsplit(req.full_url).netloc != urllib.parse.urlsplit(newurl).netloc:
                izid.remove_header("Authorization")
        return izid


def _odpiralec_naslovov(naslovi: list[str]):
    """Kot socket.create_connection, a vedno na enega od ze preverjenih naslovov (ime se ne razresi znova)."""
    def odpri(naslov, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        napaka: Optional[OSError] = None
        for n in naslovi:
            try:
                return socket.create_connection((n, naslov[1]), timeout, source_address)
            except OSError as e:
                napaka = e
        raise napaka or OSError("ni naslova")
    return odpri


def _pripeta_povezava(osnova, req):
    """Razred povezave za to zahtevo: samo na naslove iz _preveri."""
    pripeto = getattr(req, "_varen_pripeto", None)

    posrednik = req.has_proxy() or getattr(req, "_tunnel_host", None)

    class Povezava(osnova):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            if pripeto and not posrednik:
                if (str(self.host).lower(), self.port) != pripeto[:2]:
                    raise ZavrnjenNaslov(f"povezava na {self.host} ni na preverjenega gostitelja {pripeto[0]}")
                self._create_connection = _odpiralec_naslovov(pripeto[2])
    return Povezava


class _PripetHttp(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_pripeta_povezava(http.client.HTTPConnection, req), req)


class _PripetHttps(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_pripeta_povezava(http.client.HTTPSConnection, req), req,
                            context=self._context)


def odpri_varno(url, *, glave: Optional[dict] = None, timeout: float = 30, dovoli_http: bool = False,
                dovoli_domace: Optional[bool] = False, domace_izid: Optional[list] = None, gostitelji=None,
                dovoli_skok=None, zavrni=None, samo_domaci: bool = False, zanka: bool = True):
    """Odpre naslov po preverbi in s preverbo vsake preusmeritve (kontekstni upravitelj, kot urlopen).

    ``url`` je niz ali pripravljena ``urllib.request.Request`` (metoda, telo, glave). ``dovoli_domace=None``: naslov je
    izbral uporabnik; domace omrezje je dovoljeno, ce so vsi njegovi pripeti naslovi domaci. Odlocitev se doda v
    ``domace_izid`` se pred povezavo (velja tudi ob napaki strani). ``dovoli_skok(od, do)``: dodatno pravilo
    preusmeritve; ``zavrni(naslov_ip)``: naslovi, ki so prepovedani tudi v domacem omrezju. ``zanka=False``: naslov iz
    tujih podatkov, ko uporabnikov nastavljeni naslov ni na tem racunalniku."""
    zahteva = url if isinstance(url, urllib.request.Request) else urllib.request.Request(url, headers=dict(glave or {}))
    pripeto = _preveri(zahteva.full_url, dovoli_http, dovoli_domace, gostitelji, zavrni, samo_domaci, zanka)
    if dovoli_domace is None:
        dovoli_domace = bool(pripeto[2]) and all(_ni_javen(n) for n in pripeto[2])
    if domace_izid is not None:
        domace_izid.append(dovoli_domace)
    zahteva._varen_pripeto = pripeto
    odpiralec = urllib.request.build_opener(
        VarenSkok(dovoli_http=dovoli_http, dovoli_domace=dovoli_domace, gostitelji=gostitelji, dovoli_skok=dovoli_skok,
                  zavrni=zavrni, samo_domaci=samo_domaci), _PripetHttp(), _PripetHttps())
    return odpiralec.open(zahteva, timeout=timeout)


def odpri_z_zetonom(zahteva: urllib.request.Request, timeout: float):
    """Zahteva z zetonom ali kljucem: brez preusmeritev. Po http (cistopis) samo v domace omrezje in na pripet naslov;
    https varuje potrdilo."""
    if zahteva.type not in ("http", "https"):   # file://, ftp://, data: bi odprl privzeti urllib
        raise urllib.error.URLError(f"shema {zahteva.type!r} ni dovoljena (samo http(s))")
    http_ = zahteva.type == "http"
    try:
        # https: potrdilo varuje, domace in javne naslove smemo mesati; 169.254 in poverilnice so zavrnjene povsod.
        return odpri_varno(zahteva, timeout=timeout, dovoli_domace=None if http_ else True,
                           dovoli_skok=lambda _od, _do: False, samo_domaci=http_)
    except ZavrnjenNaslov as napaka:
        raise urllib.error.URLError(str(napaka)) from napaka
