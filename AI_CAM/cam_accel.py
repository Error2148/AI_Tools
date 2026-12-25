"""Select a YOLOX backend once, using the first real input and verified ONNX bytes."""

import sys
from itertools import count
from time import perf_counter

import cv2
import numpy as np

_CPU = "OpenCV CPU"
_DML = "DmlExecutionProvider"


def _adapters():
    """DirectML device_id is the original DXGI EnumAdapters1 index, including gaps."""
    import ctypes as c
    from uuid import UUID

    class AdapterDesc(c.Structure):  # DXGI_ADAPTER_DESC1
        _fields_ = [("name", c.c_wchar * 128), ("vendor", c.c_uint), ("device", c.c_uint),
                    ("subsystem", c.c_uint), ("revision", c.c_uint), ("memory", c.c_size_t * 3),
                    ("luid", c.c_uint * 2), ("flags", c.c_uint)]

    create = c.WinDLL("dxgi.dll").CreateDXGIFactory1
    create.argtypes = (c.c_void_p, c.POINTER(c.c_void_p))
    create.restype = c.c_long
    iid = UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le  # IDXGIFactory1
    enum = c.WINFUNCTYPE(c.c_long, c.c_uint, c.POINTER(c.c_void_p))(12, "EnumAdapters1")
    get_desc = c.WINFUNCTYPE(c.c_long, c.POINTER(AdapterDesc))(10, "GetDesc1")
    release = c.WINFUNCTYPE(c.c_ulong)(2, "Release")
    factory, adapter, desc = c.c_void_p(), c.c_void_p(), AdapterDesc()
    devices = []
    if create(iid, c.byref(factory)) != 0:
        return devices
    try:
        for index in count():
            if enum(factory, index, c.byref(adapter)) != 0:
                break
            try:
                if get_desc(adapter, c.byref(desc)) != 0:
                    continue
                # WARP can be the primary display without DXGI_ADAPTER_FLAG_SOFTWARE.
                if desc.flags & 3 or (desc.vendor, desc.device) == (0x1414, 0x8C):
                    continue
                devices.append((index, desc.name.strip()))
            finally:
                release(adapter)
    finally:
        release(factory)
    return devices


def _directml():
    if sys.platform != "win32":
        return None
    try:
        devices = _adapters()
        if not devices:
            return None
        import onnxruntime as ort
        from onnxruntime.capi import _pybind_state as api

        if _DML not in ort.get_available_providers() or not hasattr(ort.InferenceSession, "get_provider_graph_assignment_info"):
            return None
        # ORT's native errors have no common base other than Exception.
        errors = (OSError, RuntimeError, ValueError, MemoryError, api.Fail, api.EPFail, api.EngineError,
                  api.InvalidArgument, api.RuntimeException, api.NotImplemented, api.InvalidGraph, api.NotFound)
        return ort, devices, errors
    except (ImportError, OSError, AttributeError, RuntimeError, ValueError):
        return None


def _opencv(weights):
    # Parse the verified bytes directly, including on Windows with a Unicode user path.
    net = cv2.dnn.readNetFromONNX(np.frombuffer(weights, np.uint8))
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)

    def run(blob):
        net.setInput(blob)
        return net.forward()

    return run


def _measure(run, blob):
    run(blob)  # Exclude first-use graph compilation and allocation on both backends.
    samples = []
    for _ in range(3):
        start = perf_counter()
        output = run(blob)  # Includes transfer back to a CPU array for decoding.
        samples.append(perf_counter() - start)
    return sorted(samples)[1], output


def _candidate(ort, index, weights, blob, reference, limit):
    options = ort.SessionOptions()
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.enable_mem_pattern = False
    options.intra_op_num_threads = 1
    options.add_session_config_entry("session.record_ep_graph_assignment_info", "1")
    session = ort.InferenceSession(weights, sess_options=options, providers=[(_DML, {"device_id": index})],
                                   enable_fallback=False)
    # Registration alone does not imply that any model nodes actually ran on DirectML.
    if _DML not in session.get_providers() or not any(
            part.ep_name == _DML for part in session.get_provider_graph_assignment_info()):
        return None
    name = session.get_inputs()[0].name

    def run(data):
        return session.run(None, {name: data})[0]

    elapsed, output = _measure(run, blob)
    if elapsed >= limit or output.shape != reference.shape or output.dtype != reference.dtype:
        return None
    # Reject corrupt or non-finite output, allowing for GPU floating-point differences.
    if cv2.norm(output, reference, cv2.NORM_L2 | cv2.NORM_RELATIVE) < 0.01:
        return elapsed, run, output
    return None


class Network:
    """One serialized network. Retain only the winning engine after calibration."""

    def __init__(self, weights):
        self._weights = weights
        self._cpu = _opencv(weights)
        self._gpu = None
        self.backend = None

    def _select(self, blob):
        self.backend = _CPU
        runtime = _directml()
        if runtime is None:
            self._weights = None
            return self._cpu(blob)
        ort, devices, self._errors = runtime
        elapsed, reference = _measure(self._cpu, blob)
        limit, output = elapsed, reference
        for index, name in devices:
            try:
                candidate = _candidate(ort, index, self._weights, blob, reference, limit)
            except self._errors:
                continue
            if candidate is not None:
                limit, self._gpu, output = candidate
                self.backend = f"DirectML: {name}"
        if self._gpu is None:
            self._weights = None
        else:
            self._cpu = None  # ORT already holds the same immutable bytes needed for recovery.
        return output

    def forward(self, blob):
        if self.backend is None:
            return self._select(blob)
        if self._gpu is not None:
            try:
                return self._gpu(blob)
            except self._errors:
                # Retry this very frame on CPU and stay there, including future preview jobs.
                self._gpu = None
                self._cpu = _opencv(self._weights)
                self._weights = None
                self.backend = _CPU
        return self._cpu(blob)
