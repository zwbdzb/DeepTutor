#!/usr/bin/env bash
# 制作标准「拖拽安装」布局的 ThinkBuddy DMG：
#   挂载卷里 = ThinkBuddy.app + 指向 /Applications 的符号链接，
#   用户双击 dmg 后直接把 app 拖进 Applications 即完成安装。
#
# 命名与 Windows 对齐：ThinkBuddy-mac-<arch>-dt<版本>.dmg
#   注：dmg 文件名不变，仅内部的 .app 改叫 ThinkBuddy.app，
#   app 名与 Windows 桌面快捷方式一致显示为 ThinkBuddy。
# 版本来自 inject_version 写入 desktop/__init__.py 的 __version__（<引擎版本>.<MMDDHHmm>），
# 本脚本不再自行计算时间戳，保证 plist / 文件名 / 清单三处一致。
#
# Usage:
#   bash tools/make_dmg.sh [app_path] [output_dmg]
#   默认: dist/ThinkBuddy.app -> dist/ThinkBuddy-mac-<arch>-dt<ver>.dmg
#
# 抗抖动（2026-12-21，run #183 macos-15-intel Create DMG exit 16）：
#   GitHub macOS runner 上 Spotlight(mds)/XProtect 会短暂占用新挂载的镜像卷，
#   hdiutil 偶发以 “Resource busy” 失败并返回退出码 16（同一 commit 重跑即成功）。
#   本脚本所有 hdiutil 调用都走 hdiutil_retry / hdiutil_attach_retry /
#   hdiutil_detach_retry：只对「资源临时占用」类错误做退避重试（默认 4 次，
#   2s/4s/6s），非该类错误立刻失败、不掩盖真实问题；显式挂载流程最终仍失败时，
#   回退到单步 `hdiutil create -srcfolder` 兜底重建（只碰一次 hdiutil）。
set -euo pipefail

cd "$(dirname "$0")/.."
APP="${1:-dist/ThinkBuddy.app}"
ARCH=$(uname -m)

# 壳版本（inject_version 已注入 desktop/__init__.py；格式 <引擎版本>.<MMDDHHmm>）
SHELL_VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' desktop/__init__.py | head -1)
if printf '%s' "$SHELL_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]{8}$'; then
  APP_VERSION="$SHELL_VERSION"
else
  echo "ERROR: desktop/__init__.py __version__=$SHELL_VERSION 不符合四段/末段8位；请先 inject_version" >&2
  exit 1
fi
DEFAULT_OUT="dist/ThinkBuddyDesktop-mac-${ARCH}-dt${APP_VERSION}.dmg"

OUT="${2:-$DEFAULT_OUT}"

[ -d "$APP" ] || { echo "app 不存在: $APP" >&2; exit 1; }
[ -e "$OUT" ] && rm -f "$OUT"

STAGING="$(mktemp -d "${TMPDIR:-/tmp}/thinkbuddy-dmg.XXXXXX")"
trap 'rm -rf "$STAGING"' EXIT

cp -R "$APP" "$STAGING/"
ln -s /Applications "$STAGING/Applications"

# 用「显式挂载 + 拷贝 + 卸载」替代 hdiutil -srcfolder：
STAGING_DMG="$(mktemp "${TMPDIR:-/tmp}/thinkbuddy-dmg-src.XXXXXX").dmg"
trap 'rm -f "$STAGING_DMG"; rm -rf "$STAGING"' EXIT

# ---------------------------------------------------------------------------
# hdiutil 抗抖动封装
# ---------------------------------------------------------------------------
HDIUTIL_MAX_ATTEMPTS="${HDIUTIL_MAX_ATTEMPTS:-4}"
HDIUTIL_BACKOFF_BASE="${HDIUTIL_BACKOFF_BASE:-2}"

# 仅这些错误视为「临时资源占用」可重试；其余一律快速失败
_hdiutil_retryable() {
  printf '%s' "$1" | grep -Eqi \
    -e 'resource busy' \
    -e 'device busy' \
    -e 'ebusy' \
    -e 'diskarbitration' \
    -e 'drive not detached' \
    -e 'could not unmount' \
    -e 'unable to detach' \
    -e 'another process' \
    -e 'resource temporarily unavailable'
}

