#!/usr/bin/env python3
"""Перевірка ЛР 13: драйвер символьного пристрою.

    python3 tools/lab13-test.py КАТАЛОГ [--output O] [--buildroot BR] [--bench]

КАТАЛОГ  — ваш каталог submissions/ГРУПА_Прізвище (у ньому br2-external/).
--output — каталог збирання Buildroot (той, що передавали як O=...):
           без нього перевіряється лише дерево, без образу.
--buildroot — дерево Buildroot: тоді ще й utils/check-package.
--accel  — auto (типово), kvm або tcg.
--smp    — скільки процесорів дати гостю (типово 2).
--bench  — наприкінці поміряти пропускну здатність пристрою, каналу
           і блокових пристроїв з різним розміром порції.

Образ запускається з -snapshot: файл rootfs.ext2 не змінюється.
Кожен тест друкує OK, FAIL з поясненням або SKIP; наприкінці — N/M.
"""
import argparse
import os
import re
import select
import shutil
import subprocess
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("dir")
ap.add_argument("--output")
ap.add_argument("--buildroot")
ap.add_argument("--accel", choices=("auto", "kvm", "tcg"), default="auto",
                help="auto: KVM, якщо /dev/kvm доступний; tcg — примусово без KVM")
ap.add_argument("--smp", type=int, default=min(2, os.cpu_count() or 2),
                help="кількість процесорів гостя")
ap.add_argument("--timeout", type=int, default=600,
                help="скільки секунд чекати на login: (TCG без KVM повільний)")
ap.add_argument("--bench", action="store_true",
                help="поміряти пропускну здатність")
A = ap.parse_args()

D = os.path.abspath(A.dir)
EXT = os.path.join(D, "br2-external")
SRC = os.path.join(EXT, "package", "lab13-chardev", "src")
O = os.path.abspath(A.output) if A.output else None
results = []
INFO = {}

KERNEL_OPTS = {"CONFIG_BLK_DEV_RAM": "m", "CONFIG_BLK_DEV_NULL_BLK": "m",
               "CONFIG_HARDENED_USERCOPY": "y", "CONFIG_PROVE_LOCKING": "y",
               "CONFIG_DEBUG_ATOMIC_SLEEP": "y"}
TODO1 = ("CONFIG_BLK_DEV_RAM", "CONFIG_BLK_DEV_NULL_BLK", "CONFIG_HARDENED_USERCOPY")
DEV0, DEV1 = "/dev/lab13-0", "/dev/lab13-1"


class Skip(Exception):
    pass


class Fail(Exception):
    pass


def test(fn):
    name = fn.__name__
    try:
        msg = fn()
    except Skip as e:
        print(f"SKIP {name}: {e}")
        return fn
    except Fail as e:
        msg = str(e)
    except subprocess.TimeoutExpired:
        msg = "завис (timeout)"
    except FileNotFoundError as e:
        msg = f"немає файла {e.filename}"
    except Exception as e:  # noqa: BLE001
        msg = f"виняток {type(e).__name__}: {e}"
    ok = msg is None
    results.append(ok)
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + ("" if ok else f": {msg}"))
    sys.stdout.flush()
    return fn


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def code(*parts):
    """Текст C без коментарів: підказки в TODO не мають зараховуватися."""
    text = read(*parts)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


def func(src, name):
    """Тіло функції name (до першої '}' на початку рядка)."""
    m = re.search(rf"^[^\n;]*\b{name}\s*\([^;{{]*?\)\s*\{{(.*?)\n\}}", src, re.S | re.M)
    return m.group(1) if m else ""


