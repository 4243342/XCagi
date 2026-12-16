#!/usr/bin/env bash
# 服务器 cron：从产品仓库自动更新官网静态、market/dist、MODstore 栈（非 FHD tarball 链）。
#
# 环境变量:
#   XCMAX_ROOT               仓库根，默认 /root/XCagi
#   XCMAX_SITE_ROOT          官网逻辑根（symlink），默认 /root/成都修茈科技有限公司
#   XCMAX_MODSTORE_ROOT      MODstore 部署目录，默认 $XCMAX_SITE_ROOT/MODstore_deploy
#   XCMAX_GIT_BRANCH         默认 main
#   XCMAX_GIT_RESET_HARD     1 时 pull 失败则 reset --hard origin/<branch>
#   XCMAX_SKIP_DOCKER        1 跳过 docker compose
#   XCMAX_SKIP_JAVA_BUILD    1 跳过 Maven 支付服务构建
#   XCMAX_DEPLOY_LOG         默认 /var/log/xcmax-site-auto-update.log
#   XCMAX_AUTO_UPDATE_LOCK   默认 /tmp/xcmax-site-auto-update.lock
set -euo pipefail

# cron 的 PATH 很精简，nvm 安装的 node/npm 不在其中；补上以便构建官网。
if ! command -v npm >/dev/null 2>&1 && [[ -d /root/.nvm/versions/node ]]; then
  for node_bin in /root/.nvm/versions/node/*/bin; do
    [[ -x "$node_bin/node" ]] && PATH="$node_bin:$PATH"
  done
  export PATH
fi

XCMAX_ROOT="${XCMAX_ROOT:-/root/XCagi}"
SITE_SUBDIR="成都修茈科技有限公司"
SITE_ROOT="${XCMAX_SITE_ROOT:-/root/${SITE_SUBDIR}}"
MODSTORE_ROOT="${XCMAX_MODSTORE_ROOT:-${SITE_ROOT}/MODstore_deploy}"
BRANCH="${XCMAX_GIT_BRANCH:-main}"
LOG="${XCMAX_DEPLOY_LOG:-/var/log/xcmax-site-auto-update.log}"
LOCK="${XCMAX_AUTO_UPDATE_LOCK:-/tmp/xcmax-site-auto-update.lock}"
STATE_DIR="${XCMAX_STATE_DIR:-/var/lib/xcmax-site-auto-update}"
MODSTORE_PREFIX="${SITE_SUBDIR}/MODstore_deploy"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >>"$LOG"
}

exec 9>"$LOCK"
if ! flock -n 9; then
  log "另一实例运行中，跳过"
  exit 0
fi

mkdir -p "$STATE_DIR"

git_step() {
  local dir="$1" stage="$2" limit="$3" rc=0
  shift 3
  echo "[stage] updater ${stage} begin (${limit} limit)" >&2
  timeout --kill-after=15s "$limit" env GIT_TERMINAL_PROMPT=0 git -C "$dir" \
    -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=30 "$@" >>"$LOG" 2>&1 || rc=$?
  echo "[stage] updater ${stage} exit=${rc}" >&2
  return "$rc"
}

git_sync_repo() {
  local dir="$1"
  local label="$2"
  if [[ ! -d "$dir/.git" ]]; then
    log "WARN: $label 不是 git 仓库: $dir"
    return 1
  fi
  # A shallow clone must stay shallow: a plain fetch would deepen it to the full
  # history, which for this repository is far larger than the server link can
  # carry on every cron tick.
  local fetch_depth=()
  if [[ -f "$dir/.git/shallow" ]]; then
    fetch_depth=(--depth 1)
  fi
  git_step "$dir" fetch 180s fetch --progress "${fetch_depth[@]}" origin "$BRANCH" || return $?
  local remote_sha local_sha
  remote_sha="$(git -C "$dir" rev-parse "origin/${BRANCH}")" || return $?
  local_sha="$(git -C "$dir" rev-parse HEAD)" || return $?
  if [[ ! "$remote_sha" =~ ^[0-9a-f]{40}$ || ! "$local_sha" =~ ^[0-9a-f]{40}$ ]]; then
    echo "[err] updater identity missing or invalid; stopping sync" >&2
    return 1
  fi
  if [[ "$remote_sha" == "$local_sha" ]]; then
    log "$label 已是最新 sha=${local_sha:0:12}"
    echo "$local_sha"
    return 0
  fi
  log "$label 发现更新 ${local_sha:0:12} -> ${remote_sha:0:12}"
  # A shallow checkout keeps no shared ancestry between two depth-1 tips, so a
  # fast-forward is impossible there; align the worktree directly instead.
  if [[ -f "$dir/.git/shallow" ]]; then
    log "$label 浅克隆，直接 reset --hard origin/${BRANCH}"
    git_step "$dir" reset 120s reset --hard "origin/${BRANCH}" || return $?
    echo "$remote_sha"
    return 0
  fi
  local merge_status=0
  git_step "$dir" merge 120s merge --ff-only "origin/${BRANCH}" || merge_status=$?
  if [[ "$merge_status" == 0 ]]; then
    log "$label fast-forward 成功"
  elif [[ "$merge_status" == 124 || "$merge_status" == 137 ]]; then
    return "$merge_status"  # A timed-out merge is not a reason to force-reset.
  elif [[ "${XCMAX_GIT_RESET_HARD:-0}" == "1" ]]; then
    log "$label ff-only 失败，执行 reset --hard origin/${BRANCH}"
    git_step "$dir" reset 120s reset --hard "origin/${BRANCH}" || return $?
  else
    log "ERROR: $label 无法 fast-forward（工作区脏？设 XCMAX_GIT_RESET_HARD=1 强制对齐）"
    return 1
  fi
  echo "$remote_sha"
}

# Vite build 会把 public/ 根文件复制到 dist/；服务器常无法 npm build，需手动同步避免 SPA 回退 index.html
sync_market_public_assets() {
  node "${XCMAX_ROOT}/${MODSTORE_PREFIX}/market/scripts/materialize-site-brand.mjs" || return $?
  local pub="${MODSTORE_ROOT}/market/public"
  local dist="${MODSTORE_ROOT}/market/dist"
  if [[ ! -d "$pub" || ! -d "$dist" ]]; then
    return 0
  fi
  local n=0
  while IFS= read -r -d '' f; do
    cp -af "$f" "$dist/"
    n=$((n + 1))
  done < <(find "$pub" -maxdepth 1 -type f -print0)
  # The live release may carry an older public directory; shared brand files come from Git sources.
  local brand
  for brand in ai-butler-female-avatar-v1.png ai-butler-male-avatar-v1.jpg brand-xc-logo.jpg; do
    cp -f "${XCMAX_ROOT}/${MODSTORE_PREFIX}/market/public/${brand}" "${dist}/${brand}"
  done
  if [[ "$n" -gt 0 ]]; then
    log "market public 根资源已同步到 dist（${n} 个文件）"
  fi
}

# Each page and its shared navigation files are replaced by rename, on the
# destination filesystem. Publish dependencies before HTML that references them.
publish_public_file() {
  local source="$1" destination="$2" temporary
  temporary="$(mktemp "${destination}.XXXXXX")" || return 1
  if ! install -m 644 "$source" "$temporary" || ! mv -fT "$temporary" "$destination"; then
    rm -f -- "$temporary"
    return 1
  fi
}

publish_corp_navigation() {
  local source="$1" destination="$2" file
  mkdir -p "$destination/partials" || return 1
  for file in navigation.css loader.js header.html footer.html; do
    publish_public_file "$source/partials/$file" "$destination/partials/$file" || return 1
  done
}

# 误将 market/dist 作整站 root 时，把官网 *.html 同步进 dist（跳过 index.html，保留 Vue 入口）
sync_corp_pages_to_dist_fallback() {
  local corp="${SITE_ROOT}"
  local dist="${MODSTORE_ROOT}/market/dist"
  if [[ ! -d "$corp" || ! -d "$dist" ]]; then
    return 0
  fi
  local n=0
  publish_corp_navigation "$corp" "$dist" || return 1
  for f in styles.css main.js contact-intake.js contact-channels.js visualization.js release-data.js; do
    if [[ -f "${corp}/${f}" ]]; then
      cp -af "${corp}/${f}" "${dist}/"
      n=$((n + 1))
    fi
  done
  if [[ -d "${corp}/assets" ]]; then
    mkdir -p "${dist}/assets"
    cp -af "${corp}/assets/." "${dist}/assets/"
    n=$((n + 1))
  fi
  for f in "$corp"/*.html; do
    [[ -f "$f" ]] || continue
    local base
    base="$(basename "$f")"
    if [[ "$base" == "index.html" ]]; then
      continue
    fi
    publish_public_file "$f" "$dist/$base" || return 1
    n=$((n + 1))
  done
  if [[ "$n" -gt 0 ]]; then
    log "官网静态已镜像到 market/dist（${n} 项，developer.html 等；勿长期依赖此路径）"
  fi
}

# 官网 widget：nginx alias /corp-butler/ → 成都修茈科技有限公司/corp-butler/
sync_corp_butler_assets() {
  node "${XCMAX_ROOT}/${MODSTORE_PREFIX}/market/scripts/materialize-site-brand.mjs" || return $?
  local corp_dir="${XCMAX_ROOT}/${SITE_SUBDIR}/corp-butler"
  # Build from the Git worktree. MODSTORE_ROOT may point at the immutable live
  # release, which is published only after this function completes.
  local repo_market_root="${XCMAX_ROOT}/${MODSTORE_PREFIX}/market"
  local logo_src="${repo_market_root}/public/brand-xc-logo.jpg"
  local force_rebuild=false
  mkdir -p "$corp_dir"
  if [[ -f "$logo_src" ]]; then
    cp -af "$logo_src" "${corp_dir}/brand-xc-logo.jpg"
    log "corp-butler brand-xc-logo.jpg 已同步"
  else
    log "WARN: 缺少 ${logo_src}，AI 管家浮球 Logo 将 404"
  fi
  if [[ -f "${MODSTORE_ROOT}/market/public/download-action-board.json" ]]; then
    cp -af "${MODSTORE_ROOT}/market/public/download-action-board.json" "${corp_dir}/download-action-board.json"
  fi

  # 官网悬浮助手通过 /corp-butler/ 静态目录提供，不能只靠 market/dist。
  # 每次都同步头像，避免旧产物继续引用已不存在或过期的头像文件。
  local avatar_asset
  for avatar_asset in ai-butler-female-avatar-v1.png ai-butler-male-avatar-v1.jpg; do
    if [[ -f "${repo_market_root}/public/${avatar_asset}" ]]; then
      cp -af "${repo_market_root}/public/${avatar_asset}" "${corp_dir}/${avatar_asset}"
      log "corp-butler ${avatar_asset} 已同步"
    else
      log "WARN: 缺少 market/public/${avatar_asset}，官网悬浮助手头像可能 404"
    fi
  done

  if [[ "${XCMAX_FORCE_SITE_PUBLISH:-0}" == "1" ]]; then
    force_rebuild=true
  elif [[ "${REPO_CHANGED:-false}" == true ]] && \
    paths_changed \
      "^(${MODSTORE_PREFIX}/market/(src/|public/|scripts/|package(-lock)?\\.json$|vite\\.corp-butler\\.config\\.ts$)|xc/frontend/src/(views/mod-store/|constants/|domain/llm/|utils/|assets/avatars/employees/|styles/)|${MODSTORE_PREFIX}/scripts/xcmax-site-auto-update\\.sh$)"; then
    force_rebuild=true
  fi

  if [[ "$force_rebuild" != true && -f "${corp_dir}/corp-butler.js" && -f "${corp_dir}/corp-butler.css" ]]; then
    log "corp-butler 产物已存在（js+css）"
    return 0
  fi
  if [[ "$force_rebuild" == true ]]; then
    log "corp-butler 源码或官网发布已更新，强制重建静态产物"
  fi
  export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
  # shellcheck disable=SC1091
  [[ -s "${NVM_DIR}/nvm.sh" ]] && . "${NVM_DIR}/nvm.sh"
  if command -v npm >/dev/null 2>&1; then
    if [[ ! -d "${repo_market_root}/node_modules" ]]; then
      if ! (cd "${repo_market_root}" && npm ci >>"$LOG" 2>&1); then
        log "ERROR: corp-butler 依赖安装失败，终止发布以避免保留旧悬浮助手"
        return 1
      fi
    fi
    if (cd "${repo_market_root}" && npm run build:corp-butler >>"$LOG" 2>&1) && \
       [[ -s "${corp_dir}/corp-butler.js" && -s "${corp_dir}/corp-butler.css" ]]; then
      log "corp-butler 构建完成"
    else
      log "ERROR: corp-butler 构建失败或产物缺失，终止发布以避免保留旧悬浮助手"
      return 1
    fi
  else
    log "ERROR: 缺少 npm，终止发布以避免保留旧悬浮助手"
    return 1
  fi
}

ensure_market_dist() {
  local dist="${MODSTORE_ROOT}/market/dist"
  local idx="${dist}/index.html"
  if [[ -f "$idx" ]]; then
    return 0
  fi
  log "WARN: market/dist 缺失，尝试 npm build"
  if build_market; then
    return 0
  fi
  local bak
  bak="$(ls -dt /root/成都修茈科技有限公司.bak.*/MODstore_deploy/market/dist 2>/dev/null | head -1 || true)"
  if [[ -n "$bak" && -f "${bak}/index.html" ]]; then
    mkdir -p "$(dirname "$dist")"
    rm -rf "$dist"
    cp -a "$bak" "$dist"
    log "已从备份恢复 market/dist: ${bak}"
    return 0
  fi
  log "ERROR: market/dist 仍缺失，/market/ 将 404"
  return 1
}

