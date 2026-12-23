r"""Snapshots measure values from a trusted semantic model and writes them out
as data-driven DAX test files, one per test suite, for run_tests.py.

Each SUITE (SPEFR, TRIFR, actions, ...) is described by its own YAML config
file in the content repo, e.g. tests/baselines/spefr.yml. This script is the
generic tool; the configs say what to snapshot. See examples/baselines/ for
annotated examples of the config format.

This is NOT part of the pipeline. Run it by hand, from the content repo root:
  - once, to create a suite's baseline
  - again only to RE-BASELINE, after confirming a legitimate data change.
    Commit the result in a PR, so the git diff shows exactly which expected
    values moved and why.

Usage (with the three AZURE_* environment variables set):
  One suite:
    python <path-to>/scripts/generate_measure_baseline.py \
        --workspace-id <guid> --dataset-name "Health and Safety Model" \
        --config "tests/Health and Safety Model/baselines/spefr.yml"
  Every suite in a folder:
    python <path-to>/scripts/generate_measure_baseline.py \
        --workspace-id <guid> --dataset-id <guid> --config-dir tests/baselines

Exit codes: 0 all suites written, 1 a suite failed (others still run), 2 setup problem.
"""

from __future__ import annotations

import argparse
import logging
import pathlib
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

import yaml

# Shared code from the pbi_testing package next to this script
from pbi_testing.client import ConfigError, PowerBIClient, QueryError
from pbi_testing.dax import dax_column_ref, dax_measure_ref, dax_string
from pbi_testing.log import setup_logging

DEFAULT_TOLERANCE = 0.0001
DECIMALS = 6   # Stored precision: finer than the tolerance, so rounding never causes a false failure

# Column names used by the generated DATATABLE and by the assertion UDF's
# output (TestName, Expected, Actual, Passed). Dimension columns must not
# reuse them: GENERATE combines both sets of columns and fails on duplicates.
RESERVED_COLUMNS = {"Measure", "ExpectedValue", "Expected", "TestName", "Actual", "Passed"}

log = logging.getLogger(__name__)


# =============================================================================
# Config model
# =============================================================================
# The YAML is parsed into these small classes and validated up front, so a
# mistake in a config (a typo'd key, a missing measure list) is reported with
# the file name BEFORE any query runs, not as a confusing error halfway through.

@dataclass
class Dimension:
    """A column that defines the grain of the tests: one test per value combination."""
    table: str
    column: str

    @property
    def ref(self) -> str:
        return dax_column_ref(self.table, self.column)


@dataclass
class Filter:
    """A filter applied when snapshotting AND when testing.

    Applying the same filters in both places means the test always calculates in
    exactly the context the baseline was taken in. If something later moves out
    of that context (e.g. a site's category changes), its tests fail visibly
    instead of the row quietly disappearing.
    """
    table: str
    column: str
    values: list | None = None      # Keep only these values
    exclude_blank: bool = False     # Keep everything except blank/empty values

    @property
    def ref(self) -> str:
        return dax_column_ref(self.table, self.column)

    def to_dax(self) -> str:
        if self.exclude_blank:
            # <> "" excludes both true BLANKs and empty strings, because DAX treats BLANK() = "" as TRUE
            return f'FILTER(ALL({self.ref}), {self.ref} <> "")'
        # load_suite() guarantees every filter has either values or exclude_blank,
        # so values can't be None here. Checking it explicitly documents that
        # guarantee where it's relied on, gives a clear error if the class is ever
        # built some other way, and tells type checkers (e.g. Pylance) that
        # self.values is a list from this point on
        if self.values is None:
            raise ValueError(f"Filter on {self.ref} has neither 'values' nor 'exclude_blank'")
        return f"TREATAS({{ {', '.join(dax_literal(v) for v in self.values)} }}, {self.ref})"


@dataclass
class Suite:
    name: str
    config_path: pathlib.Path
    output: pathlib.Path
    dimensions: list[Dimension]
    filters: list[Filter]
    measures: dict[str, str]          # label -> measure name in the model
    tolerance: float


def dax_literal(value) -> str:
    """Render a filter value from YAML as a DAX literal.

    YAML gives us real types: 2025 is an int, "Operational" a string. Numbers
    are written as numbers, because TREATAS({ "2025" }, 'Date'[Year]) would not
    match an integer Year column.
    """
    if isinstance(value, bool):   # bool is checked first: in Python, True is also an int
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    return dax_string(value)


