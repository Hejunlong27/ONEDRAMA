#!/usr/bin/env bash
# 把同一组图横向拼成对比图，便于一次看完（省去反复单张查看）
set -e
OUT="C:/idx-img/style_test/sheets"
mkdir -p "$OUT"

stack() {
  local name="$1"; shift
  local args=(); local n=0
  for f in "$@"; do
    [ -f "$f" ] || continue
    args+=(-i "$f"); n=$((n+1))
  done
  [ "$n" -eq 0 ] && { echo "skip $name"; return; }
  local filter=""
  for i in $(seq 0 $((n-1))); do filter+="[$i:v]scale=560:-1,pad=570:ih+8:5:4:color=white[v$i];"; done
  for i in $(seq 0 $((n-1))); do filter+="[v$i]"; done
  filter+="hstack=inputs=$n[out]"
  ffmpeg -v error -y "${args[@]}" -filter_complex "$filter" -map "[out]" "$OUT/$name.png"
  echo "  ✅ $OUT/$name.png  (${n} 张)"
}

D=/c/idx-img/style_test
stack B_style_matrix \
  "$D/A_base/char_base_00.png" \
  "$D/B_anime/style_anime_00.png" \
  "$D/B_watercolor/style_watercolor_00.png" \
  "$D/B_cyberpunk/style_cyberpunk_00.png" \
  "$D/B_inkwash/style_inkwash_00.png"

stack C_chain_drift \
  "$D/A_base/char_base_00.png" \
  "$D/C_gen1/chain_gen1_00.png" \
  "$D/C_gen2/chain_gen2_00.png" \
  "$D/C_gen3/chain_gen3_00.png"

stack D_scene_matrix \
  "$D/D_base/scene_base_00.png" \
  "$D/D_anime/scene_anime_00.png" \
  "$D/D_watercolor/scene_watercolor_00.png"
