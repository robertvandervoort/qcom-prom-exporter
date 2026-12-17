"""A small thread-safe metric store and the Prometheus text exposition format (no dependencies)."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass

Labels = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Family:
    name: str
    kind: str  # "gauge" or "counter"
    help: str


class Store:
    """Metric families and their current values; writers and the HTTP reader share one lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._families: dict[str, Family] = {}
        self._values: dict[str, dict[Labels, float]] = {}

    def family(self, name: str, kind: str, help_text: str) -> None:
        with self._lock:
            if name not in self._families:
                self._families[name] = Family(name, kind, help_text)
                self._values[name] = {}

    def set(self, name: str, value: float, /, **labels: str) -> None:
        with self._lock:
            self._values[name][_key(labels)] = value

    def add(self, name: str, value: float, /, **labels: str) -> None:
        with self._lock:
            series = self._values[name]
            key = _key(labels)
            series[key] = series.get(key, 0.0) + value

    def remove(self, name: str, /, **labels: str) -> None:
        with self._lock:
            self._values[name].pop(_key(labels), None)

    def get(self, name: str, /, **labels: str) -> float | None:
        with self._lock:
            return self._values.get(name, {}).get(_key(labels))

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            for name in sorted(self._families):
                series = self._values[name]
                if not series:
                    continue
                fam = self._families[name]
                lines.append(f"# HELP {name} {_escape_help(fam.help)}")
                lines.append(f"# TYPE {name} {fam.kind}")
                for labels, value in sorted(series.items()):
                    lines.append(f"{name}{_format_labels(labels)} {_format_value(value)}")
        return "\n".join(lines) + "\n"


def _key(labels: dict[str, str]) -> Labels:
    return tuple(sorted((k, str(v)) for k, v in labels.items()))


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Labels) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels) + "}"


def _format_value(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))
