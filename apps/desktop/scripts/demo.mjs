import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const web = await createServer({ clearScreen: false });
await web.listen();
web.printUrls();

const api = spawn("uv", [
  "run", "--no-project", "--python", ">=3.11",
  "--with", "fastapi", "--with", "httpx", "--with", "uvicorn",
  "python", "-m", "desktop_api", "--demo",
], {
  cwd: fileURLToPath(new URL("../../../", import.meta.url)),
  stdio: "inherit",
});

api.on("error", err => console.error(`启动服务失败，请确认已安装 uv：${err.message}`));
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => api.kill(signal));
}
api.once("close", async (code, signal) => {
  await web.close();
  process.exitCode = signal ? 0 : (code ?? 1);
});
