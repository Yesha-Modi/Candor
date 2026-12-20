"""CANDOR, in a browser.

    streamlit run app/streamlit_app.py

Every benchmark run this project has made sits in this repository as JSONL
files and Python modules. Reading it the way it is written takes a clone, a
Python install, an API key and an afternoon. Almost nobody is going to do that, which means the
work is effectively invisible.

This app makes it visible without asking for any of those things. It calls no
model, needs no API key and opens no database. It reads three things that are
already committed: the benchmark records in results/, the gold questions, and
app/guard_context.json, which carries the tables, columns, keys and metric
names the guard would otherwise read out of DuckDB.

That last file is what makes the guard interactive. The guard is the honest
part of this project, so the first page lets anyone paste SQL and watch it
refuse, which is a far better argument than a paragraph claiming it refuses.

What this app deliberately does not do:

  - It does not ask the model anything. A hosted demo would need an API key,
    and a published key is a key that gets drained by strangers. Every answer
    shown here was recorded by eval/benchmark.py on a real run.
  - It does not execute SQL. The warehouse is not in the repository, and the
    records already carry the verdict the scorer reached when the SQL was run.
  - It does not recompute verdicts. It reports what the scorer wrote and uses
    CORRECT and NOT_SCORED from eval/compare.py rather than keeping a second
    copy of which verdicts count, because two copies of a rule drift apart.

Every number on the last page is counted from the files at load time. Nothing
is typed in by hand, so the app cannot quietly disagree with the README.
"""

import json
import sys
from pathlib import Path

# Streamlit Community Cloud runs from the repository root, so agent/ and eval/
# are importable there without help. Running `streamlit run app/streamlit_app.py`
# from anywhere else is not, and the failure is an unhelpful
# "No module named 'agent'". Two lines remove the whole problem.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st
import yaml

from agent.guard import validate_sql
from eval.compare import CORRECT, NOT_SCORED, short_name
from eval.decisions import load_runs
from eval.run_gold import load_questions
from eval.taxonomy import classify
from src.config import PROJECT_ROOT

RESULTS_DIR = PROJECT_ROOT / "results"
CONTEXT_PATH = PROJECT_ROOT / "app" / "guard_context.json"
LAYER_PATH = PROJECT_ROOT / "semantic" / "semantic_layer.yaml"
IMG_DIR = PROJECT_ROOT / "docs" / "img"

# The examples on the guard page. Each one is a real failure shape from the
# benchmark, not an invented demonstration. The last two are queries the guard
# allows, because a validator that refuses everything is not a validator and a
# visitor should be able to see it pass something.
EXAMPLES = {
    "The fan-out that started the project": (
        "select round(sum(o.order_value), 2) as revenue\n"
        "from marts.fct_orders o\n"
        "join marts.fct_order_items i on o.order_key = i.order_key",
        [],
    ),
    "Counting the wrong table's rows": (
        "select count(*) as orders\n"
        "from marts.fct_orders o\n"
        "join marts.fct_order_items i on o.order_key = i.order_key",
        ["order_count"],
    ),
    "A column the warehouse does not have": (
        "select seller_id, count(*)\n"
        "from marts.dim_sellers\n"
        "group by 1",
        [],
    ),
    "A table outside the semantic layer": (
        "select * from main.raw_orders limit 10",
        [],
    ),
    "Not a single read": (
        "delete from marts.fct_orders where order_value < 0",
        [],
    ),
    "The same revenue question, answered correctly": (
        "select round(sum(order_value), 2) as revenue\n"
        "from marts.fct_orders\n"
        "where is_delivered",
        ["delivered_revenue"],
    ),
    "A join that does not fan out": (
        "select c.customer_state, round(sum(o.order_value), 2) as revenue\n"
        "from marts.fct_orders o\n"
        "join marts.dim_customers c on o.customer_key = c.customer_key\n"
        "group by 1\n"
        "order by 2 desc",
        [],
    ),
}


@st.cache_data
def load_context() -> dict:
    """The guard's allowlists, exported from the warehouse by eval/export_guard_context.py."""
    return json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))


