# 小米 MIX 2S（polaris）Linux 7.2.8 整机硬锁死根因修复与无头算力内核

日期：2026-12-28

本文记录困扰 `6.1-sdm845`、`6.16.7`、`7.2.8` 三代主线内核的“整机 RCU stall / 硬锁死”根因定位过程、两项设备树修复补丁（`0015`、`0016`）、五轮真机 RAM-only 对照实测结果，以及面向无桌面（Headless）算力节点的 `7.2.8-polaris-headless` 构建与验证流程。

**安全边界**：全部实验均基于临时 `fastboot boot`（RAM-only initramfs）并将所有 `/dev/sd*` 块设备设为只读（`blockdev --setro`），**未对手机执行任何分区刷写**。原有 `diagnostics/patches/0000..0014` 保持原样未修改。

---

## 一、整机硬锁死根因（补丁 `0016`）

对比真机 LineageOS 22.2（OEM 4.9）`/proc/iomem` 与上游 `sdm845.dtsi` + `sdm845-xiaomi-polaris.dts`，主线设备树漏保留了 **3 段位于 `Zone DMA`（`< 4 GiB`）内的 OEM `no-map` 物理内存洞，合计 `43 MiB`**：

| 物理地址区间 | 大小 | OEM 用途 / 来源 | 主线 7.2.8 缺失原因 |
| --- | ---: | --- | --- |
| `0x85d00000–0x85dfffff` | `1 MiB` | `xbl_region`（OEM 从 `0x85d00000` 起共 `2 MiB`） | `sdm845.dtsi` 仅保留了 `0x85e00000` 起 `1 MiB` |
| `0x88f00000–0x8a8fffff` | `26 MiB` | `removed_region@85fc0000`（OEM 延伸至 `0x8a900000`） | `tz@86200000` 止于 `0x88f00000`，而 `polaris.dts` 将 `rmtfs_mem` 迁至 `0xf6301000` |
| `0xaf000000–0xafffffff` | `16 MiB` | `ramdump_fb_region@af000000`（`removed-dma-pool`） | 主线完全缺失 |

当大内存页缓存（如高吞吐 UFS 读写）或大量分配令 `Zone Normal` 溢出并开始从 `Zone DMA` 分配页时，CPU 一旦访问上述受 XPU/TZ 保护的物理页，会在总线层直接锁死对应核心（`Run 2B` 证实即使开启真实 `GICv3 pseudo-NMI`，`SMP` 仍无法停住卡死的 `CPU 3, 6`），对外表现为整机 RCU stall / 假死。

修复补丁：
- [0016-linux728-polaris-oem-reserved-memory-holes.patch](patches/0016-linux728-polaris-oem-reserved-memory-holes.patch)：新增 `xbl_extra_mem@85d00000`、`tz_extra_mem@88f00000`、`ramdump_fb_mem@af000000` 三个 `no-map` 节点。
- 可用 [audit-oem-reserved-memory.py](audit-oem-reserved-memory.py) 检查任意 SDM845 内核源码树及 OEM `/proc/iomem` 是否覆盖全部 4 个关键保留区。

## 二、真实 OEM 持久化 `ramoops` 布局（补丁 `0015`）

此前 `0011` 使用的 `0x9f800000`（`2 MiB`, `ecc-size = 16`）并非 OEM 布局。实测 LineageOS 22.2 使用的真实区域为：

- 补丁：[0015-linux728-polaris-oem-ramoops-b0000000.patch](patches/0015-linux728-polaris-oem-ramoops-b0000000.patch)
- 地址与大小：`0xb0000000`，`4 MiB`（`0x00400000`），`record-size=0x40000`、`console-size=0x40000`、`ftrace-size=0x40000`、`pmsg-size=0x200000`、`ecc-size=0`，**不加 `no-map`**。
- `Run 1` 与 `Run 2B` 实证：跨硬死机/panic/自动重启到 LineageOS 22.2 后，可完整保留 `console-ramoops-0`（`168,942 B`）与 `dmesg-ramoops-0.enc.z`（raw deflate `wbits=-15`）。
- 注：`Run 5` 中 `7.2.8-polaris-headless` 启动时 `/sys/fs/pstore/console-ramoops-0`（`262,132 B`）可读；但其测试结尾通过 `reboot -f` 切回 LineageOS 22.2 后，LineageOS 侧 `/sys/fs/pstore/` 为空（未对该次 `reboot -f` 场景下为何为空作进一步推断）。

## 三、五轮真机 RAM-only 对照实验结果

