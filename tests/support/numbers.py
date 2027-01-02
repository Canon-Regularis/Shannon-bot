"""Reading the metrics off the page they are published on, as Prometheus would. Issue #218."""

from __future__ import annotations

from prometheus_client.parser import text_string_to_metric_families

from shannon.metrics import Recorder


class Numbers:
    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder

    @property
    def text(self) -> str:
        return self.recorder.page().decode()

    @property
    def samples(self) -> dict[str, dict[tuple[tuple[str, str], ...], float]]:
        """Every number on the page, by its name and then by its labels in order."""
        found: dict[str, dict[tuple[tuple[str, str], ...], float]] = {}
        for family in text_string_to_metric_families(self.text):
            for sample in family.samples:
                found.setdefault(sample.name, {})[tuple(sorted(sample.labels.items()))] = (
                    sample.value
                )
        return found

    def of(self, name: str, **labels: str) -> float | None:
        """One number, or None where the page has no such line."""
        return self.samples.get(name, {}).get(tuple(sorted(labels.items())))

    def counted(self, name: str) -> dict[tuple[str, ...], float]:
        """Every line of one metric that is above 0, by the values of its labels in name order."""
        return {
            tuple(value for _, value in labels): number
            for labels, number in self.samples.get(name, {}).items()
            if number
        }
