// SPDX-License-Identifier: GPL-2.0
/*
 * lab13_ring — драйвер символьного пристрою для ЛР 13.
 *
 * Модуль створює ndevs пристроїв /dev/lab13-0, /dev/lab13-1, ... з одним
 * старшим номером і різними молодшими. Кожен пристрій — кільцевий буфер
 * у пам'яті ядра: що один процес записав, те інший прочитає, як із каналу
 * (pipe). Порожній буфер присипляє читача, повний — письменника;
 * O_NONBLOCK замість сну повертає -EAGAIN; poll/select/epoll знають, коли
 * можна читати й писати; ioctl очищає буфер, віддає статистику і змінює
 * розмір. У sysfs — атрибути /sys/class/lab13/lab13-N/{used,size}.
 *
 *   insmod lab13_ring.ko [ndevs=2] [bufsize=4096]
 */
#include <linux/cdev.h>
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/poll.h>
#include <linux/sched/signal.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/wait.h>

#include "lab13_ioctl.h"

#define LAB13_NAME	"lab13"
#define LAB13_MAXDEVS	4
#define LAB13_MINBUF	16
#define LAB13_MAXBUF	(1 << 20)

static int ndevs = 2;
module_param(ndevs, int, 0444);
MODULE_PARM_DESC(ndevs, "скільки пристроїв /dev/lab13-N створити (1..4)");

static unsigned int bufsize = 4096;
module_param(bufsize, uint, 0444);
MODULE_PARM_DESC(bufsize, "початковий розмір кільцевого буфера в байтах (16..1048576)");

/*
 * Стан одного пристрою. Усе, крім cdev і dev, захищає lock: його беруть
 * read, write, poll, ioctl і атрибути sysfs. Це м'ютекс, а не
 * спін-блокування, бо під ним викликаємо copy_to_user/copy_from_user, а
 * вони можуть заснути на сторінковому збої (Лекція 13).
 */
struct lab13_dev {
	struct cdev cdev;		/* зв'язок «номер пристрою → file_operations» */
	struct device *dev;		/* вузол у моделі пристроїв: sysfs і /dev */
	struct mutex lock;
	wait_queue_head_t readq;	/* тут сплять читачі, коли буфер порожній */
	wait_queue_head_t writeq;	/* тут сплять письменники, коли буфер повний */
	char *buf;			/* кільцевий буфер */
	size_t size;			/* його розмір */
	size_t head;			/* куди писати наступний байт */
	size_t tail;			/* звідки читати наступний байт */
	size_t used;			/* скільки байтів у буфері */
	struct lab13_stats st;		/* лічильники для LAB13_IOC_GET_STATS */
};

static dev_t lab13_devt;		/* перший номер: старший + молодший 0 */
static struct lab13_dev *lab13_devs;	/* масив з ndevs пристроїв */

/* ───────────────────────── кільцевий буфер (готово) ───────────────────────── */

/* Скільки байтів можна прочитати одним шматком, не перетинаючи кінця масиву. */
static size_t ring_read_span(const struct lab13_dev *d)
{
	return min(d->used, d->size - d->tail);
}

/* Скільки байтів можна записати одним шматком, не перетинаючи кінця масиву. */
static size_t ring_write_span(const struct lab13_dev *d)
{
	return min(d->size - d->used, d->size - d->head);
}

/* n байтів від tail прочитано: зсунути tail. */
static void ring_consume(struct lab13_dev *d, size_t n)
{
	d->tail = (d->tail + n) % d->size;
	d->used -= n;
}

/* n байтів від head записано: зсунути head. */
static void ring_produce(struct lab13_dev *d, size_t n)
{
	d->head = (d->head + n) % d->size;
	d->used += n;
}

/* ───────────────────────── відкриття і закриття ───────────────────────── */

static int lab13_open(struct inode *inode, struct file *f)
{
	/*
	 * TODO 3a. Знайти наш пристрій і запам'ятати його у файлі:
	 *   - inode->i_cdev вказує на поле cdev всередині struct lab13_dev;
	 *     саму структуру поверне container_of(ptr, тип, поле);
	 *   - покладіть її в f->private_data — read, write, poll, ioctl і
	 *     release беруть пристрій саме звідти;
	 *   - під d->lock збільшіть d->st.opens;
	 *   - поверніть stream_open(inode, f): позиції у файлі немає, це
	 *     потік байтів, як канал.
	 */
	return -ENODEV;
}

static int lab13_release(struct inode *inode, struct file *f)
{
	struct lab13_dev *d = f->private_data;

	/* TODO 3b. Під d->lock зменшити d->st.opens. */
	(void)d;
	return 0;
}

/* ───────────────────────── читання і запис ───────────────────────── */

