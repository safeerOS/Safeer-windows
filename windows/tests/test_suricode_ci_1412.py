"""Gradnja in odvisnosti Windows (Suricode 14. 12. 2026, Safeer-windows 8a2f7f5): akcije pripete na SHA, brez
predpomnilnika pip v poslu, ki gradi pakete izdaje, kontekst github ne gre v besedilo skripte, vse odvisnosti pripete,
cryptography brez znanih ranljivosti (GHSA-537c-gmf6-5ccf, CVE-2026-69247/69248/69249: popravek od 50.0.0)."""
import re
from pathlib import Path

KOREN = Path(__file__).resolve().parents[2]
TOKOVI = sorted(p for vzorec in ("*.yml", "*.yaml") for mapa in (".github/workflows", ".github/actions")
                for p in (KOREN / mapa).rglob(vzorec))
ZAHTEVE = KOREN / "windows" / "requirements.txt"
#: Izraz z nezaupanim kontekstom (oznaka, veja, vnos workflow_dispatch) v besedilu skripte - tudi brez presledkov.
NEVAREN = re.compile(r"\$\{\{(?:(?!\}\}).)*\b(?:github|inputs)\.", re.IGNORECASE | re.DOTALL)
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^'\"\s#]+)", re.MULTILINE)


def bloki_run(besedilo: str):
    """(vrstica, vsebina) vsakega koraka run: - enovrsticnega ali bloka (|, >, |+, >-, |2 ... tudi s komentarjem).
    shortcut: veckvrsticni navadni skalar brez | ali > (run: + zamaknjena vrstica) ni zajet; v nasih tokovih ga ni.
    Zamik bloka je zamik kljuca run (pri »- run: |« za »- «), ne zacetka vrstice."""
    vrstice = besedilo.splitlines()
    for i, v in enumerate(vrstice):
        m = re.match(r"^(\s*(?:-\s+)?)run:\s*(.*)$", v)
        if not m:
            continue
        zamik, ostalo = len(m.group(1)), m.group(2)
        if not re.fullmatch(r"[|>][+-]?\d*[+-]?\s*(#.*)?", ostalo):
            yield i + 1, ostalo
            continue
        blok = []
        for w in vrstice[i + 1:]:
            if w.strip() and len(w) - len(w.lstrip()) <= zamik:
                break
            blok.append(w)
        yield i + 1, "\n".join(blok)


def test_iskalnika_najdeta_krsitve():
    # Pozitivna kontrola: zelen preizkus mora znati kaj najti.
    primer = ("      - uses: actions/checkout@v5\n      - run: echo ${{github.ref_name}}\n"
              "      - name: x\n        run: |\n          test a = \"${{ github.head_ref }}\"\n        env:\n"
              "          A: ${{ github.ref_name }}\n"
              "      - run: |+ # opis\n          echo ${{ inputs.tag }}\n"
              "      - run: |\n          echo ok\n        env:\n          B: ${{ github.ref_name }}\n"
              "      - uses: \"actions/setup-go@v7\"\n      # uses: actions/cache@v4\n")
    assert [v for v, b in bloki_run(primer) if NEVAREN.search(b)] == [2, 4, 8]
    assert USES.findall(primer) == ["actions/checkout@v5", "actions/setup-go@v7"]


def test_akcije_pripete_na_celoten_sha():
    slabe = [f"{p.name}: {u}" for p in TOKOVI for u in USES.findall(p.read_text("utf-8"))
             if not u.startswith("./") and not re.search(r"@[0-9a-f]{40}$", u)]
    assert TOKOVI and slabe == []


def test_kontekst_github_ni_v_besedilu_skripte():
    slabe = [f"{p.name}:{v}" for p in TOKOVI for v, b in bloki_run(p.read_text("utf-8")) if NEVAREN.search(b)]
    assert slabe == []


def test_brez_predpomnilnika_v_gradnji_paketov():
    # Brez komentarjev: pojasnilo v komentarju ne sme sprozit ali skriti preverbe.
    besedilo = "\n".join(v.split("#", 1)[0] for v in
                         (KOREN / ".github" / "workflows" / "windows-package.yml").read_text("utf-8").splitlines())
    vrednosti = [v.strip().strip("'\"").lower() for v in re.findall(r"^\s*cache:\s*(.*)$", besedilo, re.MULTILINE)]
    assert all(v == "false" for v in vrednosti), vrednosti
    assert "cache-dependency-path" not in besedilo and "actions/cache" not in besedilo
    # setup-go ima predpomnilnik privzeto vklopljen: vsak korak setup-go mora imeti cache: false.
    koraki = list(re.finditer(r"uses:\s*['\"]?actions/setup-go@[^\n]*\n((?:[ \t]*\n|\s{8,}.*\n)*)", besedilo + "\n"))
    assert koraki
    for m in koraki:
        assert re.search(r"^\s*cache:\s*false\s*$", m.group(1), re.MULTILINE), m.group(0)


def _zahteve():
    for v in ZAHTEVE.read_text("utf-8").splitlines():
        v = v.split("#", 1)[0].strip()
        if v:
            yield v


def test_vse_odvisnosti_pripete():
    assert [v for v in _zahteve() if not re.fullmatch(r"[A-Za-z0-9_.\-]+==[0-9][0-9A-Za-z.\-]*", v)] == []


def test_cryptography_brez_znanih_ranljivosti():
    razlicica = next(v.split("==")[1] for v in _zahteve() if v.lower().startswith("cryptography=="))
    assert tuple(int(x) for x in razlicica.split(".")[:2]) >= (50, 0)


def test_pip_install_v_tokovih_pripet():
    # Namestitve mimo requirements.txt (npr. Pillow za posnetke v preverbi izdaje) so tudi pripete.
    slabe = [f"{p.name}:{v}" for p in TOKOVI for v, b in bloki_run(p.read_text("utf-8"))
             for paket in re.findall(r"pip install\s+(?:-[-\w]+\s+)*['\"]?([A-Za-z][^\s'\"]*)", b)
             if not paket.startswith("-") and "==" not in paket and "requirements" not in paket]
    assert slabe == []
