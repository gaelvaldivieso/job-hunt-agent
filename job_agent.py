#!/usr/bin/env python3
"""
Daily job-hunt agent for Gael.

What it does:
1. Reads companies.json (your target list, tagged by ATS type).
2. For companies with a public API (Greenhouse/Lever), fetches current open roles.
3. Compares against seen.json (jobs already emailed before) and applied.csv (jobs you've marked as applied).
4. Builds an email with:
   - 🆕 New postings you haven't seen
   - ⏰ Pending postings you've seen but NOT marked as applied (with days-overdue count, gets angrier over time)
   - 👀 Manual-check reminders for companies without a public API
5. Sends the email via Gmail SMTP.
6. Updates seen.json so tomorrow's run only shows what's new.

This script is meant to run daily via GitHub Actions (see .github/workflows/daily.yml).
It commits its own updated seen.json back to the repo so state persists between runs.
"""

import json
import os
import smtplib
import sys
from datetime import date, datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
COMPANIES_FILE = os.path.join(HERE, "companies.json")
SEEN_FILE = os.path.join(HERE, "seen.json")
APPLIED_FILE = os.path.join(HERE, "applied.csv")


def log(msg):
    print(f"[job_agent] {msg}", file=sys.stderr)


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_applied_ids():
    """applied.csv format: job_id,company,role,date_applied"""
    applied = set()
    if not os.path.exists(APPLIED_FILE):
        return applied
    with open(APPLIED_FILE, "r", encoding="utf-8") as f:
        next(f, None)  # skip header
        for line in f:
            line = line.strip()
            if not line:
                continue
            job_id = line.split(",")[0]
            applied.add(job_id)
    return applied


def fetch_greenhouse(token):
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        jobs = []
        for j in data.get("jobs", []):
            jobs.append({
                "id": f"gh_{token}_{j['id']}",
                "title": j.get("title", "Untitled"),
                "location": (j.get("location") or {}).get("name", ""),
                "url": j.get("absolute_url", ""),
            })
        return jobs
    except Exception as e:
        log(f"Greenhouse fetch failed for {token}: {e}")
        return []


def fetch_lever(token):
    url = f"https://api.lever.co/v0/postings/{token}?mode=json"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        jobs = []
        for j in data:
            loc = ""
            categories = j.get("categories", {})
            if categories:
                loc = categories.get("location", "")
            jobs.append({
                "id": f"lv_{token}_{j['id']}",
                "title": j.get("text", "Untitled"),
                "location": loc,
                "url": j.get("hostedUrl", ""),
            })
        return jobs
    except Exception as e:
        log(f"Lever fetch failed for {token}: {e}")
        return []


def matches_keywords(title, keywords):
    if not keywords:
        return True
    title_l = title.lower()
    return any(kw.lower() in title_l for kw in keywords)


