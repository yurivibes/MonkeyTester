"""POST /api/run-test uploads: the multipart parser and the test-file layout check.

parse_multipart_form reads a multipart/form-data body (stdlib only, the
whole body in memory, capped by MT_MAX_UPLOAD_MB). plan_test_upload checks
the uploaded test files, snapshot baselines and `@file:` payloads of a
single- or multi-case upload and decides where each is staged; app.py's
handle_run_test stages them and launches the runner. No I/O besides reading
the request body. Stdlib only.
"""
import os
import re
import sys
from pathlib import Path

import security_utils as sec

# case_order is the runner's case run order, shared with the viewer.
sys.path.insert(0, str(Path(__file__).resolve().parent / "mt-tests" / "scripts"))
import case_order  # noqa: E402

MAX_APK_BYTES = 500 * 1024 * 1024
MAX_TXT_BYTES = 2 * 1024 * 1024
# SNAPSHOT baselines uploaded with a case: snapshots/<platform>/<W>x<H>@<scale>x/<name>.png
SNAPSHOT_PATH_RE = re.compile(
    r"^snapshots/(android|ios)/\d{2,5}x\d{2,5}@\d+(\.\d+)?x/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\.png$")
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_BUILD_LOG_BYTES = 2 * 1024 * 1024
MAX_SNAPSHOT_FILES = 1000
CASE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
# Payload files a case's tests reference with `@file:<rel>` (sent as `payloads`
# parts, staged next to the tests): each path segment is a safe name.
PAYLOAD_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}$")
MAX_PAYLOAD_BYTES = 4096
MAX_PAYLOAD_FILES_PER_CASE = 32


def parse_multipart_form(handler, max_body_bytes=None):
    """Hand-rolled multipart/form-data parser (stdlib only).

    Returns (fields, files):
      fields: {name: str}                                   -- plain form fields
      files:  {name: [{"filename": str, "content": bytes}]} -- file parts,
              grouped by field name (an <input multiple> produces several
              parts sharing the same name).
    """
    ctype = handler.headers.get("Content-Type", "")
    if not ctype.startswith("multipart/form-data"):
        raise ValueError("Expected multipart/form-data request")

    boundary = None
    for chunk in ctype.split(";"):
        chunk = chunk.strip()
        if chunk.startswith("boundary="):
            boundary = chunk[len("boundary="):].strip('"')
    if not boundary:
        raise ValueError("Missing multipart boundary")

    if max_body_bytes is None:
        max_body_bytes = sec.max_upload_bytes()
    try:
        length = sec.body_length(handler.headers, max_body_bytes)
    except sec.BodyError as e:
        raise ValueError(e.message) from None
    if length <= 0:
        raise ValueError("Empty request body")

    body = handler.rfile.read(length)
    delimiter = b"--" + boundary.encode()

    fields, files = {}, {}
    for part in body.split(delimiter):
        if part in (b"", b"--\r\n", b"--"):
            continue
        part = part[2:] if part[:2] == b"\r\n" else part  # strip leading CRLF after delimiter
        header_blob, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            continue  # not a real part (e.g. trailing "--")
        if content.endswith(b"\r\n"):
            content = content[:-2]

        headers = {}
        for line in header_blob.split(b"\r\n"):
            if b":" in line:
                k, _, v = line.partition(b":")
                headers[k.strip().lower().decode()] = v.strip().decode()

        disp = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', disp)
        file_m = re.search(r'filename="([^"]*)"', disp)
        if not name_m:
            continue
        field = name_m.group(1)

        if file_m and file_m.group(1):
            files.setdefault(field, []).append({
                "filename": os.path.basename(file_m.group(1)),  # strip any client-sent path
                "path": file_m.group(1),  # as sent; only for parts that validate it (snapshots, payloads)
                "content": content,
            })
        else:
            fields[field] = content.decode("utf-8", errors="replace")

    return fields, files


def _payload_rel_error(rel):
    """Why `rel` is not an acceptable payload path inside a case, or None.
    It must be relative, posix, normalized, made of safe names, and not a
    `.txt` at the case root (the runner would run that as a test)."""
    if not rel or "\\" in rel or rel.startswith("/"):
        return "must be a relative posix path"
    segments = rel.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            return "must be normalized (no empty, '.' or '..' segments)"
        if not PAYLOAD_SEGMENT_RE.match(seg):
            return ("may only use letters, digits, _ . - in each path segment "
                    "(not starting with '.')")
    if len(segments) == 1 and seg.lower().endswith(".txt"):
        return "is a .txt at the case root, which would run as a test"
    return None


