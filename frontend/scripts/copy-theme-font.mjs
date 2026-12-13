import { copyFile, mkdir, stat } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const DEFAULT_SOURCE = '/opt/webapp/ai_ops/static/css/AlimamaDaoLiTi-Regular.woff2'
const FONT_FILE = 'AlimamaDaoLiTi-Regular.woff2'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const source = process.env.PADDLEOCR_UI_FONT || DEFAULT_SOURCE
const targetDir = path.join(root, 'public', 'fonts')
const target = path.join(targetDir, FONT_FILE)

if (!existsSync(source)) {
  console.warn(`[font] 未找到 ${source}，跳过刀隶体注入（品牌名回退系统字体）`)
  process.exit(0)
}

await mkdir(targetDir, { recursive: true })
await copyFile(source, target)

const { size } = await stat(target)
console.log(`[font] 已注入 ${FONT_FILE}（${size} 字节）`)
