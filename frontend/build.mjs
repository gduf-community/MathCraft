import { mkdirSync } from 'node:fs'
import process from 'node:process'
import { fileURLToPath, URL } from 'node:url'

// Windows 上 esbuild 通过临时文件传递大块代码，系统临时目录可能拒绝删除。
if (process.platform === 'win32') {
  const temp = fileURLToPath(new URL('./node_modules/.cache/mathcraft-build/', import.meta.url))
  mkdirSync(temp, { recursive: true })
  process.env.TEMP = temp
  process.env.TMP = temp
}

const { build } = await import('vite')
await build()