market_dist_identity_ok() {
  local idx="${MODSTORE_ROOT}/market/dist/index.html"
  [[ -f "$idx" ]] || return 1
  grep -Fq '<title>XCAGI 市场 · 修茈科技</title>' "$idx" || return 1
  ! grep -qE 'CEED \| 聚合型视频生成平台|聚合型视频生成平台|index-CeJsc-Ly' "$idx"
}

validate_market_dist_identity() {
  local idx="${MODSTORE_ROOT}/market/dist/index.html"
  [[ -f "$idx" ]] || return 0
  if market_dist_identity_ok; then
    return 0
  fi
  local title
  title="$(sed -n 's/.*<title>\(.*\)<\/title>.*/\1/p' "$idx" | head -1)"
  log "ERROR: market/dist index 身份异常 title=${title:-unknown}，尝试重建市场前端"
  if build_market && market_dist_identity_ok; then
    log "market/dist index 身份已恢复为 XCAGI 市场"
    return 0
  fi
  log "ERROR: market/dist index 身份仍异常，请人工检查是否被外部项目覆盖"
  return 1
}

build_market() {
  export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
  # shellcheck disable=SC1091
  [[ -s "${NVM_DIR}/nvm.sh" ]] && . "${NVM_DIR}/nvm.sh"
  if ! command -v npm >/dev/null 2>&1; then
    log "ERROR: 未找到 npm，跳过 market build"
    return 1
  fi
  # Build the exact checked-out product source, not the old live release.
  # Shared desktop components are outside the market directory.
  local market_source="${XCMAX_ROOT}/${MODSTORE_PREFIX}/market"
  local built="${market_source}/dist"
  local live_dist="${MODSTORE_ROOT}/market/dist"
  (
    cd "$market_source" || exit 1
    export VITE_PUBLIC_BASE=/market/
    npm ci --no-audit --legacy-peer-deps --ignore-scripts >>"$LOG" 2>&1 || exit 1
    node scripts/install-native-bindings.mjs >>"$LOG" 2>&1 || exit 1
    npm run build >>"$LOG" 2>&1 || exit 1
  ) || return 1
  [[ -s "$built/index.html" && -d "$built/assets" ]] || return 1
  grep -Fq '<title>XCAGI 市场 · 修茈科技</title>' "$built/index.html" || return 1
  # Preserve live public release/entitlement pointers and old hashed chunks.
  # Copy the new bundle before atomically switching its HTML entry.
  mkdir -p "$live_dist/assets" || return 1
  cp -a "$built/assets/." "$live_dist/assets/" || return 1
  if [[ -d "$built/asr-ort" ]]; then
    mkdir -p "$live_dist/asr-ort" || return 1
    cp -a "$built/asr-ort/." "$live_dist/asr-ort/" || return 1
  fi
  publish_public_file "$built/index.html" "$live_dist/index.html" || return 1
  log "market dist 构建并发布完成 sha=${NEW_XCMAX_SHA:0:12}"
}

