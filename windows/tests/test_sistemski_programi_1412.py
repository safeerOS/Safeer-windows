"""Sistemski programi Windows samo z absolutno potjo (Suricode 14. 12. 2026 na Linuxu; na Windows je enak vzorec
resnejsi: CreateProcess z golim imenom najprej isce v mapi programa in v trenutni mapi - podtaknjen cmd.exe,
powershell.exe ... bi tekel namesto pravega; vzorec iz pregleda Grok G5, zdaj v safeer_windows/sistemski.py)."""
import ast
import ntpath
import os
import subprocess
from pathlib import Path

import pytest
from safeer_windows import namizje_datoteke as nd
from safeer_windows import os_backend_win as ob
from safeer_windows import sistemski

KOREN = Path(__file__).resolve().parents[2]
#: Programi, ki obstajajo samo na Windows - v skupni mapi core/ (veliko klicev za Linux) iscemo samo te.
SAMO_WINDOWS = {"cmd", "powershell", "pwsh", "explorer", "rundll32", "netsh", "reg", "schtasks", "taskkill", "tasklist",
                "wmic", "msiexec", "icacls", "certutil", "ipconfig"}
#: V kodi samo za Windows tudi imena, ki jih ima tudi Linux.
SISTEMSKI = SAMO_WINDOWS | {"shutdown", "netstat", "whoami", "sc", "net", "where"}
KLICI = {"run", "Popen", "call", "check_call", "check_output", "system", "popen"}
#: Kar ne tece v izdelku (gradnja, orodja, preizkusi).
#: Velja samo za drevo windows/ (qrcode je vgrajena tuja knjiznica).
IZPUSCENE_MAPE = {"tests", "tools", "qrcode", "launcher_go", "webview2_host"}
IZPUSCENE = {"build_windows.py", "fetch_libmpv.py", "fetch_msvc_runtime.py"}


def _zlozi_niz(vozlisce):
    """»a« + »b« + ... iz samih konstant v en niz, sicer None."""
    if isinstance(vozlisce, ast.Constant) and isinstance(vozlisce.value, str):
        return vozlisce.value
    if isinstance(vozlisce, ast.BinOp) and isinstance(vozlisce.op, ast.Add):
        levo, desno = _zlozi_niz(vozlisce.left), _zlozi_niz(vozlisce.right)
        if levo is not None and desno is not None:
            return levo + desno
    return None


def _ime_programa(vozlisce):
    """Prvi del ukaza, ce je znan iz izvora: seznam/terka (tudi ["cmd", ...] + x), niz, f-niz ali niz + x / % x / .format."""
    while True:
        if isinstance(vozlisce, ast.BinOp):
            zlozen = _zlozi_niz(vozlisce)
            vozlisce = ast.Constant(zlozen) if zlozen is not None else vozlisce.left
        elif isinstance(vozlisce, ast.Call) and isinstance(vozlisce.func, ast.Attribute) and vozlisce.func.attr == "format":
            vozlisce = vozlisce.func.value
        elif isinstance(vozlisce, (ast.List, ast.Tuple)) and vozlisce.elts:
            vozlisce = vozlisce.elts[0]
        elif isinstance(vozlisce, ast.JoinedStr) and vozlisce.values:
            vozlisce = vozlisce.values[0]
        else:
            break
    if isinstance(vozlisce, ast.Constant) and isinstance(vozlisce.value, str) and vozlisce.value.strip():
        prvi = vozlisce.value.split()[0].strip("\"'")
        if "\\" not in prvi and "/" not in prvi:
            return prvi
    return None


def gola_imena(izvor: str, imena=SISTEMSKI):
    """(vrstica, ime) za vsak klic subprocess s sistemskim programom brez poti (prvi argument ali args=).
    shortcut: ukaz v spremenljivki (ukaz = ["cmd", ...]; run(ukaz)) ni zaznan - ce se pojavi, razsiri na dodelitve."""
    for n in ast.walk(ast.parse(izvor)):
        if not isinstance(n, ast.Call):
            continue
        klic = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        if klic not in KLICI:
            continue
        ukaz = n.args[0] if n.args else next((k.value for k in n.keywords if k.arg == "args"), None)
        ime = _ime_programa(ukaz) if ukaz is not None else None
        if not ime:
            continue
        osnova, koncnica = os.path.splitext(ime.lower())
        # ».exe« nedvoumno pomeni Windows: v core/ tudi shutdown.exe, whoami.exe ...
        if osnova in imena or (koncnica == ".exe" and osnova in SISTEMSKI):
            yield n.lineno, ime