所有压测工具源码见 [polaris-stress.c](polaris-stress.c)。

| 轮次 | 镜像 / 变量 | 结果 | 关键实测指标 |
| --- | --- | --- | --- |
| **Run 1**（修复前） | `headless-diag1`（无 `0016`）<br>SHA-256 `faf1f18d...daa2f1` | `2.1/2.2/2.3` 通过；**`2.4` 在 `T+017s` 硬锁死** | `2.1 cpu` 60s：`48.08B` ops（`21.5°C`）<br>`2.2 pf` 90s：`260.85M` pf / `5,309` COW（`28.8°C`）<br>`2.3 all` 120s：`338.42M` pf / `6,887` COW / `49.62B` ops（`30.2°C`）<br>`2.4 ufs-ro 4t + all 6t×32MB`：`T+017s`（`ufs_MiB=5645.0`）硬锁死；`console-ramoops-0` `168,942 B` |
| **Run 2B**（修复前 + NMI） | `headless-diag1-nmi`（无 `0016` + `nokaslr irqchip.gicv3_pseudo_nmi=1`）<br>SHA-256 `89f3bf70...223d5` | **同一点 `T+017s` 复现硬锁死** | `T+017s`（`ufs_MiB=5523.2`）触发 `Kernel panic - not syncing: Hard LOCKUP`；即使启用 GICv3 pseudo-NMI，`SMP: failed to stop secondary CPUs 3,6`，`5s` 后自动重启回 LineageOS |
| **Run 3**（唯一变量 = `0016`） | `headless-diag1-memfix`（仅加入 `0016`）<br>SHA-256 `37272553...e285cb` | **`3.1`、`3.2` 全部 PASS（零错误）** | `/proc/iomem` 已排除全部 3 个空洞<br>`3.1`（同 `2.4` 拉长至 120s）：`39,485.2 MiB` UFS / `150.13M` pf / `4,584` COW / `39.18B` ops（`26.2°C`）<br>`3.2`（`ufs-ro 4t + pf 8t×128MB + cpu 8t` 120s）：`37,214.4 MiB` UFS / `168.20M` pf / `1,285` COW / `38.95B` ops（`27.2°C`） |
| **Run 4**（全频 DVFS + DRM） | `drm-diag1-memfix` + 加载 6 个 `.ko`（`lmh`/`osm-l3`/`bwmon` 等）<br>SHA-256 `e66a951e...99d82` | **`4.2`（120s）、`4.3`（180s）全部 PASS（零错误）** | `policy0=1766.4 MHz`、`policy4=2649.6 MHz`（`schedutil`）<br>`Buffers` 峰值 `5,152,068 kB`（`MemFree` 最低 `85,228 kB`）<br>`4.2`：`40,852.1 MiB` UFS / `203.40M` pf / `6,208` COW / `56.74B` ops（最高 `50.8°C`）<br>`4.3`：`61,752.4 MiB` UFS / `237.11M` pf / `1,812` COW / `78.22B` ops（最高 `56.1°C`） |
| **Run 5**（无头内置内核） | `polaris-linux728-headless-ramdiag.img`（`7.2.8-polaris-headless`）<br>SHA-256 `c9b586e5...a61cd` | **探针与 60s 压测全部 PASS（`SRC=0`）** | 见下节详情 |

## 四、无头算力内核 `7.2.8-polaris-headless`

针对无需桌面/显示器的计算节点场景，新增独立构建流程与配置：

- 内核构建脚本：[build-linux728-headless.sh](build-linux728-headless.sh)
- RAM-only 启动镜像打包脚本：[build-linux728-headless-bootimg.py](build-linux728-headless-bootimg.py)
- 完整内核配置：[../release/polaris-linux-7.2.8-headless.config](../release/polaris-linux-7.2.8-headless.config)

