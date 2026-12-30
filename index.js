// DSH Host plugin: expose the local Youzan course downloader as two model tools.
//
// The Python helper does all network / WeChat-cookie / HLS work. This file is
// dependency-free: it only uses Node built-ins and the `ctx.tools` Host service.

import { spawn } from 'node:child_process'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'

export const name = 'youzan-course-downloader'
export const inject = ['tools']

const HERE = path.dirname(fileURLToPath(import.meta.url))
const CLI = path.join(HERE, 'python', 'youzan_course_dl.py')
const PYTHON_ENV = {
  ...process.env,
  PYTHONIOENCODING: 'utf-8',
  PYTHONUTF8: '1',
}

function pythonCommands() {
  const commands = []
  if (process.env.YOUZAN_DOWNLOADER_PYTHON) commands.push([process.env.YOUZAN_DOWNLOADER_PYTHON, []])
  commands.push(['python', []], ['python3', []], ['py', ['-3']])
  return commands
}

function runOne(command, prefix, args, signal) {
  return new Promise((resolve) => {
    let child
    try {
      child = spawn(command, [...prefix, ...args], {
        cwd: process.cwd(),
        env: PYTHON_ENV,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch (error) {
      resolve({ spawnError: error, code: null, stdout: '', stderr: '' })
      return
    }
    let stdout = ''
    let stderr = ''
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk) => { stdout += chunk })
    child.stderr.on('data', (chunk) => { stderr += chunk })
    const onAbort = () => {
      try {
        if (child.pid) {
          if (process.platform === 'win32') {
            spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
              windowsHide: true,
              stdio: 'ignore',
            })
          } else {
            child.kill('SIGTERM')
          }
        }
      } catch {
        // Best effort; the tool call is already being cancelled.
      }
    }
    if (signal) {
      if (signal.aborted) onAbort()
      else signal.addEventListener('abort', onAbort, { once: true })
    }
    child.on('error', (error) => {
      resolve({ spawnError: error, code: null, stdout, stderr })
    })
    child.on('close', (code) => {
      if (signal) signal.removeEventListener('abort', onAbort)
      resolve({ code, stdout, stderr, spawnError: null })
    })
  })
}

function parseJsonOutput(stdout) {
  const text = String(stdout || '').trim()
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    // Be tolerant of an incidental warning line on stdout.
    const lines = text.split(/\r?\n/).filter((line) => line.trim().startsWith('{'))
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      try { return JSON.parse(lines[i]) } catch { /* keep looking */ }
    }
    return null
  }
}

function failureMessage(result, parsed) {
  if (parsed && typeof parsed.error === 'string' && parsed.error) return parsed.error
  if (parsed && Array.isArray(parsed.failed) && parsed.failed.length) {
    return 'Download failed for: ' + parsed.failed
      .map((item) => `${item.title || item.number}: ${item.error || 'unknown error'}`)
      .join('; ')
  }
  const stderr = String(result.stderr || '').trim()
  if (stderr) return stderr.slice(-1600)
  if (result.spawnError) return String(result.spawnError.message || result.spawnError)
  return `youzan_course_dl exited with code ${result.code}`
}

async function runCli(args, signal) {
  let last = null
  for (const [command, prefix] of pythonCommands()) {
    const result = await runOne(command, prefix, [CLI, ...args], signal)
    if (result.spawnError && ['ENOENT', 'EACCES'].includes(result.spawnError.code)) continue
    if (result.code === 9009) continue // Windows Store alias saying "Python was not found"
    last = result
    break
  }
  if (!last) throw new Error('Python 3 was not found. Install Python and run: pip install -r requirements.txt')
  const parsed = parseJsonOutput(last.stdout)
  if (last.code === 0 && parsed && parsed.ok !== false) return parsed
  throw new Error(failureMessage(last, parsed))
}

function requireUrl(value) {
  if (typeof value !== 'string' || !value.trim()) {
    throw new Error('url is required (the Youzan course link copied from WeChat)')
  }
  return value.trim()
}

function requireOptionalPath(value, label) {
  if (value === undefined || value === null || value === '') return undefined
  if (typeof value !== 'string') throw new Error(`${label} must be a string path`)
  return value
}

function numberListToCli(value) {
  if (value === undefined || value === null) return undefined
  if (typeof value === 'string' && /^\s*\d+(\s*[-,]\s*\d+)*\s*$/.test(value)) return value.replace(/\s+/g, '')
  if (!Array.isArray(value) || value.some((n) => !Number.isInteger(n) || n < 1)) {
    throw new Error('lessons must be an array of positive integers, e.g. [1, 2, 5]')
  }
  return value.join(',')
}

function renderList(value) {
  const lines = []
  const course = value.course || {}
  lines.push(`${course.title || '(untitled course)'}`)
  lines.push(`已购凭证：${course.owned ? '有效' : '未检测到（请用购买课程的微信账号在微信里打开课程后重试）'}`)
  for (const item of value.items || []) {
    const parts = [String(item.number).padStart(2, '0'), item.title]
    if (item.kind === 'video') {
      parts.push(`视频 ${item.durationSec != null ? formatDuration(item.durationSec) : ''}`.trim())
    } else if (item.kind === 'document') {
      const name = (item.documents || []).map((d) => d.name).join(', ')
      parts.push(`文档 ${name}`)
    } else {
      parts.push(item.kind)
    }
    if (!item.owned) parts.push('未购/不可下载')
    lines.push(parts.join(' | '))
  }
  lines.push('')
  lines.push('用 youzan_course_download 的 lessons 参数（这些编号）选择要下载的条目；省略 lessons 则下载全部。')
  return [{ type: 'text', text: lines.join('\n') }]
}

