"""A TCP proxy that can cut the line (stdlib sockets), for CORE-E2E-27.

The bot talks to the fake Bot API through it. `cut()` drops every open connection and
refuses new ones (accepted, then closed at once, as a dead Wi-Fi or a NAT timeout looks to
the client) until `restore()`. `refused` counts the connections turned away meanwhile, so
a test can wait for the bot to have noticed instead of sleeping.
"""

from __future__ import annotations

import socket
import threading


class CutProxy:
    def __init__(self, target_port: int, target_host: str = "127.0.0.1") -> None:
        self.target = (target_host, target_port)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(64)
        self.cond = threading.Condition()
        self.down = False
        self.refused = 0
        self.open: list[socket.socket] = []
        self.closed = False
        self.thread = threading.Thread(target=self._accept, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.listener.getsockname()[1]}"

    def start(self) -> CutProxy:
        self.thread.start()
        return self

    def cut(self) -> None:
        with self.cond:
            self.down = True
            conns, self.open = self.open, []
        for s in conns:
            _close(s)

    def restore(self) -> None:
        with self.cond:
            self.down = False

    def stop(self) -> None:
        self.closed = True
        self.cut()
        _close(self.listener)
        self.thread.join(5)

    def wait_refused(self, n: int, timeout: float = 20.0) -> bool:
        """Wait until at least `n` connections were refused since the proxy started."""
        with self.cond:
            return self.cond.wait_for(lambda: self.refused >= n, timeout)

    def _accept(self) -> None:
        while not self.closed:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            with self.cond:
                down = self.down
                if down:
                    self.refused += 1
                    self.cond.notify_all()
            if down:
                _close(client)
                continue
            try:
                upstream = socket.create_connection(self.target, timeout=10)
            except OSError:
                _close(client)
                continue
            with self.cond:
                self.open += [client, upstream]
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    def _pump(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                _close(s)
            with self.cond:
                self.open = [s for s in self.open if s not in (src, dst)]


def _close(s: socket.socket) -> None:
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        s.close()
    except OSError:
        pass
