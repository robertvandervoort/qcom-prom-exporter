"""Collectors: libqcperf backends (Hexagon NPU, Adreno GPU, thermal domains) and hwmon board power."""

from __future__ import annotations

import glob
import logging
import os
import re
import threading
import time
from collections import deque

from .metrics import Store
from .qcperf import BACKEND_DSP_NPU, BACKEND_LINUX_THERMAL, BACKEND_QCOM_LINUX_GPU, Capability, QcPerf, Sample, nearest

log = logging.getLogger(__name__)

# libqcperf unit strings and the factor that turns a value into the Prometheus base unit.
UNIT_FACTORS = {"%": 0.01, "hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9, "deg c": 1.0, "c": 1.0, "°c": 1.0}

# Stable exporter names for libqcperf metric names; one entry per metric we publish.
NPU_METRICS = {
    "Q6 Utilization": ("qcom_npu_utilization_ratio", "qcom_npu_busy_seconds_total", "Hexagon NPU (cDSP) load: effective Q6 clock as a share of the max Q6 clock"),
    "HVX Utilization": ("qcom_npu_hvx_utilization_ratio", "qcom_npu_hvx_busy_seconds_total", "Hexagon NPU HVX vector unit use, as a share of the max Q6 clock"),
    "HMX Utilization": ("qcom_npu_hmx_utilization_ratio", "qcom_npu_hmx_busy_seconds_total", "Hexagon NPU HMX matrix unit use, as a share of the max Q6 clock"),
    "Q6 Clock": ("qcom_npu_clock_hertz", None, "Hexagon NPU Q6 clock, mean over the sampling window"),
}
GPU_METRICS = {
    "GPU Utilization": ("qcom_gpu_utilization_ratio", "qcom_gpu_busy_seconds_total", "Adreno GPU busy share"),
    "GPU Clock": ("qcom_gpu_clock_hertz", None, "Adreno GPU clock (kept at its last value while the GPU is suspended)"),
}
BACKEND_NAMES = {BACKEND_DSP_NPU: "npu", BACKEND_QCOM_LINUX_GPU: "gpu", BACKEND_LINUX_THERMAL: "thermal"}


def unit_factor(unit: str) -> float | None:
    return UNIT_FACTORS.get(unit.strip().lower())


def domain_label(metric_name: str) -> str:
    """'NPU Temperature' -> 'npu', 'CPU Cooling' -> 'cpu'."""
    words = metric_name.split()
    return "_".join(w.lower() for w in words[:-1]) if len(words) > 1 else metric_name.lower()


class QcPerfBackend:
    """Streams one libqcperf backend into the store: a gauge per metric (mean of the last batch)
    and, for utilization metrics, a busy-seconds counter integrated over sample timestamps."""

    def __init__(self, store: Store, backend_id: int, sampling_ms: int) -> None:
        self.store = store
        self.backend_id = backend_id
        self.name = BACKEND_NAMES[backend_id]
        self.sampling_s = sampling_ms / 1000.0
        self.capability: Capability | None = None
        self._last_ts: dict[int, int] = {}
        store.family("qcom_exporter_backend_up", "gauge", "1 if the libqcperf backend connected and is streaming")
        store.family("qcom_exporter_samples_total", "counter", "Samples received from each libqcperf backend")

    def start(self, qcperf: QcPerf, streaming_ms: int) -> bool:
        try:
            self.capability = qcperf.start(self.backend_id, self.on_samples, int(self.sampling_s * 1000), streaming_ms)
        except OSError as exc:
            log.warning("%s: not available: %s", self.name, exc)
            self.store.set("qcom_exporter_backend_up", 0, backend=self.name)
            return False
        self.sampling_s = nearest(self.capability.sampling_rates, int(self.sampling_s * 1000)) / 1000.0  # the rate libqcperf runs at
        self._declare()
        self.store.set("qcom_exporter_backend_up", 1, backend=self.name)
        return True

    def _declare(self) -> None:
        if self.backend_id == BACKEND_LINUX_THERMAL:
            self.store.family("qcom_thermal_domain_celsius", "gauge", "Temperature of a thermal domain (hottest sensor in it), from libqcperf linux-thermal")
            self.store.family("qcom_thermal_domain_cooling_ratio", "gauge", "Cooling (throttling) level of a domain, 0..1, from libqcperf linux-thermal")
            return
        table = NPU_METRICS if self.backend_id == BACKEND_DSP_NPU else GPU_METRICS
        for gauge, counter, help_text in table.values():
            self.store.family(gauge, "gauge", help_text)
            if counter:
                self.store.family(counter, "counter", help_text + "; rate() gives the load over any window")

    def on_samples(self, samples: list[Sample]) -> None:
        if self.capability is None or not samples:
            return
        self.store.add("qcom_exporter_samples_total", len(samples), backend=self.name)
        by_metric: dict[int, list[Sample]] = {}
        for s in samples:
            # A metric's first sample can average over an unknown time before the session
            # started (the NPU's DSP-side window does), so it only sets the baseline.
            if s.metric_id not in self._last_ts:
                self._last_ts[s.metric_id] = s.timestamp_ns
                continue
            by_metric.setdefault(s.metric_id, []).append(s)
        for metric_id, group in by_metric.items():
            meta = self.capability.metrics.get(metric_id)
            factor = unit_factor(meta.unit) if meta else None
            if meta is None or factor is None:
                continue
            mean = sum(s.value for s in group) / len(group) * factor
            if self.backend_id == BACKEND_LINUX_THERMAL:
                name = "qcom_thermal_domain_cooling_ratio" if meta.unit.strip() == "%" else "qcom_thermal_domain_celsius"
                self.store.set(name, mean, domain=domain_label(meta.name))
                continue
            table = NPU_METRICS if self.backend_id == BACKEND_DSP_NPU else GPU_METRICS
            if meta.name not in table:
                continue
            gauge, counter, _ = table[meta.name]
            self.store.set(gauge, mean)
            if counter:
                self.store.add(counter, self._busy_seconds(metric_id, group, factor))

    def _busy_seconds(self, metric_id: int, group: list[Sample], factor: float) -> float:
        busy = 0.0
        for s in group:
            dt = (s.timestamp_ns - self._last_ts[metric_id]) / 1e9
            if not 0 < dt < 5 * self.sampling_s + 1:  # a stall or a clock jump
                dt = self.sampling_s
            self._last_ts[metric_id] = s.timestamp_ns
            busy += min(max(s.value * factor, 0.0), 1.0) * dt
        return busy


class HwmonPower(threading.Thread):
    """Samples every hwmon power input (power*_input, microwatts) and integrates it into an energy
    counter, so rate() gives the true mean power between two scrapes, plus a recent peak."""

    def __init__(self, store: Store, interval_s: float, peak_window_s: float, root: str = "/sys/class/hwmon", chips: set[str] | None = None) -> None:
        super().__init__(name="hwmon-power", daemon=True)
        self.store = store
        self.interval_s = interval_s
        self.peak_window_s = peak_window_s
        self.root = root
        self.chips = chips
        self.sensors = self.find_sensors()
        self._stop = threading.Event()
        self._peaks: dict[tuple[str, str], deque] = {}
        self._last_t: float | None = None
        store.family("qcom_hwmon_energy_joules_total", "counter", "Energy through a hwmon power sensor (board-specific, e.g. an INA2xx on the input): power sampled and integrated by the exporter; rate() gives mean watts")
        store.family("qcom_hwmon_power_watts", "gauge", "Last power reading of a hwmon power sensor")
        store.family("qcom_hwmon_power_peak_watts", "gauge", "Highest power sample of a hwmon power sensor in the peak window")

    def find_sensors(self) -> list[tuple[str, str, str]]:
        """(chip, sensor, path) for each power input, chip from hwmon 'name', sensor from its label."""
        found = []
        for hw in sorted(glob.glob(os.path.join(self.root, "hwmon*"))):
            chip = _read(os.path.join(hw, "name")) or os.path.basename(hw)
            if self.chips and chip not in self.chips:
                continue
            for path in sorted(glob.glob(os.path.join(hw, "power*_input"))):
                channel = re.sub(r"_input$", "", os.path.basename(path))
                label = _read(os.path.join(hw, channel + "_label")) or channel
                found.append((chip, label, path))
        return found

    def sample_once(self, now: float) -> None:
        # Energy uses the real time since the last sample (capped, so a suspend adds no energy).
        dt = self.interval_s if self._last_t is None else min(max(now - self._last_t, 0.0), 4 * self.interval_s)
        self._last_t = now
        for chip, sensor, path in self.sensors:
            raw = _read(path)
            if raw is None:
                continue
            watts = int(raw) / 1e6
            key = (chip, sensor)
            self.store.set("qcom_hwmon_power_watts", watts, chip=chip, sensor=sensor)
            self.store.add("qcom_hwmon_energy_joules_total", watts * dt, chip=chip, sensor=sensor)
            peaks = self._peaks.setdefault(key, deque())
            peaks.append((now, watts))
            while peaks and peaks[0][0] < now - self.peak_window_s:
                peaks.popleft()
            self.store.set("qcom_hwmon_power_peak_watts", max(w for _, w in peaks), chip=chip, sensor=sensor)

    def run(self) -> None:
        next_t = time.monotonic()
        while not self._stop.is_set():
            self.sample_once(time.monotonic())
            next_t += self.interval_s
            delay = next_t - time.monotonic()
            if delay < 0:  # fell behind (suspend, overload): start again from now
                next_t, delay = time.monotonic(), 0
            self._stop.wait(delay)

    def stop(self) -> None:
        self._stop.set()


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None