static ssize_t lab13_read(struct file *f, char __user *ubuf, size_t count, loff_t *ppos)
{
	struct lab13_dev *d = f->private_data;

	/*
	 * TODO 4. Читання з кільцевого буфера (як із каналу):
	 *   1. count == 0 → повернути 0.
	 *   2. Взяти d->lock через mutex_lock_interruptible; перерваний
	 *      сигналом → -ERESTARTSYS.
	 *   3. Поки буфер порожній (d->used == 0):
	 *        - з O_NONBLOCK у f->f_flags — відпустити м'ютекс, -EAGAIN;
	 *        - інакше d->st.reads_blocked++, ВІДПУСТИТИ м'ютекс і спати:
	 *          wait_event_interruptible(d->readq, READ_ONCE(d->used) > 0);
	 *          ненуль (сигнал) → -ERESTARTSYS; потім знову взяти м'ютекс
	 *          і перевірити умову ще раз — дані міг забрати інший читач.
	 *   4. Копіювати copy_to_user у ubuf, доки done < count і буфер не
	 *      порожній, шматками min(count - done, ring_read_span(d)) від
	 *      d->buf + d->tail; після кожного — ring_consume(d, скопійовано).
	 *      copy_to_user повертає, скільки байтів НЕ скопіював: якщо не
	 *      нуль — врахувати скопійовану частину і зупинитися.
	 *   5. d->st.bytes_read += done; відпустити м'ютекс.
	 *   6. done == 0 → -EFAULT; інакше розбудити письменників
	 *      (wake_up_interruptible(&d->writeq)) і повернути done.
	 * Спати з м'ютексом не можна: письменник, який має розбудити
	 * читача, сам на цьому м'ютексі й зависне.
	 */
	(void)d;
	return -EINVAL;
}

static ssize_t lab13_write(struct file *f, const char __user *ubuf, size_t count,
			   loff_t *ppos)
{
	struct lab13_dev *d = f->private_data;

	/*
	 * TODO 5. Запис — дзеркало читання:
	 *   - повний буфер (d->used == d->size): з O_NONBLOCK — -EAGAIN,
	 *     інакше d->st.writes_blocked++ і спати на d->writeq, поки
	 *     READ_ONCE(d->used) < READ_ONCE(d->size);
	 *   - копіювати copy_from_user у d->buf + d->head шматками
	 *     min(count - done, ring_write_span(d)), після кожного —
	 *     ring_produce; не вмістилося все — повернути, скільки вмістилося
	 *     (неповний запис, як у каналу);
	 *   - d->st.bytes_written += done; розбудити читачів (d->readq).
	 */
	(void)d;
	return -EINVAL;
}

/* ───────────────────────── poll ───────────────────────── */

static __poll_t lab13_poll(struct file *f, poll_table *pt)
{
	struct lab13_dev *d = f->private_data;
	__poll_t mask = 0;

	/*
	 * TODO 6. Сказати poll/select/epoll, що можна зробити зараз:
	 *   - poll_wait(f, черга, pt) для d->readq і d->writeq — це НЕ сон,
	 *     лише реєстрація черг, щоб wake_up у read/write розбудив
	 *     того, хто чекає в poll;
	 *   - під d->lock: є дані → EPOLLIN | EPOLLRDNORM; є місце →
	 *     EPOLLOUT | EPOLLWRNORM.
	 */
	(void)d;
	return mask;
}

/* ───────────────────────── ioctl ───────────────────────── */

static long lab13_ioctl(struct file *f, unsigned int cmd, unsigned long arg)
{
	struct lab13_dev *d = f->private_data;
	void __user *uarg = (void __user *)arg;

	(void)uarg;
	switch (cmd) {
	case LAB13_IOC_CLEAR:
		mutex_lock(&d->lock);
		d->head = d->tail = d->used = 0;
		mutex_unlock(&d->lock);
		wake_up_interruptible(&d->writeq);
		return 0;

	/*
	 * TODO 7. Ще дві команди з lab13_ioctl.h:
	 *   LAB13_IOC_GET_STATS — скопіювати d->st у локальну struct
	 *     lab13_stats під d->lock, дописати used, size і minor
	 *     (MINOR(d->cdev.dev)) і віддати copy_to_user(uarg, ...);
	 *     поганий вказівник → -EFAULT. Копіювати — вже без м'ютекса.
	 *   LAB13_IOC_RESIZE — прочитати u32 з uarg (get_user), перевірити
	 *     межі LAB13_MINBUF..LAB13_MAXBUF (-EINVAL), виділити новий буфер
	 *     kmalloc(..., GFP_KERNEL) ДО м'ютекса, під м'ютексом: буфер не
	 *     порожній → -EBUSY (і звільнити новий), інакше підмінити d->buf,
	 *     d->size, обнулити head і tail; старий буфер звільнити після
	 *     mutex_unlock і розбудити письменників.
	 */

	default:
		return -ENOTTY;	/* «не та команда для цього пристрою» */
	}
}

