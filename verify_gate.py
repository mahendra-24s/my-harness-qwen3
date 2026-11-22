"""Generalizable workspace reconnaissance, loop guard, and pre-completion gate."""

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

DELIVERABLE_RE = re.compile(
    r"(?:^|[\s`\"'(])("
    r"(?:(?:/app/files|/filesystem)/[^\s`\"'()]+/)?"
    r"(?:output|submission)/[A-Za-z0-9_.-]+\.(?:zip|py|ifc|xlsx|docx|pdf|csv|json|md|dxf|txt)"
    r")(?=$|[\s`\"'),.:;])"
)


def extract_expected_deliverables(instruction: str, workdir: str) -> list[str]:
  """Extracts explicit deliverable paths under output/ or submission/ from task instructions."""
  found: list[str] = []
  seen: set[str] = set()
  for m in DELIVERABLE_RE.finditer(instruction or ""):
    raw = m.group(1).strip()
    low = raw.lower()
    if "template" in low or "/archive/" in low:
      continue
    resolved = raw if raw.startswith("/") else posixpath.normpath(posixpath.join(workdir, raw))
    if resolved not in seen:
      seen.add(resolved)
      found.append(resolved)
  return found


async def recon_workspace(
    session: taskbridge.Session,
) -> tuple[str, dict[str, bool], int, list[str]]:
  """Scans workspace files, starter stubs, and installed Python/CLI tools before Turn 1."""
  if not ENABLE_AUTO_RECON:
    return "", {}, 0, []

  cmd = (
      "python3 - <<'PY'\n"
      "import importlib.util, json, os, shutil, sys\n"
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
      "probe_pkgs = [\n"
      "  'openpyxl', 'pandas', 'numpy', 'scipy', 'xlsxwriter', 'xlrd',\n"
      "  'pypdf', 'pypdf2', 'pdfplumber', 'fitz', 'pdfminer',\n"
      "  'docx', 'pptx', 'ezdxf', 'ifcopenshell', 'matplotlib', 'PIL', 'yaml', 'lxml',\n"
      "]\n"
      "pkgs = [p for p in probe_pkgs if importlib.util.find_spec(p) is not None]\n"
      "probe_bins = ['python3', 'pdftotext', 'pdfinfo', 'zip', 'unzip', 'soffice', 'libreoffice', 'jq']\n"
      "bins = [b for b in probe_bins if shutil.which(b)]\n"
      "print(json.dumps({\n"
      "  'cwd': os.getcwd(), 'python': sys.executable,\n"
      "  'files': files[:120], 'total': len(files), 'stubs': stubs,\n"
      "  'pkgs': pkgs, 'bins': bins,\n"
      "}))\n"
      "PY"
  )
  try:
    res = await session.exec(cmd, 30)
    data = json.loads(res.get("output", "").strip().splitlines()[-1])
  except Exception as exc:
    await session.log(f"recon skipped: {exc}")
    return "", {}, 0, []

  total = int(data.get("total", 0))
  stubs: dict[str, bool] = data.get("stubs", {})
  pkgs: list[str] = data.get("pkgs", [])
  bins: list[str] = data.get("bins", [])
  if total == 0:
    return "", stubs, 0, pkgs

  lines = [
      "[Workspace Reconnaissance — actual files and environment in container]",
      f"Working directory: {data.get('cwd')} (bash already starts here; do NOT wrap commands in `/bin/bash -c \"cd ...\"`).",
      f"Installed Python packages: {', '.join(pkgs) if pkgs else '(standard library only: csv, json, zipfile, xml, math)'}",
      f"Installed CLI tools: {', '.join(bins) if bins else '(standard coreutils)'}",
      "Tip: For multi-line Python or binary files (.xlsx/.pdf/.dxf/.docx/.zip), use `write_file` to save a `.py` script (e.g. `/tmp/work.py`) and run `python3 /tmp/work.py` via `bash`. Never invoke `write_file`/`edit_file`/`read_file` inside `bash`.",
      f"Total files found: {total} (showing up to 120):",
  ]
  for path, size in data.get("files", []):
    lines.append(f"  - {path} ({size} bytes)")
  if stubs:
    lines.append("Detected starter stub file(s) you MUST fully implement:")
    for sp, uses_argv in stubs.items():
      note = (
          " [IMPORTANT: original stub reads CLI output path via sys.argv — preserve sys.argv support]"
          if uses_argv
          else ""
      )
      lines.append(f"  * {sp}{note}")
  return "\n".join(lines), stubs, total, pkgs


