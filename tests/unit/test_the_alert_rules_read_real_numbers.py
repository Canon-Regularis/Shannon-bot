"""The alert rules and the stack file, held to what a process puts on its page. Issue #218.

`promtool` runs the rules in CI, against numbers written by hand beside them. It cannot tell that a
metric was renamed here since, and a rule about a metric that is gone never fires and never fails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from shannon.metrics import Credential, Limit, Result, ThreadOperation
from tests.support.numbers import Numbers

ROOT = Path(__file__).parents[2]
MONITORING = ROOT / "monitoring"
RULES = sorted((MONITORING / "rules").glob("*.yml"))

_METRIC = re.compile(r"\bshannon_\w+")
_LABELS = re.compile(r"(shannon_\w+)\{([^}]*)\}")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def on_the_page(numbers: Numbers) -> set[str]:
    numbers.recorder.github_budget(
        Credential.INSTALLATION, remaining=1, limit=2, resets_at=1, over_in=60
    )
    return set(numbers.samples)


@pytest.mark.parametrize("rules", RULES, ids=lambda path: path.name)
def test_every_number_a_rule_reads_is_on_the_page(rules: Path, numbers: Numbers) -> None:
    asked = set(_METRIC.findall(read(rules)))

    assert asked, "read wrong, so nothing was checked"
    assert asked <= on_the_page(numbers)


@pytest.mark.parametrize("rules", RULES, ids=lambda path: path.name)
def test_a_count_a_rule_watches_is_there_before_the_first(rules: Path, numbers: Numbers) -> None:
    """One that first appears at 1 has not gone up, so the first after a restart is missed."""
    counts = set(re.findall(r"increase\((shannon_\w+)", read(rules)))

    assert counts
    for name in counts:
        assert set(numbers.samples[name].values()) == {0}


def test_every_label_written_into_the_rule_tests_is_a_real_one() -> None:
    """Or they would prove the rules against numbers no process gives."""
    real: dict[str, set[str]] = {
        "credential": set(Credential),
        "kind": set(Limit),
        "operation": set(ThreadOperation),
        "result": set(Result),
    }
    for tests in (MONITORING / "tests").glob("*.yml"):
        series = _LABELS.findall(read(tests))
        assert series
        for _, labels in series:
            for name, value in re.findall(r'(\w+)="([^"]*)"', labels):
                assert name == "job" or value in real[name], (tests.name, name, value)


def test_the_rules_are_all_tested() -> None:
    for rules in RULES:
        tests = read(MONITORING / "tests" / rules.name)
        for alert in re.findall(r"- alert: (\w+)", read(rules)):
            assert f"alertname: {alert}" in tests or f'alertname="{alert}"' in tests, alert


@pytest.mark.parametrize(
    ("rules", "writes"), [("github.yml", "github"), ("discord.yml", "discord_bot")]
)
def test_the_log_line_an_alert_sends_somebody_to_is_one_that_is_written(
    rules: str, writes: str
) -> None:
    """The alert says what to search for, and the words are somewhere else entirely."""
    (words,) = re.findall(r'Search the log for "([^"]+)"', read(MONITORING / "rules" / rules))

    assert words in read(ROOT / "shannon" / writes / "observing.py")


def service(name: str) -> str:
    stack = read(ROOT / "compose.prod.yaml")
    found = re.search(rf"^  {name}:\n(.*?)(?=^  \w|^\w)", stack, re.M | re.S)
    assert found, f"no service called {name}"
    return re.sub(r"^ *#.*\n", "", found[1], flags=re.M)


def test_prometheus_is_started_only_when_asked_and_reached_only_from_inside() -> None:
    prometheus = service("prometheus")

    assert "profiles: [monitoring]" in prometheus
    assert "ports:" not in prometheus, "it has no login, and this would put it on the internet"
    assert "mem_limit:" in prometheus
    assert re.search(r"image: prom/prometheus:v\d+\.\d+\.\d+$", prometheus, re.M)


def test_nothing_waits_for_prometheus() -> None:
    for name in ("app", "worker", "migrate", "db", "caddy"):
        assert "prometheus" not in service(name)


def test_it_reads_the_processes_by_the_names_the_stack_gives_them() -> None:
    config = read(MONITORING / "prometheus.yml")

    assert service("app")
    assert service("worker")
    assert 'targets: ["app:8000"]' in config
    assert "names: [worker]" in config
