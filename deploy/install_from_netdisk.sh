#!/usr/bin/env bash
# 把网盘下载下来的权重落位到 tela 的模型目录，并生成可用的 preset。
#
# 用法（在镜像里，先把网盘上的 onedrama_deploy 下到本地某个目录）：
#   bash install_from_netdisk.sh --src /data/incoming --root /data/tela/models
#   bash install_from_netdisk.sh --src /data/incoming --check     # 只校验，不落位
#
# ## 为什么是「扫描式」而不是固定清单
#
# 早期版本按固定文件名落位（写死 pruned int8 + int4 编码器）。换一个量化档、
# 换一个 pruned/非 pruned 变体，脚本就变成「未提供，跳过」——**跳过不报错**，
# 镜像起来才发现缺权重，而那时错误信息是 tela 的 "model not found"，
# 根本看不出是安装脚本跳过的。
#
# 现在改成：目录里有什么就落什么，preset 按**实际落位的文件名**生成。
# 换模型不用改脚本。
#
# ## 目录约定（网盘 /我的应用数据/bdpan/onedrama_deploy/ 下）
#   diffusion_models/*.safetensors      DiT / 底模（fl2va / ref2va / pruned 都行）
#   text_encoders/*.safetensors         文本编码器（int8 / int4 二选一或都放）
#   vae/*.safetensors                   视频 VAE + 音频 VAE
#   loras/*.safetensors                 turbo lora（可选）
#   tela/tela-linux-x86_64-cu128.tar.gz tela 二进制包
#   若某文件是 name.part01..NN 形态，按片号拼接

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
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done
[[ -n "${SRC}" ]] || { echo "必须给 --src（网盘下载目录）"; exit 2; }
[[ -d "${SRC}" ]] || { echo "目录不存在: ${SRC}"; exit 2; }

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# ---------------------------------------------------------------- 校验

if [[ -f "${SRC}/SHA256SUMS.txt" ]]; then
  log "使用校验清单 ${SRC}/SHA256SUMS.txt"
  # --ignore-missing：只放一档编码器时，清单里另一档的行会 missing，属预期
  if sha256sum -c "${SRC}/SHA256SUMS.txt" --ignore-missing --quiet 2>/dev/null; then
    log "校验通过（清单内已存在的文件全部匹配）"
  else
    log "⚠ 校验未全部通过："
    sha256sum -c "${SRC}/SHA256SUMS.txt" --ignore-missing 2>/dev/null | grep -v ': OK$' || true
    [[ "${CHECK_ONLY}" -eq 1 ]] && exit 1
  fi
else
  log "⚠ 没有 SHA256SUMS.txt，只能按大小粗校验"
fi

# ---------------------------------------------------------------- 落位

# 落位一个 base 名（可能是整文件，也可能是 name.partNN 分片组）
place_one() {
  local subdir="$1" base="$2"
  local target="${ROOT}/${subdir}/${base}"
  if [[ -f "${target}" ]]; then
    log "已存在，跳过: ${subdir}/${base}"
    return 0
  fi
  mkdir -p "${ROOT}/${subdir}"

  local parts
  parts=$(find "${SRC}/${subdir}" -maxdepth 1 -name "${base}.part*" 2>/dev/null | sort | wc -l || true)
  if [[ "${parts}" -gt 0 ]]; then
    log "拼接 ${subdir}/${base}（${parts} 片）"
    # 按片号排序后逐片追加。不用 `xargs cat`：Git Bash 下 xargs 传 Windows
    # 路径会拼出 0 字节文件（实测），而 0 字节的权重不会报错，只会在几小时后
    # 表现为「模型加载失败」—— 这类静默错误必须在脚本层消灭。
    : > "${target}"
    while IFS= read -r part; do
      cat "${part}" >> "${target}"
    done < <(find "${SRC}/${subdir}" -maxdepth 1 -name "${base}.part*" | sort)
  else
    local src="${SRC}/${subdir}/${base}"
    [[ -f "${src}" ]] || { log "⚠ 未找到源文件 ${subdir}/${base}"; return 0; }
    log "拷贝 ${subdir}/${base}（$(stat -c%s "${src}") B）"
    cp -f "${src}" "${target}"
  fi
  log "落位完成 ${subdir}/${base}  $(stat -c%s "${target}") B"
}

