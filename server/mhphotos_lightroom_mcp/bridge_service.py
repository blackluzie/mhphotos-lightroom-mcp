"""Keep the existing Classic plugin heartbeat connected; never enqueue commands."""
import json
import os
import signal
import threading
from pathlib import Path

from . import private_files
from .bridge import Bridge


def main():
    path = Path.home() / '.mhphotos-lightroom-mcp/bridge.json'
    fd = private_files.open_nofollow(path)
    with os.fdopen(fd) as f:
        info = os.fstat(f.fileno())
        if not private_files.is_private_file(info, path):
            raise ValueError('Bridge config must be owner-controlled, mode 600')
        config = json.loads(f.read(4096))
    if config.get('url') != 'http://127.0.0.1:47831':
        raise ValueError('Unexpected bridge URL; refusing to change existing configuration')
    token = config.get('token', '')
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError('Invalid bridge token')
    stopped = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    bridge = Bridge(token=token, port=47831, reconnect_wait=60.0)
    bridge.start()
    print('Classic heartbeat bridge listening on loopback:47831; no command producer', flush=True)
    try:
        stopped.wait()
    finally:
        bridge.stop()


if __name__ == '__main__':
    main()
