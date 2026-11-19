"""FastAPI entrypoint.

Endpoints:
  GET  /healthz          -> liveness check
  POST /run-now          -> trigger the morning brief immediately (background task)
  GET  /history          -> list past runs (newest first)
  GET  /history/{id}     -> fetch a specific brief by run id
"""

from __future__ import annotations

import html
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import desc, select

import yaml

from .config import BACKEND_ROOT, get_settings
from .db import init_db, session_scope
from .demo import generate_sample_brief, reset_demo_data, with_banner
from .features import require_feature
from .log_redaction import configure_logging
from .models import AppSetting, Brief, Reminder, Run, YoutubeChannel
from .routers.login import require_login
from .routers.login import router as login_router
from .routers.projects import router as projects_router
from .routers.reauth import router as reauth_router
from .routers.whatsapp import router as whatsapp_router
from .scheduler import start_scheduler, stop_scheduler
from .telegram_poller import start_poller, stop_poller
from .workflow import run_morning_brief

logger = logging.getLogger(__name__)
settings = get_settings()


def _seed_defaults() -> None:
    """Insert default app settings and migrate channels.yaml on first boot."""
    with session_scope() as s:
        # Feature flags — only insert if not already present
        for key, default in [("gmail_enabled", "true"), ("youtube_enabled", "true")]:
            if not s.get(AppSetting, key):
                s.add(AppSetting(key=key, value=default))

        # Migrate channels.yaml → youtube_channels table (one-time)
        existing_count = s.execute(
            select(YoutubeChannel)
        ).scalars().first()
        if existing_count is None:
            channels_file = BACKEND_ROOT / "config" / "channels.yaml"
            if channels_file.exists():
                data = yaml.safe_load(channels_file.read_text()) or {}
                for handle in data.get("channels") or []:
                    handle = handle.strip()
                    if handle:
                        s.add(YoutubeChannel(handle=handle))
                logger.info("Migrated channels.yaml → youtube_channels table.")


def start_background_jobs() -> None:
    """DB setup plus the long-running jobs; the demo gets sample data and no poller."""
    init_db()
    if settings.demo_mode:
        reset_demo_data()
        start_scheduler()  # demo: nightly reset only, never the real brief
        return
    _seed_defaults()
    if settings.feature_enabled("brief"):
        start_scheduler()
    if settings.feature_enabled("whatsapp"):
        start_poller()  # Telegram long-poll: WhatsApp reply approvals


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(settings.app_log_level)
    start_background_jobs()
    logger.info(
        "Agentic app started%s (features: %s).",
        " in DEMO mode" if settings.demo_mode else "",
        settings.features,
    )
    try:
        yield
    finally:
        stop_poller()
        stop_scheduler()
        logger.info("Agentic app stopped.")


app = FastAPI(title="Personal Assistant — Morning Brief", lifespan=lifespan)
app.middleware("http")(require_login)
app.include_router(login_router)
app.include_router(whatsapp_router, dependencies=[Depends(require_feature("whatsapp"))])
app.include_router(reauth_router, dependencies=[Depends(require_feature("brief"))])
app.include_router(projects_router, dependencies=[Depends(require_feature("projects"))])

# Morning brief, reminders, Gmail/YouTube settings and the /settings page.
# Included at the bottom of this file, once its routes are registered.
brief = APIRouter(dependencies=[Depends(require_feature("brief"))])


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(Path(__file__).parent / "favicon.svg", media_type="image/svg+xml")


@app.get("/")
def root() -> Response:
    if settings.feature_enabled("brief"):
        return RedirectResponse(url="/settings")
    return HTMLResponse(_FEATURES_OFF_HTML)


