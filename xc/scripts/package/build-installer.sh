#!/usr/bin/env bash
# macOS：产品版本用于发布路径/制品名，三段工具链版本用于 npm/Electron。
set -euo pipefail

# Dependency installation and resource generation have no use for the notary key.
mac_notary_private_key="${APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64:-}"
unset APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64
. "$(dirname "${BASH_SOURCE[0]}")/../deploy/lib/version.sh"
VERSION="${1:-$(product_version)}"
if [[ "${2:-enterprise}" != enterprise ]]; then
  echo "[err] desktop installer supports only the enterprise SKU" >&2
  exit 1
fi
SKU=enterprise
VERSION="${VERSION#xc/}"
VERSION="${VERSION#[vV]}"
# workflow_dispatch on branch can leave ref_name=main; never feed that to npm version
if [[ ! "${VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
  VERSION="$(product_version)"
  echo "[warn] invalid VERSION='${1:-}', falling back to ${VERSION}" >&2
fi
if [[ "${VERSION}" != "$(product_version)" ]]; then
  echo "[err] installer version must match the checked-out VERSION.md" >&2
  exit 1
fi
TOOLCHAIN_VERSION="$(printf '%s' "${VERSION}" | cut -d. -f1-3)"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
checkout_sha="$(git -C "${ROOT}" rev-parse HEAD)"
if [[ ! "${checkout_sha}" =~ ^[0-9a-f]{40}$ ]] || [[ -n "${XCAGI_BUILD_SHA:-}" && "${XCAGI_BUILD_SHA}" != "${checkout_sha}" ]]; then
  echo "[err] installer build identity differs from checked-out Git HEAD" >&2
  exit 1
fi
export XCAGI_BUILD_SHA="${checkout_sha}"
if [ -z "${PYTHON:-}" ] && [ -x "${ROOT}/.venv/bin/python" ]; then
  export PYTHON="${ROOT}/.venv/bin/python"
fi

MAC_SIGNING_ENV="${ROOT}/scripts/package/mac-signing.env"
if [ -f "${MAC_SIGNING_ENV}" ]; then
  # Treat the local signing file as dotenv data, not shell source. Certificate names commonly
  # contain spaces and parentheses, and must not require executable shell quoting.
  while IFS='=' read -r key value || [ -n "${key:-}" ]; do
    key="${key%%[[:space:]]*}"
    case "${key}" in
      "" | \#*) continue ;;
      APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64) mac_notary_private_key="${value}"; continue ;;
    esac
    export "${key}=${value}"
  done < "${MAC_SIGNING_ENV}"
fi

if [ -n "${CSC_NAME:-}" ]; then
  # electron-builder 26 selects the certificate class itself and rejects this prefix.
  CSC_NAME="${CSC_NAME#Developer ID Application: }"
  export CSC_NAME
fi
if [ -n "${CSC_KEYCHAIN:-}" ]; then
  unset CSC_LINK
elif [ -n "${CSC_LINK:-}" ] && [ -z "${CSC_KEY_PASSWORD:-}" ] && command -v security >/dev/null 2>&1; then
  if security find-identity -v -p codesigning 2>/dev/null | grep -Fq "${CSC_NAME:-}"; then
    unset CSC_LINK
  fi
fi
if [ -n "${XCAGI_UPDATE_ED25519_PRIVATE_KEY_FILE:-}" ] && [ -f "${XCAGI_UPDATE_ED25519_PRIVATE_KEY_FILE}" ]; then
  export XCAGI_UPDATE_ED25519_PRIVATE_KEY="$(cat "${XCAGI_UPDATE_ED25519_PRIVATE_KEY_FILE}")"
fi

build_installer() {
  local sku="${SKU}" label=Enterprise
  local out_dir="${ROOT}/release/xcagi-v${VERSION}/${sku}"
  # Desktop/iCloud FileProvider can continuously re-attach FinderInfo xattrs to
  # an app bundle under the checkout, which makes codesign reject nested
  # helpers. Sign and assemble outside FileProvider, then copy sealed artifacts
  # back to the release directory.
  local package_stage="${TMPDIR:-/tmp}/xcagi-electron-builder-${VERSION}-${sku}"
  mkdir -p "${out_dir}"
  local notary_arch
  notary_arch="$(uname -m | sed 's/x86_64/x64/')"
  export XCAGI_PRODUCT_VERSION="${VERSION}"
  export XCAGI_NOTARY_STATE_FILE="${out_dir}/mac-${notary_arch}-notarization.json"
  # Check before deleting the signed app: an unknown Apple outcome needs the
  # original submission and bundle, not a new upload.
  if [ -e "${XCAGI_NOTARY_STATE_FILE}" ]; then
    echo "[err] existing macOS notarization receipt requires reconciliation before rebuilding" >&2
    exit 1
  fi
  rm -rf "${package_stage}"
  mkdir -p "${package_stage}"
  # Keep macOS bundle metadata on the customer-facing product version even
  # though desktop/package.json must retain npm's three-part SemVer.  The
  # generated config stays next to the source config so its relative build
  # hooks and resource paths continue to resolve from desktop/.
  local builder_config="desktop/.electron-builder.release.yml"
  sed "s/__XCAGI_PRODUCT_VERSION__/${VERSION}/g" desktop/electron-builder.yml > "${builder_config}"
  if grep -Fq "__XCAGI_PRODUCT_VERSION__" "${builder_config}"; then
    echo "[err] macOS product version was not resolved in ${builder_config}" >&2
    exit 1
  fi

  echo "========== Building macOS SKU: ${sku} =========="
  if [ "${SKIP_BACKEND:-0}" != "1" ]; then
    SKIP_FRONTEND=0 FHD_REBUILD_FRONTEND=1 XCAGI_PRODUCT_SKU="${sku}" scripts/package/build-backend.sh "${VERSION}"
  else
    if ! "${PYTHON:-python3}" -m pip --version >/dev/null 2>&1; then
      "${PYTHON:-python3}" -m ensurepip --upgrade
    fi
    "${PYTHON:-python3}" -m pip install "Pillow>=10.2.0" -q
  fi

  printf '{"sku":"%s","schema_version":1}\n' "${sku}" > desktop/resources/product-sku.json
  local build_sha recovery_dir
  build_sha="$("${PYTHON:-python3}" scripts/package/generate-desktop-build-info.py --version "${VERSION}")"
  export XCAGI_BUILD_SHA="${build_sha}"
  "${PYTHON:-python3}" scripts/package/generate-desktop-resources.py
  recovery_dir="desktop/resources/legacy-macos-recovery/${sku}-$(uname -m | sed 's/x86_64/x64/')"
  "${PYTHON:-python3}" scripts/package/prepare-macos-legacy-recovery.py --sku "${sku}" --arch "$(uname -m | sed 's/x86_64/x64/')" --out "${recovery_dir}"
  "${PYTHON:-python3}" - "${builder_config}" "${recovery_dir#desktop/}" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
p.write_text(p.read_text().replace('publish:\n', f'  - from: {sys.argv[2]}\n    to: legacy-macos-recovery\npublish:\n', 1))
PY

  (cd desktop && npm ci --no-audit --no-fund && bash ../scripts/package/install-electron-with-retry.sh)
  if command -v xattr >/dev/null 2>&1; then xattr -cr desktop/node_modules/electron/dist; fi
  (cd desktop && npm version "${TOOLCHAIN_VERSION}" --no-git-tag-version --allow-same-version)
  if [ "${SKIP_DESKTOP_BUILD:-0}" != "1" ]; then
    (cd desktop && npm run build)
  elif [ ! -f desktop/dist/main.js ]; then
    echo "[err] SKIP_DESKTOP_BUILD=1 but desktop/dist/main.js is missing" >&2
    exit 1
  else
    cp desktop/resources/splash.html desktop/dist/splash.html
  fi
  local artifact_name="XCAGI-${label}-${VERSION}-mac-\${arch}.\${ext}"
  # electron-builder's DMG target downloads an optional dmg-builder bundle at
  # release time. Produce the updater ZIP here, then use macOS' built-in
  # hdiutil for the DMG so an unrelated CDN timeout cannot discard a signed,
  # notarized application build.
  local package_attempt
  local package_ok=0
  for package_attempt in 1 2 3; do
    if (cd desktop && APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64="${mac_notary_private_key}" \
      PATH="${ROOT}/scripts/package/codesign-retry-bin:${PATH}" ./node_modules/.bin/electron-builder --config .electron-builder.release.yml --mac zip --publish never \
      "--config.electronDist=node_modules/electron/dist" \
      "--config.directories.output=${package_stage}" \
      "--config.artifactName=${artifact_name}" \
      "--config.appId=com.xcagi.desktop.enterprise" \
      "--config.publish.url=https://xiu-ci.com/releases/stable/enterprise/" \
      "--config.dmg.title=XCAGI${label}" \
      "--config.extraMetadata.productSku=${sku}"); then
      package_ok=1
      break
    fi
    if [ -e "${XCAGI_NOTARY_STATE_FILE}" ]; then
      echo "[err] preserving original Apple submission and signed staging bundle; refusing upload replay" >&2
      break
    fi
    if [ "${package_attempt}" -lt 3 ]; then
      echo "[warn] macOS signing/package attempt ${package_attempt}/3 failed; retrying after Apple timestamp service cooldown" >&2
      sleep $((package_attempt * 8))
    fi
  done
  if [ "${package_ok}" != "1" ]; then
    rm -f "${builder_config}"
    echo "[err] macOS signing/package failed; inspect the preserved notarization receipt" >&2
    exit 1
  fi
  rm -f "${builder_config}"
  local app_path="${package_stage}/mac-arm64/XCAGI.app"
  if [ ! -d "${app_path}" ]; then
    app_path="$(find "${package_stage}" -maxdepth 2 -type d -name 'XCAGI.app' -print | head -n 1 || true)"
  fi
  if [ -z "${app_path}" ] || [ ! -d "${app_path}" ]; then
    echo "[err] signed macOS application was not produced in ${package_stage}" >&2
    exit 1
  fi
  local artifact_arch
  case "$(uname -m)" in
    arm64) artifact_arch="arm64" ;;
    x86_64) artifact_arch="x64" ;;
    *) artifact_arch="$(uname -m)" ;;
  esac
  # hdiutil on this Mac rejects both spaces and the hyphenated name
  # XCAGI-Enterprise ("could not access /Volumes/XCAGI-Enterprise/XCAGI.app").
  # Keep the public file name, and mount as XCAGIEnterprise.
  local dmg_volume_name="XCAGI${label}"
  if [ -n "${XCAGI_DMG_VOLUME_SUFFIX:-}" ]; then
    dmg_volume_name="${dmg_volume_name}-${XCAGI_DMG_VOLUME_SUFFIX}"
  fi
  APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64="${mac_notary_private_key}" scripts/package/create-mac-dmg.sh \
    "${app_path}" \
    "${package_stage}/XCAGI-${label}-${VERSION}-mac-${artifact_arch}.dmg" \
    "${dmg_volume_name}"
  # Publish only sealed archive artifacts. A loose .app copied back into this
  # Desktop/FileProvider checkout receives com.apple.FinderInfo again almost
  # immediately, which makes codesign reject that copy even though the ZIP and
  # DMG produced from the external staging directory remain valid.
  local staged_file
  for staged_file in "${package_stage}"/*; do
    if [ -f "${staged_file}" ]; then
      ditto --norsrc "${staged_file}" "${out_dir}/$(basename "${staged_file}")"
    fi
  done
  rm -rf "${package_stage}"

  # electron-updater's macOS differential updater consumes the ZIP artifact.
  # A DMG-only latest-mac.yml downloads successfully in a browser but fails in
  # the app with "ZIP file not provided".  Treat a missing ZIP as a release
  # failure instead of publishing a feed that can never be installed.
  local update_artifact
  update_artifact="$(find "${out_dir}" -maxdepth 1 -type f -name "XCAGI-${label}-${VERSION}-mac-*.zip" -print 2>/dev/null | sort | tail -n 1 || true)"
  if [ -z "${update_artifact}" ]; then
    echo "[err] macOS auto-update ZIP was not produced in ${out_dir}" >&2
    exit 1
  fi
  XCAGI_PRODUCT_VERSION="${VERSION}" \
    node scripts/package/generate-update-metadata.mjs "${update_artifact}" "${TOOLCHAIN_VERSION}" mac
  echo "Done: ${out_dir}/"
}

build_installer