# 扫描一个子目录，把里面所有 .safetensors（含分片组）逐个落位
place_dir() {
  local subdir="$1"
  [[ -d "${SRC}/${subdir}" ]] || { log "源目录没有 ${subdir}/，跳过"; return 0; }
  local found=0
  local seen=" "
  while IFS= read -r f; do
    [[ -n "${f}" ]] || continue
    local base
    base=$(basename "${f}")
    base=${base%.part*}
    # 同一 base 会从「整文件」和「分片」两条路径各命中一次，去重避免重复拷贝
    case "${seen}" in *" ${base} "*) continue ;; esac
    seen="${seen}${base} "
    place_one "${subdir}" "${base}"
    found=$((found+1))
  done < <(find "${SRC}/${subdir}" -maxdepth 1 -type f \
             \( -name '*.safetensors' -o -name '*.safetensors.part*' \) 2>/dev/null | sort -u || true)
  [[ "${found}" -gt 0 ]] || log "⚠ ${subdir}/ 里没有 .safetensors"
}

# ---------------------------------------------------------------- preset

# 生成 preset。**按实际落位的文件名**，不写任何固定名。
#
# 三个关键点：
#   1. checkpoint 必须与实际文件同名，否则 tela 报 model not found
#   2. knots 只在有 8-step turbo lora 时才写 —— knots 是蒸馏的 sigma 阶梯，
#      没有配套 lora 却用 9 个 knot，等于用 8 步去跑一个没蒸馏的模型，画面会崩
#   3. spark=on 只能写在这里，v0.5.20 的 CLI 没有 --spark 开关
write_preset() {
  local dir="${TELA_HOME}/presets"
  local file="${dir}/onedrama.txt"
  mkdir -p "${dir}"

  local ckpt
  ckpt=$(find "${ROOT}/diffusion_models" -maxdepth 1 -name '*.safetensors' -printf '%f\n' 2>/dev/null | sort | head -1 || true)
  if [[ -z "${ckpt}" ]]; then
    log "✗ ${ROOT}/diffusion_models 下没有 .safetensors，无法生成 preset"
    return 1
  fi
  local count
  count=$(find "${ROOT}/diffusion_models" -maxdepth 1 -name '*.safetensors' 2>/dev/null | wc -l || true)
  if [[ "${count}" -gt 1 ]]; then
    log "⚠ diffusion_models 下有 ${count} 个底模，preset 用 ${ckpt}，其余不会被加载"
  fi

  # turbo lora：名字里带 turbo 的才当成蒸馏 lora，避免把 refmod/dial 混进来
  local lora
  lora=$(find "${ROOT}/loras" -maxdepth 1 -name '*turbo*.safetensors' -printf '%f\n' 2>/dev/null | sort | head -1 || true)

  {
    echo "# 由 install_from_netdisk.sh 生成于 $(date -Iseconds)"
    echo "# checkpoint 取自实际落位的文件名，换底模请重跑本脚本或手工改这一行"
    echo "checkpoint=${ckpt}"
    if [[ -n "${lora}" ]]; then
      echo "lora=${lora}:1.0:fold"
      echo "knots=1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0"
      echo "# 上面两行是 8 步蒸馏套餐（LightX2V sigma 阶梯 + 配套 lora），必须成对出现"
    else
      echo "# 没找到 turbo lora：不写 lora / knots，tela 会按 --steps 自行生成阶梯"
    fi
    echo "spark=on"
  } > "${file}"

  log "已生成 preset ${file}"
  sed -n '1,12p' "${file}" | sed 's/^/    /'
}

place_tela() {
  local archive="${SRC}/tela/tela-linux-x86_64-cu128.tar.gz"
  [[ -f "${archive}" ]] || { log "未提供 tela 包，跳过（可另行下载）"; return 0; }
  log "解压 tela 到 ${TELA_HOME}"
  mkdir -p "${TELA_HOME}"
  # 先 cd 到包所在目录再用相对名：Git Bash / MSYS 下 tar 会把 `D:/x.tar.gz`
  # 里的 `D:` 当成远程主机（报 "Cannot connect to D: resolve failed"），
  # Linux 上虽然没这问题，但用相对路径两个平台都对，不必加重试逻辑。
  ( cd "$(dirname "${archive}")" && tar -xzf "$(basename "${archive}")" -C "${TELA_HOME}" )
  # 判存在性而不是可执行位：Windows 文件系统不保留 tar 里的权限位，
  # 这里的 `-x` 之前会把脚本在 Windows 上直接判死（Linux 上反而正常）。
  [[ -f "${TELA_HOME}/bin/tela" ]] || { echo "解压后没有 bin/tela，检查包结构"; return 1; }
  chmod +x "${TELA_HOME}/bin/tela" 2>/dev/null || true
  log "tela 就位: $("${TELA_HOME}/bin/tela" --version 2>&1 | head -1)"
}

