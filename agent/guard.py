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


def table_keys_from_database(db_path) -> dict[str, set[str]]:
    """For each marts table, the columns that uniquely identify a row.

    This is how the guard learns each table's grain without being told. A
    column is a key of its table when it has as many distinct values as the
    table has rows: `order_key` is a key of fct_orders and is not a key of
    fct_order_items, which is exactly what makes joining them fan out.

    Only columns named `*_key` are tested, which is this warehouse's
    convention for identifiers, and testing every column would mean a query
    per column for no gain.

    Read from the database rather than declared anywhere, for the reason the
    column list is: a declaration is a second copy of the truth, and the copy
    drifts. It also means the semantic layer is not touched, and the semantic
    layer is prompt text: editing it would invalidate every measured number
    in the project.
    """
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute("""
            select table_name, column_name
            from information_schema.columns
            where table_schema = 'marts' and column_name like '%\\_key' escape '\\'
            order by table_name, column_name
        """).fetchall()

        keys: dict[str, set[str]] = {}
        for table, column in rows:
            qualified = f"marts.{table}".lower()
            keys.setdefault(qualified, set())
            total, distinct = con.execute(
                f'select count(*), count(distinct "{column}") from marts."{table}"'
            ).fetchone()
            if total and total == distinct:
                keys[qualified].add(column.lower())
    finally:
        con.close()
    return keys


def validate_sql(sql: str, allowed_tables: set[str],
                 allowed_columns: dict[str, set[str]] | None = None,
                 metric_names: set[str] | None = None,
                 table_keys: dict[str, set[str]] | None = None,
                 layer: dict | None = None,
                 metrics_used=None) -> list[str]:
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

    if allowed_columns and table_keys:
        problems += _fanout_problems(
            statement, cte_names, allowed_columns, table_keys,
            counted_tables_from_claims(metrics_used, layer or {}))

    # metric_claim_notes is deliberately NOT called here: nothing it
    # returns blocks any more, so calling it from the block path would be dead
    # code pretending to be a rule. eval/check_on_record.py calls it directly
    # and reports what it finds. The claim is still used above, by
    # counted_tables_from_claims, which does block and has no false positives
    # on the recorded answers.

    return problems