# 通用重试：hdiutil_retry <label> <cmd...>
# 成功时把命令 stdout 原样输出（保持 create 的 created: 行等），失败时把
# 输出打到 stderr 并返回原退出码。
hdiutil_retry() {
  local label="$1"; shift
  local attempt=1 rc=0 out wait_s
  while :; do
    if out="$("$@" 2>&1)"; then
      printf '%s\n' "$out"
      return 0
    else
      rc=$?
    fi
    if [ "$attempt" -ge "$HDIUTIL_MAX_ATTEMPTS" ] || ! _hdiutil_retryable "$out"; then
      printf '%s\n' "$out" >&2
      echo "ERROR: hdiutil ${label} 失败（第 ${attempt} 次尝试，exit=${rc}）" >&2
      return "$rc"
    fi
    wait_s=$(( HDIUTIL_BACKOFF_BASE * attempt ))
    echo "WARN: hdiutil ${label} 第 ${attempt} 次尝试失败（exit=${rc}，资源临时占用），${wait_s}s 后重试: $(printf '%s' "$out" | tail -n 1)" >&2
    sleep "${wait_s}"
    attempt=$(( attempt + 1 ))
  done
}

# 清理残留的 /Volumes/ThinkBuddy 挂载（上次抖动留下的半挂载会顶名/占卷）
_detach_existing_volume() {
  local vol="/Volumes/ThinkBuddy"
  if mount | grep -Fq " on ${vol} "; then
    echo "WARN: 发现残留挂载 ${vol}，先强制卸载" >&2
    hdiutil detach "$vol" -force -quiet 2>/dev/null || true
    sleep 1
  elif [ -d "$vol" ]; then
    rmdir "$vol" 2>/dev/null || true
  fi
}

# attach 专用重试：每次重试前先清残留挂载；成功时原样输出 attach 表（供解析挂载点）
hdiutil_attach_retry() {
  local dmg="$1" attempt=1 rc=0 out wait_s
  while :; do
    _detach_existing_volume
    if out="$(hdiutil attach "$dmg" -nobrowse -readwrite -noautoopen 2>&1)"; then
      printf '%s\n' "$out"
      return 0
    else
      rc=$?
    fi
    if [ "$attempt" -ge "$HDIUTIL_MAX_ATTEMPTS" ] || ! _hdiutil_retryable "$out"; then
      printf '%s\n' "$out" >&2
      echo "ERROR: hdiutil attach 失败（第 ${attempt} 次尝试，exit=${rc}）" >&2
      return "$rc"
    fi
    wait_s=$(( HDIUTIL_BACKOFF_BASE * attempt ))
    echo "WARN: hdiutil attach 第 ${attempt} 次尝试失败（exit=${rc}，资源临时占用），${wait_s}s 后重试: $(printf '%s' "$out" | tail -n 1)" >&2
    sleep "${wait_s}"
    attempt=$(( attempt + 1 ))
  done
}

# detach 专用重试：常规卸载退避重试 3 次，仍不行再 -force
hdiutil_detach_retry() {
  local mp="$1" attempt=1 wait_s
  while [ "$attempt" -le 3 ]; do
    if hdiutil detach "$mp" -quiet 2>/dev/null; then
      return 0
    fi
    wait_s=$(( HDIUTIL_BACKOFF_BASE * attempt ))
    echo "WARN: hdiutil detach ${mp} 第 ${attempt} 次失败，${wait_s}s 后重试" >&2
    sleep "${wait_s}"
    attempt=$(( attempt + 1 ))
  done
  echo "WARN: hdiutil detach ${mp} 常规卸载多次失败，尝试 -force" >&2
  hdiutil detach "$mp" -force -quiet 2>/dev/null || true
}

# ---- 挂载点全局状态 + 统一 EXIT 清理 ----
MOUNT_POINT=""

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "${MOUNT_POINT:-}" ] && [ -d "${MOUNT_POINT:-}" ]; then
    hdiutil_detach_retry "$MOUNT_POINT" >/dev/null 2>&1 || true
  fi
  rm -f "$STAGING_DMG" 2>/dev/null || true
  rm -rf "$STAGING" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