paths_changed() {
  [[ "$all_paths_changed" == true ]] || grep -qE "$1" <<<"$changed_paths"
}

sync_site_static() {
  local old_sha="$1"
  local new_sha="$2"
  if [[ -z "$old_sha" || "$old_sha" == "$new_sha" ]]; then
    return 0
  fi
  if ! GIT_NO_LAZY_FETCH=1 git -C "$XCMAX_ROOT" cat-file -e "${old_sha}^{commit}" 2>/dev/null; then
    log "INFO: recorded sha ${old_sha:0:12} is unknown in this repository; publishing current site tree"
    publish_site_static_to_live
    return 0
  fi
  local changed
  changed="$(git -C "$XCMAX_ROOT" -c core.quotePath=false diff --name-only "$old_sha" "$new_sha" \
    | grep "^${SITE_SUBDIR}/" | grep -v "^${MODSTORE_PREFIX}/" || true)"
  if [[ -z "$changed" ]]; then
    log "官网静态无变更"
    return 0
  fi
  # 注意：download-action-board.json / download-company-hall.json 由运行时 DB 投影写出，
  # 不要从 git 快照覆盖 live，否则官网会冻在旧业务日。
  local paths=(
    '*.html' 'styles.css' 'main.js' 'contact-intake.js' 'contact-channels.js' 'visualization.js' 'release-data.js' 'world-will.js'
    'world-will-ticker.js' 'world-will-ticker.css'
    'robots.txt' 'sitemap.xml' 'llms.txt' 'baidu_urls.txt' 'BingSiteAuth.xml' 'download-action-board.js'
    'images' 'site' 'assets' 'corp-butler' 'partials'
  )
  for p in "${paths[@]}"; do
    git -C "$XCMAX_ROOT" checkout "origin/${BRANCH}" -- "${SITE_SUBDIR}/${p}" >>"$LOG" 2>&1 || true
  done
  publish_site_static_to_live
  log "官网静态文件已同步"
}

