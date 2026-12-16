"""Exercise the actual reusable-workflow installers without network or host pip."""

import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/reusable-static-analysis.yml"


class ScannerInstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        document = yaml.safe_load(WORKFLOW.read_text())
        cls.jobs = document["jobs"]
        # Pins are defined once in workflow-level env; steps read them from there.
        cls.pins = document["env"]

    def install(self, tool, *, pip_failure=False, scanner_failure=False,
                pip_check_failure=False, wrong_version=False):
        with tempfile.TemporaryDirectory(prefix="scanner-install-") as directory:
            root = Path(directory)
            binary = root / f"{tool}-venv/bin"
            binary.mkdir(parents=True)
            log = root / "calls"
            github_path = root / "github-path"
            scanner_log = root / "scanner-calls"
            python = binary / "python"
            python.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
                'case "$*" in *"-m pip"*) [ "$PIP_FAIL" = 0 ] || exit 17;; esac\n'
                'case "$*" in *"pip check"*) [ "$CHECK_FAIL" = 0 ] || exit 18;; esac\n'
            )
            scanner = binary / tool
            scanner.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SCANNER_LOG"\n[ "$SCANNER_FAIL" = 0 ] || exit 19\nprintf "%s\\n" "$SCANNER_VERSION"\n')
            for file in (python, scanner):
                file.chmod(0o755)
            (binary / "python3").symlink_to(sys.executable)
            step = next(s for s in self.jobs[tool]["steps"] if s.get("id") == "install")
            result = subprocess.run(
                [shutil.which("bash"), "-c", step["run"]],
                env={**self.pins, "PATH": str(binary), "RUNNER_TEMP": directory,
                     "SCANNER_LOG": str(scanner_log),
                     "GITHUB_PATH": str(github_path), "CALL_LOG": str(log),
                     "PIP_FAIL": str(int(pip_failure)),
                     "CHECK_FAIL": str(int(pip_check_failure)),
                     "SCANNER_VERSION": "0.0.0" if wrong_version else self.pins['PIN_' + tool.upper()],
                     "SCANNER_FAIL": str(int(scanner_failure))},
                capture_output=True, text=True, timeout=5,
            )
            if github_path.exists():
                self.assertEqual(github_path.read_text(), f"{binary}\n")
            if not pip_failure and not pip_check_failure:
                self.assertEqual(scanner_log.read_text().splitlines(), ["--version"])
            return result, log.read_text().splitlines(), (
                github_path.read_text() if github_path.exists() else ""
            )

    def test_success_uses_only_isolated_pip_and_publishes_verified_scanner(self):
        for tool in ("semgrep", "zizmor"):
            with self.subTest(tool=tool):
                result, calls, path = self.install(tool)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 5)
                self.assertIn("Not a job venv", calls[0])
                self.assertIn(f"pip=={self.pins['PIN_PIP']}", calls[1])
                self.assertIn(f"{tool}=={self.pins['PIN_' + tool.upper()]}", calls[2])
                if tool == "semgrep":
                    otel = self.pins["PIN_SEMGREP_OTEL"]
                    for package in ("requests", "threading"):
                        self.assertIn(f"opentelemetry-instrumentation-{package}=={otel}", calls[2])
                self.assertEqual(calls[3], "-I -m pip check")
                self.assertIn("importlib.metadata", calls[4])
                for call in calls[1:3]:
                    self.assertIn("--timeout 30 --retries 2", call)
                    self.assertIn("--only-binary=:all:", call)
                    self.assertNotIn("--break-system-packages", call)
                    self.assertNotIn("--quiet", call)
                self.assertTrue(path.strip().endswith(f"/{tool}-venv/bin"))

    def test_pip_failure_does_not_fall_back_or_publish_an_ambient_scanner(self):
        for tool in self.jobs:
            with self.subTest(tool=tool):
                result, calls, path = self.install(tool, pip_failure=True)
                self.assertEqual(result.returncode, 17)
                self.assertEqual(len(calls), 2)
                self.assertEqual(path, "")

    def test_broken_installed_executable_is_not_published(self):
        for tool in self.jobs:
            with self.subTest(tool=tool):
                result, _, path = self.install(tool, scanner_failure=True)
                self.assertEqual(result.returncode, 19)
                self.assertEqual(path, "")

    def test_wrong_version_or_pip_check_failure_never_publishes_scanner(self):
        for tool in self.jobs:
            for options in ({"wrong_version": True}, {"pip_check_failure": True}):
                with self.subTest(tool=tool, options=options):
                    result, _, path = self.install(tool, **options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(path, "")

    def test_failed_install_cannot_run_scan_and_each_network_phase_is_bounded(self):
        for job in self.jobs.values():
            steps = job["steps"]
            scan = next(s for s in steps if s.get("id") == "scan")
            self.assertEqual(scan["if"], "steps.install.outcome == 'success'")
            # Existing scanner advisory policy is preserved; required gates are separate.
            self.assertTrue(scan["continue-on-error"])
            for step in steps:
                if step.get("id") in {"python", "seed", "install", "scan", "cache"} or "actions/cache/save@" in step.get("uses", ""):
                    self.assertGreater(step["timeout-minutes"], 0)
                    self.assertLess(step["timeout-minutes"], job["timeout-minutes"])

    def test_checkout_failure_is_advisory_and_never_scans_partial_workspace(self):
        for tool, job in self.jobs.items():
            with self.subTest(tool=tool):
                steps = job["steps"]
                checkout = steps[0]
                self.assertEqual(checkout["id"], "checkout")
                self.assertIn("actions/checkout@", checkout["uses"])
                # A runner that cannot reuse its workdir re-clones; that is an
                # infrastructure fault, so it must not turn the gatekeeper red.
                self.assertTrue(checkout["continue-on-error"])
                self.assertFalse(checkout["with"]["persist-credentials"])
                self.assertGreater(checkout["timeout-minutes"], 2)
                self.assertLess(checkout["timeout-minutes"], job["timeout-minutes"])
                # Nothing may run against an empty or partial checkout.
                python = next(s for s in steps if s.get("id") == "python")
                condition = "steps.checkout.outcome == 'success'"
                if tool == "zizmor":
                    setup = next(s for s in steps if s.get("id") == "zizmor-python")
                    self.assertEqual(setup["if"], condition)
                    self.assertTrue(setup["continue-on-error"])
                    condition += " && steps.zizmor-python.outcome == 'success'"
                self.assertEqual(python["if"], condition)
                # The summary must say the scan did not run, never look clean.
                record = next(s for s in steps if s.get("name") == "Record scan outcome")
                self.assertEqual(record["if"], "always()")
                self.assertEqual(record["env"]["CHECKOUT_OUTCOME"], "${{ steps.checkout.outcome }}")
                self.assertIn('"$CHECKOUT_OUTCOME" != success', record["run"])
                self.assertIn("CHECKOUT-FAILED", record["run"])
                self.assertIn("scan did not run", record["run"])

    def test_install_scan_leave_overhead_and_cache_excludes_environments(self):
        for tool, job in self.jobs.items():
            caps = sum(s["timeout-minutes"] for s in job["steps"]
                       if s.get("id") in {"install", "scan"})
            self.assertLessEqual(caps + 3, job["timeout-minutes"])
            cache = next(s for s in job["steps"] if s.get("id") == "cache")
            install = next(s for s in job["steps"] if s.get("id") == "install")
            save = next(s for s in job["steps"] if "actions/cache/save@" in s.get("uses", ""))
            self.assertEqual(install["env"]["PIP_CACHE_DIR"], cache["with"]["path"])
            self.assertEqual(save["with"]["path"], cache["with"]["path"])
            self.assertEqual(save["with"]["key"], "${{ steps.cache.outputs.cache-primary-key }}")
            self.assertEqual(save["if"], "success() && steps.seed.outcome == 'success' && steps.seed.outputs.cache_mode == 'fallback' && github.event_name == 'push' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch) && steps.install.outcome == 'success' && steps.scan.outcome == 'success' && steps.cache.outputs.cache-hit != 'true' && steps.cache.outputs.cache-primary-key != ''")
            scan = next(s for s in job["steps"] if s.get("id") == "scan")
            self.assertGreater(job["steps"].index(save), job["steps"].index(scan))
            self.assertEqual(cache["with"]["path"], "${{ runner.temp }}/" + tool + "-pip-cache")
            self.assertNotIn("restore-keys", cache["with"])
            self.assertIn("runner.environment", cache["with"]["key"])
            for dimension in ("runner.os", "runner.arch", "steps.python.outputs.version", tool):
                self.assertIn(dimension, cache["with"]["key"])


    def test_pins_live_only_in_env_and_every_pin_is_in_its_cache_key(self):
        import re
        for name, value in self.pins.items():
            with self.subTest(pin=name):
                # Quoted: an unquoted 25.2 would load as a float and lose trailing zeros.
                self.assertIsInstance(value, str)
                self.assertRegex(WORKFLOW.read_text(), rf'(?m)^  {name}: "{re.escape(value)}"')
                self.assertEqual(WORKFLOW.read_text().count(f'"{value}"'), 1, f"{name} literal repeated")
        for tool, job in self.jobs.items():
            cache = next(s for s in job["steps"] if s.get("id") == "cache")
            wanted = {f"PIN_{tool.upper()}", "PIN_PIP"}
            if tool == "semgrep":
                wanted.add("PIN_SEMGREP_OTEL")
            for name in wanted:
                self.assertIn("${{ env." + name + " }}", cache["with"]["key"])

    def test_prepare_publishes_fresh_results_only_after_working_venv(self):
        for tool, job in self.jobs.items():
            prep = next(s for s in job["steps"] if s.get("id") == "python")
            for fail in (False, True):
                with self.subTest(tool=tool, venv_failure=fail):
                    with tempfile.TemporaryDirectory() as directory:
                        root = Path(directory)
                        binary = root / "bin"
                        binary.mkdir()
                        python = binary / "python3"
                        python.write_text('#!/bin/sh\nif [ "$1" = -m ]; then [ "$VENV_FAIL" = 0 ] || exit 17; elif [ "$1" = -c ]; then case "$2" in *version=*) echo version=3.12;; esac; fi\n')
                        python.chmod(0o755)
                        (binary / "mktemp").symlink_to(shutil.which("mktemp"))
                        output = root / "output"
                        result = subprocess.run([shutil.which("bash"), "-c", prep["run"]],
                            env={**self.pins, "PATH": str(binary), "RUNNER_TEMP": directory,
                                 "GITHUB_OUTPUT": str(output), "VENV_FAIL": str(int(fail))},
                            capture_output=True, text=True, timeout=5)
                        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
                        self.assertEqual(outputs["version"], "3.12")
                        if fail:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("::warning::", result.stdout)
                            self.assertNotIn("result", outputs)
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            path = Path(outputs["result"])
                            self.assertEqual(path.parent.parent, root)
                            self.assertTrue(path.parent.is_dir())
                            self.assertFalse(path.exists())

    @unittest.skipUnless(shutil.which("jq"), "jq is required to execute scanner summaries")
    def test_zizmor_setup_failure_is_visible(self):
        step = next(s for s in self.jobs["zizmor"]["steps"] if s["name"] == "Record scan outcome")
        self.assertEqual(step["env"]["SETUP_OUTCOME"], "${{ steps.zizmor-python.outcome }}")
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            subprocess.run(["bash", "-eu", "-c", step["run"]], check=True, timeout=5,
                           env={**os.environ, "CHECKOUT_OUTCOME": "success", "SETUP_OUTCOME": "failure",
                                "INSTALL_OUTCOME": "skipped", "SCAN_OUTCOME": "skipped",
                                "RESULT_FILE": "", "GITHUB_STEP_SUMMARY": str(summary)})
            self.assertIn("PYTHON-SETUP-FAILED", summary.read_text())

    @unittest.skipUnless(shutil.which("jq"), "jq is required to execute scanner summaries")
    def test_summary_rejects_stale_workspace_and_malformed_output(self):
        import json
        for tool, job in self.jobs.items():
            summary_step = next(s for s in job["steps"] if s["name"] == "Record scan outcome")
            prep = next(s for s in job["steps"] if s.get("id") == "python")
            self.assertIn('mktemp -d "$RUNNER_TEMP/', prep["run"])
            artifact = next(s for s in job["steps"] if s["name"] == "Upload results artifact")
            self.assertEqual(artifact["with"]["path"], "${{ steps.python.outputs.result }}")
            self.assertIn("steps.install.outcome == 'success'", artifact["if"])
            for checkout, install, scan, output, expected in (
                ("success", "failure", "success", [{"finding": True}], "NO-OUTPUT"),
                ("success", "", "", [], "NO-OUTPUT"),
                ("success", "success", "", [], "NO-OUTPUT"),
                ("success", "success", "skipped", [], "NO-OUTPUT"),
                ("success", "cancelled", "success", [], "NO-OUTPUT"),
                ("success", "success", "cancelled", [], "NO-OUTPUT"),
                ("success", "failure", "failure", [], "NO-OUTPUT"),
                ("success", "success", "success", None, "NO-OUTPUT"),
                ("success", "success", "failure", None, "NO-OUTPUT"),
                ("success", "success", "failure", "malformed", "NO-OUTPUT"),
                ("success", "success", "success", {"bad": 1}, "NO-OUTPUT"),
                ("success", "success", "success", [], "SCANNED: 0"),
                ("success", "success", "failure", [{"finding": True}], "SCANNED: 1"),
                # A failed or missing checkout outcome never reports a scan,
                # even if stale output from an earlier run is present.
                ("failure", "skipped", "skipped", [], "CHECKOUT-FAILED"),
                ("failure", "success", "success", [{"finding": True}], "CHECKOUT-FAILED"),
                ("cancelled", "skipped", "skipped", [], "CHECKOUT-FAILED"),
                ("", "success", "success", [], "CHECKOUT-FAILED"),
            ):
                with self.subTest(tool=tool, checkout=checkout, install=install, scan=scan, output=output):
                    with tempfile.TemporaryDirectory() as directory:
                        root = Path(directory)
                        (root / f"{tool}-results.json").write_text('{"results": []}' if tool == "semgrep" else '[]')
                        fresh = root / "unique-temp" / "results.json"
                        fresh.parent.mkdir()
                        if output is not None:
                            if output == "malformed":
                                fresh.write_text("bad json")
                            else:
                                fresh.write_text(json.dumps({"results": output} if tool == "semgrep" else output))
                        summary = root / "summary"
                        result = subprocess.run(["bash", "-c", summary_step["run"]], cwd=root,
                            env={**os.environ, "CHECKOUT_OUTCOME": checkout, "SETUP_OUTCOME": "success",
                                 "INSTALL_OUTCOME": install, "SCAN_OUTCOME": scan,
                                 "RESULT_FILE": str(fresh), "GITHUB_STEP_SUMMARY": str(summary)},
                            capture_output=True, text=True, timeout=5)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if expected == "CHECKOUT-FAILED":
                            expected_line = f"- CHECKOUT-FAILED: checkout={checkout}; scan did not run; inspect logs"
                        elif expected == "NO-OUTPUT":
                            expected_line = f"- INSTALL-FAILED or NO-OUTPUT: install={install} scan={scan}; inspect logs"
                        else:
                            expected_line = f"- SCANNED: {len(output)} finding(s); scan outcome: {scan}"
                        self.assertEqual(
                            [line for line in summary.read_text().splitlines() if line.startswith("- ")],
                            [expected_line],
                        )


if __name__ == "__main__":
    unittest.main()
