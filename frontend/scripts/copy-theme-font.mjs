import { copyFile, mkdir, rm, stat } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const DEFAULT_SOURCE = '/opt/webapp/ai_ops/static/css/AlimamaDaoLiTi-Regular.woff2'
const FONT_FILE = 'AlimamaDaoLiTi-Regular.woff2'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const source = process.env.PADDLEOCR_UI_FONT || DEFAULT_SOURCE
// 测试可通过 PADDLEOCR_UI_FONT_DIR 指向临时目录，避免写真实构建输入。
const targetDir = path.resolve(
  process.env.PADDLEOCR_UI_FONT_DIR || path.join(root, 'public', 'fonts'),
)
const target = path.join(targetDir, FONT_FILE)

if (!existsSync(source)) {
  console.warn(`[font] 未找到 ${source}，跳过刀隶体注入（品牌名回退系统字体）`)
  if (existsSync(target)) {
    await rm(target, { force: true })
    console.warn(`[font] 已移除旧目标字体 ${target}，确保构建回退系统字体`)
  }
  process.exitCode = 0
} else {
  await mkdir(targetDir, { recursive: true })
  await copyFile(source, target)

  const { size } = await stat(target)
  console.log(`[font] 已注入 ${FONT_FILE}（${size} 字节）`)
}
