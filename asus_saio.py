#!/usr/bin/env python3
"""asus_saio: control manual de ventiladores ASUS vía el buzón del EC en 0x25C/0x25D.

Reimplementa el protocolo que usa G-Helper experimental (clase AsusSAIO, v0.291),
el mismo que usa MyASUS para su "prueba de ventiladores":

  puertos   DATA = 0x25C, CMD/STATUS = 0x25D   (OBF = bit0, IBF = bit1)
  llamada   [espera IBF=0] CMD<-0xFF  [IBF=0] CMD<-cmd  [IBF=0] DATA<-b0,b1,b2 ...
            si hay respuesta: espera OBF=1 y lee DATA
  comandos  (cmd 0xDD, 3 bytes de datos; 0x02 = leer, 0x82 = escribir)
            0xDD 02 00 00      -> temperatura CPU (°C)
            0xDD 82 32 <fan>   -> seleccionar ventilador (0 = CPU, 1 = GPU)
            0xDD 02 34 00      -> RPM byte alto del ventilador seleccionado
            0xDD 02 33 00      -> RPM byte bajo
            0xDD 82 31 <1|0>   -> modo manual activado / desactivado (vuelve a la BIOS)
            0xDD 82 35 <pwm>   -> velocidad del ventilador seleccionado (0-255)

Requiere root (usa /dev/port). Uso:
  sudo ./asus_saio.py probe             # solo lecturas: DSDT, temperatura, RPM
  sudo ./asus_saio.py set cpu 60 10     # CPU al 60 % durante 10 s y vuelve a automático
  sudo ./asus_saio.py auto              # devolver el control a la BIOS (emergencia)
"""
import fcntl
import glob
import os
import signal
import sys
import time

DATA, CMD = 0x25C, 0x25D
OBF, IBF = 0x01, 0x02
START = 0xFF
FANS = {"cpu": 0, "gpu": 1}  # nombres del firmware: en el FX506HC están al revés (0 = derecho/GPU)
HWMON_INDEX = {0: 1, 1: 2}  # ventilador SAIO -> fanN_input de asus-nb-wmi

MIN_TEST_PCT, MAX_TEST_SECONDS, ABORT_TEMP = 20, 30, 88


class SaioError(RuntimeError):
    pass


class Saio:
    def __init__(self):
        self.fd = os.open("/dev/port", os.O_RDWR | os.O_SYNC)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SaioError("el EC está en uso; si es el servicio: sudo systemctl stop tuf-fansd")

    def close(self):
        os.close(self.fd)

    def inb(self, port):
        return os.pread(self.fd, 1, port)[0]

    def outb(self, port, value):
        if os.pwrite(self.fd, bytes([value & 0xFF]), port) != 1:
            raise SaioError(f"escritura fallida en 0x{port:X}")

    def _poll(self, ready, timeout, what):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if ready():
                return
            time.sleep(0.0002)
        raise SaioError(what)

    def _wait_ibf(self, cmd):
        self._poll(lambda: not (self.inb(CMD) & IBF), 0.2, f"IBF atascado (cmd 0x{cmd:02X})")

    def _drain(self, cmd):
        def empty():
            if self.inb(CMD) & OBF:
                self.inb(DATA)
                return False
            return True
        self._poll(empty, 0.2, f"OBF atascado (cmd 0x{cmd:02X})")

    def call(self, cmd, data, reply=False):
        self._drain(cmd)
        self._wait_ibf(cmd)
        self.outb(CMD, START)
        self._wait_ibf(cmd)
        self.outb(CMD, cmd)
        for b in data:
            self._wait_ibf(cmd)
            self.outb(DATA, b)
        self._wait_ibf(cmd)
        if not reply:
            return None
        self._poll(lambda: self.inb(CMD) & OBF, 0.05, f"sin respuesta (cmd 0x{cmd:02X})")
        return self.inb(DATA)

    # --- comandos de alto nivel (idénticos a G-Helper) ---
    def cpu_temp(self):
        return self.call(0xDD, [0x02, 0x00, 0x00], reply=True)

    def select(self, fan):
        self.call(0xDD, [0x82, 0x32, fan])

    def rpm(self, fan):
        self.select(fan)
        hi = self.call(0xDD, [0x02, 0x34, 0x00], reply=True)
        lo = self.call(0xDD, [0x02, 0x33, 0x00], reply=True)
        return 256 * hi + lo

    def manual(self, on):
        self.call(0xDD, [0x82, 0x31, 1 if on else 0])

    def speed(self, fan, pct):
        pwm = int(255 * max(0.0, min(100.0, pct)) / 100)
        self.select(fan)
        self.call(0xDD, [0x82, 0x35, pwm])
        return pwm


