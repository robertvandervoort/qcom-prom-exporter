"""ctypes binding for Qualcomm's libqcperf (github.com/qualcomm/libqcperf, BSD-3-Clause-Clear).

Only the calls the exporter needs: init, connect a backend, read its capabilities, set a
data callback, start and stop streaming. The structs mirror qcperf/core/inc/qcperf_common.h.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import threading
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger(__name__)

# enum QcPerfBackendId (qcperf/backends/inc/qcperf_backend_enum.h)
BACKEND_DSP_NPU = 2
BACKEND_LINUX_THERMAL = 6
BACKEND_QCOM_LINUX_GPU = 7

# enum QcPerfDataType
DATA_BOOL, DATA_UINT64, DATA_INT64, DATA_DOUBLE, DATA_STRING = range(5)

# enum QcPerfMessageLevel
MESSAGE_LEVELS = {0: logging.DEBUG, 1: logging.INFO, 2: logging.WARNING, 3: logging.ERROR}

METRIC_NAME_MAX_LEN = 64
MAX_METRIC_DESCRIPTION_LEN = 256
MAX_METRIC_UNIT_LEN = 16
CAPABILITY_NAME_MAX_LEN = 64
MAX_RATES = 32


RC_CALLBACK_ALREADY_SET = 14  # QC_PERF_RETURN_CODE_CALLBACK_ALREADY_SET


class GenericType(ctypes.Structure):
    _fields_ = [
        ("data_type", ctypes.c_int),
        ("bool_value", ctypes.c_bool),
        ("uint64_value", ctypes.c_uint64),
        ("int64_value", ctypes.c_int64),
        ("double_value", ctypes.c_double),
        ("string_value", ctypes.c_char_p),
        ("string_value_len", ctypes.c_size_t),
    ]

    def value(self) -> float | None:
        if self.data_type == DATA_DOUBLE:
            return self.double_value
        if self.data_type == DATA_UINT64:
            return float(self.uint64_value)
        if self.data_type == DATA_INT64:
            return float(self.int64_value)
        if self.data_type == DATA_BOOL:
            return 1.0 if self.bool_value else 0.0
        return None


class MetricResponse(ctypes.Structure):
    _fields_ = [("timestamp", ctypes.c_uint64), ("metric_id", ctypes.c_uint16), ("metric_value", GenericType)]


class Data(ctypes.Structure):
    _fields_ = [
        ("backend_id", ctypes.c_uint8),
        ("capability_id", ctypes.c_uint8),
        ("metric_response", ctypes.POINTER(MetricResponse)),
        ("metric_response_len", ctypes.c_uint32),
    ]


class Message(ctypes.Structure):
    _fields_ = [
        ("backend_id", ctypes.c_uint8),
        ("capability_id", ctypes.c_uint8),
        ("message", ctypes.c_char_p),
        ("message_length", ctypes.c_size_t),
        ("message_level", ctypes.c_int),
    ]


class MetricInfo(ctypes.Structure):
    _fields_ = [
        ("metric_id", ctypes.c_uint16),
        ("metric_name", ctypes.c_char * METRIC_NAME_MAX_LEN),
        ("metric_name_len", ctypes.c_size_t),
        ("metric_description", ctypes.c_char * MAX_METRIC_DESCRIPTION_LEN),
        ("metric_description_len", ctypes.c_size_t),
        ("metric_unit", ctypes.c_char * MAX_METRIC_UNIT_LEN),
        ("metric_unit_len", ctypes.c_size_t),
    ]


class CapabilityInfo(ctypes.Structure):
    _fields_ = [
        ("capability_id", ctypes.c_uint8),
        ("capability_name", ctypes.c_char * CAPABILITY_NAME_MAX_LEN),
        ("capability_name_len", ctypes.c_size_t),
        ("metric_ids_list", ctypes.POINTER(MetricInfo)),
        ("metric_ids_list_len", ctypes.c_uint8),
        ("streaming_rate", ctypes.c_uint16 * MAX_RATES),
        ("streaming_rate_len", ctypes.c_uint8),
        ("sampling_rate", ctypes.c_uint16 * MAX_RATES),
        ("sampling_rate_len", ctypes.c_uint8),
    ]


class BackendInfo(ctypes.Structure):
    _fields_ = [
        ("backend_id", ctypes.c_uint8),
        ("capabilities_list", ctypes.POINTER(CapabilityInfo)),
        ("capabilities_list_length", ctypes.c_uint8),
    ]


class Request(ctypes.Structure):
    _fields_ = [("capability_id", ctypes.c_uint8), ("streaming_rate", ctypes.c_uint16), ("sampling_rate", ctypes.c_uint16)]


DATA_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(Data))
MESSAGE_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(Message))


@dataclass
class Metric:
    metric_id: int
    name: str
    description: str
    unit: str


@dataclass
class Capability:
    capability_id: int
    name: str
    metrics: dict[int, Metric]
    streaming_rates: list[int]
    sampling_rates: list[int]


@dataclass
class Sample:
    """One metric value from a backend: timestamp in ns (the backend's monotonic clock)."""

    metric_id: int
    timestamp_ns: int
    value: float


@dataclass
class Session:
    backend_id: int
    capability: Capability
    request: Request
    callbacks: list = field(default_factory=list)  # keeps the ctypes callbacks alive


class QcPerf:
    """One libqcperf instance; backends stream samples to Python callbacks on libqcperf's threads."""

    def __init__(self, library: str | None = None) -> None:
        path = library or ctypes.util.find_library("qcperfCore") or "libqcperfCore.so"
        self._lib = ctypes.CDLL(path)
        self._lib.qcperf_connect_backend.argtypes = [ctypes.c_int, MESSAGE_CALLBACK]
        self._lib.qcperf_get_capabilities_info.argtypes = [ctypes.c_int, ctypes.POINTER(BackendInfo)]
        self._lib.qcperf_set_data_callback.argtypes = [ctypes.c_int, DATA_CALLBACK]
        self._lib.qcperf_start.argtypes = [ctypes.c_int, ctypes.POINTER(Request)]
        self._lib.qcperf_stop.argtypes = [ctypes.c_int, ctypes.POINTER(Request)]
        self._lib.qcperf_disconnect_backend.argtypes = [ctypes.c_int]
        self._sessions: dict[int, Session] = {}
        self._lock = threading.Lock()
        # One data callback per backend for the life of the process. libqcperf's NPU and GPU
        # backends keep their callback after disconnect and refuse a second one
        # (CALLBACK_ALREADY_SET), so a restarted backend reuses the first and we swap the handler.
        self._handlers: dict[int, list] = {}
        self._keep: list = []  # message callbacks libqcperf may still hold
        rc = self._lib.qcperf_init()
        if rc != 0:
            raise OSError(f"qcperf_init failed ({rc})")
        self.library_path = path

    def _message_callback(self, backend_id: int) -> MESSAGE_CALLBACK:
        def on_message(msg_ptr):
            msg = msg_ptr.contents
            text = (msg.message or b"")[: msg.message_length].decode(errors="replace")
            log.log(MESSAGE_LEVELS.get(msg.message_level, logging.INFO), "libqcperf backend %d: %s", backend_id, text)
            return 0

        return MESSAGE_CALLBACK(on_message)

    def start(self, backend_id: int, on_samples: Callable[[list[Sample]], None], sampling_ms: int, streaming_ms: int, capability_id: int = 0) -> Capability:
        """Connect a backend and stream one capability to on_samples. Raises OSError if it cannot."""
        msg_cb = self._message_callback(backend_id)
        rc = self._lib.qcperf_connect_backend(backend_id, msg_cb)
        if rc != 0:
            raise OSError(f"backend {backend_id}: connect failed ({rc})")
        info = BackendInfo()
        rc = self._lib.qcperf_get_capabilities_info(backend_id, ctypes.byref(info))
        if rc != 0:
            self._lib.qcperf_disconnect_backend(backend_id)
            raise OSError(f"backend {backend_id}: capabilities failed ({rc})")
        capability = None
        for i in range(info.capabilities_list_length):
            cap = info.capabilities_list[i]
            if cap.capability_id == capability_id:
                metrics = {}
                for j in range(cap.metric_ids_list_len):
                    m = cap.metric_ids_list[j]
                    metrics[m.metric_id] = Metric(m.metric_id, m.metric_name.decode(), m.metric_description.decode(), m.metric_unit.decode())
                capability = Capability(
                    cap.capability_id,
                    cap.capability_name.decode(),
                    metrics,
                    list(cap.streaming_rate[: cap.streaming_rate_len]),
                    list(cap.sampling_rate[: cap.sampling_rate_len]),
                )
        if capability is None:
            self._lib.qcperf_disconnect_backend(backend_id)
            raise OSError(f"backend {backend_id}: no capability {capability_id}")

        sampling = nearest(capability.sampling_rates, sampling_ms)
        streaming = nearest(capability.streaming_rates, streaming_ms)

        entry = self._handlers.get(backend_id)
        if entry is None:
            holder: list = [on_samples]

            def on_data(data_ptr):
                data = data_ptr.contents
                samples = []
                for k in range(data.metric_response_len):
                    r = data.metric_response[k]
                    v = r.metric_value.value()
                    if v is not None:
                        samples.append(Sample(r.metric_id, r.timestamp, v))
                try:
                    holder[0](samples)
                except Exception:  # a bug in the exporter must not unwind into C
                    log.exception("backend %d: sample handler failed", backend_id)
                return 0

            entry = [holder, DATA_CALLBACK(on_data), False]
            self._handlers[backend_id] = entry
        entry[0][0] = on_samples
        data_cb = entry[1]
        rc = self._lib.qcperf_set_data_callback(backend_id, data_cb)
        if rc == RC_CALLBACK_ALREADY_SET and entry[2]:
            rc = 0  # ours, from an earlier start of this backend
        if rc == 0:
            entry[2] = True
        self._keep.append(msg_cb)
        request = Request(capability_id, streaming, sampling)
        if rc == 0:
            rc = self._lib.qcperf_start(backend_id, ctypes.byref(request))
        if rc != 0:
            self._lib.qcperf_disconnect_backend(backend_id)
            raise OSError(f"backend {backend_id}: start failed ({rc})")
        with self._lock:
            self._sessions[backend_id] = Session(backend_id, capability, request, [msg_cb, data_cb])
        log.info("backend %d (%s): sampling %d ms, streaming %d ms", backend_id, capability.name, sampling, streaming)
        return capability

    def stop(self, backend_id: int) -> None:
        """Stop and disconnect one backend, if it is running."""
        with self._lock:
            s = self._sessions.pop(backend_id, None)
        if s:
            self._lib.qcperf_stop(s.backend_id, ctypes.byref(s.request))
            self._lib.qcperf_disconnect_backend(s.backend_id)

    def stop_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            self._lib.qcperf_stop(s.backend_id, ctypes.byref(s.request))
            self._lib.qcperf_disconnect_backend(s.backend_id)
        self._lib.qcperf_deinit()


def nearest(rates: list[int], wanted: int) -> int:
    """The supported rate closest to the wanted one (ties go to the slower rate)."""
    if not rates:
        return wanted
    return min(rates, key=lambda r: (abs(r - wanted), -r))
