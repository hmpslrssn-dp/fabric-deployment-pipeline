"""Shared code for the semantic model testing scripts in this folder
(generate_measure_baseline.py and run_tests.py).

A folder containing an __init__.py file is a Python "package": its .py files
can be imported by other scripts, e.g.

    from pbi_testing.client import PowerBIClient

The scripts that use this package live in the parent folder (scripts/).
Python always adds the folder of the script being run to its import search
path, so running "python scripts/run_tests.py" from anywhere finds this
package automatically. No installation step is needed.

Only genuinely shared infrastructure belongs here: authentication, calling
the Power BI API, and DAX text helpers. Logic specific to one script (e.g.
rendering the baseline test file or writing JUnit XML) stays in that script.
"""
