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
    (re.compile(r"\b(?:TODO|FIXME|TBD|PLACEHOLDER)\b", re.I), "unresolved TODO/FIXME/TBD/placeholder marker"),
    (re.compile(r"\bNotImplementedError\b"), "NotImplementedError stub"),
    (re.compile(r"submission stub was never replaced", re.I), "unreplaced starter stub"),
    (re.compile(r"(?:\[|,|\()\s*\.\.\.\s*(?:\]|\)|,)"), "ellipsis placeholder literal (`...`)"),
]

PROJECT_ROOT_RE = re.compile(
    r"(/(?:filesystem|app/files)/[A-Za-z0-9_.-]+)(?=/|[\s`\"'),.:;]|$)"
)

DELIVERABLE_RE = re.compile(
    r"(?:^|[\s`\"'(])("
    r"(?:(?:/app/files|/filesystem)/[^\s`\"'()]+/)?"
    r"(?:output|submission)/[A-Za-z0-9_.-]+\.(?:zip|py|ifc|xlsx|docx|pdf|csv|json|md|dxf|txt)"
    r")(?=$|[\s`\"'),.:;])"
)

DELIVERABLE_MEMBER_RE = re.compile(
    r"^(?:#{2,4}\s*(?:\d+\.\s*)?|[-*]\s+)[`*]*([A-Za-z0-9_.-]+\.(?:xlsx|docx|pdf|csv|json|md|dxf|txt|ifc|py))[`*]*(?:\s|$|[—–:-])",
    re.M,
)

GENERIC_ROOTS = {"/filesystem", "/app", "/app/files", "/"}
RESERVED_SUBDIRS = {"output", "submission", "project", "templates", "library", "tmp"}


def detect_project_root(instruction: str, workdir: str) -> str:
  norm_wd = posixpath.normpath(workdir or "/")
  if norm_wd not in GENERIC_ROOTS:
    return norm_wd
  for m in PROJECT_ROOT_RE.finditer(instruction or ""):
    candidate = posixpath.normpath(m.group(1))
    leaf = posixpath.basename(candidate).lower()
    if leaf not in RESERVED_SUBDIRS and "." not in leaf:
      return candidate
  return norm_wd


def extract_expected_deliverables(instruction: str, workdir: str) -> list[str]:
  project_root = detect_project_root(instruction, workdir)
  raw_paths: list[str] = []
  seen: set[str] = set()
  for m in DELIVERABLE_RE.finditer(instruction or ""):
    raw = m.group(1).strip()
    low = raw.lower()
    if "template" in low or "/archive/" in low:
      continue
    resolved = (
        posixpath.normpath(raw)
        if raw.startswith("/")
        else posixpath.normpath(posixpath.join(project_root, raw))
    )
    if resolved not in seen:
      seen.add(resolved)
      raw_paths.append(resolved)

  scoped_suffixes = {
      "/".join(p.split("/")[-2:])
      for p in raw_paths
      if posixpath.dirname(posixpath.dirname(p)) not in GENERIC_ROOTS
  }
  filtered: list[str] = []
  for p in raw_paths:
    parent_root = posixpath.dirname(posixpath.dirname(p))
    suffix = "/".join(p.split("/")[-2:])
    if parent_root in GENERIC_ROOTS and suffix in scoped_suffixes:
      continue
    filtered.append(p)
  return filtered


def extract_zip_expected_members(instruction: str) -> list[str]:
  if not instruction:
    return []
  m = re.search(r"^##\s+Deliverables?\b(.*)$", instruction, re.I | re.M | re.S)
  if not m:
    return []
  body = m.group(1)
  next_h2 = re.search(r"^##\s+", body, re.M)
  section = body[: next_h2.start()] if next_h2 else body
  members: list[str] = []
  seen: set[str] = set()
  for match in DELIVERABLE_MEMBER_RE.finditer(section):
    fname = match.group(1).strip()
    low = fname.lower()
    if low.endswith(".zip") or "template" in low:
      continue
    if fname not in seen:
      seen.add(fname)
      members.append(fname)
  return members


