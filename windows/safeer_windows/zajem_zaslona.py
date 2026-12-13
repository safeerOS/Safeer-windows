"""Pravi zajem zaslona Windows v H.264 in vnos z druge naprave (TV daljinec, telefon).

Televizor (ZaslonOdjemalec) pricakuje isto kot na Linuxu (core/link_zaslon.py): po glavi JSON
okvirje ``[vrsta 1 B][dolzina 4 B, big-endian][surovi H.264 Annex-B]``. Na Linuxu sliko kodira
ffmpeg; na Windows ga ni, zato kodiramo v procesu s PyAV:

* ``h264_mf`` - kodirnik Windows (Media Foundation): brez dodatnih licenc, strojno, kjer gre;
* ``libx264`` - rezerva, ce Media Foundation na tem racunalniku ne odpre.

Vnos gre z ``SendInput`` (ctypes), z enakimi imeni dogodkov in tipk kot core/link_vnos.py.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from fractions import Fraction
from typing import Iterator, Optional, Tuple

#: Nespremenjen zaslon posljemo znova po tem casu. Redni ritem (vsak interval) je odziv miske poslabsal s 34 na 51 ms
#: (ponovljene slike zasedejo prostor, ko pride sprememba); 0,5 s pa je na starejsih Androidih (Safeer OS do 0.5.74)
#: zadrzalo zadnjo spremembo, ker njihov sprejemnik da sliko dekoderju sele ob naslednji. Novejsi sprejemnik
#: (glava "au") ne caka nic. Izmerjeno 9. 10. 2026.
POLNITEV_S = 0.1

#: Najvecja slika, ki jo posiljamo (kot na Linuxu: 1080p je za namizje dovolj in je hitrejsa).
NAJVEC_SIRINA, NAJVEC_VISINA = 1920, 1080
NAJVEC_PREMIK = 400
NAJVEC_BESEDILA = 200


def kodirnik_na_voljo() -> Optional[str]:
    """Ime H.264 kodirnika, ki ga zna ta racunalnik, ali None (ni PyAV)."""
    try:
        import av  # noqa: F401
    except Exception:
        return None
    try:
        import av
        na_voljo = av.codecs_available
    except Exception:
        return None
    for ime in KODIRNIKI:
        if ime in na_voljo:
            return ime
    return None


#: Vrstni red kodirnikov: najprej strojni kodirnik graficne kartice (NVIDIA, Intel Quick Sync, AMD), nato
#: Media Foundation in programski libx264. Na seznamu PyAV so vsi, odpre pa se le tisti, ki ga kartica ima.
#: Izmerjeno 9. 10. 2026 (i5-4590, HD 4600, 1440x900): h264_qsv 3,6 ms na sliko.
KODIRNIKI = ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264")


def _moznosti(ime: str, barve: bool = True) -> dict:
    if ime == "libx264":
        o = {"preset": "veryfast", "tune": "zerolatency", "profile": "high"}
        if barve:
            o["x264-params"] = "fullrange=on:colorprim=bt709:transfer=bt709:colormatrix=bt709"
        return o
    if ime == "h264_mf":
        return {"rate_control": "cbr", "scenario": "display_remoting"}
    if ime == "h264_qsv":
        return {"preset": "veryfast", "async_depth": "1", "look_ahead": "0"}
    if ime == "h264_nvenc":
        return {"preset": "p1", "tune": "ll", "zerolatency": "1", "rc": "cbr"}
    if ime == "h264_amf":
        return {"usage": "ultralowlatency", "rc": "cbr"}
    return {}


#: Barvne oznake toka kot na Linuxu (core/link_zaslon.py BSF_*, 13. 12. 2026): polni razpon PC 0-255 in BT.709. Brez njih
#: televizor isti zaslon prikaze drugace glede na izvor (blede barve). Vrednosti so ffmpeg: AVCOL_RANGE_JPEG=2, BT709=1.
BARVNE_OZNAKE = {"color_range": 2, "colorspace": 1, "color_primaries": 1, "color_trc": 1}


def barvne_oznake(c) -> list:
    """Nastavi barvne oznake na kodirniku PRED c.open(). Vrne imena, ki jih PyAV ali kodirnik ni sprejel (ne podira zajema:
    razlicice PyAV imajo razlicne lastnosti; prezrta oznaka je slabsa slika, ne izguba zajema)."""
    zavrnjeno = []
    for ime, vrednost in BARVNE_OZNAKE.items():
        try:
            setattr(c, ime, vrednost)
        except Exception:  # noqa: BLE001 - AttributeError, TypeError ali ValueError glede na razlicico PyAV
            zavrnjeno.append(ime)
    return zavrnjeno


_USPEL_POSKUS = [None]      # kateri poskus reformat je uspel (izpisemo enkrat: na PC vidno brez ugibanja)


def _pretvori(okvir, sirina, visina, pix_fmt):
    """okvir.reformat s polnim razponom in BT.709, kjer ga razlicica PyAV zna; poskusi od najbogatejsega do praznega.
    Zadnji poskus (brez barvnih argumentov) je vedenje pred popravkom; njegova napaka se dvigne naprej."""
    osnova = {} if sirina is None else {"width": sirina, "height": visina}
    osnova["format"] = pix_fmt
    poskusi = (
        {"dst_colorspace": 1, "dst_color_range": 2, "src_color_range": 2, "threads": 4},
        {"dst_colorspace": 1, "dst_color_range": 2, "src_color_range": 2},
        {"dst_color_range": 2, "dst_colorspace": 1},
        {"dst_color_range": 2},
        {"dst_colorspace": 1},
        {"threads": 4},
        {},
    )
    for dodatek in poskusi[:-1]:
        try:
            r = okvir.reformat(**osnova, **dodatek)
        except (TypeError, ValueError):  # razlicica PyAV tega argumenta ali vrednosti ne pozna
            continue
        if _USPEL_POSKUS[0] is None:
            _USPEL_POSKUS[0] = sorted(dodatek)
            print(f"[Zaslon] pretvorba barv: uspel poskus {sorted(dodatek)}", flush=True)
        return r
    return okvir.reformat(**osnova)


def dxgi_na_voljo() -> bool:
    """Ali je na tem racunalniku hiter zajem DXGI (Windows in namescena knjiznica dxcam)."""
    if sys.platform != "win32":
        return False
    try:
        import importlib.util
        return importlib.util.find_spec("dxcam") is not None
    except Exception:
        return False


class _DxgiZajem:
    """Zajem prek DXGI Desktop Duplication (knjiznica dxcam): ~2 ms na sliko namesto ~34 ms z GDI.

    DXGI da novo sliko samo, ko se zaslon spremeni; vmes vrnemo zadnjo. Ko je monitor ugasnjen, Windows zaslona ne
    risa in DXGI skoraj ne daje slik (izmerjeno: ~1 na sekundo) - takrat ``slika()`` vrne None in klicatelj vzame GDI.
    """

    #: Brez nove slike DXGI tako dolgo -> morda je monitor ugasnjen: preverimo z GDI.
    TISINA_S = 0.5

    #: Ena kamera DXGI za ves proces. Ustvarjanje in sproscanje vec kamer (dxcam.release) je na Windows povzrocilo
    #: krsitev pomnilnika v comtypes (izmerjeno 9. 10. 2026), zato jo ustvarimo enkrat in je ne sproscamo.
    _kamera_procesa = None
    _zaklep = threading.Lock()

    def __init__(self):
        import dxcam  # noqa: F401  (ni namesceno -> ImportError, klicatelj ostane pri GDI)
        with _DxgiZajem._zaklep:
            if _DxgiZajem._kamera_procesa is None:
                _DxgiZajem._kamera_procesa = dxcam.create(output_color="BGRA")
        self._kamera = _DxgiZajem._kamera_procesa
        if self._kamera is None:
            raise RuntimeError("DXGI ni na voljo")
        self._zadnja = None
        self._zadnjic = 0.0

    def slika(self):
        return self.slika_nova()[0]

    def slika_nova(self):
        """(slika, ali je nova). Slika je None, ko DXGI predolgo molci (verjetno ugasnjen monitor)."""
        with _DxgiZajem._zaklep:
            nova = self._kamera.grab()
        zdaj = time.monotonic()
        if nova is not None:
            self._zadnja, self._zadnjic = nova, zdaj
            return nova, True
        if self._zadnja is None or zdaj - self._zadnjic > self.TISINA_S:
            return None, False
        return self._zadnja, False

    def zapri(self) -> None:
        """Kamera ostane procesu (glej _kamera_procesa); seja samo pozabi svojo zadnjo sliko."""
        self._zadnja = None


#: Oblike sistemskih kazalcev (IDC_*) -> ime, ki ga naprava zna narisati. Neznan (lasten) kazalec je puscica.
_OBLIKE_KAZALCA = {32512: "puscica", 32513: "besedilo", 32514: "cakanje", 32515: "kriz", 32642: "velikost_nwse",
                   32643: "velikost_nesw", 32644: "velikost_we", 32645: "velikost_ns", 32646: "premik", 32649: "roka",
                   32650: "puscica_cakanje", 32648: "ne"}
_rocaji_oblik: dict = {}


def kazalec() -> Optional[Tuple[int, int, str, bool]]:
    """(x, y, oblika, viden) miskinega kazalca v tockah zaslona ali None (ni Windows / klic ni uspel).

    Zajem DXGI in GDI kazalca NE vsebujeta (preverjeno 9. 10. 2026 na pravem toku): napravi ga povemo posebej, ona ga
    nariše sama - takoj ob premiku, brez cakanja na sliko (zamisel Stream Decka: odziv na napravi, ukaz racunalniku)."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    class _CI(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE),
                    ("ptScreenPos", wintypes.POINT)]

    u = ctypes.windll.user32
    if not _rocaji_oblik:
        u.LoadCursorW.restype = wintypes.HANDLE
        for idc, ime in _OBLIKE_KAZALCA.items():
            r = u.LoadCursorW(None, ctypes.c_void_p(idc))
            if r:
                _rocaji_oblik[int(r)] = ime
    ci = _CI()
    ci.cbSize = ctypes.sizeof(_CI)
    if not u.GetCursorInfo(ctypes.byref(ci)):
        return None
    oblika = _rocaji_oblik.get(int(ci.hCursor or 0), "puscica")
    return int(ci.ptScreenPos.x), int(ci.ptScreenPos.y), oblika, bool(ci.flags & 1) and bool(ci.hCursor)


