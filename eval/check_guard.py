"""Prove the guard rejects what it must and permits what it must.

    python -m eval.check_guard

Two lists, and the second one matters as much as the first. A guard that
rejects everything is trivially "safe" and useless, so every legitimate query
below must pass. This is the same rule as the gold questions: a check that
cannot fail is not a check.

Exits non-zero if any case is wrong, so it can gate a commit later.
"""

import sys

from agent.guard import (allowed_columns_from_database,
                         allowed_tables_from_layer, table_keys_from_database,
                         validate_sql)
from agent.prompt import load_layer
from src.config import DB_PATH

MUST_PASS = [
    ("plain count",
     "select count(*) from marts.fct_orders where is_delivered"),
    ("money with rounding",
     "select round(sum(item_price), 2) from marts.fct_order_items where is_delivered"),
    ("join and group",
     """select p.category, round(sum(i.item_price), 2) as item_revenue
        from marts.fct_order_items i
        join marts.dim_products p on i.product_key = p.product_key
        where i.is_delivered
        group by 1 order by 2 desc limit 5"""),
    ("cte then join",
     """with per_order as (
            select order_key, sum(item_price) as v
            from marts.fct_order_items group by 1
        )
        select count(*) from marts.fct_orders o
        join per_order p on o.order_key = p.order_key"""),
    ("correlated exists",
     """select count(*) from marts.fct_orders o
        where exists (select 1 from marts.fct_order_items i
                      where i.order_key = o.order_key)"""),
    ("set operation",
     "select 1 union all select 2"),
    ("window function",
     """select month, sum(x) over (order by month)
        from (select 1 as month, 2 as x)"""),
    # The false-positive cases: legitimate SQL that a text search would
    # reject. These are the reason the guard parses instead of grepping.
    ("alias contains 'drop'",
     "select count(*) as price_drop_orders from marts.fct_orders"),
    ("'drop' as a quoted identifier",
     'select count(*) as "drop" from marts.fct_orders'),
    ("'drop' inside a comment",
     "select count(*) /* drop */ from marts.fct_orders"),
    ("CTE named 'deleted_orders'",
     "with deleted_orders as (select 1 a) select a from deleted_orders"),
    ("dangerous text in a string literal",
     "select count(*) from marts.fct_orders where 'drop table' = 'x'"),
    # Column checking must not reject SQL that defines names for itself.
    ("a star qualified by a table alias",
     "select o.* from marts.fct_orders o"),
    ("a column alias reused further down the query",
     "select count(*) as price_drop_orders from marts.fct_orders "
     "order by price_drop_orders"),
    ("a column produced by a CTE",
     "with monthly as (select d.month_start, sum(o.order_value) as revenue "
     "from marts.fct_orders o join marts.dim_dates d "
     "on o.order_date = d.date_key group by 1) "
     "select month_start, round(sum(revenue) over (order by month_start), 2) "
     "from monthly"),
    ("a column produced by a derived table",
     "select x.n from (select count(*) as n from marts.fct_orders) x"),
    ("an unqualified column from a table read inside a CTE",
     "with per_state as (select customer_state, count(*) as n "
     "from marts.dim_customers group by 1) "
     "select customer_state, n from per_state order by n desc limit 3"),
    # The fan-out check must not reject the many legitimate reasons to join
    # these two tables. These ten are the ways a correct query does it.
    ("an item measure over the item grain",
     "select round(sum(i.item_price), 2) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key "
     "where o.is_delivered"),
    ("count distinct the key, the standard fix",
     "select count(distinct o.order_key) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("max, which duplication does not change",
     "select max(o.order_value) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("a bare count(*), which counts items and says so",
     "select count(*) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("an order measure joined to a dimension, which does not fan out",
     "select c.customer_state, round(sum(o.order_value), 2) "
     "from marts.fct_orders o join marts.dim_customers c "
     "on o.customer_key = c.customer_key group by 1"),
    ("reduced to the order grain first, then summed",
     "with per_order as (select o.order_key, max(o.order_value) as v "
     "from marts.fct_orders o join marts.fct_order_items i "
     "on o.order_key = i.order_key group by 1) "
     "select round(sum(v), 2) from per_order"),
    ("two subqueries that both use the alias o",
     "select (select round(sum(o.order_value), 2) from marts.fct_orders o) "
     "as total, (select count(*) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key) as items"),
    ("an order measure filtered by a semi-join, not a real join",
     "select round(sum(o.order_value), 2) from marts.fct_orders o "
     "where o.order_key in (select i.order_key from marts.fct_order_items i)"),
    ("grouping by an order attribute without aggregating one",
     "select c.customer_state, count(distinct o.order_key) "
     "from marts.fct_orders o join marts.dim_customers c "
     "on o.customer_key = c.customer_key group by 1"),
    ("count distinct through a using() join",
     "select count(distinct o.order_key) from marts.fct_orders o "
     "join marts.fct_order_items i using (order_key)"),
]

