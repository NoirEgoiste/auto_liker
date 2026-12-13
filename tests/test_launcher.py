import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def test_direct_script_uses_its_source_tree_from_another_working_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Проект с пробелами"
            package = root / "src" / "auto_liker"
            package.mkdir(parents=True)
            shutil.copyfile(PROJECT / "run.py", root / "run.py")
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "cli.py").write_text(
                "import sys\n"
                "def main():\n"
                "    print('SOURCE_TREE', sys.argv[1])\n"
                "    return 7\n",
                encoding="utf-8",
            )
            env = dict(os.environ, PYTHONPATH="")
            result = subprocess.run(
                [sys.executable, "-I", str(root / "run.py"), "argument"],
                cwd=directory, env=env, capture_output=True, text=True,
                encoding="utf-8", timeout=10,
            )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.strip(), "SOURCE_TREE argument")

    def test_importing_launcher_does_not_start_the_application(self):
        original_path = list(sys.path)
        runpy.run_path(str(PROJECT / "run.py"), run_name="launcher_import")
        self.assertEqual(sys.path, original_path)

    def test_real_entry_points_show_help_from_another_working_directory(self):
        for command in ([sys.executable, str(PROJECT / "run.py"), "--help"],
                        [sys.executable, "-m", "auto_liker", "--help"]):
            with self.subTest(command=command), TemporaryDirectory() as directory:
                result = subprocess.run(command, cwd=directory, capture_output=True,
                                        text=True, encoding="utf-8", timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--platform", result.stdout)
                self.assertIn("--match-phrase", result.stdout)
