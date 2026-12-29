"""main()을 처음부터 끝까지 돌리는 테스트.

사이트 수집과 Slack 전송은 가짜로 대체한다. 네트워크는 쓰지 않는다.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scraper  # noqa: E402

A = "https://hooks.slack.com/services/T0/BAAA/tokenA"
B = "https://hooks.slack.com/services/T0/BBBB/tokenB"
TODAY = datetime(2026, 11, 12, tzinfo=scraper.KST)


@pytest.fixture(autouse=True)
def no_sleep_and_fresh_breaker(monkeypatch):
    """대기 시간으로 테스트가 느려지지 않게 하고, 실행 단위 상태(차단된 방식)를 비운다."""
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    scraper._DISABLED_METHODS.clear()
    monkeypatch.setattr(scraper, "_RUN_STARTED", scraper.time.monotonic())
    yield
    scraper._DISABLED_METHODS.clear()


class Resp:
    def __init__(self, status=200, text="ok", headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}


def check_payload(message):
    """Slack이 invalid_blocks로 거부할 메시지는 가짜 Slack도 거부한다.

    이 봇이 쓰는 블록 종류만 안다. 새 종류를 쓰게 되면 여기에 규칙을 더한다.
    """
    [att] = message["attachments"]
    assert att["fallback"] and att["color"].startswith("#") and len(att["blocks"]) <= scraper.SLACK_MAX_BLOCKS
    for b in att["blocks"]:
        assert b["type"] in ("section", "context", "divider", "actions")
        texts = [b["text"]] if b["type"] == "section" else b["elements"] if b["type"] == "context" else []
        assert all(t["type"] == "mrkdwn" and 0 < len(t["text"]) <= 3000 for t in texts)
        buttons = b["elements"] if b["type"] == "actions" else [b["accessory"]] if "accessory" in b else []
        for x in buttons:
            assert x["type"] == "button" and x["url"].startswith("https://")
            assert x["text"]["type"] == "plain_text" and 0 < len(x["text"]["text"]) <= 75


class FakeSlack:
    """웹훅별 응답을 지정할 수 있는 가짜 Slack. 보낸 메시지를 기록한다."""

    def __init__(self):
        self.posts = []          # (url, message)
        self.script = {}         # url -> 응답 목록(앞에서부터 소비) 또는 함수
        self.on_post = None

    def __call__(self, url, json=None, **_kw):
        if self.on_post:
            self.on_post(url, json)
        check_payload(json)
        self.posts.append((url, json))
        rule = self.script.get(url)
        if callable(rule):
            return rule(json)
        if rule:
            r = rule.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return Resp()

    def to(self, url):
        return [m for u, m in self.posts if u == url]

    def ids_to(self, url):
        out = []
        for m in self.to(url):
            for b in m["attachments"][0]["blocks"]:
                if b.get("type") == "section" and "accessory" in b:
                    out.append(b["accessory"]["url"].rsplit("/", 1)[-1])
        return out


def job(i, **kw):
    j = {
        "id": str(i), "title": f"공고 {i}", "period": "26.11.10 ~ 26.11.30",
        "start_date": "26.11.10", "end_date": "26.11.30", "always_open": False,
        "d_day": 18, "org": "", "industry": "", "employment_type": "", "summary": "",
        "url": f"https://hibrain.net/recruitment/recruits/{i}",
    }
    j.update(kw)
    return j


@pytest.fixture
def env(monkeypatch, tmp_path):
    """상태 파일을 임시 폴더로, 시간과 네트워크를 고정한다."""
    for name in ("SEEN_FILE", "TRACKED_FILE", "OUTBOX_FILE", "HEALTH_FILE"):
        monkeypatch.setattr(scraper, name, tmp_path / getattr(scraper, name).name)
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    monkeypatch.setattr(scraper, "ENRICH", False)
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [])
    for var in ("SLACK_WEBHOOK_URL", "SLACK_ALERT_WEBHOOK_URL", "SCRAPER_API_KEY", "TEST_MODE",
                "RUN_MODE", "GITHUB_ACTIONS", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY",
                "JOB_INCLUDE_KEYWORDS", "JOB_EXCLUDE_KEYWORDS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", A)

    slack = FakeSlack()
    monkeypatch.setattr(scraper.requests, "post", slack)

    state = {"jobs": [], "error": None, "calls": 0}

    def fake_scrape():
        state["calls"] += 1
        if state["error"]:
            raise scraper.FetchError(state["error"])
        return [dict(j) for j in state["jobs"]]

    monkeypatch.setattr(scraper, "scrape_jobs", fake_scrape)

    def guard(*_a, **_k):
        raise AssertionError("테스트 중 실제 네트워크 요청")

    monkeypatch.setattr(scraper.requests, "get", guard)

    class Env:
        pass

    e = Env()
    e.slack, e.site, e.dir, e.mp = slack, state, tmp_path, monkeypatch
    e.seen = lambda: json.loads((tmp_path / "seen_jobs.json").read_text(encoding="utf-8"))
    e.outbox = lambda: json.loads((tmp_path / "outbox.json").read_text(encoding="utf-8"))
    e.health = lambda: json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    e.run = lambda *args: scraper.main(list(args))
    return e


# --------------------------------------------------------------------------
# 무음 장애 방지
# --------------------------------------------------------------------------

def seed_health(env, hours_ago, **extra):
    """마지막 성공이 hours_ago시간 전인 health.json을 만든다."""
    from datetime import timedelta
    then = (datetime.now(scraper.KST) - timedelta(hours=hours_ago)).isoformat(timespec="minutes")
    data = {"consecutive_failures": 3, "failing_since": then, "last_error": "차단",
            "last_alert": "", "alerted": False, "last_success": then, "recent": "oxxx"}
    data.update(extra)
    (env.dir / "health.json").write_text(json.dumps(data), encoding="utf-8")


def test_occasional_fetch_failure_only_warns(env, capsys):
    """이 사이트는 러너에 따라 간헐적으로 막힌다. 한두 번의 실패로 빨간 실행을 만들지 않는다."""
    env.site["error"] = "사이트가 이 실행 환경(GitHub Actions)의 접속을 거부함(403)."
    env.mp.setenv("GITHUB_ACTIONS", "true")
    assert env.run() == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "403" in out and "::error" not in out
    assert env.slack.posts == []
    h = env.health()
    assert h["consecutive_failures"] == 1 and h["recent"] == "x"


def test_long_outage_fails_the_run_and_alerts(env, capsys):
    seed_health(env, 50)
    env.site["error"] = "사이트가 이 실행 환경(GitHub Actions)의 접속을 거부함(403)."
    env.mp.setenv("GITHUB_ACTIONS", "true")
    assert env.run() == 1
    out = capsys.readouterr().out
    assert "::error" in out and "403" in out
    assert len(env.slack.posts) == 1
    text = env.slack.posts[0][1]["attachments"][0]["blocks"][0]["text"]["text"]
    assert "시간째 성공하지 못했습니다" in text and "403" in text and "최근 5회 중 1회 성공" in text


def test_short_outage_does_not_alert(env, monkeypatch):
    monkeypatch.setattr(scraper, "HEALTH_ALERT_HOURS", 48)
    seed_health(env, 30)
    env.site["error"] = "차단"
    assert env.run() == 0
    assert env.slack.posts == []


def test_alert_is_repeated_at_most_daily(env):
    seed_health(env, 50)
    env.site["error"] = "차단"
    assert env.run() == 1
    assert len(env.slack.posts) == 1
    assert env.run() == 1
    assert len(env.slack.posts) == 1, "같은 날 경보를 반복하면 안 된다"

    h = env.health()
    h["last_alert"] = "2000-01-01T00:00+09:00"
    (env.dir / "health.json").write_text(json.dumps(h), encoding="utf-8")
    assert env.run() == 1
    assert len(env.slack.posts) == 2, "하루가 지나면 다시 알린다"


def test_recovery_is_announced_once(env):
    seed_health(env, 50)
    env.site["error"] = "차단"
    env.run()
    assert len(env.slack.posts) == 1

    env.site["error"] = None
    env.site["jobs"] = [job(1)]
    assert env.run() == 0
    texts = [m["attachments"][0]["blocks"][0]["text"]["text"] for _, m in env.slack.posts]
    assert any("복구" in t for t in texts)
    h = env.health()
    assert h["consecutive_failures"] == 0 and h["alerted"] is False and h["recent"].endswith("o")

    env.slack.posts.clear()
    env.run()
    assert not any("복구" in json.dumps(m, ensure_ascii=False) for _, m in env.slack.posts)


def test_success_without_prior_alert_sends_no_recovery_notice(env):
    seed_health(env, 30)
    env.site["jobs"] = [job(1)]
    env.run()
    assert not any("복구" in json.dumps(m, ensure_ascii=False) for _, m in env.slack.posts)


def test_failed_alert_is_retried_next_run(env):
    seed_health(env, 50)
    env.site["error"] = "차단"
    env.slack.script[A] = [Resp(500, "")] * 3
    assert env.run() == 1
    assert env.health()["alerted"] is False
    env.run()
    assert env.health()["alerted"] is True


def test_separate_alert_channel(env, monkeypatch):
    seed_health(env, 50)
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", B)
    env.site["error"] = "차단"
    env.run()
    assert env.slack.to(A) == [] and len(env.slack.to(B)) == 1


def test_outage_clock_starts_at_first_failure_without_history(env, monkeypatch):
    """성공 기록이 없으면 첫 실패부터 센다. 기록이 없다고 바로 경보하지 않는다."""
    monkeypatch.setattr(scraper, "HEALTH_ALERT_HOURS", 48)
    env.site["error"] = "차단"
    for _ in range(3):
        assert env.run() == 0
    assert env.slack.posts == []
    assert env.health()["recent"] == "xxx"


def test_history_is_bounded():
    h = {"recent": "o" * 100}
    scraper.health_update(h, False, "x")
    assert len(h["recent"]) == scraper.HEALTH_HISTORY and h["recent"].endswith("x")


def test_missing_webhook_fails_before_touching_the_site(env, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    assert env.run() == 1
    assert env.site["calls"] == 0


def test_failure_reported_output(env, monkeypatch, tmp_path):
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    seed_health(env, 50)
    env.site["error"] = "차단"
    env.run()
    assert "failure_reported=true" in out.read_text()


def test_step_summary_and_report(env, monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    env.site["jobs"] = [job(1), job(2)]
    report = tmp_path / "run_summary.json"
    assert env.run("--report", str(report)) == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] and data["collected"] == 2 and data["new"] == 2
    assert "HiBrain Job Alert" in summary.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 상태 파일
# --------------------------------------------------------------------------

def test_corrupt_seen_stops_instead_of_mass_renotifying(env):
    (env.dir / "seen_jobs.json").write_text('["1", "2"', encoding="utf-8")
    env.site["jobs"] = [job(i) for i in range(50)]
    assert env.run() == 1
    assert env.slack.posts == []
    assert (env.dir / "seen_jobs.json").read_text(encoding="utf-8") == '["1", "2"', "손상 파일을 덮어썼다"


def test_seen_file_stays_a_plain_list(env):
    """이전 버전 코드도 읽을 수 있어야 한다 (롤백 호환)."""
    (env.dir / "seen_jobs.json").write_text('["900", "901"]', encoding="utf-8")
    env.site["jobs"] = [job(1), job(900)]
    assert env.run() == 0
    seen = env.seen()
    assert isinstance(seen, list) and seen == ["900", "901", "1"]


def test_corrupt_outbox_is_reported_but_does_not_block(env):
    (env.dir / "outbox.json").write_text("nope", encoding="utf-8")
    env.site["jobs"] = [job(1)]
    assert env.run() == 1, "손상은 실패로 보고해야 한다"
    assert env.slack.ids_to(A) == ["1"], "그래도 알림은 나가야 한다"


def test_atomic_write_keeps_old_file_on_failure(env, monkeypatch):
    target = env.dir / "seen_jobs.json"
    target.write_text('["1"]', encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(scraper.os, "replace", boom)
    with pytest.raises(OSError):
        scraper.save_seen(["1", "2"])
    assert target.read_text(encoding="utf-8") == '["1"]'
    assert [p.name for p in env.dir.iterdir() if p.name.endswith(".tmp")] == []


# --------------------------------------------------------------------------
# 전달 보장
# --------------------------------------------------------------------------

def test_new_jobs_are_delivered_and_recorded(env):
    env.site["jobs"] = [job(1), job(2)]
    assert env.run() == 0
    assert sorted(env.slack.ids_to(A)) == ["1", "2"]
    assert sorted(env.seen()) == ["1", "2"]
    assert env.outbox()["channels"][scraper.channel_key(A)]["pending"] == []

    env.slack.posts.clear()
    assert env.run() == 0
    assert env.slack.posts == [], "같은 공고를 다시 보냈다"


def test_partial_channel_failure_is_recovered_without_duplicates(env, monkeypatch):
    """한 채널만 실패해도 그 채널의 몫이 사라지지 않는다. (이전 코드의 버그)"""
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.site["jobs"] = [job(1)]
    env.slack.script[B] = [Resp(500, "")] * 3
    assert env.run() == 1
    assert env.slack.ids_to(A) == ["1"]
    assert env.seen() == ["1"]

    # 다음 실행: 공고는 목록에서 사라졌고 수집도 실패한다. 그래도 B에 보내야 한다.
    env.slack.posts.clear()
    env.site["jobs"], env.site["error"] = [], "차단"
    env.run()
    assert env.slack.ids_to(B) == ["1"]
    assert env.slack.ids_to(A) == [], "A에 중복 전송"


def test_overflow_is_deferred_not_dropped(env, monkeypatch):
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 10)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 2)
    env.site["jobs"] = [job(i) for i in range(1, 36)]

    assert env.run() == 0
    first = env.slack.ids_to(A)
    assert len(first) == 20 and len(env.slack.to(A)) == 2
    assert len(env.seen()) == 20

    env.slack.posts.clear()
    env.run()
    second = env.slack.ids_to(A)
    assert len(second) == 15 and not set(first) & set(second)
    assert len(env.seen()) == 35


def test_backlog_is_capped_per_run(env, monkeypatch):
    """채널이 오래 죽었다 살아나도 한 실행에 MAX_MESSAGES개까지만 보낸다."""
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 5)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 2)
    env.site["jobs"] = [job(i) for i in range(1, 11)]
    env.slack.script[A] = [Resp(500, "")] * 3
    env.run()
    env.slack.posts.clear()
    env.site["jobs"] = []
    env.site["error"] = "차단"
    env.run()
    assert len(env.slack.to(A)) == 2, "한 실행 메시지 상한을 넘었다"
    assert len(env.slack.ids_to(A)) == 10


def test_state_is_checkpointed_before_first_post(env):
    env.site["jobs"] = [job(1)]
    seen_at_post = []

    def look(url, msg):
        ob = json.loads((env.dir / "outbox.json").read_text(encoding="utf-8"))
        seen_at_post.append([it["id"] for it in ob["channels"][scraper.channel_key(url)]["pending"]])

    env.slack.on_post = look
    env.run()
    assert seen_at_post == [["1"]], "첫 전송 전에 대기열이 저장되지 않았다"


def test_crash_after_first_batch_keeps_delivered_batch(env, monkeypatch):
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 2)
    env.site["jobs"] = [job(i) for i in range(1, 5)]
    calls = {"n": 0}

    def crash_second(url, msg):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("runner killed")

    env.slack.on_post = crash_second
    with pytest.raises(KeyboardInterrupt):
        env.run()
    first = env.seen()
    assert len(first) == 2, "전달된 첫 묶음이 기록되지 않았다"

    env.slack.on_post = None
    env.slack.posts.clear()
    env.run()
    assert sorted(env.slack.ids_to(A)) == sorted({"1", "2", "3", "4"} - set(first)), "누락 또는 중복"


def test_removed_channel_queue_is_cleaned(env, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.site["jobs"] = [job(1)]
    env.slack.script[B] = [Resp(500, "")] * 3
    env.run()
    assert scraper.channel_key(B) in env.outbox()["channels"]
    monkeypatch.setenv("SLACK_WEBHOOK_URL", A)
    env.run()
    assert scraper.channel_key(B) not in env.outbox()["channels"]


def test_new_channel_does_not_get_a_flood(env, monkeypatch):
    env.site["jobs"] = [job(i) for i in range(1, 6)]
    env.run()
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.slack.posts.clear()
    env.run()
    assert env.slack.to(B) == [], "새 채널에 지난 공고를 전부 다시 보냈다"


def test_stale_queue_items_expire(env, monkeypatch):
    monkeypatch.setattr(scraper, "OUTBOX_TTL_DAYS", 3)
    ob = {"version": 1, "channels": {scraper.channel_key(A): {"pending": [
        {"kind": "new", "id": "1", "queued": "2026-11-01", "job": {"title": "오래됨", "url": job(1)["url"]}},
        {"kind": "new", "id": "2", "queued": "2026-11-12",
         "job": {"title": "마감 지남", "url": job(2)["url"], "end_date": "26.11.05"}},
        {"kind": "new", "id": "3", "queued": "2026-11-12", "job": {"title": "정상", "url": job(3)["url"]}},
    ]}}}
    (env.dir / "outbox.json").write_text(json.dumps(ob), encoding="utf-8")
    env.site["error"] = "차단"
    env.run()
    assert env.slack.ids_to(A) == ["3"]
    assert set(env.seen()) == {"1", "2", "3"}, "포기한 공고도 다시 찾지 않게 기록한다"


def test_duplicate_webhooks_are_posted_once(env, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A}, {A}")
    env.site["jobs"] = [job(1)]
    env.run()
    assert len(env.slack.posts) == 1


# --------------------------------------------------------------------------
# Slack 응답 처리
# --------------------------------------------------------------------------

def test_dead_webhook_fails_run_but_other_channel_is_served(env, monkeypatch, capsys):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [Resp(404, "no_active_hooks")]
    assert env.run() == 1
    assert env.slack.ids_to(B) == ["1"]
    assert len(env.slack.to(A)) == 1, "죽은 웹훅을 재시도했다"
    assert "SLACK_WEBHOOK_URL" in capsys.readouterr().out


def test_payload_rejection_is_not_called_a_dead_webhook():
    hint, _ = scraper.explain_slack_error(400, "invalid_blocks")
    assert "제거" not in hint and "교체" not in hint
    assert scraper.classify_slack_response(400, "invalid_blocks") == "rejected"
    assert scraper.classify_slack_response(404, "no_active_hooks") == "dead"
    assert scraper.classify_slack_response(503, "") == "transient"
    assert scraper.classify_slack_response(200, "ok") == "ok"
    assert scraper.classify_slack_response(200, "") == "transient", "200이라도 본문이 ok가 아니면 성공이 아니다"


def test_rejected_job_is_isolated(env, monkeypatch):
    """한 공고 때문에 거부되면 그 공고만 건너뛰고 나머지는 보낸다."""
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 5)
    env.site["jobs"] = [job(1), job(2, title="문제 공고"), job(3)]

    def reject_bad(msg):
        return Resp(400, "invalid_blocks") if "문제 공고" in json.dumps(msg, ensure_ascii=False) else Resp()

    env.slack.script[A] = reject_bad
    assert env.run() == 1
    singles = [m for m in env.slack.to(A)
               if sum(1 for b in m["attachments"][0]["blocks"] if "accessory" in b) == 1]
    single_ids = sorted(b["accessory"]["url"].rsplit("/", 1)[-1]
                        for m in singles for b in m["attachments"][0]["blocks"] if "accessory" in b)
    assert single_ids == ["1", "2", "3"], "한 건씩 다시 보내 문제 공고를 찾지 않았다"
    assert set(env.seen()) == {"1", "2", "3"}
    assert env.outbox()["channels"][scraper.channel_key(A)]["pending"] == [], "대기열이 막혔다"


def test_read_timeout_is_not_retried_in_run(env):
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [scraper.requests.ReadTimeout("slow")]
    assert env.run() == 1
    assert len(env.slack.posts) == 1, "이미 전달됐을 수 있는 메시지를 바로 다시 보냈다"
    assert [it["id"] for it in env.outbox()["channels"][scraper.channel_key(A)]["pending"]] == ["1"]
    assert not (env.dir / "seen_jobs.json").exists(), "전달 안 된 공고를 seen에 기록했다"


def test_connection_error_is_retried(env):
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [scraper.requests.ConnectionError("dns"), Resp()]
    assert env.run() == 0
    assert env.seen() == ["1"]


def test_rate_limit_respects_retry_after(env, monkeypatch):
    waits = []
    monkeypatch.setattr(scraper.time, "sleep", waits.append)
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [Resp(429, "rate_limited", {"Retry-After": "7"}), Resp()]
    assert env.run() == 0
    assert 7 in waits


def test_long_retry_after_defers_to_next_run(env, monkeypatch):
    waits = []
    monkeypatch.setattr(scraper.time, "sleep", waits.append)
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [Resp(429, "rate_limited", {"Retry-After": "3600"})]
    assert env.run() == 1
    assert max(waits, default=0) <= scraper.SLACK_MAX_WAIT
    assert len(env.slack.posts) == 1


def test_secret_never_reaches_logs(env, capsys, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.site["jobs"] = [job(1)]
    env.slack.script[A] = [Resp(404, "no_service")]
    env.slack.script[B] = [scraper.requests.ConnectionError(f"Max retries exceeded with url: {B}")] * 3
    env.run()
    out = capsys.readouterr().out
    assert "tokenA" not in out and "tokenB" not in out


# --------------------------------------------------------------------------
# 리마인더
# --------------------------------------------------------------------------

def test_reminders_go_out_even_when_fetch_fails(env, monkeypatch):
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3, 1])
    tracked = {"77": {"title": "마감 임박", "url": job(77)["url"], "end_date": "26.11.13",
                      "period": "", "reminded": [3]}}
    (env.dir / "tracked_jobs.json").write_text(json.dumps(tracked), encoding="utf-8")
    env.site["error"] = "차단"
    env.run()
    assert env.slack.ids_to(A) == ["77"]
    msg = env.slack.to(A)[0]
    assert "마감 임박" in json.dumps(msg, ensure_ascii=False)


def test_reminder_consumes_all_passed_thresholds_at_once(env, monkeypatch):
    """D-1에 처음 확인된 공고가 이틀 연속 알림되면 안 된다. (이전 코드의 버그)"""
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3, 1])
    tracked = {"77": {"title": "t", "url": job(77)["url"], "end_date": "26.11.13", "reminded": []}}
    (env.dir / "tracked_jobs.json").write_text(json.dumps(tracked), encoding="utf-8")
    env.site["jobs"] = []
    env.site["error"] = "차단"
    env.run()
    env.run()
    assert env.slack.ids_to(A).count("77") == 1


def test_just_announced_job_is_not_reminded_same_run(env, monkeypatch):
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3, 1])
    env.site["jobs"] = [job(5, end_date="26.11.14", period="26.11.01 ~ 26.11.14", d_day=2)]
    env.run()
    assert env.slack.ids_to(A).count("5") == 1


def test_reminders_off_creates_no_tracked_file(env):
    env.site["jobs"] = [job(1)]
    env.run()
    assert not (env.dir / "tracked_jobs.json").exists()


# --------------------------------------------------------------------------
# 실행 모드
# --------------------------------------------------------------------------

def test_dry_run_sends_nothing_and_writes_nothing(env, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    env.site["jobs"] = [job(1), job(2)]
    assert env.run("--mode", "dry-run") == 0
    assert env.slack.posts == []
    assert sorted(p.name for p in env.dir.iterdir()) == []


def test_dry_run_reports_fetch_failure(env):
    env.site["error"] = "차단"
    assert env.run("--mode", "dry-run") == 1
    assert env.slack.posts == []


def test_test_message_mode_sends_sample_without_state(env):
    env.site["jobs"] = [job(i) for i in range(1, 30)]
    assert env.run("--mode", "test-message") == 0
    assert len(env.slack.posts) == 1
    assert "[테스트]" in json.dumps(env.slack.posts[0][1], ensure_ascii=False)
    assert not (env.dir / "seen_jobs.json").exists()


def test_legacy_test_mode_env_maps_to_test_message(env, monkeypatch):
    monkeypatch.setenv("TEST_MODE", "true")
    env.site["jobs"] = [job(1)]
    assert env.run() == 0
    assert not (env.dir / "seen_jobs.json").exists()


def test_filters_record_excluded_jobs_without_sending(env, monkeypatch):
    monkeypatch.setenv("JOB_EXCLUDE_KEYWORDS", "제외")
    env.site["jobs"] = [job(1, title="제외 대상"), job(2)]
    assert env.run() == 0
    assert env.slack.ids_to(A) == ["2"]
    assert set(env.seen()) == {"1", "2"}


# --------------------------------------------------------------------------
# 메시지 안전성
# --------------------------------------------------------------------------

def test_titles_are_escaped_for_mrkdwn():
    block = scraper._job_block(job(9, title="A&B <!channel> 교수 >초빙< | x", org="<기관>",
                                   period="26.11.01 ~ `26.11.30`"))
    text = block["text"]["text"]
    assert "<!channel>" not in text
    assert "&amp;B &lt;!channel&gt;" in text
    link = text.split("\n")[0]
    assert link.count("<") == 1 and link.count(">") == 2   # 인용 표시 '>' 하나 + 링크 닫기 하나
    assert "&lt;기관&gt;" in text
    assert "``" not in text and text.count("`") % 2 == 0


def test_long_title_stays_under_section_limit():
    text = scraper._job_block(job(9, title="가" * 5000, org="나" * 5000))["text"]["text"]
    assert len(text) < 3000


def test_message_has_notification_fallback():
    msg = scraper.build_slack_message([job(1), job(2)])
    assert msg["attachments"][0]["fallback"].endswith("2건")


def test_block_limit_holds_even_with_huge_jobs_per_message(env, monkeypatch):
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 500)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 5)
    env.site["jobs"] = [job(i) for i in range(1, 101)]
    env.run()
    assert env.slack.posts
    assert max(len(m["attachments"][0]["blocks"]) for _, m in env.slack.posts) <= scraper.SLACK_MAX_BLOCKS


def test_workflow_command_text_is_escaped(capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    scraper.warn("첫 줄\n::error::가짜 명령 100%")
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "%0A" in out and "%25" in out


# --------------------------------------------------------------------------
# 수집
# --------------------------------------------------------------------------

class HTTPResp:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise scraper.requests.HTTPError(f"{self.status_code}", response=self)


def test_permanent_fetch_errors_are_not_retried(monkeypatch):
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    monkeypatch.setenv("SCRAPER_API_KEY", "secret-key")
    calls = []

    def get(url, **_k):
        calls.append(url)
        return HTTPResp(401) if "scraperapi" in url else HTTPResp(403)

    monkeypatch.setattr(scraper.requests, "get", get)
    with pytest.raises(scraper.FetchError) as e:
        scraper.fetch_page()
    assert len(calls) == 2, "401/403을 재시도했다"
    msg = str(e.value)
    assert "SCRAPER_API_KEY" in msg and "403" in msg
    assert "secret-key" not in msg


def test_rejected_scraperapi_is_not_asked_again_in_same_run(monkeypatch):
    """누락 보충은 페이지를 여러 번 요청한다. 키가 거절(401)됐으면 페이지마다 다시 묻지 않는다."""
    monkeypatch.setenv("SCRAPER_API_KEY", "secret-key")
    calls = []

    def get(url, **_k):
        calls.append("api" if "scraperapi" in url else "direct")
        return HTTPResp(401) if "scraperapi" in url else HTTPResp(200, '<ul id="articleList"></ul>')

    monkeypatch.setattr(scraper.requests, "get", get)
    for _ in range(3):
        scraper._fetch_chain(scraper.catchup_url(1), attempts=1)
    assert calls == ["api", "direct", "direct", "direct"]


def test_transient_scraperapi_failure_is_tried_again(monkeypatch):
    """일시적 오류(5xx)는 거절이 아니다. 다음 요청에서는 다시 ScraperAPI부터 쓴다."""
    monkeypatch.setenv("SCRAPER_API_KEY", "secret-key")
    calls = []

    def get(url, **_k):
        calls.append("api" if "scraperapi" in url else "direct")
        return HTTPResp(502) if "scraperapi" in url else HTTPResp(200, '<ul id="articleList"></ul>')

    monkeypatch.setattr(scraper.requests, "get", get)
    for _ in range(2):
        scraper._fetch_chain(scraper.catchup_url(1), attempts=1)
    assert calls == ["api", "direct", "api", "direct"]


def test_transient_fetch_errors_are_retried(monkeypatch):
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    monkeypatch.delenv("SCRAPER_API_KEY", raising=False)
    seq = [HTTPResp(502), HTTPResp(200, '<ul id="articleList"></ul>')]
    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: seq.pop(0))
    assert 'articleList' in scraper.fetch_page()


def test_api_key_is_hidden_in_network_errors(monkeypatch, capsys):
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    monkeypatch.setenv("SCRAPER_API_KEY", "secret-key")

    def get(url, **_k):
        raise scraper.requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(scraper.requests, "get", get)
    with pytest.raises(scraper.FetchError):
        scraper.fetch_page()
    assert "secret-key" not in capsys.readouterr().out


def test_zero_parsed_rows_is_a_failure(monkeypatch):
    monkeypatch.setattr(scraper, "fetch_page", lambda: '<ul id="articleList"></ul>')
    with pytest.raises(scraper.FetchError):
        scraper.scrape_jobs()


def test_enrichment_stops_when_detail_pages_are_blocked(monkeypatch):
    monkeypatch.setattr(scraper, "ENRICH", True)
    calls = []

    def fetcher(i):
        calls.append(i)
        return scraper.BLOCKED

    assert scraper.enrich_jobs([job(i) for i in range(10)], fetcher=fetcher) == 0
    assert len(calls) == 1, "차단된 뒤에도 상세 요청을 계속 보냈다"


def test_detail_page_without_posting_data_is_flagged(monkeypatch):
    """회귀(12/4): 200인데 공고 정보가 없는 페이지(차단/확인 페이지)를 조용히 '보강 실패'로 넘겼다."""
    page = "<html><head><title>Request blocked</title></head><body>no</body></html>"
    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: HTTPResp(200, page))
    d = scraper.fetch_job_detail("1")
    assert d.get("_no_posting") and d["_title"] == "Request blocked"


def test_one_deleted_posting_does_not_disable_enrichment(monkeypatch, capsys):
    """회귀(12/9): 맨 앞 공고 하나가 삭제돼 사이트 기본 페이지가 오자 30건 보강을 통째로 건너뛰었다."""
    monkeypatch.setattr(scraper, "ENRICH", True)
    monkeypatch.setattr(scraper, "ENRICH_WORKERS", 1)

    def fetcher(i):
        if i == "0":
            return {"_no_posting": True, "_title": "고급두뇌를 위한 하이브레인넷(hibrain.net)"}
        return {"org": "서울대", "industry": "대학", "found": True}

    assert scraper.enrich_jobs([job(i) for i in range(5)], fetcher=fetcher) == 4
    out = capsys.readouterr().out
    assert "공고 정보 없는 상세 페이지 1건" in out and "멈췄습니다" not in out


def test_enrichment_stops_after_repeated_empty_pages(monkeypatch, capsys):
    monkeypatch.setattr(scraper, "ENRICH", True)
    monkeypatch.setattr(scraper, "ENRICH_WORKERS", 1)
    calls = []

    def fetcher(i):
        calls.append(i)
        if len(calls) >= 3:
            return {"_no_posting": True, "_title": "확인 페이지"}
        return {"org": "서울대", "industry": "대학", "found": True}

    assert scraper.enrich_jobs([job(i) for i in range(10)], fetcher=fetcher) == 2
    assert len(calls) == 5, "공고 정보 없는 응답이 이어진 뒤에도 요청을 계속 보냈다"
    assert "확인 페이지" in capsys.readouterr().out


LOGIN_PAGE = (Path(__file__).parent / "fixtures" / "members_only.html").read_text(encoding="utf-8")


def test_login_page_means_members_only_not_blocked(monkeypatch):
    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: HTTPResp(200, LOGIN_PAGE))
    assert scraper.fetch_job_detail("1") == {"_members_only": True}


def test_members_only_postings_are_sent_with_label(env, monkeypatch):
    """회귀(#28): 로그인 화면을 '이미 내려간 공고'로 오인해, 오늘·내일 마감인 정상 공고를 버릴 수 있었다."""
    monkeypatch.setattr(scraper, "ENRICH", True)
    env.site["jobs"] = ([job(i, end_date="26.11.12", d_day=0) for i in (1, 2)]
                        + [job(i, end_date="26.11.13", d_day=1) for i in (3, 4)] + [job(9)])
    calls = []

    def detail(i):
        calls.append(i)
        return {"_members_only": True} if i != "9" else {"org": "서울대", "industry": "대학", "found": True}

    real_enrich = scraper.enrich_jobs
    monkeypatch.setattr(scraper, "enrich_jobs", lambda jobs: real_enrich(jobs, fetcher=detail))
    assert env.run() == 0
    assert len(calls) == 5, "회원전용 공고를 차단으로 오인해 멈췄다"
    assert sorted(env.slack.ids_to(A)) == ["1", "2", "3", "4", "9"], "열려 있는 회원전용 공고를 버렸다"
    blocks = [b for _, m in env.slack.posts for b in m["attachments"][0]["blocks"] if b.get("accessory")]
    locked = {b["accessory"]["url"].rsplit("/", 1)[-1] for b in blocks if "회원전용" in b["text"]["text"]}
    assert locked == {"1", "2", "3", "4"}


def test_fetch_job_detail_flags_blocking(monkeypatch):
    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: HTTPResp(403))
    assert scraper.fetch_job_detail("1") is scraper.BLOCKED


