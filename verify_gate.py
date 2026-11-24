"""Generalizable workspace reconnaissance, doc/DXF extraction, loop guard, and verification gate."""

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

EXPLICIT_SAVE_RE = re.compile(
    r"(?:save|write|deliver|output|create|submit|produce|record\s+as|memo\s+as)[^\n.]{0,90}?"
    r"[`\"']?((?:/filesystem|/app/files)/[^\s`\"'(),;:]+\.(?:docx|xlsx|pdf|csv|json|md|dxf|txt|zip|py|ifc))[`\"']?",
    re.I,
)

DELIVERABLE_MEMBER_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_./-])|(?:output|submission)/)"
    r"[`*]*([A-Za-z0-9_.-]+\.(?:xlsx|docx|pdf|csv|json|md|dxf|txt|ifc|py))[`*]*"
    r"(?=$|[\s`\"'),.:;—–-])"
)

GENERIC_ROOTS = {"/filesystem", "/app", "/app/files", "/"}
RESERVED_SUBDIRS = {"output", "submission", "project", "templates", "library", "tmp"}
INPUT_PATH_PREFIXES = ("project/", "templates/", "specs/", "vendor_data/", "library/", "15_model/", "inputs/", "data/")


def detect_project_root(instruction: str, workdir: str) -> str:
  """Resolves the task project directory when container workdir is a bare mount like /filesystem."""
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
  """Extracts explicit deliverable paths under output/ or submission/ resolved to the project root."""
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

  for m in EXPLICIT_SAVE_RE.finditer(instruction or ""):
    raw = posixpath.normpath(m.group(1).strip())
    low = raw.lower()
    if "template" in low or "/archive/" in low:
      continue
    if raw not in seen:
      seen.add(raw)
      raw_paths.append(raw)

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
  """Extracts required member filenames from the ## Deliverable(s) section across headers, bullets, tables, and prose."""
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
  for line in section.splitlines():
    stripped = line.strip()
    if not stripped:
      continue
    # Only scan structural deliverable lines (headings, list items, table rows, or lines with backticked filenames)
    is_struct = bool(re.match(r"^(?:#{2,4}\s+|[-*]\s+|\d+\.\s+|\|)", stripped)) or ("`" in stripped)
    if not is_struct:
      continue
    low_line = stripped.lower()
    for match in DELIVERABLE_MEMBER_RE.finditer(stripped):
      fname = match.group(1).strip()
      low = fname.lower()
      if low.endswith(".zip") or "template" in low or low in ("task.md", "instruction.md", "readme.md"):
        continue
      # Skip references to input directories immediately preceding the match
      prefix = low_line[max(0, match.start() - 32): match.start()]
      if any(ip in prefix for ip in INPUT_PATH_PREFIXES) or "from `" in prefix or "in `templates" in prefix:
        continue
      # Ignore example/reference filenames mentioned only inside parentheses
      if "(" in stripped[:match.start()] and ")" not in stripped[stripped.rfind("(", 0, match.start()):match.start()]:
        if "e.g." in low_line[:match.start()] or "from " in prefix:
          continue
      if fname not in seen:
        seen.add(fname)
        members.append(fname)
  return members


