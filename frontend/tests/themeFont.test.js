import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const FRONTEND_ROOT = fileURLToPath(new URL('..', import.meta.url))
const FONT_FILE = 'AlimamaDaoLiTi-Regular.woff2'
const DEFAULT_SOURCE = `/opt/webapp/ai_ops/static/css/${FONT_FILE}`

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const readJson = (relativePath) => JSON.parse(readSource(relativePath))

const collectFontDisplayConsumers = (dir) => {
  const consumers = []
  for (const entry of readdirSync(dir, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile() || !/\.(vue|css|js)$/.test(entry.name)) {
      continue
    }
    const absolute = path.join(entry.parentPath, entry.name)
    const source = readFileSync(absolute, 'utf8')
    if (source.includes('var(--ocr-font-display)')) {
      consumers.push(path.relative(FRONTEND_ROOT, absolute).split(path.sep).join('/'))
    }
  }
  return consumers.sort()
}

test('构建期注入脚本读取 PADDLEOCR_UI_FONT、默认源与目标路径', () => {
  const scriptPath = fileURLToPath(
    new URL(`../scripts/copy-theme-font.mjs`, import.meta.url),
  )
  assert.equal(existsSync(scriptPath), true, '缺少 scripts/copy-theme-font.mjs')

  const source = readFileSync(scriptPath, 'utf8')
  assert.ok(source.includes('PADDLEOCR_UI_FONT'), '脚本未读取 PADDLEOCR_UI_FONT')
  assert.ok(source.includes('PADDLEOCR_UI_FONT_DIR'), '脚本未支持 PADDLEOCR_UI_FONT_DIR 目标目录覆盖')
  assert.ok(source.includes(DEFAULT_SOURCE), '脚本默认源路径不符合约定')
  assert.ok(source.includes(FONT_FILE), '脚本目标文件名不符合约定')
  assert.ok(source.includes("'fonts'"), '脚本未写入 public/fonts 目录')
  // 源缺失必须 fail-open：打印警告并保持退出码 0，不阻塞 dev/build。
  assert.match(source, /existsSync\(/)
  assert.match(source, /process\.exitCode\s*=\s*0/)
  assert.equal(/process\.exit\(/.test(source), false, '不应调用 process.exit() 提前终止模块')
})

test('package.json 声明 Node >=20.12', () => {
  const { engines } = readJson('../package.json')
  assert.equal(typeof engines?.node, 'string', 'package.json 缺少 engines.node')
  assert.match(engines.node, />=\s*20\.12/, 'Node 最低版本必须为 >=20.12（Dirent.parentPath）')
})

test('predev 与 prebuild 在 prepare-pdfjs 之后执行字体注入', () => {
  const { scripts } = readJson('../package.json')

  for (const name of ['predev', 'prebuild']) {
    const command = scripts[name]
    assert.equal(typeof command, 'string', `package.json 缺少 ${name}`)
    const pdfjsIndex = command.indexOf('prepare-pdfjs.mjs')
    const fontIndex = command.indexOf('copy-theme-font.mjs')
    assert.ok(pdfjsIndex >= 0, `${name} 未执行 prepare-pdfjs.mjs`)
    assert.ok(fontIndex >= 0, `${name} 未执行 copy-theme-font.mjs`)
    assert.ok(pdfjsIndex < fontIndex, `${name} 中字体注入必须在 prepare-pdfjs 之后`)
  }
})

test('.gitignore 忽略 frontend/public/fonts/ 且保留既有 .fonts/', () => {
  const gitignore = readSource('../../.gitignore')

  assert.match(gitignore, /^frontend\/public\/fonts\/$/m)
  assert.match(gitignore, /^\.fonts\/$/m)
})

test('源字体缺失时脚本打印警告、清理旧目标并以 0 退出', () => {
  const tempRoot = mkdtempSync(path.join(tmpdir(), 'ocr-theme-font-missing-'))
  const targetDir = path.join(tempRoot, 'fonts')
  const staleTarget = path.join(targetDir, FONT_FILE)
  mkdirSync(targetDir, { recursive: true })
  writeFileSync(staleTarget, 'stale-font-bytes')

  try {
    const result = spawnSync(process.execPath, ['scripts/copy-theme-font.mjs'], {
      cwd: FRONTEND_ROOT,
      encoding: 'utf8',
      env: {
        ...process.env,
        PADDLEOCR_UI_FONT: path.join(tempRoot, `missing-${Date.now()}.woff2`),
        PADDLEOCR_UI_FONT_DIR: targetDir,
      },
    })

    assert.equal(result.status, 0, '源字体缺失时不得阻塞构建')
    assert.match(`${result.stdout}${result.stderr}`, /未找到|跳过/)
    assert.equal(existsSync(staleTarget), false, '源缺失时必须删除旧目标字体，确保回退系统字体')
  } finally {
    rmSync(tempRoot, { recursive: true, force: true })
  }
})

test('源字体存在时按字节复制到 PADDLEOCR_UI_FONT_DIR', () => {
  const tempRoot = mkdtempSync(path.join(tmpdir(), 'ocr-theme-font-'))
  const tempSource = path.join(tempRoot, FONT_FILE)
  const targetDir = path.join(tempRoot, 'fonts')
  const payload = Buffer.from('wOF2-theme-font-contract-payload')
  writeFileSync(tempSource, payload)

  try {
    const result = spawnSync(process.execPath, ['scripts/copy-theme-font.mjs'], {
      cwd: FRONTEND_ROOT,
      encoding: 'utf8',
      env: {
        ...process.env,
        PADDLEOCR_UI_FONT: tempSource,
        PADDLEOCR_UI_FONT_DIR: targetDir,
      },
    })

    const target = path.join(targetDir, FONT_FILE)
    assert.equal(result.status, 0)
    assert.equal(existsSync(target), true, '未生成目标字体')
    assert.deepEqual(readFileSync(target), payload)
    assert.ok(
      result.stdout.includes(String(payload.length)),
      '脚本应打印复制后的字节数',
    )
  } finally {
    rmSync(tempRoot, { recursive: true, force: true })
  }
})

test('品牌名使用 --ocr-font-display 且未扩散到正文/表格/表单', () => {
  const style = readSource('../src/style.css')

  assert.match(
    style,
    /@font-face\s*{[^}]*font-family:\s*'AlimamaDaoLiTi'/s,
    'style.css 缺少刀隶体 @font-face',
  )
  assert.match(
    style,
    /--ocr-font-display:\s*'AlimamaDaoLiTi',/,
    '--ocr-font-display 首项必须是 AlimamaDaoLiTi',
  )

  const mainView = readSource('../src/views/MainView.vue')
  const brandRule = mainView.match(/\.app-brand\s*{([^}]*)}/)
  assert.ok(brandRule, 'MainView.vue 缺少 .app-brand 规则')
  assert.match(
    brandRule[1],
    /font-family:\s*var\(--ocr-font-display\)/,
    '.app-brand 必须使用 var(--ocr-font-display)',
  )

  assert.match(
    mainView,
    /<el-tabs[^>]*class="app-nav"/,
    '顶部主导航 el-tabs 必须带 app-nav class',
  )
  assert.match(
    mainView,
    /\.app-nav\s+:deep\(\.el-tabs__item\)\s*\{[^}]*font-family:\s*var\(--ocr-font-display\)[^}]*font-weight:\s*400/,
    '.app-nav 的 el-tabs__item 必须使用展示字体且 weight 400',
  )

  assert.deepEqual(
    collectFontDisplayConsumers(fileURLToPath(new URL('../src', import.meta.url))),
    ['src/views/MainView.vue'],
    '展示字体只允许品牌名/顶部导航使用',
  )
})
