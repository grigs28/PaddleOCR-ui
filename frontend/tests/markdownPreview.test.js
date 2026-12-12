import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

// MarkdownPreview 是 SFC，Node 侧不做完整挂载；这里锁定 Task 3 的关键接线：
// 仅 legacy 大结果分块、逐段消毒、逐帧追加、取消键和复制/下载契约不变。
const componentSource = readFileSync(
  fileURLToPath(new URL('../src/components/MarkdownPreview.vue', import.meta.url)),
  'utf8',
)

test('分块条件只接受 md + legacy + 超阈值结果', () => {
  assert.match(componentSource, /isChunkedMarkdownResult\(props\.result/)
  assert.match(componentSource, /viewMode:\s*viewMode\.value/)
  assert.match(componentSource, /mode:\s*props\.mode/)
  assert.match(componentSource, /isChunkedMarkdown\s*=\s*computed/)
})

test('使用整篇解析计划和逐段渲染消毒，不拼接 token 文本', () => {
  assert.match(componentSource, /buildMarkdownChunkPlan\(md,\s*source/)
  assert.match(componentSource, /renderMarkdownChunk\(md,\s*plan\.chunks\[index\]/)
  assert.match(componentSource, /references:\s*plan\.references/)
  // 分段渲染器必须在调度器回调里逐段执行，而不是首帧整篇 md.render
  assert.match(componentSource, /createChunkRenderScheduler/)
})

test('取消键包含 taskId、viewMode 和 result 版本', () => {
  const match = /shouldContinue:\s*\(\)\s*=>\s*\(([\s\S]*?)\)\s*,?\s*\n\s*\}/.exec(componentSource)
  assert.ok(match, '未找到 shouldContinue 取消键')
  assert.match(match[1], /props\.taskId/)
  assert.match(match[1], /viewMode\.value/)
  assert.match(match[1], /resultVersion\.value/)
  assert.match(componentSource, /watch\(\s*\(\)\s*=>\s*props\.result/)
})

test('首屏外段使用 content-visibility，首段不应用', () => {
  assert.match(
    componentSource,
    /:class="\{\s*'markdown-chunk--deferred':\s*chunkIndex\s*>\s*0\s*\}"/,
  )
  assert.match(componentSource, /content-visibility:\s*auto/)
  assert.match(componentSource, /contain-intrinsic-size:\s*auto/)
})

test('复制和下载仍使用原始完整 Markdown，不伪造分页', () => {
  assert.match(componentSource, /return props\.result \|\| ''/)
  assert.match(componentSource, /v-else v-html="renderedHtml"/)
  assert.equal(/markdown-chunk[^]*pagination/i.test(componentSource), false)
})

test('MinerU 块视图不再被禁用，可视化仍只用于 PP lines', () => {
  assert.equal(/isMineru/.test(componentSource), false, '不得保留只针对 MinerU 的禁用')

  const blocks = /const showBlocksTab = computed\(\(\) => ([\s\S]*?)\)\n/.exec(componentSource)
  assert.ok(blocks, '未找到 showBlocksTab')
  assert.match(blocks[1], /props\.mode === 'blocks'/)
  assert.match(blocks[1], /props\.pages\.length > 0/)
  assert.equal(/mineru/i.test(blocks[1]), false)

  const visual = /const showVisualTab = computed\(\(\) => ([\s\S]*?)\)\n/.exec(componentSource)
  assert.ok(visual, '未找到 showVisualTab')
  assert.match(visual[1], /props\.mode === 'lines'/)
  assert.equal(/mineru/i.test(visual[1]), false)
})

test('MinerU 块内容仍经 MarkdownIt + sanitizeHtml 渲染（含表格 HTML）', () => {
  const render = /html:\s*sanitizeHtml\(md\.render\(block\.content \|\| ''\)\)/.exec(componentSource)
  assert.ok(render, '块内容必须使用 MarkdownIt 渲染后消毒')
  assert.match(componentSource, /v-else-if="viewMode === 'blocks'"/)
  assert.match(componentSource, /block\.label !== 'text'/)
})
