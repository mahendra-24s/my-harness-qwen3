"""Generalizable workspace reconnaissance, doc/DXF extraction, loop guard, and verification gate."""

from __future__ import annotations

import json
import os
import posixpath
import re
import time
from typing import Any

import taskbridge

ENABLE_AUTO_RECON = os.environ.get("ENABLE_AUTO_RECON", "1") == "1"
ENABLE_VERIFY_GATE = os.environ.get("ENABLE_VERIFY_GATE", "1") == "1"
MAX_VERIFY_RETRIES = int(os.environ.get("MAX_VERIFY_RETRIES", "3"))
_TEMPLATE_FILES_CACHE: dict[str, list[str]] = {}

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
    r"(?:(?:save|write|deliver|output|create|submit|produce|export|store|place|record|issue|rename|finalize)(?:\s+[A-Za-z0-9_-]+){0,5}\s+(?:as|to|at|in|into|named|called)|memo\s+of\s+record\s*(?:as|:)?|deliverable\s*:)\s*"
    r"[`\"']?((?:(?:/filesystem|/app/files)/)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:docx|xlsx|pdf|csv|json|md|dxf|txt|zip|py|ifc))[`\"']?",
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
_TASK_MD_CACHE: dict[str, str] = {}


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
    if "template" in low or "/archive/" in low or low.startswith(INPUT_PATH_PREFIXES):
      continue
    resolved = raw if raw.startswith("/") else posixpath.normpath(posixpath.join(project_root, raw))
    if resolved not in seen:
      seen.add(resolved)
      raw_paths.append(resolved)

  for m in re.finditer(
      r"(?:saved?\s+(?:it\s+)?as|write\s+(?:it\s+)?to|output\s+(?:it\s+)?to)\s+[`\"']?([A-Za-z0-9_./-]+\.(?:docx|xlsx|pdf|csv|md|txt|json|zip|py|html))[`\"']?",
      instruction or "",
      re.I,
  ):
    raw = posixpath.normpath(m.group(1).strip().rstrip(".,;:)"))
    low = raw.lower()
    if "template" in low or "/archive/" in low:
      continue
    resolved = raw if raw.startswith("/") else posixpath.normpath(posixpath.join(project_root, raw))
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
  """Extracts required member filenames across all deliverable/submission/packaging headings."""
  if not instruction:
    return []
  head_re = re.compile(
      r"^#{1,3}\s+(?:(?:Part\s+\d+\s*[—–-]\s*)?(?:Benchmark\s+|Required\s+|Expected\s+)?"
      r"(?:Deliverables?|Deliverable\s+(?:schema|format)|Submission(?:\s+requirements?)?|Outputs?|Package\s+Contents)"
      r"|What\s+(?:you\s+must|to)\s+deliver|Packaging\s+your\s+deliverable)\b.*$",
      re.I | re.M,
  )
  sections: list[str] = []
  for m in head_re.finditer(instruction):
    body = instruction[m.end():]
    next_h = re.search(r"^#{1,2}\s+", body, re.M)
    sections.append(body[: next_h.start()] if next_h else body)
  zip_lead_re = re.compile(
      r'^[^\n]{0,140}\.zip`?[^\n]{0,60}\b(?:containing|contains|including|with\s+the\s+following)\b.*$',
      re.I | re.M,
  )
  for m in zip_lead_re.finditer(instruction):
    blk, started = [], False
    for ln in instruction[m.end():].splitlines():
      s = ln.strip()
      if not s:
        if started: break
        continue
      if re.match(r'^#{1,3}\s+', s): break
      if re.match(r'^(?:[-*+]\s+|\d+\.\s+|\*\*\d+\.)', s):
        started = True
        blk.append(ln)
      elif started and (ln.startswith('  ') or ln.startswith('\t')):
        continue
      else:
        break
    if blk:
      sections.append('\n'.join(blk))
  if not sections:
    return []

  members: list[str] = []
  seen: set[str] = set()
  for section in sections:
    for line in section.splitlines():
      stripped = line.strip()
      if not stripped:
        continue
      is_struct = bool(re.match(r"^(?:#{2,4}\s+|[-*]\s+|\d+\.\s+|\*\*\d+\.|\|)", stripped)) or ("`" in stripped)
      if not is_struct:
        continue
      low_line = stripped.lower()
      for match in DELIVERABLE_MEMBER_RE.finditer(stripped):
        fname = match.group(1).strip()
        low = fname.lower()
        if low.endswith(".zip") or "template" in low or low in ("task.md", "instruction.md", "readme.md"):
          continue
        prefix = low_line[max(0, match.start() - 32): match.start()]
        if any(ip in prefix for ip in INPUT_PATH_PREFIXES) or "from `" in prefix or "in `templates" in prefix:
          continue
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
      "          out.append(f'R{r_idx}: ' + ' | '.join('' if v is None else str(v).replace('\\n', ' ')[:400] for v in vals[:24]))\n"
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

  project_root = detect_project_root(session.instruction, session.workdir)
  project_root_json = json.dumps(project_root)

  cmd = (
      "python3 - <<'PY'\n"
      "import importlib.util, json, os, shutil, sys\n"
      f"project_root = {project_root_json}\n"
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
      "task_md = ''\n"
      "tmd_path = os.path.join(project_root, 'task.md')\n"
      "if os.path.isfile(tmd_path):\n"
      "  try:\n"
      "    task_md = open(tmd_path, 'r', errors='ignore').read()[:12000]\n"
      "  except OSError:\n"
      "    pass\n"
      "print(json.dumps({\n"
      "  'cwd': os.getcwd(), 'python': sys.executable,\n"
      "  'files': files[:70], 'total': len(files), 'stubs': stubs,\n"
      "  'pkgs': pkgs, 'bins': bins, 'tmpl_schemas': tmpl_schemas,\n"
      "  'task_md': task_md,\n"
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
  task_md: str = data.get("task_md", "") or ""
  if task_md:
    _TASK_MD_CACHE[project_root] = task_md
  _TEMPLATE_FILES_CACHE[project_root] = [p for p, _ in data.get("files", []) if "/templates/" in p.lower()]
  combined_instr = (session.instruction or "") + ("\n\n" + task_md if task_md else "")
  expected = extract_expected_deliverables(combined_instr, session.workdir)
  zip_members = extract_zip_expected_members(combined_instr)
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
  tmpl_files = [p for p, _ in data.get("files", []) if "/templates/" in p.lower()]
  if tmpl_files:
    lines.append("\n[Exact Starter Template Paths — load these exact paths, never guess shorter names]")
    for tf in tmpl_files:
      lines.append(f"  * {tf}")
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
  if task_md and len(session.instruction or "") < 2000:
    lines.append("\n[Project task.md excerpt — read full task.md if truncated]")
    lines.append(task_md[:3000])
  if expected:
    lines.append("Final graded deliverable path(s) (populate AFTER Phase 1 input extraction):")
    for ep in expected:
      lines.append(f"  -> {ep}")
    if zip_members and any(ep.endswith(".zip") for ep in expected):
      lines.append(f"Required files at root of zip: {', '.join(zip_members)}")
  return "\n".join(lines), stubs, total, pkgs


def _check_ifc_and_json(root: str, issues: list[str]) -> None:
  import json, os, subprocess, tempfile
  out = os.path.join(root, "output")
  if not os.path.isdir(out):
    return
  for fn in sorted(os.listdir(out)):
    if fn.lower().endswith(".json"):
      raw = open(os.path.join(out, fn), encoding="utf-8", errors="replace").read().strip()
      if raw in ("", "{}", "[]", "null"):
        issues.append(f"JSON deliverable `output/{fn}` is empty (`{raw or 'empty'}`). Populate all required fields.")
  sol = os.path.join(out, "solution.py") if os.path.isfile(os.path.join(out, "solution.py")) else os.path.join(root, "solution.py")
  if os.path.isfile(sol):
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as tf:
      tmp = tf.name
    try:
      p = subprocess.run(["python3", sol, tmp], cwd=root, capture_output=True, text=True, timeout=30)
      if p.returncode != 0:
        issues.append(f"`solution.py` crashed on execution: {(p.stderr or p.stdout).strip()[-400:]}")
      else:
        ifc = tmp if os.path.getsize(tmp) > 0 else os.path.join(out, "model.ifc")
        if os.path.isfile(ifc) and os.path.getsize(ifc) > 0:
          c = subprocess.run(["python3", "-c", "import sys, ifcopenshell, ifcopenshell.validate; f=ifcopenshell.open(sys.argv[1]); assert f.by_type('IfcProject'), 'Missing IfcProject'; assert f.by_type('IfcBuilding'), 'Missing IfcBuilding (must aggregate IfcBuilding under IfcSite/IfcProject)'; lg=ifcopenshell.validate.json_logger(); ifcopenshell.validate.validate(f, lg); assert not lg.statements, f'IFC4 EXPRESS violations: {lg.statements[:3]}'", ifc], capture_output=True, text=True, timeout=15)
          if c.returncode != 0:
            issues.append(f"Generated `.ifc` failed `ifcopenshell.open()` validation: {(c.stderr or c.stdout).strip()[-300:]}")
    finally:
      if os.path.exists(tmp):
        os.remove(tmp)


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
    task_md = _TASK_MD_CACHE.get(self.project_root, "")
    self.combined_instruction = (session.instruction or "") + ("\n\n" + task_md if task_md else "")
    self.expected_deliverables = extract_expected_deliverables(
        self.combined_instruction, session.workdir
    )
    self.expected_zip_members = extract_zip_expected_members(self.combined_instruction)
    if self.expected_zip_members and not any(p.lower().endswith(".zip") for p in self.expected_deliverables):
      seen_d = set(self.expected_deliverables)
      for mem in self.expected_zip_members:
        cand = mem if mem.startswith("/") else posixpath.normpath(posixpath.join(self.project_root, mem))
        if cand not in seen_d:
          seen_d.add(cand)
          self.expected_deliverables.append(cand)
    self.written_files: dict[str, str] = {}
    self.read_files: set[str] = set()
    self.read_counts: dict[str, int] = {}
    self.read_or_exec_count = 0
    self.input_read_count = 0
    self.has_mcp_tools = False
    self.mcp_call_count = 0
    self.mcp_called_tools: list[str] = []
    self._built_once = False
    self._stale_inputs: list[str] = []
    deliv_and_members = list(self.expected_deliverables) + list(self.expected_zip_members)
    self.referenced_inputs = extract_referenced_inputs(self.combined_instruction, deliv_and_members)
    self.exec_after_last_write = False
    self.last_scratch_py_unrun: str | None = None
    self.template_files: list[str] = list(_TEMPLATE_FILES_CACHE.get(self.project_root, []))
    self.started_at = time.time()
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
    if name in ("write_file", "edit_file") and resolved_path and not is_scratch_path(resolved_path):
      self._built_once = True
      self._stale_inputs.clear()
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
        if (not self._looks_like_input_read(cmd)) and any(
            k in low_cmd for k in ("python", "zip ", "tar ", "libreoffice", "soffice", "pandoc", "cp ", "mv ", " > ")
        ):  # fix5b: mark deliverable build
          self._built_once = True
          self._stale_inputs.clear()

  def annotate_result(self, name: str, args: dict[str, Any], result: str) -> str:
    if name == "bash" and "ModuleNotFoundError" in (result or ""):
      result = (result or "") + "\n[HINT: Use `python3` with stdlib `csv`/`json`/`zipfile`, `openpyxl`, `ezdxf`, and `docx` (import python-docx as `import docx`). `pandas` is NOT installed — use stdlib `csv` or `openpyxl` instead.]"
    hints: list[str] = []
    if name == "read_file" and self._last_resolved_path:
      low_res = result.lower()
      if not any(e in low_res for e in ("error: file not found", "no such file", "error: could not read")):
        base = posixpath.basename(self._last_resolved_path).lower()
        self.read_files.add(base)
        self.read_counts[base] = self.read_counts.get(base, 0) + 1
        if not is_scratch_path(self._last_resolved_path) and "/output/" not in self._last_resolved_path and base != "task.md":
          self.input_read_count += 1
          if self._built_once and base not in self._stale_inputs:
            self._stale_inputs.append(base)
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
          if rp.endswith(".py"):
            self.last_scratch_py_unrun = rp
        else:
          self.exec_after_last_write = False
    if name == "bash":
      cmd = str(args.get("command", ""))
      if (
          self.last_scratch_py_unrun
          and (
              self.last_scratch_py_unrun in cmd
              or posixpath.basename(self.last_scratch_py_unrun) in cmd
          )
          and not re.search(r"exit[_ ]code[:=\s]+[1-9]", result, re.I)
          and "Traceback (most recent call last):" not in result
          and "SyntaxError:" not in result
          and "IndentationError:" not in result
      ):
        self.last_scratch_py_unrun = None
      if re.search(
          r"(?:echo|printf|cat)\b[^\n]*>\s*['\"]?[^\s'\"]+\.(?:docx|xlsx|pdf|zip)\b",
          cmd,
          re.I,
      ):
        hints.append(
            "[TOOL HINT] NEVER create `.docx`, `.xlsx`, `.pdf`, or `.zip` files with `echo`/`printf`/`cat` redirection "
            "(that creates a corrupt plain-text file). Write a Python script to `/tmp/work.py` using `python-docx`/`openpyxl`/`zipfile` and run `python3 /tmp/work.py`."
        )
      if "exit code 127" in result and any(
          t in result for t in ("write_file", "edit_file", "read_file")
      ):
        hints.append(
            "[TOOL HINT] `write_file`, `edit_file`, and `read_file` are built-in function tools, "
            "NOT bash commands. Call them directly as tool calls (`read_file` also natively reads .pdf, .docx, .xlsx, and .dxf)."
        )
      if "doesn't have the following attributes: GlobalId" in result:
        hints.append("[TOOL HINT] In IFC4 (`ifcopenshell`), ONLY `IfcRoot` subtypes (`IfcProject`, `IfcSite`, `IfcBuilding`, `IfcBuildingStorey`, `IfcPipeSegment`, `IfcDuctSegment`, `IfcRel*`) accept `GlobalId`. Never pass `GlobalId` to `IfcPerson`, `IfcOrganization`, `IfcOwnerHistory`, `IfcCartesianPoint`, or `IfcPolyLoop`.")
      if "IfcPolyLoop" in result and "Pts" in result:
        hints.append("[TOOL HINT] In IFC4 (`ifcopenshell`), `IfcPolyLoop` uses `Polygon=[p1, p2, ...]` — NOT `Pts`. Validate with `ifcopenshell.open(...)`.")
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
            "[TOOL HINT] STOP writing Python via `python3 -c` or bash `echo '...' > /tmp/work.py` (shell quoting breaks parentheses/quotes). "
            "Use the `write_file` tool directly to save `/tmp/work.py` and run `python3 /tmp/work.py`."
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
      if "ModuleNotFoundError" in result:
        hints.append(
            "[TOOL HINT] That third-party Python package is NOT installed in this container. "
            "Rewrite the script using Python stdlib (`csv`, `json`, `math`, `collections`, `zipfile`) "
            "or packages listed as available in Workspace Reconnaissance (e.g., `openpyxl`, `ezdxf`, `PIL`) — do NOT retry importing the missing package."
        )
      if "Cannot convert" in result and "to Excel" in result:
        hints.append(
            "[TOOL HINT] `openpyxl` cannot write a Python list/dict/tuple into a single cell (commonly caused by passing a list-of-lists to `ws.append()` or placing a list inside a row). "
            "Convert every cell value to a scalar `str`/`int`/`float`/`None` and append one 1-D row at a time (`for row in rows: ws.append(row)`)."
        )
      if "ParserError" in result or "Error tokenizing data" in result:
        hints.append(
            "[TOOL HINT] That CSV has `#` metadata comment lines at the top. Read it with `pd.read_csv(path, comment='#')` (or filter lines starting with `#` in `csv.reader`) instead of `on_bad_lines='skip'`."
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
    paths_json = json.dumps(self.expected_deliverables)
    members_json = json.dumps(self.expected_zip_members)
    project_root_json = json.dumps(self.project_root)
    low_instr = (self.combined_instruction or "").lower()
    want_root = "at its root" in low_instr
    want_output_dir = ("output/" in low_instr or "submission/" in low_instr or "word memo" in low_instr)
    want_word_memo = ("word memo" in low_instr or "as a word" in low_instr or "word document" in low_instr)
    started_at = self.started_at
    cmd = (
        "python3 - <<'PY'\n"
        "import csv, io, json, os, re, zipfile\n"
        f"paths = {paths_json}\n"
        f"expected_members = {members_json}\n"
        f"project_root = {project_root_json}\n"
        f"want_root = {want_root!r}\n"
        f"want_output_dir = {want_output_dir!r}\n"
        f"want_word_memo = {want_word_memo!r}\n"
        f"started_at = {started_at!r}\n"
        "issues = []\n"
        "tmpl_bytes = {}\n"
        "tdir_all = os.path.join(project_root, 'templates')\n"
        "if os.path.isdir(tdir_all):\n"
        "  for tfn in os.listdir(tdir_all):\n"
        "    tp = os.path.join(tdir_all, tfn)\n"
        "    if os.path.isfile(tp) and os.path.getsize(tp) < 500000:\n"
        "      try:\n"
        "        tmpl_bytes[tfn.lower()] = open(tp, 'rb').read()\n"
        "      except OSError:\n"
        "        pass\n"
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
        'def validate_register_rows(label, rows, in_zip=None):\n'
        "  rows = [r for r in rows if any(str(c or '').strip() for c in r)]" "\n"
        '  rezip_note = f\' IMPORTANT: After updating `{label}`, re-create `{in_zip}` in write mode ("w").\' if in_zip else \'\'\n'
        "  if rows and re.match(r'^(?:[A-Z]{1,3}[-_]?\\d{1,4}|\\d+)$', str(rows[0][0] or '').strip()):\n"
        "    issues.append(f'Constraint register `{label}` is missing a header row (row 1 starts with data ID `{rows[0][0]}`). Add the exact column header row from task.md in row 1.{rezip_note}')\n"
        '  data_rows = rows[1:] if len(rows) > 1 else []\n'
        '  is_disp = "disposition" in str(label).lower()\n'
        '  reg_kind = "Disposition register" if is_disp else "Constraint register"\n'
        '  if len(data_rows) < 6:\n'
        "    issues.append(f'{reg_kind} `{label}` has only {len(data_rows)} data row(s). Extract ALL required rows from the project source documents. Edit your existing build script in place — do NOT drop any other deliverables!{rezip_note}')" "\n"
        '    return\n'
        "  blank_ids = sum(1 for r in data_rows if not str(r[0] if r else '').strip())\n"
        "  uniq_rows = len({tuple(str(c or '').strip() for c in r) for r in data_rows})\n"
        '  if blank_ids > 0 or (len(data_rows) >= 4 and uniq_rows <= 2):\n'
        "    issues.append(f'{reg_kind} `{label}` has {blank_ids} row(s) with blank column-1 ID and only {uniq_rows} unique row(s) out of {len(data_rows)} (stub/broken parser output). Populate real IDs and values parsed from the source files!{rezip_note}')" "\n"
        '    return\n'
        '  if is_disp:\n'
        '    return\n'
        "  hdr = [str(c or '').strip().lower() for c in rows[0]]" "\n"
        "  doc_idx = next((i for i, h in enumerate(hdr) if any(k in h for k in ('doc', 'source', 'authority'))), None)" "\n"
        "  clause_idx = next((i for i, h in enumerate(hdr) if any(k in h for k in ('clause', 'section', 'ref'))), None)" "\n"
        '  missing_cite, bad_brief, bad_superseded = 0, False, False\n'
        '  for r in data_rows:\n'
        "    doc_v = str(r[doc_idx]).strip() if (doc_idx is not None and doc_idx < len(r) and r[doc_idx] is not None) else ''" "\n"
        "    cls_v = str(r[clause_idx]).strip() if (clause_idx is not None and clause_idx < len(r) and r[clause_idx] is not None) else ''" "\n"
        '    if (doc_idx is not None and not doc_v) or (clause_idx is not None and not cls_v):\n'
        '      missing_cite += 1\n'
        '    dl = doc_v.lower()\n'
        "    if any(k in dl for k in ('instruction.md', 'task.md', 'task brief', 'prompt')):" "\n"
        '      bad_brief = True\n'
        "    if any(k in dl for k in ('superseded', 'cancelled', 'withdrawn', 'obsolete', 'non-adopted', 'not adopted')):" "\n"
        '      bad_superseded = True\n'
        '  if missing_cite > max(1, len(data_rows) // 5):\n'
        "    issues.append(f'Constraint register `{label}` has {missing_cite} row(s) missing document or clause citations. Cite an adopted project document and exact clause/table on every row.{rezip_note}')" "\n"
        '  if bad_brief:\n'
        "    issues.append(f'Constraint register `{label}` cites the task prompt instead of actual project standards/specifications.{rezip_note}')" "\n"
        '  if bad_superseded:\n'
        "    issues.append(f'Constraint register `{label}` cites a superseded/cancelled/non-adopted document in its document column — this causes an automatic register-family forfeit! Remove rejected documents from the register and record them only in your narrative memo (MOP.md / basis.md).{rezip_note}')" "\n"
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
        "      sheet_errs = []\n"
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
        "          data_rows = sum(1 for row in ws.iter_rows(min_row=hdr_row + 1, values_only=True) if sum(1 for v in row if v is not None and str(v).strip() != '') >= 2)\n"
        "          if missing_cols or data_rows == 0:\n"
        "            tags = []\n"
        "            if missing_cols: tags.append(f'missing_hdrs={missing_cols}')\n"
        "            if data_rows == 0: tags.append('data_rows=0')\n"
        "            tag_s = ', '.join(tags)\n"
        "            sheet_errs.append(f'{sn}({tag_s}; cols={tmpl_hdr[:8]})')\n"
        "      if missing_sheets or sheet_errs:\n"
        "        loc = f'`{label}` (inside `{in_zip}`)' if in_zip else f'`{label}`'\n"
        "        parts = []\n"
        "        if missing_sheets: parts.append(f'missing sheets {missing_sheets}')\n"
        "        if sheet_errs: parts.append('populate sheets: ' + '; '.join(sheet_errs))\n"
        "        tail = f' Then rebuild `{in_zip}` in write mode (w).' if in_zip else ''\n"
        "        issues.append(f'Excel {loc} failed template check — load `{tpath}` via openpyxl.load_workbook({tpath!r}), keep row 1 headers, and fill real computed rows below row 1: ' + ' | '.join(parts) + tail)\n"
        "    except Exception:\n"
        "      pass\n"
        "  else:\n"
        "    total_rows = sum(1 for sn in wb.sheetnames for r in wb[sn].iter_rows(values_only=True) if any(v is not None for v in r))\n"
        "    if total_rows < 2:\n"
        "      issues.append(f'Excel `{label}` has fewer than 2 non-empty rows.{rezip_note}')\n"
        '  for sn in wb.sheetnames:\n'
        "    if 'register' in label.lower() or 'register' in sn.lower():" "\n"
        "      if tpath and sum(1 for r in wb[sn].iter_rows(values_only=True) if any(v is not None and str(v).strip() for v in r)) < 16: issues.append(f'Excel `{label}` sheet `{sn}` is incomplete (fewer than 15 requirement rows). Extract and populate ALL requirements from the project criteria/RFP/standards.{rezip_note}')\n"
        "      validate_register_rows(f'{label}:{sn}', [list(r) for r in wb[sn].iter_rows(values_only=True)], in_zip=in_zip)" "\n"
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
        "def validate_ifc(label, raw_bytes, in_zip=None):\n"
        "  rezip_note = f' Re-create `{in_zip}` in write mode (w) after fixing.' if in_zip else ''\n"
        "  txt = raw_bytes.decode('utf-8', 'replace').strip()\n"
        "  up = txt.upper()\n"
        "  if not up.startswith('ISO-10303-21;') or 'HEADER;' not in up or 'DATA;' not in up or 'END-ISO-10303-21;' not in up:\n"
        "    issues.append(f'IFC `{label}` is NOT valid ISO-10303-21 STEP text ({len(raw_bytes)} bytes). NEVER write English prose into a `.ifc` file! Generate real STEP text starting with `ISO-10303-21;` (read `docs/example.ifc` if present or generate with `ifcopenshell`).{rezip_note}')\n"
        "    return\n"
        "  if not re.search(r'#\\d+\\s*=\\s*IFCPROJECT\\s*\\(', up) or not re.search(r'#\\d+\\s*=\\s*IFCBUILDING\\s*\\(', up):\n"
        "    issues.append(f'IFC `{label}` is missing real STEP entity definitions (`#n=IFCPROJECT(...)` and `#n=IFCBUILDING(...)`). Read `docs/example.ifc` if present and write complete IFC4 STEP entities for all required buildings/geometry.{rezip_note}')\n"
        "    return\n"
        "  try:\n"
        "    import ifcopenshell\n"
        "    if not in_zip and os.path.isfile(label):\n"
        "      m = ifcopenshell.open(label)\n"
        "    elif hasattr(ifcopenshell.file, 'from_string'):\n"
        "      m = ifcopenshell.file.from_string(txt)\n"
        "    else:\n"
        "      m = None\n"
        "    if m is not None and (not m.by_type('IfcProject') or not m.by_type('IfcBuilding')):\n"
        "      issues.append(f'IFC `{label}` parsed with ifcopenshell but is missing IfcProject or IfcBuilding entities.{rezip_note}')\n"
        "  except ImportError:\n"
        "    pass\n"
        "  except Exception as e:\n"
        "    issues.append(f'IFC `{label}` failed ifcopenshell parse check: {e}.{rezip_note}')\n"
        "\n"
        'for p in paths:\n'
        '  actual_p = p\n'
        '  if not os.path.isfile(actual_p):\n'
        '    target_base = os.path.basename(p).lower()\n'
        '    for dp, dns, fns in os.walk(project_root):\n'
        "      dns[:] = [d for d in dns if not d.startswith('.') and d not in ('templates', 'archive', '.apps_data')]" "\n"
        '      for fn in fns:\n'
        '        if fn.lower() == target_base:\n'
        '          cand = os.path.join(dp, fn)\n'
        '          if os.path.getmtime(cand) >= started_at and os.path.getsize(cand) > 0:\n'
        '            actual_p = cand\n'
        '            break\n'
        '      if actual_p != p:\n'
        '        break\n'
        '  if not os.path.isfile(actual_p):\n'
        "    if p.endswith('.zip') and expected_members:\n"
        "      tlist = sorted(os.listdir(tdir_all)) if os.path.isdir(tdir_all) else []\n"
        "      tnote = f' Exact files in `templates/`: {tlist} — use these exact filenames!' if tlist else ''\n"
        '      issues.append(f"Required zip `{os.path.basename(p)}` (expected at `{p}`) does not exist yet. Write ONE script `/tmp/build_all.py` to generate all {len(expected_members)} required members {expected_members} and pack them flat at the ZIP root in write mode.{tnote}")\n'
        '    else:\n'
        "      issues.append(f'Required deliverable `{os.path.basename(p)}` (expected at `{p}`) does not exist yet. Do not leave it under a draft or alternate filename — create `{os.path.basename(p)}` now.')" "\n"
        '    continue\n'
        '  if os.path.getsize(actual_p) == 0:\n'
        "    issues.append(f'Required deliverable `{actual_p}` is 0 bytes (empty).')" "\n"
        '    continue\n'
        "  if os.path.getmtime(actual_p) < started_at - 0.5:\n"
        "    issues.append(f'Required deliverable `{actual_p}` is still the unmodified pre-existing starter stub from before the run started. Read `{actual_p}` and overwrite IT IN PLACE with your complete solution (do NOT write to a different path!).')\n"
        "    continue\n"
        "  if actual_p.endswith('.docx'):" "\n"
        "    validate_docx(os.path.basename(actual_p), open(actual_p, 'rb').read())" "\n"
        "  elif actual_p.endswith('.xlsx'):" "\n"
        "    validate_xlsx(os.path.basename(actual_p), open(actual_p, 'rb').read())" "\n"
        "  elif actual_p.endswith('.csv') and 'register' in os.path.basename(actual_p).lower():" "\n"
        "    validate_register_rows(os.path.basename(actual_p), list(csv.reader(io.StringIO(open(actual_p, 'rb').read().decode('utf-8', 'replace')))))" "\n"
        "  elif actual_p.lower().endswith('.ifc'):\n"
        "    validate_ifc(actual_p, open(actual_p, 'rb').read())\n"
        "  elif actual_p.lower().endswith('.py'):\n"
        "    py_txt = open(actual_p, 'rb').read().decode('utf-8', 'replace')\n"
        "    if len(py_txt.strip()) < 150 or re.search(r'(NotImplementedError|Solution pending|\\bTODO\\b)', py_txt, re.I):\n"
        "      issues.append(f'Required Python deliverable `{actual_p}` is still a stub ({len(py_txt.strip())} chars). Implement the complete script at `{actual_p}` and execute it via `bash` to verify exit code 0.')\n"
        "  elif p.endswith('.zip'):\n"
        "    try:\n"
        "      zip_mtime = os.path.getmtime(p)\n"
        "      with zipfile.ZipFile(p) as zf:\n"
        "        infos = [i for i in zf.infolist() if not i.is_dir()]\n"
        "        names = [i.filename for i in infos]\n"
        "        if not names:\n"
        "          issues.append(f'Required zip `{p}` has 0 file entries.')\n"
        "          continue\n"
        "        dummy_names = [n for n in names if os.path.splitext(os.path.basename(n).lower())[0] in ('placeholder', 'dummy', 'temp', 'tmp', 'test', 'sample')]\n"
        "        if dummy_names:\n"
        "          issues.append(f'Zip `{p}` contains dummy/placeholder file(s) {dummy_names}. Remove them and package the real required deliverables.')\n"
        "        if len(names) != len(set(names)):\n"
        "          dups = sorted({n for n in names if names.count(n) > 1})\n"
        "          issues.append(f'Zip `{p}` contains duplicate entries {dups}. Rebuild it cleanly in write mode (`\"w\"`), never append mode (`\"a\"`).')\n"
        "        empty_entries = [i.filename for i in infos if i.file_size == 0]\n"
        "        if empty_entries:\n"
        "          issues.append(f'Zip `{p}` contains empty (0-byte) file(s): {empty_entries}')\n"
        "        empty_dirs = [i.filename for i in zf.infolist() if i.is_dir() and not any(n.startswith(i.filename) for n in names)]\n"
        "        if empty_dirs:\n"
        "          issues.append(f'Zip `{p}` contains empty directory entry(ies) {empty_dirs} with 0 files inside. Populate them and rebuild `{p}` in write mode (w).')\n"
        "        bad_keep = [n for n in names if os.path.basename(n).lower() in ('.keep', '.gitkeep') or n.lower().endswith('.zip')]\n"
        "        if bad_keep:\n"
        "          issues.append(f'Zip `{p}` contains forbidden junk/nested-zip entry(ies) {bad_keep}. Delete `.keep` from the zip and rebuild `{p}` with Python zipfile in write mode (w) — NEVER run `zip -r output/submission.zip output/`.')\n"
        "        if any(n.startswith(('output/', 'submission/')) for n in names):\n"
        "          issues.append(f'Zip `{p}` wraps files under an extra `output/` or `submission/` prefix ({names[:5]}), which breaks the grader. Rebuild `{p}` in write mode (w) with files at the ZIP ROOT (e.g. `arcname=os.path.relpath(src, out_dir)`), never via `zip -r output/submission.zip output/`.')\n"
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
        "        zip_sz = os.path.getsize(p)\n"
        "        if zip_sz > 25 * 1024 * 1024:\n"
        "          issues.append(f'Zip `{p}` is oversized ({zip_sz / (1024*1024):.1f} MiB, limit 25 MiB) — never pack `submission.zip` recursively into itself or zip raw `project/` inputs! Delete `{p}` and repack ONLY your finished deliverables in write mode (w).')\n"
        "        if expected_members:\n"
        "          present = set(names) if want_root else {os.path.basename(n) for n in names}\n"
        "          missing = [m for m in expected_members if m not in present]\n"
        "          if missing:\n"
        "            on_disk = [m for m in missing if os.path.isfile(os.path.join(project_root, 'output', m)) or os.path.isfile(os.path.join(project_root, m))]\n"
        "            not_yet = [m for m in missing if m not in on_disk]\n"
        "            disk_note = f' Already on disk in output/ (just pack them): {on_disk}.' if on_disk else ''\n"
        "            todo_note = f' Still need to be created: {not_yet}.' if not_yet else ''\n"
        "            issues.append(\n"
        "                f'Zip `{p}` is missing required file(s) at its root: {missing} (currently contains: {names}).{disk_note}{todo_note} '\n"
        "                'Repack ALL required members with Python zipfile in write mode (w) using arcname=os.path.basename(src) — NEVER shell zip -w or .keep.'\n"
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
        "          elif info.filename.lower().endswith('.pdf'):\n"
        "            raw_pdf = zf.read(info)\n"
        "            if not raw_pdf.startswith(b'%PDF-') or len(raw_pdf) < 500:\n"
        "              issues.append(f'PDF `{info.filename}` inside `{p}` is invalid or empty ({len(raw_pdf)} bytes). Generate a real PDF using reportlab/pymupdf and re-zip `{p}`.')\n"
        "          elif info.filename.lower().endswith('.dxf'):\n"
        "            raw_dxf = zf.read(info)\n"
        "            if b'ENTITIES' not in raw_dxf or b'EOF' not in raw_dxf or len(raw_dxf) < 200:\n"
        "              issues.append(f'DXF `{info.filename}` inside `{p}` is invalid or empty ({len(raw_dxf)} bytes). Generate it properly with `ezdxf` and re-zip `{p}`.')\n"
        "          elif info.filename.lower().endswith('.ifc'):\n"
        "            validate_ifc(info.filename, zf.read(info), in_zip=p)\n"
        "          elif info.filename.endswith(('.md', '.txt', '.csv', '.json', '.py')) and info.file_size < 500000:\n"
        "            raw_m = zf.read(info)\n"
        "            base_low = os.path.basename(info.filename).lower()\n"
        "            if base_low.endswith('.json') and base_low in tmpl_bytes:\n"
        "              try:\n"
        "                t_obj = json.loads(tmpl_bytes[base_low].decode('utf-8', 'replace'))\n"
        "                g_obj = json.loads(raw_m.decode('utf-8', 'replace'))\n"
        "                if isinstance(t_obj, dict) and isinstance(g_obj, dict):\n"
        "                  miss_k = [k for k in t_obj.keys() if k not in g_obj]\n"
        "                  if miss_k:\n"
        "                    issues.append(f'JSON `{info.filename}` inside `{p}` is missing required template key(s): {miss_k}. Preserve all top-level keys from `templates/{base_low}` and re-zip `{p}`.')\n"
        "              except Exception as je:\n"
        "                issues.append(f'JSON `{info.filename}` inside `{p}` is invalid JSON: {je}')\n"
        "            if base_low in tmpl_bytes and raw_m == tmpl_bytes[base_low]:\n"
        "              issues.append(f'File `{info.filename}` inside `{p}` is an unmodified copy of the starter template. Populate it with real computed values and re-zip `{p}`.')\n"
        "            txt = raw_m.decode('utf-8', 'replace')\n"
        "            if re.search(r'(\\b(?:TODO|FIXME|TBD|PLACEHOLDER)\\b|example\\.com|\\[Link to [^\\]]{1,40}\\]|<(?:LRFD or ASD|insert [^>]{1,40}|key of [^>]{1,40}|your [^>]{1,40}|select [^>]{1,40}|tbd|todo)>)', txt, re.I):\n"
        "              issues.append(f'File `{info.filename}` inside `{p}` still contains template placeholder/TODO text — replace with real engineering values and re-zip `{p}`.')\n"
        "            if base_low.endswith('.csv') and 'register' in base_low:" "\n"
        '              validate_register_rows(info.filename, list(csv.reader(io.StringIO(txt))), in_zip=p)\n'
        "            elif base_low.endswith('.csv'):\n"
        "              _crows = [r for r in csv.reader(io.StringIO(txt)) if any(str(c or '').strip() for c in r)]\n"
        "              if len(_crows) < 2 or len(_crows[0]) < 2:\n"
        "                issues.append(f'CSV `{info.filename}` inside `{p}` is a stub/empty ({len(_crows)} row(s), {len(_crows[0]) if _crows else 0} col(s)). Populate it with the exact column headers from task.md and ALL real computed data rows, then rebuild `{p}` in write mode (w).')\n"
        "            if base_low.endswith('.md') and len(txt.strip()) < 150:\n"
        "              issues.append(f'Markdown file `{info.filename}` inside `{p}` is a stub ({len(txt.strip())} chars). Write the complete engineering narrative citing governing documents, clauses, calculations, and results, then rebuild `{p}` in write mode (w).')\n"
        "    except Exception as e:\n"
        "      zsz = os.path.getsize(p) if os.path.isfile(p) else 0\n"
        "      sz_note = f' (size={zsz/(1024*1024):.1f} MiB — delete it and avoid zipping output/ into itself!)' if zsz > 25 * 1024 * 1024 else ''\n"
        "      issues.append(f'Required zip `{p}` is invalid/corrupt: {e}{sz_note}')\n"
        "checked = {os.path.realpath(p) for p in paths if os.path.exists(p)}\n"
        "zipped_bases = set()\n"
        "for _zp in paths:\n"
        "  if _zp.endswith('.zip') and os.path.isfile(_zp):\n"
        "    try:\n"
        "      with zipfile.ZipFile(_zp, 'r') as _zf:\n"
        "        zipped_bases.update(os.path.basename(n).lower() for n in _zf.namelist())\n"
        "    except Exception:\n"
        "      pass\n"
        "scan_roots = []\n"
        "for r in (project_root, '/filesystem', '/app/files', '/app/output'):\n"
        "  if r and os.path.isdir(r):\n"
        "    rr = os.path.realpath(r)\n"
        "    if rr not in scan_roots:\n"
        "      scan_roots.append(rr)\n"
        "for r in scan_roots:\n"
        "  for dp, dns, fns in os.walk(r):\n"
        "    dns[:] = [d for d in dns if not d.startswith('.') and d not in ('__pycache__', 'node_modules', '.apps_data')]\n"
        "    for fn in fns:\n"
        "      low = fn.lower()\n"
        "      if not low.endswith(('.docx', '.xlsx', '.pdf', '.zip', '.csv', '.ifc')):\n"
        "        continue\n"
        "      fp = os.path.join(dp, fn)\n"
        "      rp = os.path.realpath(fp)\n"
        "      if rp in checked or low in zipped_bases:\n"
        "        continue\n"
        "      try:\n"
        "        st = os.stat(fp)\n"
        "      except OSError:\n"
        "        continue\n"
        "      if st.st_mtime < started_at:\n"
        "        continue\n"
        "      checked.add(rp)\n"
        "      if st.st_size == 0:\n"
        "        issues.append(f'Created deliverable `{fp}` is 0 bytes (empty).')\n"
        "        continue\n"        "      if any(os.path.basename(fp).lower() == k for k in tmpl_bytes) and open(fp, 'rb').read() == tmpl_bytes[os.path.basename(fp).lower()]:\n"
        "        issues.append(f'File `{fp}` in `output/` is an unmodified template copy. Populate it with computed engineering values before finishing.')\n"
        "        continue\n"
        "      raw = open(fp, 'rb').read()\n"
        "      if low.endswith('.docx'):\n"
        "        validate_docx(fp, raw)\n"
        "      elif low.endswith('.xlsx'):\n"
        "        validate_xlsx(fp, raw)\n"
        "      elif low.endswith('.csv') and 'register' in os.path.basename(fp).lower():" "\n"
        "        validate_register_rows(os.path.basename(fp), list(csv.reader(io.StringIO(raw.decode('utf-8', 'replace')))))" "\n"
        "      elif low.endswith('.csv'):\n"
        "        _crows = [r for r in csv.reader(io.StringIO(raw.decode('utf-8', 'replace'))) if any(str(c or '').strip() for c in r)]\n"
        "        if len(_crows) < 2 or len(_crows[0]) < 2:\n"
        "          issues.append(f'Created CSV `{fp}` is a stub/empty ({len(_crows)} row(s), {len(_crows[0]) if _crows else 0} col(s)). Populate it with real column headers and computed data rows.')\n"
        "      elif low.endswith('.pdf'):\n"
        "        if not raw.startswith(b'%PDF-') or len(raw) < 500:\n"
        "          issues.append(f'Created PDF `{fp}` is invalid or empty ({len(raw)} bytes). Generate a real PDF using a Python PDF library.')\n"
        "      elif low.endswith('.zip'):\n"
        "        if not zipfile.is_zipfile(io.BytesIO(raw)):\n"
        "          issues.append(f'Created zip `{fp}` is invalid/corrupt. Build it with Python zipfile in write mode (\"w\").')\n"
        "      elif low.endswith('.ifc'):\n"
        "        validate_ifc(fp, raw)\n"
        "if not paths and want_output_dir:\n"
        "  new_out_files = []\n"
        "  for out_cand in (os.path.join(project_root, 'output'), '/app/files/output', '/filesystem/output'):\n"
        "    if os.path.isdir(out_cand):\n"
        "      for dp, _, fns in os.walk(out_cand):\n"
        "        for fn in fns:\n"
        "          if fn.startswith('.'): continue\n"
        "          fp = os.path.join(dp, fn)\n"
        "          try:\n"
        "            st = os.stat(fp)\n"
        "          except OSError:\n"
        "            continue\n"
        "          if st.st_size > 0 and st.st_mtime >= started_at:\n"
        "            new_out_files.append(fp)\n"
        "  if not new_out_files and not checked:\n"
        "    if want_word_memo:\n"
        "      issues.append('No Word memo (.docx) deliverable has been created under `output/` yet. Write `/tmp/build_memo.py` using `python-docx` to generate `output/<memo>.docx` and run `python3 /tmp/build_memo.py` before finishing.')\n"
        "    else:\n"
        "      issues.append('No deliverable files have been created under `output/` yet. Generate and save all required deliverables under `output/` before finishing.')\n"
        "  elif want_word_memo and not any(f.lower().endswith('.docx') for f in list(new_out_files) + list(checked)):\n"
        "    issues.append('The task requires a Word memo (`.docx`) under `output/`, but no `.docx` file was generated. Create it with `python-docx` via `/tmp/build_memo.py` before finishing.')\n"
        "for _dp in paths:\n"
        "  if isinstance(_dp, str) and _dp.lower().endswith('.docx') and os.path.isfile(_dp):\n"
        "    try:\n"
        "      import xml.etree.ElementTree as _ET\n"
        "      with zipfile.ZipFile(_dp) as _zf:\n"
        "        _root = _ET.fromstring(_zf.read('word/document.xml'))\n"
        "        _dtxt = ' '.join(''.join(_e.itertext()).strip() for _e in _root.iter() if _e.tag.endswith('}p'))\n"
        "      _dlow = _dtxt.lower()\n"
        "      if len(_dtxt.strip()) < 350 or any(_k in _dlow for _k in ('placeholder', 'please update with', 'please review and update', 'insert details', '[todo')):\n"
        "        issues.append(f'Word document `{_dp}` is a stub/placeholder ({len(_dtxt.strip())} chars). Replace it with the complete engineering response citing every audited schedule defect, adopted code breach, required rework, responsible party, and inspection/permit hold.')\n"
        "      elif '```' in _dtxt or 'mcp openproject' in _dlow:\n"
        "        issues.append(f'Word document `{_dp}` contains raw Markdown fences or fake CLI commands. Format cleanly in Word and call OpenProject via JSON mcp_call.')\n"
        "    except Exception as _ex:\n"
        "      issues.append(f'Word document `{_dp}` is unreadable/corrupt: {_ex}')\n"
        "print(json.dumps(issues))\n"
        "PY"
    )
    try:
      res = await self.session.exec(cmd, 30)
      return json.loads(res.get("output", "").strip().splitlines()[-1])
    except Exception:
      return []

  async def check_before_done(self, finish_margin: float, reply_text: str = "") -> str | None:
    hard_cap = MAX_VERIFY_RETRIES + 6
    if not ENABLE_VERIFY_GATE or self.retries >= hard_cap:
      return None
    left = self.session.time_left()
    if left is not None and left < finish_margin + 90:
      return None

    if self.retries >= MAX_VERIFY_RETRIES:
      hard_issues = await self.missing_deliverables()
      if not hard_issues:
        return None
      self.retries += 1
      await self.session.log(
          f"verify_gate hard-blocked premature exit (attempt {self.retries}/{hard_cap}): "
          f"{len(hard_issues)} issue(s)"
      )
      if any("not a zip file" in m.lower() or "dxf `" in m.lower() for m in hard_issues):
        hard_issues.append(
            "CRITICAL FIX: Your script wrote plain text into a binary .xlsx/.dxf file. "
            "NEVER use open('*.xlsx', 'w') or open('*.dxf', 'w') — edit `/tmp/build_all.py` to use "
            "`openpyxl.Workbook()` (or `openpyxl.load_workbook(...)`) + `wb.save(...)` and `ezdxf.new()` + `doc.saveas(...)`. "
            "Do NOT re-run `/tmp/build_all.py` unchanged!"
        )
      bullet_list = "\n".join(f"{i+1}. {msg}" for i, msg in enumerate(hard_issues))
      if self.template_files:
        t_hint = f"Load exact starter template(s) {self.template_files} (keep headers), "
      else:
        t_hint = "Note: this workspace has NO `templates/` directory — do NOT access `templates/`. "
      wants_zip = any(str(d).lower().endswith(".zip") for d in (self.expected_deliverables or []))
      if wants_zip:
        action_tail = (
            f"{t_hint}Update your existing `/tmp/build_all.py` (keep ALL already-built deliverables), "
            "generate every required member in `output/`, pack them flat at the root of `output/submission.zip` "
            "using Python `zipfile.ZipFile(..., 'w')` (never shell `zip -w` or `.keep`), and print `namelist()`."
        )
      else:
        action_tail = (
            f"Write/update the exact required deliverable(s) {self.expected_deliverables} directly in place "
            "(do NOT invent a submission.zip if not requested), and run your script via `bash` to verify exit code 0."
        )
      return (
          "HARD VERIFICATION FAILURE — required deliverable(s) are still missing or invalid. "
          "Do NOT write tutorial instructions for the user; execute tools (`write_file`, `bash`) yourself right now:\n"
          f"{bullet_list}\n\n"
          f"{action_tail}\n"
          "Before finishing, double-check that all numerical calculations were computed via Python "
          "(not mental math) and that every engineering quantity carries explicit, consistent units "
          "(e.g., kW/kVA, MPa/kPa, mm/m, N/kN)."
      )

    issues: list[str] = []

    is_real_task = self.workspace_file_count >= 5 or len(self.session.instruction) > 300
    min_reads = 5 if self.workspace_file_count >= 15 else 3
    if is_real_task and self.input_read_count < min_reads and self.retries < 5:
      read_json = json.dumps(sorted(self.read_files))
      root_json = json.dumps(self.project_root)
      try:
        rchk = await self.session.exec(
            "python3 - <<'PY'\n"
            "import json, os\n"
            f"root = {root_json}\n"
            f"read_set = set({read_json})\n"
            "cands = []\n"
            "for dp, dns, fns in os.walk(root):\n"
            "  dns[:] = sorted(d for d in dns if not d.startswith('.') and d.lower() not in ('output', 'submission', '90_archive', 'archive', 'library', '__pycache__'))\n"
            "  for fn in sorted(fns):\n"
            "    fl = fn.lower()\n"
            "    if fl in read_set or 'superseded' in fl or fl in ('task.md', 'instruction.md', '.keep', 'sha256sums'): continue\n"
            "    if not fl.endswith(('.pdf', '.docx', '.xlsx', '.csv', '.txt', '.md', '.json', '.dxf', '.png')): continue\n"
            "    cands.append(os.path.join(dp, fn))\n"
            "def _p(fp):\n"
            "  pl = fp.lower()\n"
            "  for i, k in enumerate(('/30_', '/40_', '/70_', '/00_', '/10_', '/20_', '/project/', '/templates/')):\n"
            "    if k in pl: return (i, fp)\n"
            "  return (20, fp)\n"
            "print(json.dumps(sorted(cands, key=_p)[:6]))\n"
            "PY",
            15,
        )
        top_unread = json.loads(rchk.get("output", "").strip().splitlines()[-1])
      except Exception:
        top_unread = []
      if top_unread:
        self.retries += 1
        await self.session.log(
            f"verify_gate early-read gate (attempt {self.retries}/{MAX_VERIFY_RETRIES}): {self.input_read_count} read"
        )
        flist = "\n".join(f"- `{fp}`" for fp in top_unread)
        return (
            f"PHASE 1 INCOMPLETE — you have only read {self.input_read_count} project/template file(s). "
            "Do NOT write code or deliverables yet. Invoke the `read_file` JSON tool right now on these key files first:\n"
            f"{flist}\n\n"
            "Call `read_file` on the first unread file above right now."
        )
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

    if self.retries < 6:
      std_prefixes = ("NEC-", "NFPA-", "IEEE-", "ASTM-", "ASCE-", "IEC-", "ISO-", "ANSI-", "UL-", "NEMA-", "IBC-", "IFC-", "REV-")
      instr_txt = self.session.instruction or ""
      low_instr_txt = instr_txt.lower()
      proj_ids = []
      for tok in re.findall(r"\b[A-Z]{2,5}-\d{2,4}(?:-\d{2,4})?\b", instr_txt):
        if not tok.startswith(std_prefixes) and tok not in proj_ids:
          proj_ids.append(tok)
      _deliv_bases = [posixpath.basename(dp).lower() for dp in self.expected_deliverables]
      for stem in re.findall(r"\b[A-Za-z0-9]+(?:_[A-Za-z0-9-]+){2,}\b", instr_txt):
        if stem not in proj_ids and not any(stem.lower() in db for db in _deliv_bases):
          proj_ids.append(stem)
      _stop = {
          "office", "complex", "solar", "field", "project", "program", "review",
          "letter", "draft", "document", "permission", "operate", "system",
          "operations", "center", "realty", "partners", "community", "backlog",
          "openproject", "company", "engineering", "distribution", "protection",
          "planning", "group", "separate", "nothing", "matters", "working",
          "record", "stands", "before", "after", "under", "check", "summary",
          "schedule", "design", "study", "model", "sheet", "revision", "permit",
          "request", "reply", "checklist", "standard", "standards", "agreement",
          "contract", "executed", "approval", "final", "report", "reports",
          "status", "queue", "position", "these", "records", "outside", "issued",
          "keeps", "behind", "their", "which", "whether", "anything", "including",
          "recording", "determination", "settled", "utility", "utilities", "alleniom",
      }
      cands = []
      for w in re.findall(r"\b[A-Z][a-z]{4,}\b", instr_txt):
        wl = w.lower()
        if wl not in _stop and wl not in cands:
          cands.append(wl)
      for dp in self.expected_deliverables:
        for part in re.split(r"[^a-zA-Z0-9]+", posixpath.splitext(posixpath.basename(dp))[0]):
          pl = part.lower()
          if len(pl) >= 5 and pl not in _stop and pl not in cands:
            cands.append(pl)
      want_telem = any(k in low_instr_txt for k in ("rtu", "scada", "telemetry"))
      if proj_ids or cands or want_telem:
        deliv_low = {posixpath.basename(p).lower() for p in self.expected_deliverables}
        try:
          pchk = await self.session.exec(
              "python3 - <<'PY'\n"
              "import json, os\n"
              f"ids = {json.dumps([x.lower() for x in proj_ids])}\n"
              f"cands = {json.dumps(cands[:12])}\n"
              f"want_telem = {want_telem!r}\n"
              f"read_set = {json.dumps(sorted(self.read_files))}\n"
              f"deliv_set = {json.dumps(sorted(deliv_low))}\n"
              "all_f = []\n"
              "for r in ['/filesystem', '/app/files', os.getcwd()]:\n"
              "  if not os.path.isdir(r): continue\n"
              "  for dp, dns, fns in os.walk(r):\n"
              "    dns[:] = [d for d in dns if not d.startswith('.') and d.lower() not in ('output', 'submission', 'templates', 'superseded', 'archive', '.apps_data')]\n"
              "    for fn in fns:\n"
              "      fp = os.path.join(dp, fn)\n"
              "      if fp not in all_f: all_f.append(fp)\n"
              "rare = [c for c in cands if 1 <= sum(1 for fp in all_f if c in os.path.basename(fp).lower()) <= 12]\n"
              "unread = []\n"
              "for fp in all_f:\n"
              "  fl = os.path.basename(fp).lower()\n"
              "  if fl in read_set or fl in deliv_set or '/90_archive/' in fp.lower() or 'superseded' in fl: continue\n"
              "  m = any(pid in fl for pid in ids) or any(c in fl for c in rare)\n"
              "  if (not m) and want_telem and '/standards/' in fp.lower() and 'telemetry' in fl: m = True\n"
              "  if m: unread.append(fp)\n"
              "def _prio(fp):\n"
              "  p = fp.lower()\n"
              "  if '/library/' in p: return (99, fp)\n"
              "  for i, d in enumerate(('/templates/', '/drawings/', '/addenda/', '/criteria/', '/product_data/', '/project/30_', '/project/40_', '/project/70_', '/project/00_', '/project/', '/contracts/', '/correspondence/', '/standards/', '/commissioning/', '/equipment/')):\n"
              "    if d in p: return (i, fp)\n"
              "  return (50, fp)\n"
              "print(json.dumps(sorted(unread, key=_prio)[:10]))\n"
              "PY",
              15,
          )
          unread_proj = json.loads(pchk.get("output", "").strip().splitlines()[-1])
        except Exception:
          unread_proj = []
        if unread_proj:
          issues.append(
              "You have NOT inspected all project-specific files (contracts/ISAs, correspondence, standards, and schedules) matching this site/project: "
              + ", ".join(unread_proj)
              + ". Call `read_file` on EVERY one of these files, cross-check contractual terms, standards, power/telemetry dependencies, and equipment schedules, and update your deliverable before finishing."
          )
    if self._stale_inputs and self.retries < 3:
      _delivs = {posixpath.basename(p).lower() for p in (getattr(self, "expected_deliverables", None) or getattr(self, "deliverables", None) or getattr(self, "written_files", None) or [])}
      _fresh_inputs = [f for f in self._stale_inputs if f not in _delivs]
      if _fresh_inputs:
        issues.append(
            f"Stale deliverable: you read new project/schedule file(s) {_fresh_inputs[:6]} AFTER your last deliverable write/build, "
            "so the deliverable on disk does not reflect those files. Audit every row of those newly read files for code breaches, "
            "defects, or requirements, update and REBUILD your deliverable(s), and verify before finishing."
        )
    if self.has_mcp_tools and self.retries < 3:
      _low_ins = (self.session.instruction or "").lower()
      if "openproject" in _low_ins and any(k in _low_ins for k in ("work package", "ticket", "issue")) and any(k in _low_ins for k in ("open ", "create ", "update ", "add ", "log ")):
        _called = getattr(self, "mcp_called_tools", [])
        _has_op_write = any("openproject" in t and any(v in t for v in ("create", "update", "patch", "post", "add", "edit")) for t in _called)
        if not _has_op_write:
          issues.append(
              "The prompt requires creating/updating an OpenProject work package via MCP, but no OpenProject write tool has run yet "
              "(read-only calendar calls do not count, and `mcp_call` is a JSON tool—never run it in bash). "
              "Invoke the `mcp_find` tool with query `openproject create work_package`, look up the target project ID, "
              "and invoke `mcp_call` to create the work package before finishing."
          )
    if self.has_mcp_tools and self.mcp_call_count == 0 and self.retries < 3:
      issues.append(
          "This task exposes live workspace MCP tools (such as email, calendar, OpenProject, or wiki), "
          "but you have made 0 MCP tool calls. Query relevant emails, calendar events, and open tickets for this project "
          "(for scheduled inspections, holds, or required updates) before finalizing your deliverable."
      )

    issues.extend(await self.missing_deliverables())
    if not self.expected_deliverables and self.retries < 3:
      _low_i = (self.session.instruction or "").lower()
      if any(k in _low_i for k in ("saved as", "save it as", "save as", ".docx", ".xlsx", ".pdf", ".csv", ".zip", "memo", "report")):
        try:
          _zchk = await self.session.exec(
              "python3 - <<'PY'\n"
              "import os\n"
              f"t0 = {self.started_at - 1.0!r}\n"
              "new_f = []\n"
              "for r in ['/filesystem', '/app/files']:\n"
              "  if not os.path.isdir(r): continue\n"
              "  for dp, dns, fns in os.walk(r):\n"
              "    dns[:] = [d for d in dns if not d.startswith('.') and d.lower() != '.apps_data']\n"
              "    for fn in fns:\n"
              "      fp = os.path.join(dp, fn)\n"
              "      try:\n"
              "        if os.path.getmtime(fp) >= t0: new_f.append(fp)\n"
              "      except OSError: pass\n"
              "print(len(new_f))\n"
              "PY",
              15,
          )
          _n_new = int((_zchk.get("output", "0").strip().splitlines() or ["0"])[-1])
        except Exception:
          _n_new = 1
        if _n_new == 0:
          issues.append(
              "No deliverable file was created or updated in `/filesystem` yet. "
              "Generate the requested deliverable file on disk, verify it opens cleanly with exit code 0, and only then finish."
          )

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

    if self.last_scratch_py_unrun:
      issues.append(
          f"You last modified `{self.last_scratch_py_unrun}` without running it to completion (exit code 0). "
          f"Execute `python3 {self.last_scratch_py_unrun}` via `bash`, verify exit code 0 and its printed results, "
          "and confirm your deliverables reflect the computed values before finishing."
      )

    if reply_text and not issues and not self._built_once and self.expected_deliverables:
      low_r = reply_text.lower()
      if any(k in low_r for k in ("follow these steps", "to resolve the issue", "run this script", "execute the following")):
        issues.append(
            "Do NOT output step-by-step instructions for the user — you are the autonomous agent. "
            "Use `write_file` and `bash` to generate and verify every required deliverable yourself right now."
        )
    if not issues:
      return None

    self.retries += 1
    await self.session.log(
        f"verify_gate blocked premature exit (attempt {self.retries}/{MAX_VERIFY_RETRIES}): "
        f"{len(issues)} issue(s)"
    )
    if any("not a zip file" in m.lower() or "dxf `" in m.lower() for m in issues):
      issues.append(
          "CRITICAL FIX: Your script wrote plain text into a binary .xlsx/.dxf file. "
          "NEVER use open('*.xlsx', 'w') or open('*.dxf', 'w') — edit `/tmp/build_all.py` to use "
          "`openpyxl.Workbook()` (or `openpyxl.load_workbook(...)`) + `wb.save(...)` and `ezdxf.new()` + `doc.saveas(...)`. "
          "Do NOT re-run `/tmp/build_all.py` unchanged!"
      )
    bullet_list = "\n".join(f"{i+1}. {msg}" for i, msg in enumerate(issues))
    _check_ifc_and_json(self.project_root, issues)
    return (
        "VERIFICATION CHECK FAILED — do NOT finish yet. Fix every issue below using your tools:\n"
        f"{bullet_list}\n\n"
        "Fix these issues in place inside the project directory, re-pack any `.zip` archive in `'w'` mode, "
        "and only then give your final summary."
    )
