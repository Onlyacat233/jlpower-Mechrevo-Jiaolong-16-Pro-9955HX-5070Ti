#!/usr/bin/env bash
# 全量验收：主机单测 + pty 联调 + 四组合构建 + 台架/ UDP 变体编译。
#
# 用法：./tools/verify_all.sh
# 依赖：ESP-IDF v6.1.1（或设置 IDF_PATH），cc/make/python3。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IDF_PATH="${IDF_PATH:-/home/NekoMiao/SDK/espressif/v6.1.1/esp-idf}"
cd "${PROJECT_DIR}"

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

run_idf_build() {
    local log="$1"
    shift
    if ! idf.py "$@" >"${log}" 2>&1; then
        echo "build failed: idf.py $*" >&2
        tail -40 "${log}" >&2
        return 1
    fi
}

check_line() {
    local file="$1"
    local pattern="$2"
    if ! grep -q "^${pattern}$" "${file}"; then
        echo "config not applied: ${pattern} in ${file}" >&2
        return 1
    fi
}

echo "== 1/6 主机单测 =="
make -C test run

echo "== 2/6 pty 端到端联调（桥 <-> node_sim，不含固件链路） =="
python3 tools/host_integration.py

echo "== 3/6 四组合构建 =="
./tools/build_matrix.sh

if ! command -v idf.py >/dev/null 2>&1; then
    # shellcheck disable=SC1090
    . "${IDF_PATH}/export.sh" >/dev/null 2>&1
fi
if ! command -v idf.py >/dev/null 2>&1; then
    echo "idf.py 仍不可用，请检查 IDF_PATH=${IDF_PATH}" >&2
    exit 1
fi

echo "== 4/6 台架自检变体（S3/C3） =="
for target in esp32s3 esp32c3; do
    build_dir="${PROJECT_DIR}/build/bench-${target}"
    case "${build_dir}" in
        "${PROJECT_DIR}"/build/*) ;;
        *) echo "unexpected build dir: ${build_dir}" >&2; exit 1 ;;
    esac
    rm -rf -- "${build_dir}"
    run_idf_build "${WORK}/bench-${target}.log" -B "${build_dir}" \
        -D SDKCONFIG="${build_dir}/sdkconfig" \
        -D "SDKCONFIG_DEFAULTS=${PROJECT_DIR}/sdkconfig.defaults;${PROJECT_DIR}/roles/water.defaults;${PROJECT_DIR}/roles/bench.defaults" \
        set-target "${target}" build
    check_line "${build_dir}/sdkconfig" "CONFIG_COOLER_BENCH_SELFTEST=y"
    check_line "${build_dir}/sdkconfig" "CONFIG_COOLER_BENCH_TACH_SIM_GPIO=10"
    echo "bench/${target}: OK (CONFIG 已生效)"
    rm -rf -- "${build_dir}"
done

echo "== 5/6 UDP 变体编译（默认关闭，仅验证可编译） =="
printf 'CONFIG_COOLER_LINK_UDP=y\n' >"${WORK}/udp.defaults"
udp_dir="${PROJECT_DIR}/build/udp-check"
case "${udp_dir}" in
    "${PROJECT_DIR}"/build/*) ;;
    *) echo "unexpected build dir: ${udp_dir}" >&2; exit 1 ;;
esac
rm -rf -- "${udp_dir}"
run_idf_build "${WORK}/udp.log" -B "${udp_dir}" \
    -D SDKCONFIG="${udp_dir}/sdkconfig" \
    -D "SDKCONFIG_DEFAULTS=${PROJECT_DIR}/sdkconfig.defaults;${PROJECT_DIR}/roles/water.defaults;${WORK}/udp.defaults" \
    set-target esp32s3 build
check_line "${udp_dir}/sdkconfig" "CONFIG_COOLER_LINK_UDP=y"
check_line "${udp_dir}/sdkconfig" "CONFIG_COOLER_MANUAL_TEST_PUMP_CLAMP=y"
echo "udp/esp32s3: OK (CONFIG 已生效)"
rm -rf -- "${udp_dir}"

echo "== 6/6 无原生 USB 的 C3 UART 链路编译 =="
uart_dir="${PROJECT_DIR}/build/uart-c3"
case "${uart_dir}" in
    "${PROJECT_DIR}"/build/*) ;;
    *) echo "unexpected build dir: ${uart_dir}" >&2; exit 1 ;;
esac
rm -rf -- "${uart_dir}"
run_idf_build "${WORK}/uart-c3.log" -B "${uart_dir}" \
    -D SDKCONFIG="${uart_dir}/sdkconfig" \
    -D "SDKCONFIG_DEFAULTS=${PROJECT_DIR}/sdkconfig.defaults;${PROJECT_DIR}/roles/water.defaults;${PROJECT_DIR}/roles/uart-link.defaults" \
    set-target esp32c3 build
check_line "${uart_dir}/sdkconfig" "CONFIG_COOLER_LINK_UART=y"
check_line "${uart_dir}/sdkconfig" "# CONFIG_COOLER_LINK_USB_JTAG is not set"
check_line "${uart_dir}/sdkconfig" "CONFIG_ESP_CONSOLE_NONE=y"
echo "uart/c3: OK (CONFIG 已生效)"
rm -rf -- "${uart_dir}"

echo "=== 全部验收通过 ==="
