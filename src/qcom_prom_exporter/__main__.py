"""qcom-prom-exporter: serve /metrics over HTTP and/or write a node_exporter textfile."""

from __future__ import annotations

import argparse
import faulthandler
import logging
import os
import resource
import signal
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .collectors import GpuDevice, HwmonPower, QcPerfBackend
from .metrics import Store
from .qcperf import BACKEND_DSP_NPU, BACKEND_LINUX_THERMAL, BACKEND_QCOM_LINUX_GPU, QcPerf

log = logging.getLogger("qcom_prom_exporter")

WATCHDOG_S = 5.0  # how often stalled or failed libqcperf backends are checked


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="qcom-prom-exporter", description=__doc__)
    p.add_argument("--listen", default="0.0.0.0:10065", help="HTTP address for /metrics; empty to disable (default %(default)s)")
    p.add_argument("--textfile", default="", help="also write this .prom file for node_exporter's textfile collector")
    p.add_argument("--textfile-interval", type=float, default=5.0, help="seconds between textfile writes (default %(default)s)")
    p.add_argument("--library", default=os.environ.get("QCPERF_LIBRARY", ""), help="path to libqcperfCore.so (default: search the library path)")
    p.add_argument("--npu-sampling-ms", type=int, default=200, help="NPU sampling period; the nearest value libqcperf supports is used (default %(default)s)")
    p.add_argument("--gpu-sampling-ms", type=int, default=200, help="GPU sampling period (default %(default)s)")
    p.add_argument("--thermal-sampling-ms", type=int, default=1000, help="thermal sampling period (default %(default)s)")
    p.add_argument("--streaming-ms", type=int, default=1000, help="how often libqcperf hands samples to the exporter (default %(default)s)")
    p.add_argument("--power-interval", type=float, default=0.25, help="seconds between hwmon power samples (default %(default)s)")
    p.add_argument("--power-peak-window", type=float, default=15.0, help="window for the peak power gauge, seconds (default %(default)s)")
    p.add_argument("--hwmon-chip", action="append", default=[], help="only these hwmon chip names for power (repeatable; default all with power inputs)")
    p.add_argument("--no-npu", action="store_true", help="skip the Hexagon NPU backend")
    p.add_argument("--no-gpu", action="store_true", help="skip the Adreno GPU backend")
    p.add_argument("--no-thermal", action="store_true", help="skip the thermal domain backend")
    p.add_argument("--no-power", action="store_true", help="skip hwmon power")
    p.add_argument("--gpu-device-interval", type=float, default=5.0, help="seconds between reads of GPU max clock, powered time and DRM clients (default %(default)s)")
    p.add_argument("--no-gpu-device", action="store_true", help="skip GPU max clock, powered time and DRM client memory")
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


def serve(store: Store, address: str) -> ThreadingHTTPServer:
    host, _, port = address.rpartition(":")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            if self.path.split("?")[0] != "/metrics":
                self.send_response(302 if self.path == "/" else 404)
                self.send_header("Location", "/metrics")
                self.end_headers()
                return
            body = render_with_self(store).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            log.debug("http: " + fmt, *args)

    server = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    log.info("serving /metrics on %s", address)
    return server


def render_with_self(store: Store) -> str:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    store.set("qcom_exporter_cpu_seconds_total", usage.ru_utime + usage.ru_stime)
    return store.render()


def write_textfile(store: Store, path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".qcom-prom-exporter.", dir=directory)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(render_with_self(store))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)  # node_exporter never sees a half-written file
    except OSError:
        os.unlink(tmp)
        raise


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    faulthandler.register(signal.SIGUSR1)  # kill -USR1 <pid> prints every thread's stack
    # Block SIGTERM and SIGINT before any thread starts (libqcperf's threads inherit the mask) and
    # take them with sigtimedwait below. A Python handler that set an Event could deadlock if the
    # signal landed while the main thread held that Event's lock.
    stop_signals = {signal.SIGTERM, signal.SIGINT}
    signal.pthread_sigmask(signal.SIG_BLOCK, stop_signals)
    store = Store()
    store.family("qcom_exporter_info", "gauge", "Exporter version and the libqcperf library it loaded")
    store.family("qcom_exporter_cpu_seconds_total", "counter", "CPU time used by the exporter process, user plus system")

    qcperf = None
    backends = []
    wanted = [
        (BACKEND_DSP_NPU, args.no_npu, args.npu_sampling_ms),
        (BACKEND_QCOM_LINUX_GPU, args.no_gpu, args.gpu_sampling_ms),
        (BACKEND_LINUX_THERMAL, args.no_thermal, args.thermal_sampling_ms),
    ]
    if not all(skip for _, skip, _ in wanted):
        try:
            qcperf = QcPerf(args.library or None)
        except OSError as exc:
            log.error("libqcperf not loaded (%s): NPU, GPU and thermal metrics are off", exc)
    for backend_id, skip, sampling_ms in wanted:
        if qcperf and not skip:
            backend = QcPerfBackend(store, backend_id, sampling_ms)
            backend.start(qcperf, args.streaming_ms)
            backends.append(backend)
    store.set("qcom_exporter_info", 1, version=__version__, libqcperf=qcperf.library_path if qcperf else "")

    power = None
    if not args.no_power:
        power = HwmonPower(store, args.power_interval, args.power_peak_window, chips=set(args.hwmon_chip) or None)
        log.info("hwmon power sensors: %s", ", ".join(f"{c}/{s}" for c, s, _ in power.sensors) or "none")
        if power.sensors:
            power.start()

    gpu_device = None
    if not args.no_gpu_device:
        gpu_device = GpuDevice(store, args.gpu_device_interval)
        log.info("GPU devfreq: %s", gpu_device.devfreq or "none")
        gpu_device.start()

    server = serve(store, args.listen) if args.listen else None
    tick = min(args.textfile_interval, WATCHDOG_S) if args.textfile else WATCHDOG_S
    while signal.sigtimedwait(stop_signals, tick) is None:
        now = time.monotonic()
        for backend in backends:
            backend.check(qcperf, now)
        if args.textfile:
            try:
                write_textfile(store, args.textfile)
            except OSError as exc:
                log.warning("textfile %s: %s", args.textfile, exc)

    if server:
        server.shutdown()
    if power:
        power.stop()
    if gpu_device:
        gpu_device.stop()
    if qcperf:
        qcperf.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
