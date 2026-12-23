"""Keep the dashboard alive while the Windows launcher owns the input pipe."""
import os
import subprocess
import sys
import threading

server = subprocess.Popen(["./scripts/dashboard"], stdin=subprocess.DEVNULL)


def on_close():
    try:
        os.read(0, 1)
    finally:
        if server.poll() is None:
            server.terminate()


threading.Thread(target=on_close, daemon=True).start()
sys.exit(server.wait())