guard_corp_download_marker() {
  local live_site="$1" git_site="${2:-}" parent marker
  [[ -d "$live_site" && "$(readlink -f "$SITE_ROOT")" == "$live_site" ]] || return 1
  for parent in "$live_site/site" "$live_site/site/data"; do
    if [[ -L "$parent" || ( -e "$parent" && ! -d "$parent" ) ]]; then
      log "ERROR: unsafe deployment marker directory"
      return 1
    fi
  done
  marker="$live_site/site/data/corp-download-deployment.json"
  if [[ -n "$git_site" ]] && [[ -e "$git_site/site/data/${marker##*/}" || -L "$git_site/site/data/${marker##*/}" ]]; then
    log "ERROR: deployment marker must not be included in Git site data"
    return 1
  fi
  [[ -e "$marker" || -L "$marker" ]] || return 0

  # A same-SHA refresh preserves proof only when it copies the same download
  # page bytes that are already live and match the exact Git source.
  if [[ -n "$git_site" && -f "$marker" && ! -L "$marker" &&
        "${NEW_XCMAX_SHA:-}" =~ ^[0-9a-f]{40}$ &&
        "$(git -C "$XCMAX_ROOT" rev-parse HEAD)" == "$NEW_XCMAX_SHA" &&
        ! -L "$git_site/download.html" && ! -L "$live_site/download.html" ]] &&
     cmp -s "$git_site/download.html" "$live_site/download.html" &&
     git -C "$XCMAX_ROOT" show "$NEW_XCMAX_SHA:$SITE_SUBDIR/download.html" | cmp -s - "$git_site/download.html" &&
     python3 -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])).get("deployed_sha") != sys.argv[2])' \
       "$marker" "$NEW_XCMAX_SHA" 2>/dev/null; then
    return 0
  fi
  rm -f -- "$marker"
}