#: Zvok oddaljenega zaslona: surov PCM 48 kHz stereo s16le v koscih po 10 ms - enako kot Safeer na Linuxu (link_zaslon),
#: zato ga Android predvaja brez sprememb.
ZVOK_HZ, ZVOK_KANALI, ZVOK_KOS = 48000, 2, 480
#: Toliko zaporednih popolnoma tihih koscev se posljemo, nato utihnemo (kot Linux: dolga tisina ne stane nic).
ZVOK_REP_TISINE = 30


def zvok_na_voljo() -> bool:
    """Ali lahko zajamemo zvok, ki ga racunalnik predvaja (WASAPI loopback prek knjiznice soundcard)."""
    if sys.platform != "win32":
        return False
    try:
        import soundcard  # noqa: F401
        return soundcard.default_speaker() is not None
    except Exception:
        return False


def kosi_zvoka(tece) -> Iterator[bytes]:
    """Kar racunalnik predvaja (privzeti zvocnik), v koscih po 10 ms kot s16le, dokler ``tece()`` vraca True.

    Popolna tisina po kratkem repu ne gre v tok (tako kot na Linuxu). Napaka naprave (zvocnik izkljucen, zamenjan)
    zajem konca - slika tece naprej brez zvoka."""
    import soundcard as sc   # vrne polja numpy (numpy pride s soundcard); posebej ga ne uvazamo
    zvocnik = sc.default_speaker()
    mikrofon = sc.get_microphone(id=str(zvocnik.name), include_loopback=True)
    tihih = 0
    with mikrofon.recorder(samplerate=ZVOK_HZ, channels=ZVOK_KANALI, blocksize=ZVOK_KOS) as zapis:
        while tece():
            podatki = zapis.record(numframes=ZVOK_KOS)
            if podatki.size == 0:
                continue
            pcm = (podatki.clip(-1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            if not podatki.any():
                tihih += 1
                if tihih > ZVOK_REP_TISINE:
                    continue
            else:
                tihih = 0
            yield pcm


def _velikost_zaslona() -> Tuple[int, int]:
    if sys.platform != "win32":
        return 1920, 1080
    u = ctypes.windll.user32
    return int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))