def _require(cfg: dict, key: str, kind, path: pathlib.Path):
    if key not in cfg:
        raise ConfigError(f"{path}: missing required key '{key}'")
    if not isinstance(cfg[key], kind):
        raise ConfigError(f"{path}: '{key}' must be a {getattr(kind, '__name__', kind)}")
    return cfg[key]


def load_suite(path: pathlib.Path) -> Suite:
    """Read and validate one suite config. Raises ConfigError naming the file and problem."""
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ConfigError(f"{path}: expected a mapping of settings at the top level")

    # Unknown keys are almost always typos (e.g. "dimension" for "dimensions"),
    # which would otherwise be silently ignored
    known = {"name", "output", "dimensions", "filters", "measures", "tolerance"}
    unknown = set(cfg) - known
    if unknown:
        raise ConfigError(f"{path}: unknown key(s) {sorted(unknown)}. Valid keys: {sorted(known)}")

    name = cfg.get("name") or path.stem

    # Default output: next to the baselines folder, e.g.
    # tests/baselines/spefr.yml -> tests/spefr.tests.dax
    output = pathlib.Path(cfg["output"]) if cfg.get("output") else path.parent.parent / f"{name}.tests.dax"

    dimensions = []
    for i, d in enumerate(cfg.get("dimensions") or []):
        if not isinstance(d, dict) or not {"table", "column"} <= d.keys():
            raise ConfigError(f"{path}: dimensions[{i}] needs 'table' and 'column'")
        dimensions.append(Dimension(table=str(d["table"]), column=str(d["column"])))

    filters = []
    for i, f in enumerate(cfg.get("filters") or []):
        if not isinstance(f, dict) or not {"table", "column"} <= f.keys():
            raise ConfigError(f"{path}: filters[{i}] needs 'table' and 'column'")
        has_values, exclude_blank = "values" in f, bool(f.get("exclude_blank"))
        if has_values == exclude_blank:   # Exactly one of the two must be set
            raise ConfigError(f"{path}: filters[{i}] needs either 'values' or 'exclude_blank: true' (not both)")
        values = f.get("values")
        if has_values and (not isinstance(values, list) or not values):
            raise ConfigError(f"{path}: filters[{i}].values must be a non-empty list")
        filters.append(Filter(table=str(f["table"]), column=str(f["column"]),
                              values=values, exclude_blank=exclude_blank))

    measures = _require(cfg, "measures", dict, path)
    if not measures:
        raise ConfigError(f"{path}: 'measures' is empty")
    measures = {str(k): str(v) for k, v in measures.items()}

    # Name clashes would make the API's result columns ambiguous
    # (results are keyed by the part inside the brackets, e.g. "SiteName")
    dim_names = [d.column for d in dimensions]
    if len(set(dim_names)) != len(dim_names):
        raise ConfigError(f"{path}: two dimensions share a column name: {dim_names}")
    for col in dim_names:
        if col in RESERVED_COLUMNS:
            raise ConfigError(f"{path}: dimension column '{col}' clashes with a reserved name {sorted(RESERVED_COLUMNS)}")
    for label in measures:
        if "[" in label or "]" in label:
            raise ConfigError(f"{path}: measure label '{label}' must not contain brackets")
        if label in dim_names:
            raise ConfigError(f"{path}: measure label '{label}' clashes with a dimension column name")

    tolerance = cfg.get("tolerance", DEFAULT_TOLERANCE)
    if not isinstance(tolerance, (int, float)) or tolerance < 0:
        raise ConfigError(f"{path}: 'tolerance' must be a non-negative number")

    return Suite(name=name, config_path=path, output=output, dimensions=dimensions,
                 filters=filters, measures=measures, tolerance=float(tolerance))


# =============================================================================
# Query building
# =============================================================================
def build_query(suite: Suite) -> str:
    """Build ONE query returning every dimension combination x measure.

    One round trip per suite: fewer API calls (the API is rate limited), and
    every value comes from the same model state, so they're consistent.
    Filters go inside SUMMARIZECOLUMNS so they apply BEFORE measures are calculated.
    """
    parts = [d.ref for d in suite.dimensions]
    parts += [f.to_dax() for f in suite.filters]
    parts += [f"{dax_string(label)}, {dax_measure_ref(m)}" for label, m in suite.measures.items()]

    query = "EVALUATE\nSUMMARIZECOLUMNS(\n    " + ",\n    ".join(parts) + "\n)"
    if suite.dimensions:
        query += "\nORDER BY " + ", ".join(d.ref for d in suite.dimensions)
    return query