def test_enqueue_does_not_duplicate_pending_items():
    ob = {"version": 1, "channels": {}}
    scraper.enqueue(ob, [A], [job(1), job(2)], "new", "2026-11-12")
    scraper.enqueue(ob, [A], [job(1)], "new", "2026-11-12")
    scraper.enqueue(ob, [A], [job(1)], "reminder", "2026-11-12")
    scraper.enqueue(ob, [A], [job(3)], "reminder", "2026-11-12")
    items = ob["channels"][scraper.channel_key(A)]["pending"]
    # 1번은 이 채널에 첫 알림도 아직 안 갔으니 리마인더를 따로 넣지 않는다.
    assert [(it["kind"], it["id"]) for it in items] == [("new", "1"), ("new", "2"), ("reminder", "3")]


def test_already_closed_jobs_are_recorded_but_not_announced(env):
    env.site["jobs"] = [job(1, end_date="26.11.05", d_day=-7), job(2)]
    assert env.run() == 0
    assert env.slack.ids_to(A) == ["2"]
    assert set(env.seen()) == {"1", "2"}


def test_job_closing_tomorrow_is_announced_not_dropped(env):
    """회귀: 목록의 '26.11.05 ~ 내일마감'을 마감일 11/05로 읽어 '이미 마감'으로 버렸다."""
    html = ('<ul id="articleList"><li class="row"><span class="td_title">'
            '<a href="/recruitment/recruits/7" title="급한 공고">급한 공고</a></span>'
            '<span class="td_receipt"><span class="number">26.11.05</span>'
            '<span class="specialCharacter"> ~ </span><span class="hbnRED numbertext">내일마감</span></span>'
            '<span class="td_rdtm number">26.11.12</span></li></ul>')
    env.site["jobs"] = scraper.parse_job_list(html)
    assert env.run() == 0
    assert env.slack.ids_to(A) == ["7"]
    assert "D-1" in json.dumps(env.slack.posts, ensure_ascii=False)