# Git checkout updates $XCMAX_ROOT/... only. Production nginx root is usually the
# immutable-release symlink at $SITE_ROOT (/root/成都修茈科技有限公司). Without this
# publish step, homepage/nav fixes never become visible on xiu-ci.com.
publish_site_static_to_live() {
  local git_site="${XCMAX_ROOT}/${SITE_SUBDIR}"
  if [[ ! -d "$git_site" ]]; then
    log "ERROR: git site tree missing: $git_site"
    return 1
  fi
  # History has its own canonical projection; keep the legacy presentation if present.
  if ! python3 "$XCMAX_ROOT/xc/scripts/release/public_release_notes.py" \
      --catalog "$XCMAX_ROOT/xc/config/download_release.json" \
      --output "$git_site/data/release-history.json" --site-dir "$git_site" --check; then
    log "ERROR: release history projection missing or stale"
    return 1
  fi
  # The unified repository tracks the site's published media at their final URLs.
  # Verify the same navigation projection checked by CI, and its actual dependencies.
  node "$git_site/partials/sync-navigation.mjs" --check || return 1
  node "$git_site/scripts/sync-verify-evidence.mjs" --check || return 1
  local asset
  for asset in styles.css partials/navigation.css partials/loader.js partials/header.html partials/footer.html \
               assets/xiu-ci-logo.png assets/brand-logo.jpg assets/screenshots/hero-workforce.png \
               main.js release-data.js; do
    if [[ ! -s "$git_site/$asset" ]]; then
      log "ERROR: missing official site asset: $asset"
      return 1
    fi
  done
  local live_site git_real
  live_site="$(readlink -f "$SITE_ROOT" 2>/dev/null || printf '%s' "$SITE_ROOT")"
  git_real="$(readlink -f "$git_site" 2>/dev/null || printf '%s' "$git_site")"
  if [[ -z "$live_site" || ! -d "$live_site" ]]; then
    log "ERROR: live site root missing: $SITE_ROOT"
    return 1
  fi
  if [[ "$live_site" == "$git_real" ]]; then
    log "live site root == git tree，无需二次发布"
    return 0
  fi
  guard_corp_download_marker "$live_site" "$git_site" || return 1
  log "发布官网静态到 live root: $live_site"
  chmod u+w "$live_site" 2>/dev/null || true
  mkdir -p "$live_site/partials" "$live_site/assets" "$live_site/corp-butler"
  chmod u+w "$live_site/partials" "$live_site/assets" 2>/dev/null || true
  local f base
  shopt -s nullglob
  publish_corp_navigation "$git_site" "$live_site" || return 1
  for f in "$git_site"/styles.css "$git_site"/main.js "$git_site"/contact-intake.js \
           "$git_site"/contact-channels.js "$git_site"/release-data.js \
           "$git_site"/visualization.js "$git_site"/world-will.js "$git_site"/world-will-ticker.js \
           "$git_site"/world-will-ticker.css \
           "$git_site"/robots.txt "$git_site"/sitemap.xml "$git_site"/llms.txt \
           "$git_site"/baidu_urls.txt "$git_site"/BingSiteAuth.xml \
           "$git_site"/download-action-board.js; do
    [[ -e "$f" ]] || continue
    base="$(basename "$f")"
    publish_public_file "$f" "$live_site/$base" || return 1
  done
  shopt -u nullglob
  # Static deployments never bootstrap desktop pointers from Git or newest versions.
  # Missing publication metadata remains unavailable until the desktop release flow repairs it.
  log "保留发布流程管理的 download-release.json（缺失时不推断发布）"
  if [[ -e "$live_site/download-windows-hotfix.json" ]]; then
    log "保留发布流程管理的 download-windows-hotfix.json"
  fi
  if [[ -d "$git_site/assets" ]]; then
    rsync -a --checksum "$git_site/assets/" "$live_site/assets/" || return 1
  fi
  if [[ -d "$git_site/corp-butler" ]]; then
    find "$git_site/corp-butler" -mindepth 1 -maxdepth 1 \
      ! -name download-release.json ! -name download-windows-hotfix.json \
      -exec cp -af {} "$live_site/corp-butler/" \;
  fi
  for base in capabilities data/capabilities site/data; do
    if [[ -d "$git_site/$base" ]]; then
      mkdir -p "$live_site/$base"
      rsync -a --checksum "$git_site/$base/" "$live_site/$base/" || return 1
    fi
  done
  mkdir -p "$live_site/data"
  chmod u+w "$live_site/data"
  for base in release-history.json release-presentation.json; do
    [[ -f "$git_site/data/$base" ]] || continue
    local projection_tmp
    projection_tmp="$(mktemp "$live_site/data/.$base.XXXXXX")"
    if ! cp -f "$git_site/data/$base" "$projection_tmp" ||
       ! chmod 644 "$projection_tmp" ||
       ! mv -f "$projection_tmp" "$live_site/data/$base"; then
      rm -f "$projection_tmp"
      return 1
    fi
  done
  python3 "$git_site/scripts/build_public_site.py" --output "$live_site/site/data/public-site.json" || return 1
  for f in "$git_site"/*.html; do
    publish_public_file "$f" "$live_site/${f##*/}" || return 1
  done
  # Keep release root traversable for unprivileged nginx after chmod u+w above.
  chmod a+rx "$live_site" 2>/dev/null || true
  log "live root 静态发布完成"
}

publish_backend_source_to_live() {
  local git_deploy="${XCMAX_ROOT}/${MODSTORE_PREFIX}"
  local live_deploy="${MODSTORE_ROOT}"
  if [[ ! -d "${git_deploy}/modstore_server" || ! -f "${git_deploy}/pyproject.toml" ]]; then
    log "ERROR: 后端源码或依赖清单缺失"
    return 1
  fi
  # 静态发布写入 live root，但后端一直跑 live release 自带的旧代码。
  # 后端源码变化时同步过去，否则前端升级后调用的新接口在 live 上不存在。
  if [[ "$(readlink -f "${git_deploy}")" == "$(readlink -f "${live_deploy}")" ]]; then
    return 0
  fi
  if ! command -v rsync >/dev/null 2>&1; then
    log "WARN: 未找到 rsync，无法同步后端源码"
    return 1
  fi
  log "同步后端源码到 live release: ${live_deploy}"
  rsync -a --checksum --delete --exclude '__pycache__' --exclude '*.pyc' \
    "${git_deploy}/modstore_server/" "${live_deploy}/modstore_server/" || return 1
  local f
  for f in pyproject.toml requirements.txt requirements-web.txt; do
    if [[ -f "${git_deploy}/${f}" ]]; then
      publish_public_file "${git_deploy}/${f}" "${live_deploy}/${f}" || return 1
    fi
  done
  log "后端源码已同步"
}

