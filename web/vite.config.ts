import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // 网关端口与后端保持一致；如需改动，设环境变量 VITE_API_PORT 即可，不必再改代码
  const env = loadEnv(mode, process.cwd(), '')
  const apiPort = env.VITE_API_PORT || '23851'

  return {
    plugins: [react()],
    base: './', // 确保构建出的 HTML 采用相对路径引入 JS/CSS
    server: {
      port: 8899,
      strictPort: true,
      host: '127.0.0.1',
      proxy: {
        '/api': {
          target: `http://127.0.0.1:${apiPort}`,
          changeOrigin: true,
          ws: true // WebSocket 也走代理，前端就不用再硬编码 ws 端口
        }
      }
    }
  }
})
