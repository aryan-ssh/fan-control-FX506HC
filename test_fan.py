#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for `fan` and `setup.py` with a simulated fan chip and service. They never touch real hardware."""
import contextlib, importlib.machinery, importlib.util, io, json, os, signal, socket, subprocess, sys, tempfile
import threading, time, types, unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(HERE, path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


class SaioError(RuntimeError):
    pass


def chip(dsdt="ninguna", obeys=True, hot=False, rpm_error=0, release_fails=0):
    """A stand-in for asus_saio.py, plus what the simulated chip is doing."""
    w = types.SimpleNamespace(rpm=[3100, 3100], manual=False, fails=release_fails, reads=0)

    class Saio:
        def inb(self, port): return 0
        def cpu_temp(self): return 50
        def rpm(self, fan): return w.rpm[fan] + rpm_error
        def close(self): pass

        def manual(self, on):
            if not on and w.fails:
                w.fails -= 1
                raise SaioError("busy")
            w.manual = on

        def speed(self, fan, pct):
            if obeys:
                w.rpm[fan] = 60 * pct

    def temp():
        w.reads += 1
        return 90 if hot and w.reads > 4 else 50
    return w, types.SimpleNamespace(SaioError=SaioError, CMD=1, Saio=Saio, kernel_cpu_temp=temp,
                                    kernel_rpm=lambda fan: w.rpm[fan], scan_dsdt=lambda: print(dsdt))


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.setup = load("setup_under_test", "setup.py")
        self.setup.STEP, self.setup.LOG = 0, os.path.join(self.dir.name, "log")
        for s in self.setup.SIGNALS:
            self.addCleanup(signal.signal, s, signal.getsignal(s))

    def quiet(self, call, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = call(*args)
        return result, out.getvalue()

    def test_passes_and_returns_to_automatic(self):
        w, m = chip()
        self.quiet(self.setup.test, m)
        self.assertFalse(w.manual)

    def test_insists_until_automatic(self):
        w, m = chip(release_fails=3)
        with mock.patch("time.sleep"):
            self.quiet(self.setup.test, m)
        self.assertFalse(w.manual)

    def test_stops_on_any_problem(self):
        for problem in ({"dsdt": "region X"}, {"obeys": False}, {"hot": True}, {"rpm_error": 2000}):
            with self.subTest(problem):
                w, m = chip(**problem)
                with self.assertRaises(self.setup.Stop):
                    self.quiet(self.setup.test, m)
                self.assertFalse(w.manual)

    def groups(self, existing, member_of):
        db = {name: types.SimpleNamespace(gr_name=name, gr_gid=gid) for gid, name in enumerate(existing, 10)}
        gids = [db[g].gr_gid for g in member_of] + [4242]      # 4242: a group with no name
        return (mock.patch.object(self.setup.grp, "getgrall", lambda: list(db.values())),
                mock.patch.object(self.setup.grp, "getgrnam", db.__getitem__),
                mock.patch.object(self.setup.pwd, "getpwnam", lambda u: types.SimpleNamespace(pw_gid=4242)),
                mock.patch.object(self.setup.os, "getgrouplist", lambda u, g: gids))

    def test_picks_the_admin_group(self):
        for existing, member_of, want in ((["users", "wheel"], ["wheel"], ("wheel", True)),
                                          (["users", "sudo"], ["sudo"], ("sudo", True)),
                                          (["sudo", "wheel"], ["sudo"], ("sudo", True)),
                                          (["sudo", "wheel"], ["sudo", "wheel"], ("wheel", True)),
                                          (["sudo"], [], ("sudo", False))):
            with self.subTest(existing=existing, member_of=member_of), contextlib.ExitStack() as stack:
                for p in self.groups(existing, member_of):
                    stack.enter_context(p)
                self.assertEqual(self.setup.pick_group("someone"), want)
        with contextlib.ExitStack() as stack:
            for p in self.groups(["users"], []):
                stack.enter_context(p)
            self.assertRaises(self.setup.Stop, self.setup.pick_group, "someone")

    def test_install_writes_files_and_group(self):
        self.setup.FILES = [(n, os.path.join(self.dir.name, "root", t.lstrip("/")), m) for n, t, m in self.setup.FILES]
        done = types.SimpleNamespace(stdout="active\n", returncode=0)
        with mock.patch.object(self.setup.subprocess, "run", return_value=done) as run, \
                mock.patch.object(self.setup, "pick_group", return_value=("sudo", False)), \
                mock.patch.dict(os.environ, {"SUDO_USER": "someone"}):
            _, out = self.quiet(self.setup.install)
        self.assertIn(mock.call(["systemctl", "enable", "--now", "tuf-fansd.service"], check=True), run.mock_calls)
        self.assertIn("usermod -aG sudo someone", out)
        for name, target, mode in self.setup.FILES:
            self.assertEqual(os.stat(target).st_mode & 0o777, mode, name)
            if name.endswith(".service"):
                with open(target) as f:
                    self.assertIn("Environment=TUF_FANS_GROUP=sudo\n", f.read())

    def test_failed_update_restarts_the_old_service(self):
        w, m = chip(obeys=False)
        ran = []

        def run(command, **_):
            ran.append(command[1])
            return types.SimpleNamespace(returncode=0, stdout="active\n")
        board = mock.mock_open(read_data="FX506HC\n")
        real = open
        with mock.patch.object(self.setup.os, "geteuid", return_value=0), \
                mock.patch.object(self.setup.subprocess, "run", run), \
                mock.patch.object(self.setup.shutil, "which", return_value="/bin/systemctl"), \
                mock.patch.object(self.setup, "load", return_value=m), \
                mock.patch.dict(os.environ), \
                mock.patch("builtins.open", lambda p, *a, **k: (board if "board_name" in str(p) else real)(p, *a, **k)):
            os.environ.pop("SUDO_UID", None)
            code, _ = self.quiet(self.setup.main, [])
        self.assertEqual((code, ran), (1, ["is-active", "stop", "start"]))
        self.assertFalse(w.manual)

    def test_uninstall_stops_the_service_and_then_removes_everything(self):
        root = os.path.join(self.dir.name, "root")
        self.setup.FILES = [(n, os.path.join(root, t.lstrip("/")), m) for n, t, m in self.setup.FILES]
        for _, target, _ in self.setup.FILES:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            open(target, "w").close()
        ran = []

        def run(command, **_):
            ran.append((command[1], all(os.path.exists(t) for _, t, _ in self.setup.FILES)))
        with mock.patch.object(self.setup.subprocess, "run", run):
            self.quiet(self.setup.uninstall)
            self.assertEqual(ran, [("disable", True), ("daemon-reload", False)])
            self.assertEqual([f for _, _, files in os.walk(root) for f in files], [])
            self.assertFalse(os.path.exists(os.path.join(root, "usr/local/lib/tuf-fans")))
            self.quiet(self.setup.uninstall)          # nothing left to remove: no error
        self.assertEqual([command for command, _ in ran], ["disable", "daemon-reload", "daemon-reload"])

    def test_failed_stop_removes_nothing(self):
        self.setup.FILES = [(n, os.path.join(self.dir.name, n), m) for n, _, m in self.setup.FILES]
        for _, target, _ in self.setup.FILES:
            open(target, "w").close()
        failed = subprocess.CalledProcessError(1, "systemctl")
        with mock.patch.object(self.setup.subprocess, "run", side_effect=failed), \
                self.assertRaises(subprocess.CalledProcessError):
            self.quiet(self.setup.uninstall)
        self.assertTrue(all(os.path.exists(t) for _, t, _ in self.setup.FILES))


class FakeService:
    """Speaks the same socket protocol as tuf-fansd."""

    def __init__(self, path):
        self.state = {"mode": "auto", "cpu": 50, "gpu": 50, "applied": None, "boost": False, "message": ""}
        self.log, self.lock = [], threading.Lock()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(path)
        self.listener.listen(8)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(client,), daemon=True).start()

    def serve(self, client):
        try:
            client.sendall(json.dumps(self.state).encode() + b"\n")
            for line in client.makefile():
                order = json.loads(line)
                with self.lock:
                    self.state["mode"] = order["cmd"]
                    if order["cmd"] == "manual":
                        pair = order["cpu"], order["gpu"]
                        self.state.update(cpu=pair[0], gpu=pair[1], applied=pair)
                    self.log.append((order["cmd"], order.get("cpu"), order.get("gpu")))
                    client.sendall(json.dumps(self.state).encode() + b"\n")
        except OSError:
            pass


class FanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sock = os.path.join(self.dir.name, "sock")
        self.service = FakeService(self.sock)
        self.addCleanup(self.service.listener.close)
        self.env = {**os.environ, "FAN_SOCK": self.sock, "XDG_RUNTIME_DIR": self.dir.name}
        with mock.patch.dict(os.environ, self.env):
            self.fan = load("fan_under_test", "fan")
        self.fan.PAUSE = 0.001
        self.fan.rpm = lambda n: {self.fan.CPU_FAN: "3200", self.fan.GPU_FAN: "2900"}[n]     # both about 40%

    def run_fan(self, *args):
        self.service.log.clear()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.fan.main(list(args))
        return [entry[1:] for entry in self.service.log], out.getvalue()

    def assertGradual(self, steps):
        for before, after in zip(steps, steps[1:]):
            for i in (0, 1):
                self.assertLessEqual(abs(after[i] - before[i]), self.fan.STEP, steps)

    def test_starts_from_the_current_speed(self):
        steps, _ = self.run_fan("60")
        self.assertGradual([(40, 40)] + steps)
        self.assertEqual(steps[-1], (60, 60))

    def test_each_fan_goes_its_own_way(self):
        self.run_fan("50")
        steps, out = self.run_fan("75%", "31")
        self.assertGradual([(50, 50)] + steps)
        self.assertEqual(steps[-1], (75, 31))
        self.assertIn("CPU 75%   GPU 31%", out)

    def test_max_auto_and_status(self):
        self.assertEqual(self.run_fan("max")[0][-1], (100, 100))
        self.run_fan("auto")
        self.assertEqual(self.service.state["mode"], "auto")
        steps, out = self.run_fan()
        self.assertEqual(steps, [])
        self.assertIn("automatic", out)

    def test_rejects_bad_input(self):
        for args in (["10"], ["101"], ["-5"], ["abc"], ["1", "2", "3"], ["60", "x"]):
            with self.subTest(args), self.assertRaises(SystemExit):
                self.run_fan(*args)
            self.assertEqual(self.service.log, [])

    def test_percent_from_rpm(self):
        for table in (self.fan.CPU_RPM, self.fan.GPU_RPM):
            for pct, rpm in table:
                self.assertEqual(self.fan.percent(str(rpm), table), pct)
            self.assertEqual(self.fan.percent("0", table), 20)
            self.assertEqual(self.fan.percent("9000", table), 100)

    def test_newer_command_wins(self):
        command = [sys.executable, "-I", os.path.join(HERE, "fan")]
        slow = subprocess.Popen(command + ["max"], env=self.env, stdout=subprocess.PIPE, text=True)
        time.sleep(1)
        subprocess.run(command + ["auto"], env=self.env, stdout=subprocess.DEVNULL, check=True, timeout=10)
        self.assertIn("newer fan command", slow.communicate(timeout=10)[0])
        self.assertEqual(self.service.state["mode"], "auto")

    def test_says_when_the_service_is_not_running(self):
        run = subprocess.run([sys.executable, "-I", os.path.join(HERE, "fan")], capture_output=True, text=True,
                             env={**self.env, "FAN_SOCK": self.sock + "x"}, timeout=10)
        self.assertIn("not running", run.stderr)


if __name__ == "__main__":
    unittest.main(warnings="ignore")
