/**
 * electron-builder afterSign：Developer ID 签名后提交 Apple 公证（notarytool + API Key）。
 */
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { submitOnce } = require('./notary-submission.cjs')

function resolveApiKeyPath(tempDir) {
  const explicit = (process.env.APP_STORE_CONNECT_API_KEY_PATH || '').trim()
  if (explicit && fs.existsSync(explicit)) return explicit
  const keyId = (process.env.APP_STORE_CONNECT_API_KEY_ID || '').trim()
  const homeP8 = path.join(
    os.homedir(),
    '.appstoreconnect/private_keys',
    `AuthKey_${keyId}.p8`,
  )
  if (keyId && fs.existsSync(homeP8)) return homeP8
  const b64 = (process.env.APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64 || '').trim()
  if (b64 && keyId) {
    const target = path.join(tempDir, 'AuthKey.p8')
    fs.writeFileSync(target, Buffer.from(b64, 'base64'), { mode: 0o600 })
    return target
  }
  return ''
}

exports.default = async function afterSign(context) {
  if (context.electronPlatformName !== 'darwin') return

  // @electron/notarize >= 3 is ESM-only. Keep electron-builder's CommonJS
  // afterSign entrypoint, but load the notarization client dynamically.
  const { notarize } = await import('@electron/notarize')

  const appName = context.packager.appInfo.productFilename
  const appPath = `${context.appOutDir}/${appName}.app`
  const apiKeyId = (process.env.APP_STORE_CONNECT_API_KEY_ID || '').trim()
  const apiIssuer = (process.env.APP_STORE_CONNECT_API_ISSUER_ID || '').trim()
  const appleId = (process.env.APPLE_ID || '').trim()
  const appleIdPassword = (
    process.env.APPLE_APP_SPECIFIC_PASSWORD || process.env.APPLE_ID_PASSWORD || ''
  ).trim()
  const teamId = (process.env.APPLE_TEAM_ID || process.env.IOS_TEAM_ID || '').trim()

  const submit = (fn, credentials) => submitOnce({
    submit: fn, appPath, credentials,
    stateFile: process.env.XCAGI_NOTARY_STATE_FILE,
    sourceSha: process.env.XCAGI_BUILD_SHA,
    version: process.env.XCAGI_PRODUCT_VERSION || context.packager.appInfo.version,
  })

  if (apiKeyId && apiIssuer) {
    const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcagi-notary-'))
    try {
      const apiKeyPath = resolveApiKeyPath(tempDir)
      if (apiKeyPath) {
        console.log(`[notarize] notarytool via API key for ${appPath}`)
        await submit(() =>
          notarize({
            tool: 'notarytool',
            appPath,
            appleApiKey: apiKeyPath,
            appleApiKeyId: apiKeyId,
            appleApiIssuer: apiIssuer,
          }),
          { key: apiKeyPath, keyId: apiKeyId, issuer: apiIssuer },
        )
        console.log('[notarize] done (API key)')
        return
      }
    } finally {
      fs.rmSync(tempDir, { recursive: true, force: true })
    }
  }

  if (appleId && appleIdPassword && teamId) {
    console.log(`[notarize] notarytool via Apple ID for ${appPath}`)
    await submit(() =>
      notarize({
        tool: 'notarytool',
        appPath,
        appleId,
        appleIdPassword,
        teamId,
      }),
    )
    console.log('[notarize] done (Apple ID)')
    return
  }

  if (process.env.CI) {
    throw new Error(
      '[notarize] CI build requires Apple notarization secrets; set APP_STORE_CONNECT_API_KEY_ID + APP_STORE_CONNECT_API_ISSUER_ID + APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64, or APPLE_ID + APPLE_APP_SPECIFIC_PASSWORD + APPLE_TEAM_ID',
    )
  }
  console.log(
    '[notarize] skipped (local build): set APP_STORE_CONNECT_API_KEY_* or APPLE_ID + APPLE_APP_SPECIFIC_PASSWORD + APPLE_TEAM_ID to enable',
  )
}