def _datoteke(mapa: str):
    for p in sorted((KOREN / mapa).rglob("*.py")):
        if mapa == "windows" and (p.name in IZPUSCENE or IZPUSCENE_MAPE & set(p.relative_to(KOREN / mapa).parts[:-1])):
            continue
        yield p


def test_iskalnik_najde_golo_ime():
    # Pozitivna kontrola: preverba »nic ni najdeno« mora znati kaj najti (sicer je zelena tudi pokvarjena).
    izvor = ('import subprocess\nsubprocess.Popen(["cmd", "/c", "x"])\nsubprocess.run(("netsh.exe",))\n'
             'subprocess.run(args=["whoami"])\nsubprocess.run("powershell -Command x", shell=True)\n')
    assert list(gola_imena(izvor)) == [(2, "cmd"), (3, "netsh.exe"), (4, "whoami"), (5, "powershell")]
    sestavljeni = ('subprocess.run(f"cmd /c {x}", shell=True)\nsubprocess.run("powershell %s" % x, shell=True)\n'
                   'subprocess.run(["NETSTAT.EXE"] + x)\nos.system("taskkill /f")\nsubprocess.run("reg {}".format(x))\n')
    assert [i for _, i in gola_imena(sestavljeni)] == ["cmd", "powershell", "NETSTAT.EXE", "taskkill", "reg"]
    assert list(gola_imena('subprocess.run(["shutdown.exe", "/s"])', SAMO_WINDOWS)) == [(1, "shutdown.exe")]
    assert [i for _, i in gola_imena('subprocess.run(["shut" + "down" + ".exe"])\nsubprocess.run(\'"cmd.exe" /c x\', shell=True)',
                                     SAMO_WINDOWS)] == ["shutdown.exe", "cmd.exe"]
    assert list(gola_imena('subprocess.run([r"C:\\Windows\\System32\\cmd.exe"])\nsubprocess.run([CMD])')) == []
    assert list(gola_imena('subprocess.run(["whoami"])', SAMO_WINDOWS)) == []
    # Datoteke v podmapah so zajete (rglob), orodja in preizkusi ne.
    zajete = {p.relative_to(KOREN).as_posix() for p in _datoteke("windows")}
    assert "windows/safeer_windows/os_backend_win.py" in zajete and "windows/safeer_windows/sistemski.py" in zajete
    assert not any("/tests/" in z or "/tools/" in z for z in zajete)
    assert "core/link_hub_streznik.py" in {p.relative_to(KOREN).as_posix() for p in _datoteke("core")}


@pytest.mark.parametrize("mapa,imena", [("windows", SISTEMSKI), ("core", SAMO_WINDOWS)])
def test_koda_ne_zaganja_sistemskih_programov_z_golim_imenom(mapa, imena):
    najdeno = [f"{p.relative_to(KOREN).as_posix()}:{v} {i}"
               for p in _datoteke(mapa) for v, i in gola_imena(p.read_text("utf-8"), imena)]
    assert najdeno == []


