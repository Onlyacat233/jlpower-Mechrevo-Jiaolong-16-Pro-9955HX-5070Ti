#!/usr/bin/env bash
# 四组合构建矩阵：{esp32s3, esp32c3} × {blower, water}
#
# 每个组合用独立 build 目录与独立 sdkconfig，避免 idf.py set-target 清掉角色选择。
# 用法：
#   ./tools/build_matrix.sh                 # 全部 4 组
#   TARGETS=esp32s3 ROLES=water ./tools/build_matrix.sh
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IDF_PATH="${IDF_PATH:-/home/NekoMiao/SDK/espressif/v6.1.1/esp-idf}"
TARGETS="${TARGETS:-esp32s3 esp32c3}"
ROLES="${ROLES:-blower water}"

if ! command -v idf.py >/dev/null 2>&1; then
    # shellcheck disable=SC1090
    . "${IDF_PATH}/export.sh" >/dev/null 2>&1
fi
echo "using $(idf.py --version 2>/dev/null)"

cd "${PROJECT_DIR}"

for target in ${TARGETS}; do
    for role in ${ROLES}; do
        case "${target}" in
            esp32s3|esp32c3) ;;
            *)
                echo "invalid target: ${target}" >&2
                exit 1
                ;;
        esac
        case "${role}" in
            blower|water) ;;
            *)
                echo "invalid role: ${role}" >&2
                exit 1
                ;;
        esac

        build_dir="${PROJECT_DIR}/build/${role}-${target}"
        case "${build_dir}" in
            "${PROJECT_DIR}"/build/*) ;;
            *)
                echo "unexpected build dir: ${build_dir}" >&2
                exit 1
                ;;
        esac

        echo "=== ${role} / ${target} ==="
        rm -rf -- "${build_dir}"
        idf.py -B "${build_dir}" \
            -D SDKCONFIG="${build_dir}/sdkconfig" \
            -D "SDKCONFIG_DEFAULTS=${PROJECT_DIR}/sdkconfig.defaults;${PROJECT_DIR}/roles/${role}.defaults" \
            set-target "${target}" build

        if ! grep -Eq "^CONFIG_NODE_ROLE_(BLOWER|WATER)=y" "${build_dir}/sdkconfig"; then
            echo "role config not applied for ${role}/${target}" >&2
            exit 1
        fi
        if [ "${role}" = "blower" ] && ! grep -q "^CONFIG_NODE_ROLE_BLOWER=y" "${build_dir}/sdkconfig"; then
            echo "expected BLOWER role, got something else" >&2
            exit 1
        fi
        if [ "${role}" = "water" ] && ! grep -q "^CONFIG_NODE_ROLE_WATER=y" "${build_dir}/sdkconfig"; then
            echo "expected WATER role, got something else" >&2
            exit 1
        fi
        echo "--- ${role}/${target}: OK ---"
    done
done

echo "=== all builds OK ==="