与桌面候选内核的主要差异：
1. **干净补丁集**：在原版 `linux-7.2.8` 上依次应用 `0004`、`0006`、`0014`、`0015`、`0016`、`0017`、`0018`、`0019`（不包含桌面显示补丁 `0000..0003`/`0005`/`0007..0010`）。注：既有补丁 `0014` 的 5 行上下文缺少前导空格，构建脚本沿用 `patch --batch --forward -p1` 默认容差应用；新增 `0017..0019` 均通过 `--fuzz=0` 零偏移校验。
2. **关键能力全部内置（`=y`）**：无需额外 `.ko` 即可开机就绪：`QCOM_LMH`、`INTERCONNECT_QCOM_OSM_L3`、`QCOM_ICC_BWMON`、`QCOM_SPMI_TEMP_ALARM`、`QCOM_VADC_COMMON`、`QCOM_SPMI_ADC5`、`QCOM_WDT`、`PSTORE_RAM`/`CONSOLE`/`PMSG`、`HARDLOCKUP_DETECTOR_PREFER_BUDDY` + `HARDLOCKUP_DETECTOR_BUDDY`、`ZRAM`（LZ4/ZSTD）、`EXT4_FS`/`QUOTA`/`QFMT_V2`/`OVERLAY_FS`/`NFS_FS`、容器基础项（`CGROUPS`/`NAMESPACES`/`SECCOMP`/`BRIDGE`/`VETH`）、USB ConfigFS `ACM` + `ECM` + `NCM` + `RNDIS`。
3. **关闭显示 KMS，保留独立 GPU 节点**：启用 `DRM_MSM=y`，禁用 `DRM_MSM_MDP4`/`MDP5`/`DPU`/`DP`/`DSI`/`HDMI`/`DRM_MSM_KMS_FBDEV`/`BACKLIGHT_QCOM_WLED`/`DRM_PANEL_NOVATEK_NT36672A`/`FB_SIMPLE`。
4. **可选模块（`=m`）**：`reset-qcom-pdc.ko`、`rmtfs_mem.ko`、`ipa.ko`、`rmnet.ko`、`qcom_smbx.ko`、`pmi8998_fg.ko`、`qcom-spmi-rradc.ko`、`qcom-pon.ko`。

### `Run 5` 真机实测记录

- **镜像 SHA-256**：
  - `Image.gz`: `7bbaf5c1a03b8bb31e85768b17bb9441167fc6709755c32b3aa541c7de441de7`
  - `sdm845-xiaomi-polaris.dtb`: `58ea1fcede58fb760d029b2777bf6c4341b35228b179d7c2f38bcf5c5bf8d43c`
  - `kernel-headless.config`: `2ec614e8a6865019e512b04256e799e1e203ccf72efbd056bae282cfc8a7abcb`
  - `polaris-linux728-headless-ramdiag.img`（`18,518,016 B`）: `c9b586e5803b3f1f59e88e754cbaa2c0c833e73794b8f630ee49d085496a61cd`
- **USB 复合设备（`ACM + ECM`）**：`9s` 完成枚举（`0525:a4a7`）。主机侧自动识别 `cdc_ether` 网卡 `enx02706f6c6101`（`425Mbps`），通过内置 `udhcpd` 获取 `192.168.72.12/24`（手机 `usb0` = `192.168.72.2/24`），`ping 192.168.72.2` `3/3` 零丢包（`min/avg/max = 1.880/2.193/2.820 ms`），主机 Wi-Fi `wlp1s0` 保持唯一默认路由。
  - 注：若主机运行 `ModemManager`，枚举瞬间可能会短暂占用 `/dev/ttyACM0` 进行探测，释放后即可正常打开。
- **核心探针（`lsmod` 为空，未加载任何 `.ko`）**：
  - `SDA_RO=1`，`/proc/iomem` 已排除 `0x85d00000`、`0x88f00000`、`0xaf000000`、`0x9d400000`；`ramoops: using 0x400000@0xb0000000, ecc: 0`。
  - `cpufreq_policy_online` 于 `1.57s / 1.58s` 拉起 `policy0`（`schedutil`, 最高 `1766400 kHz`）与 `policy4`（`schedutil`, 最高 `2649600 kHz`）。
  - `/dev/dri/card0` 与 `/dev/dri/renderD128` 正常初始化（`[drm] Initialized msm 1.13.0 for 5000000.gpu on minor 0`），`/sys/block/zram0` 已就绪。
  - `/dev/fb*` 不存在，全程无 `wled_ovp_work`、无 `DSI PLL lock failed`、无 `Call trace`。
  - `dmesg` 提示 `Unknown kernel command line parameters "hardlockup_panic=1"`（需通过 sysctl 或 `CONFIG_BOOTPARAM_HARDLOCKUP_PANIC` 控制，未在该命令行参数路径生效）。
