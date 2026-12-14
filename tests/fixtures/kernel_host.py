"""커널을 띄운다. 사용법: kernel_host.py <연결 파일> <exit|stay>

exit: 커널만 남기고 끝난다 (고아 상황). stay: 부모로 남는다.
"""
import subprocess
import sys
import time

from jupyter_client.connect import write_connection_file

path, mode = sys.argv[1:]
write_connection_file(path)
p = subprocess.Popen(
    [sys.executable, "-m", "ipykernel_launcher", "-f", path],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
)
print(p.pid, flush=True)
if mode == "stay":
    time.sleep(600)
