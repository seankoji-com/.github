"""Shared workflow safety and cache contracts, including executable shell checks."""

import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())


class RunnerRoutingTests(unittest.TestCase):
    """Keep public callers hosted and private omissions on capable runners."""

    def test_manual_gate_route_and_staged_integrity(self):
        import shutil
        steps = workflow("reusable-pr-gatekeeper.yml")["jobs"]["all-checks-passed"]["steps"]
        stage, normal, manual = steps
        self.assertEqual(normal["name"], "Evaluate and post the gate")
        self.assertEqual(normal["if"], "github.repository_id != '1376516423' || github.run_id != '50397124918'")
        self.assertEqual(manual["if"], "github.repository_id == '1376516423' && github.run_id == '50397124918'")
        script = stage["run"]
        self.assertLess(script.index("sha256sum --check --strict"), script.index("revision=$REF"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("manual_gate.py", "pr-gatekeeper.py", "gatekeeper_workflows.py"):
                shutil.copyfile(ROOT / "scripts" / name, root / name)
            with (root / "curl").open("w") as stub:
                stub.write("#!/bin/sh\nprintf 200")
            (root / "curl").chmod(0o755)
            for repo in ("1376516423", "42"):
                for run in ("50397124918", "1"):
                    output = root / "out"
                    output.write_text("")
                    env = dict(PATH=f"{tmp}:/usr/bin:/bin", RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(output),
                               GITHUB_REPOSITORY_ID=repo, GITHUB_RUN_ID=run, GITHUB_EVENT_NAME="pull_request_target",
                               GITHUB_REPOSITORY="seankoji-com/recovery-lab")
                    route = script[script.index('if [[ "$GITHUB_REPOSITORY_ID"'):]
                    subprocess.run(["bash","-euc",'REF=test\n'+route],env=env,check=True,capture_output=True)
                    self.assertEqual(bool(output.read_text()), repo == "1376516423" and run == "50397124918")
            env.update(GITHUB_REPOSITORY_ID="1376516423", GITHUB_RUN_ID="50397124918")
            for name in ("manual_gate.py", "pr-gatekeeper.py", "gatekeeper_workflows.py"):
                (root / name).write_text("modified")
                result = subprocess.run(["bash","-euc",'REF=test\n'+route],env=env,capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(output.read_text())
                shutil.copyfile(ROOT / "scripts" / name, root / name)

    def test_runner_json_remains_an_explicit_override_for_every_job(self):
        expected = {
            "released.yml", "reusable-agent-readiness.yml",
            "reusable-dependabot-automerge.yml", "reusable-docker-build-push.yml",
            "reusable-issue-triage.yml", "reusable-link-check.yml",
            "reusable-node-ci.yml", "reusable-pr-gatekeeper.yml",
            "reusable-ci-result.yml",
            "reusable-shellspec.yml", "reusable-static-analysis.yml",
        }
        checked = set()
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            config = yaml.safe_load(path.read_text())
            call = (config.get("on") or config.get(True) or {})
            call = call.get("workflow_call") if isinstance(call, dict) else None
            spec = ((call or {}).get("inputs") or {}).get("runner-json")
            if spec is None:
                continue
            checked.add(path.name)
            with self.subTest(workflow=path.name):
                self.assertEqual(spec["default"], "")
                self.assertEqual(spec["type"], "string")
                self.assertIn("PRIVATE_REPO_SELF_HOSTED=true", spec["description"])
                labels = {
                    "reusable-docker-build-push.yml": '["self-hosted","Linux","X64","has-docker"]',
                    "reusable-link-check.yml": '["self-hosted","Linux","X64"]',
                }.get(path.name, '["self-hosted","Linux"]')
                # Explicit overrides win; private-only org vars are available
                # before scheduling for every event, without a payload lookup.
                routing = ("${{ fromJSON((inputs.runner-json != '' && inputs.runner-json) || "
                           "(vars.PRIVATE_REPO_SELF_HOSTED == 'true' && '" + labels +
                           "') || '[\"ubuntu-latest\"]') }}")
                if path.name in {"reusable-shellspec.yml", "reusable-static-analysis.yml"}:
                    # Force hosted before explicit labels or the private default.
                    guard = "((github.event.repository.private != true || ((startsWith(github.event_name, 'pull_request') || github.event.pull_request) && github.event.pull_request.head.repo.full_name != github.repository)) && '[\"ubuntu-latest\"]') || "
                    routing = routing.replace("fromJSON(", "fromJSON(" + guard)
                for job_name, job in config["jobs"].items():
                    with self.subTest(job=job_name):
                        self.assertEqual(job["runs-on"], routing)
        self.assertEqual(checked, expected)

    def test_private_only_provisioning_and_public_caller_overrides(self):
        readme = (ROOT / "README.md").read_text()
        self.assertIn("**Private repositories**", readme)
        self.assertIn("`PRIVATE_REPO_SELF_HOSTED` to `true`", readme)
        checked = set()
        for path in (ROOT / ".github" / "workflows").glob("call-*.yml"):
            for job in yaml.safe_load(path.read_text())["jobs"].values():
                target = job.get("uses", "").split("/")[-1].split("@")[0]
                call = (workflow(target).get(True) or {}).get("workflow_call") or {}
                if "runner-json" in (call.get("inputs") or {}):
                    self.assertEqual(json.loads(job["with"]["runner-json"]), ["ubuntu-latest"])
                    checked.add(path.name)
        self.assertEqual(len(checked), 4)


class NodeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.job = workflow("reusable-node-ci.yml")["jobs"]["validate"]
        self.steps = {step["name"]: step for step in self.job["steps"]}

    def test_package_manager_is_validated_before_checkout(self):
        self.assertEqual(self.job["steps"][0]["name"], "Validate package manager")
        self.assertEqual(self.job["env"]["PACKAGE_MANAGER"], "${{ inputs.package-manager }}")
        script = self.steps["Validate package manager"]["run"]
        for manager in ("pnpm", "npm", "yarn", "bun", "", "npm; exit 0", "$(exit 0)"):
            with self.subTest(manager=manager):
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", script], capture_output=True,
                    env={**os.environ, "PACKAGE_MANAGER": manager},
                )
                self.assertEqual(result.returncode == 0, manager in ("pnpm", "npm", "yarn"))

    def test_run_steps_do_not_interpolate_package_manager_as_shell_source(self):
        for step in self.steps.values():
            self.assertNotIn("${{ inputs.package-manager }}", step.get("run", ""))

    def test_prettier_uses_exact_script_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = root / "manager"
            manager.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > invoked\n')
            manager.chmod(0o755)
            for scripts, should_run in (({}, False), ({"prettier:check:other": "true"}, False),
                                        ({"prettier:check": "true"}, True)):
                with self.subTest(scripts=scripts):
                    (root / "package.json").write_text(json.dumps({"scripts": scripts}))
                    subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", self.steps["Prettier check"]["run"]],
                        cwd=root, env={**os.environ, "PACKAGE_MANAGER": str(manager)},
                        check=True, capture_output=True,
                    )
                    self.assertEqual((root / "invoked").exists(), should_run)
                    if should_run:
                        self.assertEqual((root / "invoked").read_text(), "run prettier:check\n")

    def test_prettier_probe_failure_does_not_skip_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for manifest in (None, "{invalid json"):
                with self.subTest(manifest=manifest):
                    if manifest is not None:
                        (root / "package.json").write_text(manifest)
                    result = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", self.steps["Prettier check"]["run"]],
                        cwd=root, env={**os.environ, "PACKAGE_MANAGER": "npm"},
                        capture_output=True, text=True,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("skipping", result.stdout)
            (root / "package.json").write_text('{"scripts": {}}')
            node = root / "node"
            node.write_text("#!/bin/sh\nexit 42\n")
            node.chmod(0o755)
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", self.steps["Prettier check"]["run"]],
                cwd=root, env={**os.environ, "PACKAGE_MANAGER": "npm",
                               "PATH": str(root) + os.pathsep + os.environ["PATH"]},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 42)
            self.assertNotIn("skipping", result.stdout)


class AgentReadinessWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.steps = workflow("reusable-agent-readiness.yml")["jobs"]["agent-readiness"]["steps"]
        self.by_name = {step["name"]: step for step in self.steps}
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace with spaces"
        self.workspace.mkdir()
        self.output = self.root / "github-output"

    def run_step(self, name, *, cwd=None, **env):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", self.by_name[name]["run"]],
            cwd=cwd or self.workspace, capture_output=True, text=True,
            env={**os.environ, "GITHUB_WORKSPACE": str(self.workspace),
                 "GITHUB_OUTPUT": str(self.output), **env},
        )

    def prepare(self):
        self.output.write_text("")
        result = self.run_step("Prepare isolated checkout")
        self.assertEqual(result.returncode, 0, result.stderr)
        key, path = self.output.read_text().strip().split("=", 1)
        self.assertEqual(key, "path")
        checkout = self.workspace / path
        self.assertEqual(checkout.resolve().parent, self.workspace)
        self.assertTrue(checkout.is_dir())
        return checkout, result.stdout

    def test_checkout_and_checker_use_the_private_directory(self):
        checkout = self.by_name["Checkout"]
        prepare = self.by_name["Prepare isolated checkout"]
        self.assertLess(self.steps.index(prepare), self.steps.index(checkout))
        path = checkout["with"]["path"]
        self.assertEqual(path, "${{ steps." + prepare["id"] + ".outputs.path }}")
        for name in ("Stage the checker", "Score merge-base and head"):
            self.assertEqual(self.by_name[name]["working-directory"], path)
        self.assertIn("--ci --root .", self.by_name["Score merge-base and head"]["run"])

    def test_same_commit_hub_stages_scripts_from_the_private_checkout(self):
        checkout, _ = self.prepare()
        runner_temp = self.root / "runner-temp"
        runner_temp.mkdir()
        contents = {"agent_readiness.py": "# hub checker\n",
                    "agent_readiness_git.py": "# hub Git helper\n"}
        for root in (self.workspace, checkout):
            (root / "scripts").mkdir()
            for name, script in contents.items():
                (root / "scripts" / name).write_text(
                    script if root == checkout else "# stale workspace copy\n")
        self.output.write_text("")
        result = self.run_step(
            "Stage the checker", cwd=checkout, GITHUB_REPOSITORY="seankoji-com/.github",
            RUNNER_TEMP=str(runner_temp), JOB_WORKFLOW_SHA="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "staged=true\n")
        for name, script in contents.items():
            self.assertEqual((runner_temp / name).read_text(), script)

    def test_final_cleanup_removes_only_this_jobs_checkout(self):
        cleanup = self.by_name["Remove isolated checkout"]
        self.assertIs(cleanup, self.steps[-1])
        self.assertEqual(cleanup["if"], "always()")
        self.assertEqual(cleanup["env"]["CHECKOUT_PATH"], self.by_name["Checkout"]["with"]["path"])
        previous, _ = self.prepare()
        checkout, _ = self.prepare()
        self.assertNotEqual(previous, checkout)
        (checkout / "partial-checkout").write_text("fixture")
        result = self.run_step("Remove isolated checkout", CHECKOUT_PATH=checkout.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(checkout.exists())
        self.assertTrue(previous.is_dir())

    def test_cleanup_refuses_paths_outside_the_job_checkout(self):
        checkout, _ = self.prepare()
        checkout.rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        checkout.symlink_to(outside, target_is_directory=True)
        for path in (checkout.name, "../outside", ".", str(outside)):
            with self.subTest(path=path):
                result = self.run_step("Remove isolated checkout", CHECKOUT_PATH=path)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(checkout.is_symlink())
                self.assertTrue(outside.is_dir())
        result = self.run_step("Remove isolated checkout", CHECKOUT_PATH="")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_recovery_removes_only_git_metadata_with_a_partial_clone_marker(self):
        git_dir = self.workspace / ".git"
        working_file = self.workspace / "tracked.txt"
        working_file.write_text("keep")
        for key, value, heal in (
            (None, None, False),
            ("remote.origin.promisor", "false", False),
            ("remote.other.promisor", "true", False),
            ("remote.origin.promisor", "true", True),
            ("remote.origin.partialclonefilter", "blob:none", True),
            ("extensions.partialClone", "origin", True),
        ):
            with self.subTest(key=key, value=value):
                subprocess.run(["git", "init", "-q"], cwd=self.workspace, check=True)
                config = git_dir / "config"
                if key is not None:
                    subprocess.run(["git", "config", "--file", str(config), key, value], check=True)
                before = config.read_bytes()
                _, log = self.prepare()
                self.assertEqual(git_dir.exists(), not heal)
                self.assertEqual("Removing partial-clone metadata" in log, heal)
                self.assertEqual(working_file.read_text(), "keep")
                if not heal:
                    self.assertEqual(config.read_bytes(), before)

    def test_recovery_refuses_symlinks_and_leaves_gitfiles_intact(self):
        git_dir = self.workspace / ".git"
        outside = self.root / "outside"
        outside.mkdir()
        config = outside / "config"
        config.write_text('[remote "origin"]\n\tpromisor = true\n')
        git_dir.write_text(f"gitdir: {outside}\n")
        self.prepare()
        self.assertEqual(git_dir.read_text(), f"gitdir: {outside}\n")
        git_dir.unlink()
        git_dir.symlink_to(outside, target_is_directory=True)
        result = self.run_step("Prepare isolated checkout")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(git_dir.is_symlink())
        git_dir.unlink()
        git_dir.mkdir()
        (git_dir / "config").symlink_to(config)
        result = self.run_step("Prepare isolated checkout")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((git_dir / "config").is_symlink())
        self.assertTrue(config.is_file())

    def test_preparation_and_cleanup_refuse_a_symlinked_workspace(self):
        checkout, _ = self.prepare()
        alias = self.root / "alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        for step in ("Prepare isolated checkout", "Remove isolated checkout"):
            with self.subTest(step=step):
                result = self.run_step(step, GITHUB_WORKSPACE=str(alias), CHECKOUT_PATH=checkout.name)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(checkout.is_dir())


class SharedWorkflowTests(unittest.TestCase):
    def test_github_script_data_is_passed_through_matching_environment_keys(self):
        import re

        workflow_dir = ROOT / ".github" / "workflows"
        workflow_paths = sorted((*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")))
        checked_steps = 0
        for path in workflow_paths:
            config = yaml.safe_load(path.read_text()) or {}
            for job_name, job in config.get("jobs", {}).items():
                for step_index, step in enumerate(job.get("steps", [])):
                    if not step.get("uses", "").startswith("actions/github-script@"):
                        continue
                    checked_steps += 1
                    context = f"{path.name}:{job_name}:step-{step_index}"
                    script = step.get("with", {}).get("script", "")
                    env = step.get("env", {})
                    with self.subTest(step=context):
                        # GitHub expressions in script source are interpolated before
                        # JavaScript parsing. Pass dynamic values via env instead.
                        self.assertNotIn("${{", script)
                        referenced = set(
                            re.findall(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)", script)
                            + re.findall(
                                r"""process\.env\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\]""",
                                script,
                            )
                        )
                        with self.subTest(step=context, env_references=sorted(referenced)):
                            self.assertTrue(referenced <= set(env))
                        expression_keys = {
                            key for key, value in env.items()
                            if isinstance(value, str) and "${{" in value
                        }
                        with self.subTest(step=context, expression_env=sorted(expression_keys)):
                            self.assertTrue(expression_keys <= referenced)
        self.assertGreater(checked_steps, 0)

    def test_github_script_runner_floor_is_documented(self):
        for workflow_name in ("reusable-issue-triage.yml", "released.yml"):
            config = workflow(workflow_name)
            on = config.get("on") or config.get(True)
            description = on["workflow_call"]["inputs"]["runner-json"]["description"]
            with self.subTest(workflow=workflow_name):
                self.assertIn("v2.327.1 or newer", description)
        self.assertIn("v2.327.1 or newer", (ROOT / "README.md").read_text())

    def test_issue_triage_label_script_treats_inputs_as_literal_data(self):
        job = workflow("reusable-issue-triage.yml")["jobs"]["triage-issue"]
        step = next(step for step in job["steps"] if step.get("name") == "Add triage label")
        script = step["with"]["script"]
        self.assertNotIn("${{", script)
        self.assertEqual(step["env"]["BYPASS_LABEL"], "${{ inputs.bypass-label }}")
        self.assertEqual(step["env"]["TRIAGE_LABEL"], "${{ inputs.triage-label }}")
        triage = "needs-triage'\n${{ inputs.triage-label }}"
        bypass = "ready'\n${{ inputs.bypass-label }}"
        for labels, expect_call in ((["bug"], True), ([bypass], False), ([bypass, "bug"], False)):
            with self.subTest(labels=labels):
                labels_js = json.dumps([{"name": name} for name in labels])
                wrapper = (
                    "const calls = [];\n"
                    "const context = {repo: {owner: 'example', repo: 'app'}, "
                    "payload: {issue: {number: 7, labels: " + labels_js + "}}};\n"
                    "const github = {rest: {issues: {addLabels: async (args) => {calls.push(args);}}}};\n"
                    "const core = {info: () => {}, warning: () => {}, "
                    "setFailed: (message) => {throw Error(message);}};\n"
                    "(async () => {\ntry {\n" + script + "\n} finally {\n"
                    "console.log(JSON.stringify(calls));\n}\n})();\n"
                )
                result = subprocess.run(
                    ["node", "-e", wrapper], check=True, capture_output=True, text=True,
                    env={**os.environ, "BYPASS_LABEL": bypass, "TRIAGE_LABEL": triage},
                )
                calls = json.loads(result.stdout)
                if expect_call:
                    self.assertEqual(calls, [{
                        "owner": "example", "repo": "app", "issue_number": 7, "labels": [triage],
                    }])
                else:
                    self.assertEqual(calls, [])

    def test_github_script_jobs_have_finite_timeouts(self):
        for workflow_name in ("reusable-issue-triage.yml", "released.yml"):
            jobs = workflow(workflow_name)["jobs"]
            self.assertTrue(jobs)
            for job_name, job in jobs.items():
                with self.subTest(workflow=workflow_name, job=job_name):
                    timeout = job.get("timeout-minutes")
                    self.assertIsInstance(timeout, int)
                    self.assertGreater(timeout, 0)

    def test_readiness_stages_companion_at_same_sha_before_running(self):
        job = workflow("reusable-agent-readiness.yml")["jobs"]["agent-readiness"]
        steps = {step["name"]: step for step in job["steps"]}
        checkout = steps["Checkout"]
        stage = steps["Stage the checker"]
        score = steps["Score merge-base and head"]
        self.assertEqual(checkout["with"]["fetch-depth"], 1)
        self.assertEqual(checkout["with"]["filter"], "blob:none")
        self.assertFalse(checkout["with"]["persist-credentials"])
        self.assertFalse(checkout["with"]["lfs"])
        self.assertEqual(job["env"]["GIT_LFS_SKIP_SMUDGE"], "1")
        self.assertEqual(score["if"], "steps.stage.outputs.staged == 'true'")
        self.assertEqual(score["env"]["AGENT_READINESS_GIT_TOKEN"], "${{ github.token }}")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            curl = root / "curl"
            curl.write_text('''#!/bin/bash
printf '%s\\n' "$@" >> "$RUNNER_TEMP/fetches"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; destination="$1"; fi
  shift
done
case "$destination" in
  *agent_readiness_git.py) [ "$HELPER_AVAILABLE" = true ] || exit 22;;
esac
printf '# staged fixture\\n' > "$destination"
''')
            curl.chmod(0o755)
            for enforced, available in ((False, False), (True, False), (True, True)):
                with self.subTest(enforced=enforced, available=available):
                    (root / ".agent-readiness.json").write_text(json.dumps({"enforce": enforced}))
                    (root / "output").write_text("")
                    (root / "fetches").write_text("")
                    result = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", stage["run"]], cwd=root,
                        env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                             "JOB_WORKFLOW_SHA": "a" * 40, "RUNNER_TEMP": directory,
                             "HELPER_AVAILABLE": str(available).lower(),
                             "GITHUB_REPOSITORY": "example/app", "GITHUB_OUTPUT": str(root / "output"),
                             "GITHUB_STEP_SUMMARY": str(root / "summary")}, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1 if enforced and not available else 0)
                    self.assertIn(f"staged={str(available).lower()}", (root / "output").read_text())
                    fetches = (root / "fetches").read_text()
                    for filename in ("agent_readiness.py", "agent_readiness_git.py"):
                        self.assertIn(f"/.github/{'a' * 40}/scripts/{filename}", fetches)

    def test_staging_uses_reusable_workflow_sha_and_rejects_missing_identity(self):
        for name in ("reusable-pr-gatekeeper.yml", "reusable-agent-readiness.yml"):
            config = workflow(name)
            steps = next(iter(config["jobs"].values()))["steps"]
            stage = next(step for step in steps if "JOB_WORKFLOW_SHA" in step.get("env", {}))
            self.assertEqual(stage["env"]["JOB_WORKFLOW_SHA"], "${{ job.workflow_sha }}")
            with tempfile.TemporaryDirectory() as directory:
                for sha in ("", "main", "a" * 39, "a" * 40, "a" * 40 + "\nstaged=true", "\n" + "a" * 40):
                    with self.subTest(workflow=name, sha=sha):
                        # Stub network fetch: a valid SHA reaches curl with that
                        # exact ref; malformed identities never make a request.
                        root = Path(directory)
                        curl = root / "curl"
                        curl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/fetch"\nexit 1\n')
                        curl.chmod(0o755)
                        fetch = root / "fetch"
                        fetch.unlink(missing_ok=True)
                        (root / "output").write_text("")
                        (root / "summary").write_text("")
                        result = subprocess.run(
                            ["bash", "-euo", "pipefail", "-c", stage["run"]], cwd=root,
                            env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                                 "JOB_WORKFLOW_SHA": sha, "RUNNER_TEMP": directory,
                                 "GITHUB_REPOSITORY": "example/app", "GITHUB_OUTPUT": str(root / "output"),
                                 "GITHUB_STEP_SUMMARY": str(root / "summary")},
                            capture_output=True, text=True,
                        )
                        self.assertEqual(fetch.exists(), len(sha) == 40)
                        if fetch.exists():
                            self.assertIn(f"/.github/{sha}/scripts/", fetch.read_text())
                        self.assertEqual(result.returncode, 0 if "agent-readiness" in name else 1)
                        if "agent-readiness" in name:
                            self.assertIn("Agent readiness unavailable", (root / "summary").read_text())
                            self.assertIn("reason=", (root / "output").read_text())

    def test_shellspec_is_pinned_and_runs_without_write_credentials(self):
        config = workflow("reusable-shellspec.yml")
        self.assertEqual(config["permissions"], {"contents": "read"})
        job = config["jobs"]["test"]
        self.assertEqual(job["timeout-minutes"], 10)
        checkout, install, fetch, run = job["steps"]
        self.assertFalse(checkout["with"]["persist-credentials"])
        self.assertRegex(fetch["env"]["SHELLSPEC_SHA"], r"^[a-f0-9]{40}$")
        self.assertNotIn("| sh", fetch["run"])
        self.assertIn("$RUNNER_TEMP/shellspec/shellspec", run["run"])

    def test_docker_cache_is_scoped_to_image_with_caller_override(self):
        config = workflow("reusable-docker-build-push.yml")
        inputs = config[True]["workflow_call"]["inputs"]
        self.assertEqual(inputs["cache-scope"]["default"], "")
        job = config["jobs"]["build-and-push"]
        self.assertEqual(job["env"]["CACHE_SCOPE"], "${{ inputs.cache-scope || inputs.image-name }}")
        self.assertEqual(job["steps"][0]["name"], "Validate cache scope")
        build = job["steps"][-1]["with"]
        for key in ("cache-from", "cache-to"):
            self.assertIn("scope=${{ env.CACHE_SCOPE }}", build[key])
        for scope, valid in (("ghcr.io/org/my-image", True), ("image:variant_2", True),
                             ("", False), ("   ", False), ("safe,mode=max", False),
                             ("safe\nmode=max", False), ("safe=unsafe", False)):
            with self.subTest(scope=scope):
                result = subprocess.run(["bash", "-euo", "pipefail", "-c", job["steps"][0]["run"]],
                                        env={**os.environ, "CACHE_SCOPE": scope}, capture_output=True)
                self.assertEqual(result.returncode == 0, valid)

    def test_link_checker_needs_no_write_token(self):
        self.assertEqual(workflow("reusable-link-check.yml")["permissions"], {"contents": "read"})

    def test_link_checker_passes_only_inputs_the_pinned_action_declares(self):
        # Inputs declared by lychee-action's action.yml at each pinned SHA
        # (v2.9.0). A key outside this set is silently ignored by GitHub, which
        # is how `config:` went unnoticed. Update the table with the pin.
        declared = {
            "e7477775783ea5526144ba13e8db5eec57747ce8": {
                "args", "debug", "fail", "failIfEmpty", "format", "jobSummary",
                "lycheeVersion", "output", "checkbox", "token", "workingDirectory",
            },
        }
        path = ROOT / ".github" / "workflows" / "reusable-link-check.yml"
        lines = path.read_text().splitlines()
        steps = [step for step in workflow("reusable-link-check.yml")["jobs"]["link-checker"]["steps"]
                 if step.get("uses", "").startswith("lycheeverse/lychee-action@")]
        self.assertEqual(len(steps), 1)
        sha = steps[0]["uses"].split("@")[1]
        self.assertIn(sha, declared, "unknown lychee-action pin: add its action.yml inputs here")
        self.assertEqual(set(steps[0]["with"]) - declared[sha], set())
        line = next(text for text in lines if sha in text)
        self.assertTrue(line.rstrip().endswith("# v2.9.0"), line)

    def run_config_step(self, files, config_file=".lychee.toml", args="--verbose './**/*.md'"):
        job = workflow("reusable-link-check.yml")["jobs"]["link-checker"]
        step = next(step for step in job["steps"] if step.get("id") == "config")
        self.assertEqual(step["env"], {"CONFIG_FILE": "${{ inputs.config-file }}",
                                       "LYCHEE_ARGS": "${{ inputs.args }}"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in files:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("")
            output = root / "github-output"
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", step["run"]], cwd=root, capture_output=True,
                text=True, env={**os.environ, "CONFIG_FILE": config_file, "LYCHEE_ARGS": args,
                                "GITHUB_OUTPUT": str(output)},
            )
            written = output.read_text() if output.exists() else ""
        return result, written

    @staticmethod
    def parse_output(written):
        head, _, rest = written.partition("\n")
        name, _, delimiter = head.partition("<<")
        assert name == "args" and delimiter, written
        assert rest.endswith("\n" + delimiter + "\n"), written
        return rest[:-len(delimiter) - 2]

    def test_link_checker_adds_config_only_when_the_file_exists(self):
        args = "--verbose './**/*.md'"
        cases = (
            ((".lychee.toml",), ".lychee.toml", args, f"--config .lychee.toml {args}"),
            ((), ".lychee.toml", args, args),
            ((".lychee.toml",), "", args, args),
            ((".lychee.toml",), ".lychee.toml", "--config other.toml './**/*.md'", "--config other.toml './**/*.md'"),
            (("ci/lychee.toml",), "ci/lychee.toml", args, f"--config ci/lychee.toml {args}"),
            ((".lychee.toml",), ".lychee.toml", "--config=other.toml './**/*.md'", "--config=other.toml './**/*.md'"),
            ((".lychee.toml",), ".lychee.toml", "--exclude 'x--config-y' './**/*.md'",
             "--config .lychee.toml --exclude 'x--config-y' './**/*.md'"),
        )
        for files, config_file, given, expected in cases:
            with self.subTest(files=files, config_file=config_file, args=given):
                result, written = self.run_config_step(files, config_file, given)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.parse_output(written), expected)

    def test_link_checker_args_cannot_forge_other_outputs(self):
        hostile = "--verbose\nLYCHEE_ARGS_EOF\nname=value"
        result, written = self.run_config_step((".lychee.toml",), ".lychee.toml", hostile)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.parse_output(written), f"--config .lychee.toml {hostile}")
        result, _ = self.run_config_step((), "bad\n::error::x.toml", "--verbose")
        self.assertNotIn("bad", result.stdout)

    def test_link_checker_rejects_config_paths_that_args_would_eval(self):
        for name in ("a b.toml", "x;touch pwned.toml", "$(id).toml", "-x.toml", "q'.toml"):
            with self.subTest(name=name):
                result, written = self.run_config_step((name,), name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(written, "")

    def test_static_analysis_caller_grants_read_only_contents(self):
        self.assertEqual(workflow("call-reusable-static-analysis.yml")["permissions"],
                         {"contents": "read"})

    def test_readme_lists_every_reusable_workflow(self):
        readme = (ROOT / "README.md").read_text()
        listed = set(re.findall(r"^- `(reusable-[a-z-]+\.yml)`$", readme, re.MULTILINE))
        actual = {path.name for path in (ROOT / ".github" / "workflows").glob("reusable-*.yml")}
        self.assertEqual(listed, actual)

    def test_public_suite_discovers_tests_and_cancels_only_superseded_prs(self):
        config = workflow("public-test.yml")
        runs = [step.get("run", "") for step in config["jobs"]["test"]["steps"]]
        # No arguments: the runner's defaults are the whole suite.
        self.assertIn("python3 tests/run_parallel.py", runs)
        runner = (ROOT / "tests/run_parallel.py").read_text()
        self.assertIn('"--start", default="tests"', runner)
        self.assertIn('"--pattern", default="test_*.py"', runner)
        self.assertIn("github.event.pull_request.number || github.ref", config["concurrency"]["group"])
        self.assertEqual(config["concurrency"]["cancel-in-progress"],
                         "${{ github.event_name == 'pull_request' }}")


if __name__ == "__main__":
    unittest.main()