class VerificationTracker:
  """Tracks actions, breaks tool-call loops, injects error hints, and verifies deliverables."""

  def __init__(
      self,
      session: taskbridge.Session,
      stub_uses_argv: dict[str, bool],
      workspace_file_count: int = 0,
      available_pkgs: list[str] | None = None,
  ):
    self.session = session
    self.stub_uses_argv = stub_uses_argv
    self.workspace_file_count = workspace_file_count
    self.available_pkgs = available_pkgs or []
    self.expected_deliverables = extract_expected_deliverables(
        session.instruction, session.workdir
    )
    self.written_files: dict[str, str] = {}
    self.read_or_exec_count = 0
    self.exec_after_last_write = False
    self.python_written = False
    self.retries = 0
    self.recent_calls: list[tuple[str, str]] = []

  @staticmethod
  def _signature(name: str, args: dict[str, Any]) -> tuple[str, str]:
    if name == "bash":
      cmd = " ".join(str(args.get("command", "")).split())
      return (name, cmd)
    return (name, json.dumps(args, sort_keys=True)[:300])

  def check_duplicate(self, name: str, args: dict[str, Any]) -> str | None:
    """Blocks execution when the model repeats the exact same tool call without intervening edits."""
    sig = self._signature(name, args)
    consec = 0
    for prev in reversed(self.recent_calls):
      if prev == sig:
        consec += 1
      else:
        break
    recent_total = sum(1 for prev in self.recent_calls[-8:] if prev == sig)
    if consec >= 2 or recent_total >= 3:
      self.recent_calls.append(sig)
      return (
          "[HARNESS LOOP GUARD — EXECUTION BLOCKED] You have already run this exact "
          f"`{name}` call {max(consec, recent_total)} times with no file changes in between. "
          "STOP repeating it. Take a completely different next step: inspect input documents "
          "using an available Python library, write a Python script with `write_file` to process "
          "data or generate deliverables, or package your final deliverable."
      )
    return None

  def note_tool(
      self, name: str, args: dict[str, Any], resolved_path: str | None = None
  ) -> None:
    if name in ("read_file", "bash"):
      self.read_or_exec_count += 1
    if name in ("write_file", "edit_file") and resolved_path:
      self.written_files[resolved_path] = name
      self.exec_after_last_write = False
      self.recent_calls.clear()  # allow re-running tests/commands after an edit
      if resolved_path.endswith(".py"):
        self.python_written = True
    else:
      self.recent_calls.append(self._signature(name, args))
      if len(self.recent_calls) > 20:
        self.recent_calls = self.recent_calls[-20:]
      if name == "bash":
        cmd = str(args.get("command", ""))
        if self.written_files and any(
            k in cmd
            for k in (
                "python", "pytest", "bash ", "sh ", "ls ", "cat ",
                "head ", "tail ", "check", "verify", "eval", "unzip",
            )
        ):
          self.exec_after_last_write = True

  def annotate_result(self, name: str, args: dict[str, Any], result: str) -> str:
    """Appends actionable recovery hints for common shell/library/tool mistakes."""
    hints: list[str] = []
    if name == "bash":
      if "exit code 127" in result and any(
          t in result for t in ("write_file", "edit_file", "read_file")
      ):
        hints.append(
            "[TOOL HINT] `write_file`, `edit_file`, and `read_file` are built-in function tools, "
            "NOT bash commands. Call them directly as tool calls—or for binary files (.xlsx/.pdf/.zip), "
            "use `write_file` to create a `.py` script and run `python3 <script>.py` via `bash`."
        )
      if "ModuleNotFoundError" in result:
        pkg_list = ", ".join(self.available_pkgs) if self.available_pkgs else "standard library only"
        hints.append(
            f"[TOOL HINT] That package is not installed (no internet access). Use installed packages "
            f"instead: {pkg_list}. Check `python3 -c \"import openpyxl\"` or `pip list` if needed."
        )
      if "syntax error near unexpected token" in result or "unexpected EOF while looking for matching" in result:
        hints.append(
            "[TOOL HINT] Avoid nested quotes in `bash` / `python3 -c` one-liners. Use `write_file` "
            "to write a clean script (e.g. `/tmp/step.py`) and run `python3 /tmp/step.py`."
        )
    if len(self.recent_calls) >= 2 and self.recent_calls[-1] == self.recent_calls[-2]:
      hints.append(
          "[LOOP WARNING] You just ran the exact same command twice in a row. Do NOT repeat it again—move to the next step."
      )
    return result + ("\n" + "\n".join(hints) if hints else "")

  async def missing_deliverables(self) -> list[str]:
    """Checks expected deliverable paths on disk and validates non-empty/zip integrity."""
    if not self.expected_deliverables:
      return []
    paths_json = json.dumps(self.expected_deliverables)
    cmd = (
        "python3 - <<'PY'\n"
        f"import json, os, zipfile\n"
        f"paths = {paths_json}\n"
        "issues = []\n"
        "for p in paths:\n"
        "  if not os.path.isfile(p):\n"
        "    issues.append(f'Required deliverable `{p}` does not exist on disk yet.')\n"
        "    continue\n"
        "  sz = os.path.getsize(p)\n"
        "  if sz == 0:\n"
        "    issues.append(f'Required deliverable `{p}` is 0 bytes (empty).')\n"
        "    continue\n"
        "  if p.endswith('.zip'):\n"
        "    try:\n"
        "      with zipfile.ZipFile(p) as zf:\n"
        "        names = zf.namelist()\n"
        "      if not names:\n"
        "        issues.append(f'Required zip `{p}` is empty (0 entries).')\n"
        "    except Exception as e:\n"
        "      issues.append(f'Required zip `{p}` is invalid/corrupt: {e}')\n"
        "print(json.dumps(issues))\n"
        "PY"
    )
    try:
      res = await self.session.exec(cmd, 20)
      return json.loads(res.get("output", "").strip().splitlines()[-1])
    except Exception:
      return []

  async def check_before_done(self, finish_margin: float) -> str | None:
    """Returns a corrective user prompt if completion should be blocked, else None."""
    if not ENABLE_VERIFY_GATE or self.retries >= MAX_VERIFY_RETRIES:
      return None
    left = self.session.time_left()
    if left is not None and left < finish_margin + 90:
      return None

    issues: list[str] = []

    is_real_task = self.workspace_file_count >= 3 or len(self.session.instruction) > 300
    if is_real_task and self.read_or_exec_count < 2:
      issues.append(
          "You have barely inspected the task's input files. Before finishing, read the actual "
          "drawings, tables, specs, or data files in the workspace using bash/python3/read_file."
      )

    issues.extend(await self.missing_deliverables())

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

    py_files = [p for p in self.written_files if p.endswith(".py") and not p.startswith("/tmp/")]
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

    if py_files and not self.exec_after_last_write:
      issues.append(
          f"You wrote/edited Python script(s) ({', '.join(py_files)}) without executing and "
          "verifying them afterward. Run the script via `bash`, confirm exit code 0, and inspect "
          "the generated output file before finishing."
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
        "Create and verify every required deliverable at its exact path on disk, then give your final summary."
    )