# --------------------------------------------------------------------------
# 누락 보충 (3일 목록 창보다 긴 공백 뒤)
# --------------------------------------------------------------------------

def list_html(rows):
    """rows: [(id, 'YY.MM.DD')] → 목록 페이지 HTML 조각."""
    items = "".join(
        f'<li class="row"><span class="td_title"><a href="/recruitment/recruits/{i}" title="공고 {i}">공고 {i}</a></span>'
        f'<span class="td_rdtm number">{d}</span></li>'
        for i, d in rows
    )
    return f'<ul id="articleList">{items}</ul>'


def test_rows_carry_registered_date():
    jobs = scraper.parse_job_list(list_html([(1, "26.11.25")]))
    assert jobs[0]["registered"] == "26.11.25"


@pytest.mark.parametrize("last, expected", [
    ("2026-11-10T00:05+09:00", False),     # 그제: 신규 목록이 덮는다 (오늘 = 11/12)
    ("2026-11-09T23:50+09:00", True),      # 48시간 남짓이어도 11/9은 목록에 없다
    ("2026-11-09T13:45+09:00", True),      # 회귀: 59시간 공백을 '60시간 미만'이라며 넘겼다
    ("2026-11-01T10:00+09:00", True),
    ("", False), ("garbage", False),
])
def test_needs_catchup_goes_by_calendar_date(monkeypatch, last, expected):
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    assert scraper.needs_catchup(last) is expected


