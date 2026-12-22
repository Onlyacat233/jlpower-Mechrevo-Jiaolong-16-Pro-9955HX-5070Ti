// SPDX-License-Identifier: GPL-2.0
/*
 * ryzen_pmtable - Read-only AMD Ryzen (Fire Range / Granite Ridge) PM Table driver
 *
 * Uses kernel amd_smn_read/amd_smn_write (serialized by amd_node) and
 * ioremap_cache() to expose SMU PM table telemetry via both:
 *   - /sys/kernel/ryzen_pmtable/{pm_table,pm_table_version,pm_table_size,smu_version,
 *                               min_interval_ms,refresh_count,last_refresh_age_ms,
 *                               paused,dram_base}
 *   - hwmon ("ryzen_pmtable"): Package/Rail power + cap, Vcore, Tctl/crit/CCD/16-core temps
 *
 * Does NOT claim PCI device 0000:00:00.0 or expose /sys/kernel/ryzen_smu_drv so
 * userspace ryzenadj (/dev/mem) and zenergy (MSR) remain usable. Userspace
 * SMN/RSMU writers should temporarily write 1 -> /sys/kernel/ryzen_pmtable/paused
 * while holding /run/jlpower/smn.lock to avoid mailbox/0x60-0x64 interleaving.
 */

#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <asm/amd/node.h>
#include <asm/processor.h>
#include <linux/delay.h>
#include <linux/errno.h>
#include <linux/hwmon.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/jiffies.h>
#include <linux/kernel.h>
#include <linux/kobject.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/overflow.h>
#include <linux/platform_device.h>
#include <linux/pm.h>
#include <linux/slab.h>
#include <linux/sysfs.h>
#include <linux/types.h>

#define DRV_NAME "ryzen_pmtable"
#define DRV_VERSION "1.0.0"

/* Granite Ridge / Fire Range RSMU mailbox addresses (SMN) */
#define RSMU_CMD_ADDR		0x03B10524U
#define RSMU_RSP_ADDR		0x03B10570U
#define RSMU_ARG_BASE		0x03B10A40U
#define RSMU_NUM_ARGS		6

#define SMU_CMD_TEST		0x01U
#define SMU_CMD_GET_VERSION	0x02U
#define SMU_CMD_TRANSFER_TABLE	0x03U
#define SMU_CMD_GET_DRAM_BASE	0x04U
#define SMU_CMD_GET_TBL_VER	0x05U

#define SMU_RSP_OK		0x01U
#define SMU_RSP_REJECT_PREREQ	0xFDU

#define SMU_MAX_RETRIES		1000
#define PM_TABLE_VER_FIRERANGE	0x00621202U
#define PM_TABLE_MAX_BYTES	0x4000U
#define PM_TABLE_MIN_BYTES	64U
#define PM_TABLE_FALLBACK_SZ	0x0994U
#define PM_TABLE_DEFAULT_SZ	0x0994U
#define MIN_INTERVAL_FLOOR_MS	50U
#define MIN_INTERVAL_CEIL_MS	10000U
#define PAUSE_MAX_MS		30000U

/* Verified byte offsets in PM table 0x00621202 (size 0x0994) */
#define OFF_PKG_PPT_LIMIT_W	0x0008U
#define OFF_PKG_PPT_W		0x000CU
#define OFF_TCTL_LIMIT_C	0x0028U
#define OFF_TCTL_C		0x002CU
#define OFF_VCORE_PEAK_V	0x0048U
#define OFF_VCORE_AVG_V		0x004CU
#define OFF_VDDCR_VDD_W		0x0050U
#define OFF_VDDCR_SOC_W		0x0054U
#define OFF_VDD_MISC_W		0x0058U
#define OFF_VDDIO_MEM_W		0x005CU
#define OFF_CORE0_TEMP_C	0x0534U
#define OFF_CCD1_TEMP_C		0x094CU
#define OFF_CCD2_TEMP_C		0x0950U
#define NUM_PM_CORES		16

