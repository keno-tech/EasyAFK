"""Send input to one client in order, without making other clients wait."""
from collections import deque
from concurrent.futures import Future, wait
import threading

CLOSED = {"error": "Client disconnected."}


def is_move(cmd):
    return cmd.get("action") == "move"


def is_release(cmd):
    return cmd.get("action") == "button-up" or cmd.get("down") is False


class Lane:
    def __init__(self, send):
        self.send = send
        self.items = deque()
        self.ready = threading.Condition()
        self.thread = None
        self.current = None
        self.closed = False

    def push(self, cmd):
        """Queue one input. A client that is behind skips to the newest move, but gets every press and release."""
        future = Future()
        with self.ready:
            if self.closed:
                future.set_result(CLOSED)
                return future
            if is_move(cmd) and self.items and is_move(self.items[-1][0]):
                self.items.pop()[1].set_result({"ok": True})
            self.items.append((cmd, future))
            if self.thread is None:
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()
            self.ready.notify()
        return future

    def settle(self, timeout):
        """Skip waiting input but still let go of keys and buttons. Returns when that is done."""
        with self.ready:
            skipped = [future for cmd, future in self.items if not is_release(cmd)]
            self.items = deque(item for item in self.items if is_release(item[0]))
            left = [future for _, future in self.items]
            if self.current is not None:
                left.append(self.current)
        for future in skipped:
            future.set_result({"ok": True})
        wait(left, timeout=timeout)

    def attempt(self, cmd):
        try:
            return self.send(cmd)
        except Exception as error:  # A lane that died would silently swallow all later input.
            return {"error": f"Input failed: {type(error).__name__}"}

    def run(self):
        while True:
            with self.ready:
                while not self.items and not self.closed:
                    self.ready.wait()
                if self.closed:
                    return
                cmd, future = self.items.popleft()
                self.current = future
            result = self.attempt(cmd)
            if "error" in result and is_release(cmd) and not self.closed:
                result = self.attempt(cmd)  # A lost release would leave the key held down.
            future.set_result(result)

    def close(self):
        with self.ready:
            self.closed = True
            waiting = [future for _, future in self.items]
            self.items.clear()
            self.ready.notify()
        for future in waiting:
            future.set_result(CLOSED)
