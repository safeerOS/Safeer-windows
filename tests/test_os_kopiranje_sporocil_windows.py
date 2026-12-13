"""Kopiranje sporocil Safeer Linka v Windows vmesniku (desni klik: Kopiraj sporocilo, kot Linux 1.0.108)."""
import pathlib
import re

OS = pathlib.Path(__file__).resolve().parents[1] / "assets" / "os"


def _beri(ime):
    return (OS / ime).read_text(encoding="utf-8")


def test_meni_sporocila_ponudi_kopiranje_brez_potrditve():
    js = _beri("os.js")
    telo = js[js.index("function pokaziMeniSporocila"):js.index("function izbrisiSporocilo")]
    assert '"sporKopiraj"' in telo and 'klic("kopiraj", [s.besedilo])' in telo
    # kopiranje je pred izbrisom in ne zahteva drugega klika
    assert telo.index('"sporKopiraj"') < telo.index('"sporIzbrisiPriMeni"')
    assert "if (p[2]) { zapriMeniSporocila(); p[1](); return; }" in telo


def test_besedila_kopiranja_v_vseh_jezikih():
    b = _beri("besedila.js")
    for jezik in ("sl", "en", "de", "es", "fr", "it"):
        vrstica = next(v for v in b.split("\n") if v.startswith("/*kopiranje108*/Object.assign(BESEDILA_OS.%s," % jezik))
        for kljuc in ("sporKopiraj", "sporKopirano", "sporNiKopirano"):
            assert '"%s"' % kljuc in vrstica


def test_besedilo_mehurcka_je_izbirno():
    css = _beri("os.css")
    assert re.search(r"\.mehurcek\s*\{\s*-webkit-user-select:\s*text;\s*user-select:\s*text;", css)
