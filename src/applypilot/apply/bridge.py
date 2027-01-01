"""Connects the apply process to the ApplyPilot window.

The window runs `applypilot apply --window` and talks to it through its standard input
and output, one JSON message per line. Closing the input (for example because the window
closed) stops the run.
"""

import json
import queue
import sys
import threading
from collections.abc import Callable

PREFIX = "@@"


class Bridge:
    def __init__(self, on_stop: Callable[[], None]) -> None:
        self._answers: queue.Queue[dict] = queue.Queue()
        self._on_stop = on_stop
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("choice") == "stop":
                break
            self._answers.put(message)
        self._on_stop()
        self._answers.put({"choice": "q"})

    def send(self, kind: str, **data) -> None:
        with self._lock:
            sys.stdout.write(f"{PREFIX}{json.dumps({'kind': kind, **data})}\n")
            sys.stdout.flush()

    def answer(self) -> dict:
        """Wait for the person's next click."""
        return self._answers.get()
