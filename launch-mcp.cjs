#!/usr/bin/env node
const { spawn } = require("node:child_process");
const path = require("node:path");

if (process.platform !== "win32" || process.arch !== "x64") {
  console.error("This connector requires Windows x64 with Codex MXC support.");
  process.exit(1);
}

const python = path.join(__dirname, "runtime", "python.exe");
const entry = path.join(__dirname, "direct.py");
const child = spawn(python, ["-B", entry, ...process.argv.slice(2)], {
  stdio: "inherit",
  windowsHide: true,
});
child.on("error", (error) => {
  console.error(error.message);
  process.exitCode = 1;
});
child.on("exit", (code) => {
  process.exitCode = code ?? 1;
});
