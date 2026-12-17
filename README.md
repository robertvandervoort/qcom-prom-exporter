# qcom-prom-exporter

Prometheus exporter for Qualcomm Linux boards. It publishes what `node_exporter` cannot see:

- **Hexagon NPU (cDSP)** load, HVX and HMX use, and clock, read from the DSP's own monitor.
- **Adreno GPU** busy time and clock, on both the Qualcomm `kgsl` driver and the upstream
  `msm` driver.
- **Thermal domains**: temperature and cooling (throttling) level per domain (CPU, GPU, NPU,
  DDR, video, PMIC, ...).
- **Board power, if the board has a power sensor**: any Linux hwmon power input, sampled
  several times a second and integrated into an energy counter, so `rate()` gives the true
  mean power between scrapes, plus a recent peak. This is not a Qualcomm feature: it depends on
  the board (see below). Boards without one simply have no power metrics.

The NPU, GPU and thermal readings come from Qualcomm's open-source
[libqcperf](https://github.com/qualcomm/libqcperf) (BSD-3-Clause-Clear), loaded with ctypes.
The exporter itself is pure Python standard library: no pip packages on the board.

Why it exists: Linux has no interface for Hexagon load (Qualcomm's own docs say so; libqcperf
asks the DSP over FastRPC), and on boards running the upstream kernel the GPU's busy time is
only available as per-process DRM statistics. As of December 2026 we found no Prometheus
exporter for either.

## Status

Early. Tested only on an **Arduino Ventuno Q (Qualcomm QCS8300, Hexagon V75, Adreno 623 as Mesa names it,
upstream `msm` GPU driver), Ubuntu 24.04, kernel 6.8**. Not yet run on a `kgsl` board
(Qualcomm Linux) or on other chips.

GPU support on `msm` boards needs libqcperf with
[qualcomm/libqcperf#36](https://github.com/qualcomm/libqcperf/pull/36) (adds the `msm`
driver to its GPU backend). With stock libqcperf the GPU metrics are off on those boards
(`qcom_exporter_backend_up{backend="gpu"} 0`); everything else works.

## What is Qualcomm and what depends on the board

| Part | Where it comes from | Expected on other Qualcomm boards |
| --- | --- | --- |
| Hexagon NPU metrics | The cDSP firmware's own monitor, asked over FastRPC by libqcperf | Yes, on chips with a compute DSP and `libcdsprpc` (libqcperf reports a V81 issue upstream, #18) |
| GPU metrics | Adreno through `kgsl` sysfs (Qualcomm Linux) or the upstream `msm` driver's devfreq and DRM fdinfo | Yes, on either driver |
| Thermal domains | Linux thermal zones, grouped by libqcperf using Qualcomm's zone names | Yes; domains a board lacks are not reported |
| Board power | Whatever hwmon power sensor the board maker fitted. On the Ventuno Q: a TI INA232 on the 20 V input | Board-specific; many boards have none |

Nothing needs a desktop: no display server, GNOME or X is used or assumed.

## Metrics

| Metric | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `qcom_npu_utilization_ratio` | gauge | 0..1 | Hexagon load: effective Q6 clock as a share of the max Q6 clock (mean of the last batch) |
| `qcom_npu_busy_seconds_total` | counter | s | The same, integrated; `rate()` gives load over any window |
| `qcom_npu_hvx_utilization_ratio`, `qcom_npu_hvx_busy_seconds_total` | gauge, counter | 0..1, s | HVX vector unit use |
| `qcom_npu_hmx_utilization_ratio`, `qcom_npu_hmx_busy_seconds_total` | gauge, counter | 0..1, s | HMX matrix unit use |
| `qcom_npu_clock_hertz` | gauge | Hz | Q6 clock, mean over the sampling window |
| `qcom_gpu_utilization_ratio`, `qcom_gpu_busy_seconds_total` | gauge, counter | 0..1, s | Adreno GPU busy share |
| `qcom_gpu_clock_hertz` | gauge | Hz | GPU clock (on `msm`, the last set clock while the GPU is suspended) |
| `qcom_gpu_clock_max_hertz` | gauge | Hz | Highest GPU clock allowed now (devfreq `max_freq`; thermal limits lower it) |
| `qcom_gpu_powered_seconds_total` | counter | s | Time the GPU was powered (runtime PM) |
| `qcom_gpu_clients` | gauge | | Open DRM clients on the GPU (`msm` only) |
| `qcom_gpu_resident_memory_bytes` | gauge | bytes | GPU buffer memory resident for all DRM clients (`msm` only) |
| `qcom_thermal_domain_celsius{domain}` | gauge | °C | Temperature of a thermal domain |
| `qcom_thermal_domain_cooling_ratio{domain}` | gauge | 0..1 | Cooling (throttling) level of a domain |
| `qcom_hwmon_energy_joules_total{chip,sensor}` | counter | J | Energy through a hwmon power sensor; `rate()` gives mean watts |
| `qcom_hwmon_power_watts{chip,sensor}` | gauge | W | Last power reading |
| `qcom_hwmon_power_peak_watts{chip,sensor}` | gauge | W | Highest sample in the peak window (default 15 s) |
| `qcom_exporter_backend_up{backend}` | gauge | 0/1 | libqcperf backend connected and streaming |
| `qcom_exporter_samples_total{backend}` | counter | | Samples received per backend |
| `qcom_exporter_backend_restarts_total{backend}` | counter | | Backend restarted because its samples stopped (for example a DSP restart) |
| `qcom_exporter_cpu_seconds_total` | counter | s | The exporter's own CPU time |
| `qcom_exporter_info{version,libqcperf}` | gauge | | Version and the libqcperf file loaded |

Each metric's first sample after start only sets a baseline: the NPU's first answer averages
over an unknown time before the exporter started.

A backend that cannot start (the DSP is not up yet at boot, say) is retried after 30 s, then
with the wait doubling up to 16 minutes. A backend whose samples stop for 10 s (or three
streaming periods) is stopped and started again. The GPU max clock, powered time and DRM client
figures come from sysfs and `/proc` directly, every 5 s (`--gpu-device-interval`), not from
libqcperf.

## Install

1. Build libqcperf on the board (shared library). Natively on the board, leave out
   `TARGET_ARCH` (that option selects a cross toolchain):

   ```bash
   git clone --recursive https://github.com/qualcomm/libqcperf.git && cd libqcperf
   cmake -S qcperf -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DProjectVersion=0.1.0.0 \
     -DBACKENDS="NPU;GPU;THERMAL" -DBUILD_SHARED=ON \
     -DFASTRPC_LIBRARY=/usr/lib/aarch64-linux-gnu/libcdsprpc.so
   cmake --build build
   sudo install -m 0644 build/libqcperfCore.so /usr/local/lib/
   ```

   Needs `cmake`, `ninja-build`, a C compiler and the board's FastRPC library (`libcdsprpc`;
   the path above is Ubuntu's Qualcomm package, other images keep it elsewhere).

2. Install the exporter and its service:

   ```bash
   sudo pip install --break-system-packages .   # or: pipx install .
   sudo install -m 0644 systemd/qcom-prom-exporter.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now qcom-prom-exporter
   curl -s localhost:10065/metrics
   ```

   Or run from the source tree: `sudo PYTHONPATH=src python3 -m qcom_prom_exporter --library /usr/local/lib/libqcperfCore.so`.

3. Scrape it:

   ```yaml
   scrape_configs:
     - job_name: qcom
       static_configs:
         - targets: ["board.local:10065"]
   ```

   Or add `--textfile /var/lib/node_exporter/textfile_collector/qcom.prom` (and `--listen ''`)
   to have `node_exporter` serve the metrics instead.

4. Import `grafana/qcom-board.json` into Grafana.

Run it as root. Without root the GPU reader only sees the exporter's own processes, so GPU
busy reads near 0; libqcperf logs a warning when that happens.

Options: `qcom-prom-exporter --help`. Sampling periods per backend (`--npu-sampling-ms`,
`--gpu-sampling-ms`, `--thermal-sampling-ms`), `--no-npu/--no-gpu/--no-thermal/--no-power`,
`--hwmon-chip NAME` to pick power sensors, `--power-interval`. `kill -USR1 <pid>` prints every
thread's stack.

## Measured on the Ventuno Q

All measured on one board, 2026-12-16, with the defaults (NPU and GPU sampled every 200 ms,
thermal every 1 s, power 4 times a second), running as root on Ubuntu 24.04 with its GNOME
login session still running (398-412 processes, of which GNOME's login session was 42 processes
and about 30% of all open files). A headless board has fewer files for the GPU reader to scan,
so its GPU cost should be lower; not yet measured headless.

| Check | Result |
| --- | --- |
| Exporter CPU, everything on (120 s) | 2.1% of one core |
| Same, per part (40 s each) | NPU 0.3%, GPU 1.6%, thermal 0.3% (at 1 s), power 0.3% |
| GPU busy against a test load's own timing (`glDispatchCompute` + `glFinish` duty cycle) at 25 / 50 / 75 / 100% | 22.5 / 48.2 / 72.2 / 96.4%; the load's own figure includes CPU-side submit time, so it reads a little high |
| GPU program that starts after the exporter | counted from its first second |
| NPU load during a Hexagon memory-read test that keeps the DSP about 87% busy for 4.7 s | 66.7% over the 6.1 s window around it (4.1 s busy, as expected) |
| Board power against a separate service integrating the same INA232 | same within the noise when idle |
| Shutdown on SIGTERM | clean, 8 of 8 |
| Stop and restart each libqcperf backend (NPU, GPU, thermal) 3 times in one process | same sample count every run |

Most of the GPU reader's cost is finding DRM clients: listing every process's open files costs
10-19 ms of CPU per pass as root here. libqcperf does that pass only once a second, looks only
at the processes in the DRM debugfs client lists when it can read them, and re-reads just the
known clients' statistics in between.

## Development

```bash
QCPERF_SRC=/path/to/libqcperf/qcperf python3 -m pytest -q
```

`QCPERF_SRC` lets the tests compile a check that the ctypes structs match libqcperf's C header.

## License

MIT. libqcperf is BSD-3-Clause-Clear and is not included here.
