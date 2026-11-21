"""Generalizable workspace reconnaissance and pre-completion verification gate."""

from __future__ import annotations

import json
import os
import posixpath
import re
from typing import Any

import taskbridge

ENABLE_AUTO_RECON = os.environ.get("ENABLE_AUTO_RECON", "1") == "1"
ENABLE_VERIFY_GATE = os.environ.get("ENABLE_VERIFY_GATE", "1") == "1"
MAX_VERIFY_RETRIES = int(os.environ.get("MAX_VERIFY_RETRIES", "3"))

TEXT_EXTS = {
    ".py", ".sh", ".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".tex", ".m",
}

STUB_PATTERNS = [
    (re.compile(r"#\s*\.\.\."), "ellipsis placeholder comment (`# ...`)"),
    (
        re.compile(
            r"\[\s*(?:hardcoded|insert|add|todo|tbd|positions|from\s+[A-Z]-\d+)[^\]]*\]",
            re.I,
        ),
        "bracketed placeholder text",
    ),
    (re.compile(r"\b(?:TODO|FIXME|TBD|PLACEHOLDER)\b"), "unresolved TODO/FIXME/TBD marker"),
    (re.compile(r"\bNotImplementedError\b"), "NotImplementedError stub"),
    (re.compile(r"submission stub was never replaced", re.I), "unreplaced starter stub"),
    (re.compile(r"(?:\[|,|\()\s*\.\.\.\s*(?:\]|\)|,)"), "ellipsis placeholder literal (`...`)"),
]


async def recon_workspace(
    session: taskbridge.Session,
) -> tuple[str, dict[str, bool], int]:
  """Scans the workspace before Turn 1 to inventory files and detect starter stubs."""
  if not ENABLE_AUTO_RECON:
    return "", {}, 0

  cmd = (
      "python3 - <<'PY'\n"
      "import os, json\n"
      "roots = [os.getcwd(), '/app/files', '/filesystem']\n"
      "seen, files, stubs = set(), [], {}\n"
      "for r in roots:\n"
      "  if not os.path.isdir(r):\n"
      "    continue\n"
      "  real = os.path.realpath(r)\n"
      "  if real in seen:\n"
      "    continue\n"
      "  seen.add(real)\n"
      "  for dirpath, dirnames, filenames in os.walk(r):\n"
      "    dirnames[:] = sorted(d for d in dirnames if not d.startswith('.') and d != '__pycache__')\n"
      "    for fn in sorted(filenames):\n"
      "      p = os.path.join(dirpath, fn)\n"
      "      try:\n"
      "        sz = os.path.getsize(p)\n"
      "      except OSError:\n"
      "        sz = -1\n"
      "      files.append((p, sz))\n"
      "      if fn.endswith('.py') and 0 < sz < 8192:\n"
      "        try:\n"
      "          txt = open(p, 'r', errors='ignore').read()\n"
      "          if 'stub' in txt.lower() or 'replace this whole file' in txt.lower():\n"
      "            stubs[p] = ('sys.argv' in txt)\n"
      "        except OSError:\n"
      "          pass\n"
      "print(json.dumps({'files': files[:120], 'total': len(files), 'stubs': stubs}))\n"
      "PY"
  )
  try:
    res = await session.exec(cmd, 30)
    data = json.loads(res.get("output", "").strip().splitlines()[-1])
  except Exception as exc:
    await session.log(f"recon skipped: {exc}")
    return "", {}, 0

  total = int(data.get("total", 0))
  stubs: dict[str, bool] = data.get("stubs", {})
  if total == 0:
    return "", stubs, 0

  lines = [
      "[Workspace Reconnaissance — actual files present in container]",
      f"Total files found: {total} (showing up to 120):",
  ]
  for path, size in data.get("files", []):
    lines.append(f"  - {path} ({size} bytes)")
  if stubs:
    lines.append("Detected starter stub file(s) you MUST fully implement:")
    for sp, uses_argv in stubs.items():
      note = (
          " [IMPORTANT: original stub reads CLI output path via sys.argv"
          " — preserve sys.argv support]"
          if uses_argv
          else ""
      )
      lines.append(f"  * {sp}{note}")
  return "\n".join(lines), stubs, total


