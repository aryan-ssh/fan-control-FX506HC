#!/usr/bin/python3
"""Pruebas de tuf-fansd con un EC simulado (no toca el hardware). Uso: python3 test_tuf_fansd.py"""
import importlib.machinery
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
here = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader("fansd", os.path.join(here, "tuf-fansd"))
fansd = importlib.util.module_from_spec(importlib.util.spec_from_loader("fansd", loader))
loader.exec_module(fansd)


class FakeEc(fansd.Ec):
    """Simula el buzón byte a byte, incluido que recuerda el último PWM."""

    def __init__(self):
        self.is_manual, self.selected, self.pwm = True, 0, [0, 0]   # arranca "mal", en manual
        self.buffer, self.state, self.out, self.dead, self.writes = [], "idle", [], False, 0

    def inb(self, port):
        if port == self.CMD:
            return (self.IBF if self.dead else 0) | (self.OBF if self.out else 0)
        return self.out.pop(0) if self.out else 0

    def outb(self, port, value):
        if port == self.CMD:
            self.state = "start" if value == 0xFF else "data" if (self.state, value) == ("start", 0xDD) else "idle"
            self.buffer = []
        elif self.state == "data":
            self.buffer.append(value)
            if len(self.buffer) == 3:
                op, reg, val = self.buffer
                self.state = "idle"
                if op == 0x82:
                    self.writes += 1
                    if reg == 0x31:
                        self.is_manual = bool(val)
                    elif reg == 0x32:
                        self.selected = val
                    elif reg == 0x35:
                        self.pwm[self.selected] = val
                elif op == 0x02 and reg == 0:
                    self.out.append(42)