# This checkout and the live Python service can belong to different releases.
# Build the same read-only projection used in the API image from committed inputs.
publish_advisor_source_to_live() (
  local live="$MODSTORE_ROOT" git_deploy="$XCMAX_ROOT/$MODSTORE_PREFIX"
  local snapshots="$live/.advisor-sources" sha="$NEW_XCMAX_SHA" stage previous generation
  if [[ "$(readlink -f "$git_deploy")" == "$(readlink -f "$live")" ]]; then
    return 0
  fi
  mkdir -p "$snapshots" || return 1
  stage="$(mktemp -d "$snapshots/.build.XXXXXXXX")" || return 1
  trap 'rm -rf -- "$stage"' EXIT
  if [[ ! -d "$snapshots/$sha" ]]; then
    # An isolated index limits lazy fetches in partial clones to the selected blobs.
    mkdir -p "$stage/xc/mods" || return 1
    export GIT_INDEX_FILE="$stage/source.index"
    git -C "$XCMAX_ROOT" read-tree "$sha" || return 1
    git -C "$XCMAX_ROOT" ls-files --cached -z -- ':(glob)xc/mods/**/manifest.json' \
      xc/config/industry_baseline.json xc/config/industry_presets.json | \
      git -C "$XCMAX_ROOT" checkout-index --ignore-skip-worktree-bits -z --stdin --prefix="$stage/" || return 1
    (cd "$git_deploy" && "$live/.venv/bin/python" -m scripts.package_advisor_source \
      "$stage/xc" "$stage/public") || return 1
    [[ -d "$stage/public/mods" && -f "$stage/public/config/industry_baseline.json" &&
       -f "$stage/public/config/industry_presets.json" ]] || return 1
    mv -T "$stage/public" "$snapshots/$sha" || return 1
  fi
  previous="$(readlink "$live/advisor_source.current" || true)"
  [[ "$previous" != ".advisor-sources/$sha" ]] || return 0
  ln -s ".advisor-sources/$sha" "$stage/next" || return 1
  mv -Tf "$stage/next" "$live/advisor_source.current" || return 1
  # Keep the previous snapshot for requests already in progress.
  for generation in "$snapshots"/*; do
    [[ -d "$generation" && "${generation##*/}" =~ ^[0-9a-f]{40}$ ]] || continue
    [[ "$generation" == "$snapshots/$sha" || ".advisor-sources/${generation##*/}" == "$previous" ]] || rm -rf -- "$generation"
  done
)

pip_sync() {
  local venv="${MODSTORE_ROOT}/.venv"
  local py="${venv}/bin/python"
  if [[ ! -x "$py" ]]; then
    python3 -m venv "$venv" || return 1
  fi
  # Install the pinned tree even on sparse checkouts. Never build from the live directory.
  "$py" -m pip install -q -U pip >>"$LOG" 2>&1 || return 1
  "$py" -m pip install -q -e "${MODSTORE_ROOT}[web,knowledge]" >>"$LOG" 2>&1 || return 1
  (
    src="$(mktemp -d)" || exit 1
    trap 'rm -rf -- "$src"' EXIT
    git -C "$XCMAX_ROOT" archive "$NEW_XCMAX_SHA:xc/packages/retort_engine" retort_engine LICENSE PROVENANCE.md pyproject.toml | tar -x -C "$src" || exit 1
    "$py" -m pip install -q --no-deps --force-reinstall "$src" || exit 1
    "$py" -c 'from retort_engine.evolution_optimizer import validate_replanning_protocol'
  ) >>"$LOG" 2>&1 || return 1
  log "Python 依赖已同步"
}

java_payment_build() (
  if [[ "${XCMAX_SKIP_JAVA_BUILD:-0}" == "1" ]]; then
    log "XCMAX_SKIP_JAVA_BUILD=1，显式跳过 Java 支付构建"
    return 0
  fi
  local jdir="${MODSTORE_ROOT}/java_payment_service"
  if [[ ! -f "${jdir}/pom.xml" ]]; then
    log "ERROR: Java 支付构建缺少 pom.xml"
    return 1
  fi
  if ! command -v mvn >/dev/null 2>&1; then
    log "ERROR: 未找到 mvn，无法构建 Java 支付服务"
    return 1
  fi
  # Maven runs against only the selected Git tree. The independent live checkout
  # can contain old sources, and a failed package must not overwrite its JAR.
  local stage artifact=target/payment-service-1.0.0.jar digest
  mkdir -p "$jdir/target" || return 1
  stage="$(mktemp -d "$jdir/target/.xcagi-payment.XXXXXX")" || return 1
  trap 'rm -rf -- "$stage"' EXIT
  git -C "$XCMAX_ROOT" archive "${NEW_XCMAX_SHA}:${MODSTORE_PREFIX}/java_payment_service" |
    tar -x --anchored --exclude=target -C "$stage" || return 1
  [[ -f "$stage/pom.xml" ]] || { log "ERROR: 目标提交缺少 Java 支付 pom.xml"; return 1; }
  (cd "$stage" && mvn -q -DskipTests package) >>"$LOG" 2>&1 || return 1
  if [[ ! -f "$stage/$artifact" || -L "$stage/$artifact" || ! -s "$stage/$artifact" ]]; then
    log "ERROR: 目标提交未生成 Java 支付服务 JAR"
    return 1
  fi
  digest="$(sha256sum < "$stage/$artifact")" || return 1
  mv -fT -- "$stage/$artifact" "$jdir/$artifact" || return 1
  log "Java payment-service 已构建 git=$NEW_XCMAX_SHA jar_sha256=${digest%% *}"
)

docker_stack_up() {
  if [[ "${XCMAX_SKIP_DOCKER:-0}" == "1" ]]; then
    return 0
  fi
  if ! command -v docker >/dev/null 2>&1; then
    log "WARN: 未找到 docker，跳过 compose"
    return 0
  fi
  (
    cd "$MODSTORE_ROOT"
    docker compose --profile app up -d --build postgres redis rabbitmq payment-service >>"$LOG" 2>&1 || \
      docker compose up -d postgres redis rabbitmq >>"$LOG" 2>&1 || true
  )
  log "docker compose 基础设施已 up"
}

