#!/usr/bin/env bash
# 在镜像/服务器上一次性拉齐 tela 与全部权重（可断点续传、可校验）。
#
# 为什么不让资源走网盘中转：
#   权重合计约 40.6 GB。上行到网盘再下行到镜像，等于把同一份数据搬两遍，
#   而且在镜像里还得再解一次。这些文件本来就有公开直链，镜像自己拉更快。
#   网盘只放这份脚本与清单，体积极小。
#
# 用法（在镜像里执行，路径可按需改）：
#   bash download_assets.sh --root /data/tela/models --tela-home /opt/tela
#   bash download_assets.sh --only models          # 只拉权重
#   bash download_assets.sh --only tela            # 只拉二进制
#   bash download_assets.sh --check                # 只校验已有文件，不下载
#
# 依赖：curl、可选 sha256sum。不需要 python。

set -euo pipefail

ROOT="/data/tela/models"
TELA_HOME="/opt/tela"
TELA_VERSION="v0.5.20"
TELA_ASSET="tela-linux-x86_64-cu128.tar.gz"
MIRROR="https://hf-mirror.com"
ONLY="all"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) ROOT="$2"; shift 2 ;;
    --tela-home) TELA_HOME="$2"; shift 2 ;;
    --version) TELA_VERSION="$2"; shift 2 ;;
    --only) ONLY="$2"; shift 2 ;;
    --check) ONLY="check"; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

# 文件名|子目录|预期字节数下限|下载 URL
# 预期字节数用于「下完是不是完整」的粗校验：网络中断后 curl -C - 会续传，
# 但服务端返回 200 而不是 206 时会从头覆盖，最终大小可能仍不对。
ASSETS=(
  "minimax_h3_fl2va_pruned_int8_convrot.safetensors|diffusion_models|20900000000|${MIRROR}/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"
  "qwen3vl_32b_minimax_h3_int4.safetensors|text_encoders|14700000000|${MIRROR}/sfumato-ai/MiniMax-H3-INT4/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors"
  "minimax_h3_video_vae_int8_convrot.safetensors|vae|2800000000|${MIRROR}/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_int8_convrot.safetensors"
  "minimax_h3_audio_vae_fp32.safetensors|vae|600000000|${MIRROR}/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors"
  "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors|loras|1900000000|${MIRROR}/Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
)

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { printf '\n✗ %s\n' "$*" >&2; exit 1; }

need_curl() { command -v curl >/dev/null || fail "缺少 curl：apt-get install -y curl"; }

fetch() {
  local name="$1" sub="$2" min_bytes="$3" url="$4"
  local dir="${ROOT}/${sub}"
  local target="${dir}/${name}"
  mkdir -p "${dir}"

  if [[ -f "${target}" ]]; then
    local have
    have=$(stat -c%s "${target}" 2>/dev/null || echo 0)
    if [[ "${have}" -ge "${min_bytes}" ]]; then
      log "跳过（已存在 ${have} B）: ${sub}/${name}"
      return 0
    fi
    log "续传: ${sub}/${name} 当前 ${have} B（小于预期，继续）"
  fi

  log "下载 ${sub}/${name}（约 $((min_bytes/1000000000)) GB）"
  # -C - 续传；--retry-all-errors 容忍 5xx/断连；限速保护：低于 20 KB/s 持续 90s 就重连
  curl -L --fail --retry 8 --retry-delay 5 --retry-all-errors -C - \
       --connect-timeout 20 --speed-limit 20480 --speed-time 90 \
       -o "${target}" "${url}" || fail "下载失败: ${name}（可重跑本脚本续传）"

  local size
  size=$(stat -c%s "${target}")
  [[ "${size}" -ge "${min_bytes}" ]] || fail "文件偏小（${size} < ${min_bytes}）: ${target}，重跑续传"
  log "完成 ${sub}/${name}  ${size} B"
}

