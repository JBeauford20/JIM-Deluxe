"""Automatic emails + order review (2026-12-02): the parts that must not be wrong.

 - the Friday 06:00 Central window (including daylight-saving weeks and the catch-up window)
 - the weekly email always says it is AI generated, by which model, and when it is scheduled;
   and says something different, and true, when the AI did not write it
 - five-item sections never exceed five and are never padded
 - reviewer feedback: a point is only "answered" when there is an answer
 - a release sends each package once, holds operations until routing, and never raises
 - attachments reach the SMTP message

Pure: no database, no network. Run: python -m pytest tests/test_notifications_review.py -q"""
import os
import sys
from datetime import datetime

os.environ.setdefault("SUPABASE_DB_URL", "postgresql://u:p@localhost/x")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from services import emails, feedback_ai, notify, weekly_digest as W  # noqa: E402

CT = W.CENTRAL


# ── schedule ─────────────────────────────────────────────────────────────────
def test_due_only_friday_from_six_central():
    assert W.due_week_key(datetime(2026, 12, 4, 5, 59, tzinfo=CT)) is None          # Friday, too early
    assert str(W.due_week_key(datetime(2026, 12, 4, 6, 0, tzinfo=CT))) == "2026-12-04"
    assert str(W.due_week_key(datetime(2026, 12, 4, 17, 59, tzinfo=CT))) == "2026-12-04"  # catch-up
    assert W.due_week_key(datetime(2026, 12, 4, 18, 0, tzinfo=CT)) is None
    assert W.due_week_key(datetime(2026, 12, 3, 6, 0, tzinfo=CT)) is None           # Thursday


def test_due_follows_central_time_not_utc_across_daylight_saving():
    from datetime import timezone
    # 06:00 Central is 12:00 UTC in winter (CST) and 11:00 UTC in summer (CDT).
    assert W.due_week_key(datetime(2026, 12, 4, 11, 30, tzinfo=timezone.utc)) is None
    assert W.due_week_key(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)) is not None
    assert W.due_week_key(datetime(2026, 7, 10, 10, 59, tzinfo=timezone.utc)) is None
    assert W.due_week_key(datetime(2026, 7, 10, 11, 0, tzinfo=timezone.utc)) is not None


def test_next_send_is_the_coming_friday_six():
    n = W.next_send(datetime(2026, 12, 2, 15, 0, tzinfo=CT))                        # Wednesday
    assert (n.year, n.month, n.day, n.hour, n.minute, n.weekday()) == (2026, 12, 4, 6, 0, 4)
    n = W.next_send(datetime(2026, 12, 4, 6, 0, tzinfo=CT))                         # at send time -> next week
    assert (n.month, n.day, n.hour) == (12, 11, 6)


# ── the email text ───────────────────────────────────────────────────────────
FACTS = {"period": {"from": "2026-11-27T06:00-06:00", "to": "2026-12-04T06:00-06:00"}, "unavailable": []}
CONTENT = {"headline": "One order released.", "changes": [{"what": "Cart minimum raised", "why": "", "who": "mike", "when": "Mon Dec 1"}],
           "high_points": ["a", "b", "c", "d", "e"], "needs_attention": ["x"], "five_note": "Only one real risk this week.",
           "decisions_to_make": [{"decision": "Sign off week 50", "who": "Jason", "why_it_matters": "Ships Monday"}],
           "missing_data": [], "proposed_gaps": ["g"], "improvements": ["i"]}


def test_ai_email_states_ai_model_and_schedule_in_subject_and_both_bodies():
    out = W.render(CONTENT, FACTS, "Claude Fable 5.2", None)
    assert "AI generated" in out["subject"] and "Claude Fable 5.2" in out["subject"]
    for body in (out["html"], out["text"]):
        assert "AI-generated email" in body or "AI-GENERATED EMAIL" in body
        assert "Claude Fable 5.2" in body
        assert "every Friday at 06:00 Central Time" in body
    assert out["text"].index("AI-GENERATED EMAIL") == 0                              # first thing read


def test_every_section_josh_asked_for_is_present_even_when_empty():
    out = W.render(CONTENT, FACTS, "Claude Fable 5.2", None)
    for _key, title in W.SECTIONS:
        assert title in out["html"] and title.upper() in out["text"]
    assert "Reason not recorded" in out["html"]                                      # blank "why" is said, not hidden
    assert "Only one real risk this week." in out["html"]


def test_email_does_not_claim_ai_when_the_ai_did_not_write_it():
    out = W.render(W.computed(FACTS), FACTS, None, None)
    assert "AI generated" not in out["subject"] and "(automated)" in out["subject"]
    assert "AI-generated email" not in out["html"]
    assert "was not available this week" in out["html"]
    assert "every Friday at 06:00 Central Time" in out["text"]


