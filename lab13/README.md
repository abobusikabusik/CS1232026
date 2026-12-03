# Лабораторна робота № 13

**Драйвер символьного пристрою: кільцевий буфер, сон, poll, ioctl і блокові пристрої поруч**

Повний текст роботи — у Google Classroom. Тут лише те, що потрібно для здачі.

## Що здається

```
lab13/submissions/ГРУПА_Прізвище/
├── br2-external/                               ← скопіювати з lab13/starter/
│   ├── external.desc, external.mk, Config.in   ← без змін
│   ├── configs/lab13_qemu_x86_64_defconfig     — ваші hostname і banner (make savedefconfig)
│   ├── board/lab13/
│   │   ├── linux.fragment                      — TODO 1
│   │   ├── post-image.sh                       ← без змін
│   │   └── rootfs-overlay/
│   │       ├── etc/init.d/S09lab13             ← без змін, виконуваний
│   │       └── root/.ssh/authorized_keys       — ваш ПУБЛІЧНИЙ ключ
│   └── package/lab13-chardev/
│       ├── Config.in, lab13-chardev.mk         ← без змін
│       └── src/
│           ├── lab13_ring.c                    — TODO 2–7
│           └── lab13_ioctl.h, lab13ctl.c, Makefile, COPYING   ← без змін
└── REPORT.md
```

Стенд — Buildroot 2026.08.1 з ЛР 10–12 у новому каталозі збирання `~/br-lab13`; ядро
налагоджувальне, як у ЛР 12 (lockdep, `DEBUG_ATOMIC_SLEEP`). Linux на x86-64 або WSL 2;
macOS і Windows на ARM не підходять. Збирання образу — домашнє завдання до заняття.

Драйвер завантажуйте лише в QEMU з `-snapshot`: помилка в ньому — це Oops у ядрі.

## Збирання, перевірка й вимірювання

Команди виконуються з вашого каталогу `lab13/submissions/ГРУПА_Прізвище/`.

```bash
cd ~/buildroot
make O=~/br-lab13 BR2_EXTERNAL=$OLDPWD/br2-external lab13_qemu_x86_64_defconfig
make -C ~/br-lab13 menuconfig && make -C ~/br-lab13 savedefconfig
make -C ~/br-lab13
cd -

python3 ../../../tools/lab13-test.py . --output ~/br-lab13 \
    --buildroot ~/buildroot --bench                              # має бути 19/19

make -C ~/br-lab13 lab13-chardev-rebuild all                     # після зміни коду
make -C ~/br-lab13 linux-reconfigure lab13-chardev-rebuild all   # після зміни фрагмента
~/br-lab13/images/start-qemu.sh -snapshot                        # вихід: Ctrl-A, X; LAB13_SMP=4 — більше процесорів
```

Тест запускає образ із `-snapshot`, заходить через послідовну консоль і перевіряє реєстрацію
пристроїв, читання й запис з переходом через кінець кільця, сон читача й письменника і
пробудження сигналом, `O_NONBLOCK`, `poll` і `epoll`, команди `ioctl` і погані вказівники,
двох письменників одночасно, вивантаження з відкритим файлом, чистий `dmesg` і блокові пристрої
`brd` і `null_blk`. З `--bench` він ще й міряє пропускну здатність пристрою і каналу з різним
розміром порції та запис на блокові пристрої. Без `--output` перевіряються лише вихідні тексти.

## Що має бути в REPORT.md

Середовище (система, процесор і кількість ядер, `/dev/kvm`, скільки процесорів отримав гість) ·
вивід `lab13-test.py` · дві таблиці вимірювань · вивід перевірок частин 1–5 (номери й вузли,
трасування `write`, `rmmod` з відкритим файлом, стан сплячих процесів, `lab13ctl`,
`/sys/block/nullb0/stat`) · відповіді на десять питань для звіту · висновки ·
розділ «Використання ШІ», якщо користувалися.
