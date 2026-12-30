"""Local pseudo-terminal tests. No hardware, network or saved defaults required."""
import io
import os
import re
import select
import subprocess
import sys
import threading
import time
import tty
import unittest

import sdev


class FramedExecution(unittest.TestCase):
    def setUp(self):
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        tty.setraw(self.slave)
        self.session = sdev.SerialSession(self.path)
        self.addCleanup(os.close, self.slave)
        self.addCleanup(lambda: self.master >= 0 and os.close(self.master))
        self.addCleanup(self.session.close)

    def answer(self, function):
        def worker():
            request = bytearray()
            while not request.endswith(b"\n"):
                if not select.select([self.master], [], [], 2)[0]:
                    raise AssertionError("missing request")
                request.extend(os.read(self.master, 4096))
            nonce = re.search(rb"\b[0-9a-f]{32}\b", request)[0]
            function(bytes(request), b"\x1e" + nonce + b":")
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)

    def test_real_shell_echo_and_state(self):
        loop = 'while IFS= read -r line; do eval "$line"; done'
        shell = subprocess.Popen(["/bin/sh", "-c", loop], start_new_session=True,
                                 stdin=self.master, stdout=self.master, stderr=self.master,
                                 env={"PATH": "/bin:/usr/bin"})
        self.addCleanup(shell.wait, 2)
        self.addCleanup(shell.kill)
        self.session.connect(passive=True)
        r = self.session.execute("cd / && export WORD='a b'", 2)
        self.assertEqual(r.exit_code, 0)
        r = self.session.execute('printf "%s" "$PWD $WORD"; false', 2)
        self.assertEqual((r.status, r.exit_code, r.output), ("completed", 1, b"/ a b"))

    def test_echo_late_result_prompts_and_fragments(self):
        self.session.connect(passive=True)
        old = b"\x1e" + b"0"*32 + b":E:0\x1f"
        def answer(wire, prefix):
            os.write(self.master, wire + old + b"# ")
            for c in prefix + b"B\x1f# \r\n$ \x00" + prefix + b"E:42\x1f# ":
                os.write(self.master, bytes([c]))
                time.sleep(.001)
        self.answer(answer)
        r = self.session.execute("false", 2)
        self.assertEqual((r.exit_code, r.output), (42, b"# \r\n$ \x00"))

    def test_timeout_then_late_status_no_interrupt_or_retry(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1fpartial"+p+b"E:"))
        r = self.session.execute("slow", .15)
        self.assertEqual((r.status, r.output, r.exit_code), ("timeout", b"partial", None))
        self.assertTrue(r.started)
        os.write(self.master, b"0\x1f")
        with self.assertRaises(RuntimeError):
            self.session.execute("next", 1)
        with self.assertRaises(RuntimeError):
            self.session.cli("legacy")
        with self.assertRaises(RuntimeError):
            list(self.session.stream("legacy"))
        self.assertFalse(select.select([self.master], [], [], .1)[0])

    def test_unframed_timeout(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, w+b"\r\n# "))
        r = self.session.execute("true", .15)
        self.assertEqual((r.started, r.status, r.exit_code), (False, "timeout", None))

    def test_malformed(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1f"+p+b"E:999\x1f"))
        self.assertEqual(self.session.execute("bad", 1).status, "unknown")

    def test_duplicate_end(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1f"+p+b"E:0\x1f"+p+b"E:2\x1f"))
        self.assertEqual(self.session.execute("conflict", 1).status, "unknown")

    def test_long_and_limit(self):
        self.session.connect(passive=True)
        payload = b"abc# \n"*50000
        for sink, limit in [(None, len(payload)), (io.BytesIO(), 20)]:
            self.answer(lambda w, p: os.write(self.master, p+b"B\x1f"+payload+p+b"E:0\x1f"))
            r = self.session.execute("big", 3, sink=sink, max_bytes=limit)
            self.assertEqual(r.exit_code, 0)
            self.assertEqual(sink.getvalue() if sink else r.output, payload)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1f1234"+p+b"E:0\x1f"))
        r = self.session.execute("overflow", 1, max_bytes=2)
        self.assertEqual((r.status, r.output, r.exit_code), ("unknown", b"12", None))

    def test_disconnect(self):
        self.session.connect(passive=True)
        def disconnect(w, p):
            os.close(self.master)
            self.master = -1
        self.answer(disconnect)
        self.assertEqual(self.session.execute("any", 1).status, "disconnected")

    def test_passive_exclusive_and_raw(self):
        os.write(self.master, b"existing bytes!")
        self.session.connect(passive=True)
        with self.assertRaises(RuntimeError):
            sdev.SerialSession(self.path).connect(passive=True)
        self.assertEqual(self.session.wait_for(b"bytes", timeout=1), b"existing bytes")
        self.assertEqual(self.session.read(1), b"!")
        self.session.write(b"ok")
        self.assertEqual(os.read(self.master, 2), b"ok")
        self.session.close()
        self.session.connect(passive=True)

    def test_passive_reconnect_preserves_queued_input(self):
        self.session.connect(passive=True)
        os.write(self.master, b"boot complete\r\n")
        self.assertTrue(select.select([self.slave], [], [], 1)[0])
        self.session.reconnect()
        self.assertEqual(self.session.wait_for(b"\n", timeout=.3), b"boot complete\r\n")
        with self.assertRaises(RuntimeError):
            sdev.SerialSession(self.path).connect(passive=True)

    def test_completion_and_next_message_in_one_read(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(
            self.master, p + b"B\x1fok" + p + b"E:7\x1fready\r\nab"))
        r = self.session.execute("check", 1)
        self.assertEqual((r.exit_code, r.output), (7, b"ok"))
        self.assertEqual(self.session.read(2), b"re")
        self.assertEqual(self.session.wait_for(b"\n", timeout=.3), b"ady\r\n")
        os.write(self.master, b"cd!")
        self.assertEqual(self.session.wait_for(b"bc", timeout=.3), b"abc")
        self.assertEqual(self.session.read(2), b"d!")

    def test_unread_messages_stay_in_order_between_commands(self):
        self.session.connect(passive=True)
        for message in (b"first;", b"second;"):
            self.answer(lambda w, p: os.write(
                self.master, p + b"B\x1f" + p + b"E:0\x1f" + message))
            self.assertEqual(self.session.execute("true", 1).output, b"")
        self.assertEqual(self.session.wait_for(b"second;", timeout=.3), b"first;second;")
        self.assertEqual(self.session.read(1), b"")

    def test_wait_limit_does_not_consume_the_remaining_message(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1f"+p+b"E:0\x1f1234next"))
        self.assertEqual(self.session.execute("true", 1).exit_code, 0)
        with self.assertRaises(BufferError) as error:
            self.session.wait_for(b"next", limit=4, timeout=.3)
        self.assertEqual(error.exception.args[1], b"1234")
        self.assertEqual(self.session.wait_for(b"next", timeout=.3), b"next")

    def test_new_port_does_not_inherit_read_ahead(self):
        self.session.connect(passive=True)
        self.answer(lambda w, p: os.write(self.master, p+b"B\x1f"+p+b"E:0\x1fold"))
        self.assertEqual(self.session.execute("true", 1).exit_code, 0)
        master, slave = os.openpty()
        try:
            tty.setraw(slave)
            self.session.connect(os.ttyname(slave), passive=True)
            os.write(master, b"new")
            self.assertEqual(self.session.read(3), b"new")
        finally:
            self.session.close()
            os.close(master)
            os.close(slave)

    def test_network_commands_use_normal_frames(self):
        # The peer only captures bytes. No shell runs the command.
        self.session.connect(passive=True)
        requests = []

        def answer(wire, prefix):
            requests.append(wire)
            os.write(self.master, prefix + b"B\x1f" + prefix + b"E:9\x1f")

        self.answer(answer)
        command = "ip addr add 192.0.2.8/24 dev example"
        result = self.session.execute(command, 2)
        self.assertEqual((result.status, result.exit_code), ("completed", 9))
        self.assertEqual(len(requests), 1)
        self.assertIn(command.encode(), requests[0])
        self.assertNotIn(b"/proc/mounts", requests[0])

    def test_reject_before_write(self):
        self.session.connect(passive=True)
        for cmd in ("", "a\nb", "x\x03", "x"*1200):
            with self.assertRaises(ValueError):
                self.session.execute(cmd, 1)
        self.assertFalse(select.select([self.master], [], [], .1)[0])

    def test_no_concurrent_write(self):
        self.session.connect(passive=True)
        started = threading.Event()
        release = threading.Event()

        def answer(wire, prefix):
            started.set()
            release.wait(1)
            os.write(self.master, prefix + b"B\x1f" + prefix + b"E:0\x1f")
        self.answer(answer)
        t = threading.Thread(target=self.session.execute, args=("first", 2))
        t.start()
        self.assertTrue(started.wait(1))
        try:
            with self.assertRaises(RuntimeError):
                self.session.write(b"extra")
        finally:
            release.set()
            t.join(2)
        self.assertFalse(select.select([self.master], [], [], .1)[0])

    def test_subcommand(self):
        self.answer(lambda w, p: os.write(self.master, w+p+b"B\x1fvalue"+p+b"E:7\x1f"))
        r = subprocess.run([sys.executable, "-m", "sdev", "exec", "-d", self.path,
                            "-t", "1", "some command"], capture_output=True, timeout=3)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (7, b"value", b""))
