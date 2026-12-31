"""secrets.env writers in one process take turns: concurrent saves of different settings all
survive (the wizard and an add-on saving at the same moment)."""

import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import envfile


class EnvfileLockTests(unittest.TestCase):
    def test_concurrent_writers_keep_every_change(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "secrets.env")
        envfile.set_vars(path, {"KEEP": "1"})
        real_read = open
        go = threading.Event()

        def slow_open(*a, **k):              # widen the read-change-write window
            f = real_read(*a, **k)
            if a and a[0] == path and "w" not in (a[1] if len(a) > 1 else k.get("mode", "r")):
                go.wait(0.05)
            return f
        with mock.patch("builtins.open", slow_open):
            threads = [threading.Thread(target=envfile.set_vars, args=(path, {f"V{i}": str(i)}))
                       for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        values = envfile.read(path)
        self.assertEqual(values["KEEP"], "1")
        for i in range(8):
            self.assertEqual(values.get(f"V{i}"), str(i))


if __name__ == "__main__":
    unittest.main()