def test_one_bumped_new_row_does_not_fake_the_starting_point(monkeypatch):
    """깊은 페이지에 최근 날짜로 끌어올린 공고가 섞여도 3일 목록과 이어지는 곳까지 물러나야 한다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    pages = {1: [(1, "26.11.12"), (2, "26.11.11"), (3, "26.11.10")],
             2: [(4, "26.11.09"), (5, "26.11.09"), (6, "26.11.09")],
             3: [(7, "26.11.09"), (8, "26.11.08"), (9, "26.11.08")],
             4: [(10, "26.11.12"), (11, "26.11.07"), (12, "26.11.07")],
             5: [(13, "26.11.06"), (14, "26.11.05"), (15, "26.11.05")]}
    jobs, info = scraper.catch_up("2026-11-08T10:00+09:00", 125,          # 125 × 0.8 / 25 = 4페이지부터
                                  lambda u: list_html(pages.get(page_of(u), [])), known_ids={"1", "2", "3", "10"})
    assert {str(i) for i in range(4, 13)} <= {j["id"] for j in jobs}, "3일 목록과 시작 지점 사이를 건너뛰었다"


def page_of(url):
    return int(url.split("page=")[1].split("&")[0])


def test_catch_up_reads_back_to_gap_start(monkeypatch):
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)          # 11/12
    pages = {1: [(10, "26.11.12"), (11, "26.11.11")],
             2: [(12, "26.11.10"), (13, "26.11.09")],
             3: [(14, "26.11.07"), (15, "26.11.06")],                    # 경계에 걸친 페이지: 중앙값은 아직 컷오프(11/07)
             4: [(16, "26.11.05"), (17, "26.11.04")],                    # 중앙값이 컷오프 이전 → 여기까지 읽고 멈춤
             5: [(18, "26.11.03")]}
    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return list_html(pages.get(page_of(url), []))

    jobs, info = scraper.catch_up("2026-11-08T10:00+09:00", 0, fetcher, known_ids={"10"})
    assert calls == [1, 2, 3, 4], "공백 시작을 지나서도 더 읽었거나, 덜 읽었다"
    assert info["complete"] is True and info["retry"] is False
    assert [j["id"] for j in jobs] == ["10", "11", "12", "13", "14", "15", "16", "17"]
    assert info["found"] == 7, "3일 목록에 이미 있던 공고는 '찾은 것'으로 세지 않는다"


def test_one_bumped_old_row_does_not_end_catch_up(monkeypatch):
    """회귀(11/29): 끌어올린/유료 공고는 날짜가 오래됐는데 앞쪽에 섞인다. 그 한 줄 때문에 멈추면
    6일 공백을 하나도 메우지 못하고 '완료'가 된다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    pages = {1: [(10, "26.11.12"), (99, "26.09.01"), (11, "26.11.12")],
             2: [(12, "26.11.10"), (98, "26.08.15"), (13, "26.11.09")],
             3: [(14, "26.11.06"), (15, "26.11.05"), (16, "26.11.04")]}
    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return list_html(pages.get(page_of(url), []))

    jobs, info = scraper.catch_up("2026-11-07T10:00+09:00", 0, fetcher)
    assert calls == [1, 2, 3]
    assert {"12", "13", "14", "15", "16"} <= {j["id"] for j in jobs}


