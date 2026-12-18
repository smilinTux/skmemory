#!/usr/bin/env node
/**
 * CLI bridge: forwards every argument, unchanged and without a shell, to the
 * Python `skmemory` CLI (pip install skmemory).
 * Usage: skmemory-js --help
 */

const { spawnSync } = require("child_process");

const r = spawnSync("skmemory", process.argv.slice(2), { stdio: "inherit" });
if (r.error) {
  if (r.error.code === "ENOENT") {
    console.error("skmemory not found on PATH. Install the Python package: pip install skmemory");
    process.exit(127);
  }
  throw r.error;
}
process.exit(r.status === null ? 1 : r.status);