# --- lecturas de referencia del kernel (para contrastar) ---
def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def kernel_rpm(fan):
    for d in glob.glob("/sys/devices/platform/asus-nb-wmi/hwmon/hwmon*"):
        v = read(f"{d}/fan{HWMON_INDEX[fan]}_input")
        if v and v.isdigit():
            return int(v)
    return None


def kernel_cpu_temp():
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(f"{d}/name") == "coretemp":
            v = read(f"{d}/temp1_input")
            return int(v) // 1000 if v else None
    return None


# --- análisis de la DSDT: ¿qué región ACPI usa los puertos 0x25C/0x25D? ---
def scan_dsdt():
    try:
        aml = open("/sys/firmware/acpi/tables/DSDT", "rb").read()
    except OSError as e:
        print(f"  DSDT: no se pudo leer ({e})")
        return

    def const(i):
        op = aml[i]
        if op == 0x00:
            return 0, i + 1
        if op == 0x01:
            return 1, i + 1
        if op == 0xFF:
            return 0xFFFFFFFF, i + 1
        size = {0x0A: 1, 0x0B: 2, 0x0C: 4}.get(op)
        if not size:
            return None, i
        return int.from_bytes(aml[i + 1:i + 1 + size], "little"), i + 1 + size

    regions, i = [], 0
    while True:
        i = aml.find(b"\x5b\x80", i)
        if i < 0:
            break
        j = i + 2
        while j < len(aml) and aml[j] in (0x5C, 0x5E):  # prefijos \ y ^
            j += 1
        name = aml[j:j + 4]
        if not all(48 <= c <= 90 or c == 95 for c in name):
            i += 2
            continue
        j += 4
        space = aml[j]
        off, j = const(j + 1)
        length, _ = const(j) if off is not None else (None, j)
        if space == 1 and off is not None:
            regions.append((name.decode(), off, length))
        i += 2

    hits = [r for r in regions if r[2] and r[1] <= 0x25D and r[1] + r[2] > 0x25C]
    print(f"  DSDT: {len(regions)} regiones SystemIO con dirección fija")
    if hits:
        for name, off, length in hits:
            print(f"  DSDT: región «{name}» = puertos 0x{off:X}-0x{off + length - 1:X}  <-- usa el buzón")
    else:
        print("  DSDT: ninguna región ACPI fija usa 0x25C/0x25D (el kernel no compite por el buzón)")


def cmd_probe():
    print("== 1. Tabla ACPI")
    scan_dsdt()
    print("\n== 2. Buzón SAIO (0x25C/0x25D)")
    s = Saio()
    try:
        st = s.inb(CMD)
        print(f"  estado inicial: 0x{st:02X}  (0xFF = nada responde en ese puerto)")
        if st == 0xFF:
            raise SaioError("el puerto 0x25D devuelve 0xFF: no hay buzón aquí")
        t = s.cpu_temp()
        print(f"  temperatura CPU  EC: {t} °C   | kernel (coretemp): {kernel_cpu_temp()} °C")
        for name, fan in FANS.items():
            r = s.rpm(fan)
            print(f"  RPM {name.upper()}  EC: {r:5d}      | kernel (asus-nb-wmi): {kernel_rpm(fan)}")
    finally:
        s.close()
    print("\nSi las cifras del EC y del kernel se parecen, el canal funciona. No se cambió nada.")


