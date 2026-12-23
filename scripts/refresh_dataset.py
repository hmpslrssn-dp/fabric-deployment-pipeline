"""Refreshes a semantic model and waits until the refresh has finished.

Used by the run-tests workflow before running tests: fabric-cicd deploys the
model DEFINITION but doesn't load data, so without a refresh the tests would
run against stale (or empty) data.

Usage:
  Every model with a folder in the tests directory (same layout as run_tests.py):
    python scripts/refresh_dataset.py --workspace-id <guid> --models-dir tests/
  A single model:
    python scripts/refresh_dataset.py --workspace-id <guid> --dataset-id <guid> [--timeout 3600]

Exit codes: 0 refreshed, 1 refresh failed or timed out, 2 setup problem.
"""

import argparse
import logging
import pathlib
import sys

from pbi_testing.client import ConfigError, PowerBIClient, QueryError, no_match_message
from pbi_testing.log import setup_logging
from pbi_testing.models import model_folders, test_files

log = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(
        # The module docstring doubles as the --help text, so usage and exit codes
        # are documented in one place. RawDescriptionHelpFormatter keeps its line
        # breaks and indentation instead of re-wrapping it into one paragraph
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace-id", required=True, help="GUID of the Fabric workspace that holds the model(s)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--models-dir",
                      help="Tests folder with one subfolder per model (as for run_tests.py): "
                           "refreshes every model that has test files there")
    mode.add_argument("--dataset-id", help="GUID of a single semantic model to refresh")
    parser.add_argument("--timeout", type=int, default=3600,
                        help="Seconds to wait for EACH refresh before giving up (default: 3600)")
    parser.add_argument("--verbose", action="store_true", help="Show debug-level detail")
    args = parser.parse_args()
    setup_logging(verbose=args.verbose)

    try:
        client = PowerBIClient()
        if args.dataset_id:
            targets = [(args.dataset_id, args.dataset_id)]
        else:
            # Same name-based lookup as run_tests.py, so exactly the models that
            # are about to be tested get refreshed
            datasets = client.list_datasets(args.workspace_id)
            targets = []
            for folder in model_folders(pathlib.Path(args.models_dir)):
                if not test_files(folder):
                    continue   # Same rule as run_tests.py: no test files, nothing to refresh for
                if folder.name not in datasets:
                    raise QueryError(no_match_message(folder.name, datasets))
                targets.append((folder.name, datasets[folder.name]))
    except ConfigError as exc:
        log.error(str(exc))
        sys.exit(2)
    except QueryError as exc:
        log.error(str(exc))
        sys.exit(2)

    # One at a time: parallel refreshes would compete for the same capacity,
    # and the logs stay readable
    failed = []
    for name, dataset_id in targets:
        log.info("Refreshing %s ...", name)
        try:
            client.refresh_dataset(args.workspace_id, dataset_id, timeout_seconds=args.timeout)
        except QueryError as exc:
            log.error("%s: %s", name, exc)
            failed.append(name)

    if failed:
        log.error("Refresh failed for: %s", ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