def test_catch_up_starts_near_three_day_boundary(monkeypatch):
    """진행 중 목록 앞부분은 3일 목록과 밀도가 비슷하다. 앞쪽 수십 페이지를 다시 읽지 않는다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return list_html([(page_of(url), "26.11.01")])

    scraper.catch_up("2026-11-05T10:00+09:00", 300, fetcher)
    assert calls[0] == 9, "300건 × 0.8 / 25 = 9페이지부터"


def test_catch_up_steps_back_when_start_page_overshoots(monkeypatch):
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)        # 3일 경계 = 11/09
    calls = []

    def fetcher(url):
        page = page_of(url)
        calls.append(page)
        if page >= 6:
            return list_html([(1000 + page, "26.10.01")])               # 3일보다 훨씬 오래됨
        return list_html([(page, "26.11.10")])

    jobs, info = scraper.catch_up("2026-11-07T10:00+09:00", 600, fetcher)   # 600 × 0.8 / 25 = 19페이지부터
    assert calls == [19, 9, 4, 5, 6], "지나친 만큼 물러난 뒤 경계부터 빈틈 없이 읽어야 한다"
    assert [j["id"] for j in jobs] == ["4", "5", "1006"]
    assert info["complete"] is True


def test_step_back_stops_at_first_page(monkeypatch):
    """1페이지마저 오래됐다고 물러나기를 반복하면 상한까지 같은 페이지만 읽는다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return list_html([(page_of(url), "26.10.01")])

    jobs, info = scraper.catch_up("2026-11-01T10:00+09:00", 200, fetcher)
    assert calls == [6, 3, 1] and info["complete"] is True


