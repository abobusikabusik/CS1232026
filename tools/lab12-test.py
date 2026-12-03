#!/usr/bin/env python3
"""Перевірка ЛР 12: потоки ядра, черга робіт і синхронізація.

    python3 tools/lab12-test.py КАТАЛОГ [--output O] [--buildroot BR] [--bench]

КАТАЛОГ  — ваш каталог submissions/ГРУПА_Прізвище (у ньому br2-external/).
--output — каталог збирання Buildroot (той, що передавали як O=...):
           без нього перевіряється лише дерево, без образу.
--buildroot — дерево Buildroot: тоді ще й utils/check-package.
--accel  — auto (типово), kvm або tcg.
--smp    — скільки процесорів дати гостю (типово 4, але не більше, ніж є).
--bench  — наприкінці поміряти всі режими count і cfg (кілька хвилин у TCG).

Образ запускається з -snapshot: файл rootfs.ext2 не змінюється, тож
навмисне взаємоблокування в t_hung_task не зачепить ваш образ.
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
ap.add_argument("--smp", type=int, default=min(4, os.cpu_count() or 2),
                help="кількість процесорів гостя")
ap.add_argument("--timeout", type=int, default=600,
                help="скільки секунд чекати на login: (TCG без KVM повільний)")
ap.add_argument("--bench", action="store_true",
                help="поміряти всі режими count і cfg")
A = ap.parse_args()

D = os.path.abspath(A.dir)
EXT = os.path.join(D, "br2-external")
O = os.path.abspath(A.output) if A.output else None
results = []
INFO = {}

KERNEL_OPTS = ("CONFIG_DEBUG_KERNEL", "CONFIG_PROVE_LOCKING", "CONFIG_LOCK_STAT",
               "CONFIG_DEBUG_ATOMIC_SLEEP", "CONFIG_DETECT_HUNG_TASK",
               "CONFIG_SOFTLOCKUP_DETECTOR")
COUNT_MODES = ("none", "atomic", "spin", "mutex", "percpu")
CFG_MODES = ("none", "spin", "rw", "rcu")
DEADLOCK_KO = "/lib/modules/$(uname -r)/updates/lab12_deadlock.ko"


class Skip(Exception):
    pass


def test(fn):
    name = fn.__name__
    try:
        msg = fn()
    except Skip as e:
        print(f"SKIP {name}: {e}")
        return fn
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
    if not re.search(r"^name:\s*LAB12\s*$", desc, re.M):
        return "external.desc: має бути рядок 'name: LAB12'"
    if "package/lab12-sync/Config.in" not in read(EXT, "Config.in"):
        return "Config.in не підключає package/lab12-sync/Config.in"
    c = config_lines(read(EXT, "configs", "lab12_qemu_x86_64_defconfig"))
    if c.get("BR2_PACKAGE_LAB12_SYNC") != "y":
        return "у defconfig немає BR2_PACKAGE_LAB12_SYNC=y"
    host = c.get("BR2_TARGET_GENERIC_HOSTNAME", "").strip('"')
    if not re.fullmatch(r"lab12-[a-z][a-z0-9-]*", host):
        return "BR2_TARGET_GENERIC_HOSTNAME: lab12-прізвище латиницею"
    INFO["hostname"] = host
    ov = os.path.join(EXT, "board", "lab12", "rootfs-overlay")
    for f in ("etc/init.d/S09lab12", "usr/bin/lab12"):
        if not os.access(os.path.join(ov, f), os.X_OK):
            return f"rootfs-overlay/{f} не виконуваний (chmod +x)"
    return None


@test
def t_fragment():
    c = config_lines(read(EXT, "board", "lab12", "linux.fragment"))
    if c.get("CONFIG_LOCALVERSION") != '"-lab12"':
        return 'у linux.fragment немає CONFIG_LOCALVERSION="-lab12"'
    for k in KERNEL_OPTS:
        if c.get(k) != "y":
            return f"у linux.fragment немає {k}=y (TODO 1)"
    return None


@test
def t_sources():
    src = code(EXT, "package", "lab12-sync", "src", "lab12_sync.c")
    fin = func(src, "worker_finish")
    for p, why in ((r"atomic_dec_and_test\s*\(", "atomic_dec_and_test"),
                   (r"\bcomplete\s*\(", "complete()"),
                   (r"kthread_should_stop\s*\(", "kthread_should_stop()"),
                   (r"\bschedule\s*\(", "schedule()")):
        if not re.search(p, fin):
            return f"worker_finish: немає {why} (TODO 2a)"
    rt = func(src, "run_threads")
    for p in ("kthread_create", "kthread_bind", "wake_up_process",
              "wait_for_completion", "kthread_stop"):
        if not re.search(rf"\b{p}\s*\(", rt):
            return f"run_threads: немає {p}() (TODO 2b)"
    co = func(src, "count_once")
    for p, why in ((r"atomic64_inc\s*\(\s*&atomic_counter", "atomic64_inc(&atomic_counter)"),
                   (r"spin_lock\s*\(\s*&count_lock", "spin_lock(&count_lock)"),
                   (r"mutex_lock\s*\(\s*&count_mutex", "mutex_lock(&count_mutex)"),
                   (r"this_cpu_inc\s*\(\s*pcpu_counter", "this_cpu_inc(pcpu_counter)")):
        if not re.search(p, co):
            return f"count_once: немає {why} (TODO 3)"
    rc = func(src, "read_cfg")
    for p, why in ((r"spin_lock\s*\(\s*&cfg_spin", "spin_lock(&cfg_spin)"),
                   (r"read_lock\s*\(\s*&cfg_rw", "read_lock(&cfg_rw)"),
                   (r"rcu_read_lock\s*\(", "rcu_read_lock()"),
                   (r"rcu_dereference\s*\(\s*cfg_rcu", "rcu_dereference(cfg_rcu)")):
        if not re.search(p, rc):
            return f"read_cfg: немає {why} (TODO 4)"
    wr = func(src, "cfg_writer_fn")
    if not re.search(r"write_lock\s*\(\s*&cfg_rw", wr):
        return "cfg_writer_fn: немає write_lock(&cfg_rw) (TODO 5)"
    if not re.search(r"rcu_(replace|assign)_pointer\s*\(\s*cfg_rcu", wr):
        return "cfg_writer_fn: нова версія не публікується через rcu_replace_pointer (TODO 5)"
    if not re.search(r"kfree_rcu\s*\(|call_rcu\s*\(|synchronize_rcu\s*\(", wr):
        return "cfg_writer_fn: стара версія не чекає пільгового періоду (TODO 5)"
    if re.search(r"\bkfree\s*\(\s*old\s*\)", wr) and not re.search(r"synchronize_rcu\s*\(", wr):
        return "cfg_writer_fn: kfree(old) без synchronize_rcu — читач ще може тримати old"
    if not re.search(r"schedule_delayed_work\s*\(\s*&cfg_writer", wr):
        return "cfg_writer_fn: робота не ставить себе в чергу знову (TODO 5)"
    dl = func(code(EXT, "package", "lab12-sync", "src", "lab12_deadlock.c"), "transfer_ordered")
    if len(re.findall(r"mutex_lock\s*\(", dl)) < 2 or not re.search(r"->id", dl):
        return "lab12_deadlock.c: transfer_ordered не блокує обидва рахунки за id (TODO 6)"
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
    for k in KERNEL_OPTS:
        if c.get(k) != "y":
            return f"у .config ядра {k} не y: фрагмент не застосовано (make linux-reconfigure)"
    rel = read(kd, "include", "config", "kernel.release").strip()
    INFO["release"] = rel
    if not rel.endswith("-lab12"):
        return f"версія ядра {rel}, а має закінчуватися на -lab12"
    for f in ("bzImage", "rootfs.ext2", "start-qemu.sh"):
        if not os.path.isfile(os.path.join(O, "images", f)):
            return f"немає images/{f}"
    INFO["bzImage"] = os.path.getsize(os.path.join(O, "images", "bzImage"))
    return None


@test
def t_output_files():
    need_output()
    rel = INFO.get("release")
    if not rel:
        raise Skip("невідома версія ядра (див. t_output_kernel)")
    t = os.path.join(O, "target")
    for name in ("lab12_sync", "lab12_deadlock"):
        if not os.path.isfile(os.path.join(t, "lib", "modules", rel, "updates", name + ".ko")):
            return f"немає /lib/modules/{rel}/updates/{name}.ko"
    if not os.access(os.path.join(t, "usr", "bin", "lab12"), os.X_OK):
        return "немає виконуваного /usr/bin/lab12 (overlay)"
    ko = os.path.join(t, "lib", "modules", rel, "updates", "lab12_deadlock.ko")
    if shutil.which("modinfo"):
        r = subprocess.run(["modinfo", ko], capture_output=True, text=True)
        for p in ("mode", "transfers"):
            if not re.search(rf"^parm:\s+{p}:\S", r.stdout, re.M):
                return f"modinfo lab12_deadlock: параметр {p} без опису"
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


def lab12(con, args, timeout=300):
    code, out = con.sh(f"lab12 {args}", timeout)
    lines = [l for l in out.splitlines() if re.match(r"^(count|cfg) mode=", l)]
    return code, parse_result(lines[-1] if lines else ""), out


def dmesg_has(con, pattern):
    _, out = con.sh(f"echo CNT=$(dmesg | grep -cE '{pattern}')")
    m = re.search(r"CNT=(\d+)", out)
    return int(m.group(1)) if m else 0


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
    if not rel.endswith("-lab12"):
        return f"uname -r = {rel}"
    for f in ("/proc/lockdep", "/proc/lock_stat", "/proc/sys/kernel/hung_task_timeout_secs"):
        code, _ = con.sh(f"test -e {f}")
        if code != 0:
            return f"немає {f}: фрагмент TODO 1 не потрапив у ядро"
    _, n = con.sh("nproc")
    INFO["nproc"] = n
    if int(n) < 2:
        return f"у гостя {n} процесор: гонку не побачити (QEMU -smp 2 або більше)"
    _, kt = con.sh("ps -o ppid | grep -cx ' *2'")
    INFO["kthreads"] = kt
    return None


@test
def t_threads():
    con = vm()
    code, out = con.sh("modprobe lab12_sync && test -w /proc/lab12_sync")
    if code != 0:
        return f"modprobe lab12_sync: {out}"
    code, res, out = lab12(con, "count atomic 2 1000")
    if code != 0 or res.get("got") != "2000":
        return f"'lab12 count atomic 2 1000' має дати got=2000: {out!r} (TODO 2, 3)"
    # Потоки видно під час роботи, і їх немає після.
    _, out = con.sh("(lab12 count mutex 2 100000 > /tmp/c.out &); sleep 0.3; "
                    "ps -o stat,comm | grep -c 'lab12/c'; "
                    "while [ ! -s /tmp/c.out ]; do sleep 0.2; done; ps -o comm | grep -c 'lab12/c'",
                    timeout=300)
    nums = out.split()
    if len(nums) < 2 or nums[0] != "2":
        return f"під час 'count mutex 2' мало бути 2 потоки lab12/c*, а видно {nums[:1]}"
    if nums[1] != "0":
        return "після експерименту потоки lab12/c* лишилися: kthread_stop не викликано?"
    return None


@test
def t_count():
    con = vm()
    n = max(2, min(4, int(INFO.get("nproc", 2))))
    res = {}
    for m in COUNT_MODES:
        code, r, out = lab12(con, f"count {m} {n} 100000", timeout=600)
        if code != 0 or "got" not in r:
            return f"count {m}: {out[-200:]!r}"
        res[m] = r
        if m != "none" and r["lost"] != "0":
            return f"count {m} {n}: lost={r['lost']} — збільшення не захищене (TODO 3)"
    INFO["count_lost_none"] = f"{res['none']['lost']} з {res['none']['expected']}"
    INFO["count_ns_per_inc"] = {m: res[m]["ns_per_inc"] for m in COUNT_MODES}
    return None


@test
def t_cfg():
    con = vm()
    res = {}
    for m in CFG_MODES:
        code, r, out = lab12(con, f"cfg {m} 2 500", timeout=600)
        if code != 0 or "reads" not in r:
            return f"cfg {m}: {out[-200:]!r}"
        res[m] = r
        if int(r["updates"]) < 10:
            return (f"cfg {m}: updates={r['updates']} за 500 мс — робота не ставить себе "
                    "в чергу знову (TODO 5)")
        if m != "none" and r["bad"] != "0":
            return f"cfg {m}: bad={r['bad']} — читач бачив розірвану версію (TODO 4, 5)"
        if int(r["reads"]) < 1000:
            return f"cfg {m}: reads={r['reads']} — читачі майже не читали"
    INFO["cfg_bad_none"] = res["none"]["bad"]
    INFO["cfg_ns_per_read"] = {m: res[m]["ns_per_read"] for m in CFG_MODES}
    return None


@test
def t_clean_log():
    con = vm()
    _, out = con.sh("dmesg | grep -E 'suspicious RCU usage|BUG:|WARNING:|possible circular|"
                    "inconsistent lock state|Oops' | head -3")
    if out:
        return f"після count і cfg у dmesg є попередження lockdep/RCU: {out!r}"
    return None


@test
def t_unload():
    con = vm()
    if "lab12_sync" not in con.sh("cat /proc/modules")[1]:
        raise Skip("модуль не завантажено (t_threads)")
    # rmmod посеред експерименту: має дочекатися його кінця і прибрати все.
    code, out = con.sh("(lab12 cfg rcu 2 2000 > /tmp/u.out 2>&1 &); sleep 0.5; "
                       "rmmod lab12_sync; echo rmmod=$?; sleep 0.5; cat /tmp/u.out; "
                       "test ! -e /proc/lab12_sync && echo gone", timeout=300)
    if "rmmod=0" not in out or "gone" not in out:
        return f"rmmod під час експерименту: {out[-200:]!r}"
    if dmesg_has(con, "Oops|BUG:|general protection") != 0:
        return "після rmmod посеред експерименту в dmesg є Oops/BUG"
    code, _ = con.sh("modprobe lab12_sync && lab12 count atomic 2 1000 >/dev/null && rmmod lab12_sync")
    if code != 0:
        return "після rmmod модуль не завантажується вдруге"
    return None


@test
def t_bench():
    con = vm()
    if not A.bench:
        raise Skip("не вказано --bench")
    con.sh("modprobe lab12_sync")
    n = int(INFO.get("nproc", 2))
    threads = sorted({1, 2, min(4, n)})
    table = {}
    for m in COUNT_MODES:
        for t in threads:
            _, r, _ = lab12(con, f"count {m} {t} 200000", timeout=900)
            table[f"{m}/{t}"] = f"{r.get('ns_per_inc')} нс, lost={r.get('lost')}"
    for m in CFG_MODES:
        _, r, _ = lab12(con, f"cfg {m} 2 2000", timeout=900)
        table[f"cfg {m}/2"] = f"{r.get('ns_per_read')} нс на читання, bad={r.get('bad')}"
    con.sh("echo 0 > /proc/sys/kernel/prove_locking")
    _, r, _ = lab12(con, "count spin 1 200000", timeout=900)
    table["spin/1 prove_locking=0"] = f"{r.get('ns_per_inc')} нс"
    con.sh("echo 1 > /proc/sys/kernel/prove_locking; rmmod lab12_sync")
    INFO["bench"] = table
    return None


@test
def t_transfer_ordered():
    con = vm()
    code, out = con.sh(f"rmmod lab12_deadlock 2>/dev/null; insmod {DEADLOCK_KO} transfers=500; echo rc=$?", timeout=600)
    _, line = con.sh("dmesg | grep 'lab12_deadlock: mode=0' | tail -1")
    if "sum=2000" not in line or "A=500 B=1500" not in line:
        return f"mode=0: {line or out!r} (очікували A=500 B=1500 sum=2000; TODO 6)"
    if dmesg_has(con, "possible circular locking") != 0:
        return "mode=0: lockdep повідомив про можливе взаємоблокування — порядок не глобальний"
    con.sh("rmmod lab12_deadlock")
    return None


@test
def t_lockdep():
    con = vm()
    con.sh(f"rmmod lab12_deadlock 2>/dev/null; insmod {DEADLOCK_KO} mode=1; rmmod lab12_deadlock", timeout=300)
    if dmesg_has(con, "WARNING: possible circular locking dependency detected") < 1:
        return "mode=1: у dmesg немає звіту lockdep 'possible circular locking dependency'"
    INFO["lockdep_report"] = "так"
    return None


@test
def t_atomic_sleep():
    con = vm()
    con.sh(f"rmmod lab12_deadlock 2>/dev/null; insmod {DEADLOCK_KO} mode=3; rmmod lab12_deadlock", timeout=300)
    if dmesg_has(con, "BUG: sleeping function called from invalid context") < 1:
        return "mode=3: немає 'BUG: sleeping function called from invalid context'"
    _, taint = con.sh("cat /proc/sys/kernel/tainted")
    INFO["tainted_after_bugs"] = taint
    return None


@test
def t_hung_task():
    con = vm()
    # Останнім: потоки mode=2 зависнуть назавжди, модуль не вивантажиться.
    con.sh(f"rmmod lab12_deadlock 2>/dev/null; insmod {DEADLOCK_KO} mode=2")
    t0 = time.monotonic()
    while time.monotonic() - t0 < 120:
        if dmesg_has(con, r"INFO: task lab12/(AB|BA):[0-9]+ blocked for more than") > 0:
            break
        time.sleep(5)
    else:
        return "за 120 с khungtaskd не повідомив про lab12/AB чи lab12/BA у стані D"
    INFO["hung_task_s"] = round(time.monotonic() - t0)
    _, st = con.sh("ps -o stat,comm | grep 'lab12/' | awk '{print $1}' | sort | uniq -c")
    INFO["hung_states"] = " ".join(st.split())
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
