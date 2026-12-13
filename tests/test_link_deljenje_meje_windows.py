"""Link Core uskladitev s TV (13. 12. 2026): odgovor huba najvec 1 MiB, prevzem najvec 8 GiB, najmanjsa hitrost 32 KiB/s."""
import os
import tempfile
import unittest
from unittest import mock

from core import link_deljenje


class _Povezava:
    def __init__(self, odgovor):
        self._o = odgovor

    def putrequest(self, *a, **k): pass
    def putheader(self, *a, **k): pass
    def endheaders(self): pass
    def send(self, kos): pass
    def request(self, *a, **k): pass
    def getresponse(self): return self._o
    def close(self): pass


class _Odgovor:
    status = 200

    def __init__(self, bajti):
        self.ostalo, self.prebrano = bajti, 0

    def read(self, n=None):
        k = self.ostalo if n is None else min(n, self.ostalo)
        self.ostalo -= k
        self.prebrano += k
        return b"x" * k


class _Tok:
    status = 200

    def __init__(self, napovedano=None):
        self.napovedano, self.prebrano = napovedano, 0

    def getheader(self, ime, privzeto=None):
        return str(self.napovedano) if ime == "Content-Length" and self.napovedano is not None else privzeto

    def read(self, n=None):
        k = n or 65536
        if self.prebrano > 64 * 1024 * 1024:
            return b""
        self.prebrano += k
        return b"x" * k


class _PocasenTok(_Tok):
    def __init__(self, ura, bps, trajanje_s):
        super().__init__()
        self.ura, self.bps, self.ostalo = ura, bps, trajanje_s

    def read(self, n=None):
        if self.ostalo <= 0:
            return b""
        self.ostalo -= 1
        self.ura[0] += 1.0
        return b"x" * self.bps


def _prevzem(tok, **zakrpe):
    with tempfile.TemporaryDirectory() as d:
        with mock.patch.object(link_deljenje.link_tls, "_PripetaHttps", lambda *a, **k: _Povezava(tok)):
            ctx = [mock.patch.object(link_deljenje, k, v) for k, v in zakrpe.items()]
            for c in ctx:
                c.start()
            try:
                r = link_deljenje._prevzemi("wss://h:1", "o", "/p", "datoteka.bin", "", d)
            finally:
                for c in ctx:
                    c.stop()
        return r, os.listdir(d)


class MejeWindows(unittest.TestCase):
    def test_prevelik_odgovor_huba_se_ne_prebere_do_konca(self):
        o = _Odgovor(50 * 1024 * 1024)
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"a")
        try:
            with mock.patch.object(link_deljenje.link_tls, "_PripetaHttps", lambda *a, **k: _Povezava(o)):
                r = link_deljenje.poslji_datoteko("wss://h:1", "z", "o", "id", "cilj", f.name)
        finally:
            os.unlink(f.name)
        self.assertLessEqual(o.prebrano, 1024 * 1024 + 1)
        self.assertFalse(r[0])

    def test_napovedana_prevelika_velikost_se_ne_bere(self):
        tok = _Tok(napovedano=10 * 1024 * 1024)
        r, datoteke = _prevzem(tok, NAJVEC_PREJEM=1024 * 1024)
        self.assertEqual((r[0], r[1]), (None, "datoteka je prevelika"))
        self.assertEqual(tok.prebrano, 0)
        self.assertEqual(datoteke, [])

    def test_neskoncen_tok_se_prekine_in_delno_zavrze(self):
        tok = _Tok()
        r, datoteke = _prevzem(tok, NAJVEC_PREJEM=1024 * 1024)
        self.assertIsNone(r[0])
        self.assertLessEqual(tok.prebrano, 1024 * 1024 + 64 * 1024)
        self.assertEqual(datoteke, [])

    def test_pocasen_tok_se_prekine_nad_mejo_pride_skozi(self):
        for bps, uspeh in ((1024, False), (40 * 1024, True)):
            ura = [1000.0]
            tok = _PocasenTok(ura, bps, 600)
            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(link_deljenje.link_tls, "_PripetaHttps", lambda *a, **k: _Povezava(tok)), \
                    mock.patch.object(link_deljenje.time, "monotonic", lambda: ura[0]):
                r = link_deljenje._prevzemi("wss://h:1", "o", "/p", "d.bin", "", d)
                self.assertEqual(r[0] is not None, uspeh, r)
                if not uspeh:
                    self.assertIn("prepocasen", r[1])
                    self.assertLess(ura[0] - 1000.0, 200)
                    self.assertEqual(os.listdir(d), [])


if __name__ == "__main__":
    unittest.main()
