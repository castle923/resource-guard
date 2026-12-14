"""정답을 아는 부하. 표준 입력으로 한 줄씩 명령을 받는다."""
import ctypes
import subprocess
import sys
import time

MB = 1024**2
held = []


def cuda():
    lib = ctypes.WinDLL("nvcuda.dll")
    ctx, dev = ctypes.c_void_p(), ctypes.c_int()
    for rc in (
        lib.cuInit(0),
        lib.cuDeviceGet(ctypes.byref(dev), 0),
        lib.cuCtxCreate_v2(ctypes.byref(ctx), 0, dev),
    ):
        if rc:
            raise RuntimeError(f"CUDA error {rc}")
    return lib


gpu = None
print("ready", flush=True)
for line in sys.stdin:
    cmd, _, arg = line.strip().partition(" ")
    if cmd == "alloc":  # 지정한 MB를 할당하고 실제로 쓴다
        held.append(bytearray(b"\x01") * (int(arg) * MB))
    elif cmd == "child":  # 같은 일을 하는 자식을 띄워 할당시킨다
        c = subprocess.Popen([sys.executable, __file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        c.stdout.readline()
        held.append(c)
    elif cmd == "child_alloc":
        held[-1].stdin.write(f"alloc {arg}\n")
        held[-1].stdin.flush()
        held[-1].stdout.readline()
    elif cmd == "duty":  # "비율 초": 자기 CPU 시간을 기준으로 부하를 만든다
        ratio, secs = map(float, arg.split())
        print("started", flush=True)
        w0, c0 = time.perf_counter(), time.process_time()
        while (w := time.perf_counter() - w0) < secs:
            if time.process_time() - c0 < w * ratio:
                for _ in range(20000):
                    pass
            else:
                time.sleep(0.005)
        print((time.process_time() - c0) / (time.perf_counter() - w0) * 100, flush=True)
        continue
    elif cmd == "cuda_init":
        gpu = cuda()
    elif cmd == "cuda_alloc":
        ptr = ctypes.c_uint64()
        rc = gpu.cuMemAlloc_v2(ctypes.byref(ptr), ctypes.c_size_t(int(arg) * MB))
        if rc:
            raise RuntimeError(f"cuMemAlloc {rc}")
        gpu.cuMemsetD8_v2(ptr, ctypes.c_ubyte(1), ctypes.c_size_t(int(arg) * MB))
        gpu.cuCtxSynchronize()
    print("ok", flush=True)
