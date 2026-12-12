import { cp, mkdir, rm } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const sourceRoot = path.join(root, 'node_modules', 'pdfjs-dist')
const targetRoot = path.join(root, 'public', 'pdfjs')
const resources = ['cmaps', 'standard_fonts', 'wasm']

if (!existsSync(sourceRoot)) {
  console.warn('[pdfjs] 未找到 pdfjs-dist，跳过资源同步')
  process.exit(0)
}

for (const name of resources) {
  const source = path.join(sourceRoot, name)
  if (!existsSync(source)) {
    console.warn(`[pdfjs] 缺少 ${source}，跳过`)
    continue
  }
  const target = path.join(targetRoot, name)
  await rm(target, { recursive: true, force: true })
  await mkdir(target, { recursive: true })
  await cp(source, target, { recursive: true })
}

console.log('[pdfjs] cMap / standard_fonts / wasm 已同步到 frontend/public/pdfjs')