function formatDuration(seconds) {
  const n = Number(seconds)
  if (!Number.isFinite(n)) return ''
  const h = Math.floor(n / 3600)
  const m = Math.floor((n % 3600) / 60)
  const s = Math.round(n % 60)
  return h > 0
    ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
    : `${m}:${String(s).padStart(2, '0')}`
}

function renderDownload(value) {
  const lines = []
  lines.push(`目录：${value.outDir}`)
  lines.push(`新下载 ${value.downloaded?.length || 0} 个；跳过 ${value.skipped?.length || 0} 个；失败 ${value.failed?.length || 0} 个。`)
  for (const d of value.downloaded || []) {
    lines.push(`  ✓ ${d.path}${d.durationSec != null ? ` (${formatDuration(d.durationSec)})` : ''}`)
  }
  for (const s of value.skipped || []) {
    lines.push(`  = ${s.path || s.title}${s.reason ? ` — ${s.reason}` : ''}`)
  }
  for (const f of value.failed || []) lines.push(`  ✗ ${f.title}: ${f.error}`)
  return [{ type: 'text', text: lines.join('\n') }]
}

const COOKIE_FILE_PARAM = {
  type: 'string',
  description: '可选：JSON 文件里的 youzan Cookie（[...] 或 {"cookies":[...]}）。不填则自动读取本机已登录的微信 Windows 4 浏览器会话。',
}

export function apply(ctx) {
  const listTool = {
    name: 'youzan_course_list',
    host: 'independent',
    description:
      '列出一个已购买的有赞（Youzan）知识店铺课程的目录。适用于从微信公众号课程页复制的 shop*.youzan.com/wscvis/... 链接；' +
      '自动使用本机已登录的微信 Windows 4 会话确认已购权限。只列出条目（编号、标题、时长、是否可下载），不下载文件。' +
      '下载前先调用本工具获取 lessons 编号。不要用它访问未购买的内容。',
    parameters: {
      type: 'object',
      properties: {
        url: { type: 'string', description: '从微信课程页复制的完整 youzan.com 课程链接（例如 https://shop123.youzan.com/wscvis/knowledge/index?kdt_id=...&p=columnshow&alias=...）。' },
        cookieFile: COOKIE_FILE_PARAM,
      },
      required: ['url'],
      additionalProperties: false,
    },
    timeoutMs: 180000,
    output: { schema: { type: 'object' }, render: (_args, value) => renderList(value) },
    async execute(args, exec) {
      const url = requireUrl(args?.url)
      const cliArgs = ['--json', 'list', url]
      const cookieFile = requireOptionalPath(args?.cookieFile, 'cookieFile')
      if (cookieFile) cliArgs.push('--cookie-file', cookieFile)
      return await runCli(cliArgs, exec?.signal)
    },
    isConcurrencySafe: () => true,
    presentCall: (args) => ({ card: 'generic', title: '查看有赞课程目录', kind: 'read', rawInput: args }),
  }

  const downloadTool = {
    name: 'youzan_course_download',
    host: 'independent',
    description:
      '下载已购买的有赞（Youzan）知识店铺课程视频和讲义到本机。使用本机已登录的微信 Windows 4 会话的已购权限，' +
      '获取与微信内播放相同的 HLS 视频流，用 ffmpeg 无损封装为 MP4（H.264/AAC）并做时长校验；讲义 PDF 也会一并保存。' +
      '长时间运行。先用 youzan_course_list 查看 lessons 编号，再用 lessons 选择条目；省略则下载全部已购的可下载条目。' +
      '仅用于你本人已购内容的离线学习。若未检测到已购权限会报错而不下载。',
    parameters: {
      type: 'object',
      properties: {
        url: { type: 'string', description: '从微信课程页复制的完整 youzan.com 课程链接。' },
        outputDir: { type: 'string', description: '输出文件夹的绝对路径；省略时写入当前目录的 youzan-course-downloads/<课程名>。' },
        lessons: { type: 'array', items: { type: 'integer' }, description: '要下载的条目编号（youzan_course_list 的 number），如 [1,2,3]；省略则下载全部。' },
        cookieFile: COOKIE_FILE_PARAM,
      },
      required: ['url'],
      additionalProperties: false,
    },
    timeoutMs: 30 * 60 * 1000,
    output: { schema: { type: 'object' }, render: (_args, value) => renderDownload(value) },
    async execute(args, exec) {
      const url = requireUrl(args?.url)
      const cliArgs = ['--json', 'download', url]
      const outputDir = requireOptionalPath(args?.outputDir, 'outputDir')
      if (outputDir) cliArgs.push('--out', outputDir)
      const lessons = numberListToCli(args?.lessons)
      if (lessons) cliArgs.push('--only', lessons)
      const cookieFile = requireOptionalPath(args?.cookieFile, 'cookieFile')
      if (cookieFile) cliArgs.push('--cookie-file', cookieFile)
      return await runCli(cliArgs, exec?.signal)
    },
    isConcurrencySafe: () => false,
    presentCall: (args) => ({ card: 'generic', title: '下载有赞课程', kind: 'execute', rawInput: args }),
  }

  ctx.tools.register(listTool)
  ctx.tools.register(downloadTool)
}