static unsigned int min_interval_ms = 250;
module_param(min_interval_ms, uint, 0444);
MODULE_PARM_DESC(min_interval_ms, "Minimum interval between SMU TransferTable refreshes in ms (default 250)");

struct pmt_state {
	struct mutex lock;
	struct platform_device *pdev;
	struct device *hwmon_dev;
	struct kobject *kobj;

	u32 smu_version;
	u32 pm_table_version;
	u32 pm_table_size;
	u64 dram_base;
	void __iomem *io_base;
	u8 *shadow;
	bool dram_armed;
	bool has_snapshot;
	bool paused;
	unsigned long paused_until_jiffies;
	unsigned long last_refresh_jiffies;
	u64 refresh_count;
};

static struct pmt_state g_pmt;

static int rsmu_send_locked(u32 cmd, const u32 *in_args, u32 n_in, u32 *out_args)
{
	u32 rsp = 0;
	int i, ret;

	ret = amd_smn_write(0, RSMU_RSP_ADDR, 0);
	if (ret)
		return ret;

	for (i = 0; i < RSMU_NUM_ARGS; i++) {
		u32 v = (in_args && i < (int)n_in) ? in_args[i] : 0;

		ret = amd_smn_write(0, RSMU_ARG_BASE + (u32)(i * 4), v);
		if (ret)
			return ret;
	}

	ret = amd_smn_write(0, RSMU_CMD_ADDR, cmd);
	if (ret)
		return ret;

	for (i = 0; i < SMU_MAX_RETRIES; i++) {
		ret = amd_smn_read(0, RSMU_RSP_ADDR, &rsp);
		if (ret)
			return ret;
		if (rsp != 0)
			break;
		usleep_range(50, 150);
	}

	if (rsp == 0)
		return -ETIMEDOUT;

	if (out_args) {
		for (i = 0; i < RSMU_NUM_ARGS; i++) {
			ret = amd_smn_read(0, RSMU_ARG_BASE + (u32)(i * 4), &out_args[i]);
			if (ret)
				return ret;
		}
	}

	if (rsp != SMU_RSP_OK)
		return -(int)(0x1000U + rsp);

	return 0;
}

static inline bool is_smu_proto_err(int err, u32 *rsp_out)
{
	if (err <= -0x1000 && err > -0x1100) {
		if (rsp_out)
			*rsp_out = (u32)(-err - 0x1000);
		return true;
	}
	return false;
}

static int pmt_ensure_dram_mapped_locked(void)
{
	const u32 arm_args[2] = { 1, 1 };
	u32 out[RSMU_NUM_ARGS] = { 0 };
	u64 new_base, end_addr;
	void __iomem *new_io;
	int ret;

	ret = rsmu_send_locked(SMU_CMD_GET_DRAM_BASE, arm_args, ARRAY_SIZE(arm_args), out);
	if (ret)
		return is_smu_proto_err(ret, NULL) ? -EIO : ret;

	new_base = ((u64)out[1] << 32) | (u64)out[0];
	if (new_base == 0)
		return -ENODEV;

	if (check_add_overflow(new_base, (u64)g_pmt.pm_table_size, &end_addr) ||
	    end_addr <= new_base)
		return -EOVERFLOW;

	if (!g_pmt.io_base || new_base != g_pmt.dram_base) {
		new_io = ioremap_cache(new_base, g_pmt.pm_table_size);
		if (!new_io) {
			pr_err("ioremap_cache(0x%llx, 0x%x) failed\n",
			       new_base, g_pmt.pm_table_size);
			return -ENOMEM;
		}
		if (g_pmt.io_base) {
			pr_info("DRAM base relocated (0x%llx -> 0x%llx)\n",
				g_pmt.dram_base, new_base);
			iounmap(g_pmt.io_base);
		}
		g_pmt.io_base = new_io;
		g_pmt.dram_base = new_base;
	}

	g_pmt.dram_armed = true;
	return 0;
}

