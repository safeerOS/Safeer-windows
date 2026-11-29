"""»Predvajaj na« z Windows (lastnik 29. 11. 2026): film iz kataloga gre napravi kot identiteta (media.play) in se tam
zacne sam; brez identitete ali brez zmoznosti ostane ponudba datoteke (play.offer)."""
import json
import os
import sys
import threading
import types
import unittest

KOREN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, KOREN)
sys.path.insert(0, os.path.join(KOREN, "windows"))

from safeer_windows import os_app  # noqa: E402

FILM = {"url": "stremio:https://v3-cinemeta.strem.io|movie|tt1375666", "naslov": "Inception", "vrsta": "film"}


class Backend:
    def __init__(self, zmoznosti):
        self.poslano, self.ponudbe = [], []
        self._n = [{"id": "tv1", "ime": "TV", "ta": False, "ozji": True, "zmoznosti": zmoznosti}]

    def vse_naprave(self):
        return [dict(n) for n in self._n]

    def ukaz_pocakaj(self, nid, dejanje, parametri, cas=12.0):
        self.poslano.append((nid, dejanje, parametri))
        return {"ok": True, "data": {}}

    def predaja_ponudi(self, nid):
        self.ponudbe.append(nid)
        return {"ok": True, "prikaz": ""}


def _app(backend, item, polozaj=0.0):
    a = types.SimpleNamespace(control_backend=backend, media_player=types.SimpleNamespace(current_item=item),
                              _media_kljuc=threading.Lock(), _media_stanje={"polozaj": polozaj})
    return a


class PredvajajNaWin(unittest.TestCase):
    def test_film_gre_kot_media_play_s_polozajem(self):
        b = Backend(["remote", "media", "media.play"])
        r = _klic(b, FILM, 61.5)
        self.assertTrue(r["ok"])
        self.assertEqual(r["prikaz"], "predvaja")
        nid, dejanje, p = b.poslano[0]
        self.assertEqual((nid, dejanje), ("tv1", "media.play"))
        self.assertEqual(p["vrsta"], "film")
        self.assertEqual(p["id"], "tt1375666")
        self.assertEqual(p["polozajMs"], "61500")
        self.assertEqual(b.ponudbe, [])

    def test_naprava_brez_media_play_dobi_ponudbo(self):
        b = Backend(["remote", "media"])
        r = _klic(b, FILM)
        self.assertEqual(b.poslano, [])
        self.assertEqual(b.ponudbe, ["tv1"])
        self.assertTrue(r["ok"])

    def test_lastna_datoteka_brez_imdb_dobi_ponudbo(self):
        b = Backend(["remote", "media", "media.play"])
        _klic(b, {"url": "file:///C:/Video/dopust.mp4", "naslov": "dopust"})
        self.assertEqual(b.poslano, [])
        self.assertEqual(b.ponudbe, ["tv1"])

    def test_naprava_izven_ozjega_kroga_ne_dobi_media_play(self):
        b = Backend(["remote", "media", "media.play"])
        b._n[0]["ozji"] = False
        _klic(b, FILM)
        self.assertEqual(b.poslano, [])


def _razred():
    for v in vars(os_app).values():
        if isinstance(v, type) and "_poslji_na_napravo" in vars(v):
            return v
    raise AssertionError("_poslji_na_napravo ni v os_app")


def _klic(b, item, polozaj=0.0):
    return _razred()._poslji_na_napravo(_app(b, item, polozaj), "tv1")


if __name__ == "__main__":
    unittest.main()