def config_lines(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"^((?:BR2|CONFIG)_\w+)=(.*)$", line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def parse_result(line):
    return dict(re.findall(r"(\w+)=(\S+)", line))


# ───────────────────────── дерево br2-external ─────────────────────────

@test
def t_tree():
    desc = read(EXT, "external.desc")
    if not re.search(r"^name:\s*LAB13\s*$", desc, re.M):
        return "external.desc: має бути рядок 'name: LAB13'"
    if "package/lab13-chardev/Config.in" not in read(EXT, "Config.in"):
        return "Config.in не підключає package/lab13-chardev/Config.in"
    c = config_lines(read(EXT, "configs", "lab13_qemu_x86_64_defconfig"))
    if c.get("BR2_PACKAGE_LAB13_CHARDEV") != "y":
        return "у defconfig немає BR2_PACKAGE_LAB13_CHARDEV=y"
    host = c.get("BR2_TARGET_GENERIC_HOSTNAME", "").strip('"')
    if not re.fullmatch(r"lab13-[a-z][a-z0-9-]*", host):
        return "BR2_TARGET_GENERIC_HOSTNAME: lab13-прізвище латиницею"
    INFO["hostname"] = host
    ov = os.path.join(EXT, "board", "lab13", "rootfs-overlay")
    if not os.access(os.path.join(ov, "etc/init.d/S09lab13"), os.X_OK):
        return "rootfs-overlay/etc/init.d/S09lab13 не виконуваний (chmod +x)"
    for f in ("lab13_ring.c", "lab13ctl.c", "lab13_ioctl.h", "Makefile", "COPYING"):
        if not os.path.isfile(os.path.join(SRC, f)):
            return f"немає package/lab13-chardev/src/{f}"
    return None


@test
def t_fragment():
    c = config_lines(read(EXT, "board", "lab13", "linux.fragment"))
    if c.get("CONFIG_LOCALVERSION") != '"-lab13"':
        return 'у linux.fragment немає CONFIG_LOCALVERSION="-lab13"'
    for k in TODO1:
        if c.get(k) != KERNEL_OPTS[k]:
            return f"у linux.fragment немає {k}={KERNEL_OPTS[k]} (TODO 1)"
    return None


@test
def t_sources():
    src = code(SRC, "lab13_ring.c")
    checks = [
        ("lab13_dev_setup", [r"\bkmalloc\s*\(", r"\bmutex_init\s*\(", r"\binit_waitqueue_head\s*\(",
                             r"\bcdev_init\s*\(", r"\bcdev_add\s*\(", r"\bdevice_create\s*\(",
                             r"\bIS_ERR\s*\(", r"\bgoto\b"], "TODO 2a"),
        ("lab13_init", [r"\balloc_chrdev_region\s*\(", r"\bclass_register\s*\(",
                        r"\blab13_dev_setup\s*\(", r"\bgoto\b", r"\bunregister_chrdev_region\s*\(",
                        r"\blab13_dev_teardown\s*\("], "TODO 2b"),
        ("lab13_open", [r"\bcontainer_of\s*\(", r"private_data", r"\bstream_open\s*\("], "TODO 3a"),
        ("lab13_release", [(r"opens\s*--|opens\s*-=|--\s*\w+->st\.opens", "d->st.opens--")],
         "TODO 3b"),
        ("lab13_read", [r"\bcopy_to_user\s*\(", r"\bwait_event_interruptible\s*\(\s*d->readq",
                        r"O_NONBLOCK", r"EAGAIN", r"ERESTARTSYS", r"\bring_consume\s*\(",
                        r"\bwake_up_interruptible\s*\(\s*&d->writeq"], "TODO 4"),
        ("lab13_write", [r"\bcopy_from_user\s*\(", r"\bwait_event_interruptible\s*\(\s*d->writeq",
                         r"O_NONBLOCK", r"\bring_produce\s*\(",
                         r"\bwake_up_interruptible\s*\(\s*&d->readq"], "TODO 5"),
        ("lab13_poll", [(r"\bpoll_wait\s*\([^;]*readq", "poll_wait для readq"),
                        (r"\bpoll_wait\s*\([^;]*writeq", "poll_wait для writeq"),
                        r"EPOLLIN", r"EPOLLOUT"], "TODO 6"),
        ("lab13_ioctl", [r"LAB13_IOC_GET_STATS", r"LAB13_IOC_RESIZE", r"\bcopy_to_user\s*\(",
                         r"\b(get_user|copy_from_user)\s*\(", r"EBUSY", r"EINVAL", r"ENOTTY"],
         "TODO 7"),
    ]
    for fn, pats, todo in checks:
        body = func(src, fn)
        if not body:
            return f"не знайдено функцію {fn}"
        for p in pats:
            p, what = p if isinstance(p, tuple) else (p, re.sub(r"\\[bs]\*?|\\", "", p))
            if not re.search(p, body):
                return f"{fn}: немає {what} ({todo})"
    for fn in ("lab13_read", "lab13_write", "lab13_ioctl", "lab13_poll"):
        if re.search(r"\bspin_lock", func(src, fn)):
            return f"{fn}: спін-блокування поруч із copy_*_user — у драйвері для цього м'ютекс"
    return None


@test
def t_check_package():
    if not A.buildroot:
        raise Skip("не вказано --buildroot")
    cp = os.path.join(A.buildroot, "utils", "check-package")
    files = []
    for root, _, names in os.walk(EXT):
        for n in names:
            if n.endswith((".mk", ".in", ".desc")) or n.startswith("S") and "init.d" in root:
                files.append(os.path.join(root, n))
    r = subprocess.run([cp, "-b"] + files, capture_output=True, text=True, timeout=120)
    warn = re.search(r"(\d+) warnings generated", r.stdout + r.stderr)
    if r.returncode != 0 or not warn or warn.group(1) != "0":
        tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
        return "check-package: " + " | ".join(tail)
    return None


# ───────────────────────── результат збирання ─────────────────────────

def need_output():
    if not O:
        raise Skip("не вказано --output")


def kernel_build_dir():
    for d in sorted(os.listdir(os.path.join(O, "build"))):
        p = os.path.join(O, "build", d)
        if d.startswith("linux-") and not d.startswith("linux-headers") \
                and os.path.isfile(os.path.join(p, ".config")):
            return p
    return None


@test
def t_output_kernel():
    need_output()
    kd = kernel_build_dir()
    if not kd:
        return "немає build/linux-*/.config: ядро не зібрано"
    c = config_lines(read(kd, ".config"))
    for k, v in KERNEL_OPTS.items():
        if c.get(k) != v:
            return f"у .config ядра {k} не {v}: фрагмент не застосовано (make linux-reconfigure)"
    rel = read(kd, "include", "config", "kernel.release").strip()
    INFO["release"] = rel
    if not rel.endswith("-lab13"):
        return f"версія ядра {rel}, а має закінчуватися на -lab13"
    for f in ("bzImage", "rootfs.ext2", "start-qemu.sh"):
        if not os.path.isfile(os.path.join(O, "images", f)):
            return f"немає images/{f}"
    return None


@test
def t_output_files():
    need_output()
    rel = INFO.get("release")
    if not rel:
        raise Skip("невідома версія ядра (див. t_output_kernel)")
    t = os.path.join(O, "target")
    ko = os.path.join(t, "lib", "modules", rel, "updates", "lab13_ring.ko")
    if not os.path.isfile(ko):
        return f"немає /lib/modules/{rel}/updates/lab13_ring.ko"
    for m in ("brd", "null_blk"):
        found = False
        for root, _, names in os.walk(os.path.join(t, "lib", "modules", rel, "kernel", "drivers", "block")):
            found = found or any(n.startswith(m + ".ko") for n in names)
        if not found:
            return f"немає модуля {m}.ko: TODO 1 (=m) не застосовано"
    ctl = os.path.join(t, "usr", "bin", "lab13ctl")
    if not os.access(ctl, os.X_OK):
        return "немає виконуваного /usr/bin/lab13ctl: BUILD_CMDS/INSTALL_TARGET_CMDS пакета"
    if shutil.which("file"):
        r = subprocess.run(["file", "-b", ctl], capture_output=True, text=True)
        if "x86-64" not in r.stdout:
            return f"/usr/bin/lab13ctl зібрано не для x86-64: {r.stdout.strip()}"
    if shutil.which("modinfo"):
        r = subprocess.run(["modinfo", ko], capture_output=True, text=True)
        for p in ("ndevs", "bufsize"):
            if not re.search(rf"^parm:\s+{p}:\S", r.stdout, re.M):
                return f"modinfo lab13_ring: параметр {p} без опису"
    INFO["ko_bytes"] = os.path.getsize(ko)
    return None


# ───────────────────────── запуск у QEMU ─────────────────────────

class Console:
    def __init__(self, images):
        self.buf = b""
        self.log = open(os.path.join(TMPLOG, "console.log"), "wb")
        cmd = ["qemu-system-x86_64", "-M", "pc", "-m", "256", "-smp", str(A.smp),
               "-kernel", os.path.join(images, "bzImage"),
               "-drive", f"file={os.path.join(images, 'rootfs.ext2')},if=virtio,format=raw",
               "-snapshot",
               "-append", "rootwait root=/dev/vda console=ttyS0",
               "-display", "none", "-serial", "stdio", "-monitor", "none",
               "-no-reboot",
               "-nic", "user,model=virtio-net-pci"]
        self.kvm = A.accel == "kvm" or (A.accel == "auto" and os.access("/dev/kvm", os.W_OK))
        if self.kvm:
            cmd[1:1] = ["-enable-kvm", "-cpu", "host"]
        else:
            cmd[1:1] = ["-accel", "tcg,thread=multi"]
        self.t0 = time.monotonic()
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
        os.set_blocking(self.p.stdout.fileno(), False)

    def _pump(self, timeout):
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        if r:
            data = os.read(self.p.stdout.fileno(), 65536)
            if not data:
                raise EOFError("QEMU завершився")
            self.buf += data
            self.log.write(data)
            self.log.flush()

    def expect(self, pattern, timeout):
        rx = re.compile(pattern)
        end = time.monotonic() + timeout
        while True:
            m = rx.search(self.buf)
            if m:
                self.buf = self.buf[m.end():]
                return m
            left = end - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired("expect", timeout)
            self._pump(min(left, 0.5))

    def send(self, text):
        self.p.stdin.write(text.encode())
        self.p.stdin.flush()

    def sh(self, cmd, timeout=120):
        """Виконати команду в оболонці гостя; повертає (код, вивід)."""
        self.send(f'echo "__B""EGIN__"; {cmd}; echo "__E""ND__$?"\n')
        self.expect(rb"__BEGIN__\r?\n", timeout)
        m = self.expect(rb"(?s)(.*?)__END__(\d+)", timeout)
        out = m.group(1).decode(errors="replace").replace("\r", "")
        return int(m.group(2)), out.strip()

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        self.log.close()


TMPLOG = os.path.abspath(".")
VM = {}


def vm():
    need_output()
    if "con" in VM:
        return VM["con"]
    if "error" in VM:
        raise Skip("система не завантажилась (див. t_boot)")
    raise Skip("t_boot не запускався")


def kv(line):
    return dict(re.findall(r"(\w+)=(\S+)", line))


def ctl(con, args, timeout=120):
    code, out = con.sh(f"lab13ctl {args}", timeout)
    last = out.splitlines()[-1] if out else ""
    return code, kv(last), out


def dmesg_has(con, pattern):
    _, out = con.sh(f"echo CNT=$(dmesg | grep -cE '{pattern}')")
    m = re.search(r"CNT=(\d+)", out)
    return int(m.group(1)) if m else 0


def loaded(con):
    return "lab13_ring " in con.sh("cat /proc/modules")[1]


def need_module(con):
    if not loaded(con):
        code, out = con.sh("modprobe lab13_ring")
        if code != 0:
            raise Fail(f"модуль не завантажується (див. t_register): {out[-120:]}")


@test
def t_boot():
    need_output()
    if not shutil.which("qemu-system-x86_64"):
        return "немає qemu-system-x86_64: sudo apt install qemu-system-x86"
    con = Console(os.path.join(O, "images"))
    try:
        con.expect(rb"login: ", A.timeout)
    except Exception as e:  # noqa: BLE001
        VM["error"] = str(e)
        con.close()
        return f"не дочекалися login: ({type(e).__name__}); журнал консолі — console.log"
    INFO["accel"] = ("KVM" if con.kvm else "TCG") + f", -smp {A.smp}"
    try:
        con.send("root\n")
        m = con.expect(rb"Password: |# ", 60)
        if m.group(0).startswith(b"Password"):
            con.send("\n")
            con.expect(rb"# ", 60)
        con.send("stty -echo; dmesg -n 1; PS1='# '\n")
        con.expect(rb"# ", 30)
    except Exception as e:  # noqa: BLE001
        VM["error"] = str(e)
        con.close()
        return "login: є, але оболонки root немає; див. console.log"
    VM["con"] = con
    return None


@test
def t_kernel():
    con = vm()
    _, rel = con.sh("uname -r")
    if not rel.endswith("-lab13"):
        return f"uname -r = {rel}"
    _, n = con.sh("nproc")
    INFO["nproc"] = n
    if int(n) < 2:
        return f"у гостя {n} процесор: одночасних читачів і письменників не перевірити (-smp 2)"
    return None


@test
def t_register():
    con = vm()
    code, out = con.sh("modprobe lab13_ring")
    if code != 0:
        return f"modprobe lab13_ring: {out[-200:]!r} (TODO 2)"
    _, dev = con.sh("grep ' lab13$' /proc/devices")
    m = re.match(r"\s*(\d+) lab13", dev)
    if not m:
        return "у /proc/devices немає lab13: alloc_chrdev_region (TODO 2b)"
    major = m.group(1)
    INFO["major"] = major
    for i in (0, 1):
        _, ls = con.sh(f"ls -l /dev/lab13-{i}")
        mm = re.match(r"(c\S+)\s+\d+\s+\S+\s+\S+\s+(\d+),\s*(\d+)", ls)
        if not mm:
            return f"немає символьного пристрою /dev/lab13-{i}: device_create (TODO 2a): {ls!r}"
        if mm.group(2) != major or mm.group(3) != str(i):
            return f"/dev/lab13-{i} має номер {mm.group(2)},{mm.group(3)}, а не {major},{i}"
        if not mm.group(1).startswith("crw-rw-rw-"):
            return f"/dev/lab13-{i}: права {mm.group(1)}, а не crw-rw-rw-"
    _, sz = con.sh("cat /sys/class/lab13/lab13-0/size /sys/class/lab13/lab13-1/dev")
    if sz.split() != ["4096", f"{major}:1"]:
        return f"sysfs: size і dev = {sz.split()} (очікували 4096 і {major}:1)"
    return None


@test
def t_readwrite():
    con = vm()
    need_module(con)
    con.sh(f"lab13ctl clear {DEV0} >/dev/null; lab13ctl clear {DEV1} >/dev/null")
    _, out = con.sh(f"echo hello > {DEV0}; cat /sys/class/lab13/lab13-0/used "
                    f"/sys/class/lab13/lab13-1/used; dd if={DEV0} bs=64 count=1 2>/dev/null")
    if out.split() != ["6", "0", "hello"]:
        return f"echo hello > {DEV0}; dd ...: {out.split()} (очікували used 6 і 0, потім hello; TODO 3–5)"
    # Кільце з переходом через кінець: 3000 + (2000 прочитали) + 3000 = 4000 байтів.
    code, out = con.sh(
        f"head -c 3000 /dev/urandom > /tmp/a; head -c 3000 /dev/urandom > /tmp/b; "
        f"cat /tmp/a > {DEV0}; dd if={DEV0} of=/tmp/r1 bs=2000 count=1 2>/dev/null; "
        f"cat /tmp/b > {DEV0}; dd if={DEV0} of=/tmp/r2 bs=8000 count=1 2>/dev/null; "
        "head -c 2000 /tmp/a | cmp - /tmp/r1 && "
        "{ tail -c 1000 /tmp/a; cat /tmp/b; } | cmp - /tmp/r2 && echo SAME; wc -c < /tmp/r2")
    if "SAME" not in out:
        return f"дані через кінець кільця перекручено або не всі: {out!r} (TODO 4–5)"
    return None


@test
def t_blocking():
    con = vm()
    need_module(con)
    con.sh(f"lab13ctl clear {DEV0} >/dev/null; lab13ctl clear {DEV1} >/dev/null")
    _, out = con.sh(f"(dd if={DEV0} of=/tmp/w bs=64 count=1 2>/dev/null &); sleep 1; "
                    "ps -o stat,comm | awk '$2==\"dd\" {print $1}'; "
                    f"echo wake > {DEV0}; sleep 0.5; cat /tmp/w; "
                    f"lab13ctl stats {DEV0}")
    lines = out.split()
    if not lines or not lines[0].startswith("S"):
        return f"читач порожнього пристрою мав спати (стан S), а бачимо {lines[:1]} (TODO 4)"
    if "wake" not in out:
        return "після запису читач не прокинувся або не отримав дані"
    if kv(out.splitlines()[-1]).get("reads_blocked", "0") == "0":
        return "reads_blocked = 0 (TODO 4)"
    # Письменник на повному буфері: 5000 байтів у буфер на 4096.
    _, out = con.sh(f"(head -c 5000 /dev/zero > {DEV1}; echo done > /tmp/wd) & sleep 1; "
                    f"cat /sys/class/lab13/lab13-1/used; test -e /tmp/wd && echo EARLY; "
                    f"dd if={DEV1} of=/dev/null bs=4096 count=1 2>/dev/null; sleep 0.5; "
                    "cat /sys/class/lab13/lab13-1/used; cat /tmp/wd")
    v = out.split()
    if v[:1] != ["4096"] or "EARLY" in v or v[-2:] != ["904", "done"]:
        return (f"письменник на повному буфері: {v} (очікували 4096, потім після читання "
                "904 і done; TODO 5)")
    # Сигнал будить читача: сон переривний (S), а не D.
    _, out = con.sh(f"lab13ctl clear {DEV0} >/dev/null; (cat {DEV0} > /dev/null &); sleep 0.5; "
                    "P=$(pidof cat); kill $P; sleep 0.5; pidof cat || echo GONE")
    if "GONE" not in out:
        return "читач у read не завершився після kill: сон має бути переривним (-ERESTARTSYS)"
    return None


@test
def t_nonblock_poll():
    con = vm()
    need_module(con)
    code, r, out = ctl(con, f"nonblock {DEV0}")
    if r.get("read") != "EAGAIN" or r.get("write") != "EAGAIN" or r.get("filled") != "4096":
        return f"lab13ctl nonblock: {out!r} (очікували read=EAGAIN filled=4096 write=EAGAIN)"
    _, r, out = ctl(con, f"poll {DEV0}")
    if (r.get("in"), r.get("out")) != ("0", "1"):
        return f"poll на порожньому: {out!r} (очікували in=0 out=1; TODO 6)"
    con.sh(f"echo x > {DEV0}")
    _, r, out = ctl(con, f"poll {DEV0}")
    if (r.get("in"), r.get("out")) != ("1", "1"):
        return f"poll з даними: {out!r} (очікували in=1 out=1; TODO 6)"
    con.sh(f"lab13ctl clear {DEV0}")
    code, r, out = ctl(con, f"wake {DEV0}")
    if code != 0 or r.get("woke") != "1":
        return f"epoll не прокинувся від запису іншого процесу: {out!r} (poll_wait, TODO 6)"
    INFO["epoll_wake_ms"] = r.get("after_ms")
    return None


@test
def t_ioctl():
    con = vm()
    need_module(con)
    con.sh(f"lab13ctl clear {DEV1}")
    _, r, out = ctl(con, f"resize {DEV1} 8192")
    _, sz = con.sh("cat /sys/class/lab13/lab13-1/size")
    if r.get("result") != "OK" or sz != "8192":
        return f"resize 8192 на порожньому: {out!r}, size={sz} (TODO 7)"
    con.sh(f"echo data > {DEV1}")
    _, r, out = ctl(con, f"resize {DEV1} 1024")
    if r.get("result") != "EBUSY":
        return f"resize з даними в буфері має дати EBUSY: {out!r}"
    _, r, out = ctl(con, f"resize {DEV1} 5")
    if r.get("result") != "EINVAL":
        return f"resize 5 має дати EINVAL: {out!r}"
    _, r, out = ctl(con, f"stats {DEV1}")
    if r.get("size") != "8192" or r.get("used") != "5" or r.get("minor") != "1":
        return f"stats: {out!r} (очікували size=8192 used=5 minor=1; TODO 7)"
    con.sh(f"lab13ctl clear {DEV1}; lab13ctl resize {DEV1} 4096")
    code, r, out = ctl(con, f"efault {DEV0}")
    if code != 0:
        return (f"lab13ctl efault: {out!r} — поганий вказівник має давати EFAULT "
                "(а не Oops), невідома команда — ENOTTY")
    if dmesg_has(con, "Oops|BUG:|general protection") != 0:
        return "після поганих вказівників у dmesg є Oops/BUG"
    return None


@test
def t_concurrent():
    con = vm()
    need_module(con)
    con.sh("echo 0 > /proc/lock_stat 2>/dev/null")
    # Два письменники в один пристрій, один читач: усі байти мають дійти.
    code, out = con.sh(
        f"lab13ctl clear {DEV0} >/dev/null; "
        f"(head -c 300000 /dev/zero > {DEV0} &); (head -c 300000 /dev/zero > {DEV0} &); "
        f"dd if={DEV0} bs=1000 count=600 iflag=fullblock 2>/dev/null | wc -c", timeout=300)
    if out.strip().splitlines()[-1:] != ["600000"]:
        return f"два письменники по 300000 байтів, читач отримав {out!r}"
    code, r, out = ctl(con, f"bench {DEV0} 512 2", timeout=300)
    if code != 0 or r.get("bytes") != str(2 << 20):
        return f"lab13ctl bench: {out!r}"
    _, st = con.sh("grep -m1 ' &d->lock:' /proc/lock_stat")
    f = st.split()
    if len(f) >= 9:
        INFO["lock_stat_d_lock"] = f"очікувань {f[2]}, захоплень {f[8]}"

    return None


@test
def t_unload():
    con = vm()
    need_module(con)
    code, out = con.sh(f"exec 3< {DEV0}; rmmod lab13_ring; echo rc=$?; exec 3<&-")
    if "rc=0" in out:
        return "rmmod пройшов, коли пристрій був відкритий: cdev.owner = THIS_MODULE?"
    code, out = con.sh("rmmod lab13_ring && grep -c ' lab13$' /proc/devices; "
                       "ls /dev/lab13-* /sys/class/lab13 2>&1 | grep -c 'No such'")
    if out.split() != ["0", "2"]:
        return f"після rmmod лишилося: {out!r} (номери, /dev чи /sys/class/lab13; lab13_exit)"
    code, out = con.sh("for k in 1 2 3; do modprobe lab13_ring ndevs=3 && "
                       "test -c /dev/lab13-2 && rmmod lab13_ring || echo FAIL$k; done")
    if "FAIL" in out:
        return f"цикл modprobe ndevs=3/rmmod: {out!r}"
    code, out = con.sh("modprobe lab13_ring ndevs=9; echo rc=$?; ls /sys/class | grep -c lab13")
    if "rc=0" in out or not out.endswith("0"):
        return f"modprobe ndevs=9 мав відмовити й нічого не лишити: {out!r}"
    con.sh("modprobe lab13_ring")
    return None


@test
def t_clean_log():
    con = vm()
    _, out = con.sh("dmesg | grep -E 'BUG:|WARNING:|possible circular|inconsistent lock state|"
                    "Oops|sleeping function|suspicious RCU' | head -3")
    if out:
        return f"у dmesg є попередження ядра: {out!r}"
    _, t = con.sh("cat /proc/sys/kernel/tainted")
    INFO["tainted"] = t
    return None


@test
def t_block():
    con = vm()
    code, out = con.sh("modprobe brd rd_nr=1 rd_size=16384 && modprobe null_blk && "
                       "ls -l /dev/ram0 /dev/nullb0")
    if code != 0:
        return f"modprobe brd / null_blk: {out[-200:]!r} (TODO 1)"
    if not all(l.startswith("b") for l in out.splitlines()):
        return f"/dev/ram0 і /dev/nullb0 мають бути блоковими: {out!r}"
    code, out = con.sh("mkswap /dev/ram0 >/dev/null && swapon /dev/ram0 && "
                       "grep -c '^/dev/ram0' /proc/swaps && swapoff /dev/ram0")
    if code != 0 or out.split()[-1:] != ["1"]:
        return f"простір підкачки на /dev/ram0: {out[-200:]!r}"
    _, sch = con.sh("for d in vda nullb0 ram0; do echo \"$d: $(cat /sys/block/$d/queue/scheduler "
                    "2>/dev/null || echo bio) mq=$(ls /sys/block/$d/mq 2>/dev/null | wc -l)\"; done")
    INFO["block_queues"] = " | ".join(sch.splitlines())
    return None


@test
def t_bench():
    con = vm()
    if not A.bench:
        raise Skip("не вказано --bench")
    need_module(con)
    table = {}
    for bs, mb in ((1, 1), (64, 8), (512, 16), (4096, 32), (65536, 32)):
        for tgt in (DEV0, "pipe"):
            _, r, _ = ctl(con, f"bench {tgt} {bs} {mb}", timeout=900)
            name = "dev" if tgt != "pipe" else "pipe"
            table[f"{name} bs={bs}"] = (f"{r.get('MBps')} МБ/с, {r.get('ns_per_byte')} нс/Б, "
                                        f"{r.get('bytes_per_read')} Б на read")
    con.sh(f"lab13ctl clear {DEV0}; lab13ctl resize {DEV0} 65536")
    _, r, _ = ctl(con, f"bench {DEV0} 65536 32", timeout=900)
    table["dev(64K) bs=65536"] = (f"{r.get('MBps')} МБ/с, {r.get('ns_per_byte')} нс/Б, "
                                  f"{r.get('bytes_per_read')} Б на read")
    con.sh(f"lab13ctl resize {DEV0} 4096")
    for dev, mode in (("/dev/ram0", ""), ("/dev/ram0", "direct"), ("/dev/nullb0", "direct"),
                      ("/dev/null", "")):
        _, r, _ = ctl(con, f"wbench {dev} 4096 16 {mode}", timeout=600)
        table[f"wbench {dev} {mode}".strip()] = f"{r.get('MBps')} МБ/с, {r.get('us_per_call')} мкс на write"
    INFO["bench"] = table
    return None


@test
def t_poweroff():
    con = vm()
    con.send("poweroff -f\n")
    try:
        con.p.wait(timeout=120)
    except subprocess.TimeoutExpired:
        con.close()
        return "після poweroff QEMU не завершився за 120 с"
    con.close()
    VM.pop("con", None)
    return None


if "con" in VM:
    VM["con"].close()

if INFO:
    print("\nВиміряно:")
    for k, v in INFO.items():
        if isinstance(v, dict):
            v = "\n    " + "\n    ".join(f"{a:24} {b}" for a, b in v.items())
        print(f"  {k:20} {v}")
print(f"\n{sum(results)}/{len(results)}")
sys.exit(0 if results and all(results) else 1)