static bool pmt_is_paused_locked(void)
{
	if (!g_pmt.paused)
		return false;
	if (time_after_eq(jiffies, g_pmt.paused_until_jiffies)) {
		g_pmt.paused = false;
		pr_warn("auto-resumed after %u ms pause watchdog\n", PAUSE_MAX_MS);
		return false;
	}
	return true;
}

static int pmt_refresh_locked(bool force)
{
	unsigned long interval_j = msecs_to_jiffies(READ_ONCE(min_interval_ms));
	const u32 xfer_args[1] = { 0 };
	u32 rsp = 0;
	int ret;

	if (!force && pmt_is_paused_locked())
		return g_pmt.has_snapshot ? 0 : -EBUSY;

	if (!force && g_pmt.has_snapshot &&
	    time_before(jiffies, g_pmt.last_refresh_jiffies + interval_j))
		return 0;

	if (!g_pmt.dram_armed) {
		ret = pmt_ensure_dram_mapped_locked();
		if (ret)
			return ret;
	}

	ret = rsmu_send_locked(SMU_CMD_TRANSFER_TABLE, xfer_args, ARRAY_SIZE(xfer_args), NULL);
	if (is_smu_proto_err(ret, &rsp) && rsp == SMU_RSP_REJECT_PREREQ) {
		/* Re-arm DRAM base (e.g. after S0ix suspend/resume) and retry once */
		g_pmt.dram_armed = false;
		ret = pmt_ensure_dram_mapped_locked();
		if (ret)
			return ret;
		ret = rsmu_send_locked(SMU_CMD_TRANSFER_TABLE, xfer_args, ARRAY_SIZE(xfer_args), NULL);
	}
	if (ret) {
		if (is_smu_proto_err(ret, NULL))
			g_pmt.dram_armed = false;
		return is_smu_proto_err(ret, NULL) ? -EIO : ret;
	}

	memcpy_fromio(g_pmt.shadow, g_pmt.io_base, g_pmt.pm_table_size);
	g_pmt.has_snapshot = true;
	g_pmt.last_refresh_jiffies = jiffies;
	g_pmt.refresh_count++;
	return 0;
}

/*
 * Convert IEEE-754 binary32 bits to signed fixed-point integer (val * scale)
 * without using kernel FPU/SSE state.
 */
static int ieee754_to_scaled(u32 bits, u32 scale, s64 *out)
{
	u32 sign = (bits >> 31) & 1U;
	u32 exp = (bits >> 23) & 0xFFU;
	u32 frac = bits & 0x7FFFFFU;
	u64 mant, num, mag;
	s32 shift;

	if (exp == 0xFFU)
		return -ERANGE;

	if (exp == 0) {
		*out = 0;
		return 0;
	}

	mant = BIT_ULL(23) | (u64)frac;
	if (check_mul_overflow(mant, (u64)scale, &num))
		return -ERANGE;
	shift = (s32)exp - 127 - 23;

	if (shift >= 0) {
		if (shift >= 63 || num > ((u64)S64_MAX >> shift))
			return -ERANGE;
		mag = num << shift;
	} else {
		u32 rshift = (u32)(-shift);

		if (rshift >= 63)
			mag = 0;
		else
			mag = (num + BIT_ULL(rshift - 1)) >> rshift;
	}

	if (mag > (u64)S64_MAX)
		return -ERANGE;

	*out = sign ? -(s64)mag : (s64)mag;
	return 0;
}

static int pmt_read_scaled(u32 byte_off, u32 scale, long *val)
{
	u32 raw;
	s64 scaled;
	int ret;

	if (byte_off > g_pmt.pm_table_size - sizeof(u32))
		return -EINVAL;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;

	ret = pmt_refresh_locked(false);
	if (!ret)
		memcpy(&raw, g_pmt.shadow + byte_off, sizeof(raw));

	mutex_unlock(&g_pmt.lock);

	if (ret)
		return ret;

	ret = ieee754_to_scaled(raw, scale, &scaled);
	if (ret)
		return ret;

	if (scaled > LONG_MAX || scaled < LONG_MIN)
		return -ERANGE;

	*val = (long)scaled;
	return 0;
}