static const struct file_operations lab13_fops = {
	.owner		= THIS_MODULE,
	.open		= lab13_open,
	.release	= lab13_release,
	.read		= lab13_read,
	.write		= lab13_write,
	.poll		= lab13_poll,
	.unlocked_ioctl	= lab13_ioctl,
};

/* ───────────────────────── модель пристроїв і sysfs (готово) ───────────────────────── */

static ssize_t used_show(struct device *dev, struct device_attribute *attr, char *out)
{
	struct lab13_dev *d = dev_get_drvdata(dev);
	size_t used;

	mutex_lock(&d->lock);
	used = d->used;
	mutex_unlock(&d->lock);
	return sysfs_emit(out, "%zu\n", used);
}
static DEVICE_ATTR_RO(used);

static ssize_t size_show(struct device *dev, struct device_attribute *attr, char *out)
{
	struct lab13_dev *d = dev_get_drvdata(dev);
	size_t size;

	mutex_lock(&d->lock);
	size = d->size;
	mutex_unlock(&d->lock);
	return sysfs_emit(out, "%zu\n", size);
}
static DEVICE_ATTR_RO(size);

static struct attribute *lab13_attrs[] = {
	&dev_attr_used.attr,
	&dev_attr_size.attr,
	NULL,
};
ATTRIBUTE_GROUPS(lab13);

/* Права вузла в /dev: читати й писати можуть усі (як /dev/null). */
static char *lab13_devnode(const struct device *dev, umode_t *mode)
{
	if (mode)
		*mode = 0666;
	return NULL;
}

static const struct class lab13_class = {
	.name		= LAB13_NAME,
	.dev_groups	= lab13_groups,
	.devnode	= lab13_devnode,
};

/* ───────────────────────── реєстрація ───────────────────────── */

/* Підготувати пристрій номер i і зробити його видимим. */
static int lab13_dev_setup(struct lab13_dev *d, int i)
{
	/*
	 * TODO 2a. Підготувати пристрій номер i і зробити його видимим:
	 *   1. Буфер: kmalloc(bufsize, GFP_KERNEL) у d->buf, d->size = bufsize.
	 *   2. mutex_init(&d->lock), init_waitqueue_head для readq і writeq.
	 *   3. cdev_init(&d->cdev, &lab13_fops); d->cdev.owner = THIS_MODULE;
	 *      cdev_add(&d->cdev, MKDEV(MAJOR(lab13_devt), i), 1).
	 *      Після cdev_add open може прийти будь-якої миті — тому кроки
	 *      1–2 мають бути зроблені ДО нього.
	 *   4. device_create(&lab13_class, NULL, номер, d, LAB13_NAME "-%d", i)
	 *      у d->dev; помилку перевіряти IS_ERR/PTR_ERR, а не на NULL.
	 * На кожну помилку — прибрати вже зроблене у зворотному порядку
	 * (goto на мітки внизу функції) і повернути код помилки.
	 */
	return -ENODEV;
}

/* Прибрати пристрій — у порядку, зворотному до lab13_dev_setup (готово). */
static void lab13_dev_teardown(struct lab13_dev *d)
{
	device_destroy(&lab13_class, d->cdev.dev);
	cdev_del(&d->cdev);
	kfree(d->buf);
}

static int __init lab13_init(void)
{
	int err = 0, i = 0;

	if (ndevs < 1 || ndevs > LAB13_MAXDEVS || bufsize < LAB13_MINBUF ||
	    bufsize > LAB13_MAXBUF)
		return -EINVAL;

	/*
	 * TODO 2b. Зареєструвати драйвер у порядку, дзеркальному до lab13_exit:
	 *   1. alloc_chrdev_region(&lab13_devt, 0, ndevs, LAB13_NAME) —
	 *      ядро вибере старший номер, молодші 0..ndevs-1 наші;
	 *   2. class_register(&lab13_class);
	 *   3. lab13_devs = kcalloc(ndevs, sizeof(*lab13_devs), GFP_KERNEL);
	 *   4. lab13_dev_setup для кожного i;
	 *   5. pr_info("lab13_ring: major=%d ndevs=%d bufsize=%u\n", ...).
	 * Помилка на кроці k — прибрати кроки k-1, ..., 1 (goto), для вже
	 * готових пристроїв — lab13_dev_teardown у зворотному порядку.
	 */
	(void)i;
	return err ? err : -ENODEV;
}

static void __exit lab13_exit(void)
{
	int i;

	for (i = ndevs - 1; i >= 0; i--)
		lab13_dev_teardown(&lab13_devs[i]);
	kfree(lab13_devs);
	class_unregister(&lab13_class);
	unregister_chrdev_region(lab13_devt, ndevs);
	pr_info("lab13_ring: unloaded\n");
}

module_init(lab13_init);
module_exit(lab13_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("SPZ course, specialty 123");
MODULE_DESCRIPTION("LAB13: ring-buffer character device");
