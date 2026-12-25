#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""Manual fan control:  fan | fan 60 | fan 60 40 (cpu gpu) | fan max | fan auto
Talks to the tuf-fansd service. Speeds are 20-100% and change gradually, about 5% per second.
The service forces 100% by itself, at once, if the laptop overheats."""
import glob, json, os, socket, sys, time

SOCK = os.environ.get("FAN_SOCK", "/run/tuf-fans/sock")
LATEST = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "fan-latest")
STEP, PAUSE = 2, 0.4          # percent per step, seconds between steps
CPU_FAN, GPU_FAN = 2, 1       # this board labels its two fans the wrong way round
# RPM measured on this laptop at each percentage, used to start from the current speed when on automatic
CPU_RPM = [(20, 1600), (35, 2800), (40, 3200), (60, 4500), (100, 6600)]
GPU_RPM = [(20, 1400), (30, 2100), (40, 2900), (100, 6400)]


def rpm(n):
    for p in glob.glob(f"/sys/devices/platform/asus-nb-wmi/hwmon/hwmon*/fan{n}_input"):
        with open(p) as f:
            return f.read().strip()
    return "?"


def percent(speed, table):
    """The percentage that gives about this many RPM."""
    if not speed.isdigit():
        return 40
    speed = int(speed)
    for (p0, r0), (p1, r1) in zip(table, table[1:]):
        if speed <= r1:
            return max(20, round(p0 + (speed - r0) * (p1 - p0) / (r1 - r0)))
    return 100


def show(s):
    if s["mode"] == "auto":
        print("Fans: automatic (BIOS)")
    else:
        cpu, gpu = s["applied"] or (s["cpu"], s["gpu"])
        print(f"Fans: manual   CPU {cpu}%   GPU {gpu}%")
        if s["boost"]:
            print("Overheat protection is on, so both fans are at 100% until it cools down.")
    print(f"Now:  CPU {rpm(CPU_FAN)} RPM   GPU {rpm(GPU_FAN)} RPM")


def take_over():
    """Makes this the latest fan command, so an older one that is still changing the speed stops."""
    try:
        with open(LATEST, "w") as f:
            f.write(str(os.getpid()))
        time.sleep(0.05)
    except OSError:
        pass


def still_latest():
    try:
        with open(LATEST) as f:
            return f.read() == str(os.getpid())
    except OSError:
        return True


class Service:
    def __init__(self):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(4)
        self.s.connect(SOCK)
        self.lines = self.s.makefile()

    def ask(self, want=None):
        """Sends an order if given, and returns the service's state once it has taken effect."""
        if want:
            self.s.sendall(json.dumps(want).encode() + b"\n")
        for line in self.lines:
            state = json.loads(line)
            if not want or (state["mode"] == want["cmd"]
                            and (want["cmd"] == "auto" or (state["cpu"], state["gpu"]) == (want["cpu"], want["gpu"]))):
                return state
            if state["message"].startswith("Orden rechazada"):
                sys.exit(f"The fan service refused that: {state['message']}")
        sys.exit("The fan service closed the connection.")


def toward(now, goal):
    return min(now + STEP, goal) if now < goal else max(now - STEP, goal)


def ramp(service, cpu, gpu):
    state = service.ask()
    if state["mode"] == "manual":
        now = state["cpu"], state["gpu"]
    else:
        now = percent(rpm(CPU_FAN), CPU_RPM), percent(rpm(GPU_FAN), GPU_RPM)
    live = sys.stdout.isatty()
    try:
        while True:
            now = toward(now[0], cpu), toward(now[1], gpu)
            state = service.ask({"cmd": "manual", "cpu": now[0], "gpu": now[1], "keep": True})
            if live:
                print(f"\rChanging gradually:  CPU {now[0]}%   GPU {now[1]}%   ", end="", flush=True)
            if now == (cpu, gpu):
                break
            time.sleep(PAUSE)
            if not still_latest():
                print("\nA newer fan command took over." if live else "A newer fan command took over.")
                return
    except KeyboardInterrupt:
        sys.exit(f"\nStopped. The fans stay at CPU {now[0]}%, GPU {now[1]}%.")
    if live:
        print("\r" + " " * 50 + "\r", end="")
    show(state)


def main(args):
    if args in ([], ["status"]):
        return show(Service().ask())
    if args == ["auto"]:                     # the BIOS changes the speed gradually by itself
        service = Service()
        take_over()
        return show(service.ask({"cmd": "auto"}))
    if args == ["max"]:
        args = ["100"]
    values = [a.rstrip("%") for a in args]
    if len(values) not in (1, 2) or not all(v.isascii() and v.isdigit() for v in values):
        sys.exit("Use:  fan | fan 60 | fan 60 40 (cpu gpu) | fan max | fan auto")
    cpu, gpu = int(values[0]), int(values[-1])
    if not all(20 <= v <= 100 for v in (cpu, gpu)):
        sys.exit("Pick a speed from 20 to 100. For quieter than that, use: fan auto")
    service = Service()
    take_over()
    ramp(service, cpu, gpu)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (FileNotFoundError, ConnectionRefusedError):
        sys.exit("The fan service is not running. Start it with:  sudo systemctl start tuf-fansd")
    except PermissionError:
        sys.exit("Your user is not allowed to use the fan service (it needs the wheel or sudo group).")
    except (BrokenPipeError, ConnectionResetError):
        sys.exit("The fan service stopped while the speed was changing.")
    except TimeoutError:
        sys.exit("The fan service did not answer.")