/* ---------------- sysfs (/sys/kernel/ryzen_pmtable) ---------------- */

static ssize_t smu_version_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 v = g_pmt.smu_version;

	return sysfs_emit(buf, "%u.%u.%u.%u\n",
			  (v >> 24) & 0xFFU, (v >> 16) & 0xFFU,
			  (v >> 8) & 0xFFU, v & 0xFFU);
}

static ssize_t pm_table_version_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "0x%08x\n", g_pmt.pm_table_version);
}

static ssize_t pm_table_size_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%u\n", g_pmt.pm_table_size);
}

static ssize_t min_interval_ms_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%u\n", READ_ONCE(min_interval_ms));
}

static ssize_t min_interval_ms_store(struct kobject *kobj, struct kobj_attribute *attr,
				     const char *buf, size_t count)
{
	unsigned int val;
	int ret;

	ret = kstrtouint(buf, 10, &val);
	if (ret)
		return ret;
	if (val < MIN_INTERVAL_FLOOR_MS || val > MIN_INTERVAL_CEIL_MS)
		return -EINVAL;

	WRITE_ONCE(min_interval_ms, val);
	return count;
}

static ssize_t paused_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	bool p;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;
	p = pmt_is_paused_locked();
	mutex_unlock(&g_pmt.lock);

	return sysfs_emit(buf, "%u\n", p ? 1U : 0U);
}

static ssize_t paused_store(struct kobject *kobj, struct kobj_attribute *attr,
			    const char *buf, size_t count)
{
	bool val;
	int ret;

	ret = kstrtobool(buf, &val);
	if (ret)
		return ret;

	/* Acquiring lock guarantees any in-flight RSMU/SMN access has finished */
	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;
	g_pmt.paused = val;
	g_pmt.paused_until_jiffies = val ? (jiffies + msecs_to_jiffies(PAUSE_MAX_MS)) : 0;
	mutex_unlock(&g_pmt.lock);

	return count;
}

static ssize_t refresh_count_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u64 cnt;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;
	cnt = g_pmt.refresh_count;
	mutex_unlock(&g_pmt.lock);

	return sysfs_emit(buf, "%llu\n", cnt);
}

static ssize_t last_refresh_age_ms_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	unsigned int age_ms = 0;
	bool has;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;
	has = g_pmt.has_snapshot;
	if (has)
		age_ms = jiffies_to_msecs(jiffies - g_pmt.last_refresh_jiffies);
	mutex_unlock(&g_pmt.lock);

	if (!has)
		return -ENODATA;
	return sysfs_emit(buf, "%u\n", age_ms);
}

static ssize_t dram_base_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u64 addr;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;
	addr = g_pmt.dram_base;
	mutex_unlock(&g_pmt.lock);

	return sysfs_emit(buf, "0x%llx\n", addr);
}

static struct kobj_attribute attr_smu_version = __ATTR_RO(smu_version);
static struct kobj_attribute attr_pm_table_version = __ATTR_RO(pm_table_version);
static struct kobj_attribute attr_pm_table_size = __ATTR_RO(pm_table_size);
static struct kobj_attribute attr_min_interval_ms = __ATTR_RW(min_interval_ms);
static struct kobj_attribute attr_paused = __ATTR(paused, 0600, paused_show, paused_store);
static struct kobj_attribute attr_refresh_count = __ATTR_RO(refresh_count);
static struct kobj_attribute attr_last_refresh_age_ms = __ATTR_RO(last_refresh_age_ms);
static struct kobj_attribute attr_dram_base = __ATTR(dram_base, 0400, dram_base_show, NULL);

static struct attribute *pmt_sysfs_attrs[] = {
	&attr_smu_version.attr,
	&attr_pm_table_version.attr,
	&attr_pm_table_size.attr,
	&attr_min_interval_ms.attr,
	&attr_paused.attr,
	&attr_refresh_count.attr,
	&attr_last_refresh_age_ms.attr,
	&attr_dram_base.attr,
	NULL,
};