def velikost_slike(izvor: Optional[Tuple[int, int]] = None) -> Tuple[int, int]:
    """Velikost poslane slike: izvor, pomanjsan v 1920x1080, sodi mere (H.264 zahteva sode)."""
    sw, sv = izvor or _velikost_zaslona()
    faktor = min(1.0, NAJVEC_SIRINA / max(1, sw), NAJVEC_VISINA / max(1, sv))
    w, h = int(sw * faktor) // 2 * 2, int(sv * faktor) // 2 * 2
    return max(2, w), max(2, h)


class H264Zajem:
    """Zajema glavni zaslon in vraca kose H.264 (Annex-B), primerne za televizor."""

    def __init__(self, fps: int = 30, bitrate: int = 6_000_000, kodirnik: Optional[str] = None):
        import av
        from PIL import ImageGrab  # noqa: F401  (preverimo zgodaj, da napaka pride ob zagonu)

        self._av = av
        self.izvor = _velikost_zaslona()
        self.sirina, self.visina = velikost_slike(self.izvor)
        self.fps = max(5, min(60, int(fps)))
        kandidati = [kodirnik] if kodirnik else [k for k in KODIRNIKI if k in getattr(av, "codecs_available", ())]
        if not kandidati:
            raise RuntimeError("Na tem racunalniku ni kodirnika H.264")
        napaka = None
        self._c = None
        for ime in kandidati:
            try:
                self._c = self._odpri(ime, bitrate)
                self.kodirnik = ime
                break
            except Exception as e:  # kodirnik je v PyAV, kartica pa ga nima
                napaka = e
        if self._c is None:
            raise RuntimeError(f"Kodirnika H.264 ni mogoce odpreti: {napaka}")
        self._st = 0
        try:
            self._dxgi: Optional[_DxgiZajem] = _DxgiZajem() if sys.platform == "win32" else None
        except Exception:
            self._dxgi = None
        print(f"[Zaslon] zajem {'DXGI' if self._dxgi else 'GDI'}, kodirnik {self.kodirnik}, {self.sirina}x{self.visina} @ {self.fps}")

    def _odpri(self, ime: str, bitrate: int):
        """Odpre kodirnik z barvnimi oznakami; ce ga zavrne zaradi njih, ISTI kodirnik se enkrat brez njih (slabsa slika je
        boljsa od zajema na slabsem kodirniku ali brez zajema; svetovalec 13. 12. 2026)."""
        try:
            return self._odpri_enkrat(ime, bitrate, True)
        except Exception as e:  # noqa: BLE001 - kodirnik, ki ga kartica nima, se pokaze tukaj; naslednji poskus pove
            print(f"[Zaslon] {ime} z barvnimi oznakami ni odprt ({e}); poskus brez oznak", flush=True)
        c = self._odpri_enkrat(ime, bitrate, False)
        print(f"[Zaslon] {ime} odprt BREZ barvnih oznak", flush=True)
        return c

    def _odpri_enkrat(self, ime: str, bitrate: int, barve: bool):
        c = self._av.CodecContext.create(ime, "w")
        c.width, c.height = self.sirina, self.visina
        c.pix_fmt = "yuv420p" if ime == "libx264" else "nv12"
        c.framerate = Fraction(self.fps, 1)
        c.time_base = Fraction(1, self.fps)
        # Brez B-slik in z rednim kljucnim okvirjem: televizor se prikljuci hitro, izguba se popravi v 1 s.
        c.gop_size = self.fps
        c.max_b_frames = 0
        c.bit_rate = int(bitrate)
        c.options = _moznosti(ime, barve)
        if barve:
            zavrnjeno = barvne_oznake(c)
            if zavrnjeno:
                print(f"[Zaslon] barvne oznake niso sprejete ({', '.join(zavrnjeno)}): kodirnik {ime}", flush=True)
        c.open()
        return c

    def _iz_bgra(self, surova):
        """Slika DXGI (BGRA) -> okvir za kodirnik. Kopija v obstojeci okvir (~0,4 ms) namesto novega okvirja
        (~4,5 ms) in pretvorba z vec nitmi (~1,4 ms): izmerjeno 9. 10. 2026, skupaj ~2 ms namesto ~10 ms."""
        v, s = int(surova.shape[0]), int(surova.shape[1])
        okvir = getattr(self, "_bgra", None)
        try:
            if okvir is None or (okvir.width, okvir.height) != (s, v):
                okvir = self._bgra = self._av.VideoFrame(s, v, "bgra")
            if okvir.planes[0].line_size != s * 4 or not surova.flags["C_CONTIGUOUS"]:
                raise ValueError("razlicen korak vrstice")
            okvir.planes[0].update(surova)
        except Exception:
            okvir = self._av.VideoFrame.from_ndarray(surova, format="bgra")
        return _pretvori(okvir, self.sirina, self.visina, self._c.pix_fmt)

    def _slika(self):
        if self._dxgi is not None:
            surova = self._dxgi.slika()
            if surova is not None:
                okvir = self._iz_bgra(surova)
                okvir.pts = self._st
                self._st += 1
                return okvir
        from PIL import ImageGrab
        slika = ImageGrab.grab()
        if slika.size != (self.sirina, self.visina):
            slika = slika.resize((self.sirina, self.visina))
        okvir = _pretvori(self._av.VideoFrame.from_image(slika), None, None, self._c.pix_fmt)
        okvir.pts = self._st
        self._st += 1
        return okvir

    def okvirji(self, tece) -> Iterator[bytes]:
        """Kosi H.264, dokler ``tece()`` vraca True. Hitrost omeji fps (zajem je lahko pocasnejsi).

        Zajem in pretvorba barv (~10 ms) tečeta v svoji niti, kodiranje in posiljanje v tej: tako se casa ne
        sestevata (izmerjeno 9. 10. 2026: zaporedno ~50 slik/s v pravi seji, cilj 60).
        """
        import queue
        interval = 1.0 / self.fps
        vrsta: "queue.Queue" = queue.Queue(maxsize=2)
        konec = threading.Event()

        def zajemaj():
            # DXGI: sliko vzamemo takoj, ko jo Windows nariše (ne v stalnem ritmu: to je dodajalo do 17 ms
            # zamika), najvec fps-krat na sekundo. Nespremenjen zaslon ponovimo po POLNITEV_S (glej tam).
            # GDI (ni DXGI ali je monitor ugasnjen): stalni ritem kot prej.
            zadnji = 0.0
            try:
                while not konec.is_set():
                    zdaj = time.monotonic()
                    okvir = None
                    if self._dxgi is not None:
                        # Najvec ritem zaslona (DXGI da novo sliko ob osvežitvi); 0,6 intervala, sicer bi po vsaki
                        # sliki zgrešili naslednjo osvežitev (izmerjeno: 43 namesto 60 slik/s).
                        if zdaj - zadnji < interval * 0.6:
                            time.sleep(0.001)
                            continue
                        surova, nova = self._dxgi.slika_nova()
                        if surova is not None:
                            if not nova and zdaj - zadnji < POLNITEV_S:
                                time.sleep(0.001)
                                continue
                            okvir = self._iz_bgra(surova)
                            okvir.pts = self._st
                            self._st += 1
                    if okvir is None:
                        if zdaj - zadnji < interval:
                            time.sleep(interval - (zdaj - zadnji))
                            continue
                        okvir = self._slika()
                    zadnji = time.monotonic()
                    while not konec.is_set():
                        try:
                            vrsta.put(okvir, timeout=0.2)
                            break
                        except queue.Full:
                            continue
            except Exception as e:  # zajem ne sme obtiči tiho: kodirnik dobi napako in seja se konca
                vrsta.put(e)

        nit = threading.Thread(target=zajemaj, name="safeer-zajem-zaslona", daemon=True)
        nit.start()
        prvi = True
        try:
            while tece():
                try:
                    okvir = vrsta.get(timeout=1.0)
                except queue.Empty:
                    continue
                if isinstance(okvir, Exception):
                    raise okvir
                for paket in self._c.encode(okvir):
                    podatki = bytes(paket)
                    if prvi:
                        prvi = False
                        podatki = self._z_nastavitvami(podatki)
                    if podatki:
                        yield podatki
        finally:
            konec.set()
            nit.join(timeout=2.0)

    def _z_nastavitvami(self, podatki: bytes) -> bytes:
        """Televizor mora dobiti SPS/PPS pred prvo sliko; nekateri kodirniki jih dajo le v extradata."""
        if b"\x00\x00\x00\x01\x67" in podatki[:256] or b"\x00\x00\x01\x67" in podatki[:256]:
            return podatki
        dodatno = bytes(self._c.extradata or b"")
        if dodatno.startswith(b"\x00\x00\x00\x01") or dodatno.startswith(b"\x00\x00\x01"):
            return dodatno + podatki
        return podatki

    def zapri(self) -> None:
        try:
            for _ in self._c.encode(None):
                pass
        except Exception:
            pass
        if getattr(self, "_dxgi", None) is not None:
            self._dxgi.zapri()