def cmd_auto():
    s = Saio()
    try:
        s.manual(False)
    finally:
        s.close()
    print("Control devuelto a la BIOS (automático).")


def cmd_set(fan_name, pct, seconds):
    fan = FANS[fan_name]
    if not (pct == 0 or MIN_TEST_PCT <= pct <= 100):
        sys.exit(f"Porcentaje fuera de rango: usa 0 o {MIN_TEST_PCT}-100.")
    seconds = min(seconds, MAX_TEST_SECONDS)

    def bail(signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, bail)
    signal.signal(signal.SIGHUP, bail)

    s = Saio()
    try:
        before = {n: kernel_rpm(f) for n, f in FANS.items()}
        print(f"Antes: CPU {before['cpu']} RPM, GPU {before['gpu']} RPM")
        s.manual(True)
        pwm = s.speed(fan, pct)
        print(f"Modo manual ON; {fan_name.upper()} -> {pct} % (pwm 0x{pwm:02X}) durante {seconds} s")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(1)
            temp = kernel_cpu_temp()
            print(f"  CPU {kernel_rpm(0):5} RPM | GPU {kernel_rpm(1):5} RPM | {temp} °C")
            if temp and temp >= ABORT_TEMP:
                print(f"  ¡{temp} °C! Abortando por seguridad.")
                break
    except KeyboardInterrupt:
        print("\nInterrumpido.")
    finally:
        for attempt in range(3):
            try:
                s.manual(False)
                print("Modo manual OFF: control devuelto a la BIOS.")
                break
            except SaioError as e:
                print(f"  reintento {attempt + 1}: {e}")
                time.sleep(0.2)
        else:
            print("NO se pudo devolver el control. Ejecuta: sudo ./asus_saio.py auto  (o reinicia)")
        s.close()
    time.sleep(3)
    print(f"3 s después: CPU {kernel_rpm(0)} RPM, GPU {kernel_rpm(1)} RPM")


class Abort(Exception):
    pass


