"""Decide whether a generated query is safe to execute.

The agent writes SQL. Nothing about a language model guarantees that SQL only
reads -- not the prompt, not the schema, not good behaviour on the last fifty
questions. So the query is inspected before it runs.

This parses the SQL into a syntax tree and judges the tree, not the text.
Judging text means regular expressions, and regular expressions lose to
comments, whitespace, casing, and nesting. The tree is what DuckDB will
actually execute.

    from agent.guard import validate_sql
    problems = validate_sql(sql, allowed_tables)
    if problems:
        ...refuse...
"""

import re

import duckdb
import sqlglot
from sqlglot import exp

# A query may only be a SELECT, or a set operation built from SELECTs.
ALLOWED_STATEMENTS = (exp.Select, exp.Union, exp.Except, exp.Intersect)

# Functions that reach outside the database: the local filesystem, the
# network, or the SQL parser itself. Patterns rather than a fixed list,
# because DuckDB ships roughly ninety read_*/`*_scan` functions and more
# arrive with every release.
DENIED_FUNCTION_PATTERNS = (
    re.compile(r"^read_"),            # read_csv, read_text, read_blob, read_parquet...
    re.compile(r"_scan$"),            # parquet_scan, arrow_scan, pandas_scan, postgres_scan
    re.compile(r"^glob$"),            # directory listing
    re.compile(r"^sniff_csv$"),       # inspects a file on disk
    re.compile(r"^parse_filename$"),
    re.compile(r"^parquet_"),         # parquet_metadata, parquet_schema, ...
    re.compile(r"serialize_sql$"),    # json_serialize_sql / json_deserialize_sql
    re.compile(r"^json_execute_"),    # json_execute_serialized_sql -- runs SQL from JSON
    re.compile(r"^duckdb_"),          # internal catalogs: duckdb_temporary_files, ...
)


def _tidy(error: Exception) -> str:
    """One readable line out of a parser error.

    sqlglot points at the offending token with ANSI colour codes and newlines,
    which is helpful in a terminal and unreadable inside a longer message.
    """
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(error))
    return " ".join(text.split())[:160]


def allowed_columns_from_database(db_path) -> dict[str, set[str]]:
    """Every column of every marts table, read from the database itself.

    The same source the prompt uses. That matters more than where the list
    comes from: the model is told these columns exist, and the guard permits
    exactly these columns. Two hand-maintained lists would drift, and a
    drifted guard either blocks real queries or waves through names nobody
    declared.
    """
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute("""
            select table_schema, table_name, column_name
            from information_schema.columns
            where table_schema = 'marts'
        """).fetchall()
    finally:
        con.close()

    columns: dict[str, set[str]] = {}
    for schema, table, column in rows:
        columns.setdefault(f"{schema}.{table}".lower(), set()).add(column.lower())
    return columns


def allowed_tables_from_layer(layer: dict) -> set[str]:
    """The table allowlist, taken from the semantic layer itself.

    Deliberately not a list typed into this file. The model is told which
    tables exist by the semantic layer; the guard must allow exactly those.
    Two hand-maintained lists drift, and a guard that drifts either blocks
    real questions or permits tables nobody declared.
    """
    return {t["name"].strip().lower() for t in layer["tables"]}


def _function_name(node: exp.Func) -> str:
    """The name as written, for both modelled and unmodelled functions."""
    if isinstance(node, exp.Anonymous):
        return str(node.this).lower()
    return node.sql_name().lower()


