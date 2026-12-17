import { mkdtempSync, rmdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import process from 'node:process'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// base 用相对路径，保证 GitHub Pages 子路径部署可直接运行
// Vite 5 的 envDir:false 会回退到根目录；每次启动使用独立空目录。
const envDir = mkdtempSync(join(tmpdir(), 'mathcraft-vite-env-'))
process.once('exit', () => rmdirSync(envDir))
export default defineConfig({
  base: './',
  envDir,
  plugins: [react(), tailwindcss()],
  build: {
    rollupOptions: {
      output: {
        onlyExplicitManualChunks: true,
        manualChunks(id) {
          if (id.includes('vite/preload-helper') || id.includes('commonjsHelpers')) return 'runtime'
          if (!id.includes('/node_modules/')) return
          if (/\/node_modules\/(react|react-dom|scheduler)\//.test(id)) return 'react'
          if (id.includes('/@ant-design/pro-components/')) return 'admin-pro'
          if (id.includes('/antd/')) return 'admin-antd'
          if (id.includes('/@ant-design/icons')) return 'admin-icons'
          if (id.includes('/katex/')) return 'katex'
          if (!id.includes('/lucide-react/')) return 'vendor'
        },
      },
    },
  },
  server: {
    host: '127.0.0.1',
    proxy: {
      // 前端所有 /api 请求转发到本地后端（用 127.0.0.1 避免 localhost 解析为 IPv6 连不上）
      '/api': 'http://127.0.0.1:8000',
      // 头像等媒体文件
      '/media': 'http://127.0.0.1:8000',
    },
  },
})