@st.cache_data
def load_layer() -> dict:
    return yaml.safe_load(LAYER_PATH.read_text(encoding="utf-8"))


@st.cache_data
def load_gold() -> dict[str, dict]:
    return {q["id"]: q for q in load_questions()}

@st.cache_data
def archived_names() -> set[str]:
    """Display names of runs that live under results/archive/.

    `load_runs` reaches these because it uses rglob, and it should: the
    README's headline comparison rests on one of them, the early run
    archived as `..._prefix.jsonl` when the prompt was later corrected. The
    file is superseded, the number it produced is still published, and both
    facts have to be visible at once.

    The alternative, hiding the archive, would quietly remove the run the
    published 47/60 came from. Labelling is the honest version. The same
    `short_name` is used here as in `load_runs`, so the labels line up rather
    than being matched by eye.
    """
    archive = RESULTS_DIR / "archive"
    if not archive.exists():
        return set()
    return {short_name(path.stem) for path in archive.rglob("*.jsonl")}


def is_archived(run_name: str) -> bool:
    """`load_runs` appends the file stem when two files shorten to one name."""
    return run_name.split(" [")[0] in archived_names()

@st.cache_data
def load_everything() -> tuple[dict, dict]:
    """Every benchmark record, by run name then question id, plus each file's shape.

    load_runs is imported rather than reimplemented. These files are
    append-only, so a question asked twice appears twice and only the last
    record counts. That rule lives in one place for a reason: two tools that
    each had their own idea of which record to pick once produced two
    different answers, and the published one was wrong for a week.
    """
    return load_runs(None)


def run_guard(sql: str, claimed: list[str] | None) -> list[str]:
    """What the guard would say about this SQL, with no database anywhere."""
    context = load_context()
    return validate_sql(
        sql,
        set(context["allowed_tables"]),
        {table: set(cols) for table, cols in context["columns"].items()},
        set(context["metric_names"]),
        {table: set(keys) for table, keys in context["keys"].items()},
        load_layer(),
        claimed or None,
    )


def verdict_colour(verdict: str) -> str:
    if verdict in CORRECT:
        return "green"
    if verdict in NOT_SCORED:
        return "gray"
    return "red"


def page_guard() -> None:
    st.subheader("Paste a query. Watch it get refused.")
    st.write(
        "This is the real guard from `agent/guard.py`, running in your browser "
        "with no database and no API key. It reads the warehouse's tables, "
        "columns, keys and metric names from a 2KB file exported from DuckDB, "
        "so every rule below behaves exactly as it does on the benchmark."
    )

    context = load_context()

    # The example picker writes into the SQL box rather than replacing it.
    #
    # The first version keyed the box on the example name, which looks like it
    # works and does not: Streamlit creates a fresh widget for every new key
    # and abandons the old one's state, so the picker accumulated a dead widget
    # per example and the box did not always follow the picker. One stable key
    # per widget, updated by a callback, is the shape that behaves.
    first = next(iter(EXAMPLES))
    if "example" not in st.session_state:
        st.session_state["example"] = first
        st.session_state["sql"], st.session_state["claim"] = EXAMPLES[first]

    def pick_example() -> None:
        chosen = EXAMPLES[st.session_state["example"]]
        st.session_state["sql"], st.session_state["claim"] = chosen

    st.selectbox("Start from an example", list(EXAMPLES),
                 key="example", on_change=pick_example)
    sql = st.text_area("SQL", height=170, key="sql")
    claimed = st.multiselect(
        "The answer claims it used these metrics",
        context["metric_names"],
        key="claim",
        help="The agent names the metrics it believes it computed. The guard "
             "checks that claim against the SQL and reports a mismatch "
             "without blocking, because the one rule that blocked on it "
             "once refused a correct answer.",
    )

    if not sql.strip():
        st.info("Nothing to check.")
        return

    problems = run_guard(sql, claimed)
    if problems:
        st.error(f"Refused. {len(problems)} problem"
                 f"{'s' if len(problems) > 1 else ''} found.")
        for problem in problems:
            st.markdown(f"- {problem}")
        st.caption(
            "On the benchmark this is a refusal, not a wrong number. The "
            "agent is told what the guard found and answers again or declines."
        )
    else:
        st.success("Allowed. The guard found nothing wrong with this query.")
        st.caption(
            "Allowed does not mean correct. The guard checks shape, not "
            "meaning: it caught 11 of the 66 recorded wrong numbers, and the "
            "other 55 were well formed and still wrong."
        )

    with st.expander("What the guard knows about the warehouse"):
        st.caption(
            f"Exported {context['written_utc']} from the DuckDB build, "
            f"prompt fingerprint `{context['prompt_fingerprint']}`."
        )
        for table in context["allowed_tables"]:
            keys = context["keys"].get(table, [])
            st.markdown(
                f"**{table}** &nbsp; {len(context['columns'].get(table, []))} columns"
                + (f", grain `{', '.join(keys)}`" if keys else ", no single-column key")
            )
            st.caption(", ".join(context["columns"].get(table, [])))