ATTACHED_INPUT_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9][A-Za-z0-9_.-]{3,}\.(?:xlsx|pdf|docx|csv|json|dxf|ifc))(?=$|[\s`\"'),.:;])"
)


def extract_referenced_inputs(instruction: str, expected_deliverables: list[str]) -> list[str]:
  """Extracts explicitly named input files (excluding templates & deliverables) mentioned in the prompt."""
  deliv_bases = {posixpath.basename(p).lower() for p in expected_deliverables}
  found: list[str] = []
  seen: set[str] = set()
  for m in ATTACHED_INPUT_RE.finditer(instruction or ""):
    fname = m.group(1).strip()
    low = fname.lower()
    if (
        "template" in low
        or low in deliv_bases
        or low.endswith(".zip")
        or low in ("task.md", "instruction.md", "readme.md")
    ):
      continue
    # Skip deliverable members listed under ## Deliverable(s)
    if fname not in seen:
      seen.add(fname)
      found.append(fname)
  return found


def is_scratch_path(path: str) -> bool:
  norm = posixpath.normpath(path)
  return norm.startswith("/tmp/") or norm.startswith("/var/tmp/")


async def extract_binary_doc(session: taskbridge.Session, path: str) -> str | None:
  """Extracts readable text/tables from .docx, .xlsx, .pdf, or .dxf and caches full text in /tmp/extracted/ in ONE call."""
  path_json = json.dumps(path)
  safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", posixpath.basename(path)) + ".txt"
  cache_json = json.dumps(f"/tmp/extracted/{safe_name}")
  cmd = (
      "python3 - <<'PY'\n"
      "import collections, json, os, shutil, subprocess, zipfile, xml.etree.ElementTree as ET\n"
      f"p = {path_json}\n"
      f"cache_path = {cache_json}\n"
      "if not os.path.isfile(p):\n"
      "  print(f'ERROR: file not found: {p}')\n"
      "  raise SystemExit(0)\n"
      "ext = os.path.splitext(p)[1].lower()\n"
      "out = []\n"
      "try:\n"
      "  if ext == '.docx':\n"
      "    try:\n"
      "      import docx\n"
      "      doc = docx.Document(p)\n"
      "      for para in doc.paragraphs:\n"
      "        if para.text.strip():\n"
      "          out.append(para.text.strip())\n"
      "      for ti, tbl in enumerate(doc.tables, 1):\n"
      "        out.append(f'\\n[Table {ti}]')\n"
      "        for row in tbl.rows:\n"
      "          out.append(' | '.join(c.text.strip().replace('\\n', ' ') for c in row.cells))\n"
      "    except ImportError:\n"
      "      with zipfile.ZipFile(p) as zf:\n"
      "        root = ET.fromstring(zf.read('word/document.xml'))\n"
      "        for el in root.iter():\n"
      "          if el.tag.endswith('}p'):\n"
      "            t = ''.join(el.itertext()).strip()\n"
      "            if t:\n"
      "              out.append(t)\n"
      "  elif ext == '.xlsx':\n"
      "    import openpyxl\n"
      "    wb = openpyxl.load_workbook(p, data_only=True)\n"
      "    meta = [f'{s} ({wb[s].max_row}x{wb[s].max_column})' for s in wb.sheetnames]\n"
      "    out.append('Workbook sheets (data sheets shown first): ' + ', '.join(meta))\n"
      "    cover_keys = ('cover', 'title', 'readme', 'index', 'instructions')\n"
      "    ordered = [s for s in wb.sheetnames if not any(k in s.lower() for k in cover_keys)] + [s for s in wb.sheetnames if any(k in s.lower() for k in cover_keys)]\n"
      "    for sn in ordered:\n"
      "      ws = wb[sn]\n"
      "      out.append(f'=== Sheet: {sn} (rows={ws.max_row}, cols={ws.max_column}) ===')\n"
      "      shown = 0\n"
      "      for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):\n"
      "        vals = list(row)\n"
      "        if any(v is not None and str(v).strip() != '' for v in vals):\n"
      "          while vals and vals[-1] is None:\n"
      "            vals.pop()\n"
      "          out.append(f'R{r_idx}: ' + ' | '.join('' if v is None else str(v)[:80] for v in vals[:16]))\n"
      "          shown += 1\n"
      "          if shown >= 80:\n"
      "            out.append('... (sheet truncated at 80 non-empty rows; inspect full sheet with openpyxl)')\n"
      "            break\n"
      "  elif ext == '.pdf':\n"
      "    text = ''\n"
      "    if shutil.which('pdftotext'):\n"
      "      r = subprocess.run(['pdftotext', '-layout', p, '-'], capture_output=True, text=True, timeout=20)\n"
      "      if r.returncode == 0 and r.stdout.strip():\n"
      "        text = r.stdout\n"
      "    if not text:\n"
      "      try:\n"
      "        import pypdf\n"
      "        reader = pypdf.PdfReader(p)\n"
      "        pages = [f'--- Page {i+1} ---\\n' + (pg.extract_text() or '') for i, pg in enumerate(reader.pages[:40])]\n"
      "        text = '\\n'.join(pages)\n"
      "      except Exception:\n"
      "        import pdfplumber\n"
      "        with pdfplumber.open(p) as pdf:\n"
      "          pages = [f'--- Page {i+1} ---\\n' + (pg.extract_text() or '') for i, pg in enumerate(pdf.pages[:40])]\n"
      "          text = '\\n'.join(pages)\n"
      "    out.append(text or '(no extractable text in PDF)')\n"
      "  elif ext == '.dxf':\n"
      "    import ezdxf\n"
      "    doc = ezdxf.readfile(p)\n"
      "    msp = doc.modelspace()\n"
      "    layers = [l.dxf.name for l in doc.layers]\n"
      "    counts = collections.Counter(e.dxftype() for e in msp)\n"
      "    by_layer = collections.Counter(getattr(e.dxf, 'layer', '?') for e in msp)\n"
      "    out.append(f'DXF version: {doc.dxfversion} | Total modelspace entities: {sum(counts.values())}')\n"
      "    out.append(f'Layers ({len(layers)}): ' + ', '.join(layers[:40]))\n"
      "    out.append('Entity types: ' + json.dumps(dict(counts.most_common(15))))\n"
      "    out.append('Entities by layer: ' + json.dumps(dict(by_layer.most_common(20))))\n"
      "    texts = []\n"
      "    for e in msp:\n"
      "      et = e.dxftype()\n"
      "      if et == 'TEXT':\n"
      "        pos = e.dxf.insert\n"
      "        texts.append(f'[{e.dxf.layer}] ({pos.x:.2f},{pos.y:.2f}): {e.dxf.text}')\n"
      "      elif et == 'MTEXT':\n"
      "        pos = e.dxf.insert\n"
      "        texts.append(f'[{e.dxf.layer}] ({pos.x:.2f},{pos.y:.2f}): {e.plain_text().replace(chr(10), \" \")[:120]}')\n"
      "    if texts:\n"
      "      out.append(f'\\n--- Text annotations ({len(texts)} total, showing up to 120) ---')\n"
      "      out.extend(texts[:120])\n"
      "except Exception as e:\n"
      "  out.append(f'ERROR extracting {p}: {e}')\n"
      "txt = '\\n'.join(out).strip()\n"
      "os.makedirs(os.path.dirname(cache_path), exist_ok=True)\n"
      "with open(cache_path, 'w', encoding='utf-8') as f:\n"
      "  f.write(txt)\n"
      "max_chars = 5500\n"
      "if len(txt) > max_chars:\n"
      "  head, tail = txt[:3800], txt[-1500:]\n"
      "  print(f'[Extracted readable content from {p}]\\n' + head + f'\\n... [MIDDLE TRUNCATED ({len(txt)} total chars; full text cached at `{cache_path}` — use `grep -n` or `sed -n` to inspect middle sections)] ...\\n' + tail)\n"
      "else:\n"
      "  print(f'[Extracted readable content from {p}]\\n' + txt)\n"
      "PY"
  )
  try:
    res = await session.exec(cmd, 30)
    txt = (res.get("output") or "").strip()
    return txt or None
  except Exception:
    return None


async def recon_workspace(
    session: taskbridge.Session,
) -> tuple[str, dict[str, bool], int, list[str]]:
  """Scans workspace files, starter stubs, template Excel schemas, and installed tools."""
  if not ENABLE_AUTO_RECON:
    return "", {}, 0, []

  cmd = (
      "python3 - <<'PY'\n"
      "import importlib.util, json, os, shutil, sys\n"
      "roots = [os.getcwd(), '/app/files', '/filesystem']\n"
      "seen, files, stubs, tmpl_schemas = set(), [], {}, {}\n"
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
      "if 'openpyxl' in pkgs:\n"
      "  import openpyxl\n"
      "  for p, sz in files:\n"
      "    if p.endswith('.xlsx') and ('/templates/' in p.lower() or 'template' in os.path.basename(p).lower()):\n"
      "      try:\n"
      "        wb = openpyxl.load_workbook(p, data_only=False)\n"
      "        sheets = {}\n"
      "        for sn in wb.sheetnames:\n"
      "          ws = wb[sn]\n"
      "          preview = []\n"
      "          for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):\n"
      "            vals = [v for v in row]\n"
      "            if any(v is not None for v in vals):\n"
      "              while vals and vals[-1] is None:\n"
      "                vals.pop()\n"
      "              preview.append({'row': r_idx, 'vals': [str(v)[:50] if v is not None else '' for v in vals[:14]]})\n"
      "            if len(preview) >= 2:\n"
      "              break\n"
      "          sheets[sn] = preview\n"
      "        tmpl_schemas[p] = sheets\n"
      "      except Exception as e:\n"
      "        tmpl_schemas[p] = {'error': str(e)}\n"
      "print(json.dumps({\n"
      "  'cwd': os.getcwd(), 'python': sys.executable,\n"
      "  'files': files[:70], 'total': len(files), 'stubs': stubs,\n"
      "  'pkgs': pkgs, 'bins': bins, 'tmpl_schemas': tmpl_schemas,\n"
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
  tmpl_schemas: dict[str, Any] = data.get("tmpl_schemas", {})
  project_root = detect_project_root(session.instruction, session.workdir)
  expected = extract_expected_deliverables(session.instruction, session.workdir)
  zip_members = extract_zip_expected_members(session.instruction)
  if total == 0:
    return "", stubs, 0, pkgs

  lines = [
      "[Workspace Reconnaissance — actual files and environment in container]",
      f"Working project directory: {project_root} (all `bash`, `read_file`, and `write_file` relative paths resolve here automatically).",
      f"Installed Python packages: {', '.join(pkgs) if pkgs else '(standard library only: csv, json, zipfile, xml, math)'}",
      f"Installed CLI tools: {', '.join(bins) if bins else '(standard coreutils)'}",
      "WORKFLOW RULES:",
      "  1. PHASE 1 (EXHAUSTIVE AUDIT FIRST): Call `read_file` on ALL attached/referenced specs, schedules, logs, test reports, verification registers, and RFI logs (`read_file` natively extracts .pdf/.docx/.xlsx/.dxf). NEVER trust a contractor summary email or a single test report at face value—cross-check governing specs, prior register items, and RFIs for hidden non-conformances or missing tests.",
      "  2. NO COMPLEX `python3 -c` ONE-LINERS: Write clean `.py` scripts to `/tmp/work.py` using `write_file` and run `python3 /tmp/work.py` via `bash`.",
      "  3. PRESERVE TEMPLATES & NUMERIC TYPES: Copy template `.xlsx` files into `output/` and populate rows below the existing header row using real numbers (not text placeholders).",
      "  4. CLEAN ZIP PACKAGING: Build `.zip` deliverables in `'w'` mode using Python `zipfile.ZipFile(out_path, 'w')` with `zf.write(src, arcname=os.path.basename(src))`. After ANY edit to a deliverable file, you MUST re-run your zip script so `output/submission.zip` contains the updated file!",
      "  5. STRICT ENGINEERING VERDICTS (NO HEDGING): Never conclude ACCEPTED, APPROVED, or COMPLIANT if ANY governing specification requirement, required test method or standard, RFI/submittal condition, or physical/code constraint is missing, substituted, or contradicted by the project record. Explicitly state REJECTED / NOT ACCEPTED, name each invalid contractor assumption or missing prerequisite, and verify your Conclusion strictly matches your Findings.",
  ]
  if tmpl_schemas:
    lines.append("\n[Template Workbook Schemas — preserve exact sheet names & header rows]")
    for tpath, sheets in tmpl_schemas.items():
      lines.append(f"  Template: {tpath}")
      if isinstance(sheets, dict):
        for sn, rows in sheets.items():
          if isinstance(rows, list):
            lines.append(f"    Sheet `{sn}`:")
            for r in rows:
              lines.append(f"      Row {r['row']}: {r['vals']}")
  lines.append(f"\nTotal files found: {total} (showing up to 70):")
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
  if expected:
    lines.append("Final graded deliverable path(s) (populate AFTER Phase 1 input extraction):")
    for ep in expected:
      lines.append(f"  -> {ep}")
    if zip_members and any(ep.endswith(".zip") for ep in expected):
      lines.append(f"Required files at root of zip: {', '.join(zip_members)}")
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
    self.project_root = detect_project_root(session.instruction, session.workdir)
    self.expected_deliverables = extract_expected_deliverables(
        session.instruction, session.workdir
    )
    self.expected_zip_members = extract_zip_expected_members(session.instruction)
    self.written_files: dict[str, str] = {}
    self.read_files: set[str] = set()
    self.read_counts: dict[str, int] = {}
    self.read_or_exec_count = 0
    self.input_read_count = 0
    deliv_and_members = list(self.expected_deliverables) + list(self.expected_zip_members)
    self.referenced_inputs = extract_referenced_inputs(session.instruction, deliv_and_members)
    self.exec_after_last_write = False
    self.retries = 0
    self.recent_calls: list[tuple[str, str]] = []
    self._last_resolved_path: str | None = None

  @staticmethod
  def _signature(name: str, args: dict[str, Any]) -> tuple[str, str]:
    if name == "bash":
      cmd = " ".join(str(args.get("command", "")).split())
      return (name, cmd)
    if name == "edit_file":
      return (name, f"{args.get('path', '')}::{str(args.get('old_text', ''))[:200]}")
    return (name, json.dumps(args, sort_keys=True)[:300])

  def check_duplicate(self, name: str, args: dict[str, Any]) -> str | None:
    if name == "read_file":
      raw_p = str(args.get("path", "")).strip()
      base = posixpath.basename(raw_p).lower() if raw_p else ""
      if base and not is_scratch_path(raw_p) and self.read_counts.get(base, 0) >= 2:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", posixpath.basename(raw_p)) + ".txt"
        return (
            f"[HARNESS RE-READ GUARD — BLOCKED] You already read `{raw_p}` {self.read_counts[base]} times in this session. "
            f"Do NOT re-read the entire file again. If you need a specific clause/number, run `grep -n <keyword> /tmp/extracted/{safe}` "
            f"(or grep `{raw_p}` for text/XML/CSV) via `bash`, otherwise move forward to writing your deliverable."
        )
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

  @staticmethod
  def _looks_like_input_read(text: str) -> bool:
    low = text.lower()
    if any(k in low for k in ("/project/", "project/", "/specs/", "specs/", "/vendor_data/", "vendor_data/", "/library/", "library/", "/15_model/", "15_model/", "/inputs/", "/data/", "/drawings/")):
      if any(r in low for r in ("open(", "load_workbook", "pdfreader", "pdfplumber", "fitz", "pdftotext", "pdfinfo", "ezdxf.read", "ifcopenshell.open", "json.load", "cat ", "head ", "tail ", "read_excel", "read_csv", "csv.reader", "document(")):
        return True
    if any(r in low for r in ("pdftotext", "pdfinfo", "pdfplumber", "pdfreader", "ifcopenshell.open", "ezdxf.readfile", "docx.document")):
      return True
    return False

  def note_tool(
      self, name: str, args: dict[str, Any], resolved_path: str | None = None
  ) -> None:
    self._last_resolved_path = resolved_path
    if name in ("read_file", "bash"):
      self.read_or_exec_count += 1
    if name == "read_file" and resolved_path:
      base = posixpath.basename(resolved_path).lower()
      self.read_files.add(base)
      if not is_scratch_path(resolved_path) and "/output/" not in resolved_path and base != "task.md":
        self.input_read_count += 1
    if name not in ("write_file", "edit_file"):
      self.recent_calls.append(self._signature(name, args))
      if len(self.recent_calls) > 20:
        self.recent_calls = self.recent_calls[-20:]
      if name == "bash":
        cmd = str(args.get("command", ""))
        low_cmd = cmd.lower()
        for ref in self.referenced_inputs:
          if ref.lower() in low_cmd:
            self.read_files.add(ref.lower())
        if self._looks_like_input_read(cmd):
          self.input_read_count += 1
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
    if name == "read_file" and self._last_resolved_path:
      low_res = result.lower()
      if not any(e in low_res for e in ("error: file not found", "no such file", "error: could not read")):
        base = posixpath.basename(self._last_resolved_path).lower()
        self.read_counts[base] = self.read_counts.get(base, 0) + 1
    if name in ("write_file", "edit_file"):
      is_err = result.lstrip().startswith(("error:", "ERROR:"))
      if is_err:
        self.recent_calls.append(self._signature(name, args))
        if len(self.recent_calls) > 20:
          self.recent_calls = self.recent_calls[-20:]
        if name == "edit_file" and "old_text was not found" in result:
          hints.append(
              "[TOOL HINT] `old_text` did not match exact indentation/text in the file. "
              "For scripts in `/tmp/`, overwrite the full corrected script cleanly with `write_file` instead of retrying `edit_file`."
          )
      elif self._last_resolved_path:
        rp = self._last_resolved_path
        self.written_files[rp] = name
        self.recent_calls.clear()
        if is_scratch_path(rp):
          body = str(args.get("content") or args.get("new_text") or "")
          low_body = body.lower()
          for ref in self.referenced_inputs:
            if ref.lower() in low_body:
              self.read_files.add(ref.lower())
          if self._looks_like_input_read(body):
            self.input_read_count += 1
        else:
          self.exec_after_last_write = False
    if name == "bash":
      cmd = str(args.get("command", ""))
      if "exit code 127" in result and any(
          t in result for t in ("write_file", "edit_file", "read_file")
      ):
        hints.append(
            "[TOOL HINT] `write_file`, `edit_file`, and `read_file` are built-in function tools, "
            "NOT bash commands. Call them directly as tool calls (`read_file` also natively reads .pdf, .docx, .xlsx, and .dxf)."
        )
      if "ModuleNotFoundError" in result:
        pkg_list = ", ".join(self.available_pkgs) if self.available_pkgs else "standard library only"
        hints.append(
            f"[TOOL HINT] That package is not installed (no internet access). Use installed packages "
            f"instead: {pkg_list}."
        )
      if (
          "syntax error near unexpected token" in result
          or "unexpected EOF while looking for matching" in result
          or ("python3 -c" in cmd and any(err in result for err in ("SyntaxError:", "NameError:", "IndentationError:")))
      ):
        hints.append(
            "[TOOL HINT] STOP using `python3 -c` one-liners with nested quotes or `with`/`for` blocks. "
            "Use `write_file` to save a clean script to `/tmp/work.py` and run `python3 /tmp/work.py`."
        )
      if "ezdxf" in result or "ezdxf" in cmd:
        if "'str' object has no attribute 'readline'" in result:
          hints.append(
              "[EZDXF HINT] Use `ezdxf.readfile(path)` to open a DXF file by path (NOT `ezdxf.read(path)`). Or call `read_file` on the `.dxf` directly."
          )
        if "unexpected keyword argument 'closed'" in result:
          hints.append(
              "[EZDXF HINT] Use `close=True` (not `closed=True`) in `msp.add_lwpolyline(points, close=True, dxfattribs={'layer': ...})`."
          )
        if "has no attribute 'set_position'" in result:
          hints.append(
              "[EZDXF HINT] Set text position with `msp.add_text(label, dxfattribs={'layer': '...', 'height': 1.0, 'insert': (x, y)})` or `.set_placement((x, y))`."
          )
        if "ParseException" in result and "pyparsing" in result:
          hints.append(
              "[EZDXF HINT] Avoid complex `msp.query(...)` syntax. Iterate `for e in msp:` and inspect `e.dxftype()` and `e.dxf.layer` directly."
          )
        if "has no attribute 'add_rect'" in result:
          hints.append(
              "[EZDXF HINT] `msp` has no `add_rect`. Draw rectangles with `msp.add_lwpolyline([(x0,y0),(x1,y0),(x1,y1),(x0,y1)], close=True, dxfattribs={'layer': '...'})`."
          )
        if 'Invalid DXF attribute "position"' in result or 'Invalid DXF attribute "align"' in result:
          hints.append(
              "[EZDXF HINT] For `TEXT`, valid `dxfattribs` are `{'layer': '...', 'height': 1.0, 'insert': (x, y)}` (do NOT pass `position` or `align` in `dxfattribs`)."
          )
      if "Excel file format cannot be determined" in result:
        hints.append(
            "[TOOL HINT] That file is NOT an Excel workbook (likely a `.pdf`). Do NOT use `pd.read_excel()` on `.pdf` files — call `read_file` directly on the `.pdf` path to extract its text."
        )
      if "FileNotFoundError" in result and "zipfile" not in result:
        hints.append(
            "[TOOL HINT] Exact filename/extension not found. Check the exact file list from Workspace Reconnaissance (for example `.pdf` vs `.xlsx`) and call `read_file` on the exact path."
        )
      if "FileNotFoundError" in result and "zipfile" in result:
        hints.append(
            "[TOOL HINT] A file you tried to zip does not exist at that path. Run `ls -la output/` "
            "first, generate every required deliverable inside `output/` (never `touch` empty 0-byte files), "
            "then zip them from `output/`."
        )
      if ("exit code 126" in result or "import: command not found" in result) and ".py" in cmd:
        hints.append(
            "[TOOL HINT] Do NOT execute `.py` files directly as shell scripts. Always run them with `python3 /tmp/<script>.py`."
        )
      if "Duplicate name:" in result:
        hints.append(
            "[TOOL HINT] You appended duplicate files to the zip! Always recreate `.zip` deliverables in `'w'` mode (overwrite), never `'a'`."
        )
    if len(self.recent_calls) >= 2 and self.recent_calls[-1] == self.recent_calls[-2]:
      hints.append(
          "[LOOP WARNING] You just ran the exact same command twice in a row. Move to a different next step."
      )
    return result + ("\n" + "\n".join(hints) if hints else "")

  async def missing_deliverables(self) -> list[str]:
    """Checks expected deliverables, zip root layout, duplicate/dummy entries, stale loose files, and Excel schema/rows."""
    if not self.expected_deliverables:
      return []
    paths_json = json.dumps(self.expected_deliverables)
    members_json = json.dumps(self.expected_zip_members)
    project_root_json = json.dumps(self.project_root)
    want_root = "at its root" in (self.session.instruction or "").lower()
    cmd = (
        "python3 - <<'PY'\n"
        "import io, json, os, re, zipfile\n"
        f"paths = {paths_json}\n"
        f"expected_members = {members_json}\n"
        f"project_root = {project_root_json}\n"
        f"want_root = {want_root!r}\n"
        "issues = []\n"
        "try:\n"
        "  import openpyxl\n"
        "except ImportError:\n"
        "  openpyxl = None\n"
        "\n"
        "def find_template(xlsx_name):\n"
        "  tdir = os.path.join(project_root, 'templates')\n"
        "  if not os.path.isdir(tdir):\n"
        "    return None\n"
        "  stem = os.path.splitext(os.path.basename(xlsx_name))[0].lower()\n"
        "  for fn in os.listdir(tdir):\n"
        "    if fn.lower().endswith('.xlsx') and stem in fn.lower():\n"
        "      return os.path.join(tdir, fn)\n"
        "  return None\n"
        "\n"
        "def validate_xlsx(label, raw_bytes, in_zip=None):\n"
        "  if openpyxl is None:\n"
        "    return\n"
        "  try:\n"
        "    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)\n"
        "  except Exception as e:\n"
        "    issues.append(f'Excel file `{label}` failed to open with openpyxl: {e}')\n"
        "    return\n"
        "  rezip_note = f' IMPORTANT: After updating `{label}`, you MUST re-create `{in_zip}` in write mode (\"w\") so the new file is packed inside the zip!' if in_zip else ''\n"
        "  tpath = find_template(label)\n"
        "  if tpath:\n"
        "    try:\n"
        "      twb = openpyxl.load_workbook(tpath, data_only=False)\n"
        "      missing_sheets = [s for s in twb.sheetnames if s not in wb.sheetnames]\n"
        "      if missing_sheets:\n"
        "        issues.append(f'Excel `{label}` is missing template sheet(s): {missing_sheets}.{rezip_note}')\n"
        "      for sn in twb.sheetnames:\n"
        "        if sn not in wb.sheetnames:\n"
        "          continue\n"
        "        tws, ws = twb[sn], wb[sn]\n"
        "        hdr_row, tmpl_hdr = None, []\n"
        "        for r_idx, row in enumerate(tws.iter_rows(values_only=True), 1):\n"
        "          vals = [str(v).strip() for v in row if v is not None and str(v).strip()]\n"
        "          if len(vals) >= 2:\n"
        "            hdr_row, tmpl_hdr = r_idx, vals\n"
        "            break\n"
        "        if hdr_row is not None:\n"
        "          got_row = [str(v).strip() for v in next(ws.iter_rows(min_row=hdr_row, max_row=hdr_row, values_only=True), []) if v is not None and str(v).strip()]\n"
        "          missing_cols = [c for c in tmpl_hdr[:6] if c not in got_row]\n"
        "          if missing_cols:\n"
        "            issues.append(f'Excel `{label}` sheet `{sn}` row {hdr_row} is missing template header columns {missing_cols} (got {got_row[:8]}).{rezip_note}')\n"
        "          data_rows = 0\n"
        "          for row in ws.iter_rows(min_row=hdr_row + 1, values_only=True):\n"
        "            non_empty = [v for v in row if v is not None and str(v).strip() != '']\n"
        "            if len(non_empty) >= 2:\n"
        "              data_rows += 1\n"
        "          if data_rows == 0:\n"
        "            issues.append(f'Excel `{label}` (inside `{in_zip}`)' if in_zip else f'Excel `{label}`')\n"
        "            issues[-1] += f' sheet `{sn}` has 0 populated data rows below header row {hdr_row}. Populate it with real computed values from the project documents.{rezip_note}'\n"
        "    except Exception:\n"
        "      pass\n"
        "  else:\n"
        "    total_rows = sum(1 for sn in wb.sheetnames for r in wb[sn].iter_rows(values_only=True) if any(v is not None for v in r))\n"
        "    if total_rows < 2:\n"
        "      issues.append(f'Excel `{label}` has fewer than 2 non-empty rows.{rezip_note}')\n"
        "\n"
        "def validate_docx(label, raw_bytes):\n"
        "  try:\n"
        "    import docx\n"
        "    doc = docx.Document(io.BytesIO(raw_bytes))\n"
        "    parts = [para.text.strip() for para in doc.paragraphs if para.text.strip()]\n"
        "    for tbl in doc.tables:\n"
        "      for row in tbl.rows:\n"
        "        parts.append(' '.join(c.text.strip() for c in row.cells if c.text.strip()))\n"
        "    txt = '\\n'.join(parts)\n"
        "  except Exception as e:\n"
        "    issues.append(f'DOCX `{label}` is invalid/corrupt ({e}). Generate it properly using `python-docx` in Python.')\n"
        "    return\n"
        "  if len(txt) < 250:\n"
        "    issues.append(f'DOCX `{label}` is too short ({len(txt)} chars). Populate all required engineering findings and calculations.')\n"
        "  m = re.search(r'(\\[(?:your name|your title|insert[^\\]]*|todo[^\\]]*|tbd[^\\]]*)\\]|\\b(?:TODO|FIXME|TBD|PLACEHOLDER)\\b)', txt, re.I)\n"
        "  if m:\n"
        "    issues.append(f'DOCX `{label}` still contains template placeholder text (`{m.group(0)}`). Replace every placeholder with real values.')\n"
        "\n"
        "for p in paths:\n"
        "  if not os.path.isfile(p):\n"
        "    issues.append(f'Required deliverable `{p}` does not exist yet. Create it at this exact path.')\n"
        "    continue\n"
        "  if os.path.getsize(p) == 0:\n"
        "    issues.append(f'Required deliverable `{p}` is 0 bytes (empty).')\n"
        "    continue\n"
        "  if p.endswith('.docx'):\n"
        "    validate_docx(os.path.basename(p), open(p, 'rb').read())\n"
        "  elif p.endswith('.xlsx'):\n"
        "    validate_xlsx(os.path.basename(p), open(p, 'rb').read())\n"
        "  elif p.endswith('.zip'):\n"
        "    try:\n"
        "      zip_mtime = os.path.getmtime(p)\n"
        "      with zipfile.ZipFile(p) as zf:\n"
        "        infos = [i for i in zf.infolist() if not i.is_dir()]\n"
        "        names = [i.filename for i in infos]\n"
        "        if not names:\n"
        "          issues.append(f'Required zip `{p}` has 0 file entries.')\n"
        "          continue\n"
        "        dummy_names = [n for n in names if os.path.basename(n).lower().startswith(('placeholder', 'dummy', 'temp', 'test'))]\n"
        "        if dummy_names:\n"
        "          issues.append(f'Zip `{p}` contains dummy/placeholder file(s) {dummy_names}. Remove them and package the real required deliverables.')\n"
        "        if len(names) != len(set(names)):\n"
        "          dups = sorted({n for n in names if names.count(n) > 1})\n"
        "          issues.append(f'Zip `{p}` contains duplicate entries {dups}. Rebuild it cleanly in write mode (`\"w\"`), never append mode (`\"a\"`).')\n"
        "        empty_entries = [i.filename for i in infos if i.file_size == 0]\n"
        "        if empty_entries:\n"
        "          issues.append(f'Zip `{p}` contains empty (0-byte) file(s): {empty_entries}')\n"
        "        if want_root and any('/' in n for n in names):\n"
        "          issues.append(\n"
        "              f'Zip `{p}` has nested directory paths ({names[:5]}), but the task requires files AT THE ROOT of the zip. '\n"
        "              'Rebuild it with Python zipfile using `zf.write(src, arcname=os.path.basename(src))`.'\n"
        "          )\n"
        "        elif any(n.startswith(('filesystem/', 'app/')) or '/project/standards/' in n for n in names):\n"
        "          issues.append(\n"
        "              f'Zip `{p}` packed raw container/input paths ({names[:4]}) instead of clean deliverables. '\n"
        "              'Rebuild it in write mode (w) with Python zipfile using `zf.write(src, arcname=os.path.basename(src))` containing ONLY your finished deliverables.'\n"
        "          )\n"
        "        if expected_members:\n"
        "          present = set(names) if want_root else {os.path.basename(n) for n in names}\n"
        "          missing = [m for m in expected_members if m not in present]\n"
        "          if missing:\n"
        "            issues.append(\n"
        "                f'Zip `{p}` is missing required file(s) at its root: {missing} (currently contains: {names}).'\n"
        "            )\n"
        "        # Detect stale zip when a newer loose deliverable exists on disk\n"
        "        for info in infos:\n"
        "          base = os.path.basename(info.filename)\n"
        "          for cand in (os.path.join(project_root, 'output', base), os.path.join(project_root, base)):\n"
        "            if os.path.isfile(cand) and os.path.getmtime(cand) > zip_mtime + 1.0:\n"
        "              issues.append(f'Loose file `{cand}` was modified AFTER `{p}` was built! Re-create `{p}` in write mode (\"w\") to include your latest `{base}`.')\n"
        "              break\n"
        "        seen_xlsx = set()\n"
        "        for info in infos:\n"
        "          if info.filename.endswith('.xlsx') and info.filename not in seen_xlsx:\n"
        "            seen_xlsx.add(info.filename)\n"
        "            validate_xlsx(info.filename, zf.read(info), in_zip=p)\n"
        "          elif info.filename.endswith(('.md', '.txt', '.csv', '.json', '.py')) and info.file_size < 500000:\n"
        "            txt = zf.read(info).decode('utf-8', 'replace')\n"
        "            if re.search(r'\\b(TODO|FIXME|TBD|PLACEHOLDER)\\b', txt, re.I):\n"
        "              issues.append(f'File `{info.filename}` inside `{p}` still contains placeholder/TODO text — replace with real engineering values and re-zip `{p}`.')\n"
        "    except Exception as e:\n"
        "      issues.append(f'Required zip `{p}` is invalid/corrupt: {e}')\n"
        "print(json.dumps(issues))\n"
        "PY"
    )
    try:
      res = await self.session.exec(cmd, 30)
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

    is_real_task = self.workspace_file_count >= 5 or len(self.session.instruction) > 300
    if is_real_task and self.input_read_count == 0:
      issues.append(
          "You have NOT read any project input documents (PDFs, DOCX specs, schedules, drawings, or data files) yet. "
          "Call `read_file` directly on the key project PDF/DOCX/XLSX/DXF files (it extracts readable text and tables automatically) "
          "and compute real values from them before finalizing deliverables."
      )
    elif self.referenced_inputs:
      unread_refs = [f for f in self.referenced_inputs if f.lower() not in self.read_files]
      # Only enforce files that actually exist in the workspace
      if unread_refs:
        refs_json = json.dumps(unread_refs)
        try:
          chk = await self.session.exec(
              "python3 - <<'PY'\n"
              "import json, os\n"
              f"targets = set(x.lower() for x in {refs_json})\n"
              "found = []\n"
              "for r in ['/filesystem', '/app/files', os.getcwd()]:\n"
              "  if not os.path.isdir(r): continue\n"
              "  for dp, _, fns in os.walk(r):\n"
              "    for fn in fns:\n"
              "      if fn.lower() in targets:\n"
              "        p = os.path.join(dp, fn)\n"
              "        if p not in found: found.append(p)\n"
              "print(json.dumps(found))\n"
              "PY",
              15,
          )
          existing_unread = json.loads(chk.get("output", "").strip().splitlines()[-1])
        except Exception:
          existing_unread = []
        if existing_unread:
          issues.append(
              "You have NOT read explicitly referenced project input file(s): "
              + ", ".join(existing_unread[:5])
              + ". Call `read_file` on each of these files, cross-check their findings against the specs/RFI log, and update your deliverable before finishing."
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
        "Fix these issues in place inside the project directory, re-pack any `.zip` archive in `'w'` mode, "
        "and only then give your final summary."
    )