- **60 秒并发满载压测（`ufs-ro 4t` + `all 6t×64MB`）**：
  - `STRESS_RC_ALL=0`、`STRESS_RC_UFS=0`
  - `ufs_ops=317606`、`ufs_MiB=19850.4`、`ufs_err=0`
  - `pf_pages=184795136`、`cow=2821`、`cpu_ops=28904210432`
  - `Buffers` 峰值 `5,025,860 kB`（`MemFree` 最低 `148,816 kB`），`f0=1766400`、`f4=2649600`，采样最高温度 `52.1°C`
  - `time_in_state`：`policy0` `1766400` 驻留 `6503`、`policy4` `2649600` 驻留 `6228`（单位 `10ms`）
  - 压测结束后 `dmesg` 无任何 RCU stall、hard/soft lockup、hung_task、BUG、Oops、SMMU fault、UFS 错误或 `Call trace`。
  - 执行 `reboot -f` 后 `16s` 正常回到 LineageOS 22.2 `adb`。

### 复现构建与临时启动命令

```sh
# 1. 构建无头内核（需事先准备 linux-7.2.8.tar.xz，支持通过 LINUX_TARBALL/OUT_DIR/CCACHE_DIR 覆盖路径）
./diagnostics/build-linux728-headless.sh

# 2. 校验保留内存覆盖情况
python3 diagnostics/audit-oem-reserved-memory.py --kernel-src ../src/linux-7.2.8-headless

# 3. 打包 RAM-only 验证镜像（--ref-boot 仅用于提取 static busybox 与 a630 固件）
python3 diagnostics/build-linux728-headless-bootimg.py \
  --image artifacts/linux728-polaris-headless/Image.gz \
  --dtb artifacts/linux728-polaris-headless/sdm845-xiaomi-polaris.dtb \
  --ref-boot /path/to/polaris-linux-7.2.8-boot.img \
  --output artifacts/linux728-polaris-headless/polaris-linux728-headless-ramdiag.img

# 4. 仅做内存临时启动（不刷写分区）
fastboot boot artifacts/linux728-polaris-headless/polaris-linux728-headless-ramdiag.img
```

## 五、持久化 Ubuntu 26.04.1 LTS 无头算力节点部署

在 `Run 5` RAM-only 验证通过后，已备份原 LineageOS 22.2 分区（`boot`/`recovery`/`dtbo`/`vbmeta`），并将 `7.2.8-polaris-headless` 持久化部署至 `userdata`（`112G` `ext4`）：

- **干净刷写 `userdata`**：使用零填充稀疏镜像（`CHUNK_FILL(0)` / `0xCAC2`）替代 `CHUNK_DONT_CARE`，避免残余 Android 元数据导致 `ext4_validate_block_bitmap: bg 31: bad block bitmap checksum`；在线 `resize2fs` 扩展至 `112G` 后 `e2fsck -fn` 为 `0` 错误。
- **真实 `ext4` 读写压力回归**：在实盘读写模式下完成 30 秒 `512 MiB` `conv=fsync` 写入、副本拷贝与 SHA-256 校验，并发 `polaris-stress --mode all`（`120.8M` pf、`1,846` COW、`15.17B` ops），`dmesg` 零 `EXT4-fs error` / `RCU stall` / `Call trace`。
- **持久化启动镜像与免按键 Fastboot**：新增 [build-linux728-headless-persistent-boot.py](build-linux728-headless-persistent-boot.py)（修复 `append_newc` 4 字节 CPIO 对齐并内置 `verify_cpio` 自检，测试打包 `cpio_entries=26`、`18,165,760 B`）；挂载 `PARTNAME=userdata` 校验 `/etc/polaris-headless-rootfs` 与 `systemd` 后 `switch_root`，失败时才回退至 USB `ACM+ECM` rescue shell。配合 `qcom-pon.ko` 可通过 `RESTART2("bootloader")` 免按键直接进入 Fastboot。
- **USB 复合设备服务**：[polaris-usb-gadget](polaris-usb-gadget) 与 [polaris-usb-gadget.service](polaris-usb-gadget.service) 固定提供 `0525:a4a7` `ACM+ECM`（`usb0` `192.168.72.2/24`，主机侧不接管默认路由）。

## 六、PMI8998 电池监控与 `80% / 70% / 42°C` 限电控制（补丁 `0017`–`0019`）