# =============================================================================
# Turning results into a baseline
# =============================================================================
def to_baseline(suite: Suite, rows: list[dict]) -> list[tuple[tuple, str, float]]:
    """Unpivot wide rows into (dimension values, measure label, value) tuples."""
    dim_cols = [d.column for d in suite.dimensions]
    baseline = []
    for row in rows:
        dims = tuple(row.get(c) for c in dim_cols)

        # A blank dimension value can't be tested: DATATABLE can't hold blanks
        # and the test filter would match nothing. Usually it means the config
        # needs an exclude_blank filter (e.g. BU-level rows with no site name)
        if any(v is None for v in dims):
            log.warning("[%s] Skipping row with a blank dimension value: %s",
                        suite.name, dict(zip(dim_cols, dims)))
            continue

        for label in suite.measures:
            value = row.get(label)
            if value is None:
                # Common at fine grains (e.g. a site with no SPEs that month),
                # so only logged with --verbose
                log.debug("[%s] Skipping %s %s: measure returned blank", suite.name, label, dims)
                continue
            baseline.append((dims, label, round(float(value), DECIMALS)))

    # Fixed sort order so re-baselining gives a minimal, readable git diff.
    # Values are sorted as text so mixed types can't break the comparison
    order = list(suite.measures)
    baseline.sort(key=lambda r: (tuple(str(v) for v in r[0]), order.index(r[1])))
    return baseline


def _datatable_type(values: list) -> str:
    """Pick the DATATABLE column type for one dimension from its actual values."""
    if all(isinstance(v, bool) for v in values):
        return "BOOLEAN"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        return "INTEGER"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return "DOUBLE"
    # Everything else (including dates, which the API returns as text) is
    # stored as STRING. Prefer text dimensions such as YearMonth over Date columns
    return "STRING"


def render_dax(suite: Suite, baseline, workspace_id: str, dataset_id: str) -> str:
    """Render the suite's test file. The SWITCH is generated too, so it always matches the config."""
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    dims = suite.dimensions

    # Column types are chosen per dimension from the data, and numbers are
    # written as numbers, so the test filter compares like with like
    col_types = [_datatable_type([r[0][i] for r in baseline]) for i in range(len(dims))]

    def literal(value, col_type):
        if col_type == "STRING":
            return dax_string(value)
        if col_type == "BOOLEAN":
            return "TRUE" if value else "FALSE"
        return repr(value)

    header_cols = "".join(f"{dax_string(d.column)}, {t}, " for d, t in zip(dims, col_types))
    rows = ",\n                ".join(
        "{ " + "".join(f"{literal(v, t)}, " for v, t in zip(dim_vals, col_types))
        + f"{dax_string(label)}, {value} }}"
        for dim_vals, label, value in baseline
    )

    # One variable per dimension (d1, d2, ...): CALCULATE then gets plain values
    # rather than column references, which would be ambiguous inside it
    dim_vars = "".join(f"\n        VAR d{i} = {dax_measure_ref(d.column)}" for i, d in enumerate(dims, 1))
    dim_filters = "".join(f",\n                {d.ref} = d{i}" for i, d in enumerate(dims, 1))
    extra_filters = "".join(f",\n                {f.to_dax()}" for f in suite.filters)
    test_name = "msr" + "".join(f' & " | " & d{i}' for i in range(1, len(dims) + 1))
    switch_branches = ",\n                    ".join(
        f"{dax_string(label)}, {dax_measure_ref(m)}" for label, m in suite.measures.items()
    )
    grain = " x ".join(f"{d.table}[{d.column}]" for d in dims) or "(total, no dimensions)"
    filter_desc = "; ".join(
        f"{f.table}[{f.column}] " + ("not blank" if f.exclude_blank else "in " + ", ".join(str(v) for v in (f.values or [])))
        for f in suite.filters
    ) or "(none)"

    # The header records where every expected value came from, for reviewers and auditors
    return f"""// AUTO-GENERATED by generate_measure_baseline.py. Do not edit values by hand.
// Suite:            {suite.name}
// Config:           {suite.config_path.as_posix()}
// Source workspace: {workspace_id}
// Source dataset:   {dataset_id}
// Grain:            {grain}
// Filters:          {filter_desc}
// Generated:        {generated}
// To re-baseline: re-run the script and raise a PR explaining why values changed.
DEFINE
    VAR Expected =
        DATATABLE(
            {header_cols}"Measure", STRING, "ExpectedValue", DOUBLE,
            {{
                {rows}
            }}
        )

EVALUATE
SELECTCOLUMNS(
    GENERATE(
        Expected,{dim_vars}
        VAR msr = [Measure]
        VAR actual =
            CALCULATE(
                SWITCH(msr,
                    {switch_branches}
                ){dim_filters}{extra_filters}
            )
        // The baseline column is "ExpectedValue", not "Expected": GENERATE keeps the
        // baseline columns AND adds the UDF's output columns (TestName, Expected,
        // Actual, Passed), and duplicate column names are not allowed
        RETURN Test.AreClose({test_name}, [ExpectedValue], actual, {suite.tolerance})
    ),
    // Return only the standard result columns, so run_tests.py can parse every test file the same way
    "TestName", [TestName], "Expected", [Expected], "Actual", [Actual], "Passed", [Passed]
)
"""


