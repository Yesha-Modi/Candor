"""Write everything the guard needs to run without a database.

    python -m eval.export_guard_context

The guard reads its allowlists from the warehouse: the tables from the
semantic layer, the columns from information_schema, and each table's grain
from counting distinct keys. That is deliberate, because a declaration is a
second copy of the truth and the copy drifts.

It also means the guard cannot run anywhere the warehouse is not, and the
warehouse is a 40MB DuckDB file built from a 120MB download. Nobody is going
to do that to try one query.

So this exports the answers rather than the database: six tables, 73 columns,
six keys and fourteen metric names, about 3KB of JSON. The file is committed
and the Streamlit app loads it, which means the guard runs in a browser with
no database, no download and no API key.

The export is generated, never edited. Regenerate it after any change to the
warehouse or the semantic layer, and `app/guard_context.json` records the
prompt fingerprint and the date it was written so a stale copy is visible
rather than silent.
"""

import json
from datetime import datetime, timezone

from agent.fingerprint import prompt_fingerprint
from agent.guard import (allowed_columns_from_database,
                         allowed_tables_from_layer, table_keys_from_database)
from agent.prompt import load_layer
from src.config import DB_PATH, PROJECT_ROOT

OUT_PATH = PROJECT_ROOT / "app" / "guard_context.json"


def main() -> None:
    layer = load_layer()
    columns = allowed_columns_from_database(DB_PATH)
    keys = table_keys_from_database(DB_PATH)

    context = {
        "written_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "prompt_fingerprint": prompt_fingerprint(layer),
        "allowed_tables": sorted(allowed_tables_from_layer(layer)),
        "columns": {table: sorted(cols) for table, cols in sorted(columns.items())},
        "keys": {table: sorted(k) for table, k in sorted(keys.items())},
        "metric_names": sorted(m["name"].lower() for m in layer["metrics"]),
    }

    OUT_PATH.parent.mkdir(exist_ok=True)
    OUT_PATH.write_text(json.dumps(context, indent=1) + "\n", encoding="utf-8")

    print(f"wrote {OUT_PATH.relative_to(PROJECT_ROOT).as_posix()}")
    print(f"  {len(context['allowed_tables'])} tables, "
          f"{sum(len(c) for c in context['columns'].values())} columns, "
          f"{sum(len(k) for k in context['keys'].values())} keys, "
          f"{len(context['metric_names'])} metrics")
    print(f"  prompt fingerprint {context['prompt_fingerprint']}")
    print(f"  {OUT_PATH.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()