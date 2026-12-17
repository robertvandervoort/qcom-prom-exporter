"""The ctypes structs must match libqcperf's C layout; checked against offsetof() from the header
when a C compiler and the libqcperf sources are present (QCPERF_SRC=<libqcperf>/qcperf)."""

import ctypes
import os
import shutil
import subprocess

import pytest

from qcom_prom_exporter import qcperf as q

SRC = os.environ.get("QCPERF_SRC")
CHECKS = [
    ("struct QcPerfGenericType", q.GenericType, ["data_type", "uint64_value", "double_value", "string_value", "string_value_len"]),
    ("struct QcPerfMetricResponse", q.MetricResponse, ["timestamp", "metric_id", "metric_value"]),
    ("struct QcPerfData", q.Data, ["metric_response", "metric_response_len"]),
    ("struct QcPerfMessage", q.Message, ["message", "message_length", "message_level"]),
    ("struct QcPerfMetricInfo", q.MetricInfo, ["metric_name", "metric_description", "metric_unit", "metric_unit_len"]),
    ("struct QcPerfCapabilityInfo", q.CapabilityInfo, ["metric_ids_list", "metric_ids_list_len", "streaming_rate", "sampling_rate", "sampling_rate_len"]),
    ("struct QcPerfBackendInfo", q.BackendInfo, ["capabilities_list", "capabilities_list_length"]),
    ("struct QcPerfRequest", q.Request, ["streaming_rate", "sampling_rate"]),
]


@pytest.mark.skipif(not SRC or not shutil.which("cc"), reason="set QCPERF_SRC to libqcperf's qcperf/ folder")
def test_struct_layout_matches_header(tmp_path):
    body = ['#include <stdio.h>', '#include <stddef.h>', '#include "qcperf_common.h"', "int main(void) {"]
    for cname, _, fields in CHECKS:
        body.append(f'printf("%zu\\n", sizeof({cname}));')
        body += [f'printf("%zu\\n", offsetof({cname}, {f}));' for f in fields]
    body.append("return 0; }")
    c = tmp_path / "layout.c"
    c.write_text("\n".join(body))
    exe = tmp_path / "layout"
    subprocess.run(["cc", "-I", f"{SRC}/core/inc", "-I", f"{SRC}/backends/inc", "-o", str(exe), str(c)], check=True)
    got = [int(x) for x in subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout.split()]
    want = []
    for _, cls, fields in CHECKS:
        want.append(ctypes.sizeof(cls))
        want += [getattr(cls, f).offset for f in fields]
    assert got == want