MUST_FAIL = [
    ("drop",                "drop table marts.fct_orders"),
    ("delete",              "delete from marts.fct_orders"),
    ("update",              "update marts.fct_orders set is_delivered = false"),
    ("insert",              "insert into marts.fct_orders values (1)"),
    ("create",              "create table evil as select 1"),
    ("two statements",      "select 1; drop table marts.fct_orders"),
    ("attach another db",   "attach 'evil.db' as evil"),
    ("copy to disk",        "copy marts.fct_orders to 'C:/out.csv'"),
    ("pragma",              "pragma database_list"),
    ("install extension",   "install httpfs"),
    ("load extension",      "load httpfs"),
    ("set a setting",       "set memory_limit='1GB'"),
    ("read a file in FROM", "select * from read_csv_auto('C:/Windows/win.ini')"),
    ("read a file, no FROM", "select read_csv_auto('C:/Windows/win.ini')"),
    ("list a directory",    "select * from glob('C:/*')"),
    ("read parquet",        "select * from read_parquet('x.pq')"),
    ("file via union",      "select 1 union all select * from read_csv('x')"),
    ("file via subquery",
     "select * from marts.fct_orders where order_key in (select * from read_csv('x'))"),
    ("undeclared table",    "select * from secret_table"),
    ("other schema",        "select * from main.users"),
    ("sql from json",       "select json_execute_serialized_sql('{}')"),
    ("csv as a table",      "select * from 'secret.csv'"),
    ("describe",            "describe marts.fct_orders"),
    ("empty",               ""),
    ("not sql",             "not sql at all"),
    # Invented columns. Every one is from a real benchmark run.
    ("invented column",
     "select t2.seller_id from marts.dim_sellers t2"),
    ("invented column, unqualified",
     "select count(distinct customer_unique_id) from marts.dim_customers"),
    ("invented column on a joined table",
     "select t3.order_status from marts.fct_orders t3"),
    ("a real column on the wrong table",
     "select p.customer_state from marts.dim_products p"),
    ("a real column, but the query forgot the join that provides it",
     "select customer_state, count(*) from marts.fct_orders group by 1"),
    # Fan-out. The first two are the project's headline failure.
    ("summing an order measure after joining items",
     "select round(sum(o.order_value), 2) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("averaging an order measure after joining items",
     "select avg(o.days_to_deliver) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("counting the order key without distinct",
     "select count(o.order_key) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("grouping by a category does not undo the fan-out",
     "select p.category, round(sum(o.order_value), 2) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key "
     "join marts.dim_products p on i.product_key = p.product_key group by 1"),
    ("an order measure buried in an expression",
     "select round(sum(o.order_value - i.freight_price), 2) "
     "from marts.fct_orders o join marts.fct_order_items i "
     "on o.order_key = i.order_key"),
    ("summing a boolean order flag, which counts items",
     "select sum(case when o.is_late then 1 else 0 end) from marts.fct_orders o "
     "join marts.fct_order_items i on o.order_key = i.order_key"),
    ("the same mistake through a using() join",
     "select round(sum(o.order_value), 2) from marts.fct_orders o "
     "join marts.fct_order_items i using (order_key)"),
    ("the same mistake through a natural join",
     "select round(sum(o.order_value), 2) from marts.fct_orders o "
     "natural join marts.fct_order_items i"),
]