_FEATURES_OFF_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Personal Assistant</title><link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0d0d0d;
color:#e5e5e5;max-width:560px;margin:3rem auto;padding:0 1rem;line-height:1.5}
a{color:#0a84ff}small{color:#666}</style></head><body>
<h1>Personal Assistant</h1>
<p>Only the WhatsApp bridge is switched on. The morning brief, settings and projects
dashboard are off (set <code>FEATURES</code> in the server's <code>.env</code> to turn them back on).</p>
<p><a href="/logout">Sign out</a></p>
</body></html>"""


@app.get("/healthz")
def healthz() -> dict[str, str | datetime]:
    return {"status": "ok", "now": datetime.utcnow(), "version": settings.git_sha}


@brief.post("/run-now")
def run_now(background_tasks: BackgroundTasks) -> dict[str, str]:
    """Kick off a morning brief immediately. Returns immediately; work runs in background."""
    if settings.demo_mode:
        run_id = generate_sample_brief()
        return {"status": "done", "message": f"Demo: sample brief saved as /history/{run_id} (nothing sent)."}
    background_tasks.add_task(run_morning_brief, "manual")
    return {"status": "scheduled", "message": "Brief is being generated in the background."}


@brief.post("/demo/brief", include_in_schema=False)
def demo_brief() -> RedirectResponse:
    """Demo banner button: build a sample brief and show it. Demo mode only."""
    if not settings.demo_mode:
        raise HTTPException(404, "Not Found")
    return RedirectResponse(f"/history/{generate_sample_brief()}", status_code=303)


@brief.get("/history")
def history(limit: int = 20) -> JSONResponse:
    with session_scope() as s:
        rows = s.execute(select(Run).order_by(desc(Run.started_at)).limit(limit)).scalars().all()
        out = [
            {
                "id": r.id,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "status": r.status,
                "trigger": r.trigger,
                "error": r.error,
            }
            for r in rows
        ]
    return JSONResponse(out)


@brief.get("/history/{run_id}", response_class=HTMLResponse)
def history_one(run_id: int) -> HTMLResponse:
    with session_scope() as s:
        run = s.get(Run, run_id)
        if not run:
            raise HTTPException(404, "run not found")
        brief = s.execute(
            select(Brief).where(Brief.run_id == run_id).order_by(desc(Brief.created_at)).limit(1)
        ).scalar_one_or_none()
        # Read everything before the session commits — committed instances are
        # expired and can't be refreshed once detached.
        body = brief.body_markdown if brief else "(no brief was produced for this run)"
        status, trigger = run.status, run.trigger
        started_at, finished_at = run.started_at, run.finished_at
    return HTMLResponse(with_banner(
        f"""<!doctype html>
<html><head><title>Brief #{run_id}</title>
<style>body{{font-family:ui-sans-serif,system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;}}
pre{{white-space:pre-wrap;background:#f6f8fa;padding:1rem;border-radius:8px;}}</style>
</head><body>
<h1>Brief #{run_id}</h1>
<p><b>Status:</b> {status} &nbsp; <b>Trigger:</b> {trigger}</p>
<p><b>Started:</b> {started_at} &nbsp; <b>Finished:</b> {finished_at}</p>
<pre>{html.escape(body)}</pre>
</body></html>"""
    ))


# ---------------------------------------------------------------------------
# Reminders — CRUD API
# ---------------------------------------------------------------------------

class ReminderIn(BaseModel):
    label: str
    frequency: str          # "daily" | "weekly" | "monthly"
    day_of_week: str | None = None
    day_of_month: int | None = None
    time: str | None = None
    time_end: str | None = None
    enabled: bool = True


class ReminderPatch(BaseModel):
    enabled: bool


def _reminder_dict(r: Reminder) -> dict:
    return {
        "id": r.id,
        "label": r.label,
        "frequency": r.frequency,
        "day_of_week": r.day_of_week,
        "day_of_month": r.day_of_month,
        "time": r.time,
        "time_end": r.time_end,
        "enabled": r.enabled,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@brief.get("/reminders")
def list_reminders() -> JSONResponse:
    with session_scope() as s:
        rows = s.execute(select(Reminder).order_by(Reminder.created_at)).scalars().all()
        out = [_reminder_dict(r) for r in rows]
    return JSONResponse(out)


@brief.post("/reminders", status_code=201)
def create_reminder(body: ReminderIn) -> JSONResponse:
    if body.frequency not in ("daily", "weekly", "monthly"):
        raise HTTPException(422, "frequency must be daily, weekly, or monthly")
    with session_scope() as s:
        r = Reminder(
            label=body.label,
            frequency=body.frequency,
            day_of_week=body.day_of_week,
            day_of_month=body.day_of_month,
            time=body.time,
            time_end=body.time_end,
            enabled=body.enabled,
        )
        s.add(r)
        s.flush()
        out = _reminder_dict(r)
    return JSONResponse(out, status_code=201)


@brief.patch("/reminders/{reminder_id}")
def patch_reminder(reminder_id: int, body: ReminderPatch) -> JSONResponse:
    with session_scope() as s:
        r = s.get(Reminder, reminder_id)
        if not r:
            raise HTTPException(404, "reminder not found")
        r.enabled = body.enabled
        out = _reminder_dict(r)
    return JSONResponse(out)


@brief.delete("/reminders/{reminder_id}", status_code=204)
def delete_reminder(reminder_id: int) -> None:
    with session_scope() as s:
        r = s.get(Reminder, reminder_id)
        if not r:
            raise HTTPException(404, "reminder not found")
        s.delete(r)


# ---------------------------------------------------------------------------
# Feature flags — gmail / youtube on/off
# ---------------------------------------------------------------------------

@brief.get("/settings/flags")
def get_flags() -> JSONResponse:
    with session_scope() as s:
        rows = s.execute(select(AppSetting)).scalars().all()
        flags = {r.key: r.value for r in rows}
    return JSONResponse({
        "gmail_enabled": flags.get("gmail_enabled", "true") == "true",
        "youtube_enabled": flags.get("youtube_enabled", "true") == "true",
    })


class FlagPatch(BaseModel):
    value: bool


@brief.patch("/settings/flags/{key}")
def set_flag(key: str, body: FlagPatch) -> JSONResponse:
    if key not in ("gmail_enabled", "youtube_enabled"):
        raise HTTPException(422, "unknown flag")
    with session_scope() as s:
        row = s.get(AppSetting, key)
        if row:
            row.value = "true" if body.value else "false"
        else:
            s.add(AppSetting(key=key, value="true" if body.value else "false"))
    return JSONResponse({"key": key, "value": body.value})


# ---------------------------------------------------------------------------
# YouTube channels CRUD
# ---------------------------------------------------------------------------

class ChannelIn(BaseModel):
    handle: str


@brief.get("/channels")
def list_channels() -> JSONResponse:
    with session_scope() as s:
        rows = s.execute(select(YoutubeChannel).order_by(YoutubeChannel.added_at)).scalars().all()
        out = [{"id": r.id, "handle": r.handle, "enabled": r.enabled, "added_at": r.added_at.isoformat()} for r in rows]
    return JSONResponse(out)


class ChannelPatch(BaseModel):
    enabled: bool


@brief.patch("/channels/{channel_id}")
def patch_channel(channel_id: int, body: ChannelPatch) -> JSONResponse:
    with session_scope() as s:
        ch = s.get(YoutubeChannel, channel_id)
        if not ch:
            raise HTTPException(404, "channel not found")
        ch.enabled = body.enabled
        out = {"id": ch.id, "handle": ch.handle, "enabled": ch.enabled}
    return JSONResponse(out)


@brief.post("/channels", status_code=201)
def add_channel(body: ChannelIn) -> JSONResponse:
    handle = body.handle.strip()
    if not handle:
        raise HTTPException(422, "handle must not be empty")
    with session_scope() as s:
        existing = s.execute(select(YoutubeChannel).where(YoutubeChannel.handle == handle)).scalar_one_or_none()
        if existing:
            raise HTTPException(409, "channel already exists")
        ch = YoutubeChannel(handle=handle)
        s.add(ch)
        s.flush()
        out = {"id": ch.id, "handle": ch.handle, "added_at": ch.added_at.isoformat()}
    return JSONResponse(out, status_code=201)


@brief.delete("/channels/{channel_id}", status_code=204)
def delete_channel(channel_id: int) -> None:
    with session_scope() as s:
        ch = s.get(YoutubeChannel, channel_id)
        if not ch:
            raise HTTPException(404, "channel not found")
        s.delete(ch)


# ---------------------------------------------------------------------------
# Settings portal — mobile-friendly web UI
# ---------------------------------------------------------------------------

_SETTINGS_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Personal Assistant — Settings</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <style>
    :root {
      --bg:#0d0d0d; --surface:#161616; --border:#252525; --border2:#2e2e2e;
      --text:#e5e5e5; --muted:#666; --label:#999;
      --accent:#0a84ff; --green:#30d158; --red:#ff453a; --yellow:#ffd60a;
      --input-bg:#0d0d0d;
    }
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg); color: var(--text); min-height: 100vh;
    }

    /* ── Topbar ── */
    .topbar {
      border-bottom: 1px solid var(--border); padding: 1rem 1.5rem;
      display: flex; align-items: center; gap: 1rem;
    }
    .topbar h1 { font-size: 1.1rem; font-weight: 700; }
    .topbar .projects-link {
      margin-left: auto; color: var(--accent); font-size: 0.82rem;
      text-decoration: none; white-space: nowrap;
    }
    .topbar .projects-link:hover { text-decoration: underline; }

    /* ── Main layout ── */
    .content { max-width: 1080px; margin: 0 auto; padding: 1.25rem 1.5rem 4rem; }
    .two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; align-items: start; }
    @media (max-width: 700px) {
      .content { padding: 1rem; }
      .two-col { grid-template-columns: 1fr; }
    }

    /* ── Section headers ── */
    .section-header {
      font-size: 0.72rem; font-weight: 600; color: var(--muted);
      text-transform: uppercase; letter-spacing: 0.08em;
      margin: 1.75rem 0 0.6rem;
    }
    .section-header:first-of-type { margin-top: 0; }

    /* ── Cards ── */
    .card {
      background: var(--surface); border: 1px solid var(--border2);
      border-radius: 14px; overflow: hidden; margin-bottom: 0.75rem;
    }
    .row {
      display: flex; align-items: center; gap: 0.75rem;
      padding: 0.85rem 1.1rem; border-bottom: 1px solid var(--border);
    }
    .row:last-child { border-bottom: none; }
    .row-label { flex: 1; min-width: 0; }
    .row-label strong { display: block; font-size: 0.9rem; color: var(--text); }
    .row-label small { color: var(--muted); font-size: 0.76rem; }

    /* ── Toggle switch ── */
    .toggle { position: relative; width: 44px; height: 26px; flex-shrink: 0; }
    .toggle input { opacity: 0; width: 0; height: 0; position: absolute; }
    .slider {
      position: absolute; cursor: pointer; inset: 0;
      background: var(--border2); border-radius: 26px; transition: .2s;
    }
    .slider::before {
      content: ""; position: absolute; width: 20px; height: 20px;
      left: 3px; top: 3px; background: #aaa; border-radius: 50%; transition: .2s;
    }
    input:checked + .slider { background: var(--green); }
    input:checked + .slider::before { background: #fff; transform: translateX(18px); }

    /* ── Icon buttons ── */
    .btn-del {
      background: none; border: none; font-size: 1rem;
      cursor: pointer; color: var(--muted); padding: 0.2rem 0.3rem;
      border-radius: 6px; transition: color .15s;
    }
    .btn-del:hover { color: var(--red); }

    /* ── Form card ── */
    .form-card {
      background: var(--surface); border: 1px solid var(--border2);
      border-radius: 14px; padding: 1.1rem 1.1rem 1rem; margin-bottom: 0.75rem;
    }
    .form-card label {
      display: block; font-size: 0.75rem; font-weight: 600;
      color: var(--label); margin-bottom: 0.3rem; letter-spacing: .02em;
    }
    .form-card input[type=text],
    .form-card input[type=time],
    .form-card input[type=number],
    .form-card select {
      width: 100%; padding: 0.55rem 0.75rem;
      border: 1px solid var(--border2); border-radius: 8px;
      font-size: 0.9rem; margin-bottom: 0.85rem;
      background: var(--input-bg); color: var(--text);
      appearance: auto; color-scheme: dark;
    }
    .time-row { display: grid; grid-template-columns: 1fr 1fr; gap: 0.75rem; }
    .time-row label { margin-bottom: 0.3rem; }
    .time-row input { margin-bottom: 0; }

    /* inline add-channel row */
    .inline-form { display: flex; gap: 0.5rem; }
    .inline-form input {
      flex: 1; padding: 0.55rem 0.75rem;
      border: 1px solid var(--border2); border-radius: 8px;
      font-size: 0.9rem; background: var(--input-bg); color: var(--text);
    }
    .inline-form button {
      padding: 0.55rem 1rem; background: var(--accent); color: #fff;
      border: none; border-radius: 8px; font-size: 0.85rem;
      font-weight: 600; cursor: pointer; white-space: nowrap;
    }

    /* frequency pills */
    .freq-row { display: flex; gap: 0.5rem; margin-bottom: 0.85rem; }
    .freq-btn {
      flex: 1; padding: 0.48rem 0.25rem; border: 1px solid var(--border2);
      border-radius: 8px; background: var(--input-bg); color: var(--muted);
      cursor: pointer; font-size: 0.82rem; font-weight: 500; transition: .15s;
    }
    .freq-btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }

    .conditional { display: none; }
    .conditional.show { display: block; }

    /* add button */
    .btn-add {
      width: 100%; padding: 0.7rem; background: var(--accent); color: #fff;
      border: none; border-radius: 10px; font-size: 0.95rem;
      font-weight: 600; cursor: pointer; margin-top: 0.1rem;
    }
    .btn-add:active { opacity: 0.8; }

    .empty { color: var(--muted); font-size: 0.85rem; text-align: center; padding: 1.2rem 0; }

    /* ── Toast ── */
    .toast {
      position: fixed; bottom: 1.5rem; left: 50%; transform: translateX(-50%);
      background: #2a2a2a; color: #fff; padding: 0.6rem 1.2rem;
      border-radius: 20px; font-size: 0.85rem; opacity: 0;
      transition: opacity .3s; pointer-events: none; border: 1px solid var(--border2);
      white-space: nowrap;
    }
    .toast.show { opacity: 1; }
  </style>
</head>
<body>

<div class="topbar">
  <h1>⚙️ Settings</h1>
  <a class="projects-link" href="/projects">📊 Projects dashboard →</a>
  <a class="projects-link" style="margin-left:0" href="/logout">Sign out</a>
</div>

<div class="content">
  <div class="two-col">

    <!-- ══ LEFT COLUMN ══ -->
    <div>
      <!-- ── Brief Sections ── -->
      <div class="section-header">📬 Brief Sections</div>
      <div class="card">
        <div class="row">
          <div class="row-label">
            <strong>📧 Email Brief</strong>
            <small>Include Gmail summary in the morning brief</small>
          </div>
          <label class="toggle">
            <input type="checkbox" id="flag-gmail" onchange="setFlag('gmail_enabled', this.checked)">
            <span class="slider"></span>
          </label>
        </div>
        <div class="row">
          <div class="row-label">
            <strong>📺 YouTube Brief</strong>
            <small>Include YouTube video TL;DRs in the morning brief</small>
          </div>
          <label class="toggle">
            <input type="checkbox" id="flag-youtube" onchange="setFlag('youtube_enabled', this.checked)">
            <span class="slider"></span>
          </label>
        </div>
      </div>

      <!-- ── YouTube Channels ── -->
      <div class="section-header">📺 YouTube Channels</div>
      <div class="card" id="channels-list"></div>
      <div class="form-card">
        <label>Add Channel</label>
        <div class="inline-form">
          <input id="ch-handle" type="text" placeholder="@handle or UCxxxx…">
          <button onclick="addChannel()">Add</button>
        </div>
      </div>
    </div>

    <!-- ══ RIGHT COLUMN ══ -->
    <div>
      <!-- ── Recurring Reminders ── -->
      <div class="section-header">🔁 Recurring Reminders</div>
      <div class="card" id="list"></div>

      <!-- ── Add Reminder ── -->
      <div class="section-header">➕ Add Reminder</div>
      <div class="form-card">
        <label>Label</label>
        <input id="f-label" type="text" placeholder="e.g. Review finances">

        <label>Frequency</label>
        <div class="freq-row">
          <button class="freq-btn active" data-f="daily"   onclick="setFreq('daily')">Daily</button>
          <button class="freq-btn"        data-f="weekly"  onclick="setFreq('weekly')">Weekly</button>
          <button class="freq-btn"        data-f="monthly" onclick="setFreq('monthly')">Monthly</button>
        </div>

        <div id="opt-weekly" class="conditional">
          <label>Day of week</label>
          <select id="f-dow">
            <option value="monday">Monday</option><option value="tuesday">Tuesday</option>
            <option value="wednesday">Wednesday</option><option value="thursday">Thursday</option>
            <option value="friday">Friday</option><option value="saturday">Saturday</option>
            <option value="sunday">Sunday</option>
          </select>
        </div>

        <div id="opt-monthly" class="conditional">
          <label>Day of month</label>
          <input id="f-dom" type="number" min="1" max="31" placeholder="1 – 31">
        </div>

        <div class="time-row">
          <div>
            <label>Start Time (optional)</label>
            <input id="f-time" type="time">
          </div>
          <div>
            <label>End Time (optional)</label>
            <input id="f-time-end" type="time">
          </div>
        </div>

        <button class="btn-add" onclick="addReminder()">Add Reminder</button>
      </div>
    </div>

  </div><!-- /.two-col -->
</div>
<div class="toast" id="toast"></div>

<script>
  // ── Flags ──────────────────────────────────────────────────────────────────
  async function loadFlags() {
    const res = await fetch('/settings/flags');
    const data = await res.json();
    document.getElementById('flag-gmail').checked = data.gmail_enabled;
    document.getElementById('flag-youtube').checked = data.youtube_enabled;
  }

  async function setFlag(key, value) {
    await fetch('/settings/flags/' + key, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({value}),
    });
    showToast(value ? 'Enabled ✓' : 'Disabled');
  }

  // ── YouTube Channels ───────────────────────────────────────────────────────
  async function loadChannels() {
    const res = await fetch('/channels');
    const data = await res.json();
    const el = document.getElementById('channels-list');
    if (!data.length) {
      el.innerHTML = '<p class="empty">No channels yet — add one below.</p>';
      return;
    }
    el.innerHTML = data.map(c => `
      <div class="row" id="ch-${c.id}">
        <div class="row-label">
          <strong style="${c.enabled ? '' : 'opacity:0.45'}">${esc(c.handle)}</strong>
        </div>
        <label class="toggle" title="${c.enabled ? 'Pause channel' : 'Resume channel'}">
          <input type="checkbox" ${c.enabled ? 'checked' : ''}
                 onchange="toggleChannel(${c.id}, this.checked)">
          <span class="slider"></span>
        </label>
        <button class="btn-del" onclick="delChannel(${c.id})" title="Remove">🗑</button>
      </div>`).join('');
  }

  async function toggleChannel(id, enabled) {
    await fetch('/channels/' + id, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled}),
    });
    showToast(enabled ? 'Channel resumed ✓' : 'Channel paused');
    loadChannels();
  }

  async function addChannel() {
    const handle = document.getElementById('ch-handle').value.trim();
    if (!handle) { showToast('Enter a channel handle.'); return; }
    const res = await fetch('/channels', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({handle}),
    });
    if (res.status === 409) { showToast('Channel already added.'); return; }
    document.getElementById('ch-handle').value = '';
    showToast('Channel added ✓');
    loadChannels();
  }

  async function delChannel(id) {
    if (!confirm('Remove this channel?')) return;
    await fetch('/channels/' + id, {method: 'DELETE'});
    showToast('Removed');
    loadChannels();
  }

  // ── Reminders ─────────────────────────────────────────────────────────────
  let freq = 'daily';

  function setFreq(f) {
    freq = f;
    document.querySelectorAll('.freq-btn').forEach(b =>
      b.classList.toggle('active', b.dataset.f === f));
    document.getElementById('opt-weekly').classList.toggle('show', f === 'weekly');
    document.getElementById('opt-monthly').classList.toggle('show', f === 'monthly');
  }

  function esc(s) {
    return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  }

  function ordinal(n) {
    if (n >= 11 && n <= 13) return 'th';
    return ({1:'st',2:'nd',3:'rd'})[n % 10] || 'th';
  }

  function freqLabel(r) {
    if (r.frequency === 'daily') return 'Every day';
    if (r.frequency === 'weekly')
      return 'Every ' + r.day_of_week.charAt(0).toUpperCase() + r.day_of_week.slice(1);
    if (r.frequency === 'monthly')
      return 'Monthly on the ' + r.day_of_month + ordinal(r.day_of_month);
    return r.frequency;
  }

  async function load() {
    const res = await fetch('/reminders');
    const data = await res.json();
    const el = document.getElementById('list');
    if (!data.length) {
      el.innerHTML = '<p class="empty">No reminders yet — add one below.</p>';
      return;
    }
    el.innerHTML = data.map(r => `
      <div class="row" id="rem-${r.id}">
        <div class="row-label">
          <strong>${esc(r.label)}</strong>
          <small>${freqLabel(r)}${r.time ? ' at ' + r.time + (r.time_end ? '–' + r.time_end : '') : ''}</small>
        </div>
        <label class="toggle" title="${r.enabled ? 'Enabled' : 'Disabled'}">
          <input type="checkbox" ${r.enabled ? 'checked' : ''}
                 onchange="toggleReminder(${r.id}, this.checked)">
          <span class="slider"></span>
        </label>
        <button class="btn-del" onclick="del(${r.id})" title="Delete">🗑</button>
      </div>`).join('');
  }

  async function addReminder() {
    const label = document.getElementById('f-label').value.trim();
    if (!label) { showToast('Please enter a label.'); return; }
    const dom = parseInt(document.getElementById('f-dom').value);
    if (freq === 'monthly' && (!dom || dom < 1 || dom > 31)) {
      showToast('Enter a valid day of month (1–31).'); return;
    }
    await fetch('/reminders', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        label,
        frequency: freq,
        day_of_week: freq === 'weekly' ? document.getElementById('f-dow').value : null,
        day_of_month: freq === 'monthly' ? dom : null,
        time: document.getElementById('f-time').value || null,
        time_end: document.getElementById('f-time-end').value || null,
        enabled: true,
      }),
    });
    document.getElementById('f-label').value = '';
    document.getElementById('f-time').value = '';
    document.getElementById('f-time-end').value = '';
    showToast('Reminder added ✓');
    load();
  }

  async function toggleReminder(id, enabled) {
    await fetch('/reminders/' + id, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled}),
    });
    showToast(enabled ? 'Enabled ✓' : 'Disabled');
  }

  async function del(id) {
    if (!confirm('Delete this reminder?')) return;
    await fetch('/reminders/' + id, {method: 'DELETE'});
    showToast('Deleted');
    load();
  }

  // ── Toast ──────────────────────────────────────────────────────────────────
  let _toastTimer;
  function showToast(msg) {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(() => t.classList.remove('show'), 2200);
  }

  // ── Init ───────────────────────────────────────────────────────────────────
  loadFlags();
  loadChannels();
  load();
</script>
</body>
</html>"""


@brief.get("/settings", response_class=HTMLResponse)
def settings_portal() -> HTMLResponse:
    page = _SETTINGS_HTML
    if settings.demo_mode:  # no session in the demo, so no sign-out link
        page = page.replace('\n  <a class="projects-link" style="margin-left:0" href="/logout">Sign out</a>', "")
    return HTMLResponse(with_banner(page))


app.include_router(brief)
