"""urlopen s preverjeno shemo: dinamicen naslov ne sme odpreti file:, ftp: ali data: (Suricode, urllib).

Shema se preveri na zacetnem naslovu IN na vsaki preusmeritvi (urllib sicer sledi tudi na ftp:)."""
from __future__ import annotations

import urllib.parse
import urllib.request

_DOVOLJENE = ("http", "https")


def _preveri(url, dovoljene):
    deli = urllib.parse.urlsplit(url)
    if deli.scheme.lower() not in dovoljene or not deli.hostname:
        raise ValueError("naslov ni dovoljen: shema %r, gostitelj %r" % (deli.scheme, deli.hostname or ""))


class _Preusmeritve(urllib.request.HTTPRedirectHandler):
    def __init__(self, dovoljene):
        self._dovoljene = dovoljene

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _preveri(urllib.parse.urljoin(req.full_url, newurl), self._dovoljene)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def odpri(zahteva, data=None, timeout=None, *, dovoljene=_DOVOLJENE, **kw):
    """Kot urllib.request.urlopen, a zavrne drugo shemo in prazen gostitelj (ValueError), tudi pri preusmeritvi."""
    _preveri(zahteva.full_url if isinstance(zahteva, urllib.request.Request) else str(zahteva), dovoljene)
    obdelovalci = [_Preusmeritve(dovoljene)]
    if "context" in kw:
        obdelovalci.append(urllib.request.HTTPSHandler(context=kw.pop("context")))
    if kw:
        raise TypeError("nepodprti argumenti: %s" % ", ".join(sorted(kw)))
    ukaz = {} if timeout is None else {"timeout": timeout}
    return urllib.request.build_opener(*obdelovalci).open(zahteva, data, **ukaz)  # nosec B310 - shema preverjena