static const struct attribute_group pmt_sysfs_group = {
	.attrs = pmt_sysfs_attrs,
};

static ssize_t pm_table_read(struct file *filp, struct kobject *kobj,
			     const struct bin_attribute *attr, char *buf,
			     loff_t off, size_t count)
{
	int ret;

	if (off < 0 || off >= g_pmt.pm_table_size)
		return 0;
	if (count > g_pmt.pm_table_size - off)
		count = g_pmt.pm_table_size - off;

	if (mutex_lock_interruptible(&g_pmt.lock))
		return -ERESTARTSYS;

	ret = pmt_refresh_locked(false);
	if (!ret)
		memcpy(buf, g_pmt.shadow + off, count);

	mutex_unlock(&g_pmt.lock);
	return ret ? ret : (ssize_t)count;
}

static struct bin_attribute bin_attr_pm_table = {
	.attr = {
		.name = "pm_table",
		.mode = 0444,
	},
	.size = PM_TABLE_DEFAULT_SZ,
	.read = pm_table_read,
};

/* ---------------- hwmon ("ryzen_pmtable") ---------------- */

static const char *const pmt_power_labels[] = {
	"PPT Package",
	"VDDCR_VDD",
	"VDDCR_SOC",
	"VDD_MISC",
	"VDDIO_MEM",
};

static const u32 pmt_power_offs[] = {
	OFF_PKG_PPT_W,
	OFF_VDDCR_VDD_W,
	OFF_VDDCR_SOC_W,
	OFF_VDD_MISC_W,
	OFF_VDDIO_MEM_W,
};

static const char *const pmt_in_labels[] = {
	"Vcore Peak",
	"Vcore Avg",
};

static const u32 pmt_in_offs[] = {
	OFF_VCORE_PEAK_V,
	OFF_VCORE_AVG_V,
};

static const char *const pmt_temp_labels[] = {
	"Tctl",
	"CCD1",
	"CCD2",
	"Core 0", "Core 1", "Core 2", "Core 3",
	"Core 4", "Core 5", "Core 6", "Core 7",
	"Core 8", "Core 9", "Core 10", "Core 11",
	"Core 12", "Core 13", "Core 14", "Core 15",
};

static umode_t pmt_hwmon_is_visible(const void *drvdata, enum hwmon_sensor_types type,
				    u32 attr, int channel)
{
	if (g_pmt.pm_table_version != PM_TABLE_VER_FIRERANGE || channel < 0)
		return 0;

	switch (type) {
	case hwmon_power:
		if (attr == hwmon_power_cap && channel == 0)
			return 0444;
		if ((attr == hwmon_power_input || attr == hwmon_power_label) &&
		    (size_t)channel < ARRAY_SIZE(pmt_power_offs))
			return 0444;
		break;
	case hwmon_in:
		if ((attr == hwmon_in_input || attr == hwmon_in_label) &&
		    (size_t)channel < ARRAY_SIZE(pmt_in_offs))
			return 0444;
		break;
	case hwmon_temp:
		if (attr == hwmon_temp_crit && channel == 0)
			return 0444;
		if ((attr == hwmon_temp_input || attr == hwmon_temp_label) &&
		    (size_t)channel < ARRAY_SIZE(pmt_temp_labels))
			return 0444;
		break;
	default:
		break;
	}
	return 0;
}