def cmd_bench(log_path):
    """Batería de pruebas: latencia, barrido %->RPM, cambio de perfil y 'proceso muerto'."""
    import subprocess

    log = open(log_path, "w")

    def say(msg=""):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    def guard():
        t = kernel_cpu_temp()
        if t and t >= 85:
            raise Abort(f"CPU a {t} °C")
        return t

    def watch(seconds, label, step=2):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(step)
            t = guard()
            say(f"    {label:<22} CPU {kernel_rpm(0):5} RPM | GPU {kernel_rpm(1):5} RPM | {t} °C")

    def profile():
        return read("/sys/firmware/acpi/platform_profile")

    def set_profile(name):
        r = subprocess.run(["asusctl", "profile", "set", name], capture_output=True, text=True, timeout=10)
        return r.returncode == 0

    def signal_abort(signum, _frame):
        raise Abort(f"señal {signum}")

    signal.signal(signal.SIGTERM, signal_abort)
    signal.signal(signal.SIGHUP, signal_abort)
    original_profile = profile()
    s = Saio()
    try:
        say(f"Perfil inicial: {original_profile} | CPU {kernel_rpm(0)} RPM, GPU {kernel_rpm(1)} RPM, {guard()} °C")

        # A. Latencia del buzón
        say("\n== A. Latencia del buzón (100 lecturas de temperatura)")
        times = []
        for _ in range(100):
            t0 = time.perf_counter()
            s.cpu_temp()
            times.append((time.perf_counter() - t0) * 1000)
        times.sort()
        say(f"    media {sum(times) / len(times):.2f} ms | mediana {times[50]:.2f} ms | peor {times[-1]:.2f} ms")
        t0 = time.perf_counter()
        r0, r1 = s.rpm(0), s.rpm(1)
        say(f"    lectura RPM de ambos por EC: {(time.perf_counter() - t0) * 1000:.1f} ms ({r0}/{r1})")

        # B. Barrido %->RPM (ambos ventiladores a la vez)
        say("\n== B. Barrido de % a RPM (ambos ventiladores, 6 s por paso)")
        s.manual(True)
        table = []
        for pct in (20, 30, 40, 50, 60, 70, 80, 90, 100, 50):
            s.speed(0, pct)
            s.speed(1, pct)
            time.sleep(6)
            guard()
            samples = [(s.rpm(0), s.rpm(1)) for _ in range(3)]
            cpu = sum(a for a, _ in samples) // 3
            gpu = sum(b for _, b in samples) // 3
            table.append((pct, cpu, gpu))
            say(f"    {pct:3d} %  (pwm 0x{int(255 * pct / 100):02X})  ->  CPU {cpu:5d} RPM | GPU {gpu:5d} RPM | {kernel_cpu_temp()} °C")

        # C. ¿El modo manual sobrevive a un cambio de perfil?
        say("\n== C. Cambio de perfil con el modo manual activo (ambos al 40 %)")
        s.speed(0, 40)
        s.speed(1, 40)
        watch(6, "manual 40 %")
        for name in ("Quiet", "Balanced"):
            ok = set_profile(name)
            say(f"    asusctl profile set {name}: {'ok' if ok else 'FALLÓ'} -> platform_profile={profile()}")
            watch(10, f"tras {name}")
        say("    (si las RPM siguen ~iguales, el perfil no saca al EC del modo manual)")

        # D. Simular que el programa muere sin restaurar: no se escribe nada al EC
        say("\n== D. Sin escribir nada al EC durante 90 s (¿tiene el EC un watchdog propio?)")
        s.speed(0, 40)
        s.speed(1, 40)
        watch(90, "sin tocar el EC", step=5)
        say("    (si las RPM siguen fijas, el EC NO vuelve solo a automático)")
    except (Abort, KeyboardInterrupt) as e:
        say(f"\n¡ABORTADO! {e}")
    except SaioError as e:
        say(f"\nError del EC: {e}")
    finally:
        # E. Restaurar siempre
        say("\n== E. Restaurando")
        for attempt in range(3):
            try:
                s.manual(False)
                say("    modo manual OFF (BIOS)")
                break
            except SaioError as e:
                say(f"    reintento {attempt + 1}: {e}")
                time.sleep(0.3)
        else:
            say("    ¡NO se pudo restaurar! Ejecuta: sudo ./asus_saio.py auto")
        s.close()
        if original_profile and profile() != original_profile:
            name = {"quiet": "Quiet", "balanced": "Balanced", "performance": "Performance"}.get(original_profile)
            if name:
                say(f"    perfil devuelto a {name}: {'ok' if set_profile(name) else 'FALLÓ'}")
        try:
            watch(45, "vuelta a la BIOS", step=5)
        except Abort as e:
            say(f"    {e}")
        say(f"Fin. Perfil: {profile()}")
        log.close()


def main():
    if os.geteuid() != 0:
        sys.exit("Necesita root: sudo ./asus_saio.py ...")
    args = sys.argv[1:]
    try:
        if args == ["probe"]:
            cmd_probe()
        elif args == ["auto"]:
            cmd_auto()
        elif len(args) == 2 and args[0] == "hold" and args[1].isdigit() and 50 <= int(args[1]) <= 100:
            # Deja el modo manual ACTIVO al salir (para la prueba de reinicio). Solo 50-100 %.
            s = Saio()
            try:
                s.manual(True)
                s.speed(0, int(args[1]))
                s.speed(1, int(args[1]))
            finally:
                s.close()
            print(f"Modo manual ACTIVO, ambos al {args[1]} %. Se queda así hasta: sudo ./asus_saio.py auto")
        elif args == ["bench"]:
            cmd_bench(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench-log.txt"))
        elif len(args) in (3, 4) and args[0] == "set" and args[1] in FANS:
            cmd_set(args[1], int(args[2]), int(args[3]) if len(args) == 4 else 10)
        else:
            sys.exit(__doc__)
    except SaioError as e:
        sys.exit(f"Error del EC: {e}")


if __name__ == "__main__":
    main()
