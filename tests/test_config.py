import tempfile
import unittest
from pathlib import Path

from bmclab.config import PreconditionError, load_config

MAIN = """
[image]
dir = "~/.local/share/bmc-lab"
name = "img.mtd"
sha256 = "%s"
url = "https://example.invalid/img.mtd"
[ports]
https = 2443
ipmi = 2623
[known_findings.KF-1]
test = "t1"
finding = "f1"
""" % ("ab" * 32)
LOCAL = '[bmc]\nuser = "fileuser"\npassword = "filepass"\n'


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, main=MAIN, local=LOCAL):
        if main is not None:
            (self.dir / "bmclab.toml").write_text(main, encoding="utf-8")
        if local is not None:
            (self.dir / "bmclab.local.toml").write_text(local, encoding="utf-8")

    def test_讀主設定和本機帳密(self):
        self.write()
        c = load_config(self.dir, env={})
        self.assertEqual((c.user, c.password), ("fileuser", "filepass"))
        self.assertEqual((c.https_port, c.ipmi_port), (2443, 2623))
        self.assertEqual(c.image_sha256, "ab" * 32)
        self.assertEqual(c.known_findings["KF-1"].test, "t1")
        self.assertEqual(c.known_findings["KF-1"].finding, "f1")
        self.assertNotIn("~", str(c.data_dir))
        self.assertEqual(c.image_path, c.data_dir / "img.mtd")

    def test_環境變數優先於本機檔(self):
        self.write()
        c = load_config(self.dir, env={"BMCLAB_USER": "envu", "BMCLAB_PASSWORD": "envp"})
        self.assertEqual((c.user, c.password), ("envu", "envp"))

    def test_只有環境變數也可以(self):
        self.write(local=None)
        c = load_config(self.dir, env={"BMCLAB_USER": "u", "BMCLAB_PASSWORD": "p"})
        self.assertEqual((c.user, c.password), ("u", "p"))

    def test_環境變數只給一個時另一個仍從本機檔來(self):
        self.write()
        c = load_config(self.dir, env={"BMCLAB_USER": "envu"})
        self.assertEqual((c.user, c.password), ("envu", "filepass"))

    def test_缺帳密是前置條件不符(self):
        self.write(local=None)
        with self.assertRaises(PreconditionError) as cm:
            load_config(self.dir, env={})
        self.assertIn("帳密", cm.exception.problems[0].reason)
        self.assertIn("BMCLAB_PASSWORD", cm.exception.problems[0].remedy)
        self.assertIn("處理方式", str(cm.exception))

    def test_空字串帳密算沒有(self):
        self.write(local='[bmc]\nuser = ""\npassword = "x"\n')
        with self.assertRaises(PreconditionError):
            load_config(self.dir, env={})

    def test_設定檔語法壞掉(self):
        self.write(main="[image\nbroken")
        with self.assertRaises(PreconditionError) as cm:
            load_config(self.dir, env={})
        self.assertIn("格式錯誤", cm.exception.problems[0].reason)

    def test_本機檔語法壞掉(self):
        self.write(local="[bmc\n")
        with self.assertRaises(PreconditionError):
            load_config(self.dir, env={"BMCLAB_USER": "u", "BMCLAB_PASSWORD": "p"})

    def test_找不到主設定檔(self):
        self.write(main=None)
        with self.assertRaises(PreconditionError) as cm:
            load_config(self.dir, env={})
        self.assertIn("找不到設定檔", cm.exception.problems[0].reason)

    def test_缺區段和壞值(self):
        for bad in (MAIN.replace("[ports]", "[nope]"),
                    MAIN.replace("https = 2443", "https = 70000"),
                    MAIN.replace("https = 2443", 'https = "2443"'),
                    MAIN.replace("ab" * 32, "xyz"),
                    MAIN.replace('name = "img.mtd"', 'name = "../img.mtd"')):
            with self.subTest(bad=bad[-60:]):
                self.write(main=bad)
                with self.assertRaises(PreconditionError):
                    load_config(self.dir, env={})

    def test_密碼不出現在repr(self):
        self.write()
        c = load_config(self.dir, env={})
        self.assertNotIn("filepass", repr(c))

    def test_專案內的bmclab_toml對應WSL映像檔(self):
        root = Path(__file__).resolve().parent.parent
        c = load_config(root, env={"BMCLAB_USER": "u", "BMCLAB_PASSWORD": "p"})
        self.assertEqual(c.image_name, "obmc-phosphor-image-e3c246d4i.static.mtd")
        self.assertEqual(c.image_sha256,
                         "d58b9b1a95b9655197928b8aacc7b8ac615b8ac59bdc82036fbd7bb8f6607b1d")
        self.assertEqual((c.https_port, c.ipmi_port), (2443, 2623))
        self.assertEqual(c.known_findings["KF-1"].test, "fault_pwrok_drop_event_logged")
        self.assertEqual(c.known_findings["KF-1"].finding, "power_loss_not_logged")

    def test_範例本機檔可以讀(self):
        root = Path(__file__).resolve().parent.parent
        import tomllib
        d = tomllib.loads((root / "bmclab.local.example.toml").read_text(encoding="utf-8"))
        self.assertTrue(d["bmc"]["user"] and d["bmc"]["password"])


if __name__ == "__main__":
    unittest.main()
