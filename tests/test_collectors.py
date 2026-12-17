import os

import pytest

from qcom_prom_exporter.collectors import HwmonPower, QcPerfBackend, domain_label, unit_factor
from qcom_prom_exporter.metrics import Store
from qcom_prom_exporter.qcperf import BACKEND_DSP_NPU, BACKEND_LINUX_THERMAL, Capability, Metric, Sample, nearest

NPU_CAP = Capability(0, "npu", {
    0: Metric(0, "Q6 Utilization", "", "%"),
    1: Metric(1, "Q6 Clock", "", "KHz"),
    2: Metric(2, "HVX Utilization", "", "%"),
    3: Metric(3, "HMX Utilization", "", "%"),
}, [100, 200, 300], [1, 5, 10, 50, 100, 200])


def npu_backend(store):
    b = QcPerfBackend(store, BACKEND_DSP_NPU, 200)
    b.capability = NPU_CAP
    b._declare()
    return b


def test_units_and_domains():
    assert unit_factor("%") == 0.01
    assert unit_factor("KHz") == 1e3
    assert unit_factor("MHz") == 1e6
    assert unit_factor("deg C") == 1.0
    assert unit_factor("furlongs") is None
    assert domain_label("NPU Temperature") == "npu"
    assert domain_label("CPU Cooling") == "cpu"


def test_nearest_rate():
    assert nearest([1, 5, 10, 50, 100, 200], 1000) == 200
    assert nearest([200, 500, 1000, 2000], 1000) == 1000
    assert nearest([100, 200], 150) == 200  # ties go to the slower rate
    assert nearest([], 7) == 7


def test_first_sample_only_sets_baseline():
    store = Store()
    b = npu_backend(store)
    b.on_samples([Sample(0, 1_000_000_000, 50.0)])  # averages over an unknown time before the start
    assert store.get("qcom_npu_busy_seconds_total") is None
    assert store.get("qcom_npu_utilization_ratio") is None


def test_busy_seconds_integrate_over_timestamps():
    store = Store()
    b = npu_backend(store)
    t = 1_000_000_000
    b.on_samples([Sample(0, t, 0.0)])
    b.on_samples([Sample(0, t + 200_000_000, 50.0), Sample(0, t + 400_000_000, 100.0), Sample(1, t + 400_000_000, 768000.0)])
    assert store.get("qcom_npu_busy_seconds_total") == pytest.approx(0.5 * 0.2 + 1.0 * 0.2)
    assert store.get("qcom_npu_utilization_ratio") == pytest.approx(0.75)  # mean of the batch
    assert store.get("qcom_npu_clock_hertz") is None  # first clock sample is the baseline too


def test_a_stall_counts_one_sampling_period():
    store = Store()
    b = npu_backend(store)
    b.on_samples([Sample(0, 0, 0.0)])
    b.on_samples([Sample(0, 60_000_000_000, 100.0)])  # 60 s gap: suspend or a stuck backend
    assert store.get("qcom_npu_busy_seconds_total") == pytest.approx(0.2)


def test_thermal_domains():
    store = Store()
    b = QcPerfBackend(store, BACKEND_LINUX_THERMAL, 1000)
    b.capability = Capability(0, "thermal", {0: Metric(0, "NPU Temperature", "", "deg C"), 19: Metric(19, "NPU Cooling", "", "%")}, [], [])
    b._declare()
    b.on_samples([Sample(0, 0, 30.0), Sample(19, 0, 0.0)])
    b.on_samples([Sample(0, 1, 36.5), Sample(19, 1, 25.0)])
    assert store.get("qcom_thermal_domain_celsius", domain="npu") == 36.5
    assert store.get("qcom_thermal_domain_cooling_ratio", domain="npu") == 0.25


def test_hwmon_power_energy_and_peak(tmp_path):
    hw = tmp_path / "hwmon3"
    hw.mkdir()
    (hw / "name").write_text("ina232\n")
    (hw / "power1_input").write_text("10000000\n")  # 10 W in microwatts
    (tmp_path / "hwmon0").mkdir()
    (tmp_path / "hwmon0" / "name").write_text("cpu_thermal\n")  # no power input: ignored
    store = Store()
    p = HwmonPower(store, 0.25, 15.0, root=str(tmp_path))
    assert [(c, s) for c, s, _ in p.sensors] == [("ina232", "power1")]
    p.sample_once(100.0)
    (hw / "power1_input").write_text("12000000\n")
    p.sample_once(100.25)
    p.sample_once(100.75)  # late by 0.25 s: energy uses the real gap
    labels = dict(chip="ina232", sensor="power1")
    assert store.get("qcom_hwmon_energy_joules_total", **labels) == pytest.approx(10 * 0.25 + 12 * 0.25 + 12 * 0.5)
    assert store.get("qcom_hwmon_power_peak_watts", **labels) == 12
    assert store.get("qcom_hwmon_power_watts", **labels) == 12


def test_hwmon_chip_filter(tmp_path):
    for n, name in ((0, "ina232"), (1, "other")):
        d = tmp_path / f"hwmon{n}"
        d.mkdir()
        (d / "name").write_text(name)
        (d / "power1_input").write_text("1")
        (d / "power1_label").write_text("vin")
    p = HwmonPower(Store(), 1, 1, root=str(tmp_path), chips={"ina232"})
    assert [(c, s) for c, s, _ in p.sensors] == [("ina232", "vin")]
