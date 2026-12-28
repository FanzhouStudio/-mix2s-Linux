#!/usr/bin/env bash
# Host-only build for the headless Mi MIX 2S (polaris) Linux 7.2.8 compute kernel.
# Includes the verified OEM reserved-memory hole fix (0016) and true OEM ramoops
# region (0015), builds DVFS/interconnect/thermal/pstore/watchdog/USB ECM+ACM
# built-in, and disables display KMS/backlight while preserving DRM_MSM GPU support.
# Never flashes or modifies any phone partition.
set -euo pipefail

repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
expected_sha256='12e8d5a973d1ad7c5a5c69882e4022b131ed715db7003fdcd760ddf8c3e51941'

if [[ -n "${LINUX_TARBALL:-}" ]]; then
  tarball="$LINUX_TARBALL"
elif [[ -f "$repo_dir/../src/linux-7.2.8.tar.xz" ]]; then
  tarball="$repo_dir/../src/linux-7.2.8.tar.xz"
else
  tarball="$repo_dir/downloads/linux-7.2.8.tar.xz"
fi

src_dir="${LINUX_SRC_DIR:-$repo_dir/../src/linux-7.2.8-headless}"
out_dir="${OUT_DIR:-$repo_dir/../out/headless}"
artifact_dir="${ARTIFACT_DIR:-$repo_dir/artifacts/linux728-polaris-headless}"
export CCACHE_DIR="${CCACHE_DIR:-$repo_dir/../ccache}"
jobs="${JOBS:-$(nproc)}"

[[ -f "$tarball" ]] || { echo "Missing linux-7.2.8.tar.xz at $tarball" >&2; exit 1; }
printf '%s  %s\n' "$expected_sha256" "$tarball" | sha256sum -c -

if [[ ! -f "$src_dir/Makefile" ]]; then
  mkdir -p "$src_dir"
  tar -xJf "$tarball" --strip-components=1 -C "$src_dir"
  for p in \
    "$repo_dir/diagnostics/patches/0004-linux728-polaris-firmware-paths.patch" \
    "$repo_dir/diagnostics/patches/0006-linux728-polaris-xbl-framebuffer-reserve.patch" \
    "$repo_dir/diagnostics/patches/0014-linux728-polaris-adsp-wifi-quirk.patch" \
    "$repo_dir/diagnostics/patches/0015-linux728-polaris-oem-ramoops-b0000000.patch" \
    "$repo_dir/diagnostics/patches/0016-linux728-polaris-oem-reserved-memory-holes.patch" \
    "$repo_dir/diagnostics/patches/0017-linux728-pmi8998-fg-driver.patch" \
    "$repo_dir/diagnostics/patches/0018-linux728-qcom-smbx-charge-behaviour.patch" \
    "$repo_dir/diagnostics/patches/0019-linux728-polaris-pmi8998-battery-dt.patch"; do
    echo "Applying $(basename "$p")"
    patch --batch --forward -p1 -d "$src_dir" -i "$p"
  done
fi

[[ $(sed -n '2p' "$src_dir/Makefile") == 'VERSION = 7' ]]
[[ $(sed -n '3p' "$src_dir/Makefile") == 'PATCHLEVEL = 2' ]]
[[ $(sed -n '4p' "$src_dir/Makefile") == 'SUBLEVEL = 8' ]]

dts="$src_dir/arch/arm64/boot/dts/qcom/sdm845-xiaomi-polaris.dts"
for marker in \
  'ramoops@b0000000' \
  'xbl_extra_mem: memory@85d00000' \
  'tz_extra_mem: memory@88f00000' \
  'ramdump_fb_mem: memory@af000000' \
  'qcom,snoc-host-cap-skip-quirk' \
  '&pmi8998_charger' \
  '&pmi8998_fg'; do
  grep -Fq "$marker" "$dts" || { echo "Missing DTS marker: $marker" >&2; exit 1; }
done

pmi_dtsi="$src_dir/arch/arm64/boot/dts/qcom/pmi8998.dtsi"
grep -Fq 'pmi8998_fg: fuel-gauge@4000' "$pmi_dtsi" || { echo "Missing pmi8998_fg node in pmi8998.dtsi" >&2; exit 1; }
grep -Fq 'POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR' "$src_dir/drivers/power/supply/qcom_smbx.c" || { echo "Missing CHARGE_BEHAVIOUR in qcom_smbx.c" >&2; exit 1; }
[[ -f "$src_dir/drivers/power/supply/pmi8998_fg.c" ]] || { echo "Missing drivers/power/supply/pmi8998_fg.c" >&2; exit 1; }