# ---------------------------------------------------------------------------------------- vnos

_VK = {
    "gor": 0x26, "dol": 0x28, "levo": 0x25, "desno": 0x27, "ok": 0x0D, "vnasalka": 0x0D,
    "nazaj": 0x1B, "ubezna": 0x1B, "domov": 0x5B, "meni": 0x5D, "presledek": 0x20,
    "vracalka": 0x08, "brisalka": 0x2E, "tabulator": 0x09, "stran_gor": 0x21, "stran_dol": 0x22,
    "zacetek": 0x24, "konec": 0x23, "predvajaj": 0xB3, "ustavi": 0xB2, "naprej": 0xB0,
    "prejsnja": 0xB1, "glasneje": 0xAF, "tiseje": 0xAE, "utisaj": 0xAD, "celozaslonsko": 0x7A,
    "osvezi": 0x74, "iskanje_naprej": 0x72,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    "krmilka": 0x11, "alt": 0x12, "dvigalka": 0x10, "sistemska": 0x5B,
    **{chr(k): k - 32 for k in range(ord("a"), ord("z") + 1)},
    **{str(k): 0x30 + k for k in range(10)},
}
_KOMBINACIJE = {
    "isci": (0x11, 0x46), "kopiraj": (0x11, 0x43), "prilepi": (0x11, 0x56), "izrezi": (0x11, 0x58),
    "razveljavi": (0x11, 0x5A), "zapri_okno": (0x11, 0x57), "preklopi_okno": (0x12, 0x09),
    "brskalnik_nazaj": (0x12, 0x25), "brskalnik_naprej": (0x12, 0x27), "nov_zavihek": (0x11, 0x54),
    "shrani": (0x11, 0x53), "izberi_vse": (0x11, 0x41), "ponovi": (0x11, 0x59), "krepko": (0x11, 0x42),
    "lezece": (0x11, 0x49), "podcrtano": (0x11, 0x55), "natisni": (0x11, 0x50),
    "shrani_kot": (0x11, 0x10, 0x53),
}
_RAZSIRJENE = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B, 0x5D}

MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE = 0x0001, 0x8000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0001, 0x0002, 0x0004
_GUMBI = {
    "levi": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "desni": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "srednji": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


class WindowsVnos:
    """Dogodki televizorja (core/link_vnos.py oblika) na pravi miski in tipkovnici Windows."""

    def __init__(self, izvor: Tuple[int, int], slika: Tuple[int, int]):
        self.izvor = izvor
        self.slika = slika
        self.mozno = sys.platform == "win32"
        self._drzan: Optional[str] = None
        self._drzane_tipke: set[int] = set()

    # -- nizka raven
    def _miska(self, zastavice: int, dx: int = 0, dy: int = 0, podatki: int = 0) -> bool:
        ctypes.windll.user32.mouse_event(zastavice, dx, dy, podatki, 0)
        return True

    def _tipka_vk(self, vk: int, gor: bool) -> None:
        zastavice = (KEYEVENTF_KEYUP if gor else 0) | (KEYEVENTF_EXTENDEDKEY if vk in _RAZSIRJENE else 0)
        ctypes.windll.user32.keybd_event(vk, 0, zastavice, 0)

    def _pritisni(self, *vk: int) -> bool:
        for k in vk:
            self._tipka_vk(k, False)
        for k in reversed(vk):
            self._tipka_vk(k, True)
        return True

    # -- dogodki
    def izvedi(self, dogodek: dict) -> bool:
        if not self.mozno or not isinstance(dogodek, dict):
            return False
        vrsta = str(dogodek.get("vrsta") or "")
        try:
            if vrsta == "tipka":
                oznaka = str(dogodek.get("tipka") or "").strip().lower()
                if oznaka in _KOMBINACIJE:
                    return self._pritisni(*_KOMBINACIJE[oznaka])
                vk = _VK.get(oznaka)
                return self._pritisni(vk) if vk else False
            if vrsta in ("tipka_dol", "tipka_gor"):
                vk = _VK.get(str(dogodek.get("tipka") or "").strip().lower())
                if not vk:
                    return False
                self._tipka_vk(vk, vrsta == "tipka_gor")
                if vrsta == "tipka_gor":
                    self._drzane_tipke.discard(vk)
                else:
                    self._drzane_tipke.add(vk)
                return True
            if vrsta == "besedilo":
                return self._besedilo(str(dogodek.get("besedilo") or ""))
            if vrsta == "premik":
                dx = max(-NAJVEC_PREMIK, min(NAJVEC_PREMIK, int(dogodek.get("dx") or 0)))
                dy = max(-NAJVEC_PREMIK, min(NAJVEC_PREMIK, int(dogodek.get("dy") or 0)))
                return self._miska(MOUSEEVENTF_MOVE, dx, dy) if (dx or dy) else False
            if vrsta == "tocka":
                return self._tocka(float(dogodek.get("x")), float(dogodek.get("y")))
            if vrsta == "klik":
                dol, gor = _GUMBI.get(str(dogodek.get("gumb") or "levi").strip().lower(), _GUMBI["levi"])
                for _ in range(2 if dogodek.get("dvojni") else 1):
                    self._miska(dol)
                    self._miska(gor)
                return True
            if vrsta == "gumb":
                par = _GUMBI.get(str(dogodek.get("gumb") or "levi").strip().lower())
                if not par:
                    return False
                self._drzan = str(dogodek.get("gumb") or "levi").strip().lower() if dogodek.get("dol") else None
                return self._miska(par[0] if dogodek.get("dol") else par[1])
            if vrsta == "kolesce":
                smer = str(dogodek.get("smer") or "").strip().lower()
                if smer not in ("gor", "dol"):
                    return False
                n = max(1, min(10, int(dogodek.get("koliko") or 1)))
                return self._miska(MOUSEEVENTF_WHEEL, 0, 0, (120 if smer == "gor" else -120) * n)
        except (TypeError, ValueError, OSError, AttributeError):
            return False
        return False

    def _tocka(self, x: float, y: float) -> bool:
        """Tocka iz slike (kot jo vidi televizor/tablica) na tocko zaslona, absolutno 0..65535."""
        sw, sv = max(1, self.slika[0]), max(1, self.slika[1])
        x = min(max(x, 0.0), sw - 1)
        y = min(max(y, 0.0), sv - 1)
        ax = int(x * 65535 / (sw - 1 if sw > 1 else 1))
        ay = int(y * 65535 / (sv - 1 if sv > 1 else 1))
        return self._miska(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, ax, ay)

    def _besedilo(self, besedilo: str) -> bool:
        besedilo = besedilo[:NAJVEC_BESEDILA]
        if not besedilo or any(ord(z) < 32 for z in besedilo):
            return False
        for z in besedilo:
            self._unicode(ord(z))
        return True

    def _unicode(self, koda: int) -> None:
        # keybd_event ne zna KEYEVENTF_UNICODE; SendInput z INPUT_KEYBOARD zna.
        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

        class _U(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

        for zastavice in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            vhod = INPUT(type=1, u=_U(ki=KEYBDINPUT(0, koda, zastavice, 0, 0)))
            ctypes.windll.user32.SendInput(1, ctypes.byref(vhod), ctypes.sizeof(INPUT))

    def sprosti_vse(self) -> None:
        """Povezava je padla: spustimo vse drzane tipke in miskin gumb."""
        if self._drzan and self._drzan in _GUMBI:
            try:
                self._miska(_GUMBI[self._drzan][1])
            except Exception:
                pass
        self._drzan = None
        for vk in list(self._drzane_tipke):
            try:
                self._tipka_vk(vk, True)
            except Exception:
                pass
        self._drzane_tipke.clear()