def metric_claim_notes(sql: str, metrics_used, layer: dict,
                       allowed_columns: dict[str, set[str]]
                       ) -> tuple[list[str], list[str]]:
    """Does the SQL compute the metrics the agent says it computed?

    The agent reports `metrics_used` alongside its SQL. Session 17 found a
    query asked for average order value that returned

        round(avg(item_price), 2) AS average_order_value_by_category

    from fct_order_items alone. Every other rule passes it: one grain, real
    columns, real tables, nothing duplicated. It is simply a different measure
    wearing the name of the one that was asked for, and the number it produces
    is plausible, which is what makes it worse than an error.

    So the claim itself is checked. Two signals, deliberately separated by how
    confident each one is:

    NOTHING HERE BLOCKS ANY MORE, and that is a finding rather than a
    retreat. Session 18 made a substantive mismatch a blocking error on the
    strength of one real catch. Session 19 ran it over the 208 recorded
    answers that are known to be correct and it refused one of them:

        prefix / Q025 / value_mismatch  claims freight_cost, computes
                                        item-level freight -> WRONG answer
        3.5    / Q025 / match           claims freight_cost, computes
                                        item-level freight -> RIGHT answer

    The same claim, the same shape of SQL, the same rule message, and one of
    the answers is right. No SQL-level signal separates them, so there is no
    narrower blocking version to retreat to. On real data the rule is right
    half the time, which is not a guard, and `metrics_used` turns out to be
    metadata the agent is casual about rather than a promise it keeps.

    So the mismatch is reported and never enforced. The signal is real and it
    found a genuine silent error; it is not reliable enough to refuse an
    answer over. Everything below returns warnings. `average_order_value` is `round(avg(order_value), 2)`
    on marts.fct_orders, so a query claiming it that mentions neither
    `order_value` nor `fct_orders` is not computing it, whatever it says.
    Either signal alone is enough to pass, because a metric can legitimately be
    rebuilt from its parts: an average order value assembled from item rows
    still touches fct_orders, and `customer_count` is `count(*)` and has no
    columns to find, so only its table can be looked for.

    WARNINGS, which do not block. Each metric declares its filters, and
    `revenue` carries `is_delivered`: revenue over all orders is a different
    number from revenue over delivered ones. But a query can apply the same
    filter by another route, `status = 'delivered'` rather than `is_delivered`,
    and blocking that would be refusing a correct query. So a missing filter is
    reported and not enforced, until there is enough recorded data to know how
    often it is wrong. A rule with a plausible false positive is a rule that
    gets switched off.
    """
    # (claims the SQL does not support, declared filters the SQL omits). Two
    # lists because they answer two different questions, and the name no
    # longer says "problems" because nothing here stops a query.
    claim_notes: list[str] = []
    filter_notes: list[str] = []
    if not metrics_used:
        return claim_notes, filter_notes

    by_name = {m["name"].lower(): m for m in layer.get("metrics", [])}

    try:
        statement = sqlglot.parse_one(sql, read="duckdb")
    except Exception:                                        # noqa: BLE001
        return claim_notes, filter_notes   # unparseable is already a problem

    mentioned = {(c.name or "").lower() for c in statement.find_all(exp.Column)}
    tables = set()
    for table in statement.find_all(exp.Table):
        name = table.name.lower()
        tables.add(name)
        if table.db:
            tables.add(f"{table.db.lower()}.{name}")

    for claimed in metrics_used:
        name = (claimed or "").strip().lower()
        if not name:
            continue
        metric = by_name.get(name)
        if metric is None:
            # A name the layer does not define started out as a block, and the
            # first run over the recorded answers refused a correct one for it:
            # an answer that scored `match` while reporting `item_price`, which
            # is a column and not a metric. The number was right and the label
            # was sloppy. Refusing a correct answer over its metadata is not
            # what "rather say I don't know than hand you a wrong number" means,
            # so this reports and does not block. A substantive mismatch, below,
            # means the computation is wrong and still does.
            claim_notes.append(
                f"the answer claims metric {name!r}, which the semantic layer "
                f"does not define")
            continue

        expression = str(metric.get("expression") or "")
        try:
            columns = {(c.name or "").lower()
                       for c in sqlglot.parse_one(expression, read="duckdb")
                                       .find_all(exp.Column)}
        except Exception:                                    # noqa: BLE001
            columns = set()
        columns.discard("*")

        table = str(metric.get("table") or "").lower()
        if table and table not in tables and table.split(".")[-1] not in tables:
            if not (columns & mentioned):
                where = f" ({expression})" if expression else ""
                claim_notes.append(
                    f"the answer claims metric {name!r}{where} but reads "
                    f"neither {table} nor any column of it: it is computing "
                    f"something else")
                continue

        for declared in metric.get("filters") or []:
            try:
                filter_columns = {
                    (c.name or "").lower()
                    for c in sqlglot.parse_one(str(declared), read="duckdb")
                                    .find_all(exp.Column)}
            except Exception:                                # noqa: BLE001
                filter_columns = {str(declared).split()[0].lower()}
            filter_columns.discard("*")
            if filter_columns and not (filter_columns & mentioned):
                filter_notes.append(
                    f"metric {name!r} declares the filter {declared!r} and the "
                    f"query does not mention "
                    f"{', '.join(sorted(filter_columns))}")

    return claim_notes, filter_notes


def _alias_map(tables, cte_names: set[str],
               allowed_columns: dict[str, set[str]]) -> dict[str, str]:
    """alias -> the qualified real table it stands for.

    Shared by the column check and the fan-out check, which both need to
    answer "which table does `o` mean" and had no business answering it two
    different ways.
    """
    by_alias: dict[str, str] = {}
    for table in tables:
        name = table.name.lower()
        if not name or name in cte_names:
            continue
        qualified = f"{(table.db or '').lower()}.{name}" if table.db else name
        if qualified in allowed_columns:
            by_alias[(table.alias or table.name).lower()] = qualified
    return by_alias