def _plan_payloads(payload_parts, multi, cases, staged_paths):
    """Check the `payloads` parts of an upload; return ([(rel_path, bytes)], None)
    or (None, error). In a multi-case upload each part's path is
    `<case>/<rel>` for an uploaded case, in a single-case upload `<rel>`."""
    files, per_case = [], {}
    taken = set(staged_paths)
    dirs = {"/".join(p.split("/")[:i]) for p in taken for i in range(1, p.count("/") + 1)}
    for f in payload_parts:
        sent = f.get("path") or ""
        if multi:
            case, sep, rel = sent.partition("/")
            if not sep or case not in cases:
                return None, f"Payload {sent!r} must be <case>/<path> for an uploaded case"
        else:
            case, rel = "", sent
        problem = _payload_rel_error(rel)
        if problem:
            return None, f"Payload {sent!r} {problem}"
        if len(f["content"]) > MAX_PAYLOAD_BYTES:
            return None, f"Payload {sent!r} is larger than {MAX_PAYLOAD_BYTES} bytes"
        if not f["content"]:
            return None, f"Payload {sent!r} is empty (boards stage 1-{MAX_PAYLOAD_BYTES} bytes)"
        dest = f"{case}/{rel}" if multi else rel
        parents = {"/".join(dest.split("/")[:i]) for i in range(1, dest.count("/") + 1)}
        if dest in taken or dest in dirs or parents & taken:
            return None, f"Payload {sent!r} collides with another uploaded file"
        per_case[case] = per_case.get(case, 0) + 1
        if per_case[case] > MAX_PAYLOAD_FILES_PER_CASE:
            where = f"case {case}" if multi else "the case"
            return None, f"At most {MAX_PAYLOAD_FILES_PER_CASE} payload files per case ({where})"
        taken.add(dest)
        dirs |= parents
        files.append((dest, f["content"]))
    return files, None


def plan_test_upload(txt_parts, snapshot_parts, payload_parts=()):
    """Check the test files of a /api/run-test upload and decide where each
    one is staged (relative to the run's tests dir).

    Two layouts:
    - single case: flat ``INSTRUCTION.txt`` + test ``.txt`` files, snapshots
      as ``snapshots/<platform>/<W>x<H>@<scale>x/<name>.png``;
    - multi-case (one run for every case of a CI build): every test file is
      sent as ``<case>/<file>.txt`` and every snapshot as
      ``<case>/snapshots/...``; each case needs its own INSTRUCTION.txt and at
      least one test.

    `payload_parts` are the files the tests reference with `@file:<rel>`:
    sent as ``<rel>`` (single case) or ``<case>/<rel>`` (multi-case) and
    staged at that path next to the case's tests (see _plan_payloads).

    Returns ({"cases": [names] or [], "files": [(rel_path, bytes)]}, None) or
    (None, error).
    """
    for f in txt_parts:
        if len(f["content"]) > MAX_TXT_BYTES:
            return None, f"{f['filename']} exceeds size limit"
    if len(snapshot_parts) > MAX_SNAPSHOT_FILES:
        return None, f"At most {MAX_SNAPSHOT_FILES} snapshot baselines per run"
    for f in snapshot_parts:
        if not (0 < len(f["content"]) <= MAX_SNAPSHOT_BYTES) or not f["content"].startswith(b"\x89PNG"):
            return None, f"Snapshot {f['path']} is not a PNG within the size limit"

    multi = any("/" in (f.get("path") or "") for f in txt_parts)
    files = []
    if not multi:
        names = [f["filename"] for f in txt_parts]
        if names.count("INSTRUCTION.txt") != 1:
            return None, "Exactly one INSTRUCTION.txt file is required"
        if len(names) < 2:
            return None, "At least one test .txt file (besides INSTRUCTION.txt) is required"
        for f in snapshot_parts:
            if not SNAPSHOT_PATH_RE.match(f["path"]):
                return None, (f"Snapshot {f['path']!r} must be "
                              f"snapshots/<android|ios>/<W>x<H>@<scale>x/<name>.png")
        files += [(f["filename"], f["content"]) for f in txt_parts]
        files += [(f["path"], f["content"]) for f in snapshot_parts]
        payloads, error = _plan_payloads(payload_parts, False, [], [p for p, _ in files])
        if error:
            return None, error
        return {"cases": [], "files": files + payloads}, None

    by_case = {}
    for f in txt_parts:
        path = f.get("path") or ""
        if path == "SETUP.txt" and f["filename"] == "SETUP.txt":
            # Older submit.py versions upload mt-tests/SETUP.txt; it is no
            # longer used (cases run in case_order order), so drop it.
            continue
        case, sep, name = path.partition("/")
        if not sep or not CASE_NAME_RE.match(case) or name != f["filename"] or "/" in name:
            return None, f"Test file {f.get('path')!r} must be <case>/<file>.txt in a multi-case upload"
        by_case.setdefault(case, []).append(f)
    for case, parts in sorted(by_case.items(), key=lambda kv: case_order.case_sort_key(kv[0])):
        names = [p["filename"] for p in parts]
        if names.count("INSTRUCTION.txt") != 1:
            return None, f"Case {case}: exactly one INSTRUCTION.txt file is required"
        if len(names) < 2:
            return None, f"Case {case}: at least one test .txt file (besides INSTRUCTION.txt) is required"
        files += [(f"{case}/{p['filename']}", p["content"]) for p in parts]
    for f in snapshot_parts:
        case, sep, rest = (f.get("path") or "").partition("/")
        if not sep or case not in by_case or not SNAPSHOT_PATH_RE.match(rest):
            return None, (f"Snapshot {f['path']!r} must be "
                          f"<case>/snapshots/<android|ios>/<W>x<H>@<scale>x/<name>.png for an uploaded case")
        files.append((f"{case}/{rest}", f["content"]))
    payloads, error = _plan_payloads(payload_parts, True, by_case, [p for p, _ in files])
    if error:
        return None, error
    return {"cases": case_order.sort_cases(by_case), "files": files + payloads}, None