- [0017-linux728-pmi8998-fg-driver.patch](patches/0017-linux728-pmi8998-fg-driver.patch)：从 `gitlab.com/sdm845-mainline/linux`（`sdm845/7.1-dev`，commit `95fed5fd`）移植 `pmi8998_fg.c` 电量计驱动至 Linux `7.2.8`。
- [0018-linux728-qcom-smbx-charge-behaviour.patch](patches/0018-linux728-qcom-smbx-charge-behaviour.patch)：在 `qcom_smbx.c` 暴露可写 `POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR`（`auto` / `inhibit-charge`），通过切换 `CHARGING_ENABLE_CMD`（`0x42` `BIT(0)`）停止对电池充电，**不拉断 USBIN VBUS**，因此停充时 USB `ECM` 与 `SSH` 保持不断连。
- [0019-linux728-polaris-pmi8998-battery-dt.patch](patches/0019-linux728-polaris-pmi8998-battery-dt.patch)：在 `pmi8998.dtsi` 添加 `pmi8998_fg: fuel-gauge@4000`，并在 `sdm845-xiaomi-polaris.dts` 启用 `&pmi8998_charger` 与 `&pmi8998_fg`。
- **sysfs 注意事项**：充电节点为 `/sys/class/power_supply/pmi8998-charger`（连字符），电量计为 `/sys/class/power_supply/qcom-battery`；`qcom-battery/status` 存在电流符号怪癖，判断充停状态应读取 `pmi8998-charger/status` 与 `pmi8998-charger/charge_behaviour`。
- **实测验证**：RAM-only 试启动下将 `charge_behaviour` 切为 `inhibit-charge` 后，15 秒内稳定显示 `Not charging`、`usbin_i=0 mA`、`vbat` 由 `4.400 V` 回落至 `4.236 V`，零 USB/SSH 断连；恢复 `auto` 正常。守护进程 [polaris-charge-limit](polaris-charge-limit)、配置 [polaris-charge-limit.conf](polaris-charge-limit.conf) 与单元 [polaris-charge-limit.service](polaris-charge-limit.service) 按 `STOP=80%`、`START=70%`、`TEMP_MAX=42.0°C`、`INTERVAL=30s` 执行滞回限电。

## 七、WCN3990 Wi-Fi、NTP 自动校时与无人值守冷重启加固

为实现插电即用的无头节点，新增并实测以下无凭证配置/服务模板（Wi-Fi SSID/密码仅存放于设备端 `0600` 文件，不入库）：

1. **消除 `console=ttyGS0` 关机死锁**：[10-polaris-headless-systemd.conf](10-polaris-headless-systemd.conf)（部署为 `/etc/systemd/system.conf.d/10-polaris-headless.conf`）。当内核参数含 `console=ttyGS0,115200n8` 且主机无人读取 `/dev/ttyACM0` 时，`systemd` 关机输出的状态行会填满 `u_serial` TX 缓冲并令每行阻塞 `15s`；设置 `ShowStatus=no`、`LogTarget=journal`、`DefaultTimeoutStopSec=15s` 后，SSH 断开时间缩短至 `1–3s`。
2. **消除 `systemd-timesyncd` 环依赖**：[polaris-systemd-timesyncd.service](polaris-systemd-timesyncd.service)（覆盖 `/etc/systemd/system/systemd-timesyncd.service`）。发行版单元包含 `Before=sysinit.target time-set.target` 且 drop-in 无法清空 `[Unit] Before=`，全量覆盖移除该前置依赖并将启动迁至 `multi-user.target` 后，`systemd-analyze verify` 零警告零环依赖。
3. **避免 `rmtfs -s` 双启竞争与 `sync_state()` 碰撞**：[10-polaris-rmtfs.conf](10-polaris-rmtfs.conf)（`rmtfs -r -P`，移除 `-s` 并排在 `qrtr-ns`/`pd-mapper`/`tqftpserv` 之后），[polaris-wifi-mss](polaris-wifi-mss) 等待 `uptime >= 20s` 避开 `~14.1s` 的内核 `sync_state()` 窗口后再单次拉起 `4080000.remoteproc`，若 15s 未出 `wlan0` 则执行**一次** `ath10k_snoc` `unbind`/`bind` 回退。[polaris-wifi-mss.service](polaris-wifi-mss.service)（`After=network.target ssh.service`）与 [polaris-wpa-supplicant-wlan0.service](polaris-wpa-supplicant-wlan0.service)（不挂载 `Before=network.target`）使 USB `SSH` 不再被 Wi-Fi 阻塞。
   - 固件提示：本内核未启用 `CONFIG_FW_LOADER_COMPRESS`，Ubuntu 26.04 的 `/lib/firmware/ath10k/WCN3990/hw1.0/*.zst` 与 `regulatory.db.zst` 需先用 `zstd -d` 解压。

### 连续两次无人值守冷重启实测（不读取 `/dev/polaris-acm`）

