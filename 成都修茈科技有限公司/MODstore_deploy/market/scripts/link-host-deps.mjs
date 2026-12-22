// 让 xc/frontend 与 xc/mods 下的同源源码能解析到市场端 node_modules 中的依赖。
import { existsSync, lstatSync, symlinkSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const marketDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const nodeModules = path.join(marketDir, 'node_modules')
const targets = [
  path.resolve(marketDir, '../../../xc/frontend/node_modules'),
  path.resolve(marketDir, '../../../xc/node_modules'),
]

if (existsSync(nodeModules)) {
  for (const target of targets) {
    try {
      if (existsSync(target)) continue
      try {
        if (lstatSync(target).isSymbolicLink()) continue
      } catch {
        // 目标尚不存在时继续创建软链
      }
      symlinkSync(nodeModules, target, 'dir')
    } catch {
      /* 并发或权限受限时忽略；构建别名仍可覆盖主要入口 */
    }
  }
}
