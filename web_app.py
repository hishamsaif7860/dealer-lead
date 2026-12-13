#!/usr/bin/env python3
"""
web_app.py — web front end for the Dealer Lead test-inquiry agent.

Paste a dealership homepage URL and watch the agent work end to end:
homepage -> new-vehicle inventory -> vehicle page -> lead form -> submit
-> confirmation report, with a live step trace and screenshot evidence.

Two modes:
  live   Runs dealer_lead.run_once() against the URL you enter.
  demo   Replays a recorded run from results/*.json (no network needed),
         so the full flow can be shown anywhere.

The engine underneath (dealer_lead.py) is deterministic — zero LLM calls
at runtime. This file only adds the web surface; it changes no behavior.

Run:
    python3 web_app.py            # http://localhost:8765
    python3 web_app.py --port 9000
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE = Path(__file__).resolve().parent
RESULTS_DIR = BASE / "results"
EVIDENCE_DIR = BASE / "evidence"
SCREENSHOT_DIR = BASE / "screenshots"

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _new_job(mode: str, url: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id, "mode": mode, "url": url, "status": "running",
            "steps": [], "report": None, "error": None,
        }
    return job_id


def _push_step(job_id: str, line: str) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id]["steps"].append(line)


def _finish(job_id: str, report: dict | None, error: str | None = None) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        job["status"] = "error" if error else "done"
        job["report"] = report
        job["error"] = error


def _run_live(job_id: str, url: str) -> None:
    try:
        from dealer_lead import run_once
        report = run_once(
            url, headed=False, screenshot_dir=SCREENSHOT_DIR,
            executable_path=None,
            on_step=lambda line: _push_step(job_id, line),
        )
        data = asdict(report)
        data.pop("on_step", None)
        _finish(job_id, data)
    except Exception as exc:  # surface, never hang the UI
        _finish(job_id, None, error=repr(exc))


def _run_demo(job_id: str, slug: str) -> None:
    try:
        path = RESULTS_DIR / f"{slug}.json"
        data = json.loads(path.read_text())
        for line in data.get("steps", []):
            _push_step(job_id, line)
            time.sleep(0.35)
        _finish(job_id, data)
    except Exception as exc:
        _finish(job_id, None, error=repr(exc))


def _demo_catalog() -> list[dict]:
    items = []
    for path in sorted(RESULTS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        items.append({
            "slug": path.stem,
            "homepage": data.get("homepage", ""),
            "outcome": data.get("outcome", ""),
            "platform_hint": data.get("platform_hint", ""),
            "started_at": data.get("started_at", ""),
        })
    return items


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dealer Lead Agent</title>
<style>
  body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f1420;color:#e8ecf4}
  .wrap{max-width:880px;margin:0 auto;padding:32px 20px 64px}
  h1{font-size:28px;margin:0 0 6px} .sub{color:#9fb0c9;margin:0 0 24px;line-height:1.5}
  .card{background:#171f30;border:1px solid #263350;border-radius:14px;padding:20px;margin-bottom:18px}
  label{font-size:13px;color:#9fb0c9;display:block;margin-bottom:6px}
  input[type=url]{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #33477a;background:#0c1120;color:#fff;font-size:15px}
  .row{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;align-items:center}
  button{background:#3b82f6;color:#fff;border:0;padding:12px 20px;border-radius:10px;font-size:15px;cursor:pointer}
  button:disabled{opacity:.5;cursor:default}
  select{padding:11px;border-radius:10px;border:1px solid #33477a;background:#0c1120;color:#fff}
  .steps{font-family:ui-monospace,Menlo,monospace;font-size:13px;line-height:1.7;white-space:pre-wrap;word-break:break-word}
  .outcome{font-size:20px;font-weight:700;margin:0 0 8px}
  .ok{color:#4ade80}.warn{color:#facc15}.bad{color:#f87171}
  .kv{color:#c7d2e8;font-size:14px;line-height:1.8} .kv b{color:#fff}
  img.shot{max-width:100%;border-radius:10px;border:1px solid #263350;margin-top:12px}
  .hint{font-size:13px;color:#9fb0c9;line-height:1.6}
  a{color:#7db3ff}
</style></head><body><div class="wrap">
<h1>Dealer Lead Agent</h1>
<p class="sub">Give it a dealership homepage. It finds the new-vehicle inventory, opens a vehicle,
fills the lead form with the test details, submits, and reports whether the site confirmed receipt —
with a live trace and screenshot evidence. Deterministic engine: zero LLM calls at runtime.</p>

<div class="card">
  <label for="url">Dealership homepage URL</label>
  <input id="url" type="url" placeholder="https://www.example-dealer.com">
  <div class="row">
    <button id="live">Run live</button>
    <select id="demoPick"></select>
    <button id="demo">Replay recorded run</button>
  </div>
  <p class="hint">Live runs submit a real test inquiry (Test Lead / 847-654-3210 / test@gmail.com,
  dealer ZIP). Recorded replays need no network and show the full flow from saved evidence.</p>
</div>

<div class="card" id="traceCard" style="display:none">
  <p class="outcome" id="status">Running…</p>
  <div class="kv" id="summary"></div>
  <div class="steps" id="steps"></div>
  <img class="shot" id="shot" style="display:none" alt="Run screenshot evidence">
</div>

<script>
const $=id=>document.getElementById(id);
let timer=null;
async function loadDemos(){
  const r=await fetch('/api/demos'); const d=await r.json();
  $('demoPick').innerHTML=d.map(x=>`<option value="${x.slug}">${x.homepage} — ${x.outcome}</option>`).join('')||'<option value="">No recorded runs</option>';
}
async function start(body){
  $('traceCard').style.display='block'; $('steps').textContent=''; $('summary').innerHTML='';
  $('shot').style.display='none'; $('status').textContent='Running…'; $('status').className='outcome';
  $('live').disabled=$('demo').disabled=true;
  const r=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const {job}=await r.json();
  timer=setInterval(async()=>{
    const jr=await fetch('/api/jobs/'+job); const j=await jr.json();
    $('steps').textContent=j.steps.join('\\n');
    if(j.status!=='running'){
      clearInterval(timer); $('live').disabled=$('demo').disabled=false;
      if(j.status==='error'){$('status').textContent='Error';$('status').className='outcome bad';$('summary').textContent=j.error;return;}
      const rep=j.report;
      $('status').textContent=rep.outcome;
      $('status').className='outcome '+(rep.outcome==='CONFIRMED'?'ok':rep.outcome==='SUBMITTED_UNCONFIRMED'?'warn':'bad');
      let s='';
      if(rep.vehicle_title)s+=`<div><b>Vehicle:</b> ${rep.vehicle_title}${rep.vehicle_vin?' · VIN '+rep.vehicle_vin:''}</div>`;
      if(rep.platform_hint)s+=`<div><b>Platform:</b> ${rep.platform_hint}</div>`;
      if(rep.dealer_zip)s+=`<div><b>Dealer ZIP used:</b> ${rep.dealer_zip}</div>`;
      if(rep.evidence)s+=`<div><b>Evidence:</b> ${rep.evidence}</div>`;
      if(rep.reason)s+=`<div><b>Blocker:</b> ${rep.reason}</div>`;
      if(rep.final_url)s+=`<div><b>Final page:</b> <a href="${rep.final_url}" target="_blank" rel="noopener">${rep.final_url}</a></div>`;
      $('summary').innerHTML=s;
      if(rep.screenshot){$('shot').src='/files/'+rep.screenshot;$('shot').style.display='block';}
    }
  },600);
}
$('live').onclick=()=>{const u=$('url').value.trim(); if(!u){alert('Enter a dealership homepage URL');return;} start({mode:'live',url:u});};
$('demo').onclick=()=>{const s=$('demoPick').value; if(!s)return; start({mode:'demo',slug:s});};
loadDemos();
</script></div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep console clean
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif path == "/api/demos":
            self._json(200, _demo_catalog())
        elif path.startswith("/api/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if job is None:
                self._json(404, {"error": "unknown job"})
            else:
                self._json(200, job)
        elif path.startswith("/files/"):
            rel = unquote(path[len("/files/"):])
            target = (BASE / rel).resolve()
            if BASE.resolve() not in target.parents or not target.is_file():
                self._json(404, {"error": "not found"})
                return
            ctype = "image/png" if target.suffix == ".png" else "application/octet-stream"
            self._send(200, target.read_bytes(), ctype)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/api/run":
            self._json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json(400, {"error": "bad json"})
            return
        mode = payload.get("mode")
        if mode == "live":
            url = (payload.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                self._json(400, {"error": "url must start with http(s)://"})
                return
            job_id = _new_job("live", url)
            threading.Thread(target=_run_live, args=(job_id, url), daemon=True).start()
        elif mode == "demo":
            slug = (payload.get("slug") or "").strip()
            if not (RESULTS_DIR / f"{slug}.json").is_file():
                self._json(400, {"error": "unknown recorded run"})
                return
            job_id = _new_job("demo", slug)
            threading.Thread(target=_run_demo, args=(job_id, slug), daemon=True).start()
        else:
            self._json(400, {"error": "mode must be live or demo"})
            return
        self._json(200, {"job": job_id})


def main() -> int:
    ap = argparse.ArgumentParser(description="Dealer Lead Agent web front end")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Dealer Lead Agent: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