| 指标 | Reboot #1（`a6be305c`） | Reboot #2（`4400ea92`） |
| --- | --- | --- |
| `SSH_DOWN_AT` / `USB_ENUM_AT` / `NET_UP_AT` / `SSH_UP_AT` | `1s / 10s / 14s / 14s` | `3s / 14s / 18s / 18s` |
| `polaris-wifi-mss` 启动 / `wlan0` 就绪 | `21.00s` 启动，`28.02s` 就绪（无重绑） | `21.05s` 启动，`27.048s` 出现一次间歇性 `modem_xpu_int.c:456:XPU violation End` 自动恢复后由单次 `ath10k_snoc` 重绑于 `60.33s` 就绪 |
| `WIFI_IP_AT` / `NTP_SYNC_AT` | `40s / 82s` | `75s / 116s` |
| Wi-Fi 速率 / HTTPS | `5745 MHz`, `-59 dBm`, `270.0 MBit/s`, `HTTP/2 200` | `5745 MHz`, `-58 dBm`, `520.0 MBit/s`, `HTTP/2 200` |
| `FAILED_COUNT` / `CYCLE_COUNT` / 核心服务 | `0 / 0 / 11 active` | `0 / 0 / 11 active` |
| 电池限电状态 | `inhibit-charge`、`Not charging`、`0 mA`、`99%`、`14.8°C` | `inhibit-charge`、`Not charging`、`0 mA`、`99%`、`15.0°C` |
| 内核致命错误（`EXT4-fs`/`RCU`/lockup/trace） | `0` | `0`（仅上述单次可自愈 MSS `XPU violation`） |

## 八、Adreno 630 GPU 固件升级、真硬件计算验证与 CPU 推理基准

- **固件升级要求**：原 LineageOS 22.2 提取的 `a630_sqe.fw`（`31,980 B`, version `187`）会被 Linux `7.2.8` `a6xx_ucode_load` 拒绝（报错 `Have version 187 need at least 190`）。在设备端安装 Ubuntu 26.04 的 `linux-firmware-qualcomm-graphics`（`20260319.git217ca6e4-0ubuntu1.1`）并用 `zstd -d` 解压后（因未启用 `CONFIG_FW_LOADER_COMPRESS`），更新如下固件并**保留** Polaris 签名的 `a630_zap.mbn`：
  - `/lib/firmware/qcom/a630_sqe.fw`：`34,188 B`，SHA-256 `1c21b527d9183487cc550dabbb3f43e555df5a977a461934fc61f0635a9aa90c`（旧件已备份至测试目录）
  - `/lib/firmware/qcom/a630_gmu.bin`：`32,768 B`，SHA-256 `da8d9b1b1f5c1a0b311f32567093b4828f3c80031dd8435f91ac13c664e173a6`
  - `/lib/firmware/qcom/sdm845/polaris/a630_zap.mbn`：`14,256 B`，SHA-256 `fe7a870b3adc6f0d8e58d682ba54c4689188c679ad1433a68e6616896e57882f`（未改动）
  - 重启后内核成功加载新固件并暴露 **`Turnip Adreno (TM) 630 (4096 MiB)`**，全程无 GPU/GMU/SMMU 报错（注：无头内核禁用 KMS，`vulkaninfo --summary` 会在 `vkGetPhysicalDeviceDisplayPlanePropertiesKHR` 退出，不影响 headless compute）。
- **Turnip Vulkan FP32 真硬件计算实测**（`VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/freedreno_icd.json`，Mesa `26.2.4`，API `1.3.354`）：
  - 硬件特性：`shaderFloat16=1`、`shaderInt8=1`、`storageBuffer16BitAccess=0`、`uniformAndStorageBuffer16BitAccess=0`。
  - 朴素 `16×16` tiled FP32 SGEMM（`vk_sgemm`，无 vec4/寄存器分块优化）：`256×256` 数值校验 `max_abs_err=1.19209e-06`（`PASS`，`3.855 ms` / `8.70 GFLOPS`）；`512×512` `13.530 ms` / `19.84 GFLOPS`；`1024×1024` `101.231 ms` / **`21.21 GFLOPS`**（峰值温度 `31.2°C`，`dmesg` 零错误）。
