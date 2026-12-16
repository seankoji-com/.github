# Pinned tool versions

Every tool version this repository installs is pinned, and every pin has an
automated update path. Nothing here merges itself.

| Pin | Defined in | Updated by |
| --- | --- | --- |
| GitHub Actions (by SHA) | `uses:` lines | Dependabot `github-actions` |
| `PyYAML` | `requirements-test.txt` | Dependabot `pip` |
| `PIN_PIP`, `PIN_SEMGREP`, `PIN_SEMGREP_OTEL`, `PIN_ZIZMOR` | `env:` in `reusable-static-analysis.yml` | `update-tool-pins.yml` |
| `PIN_ACTIONLINT`, `PIN_ACTIONLINT_SHA256` | `public-test.yml` | `update-tool-pins.yml` |

Each value is defined once. The scanner cache keys and install commands read
the `env:` values, so a bump invalidates the pip download cache automatically.

## Why the scanner pins are not in a requirements file

`reusable-static-analysis.yml` runs in consuming repositories, which do not have
this repository's files. Reading a requirements file would need a second
checkout of this repository on every run, at a ref that can drift from the
workflow's own commit. Keeping the pins in the workflow means a caller pinned to
a commit gets exactly the scanner versions reviewed with that commit.

## Weekly update PR

`update-tool-pins.yml` runs on Mondays (and on demand from the default branch)
as two jobs, so freshly released scanner code never runs beside a write token:

**`resolve`** (read-only)

1. `scripts/update_tool_pins.py` reads the latest stable release from PyPI or
   GitHub and rewrites the pins in its checkout. It skips pre-releases, yanked
   files and releases incompatible with the target Python version. Semgrep
   and pip must support Python 3.10. The zizmor job sets up Python 3.11. It never lowers a pin.
2. `PIN_SEMGREP_OTEL` is taken from the `~=` requirement of the new Semgrep
   release. If Semgrep stops pinning one OpenTelemetry release, the Semgrep bump
   is skipped and the run fails with the reason. A lower or differently spelled
   equivalent OTEL version also skips the bump and reports an error for review.
3. `PIN_ACTIONLINT_SHA256` is the `linux_amd64` digest from the release's
   `checksums.txt`, fetched over HTTPS. It pins what was published; it does not
   authenticate the release.
4. Both scanners install on their target interpreters, pass `pip check`, and must
   emit the JSON shapes `reusable-static-analysis.yml` parses (a local one-rule
   Semgrep scan and a zizmor scan). The reusable workflow treats scanner
   failures as advisory, so this is the only gate.
5. A JSON report of the bumps is uploaded.

**`publish`** (writes with the org App token, runs no scanner)

6. `--apply-report` re-validates every entry (a known pin, a plain version or
   digest, the old value still current) and rewrites only those lines.
   Versions require at least two numeric components. Ordinary tool versions
   must be final releases; the Semgrep OTEL pin also supports a `b` beta suffix.
7. It force-pushes `automation/tool-pins` when the content differs from the
   branch, opens or updates one PR, and dispatches `public-test.yml` on the
   branch. Every one of those writes authenticates with the org App token minted
   in the job, never with `GITHUB_TOKEN`.

If a tool could not be resolved, the other bumps are still published for a new
PR, an already open PR is left as it is, nothing is closed, and the job fails so
the error is visible.

Do not push to `automation/tool-pins`. The PR is opened with the App token, not
`GITHUB_TOKEN`, so its events do trigger `pull_request` workflows; the job also
dispatches `public-test.yml` explicitly so the PR carries results even when the
gate check is missing.

### Why the App token and not `GITHUB_TOKEN`

The pins this job rewrites live inside `.github/workflows/`, so pushing them
needs the `workflows` permission. `GITHUB_TOKEN` can never hold it — there is no
`workflows` key in a `permissions:` block — so the push is refused outright:

```
! [remote rejected] automation/tool-pins -> automation/tool-pins (refusing to
allow a GitHub App to create or update workflow
`.github/workflows/reusable-static-analysis.yml` without `workflows` permission)
```

The job therefore mints `seankoji-com-ci` (`SEANKOJI_CI_APP_ID` /
`SEANKOJI_CI_PRIVATE_KEY`) and hands it to `gh` and `git push`. Its own
`GITHUB_TOKEN` keeps `contents: read`, for the checkout only.

### Required App permissions

`seankoji-com-ci` is installed org-wide with `All repositories`. Its granted
permissions are readable without the private key:

```sh
gh api /orgs/seankoji-com/installations \
  --jq '.installations[] | select(.app_slug=="seankoji-com-ci") | .permissions'
```

Required by this workflow, with the granted state as of 2026-10-13:

| Permission | Needed for | Granted |
| --- | --- | --- |
| `contents: write` | pushing `automation/tool-pins` | yes |
| `pull_requests: write` | opening, editing and closing the PR | yes |
| `workflows: write` | updating pins inside `.github/workflows/*` | yes |
| `actions: write` | `gh workflow run public-test.yml` | yes |
| `issues: write` | `gh pr create --label`, `gh pr close --comment` | **no** — currently `issues: read` |

Two of these are easy to miss:

- `actions: write` is required by the dispatch step, which now authenticates
  with the App token. A missing grant surfaces late, as a red step on an
  otherwise-successful run, after the push and the PR are already done.
- `issues: write` is the only current gap. Both label calls sit on the success
  path of a run that has something to publish, so without it the push and the PR
  succeed and the job still fails.

**One-time setting:** the repository setting *Actions → General → Allow GitHub
Actions to create and approve pull requests* must be on. Without it the branch
is still pushed and the job fails with a compare link. This setting governs
`GITHUB_TOKEN`; the App token now opens the PR, so it may no longer be required
— that has not been retested.

## Running locally

```sh
python3 scripts/update_tool_pins.py --check   # list available bumps, write nothing, exit 1 if any
python3 scripts/update_tool_pins.py           # apply them
python3 scripts/update_tool_pins.py --print-pins
```

To add a pin, define it once as a quoted `NAME: "value"` line, add it to
`PIN_NAMES` and `plan()` in the script, and add tests.
