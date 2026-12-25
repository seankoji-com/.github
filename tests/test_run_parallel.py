"""The parallel runner must fail whenever plain unittest discovery would."""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "run_parallel.py"

PASSING = """
    import unittest
    class Good(unittest.TestCase):
        def test_a(self): pass
        def test_b(self): pass
        @unittest.skip("not here")
        def test_c(self): pass
"""


class RunParallelTests(unittest.TestCase):
    def run_suite(self, **files):
        with tempfile.TemporaryDirectory() as root:
            for name, body in files.items():
                (Path(root) / f"{name}.py").write_text(textwrap.dedent(body))
            return subprocess.run([sys.executable, str(RUNNER), "--start", root, "--workers", "2"],
                                  capture_output=True, text=True, timeout=60)

    def test_passing_suite_runs_every_test_and_reports_skips(self):
        result = self.run_suite(test_good=PASSING)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Ran 3 of 3 tests", result.stdout)
        self.assertIn("test_c: not here", result.stdout)

    def test_one_failure_fails_the_run_and_shows_its_traceback(self):
        result = self.run_suite(test_good=PASSING, test_bad="""
            import unittest
            class Bad(unittest.TestCase):
                def test_x(self): self.assertEqual(1, 2)
        """)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Bad.test_x", result.stderr)
        self.assertIn("1 != 2", result.stderr)
        self.assertIn("Ran 4 of 4 tests", result.stdout)

    def test_class_fixture_failure_fails_the_run(self):
        result = self.run_suite(test_fixture="""
            import unittest
            class Broken(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise RuntimeError("fixture broke")
                def test_x(self): pass
        """)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fixture broke", result.stderr)

    def test_unimportable_module_fails_the_run(self):
        result = self.run_suite(test_good=PASSING, test_import="import no_such_module_here\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no_such_module_here", result.stderr)

    def test_dead_worker_fails_the_run(self):
        result = self.run_suite(test_good=PASSING, test_dies="""
            import os, unittest
            class Dies(unittest.TestCase):
                def test_x(self): os._exit(0)
        """)
        self.assertEqual(result.returncode, 1)
        self.assertIn("worker died", result.stderr)

    def test_empty_discovery_fails_the_run(self):
        result = self.run_suite(helper="x = 1\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no tests discovered", result.stderr)


if __name__ == "__main__":
    unittest.main()