class FakeSensors:
    cpu_value, gpu_value = 45.0, None

    def cpu(self):
        return self.cpu_value

    def gpu(self, _now):
        return self.gpu_value


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.ec, self.sensors = FakeEc(), FakeSensors()
        self.c = fansd.Controller(self.ec, self.sensors)
        self.now = time.monotonic()

    def ticks(self, n):
        for _ in range(n):
            self.now += 1
            self.c.tick(self.now)

    def test_starts_in_auto_and_stays_quiet(self):
        self.assertFalse(self.ec.is_manual)
        writes = self.ec.writes
        self.ticks(30)
        self.assertEqual(self.ec.writes, writes)

    def test_sets_both_fans(self):
        self.c.set_manual(80, 30, False, None)
        self.assertTrue(self.ec.is_manual)
        self.assertEqual(self.ec.pwm, [0x4C, 0xCC])     # canal 0 = GPU (derecho), canal 1 = CPU (izquierdo)

    def test_rejects_bad_values(self):
        for bad in (0, 19, 101, 50.5, "50", None, True):
            with self.assertRaises(ValueError):
                self.c.set_manual(bad, 50, False, None)
        self.assertFalse(self.ec.is_manual)

    def test_heat_forces_full_speed_then_releases(self):
        self.c.set_manual(30, 30, False, None)
        self.sensors.cpu_value = 90
        self.ticks(5)
        self.assertEqual(self.ec.pwm, [255, 255])
        self.c.set_manual(20, 20, False, None)          # mover la barra no anula la protección
        self.assertEqual(self.ec.pwm, [255, 255])
        self.sensors.cpu_value = 60
        self.ticks(5)
        self.assertEqual(self.ec.pwm, [255, 255])
        self.ticks(20)
        self.assertEqual(self.ec.pwm, [51, 51])

    def test_short_spike_is_ignored_but_critical_is_not(self):
        self.c.set_manual(30, 30, False, None)
        self.ticks(5)
        self.sensors.cpu_value = 92
        self.ticks(1)
        self.assertEqual(self.ec.pwm, [76, 76])
        self.sensors.cpu_value = 98
        self.ticks(1)
        self.assertEqual(self.ec.pwm, [255, 255])

    def test_hot_gpu(self):
        self.c.set_manual(30, 30, False, None)
        self.sensors.gpu_value = 84
        self.ticks(1)
        self.assertEqual(self.ec.pwm, [255, 255])

    def test_lost_sensor_returns_to_bios(self):
        self.c.set_manual(30, 30, False, None)
        self.sensors.cpu_value = None
        self.ticks(3)
        self.assertFalse(self.ec.is_manual)
        self.assertEqual(self.c.mode, "auto")

    def test_reasserts_if_ec_forgets(self):
        self.c.set_manual(40, 40, False, None)
        self.ec.is_manual = False
        self.ticks(12)
        self.assertTrue(self.ec.is_manual)

    def test_dead_ec_is_fatal(self):
        self.c.set_manual(40, 40, False, None)
        self.ec.dead = True
        with self.assertRaises(fansd.EcError):
            self.ticks(20)

    def test_suspend_and_resume(self):
        self.c.set_manual(60, 40, False, None)
        self.c.suspend()
        self.ticks(3)
        self.assertFalse(self.ec.is_manual)
        self.ec.pwm = [0, 0]
        self.c.resume()
        self.ticks(1)
        self.assertTrue(self.ec.is_manual)
        self.assertEqual(self.ec.pwm, [102, 153])


    CPU, GPU = [20, 30, 50, 70, 90], [30, 30, 40, 60, 100]

    def test_curve_follows_each_temperature(self):
        self.sensors.cpu_value, self.sensors.gpu_value = 65, 75
        self.c.set_curve(self.CPU, self.GPU, False, None)
        self.assertFalse(self.ec.is_manual)             # aún sin temperaturas: no se toca nada
        self.ticks(1)
        self.assertTrue(self.ec.is_manual)
        self.assertEqual(self.c.applied, (60, 80))
        self.assertEqual(self.ec.pwm, [255 * 80 // 100, 255 * 60 // 100])

    def test_curve_ends(self):
        self.sensors.cpu_value = 20
        self.c.set_curve(self.CPU, self.GPU, False, None)
        self.ticks(1)
        self.assertEqual(self.c.applied, (20, 30))
        self.sensors.cpu_value = 83                     # entre el último punto y la protección
        self.ticks(6)
        self.assertEqual(self.c.applied, (90, 100))

    def test_sleeping_gpu_uses_cpu_temperature(self):
        self.sensors.cpu_value = 70
        self.c.set_curve(self.CPU, self.GPU, False, None)
        self.ticks(1)
        self.assertEqual(self.c.applied, (70, 60))

    def test_curve_rises_fast_falls_slowly_and_ignores_wobble(self):
        self.sensors.cpu_value = 50
        self.c.set_curve(self.CPU, self.GPU, False, None)
        self.ticks(5)
        self.sensors.cpu_value = 70
        self.ticks(5)
        self.assertEqual(self.c.applied[0], 70)
        self.sensors.cpu_value = 67                     # 3 grados menos: no cambia
        self.ticks(20)
        self.assertEqual(self.c.applied[0], 70)
        self.sensors.cpu_value = 40
        previous = 70
        for _ in range(40):
            self.ticks(1)
            self.assertLessEqual(previous - self.c.applied[0], 2)
            previous = self.c.applied[0]
        self.assertEqual(previous, 24)                  # 40 + 4 de margen

    def test_heat_overrides_curve(self):
        self.c.set_curve([20] * 5, [20] * 5, False, None)
        self.ticks(2)
        self.sensors.cpu_value = 98
        self.ticks(1)
        self.assertEqual(self.ec.pwm, [255, 255])
        self.c.set_manual(20, 20, False, None)          # cambiar de modo no la anula
        self.assertEqual(self.ec.pwm, [255, 255])
        self.c.set_curve([20] * 5, [20] * 5, False, None)
        self.ticks(1)
        self.assertEqual(self.ec.pwm, [255, 255])

    def test_curve_lost_sensor_suspend_and_auto(self):
        self.c.set_curve(self.CPU, self.GPU, False, None)
        self.ticks(1)
        self.c.suspend()
        self.ticks(2)
        self.assertFalse(self.ec.is_manual)
        self.c.resume()
        self.ticks(1)
        self.assertTrue(self.ec.is_manual)
        self.sensors.cpu_value = None
        self.ticks(3)
        self.assertEqual((self.ec.is_manual, self.c.mode), (False, "auto"))

    def test_rejects_bad_curves(self):
        for bad in (None, [], [50] * 4, [50] * 6, [60, 50, 60, 70, 80], [10, 50, 60, 70, 80],
                    [20, 30, 40, 50, 101], [20, 30.5, 40, 50, 60], "20304"):
            with self.assertRaises(ValueError):
                self.c.set_curve(bad, self.GPU, False, None)
            with self.assertRaises(ValueError):
                self.c.set_curve(self.CPU, bad, False, None)
        self.assertEqual(self.c.mode, "auto")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = self.dir.name + "/sock"
        self.ec = FakeEc()
        self.server = fansd.Server(fansd.Controller(self.ec, FakeSensors()), self.path, None)
        self.thread = threading.Thread(target=self.server.run)
        self.thread.start()

    def tearDown(self):
        self.server.running = False
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())
        for c in list(self.server.clients):
            c.close()
        self.server.listener.close()
        self.dir.cleanup()

    def client(self, *messages):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(3)
        s.connect(self.path)
        for m in messages:
            s.sendall((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n")
        return s

    def wait(self, condition):
        end = time.monotonic() + 3
        while not condition() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(condition())

    def test_closing_the_app_returns_to_bios(self):
        s = self.client({"cmd": "manual", "cpu": 50, "gpu": 50})
        self.wait(lambda: self.ec.is_manual)
        self.client().close()                           # otro cliente no influye
        time.sleep(0.2)
        self.assertTrue(self.ec.is_manual)
        s.close()
        self.wait(lambda: not self.ec.is_manual)

    def test_keep_survives_closing(self):
        s = self.client({"cmd": "manual", "cpu": 50, "gpu": 50, "keep": True})
        self.wait(lambda: self.ec.is_manual)
        s.close()
        time.sleep(1.3)
        self.assertTrue(self.ec.is_manual)

    def test_curve_by_socket_ends_when_closing(self):
        s = self.client({"cmd": "curve", "cpu": [20, 30, 50, 70, 90], "gpu": [20, 30, 50, 70, 90]})
        self.wait(lambda: self.ec.is_manual)
        s.close()
        self.wait(lambda: not self.ec.is_manual)

    def test_claim_passes_ownership_without_changing_speed(self):
        window = self.client({"cmd": "manual", "cpu": 70, "gpu": 40, "keep": True})
        self.wait(lambda: self.ec.is_manual)
        pwm = list(self.ec.pwm)
        tray = self.client({"cmd": "claim", "keep": False})
        self.wait(lambda: not self.server.controller.keep)
        window.close()
        time.sleep(1.3)
        self.assertEqual((self.ec.is_manual, self.ec.pwm), (True, pwm))
        tray.close()                                    # la bandeja muere: vuelve a la BIOS
        self.wait(lambda: not self.ec.is_manual)

    def test_claim_in_auto_does_nothing(self):
        with self.client({"cmd": "claim", "keep": True}) as s:
            self.assertEqual(json.loads(s.makefile().readline())["mode"], "auto")
        self.assertFalse(self.ec.is_manual)

    def test_garbage_does_not_kill_the_service(self):
        with self.client(b"hola", b"[]", b"\xff\xfe", {"cmd": "x"}, {"cmd": "manual", "cpu": 5, "gpu": 50}) as s:
            self.assertEqual(json.loads(s.makefile().readline())["mode"], "auto")
        self.assertFalse(self.ec.is_manual)

    def test_sleep_hook_commands(self):
        with self.client({"cmd": "manual", "cpu": 50, "gpu": 50}):
            self.wait(lambda: self.ec.is_manual)
            fansd.send_command("suspend", self.path)
            self.assertFalse(self.ec.is_manual)
            fansd.send_command("resume", self.path)
            self.wait(lambda: self.ec.is_manual)


if __name__ == "__main__":
    unittest.main(verbosity=2)