- **Mesa RusticL OpenCL 3.1 探测**（`RUSTICL_ENABLE=freedreno`）：成功识别 **`FD630`**（Qualcomm，2 CU，`710 MHz`，全局内存 `2.695 GiB` / 单分配上限 `2 GiB`，支持 `cl_khr_fp16`、`cl_khr_integer_dot_product`、`__opencl_c_subgroups`，`dmesg` 零错误）。
- **LLM 推理实测（`llama.cpp b13736` / `Qwen2.5-0.5B-Instruct Q4_K_M`，`ctx=2048`，`temp=0`，16 题）**：
  - **CPU**：`2T` 大核（`4-5`）`14.87 t/s`（prompt `22.79 t/s`，`63.4°C`）；**`4T` 大核（`4-7`）`24.62 t/s`**（prompt `43.49 t/s`，`78.7°C`，最优）；`8T` 全核（`0-7`）`7.65 t/s`（prompt `52.11 t/s`，`75.3°C`，大小核同步拖慢解码）。三组均短题 `8/8`、长题 `8/8`、零内核报错。
  - **GPU（预编译二进制限制）**：
    - 预编译 `ggml-vulkan`（`ggml-vulkan.cpp:6385`）强检查 `vk11_features.storageBuffer16BitAccess`，而初代 A630 上为 `0`（即使设 `GGML_VK_DISABLE_F16=1` 仍报 `does not support 16-bit storage.`）。
    - 预编译 Snapdragon 包 `ggml-opencl`（`ggml-opencl.cpp:675-717`）仅接受名称含 `Adreno`/`Qualcomm` 或版本含 `Adreno` 的设备，拒绝 RusticL 的 `FD630`（且需匹配 OpenCL 3.1 / `-cl-std=CL3.0` 与 `cl_khr_subgroup_*` 扩展），Hexagon 后端亦缺少闭源 `libcdsprpc.so`。
  - **GPU（源码打补丁版 `ggml-opencl` / Mesa RusticL `FD630` 实测通过）**：
    - 基于 `llama.cpp b13736`（`4eb33e71b1aa407453e8f3421924f80ea278d26f`）应用 [llama-b13736-rusticl-fd630.patch](llama-b13736-rusticl-fd630.patch)（7 文件，`+34/-3`），CMake 参数：`-DGGML_OPENCL=ON -DGGML_OPENCL_TARGET_VERSION=300 -DGGML_OPENCL_USE_ADRENO_KERNELS=OFF -DGGML_OPENCL_USE_ADRENO_BIN_KERNELS=OFF -DGGML_OPENCL_EMBED_KERNELS=ON`。
    - **关键适配与运行环境变量**：必须设置 **`RUSTICL_ENABLE=freedreno IR3_SHADER_DEBUG=thread64`**。默认 `ir3` 会把多 subgroup 工作组编译为 wave128（跨 subgroup 归约失配），`thread64` 可将 `{64,1,1}`、`{64,2,1}`、`{128,1,1}`、`{256,1,1}` 全部稳定锁定为 wave64，对齐 `ggml-opencl` 的 `N_SIMDWIDTH=64`。补丁同时将 OpenCL C `3.x` 选项钳位为 `-cl-std=CL3.0`、注入 `ADRENO_GPU=1` 等宏、用 `!defined(cl_khr_subgroup_shuffle)` 保护 `qcom_sub_group_shuffle_xor`，并在 `rope.cl` / `tsembd.cl` 使用 `native_cos`/`native_sin` 绕开 Ubuntu 上游 `libclc-22` 的 `cos()`/`sin()` 链接错误（`nir_shader not fully linked`；实测 `[0, 31.75]` 最大误差 `2.305e-06`，`[0, 3810]` 为 `3.117e-04`）。
    - **卸载核验（`llama-server -lv 4`）**：`GPUOpenCL: FD630 (2760 MiB, 1736 MiB free)`，`offloaded 25/25 layers to GPU`（OpenCL 模型权重 `373.79 MiB`、KV 缓存 `24.00 MiB`、计算缓冲 `65.76 MiB`；CPU 仅保留词表嵌入 `89.26 MiB` 与 `13.26 MiB` 计算缓冲）。
    - **`llama-bench` 裸测（`-ngl 99 -t 4 -p 64 -n 32 -r 2 -fa 0`）**：**`pp64 = 59.42 ± 0.63 t/s`**（高于 CPU 4 大核 `43.49` 与 8 全核 `52.11`）、**`tg32 = 3.22 ± 0.01 t/s`**（`dmesg` 零错误）。
    - **16 题 BrainLab v0.6 基准（`-ngl 99 -dev GPUOpenCL -fa off -t 4`, 绑核 `4-7`）**：中位可见 **`3.17 t/s`**（端到端 wall `3.04 t/s`）、中位 prompt **`34.02 t/s`**、短题 **`8/8`**、长题 **`8/8`**、模型加载 `8.70 s`、峰值 RSS `606.9 MiB`、峰值温度 **`34.5°C`**、电量 `85% → 85%`（`inhibit-charge`），`dmesg` 零 GPU/GMU/SMMU 报错（注：开源 RusticL 无高通私有 Adreno GEMV kernel，逐 token 解码受小 kernel 提交开销与未重排访存限制，批量计算 `pp64` 显著快于单步解码）。
    - 自研算子可直接通过 Turnip Vulkan Compute 或 RusticL OpenCL 3.1 调用 A630。

