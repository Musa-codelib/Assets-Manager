#!/usr/bin/env python3
"""Regression tests for starting the server and for leaking open files.

Every test uses its own copy of the program, its own database and its own
ports, so a running Asset Manager and the real index are never touched.

Run:  python3 test_startup.py
"""
import gc
import http.client
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asset_manager as am


def open_files():
    return len(os.listdir("/dev/fd"))


class OpenFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="am_files_test_")).resolve()
        self.saved = am.DB_PATH, am.BACKUP_DIR
        am.DB_PATH, am.BACKUP_DIR = self.tmp / "index.db", self.tmp / "backups"
        (self.tmp / "lib").mkdir()
        conn = am.connect()
        am.ensure_schema(conn)
        conn.execute("INSERT INTO roots (path) VALUES (?)", (str(self.tmp / "lib"),))
        conn.commit()
        conn.close()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), am.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        gc.enable()
        self.server.shutdown()
        self.server.server_close()
        am.DB_PATH, am.BACKUP_DIR = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=json.dumps(body or {}) if method == "POST" else None)
            c.getresponse().read()
        except (OSError, http.client.HTTPException):
            pass            # some requests below are meant to fail
        finally:
            c.close()

    def settle(self, limit):
        deadline = time.time() + 5
        while open_files() > limit and time.time() < deadline:
            time.sleep(0.05)
        return open_files()

    def test_requests_leave_no_files_open(self):
        """The garbage collector is off: nothing may depend on it."""
        requests = [
            ("GET", "/"), ("GET", "/api/status"), ("GET", "/api/tree"),
            ("GET", "/api/search?q=car"), ("GET", "/api/duplicates"),
            ("GET", "/api/backups"), ("GET", "/api/export?format=csv"),
            ("GET", "/nothing"),
            ("POST", "/api/editkw", {"path": "/missing", "keywords": "x"}),
            ("POST", "/api/remove", {"path": "/missing"}),
            ("POST", "/api/removefile", {"path": "/missing"}),
            ("POST", "/api/addpath", {"path": str(self.tmp / "lib")}),
            ("POST", "/api/setroot", {"path": "/missing", "enabled": True}),
        ]
        for r in requests:
            self.request(*r)
        gc.collect()
        gc.disable()
        before = open_files()
        for _ in range(15):
            for r in requests:
                self.request(*r)
        self.assertLessEqual(self.settle(before + 2), before + 2)

    def test_failures_and_dropped_connections_leave_no_files_open(self):
        self.server.handle_error = lambda *a: None
        gc.collect()
        gc.disable()
        before = open_files()
        for _ in range(30):         # the browser goes away before the answer
            with socket.create_connection(("127.0.0.1", self.port)) as s:
                s.sendall(b"GET /api/status HTTP/1.0\r\nHost: 127.0.0.1:%d\r\n\r\n"
                          % self.port)
        bad = self.tmp / "broken.db"
        bad.write_bytes(b"this is not a database" * 100)
        am.DB_PATH = bad            # opens, then fails on the first statement
        for _ in range(30):
            self.request("GET", "/api/status")
        self.assertLessEqual(self.settle(before + 2), before + 2)

    def test_scan_leaves_no_files_open(self):
        gc.collect()
        gc.disable()
        before = open_files()
        for _ in range(10):
            am.run_scan()
        self.assertLessEqual(self.settle(before), before)


class Startup(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="am start test ")).resolve()
        self.procs = []
        socks = [socket.socket() for _ in range(3)]
        for s in socks:
            s.bind(("127.0.0.1", 0))
        self.ports = [s.getsockname()[1] for s in socks]
        for s in socks:
            s.close()
        source = (HERE / "asset_manager.py").read_text()
        source, n = re.subn(r"(?m)^PORTS = .*$", f"PORTS = {self.ports}", source)
        self.assertEqual(n, 1)
        (self.dir / "asset_manager.py").write_text(source)
        for name in ("asset_search.py", "index.html"):
            shutil.copy(HERE / name, self.dir)

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def start(self, relative=False):
        script = "asset_manager.py" if relative else str(self.dir / "asset_manager.py")
        p = subprocess.Popen([sys.executable, script, "serve"], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def answers(self, port, timeout=5):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status",
                                        timeout=timeout) as r:
                return "total_files" in json.loads(r.read())
        except (OSError, ValueError, http.client.HTTPException):
            return False

    def wait_up(self, port, seconds=30):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.answers(port, 1):
                return
            time.sleep(0.1)
        self.fail(f"no answer on port {port}")

    def test_second_start_uses_the_running_server(self):
        for relative in (False, True):
            with self.subTest(relative=relative):
                first = self.start(relative)
                self.wait_up(self.ports[0])
                second = self.start()
                self.assertEqual(second.wait(30), 0)
                self.assertIn(f"already running at http://127.0.0.1:{self.ports[0]}",
                              second.stdout.read())
                self.assertIsNone(first.poll())
                first.kill()
                first.wait()

    def test_stuck_server_is_replaced_on_the_same_port(self):
        stuck = self.start()
        self.wait_up(self.ports[0])
        stuck.send_signal(signal.SIGSTOP)       # holds the port, never answers
        fresh = self.start()
        self.assertLess(stuck.wait(45), 0)
        self.wait_up(self.ports[0])
        self.assertIsNone(fresh.poll())
        self.assertFalse(self.answers(self.ports[1]))

    def test_stuck_server_that_ignores_a_polite_stop_is_forced(self):
        script = self.dir / "asset_manager.py"
        normal = script.read_text()
        script.write_text(normal
            .replace('    _raise_file_limit()\n    try:',
                     '    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n    try:')
            .replace('    def do_GET(self):', '    def do_GET(self):\n        time.sleep(99)'))
        stuck = self.start()
        deadline = time.time() + 20
        while time.time() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.ports[0])) == 0:
                    break
            time.sleep(0.1)
        script.write_text(normal)
        self.start()
        self.assertEqual(stuck.wait(45), -signal.SIGKILL)
        self.wait_up(self.ports[0])

    def test_rapid_starts_give_one_server(self):
        starts = [self.start() for _ in range(5)]
        self.wait_up(self.ports[0])
        deadline = time.time() + 40
        while sum(p.poll() is None for p in starts) > 1 and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(sorted(str(p.poll()) for p in starts), ["0"] * 4 + ["None"])
        self.assertFalse(self.answers(self.ports[1]))

    def test_other_programs_are_left_alone(self):
        other = subprocess.Popen(
            [sys.executable, "-c",
             "import socket,time; s=socket.create_server(('127.0.0.1',%d)); "
             "print('up',flush=True); time.sleep(120)" % self.ports[0]],
            stdout=subprocess.PIPE, text=True)
        self.procs.append(other)
        other.stdout.readline()
        self.start()
        self.wait_up(self.ports[1])
        self.assertIsNone(other.poll())

    def test_busy_server_is_not_restarted(self):
        first = self.start()
        self.wait_up(self.ports[0])
        db = sqlite3.connect(self.dir / "asset_index.db", isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")       # what a scan holds while writing
            second = self.start()
            self.assertEqual(second.wait(30), 0)
        finally:
            db.close()
        self.assertIsNone(first.poll())

    def test_a_clear_error_when_every_port_is_taken(self):
        socks = [socket.create_server(("127.0.0.1", p)) for p in self.ports]
        try:
            p = self.start()
            self.assertEqual(p.wait(30), 1)
            self.assertIn("could not start", p.stdout.read())
        finally:
            for s in socks:
                s.close()


if __name__ == "__main__":
    unittest.main()