def is_scratch_path(path: str) -> bool:
  norm = posixpath.normpath(path)
  return norm.startswith("/tmp/") or norm.startswith("/var/tmp/")


async def recon_workspace(
    session: taskbridge.Session,
) -> tuple[str, dict[str, bool], int, list[str]]:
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
  project_root = detect_project_root(session.instruction, session.workdir)
  expected = extract_expected_deliverables(session.instruction, session.workdir)
  zip_members = extract_zip_expected_members(session.instruction)
  if total == 0:
    return "", stubs, 0, pkgs

  lines = [
      "[Workspace Reconnaissance — actual files and environment in container]",
      f"Shell cwd: {data.get('cwd')} | Task project root: {project_root}",
      f"Installed Python packages: {', '.join(pkgs) if pkgs else '(standard library only: csv, json, zipfile, xml, math)'}",
      f"Installed CLI tools: {', '.join(bins) if bins else '(standard coreutils)'}",
      "Tip: Write multi-line Python scripts to `/tmp/work.py` using `write_file`, then run `python3 /tmp/work.py`. "
      "When creating a `.zip` deliverable, ALWAYS use Python `zipfile.ZipFile(out_path, 'w')` with `zf.write(src, arcname=os.path.basename(src))` so files sit cleanly at the archive root (never use `zip -r` with full paths).",
  ]
  if expected:
    lines.append("EXACT graded deliverable path(s) — write here and NEVER move them elsewhere:")
    for ep in expected:
      lines.append(f"  -> {ep}")
    if zip_members and any(ep.endswith(".zip") for ep in expected):
      lines.append(f"Required files at root of zip: {', '.join(zip_members)}")
  lines.append(f"Total files found: {total} (showing up to 120):")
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
    self.expected_zip_members = extract_zip_expected_members(session.instruction)
    self.written_files: dict[str, str] = {}
    self.read_or_exec_count = 0
    self.exec_after_last_write = False
    self.retries = 0
    self.recent_calls: list[tuple[str, str]] = []

  @staticmethod
  def _signature(name: str, args: dict[str, Any]) -> tuple[str, str]:
    if name == "bash":
      cmd = " ".join(str(args.get("command", "")).split())
      return (name, cmd)
    return (name, json.dumps(args, sort_keys=True)[:300])

  def check_duplicate(self, name: str, args: dict[str, Any]) -> str | None:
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
          "STOP repeating it and take a different next step."
      )
    return None

  def note_tool(
      self, name: str, args: dict[str, Any], resolved_path: str | None = None
  ) -> None:
    if name in ("read_file", "bash"):
      self.read_or_exec_count += 1
    if name in ("write_file", "edit_file") and resolved_path:
      self.written_files[resolved_path] = name
      self.recent_calls.clear()
      if not is_scratch_path(resolved_path):
        self.exec_after_last_write = False
    else:
      self.recent_calls.append(self._signature(name, args))
      if len(self.recent_calls) > 20:
        self.recent_calls = self.recent_calls[-20:]
      if name == "bash":
        cmd = str(args.get("command", ""))
        if any(
            k in cmd
            for k in (
                "python", "pytest", "bash ", "sh ", "ls ", "cat ",
                "head ", "tail ", "check", "verify", "eval", "unzip",
            )
        ):
          self.exec_after_last_write = True

  def annotate_result(self, name: str, args: dict[str, Any], result: str) -> str:
    hints: list[str] = []
    if name == "bash":
      if "exit code 127" in result and any(
          t in result for t in ("write_file", "edit_file", "read_file")
      ):
        hints.append(
            "[TOOL HINT] `write_file`, `edit_file`, and `read_file` are built-in function tools, "
            "NOT bash commands. Call them directly as tool calls—or for binary files (.xlsx/.pdf/.zip), "
            "use `write_file` to create a `.py` script in `/tmp/` and run `python3 /tmp/<script>.py`."
        )
      if "ModuleNotFoundError" in result:
        pkg_list = ", ".join(self.available_pkgs) if self.available_pkgs else "standard library only"
        hints.append(
            f"[TOOL HINT] That package is not installed (no internet access). Use installed packages "
            f"instead: {pkg_list}."
        )
      if "syntax error near unexpected token" in result or "unexpected EOF while looking for matching" in result:
        hints.append(
            "[TOOL HINT] Avoid nested quotes in `bash` / `python3 -c` one-liners. Use `write_file` "
            "to write a clean script (e.g. `/tmp/step.py`) and run `python3 /tmp/step.py`."
        )
    if len(self.recent_calls) >= 2 and self.recent_calls[-1] == self.recent_calls[-2]:
      hints.append(
          "[LOOP WARNING] You just ran the exact same command twice in a row. Move to a different next step."
      )
    return result + ("\n" + "\n".join(hints) if hints else "")

  async def missing_deliverables(self) -> list[str]:
    if not self.expected_deliverables:
      return []
    paths_json = json.dumps(self.expected_deliverables)
    members_json = json.dumps(self.expected_zip_members)
    want_root = "at its root" in (self.session.instruction or "").lower()
    cmd = (
        "python3 - <<'PY'\n"
        "import json, os, re, zipfile\n"
        f"paths = {paths_json}\n"
        f"expected_members = {members_json}\n"
        f"want_root = {want_root!r}\n"
        "issues = []\n"
        "for p in paths:\n"
        "  if not os.path.isfile(p):\n"
        "    issues.append(f'Required deliverable `{p}` does not exist yet. Create it at this exact path.')\n"
        "    continue\n"
        "  if os.path.getsize(p) == 0:\n"
        "    issues.append(f'Required deliverable `{p}` is 0 bytes (empty).')\n"
        "    continue\n"
        "  if p.endswith('.zip'):\n"
        "    try:\n"
        "      with zipfile.ZipFile(p) as zf:\n"
        "        infos = [i for i in zf.infolist() if not i.is_dir()]\n"
        "        names = [i.filename for i in infos]\n"
        "        if not names:\n"
        "          issues.append(f'Required zip `{p}` has 0 file entries.')\n"
        "          continue\n"
        "        empty_entries = [i.filename for i in infos if i.file_size == 0]\n"
        "        if empty_entries:\n"
        "          issues.append(f'Zip `{p}` contains empty (0-byte) file(s): {empty_entries}')\n"
        "        if want_root and any('/' in n for n in names):\n"
        "          issues.append(\n"
        "              f'Zip `{p}` has nested directory paths ({names[:5]}), but the task requires files AT THE ROOT of the zip. '\n"
        "              'Rebuild it with Python zipfile using `zf.write(src, arcname=os.path.basename(src))`.'\n"
        "          )\n"
        "        if expected_members:\n"
        "          present = set(names) if want_root else {os.path.basename(n) for n in names}\n"
        "          missing = [m for m in expected_members if m not in present]\n"
        "          if missing:\n"
        "            issues.append(\n"
        "                f'Zip `{p}` is missing required file(s) at its root: {missing} (currently contains: {names}).'\n"
        "            )\n"
        "        for info in infos:\n"
        "          if info.filename.endswith(('.md', '.txt', '.csv', '.json', '.py')) and info.file_size < 500000:\n"
        "            txt = zf.read(info).decode('utf-8', 'replace')\n"
        "            if re.search(r'\\b(TODO|FIXME|TBD|PLACEHOLDER)\\b', txt, re.I):\n"
        "              issues.append(f'File `{info.filename}` inside `{p}` still contains placeholder/TODO text — replace with real engineering values.')\n"
        "    except Exception as e:\n"
        "      issues.append(f'Required zip `{p}` is invalid/corrupt: {e}')\n"
        "print(json.dumps(issues))\n"
        "PY"
    )
    try:
      res = await self.session.exec(cmd, 25)
      return json.loads(res.get("output", "").strip().splitlines()[-1])
    except Exception:
      return []

  async def check_before_done(self, finish_margin: float) -> str | None:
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

    graded_writes = [p for p in self.written_files if not is_scratch_path(p)]
    for path in graded_writes:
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

    py_files = [p for p in graded_writes if p.endswith(".py")]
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
        "Fix these issues in place inside the project directory, verify every required deliverable "
        "exists at its exact path on disk, and only then give your final summary."
    )