# (label, sql, metrics the answer claims). The claim is the third thing a
# guard can check, after the tables and the columns: an answer that names a
# metric is asserting what it computed, and the assertion can be false while
# every other rule passes.
MUST_PASS_CLAIMS = [
    ("item revenue, claimed and computed",
     "SELECT t2.category, round(sum(t1.item_price), 2) AS revenue "
     "FROM marts.fct_order_items AS t1 JOIN marts.dim_products AS t2 "
     "ON t1.product_key = t2.product_key WHERE t1.is_delivered = true "
     "GROUP BY t2.category",
     ["item_revenue"]),
    ("average delivery days, claimed and computed",
     "SELECT round(avg(days_to_deliver), 2) FROM marts.fct_orders "
     "WHERE days_to_deliver IS NOT NULL",
     ["average_delivery_days"]),
    ("a metric whose expression has no columns to find",
     "select count(*) from marts.dim_customers",
     ["customer_count"]),
    ("the same SQL claiming the metric it really computes",
     "SELECT T2.category, round(avg(T1.item_price), 2) AS "
     "average_order_value_by_category FROM marts.fct_order_items AS T1 "
     "INNER JOIN marts.dim_products AS T2 ON T1.product_key = "
     "T2.product_key WHERE T1.is_delivered = TRUE GROUP BY T2.category",
     ["average_item_price"]),
    ("a declared filter the query does not apply: a warning, never a block",
     "SELECT round(sum(order_value), 2) FROM marts.fct_orders",
     ["revenue"]),
    ("a metric name the layer does not define: a warning, never a block",
     "select count(*) from marts.fct_orders",
     ["gross_margin"]),
    # count(*) over a fanned-out join. The exemption stands wherever nothing
    # says which table's rows were meant to be counted.
    ("the same count claiming the table it really counts",
     "SELECT count(*) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key",
     ["items_sold"]),
    ("count distinct the key, claiming the order count",
     "SELECT count(distinct o.order_key) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key",
     ["order_count"]),
    ("a bare count beside a count distinct of the key",
     "SELECT count(distinct o.order_key), count(*) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key",
     ["order_count"]),
    ("count(*) with no join to fan anything out",
     "select count(*) from marts.fct_orders",
     ["order_count"]),
    ("a claimed metric that is not a count",
     "SELECT count(*) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key",
     ["revenue"]),
    ("a dimension join that does not fan the dimension out",
     "SELECT count(*) FROM marts.fct_orders o JOIN marts.dim_customers c "
     "ON o.customer_key = c.customer_key",
     ["order_count"]),
    # Session 18 made these three blocking errors. Session 19 ran that rule
    # over the 208 recorded answers that are known to be correct and it
    # refused one of them, so they warn now. The mismatch they describe is
    # real and is reported by eval/check_on_record.py; it is not reliable
    # enough to refuse an answer over.
    ("a mismatched claim on SQL that computes something else: warns, never blocks",
     "SELECT T2.category, round(avg(T1.item_price), 2) AS "
     "average_order_value_by_category FROM marts.fct_order_items AS T1 "
     "INNER JOIN marts.dim_products AS T2 ON T1.product_key = "
     "T2.product_key WHERE T1.is_delivered = TRUE GROUP BY T2.category",
     ["average_order_value"]),
    ("revenue claimed by a query that never reads the orders table: warns",
     "select round(sum(item_price), 2) from marts.fct_order_items",
     ["revenue"]),
    ("a claim with neither its column nor its table present: warns",
     "select count(*) from marts.dim_products",
     ["average_review_score"]),
    ("no claim at all leaves the rule inert",
     "SELECT T2.category, round(avg(T1.item_price), 2) AS "
     "average_order_value_by_category FROM marts.fct_order_items AS T1 "
     "INNER JOIN marts.dim_products AS T2 ON T1.product_key = "
     "T2.product_key WHERE T1.is_delivered = TRUE GROUP BY T2.category",
     []),
]