def page_record() -> None:
    runs, shape = load_everything()
    gold = load_gold()

    if not runs:
        st.warning(
            "No benchmark records found in `results/`. Run "
            "`python -m eval.benchmark --mode semantic` to make some."
        )
        return

    st.subheader("Every answer on record")
    st.write(
        "These are the agent's actual answers, as `eval/benchmark.py` wrote "
        "them. Nothing here was generated for this page. Failures are included "
        "because leaving them out is the thing this project is arguing against."
    )

    metric_names = set(load_context()["metric_names"])
    rows = []
    for run_name, records in runs.items():
        for qid, record in records.items():
            rows.append({
                "id": qid,
                "run": run_name,
                "status": "archived" if is_archived(run_name) else "current",
                "category": record.get("category", ""),
                "expected": record.get("expected", ""),
                "decision": record.get("decision", ""),
                "verdict": record.get("verdict", ""),
                "failure": classify(record, gold.get(qid), metric_names),
            })

    chosen_runs = st.multiselect("Run", sorted(runs), default=sorted(runs))
    all_verdicts = sorted({r["verdict"] for r in rows if r["verdict"]})
    chosen_verdicts = st.multiselect("Verdict", all_verdicts, default=all_verdicts)
    wrong_only = st.checkbox("Only the ones that got it wrong", value=False)

    visible = [
        r for r in rows
        if r["run"] in chosen_runs
        and r["verdict"] in chosen_verdicts
        and (not wrong_only or r["verdict"] not in CORRECT | NOT_SCORED)
    ]
    st.caption(f"{len(visible)} of {len(rows)} records")
    st.dataframe(visible, width="stretch", hide_index=True)

    st.divider()
    ids = sorted({r["id"] for r in visible})
    if not ids:
        return
    qid = st.selectbox("Open a question", ids)

    question = gold.get(qid, {})
    st.markdown(f"### {qid} &nbsp; `{question.get('category', '')}`")
    st.write(f"**{question.get('question', '(not in the gold file)')}**")
    st.caption(
        f"Gold says the agent should **{question.get('expected_behavior', '?')}**."
        + (f" {question['notes']}" if question.get("notes") else "")
    )
    if question.get("sql"):
        with st.expander("The query the gold file considers correct"):
            st.code(question["sql"], language="sql")

    for run_name in chosen_runs:
        record = runs[run_name].get(qid)
        if not record:
            continue
        verdict = record.get("verdict", "")
        st.markdown(f"#### {run_name}"
                    + ("  `archived`" if is_archived(run_name) else ""))
        left, right = st.columns([1, 3])
        left.metric("decision", record.get("decision", "?"))
        right.markdown(
            f":{verdict_colour(verdict)}[**{verdict or 'not scored'}**] "
            f"&nbsp; {record.get('detail', '')}"
        )
        if record.get("refusal_reason"):
            st.info(f"Refused: {record['refusal_reason']}")
        if record.get("clarifying_question"):
            st.info(f"Asked back: {record['clarifying_question']}")
        for assumption in record.get("assumptions") or []:
            st.caption(f"Assumed: {assumption}")
        if record.get("sql"):
            st.code(record["sql"], language="sql")
            problems = run_guard(record["sql"], record.get("metrics_used"))
            if problems:
                st.error("The guard refuses this query:")
                for problem in problems:
                    st.markdown(f"- {problem}")
            else:
                st.caption("The guard allows this query.")
        failure = classify(record, question or None, metric_names)
        if failure:
            st.caption(f"Failure mode: {failure}")