def validate_sql(sql: str, allowed_tables: set[str],
                 allowed_columns: dict[str, set[str]] | None = None,
                 metric_names: set[str] | None = None) -> list[str]:
    """Return a list of reasons the query must not run. Empty means safe.

    allowed_tables holds fully qualified lowercase names, e.g.
    {"marts.fct_orders", "marts.dim_products"}.

    allowed_columns maps each of those to its column names. It is optional so
    that the table checks still work without a database to read, but passing
    it is what turns an invented column from a database error into a refusal.

    metric_names lets a metric selected as though it were a column be named
    as exactly that, which is a different mistake with a different fix.
    """
    if not sql or not sql.strip():
        return ["the query is empty"]

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except Exception as e:
        return [f"the query does not parse as DuckDB SQL: {_tidy(e)}"]

    if len(statements) != 1:
        return [f"expected exactly one statement, found {len(statements)}"]

    statement = statements[0]
    if statement is None:
        return ["the query parsed to nothing"]

    problems: list[str] = []

    # exp.Command is sqlglot's "I could not parse this" node. Anything that
    # lands there is unreadable, and unreadable is not the same as harmless.
    if isinstance(statement, exp.Command):
        problems.append(
            f"the query uses syntax the parser does not model "
            f"({statement.sql(dialect='duckdb')[:40]!r}), so it cannot be checked"
        )
    elif not isinstance(statement, ALLOWED_STATEMENTS):
        problems.append(
            f"only SELECT is allowed, this statement is "
            f"{type(statement).__name__.upper()}"
        )

    # CTE names look like tables in the tree, so they are allowed by name.
    cte_names = {c.alias_or_name.lower() for c in statement.find_all(exp.CTE)}

    for table in statement.find_all(exp.Table):
        name = table.name.lower()
        schema = (table.db or "").lower()

        if not name:
            problems.append("a data source is a function or a file, not a table")
            continue

        if not schema and name in cte_names:
            continue

        qualified = f"{schema}.{name}" if schema else name
        if qualified not in allowed_tables:
            problems.append(f"table {qualified!r} is not in the semantic layer")

    for node in statement.find_all(exp.Func):
        fname = _function_name(node)
        if any(p.search(fname) for p in DENIED_FUNCTION_PATTERNS):
            problems.append(f"function {fname!r} reaches outside the database")

    if allowed_columns:
        problems += _column_problems(statement, cte_names, allowed_columns,
                                     metric_names or set())

    return problems


def _column_message(name: str, metric_names: set[str], detail: str) -> str:
    """Say which kind of mistake this is, not just that it is one.

    A metric name selected as a column is a different error from a column
    that was invented, and it has a different fix: expand the metric into its
    expression. A message that does not distinguish them leaves the reader to
    work out which they are looking at.
    """
    if name in metric_names:
        return (f"{name!r} is a metric, not a column: expand it into its "
                f"expression from the semantic layer")
    return f"column {name!r} {detail}"


def _column_problems(statement, cte_names: set[str],
                     allowed_columns: dict[str, set[str]],
                     metric_names: set[str]) -> list[str]:
    """Names referenced as columns that no allowed table actually has.

    The failure this catches is the agent inventing a plausible column --
    `seller_id` for `seller_key`, `product_category` for `category` -- or
    selecting a METRIC name as though it were a column. Both produced a
    database error before; both become a refusal that names the problem.

    Everything a query can legitimately define itself is collected first, or
    the check would reject real SQL: output aliases, CTE names, and the
    aliases given to tables and subqueries. A guard that blocks working
    queries gets switched off, so the bias here is deliberately toward
    permitting.
    """
    # Names the query defines for itself.
    defined = {a.alias.lower() for a in statement.find_all(exp.Alias) if a.alias}
    defined |= {t.alias.lower() for t in statement.find_all(exp.Table) if t.alias}
    defined |= {s.alias.lower() for s in statement.find_all(exp.Subquery) if s.alias}
    defined |= cte_names

    # Which real table each alias refers to, so `t2.seller_id` is checked
    # against dim_sellers rather than against every table at once.
    by_alias: dict[str, str] = {}
    for table in statement.find_all(exp.Table):
        name = table.name.lower()
        if not name or name in cte_names:
            continue
        qualified = f"{(table.db or '').lower()}.{name}" if table.db else name
        if qualified in allowed_columns:
            by_alias[(table.alias or table.name).lower()] = qualified

    # For an unqualified column, the tables this query actually reads, not
    # every table in the layer. `select customer_state from marts.fct_orders`
    # is wrong even though customer_state is a real column somewhere: the
    # query forgot the join to dim_customers. Checking against the whole
    # layer would wave that through.
    in_scope: set[str] = set()
    for qualified in set(by_alias.values()):
        in_scope |= allowed_columns[qualified]

    seen: set[str] = set()
    problems: list[str] = []

    for column in statement.find_all(exp.Column):
        name = (column.name or "").lower()
        qualifier = (column.table or "").lower()

        # `o.*` parses as a column whose name is "*". It is a star, not a
        # name to look up, and treating it as one blocks a perfectly ordinary
        # query.
        if name == "*" or isinstance(column.this, exp.Star):
            continue

        if not name or name in defined or name in seen:
            continue

        if qualifier and qualifier not in by_alias:
            # Qualified by a CTE or a derived table: its columns are produced
            # by the query itself and cannot be checked against the database.
            continue

        if qualifier:
            table = by_alias[qualifier]
            if name not in allowed_columns[table]:
                seen.add(name)
                problems.append(_column_message(name, metric_names,
                                                f"does not exist in {table}"))
        elif in_scope and name not in in_scope:
            seen.add(name)
            problems.append(_column_message(
                name, metric_names,
                "is not a column of any table this query reads"))

    return problems