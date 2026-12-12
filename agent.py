from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("ga6-night-agent")

NOTIFY_EMAIL_TO = os.getenv('NOTIFY_EMAIL_TO','').strip()
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY','').strip()
GROQ_API_KEY = os.getenv('GROQ_API_KEY','').strip()
SMTP_HOST = os.getenv('SMTP_HOST','').strip()
SMTP_PORT = int(os.getenv('SMTP_PORT','587'))
SMTP_USER = os.getenv('SMTP_USER','').strip()
SMTP_PASS = os.getenv('SMTP_PASS','').strip()
SMTP_FROM = os.getenv('SMTP_FROM','').strip() or SMTP_USER

def notify(subject: str, body: str) -> None:
    # always log notification to file
    try:
        ensure_dirs()
        nlog = WORKSPACE / 'notifications.log'
        with nlog.open('a', encoding='utf-8') as f:
            f.write(f'[{utc_now()}] {subject}\n{body}\n\n')
    except Exception:
        pass
    if not (NOTIFY_EMAIL_TO and SMTP_HOST and SMTP_USER and SMTP_PASS):
        log.info('Notification (no SMTP configured): %s', subject)
        return
    try:
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = SMTP_FROM
        msg['To'] = NOTIFY_EMAIL_TO
        msg.set_content(body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        log.info('Email notification sent: %s', subject)
    except Exception as e:
        log.exception('Email notify failed: %s', e)

EMAIL = os.environ["GA6_EMAIL"]
QUIZ_SIGN = os.environ["GA6_QUIZ_SIGN"]
QUESTION_ID = os.getenv("GA6_QUESTION_ID", "q-night-chart-server")
STATUS_URL = os.getenv("GA6_STATUS_URL", "https://exam.sanand.workers.dev/night-chart-status")
SUBMIT_URL = os.getenv("GA6_SUBMIT_URL", "https://exam.sanand.workers.dev/night-chart-submit")
QUESTION_DATA_URL = os.getenv("GA6_QUESTION_DATA_URL", "https://exam.sanand.workers.dev/questionData")
GA6_URL = os.getenv("GA6_URL", "https://exam.sanand.workers.dev/tds-2026-09-ga6")
POLL_SECONDS = max(15, int(os.getenv("GA6_POLL_SECONDS", "30")))
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "24f2005529/tds-ga6-night-chart")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_PATH_PREFIX = os.getenv("GITHUB_PATH_PREFIX", "").strip("/")
WORKSPACE = Path(os.getenv("WORKSPACE", "./runtime-data")).resolve()
STATE_DB = Path(os.getenv("STATE_DB", "./runtime-data/state.sqlite3")).resolve()
HEADLESS = os.getenv("HEADLESS", "true").lower() in {"1", "true", "yes"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_dirs() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    STATE_DB.parent.mkdir(parents=True, exist_ok=True)


def db() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(STATE_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            status TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            assignment TEXT,
            permalink TEXT,
            correct INTEGER,
            total INTEGER,
            score REAL,
            raw_json TEXT NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def log_event(conn: sqlite3.Connection, kind: str, detail: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO events(occurred_at,kind,detail_json) VALUES(?,?,?)",
        (utc_now(), kind, json.dumps(detail or {}, ensure_ascii=False)),
    )
    conn.commit()
    log.info("%s %s", kind, json.dumps(detail or {}, ensure_ascii=False)[:500])


def status_params() -> dict[str, str]:
    return {"email": EMAIL, "quizSign": QUIZ_SIGN, "questionId": QUESTION_ID}


def question_data_url() -> str:
    return QUESTION_DATA_URL + "?" + urlencode(status_params())


async def fetch_status(client: httpx.AsyncClient) -> dict[str, Any]:
    r = await client.get(STATUS_URL, params=status_params(), headers={"Cache-Control": "no-store"})
    text = r.text
    if r.status_code in (401, 403):
        raise PermissionError(f"Auth failed ({r.status_code}): {text[:200]}")
    r.raise_for_status()
    return json.loads(text)


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:80] or "artifact"


async def publish_to_github(files: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is not set")
    owner, repo = GITHUB_REPOSITORY.split("/", 1)
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    results = []
    async with httpx.AsyncClient(timeout=30, headers=headers) as client:
        for item in files:
            local = Path(item["local_path"])
            content = local.read_bytes()
            remote = item["remote_path"].lstrip("/")
            if GITHUB_PATH_PREFIX:
                remote = f"{GITHUB_PATH_PREFIX}/{remote}"
            url = f"https://api.github.com/repos/{owner}/{repo}/contents/{remote}"
            # check existing
            get = await client.get(url, params={"ref": GITHUB_BRANCH})
            payload: dict[str, Any] = {
                "message": item.get("message") or f"GA6 night chart: add {Path(remote).name}",
                "content": base64.b64encode(content).decode(),
                "branch": GITHUB_BRANCH,
            }
            if get.status_code == 200:
                existing = get.json()
                payload["sha"] = existing["sha"]
                try:
                    old = base64.b64decode(existing.get("content", "") or "", validate=False)
                except Exception:
                    old = b""
                if old == content:
                    results.append({"path": remote, "html_url": existing.get("html_url"), "commit": existing.get("sha"), "unchanged": True})
                    continue
            elif get.status_code != 404:
                get.raise_for_status()
            put = await client.put(url, json=payload)
            if put.status_code not in (200, 201):
                raise RuntimeError(f"GitHub publish failed {put.status_code}: {put.text[:500]}")
            data = put.json()
            results.append({
                "path": remote,
                "html_url": (data.get("content") or {}).get("html_url"),
                "commit": ((data.get("commit") or {}).get("sha")),
                "unchanged": False,
            })
    (run_dir / "github_publish.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


def pick_report_permalink(results: list[dict[str, Any]]) -> str:
    # need commit permalink to report.json, not branch
    for r in results:
        if r.get("path", "").endswith("report.json"):
            html = r.get("html_url") or ""
            commit = r.get("commit")
            if commit and "/blob/" in html:
                # html_url is usually blob/<branch>/...; convert to blob/<commit>/...
                permalink = re.sub(r"/blob/[^/]+/", f"/blob/{commit}/", html)
                return permalink
            if commit:
                owner, repo = GITHUB_REPOSITORY.split("/", 1)
                path = r["path"]
                return f"https://github.com/{owner}/{repo}/blob/{commit}/{path}"
    raise RuntimeError("Could not determine report.json commit permalink")


async def submit_permalink(client: httpx.AsyncClient, permalink: str) -> dict[str, Any]:
    payload = {"email": EMAIL, "quizSign": QUIZ_SIGN, "url": permalink}
    r = await client.post(SUBMIT_URL, headers={"Content-Type": "application/json"}, json=payload)
    text = r.text
    try:
        data = json.loads(text)
    except Exception:
        data = {"raw": text[:2000]}
    if r.status_code in (401, 403):
        raise PermissionError(f"Auth failed on submit ({r.status_code}): {text[:200]}")
    if not r.ok:
        raise RuntimeError(f"Submit failed ({r.status_code}): {text[:500]}")
    return data


def build_report_json(assignment: str, values: dict[str, int]) -> dict[str, Any]:
    # keep keys as given (D01 etc), values as whole-dollar ints
    clean: dict[str, int] = {}
    for k, v in values.items():
        kk = str(k).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", kk):
            continue
        clean[kk] = int(round(float(v)))
    return {"assignment": assignment, "values": clean}


def build_readme(assignment: str, values: dict[str, int], chart_url: str) -> str:
    lines = [
        "# GA6 Night Chart Report",
        "",
        f"- Assignment: `{assignment}`",
        f"- Chart URL (session-bound): `{chart_url}`",
        f"- Extracted at: `{utc_now()}`",
        "",
        "## Values (whole-dollar integers)",
        "",
        "| Date code | Revenue |",
        "|---|---:|",
    ]
    for k in sorted(values.keys()):
        lines.append(f"| {k} | {values[k]} |")
    lines += [
        "",
        "## Files",
        "- `report.json` — required submission payload (`assignment`, `values`)",
        "- `extract.txt` — extraction method / reproducible instructions",
        "- `README.md` — this file",
        "",
        "No sign-in links, tokens, or student emails are included.",
    ]
    return "\n".join(lines) + "\n"


def build_extract_txt(assignment: str, values: dict[str, int], method: str, evidence: dict[str, Any]) -> str:
    return "\n".join([
        "GA6 Night Chart Extraction",
        f"assignment={assignment}",
        f"extracted_at={utc_now()}",
        f"method={method}",
        "",
        "values=" + json.dumps(values, ensure_ascii=False, sort_keys=True),
        "",
        "evidence_summary=" + json.dumps(evidence, ensure_ascii=False, sort_keys=True)[:4000],
        "",
        "Repro steps:",
        "1. Open the session-bound chart URL from GA6 while the chart window is active.",
        "2. Read the assignment ID shown on the chart.",
        "3. For each date code (D01..), read the exact revenue value from the interactive chart (hover/tooltip/label) and round to whole dollars as required.",
        "4. Save as report.json with keys: assignment, values.",
        "5. Publish report.json, README.md, extract.txt in the same commit and submit the commit permalink to report.json.",
    ]) + "\n"


async def extract_chart_with_playwright(chart_url: str, run_dir: Path) -> dict[str, Any]:
    """Open the chart page, capture evidence, and attempt to extract assignment+values."""
    from playwright.async_api import async_playwright

    evidence: dict[str, Any] = {"chart_url": chart_url, "captured_at": utc_now()}
    network: list[dict[str, Any]] = []
    console_msgs: list[str] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(viewport={"width": 1400, "height": 1000})
        page = await context.new_page()

        page.on("console", lambda msg: console_msgs.append(f"[{msg.type}]{msg.text}") if len(console_msgs) < 200 else None)

        async def on_response(resp):
            try:
                url = resp.url
                ct = (resp.headers.get("content-type") or "").lower()
                if any(x in ct for x in ["json", "javascript", "csv", "text/plain"]) or "questionData" in url or "chart" in url.lower():
                    entry = {"url": url, "status": resp.status, "content_type": ct}
                    try:
                        body = await resp.text()
                        entry["body"] = body[:200000]
                    except Exception as e:
                        entry["body_error"] = str(e)
                    network.append(entry)
            except Exception:
                pass

        page.on("response", lambda resp: asyncio.create_task(on_response(resp)))
        log.info("Opening chart page: %s", chart_url)
        resp = await page.goto(chart_url, wait_until="domcontentloaded", timeout=60000)
        evidence["nav_status"] = resp.status if resp else None
        evidence["nav_content_type"] = (resp.headers.get("content-type") if resp else None)
        await page.wait_for_timeout(3000)
        for sel in ["svg", "canvas", ".js-plotly-plot", ".plotly", "[class*='chart']", "table"]:
            try:
                await page.wait_for_selector(sel, timeout=2000)
            except Exception:
                pass
        await page.wait_for_timeout(2000)

        shot = run_dir / "chart.png"
        await page.screenshot(path=str(shot), full_page=True)
        evidence["screenshot"] = shot.name

        html = await page.content()
        (run_dir / "chart_page.html").write_text(html, encoding="utf-8", errors="ignore")
        evidence["html_len"] = len(html)

        extracted = await page.evaluate(r"""() => {
            const out = {globals:{}, svgTexts:[], tables:[], meta:{}};
            out.meta.title = document.title;
            out.meta.bodyText = (document.body?.innerText || '').slice(0, 20000);
            const m = out.meta.bodyText.match(/assignment\s*[:#]?\s*([A-Za-z0-9_-]+)/i);
            if (m) out.meta.assignmentGuess = m[1];
            for (const t of Array.from(document.querySelectorAll('svg text'))) {
                const s = (t.textContent||'').trim();
                if (s) out.svgTexts.push({text:s, x:t.getAttribute('x'), y:t.getAttribute('y')});
            }
            out.svgTexts = out.svgTexts.slice(0, 2000);
            for (const table of Array.from(document.querySelectorAll('table'))) {
                const rows = [];
                for (const tr of Array.from(table.querySelectorAll('tr'))) {
                    const cells = Array.from(tr.querySelectorAll('th,td')).map(td => (td.innerText||'').trim());
                    if (cells.length) rows.push(cells);
                }
                if (rows.length) out.tables.push(rows.slice(0,500));
            }
            for (const k of Object.keys(window)) {
                try {
                    if (!/chart|data|series|values|assignment|plot|points/i.test(k)) continue;
                    const v = window[k];
                    if (v && typeof v === 'object') out.globals[k] = JSON.parse(JSON.stringify(v));
                } catch (e) {}
            }
            try {
                const plots = Array.from(document.querySelectorAll('.js-plotly-plot'));
                out.plotly = plots.map(p => ({id:p.id, data: (p.data||[]).map(tr => ({type:tr.type, name:tr.name, x:(tr.x||[]).slice(0,500), y:(tr.y||[]).slice(0,500), text:tr.text}))}));
            } catch(e) { out.plotlyError = String(e); }
            try {
                if (window.Chart && Chart.instances) {
                    out.chartjs = Object.values(Chart.instances).map(c => ({id:c.id, type:c.config?.type, labels:c.data?.labels, datasets:(c.data?.datasets||[]).map(ds=>({label:ds.label, data:ds.data}))}));
                }
            } catch(e) { out.chartjsError = String(e); }
            try {
                if (window.echarts) {
                    out.echarts = [];
                    for (const el of Array.from(document.querySelectorAll('[_echarts_instance_], [data-zr-dom-id]'))) {
                        try { const inst = echarts.getInstanceByDom(el); if (inst) out.echarts.push(inst.getOption()); } catch(e) {}
                    }
                }
            } catch(e) { out.echartsError = String(e); }
            out.canvases = Array.from(document.querySelectorAll('canvas')).map(c => ({w:c.width,h:c.height,id:c.id,cls:c.className}));
            out.scripts = Array.from(document.querySelectorAll('script')).map(s => (s.textContent||'').slice(0, 5000)).filter(s => s.length > 0 && s.length < 5000).slice(0,20);
            return out;
        }""")

        evidence["extracted"] = {
            "meta": extracted.get("meta"),
            "svgTextCount": len(extracted.get("svgTexts") or []),
            "tables": extracted.get("tables"),
            "globalsKeys": list((extracted.get("globals") or {}).keys()),
            "plotly": extracted.get("plotly"),
            "chartjs": extracted.get("chartjs"),
            "echarts_present": bool(extracted.get("echarts")),
            "canvases": extracted.get("canvases"),
        }
        (run_dir / "page_extract.json").write_text(json.dumps(extracted, ensure_ascii=False, indent=2)[:2000000], encoding="utf-8")
        (run_dir / "network.json").write_text(json.dumps(network, ensure_ascii=False, indent=2)[:2000000], encoding="utf-8")
        (run_dir / "console.txt").write_text("\n".join(console_msgs), encoding="utf-8")
        evidence["network_count"] = len(network)

        parsed = try_parse_values(extracted, network, html)
        evidence["parse"] = parsed.get("debug")
        await context.close()
        await browser.close()

    return {"evidence": evidence, "parsed": parsed}


def try_parse_values(extracted: dict[str, Any], network: list[dict[str, Any]], html: str) -> dict[str, Any]:
    debug: dict[str, Any] = {"strategies": []}
    assignment = None
    values: dict[str, int] = {}
    body = ((extracted.get("meta") or {}).get("bodyText") or "")
    m = re.search(r"assignment\s*[:#]?\s*([A-Za-z0-9_-]{4,})", body, re.I)
    if m:
        assignment = m.group(1).strip()
    if not assignment:
        m = re.search(r"\bassignment\b[^A-Za-z0-9_-]*([A-Za-z0-9_-]{4,})", html, re.I)
        if m:
            assignment = m.group(1).strip()
    debug["assignment"] = assignment

    for entry in network:
        body_text = entry.get("body") or ""
        if not body_text.strip().startswith(("{", "[")):
            continue
        try:
            obj = json.loads(body_text)
        except Exception:
            continue
        found = find_assignment_values(obj)
        if found and found.get("values"):
            debug["strategies"].append({"name": "network_json", "url": entry.get("url")})
            assignment = assignment or found.get("assignment")
            return {"assignment": assignment, "values": found["values"], "debug": debug}

    for k, v in (extracted.get("globals") or {}).items():
        found = find_assignment_values(v)
        if found and found.get("values"):
            debug["strategies"].append({"name": f"global:{k}"})
            assignment = assignment or found.get("assignment")
            return {"assignment": assignment, "values": found["values"], "debug": debug}

    for plot in (extracted.get("plotly") or []):
        for tr in plot.get("data") or []:
            xs = tr.get("x") or []
            ys = tr.get("y") or []
            if xs and ys and len(xs) == len(ys):
                vv = {}
                for x, y in zip(xs, ys):
                    key = normalize_date_code(x)
                    if key is not None and is_number(y):
                        vv[key] = int(round(float(y)))
                if len(vv) >= 2:
                    debug["strategies"].append({"name": "plotly", "trace": tr.get("name")})
                    return {"assignment": assignment, "values": vv, "debug": debug}

    for chart in (extracted.get("chartjs") or []):
        labels = chart.get("labels") or []
        for ds in chart.get("datasets") or []:
            data = ds.get("data") or []
            if labels and data and len(labels) == len(data):
                vv = {}
                for x, y in zip(labels, data):
                    key = normalize_date_code(x)
                    if key is not None and is_number(y):
                        vv[key] = int(round(float(y)))
                if len(vv) >= 2:
                    debug["strategies"].append({"name": "chartjs", "dataset": ds.get("label")})
                    return {"assignment": assignment, "values": vv, "debug": debug}

    for table in (extracted.get("tables") or []):
        vv = {}
        for row in table:
            if len(row) < 2:
                continue
            key = normalize_date_code(row[0])
            val = parse_number(row[1])
            if key and val is not None:
                vv[key] = int(round(val))
        if len(vv) >= 2:
            debug["strategies"].append({"name": "table"})
            return {"assignment": assignment, "values": vv, "debug": debug}

    svg_texts = extracted.get("svgTexts") or []
    if svg_texts:
        vv = parse_svg_texts(svg_texts)
        if vv:
            debug["strategies"].append({"name": "svg_texts"})
            return {"assignment": assignment, "values": vv, "debug": debug}

    vv = {}
    for m in re.finditer(r"\b(D\d{1,3})\b\s*[:=]?\s*\$?([0-9][0-9,]*(?:\.\d+)?)", body, re.I):
        vv[m.group(1).upper()] = int(round(parse_number(m.group(2)) or 0))
    if vv:
        debug["strategies"].append({"name": "body_regex"})
        return {"assignment": assignment, "values": vv, "debug": debug}

    debug["strategies"].append({"name": "none_found"})
    return {"assignment": assignment, "values": values, "debug": debug}


def find_assignment_values(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if "assignment" in obj and "values" in obj and isinstance(obj["values"], dict):
            vv = {}
            for k, v in obj["values"].items():
                key = normalize_date_code(k) or str(k)
                if is_number(v):
                    vv[key] = int(round(float(v)))
            if vv:
                return {"assignment": obj.get("assignment"), "values": vv}
        for v in obj.values():
            found = find_assignment_values(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_assignment_values(v)
            if found:
                return found
    return None


def normalize_date_code(x: Any) -> str | None:
    s = str(x).strip()
    m = re.fullmatch(r"D\s*0*(\d{1,3})", s, re.I)
    if m:
        return f"D{int(m.group(1)):02d}"
    m = re.fullmatch(r"(\d{1,2})", s)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 31:
            return f"D{n:02d}"
    return None


def is_number(v: Any) -> bool:
    try:
        float(v)
        return True
    except Exception:
        return False


def parse_number(s: Any) -> float | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = str(s).strip().replace("$", "").replace(",", "")
    m = re.search(r"-?\d+(?:\.\d+)?", t)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def parse_svg_texts(texts: list[dict[str, Any]]) -> dict[str, int]:
    codes = []
    nums = []
    for t in texts:
        s = str(t.get("text", "")).strip()
        code = normalize_date_code(s)
        if code:
            codes.append(code)
            continue
        num = parse_number(s)
        if num is not None and abs(num) >= 10:
            nums.append(num)
    codes_u = list(dict.fromkeys(codes))
    if len(codes_u) >= 2 and len(nums) == len(codes_u):
        return {k: int(round(v)) for k, v in zip(codes_u, nums)}
    return {}


async def llm_extract_fallback(run_dir: Path, evidence: dict[str, Any], page_meta: dict[str, Any]) -> dict[str, Any]:
    """Best-effort fallback using Gemini/Groq when deterministic parsing fails."""
    prompt = (
        "You are extracting data from a chart for an assignment. "
        "Return ONLY valid JSON with keys: assignment (string) and values (object mapping date codes like D01 to whole-dollar integers). "
        "No markdown, no explanation.\n"
        f"Page text (truncated):\n{(page_meta.get('bodyText') or '')[:12000]}\n"
    )
    # Gemini vision
    if GEMINI_API_KEY:
        try:
            import base64 as _b64
            img_path = run_dir / 'chart.png'
            img_b64 = _b64.b64encode(img_path.read_bytes()).decode() if img_path.exists() else None
            parts = [{"text": prompt}]
            if img_b64:
                parts.append({"inline_data": {"mime_type": "image/png", "data": img_b64}})
            body = {"contents": [{"parts": parts}], "generationConfig": {"temperature": 0}}
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post(url, json=body)
                if r.status_code == 200:
                    txt = r.json()['candidates'][0]['content']['parts'][0]['text']
                    txt = re.sub(r'^```json\s*|^```\s*|```$', '', txt.strip(), flags=re.MULTILINE).strip()
                    obj = json.loads(txt)
                    if isinstance(obj, dict) and 'values' in obj:
                        vv = {}
                        for k,v in (obj.get('values') or {}).items():
                            key = normalize_date_code(k) or str(k)
                            if is_number(v): vv[key] = int(round(float(v)))
                        if vv:
                            return {'assignment': obj.get('assignment'), 'values': vv, 'debug': {'strategies':[{'name':'gemini_vision'}]}}
                else:
                    log.warning('Gemini fallback failed: %s %s', r.status_code, r.text[:300])
        except Exception as e:
            log.exception('Gemini fallback error: %s', e)
    # Groq text fallback
    if GROQ_API_KEY:
        try:
            body = {
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role":"user","content": prompt}],
                "temperature": 0
            }
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post("https://api.groq.com/openai/v1/chat/completions",
                                 headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type":"application/json"},
                                 json=body)
                if r.status_code == 200:
                    txt = r.json()['choices'][0]['message']['content']
                    txt = re.sub(r'^```json\s*|^```\s*|```$', '', txt.strip(), flags=re.MULTILINE).strip()
                    obj = json.loads(txt)
                    if isinstance(obj, dict) and 'values' in obj:
                        vv = {}
                        for k,v in (obj.get('values') or {}).items():
                            key = normalize_date_code(k) or str(k)
                            if is_number(v): vv[key] = int(round(float(v)))
                        if vv:
                            return {'assignment': obj.get('assignment'), 'values': vv, 'debug': {'strategies':[{'name':'groq_text'}]}}
                else:
                    log.warning('Groq fallback failed: %s %s', r.status_code, r.text[:300])
        except Exception as e:
            log.exception('Groq fallback error: %s', e)
    return {'assignment': None, 'values': {}, 'debug': {'strategies':[{'name':'llm_none'}]}}


async def handle_active_window(client: httpx.AsyncClient, conn: sqlite3.Connection, status: dict[str, Any]) -> None:
    ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_dir = WORKSPACE / 'runs' / ts
    run_dir.mkdir(parents=True, exist_ok=True)
    log_event(conn, 'chart_active', {'status': status, 'run_dir': str(run_dir)})
    notify('GA6 chart is ACTIVE', f'Chart window opened/active.\nStatus: {json.dumps(status, ensure_ascii=False)}\nRun dir: {run_dir}\nTime: {utc_now()}')

    chart_url = question_data_url()
    (run_dir / 'status.json').write_text(json.dumps(status, indent=2), encoding='utf-8')

    result = await extract_chart_with_playwright(chart_url, run_dir)
    evidence = result['evidence']
    parsed = result['parsed']
    (run_dir / 'evidence_summary.json').write_text(json.dumps(evidence, indent=2, ensure_ascii=False), encoding='utf-8')

    assignment = parsed.get('assignment')
    values = parsed.get('values') or {}
    if not assignment or not values:
        log_event(conn, 'extraction_failed', {'assignment': assignment, 'value_count': len(values), 'debug': parsed.get('debug')})
        # LLM fallback
        meta = (evidence.get('extracted') or {}).get('meta') or {}
        llm = await llm_extract_fallback(run_dir, evidence, meta)
        if llm.get('assignment') and llm.get('values'):
            assignment = llm['assignment']
            values = llm['values']
            parsed['debug'] = (parsed.get('debug') or {})
            parsed['debug']['llm_fallback'] = llm.get('debug')
            (run_dir / 'llm_fallback.json').write_text(json.dumps(llm, indent=2, ensure_ascii=False), encoding='utf-8')
            log_event(conn, 'llm_fallback_used', {'assignment': assignment, 'value_count': len(values)})
        else:
            notify('GA6 chart extraction BLOCKED', f'Chart was active but extraction was not confident.\nassignment={assignment}\nvalues={values}\nrun_dir={run_dir}\nTime: {utc_now()}')
            (run_dir / 'BLOCKED.txt').write_text(
                f'Could not confidently extract assignment/values.\nassignment={assignment}\nvalues={values}\ndebug={json.dumps(parsed.get("debug"), ensure_ascii=False)}\nllm={json.dumps(llm, ensure_ascii=False)}\n',
                encoding='utf-8')
            return

    report = build_report_json(assignment, values)
    (run_dir / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    (run_dir / 'README.md').write_text(build_readme(assignment, values, chart_url), encoding='utf-8')
    (run_dir / 'extract.txt').write_text(build_extract_txt(assignment, values, 'playwright+dom/network extraction', parsed.get('debug') or {}), encoding='utf-8')

    files = [
        {'local_path': str(run_dir / 'report.json'), 'remote_path': 'report.json', 'message': f'GA6 night chart: report {assignment}'},
        {'local_path': str(run_dir / 'README.md'), 'remote_path': 'README.md', 'message': f'GA6 night chart: README {assignment}'},
        {'local_path': str(run_dir / 'extract.txt'), 'remote_path': 'extract.txt', 'message': f'GA6 night chart: extract {assignment}'},
    ]
    results = await publish_to_github(files, run_dir)
    permalink = pick_report_permalink(results)
    log_event(conn, 'published', {'permalink': permalink, 'results': results})

    submit_resp = await submit_permalink(client, permalink)
    (run_dir / 'submit_response.json').write_text(json.dumps(submit_resp, indent=2, ensure_ascii=False), encoding='utf-8')
    conn.execute('INSERT INTO submissions(occurred_at,assignment,permalink,correct,total,score,raw_json) VALUES(?,?,?,?,?,?,?)',
                 (utc_now(), assignment, permalink, submit_resp.get('correct'), submit_resp.get('total'), submit_resp.get('score'), json.dumps(submit_resp, ensure_ascii=False)))
    conn.commit()
    log_event(conn, 'submitted', {'permalink': permalink, 'response': submit_resp})
    # also save a clear submission log
    with (WORKSPACE / 'submissions.log').open('a', encoding='utf-8') as _f:
        _f.write(f'[{utc_now()}] assignment={assignment} permalink={permalink} response={json.dumps(submit_resp, ensure_ascii=False)}\n')
    notify('GA6 chart submitted', f'Submitted GA6 chart answer.\nAssignment: {assignment}\nPermalink: {permalink}\nResponse: {json.dumps(submit_resp, ensure_ascii=False)}\nTime: {utc_now()}')


async def main() -> None:
    once = '--once' in sys.argv
    ensure_dirs()
    conn = db()
    log_event(conn, 'agent_started', {'email': EMAIL, 'repo': GITHUB_REPOSITORY, 'poll_seconds': POLL_SECONDS, 'headless': HEADLESS, 'once': once})
    last_active_key = None
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        while True:
            try:
                status = await fetch_status(client)
                log.info('status: %s', json.dumps(status, ensure_ascii=False))
                log_event(conn, 'status_poll', status)
                if status.get('active'):
                    active_key = str(status.get('deadline') or status.get('opened_at') or json.dumps(status, sort_keys=True))
                    if active_key != last_active_key:
                        try:
                            await handle_active_window(client, conn, status)
                            last_active_key = active_key
                        except Exception as e:
                            # don't lock out the window on failure; retry next poll
                            log_event(conn, 'window_handle_error', {'error': str(e)[:500], 'type': type(e).__name__})
                            log.exception('Window handling failed; will retry')
                    else:
                        log.info('Active window already handled (%s)', active_key)
                else:
                    last_active_key = None
            except PermissionError as e:
                log_event(conn, 'auth_error', {'error': str(e)})
                notify('GA6 agent AUTH ERROR', f'Quiz sign/session may be expired.\nError: {e}\nTime: {utc_now()}')
                log.error('AUTH ERROR - quizSign may be expired. Refresh login and update GA6_QUIZ_SIGN in .env. Sleeping 5 min.')
                if once:
                    raise
                await asyncio.sleep(300)
                continue
            except Exception as e:
                log_event(conn, 'loop_error', {'error': str(e)[:500], 'type': type(e).__name__})
                log.exception('Loop error')
                if once:
                    raise
            if once:
                log.info('Once mode - exiting')
                return
            await asyncio.sleep(POLL_SECONDS)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print('stopped')
