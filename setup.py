#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""sudo ./setup.py              tests manual fan control on this laptop, then installs it only if every check passes
sudo ./setup.py uninstall    gives the fans back to the BIOS and removes everything that was installed
The fans always go back to automatic at the end of the test."""
import contextlib, grp, importlib.util, io, os, pwd, shutil, signal, subprocess, sys, time

sys.dont_write_bytecode = True      # under sudo it would leave a root-owned __pycache__ in the user's folder
HERE = os.path.dirname(os.path.realpath(__file__))
LOG = os.path.join(HERE, "setup-log.txt")
FILES = [("fan", "/usr/local/bin/fan", 0o755),
         ("tuf-fansd", "/usr/local/lib/tuf-fans/tuf-fansd", 0o755),
         ("tuf-fansd.service", "/etc/systemd/system/tuf-fansd.service", 0o644),
         ("tuf-fans-sleep", "/usr/lib/systemd/system-sleep/tuf-fans", 0o755)]
HOT, STEP = 85, 1.0
SERVICE = "tuf-fansd.service"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Stop(Exception):
    pass


def say(text=""):
    print(text, flush=True)
    with open(LOG, "a") as f:
        f.write(text + "\n")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hold(saio, m, pct, seconds):
    for fan in (0, 1):
        saio.speed(fan, pct)
    for i in range(seconds):
        time.sleep(STEP)
        temp = m.kernel_cpu_temp()
        if i % 3 == 2:
            say(f"   {pct:3d}%  fans {m.kernel_rpm(0)} / {m.kernel_rpm(1)} RPM   CPU {temp}C")
        if temp is None or temp >= HOT:
            raise Stop(f"CPU at {temp}C, stopping the test")
    return m.kernel_rpm(0), m.kernel_rpm(1)


def test(m):
    say("1. Does the BIOS use the same fan channel?")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        m.scan_dsdt()
    if "ninguna" not in out.getvalue():      # the only wording that means "no conflict"
        raise Stop("could not rule out a conflict: " + out.getvalue().strip())
    say("   no conflict")
    saio = m.Saio()
    try:
        say("2. Does the fan chip answer correctly? (read only)")
        if saio.inb(m.CMD) == 0xFF:
            raise Stop("nothing answers on this channel")
        temp, ktemp = saio.cpu_temp(), m.kernel_cpu_temp()
        say(f"   CPU temperature: chip {temp}C, Linux {ktemp}C")
        if ktemp is None or abs(temp - ktemp) > 20:
            raise Stop("the temperatures do not match")
        for fan in (0, 1):
            rpm, krpm = saio.rpm(fan), m.kernel_rpm(fan)
            say(f"   fan {fan}: chip {rpm} RPM, Linux {krpm} RPM")
            if krpm is None or abs(rpm - krpm) > 500:
                raise Stop("the fan speeds do not match")
        say("3. Do the fans obey?")
        try:
            saio.manual(True)
            high, low = hold(saio, m, 100, 12), hold(saio, m, 35, 12)
        finally:
            for s in SIGNALS:                # a second Ctrl+C must not interrupt this part
                signal.signal(s, signal.SIG_IGN)
            for attempt in range(5):
                try:
                    saio.manual(False)
                    say("   fans are back on automatic")
                    break
                except m.SaioError as e:
                    say(f"   retrying automatic: {e}")
                    time.sleep(0.2)
            else:
                say("   COULD NOT return to automatic. Shut the laptop down fully and start it again.")
        if any(h - l < 800 for h, l in zip(high, low)):
            raise Stop(f"the fans did not follow: {high} RPM at 100%, {low} RPM at 35%")
        say(f"   yes: {high[0]} / {high[1]} RPM at 100%, {low[0]} / {low[1]} RPM at 35%")
    finally:
        saio.close()


def pick_group(user):
    """The admin group whose members may set fan speeds: wheel on Arch and Fedora, sudo on Debian and Ubuntu."""
    found = [g.gr_name for g in grp.getgrall() if g.gr_name in ("wheel", "sudo")]
    if not found:
        raise Stop("this system has neither a wheel nor a sudo group")
    mine = set()
    if user:
        gids = os.getgrouplist(user, pwd.getpwnam(user).pw_gid)
        mine = {g for g in found if grp.getgrnam(g).gr_gid in gids}
    return max(mine or found), bool(mine)      # "wheel" sorts after "sudo", so it wins if both fit


def install():
    say("4. Installing")
    user = os.environ.get("SUDO_USER")
    group, member = pick_group(user)
    for name, target, mode in FILES:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(os.path.join(HERE, name), target)
        if name == SERVICE:
            with open(target) as f:
                text = f.read()
            with open(target, "w") as f:
                f.write(text.replace("TUF_FANS_GROUP=wheel", "TUF_FANS_GROUP=" + group))
        os.chmod(target, mode)
        say(f"   {target}")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", SERVICE], check=True)
    state = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True).stdout.strip()
    say(f"   service: {state}")
    if state != "active":
        raise Stop("the service did not start; see: journalctl -u tuf-fansd")
    if user and not member:
        say(f"   {user} is not in the {group} group and cannot use it yet. Run:  sudo usermod -aG {group} {user}")
        say("   and then log out and back in.")


def uninstall():
    targets = {name: target for name, target, _ in FILES}
    if os.path.exists(targets[SERVICE]):      # stopping it gives the fans back to the BIOS, so that comes first
        subprocess.run(["systemctl", "disable", "--now", SERVICE], check=True)
    for target in targets.values():
        with contextlib.suppress(FileNotFoundError):
            os.remove(target)
            print("removed", target)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(targets["tuf-fansd"]))
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print("Uninstalled. The BIOS controls the fans.")


def main(args):
    if args not in ([], ["uninstall"]):
        sys.exit(__doc__)
    if os.geteuid() != 0:
        sys.exit("Run this with sudo:  sudo ./setup.py")
    if not shutil.which("systemctl"):
        sys.exit("This needs systemd.")
    if args == ["uninstall"]:
        try:
            return uninstall()
        except subprocess.CalledProcessError as e:
            sys.exit(f"Could not uninstall: {e}")
    with open("/sys/class/dmi/id/board_name") as f:
        if f.read().strip() != "FX506HC":
            sys.exit("This only works on the FX506HC.")
    open(LOG, "w").close()
    running = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
    if running:
        say("The fan service is already installed. Stopping it to test and update it.")
        subprocess.run(["systemctl", "stop", SERVICE], check=True)
    def interrupt(*_):
        raise Stop("interrupted")
    for s in SIGNALS:
        signal.signal(s, interrupt)
    m = load("asus_saio")
    try:
        test(m)
        install()
        say("\nDone. Try:  fan 60")
        return 0
    except (Stop, m.SaioError, OSError, subprocess.CalledProcessError) as e:
        say(f"\nStopped: {e}")
        if isinstance(e, PermissionError) and e.filename in (None, "/dev/port"):
            say("The kernel refused direct hardware access. Some systems do that while Secure Boot is on.")
        if running:
            subprocess.run(["systemctl", "start", SERVICE])
            say("The fan service that was already installed has been started again.")
        return 1
    finally:
        if os.environ.get("SUDO_UID"):
            os.chown(LOG, int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID", -1)))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