def build_email_html(new_jobs, pending_jobs, manual_companies, applied_count, total_tracked):
    today = date.today().strftime("%A %d %B %Y")

    def job_row(j, extra=""):
        return (
            f"<tr><td style='padding:8px;border-bottom:1px solid #eee;'>"
            f"<b>{j['company']}</b> — {j['title']}<br>"
            f"<span style='color:#666;font-size:13px;'>{j.get('location','')}</span> {extra}<br>"
            f"<a href='{j['url']}'>{j['url']}</a></td></tr>"
        )

    new_rows = "".join(job_row(j) for j in new_jobs) or "<tr><td style='padding:8px;color:#888;'>Ninguna hoy.</td></tr>"

    pending_rows = ""
    for j in pending_jobs:
        days = j.get("days_pending", 0)
        color = "#c0392b" if days >= 3 else "#e67e22"
        extra = f"<b style='color:{color};'>— {days} día(s) sin aplicar</b>"
        pending_rows += job_row(j, extra)
    if not pending_rows:
        pending_rows = "<tr><td style='padding:8px;color:#888;'>Nada pendiente. Sigue así.</td></tr>"

    manual_rows = "".join(
        f"<li><b>{c['name']}</b> — <a href='{c.get('url','')}'>revisar portal</a></li>"
        for c in manual_companies
    ) or "<li>Ninguna configurada.</li>"

    nag = ""
    if pending_jobs:
        worst = max(j.get("days_pending", 0) for j in pending_jobs)
        if worst >= 5:
            nag = f"<p style='color:#c0392b;font-weight:bold;'>Llevas {worst} días sin aplicar a algo que ya tienes enfrente. Aplica hoy, no mañana.</p>"
        elif worst >= 2:
            nag = f"<p style='color:#e67e22;'>Tienes pendientes de hace {worst} días. Ciérralos hoy.</p>"

    html = f"""
    <html><body style="font-family: -apple-system, Arial, sans-serif; max-width:640px; margin:auto;">
    <h2>📋 Job Digest — {today}</h2>
    <p>Aplicadas hasta hoy: <b>{applied_count}</b> / trackeadas: <b>{total_tracked}</b></p>
    {nag}

    <h3>🆕 Nuevas hoy</h3>
    <table style="width:100%;border-collapse:collapse;">{new_rows}</table>

    <h3>⏰ Pendientes (ya vistas, sin aplicar)</h3>
    <table style="width:100%;border-collapse:collapse;">{pending_rows}</table>

    <h3>👀 Revisión manual (sin API pública)</h3>
    <ul>{manual_rows}</ul>

    <p style="color:#999;font-size:12px;">Generado automáticamente. Marca applied.csv en el repo cuando apliques a algo para que deje de aparecer aquí.</p>
    </body></html>
    """
    return html


def send_email(html_body, subject):
    sender = os.environ["EMAIL_USER"]
    password = os.environ["EMAIL_PASS"]
    recipient = os.environ.get("EMAIL_TO", sender)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, password)
        server.sendmail(sender, recipient, msg.as_string())
    log("Email sent.")


def main():
    companies = load_json(COMPANIES_FILE, [])
    seen = load_json(SEEN_FILE, {})  # {job_id: {"first_seen": "YYYY-MM-DD", "company":..., "title":..., "url":..., "location":...}}
    applied_ids = load_applied_ids()

    all_current_jobs = []
    manual_companies = []

    for c in companies:
        ctype = c.get("type")
        name = c.get("name", "Unknown")
        keywords = c.get("keywords", [])

        if ctype == "greenhouse":
            jobs = fetch_greenhouse(c["token"])
        elif ctype == "lever":
            jobs = fetch_lever(c["token"])
        elif ctype == "manual":
            manual_companies.append(c)
            continue
        else:
            log(f"Unknown type for {name}, skipping.")
            continue

        for j in jobs:
            if not matches_keywords(j["title"], keywords):
                continue
            j["company"] = name
            all_current_jobs.append(j)

    today_str = date.today().isoformat()
    new_jobs = []
    pending_jobs = []
    current_ids = set()

    for j in all_current_jobs:
        jid = j["id"]
        current_ids.add(jid)

        if jid in applied_ids:
            continue  # already applied, don't nag

        if jid not in seen:
            seen[jid] = {
                "first_seen": today_str,
                "company": j["company"],
                "title": j["title"],
                "url": j["url"],
                "location": j.get("location", ""),
            }
            new_jobs.append(j)
        else:
            first_seen = datetime.fromisoformat(seen[jid]["first_seen"]).date()
            days_pending = (date.today() - first_seen).days
            j["days_pending"] = days_pending
            pending_jobs.append(j)

    pending_jobs.sort(key=lambda j: -j.get("days_pending", 0))

    html = build_email_html(
        new_jobs, pending_jobs, manual_companies,
        applied_count=len(applied_ids), total_tracked=len(current_ids) + len(applied_ids)
    )

    subject = f"📋 Job digest: {len(new_jobs)} nuevas, {len(pending_jobs)} pendientes"
    send_email(html, subject)

    save_json(SEEN_FILE, seen)


if __name__ == "__main__":
    main()
