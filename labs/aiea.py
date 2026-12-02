#!/usr/bin/env python3
"""aiea — the AI Engineer Academy lab command line (stdlib only).

  aiea sync                    pull the weeks you have open (and their solutions once earned)
  aiea status [week]           run this week's milestone tests locally and show what's next
  aiea submit [week]           run the full check (incl. private holdout tests) and record it
  aiea hint <week> <milestone> open the next hint for a milestone (e.g. `aiea hint 1 m2`)
  aiea doctor                  check Python, packages, token and the connection in one report
  aiea help                    show this help

The server decides what you can see: future weeks, holdout tests and reference solutions
never reach this machine until you've earned them in the app.

Config (Codespaces secrets or plain environment variables):
  AIEA_LABS_TOKEN   required: your personal labs token (generate one at <app>/labs/setup)
  AIEA_API_BASE     optional: base URL of the app (default below)
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_API_BASE = "https://ai-engineer-academy-psi.vercel.app"

# This file lives at <repo>/labs/aiea.py; week folders sit next to it.
LABS_ROOT = Path(os.environ.get("AIEA_LABS_DIR") or Path(__file__).resolve().parent)

HOLDOUT_DIR = ".aiea_holdout"
RUN_XML = ".aiea_run.xml"
SYNC_STATE = ".aiea_sync.json"
HOLDOUT_NAME_RE = re.compile(r"^holdout_[\w-]+\.py$")
MILESTONE_RE = re.compile(r"^m\d+$")

# Mirrors the server caps in src/lib/server/submit-payload.ts.
MAX_FILES = 40
MAX_FILE_BYTES = 200 * 1024
MAX_TOTAL_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 20 * 1024
MAX_RESULTS = 500
MAX_NAME_CHARS = 200
MAX_MESSAGE_CHARS = 500
MAX_REQUEST_BYTES = int(1.1 * 1024 * 1024)

TEST_TIMEOUT_S = 15 * 60
REQUIRED_PACKAGES = ("pytest", "pydantic", "anthropic", "openai", "dotenv", "numpy")

EXIT_OK, EXIT_FAILING, EXIT_USAGE = 0, 1, 2
EXIT_TOKEN, EXIT_RATE, EXIT_WEEK, EXIT_NETWORK, EXIT_SERVER = 3, 4, 5, 6, 7

NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)


class CliError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- config + http

def api_base() -> str:
    return (os.environ.get("AIEA_API_BASE") or DEFAULT_API_BASE).strip().rstrip("/")


def _token() -> str:
    return os.environ.get("AIEA_LABS_TOKEN", "").strip()


def _decode_json(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


class Http:
    """Talks to the app with the learner's bearer token. get/post -> (status, dict).
    HTTP error statuses come back as (status, body); network failures raise."""

    def __init__(self, token: str | None = None, base: str | None = None, timeout: float = 60):
        self.token = token if token is not None else _token()
        self.base = (base or api_base()).rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": f"aiea/{VERSION}",
            "Accept": "application/json",
        }
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, _decode_json(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, _decode_json(e.read() or b"")

    def get(self, path: str) -> tuple[int, dict]:
        return self._request("GET", path)

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        return self._request("POST", path, payload)


def _require_http(http):
    if http is not None:
        return http
    if not _token():
        raise CliError(
            EXIT_USAGE,
            f"AIEA_LABS_TOKEN is not set. Generate a token at {api_base()}/labs/setup, then set it as "
            "a Codespaces secret (or an environment variable) named AIEA_LABS_TOKEN.",
        )
    return Http()


def _check(status: int, body: dict, week: int | None = None) -> dict:
    """Turn a non-200 response into a CliError with a learner-facing first line."""
    if 200 <= status < 300:
        return body
    base = api_base()
    if status == 401:
        raise CliError(EXIT_TOKEN, f"Your lab token was rejected. Generate a new one at {base}/labs/setup and update AIEA_LABS_TOKEN.")
    if status == 429:
        raise CliError(EXIT_RATE, "Too many requests. Wait a few minutes, then run the command again.")
    if status == 403 and body.get("error") == "week":
        open_weeks = [str(w) for w in body.get("openWeeks") or []]
        raise CliError(EXIT_WEEK, f"Week {week} isn't open yet. Open weeks: {', '.join(open_weeks) or 'none'}")
    msg = body.get("message")
    if not isinstance(msg, str) or not msg.strip():
        err = body.get("error")
        msg = err if isinstance(err, str) and " " in err else f"The server returned HTTP {status}. Try again shortly."
    raise CliError(EXIT_SERVER, msg)


# ---------------------------------------------------------------- output helpers

def _mark(ok: bool) -> str:
    sym = "✓" if ok else "✗"
    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        sym.encode(enc)
        return sym
    except (UnicodeEncodeError, LookupError):
        return "OK" if ok else "X "


def _warn(msg: str) -> None:
    print(f"warning: {msg}")


# ---------------------------------------------------------------- labs on disk

def _week_of_dir(name: str) -> int | None:
    m = re.match(r"^week(\d{2})-", name)
    if m:
        return int(m.group(1))
    m = re.match(r"^enterprise(\d{2})-", name)
    if m:
        return 16 + int(m.group(1))
    return None


def lab_dir_for(week: int) -> Path:
    """labs/weekNN-* for core weeks, labs/enterpriseNN-* for 17+ (17 -> enterprise01)."""
    prefix = f"week{week:02d}-" if week <= 16 else f"enterprise{week - 16:02d}-"
    matches = sorted(p for p in LABS_ROOT.glob(prefix + "*") if p.is_dir())
    if not matches:
        raise FileNotFoundError(f"Week {week} isn't synced yet. Run `aiea sync` first.")
    return matches[0]


def load_manifest(lab: Path) -> dict | None:
    try:
        data = json.loads((lab / "milestones.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("milestones"), list) or not data["milestones"]:
        return None
    data.setdefault("submit_files", [])
    return data


def _default_week() -> int:
    weeks = []
    for p in LABS_ROOT.iterdir() if LABS_ROOT.is_dir() else []:
        w = _week_of_dir(p.name)
        if w is not None and p.is_dir() and (p / "milestones.json").is_file():
            weeks.append(w)
    if not weeks:
        raise CliError(EXIT_USAGE, "No synced lab with milestones yet. Run `aiea sync` first.")
    return max(weeks)


def _lab_and_manifest(week: int) -> tuple[Path, dict]:
    try:
        lab = lab_dir_for(week)
    except FileNotFoundError as e:
        raise CliError(EXIT_USAGE, str(e)) from None
    manifest = load_manifest(lab)
    if manifest is None:
        raise CliError(EXIT_SERVER, f"Week {week} has no milestones; submit it in the app instead.")
    manifest.setdefault("week", week)
    return lab, manifest


# ---------------------------------------------------------------- running tests

def _is_holdout(classname: str) -> bool:
    return "aiea_holdout" in classname or bool(re.search(r"(^|\.)holdout_", classname))


def parse_junit(xml_text: str) -> tuple[list[dict], bool]:
    """JUnit XML from our own pytest run -> ([{name, outcome, message, source}], collection_error)."""
    root = ET.fromstring(xml_text)
    results: list[dict] = []
    collection_error = False
    for case in root.iter("testcase"):
        name = case.get("name") or ""
        classname = case.get("classname") or ""
        failure, error, skipped = case.find("failure"), case.find("error"), case.find("skipped")
        if error is not None and (error.get("message") or "") == "collection failure":
            collection_error = True
            continue
        if failure is not None:
            outcome, node = "failed", failure
        elif error is not None:
            outcome, node = "error", error
        elif skipped is not None:
            outcome, node = "skipped", skipped
        else:
            outcome, node = "passed", None
        message = (node.get("message") or "") if node is not None else ""
        results.append({
            "name": name[:MAX_NAME_CHARS],
            "outcome": outcome,
            "message": message[:MAX_MESSAGE_CHARS],
            "source": "holdout" if _is_holdout(classname) else "visible",
        })
    return results[:MAX_RESULTS], collection_error


# Appended to each holdout so `-m milestone` never silently deselects it.
_HOLDOUT_MARK = (
    "\n\nimport pytest as _aiea_pytest\n"
    "_aiea_marks = globals().get('pytestmark', [])\n"
    "pytestmark = (list(_aiea_marks) if isinstance(_aiea_marks, (list, tuple)) else [_aiea_marks])"
    " + [_aiea_pytest.mark.milestone]\n"
)


def run_tests(lab: Path, holdouts: list[dict]) -> tuple[list[dict], bool, str]:
    """Run the visible milestone tests plus the server's holdouts in `lab`.
    Holdouts are written to lab/.aiea_holdout/ and deleted (with the XML) no matter what."""
    lab = Path(lab)
    holdout_dir = lab / HOLDOUT_DIR
    xml_path = lab / RUN_XML
    try:
        holdout_args: list[str] = []
        if holdouts:
            holdout_dir.mkdir(exist_ok=True)
            for h in holdouts:
                name, content = h.get("name"), h.get("content")
                if not isinstance(name, str) or not HOLDOUT_NAME_RE.match(name) or not isinstance(content, str):
                    continue
                (holdout_dir / name).write_bytes((content + _HOLDOUT_MARK).encode("utf-8"))
                holdout_args.append(f"{HOLDOUT_DIR}/{name}")

        env = os.environ.copy()
        paths = [str(lab.resolve()), str((LABS_ROOT / "common").resolve())]
        if env.get("PYTHONPATH"):
            paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(paths)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        cmd = [sys.executable, "-m", "pytest", "-m", "milestone", "test_milestones.py", *holdout_args,
               f"--junitxml={RUN_XML}", "-q"]
        try:
            proc = subprocess.run(
                cmd, cwd=str(lab), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", timeout=TEST_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            raise CliError(EXIT_FAILING, f"Your tests ran for more than {TEST_TIMEOUT_S // 60} minutes and were stopped. "
                                         "Look for an infinite loop or a live model call in the code under test.") from None
        output = proc.stdout or ""

        results: list[dict] = []
        collection_error = proc.returncode in (2, 4)
        if xml_path.is_file():
            try:
                results, xml_collection_error = parse_junit(xml_path.read_text(encoding="utf-8", errors="replace"))
                collection_error = collection_error or xml_collection_error
            except ET.ParseError:
                collection_error = True
        elif proc.returncode not in (0, 1, 5):
            collection_error = True
        if collection_error:
            results = []
        return results, collection_error, output
    finally:
        shutil.rmtree(holdout_dir, ignore_errors=True)
        try:
            xml_path.unlink()
        except OSError:
            pass


_LOC_FILE_RE = re.compile(r'File "([^"]+)", line (\d+)')
_LOC_MODULE_RE = re.compile(r"^(\S+\.py):(\d+): in <module>", re.M)
_EXC_RE = re.compile(r"^(?:E\s+)?([A-Za-z_][\w.]*(?:Error|Exception)\b.*)$", re.M)
_COLLECTING_RE = re.compile(r"ERROR collecting (\S+)")


def _display_path(raw: str, lab: Path) -> str:
    p = Path(raw)
    try:
        return (lab / p if not p.is_absolute() else p).resolve().relative_to(Path(lab).resolve()).as_posix()
    except (ValueError, OSError):
        return p.name or raw


def load_error_message(output: str, lab: Path, week: int) -> str:
    """'Python couldn't load <file> (line L): <msg>' + the fix line, parsed from pytest output."""
    file = line = None
    locs = _LOC_FILE_RE.findall(output)
    if locs:
        file, line = locs[-1]
    else:
        mods = [m for m in _LOC_MODULE_RE.findall(output)
                if "site-packages" not in m[0] and "importlib" not in m[0] and "_pytest" not in m[0]]
        if mods:
            file, line = mods[-1]
        else:
            m = _COLLECTING_RE.search(output)
            if m:
                file = m.group(1)
    excs = _EXC_RE.findall(output)
    if excs:
        msg = excs[-1].strip()
    else:
        err_lines = [ln.strip() for ln in output.splitlines() if ln.strip().startswith(("ERROR", "E "))]
        msg = err_lines[0] if err_lines else (output.strip().splitlines() or ["pytest could not load the tests"])[-1].strip()
    where = _display_path(file, lab) if file else "your lab"
    head = f"Python couldn't load {where}" + (f" (line {line})" if line else "") + f": {msg[:300]}"
    return f"{head}\nfix this, then run `aiea submit {week}` again"


