"""The Proton HelixSR's setup runs its shader compiler with. The setup only looks in the internal Steam library (and
compatibilitytools.d, then a `wine` on PATH); when Steam's default library is the SD card, Proton is installed there and
the setup stopped with "no Proton or Wine found" (seen in an issue). The plugin then hands that Proton to the setup as a
`wine` on PATH, leaving HelixSR's files as they are. Run: npm test."""
import asyncio
import shutil
import subprocess
import unittest

from support import HOME, FakeHomeTest, main, write

STEAM = HOME / ".local/share/Steam"
SD = HOME / "sdcard"


def fake_wine(proton_dir, says="wine ran"):
    w = write(proton_dir / "files/bin/wine", f'#!/bin/sh\necho "{says}: $*"\n')
    w.chmod(0o755)
    return w


def sd_library():
    write(STEAM / "steamapps/libraryfolders.vdf",
          f'"libraryfolders"\n{{\n "0" {{ "path" "{STEAM}" }}\n "1" {{ "path" "{SD}" }}\n}}\n')
    (SD / "steamapps/common").mkdir(parents=True, exist_ok=True)


@unittest.skipIf(shutil.which("wine"), "a system wine is installed here, which the setup would take")
class ProtonTest(FakeHomeTest):
    def test_proton_only_on_the_sd_card_is_handed_to_the_setup(self):
        sd_library()
        real = fake_wine(SD / "steamapps/common/Proton 9.0 (Beta)")
        self.assertFalse(main.setup_finds_wine())
        folder, found = main.setup_wine_path()
        self.assertEqual(found, real)
        self.assertEqual(folder.parent.parent.name, "Proton 9.0 (Beta)")   # what the setup's log names
        out = subprocess.run([str(folder / "wine"), "dxc.exe", "-T cs_6_6"], capture_output=True, text=True).stdout
        self.assertEqual(out, "wine ran: dxc.exe -T cs_6_6\n")
        (check,) = [c for c in main.setup_diagnostics() if c["name"].startswith("Proton")]
        self.assertTrue(check["ok"])
        self.assertIn("another Steam library", check["detail"])

    def test_nothing_to_hand_over_when_the_setup_finds_its_own(self):
        sd_library()
        fake_wine(SD / "steamapps/common/Proton 9.0 (Beta)")
        own = fake_wine(STEAM / "compatibilitytools.d/GE-Proton10-3")
        self.assertTrue(main.setup_finds_wine())
        self.assertIsNone(main.setup_wine_path())
        (check,) = [c for c in main.setup_diagnostics() if c["name"].startswith("Proton")]
        self.assertEqual((check["ok"], check["detail"]), (True, str(own)))

    def test_no_proton_at_all(self):
        sd_library()
        self.assertIsNone(main.setup_wine_path())
        (check,) = [c for c in main.setup_diagnostics() if c["name"].startswith("Proton")]
        self.assertFalse(check["ok"])
        self.assertIn("no Proton found", check["detail"])

    def test_the_setup_finds_it_through_the_real_start_setup(self):
        # a stand-in setup that looks for Wine exactly like helixsr-setup.sh 3.4.1 does
        sd_library()
        fake_wine(SD / "steamapps/common/Proton 9.0 (Beta)", "sd proton")
        d = HOME / "HelixSR/v2.0.0"
        main.save_settings({"helix_dir": str(HOME / "HelixSR"), "active": "v2.0.0"})
        record = HOME / "record.txt"
        write(d / "helixsr-setup.sh", f'''WINE=""
for p in "$HOME"/.local/share/Steam/steamapps/common/Proton*/files/bin/wine \\
         "$HOME"/.steam/steam/steamapps/common/Proton*/files/bin/wine \\
         "$HOME"/.local/share/Steam/compatibilitytools.d/*/files/bin/wine \\
         "$HOME"/.steam/root/compatibilitytools.d/*/files/bin/wine; do
    if [ -x "$p" ]; then WINE="$p"; break; fi
done
[ -z "$WINE" ] && command -v wine >/dev/null && WINE=$(command -v wine)
[ -n "$WINE" ] || {{ echo "no Proton or Wine found" > "{record}"; exit 1; }}
"$WINE" dxc.exe > "{record}"
''')
        write(d / "setup/helixsr_setup.py", "")

        async def go():
            r = await main.Plugin().start_setup("v2.0.0")
            self.assertTrue(r["ok"], r)
            for _ in range(100):
                if main.SETUP_RC.exists():
                    break
                await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertEqual(record.read_text(), "sd proton: dxc.exe\n", main.SETUP_LOG.read_text())
        self.assertIn("Proton for the shader compiler", main.SETUP_LOG.read_text())


if __name__ == "__main__":
    unittest.main()