## 九、已验证与未验证边界

已实证通过：
- 补齐 `43 MiB` OEM `no-map` 空洞后，消除跨内核复现的 `T+017s` 总线级硬锁死（`Run 3/4/5` 合计高吞吐只读 UFS + 满内存页错误/COW 压测零异常）。
- `7.2.8-polaris-headless` 在不加载 `.ko` 情况下自动启用 `schedutil` DVFS（`1.77 / 2.65 GHz`）、`zram0`、`renderD128` 与 USB `ACM + ECM` 复合连接（`425Mbps` 链路、DHCP、`ping` 零丢包）。
- 持久化 Ubuntu 26.04.1 LTS `112G` `userdata` `ext4`（`e2fsck -fn` `0` 错误）与 30 秒真实 `ext4` 读写 + `polaris-stress --mode all` 零错误。
- PMI8998 电量计与充电器监控、`inhibit-charge` 停充不掉 USB VBUS/ECM/SSH、`80% / 70% / 42°C` 守护进程冷重启自启生效。
- 5 GHz WCN3990 Wi-Fi 自动接入、`systemd-timesyncd` NTP 自动校时、`qcom-pon.ko` 免按键进 Fastboot，以及连续 2 次不碰 `/dev/polaris-acm` 的无人值守冷重启（均达到 `FAILED_COUNT=0`、`CYCLE_COUNT=0`、11 服务全 `active`、`HTTP/2 200`、NTP 同步）。
- 升级 `a630_sqe.fw` / `a630_gmu.bin` 后，Adreno 630 通过 Turnip Vulkan FP32 计算校验（`vk_sgemm` `1024×1024` `21.21 GFLOPS`、`31.2°C`、零 GPU/GMU/SMMU 报错），RusticL OpenCL 3.1 正常识别 `FD630`，ARM64 CPU `llama.cpp` `4T` 大核实测 `24.62 t/s`（`8/8` 短题、`8/8` 长题）。
- 源码打补丁版 `llama.cpp b13736` `ggml-opencl`（Mesa RusticL `FD630` + `IR3_SHADER_DEBUG=thread64`）实测通过 `25/25` 层 GPU 卸载：`llama-bench` `pp64 = 59.42 ± 0.63 t/s`、`tg32 = 3.22 ± 0.01 t/s`；16 题 BrainLab v0.6 中位可见 `3.17 t/s`（prompt `34.02 t/s`）、短题 `8/8`、长题 `8/8`、峰值 `34.5°C`、零 GPU/GMU/SMMU 报错。

尚未验证 / 已知限制（不得视为已彻底消除）：
- 预编译 `llama.cpp b13736` 的 Vulkan（A630 `storageBuffer16BitAccess=0`）/ Snapdragon OpenCL / Hexagon 二进制仍不兼容当前开源驱动栈；开源 RusticL 缺少高通闭源私有 Adreno GEMV kernel，导致逐 token 解码仅 `3.17–3.22 t/s`（远低于 CPU 4 大核 `24.62 t/s`）；`adreno 5000000.gpu` 仍提示使用 dummy `vdd`/`vddcx` regulator。
- `modem_xpu_int.c:456:XPU violation End` 在 MSS 启动阶段仍为**间歇性现象**（`Reboot #1` 未出现，`Reboot #2` 在 `27.048s` 出现并由单次 `ath10k_snoc` 重绑自动恢复）；原因尚未完全根除。
- 完整桌面环境（GNOME / Wayland / 浏览器 / Electron）在合入 `0016` 后的长稳回归。
- 5 GHz Wi-Fi 数小时/数天级长稳耐久、蜂窝基带（`IPA`/`RMNET` 数据与通话）、音频及 OPP `2.80 GHz` 档位（实测 Q10 USB `500 mA` 供电下持续满载会掉电）。