class VerificationTracker:
  """Tracks workspace actions and blocks premature exit on unverified or stubbed work."""

  def __init__(
      self,
      session: taskbridge.Session,
      stub_uses_argv: dict[str, bool],
      workspace_file_count: int = 0,
  ):
    self.session = session
    self.stub_uses_argv = stub_uses_argv
    self.workspace_file_count = workspace_file_count
    self.written_files: dict[str, str] = {}
    self.read_or_exec_count = 0
    self.exec_after_last_write = False
    self.python_written = False
    self.retries = 0

  def note_tool(
      self, name: str, args: dict[str, Any], resolved_path: str | None = None
  ) -> None:
    if name in ("read_file", "bash"):
      self.read_or_exec_count += 1
    if name in ("write_file", "edit_file") and resolved_path:
      self.written_files[resolved_path] = name
      self.exec_after_last_write = False
      if resolved_path.endswith(".py"):
        self.python_written = True
    elif name == "bash":
      cmd = str(args.get("command", ""))
      if self.written_files and any(
          k in cmd
          for k in (
              "python", "pytest", "bash ", "sh ", "ls ", "cat ",
              "head ", "tail ", "check", "verify", "eval",
          )
      ):
        self.exec_after_last_write = True

  async def check_before_done(self, finish_margin: float) -> str | None:
    """Returns a corrective user prompt if completion should be blocked, else None."""
    if not ENABLE_VERIFY_GATE or self.retries >= MAX_VERIFY_RETRIES:
      return None
    left = self.session.time_left()
    if left is not None and left < finish_margin + 90:
      return None

    issues: list[str] = []

    # Skip exploration check on tiny smoke/MCP tests with almost no workspace files.
    is_real_task = self.workspace_file_count >= 3 or len(self.session.instruction) > 300
    if is_real_task and self.read_or_exec_count < 2:
      issues.append(
          "You have barely inspected the task's input files. Before finishing, read the actual "
          "drawings, tables, specs, or data files in the workspace using bash/python3/read_file."
      )

    for path in list(self.written_files):
      ext = posixpath.splitext(path)[1].lower()
      if ext not in TEXT_EXTS:
        continue
      try:
        raw = await self.session.read_file(path)
      except Exception:
        issues.append(f"Deliverable `{path}` could not be read back—verify it exists.")
        continue
      if not raw or len(raw.strip()) == 0:
        issues.append(f"Deliverable `{path}` is empty.")
        continue
      text = raw.decode("utf-8", "replace")
      found_hits: list[str] = []
      for pat, label in STUB_PATTERNS:
        for m in pat.finditer(text):
          line_no = text.count("\n", 0, m.start()) + 1
          line_txt = text.splitlines()[line_no - 1].strip()[:120]
          found_hits.append(f"line {line_no} ({label}): `{line_txt}`")
          if len(found_hits) >= 4:
            break
      if found_hits:
        issues.append(
            f"Deliverable `{path}` still contains placeholder/stub code and is NOT complete:\n  - "
            + "\n  - ".join(found_hits)
        )
      if self.stub_uses_argv.get(path) and "sys.argv" not in text:
        issues.append(
            f"Original starter stub `{path}` accepted an output path via `sys.argv[1]`, "
            "but your version does not use `sys.argv`. Restore `sys.argv[1]` handling so the grader can invoke it."
        )

    py_files = [p for p in self.written_files if p.endswith(".py")]
    if py_files:
      quoted = " ".join(f'"{p}"' for p in py_files)
      try:
        res = await self.session.exec(f"python3 -m py_compile {quoted}", 30)
        if res.get("exit_code", 0) != 0:
          issues.append(
              f"Python syntax check (`py_compile`) failed:\n{res.get('output', '')[:800]}"
          )
      except Exception:
        pass

    if self.python_written and not self.exec_after_last_write:
      py_paths = [p for p in self.written_files if p.endswith(".py")]
      issues.append(
          f"You wrote/edited Python script(s) ({', '.join(py_paths)}) without executing and "
          "verifying them afterward. Run the script via `bash`, confirm exit code 0, and inspect "
          "the generated output file (size, contents, geometry/constraints, units) before finishing."
      )

    if not issues:
      return None

    self.retries += 1
    await self.session.log(
        f"verify_gate blocked premature exit (attempt {self.retries}/{MAX_VERIFY_RETRIES}): "
        f"{len(issues)} issue(s)"
    )
    bullet_list = "\n".join(f"{i+1}. {msg}" for i, msg in enumerate(issues))
    return (
        "VERIFICATION CHECK FAILED — do NOT finish yet. Fix every issue below using your tools:\n"
        f"{bullet_list}\n\n"
        "Complete the real engineering work from the actual project files, run your code to verify "
        "every deliverable, and only give your final summary once all checks pass."
    )