static int pmt_hwmon_read(struct device *dev, enum hwmon_sensor_types type,
			  u32 attr, int channel, long *val)
{
	if (g_pmt.pm_table_version != PM_TABLE_VER_FIRERANGE || channel < 0)
		return -EOPNOTSUPP;

	switch (type) {
	case hwmon_power:
		if (attr == hwmon_power_cap && channel == 0)
			return pmt_read_scaled(OFF_PKG_PPT_LIMIT_W, 1000000U, val);
		if (attr != hwmon_power_input || (size_t)channel >= ARRAY_SIZE(pmt_power_offs))
			return -EOPNOTSUPP;
		return pmt_read_scaled(pmt_power_offs[channel], 1000000U, val);
	case hwmon_in:
		if (attr != hwmon_in_input || (size_t)channel >= ARRAY_SIZE(pmt_in_offs))
			return -EOPNOTSUPP;
		return pmt_read_scaled(pmt_in_offs[channel], 1000U, val);
	case hwmon_temp:
		if (attr == hwmon_temp_crit && channel == 0)
			return pmt_read_scaled(OFF_TCTL_LIMIT_C, 1000U, val);
		if (attr != hwmon_temp_input || (size_t)channel >= ARRAY_SIZE(pmt_temp_labels))
			return -EOPNOTSUPP;
		if (channel == 0)
			return pmt_read_scaled(OFF_TCTL_C, 1000U, val);
		if (channel == 1)
			return pmt_read_scaled(OFF_CCD1_TEMP_C, 1000U, val);
		if (channel == 2)
			return pmt_read_scaled(OFF_CCD2_TEMP_C, 1000U, val);
		return pmt_read_scaled(OFF_CORE0_TEMP_C + (u32)(channel - 3) * 4U, 1000U, val);
	default:
		return -EOPNOTSUPP;
	}
}

static int pmt_hwmon_read_string(struct device *dev, enum hwmon_sensor_types type,
				 u32 attr, int channel, const char **str)
{
	if (g_pmt.pm_table_version != PM_TABLE_VER_FIRERANGE || channel < 0)
		return -EOPNOTSUPP;

	switch (type) {
	case hwmon_power:
		if (attr != hwmon_power_label || (size_t)channel >= ARRAY_SIZE(pmt_power_labels))
			return -EOPNOTSUPP;
		*str = pmt_power_labels[channel];
		return 0;
	case hwmon_in:
		if (attr != hwmon_in_label || (size_t)channel >= ARRAY_SIZE(pmt_in_labels))
			return -EOPNOTSUPP;
		*str = pmt_in_labels[channel];
		return 0;
	case hwmon_temp:
		if (attr != hwmon_temp_label || (size_t)channel >= ARRAY_SIZE(pmt_temp_labels))
			return -EOPNOTSUPP;
		*str = pmt_temp_labels[channel];
		return 0;
	default:
		return -EOPNOTSUPP;
	}
}

static const struct hwmon_ops pmt_hwmon_ops = {
	.is_visible = pmt_hwmon_is_visible,
	.read = pmt_hwmon_read,
	.read_string = pmt_hwmon_read_string,
};

static const struct hwmon_channel_info *const pmt_channel_info[] = {
	HWMON_CHANNEL_INFO(power,
			   HWMON_P_INPUT | HWMON_P_LABEL | HWMON_P_CAP,
			   HWMON_P_INPUT | HWMON_P_LABEL,
			   HWMON_P_INPUT | HWMON_P_LABEL,
			   HWMON_P_INPUT | HWMON_P_LABEL,
			   HWMON_P_INPUT | HWMON_P_LABEL),
	HWMON_CHANNEL_INFO(in,
			   HWMON_I_INPUT | HWMON_I_LABEL,
			   HWMON_I_INPUT | HWMON_I_LABEL),
	HWMON_CHANNEL_INFO(temp,
			   HWMON_T_INPUT | HWMON_T_LABEL | HWMON_T_CRIT,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL),
	NULL,
};

static const struct hwmon_chip_info pmt_chip_info = {
	.ops = &pmt_hwmon_ops,
	.info = pmt_channel_info,
};

/* ---------------- PM & platform lifecycle ---------------- */

static int pmt_resume(struct device *dev)
{
	mutex_lock(&g_pmt.lock);
	g_pmt.dram_armed = false;
	g_pmt.has_snapshot = false;
	mutex_unlock(&g_pmt.lock);
	return 0;
}

static DEFINE_SIMPLE_DEV_PM_OPS(pmt_pm_ops, NULL, pmt_resume);

static struct platform_driver pmt_driver = {
	.driver = {
		.name = DRV_NAME,
		.pm = pm_sleep_ptr(&pmt_pm_ops),
	},
};