mkdir -p "$out_dir" "$artifact_dir/modules" "$CCACHE_DIR"
cp "$repo_dir/release/polaris-linux-7.2.8-running.config" "$out_dir/.config"

"$src_dir/scripts/config" --file "$out_dir/.config" \
  --set-str LOCALVERSION '-polaris-headless' \
  --disable LOCALVERSION_AUTO \
  \
  --enable PSTORE \
  --enable PSTORE_RAM \
  --enable PSTORE_CONSOLE \
  --enable PSTORE_PMSG \
  --enable ARM64_PSEUDO_NMI \
  --enable SOFTLOCKUP_DETECTOR \
  --enable HARDLOCKUP_DETECTOR \
  --enable HARDLOCKUP_DETECTOR_PREFER_BUDDY \
  --enable HARDLOCKUP_DETECTOR_BUDDY \
  --disable HARDLOCKUP_DETECTOR_PERF \
  --enable DETECT_HUNG_TASK \
  --enable QCOM_WDT \
  --set-val RCU_CPU_STALL_TIMEOUT 10 \
  \
  --enable ARM_QCOM_CPUFREQ_HW \
  --enable QCOM_TSENS \
  --enable QCOM_LMH \
  --enable INTERCONNECT_QCOM_OSM_L3 \
  --enable QCOM_ICC_BWMON \
  --enable QCOM_SPMI_TEMP_ALARM \
  --enable QCOM_VADC_COMMON \
  --enable QCOM_SPMI_ADC5 \
  \
  --enable DRM_MSM \
  --disable DRM_MSM_MDP4 \
  --disable DRM_MSM_MDP5 \
  --disable DRM_MSM_DPU \
  --disable DRM_MSM_DP \
  --disable DRM_MSM_DSI \
  --disable DRM_MSM_HDMI \
  --disable DRM_MSM_KMS_FBDEV \
  --disable BACKLIGHT_QCOM_WLED \
  --disable DRM_PANEL_NOVATEK_NT36672A \
  --disable FB_SIMPLE \
  \
  --enable SCSI_UFS_QCOM \
  --enable PHY_QCOM_QMP \
  --enable PHY_QCOM_QMP_UFS \
  --enable PHY_QCOM_QMP_USB \
  --enable PHY_QCOM_QUSB2 \
  --enable EXT4_FS \
  --enable QUOTA \
  --enable QFMT_V2 \
  --enable OVERLAY_FS \
  --enable TMPFS \
  --enable SWAP \
  --enable ZSMALLOC \
  --enable ZRAM \
  --enable ZRAM_BACKEND_LZ4 \
  --enable ZRAM_BACKEND_ZSTD \
  --enable NFS_FS \
  --enable CGROUPS \
  --enable NAMESPACES \
  --enable NET_NS \
  --enable USER_NS \
  --enable SECCOMP \
  --enable BRIDGE \
  --enable VETH \
  \
  --enable USB_CONFIGFS \
  --enable USB_CONFIGFS_ACM \
  --enable USB_CONFIGFS_ECM \
  --enable USB_CONFIGFS_NCM \
  --enable USB_CONFIGFS_RNDIS \
  --enable USB_F_ACM \
  --enable USB_F_ECM \
  --enable USB_F_NCM \
  --enable USB_F_RNDIS \
  --enable U_SERIAL_CONSOLE \
  --disable USB_G_SERIAL \
  \
  --enable ATH10K \
  --enable ATH10K_SNOC \
  --enable QCOM_Q6V5_PAS \
  --enable QCOM_Q6V5_ADSP \
  --enable QCOM_Q6V5_MSS \
  --module RESET_QCOM_PDC \
  --module QCOM_RMTFS_MEM \
  --module QCOM_IPA \
  --module RMNET \
  --module CHARGER_QCOM_SMB2 \
  --module BATTERY_PMI8998_FG \
  --module QCOM_SPMI_RRADC \
  --module POWER_RESET_QCOM_PON

make_args=(ARCH=arm64 LLVM=1)
if command -v ccache >/dev/null 2>&1; then
  make_args+=(CC='ccache clang')
fi

make -C "$src_dir" O="$out_dir" "${make_args[@]}" olddefconfig

