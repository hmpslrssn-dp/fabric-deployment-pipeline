"""One logging setup shared by every testing script, so they all report the
same way: the same "LEVEL message" format, the same --verbose behaviour,
and everything on ONE stream (stderr, Python logging's default).

WHY ONE STREAM?
Python buffers stdout but not stderr. When a script mixes print() (stdout)
with errors on stderr, a CI log can show the lines out of order. Sending
everything through logging to one stream keeps the order exactly as it
happened. Machine-readable results don't depend on stdout anyway: they go
to the JUnit XML file and the GitHub step summary.

HOW TO USE IT
  In a script:  setup_logging(verbose=args.verbose)   (once, at start of main)
  In a module:  log = logging.getLogger(__name__)     (then log.info(...) etc.)

Levels used:
  log.debug    detail only shown with --verbose (e.g. every skipped blank value)
  log.info     progress and results (e.g. "3/3 passed")
  log.warning  something odd but not fatal (e.g. a retry, a skipped row)
  log.error    something failed (a test, a file, a setup problem)
"""

import logging


def setup_logging(verbose: bool = False) -> None:
    """Configure logging for a script run. Call once, at the start of main()."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        # Level first, padded to a fixed width, so messages line up and
        # WARNING/ERROR lines stand out when scanning a CI log
        format="%(levelname)-7s %(message)s",
        # force=True replaces any logging setup a library may already have
        # done, so this format always wins
        force=True,
    )
