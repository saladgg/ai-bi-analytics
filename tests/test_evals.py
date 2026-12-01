"""
The evaluation harness (audit FEAT-8): scoring, the replay provider and a
full replay run on SQLite. CI also runs it on Postgres (`make eval-replay`).
"""

import json
from datetime import date
from decimal import Decimal

import pytest
from ai_bi_analytics.services.llm_client import LLMUsage, ResponseFormat
from evals import run as runner
from evals.scoring import MAX_COLUMNS_SEARCHED, normalise, rows_match

# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, None),
        (True, True),
        (3, 3.0),
        (Decimal("1200.004"), 1200.0),
        (2.0 / 3, 0.67),
        (date(2025, 1, 5), "2025-01-05"),
        ("  Kenya ", "Kenya"),
        (b"x", "b'x'"),
    ],
)
def test_normalise(value, expected):
    assert normalise(value) == expected


@pytest.mark.parametrize(
    "expected, actual, ordered, result",
    [
        ([(1, "a")], [("a", Decimal("1.00"))], False, True),  # column order
        ([("a",), ("b",)], [("b",), ("a",)], False, True),  # row order
        ([("a",), ("b",)], [("b",), ("a",)], True, False),
        ([("Laptop",)], [(1, "Laptop", 7200)], False, True),  # extra columns
        ([("a", 1)], [("a",)], False, False),  # missing column
        ([("a",)], [("a",), ("b",)], False, False),  # extra row
        ([], [], False, True),
        ([(1.0,)], [(1.01,)], False, False),
        ([("a",)], [tuple(range(MAX_COLUMNS_SEARCHED + 1))], False, False),
    ],
)
def test_rows_match(expected, actual, ordered, result):
    assert rows_match(expected, actual, ordered=ordered) is result


# ---------------------------------------------------------------------------
# Cases and replay
# ---------------------------------------------------------------------------


def test_every_case_has_a_replay_answer():
    import tomllib

    answers = tomllib.loads(runner.REPLAY.read_text())["answers"]
    assert {c.id for c in runner.load_cases()} == set(answers)


def test_duplicate_case_ids_are_refused(tmp_path):
    path = tmp_path / "golden.toml"
    path.write_text('[[cases]]\nid = "a"\nquestion = "q"\nsql = "SELECT 1"\n' * 2)

    with pytest.raises(ValueError, match="Duplicate"):
        runner.load_cases(path)


def test_replay_answers_in_order_then_gives_up():
    case = runner.Case(id="customer_count", question="How many?", sql="SELECT 1")
    provider = runner.ReplayProvider([case])
    fmt = ResponseFormat("sql_query", {})

    def ask(prompt):
        completion = provider.complete(
            system="s", prompt=prompt, model="m", max_tokens=1, response_format=fmt
        )
        return json.loads(completion.text)["sql"]

    assert ask("<question>\nHow many?\n</question>").startswith("SELECT COUNT(id)")
    assert ask("<question>\nHow many?\n</question>") == "SELECT 'no recorded answer'"
    assert ask("no question tags") == "SELECT 'no recorded answer'"
    provider.close()


# ---------------------------------------------------------------------------
# Full runs (SQLite)
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'eval.db'}"


def test_replay_run_scores_every_case(db_url, tmp_path, capsys):
    report = tmp_path / "report.json"

    assert runner.main(["--database-url", db_url, "--report", str(report)]) == 0

    data = json.loads(report.read_text())
    assert data["summary"]["accuracy"] == 1.0
    assert data["summary"]["cases"] == len(runner.load_cases())
    by_id = {r["id"]: r for r in data["results"]}
    # These two only pass through self-correction.
    assert by_id["revenue_by_country"]["llm_calls"] == 2
    assert by_id["electronics_revenue"]["llm_calls"] == 2
    assert "accuracy 14/14 (100%)" in capsys.readouterr().out


def test_without_self_correction_the_run_fails(db_url, capsys):
    code = runner.main(["--database-url", db_url, "--self-correction-attempts", "0"])

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL  revenue_by_country" in out and "database error" in out
    assert "FAIL  electronics_revenue" in out and "unsafe_sql" in out
    assert "below --min-accuracy" in out


def test_wrong_results_are_reported(db_url, monkeypatch):
    def wrong_answers(self, cases, path=runner.REPLAY):
        self._answers = {c.question: ["SELECT 42"] for c in cases}

    monkeypatch.setattr(runner.ReplayProvider, "__init__", wrong_answers)

    (result,) = runner.run(db_url, case_ids=["customer_count"])

    assert not result.passed
    assert result.reason == "wrong result: [(42,)]"


def test_without_semantic_context(db_url):
    results = runner.run(
        db_url, semantic_context=False, case_ids=["enterprise_customers"]
    )

    assert [r.passed for r in results] == [True]


def test_live_provider_comes_from_settings(db_url, monkeypatch):
    from tests.fakes import FakeProvider

    provider = FakeProvider(sql="SELECT COUNT(*) FROM customers")
    monkeypatch.setattr(runner, "build_provider", lambda cfg: provider)

    (result,) = runner.run(db_url, provider="live", case_ids=["customer_count"])

    assert result.passed
    assert (result.input_tokens, result.output_tokens) == (10, 5)
    assert provider.closed


def test_counting_provider_reports_inner_name():
    from tests.fakes import FakeProvider

    counter = runner.CountingProvider(FakeProvider())

    assert counter.name == "fake"
    assert counter.usage == LLMUsage()


def test_summary_of_nothing():
    assert runner.summarise([])["accuracy"] == 0.0


def test_database_url_is_required(monkeypatch):
    monkeypatch.delenv("EVAL_DATABASE_URL", raising=False)

    with pytest.raises(SystemExit):
        runner.main([])