def test_catch_up_stops_when_site_repeats_last_page(monkeypatch):
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return list_html([(min(page_of(url), 2), "26.11.10")])          # 2페이지 이후는 같은 내용

    jobs, info = scraper.catch_up("2026-10-01T10:00+09:00", 0, fetcher)
    assert calls == [1, 2, 3] and info["complete"] is True and "목록 끝" in info["reason"]


def test_catch_up_skips_when_gap_is_inside_list_window(monkeypatch):
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    jobs, info = scraper.catch_up("2026-11-11T10:00+09:00", 300,
                                  lambda url: pytest.fail("3일 목록이 이미 덮는 공백인데 더 읽었다"))
    assert jobs == [] and info["complete"] is True


def test_catch_up_stops_when_blocked_and_keeps_what_it_read(monkeypatch):
    monkeypatch.setattr(scraper.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)

    def fetcher(url):
        if "page=2&" in url:
            raise scraper.FetchError("403")
        return list_html([(1, "26.11.11")])

    jobs, info = scraper.catch_up("2026-11-05T10:00+09:00", 0, fetcher)
    assert [j["id"] for j in jobs] == ["1"]
    assert info["complete"] is False and info["retry"] is True and "2페이지" in info["reason"]


def test_catch_up_respects_page_cap_and_delay(monkeypatch):
    sleeps = []
    monkeypatch.setattr(scraper.time, "sleep", sleeps.append)
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    monkeypatch.setattr(scraper, "CATCHUP_MAX_PAGES", 3)
    monkeypatch.setattr(scraper, "CATCHUP_DELAY", 2)
    calls = []

    def fetcher(url):
        calls.append(url)
        return list_html([(len(calls), "26.11.11")])

    jobs, info = scraper.catch_up("2026-10-01T10:00+09:00", 0, fetcher)
    assert len(calls) == 3 and info["complete"] is False and "상한" in info["reason"]
    assert info["retry"] is False, "상한은 사실상 목록 전체라 다음에 다시 시도하지 않는다"
    assert sleeps == [2, 2], "페이지 사이에 쉬지 않았다"


