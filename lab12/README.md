# Лабораторна робота № 12

**Потоки ядра, черга робіт і синхронізація: гонка, блокування, RCU і взаємоблокування**

Повний текст роботи — у Google Classroom. Тут лише те, що потрібно для здачі.

## Що здається

```
lab12/submissions/ГРУПА_Прізвище/
├── br2-external/                               ← скопіювати з lab12/starter/
│   ├── external.desc, external.mk, Config.in   ← без змін
│   ├── configs/lab12_qemu_x86_64_defconfig     — ваші hostname і banner (make savedefconfig)
│   ├── board/lab12/
│   │   ├── linux.fragment                      — TODO 1
│   │   ├── post-image.sh                       ← без змін
│   │   └── rootfs-overlay/
│   │       ├── etc/init.d/S09lab12             ← без змін, виконуваний
│   │       ├── usr/bin/lab12                   ← без змін, виконуваний
│   │       └── root/.ssh/authorized_keys       — ваш ПУБЛІЧНИЙ ключ
│   └── package/lab12-sync/src/
│       ├── lab12_sync.c                        — TODO 2, 3, 4, 5
│       └── lab12_deadlock.c                    — TODO 6
└── REPORT.md
```

Стенд — Buildroot 2026.08.1 з ЛР 10–11 у новому каталозі збирання `~/br-lab12`; ядро
налагоджувальне (lockdep, `DEBUG_ATOMIC_SLEEP`, `khungtaskd`). Linux на x86-64 або WSL 2;
macOS і Windows на ARM не підходять. Збирання образу — домашнє завдання до заняття.

Модуль `lab12_deadlock` у режимах 1–3 навмисно ламає синхронізацію, а в режимі 2 вішає
потоки ядра назавжди: завантажуйте його лише в QEMU з `-snapshot`.

## Збирання, перевірка й вимірювання

Команди виконуються з вашого каталогу `lab12/submissions/ГРУПА_Прізвище/`.

```bash
cd ~/buildroot
make O=~/br-lab12 BR2_EXTERNAL=$OLDPWD/br2-external lab12_qemu_x86_64_defconfig
make -C ~/br-lab12 menuconfig && make -C ~/br-lab12 savedefconfig
make -C ~/br-lab12
cd -

python3 ../../../tools/lab12-test.py . --output ~/br-lab12 \
    --buildroot ~/buildroot --bench                          # має бути 19/19

make -C ~/br-lab12 lab12-sync-rebuild all                    # після зміни коду
make -C ~/br-lab12 linux-reconfigure lab12-sync-rebuild all  # після зміни фрагмента
~/br-lab12/images/start-qemu.sh -snapshot                    # вихід: Ctrl-A, X; LAB12_SMP=2 — менше процесорів
```

Тест запускає образ із `-snapshot`, заходить через послідовну консоль, перевіряє потоки,
усі режими `lab12 count` і `lab12 cfg`, вивантаження модуля посеред експерименту, ваш
`transfer_ordered`, звіти lockdep і `DEBUG_ATOMIC_SLEEP` і наостанок — справжнє
взаємоблокування, яке виявляє `khungtaskd`. З `--bench` він ще й міряє ціну кожного способу
синхронізації з 1, 2 і `nproc` потоками. Без `--output` перевіряються лише вихідні тексти.

## Що має бути в REPORT.md

Середовище (система, процесор і кількість ядер, `/dev/kvm`, скільки процесорів отримав гість) ·
вивід `lab12-test.py` · дві таблиці вимірювань (`count` і `cfg`) · `ps` з потоками ядра ·
трасування `cfg_writer_fn` · звіти lockdep, `DEBUG_ATOMIC_SLEEP` і `khungtaskd`, `tainted` ·
рядок `count_lock` з `/proc/lock_stat` · відповіді на десять питань для звіту · висновки ·
розділ «Використання ШІ», якщо користувалися.