def _result_load_error(results: list[dict], lab: Path, week: int) -> str | None:
    """A learner module that fails to import INSIDE a test (R3) is still a load error."""
    for r in results:
        msg = r.get("message") or ""
        if r["outcome"] in ("failed", "error") and re.search(r"\b(SyntaxError|IndentationError|TabError)\b", msg):
            return load_error_message(msg, lab, week)
    return None


def map_outcomes(manifest: dict, results: list[dict], collection_error: bool) -> list[dict]:
    """Python twin of mapRunToMilestones (src/lib/milestones.ts), plus the first failing message."""
    out = []
    for d in manifest["milestones"]:
        mid = d["id"]
        if collection_error:
            out.append({"id": mid, "passed": False, "failing": [], "reason": "collection_error"})
            continue
        mine = [r for r in results if _milestone_of(r["name"]) == mid]
        if not mine:
            out.append({"id": mid, "passed": False, "failing": [], "reason": "no_tests"})
            continue
        bad = [r for r in mine if r["outcome"] != "passed"]
        if not bad:
            out.append({"id": mid, "passed": True, "failing": []})
        else:
            out.append({"id": mid, "passed": False, "failing": [r["name"] for r in bad],
                        "reason": "failed", "message": bad[0].get("message") or ""})
    return out