fetch_tela() {
  local archive="/tmp/${TELA_ASSET}"
  if [[ -x "${TELA_HOME}/bin/tela" ]]; then
    log "tela 已存在: $("${TELA_HOME}/bin/tela" --version 2>/dev/null || echo '版本读取失败')"
    return 0
  fi
  log "下载 tela ${TELA_VERSION}（约 629 MB）"
  curl -L --fail --retry 8 --retry-delay 5 --retry-all-errors -C - \
       --connect-timeout 20 --speed-limit 20480 --speed-time 90 \
       -o "${archive}" \
       "https://github.com/sfumato-ai/tela/releases/download/${TELA_VERSION}/${TELA_ASSET}" \
       || fail "tela 下载失败（国内可试 hf-mirror 或自建代理）"

  mkdir -p "${TELA_HOME}"
  tar -xzf "${archive}" -C "${TELA_HOME}" || fail "解压失败: ${archive}"
  [[ -x "${TELA_HOME}/bin/tela" ]] || fail "解压后没有 bin/tela，检查包结构（可能把顶层目录一起解了）"
  chmod +x "${TELA_HOME}/bin/tela"
  log "tela 就位: $("${TELA_HOME}/bin/tela" --version)"
}

write_preset() {
  # spark=on 只能写在这里：v0.5.20 的 render 子命令没有 --spark 开关，
  # CLI 传不进去会退回 dense 注意力（日志显示 attention dense）。
  local dir="${TELA_HOME}/presets"
  local file="${dir}/onedrama.txt"
  mkdir -p "${dir}"
  if [[ -f "${file}" ]]; then
    log "preset 已存在，保留: ${file}"
    return 0
  fi
  cat > "${file}" <<'PRESET'
# ONEDRAMA 专用 preset：首帧生视频（FL2VA + 8 步 turbo）
checkpoint=minimax_h3_fl2va_pruned_int8_convrot.safetensors
lora=minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors:1.0:fold
knots=1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0
spark=on
PRESET
  log "已写 preset: ${file}"
}

check_all() {
  local bad=0
  for entry in "${ASSETS[@]}"; do
    IFS='|' read -r name sub min_bytes _url <<< "${entry}"
    local f="${ROOT}/${sub}/${name}"
    if [[ ! -f "${f}" ]]; then
      printf '  ✗ 缺失 %s/%s\n' "${sub}" "${name}"; bad=$((bad+1)); continue
    fi
    local size
    size=$(stat -c%s "${f}")
    if [[ "${size}" -ge "${min_bytes}" ]]; then
      printf '  ✅ %6.2f GB  %s/%s\n' "$(echo "scale=2; ${size}/1000000000" | bc 2>/dev/null || echo "${size}")" "${sub}" "${name}"
    else
      printf '  ✗ 偏小 %s B  %s/%s\n' "${size}" "${sub}" "${name}"; bad=$((bad+1))
    fi
  done
  [[ -x "${TELA_HOME}/bin/tela" ]] && printf '  ✅ tela 二进制\n' || { printf '  ✗ 缺 tela 二进制\n'; bad=$((bad+1)); }
  [[ -f "${TELA_HOME}/presets/onedrama.txt" ]] && printf '  ✅ preset\n' || { printf '  ✗ 缺 preset\n'; bad=$((bad+1)); }
  return "${bad}"
}

need_curl
case "${ONLY}" in
  check) check_all; exit $? ;;
  tela) fetch_tela; write_preset ;;
  models)
    for entry in "${ASSETS[@]}"; do
      IFS='|' read -r name sub min_bytes url <<< "${entry}"
      fetch "${name}" "${sub}" "${min_bytes}" "${url}"
    done
    ;;
  all)
    fetch_tela
    write_preset
    for entry in "${ASSETS[@]}"; do
      IFS='|' read -r name sub min_bytes url <<< "${entry}"
      fetch "${name}" "${sub}" "${min_bytes}" "${url}"
    done
    ;;
  *) fail "未知 --only 取值: ${ONLY}（可选 all/tela/models/check）" ;;
esac

log "全部完成。下一步："
cat <<'NEXT'
  1) 导出环境变量（见 deploy/onedrama.env.example）
  2) python scripts/preflight.py --work /data/onedrama/work
  3) python launcher.py --port 8765 --no-browser --host 0.0.0.0
NEXT
