# ЛР 11. Сітнікова, КІ-31

## 1. Середовище виконання

- Система: Ubuntu 26.04 LTS у WSL 2 на Windows 11, архітектура x86-64.
- Процесор: Intel(R) Core(TM) i7-7700 CPU @ 3.60GHz.
- `/dev/kvm` є; стенд запускається з KVM (режим підтверджено рядком `accel` у виводі `lab11-test.py`).
- Buildroot: 2026.08.1 (`git describe`).
- clang: Ubuntu clang version 21.1.8.
- Ядро стенда: 6.18.7-lab11.

## 3. Відповіді на питання до звіту

### 1. Ядро стенда

Файл `.config` ядра зріс із 3756 рядків (ЛР 10) до 3830, тобто на 74 рядки. `bzImage` збільшився з 6 620 160 до 8 074 240 байтів, тобто на 1 454 080 байтів (приблизно 1,4 МіБ): у ядро додалися підтримка `bpf()`, JIT, точки трасування системних викликів і kprobes.

У tracefs є 92 підсистеми і 1453 точки трасування, з них 335 — входи в окремі системні виклики (`syscalls/sys_enter_*`).

За файлом `format` для `sys_enter_openat` контекст програми eBPF складається з полів: `common_*` (зсуви 0–7), `__syscall_nr` (зсув 8, розмір 4), `dfd` (зсув 16, розмір 8), `filename` (зсув 24, розмір 8), `flags` (зсув 32, розмір 8), `mode` (зсув 40, розмір 8). Отже, поле `filename` — це 8-байтовий вказівник `const char *` у пам'яті процесу за зсувом 24.

### 2. Символи ядра й експорт

У `/proc/kallsyms` 80 913 символів. У `Module.symvers` експортовано 5070 символів через `EXPORT_SYMBOL` і 4383 через `EXPORT_SYMBOL_GPL`, разом 9453, тобто близько 11,7% від усіх символів ядра.

Для автора модуля це означає, що викликати можна лише ці 9453 функції й змінні, а 4383 з них доступні лише модулям із GPL-сумісною ліцензією. Kprobe ж може під'єднатися до неекспортованої функції, бо він не компонується із символом: він за адресою з `kallsyms` підміняє інструкцію на початку функції (точка зупину або перехід на обробник). Тому kprobe не залежить від списку експортованих символів, а лише від того, що адресу функції можна дізнатися і що функція не в чорному списку kprobes.

### 3. Модуль lab11_opencount: лічильники й параметри

За `openbench -n 1000 -r 1` модуль нарахував `matched: 1004`, тобто не рівно 1000. Додаткові 4 виклики належать самому `openbench` до початку циклу: динамічний завантажувач відкриває `/etc/ld.so.cache`, потім шукає `libc.so.6` у `/lib64/glibc-hwcaps/x86-64-v3/`, `/lib64/glibc-hwcaps/x86-64-v2/` і `/lib64/` (це видно в журналі при `verbose=1`). Лічильник `total` показав 1040: ще 36 викликів зробили інші процеси системи за той час.

Після завантаження модуля у файлі `/sys/module/lab11_opencount/taint` стоїть `O`, а `/proc/sys/kernel/tainted` змінився з 0 на 4096. Це біт 12 (`TAINT_OOT_MODULE`): модуль зібрано поза деревом ядра, і ядро записує це в журнал рядком `loading out-of-tree module taints kernel`.

На запис у `parameters/target` ядро відповіло `Permission denied`. Це задано в `lab11_opencount.c` у рядку `module_param_string(target, target, sizeof(target), 0444)`: права 0444 означають, що параметр можна лише читати, тож змінити його можна тільки під час завантаження модуля. Параметр `verbose` оголошено з правами 0644, і його root змінював під час роботи без помилок.

### 4. Вивантаження модуля і журнал

`tracepoint_synchronize_unregister()` потрібна, бо `tracepoint_probe_unregister()` лише прибирає пробник зі списку, а пробник, який уже запущений на іншому процесорі, ще виконується. Якби після цього ядро звільнило код модуля, той процесор виконував би вже звільнену пам'ять, тобто звертався б до видаленого коду, і це закінчилося б Oops. Виклик чекає, поки всі такі пробники завершаться. Тест майже ніколи цього не помітить, бо вікно гонитви дуже вузьке: пробник працює лічені сотні наносекунд, і треба, щоб на іншому процесорі саме в цей момент відбувся `openat` під час `rmmod`.

`verbose` читають через `READ_ONCE`, бо змінну можна змінити через sysfs з іншого процесора в будь-який момент, а пробник читає її без блокування: `READ_ONCE` змушує компілятор прочитати значення рівно один раз і не переставляти звернення. У пробнику використано `pr_info_ratelimited`, а не `pr_info`, бо пробник викликається на кожен `openat`, і звичайний `pr_info` залив би журнал і сповільнив систему. Це видно в моєму виводі: на третьому запуску з `verbose=1` у журналі лише один рядок `openat`, решту обмежувач відкинув.

## 5. Фрагменти виводу команд

### 5.1. Інформація про модуль lab11_opencount

```
filename:       /home/sonya/br-lab11/target/lib/modules/6.18.7-lab11/updates/lab11_opencount.ko
description:    LAB11: count openat() calls via the sys_enter tracepoint
author:         LAB11 student
license:        GPL
depends:
name:           lab11_opencount
retpoline:      Y
vermagic:       6.18.7-lab11 SMP preempt mod_unload
parm:           target:Process name (comm) to watch; set at load time, read-only (string)
parm:           verbose:Log every openat() of the target process (changeable at run time) (bool)
```

### 5.2. Вміст /proc/lab11_opencount після openbench

```
target:  openbench
verbose: 0
total:   1040
matched: 1004
```

### 5.3. Журнал із verbose=1 і pr_debug

```
lab11_opencount: openbench[163] openat /etc/ld.so.cache
lab11_opencount: openbench[163] openat /lib64/glibc-hwcaps/x86-64-v3/libc.so.6
lab11_opencount: openbench[163] openat /lib64/glibc-hwcaps/x86-64-v2/libc.so.6
lab11_opencount: openbench[163] openat /lib64/libc.so.6
lab11_opencount: openbench[163] openat /etc/hostname
lab11_opencount: openbench[163] openat /etc/hostname
lab11_opencount: openbench[163] openat /etc/hostname
```

Після `echo 'module lab11_opencount +p' > /proc/dynamic_debug/control`:

```
lab11_opencount: openbench[166] openat /lib64/glibc-hwcaps/x86-64-v2/libc.so.6
lab11_opencount: openbench[166] openat #1015
lab11_opencount: openbench[166] openat #1016
lab11_opencount: openbench[166] openat #1017
```
