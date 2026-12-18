/**
 * @smilintux/skmemory
 *
 * SKMemory - universal AI memory system (flat-file truth, SQLite and Postgres search).
 * This is a thin JS bridge to the Python `skmemory` package, which does the
 * real work. Install it first: pip install skmemory
 */

const { spawnSync } = require("child_process");

const VERSION = require("./package.json").version;
const PYTHON_PACKAGE = "skmemory";
const CLI = "skmemory";

function checkInstalled() {
  for (const py of ["python3", "python"]) {
    const r = spawnSync(py, ["-c", "import skmemory"], { stdio: "ignore" });
    if (r.status === 0) return true;
  }
  return false;
}

/**
 * Run the Python CLI and return its stdout. `args` is an array of arguments
 * (preferred) or a whitespace-separated string. No shell is involved, so
 * arguments are never interpreted as shell syntax.
 */
function run(args = []) {
  const argv = Array.isArray(args) ? args : String(args).split(/\s+/).filter(Boolean);
  const r = spawnSync(CLI, argv, { encoding: "utf-8" });
  if (r.error) throw r.error;
  if (r.status !== 0) {
    const err = new Error(`${CLI} exited with ${r.status}: ${(r.stderr || "").trim()}`);
    err.status = r.status;
    err.stdout = r.stdout;
    err.stderr = r.stderr;
    throw err;
  }
  return r.stdout;
}

module.exports = {
  VERSION,
  PYTHON_PACKAGE,
  checkInstalled,
  run,
};