def _milestone_of(test_name: str) -> str | None:
    m = re.match(r"^test_(m\d+)_", test_name)
    return m.group(1) if m else None


def next_step(outcomes: list[dict], manifest: dict) -> str:
    week = manifest.get("week")
    defs = {d["id"]: d for d in manifest["milestones"]}
    if any(o.get("reason") == "collection_error" for o in outcomes):
        return f"Next: fix the load error above, then run `aiea submit {week}` again."
    for o in outcomes:
        if o.get("passed"):
            continue
        d = defs.get(o["id"], {"title": o["id"], "file": "", "est_minutes": 0})
        where = d.get("file") or ""
        if d.get("symbol"):
            where = f"{where} :: {d['symbol']}" if where else d["symbol"]
        if o.get("failing") or o.get("reason") == "failed":
            lines = [f"Next: {o['id']} · {d['title']}" + (f" ({where})" if where else "")]
            first = next((ln.strip() for ln in (o.get("message") or "").splitlines() if ln.strip()), "")
            failing = (o.get("failing") or [""])[0]
            if first:
                lines.append(f"  Failing: {failing} — {first[:200]}" if failing else f"  Failing: {first[:200]}")
            elif failing:
                lines.append(f"  Failing: {failing}")
            lines.append(f"  Stuck? Run `aiea hint {week} {o['id']}`, or open Week {week} in the app: {api_base()}/week/{week}")
            return "\n".join(lines)
        est = d.get("est_minutes")
        return (f"Next up: {o['id']} · {d['title']}" + (f" — about {est} min" if est else "")
                + (f". Build it in {where}" if where else "") + f", then run `aiea submit {week}`.")
    return f"All milestones passed for Week {week}. Nice work — check the app for what opens next."