static int __init ryzen_pmtable_init(void)
{
	const u32 test_args[1] = { 0x47U };
	u32 out[RSMU_NUM_ARGS] = { 0 };
	int ret;

	if (boot_cpu_data.x86_vendor != X86_VENDOR_AMD || boot_cpu_data.x86 != 0x1A)
		return -ENODEV;

	if (min_interval_ms < MIN_INTERVAL_FLOOR_MS)
		min_interval_ms = MIN_INTERVAL_FLOOR_MS;
	else if (min_interval_ms > MIN_INTERVAL_CEIL_MS)
		min_interval_ms = MIN_INTERVAL_CEIL_MS;

	mutex_init(&g_pmt.lock);

	mutex_lock(&g_pmt.lock);

	ret = rsmu_send_locked(SMU_CMD_TEST, test_args, ARRAY_SIZE(test_args), out);
	if (ret || out[0] != 0x48U) {
		pr_err("RSMU TestMessage failed (%d, arg0=0x%x)\n", ret, out[0]);
		ret = -ENODEV;
		goto err_unlock;
	}

	ret = rsmu_send_locked(SMU_CMD_GET_VERSION, NULL, 0, out);
	if (ret) {
		pr_err("RSMU GetSMUVersion failed (%d)\n", ret);
		ret = -ENODEV;
		goto err_unlock;
	}
	g_pmt.smu_version = out[0];

	ret = rsmu_send_locked(SMU_CMD_GET_TBL_VER, NULL, 0, out);
	if (ret) {
		pr_err("RSMU GetTableVersion failed (%d)\n", ret);
		ret = -ENODEV;
		goto err_unlock;
	}
	g_pmt.pm_table_version = out[0];
	g_pmt.pm_table_size = out[1];
	if (g_pmt.pm_table_size == 0 && g_pmt.pm_table_version == PM_TABLE_VER_FIRERANGE)
		g_pmt.pm_table_size = PM_TABLE_FALLBACK_SZ;

	if ((g_pmt.pm_table_version == PM_TABLE_VER_FIRERANGE &&
	     g_pmt.pm_table_size < PM_TABLE_FALLBACK_SZ) ||
	    g_pmt.pm_table_size < PM_TABLE_MIN_BYTES ||
	    g_pmt.pm_table_size > PM_TABLE_MAX_BYTES) {
		pr_err("unexpected PM table size 0x%x (ver=0x%08x)\n",
		       g_pmt.pm_table_size, g_pmt.pm_table_version);
		ret = -ENODEV;
		goto err_unlock;
	}

	ret = pmt_ensure_dram_mapped_locked();
	if (ret) {
		pr_err("RSMU GetDramBaseAddr/ioremap failed (%d)\n", ret);
		goto err_unlock;
	}

	g_pmt.shadow = kzalloc(g_pmt.pm_table_size, GFP_KERNEL);
	if (!g_pmt.shadow) {
		ret = -ENOMEM;
		goto err_iounmap;
	}

	ret = pmt_refresh_locked(true);
	if (ret) {
		pr_err("initial TransferTable failed (%d)\n", ret);
		goto err_free_shadow;
	}

	mutex_unlock(&g_pmt.lock);

	ret = platform_driver_register(&pmt_driver);
	if (ret)
		goto err_cleanup_mem;

	g_pmt.pdev = platform_device_register_simple(DRV_NAME, -1, NULL, 0);
	if (IS_ERR(g_pmt.pdev)) {
		ret = PTR_ERR(g_pmt.pdev);
		g_pmt.pdev = NULL;
		goto err_unreg_drv;
	}

	if (g_pmt.pm_table_version == PM_TABLE_VER_FIRERANGE) {
		g_pmt.hwmon_dev = hwmon_device_register_with_info(&g_pmt.pdev->dev, DRV_NAME,
								  &g_pmt, &pmt_chip_info, NULL);
		if (IS_ERR(g_pmt.hwmon_dev)) {
			ret = PTR_ERR(g_pmt.hwmon_dev);
			g_pmt.hwmon_dev = NULL;
			goto err_unreg_dev;
		}
	} else {
		pr_warn("unknown PM table version 0x%08x: exposing raw pm_table only (hwmon disabled)\n",
			g_pmt.pm_table_version);
	}

	g_pmt.kobj = kobject_create_and_add(DRV_NAME, kernel_kobj);
	if (!g_pmt.kobj) {
		ret = -ENOMEM;
		goto err_unreg_hwmon;
	}

	ret = sysfs_create_group(g_pmt.kobj, &pmt_sysfs_group);
	if (ret)
		goto err_put_kobj;

	bin_attr_pm_table.size = g_pmt.pm_table_size;
	sysfs_bin_attr_init(&bin_attr_pm_table);
	ret = sysfs_create_bin_file(g_pmt.kobj, &bin_attr_pm_table);
	if (ret)
		goto err_rm_group;

	pr_info("v%s ready (SMU %u.%u.%u.%u, ver=0x%08x, size=0x%x, hwmon=%s)\n",
		DRV_VERSION,
		(g_pmt.smu_version >> 24) & 0xFFU,
		(g_pmt.smu_version >> 16) & 0xFFU,
		(g_pmt.smu_version >> 8) & 0xFFU,
		g_pmt.smu_version & 0xFFU,
		g_pmt.pm_table_version, g_pmt.pm_table_size,
		g_pmt.hwmon_dev ? "on" : "off");
	return 0;

err_rm_group:
	sysfs_remove_group(g_pmt.kobj, &pmt_sysfs_group);
err_put_kobj:
	kobject_put(g_pmt.kobj);
	g_pmt.kobj = NULL;
err_unreg_hwmon:
	if (g_pmt.hwmon_dev) {
		hwmon_device_unregister(g_pmt.hwmon_dev);
		g_pmt.hwmon_dev = NULL;
	}
err_unreg_dev:
	platform_device_unregister(g_pmt.pdev);
	g_pmt.pdev = NULL;
err_unreg_drv:
	platform_driver_unregister(&pmt_driver);
err_cleanup_mem:
	iounmap(g_pmt.io_base);
	g_pmt.io_base = NULL;
	kfree(g_pmt.shadow);
	g_pmt.shadow = NULL;
	return ret;

err_free_shadow:
	kfree(g_pmt.shadow);
	g_pmt.shadow = NULL;
err_iounmap:
	if (g_pmt.io_base) {
		iounmap(g_pmt.io_base);
		g_pmt.io_base = NULL;
	}
err_unlock:
	mutex_unlock(&g_pmt.lock);
	return ret;
}