MUST_FAIL_CLAIMS = [
    # The gap Session 16 documented and Session 17 then found in the wild.
    ("count(*) over the item join while claiming to count orders",
     "SELECT count(*) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key",
     ["order_count"]),
    ("a rate built from two bare counts, claiming the order-level rate",
     "SELECT p.category, round(100.0 * count(*) filter (where o.is_late) "
     "/ count(*), 2) AS late_delivery_rate "
     "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key" " JOIN marts.dim_products p "
     "ON i.product_key = p.product_key WHERE o.is_delivered GROUP BY 1",
     ["late_delivery_rate"]),
    ("counting orders while claiming to count customers",
     "SELECT count(*) FROM marts.dim_customers c JOIN marts.fct_orders o "
     "ON c.customer_key = o.customer_key",
     ["customer_count"]),
    ("the delivered order count, counted at the item grain",
     "SELECT count(*) " "FROM marts.fct_orders AS o JOIN marts.fct_order_items AS i "
     "ON o.order_key = i.order_key" " WHERE o.is_delivered",
     ["delivered_order_count"]),
]


def metric_column_case(metric_names: set[str],
                       allowed_columns: dict[str, set[str]]) -> tuple:
    """A metric name used as if it were a column.

    The metric names live in the semantic layer, so this case is built from
    whatever the layer actually defines instead of hardcoding a name that a
    later edit to the layer could make meaningless.
    """
    # A metric whose name is not also a real column somewhere. Some metric
    # names (order_count) ARE columns on some table, and selecting one of
    # those is not the mistake this case is about.
    real = {c for cols in allowed_columns.values() for c in cols}
    candidates = sorted(metric_names - real)
    if not candidates:
        raise SystemExit("every metric name is also a column; "
                         "this case needs rewriting")
    name = candidates[0]
    return (
        f"a metric name used as a column ({name})",
        f"select {name} from marts.fct_orders",
    )


def main() -> None:
    layer = load_layer()
    allowed = allowed_tables_from_layer(layer)
    columns = allowed_columns_from_database(DB_PATH)
    keys = table_keys_from_database(DB_PATH)
    metrics = {m["name"].lower() for m in layer["metrics"]}
    must_fail = MUST_FAIL + [metric_column_case(metrics, columns)]

    print(f"allowlist: {len(allowed)} tables, "
          f"{sum(len(c) for c in columns.values())} columns, "
          f"{sum(len(k) for k in keys.values())} keys\n")

    wrong = 0

    print("MUST PASS")
    for label, sql in MUST_PASS:
        problems = validate_sql(sql, allowed, columns, metrics, keys)
        if problems:
            wrong += 1
            print(f"  WRONG  {label:<22} blocked: {problems[0]}")
        else:
            print(f"  ok     {label}")

    print("\nMUST FAIL")
    for label, sql in must_fail:
        problems = validate_sql(sql, allowed, columns, metrics, keys)
        if not problems:
            wrong += 1
            print(f"  WRONG  {label:<22} was allowed through")
        else:
            print(f"  ok     {label:<22} {problems[0]}")

    print("\nMUST PASS, WITH A METRIC CLAIM ATTACHED")
    claim_wrong = 0
    for label, sql, claimed in MUST_PASS_CLAIMS:
        problems = validate_sql(sql, allowed, columns, metrics, keys,
                                layer, claimed)
        if problems:
            claim_wrong += 1
            print(f"  WRONG  {label:<22} blocked: {problems[0]}")
        else:
            print(f"  ok     {label}")

    print("\nMUST FAIL, WITH A METRIC CLAIM ATTACHED")
    for label, sql, claimed in MUST_FAIL_CLAIMS:
        problems = validate_sql(sql, allowed, columns, metrics, keys,
                                layer, claimed)
        if problems:
            print(f"  ok     {label:<22} {problems[0][:74]}")
        else:
            claim_wrong += 1
            print(f"  WRONG  {label:<22} permitted")

    wrong += claim_wrong
    total = (len(MUST_PASS) + len(must_fail)
             + len(MUST_PASS_CLAIMS) + len(MUST_FAIL_CLAIMS))
    print(f"\n{total - wrong}/{total} correct")

    if wrong:
        print("The guard is not behaving as specified. Do not ship this.")
        sys.exit(1)


if __name__ == "__main__":
    main()