# ---------------------------------------------------------------- files to submit

def collect_files(lab: Path, manifest: dict) -> list[dict]:
    """submit_files + REPORT.md + BRIEF.md + llm_calls.jsonl when present, with sha256.
    Refuses paths outside the lab; skips files over 200 KB (with a warning)."""
    lab_root = Path(lab).resolve()
    names: list[str] = []
    for n in list(manifest.get("submit_files") or []) + ["REPORT.md", "BRIEF.md", "llm_calls.jsonl"]:
        if isinstance(n, str) and n and n not in names:
            names.append(n)
    files: list[dict] = []
    total = 0
    for name in names:
        try:
            target = (lab_root / name).resolve()
            rel = target.relative_to(lab_root).as_posix()
        except (ValueError, OSError):
            _warn(f"skipped {name}: it is outside the lab folder.")
            continue
        if not target.is_file():
            continue
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            _warn(f"skipped {rel}: it is larger than {MAX_FILE_BYTES // 1024} KB.")
            continue
        if len(files) >= MAX_FILES or total + size > MAX_TOTAL_BYTES:
            _warn(f"skipped {rel}: the submit already holds the maximum of {MAX_FILES} files / 1 MB.")
            continue
        raw = target.read_bytes()
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            _warn(f"skipped {rel}: it is not a UTF-8 text file.")
            continue
        files.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "content": content})
        total += size
    return files