ensure_scheduler_unit() {
  if ! command -v systemctl >/dev/null 2>&1; then
    return 0
  fi
  local unit="/etc/systemd/system/modstore-scheduler.service"
  local tmpl="${MODSTORE_ROOT}/systemd/modstore-scheduler.service.example"
  if systemctl is-enabled modstore-scheduler >/dev/null 2>&1 && systemctl cat modstore-scheduler.service >/dev/null 2>&1; then
    return 0
  fi
  if [[ ! -f "$tmpl" ]]; then
    log "WARN: 缺少 scheduler 模板 ${tmpl}，无法自愈安装"
    return 1
  fi
  log "scheduler unit 缺失/未启用，从模板安装并 enable"
  sed "s#/root/modstore-git/MODstore_deploy#${MODSTORE_ROOT}#g" "$tmpl" >"$unit"
  systemctl daemon-reload >>"$LOG" 2>&1 || true
  if systemctl enable --now modstore-scheduler >>"$LOG" 2>&1; then
    log "modstore-scheduler 已 enable --now"
  else
    log "ERROR: modstore-scheduler enable --now 失败"
    return 1
  fi
}

restart_app_services() {
  if [[ "$backend_changed" != true ]] && ! paths_changed "^(${MODSTORE_PREFIX}/|xc/mods/|xc/config/)"; then
    log "商城服务和能力目录无变更，保留在途请求"
    return 0
  fi
  ensure_scheduler_unit || [[ "$backend_changed" == false ]] || return 1
  local u required action
  for u in modstore modstore-payment modstore-scheduler fhd-sandbox; do
    action=restart
    if [[ "$u" == modstore && "$(systemctl show modstore -p CanReload --value)" == yes ]]; then
      action=reload
    fi
    required=false
    if [[ "$backend_changed" == true && ( "$u" == modstore || "$u" == modstore-scheduler ) ]]; then
      required=true
    elif ! systemctl cat "$u.service" >/dev/null 2>&1; then
      continue
    fi
    if systemctl "$action" "$u" >>"$LOG" 2>&1 &&
       { [[ "$required" == false ]] || systemctl is-active --quiet "$u"; }; then
      log "systemctl $action $u ok"
    else
      log "WARN: $u 重启或活动状态核验失败"
      [[ "$required" == false ]] || return 1
    fi
  done
}

OLD_XCMAX_SHA=""
if [[ -f "${STATE_DIR}/xcmax.sha" ]]; then
  OLD_XCMAX_SHA="$(tr -d '[:space:]' <"${STATE_DIR}/xcmax.sha")"
fi

if [[ "$(readlink -f "${XCMAX_ROOT}/${SITE_SUBDIR}")" == "$(readlink -f "$SITE_ROOT")" ]]; then
  log "ERROR: live site must be separate from Git before sync; preserve public pointers"
  exit 1
fi
NEW_XCMAX_SHA=""
if NEW_XCMAX_SHA="$(git_sync_repo "$XCMAX_ROOT" "XCMAX")"; then
  :
else
  log "XCMAX git 同步失败，终止"
  exit 1
fi

# Serialize the pin read and all live writes with immutable release activation.
PUBLICATION_LOCK="${XCMAX_PUBLICATION_LOCK:-/run/lock/xcmax-publication.lock}"
mkdir -p "$(dirname "$PUBLICATION_LOCK")"
exec 8>"$PUBLICATION_LOCK"
flock -w 60 8 || { log "ERROR: public-site publication is busy"; exit 1; }
# Read the active release after fetching the actual candidate and taking the
# publication lock. A shallow checkout cannot identify the owner of an absent
# commit. Cross-repository migration needs the existing explicit operator override.
release_env="${MODSTORE_ENV_DIR:-/etc/xcmax}/modstore-release.env"
if [[ -e "$release_env" || -L "$release_env" ]]; then
  if [[ ! -f "$release_env" ]] || ! live_release_sha="$(awk -F= '
    $1 == "MODSTORE_GIT_SHA" || $1 == "MODSTORE_EXPECTED_GIT_SHA" {
      sub(/\r$/, "", $2)
      if (NF != 2 || length($2) != 40 || $2 !~ /^[0-9a-f]+$/ || (length(pin) && ("x" pin) != ("x" $2))) bad = 1
      pin = $2
    }
    END { if (bad || !length(pin)) exit 1; print pin }
  ' "$release_env")"; then
    log "ERROR: cannot verify the active release pin; skip overwrite"
    exit 1
  fi
  if [[ "$live_release_sha" != "$NEW_XCMAX_SHA" ]]; then
    if [[ "${XCMAX_FORCE_AUTO_UPDATE:-0}" != "1" ]]; then
      log "hotfix hold: live release ${live_release_sha:0:12} != fetched ${NEW_XCMAX_SHA:0:12}; skip overwrite"
      exit 0
    fi
    log "explicit update override: live release ${live_release_sha:0:12} -> ${NEW_XCMAX_SHA:0:12}"
  fi
fi

