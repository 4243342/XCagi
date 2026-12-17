#!/usr/bin/env bash
set -euo pipefail

. "$(dirname "${BASH_SOURCE[0]}")/../deploy/lib/version.sh"
VERSION="${1:-$(product_version)}"
VERSION="${VERSION#[vV]}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"

PRODUCT_SKU="${XCAGI_PRODUCT_SKU:-}"
case "${PRODUCT_SKU}" in
  "" | enterprise) ;;
  *)
    echo "[err] XCAGI_PRODUCT_SKU must be empty or enterprise, current: ${PRODUCT_SKU}" >&2
    exit 1
    ;;
esac

if [[ -n "${PRODUCT_SKU}" ]]; then
  bash scripts/package/stage-bundled-mods.sh "${PRODUCT_SKU}"
  bash scripts/package/stage-industry-seeds.sh "${PRODUCT_SKU}"
  mkdir -p build
  printf '{"sku":"%s","schema_version":1}\n' "${PRODUCT_SKU}" > build/product-sku.json
fi

# Web 与桌面共享 templates/vue-dist；完整 macOS 安装包从当前源码重建。
if [ "${SKIP_FRONTEND:-0}" != "1" ]; then
  if [ "${FHD_REBUILD_FRONTEND:-0}" = "1" ] || [ "${FHD_USE_PREBUILT_VUE_DIST:-1}" != "1" ] || [ ! -f "templates/vue-dist/index.html" ]; then
    bash scripts/package/build-frontend.sh "${PRODUCT_SKU:-enterprise}"
  else
    echo "[info] 复用已有 templates/vue-dist（$(grep -oE 'index-[A-Za-z0-9_-]+\.js' templates/vue-dist/index.html | head -1 || echo 'unknown')）—— 如需重建请设 FHD_REBUILD_FRONTEND=1"
  fi
  if [[ "$(uname -s)" == Darwin ]]; then npm --prefix admin-console run build; fi
fi

# 硬门禁：缺 Vite 产物会打出「白屏/无页面」桌面包（历史事故：只剩 static/sw.js）。
VUE_DIST="${ROOT}/templates/vue-dist"
VUE_INDEX="${VUE_DIST}/index.html"
if [[ ! -f "${VUE_INDEX}" ]]; then
  echo "[err] missing ${VUE_INDEX}; refuse to package empty frontend. Build frontend first (or unset SKIP_FRONTEND)." >&2
  exit 1
fi
JS_COUNT="$(find "${VUE_DIST}/assets/js" -type f -name '*.js' 2>/dev/null | wc -l | tr -d ' ')"
if [[ "${JS_COUNT}" -lt 1 ]]; then
  echo "[err] ${VUE_DIST}/assets/js has no *.js (count=${JS_COUNT}); refuse empty vue-dist package." >&2
  exit 1
fi
echo "[ok] vue-dist gate: index.html present, assets/js count=${JS_COUNT}"

if [ -z "${PYTHON:-}" ] && [ -x "${ROOT}/.venv/bin/python" ]; then
  PYTHON="${ROOT}/.venv/bin/python"
else
  PYTHON="${PYTHON:-python3}"
fi

# uv-managed virtual environments may intentionally omit pip.  PyInstaller's
# editable dependency install still uses pip, so bootstrap it deterministically
# instead of failing after the (expensive) frontend build has completed.
if ! "${PYTHON}" -m pip --version >/dev/null 2>&1; then
  "${PYTHON}" -m ensurepip --upgrade
fi
"${PYTHON}" -m pip install --upgrade pip
BACKEND_EXTRAS="server-api"
if [[ "$(uname -s)" == Darwin ]]; then
  export XCAGI_BUNDLE_COMPUTER_USE="${XCAGI_BUNDLE_COMPUTER_USE:-1}"
fi
if [[ "${XCAGI_BUNDLE_COMPUTER_USE:-0}" == "1" ]]; then
  BACKEND_EXTRAS="server-api,computer-use"
  if [[ "$(uname -s)" == Darwin ]]; then
    BACKEND_EXTRAS+=",pdf-ocr"
  fi
fi
"${PYTHON}" -m pip install -r requirements-server-api.txt -e ".[${BACKEND_EXTRAS}]"
"${PYTHON}" -m pip install -r ops/deploy/requirements-memory-runtime.txt
"${PYTHON}" scripts/dev/provision_memory_model.py
"${PYTHON}" -m pip install "pyinstaller>=6.0" appdirs "keyring==25.6.0"

if [[ "$(uname -s)" == "Darwin" ]]; then
  bash scripts/package/normalize-macos-python-binaries.sh "${PYTHON}"
fi

export XCAGI_VERSION="${VERSION}"
if [[ -n "${PRODUCT_SKU}" ]]; then
  export XCAGI_PRODUCT_SKU="${PRODUCT_SKU}"
  export XCAGI_STAGED_MODS_DIR="${ROOT}/build/staged-mods-${PRODUCT_SKU}"
  export XCAGI_MODS_ROOT="${XCAGI_STAGED_MODS_DIR}"
  if [[ -d "${ROOT}/build/staged-industry-seeds-${PRODUCT_SKU}" ]]; then
    export XCAGI_STAGED_INDUSTRY_SEEDS_DIR="${ROOT}/build/staged-industry-seeds-${PRODUCT_SKU}"
  fi
  "${PYTHON}" scripts/package/generate_mods_index.py
fi
mkdir -p release
printf '%s\n' "${VERSION}" > release/VERSION
"${PYTHON}" -m PyInstaller --noconfirm --clean scripts/package/xcagi_backend.spec

# 冻结后端内嵌前端复核（运行时从 _internal/templates/vue-dist 提供页面）
BUNDLED_INDEX="${ROOT}/dist/xcagi-backend/_internal/templates/vue-dist/index.html"
if [[ ! -f "${BUNDLED_INDEX}" ]]; then
  echo "[err] PyInstaller output missing bundled vue-dist index: ${BUNDLED_INDEX}" >&2
  exit 1
fi
BUNDLED_JS="$(find "${ROOT}/dist/xcagi-backend/_internal/templates/vue-dist/assets/js" -type f -name '*.js' 2>/dev/null | wc -l | tr -d ' ')"
if [[ "${BUNDLED_JS}" -lt 1 ]]; then
  echo "[err] bundled vue-dist/assets/js empty — desktop would show no page" >&2
  exit 1
fi
echo "[ok] bundled vue-dist (${BUNDLED_JS} js)"

# Exercise the completed bundle outside the checkout, just as the Windows build
# does. This catches missing executable resources and frozen SDK/launcher imports.
"${PYTHON}" - <<'PY'
import subprocess
import tempfile
from pathlib import Path

backend = (Path.cwd() / "dist/xcagi-backend/xcagi-backend").resolve(strict=True)
with tempfile.TemporaryDirectory(prefix="xcagi-frozen-probe-") as probe_dir:
    subprocess.run(
        [str(backend), "--verify-frozen-critical-runtime", "--data-dir", str(Path(probe_dir) / "data")],
        cwd=probe_dir,
        check=True,
        timeout=300,
    )
PY

echo "Backend build complete: dist/xcagi-backend"
