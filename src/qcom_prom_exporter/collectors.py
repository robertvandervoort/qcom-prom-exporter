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
RETRY_S = 30.0  # retry a backend that could not start (e.g. the DSP is not up yet at boot),
RETRY_MAX_S = 960.0  # doubling the wait after each failure up to this
STALL_MIN_S = 10.0  # restart a backend after max(3 streaming periods, this) without samples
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
        self.up = False
        self.last_sample = 0.0  # time.monotonic() of the last batch with samples
        self.next_retry = 0.0
        self.retry_s = RETRY_S
        store.family("qcom_exporter_backend_up", "gauge", "1 if the libqcperf backend connected and is streaming")
        store.family("qcom_exporter_samples_total", "counter", "Samples received from each libqcperf backend")
        store.family("qcom_exporter_backend_restarts_total", "counter", "Times a libqcperf backend was restarted because its samples stopped (e.g. a DSP restart)")
        store.add("qcom_exporter_backend_restarts_total", 0, backend=self.name)

    def start(self, qcperf: QcPerf, streaming_ms: int) -> bool:
        self.streaming_ms = streaming_ms
        wanted_ms = int(self.sampling_s * 1000)
        self._last_ts.clear()  # the first sample after a (re)start only sets the baseline again
        try:
            self.capability = qcperf.start(self.backend_id, self.on_samples, wanted_ms, streaming_ms)
        except OSError as exc:
            log.warning("%s: not available: %s", self.name, exc)
            self.store.set("qcom_exporter_backend_up", 0, backend=self.name)
            self.up = False
            self.next_retry = time.monotonic() + self.retry_s
            self.retry_s = min(self.retry_s * 2, RETRY_MAX_S)
            return False
        self.sampling_s = nearest(self.capability.sampling_rates, wanted_ms) / 1000.0  # the rate libqcperf runs at
        self._declare()
        self.store.set("qcom_exporter_backend_up", 1, backend=self.name)
        self.up = True
        self.retry_s = RETRY_S
        self.last_sample = time.monotonic()
        return True

    def check(self, qcperf: QcPerf, now: float) -> None:
        """Called every few seconds: retry a backend that failed to start, and restart one whose
        samples stopped (the DSP or GPU restarted, or libqcperf's thread hung)."""
        if not self.up:
            if now >= self.next_retry:
                self.start(qcperf, self.streaming_ms)
            return
        stall_s = max(3 * self.streaming_ms / 1000.0, STALL_MIN_S)
        if now - self.last_sample > stall_s:
            log.warning("%s: no samples for %.0f s, restarting the backend", self.name, now - self.last_sample)
            self.store.set("qcom_exporter_backend_up", 0, backend=self.name)
            self.store.add("qcom_exporter_backend_restarts_total", 1, backend=self.name)
            qcperf.stop(self.backend_id)
            self.up = False
            self.start(qcperf, self.streaming_ms)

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
        self.last_sample = time.monotonic()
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


class GpuDevice(threading.Thread):
    """Adreno GPU device state that libqcperf does not report: the highest clock allowed now
    (thermal limits lower it), time powered, and on the upstream msm driver the open DRM clients
    and their resident GPU buffer memory (kernel per-client DRM stats in /proc/<pid>/fdinfo)."""

    def __init__(self, store: Store, interval_s: float, devfreq_root: str = "/sys/class/devfreq", proc: str = "/proc", debugfs_dri: str = "/sys/kernel/debug/dri") -> None:
        super().__init__(name="gpu-device", daemon=True)
        self.store = store
        self.interval_s = interval_s
        self.proc = proc
        self.debugfs_dri = debugfs_dri
        self.devfreq = self.find_devfreq(devfreq_root)
        self._stop = threading.Event()
        store.family("qcom_gpu_clock_max_hertz", "gauge", "Highest GPU clock allowed now (devfreq max_freq; thermal limits lower it)")
        store.family("qcom_gpu_powered_seconds_total", "counter", "Time the GPU was powered (runtime PM active time)")
        store.family("qcom_gpu_clients", "gauge", "Open DRM clients on the GPU (upstream msm driver only)")
        store.family("qcom_gpu_resident_memory_bytes", "gauge", "GPU buffer memory resident for all DRM clients (sum of drm-resident-memory; msm only)")

    @staticmethod
    def find_devfreq(root: str) -> str | None:
        """The GPU's devfreq directory: its device's driver is 'adreno' (msm) or its name names kgsl."""
        for d in sorted(glob.glob(os.path.join(root, "*"))):
            driver = os.path.basename(os.path.realpath(os.path.join(d, "device", "driver")))
            if driver == "adreno" or "kgsl-3d" in os.path.basename(d) or driver.startswith("kgsl-3d"):
                return d
        return None

    def _client_pids(self) -> list[str]:
        """Processes with DRM files: from the DRM debugfs client lists (root), else every process."""
        pids: set[str] = set()
        lists = glob.glob(os.path.join(self.debugfs_dri, "*", "clients"))
        readable = False
        for path in lists:
            text = _read(path)
            if text is None:
                continue
            readable = True
            for line in text.splitlines()[1:]:
                f = line.split()
                if len(f) >= 2 and f[1].isdigit():
                    pids.add(f[1])
        if readable:
            return sorted(pids)
        return [p for p in os.listdir(self.proc) if p.isdigit()]

    def scan_clients(self) -> tuple[int, int]:
        """(msm clients, resident bytes), each drm-client-id counted once."""
        seen: dict[str, int] = {}
        for pid in self._client_pids():
            fd_dir = os.path.join(self.proc, pid, "fd")
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in fds:
                try:
                    if not os.readlink(os.path.join(fd_dir, fd)).startswith("/dev/dri/"):
                        continue
                except OSError:
                    continue
                info = _read(os.path.join(self.proc, pid, "fdinfo", fd))
                if not info:
                    continue
                kv = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
                if kv.get("drm-driver", "").strip() != "msm":
                    continue
                cid = kv.get("drm-client-id", "").strip()
                if not cid or cid in seen:
                    continue
                seen[cid] = _bytes(kv.get("drm-resident-memory", ""))
        return len(seen), sum(seen.values())

    def sample_once(self) -> None:
        if self.devfreq:
            raw = _read(os.path.join(self.devfreq, "max_freq"))
            if raw and raw.isdigit():
                self.store.set("qcom_gpu_clock_max_hertz", int(raw))
            raw = _read(os.path.join(self.devfreq, "device", "power", "runtime_active_time"))
            if raw and raw.isdigit():
                self.store.set("qcom_gpu_powered_seconds_total", int(raw) / 1e3)
        clients, resident = self.scan_clients()
        self.store.set("qcom_gpu_clients", clients)
        self.store.set("qcom_gpu_resident_memory_bytes", resident)

    def run(self) -> None:
        while True:
            self.sample_once()
            if self._stop.wait(self.interval_s):
                return

    def stop(self) -> None:
        self._stop.set()


def _bytes(field: str) -> int:
    """'1234 KiB' -> bytes."""
    parts = field.split()
    if not parts or not parts[0].isdigit():
        return 0
    return int(parts[0]) * {"KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}.get(parts[1] if len(parts) > 1 else "", 1)


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None
