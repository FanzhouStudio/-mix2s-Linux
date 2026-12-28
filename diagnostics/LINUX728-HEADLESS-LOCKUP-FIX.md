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
1. **干净补丁集**：在原版 `linux-7.2.8` 上仅依次应用 `0004`、`0006`、`0014`、`0015`、`0016`（不包含桌面显示补丁 `0000..0003`/`0005`/`0007..0010`）。
2. **关键能力全部内置（`=y`）**：无需额外 `.ko` 即可开机就绪：`QCOM_LMH`、`INTERCONNECT_QCOM_OSM_L3`、`QCOM_ICC_BWMON`、`QCOM_SPMI_TEMP_ALARM`、`QCOM_VADC_COMMON`、`QCOM_SPMI_ADC5`、`QCOM_WDT`、`PSTORE_RAM`/`CONSOLE`/`PMSG`、`HARDLOCKUP_DETECTOR_PREFER_BUDDY` + `HARDLOCKUP_DETECTOR_BUDDY`、`ZRAM`（LZ4/ZSTD）、`EXT4_FS`/`QUOTA`/`QFMT_V2`/`OVERLAY_FS`/`NFS_FS`、容器基础项（`CGROUPS`/`NAMESPACES`/`SECCOMP`/`BRIDGE`/`VETH`）、USB ConfigFS `ACM` + `ECM` + `NCM` + `RNDIS`。
3. **关闭显示 KMS，保留独立 GPU 节点**：启用 `DRM_MSM=y`，禁用 `DRM_MSM_MDP4`/`MDP5`/`DPU`/`DP`/`DSI`/`HDMI`/`DRM_MSM_KMS_FBDEV`/`BACKLIGHT_QCOM_WLED`/`DRM_PANEL_NOVATEK_NT36672A`/`FB_SIMPLE`。
4. **可选模块（`=m`）**：`reset-qcom-pdc.ko`、`rmtfs_mem.ko`、`ipa.ko`、`rmnet.ko`、`qcom_smbx.ko`、`qcom-spmi-rradc.ko`。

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

## 五、已验证与未验证边界

已实证通过：
- 补齐 `43 MiB` OEM `no-map` 空洞后，消除跨内核复现的 `T+017s` 总线级硬锁死（`Run 3/4/5` 合计高吞吐只读 UFS + 满内存页错误/COW 压测零异常）。
- `7.2.8-polaris-headless` 在不加载 `.ko` 情况下自动启用 `schedutil` DVFS（`1.77 / 2.65 GHz`）、`zram0`、`renderD128` 与 USB `ACM + ECM` 复合连接（`425Mbps` 链路、DHCP、`ping` 零丢包）。

尚未验证（不得视为已通过）：
- 带 `a630_zap.mbn` 的 Adreno 630 实际 3D/计算任务（`Run 5` 仅验证了 `renderD128` 设备节点初始化，未向 GPU 提交计算/渲染负载；`adreno 5000000.gpu` 提示使用 dummy `vdd`/`vddcx` regulator）。
- 完整桌面环境（GNOME / Wayland / 浏览器 / Electron）在合入 `0016` 后的长稳回归。
- 真实 `ext4` 密集读写压测（全程保持 `/dev/sda ro=1`）。
- 7.2.8 下 `qcom_smbx.ko` / `qcom-spmi-rradc.ko` 电池充放电监控与限电控制。
- Wi-Fi（`ath10k`）、蜂窝基带（`MSS`/`IPA`/`RMNET`）、音频及长时散热/供电续航（实测 Q10 USB `500 mA` 供电下持续满载会掉电，OPP `2.80 GHz` 档位亦未触发）。