for sym in \
  PSTORE PSTORE_RAM PSTORE_CONSOLE PSTORE_PMSG \
  ARM64_PSEUDO_NMI SOFTLOCKUP_DETECTOR HARDLOCKUP_DETECTOR HARDLOCKUP_DETECTOR_BUDDY DETECT_HUNG_TASK QCOM_WDT \
  ARM_QCOM_CPUFREQ_HW QCOM_TSENS QCOM_LMH INTERCONNECT_QCOM_OSM_L3 QCOM_ICC_BWMON \
  QCOM_SPMI_TEMP_ALARM QCOM_VADC_COMMON QCOM_SPMI_ADC5 \
  DRM_MSM \
  SCSI_UFS_QCOM PHY_QCOM_QMP PHY_QCOM_QMP_UFS PHY_QCOM_QMP_USB PHY_QCOM_QUSB2 \
  EXT4_FS QUOTA QFMT_V2 OVERLAY_FS TMPFS SWAP ZSMALLOC ZRAM ZRAM_BACKEND_LZ4 ZRAM_BACKEND_ZSTD NFS_FS \
  CGROUPS NAMESPACES NET_NS USER_NS SECCOMP BRIDGE VETH \
  USB_CONFIGFS USB_CONFIGFS_ACM USB_CONFIGFS_ECM USB_CONFIGFS_NCM USB_CONFIGFS_RNDIS \
  USB_F_ACM USB_F_ECM USB_F_NCM USB_F_RNDIS U_SERIAL_CONSOLE \
  ATH10K ATH10K_SNOC QCOM_Q6V5_PAS QCOM_Q6V5_ADSP QCOM_Q6V5_MSS; do
  grep -Fqx "CONFIG_${sym}=y" "$out_dir/.config" || {
    echo "Required built-in option missing: CONFIG_${sym}=y" >&2
    exit 1
  }
done

for sym in \
  HARDLOCKUP_DETECTOR_PERF \
  DRM_MSM_KMS DRM_MSM_MDP4 DRM_MSM_MDP5 DRM_MSM_DPU DRM_MSM_DP DRM_MSM_DSI DRM_MSM_HDMI DRM_MSM_KMS_FBDEV \
  BACKLIGHT_QCOM_WLED DRM_PANEL_NOVATEK_NT36672A FB_SIMPLE USB_G_SERIAL; do
  ! grep -Fqx "CONFIG_${sym}=y" "$out_dir/.config" && ! grep -Fqx "CONFIG_${sym}=m" "$out_dir/.config" || {
    echo "Option expected disabled is enabled: CONFIG_${sym}" >&2
    exit 1
  }
done

for sym in RESET_QCOM_PDC QCOM_RMTFS_MEM QCOM_IPA RMNET CHARGER_QCOM_SMB2 BATTERY_PMI8998_FG QCOM_SPMI_RRADC POWER_RESET_QCOM_PON; do
  grep -Fqx "CONFIG_${sym}=m" "$out_dir/.config" || {
    echo "Required module option missing: CONFIG_${sym}=m" >&2
    exit 1
  }
done

release=$(make -s -C "$src_dir" O="$out_dir" "${make_args[@]}" kernelrelease)
[[ "$release" == '7.2.8-polaris-headless' ]] || {
  echo "Unexpected kernelrelease: $release" >&2
  exit 1
}

modules_list=(
  drivers/reset/reset-qcom-pdc.ko
  drivers/soc/qcom/rmtfs_mem.ko
  drivers/net/ipa/ipa.ko
  drivers/net/ethernet/qualcomm/rmnet/rmnet.ko
  drivers/power/supply/qcom_smbx.ko
  drivers/power/supply/pmi8998_fg.ko
  drivers/iio/adc/qcom-spmi-rradc.ko
  drivers/power/reset/qcom-pon.ko
)

make -C "$src_dir" O="$out_dir" "${make_args[@]}" -j"$jobs" \
  Image.gz qcom/sdm845-xiaomi-polaris.dtb "${modules_list[@]}"

install -m 0644 "$out_dir/arch/arm64/boot/Image.gz" "$artifact_dir/Image.gz"
install -m 0644 "$out_dir/arch/arm64/boot/dts/qcom/sdm845-xiaomi-polaris.dtb" "$artifact_dir/sdm845-xiaomi-polaris.dtb"
install -m 0644 "$out_dir/.config" "$artifact_dir/kernel-headless.config"
for m in "${modules_list[@]}"; do
  install -m 0644 "$out_dir/$m" "$artifact_dir/modules/${m##*/}"
done

(
  cd "$artifact_dir"
  sha256sum Image.gz sdm845-xiaomi-polaris.dtb kernel-headless.config modules/*.ko > SHA256SUMS
  cat SHA256SUMS
)
printf 'Kernel release: %s\nPhone partition writes: none\n' "$release"