# ---- 主流程：显式挂载 + 拷贝 + 卸载 ----
build_dmg_via_mount() {
  local size_kb attach_out

  # 1) 创建空镜像（默认即 UDRW 读写格式，最终转 UDZO 压缩）
  #    -fs HFS+ 创建文件系统卷，-size 预留空间避免拷贝中途写满。
  #    注意：-format 只允许与 -srcfolder/-srcdevice（或 convert）搭配；
  #    用 -size 创建空镜像时带上 -format，hdiutil 会直接报
  #    “-format requires -srcfolder or -srcdevice”（macOS 15 / ARM runner 上必现）。
  size_kb=$(du -sk "$STAGING" | awk '{print $1}') || return 1
  # HFS+ 实际占用远大于 du 的源大小：卷头/日志/Catalog 树 + 每个文件按 4KB
  # 分配块取整（Frameworks/python3.12 有数万小文件，开销可观）+ 资源叉/xattr。
  # 10% 余量在大包（runtime.zip + python3.12 框架）上实测 ENOSPC（arm CI 实证，
  # 2026-10-27）。按 2 倍 + 512MiB 预留，宁可大不可小——最终转 UDZO 压缩，
  # 产物体积不受中间镜像大小影响。
  size_kb=$(( size_kb * 2 + 524288 ))
  rm -f "$STAGING_DMG"
  hdiutil_retry "create" hdiutil create -volname "ThinkBuddy" -fs HFS+ \
    -size "${size_kb}k" -ov "$STAGING_DMG" || return 1

  # 2) 挂载空镜像（-nobrowse 让卷不在 Finder 显示；刻意不传 -noidme：
  #    hdiutil 的 IDME 选项已废弃——arm 的 macos-15 上只是警告后继续，
  #    x86 的 macos-15-intel 上直接报 “WARNING: ignoring IDME options”
  #    并以退出码 16 失败，CI 实测 2026-10-27）
  attach_out="$(hdiutil_attach_retry "$STAGING_DMG")" || return 1
  MOUNT_POINT="$(printf '%s\n' "$attach_out" \
    | awk -F'\t' '/\/Volumes\//{print $NF; exit}')"
  if [ -z "$MOUNT_POINT" ] || [ ! -d "$MOUNT_POINT" ]; then
    if [ -d "/Volumes/ThinkBuddy" ]; then
      MOUNT_POINT="/Volumes/ThinkBuddy"
    else
      echo "ERROR: hdiutil attach 成功但未解析到挂载点" >&2
      return 1
    fi
  fi

  # 3) 拷贝内容到挂载卷（源目录此时不被任何镜像进程锁定）
  ditto "$STAGING/" "$MOUNT_POINT/" || return 1

  # 4) 卸载，镜像落盘（每重试一次都退避；最终 -force）
  hdiutil_detach_retry "$MOUNT_POINT" || return 1
  MOUNT_POINT=""

  # 5) 转为最终压缩 DMG（UDZO）。
  #    hdiutil convert 会自动给输出名补 .dmg 后缀；这里用不带 .dmg 的目标基名，
  #    转换产物即 $OUT（脚本开头已 rm 掉旧 $OUT，避免 convert 因目标存在而拒绝覆盖）。
  rm -f "$OUT"
  hdiutil_retry "convert" hdiutil convert "$STAGING_DMG" -ov -format UDZO -o "${OUT%.dmg}" || return 1
  return 0
}

# ---- 兜底：单步 srcfolder 重建（只调用一次 hdiutil，抖动窗口最小） ----
build_dmg_via_srcfolder() {
  _detach_existing_volume
  rm -f "$OUT"
  hdiutil_retry "create(srcfolder)" hdiutil create \
    -volname "ThinkBuddy" -srcfolder "$STAGING" \
    -fs HFS+ -format UDZO -ov "$OUT" || return 1
  return 0
}

if ! build_dmg_via_mount; then
  echo "WARN: 显式挂载流程失败，回退到单步 srcfolder 方式重建 DMG" >&2
  if [ -n "${MOUNT_POINT:-}" ] && [ -d "${MOUNT_POINT:-}" ]; then
    hdiutil_detach_retry "$MOUNT_POINT" || true
    MOUNT_POINT=""
  fi
  rm -f "$STAGING_DMG" 2>/dev/null || true
  build_dmg_via_srcfolder
fi

[ -s "$OUT" ] || { echo "ERROR: 未生成 $OUT" >&2; exit 1; }

# ---- 生成 mac 更新清单 latest-mac-<arch>.json（与 Windows 的 latest.json 同契约）----
# 上传到更新源目录（UPDATE_BASE）后，mac 客户端经统一 latest.json 的
# mac.<arch> 子对象（CI release job 汇总）或本片段直接消费。
UPDATE_BASE="${UPDATE_BASE:-https://thinkbuddy.hanyoai.com/update}"
MIN_VERSION="${MIN_VERSION:-0.1.0}"
DMG_NAME=$(basename "$OUT")
SHA256=$(shasum -a 256 "$OUT" | awk '{print $1}')
SIZE=$(stat -f%z "$OUT")
PUBLISHED=$(TZ=Asia/Shanghai date +%Y-%m-%dT%H:%M:%S+08:00)

cat > "dist/latest-mac-${ARCH}.json" <<EOF
{
  "app": "ThinkBuddy",
  "platform": "darwin",
  "arch": "${ARCH}",
  "version": "${APP_VERSION}",
  "min_version": "${MIN_VERSION}",
  "url": "${UPDATE_BASE%/}/${DMG_NAME}",
  "sha256": "${SHA256}",
  "size": ${SIZE},
  "published_at": "${PUBLISHED}",
  "changelog": ""
}
EOF

echo "DMG 完成: $OUT"
echo "更新清单: dist/latest-mac-${ARCH}.json"