(
REPO_CHANGED=false
all_paths_changed=false
changed_paths=""
backend_changed=false
if [[ -z "$OLD_XCMAX_SHA" || "$OLD_XCMAX_SHA" != "$NEW_XCMAX_SHA" ]]; then
  REPO_CHANGED=true
  # An empty or shallow-history base needs a full sync. Read a comparable diff
  # once so a large Git producer cannot be stopped by an early grep match.
  if [[ -z "$OLD_XCMAX_SHA" ]] || ! GIT_NO_LAZY_FETCH=1 git -C "$XCMAX_ROOT" cat-file -e "${OLD_XCMAX_SHA}^{commit}" 2>/dev/null; then
    all_paths_changed=true
  else
    changed_paths="$(git -C "$XCMAX_ROOT" -c core.quotePath=false diff --no-renames --name-only "$OLD_XCMAX_SHA" "$NEW_XCMAX_SHA")"
  fi
fi

if [[ "$REPO_CHANGED" == true && -n "$OLD_XCMAX_SHA" ]]; then
  sync_site_static "$OLD_XCMAX_SHA" "$NEW_XCMAX_SHA"
elif [[ "$REPO_CHANGED" == true && -z "$OLD_XCMAX_SHA" ]]; then
  log "首次单仓 state，强制发布当前官网静态到 live root"
  publish_site_static_to_live
else
  # Branch deploys / manual reruns may leave SHA unchanged while live root is stale.
  if [[ "${XCMAX_FORCE_SITE_PUBLISH:-0}" == "1" ]]; then
    log "XCMAX_FORCE_SITE_PUBLISH=1，强制发布官网静态到 live root"
    publish_site_static_to_live
  fi
fi

# A same-SHA retry must also repair the canonical host's direct links. The patch
# does not reload Nginx when the managed redirects are already current.
if [[ -f /etc/nginx/conf.d/xiu-ci.com.conf ]]; then
  python3 "$XCMAX_ROOT/$MODSTORE_PREFIX/scripts/fix-nginx-admin-links.py" --reload >>"$LOG" 2>&1
fi

if [[ "$REPO_CHANGED" != true ]]; then
  sync_market_public_assets
  sync_corp_butler_assets
  publish_site_static_to_live
  sync_corp_pages_to_dist_fallback
  if [[ "${XCMAX_FORCE_SITE_PUBLISH:-0}" == "1" ]]; then
    build_market || exit 1
  fi
  ensure_market_dist || exit 1
  validate_market_dist_identity || exit 1
  log "XCMAX 无新提交，已检查 public→dist / corp-butler / market/dist"
  exit 0
fi

# Both applications import the desktop's shared market presentation, navigation,
# catalog classification, avatars and fonts. A desktop-only change must rebuild web.
if [[ "${XCMAX_FORCE_SITE_PUBLISH:-0}" == "1" ]] || paths_changed \
  "^(${MODSTORE_PREFIX}/market/|xc/frontend/src/(views/mod-store/|constants/|domain/llm/|utils/|assets/avatars/employees/|styles/)|xc/frontend/public/font-awesome/|${MODSTORE_PREFIX}/scripts/xcmax-site-auto-update\\.sh$)"; then
  build_market || { log "ERROR: market build/publish 失败，保留旧 SHA 并等待重试"; exit 1; }
else
  sync_market_public_assets
fi

if paths_changed "^(xc/packages/retort_engine/|${MODSTORE_PREFIX}/(modstore_server/|pyproject\.toml$|requirements|scripts/xcmax-site-auto-update\.sh$))"; then
  backend_changed=true
  publish_backend_source_to_live || { log "ERROR: 后端源码同步失败，保留旧 SHA 并等待重试"; exit 1; }
  pip_sync || { log "ERROR: 后端依赖同步失败，保留旧 SHA 并等待重试"; exit 1; }
fi

if [[ "$backend_changed" == true ]] || paths_changed \
  "^(xc/mods/.+/manifest\.json$|xc/config/industry_(baseline|presets)\.json$|${MODSTORE_PREFIX}/scripts/package_advisor_source\.py$)"; then
  publish_advisor_source_to_live || { log "ERROR: 方案能力目录发布失败，保留旧 SHA 并等待重试"; exit 1; }
fi

if paths_changed "^${MODSTORE_PREFIX}/java_payment_service/"; then
  java_payment_build || { log "ERROR: Java 支付构建失败，保留旧 SHA 并等待重试"; exit 1; }
fi

if paths_changed "^${MODSTORE_PREFIX}/(docker-compose\\.yml|Dockerfile)"; then
  docker_stack_up
fi

sync_market_public_assets
sync_corp_butler_assets
# corp-butler is built into the Git worktree; publish it after the build so
# nginx's immutable live root never keeps a stale bundle.
publish_site_static_to_live
sync_corp_pages_to_dist_fallback
ensure_market_dist || exit 1
validate_market_dist_identity || exit 1

restart_app_services

sync_nginx_corp_root() {
  local conf_src="${SITE_ROOT}/nginx-xiu-ci-root.conf"
  if [[ ! -f "$conf_src" ]]; then
    return 0
  fi
  if ! command -v nginx >/dev/null 2>&1; then
    log "WARN: 未找到 nginx，跳过 corp root 配置"
    return 0
  fi
  if [[ -f /etc/nginx/conf.d/xiu-ci.com.conf ]]; then
    log "canonical xiu-ci.com.conf 已存在，跳过会产生 server_name 冲突的 standalone corp root vhost"
    return 0
  fi
  guard_corp_download_marker "$(readlink -f "$SITE_ROOT")" || return 1
  install -m 644 "$conf_src" /etc/nginx/conf.d/xiu-ci-corp-root.conf
  if nginx -t >>"$LOG" 2>&1; then
    systemctl reload nginx >>"$LOG" 2>&1 || true
    log "nginx xiu-ci-corp-root.conf 已安装并重载"
  else
    log "WARN: nginx -t 失败，未 reload"
  fi
}

if paths_changed \
  '^'"${SITE_SUBDIR}"'/nginx-xiu-ci.*\.conf$'; then
  sync_nginx_corp_root
fi
)

# Update legacy projections first. The retry decision reads xcmax.sha.
for receipt in modstore site xcmax; do
  temporary="$(mktemp "${STATE_DIR}/.${receipt}.XXXXXX")"
  destination="${STATE_DIR}/${receipt}.sha"
  mode=(=rw)
  [[ ! -f "$destination" ]] || mode=(--reference="$destination")
  if ! printf '%s\n' "$NEW_XCMAX_SHA" >"$temporary" ||
     ! chmod "${mode[@]}" "$temporary" || ! mv -fT "$temporary" "$destination"; then
    rm -f -- "$temporary"
    exit 1
  fi
done
log "xcmax-site 自动更新完成 xcmax_sha=${NEW_XCMAX_SHA:0:12}"
