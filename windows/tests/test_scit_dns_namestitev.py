"""Namestitveni program pripravi Scit brez UAC (lastnik 29. 11. 2026): skripta v paketu mora biti ENAKA ukazu, ki ga
Safeer OS sicer zazene z UAC (core/os_scit_windows._namesti_ps), odstranitev pa vrne DNS 127.0.0.1 na DHCP."""
import os
import sys
import unittest

KOREN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, KOREN)

from core import os_scit_windows  # noqa: E402


def _beri(ime):
    with open(os.path.join(KOREN, "windows", ime), encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


class NamestitevScitDns(unittest.TestCase):
    def test_skripta_namestitve_je_enaka_kodi(self):
        vrstice = _beri("scit-dns-namesti.ps1").splitlines()
        self.assertTrue(vrstice[0].startswith("#"))
        self.assertEqual("\n".join(vrstice[1:]).strip(), os_scit_windows._namesti_ps().strip(),
                         "scit-dns-namesti.ps1 ustvari znova iz core/os_scit_windows._namesti_ps()")

    def test_odstranitev_vrne_samo_nas_dns(self):
        s = _beri("scit-dns-odstrani.ps1")
        self.assertIn("-contains '127.0.0.1'", s)
        self.assertIn("-ResetServerAddresses", s)
        self.assertIn("Unregister-ScheduledTask -TaskName '%s'" % os_scit_windows.IME_NALOGE, s)

    def test_namestitveni_program_zazene_obe_skripti_samo_kot_skrbnik(self):
        iss = _beri("installer.iss")
        for ime in ("scit-dns-namesti.ps1", "scit-dns-odstrani.ps1"):
            self.assertIn('Source: "%s"' % ime, iss)
        vrstice = [v for v in iss.splitlines() if "scit-dns-" in v and v.startswith("Filename:")]
        self.assertEqual(len(vrstice), 2)
        for v in vrstice:
            self.assertIn("Check: IsAdminInstallMode", v)
        self.assertIn("[UninstallRun]", iss)


if __name__ == "__main__":
    unittest.main()