def test_catch_up_stops_at_time_budget_and_asks_to_resume(monkeypatch):
    """느린 응답이 이어져도 수집 단계 제한(12분)을 넘기지 않는다. 끊긴 것으로 보고 다음에 이어서 메운다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    monkeypatch.setattr(scraper, "CATCHUP_TIME_BUDGET", 100)
    now = {"t": 0.0}
    calls = []

    def slow_fetcher(url):
        calls.append(page_of(url))
        now["t"] += 40                                               # 페이지당 40초
        return list_html([(page_of(url), "26.11.10")])

    jobs, info = scraper.catch_up("2026-10-01T10:00+09:00", 0, slow_fetcher, clock=lambda: now["t"])
    assert calls == [1, 2, 3], "시간 제한을 넘겨서도 계속 읽었다"
    assert info["retry"] is True and "시간 제한" in info["reason"]
    assert [j["id"] for j in jobs] == ["1", "2", "3"], "읽은 것은 버리지 않는다"


def test_catch_up_respects_run_deadline(monkeypatch):
    """목록 수집이 이미 오래 걸렸다면 보충을 길게 하지 않는다."""
    monkeypatch.setattr(scraper, "_today_kst", lambda: TODAY)
    monkeypatch.setattr(scraper, "_RUN_STARTED", scraper.time.monotonic() - scraper.RUN_SOFT_DEADLINE - 1)
    jobs, info = scraper.catch_up("2026-10-01T10:00+09:00", 0,
                                  lambda url: pytest.fail("실행 시간이 이미 넘었는데 더 읽었다"))
    assert jobs == [] and info["retry"] is True


def test_real_in_progress_page_parses_and_bumped_row_does_not_stop_catch_up(monkeypatch):
    """실제 응답(2026-12-02 ING 1페이지): 유료 노출 공고가 11/27 날짜로 12/02 공고 사이에 있다."""
    from datetime import datetime as dt
    monkeypatch.setattr(scraper, "_today_kst", lambda: dt(2026, 12, 2, tzinfo=scraper.KST))
    html = (Path(__file__).parent / "fixtures" / "ing_page1_20261202.html").read_text(encoding="utf-8")
    rows = scraper.parse_job_list(html)
    assert len(rows) == 25
    assert sorted({r["registered"] for r in rows}) == ["26.11.27", "26.12.02"]
    assert not [r for r in rows if r["d_day"] is not None and r["d_day"] < 0], "진행 중 공고가 마감으로 분류됐다"
    assert [r["end_date"] for r in rows if r["id"] == "3605623"] == ["26.12.03"], "'내일마감'을 잘못 읽었다"

    calls = []

    def fetcher(url):
        calls.append(page_of(url))
        return html if page_of(url) == 1 else '<ul id="articleList"></ul>'

    # 공백 시작 11/29 → 컷오프 11/28. 11/27 한 줄 때문에 1페이지에서 멈추면 안 된다.
    jobs, info = scraper.catch_up("2026-11-29T10:00+09:00", 0, fetcher)
    assert calls == [1, 2] and info["complete"] is True and len(jobs) == 25


def test_catch_up_uses_site_pagination_format():
    url = scraper.catchup_url(7)
    assert url.startswith("https://hibrain.net/recruitment/recruits?page=7&")
    assert "listType=ING" in url and "sortType=SORTDTM" in url and "limit=25" in url


def test_long_gap_triggers_catch_up_and_delivers_missed_jobs(env, monkeypatch):
    seed_health(env, 70, last_success="2026-11-05T10:00+09:00")       # 고정된 오늘(11/12) 기준 7일 공백
    env.site["jobs"] = [job(1)]
    pages = []

    def chain(url, attempts=0, quiet=False):
        pages.append(url)
        return list_html([(500, "26.11.01"), (501, "26.11.01")])      # 컷오프보다 오래됨 → 1페이지로 끝

    monkeypatch.setattr(scraper, "_fetch_chain", chain)
    assert env.run() == 0
    assert len(pages) == 1
    assert sorted(env.slack.ids_to(A)) == ["1", "500", "501"]


def test_interrupted_catch_up_resumes_on_next_success(env, monkeypatch):
    """보충이 차단으로 끊기면 공백 시작을 기억했다가, 다음 성공 때(공백이 짧아졌어도) 이어서 메운다."""
    seed_health(env, 70, last_success="2026-11-05T10:00+09:00")
    env.site["jobs"] = [job(1)]
    blocked = {"on": True}

    def chain(url, attempts=0, quiet=False):
        page = page_of(url)
        if page == 1:
            return list_html([(500, "26.11.08")])
        if blocked["on"]:
            raise scraper.FetchError("403")
        return list_html([(501, "26.11.03"), (502, "26.11.02")])

    monkeypatch.setattr(scraper, "_fetch_chain", chain)
    assert env.run() == 0
    assert env.health()["backfill_from"] == "2026-11-05T10:00+09:00"
    assert sorted(env.slack.ids_to(A)) == ["1", "500"]

    # 다음 실행: 마지막 성공은 방금이지만 끊긴 공백이 남아 있다.
    blocked["on"] = False
    env.slack.posts.clear()
    assert env.run() == 0
    assert sorted(env.slack.ids_to(A)) == ["501", "502"], "끊긴 보충을 이어서 하지 않았거나 중복으로 보냈다"
    assert env.health()["backfill_from"] == "", "다 메웠으면 기억을 지운다"


def test_human_time_formats_for_people():
    assert scraper.human_time("2026-11-30T03:38+09:00") == "11/30(월) 03:38"
    assert scraper.human_time("2026-11-29T18:38+00:00") == "11/30(월) 03:38", "KST로 바꿔 보여 준다"
    assert scraper.human_time("") == "" and scraper.human_time("garbage") == "garbage"


def test_catchup_start_uses_earliest_unfilled_gap():
    from datetime import timedelta
    old = "2026-11-05T10:00+09:00"
    recent = (datetime.now(scraper.KST) - timedelta(hours=2)).isoformat(timespec="minutes")
    long_ago = (datetime.now(scraper.KST) - timedelta(hours=100)).isoformat(timespec="minutes")
    assert scraper.catchup_start({"last_success": recent, "backfill_from": ""}) == ""
    assert scraper.catchup_start({"last_success": recent, "backfill_from": old}) == old
    assert scraper.catchup_start({"last_success": long_ago, "backfill_from": ""}) == long_ago
    assert scraper.catchup_start({"last_success": long_ago, "backfill_from": old}) == old
    assert scraper.catchup_start({"last_success": "", "backfill_from": "garbage"}) == ""


def test_late_postings_are_labelled_and_recovery_says_what_was_found(env, monkeypatch):
    seed_health(env, 70, last_success="2026-11-05T10:00+09:00", alerted=True)
    (env.dir / "seen_jobs.json").write_text('["400"]', encoding="utf-8")   # 공백 전에 이미 보낸 공고
    env.site["jobs"] = [job(1)]
    monkeypatch.setattr(scraper, "_fetch_chain",
                        lambda url, attempts=0, quiet=False: list_html([(1, "26.11.12"), (400, "26.11.06"),
                                                           (500, "26.11.06"), (501, "26.11.01")]))
    assert env.run() == 0

    [listing] = [m for _, m in env.slack.posts if "500" in json.dumps(m)]
    blocks = listing["attachments"][0]["blocks"]
    text = json.dumps(blocks, ensure_ascii=False)
    assert "늦게 찾은 공고 2건 포함" in text
    by_id = {b["accessory"]["url"].rsplit("/", 1)[-1]: b["text"]["text"] for b in blocks if b.get("accessory")}
    assert "11/6 등록" in by_id["500"]
    assert "등록" not in by_id["1"], "3일 목록에 있던 공고에는 표시하지 않는다"

    recovered = [m for _, m in env.slack.posts if "복구" in json.dumps(m, ensure_ascii=False)]
    assert recovered and "2건을 더 찾아" in json.dumps(recovered[0], ensure_ascii=False)
    assert "recovered_note" not in env.health(), "일회성 문구가 상태 파일에 남았다"


def test_late_flag_survives_the_queue(env, monkeypatch):
    """한 실행에 다 못 보낸 늦은 공고도 다음 실행에서 표시가 유지된다."""
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 1)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 1)
    seed_health(env, 70, last_success="2026-11-05T10:00+09:00")
    env.site["jobs"] = [job(1)]
    monkeypatch.setattr(scraper, "_fetch_chain",
                        lambda url, attempts=0, quiet=False: list_html([(500, "26.11.06"), (501, "26.11.01")]))
    env.run()
    env.slack.posts.clear()
    env.site["error"] = "차단"
    env.run()
    assert "등록" in json.dumps(env.slack.posts, ensure_ascii=False)


def test_short_gap_does_not_catch_up(env, monkeypatch):
    seed_health(env, 30)
    env.site["jobs"] = [job(1)]
    monkeypatch.setattr(scraper, "_fetch_chain",
                        lambda *a, **k: pytest.fail("짧은 공백인데 추가 목록을 읽었다"))
    assert env.run() == 0


def test_no_catch_up_when_fetch_failed(env, monkeypatch):
    seed_health(env, 70)
    env.site["error"] = "차단"
    monkeypatch.setattr(scraper, "_fetch_chain",
                        lambda *a, **k: pytest.fail("수집이 실패했는데 추가 목록을 읽었다"))
    env.run()


def test_backlog_drains_even_when_later_fetches_fail(env, monkeypatch):
    """한 실행 처리량을 넘는 신규는 대기열에서 이어서 나간다. 다음 수집 성공을 기다리지 않는다."""
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 10)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 2)
    env.site["jobs"] = [job(i) for i in range(1, 46)]
    assert env.run() == 0
    assert len(env.slack.ids_to(A)) == 20

    env.site["jobs"], env.site["error"] = [], "차단"
    env.slack.posts.clear()
    env.run()
    assert len(env.slack.ids_to(A)) == 20, "수집이 막힌 실행에서 대기열이 빠지지 않았다"
    env.slack.posts.clear()
    env.run()
    assert len(env.slack.ids_to(A)) == 5
    assert len(set(env.seen())) == 45


def test_outbox_overflow_drops_least_urgent(monkeypatch):
    monkeypatch.setattr(scraper, "OUTBOX_MAX_PENDING", 2)
    ch = {"pending": [{"kind": "new", "id": str(i), "queued": "2026-11-12",
                       "job": {"title": "t", "url": job(i)["url"]}} for i in (1, 2, 3)]}
    dropped = scraper.expire(ch, "2026-11-12")
    assert [it["id"] for it in ch["pending"]] == ["1", "2"]
    assert [it["id"] for it in dropped] == ["3"]