static void __exit ryzen_pmtable_exit(void)
{
	if (g_pmt.kobj) {
		sysfs_remove_bin_file(g_pmt.kobj, &bin_attr_pm_table);
		sysfs_remove_group(g_pmt.kobj, &pmt_sysfs_group);
		kobject_put(g_pmt.kobj);
		g_pmt.kobj = NULL;
	}
	if (g_pmt.hwmon_dev) {
		hwmon_device_unregister(g_pmt.hwmon_dev);
		g_pmt.hwmon_dev = NULL;
	}
	if (g_pmt.pdev) {
		platform_device_unregister(g_pmt.pdev);
		g_pmt.pdev = NULL;
	}
	platform_driver_unregister(&pmt_driver);

	mutex_lock(&g_pmt.lock);
	if (g_pmt.io_base) {
		iounmap(g_pmt.io_base);
		g_pmt.io_base = NULL;
	}
	kfree(g_pmt.shadow);
	g_pmt.shadow = NULL;
	mutex_unlock(&g_pmt.lock);

	pr_info("unloaded\n");
}

module_init(ryzen_pmtable_init);
module_exit(ryzen_pmtable_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("jiaolong-power contributors");
MODULE_DESCRIPTION("Read-only AMD Zen 5 Fire Range PM Table hwmon/sysfs driver");
MODULE_VERSION(DRV_VERSION);