def test_computed_version_lists_recorded_changes_without_inventing_reasons():
    f = dict(FACTS, policy_changes=[{"setting": "Cart minimum", "old": 1, "new": 2, "reason": None, "by": "m", "at": "2026-12-01T09:00"}],
             order_events=[], scenarios=[], code_versions_deployed=[{"sha": "abcdef123", "environment": "production", "message": "", "first_seen": "2026-12-02T10:00"}],
             awaiting_sign_off=[{"shipping_week": "2026-12-07", "run_at": "2026-12-01T08:00"}], feedback_open=[],
             data={"sales_age_days": 12, "sales_through": "2026-11-22"})
    c = W.computed(f)
    assert c["changes"][0]["why"] == "reason not recorded"
    assert c["changes"][1]["why"] == "no description recorded"
    assert c["high_points"] == [] and c["needs_attention"] == []                     # never padded
    assert any("12 days old" in m for m in c["missing_data"])
    assert c["decisions_to_make"][0]["decision"].startswith("Sign off")


def test_compose_caps_five_item_lists_and_survives_loose_output(monkeypatch):
    from services import ipr_ai
    raw = ('Here you go:\n{"headline": "h", "changes": ["plain string change"], "high_points": ["1","2","3","4","5","6","7"],'
           '"needs_attention": ["", "only one"], "decisions_to_make": [{"decision": "d"}], "missing_data": "not a list"}')
    monkeypatch.setattr(ipr_ai, "call_model_full", lambda *a, **k: (raw, "claude-fable-5-2"))
    c, model = W.compose(FACTS)
    assert model == "claude-fable-5-2"
    assert len(c["high_points"]) == 5 and c["needs_attention"] == ["only one"]
    assert c["changes"] == [{"what": "plain string change", "why": "", "who": "", "when": ""}]
    assert c["missing_data"] == [] and c["decisions_to_make"][0]["who"] == ""


