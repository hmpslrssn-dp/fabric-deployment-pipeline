r"""Runs DAX test files against a deployed Power BI semantic model and reports
the results: console output, JUnit XML (for per-test results) and a Markdown
summary on the GitHub Actions run page.

The comparisons happen INSIDE the model, in DAX (via assertion UDFs such as
Test.AreClose). This script only sends each file and reads back the
Passed column, so a test file gives the same result here as when pasted
into DAX query view, which makes failures easy to debug.

TEST FILE CONTRACT (every *.dax file in the tests folder):
  - exactly ONE EVALUATE (the API runs one query per request)
  - returns the columns TestName, Expected, Actual, Passed

Usage:
  Every model in a workspace (recommended): one subfolder per model under
  --models-dir, named exactly like the semantic model. Dataset IDs are looked
  up by name, so they don't need to be stored anywhere:
    python scripts/run_tests.py --workspace-id <guid> \
        --models-dir tests/ --junit results.xml [--no-fail-on-error]

    tests/
      Health and Safety Model/      <- tested against the model of this name
        structure.tests.dax
        spefr.tests.dax
      Industrial Hygiene/
        structure.tests.dax

  A single model, by dataset ID:
    python scripts/run_tests.py --workspace-id <guid> --dataset-id <guid> \
        --tests tests/ --junit results.xml

Exit codes:
  0  all tests passed (or --no-fail-on-error was set)
  1  one or more tests failed, or a test file errored
  2  setup problem (credentials, can't list the workspace, no test files found)
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

# Shared code from the pbi_testing package next to this script
from pbi_testing.client import ConfigError, PowerBIClient, QueryError, no_match_message
from pbi_testing.log import setup_logging
from pbi_testing.models import model_folders, test_files

REQUIRED_COLUMNS = {"TestName", "Expected", "Actual", "Passed"}
log = logging.getLogger(__name__)

MAX_SUMMARY_ROWS = 200   # Cap on the GitHub summary table, so a mass failure doesn't produce a huge page


# =============================================================================
# Result types
# =============================================================================
@dataclass
class TestResult:
    name: str
    expected: str
    actual: str
    passed: bool


@dataclass
class FileResult:
    """The results of one test file.

    `error` is set when the file couldn't run at all (DAX error, wrong columns,
    no rows). That counts as a failure: a broken test file must never look
    like a passing one.
    """
    file: str
    duration: float = 0.0
    tests: list[TestResult] = field(default_factory=list)
    error: str | None = None

    @property
    def failures(self) -> list[TestResult]:
        return [t for t in self.tests if not t.passed]


# =============================================================================
# Running tests
# =============================================================================
def run_file(client: PowerBIClient, workspace_id: str, dataset_id: str,
             path: pathlib.Path, label: str) -> FileResult:
    """Run one test file. `label` is how the file is named in all reports,
    e.g. "Health and Safety Model/spefr.tests.dax", so results show which model it belongs to."""
    result = FileResult(file=label)
    start = time.monotonic()
    try:
        rows = client.execute_query(workspace_id, dataset_id, path.read_text(encoding="utf-8"))
        if not rows:
            # No rows usually means the file's filters matched nothing:
            # an error, not "nothing failed"
            raise QueryError("query returned no rows")

        for row in rows:
            missing = REQUIRED_COLUMNS - row.keys()
            if missing:
                raise QueryError(f"result is missing required columns: {sorted(missing)}")
            result.tests.append(TestResult(
                name=str(row["TestName"]),
                expected="" if row["Expected"] is None else str(row["Expected"]),
                actual="" if row["Actual"] is None else str(row["Actual"]),
                # A blank Passed (the assertion itself evaluated to blank) counts as a failure
                passed=row["Passed"] is True,
            ))
    except QueryError as exc:
        # Recorded per file, so one broken file doesn't stop the others from running
        result.error = str(exc)

    result.duration = time.monotonic() - start
    return result


# =============================================================================
# Reporting
# =============================================================================
def write_junit(results: list[FileResult], path: str) -> None:
    """Write JUnit XML, the standard test-report format most CI tools can display.

    Each test file becomes a <testsuite> and each test row a <testcase>, so
    results are grouped by area (e.g. spefr.tests.dax).
    """
    root = ET.Element("testsuites")
    for fr in results:
        suite = ET.SubElement(root, "testsuite", {
            "name": fr.file,
            "tests": str(max(len(fr.tests), 1)),
            "failures": str(len(fr.failures)),
            "errors": "1" if fr.error else "0",
            "time": f"{fr.duration:.2f}",
        })
        if fr.error:
            case = ET.SubElement(suite, "testcase", {"name": f"{fr.file} (file error)", "classname": fr.file})
            ET.SubElement(case, "error", {"message": fr.error[:500]}).text = fr.error
            continue
        for t in fr.tests:
            case = ET.SubElement(suite, "testcase", {"name": t.name, "classname": fr.file})
            if not t.passed:
                msg = f"expected {t.expected}, got {t.actual or '(blank)'}"
                ET.SubElement(case, "failure", {"message": msg}).text = msg

    ET.indent(root)  # Indented, so the file is readable if someone opens the artifact
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def write_github_summary(results: list[FileResult], total: int, failed: int) -> None:
    """Write a Markdown summary to the GitHub Actions run page, if running in Actions.

    This puts failures on the run page itself, so nobody has to search the logs.
    """
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    lines = [f"## Semantic model tests: {total - failed}/{total} passed", ""]
    problems = [(fr.file, "FILE ERROR", "", fr.error) for fr in results if fr.error]
    problems += [(fr.file, t.name, t.expected, t.actual or "(blank)")
                 for fr in results for t in fr.failures]
    if problems:
        lines += ["| File | Test | Expected | Actual |", "|---|---|---|---|"]
        # Pipes in values would break the Markdown table, so replace them
        lines += [f"| {' | '.join(str(c).replace('|', '/') for c in p)} |" for p in problems[:MAX_SUMMARY_ROWS]]
        if len(problems) > MAX_SUMMARY_ROWS:
            lines.append(f"\n_...and {len(problems) - MAX_SUMMARY_ROWS} more. See the JUnit results file._")
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# =============================================================================
# Main
# =============================================================================
@dataclass
class Target:
    """One semantic model to test: its name for reporting, its ID (None if it
    couldn't be found), and its test files."""
    name: str
    dataset_id: str | None
    files: list[pathlib.Path]
    error: str | None = None   # Set when the model couldn't be found in the workspace


def collect_targets(client: PowerBIClient, args) -> list[Target]:
    """Work out which models to test and which files belong to each."""
    if args.dataset_id:
        # Single-model mode: one known dataset ID and one folder of tests
        files = sorted(pathlib.Path(args.tests).glob("*.dax"))
        return [Target(name="", dataset_id=args.dataset_id, files=files)]

    # Multi-model mode: every model folder in --models-dir, matched to a model by name
    models_dir = pathlib.Path(args.models_dir)
    if not models_dir.is_dir():
        log.error("--models-dir %s is not a folder", models_dir)
        sys.exit(2)

    datasets = client.list_datasets(args.workspace_id)
    targets = []
    for folder in model_folders(models_dir):
        files = test_files(folder)
        if not files:
            # e.g. a model that only has baseline configs so far: nothing to run yet
            log.warning("%s: no *.dax test files, skipping", folder.name)
            continue
        if folder.name in datasets:
            targets.append(Target(name=folder.name, dataset_id=datasets[folder.name], files=files))
        else:
            # Reported as a failure, never skipped silently: a typo in a folder
            # name or a renamed model would otherwise mean tests quietly stop running
            targets.append(Target(name=folder.name, dataset_id=None, files=files,
                                  error=no_match_message(folder.name, datasets)))
    return targets


def log_file_result(fr: FileResult) -> None:
    if fr.error:
        # The file couldn't run at all: an error, counted as a failure
        log.error("%s: %s", fr.file, fr.error)
        return
    log.info("%s: %d/%d passed (%.1fs)", fr.file,
             len(fr.tests) - len(fr.failures), len(fr.tests), fr.duration)
    for t in fr.tests:
        if t.passed:
            log.debug("PASS  %s", t.name)   # Only shown with --verbose
        else:
            log.error("FAIL  %s: expected %s, got %s", t.name, t.expected, t.actual or "(blank)")


def main() -> None:
    parser = argparse.ArgumentParser(
        # The module docstring doubles as the --help text, so usage and exit codes
        # are documented in one place. RawDescriptionHelpFormatter keeps its line
        # breaks and indentation instead of re-wrapping it into one paragraph
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace-id", required=True, help="GUID of the Fabric workspace that holds the model(s)")
    # Exactly one of the two modes must be chosen
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--models-dir",
                      help="Folder with one subfolder per semantic model, named exactly like the model. "
                           "Every model folder is tested against the model of the same name")
    mode.add_argument("--dataset-id", help="GUID of a single semantic model (use with --tests)")
    parser.add_argument("--tests", default="tests",
                        help="With --dataset-id: folder of *.dax test files (default: tests)")
    parser.add_argument("--junit", help="Optional path for the JUnit XML output")
    parser.add_argument("--fail-on-error", action=argparse.BooleanOptionalAction, default=True,
                        help="Exit 1 on failures (default). Use --no-fail-on-error to report results "
                             "without blocking the pipeline, e.g. in environments with live data")
    parser.add_argument("--verbose", action="store_true", help="Also list every passing test")
    args = parser.parse_args()
    setup_logging(verbose=args.verbose)

    try:
        client = PowerBIClient()
        targets = collect_targets(client, args)
    except ConfigError as exc:
        log.error(str(exc))
        sys.exit(2)
    except QueryError as exc:
        # Couldn't even list the workspace's models (e.g. permissions): a setup problem
        log.error(str(exc))
        sys.exit(2)

    if not any(t.files for t in targets):
        log.error("No *.dax test files found")
        sys.exit(2)

    results: list[FileResult] = []
    for target in targets:
        if target.name:
            log.info("=== %s", target.name)
        if target.error:
            fr = FileResult(file=f"{target.name} (model not found)", error=target.error)
            results.append(fr)
            log_file_result(fr)
            continue
        for path in target.files:
            label = f"{target.name}/{path.name}" if target.name else path.name
            log.info("Running %s ...", label)
            fr = run_file(client, args.workspace_id, target.dataset_id, path, label)
            results.append(fr)
            log_file_result(fr)

    # A file error counts as one failed test, so errors can't hide in the totals
    total = sum(1 if r.error else len(r.tests) for r in results)
    failed = sum(1 if r.error else len(r.failures) for r in results)
    model_count = sum(1 for t in targets if t.name)

    if args.junit:
        write_junit(results, args.junit)
    write_github_summary(results, total, failed)

    # The final summary is an error when anything failed, so it stands out in the log
    summary_level = logging.ERROR if failed else logging.INFO
    scope = f"{len(results)} file(s)" + (f" across {model_count} model(s)" if model_count else "")
    log.log(summary_level, "%d/%d tests passed in %s.", total - failed, total, scope)
    if failed and args.fail_on_error:
        sys.exit(1)
    if failed:
        log.warning("Failures found, but --no-fail-on-error is set: not failing the pipeline.")


if __name__ == "__main__":
    main()