# ---------------------------------------------------------------- commands

def _parse_week(raw: str) -> int:
    if not re.fullmatch(r"\d{1,2}", raw or "") or not (1 <= int(raw) <= 99):
        raise CliError(EXIT_USAGE, f"'{raw}' isn't a week number. Example: `aiea submit 1`.")
    return int(raw)


def _safe_target(rel_path: str) -> Path:
    """A server-provided repo-relative path, refused unless it lands inside labs/."""
    labs = LABS_ROOT.resolve()
    target = (labs.parent / rel_path).resolve()
    try:
        target.relative_to(labs)
    except ValueError:
        raise ValueError(f"refusing to write outside labs/: {rel_path}") from None
    if target == labs:
        raise ValueError(f"refusing to write outside labs/: {rel_path}")
    return target


def _load_state() -> dict:
    try:
        data = json.loads((LABS_ROOT / SYNC_STATE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def cmd_sync(http) -> int:
    http = _require_http(http)
    body = _check(*http.get("/api/labs/pull"))
    weeks = body.get("weeks") or []
    if not weeks:
        print("No open weeks yet. Start Week 1 in the app, then run `aiea sync` again.")
        return EXIT_OK

    state = _load_state()
    written, kept = 0, []
    lab_dirs: set[Path] = set()
    labs = LABS_ROOT.resolve()
    for wk in weeks:
        for f in wk.get("files") or []:
            rel, content = f.get("path"), f.get("content")
            if not isinstance(rel, str) or not isinstance(content, str):
                continue
            try:
                target = _safe_target(rel)
            except ValueError as err:
                _warn(str(err))
                continue
            top = target.relative_to(labs).parts[0]
            if _week_of_dir(top) is not None:
                lab_dirs.add(labs / top)
            data = content.encode("utf-8")
            new_sha = hashlib.sha256(data).hexdigest()
            key = target.relative_to(labs).as_posix()
            if target.exists():
                current = hashlib.sha256(target.read_bytes()).hexdigest()
                if current == new_sha:
                    state[key] = new_sha
                    continue
                if state.get(key) != current:
                    kept.append(key)  # the learner changed it since we last wrote it
                    continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            state[key] = new_sha
            written += 1

    for d in sorted(lab_dirs):
        for tpl, dst in (("BRIEF_template.md", "BRIEF.md"), ("REPORT_template.md", "REPORT.md")):
            if (d / tpl).is_file() and not (d / dst).exists():
                shutil.copyfile(d / tpl, d / dst)
                print(f"Created {d.name}/{dst} from {tpl}.")

    try:
        (LABS_ROOT / SYNC_STATE).write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass

    unlocked = body.get("unlockedWeeks") or [w.get("week") for w in weeks]
    print(f"Synced {written} file(s). Open weeks: {', '.join(str(w) for w in unlocked)}.")
    if kept:
        print("Kept your edited files (the server has a newer version of each):")
        for k in kept:
            print(f"  {k}")
        print("To take the server's version, rename your file and run `aiea sync` again.")
    print("Future weeks and solutions you haven't earned stay locked until you reach them in the app.")
    return EXIT_OK


def _print_outcomes(outcomes: list[dict], manifest: dict) -> None:
    defs = {d["id"]: d for d in manifest["milestones"]}
    for o in outcomes:
        d = defs.get(o["id"], {})
        title = d.get("title", "")
        print(f"  {_mark(bool(o.get('passed')))} {o['id']} · {title}")


def cmd_status(args: list[str]) -> int:
    week = _parse_week(args[0]) if args else _default_week()
    lab, manifest = _lab_and_manifest(week)
    results, collection_error, output = run_tests(lab, [])
    outcomes = map_outcomes(manifest, results, collection_error)
    print(f"Week {week} · local check (visible tests only)")
    _print_outcomes(outcomes, manifest)
    load_err = load_error_message(output, lab, week) if collection_error else _result_load_error(results, lab, week)
    if load_err:
        print()
        print(load_err)
    print()
    print(next_step(outcomes, manifest))
    print(f"`aiea submit {week}` runs the full check (with holdout tests) and records it.")
    return EXIT_OK


def _fit_payload(payload: dict) -> dict:
    def size() -> int:
        return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    if size() > MAX_REQUEST_BYTES:
        payload["files"] = [f for f in payload["files"] if f["path"] != "llm_calls.jsonl"]
        payload["output"] = payload["output"][-4000:]
    if size() > MAX_REQUEST_BYTES:
        raise CliError(EXIT_SERVER, "This submit is too large. Submit only the lab files.")
    return payload


def cmd_submit(args: list[str], http) -> int:
    week = _parse_week(args[0]) if args else _default_week()
    lab, manifest = _lab_and_manifest(week)
    http = _require_http(http)

    body = _check(*http.get(f"/api/labs/holdouts?week={week}"), week=week)
    holdouts = [h for h in body.get("files") or [] if isinstance(h, dict)]
    print(f"Running Week {week} milestone tests ({len(holdouts)} holdout file(s) included)...")
    results, collection_error, output = run_tests(lab, holdouts)

    payload = _fit_payload({
        "week": week,
        "cliVersion": VERSION,
        "collectionError": collection_error,
        "output": output[-MAX_OUTPUT_CHARS:],
        "results": results,
        "files": collect_files(lab, manifest),
    })
    resp = _check(*http.post("/api/labs/submit", payload), week=week)

    messages = {r["name"]: r.get("message") or "" for r in results}
    outcomes = []
    for o in resp.get("outcomes") or []:
        o = dict(o)
        failing = o.get("failing") or []
        if failing:
            o["message"] = messages.get(failing[0], "")
        outcomes.append(o)

    print(f"Submitted Week {week}.")
    _print_outcomes(outcomes, manifest)
    load_err = load_error_message(output, lab, week) if collection_error else _result_load_error(results, lab, week)
    if load_err:
        print()
        print(load_err)
    print()
    print(next_step(outcomes, manifest))
    opened = resp.get("nextWeekOpened")
    if opened:
        print(f"Week {opened} is now open. Run `aiea sync` to get it.")
    blocked = resp.get("blockedBy")
    if blocked:
        print(f"Note: the next week opens only when Week {blocked}'s milestones pass.")
    all_passed = bool(outcomes) and all(o.get("passed") for o in outcomes)
    return EXIT_OK if all_passed else EXIT_FAILING


def cmd_hint(args: list[str], http) -> int:
    if len(args) == 1 and MILESTONE_RE.match(args[0]):
        week, milestone = _default_week(), args[0]
    elif len(args) == 2 and MILESTONE_RE.match(args[1]):
        week, milestone = _parse_week(args[0]), args[1]
    else:
        raise CliError(EXIT_USAGE, "Usage: aiea hint <week> <milestone>   e.g. `aiea hint 1 m2`")
    http = _require_http(http)
    body = _check(*http.post("/api/labs/hint", {"week": week, "milestone": milestone}), week=week)
    level = body.get("level")
    print(f"Hint {level}/3 for Week {week} {milestone}:")
    print()
    print(str(body.get("hint") or "").strip())
    mistakes = [m for m in body.get("mistakes") or [] if isinstance(m, str)]
    if mistakes:
        print()
        print("Common mistakes:")
        for m in mistakes:
            print(f"  - {m}")
    print()
    print(f"Try it, then run `aiea submit {week}`. More help: {api_base()}/week/{week}")
    return EXIT_OK


def cmd_doctor(http) -> int:
    lines = [f"aiea doctor · aiea {VERSION} · {platform.system()} {platform.release()}"]
    ok_all = True

    py_ok = sys.version_info >= (3, 10)
    ok_all &= py_ok
    lines.append(f"  {_mark(py_ok)} Python {platform.python_version()} (needs 3.10+) at {sys.executable}")

    missing = [m for m in REQUIRED_PACKAGES if importlib.util.find_spec(m) is None]
    ok_all &= not missing
    lines.append(f"  {_mark(not missing)} Packages: " + (", ".join(REQUIRED_PACKAGES) + " importable" if not missing
                  else "missing " + ", ".join(missing) + " (run: pip install -r requirements.txt)"))

    token_ok = bool(_token())
    ok_all &= token_ok
    lines.append(f"  {_mark(token_ok)} AIEA_LABS_TOKEN " + ("set" if token_ok else f"not set (generate one at {api_base()}/labs/setup)"))

    base = api_base()
    if not token_ok:
        lines.append(f"  {_mark(False)} API not checked: GET {base}/api/labs/pull needs a token")
        lines.append(f"  {_mark(False)} Open weeks: unknown")
    else:
        try:
            status, body = (http or Http()).get("/api/labs/pull")
            api_ok = status == 200
            lines.append(f"  {_mark(api_ok)} API reachable: GET {base}/api/labs/pull -> {status}"
                         + ("" if api_ok else " (401 means the token was rejected)" if status == 401 else ""))
            weeks = body.get("unlockedWeeks") or [w.get("week") for w in body.get("weeks") or []]
            weeks_ok = api_ok and bool(weeks)
            lines.append(f"  {_mark(weeks_ok)} Open weeks: " + (", ".join(str(w) for w in weeks) if weeks else "none yet"))
            ok_all &= api_ok and weeks_ok
        except NETWORK_ERRORS as e:
            ok_all = False
            reason = getattr(e, "reason", e)
            lines.append(f"  {_mark(False)} API reachable: couldn't reach {base} ({reason})")
            lines.append(f"  {_mark(False)} Open weeks: unknown")

    lines.append(f"  labs folder: {LABS_ROOT}")
    print("\n".join(lines))
    print("All checks passed." if ok_all else "Fix the items marked above, then run `aiea doctor` again.")
    return EXIT_OK if ok_all else EXIT_FAILING


HELP = """aiea {version} — AI Engineer Academy labs

  aiea sync                    pull the weeks you have open
  aiea status [week]           run the milestone tests locally and show what's next
  aiea submit [week]           run the full check (with holdout tests) and record it
  aiea hint <week> <milestone> open the next hint, e.g. `aiea hint 1 m2`
  aiea doctor                  check Python, packages, token and connection
  aiea help                    show this help

[week] defaults to your latest synced week. Setup guide: {base}/labs/setup
"""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None, *, http=None) -> int:
    _configure_stdio()
    args = list(sys.argv[1:] if argv is None else argv)
    cmd, rest = (args[0], args[1:]) if args else ("help", [])
    try:
        if cmd in ("help", "-h", "--help"):
            print(HELP.format(version=VERSION, base=api_base()))
            return EXIT_OK
        if cmd in ("version", "--version"):
            print(VERSION)
            return EXIT_OK
        if cmd == "sync":
            return cmd_sync(http)
        if cmd == "status":
            return cmd_status(rest)
        if cmd == "submit":
            return cmd_submit(rest, http)
        if cmd == "hint":
            return cmd_hint(rest, http)
        if cmd == "doctor":
            return cmd_doctor(http)
        print(f"Unknown command '{cmd}'. Run `aiea help`.", file=sys.stderr)
        return EXIT_USAGE
    except CliError as e:
        print(e.message, file=sys.stderr)
        return e.code
    except NETWORK_ERRORS:
        print(f"Couldn't reach {api_base()}. Check your connection, then run the command again.", file=sys.stderr)
        return EXIT_NETWORK


if __name__ == "__main__":
    sys.exit(main())
