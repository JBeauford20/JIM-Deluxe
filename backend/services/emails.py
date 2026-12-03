"""
Outgoing email. Sends over SMTP when the environment is configured
(SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM); otherwise every message is
queued in email_outbox with status 'queued' so nothing is silently lost and an operator can
see what is waiting. Every send attempt is recorded in email_outbox either way
(sent / failed / queued).

Attachments are never stored. The outbox keeps a recipe ([{"doc": "pack_plan", "run_id": ...}])
and services/run_docs.py rebuilds the files when the message is sent or retried, so a retry
always carries the order as it stands.
"""
import json
import os
import smtplib
from email.message import EmailMessage


FROM_NAME = "TPC IPR Engine (automated email, AI written)"
AUTO_NOTICE = ("This is an automated email written by AI. The TPC IPR Engine sent it from Josh Beauford's "
               "mailbox; a person did not write or review it before it went out. Replies go to Josh.")


def auto_notice_html() -> str:
    return ('<div style="font-family:Segoe UI,Arial,sans-serif;background:#fff4d6;border:1px solid #ecd58f;'
            'border-radius:8px;padding:9px 14px;font-size:13px;color:#5c4200;margin:0 0 14px;max-width:760px">'
            f'<b>Automated email, written by AI.</b> {AUTO_NOTICE[len("This is an automated email written by AI. "):]}</div>')


def smtp_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_FROM"))


def split_addresses(value) -> list:
    """'a@x.com, b@x.com' or a list -> clean, de-duplicated list (order kept)."""
    parts = value if isinstance(value, (list, tuple)) else str(value or "").replace(";", ",").split(",")
    out = []
    for p in parts:
        p = str(p).strip()
        if p and "@" in p and p.lower() not in [o.lower() for o in out]:
            out.append(p)
    return out


def _smtp_send(to_email, subject: str, body: str, html: str | None = None,
               attachments: list | None = None, cc=None):
    """attachments: [(filename, bytes, mime_type)]."""
    to, cc_list = split_addresses(to_email), split_addresses(cc)
    msg = EmailMessage()
    # The engine sends from a person's mailbox (Josh, 2026-12-02), so every message says in its
    # headers as well as its body that a system wrote it: the sender name, the standard
    # Auto-Submitted header (RFC 3834, which also stops out-of-office replies), and X- headers.
    from email.utils import formataddr
    msg["From"] = formataddr((os.environ.get("SMTP_FROM_NAME", FROM_NAME), os.environ["SMTP_FROM"]))
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg["X-TPC-Automated"] = "yes; sent by the TPC IPR Engine without a person writing or reviewing it"
    msg["X-TPC-AI-Generated"] = "yes; contains text written by AI (Anthropic Claude)"
    msg["To"] = ", ".join(to)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    if os.environ.get("SMTP_REPLY_TO"):
        msg["Reply-To"] = os.environ["SMTP_REPLY_TO"]
    msg["Subject"] = subject
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, data, mime in attachments or []:
        main, _, sub = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "")
    pw = os.environ.get("SMTP_PASS", "")
    with smtplib.SMTP(host, port, timeout=30) as s:
        s.starttls()
        if user:
            s.login(user, pw)
        s.send_message(msg, to_addrs=to + cc_list)


def send_or_queue(cur, to_email, subject: str, body: str, kind: str,
                  context: dict | None = None, html: str | None = None,
                  attachments: list | None = None, attachment_spec: list | None = None,
                  cc=None) -> str:
    """Send now if SMTP is configured, else queue. Returns the resulting status.
    `cur` is an open cursor inside the caller's transaction. `attachments` are the built
    files for this attempt; `attachment_spec` is the recipe kept for a later retry."""
    to = ", ".join(split_addresses(to_email))
    cc_s = ", ".join(split_addresses(cc)) or None
    status, error = "queued", None
    if not to:
        status, error = "failed", "no recipient address"
    elif smtp_configured():
        try:
            _smtp_send(to, subject, body, html, attachments, cc_s)
            status = "sent"
        except Exception as e:                      # record, never raise into the request
            status, error = "failed", str(e)[:500]
    cur.execute("""
        INSERT INTO email_outbox (to_email, cc, subject, body, html, attachments, kind, context,
                                  status, error, sent_at)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, CASE WHEN %s = 'sent' THEN now() END)
    """, (to or "(none)", cc_s, subject, body, html,
          json.dumps(attachment_spec) if attachment_spec else None, kind,
          json.dumps(context or {}, default=str), status, error, status))
    return status


def flush_outbox(cur, limit: int = 50, build_attachments=None) -> dict:
    """Retry queued/failed messages (called when SMTP comes online). Returns counts.
    `build_attachments(spec) -> [(name, bytes, mime)]` rebuilds files from the stored recipe;
    a message whose files cannot be rebuilt stays failed with the reason."""
    if not smtp_configured():
        return {"sent": 0, "skipped": "SMTP not configured"}
    cur.execute("""SELECT id, to_email, cc, subject, body, html, attachments FROM email_outbox
                   WHERE status IN ('queued', 'failed') AND to_email <> '(none)'
                   ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED""", (limit,))
    rows = cur.fetchall()
    sent = failed = 0
    for r in rows:
        try:
            files = None
            if r.get("attachments"):
                if not build_attachments:
                    raise RuntimeError("attachments cannot be rebuilt here")
                files = build_attachments(r["attachments"])
            _smtp_send(r["to_email"], r["subject"], r["body"], r.get("html"), files, r.get("cc"))
            cur.execute("UPDATE email_outbox SET status='sent', sent_at=now(), error=NULL WHERE id=%s",
                        (r["id"],))
            sent += 1
        except Exception as e:
            cur.execute("UPDATE email_outbox SET status='failed', error=%s WHERE id=%s",
                        (str(e)[:500], r["id"]))
            failed += 1
    return {"sent": sent, "failed": failed, "remaining_checked": len(rows)}
