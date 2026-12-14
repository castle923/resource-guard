"""GPU 조회. 전체 값은 NVML, 프로세스별 값은 Windows 성능 카운터에서 읽는다."""

from __future__ import annotations

import ctypes
import re
import sys
from ctypes import wintypes


def devices() -> list[dict] | None:
    """GPU 전체 사용량. NVIDIA GPU나 드라이버가 없으면 None."""
    try:
        import pynvml as nv

        nv.nvmlInit()
    except Exception:
        return None
    try:
        out = []
        for i in range(nv.nvmlDeviceGetCount()):
            h = nv.nvmlDeviceGetHandleByIndex(i)
            mem = nv.nvmlDeviceGetMemoryInfo(h)
            try:
                util = nv.nvmlDeviceGetUtilizationRates(h).gpu
            except nv.NVMLError:
                util = None
            name = nv.nvmlDeviceGetName(h)
            out.append(
                {
                    "index": i,
                    "name": name.decode() if isinstance(name, bytes) else name,
                    "used_bytes": mem.used,
                    "total_bytes": mem.total,
                    "utilization_percent": util,
                }
            )
        return out
    except nv.NVMLError:
        return None
    finally:
        nv.nvmlShutdown()


class _Value(ctypes.Structure):
    _fields_ = [("status", ctypes.c_uint32), ("large", ctypes.c_longlong)]


class _Item(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("value", _Value)]


_PDH_MORE_DATA = 0x800007D2
_PDH_FMT_LARGE = 0x400
_PID = re.compile(r"^pid_(\d+)_")


def process_memory() -> dict[int, int] | None:
    """PID별 전용 VRAM. 합계가 실제보다 클 수 있어 추세 확인용으로만 쓴다."""
    if sys.platform != "win32":
        return None
    try:
        pdh = ctypes.WinDLL("pdh")
    except OSError:
        return None
    for name in (
        "PdhOpenQueryW",
        "PdhAddEnglishCounterW",
        "PdhCollectQueryData",
        "PdhGetFormattedCounterArrayW",
        "PdhCloseQuery",
    ):
        getattr(pdh, name).restype = ctypes.c_uint32
    handle_p = ctypes.POINTER(wintypes.HANDLE)
    pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, handle_p]
    pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, handle_p]
    pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
    pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
    dword_p = ctypes.POINTER(wintypes.DWORD)
    pdh.PdhGetFormattedCounterArrayW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, dword_p, dword_p, ctypes.c_void_p,
    ]

    query, counter = wintypes.HANDLE(), wintypes.HANDLE()
    if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)):
        return None
    try:
        path = r"\GPU Process Memory(*)\Dedicated Usage"
        if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)):
            return None
        if pdh.PdhCollectQueryData(query):
            return None
        # 크기를 묻는 사이에 프로세스가 늘 수 있어 몇 번 다시 시도한다.
        for _ in range(3):
            size, count = wintypes.DWORD(0), wintypes.DWORD(0)
            rc = pdh.PdhGetFormattedCounterArrayW(
                counter, _PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), None
            )
            if rc != _PDH_MORE_DATA:
                return None
            buf = ctypes.create_string_buffer(size.value)
            rc = pdh.PdhGetFormattedCounterArrayW(
                counter, _PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), buf
            )
            if rc == _PDH_MORE_DATA:
                continue
            if rc:
                return None
            out: dict[int, int] = {}
            for item in ctypes.cast(buf, ctypes.POINTER(_Item))[: count.value]:
                m = _PID.match(item.name or "")
                if m and item.value.status in (0, 1):
                    pid = int(m.group(1))
                    out[pid] = out.get(pid, 0) + item.value.large
            return out
        return None
    finally:
        pdh.PdhCloseQuery(query)
