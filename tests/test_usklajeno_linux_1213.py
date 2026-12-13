"""Windows uskladitev z Linuxom (13. 12. 2026): barvne oznake zajema, most »kopiraj«, meja prevzema."""
import pathlib
import sys
import unittest

KOREN = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KOREN / "windows"))

from safeer_windows import zajem_zaslona as z  # noqa: E402
from core import link_deljenje  # noqa: E402


class _Kodirnik:
    pass


class _KodirnikBrezLastnosti:
    __slots__ = ("color_range",)       # druge lastnosti PyAV te razlicice ne pozna


class BarvneOznake(unittest.TestCase):
    def test_nastavi_polni_razpon_in_bt709(self):
        c = _Kodirnik()
        self.assertEqual(z.barvne_oznake(c), [])
        self.assertEqual((c.color_range, c.colorspace, c.color_primaries, c.color_trc), (2, 1, 1, 1))

    def test_nesprejeta_oznaka_ne_podre_zajema(self):
        c = _KodirnikBrezLastnosti()
        zavrnjeno = z.barvne_oznake(c)
        self.assertEqual(c.color_range, 2)
        self.assertEqual(sorted(zavrnjeno), ["color_primaries", "color_trc", "colorspace"])

    def test_x264_nosi_oznake_v_vui(self):
        p = z._moznosti("libx264")["x264-params"]
        for kos in ("fullrange=on", "colorprim=bt709", "transfer=bt709", "colormatrix=bt709"):
            self.assertIn(kos, p)

    def test_pretvorba_poskusi_od_bogatejse_do_prazne(self):
        klici = []

        class Okvir:
            def reformat(self, **k):
                klici.append(sorted(k))
                if "dst_color_range" in k or "threads" in k:
                    raise TypeError("neznan argument")
                return "ok"
        self.assertEqual(z._pretvori(Okvir(), 1920, 1080, "nv12"), "ok")
        self.assertIn("dst_color_range", klici[0])          # najprej poskusi polni razpon
        self.assertEqual(klici[-1], ["format", "height", "width"])


class MostKopiraj(unittest.TestCase):
    def test_windows_most_pozna_metodo_kopiraj(self):
        koda = (KOREN / "windows" / "safeer_windows" / "os_app.py").read_text(encoding="utf-8")
        self.assertIn('if metoda == "kopiraj":', koda)
        self.assertIn("def _kopiraj(self, besedilo", koda)

    def test_vsak_klic_kopiraj_v_vmesniku_ima_metodo(self):
        js = (KOREN / "assets" / "os" / "os.js").read_text(encoding="utf-8")
        if 'klic("kopiraj"' in js:
            self.test_windows_most_pozna_metodo_kopiraj()


class MejaPrevzema(unittest.TestCase):
    def test_meja_je_dvakrat_najvecja_zakonita_velikost(self):
        # Linux: 2 * link_delta.NAJVEC_VELIKOST (4 GiB); Windows link_delta nima, zato je vrednost trdo zapisana.
        self.assertEqual(link_deljenje.NAJVEC_PREJEM, 2 * 4 * 1024 ** 3)


if __name__ == "__main__":
    unittest.main()