PRICAKOVANO = {"EXPLORER": ("explorer.exe",), "POWERSHELL": ("System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
               "CMD": ("System32", "cmd.exe"), "RUNDLL32": ("System32", "rundll32.exe"),
               "SHUTDOWN": ("System32", "shutdown.exe"), "NETSH": ("System32", "netsh.exe"),
               "NETSTAT": ("System32", "netstat.exe"), "WHOAMI": ("System32", "whoami.exe")}


@pytest.mark.parametrize("ime", sorted(PRICAKOVANO))
def test_poti_v_sistemski_mapi(ime, monkeypatch):
    # Izvozene konstante (izracunane ob uvozu) imajo pravo podpot in ime - zamenjava NETSH/NETSTAT bi padla tu.
    assert getattr(sistemski, ime) == ntpath.join(sistemski._koren(), *PRICAKOVANO[ime])
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    assert sistemski._sistemski(*PRICAKOVANO[ime]) == ntpath.join(r"D:\Win", *PRICAKOVANO[ime])
    assert getattr(ob, ime) == getattr(sistemski, ime) and sistemski._krajevna_absolutna(getattr(ob, ime))


@pytest.mark.parametrize("slab", ["C:", "Windows", "\u010d:\\Windows", r"\Windows", "/Windows", r"\\streznik\mapa\Windows", ""])
def test_koren_samo_krajevna_absolutna_pot(monkeypatch, slab):
    monkeypatch.setenv("SystemRoot", slab)
    monkeypatch.setenv("windir", slab)
    assert sistemski._koren() == r"C:\Windows"
    from core import link_hub_streznik as hub
    zagnani = []
    monkeypatch.setattr(subprocess, "Popen", lambda ukaz, *a, **k: zagnani.append(ukaz[0]))
    hub._obvestilo_windows("Safeer", "x")
    assert zagnani == [ntpath.join(r"C:\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe")]


def test_koren_iz_windir(monkeypatch):
    monkeypatch.setenv("SystemRoot", "C:")
    monkeypatch.setenv("windir", r"E:\W")
    assert sistemski._koren() == r"E:\W"


def test_napajanje_z_absolutnimi_potmi(monkeypatch):
    zagnani = []
    monkeypatch.setattr(ob.sys, "platform", "win32")
    monkeypatch.setattr(ob.subprocess, "Popen", lambda ukaz, *a, **k: zagnani.append(ukaz[0]))
    for dejanje in ("izklop", "ponovni-zagon", "zakleni", "spanje", "odjava"):
        assert ob.napajanje(dejanje) is not False
    assert zagnani == [ob.SHUTDOWN, ob.SHUTDOWN, ob.RUNDLL32, ob.RUNDLL32, ob.SHUTDOWN]


def test_posodobitvena_skripta_prek_absolutnega_cmd(monkeypatch):
    zagnani = []
    monkeypatch.setattr(subprocess, "Popen", lambda ukaz, *a, **k: zagnani.append(ukaz))
    ob.zazeni_skripto_v_ozadju("posodobi.cmd")
    assert zagnani == [[ob.CMD, "/c", "posodobi.cmd"]]


def test_stanje_omrezja_prek_absolutnega_netsh(monkeypatch):
    zagnani = []
    monkeypatch.setattr(ob.sys, "platform", "win32")

    def check_output(ukaz, *a, **k):
        zagnani.append(ukaz[0])
        return ""
    monkeypatch.setattr(ob.subprocess, "check_output", check_output)
    ob.pridobi_stanje_omrezja()
    assert ob.NETSH in zagnani


def test_mapa_odpri_z_sid_in_izvrzi_z_absolutnimi_potmi(monkeypatch, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    zagnani = []
    monkeypatch.setattr(nd.subprocess, "Popen", lambda ukaz, *a, **k: zagnani.append(ukaz[0]))
    monkeypatch.setattr(nd.subprocess, "run",
                        lambda ukaz, *a, **k: zagnani.append(ukaz[0]) or subprocess.CompletedProcess(ukaz, 0, "", ""))
    assert nd.pokazi_v_mapi(str(f)) and nd.odpri_z(str(f))
    # SID: brez Win32 (ctypes.WinDLL ni na voljo) gre po whoami.
    monkeypatch.setattr(nd, "_WIN", True)
    monkeypatch.setattr(nd.ctypes, "WinDLL", lambda *a, **k: (_ for _ in ()).throw(OSError("ni Win32")), raising=False)
    nd._sid_uporabnika()
    monkeypatch.setattr(nd, "nosilci", lambda: [{"pot": "E:\\", "odstranljiv": True}])
    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    nd.izvrzi("E:\\")
    assert zagnani == [ob.EXPLORER, ob.RUNDLL32, ob.WHOAMI, ob.POWERSHELL]


def test_obvestilo_windows_prek_absolutnega_powershell(monkeypatch):
    from core import link_hub_streznik as hub
    zagnani = []
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    monkeypatch.setattr(subprocess, "Popen", lambda ukaz, *a, **k: zagnani.append(ukaz[0]))
    assert hub._obvestilo_windows("Safeer", "preizkus")
    assert zagnani == [ntpath.join(r"D:\Win", "System32", "WindowsPowerShell", "v1.0", "powershell.exe")]


def test_os_app_netstat_absolutno():
    # os_app potrebuje PySide6 (CI Windows); tu izvor po AST: os_backend_win je uvozen in _poslusalec_vrat klice
    # subprocess.run z os_backend_win.NETSTAT.
    drevo = ast.parse((KOREN / "windows/safeer_windows/os_app.py").read_text("utf-8"))
    # Samo uvozi na ravni modula; »import a.b« brez »as« veze ime »a«, »from x import b« veze »b«.
    uvozeno = {a.asname or (a.name if isinstance(n, ast.ImportFrom) else a.name.split(".")[0])
               for n in drevo.body if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    assert "os_backend_win" in uvozeno
    funkcija = next(n for n in ast.walk(drevo) if isinstance(n, ast.FunctionDef) and n.name == "_poslusalec_vrat")
    klici = [n for n in ast.walk(funkcija) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "run" and n.args and isinstance(n.args[0], ast.List) and n.args[0].elts]
    assert any(isinstance(e, ast.Attribute) and e.attr == "NETSTAT" and getattr(e.value, "id", "") == "os_backend_win"
               for e in (k.args[0].elts[0] for k in klici))