# Aggregates that a duplicated row does not change. max of the same value
# repeated eleven times is still that value, so these are safe across a
# fan-out while sum, avg and a plain count are not.
IDEMPOTENT_AGGREGATES = {"MIN", "MAX", "ANY_VALUE", "ARBITRARY", "BOOL_OR",
                         "BOOL_AND", "EVERY"}


def counted_tables_from_claims(metrics_used, layer: dict) -> set[str]:
    """Tables whose rows the answer claims to be counting.

    Session 16 exempted a bare `count(*)` from the fan-out rule, and wrote
    down why: `count(*)` over an orders-to-items join is how you correctly
    count line items, and it is also how you wrongly count orders, and nothing
    in the SQL says which was meant. Session 17 then found the wrong one in
    the wild, a late delivery rate built from `count(*) filter (where is_late)
    / count(*)` over that join, which is item-weighted and presented as an
    order rate.

    The claim is what says which was meant. `order_count` is `count(*)` on
    marts.fct_orders and `items_sold` is `count(*)` on marts.fct_order_items:
    the same SQL, counting different things, and the answer names which one it
    believes it computed. So the exemption is not removed, it is narrowed to
    the case where nothing disambiguates it.

    One consequence worth stating: this needs a metric claim, so it can only
    fire in the semantic-layer condition. Under bare schema there are no
    metrics to claim and the ambiguity is irreducible. The layer does not only
    make answers better, it makes a class of error detectable that is
    otherwise invisible.
    """
    tables: set[str] = set()
    if not metrics_used:
        return tables
    by_name = {m["name"].lower(): m for m in layer.get("metrics", [])}
    for claimed in metrics_used:
        metric = by_name.get((claimed or "").strip().lower())
        if not metric:
            continue
        expression = str(metric.get("expression") or "")
        try:
            parsed = sqlglot.parse_one(expression, read="duckdb")
        except Exception:                                    # noqa: BLE001
            continue
        bare = [c for c in parsed.find_all(exp.Count)
                if c.this is None or isinstance(c.this, exp.Star)]
        if bare and metric.get("table"):
            tables.add(str(metric["table"]).lower())
    return tables


