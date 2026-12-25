# TUF F15 fan control for Linux

Manual fan speed for the **ASUS TUF Gaming F15 FX506HC**, without changing the power profile.

**The usual Linux fan tools do not work on this laptop. This one does.** `asusctl` fan curves, `pwm1_enable` and
`asus-fan-control` all fail on the FX506HC ([here is why](#why-the-usual-tools-do-not-work-on-this-laptop)). This project gives you
one simple command, tested on the real hardware, with built-in overheat protection.

```
fan            show the current speeds
fan 60         both fans at 60%
fan 60 40      CPU fan at 60%, GPU fan at 40%
fan max        both at 100%
fan auto       give control back to the BIOS
```

<img src="docs/usage.png" width="760" alt="Terminal showing fan, fan 60 40 and fan auto, each with the mode and the current CPU and GPU fan speeds">

Speeds go from 20% to 100% and change gradually, about 5% per second.

> [!WARNING]
> **Only for the FX506HC.** This writes to the laptop's fan chip through a channel ASUS does not document. The setup and
> the service refuse to run on any other board; do not remove that check. Use it at your own risk, without any warranty.

Check your model with `cat /sys/class/dmi/id/board_name`. It must say exactly `FX506HC`.

## Install

You need Linux with systemd and Python 3.10 or newer; there is nothing else to download. Tested on Arch Linux with BIOS 316; other distributions should work but are untested.

```
git clone https://github.com/aryan-ssh/fan-control-FX506HC.git
cd fan-control-FX506HC
sudo ./setup.py
```

Close games and heavy apps before the last command. It takes about 30 seconds and the fans get loud. The setup:

1. checks that the BIOS does not use the same channel;
2. reads the temperature and fan speeds from the chip and compares them with what Linux reports;
3. runs the fans at 100% and then 35%, and puts them back on automatic;
4. installs the service and the `fan` command **only if all of that worked**.

<img src="docs/setup-checks.png" width="760" alt="Terminal showing the setup checks passing: no BIOS conflict, matching sensor readings, and fans following 100% and 35%">

To update, run `git pull` and then `sudo ./setup.py` again. Your user must be in the `wheel` group (`sudo` on Debian and Ubuntu).

## Safety

The fan chip does not protect the laptop while a speed is set by hand, so a small service (`tuf-fansd`) looks after it. It:

- sets both fans to 100% at once if the CPU averages 85 °C over 5 seconds or touches 97 °C, or the GPU reaches 82 °C;
- goes back to the BIOS if it cannot read the CPU temperature, and when it stops, crashes or hangs;
- goes back to the BIOS before sleep, and to your speed after waking;
- always starts on automatic, so a speed you set does not survive a reboot.

A low fixed speed still lets the laptop get hot. For games, use `fan auto` or a high speed.

**If something seems wrong:** `sudo systemctl stop tuf-fansd` gives control back to the BIOS. If the fans stay stuck, shut
the laptop down fully and start it again.

## Why the usual tools do not work on this laptop

- `asusctl fan-curve`: the BIOS offers no fan curves.
- `pwm1_enable`: the BIOS answers "done" to the full-speed command and does nothing.
- `asus-fan-control`: this model is not in its list, and it uses an ACPI path (`PCI0`) that is called `PC00` here.

What works is a mailbox on I/O ports `0x25C` and `0x25D`, which MyASUS uses on Windows for its fan test.
The commands are listed at the top of `asus_saio.py`.

## Problems

- **"Operation not permitted" during setup:** some systems block direct hardware access while Secure Boot is on.
- **"The fan service is not running":** `sudo systemctl start tuf-fansd`, then look at `journalctl -u tuf-fansd`. Its own messages are in Spanish.
- **The CPU and GPU fans look swapped in other tools:** this board labels them the wrong way round. `fan` corrects it.
- **Slower or faster changes:** edit `PAUSE` near the top of `fan` and run the setup again.

## Uninstall

```
sudo ./setup.py uninstall
```

Run it in the folder you installed from. It gives the fans back to the BIOS and removes everything the setup installed.

## Tests

These use a simulated fan chip and never touch the real one:

```
python3 test_fan.py
python3 test_tuf_fansd.py
```

## Credits and licence

The service and the way to talk to the fan chip come from
[EstebanCapdebilla/tuf-fans](https://github.com/EstebanCapdebilla/tuf-fans), which also has a desktop app with fan curves.
Its protocol comes from [G-Helper](https://github.com/seerge/g-helper) by seerge.

| Files | Origin |
|---|---|
| `asus_saio.py`, `tuf-fans-sleep`, `test_tuf_fansd.py` | tuf-fans, commit `ba2d94868bce`, unchanged |
| `tuf-fansd`, `tuf-fansd.service` | same commit; changed so the allowed group can be `sudo` as well as `wheel` |
| `fan`, `setup.py`, `test_fan.py` | written for this project |

Licensed under the [GPL 3.0 or later](LICENSE), like tuf-fans. Not connected with ASUS, G-Helper or tuf-fans.