def test_writer_label_follows_the_model_that_answered(monkeypatch):
    """With refusal fallbacks on, another model can answer: the email must name that one."""
    from services import ipr_ai
    monkeypatch.setattr(W, "get_db", _fake_db({}))
    monkeypatch.setattr(W, "cursor", lambda conn: _Cur(conn))
    monkeypatch.setattr(W, "gather", lambda cur, end=None, days=7: dict(FACTS))
    monkeypatch.setattr(ipr_ai, "call_model_full", lambda *a, **k: ('{"headline": "h"}', "claude-opus-5-5"))
    b = W.build()
    assert b["model_label"] == "Claude Opus 5.5"
    monkeypatch.setattr(ipr_ai, "call_model_full", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    b = W.build()
    assert b["model_label"] is None and "down" in b["ai_error"]


# ── reviewer feedback ────────────────────────────────────────────────────────
def test_feedback_point_is_answered_only_with_an_answer():
    out = feedback_ai.parse('{"reply": "r", "items": ['
                            '{"kind": "question", "summary": "Why 14 units?", "answer": "Because...", "status": "answered"},'
                            '{"kind": "question", "summary": "Why no price?", "answer": "", "status": "answered"},'
                            '{"kind": "made_up", "summary": "Change the gate", "status": "open", "next_order": "Propose to Mike"},'
                            '{"kind": "note", "summary": "   "}]}')
    assert [i["status"] for i in out["items"]] == ["answered", "open", "open"]
    assert out["items"][2]["kind"] == "note" and out["items"][2]["next_order"] == "Propose to Mike"


def test_feedback_unreadable_model_output_keeps_the_text_and_no_items():
    out = feedback_ai.parse("I could not produce JSON, sorry.")
    assert out["items"] == [] and "could not" in out["reply"]


# ── sending ──────────────────────────────────────────────────────────────────
def test_split_addresses():
    assert emails.split_addresses("a@x.com; b@x.com, A@X.com,, junk") == ["a@x.com", "b@x.com"]
    assert emails.split_addresses(["a@x.com", None, ""]) == ["a@x.com"]


def test_smtp_message_carries_attachments_and_all_recipients(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg, to_addrs=None): sent.update(msg=msg, to=to_addrs)

    monkeypatch.setattr(emails.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_HOST", "h")
    monkeypatch.setenv("SMTP_FROM", "ipr@example.com")
    emails._smtp_send("a@x.com, b@x.com", "s", "text", "<b>html</b>",
                      [("Week 50 Pack Plan File.xlsx", b"PK123", emails_xlsx())], cc="c@x.com")
    assert sent["to"] == ["a@x.com", "b@x.com", "c@x.com"]
    names = [p.get_filename() for p in sent["msg"].iter_attachments()]
    assert names == ["Week 50 Pack Plan File.xlsx"]
    assert next(sent["msg"].iter_attachments()).get_payload(decode=True) == b"PK123"


def emails_xlsx():
    return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_no_recipient_is_recorded_as_failed_not_sent(monkeypatch):
    cur = _Cur({})
    monkeypatch.setenv("SMTP_HOST", "h")
    monkeypatch.setenv("SMTP_FROM", "f@x.com")
    assert emails.send_or_queue(cur, "", "s", "b", "k") == "failed"


def test_without_mail_account_message_is_queued_with_its_attachment_recipe(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    cur = _Cur({})
    st = emails.send_or_queue(cur, ["a@x.com"], "s", "b", "release_routing", {"run_id": "r1"},
                              attachments=[("f.xlsx", b"x", "application/x")],
                              attachment_spec=[{"doc": "stores_carts", "run_id": "r1"}])
    assert st == "queued"
    params = cur.calls[-1][1]
    assert '"doc": "stores_carts"' in params[5] and params[8] == "queued"


# ── release fan-out ──────────────────────────────────────────────────────────
class _Cur:
    def __init__(self, answers):
        self.answers, self.calls, self._last = answers, [], None

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        self._last = next((v for k, v in self.answers.items() if k in sql), None)

    def fetchone(self):
        v = self._last
        return (v[0] if v else None) if isinstance(v, list) else v

    def fetchall(self):
        return self._last if isinstance(self._last, list) else []


def _fake_db(answers):
    from contextlib import contextmanager

    @contextmanager
    def get_db():
        yield answers
    return get_db


def _release(monkeypatch, routing_status, already=0, status="exported"):
    run = {"id": "r1", "shipping_week": "2026-12-07", "status": status, "pipeline_status": "Released",
           "routing_status": routing_status, "run_at": None, "finalized_at": None, "stores_served": 1,
           "total_carts": 1, "total_units": 1, "created_by": None}
    answers = {"FROM recommendation_runs": run, "FROM change_log": {"n": 1}, "FROM email_outbox": {"n": already}}
    monkeypatch.setattr(notify, "get_db", _fake_db(answers))
    monkeypatch.setattr(notify, "cursor", lambda conn: _Cur(conn))
    sent = []
    monkeypatch.setattr(notify, "send_package",
                        lambda run_id, pkg, **k: sent.append((pkg, k)) or {"package": pkg, "status": "sent"})
    return sent


def test_release_holds_operations_until_routing_is_imported(monkeypatch):
    sent = _release(monkeypatch, "submitted")
    res = notify.on_release("r1")
    assert [p for p, _ in sent] == ["routing", "leadership", "production"]
    assert {"package": "operations", "status": "waiting", "reason": "goes when the routing workbook is imported"} in res
    sent = _release(monkeypatch, "routed")
    notify.on_release("r1")
    assert [p for p, _ in sent] == ["routing", "leadership", "production", "operations"]


def test_release_does_not_send_a_package_twice_for_the_same_release(monkeypatch):
    sent = _release(monkeypatch, "routed", already=1)
    assert notify.on_release("r1") == [] and sent == []


def test_nothing_is_sent_for_an_order_that_is_not_released(monkeypatch):
    sent = _release(monkeypatch, "routed", status="draft")
    assert notify.on_release("r1") == [] and notify.on_routed("r1") == [] and sent == []


def test_routing_import_after_release_sends_operations_and_marks_a_reimport_revised(monkeypatch):
    sent = _release(monkeypatch, "routed", already=0)
    notify.on_routed("r1")
    assert sent == [("operations", {"revised": False, "release_no": 1})]
    sent = _release(monkeypatch, "routed", already=1)
    notify.on_routed("r1")
    assert sent == [("operations", {"revised": True, "release_no": 1})]


def test_mail_trouble_never_escapes_a_release(monkeypatch):
    _release(monkeypatch, "routed")
    monkeypatch.setattr(notify, "send_package", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("smtp down")))
    assert notify.on_release("r1") == []           # swallowed and logged; the release already committed
    assert notify.on_routed("r1") == []


def test_switched_off_or_empty_list_sends_nothing(monkeypatch):
    run = {"id": "r1", "shipping_week": "2026-12-07", "status": "exported", "routing_status": "routed"}
    for lst, want in (({"list_key": "routing", "enabled": False, "recipients": [{"email": "a@x.com"}]}, "off"),
                      ({"list_key": "routing", "enabled": True, "recipients": []}, "skipped")):
        monkeypatch.setattr(notify, "get_db", _fake_db({"FROM recommendation_runs": run, "FROM email_lists": lst}))
        monkeypatch.setattr(notify, "cursor", lambda conn: _Cur(conn))
        monkeypatch.setattr(notify.run_docs, "build_many", lambda *a, **k: (_ for _ in ()).throw(AssertionError("built files")))
        assert notify.send_package("r1", "routing")["status"] == want
