"""Root-only, one request from SSH stdin to the owner's local process."""
import json
import os
from pathlib import Path
import resource
import socket
import sys
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
try:
    if os.getuid()!=0 or not Path('/etc/mcore-live983/KILL').is_file():raise PermissionError()
    data=sys.stdin.buffer.readline(4096)
    if not data.endswith(b'\n'):raise ValueError()
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(4)
        channel.connect('/run/mcore-private983/control.sock')
        channel.sendall(data)
        reply=json.loads(channel.makefile('rb').readline(4096))
        print(json.dumps(reply))
except BaseException:sys.exit('Private session unavailable. Orders locked.')
