#!/usr/bin/env bash
# 把网盘下载下来的分片还原成原始权重，并校验完整性。
#
# 为什么会有分片：bdpan 客户端的上传没有续传，且内部单次请求约 30 分钟超时。
# 实测上行 4 MB/s 时，30 分钟只能传约 7.2 GB —— 14.73 GB 与 20.97 GB 这两个
# 文件必须切片，否则传到一半超时就是从头再来。
#
# 用法（在镜像里，先把网盘上的文件下到本地某个目录）：
#   bash install_from_netdisk.sh --src /data/incoming --root /data/tela/models
#   bash install_from_netdisk.sh --src /data/incoming --check     # 只校验，不落位
#
# 目录约定（网盘 /我的应用数据/bdpan/onedrama_deploy/ 下的结构）：
#   diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors
#   text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors
#   （若某文件是 .part01..NN 分片形态，脚本会自动按片号拼接）
#   vae/minimax_h3_video_vae_int8_convrot.safetensors
#   vae/minimax_h3_audio_vae_fp32.safetensors
#   loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors
#   tela/tela-linux-x86_64-cu128.tar.gz
#   SHA256SUMS.txt（所有文件与分片的校验和）

set -euo pipefail

SRC=""
ROOT="/data/tela/models"
TELA_HOME="/opt/tela"
CHECK_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --src) SRC="$2"; shift 2 ;;
    --root) ROOT="$2"; shift 2 ;;
    --tela-home) TELA_HOME="$2"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done
[[ -n "${SRC}" ]] || { echo "必须给 --src（网盘下载目录）"; exit 2; }
[[ -d "${SRC}" ]] || { echo "目录不存在: ${SRC}"; exit 2; }

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# 校验和文件：优先用网盘根部的 SHA256SUMS.txt
SUMS="${SRC}/SHA256SUMS.txt"
if [[ -f "${SUMS}" ]]; then
  log "使用校验清单 ${SUMS}"
  if sha256sum -c "${SUMS}" --ignore-missing --quiet 2>/dev/null; then
    log "校验通过（SHA256 全部匹配）"
  else
    log "⚠ 校验未全部通过，下面列出失败项："
    sha256sum -c "${SUMS}" --ignore-missing 2>/dev/null | grep -v ': OK$' || true
    [[ "${CHECK_ONLY}" -eq 1 ]] && exit 1
  fi
else
  log "⚠ 没有 SHA256SUMS.txt，只能按大小粗校验"
fi

# 落位单个权重：**有分片就拼、没分片就直拷**。
#
# 为什么两种都支持：交付形态会变（这次是整文件直传，上次试过 3.8 GB 分片）。
# 脚本写死其中一种，换形态就得改脚本 —— 而改脚本的人往往已经忘了当时的假设。
place_file() {
  local dir="$1" name="$2"
  local target="${ROOT}/${dir}/${name}"
  if [[ -f "${target}" ]]; then
    log "已存在，跳过: ${dir}/${name}"
    return 0
  fi
  mkdir -p "${ROOT}/${dir}"

  local parts
  parts=$(find "${SRC}/${dir}" -maxdepth 1 -name "${name}.part*" 2>/dev/null | sort | wc -l)
  if [[ "${parts}" -gt 0 ]]; then
    log "拼接 ${dir}/${name}（${parts} 片）"
    # 按片号排序后拼接：part01/part02… 顺序错一位 = 权重全乱
    cat $(find "${SRC}/${dir}" -maxdepth 1 -name "${name}.part*" | sort) > "${target}"
  else
    local src="${SRC}/${dir}/${name}"
    [[ -f "${src}" ]] || { log "⚠ 未提供 ${dir}/${name}，跳过"; return 0; }
    log "拷贝 ${dir}/${name}（$(stat -c%s "${src}") B）"
    cp -f "${src}" "${target}"
  fi
  log "落位完成 ${dir}/${name}  $(stat -c%s "${target}") B"
}

place_models() {
  place_file diffusion_models minimax_h3_fl2va_pruned_int8_convrot.safetensors
  place_file text_encoders qwen3vl_32b_minimax_h3_int4.safetensors
  place_file vae minimax_h3_video_vae_int8_convrot.safetensors
  place_file vae minimax_h3_audio_vae_fp32.safetensors
  place_file loras minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors
}

place_tela() {
  local archive="${SRC}/tela/tela-linux-x86_64-cu128.tar.gz"
  [[ -f "${archive}" ]] || { log "未提供 tela 包，跳过（可另行下载）"; return 0; }
  log "解压 tela 到 ${TELA_HOME}"
  mkdir -p "${TELA_HOME}"
  tar -xzf "${archive}" -C "${TELA_HOME}"
  [[ -x "${TELA_HOME}/bin/tela" ]] || { echo "解压后没有 bin/tela，检查包结构"; return 1; }
  chmod +x "${TELA_HOME}/bin/tela"
  log "tela 就位: $("${TELA_HOME}/bin/tela" --version 2>&1 | head -1)"
}

write_preset() {
  local dir="${TELA_HOME}/presets" file="${TELA_HOME}/presets/onedrama.txt"
  mkdir -p "${dir}"
  if [[ -f "${file}" ]]; then log "preset 已存在，保留"; return 0; fi
  cat > "${file}" <<'PRESET'
checkpoint=minimax_h3_fl2va_pruned_int8_convrot.safetensors
lora=minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors:1.0:fold
knots=1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0
spark=on
PRESET
  log "已写 preset: ${file}"
}

final_check() {
  local bad=0
  declare -A MIN=(
    ["diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"]=20900000000
    ["text_encoders/qwen3vl_32b_minimax_h3_int4.safetensors"]=14700000000
    ["vae/minimax_h3_video_vae_int8_convrot.safetensors"]=2800000000
    ["vae/minimax_h3_audio_vae_fp32.safetensors"]=600000000
    ["loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"]=1900000000
  )
  for rel in "${!MIN[@]}"; do
    local f="${ROOT}/${rel}"
    if [[ ! -f "${f}" ]]; then printf '  ✗ 缺失 %s\n' "${rel}"; bad=$((bad+1)); continue; fi
    local size; size=$(stat -c%s "${f}")
    if [[ "${size}" -ge "${MIN[$rel]}" ]]; then
      printf '  ✅ %6.2f GB  %s\n' "$(awk "BEGIN{printf \"%.2f\", ${size}/1e9}")" "${rel}"
    else
      printf '  ✗ 偏小 %s B（应 ≥ %s） %s\n' "${size}" "${MIN[$rel]}" "${rel}"; bad=$((bad+1))
    fi
  done
  [[ -x "${TELA_HOME}/bin/tela" ]] && printf '  ✅ tela\n' || { printf '  ✗ 缺 tela\n'; bad=$((bad+1)); }
  return "${bad}"
}

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  final_check
  exit $?
fi

place_models
place_tela
write_preset
log "落位完成，逐项复核："
final_check