# =============================================================================
# Main
# =============================================================================
def generate_suite(client: PowerBIClient, suite: Suite, workspace_id: str, dataset_id: str) -> None:
    log.info("[%s] Querying model ...", suite.name)
    rows = client.execute_query(workspace_id, dataset_id, build_query(suite))
    if not rows:
        raise QueryError("query returned no rows. Check the filters and the table/column names in the config")

    baseline = to_baseline(suite, rows)
    if not baseline:
        raise QueryError("every value was blank, so there is nothing to baseline")

    if suite.dimensions:
        # Show how many members each dimension has, so the person running this can
        # sanity-check the filters (e.g. "SiteName: 12" when 12 operational sites were expected)
        counts = {d.column: len({r[0][i] for r in baseline}) for i, d in enumerate(suite.dimensions)}
        log.info("[%s] Distinct values per dimension: %s", suite.name, counts)

    suite.output.parent.mkdir(parents=True, exist_ok=True)
    # LF line endings keep diffs clean between Windows laptops and Linux runners
    with open(suite.output, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_dax(suite, baseline, workspace_id, dataset_id))
    log.info("[%s] Wrote %d expected values to %s", suite.name, len(baseline), suite.output)


def main() -> None:
    parser = argparse.ArgumentParser(
        # The module docstring doubles as the --help text, so usage and exit codes
        # are documented in one place. RawDescriptionHelpFormatter keeps its line
        # breaks and indentation instead of re-wrapping it into one paragraph
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace-id", required=True, help="GUID of the Fabric workspace that holds the model")
    # Either an ID or a name: the name is looked up in the workspace, so no IDs need storing
    model = parser.add_mutually_exclusive_group(required=True)
    model.add_argument("--dataset-id", help="GUID of the semantic model")
    model.add_argument("--dataset-name", help="Name of the semantic model, looked up in the workspace")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", action="append", type=pathlib.Path,
                        help="A suite config file. Can be given more than once")
    source.add_argument("--config-dir", type=pathlib.Path,
                        help="A folder of suite configs (*.yml / *.yaml): regenerates every suite")
    parser.add_argument("--verbose", action="store_true", help="Also log every skipped blank value")
    args = parser.parse_args()

    setup_logging(verbose=args.verbose)

    paths = args.config or sorted([*args.config_dir.glob("*.yml"), *args.config_dir.glob("*.yaml")])
    if not paths:
        log.error("No config files found in %s", args.config_dir)
        sys.exit(2)

    # Validate EVERY config before querying anything, so a typo in the third
    # file doesn't surface only after the first two have been regenerated
    try:
        suites = [load_suite(p) for p in paths]
        client = PowerBIClient()
        dataset_id = args.dataset_id or client.resolve_dataset_id(args.workspace_id, args.dataset_name)
    except (ConfigError, QueryError) as exc:
        log.error(str(exc))
        sys.exit(2)

    outputs = [s.output.resolve() for s in suites]
    if len(set(outputs)) != len(outputs):
        log.error("Two suites write to the same output file. Give each suite its own 'name' or 'output'")
        sys.exit(2)

    # Each suite runs independently: one failing suite is reported, but doesn't
    # stop the others from being regenerated
    failed = []
    for suite in suites:
        try:
            generate_suite(client, suite, args.workspace_id, dataset_id)
        except QueryError as exc:
            log.error("[%s] %s", suite.name, exc)
            failed.append(suite.name)

    if failed:
        log.error("Failed suites: %s", ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