def page_results() -> None:
    runs, shape = load_everything()
    if not runs:
        st.warning("No benchmark records found in `results/`.")
        return

    st.subheader("What the runs showed")
    st.write(
        "Counted from the files on load, so this page cannot drift away from "
        "the records the way a hand-written table can."
    )

    # A run that did not reach every gold question is not comparable with one
    # that did, and the abandoned hydrogen run makes that concrete: it stopped
    # after 17 questions and scored 15 of them, which is the highest percentage
    # on this page and means nothing. Showing the denominator next to the
    # percentage is enough to make that obvious, and the denominator is counted
    # from the gold file rather than declared, so it cannot go stale.
    expected_total = len(load_gold())

    table = []
    for run_name, records in runs.items():
        verdicts = [r.get("verdict", "") for r in records.values()]
        scored = [v for v in verdicts if v not in NOT_SCORED]
        correct = [v for v in scored if v in CORRECT]
        lines, questions, fingerprint = shape[run_name]
        table.append({
            "run": run_name,
            "status": "archived" if is_archived(run_name) else "current",
            "covers": f"{questions} of {expected_total}"
                      + ("" if questions == expected_total else "  (partial)"),
            "scored": len(scored),
            "correct": len(correct),
            "correct %": round(100 * len(correct) / len(scored), 1) if scored else 0.0,
            "lines in file": lines,
            "prompt fingerprint": fingerprint,
        })
    st.dataframe(sorted(table, key=lambda r: r["run"]),
                 width="stretch", hide_index=True)
    st.caption(
        "A run marked archived lives in `results/archive/`, where a file goes "
        "when a later run supersedes it. These are shown rather than "
        "hidden, because the README's headline 47 of 60 was measured on one of "
        "them. Archived describes only where the file sits. It is not a claim "
        "about which runs were asked with the same prompt, which these files "
        "do not record: that is what the fingerprint column is for, and why "
        "a run made before the benchmark began stamping reads unrecorded."
    )
    st.caption(
        "A run marked partial stopped before the end of the question set, so "
        "its percentage is not comparable with the rest. A file holding more "
        "lines than it covers questions is not a problem: the files are "
        "append-only, so a question asked twice is kept twice and the later "
        "record is the one that counts."
    )
    st.caption(
        "The fingerprint is a hash of the prompt and the response schema a run "
        "was asked with, so two runs carrying different ones were not asked "
        "the same thing. A matching one does not by itself make two runs "
        "comparable: the model is not in the hash, because the model is not "
        "something the model is shown, so comparable means a shared "
        "fingerprint and the same model. A run reading `unrecorded` was made "
        "before the benchmark began stamping it."
    )

    charts = sorted(IMG_DIR.glob("*.png")) if IMG_DIR.exists() else []
    if charts:
        st.divider()
        for chart in charts:
            st.image(str(chart), width="stretch")


def main() -> None:
    st.set_page_config(page_title="CANDOR", page_icon="🛑", layout="wide")
    st.title("CANDOR")
    st.caption(
        "An analytics agent that would rather say \"I don't know\" than hand "
        "you a wrong number."
    )

    pages = {
        "Try the guard": page_guard,
        "Every answer on record": page_record,
        "What the runs showed": page_results,
    }
    choice = st.sidebar.radio("Page", list(pages))
    st.sidebar.divider()
    st.sidebar.caption(
        "No model is called and no database is opened. Everything shown here "
        "was recorded by the benchmark and committed to the repository."
    )
    st.sidebar.markdown("[Source on GitHub](https://github.com/Yesha-Modi/Candor)")
    pages[choice]()


if __name__ == "__main__":
    main()