# ---------------------------------------------------------------- 复核

final_check() {
  local bad=0

  # 按「角色」判定，不按文件名。名字随量化档/变体而变，角色不变。
  local dit te vv ae lora_n
  dit=$(find "${ROOT}/diffusion_models" -maxdepth 1 -name '*.safetensors' 2>/dev/null | wc -l || true)
  te=$(find "${ROOT}/text_encoders" -maxdepth 1 -name '*.safetensors' 2>/dev/null | wc -l || true)
  vv=$(find "${ROOT}/vae" -maxdepth 1 -name '*video*vae*.safetensors' 2>/dev/null | wc -l || true)
  ae=$(find "${ROOT}/vae" -maxdepth 1 -name '*audio*vae*.safetensors' 2>/dev/null | wc -l || true)
  lora_n=$(find "${ROOT}/loras" -maxdepth 1 -name '*.safetensors' 2>/dev/null | wc -l || true)

  check_role() {
    local n="$1" label="$2" need="$3"
    if [[ "${n}" -ge "${need}" ]]; then printf '  ✅ %-22s %s 个\n' "${label}" "${n}"
    else printf '  ✗ %-22s %s 个（需要 ≥%s）\n' "${label}" "${n}" "${need}"; return 1; fi
  }

  check_role "${dit}" "底模 DiT" 1 || bad=$((bad+1))
  check_role "${te}" "文本编码器" 1 || bad=$((bad+1))
  check_role "${vv}" "视频 VAE" 1 || bad=$((bad+1))
  check_role "${ae}" "音频 VAE" 1 || bad=$((bad+1))
  # lora 不是必需的：没有它只是步数变多，不该判定失败
  printf '  %s %-22s %s 个（可选）\n' "$([[ "${lora_n}" -ge 1 ]] && echo '✅' || echo '－')" "turbo lora" "${lora_n}"

  # 逐文件列大小，便于和网盘/本地对账
  echo "  --- 实际文件 ---"
  find "${ROOT}" -maxdepth 2 -name '*.safetensors' -printf '%s\t%p\n' 2>/dev/null \
    | sort -k2 | awk -F'\t' '{printf "      %7.2f GB  %s\n", $1/1e9, $2}'

  # 编码器档位提示：两份共存时 auto 会挑 int4，用 int8 必须显式指定
  if [[ "${te}" -gt 1 ]]; then
    printf '  ⚠ 有 %s 个文本编码器：tela 的 text=auto 会挑 int4/w4a8 而非 int8。\n' "${te}"
    printf '    要用 int8 必须设 TELA_QUANT_TEXT=int8（否则你以为在跑 int8、实际在跑 int4）。\n'
  fi

  local binsize
  binsize=$(stat -c%s "${TELA_HOME}/bin/tela" 2>/dev/null || echo 0)
  # 大小阈值 1 MB：真 tela 是 100 MB 量级，用阈值能挡住「解压出空壳」的情况
  if [[ "${binsize}" -gt 1000000 ]]; then
    printf '  ✅ %-22s %s MB\n' "tela 二进制" "$((binsize/1000000))"
  else
    printf '  ✗ %-22s 只有 %s B\n' "tela 二进制" "${binsize}"; bad=$((bad+1))
  fi
  [[ -f "${TELA_HOME}/presets/onedrama.txt" ]] && printf '  ✅ %-22s\n' "preset onedrama" || { printf '  ✗ 缺 preset\n'; bad=$((bad+1)); }

  return "${bad}"
}

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  final_check
  exit $?
fi

place_dir diffusion_models
place_dir text_encoders
place_dir vae
place_dir loras
place_tela
write_preset
log "落位完成，逐项复核："
final_check