def _fanout_problems(statement, cte_names: set[str],
                     allowed_columns: dict[str, set[str]],
                     table_keys: dict[str, set[str]],
                     counted_tables: set[str] | None = None) -> list[str]:
    """Aggregates computed over rows a join has duplicated.

    Joining fct_orders to fct_order_items on order_key multiplies each order
    row by its item count: 14.2% more rows, and 28.2% more money, because the
    expensive orders are the ones with the most items. Summing or averaging
    an order-level column after that join is the project's own headline
    failure, and the taxonomy has been naming it after the fact. Here it is
    refused before it runs.

    The rule has three parts. A join fans a table out when the joined column
    is a key of that table and is not a key of the other side, which is read
    from the database by table_keys_from_database. An aggregate is at risk
    when it is additive: sum, avg and a plain count change under duplication,
    while min and max do not, and `count(distinct ...)` is the standard way
    to undo the damage, so none of those is flagged. And both tests are
    applied per query scope, never across the whole statement, because two
    subqueries can each use the alias `o` and neither should answer for the
    other.
    """
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()

    for select in statement.find_all(exp.Select):
        def own(node_type, scope=select):
            return [n for n in scope.walk(
                        prune=lambda n: isinstance(n, exp.Select) and n is not scope)
                    if isinstance(n, node_type)]

        by_alias = _alias_map(own(exp.Table), cte_names, allowed_columns)
        if len(set(by_alias.values())) < 2:
            continue

        def table_of(column):
            """The real table a column belongs to, or None if unresolvable."""
            qualifier = (column.table or "").lower()
            if qualifier:
                return by_alias.get(qualifier)
            name = (column.name or "").lower()
            holders = [t for t in set(by_alias.values())
                       if name in allowed_columns.get(t, set())]
            return holders[0] if len(holders) == 1 else None

        # The column pairs this scope joins on. Three ways to write a join,
        # and the fan-out is the same in all three, so all three are read.
        pairs: list[tuple[str, str, str, str]] = []

        for equality in own(exp.EQ):
            left, right = equality.this, equality.expression
            if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                continue
            a, b = table_of(left), table_of(right)
            if a and b and a != b:
                pairs.append((a, (left.name or "").lower(),
                              b, (right.name or "").lower()))

        for join in own(exp.Join):
            joined = _alias_map([join.this], cte_names, allowed_columns) \
                if isinstance(join.this, exp.Table) else {}
            if not joined:
                continue
            table = next(iter(joined.values()))
            others = set(by_alias.values()) - {table}

            # `join ... using (order_key)`: the shared column is named on the
            # join itself, not written as an equality anywhere.
            shared = {i.name.lower() for i in (join.args.get("using") or [])}
            # `natural join`: nothing is named, and the shared columns are
            # whatever the two tables have in common.
            if (join.args.get("method") or "").upper() == "NATURAL":
                for other in others:
                    shared |= (allowed_columns.get(table, set())
                               & allowed_columns.get(other, set()))

            for column in shared:
                for other in others:
                    if column in allowed_columns.get(other, set()):
                        pairs.append((table, column, other, column))

        # A table is fanned out when the joined column identifies its rows
        # and does not identify the other side's.
        fanned: dict[str, str] = {}
        for a, a_col, b, b_col in pairs:
            for (this, this_col), (other, other_col) in (
                    ((a, a_col), (b, b_col)), ((b, b_col), (a, a_col))):
                if this_col in table_keys.get(this, set()) \
                        and other_col not in table_keys.get(other, set()):
                    fanned[this] = other

        if not fanned:
            continue

        # A bare count(*) over a fanned-out table, in an answer that claims to
        # be counting that table's rows. The claim is the only thing that can
        # tell this apart from a correct count of the finer table, so without
        # one the exemption stands.
        for fanned_table in sorted(set(fanned) & set(counted_tables or ())):
            keys_of = table_keys.get(fanned_table, set())
            deduplicated = any(
                isinstance(a, exp.Distinct)
                and any((c.name or "").lower() in keys_of
                        for c in a.find_all(exp.Column))
                for count in own(exp.Count)
                for a in count.args.values())
            if deduplicated:
                continue          # the query shows it knows how to dedupe
            bare_counts = [c for c in own(exp.Count)
                           if c.this is None or isinstance(c.this, exp.Star)]
            if not bare_counts:
                continue
            key = (fanned_table, "count(*)")
            if key in seen:
                continue
            seen.add(key)
            problems.append(
                f"count(*) counts rows of the join to {fanned[fanned_table]}, "
                f"not rows of {fanned_table}, and the answer claims a metric "
                f"that counts {fanned_table}: count distinct its key, or "
                f"aggregate at that grain first")

        for aggregate in own(exp.AggFunc):
            name = aggregate.sql_name().upper()
            if name in IDEMPOTENT_AGGREGATES:
                continue
            # count(distinct order_key) is the fix for this problem, not an
            # instance of it.
            if any(isinstance(a, exp.Distinct) for a in aggregate.args.values()):
                continue

            for column in aggregate.find_all(exp.Column):
                if (column.name or "") == "*" or isinstance(column.this, exp.Star):
                    continue
                table = table_of(column)
                if table not in fanned:
                    continue
                key = (table, (column.name or "").lower())
                if key in seen:
                    continue
                seen.add(key)
                problems.append(
                    f"{name.lower()} of {column.name!r} from {table} is computed "
                    f"over rows that the join to {fanned[table]} multiplies: "
                    f"aggregate each table at its own grain, or count distinct "
                    f"the key")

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
    by_alias = _alias_map(statement.find_all(exp.Table), cte_names,
                          allowed_columns)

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