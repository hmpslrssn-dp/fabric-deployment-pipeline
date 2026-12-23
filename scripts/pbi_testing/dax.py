"""Helpers for safely building DAX query text in Python.

Any value inserted into DAX (a site name, a measure name) must be escaped,
or a name containing a quote or bracket would break the query, or worse,
silently change what it does. Doing that in one place means every script
escapes the same way.
"""


def dax_string(value: str) -> str:
    """Quote a value as a DAX string literal.

    DAX escapes a double quote inside a string by doubling it:
    O"Brien  ->  "O""Brien"
    """
    return '"' + str(value).replace('"', '""') + '"'


def dax_measure_ref(name: str) -> str:
    """Build a DAX measure reference, e.g. SPEFR -> [SPEFR].

    A closing bracket inside the name is escaped by doubling it:
    Rate [x] -> [Rate [x]]]
    """
    return "[" + str(name).replace("]", "]]") + "]"


def dax_column_ref(table: str, column: str) -> str:
    """Build a fully qualified column reference, e.g. 'Date'[YearMonth].

    The table name is always quoted. That's required for names with spaces and
    harmless otherwise. A single quote in a table name is escaped by doubling it.
    """
    return "'" + str(table).replace("'", "''") + "'" + dax_measure_ref(column)
