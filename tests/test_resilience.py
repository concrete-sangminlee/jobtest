"""밀린 대기열, 웹훅 교체, 중간 종료, 죽은 채널처럼 여러 실행에 걸친 상황을 끝에서 끝까지 확인한다."""
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest
from test_delivery import (  # noqa: F401  (픽스처는 이름으로 쓰인다)
    A, B, HTTPResp, Resp, env, job, list_html, no_sleep_and_fresh_breaker, page_of, seed_health,
)

import scraper

C = "https://hooks.slack.com/services/T0/BCCC/tokenC"
NO_SERVICE = [Resp(404, "no_service")]


def texts(env, url=None):
    return [json.dumps(m, ensure_ascii=False) for u, m in env.slack.posts if url in (None, u)]


def header(message):
    return message["attachments"][0]["blocks"][1]["elements"][0]["text"]


# --- 순서와 표시 -----------------------------------------------------------

def test_urgent_newcomer_overtakes_backlog(env, monkeypatch):
    """밀린 공고가 많을 때 새로 찾은 '내일 마감' 공고가 맨 뒤에서 기다리다 마감되면 안 된다."""
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 1)
    env.site["jobs"] = [job(i) for i in range(1, 61)]
    env.run()
    env.slack.posts.clear()
    env.site["jobs"] = [job(100, end_date="26.11.13", d_day=1)]
    env.run()
    sent = env.slack.ids_to(A)
    assert sent[0] == "100"
    assert sent[1:] == [str(i) for i in sorted(range(1, 61), reverse=True)][20:39], "나머지는 원래 순서를 지킨다"


def test_queue_order_respects_ttl_and_groups_reminders():
    def item(i, kind="new", queued="2026-11-12", **kw):
        return {"kind": kind, "id": str(i), "queued": queued, "job": job(i, **kw)}
    import datetime as dt
    today = scraper._today_kst
    scraper._today_kst = lambda: dt.datetime(2026, 11, 12, tzinfo=scraper.KST)
    try:
        ch = {"pending": [item(1), item(2, end_date="26.11.14"), item(3, queued="2026-11-10"),
                          item(4, end_date="26.11.12"), item(5, "reminder", end_date="26.11.14"),
                          item(6, always_open=True, end_date="26.11.12")]}
        scraper.expire(ch, "2026-11-12")
    finally:
        scraper._today_kst = today
    # 3번은 보관 기한이 11/13까지라 11/14 마감보다 먼저다. 같은 11/14끼리는 리마인더가 앞.
    assert [it["id"] for it in ch["pending"]] == ["4", "3", "5", "2", "1", "6"]


def test_urgent_newcomer_overtakes_an_aged_backlog(env, monkeypatch):
    """이틀 묵은 대기열은 모두 '내일까지' 보내야 해서, 내일 마감인 새 공고와 동률이 된다."""
    def pending(n, queued):
        return [{"kind": "new", "id": str(i), "queued": queued, "job": job(i)} for i in range(1, n + 1)]
    (env.dir / "outbox.json").write_text(json.dumps(
        {"version": 1, "channels": {scraper.channel_key(A): {"pending": pending(300, "2026-11-10")}}}))
    env.site["jobs"] = [job(900, end_date="26.11.13", d_day=1)]
    env.run()
    assert env.slack.ids_to(A)[0] == "900"


def test_many_reminders_do_not_push_out_expiring_postings(env, monkeypatch):
    """리마인더가 실행당 한도를 다 채우는 날에도 오늘이 마지막인 공고는 나가야 한다."""
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3])
    (env.dir / "tracked_jobs.json").write_text(json.dumps({str(i): {
        "title": f"t{i}", "url": job(i)["url"], "end_date": "26.11.15", "reminded": []} for i in range(1, 121)}))
    old = {"kind": "new", "id": "800", "queued": "2026-11-09", "job": job(800)}
    (env.dir / "outbox.json").write_text(json.dumps(
        {"version": 1, "channels": {scraper.channel_key(A): {"pending": [old]}}}))
    env.site["jobs"] = [job(900, end_date="26.11.12", d_day=0)]
    env.run()
    assert {"800", "900"} <= set(env.slack.ids_to(A))


def test_reminder_goes_out_when_the_first_alert_expired(env, monkeypatch):
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3])
    (env.dir / "tracked_jobs.json").write_text(json.dumps({"1": {
        "title": "t", "url": job(1)["url"], "end_date": "26.11.15", "reminded": []}}))
    stale = {"kind": "new", "id": "1", "queued": "2026-11-08", "job": job(1, end_date="26.11.15")}
    (env.dir / "outbox.json").write_text(json.dumps(
        {"version": 1, "channels": {scraper.channel_key(A): {"pending": [stale]}}}))
    env.run()
    assert env.slack.ids_to(A) == ["1"], "첫 알림은 기한이 지나 버려지고 리마인더도 막혀 아무것도 안 갔다"


def test_mixed_kinds_are_counted_separately():
    items = [{"kind": "reminder"}] * 25 + [{"kind": "new"}] * 100
    counts, parts, remaining = scraper.plan_messages(items, 20, 5)
    assert counts == {"reminder": 25, "new": 60} and parts == {"reminder": 2, "new": 3} and remaining == 40


def test_part_numbers_describe_this_run_and_say_what_is_left(env):
    env.site["jobs"] = [job(i) for i in range(1, 251)]
    env.run()
    first = [m for _, m in env.slack.posts]
    assert "(1/5)" in json.dumps(first[0]) and "(5/5)" in json.dumps(first[-1])
    assert "*100건*" in header(first[0]) and "나머지 150건은 다음 실행" in header(first[0])
    env.site["jobs"] = []
    env.run()
    env.slack.posts.clear()
    env.run()
    last = [m for _, m in env.slack.posts]
    assert len(last) == 3 and "(1/3)" in json.dumps(last[0])
    assert "*50건*" in header(last[0]) and "나머지" not in header(last[0])


# --- 웹훅 교체 -------------------------------------------------------------

@pytest.mark.parametrize("fetch_works", [True, False])
def test_reissued_webhook_inherits_unsent_queue(env, monkeypatch, fetch_works):
    """안내대로 웹훅을 새로 만들어 바꾸면 못 보낸 공고가 새 웹훅으로 가야 한다."""
    env.slack.script[A] = NO_SERVICE * 3
    env.site["jobs"] = [job(i) for i in range(1, 6)]
    assert env.run() == 1
    monkeypatch.setenv("SLACK_WEBHOOK_URL", C)
    env.site["jobs"], env.site["error"] = ([job(9)], None) if fetch_works else ([], "차단")
    env.slack.posts.clear()
    env.run()
    assert set(env.slack.ids_to(C)) == {"1", "2", "3", "4", "5"} | ({"9"} if fetch_works else set())


def test_time_behind_a_dead_webhook_does_not_count_as_waiting(env, monkeypatch):
    """보관 기한 마지막 날에 바꾸면, 하루 만에 다 못 보낸 공고가 옮기자마자 버려졌다."""
    import datetime as dt
    old = [{"kind": "new", "id": str(i), "queued": "2026-11-09", "job": job(i)} for i in range(1, 248)]
    old[0]["job"]["end_date"] = "26.11.11"                          # 그사이 정말 마감된 공고
    (env.dir / "outbox.json").write_text(json.dumps(
        {"version": 1, "channels": {scraper.channel_key(A): {"pending": old}}}))
    monkeypatch.setenv("SLACK_WEBHOOK_URL", C)
    env.run()
    monkeypatch.setattr(scraper, "_today_kst", lambda: dt.datetime(2026, 11, 13, tzinfo=scraper.KST))
    env.run()
    env.run()
    assert sorted(map(int, env.slack.ids_to(C))) == list(range(2, 248))


def test_adding_or_removing_a_channel_moves_nothing(env, monkeypatch):
    env.slack.script[A] = [Resp(500, "")] * 30
    env.site["jobs"] = [job(i) for i in range(1, 4)]
    env.run()
    env.site["jobs"] = []
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.run()
    assert env.slack.ids_to(B) == [], "추가한 채널에 지난 공고를 보냈다"
    monkeypatch.setenv("SLACK_WEBHOOK_URL", B)
    env.run()
    assert env.slack.ids_to(B) == [] and list(env.outbox()["channels"]) == [scraper.channel_key(B)]


def test_replacing_one_of_two_moves_only_that_queue(env, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.slack.script[A] = list(NO_SERVICE)
    env.site["jobs"] = [job(1), job(2)]
    env.run()
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{C},{B}")
    env.site["jobs"] = []
    env.run()
    assert sorted(env.slack.ids_to(C)) == ["1", "2"] and sorted(env.slack.ids_to(B)) == ["1", "2"]


def test_replacing_two_at_once_moves_nothing(env, monkeypatch):
    env.slack.script = {A: list(NO_SERVICE), B: list(NO_SERVICE)}
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.site["jobs"] = [job(1)]
    env.run()
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{C},https://hooks.slack.com/services/T0/BDDD/tokenD")
    env.site["jobs"] = []
    env.slack.posts.clear()
    env.run()
    assert env.slack.posts == [], "어느 채널 것인지 모르는 대기열을 보냈다"


# --- 중간에 죽는 경우 --------------------------------------------------------

def test_dying_before_queueing_does_not_record_success(env, monkeypatch):
    """수집 성공을 먼저 기록하고 죽으면 다음 실행이 누락 보충을 건너뛰어 그 공고를 영영 잃었다."""
    seed_health(env, 70, last_success="2026-11-05T10:00+09:00")
    env.site["jobs"] = [job(1)]
    monkeypatch.setattr(scraper, "_fetch_chain",
                        lambda url, attempts=0, quiet=False: list_html([(500, "26.11.06"), (501, "26.11.01")]))
    real = scraper.enrich_jobs
    monkeypatch.setattr(scraper, "enrich_jobs", lambda jobs: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.health()["last_success"] == "2026-11-05T10:00+09:00"
    monkeypatch.setattr(scraper, "enrich_jobs", real)
    assert env.run() == 0
    assert sorted(env.slack.ids_to(A)) == ["1", "500", "501"]
    assert env.health()["last_success"] > "2026-11-05T10:00+09:00"


def test_dying_while_saving_the_queue_does_not_record_success(env, monkeypatch):
    seed_health(env, 5, last_success="2026-11-11T10:00+09:00")
    env.site["jobs"] = [job(1)]
    monkeypatch.setattr(scraper, "save_outbox", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        env.run()
    assert env.health()["last_success"] == "2026-11-11T10:00+09:00"


def test_odd_detail_page_does_not_stop_the_run(env, monkeypatch):
    page = ('<script type="application/ld+json">{"@type": "JobPosting", "employmentType": ["강사", "교수"]}</script>')
    monkeypatch.setattr(scraper, "ENRICH", True)
    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: HTTPResp(200, page))
    env.site["jobs"] = [job(1), job(2)]
    assert env.run() == 0
    assert sorted(env.slack.ids_to(A)) == ["1", "2"]


# --- Slack 오류 -------------------------------------------------------------

def test_dropped_connection_after_sending_is_not_retried_at_once(monkeypatch):
    """본문을 다 보낸 뒤 끊긴 연결은 이미 올라갔을 수 있다. 바로 재시도하면 최대 3번 올라간다."""
    calls = []

    def post(*a, **k):
        calls.append(1)
        raise scraper.requests.ConnectionError(scraper.ProtocolError("Connection aborted."))

    monkeypatch.setattr(scraper.requests, "post", post)
    assert scraper.post_message(A, {}, "채널") == "transient" and len(calls) == 1


def test_failure_while_splitting_a_rejected_batch_keeps_the_rest(env):
    env.slack.script[A] = [Resp(400, "invalid_blocks"), Resp(200, "ok")] + [Resp(503, "")] * 3
    env.site["jobs"] = [job(i) for i in (1, 2, 3)]
    assert env.run() == 1
    assert len(env.seen()) == 1
    env.site["jobs"] = []
    env.slack.posts.clear()
    env.run()
    assert len(env.slack.ids_to(A)) == 2


def test_recovery_notice_is_retried_when_slack_was_down(env):
    seed_health(env, 5, alerted=True, last_success="2026-11-11T10:00+09:00")
    env.slack.script[A] = [Resp(503, "")] * 3
    env.run()
    assert env.health()["alerted"] is True
    env.slack.posts.clear()
    env.run()
    [notice] = [t for t in texts(env) if "복구되었습니다" in t]
    assert "11/11(수) 10:00" in notice, "처음 끊긴 시각이 아니라 직전 실행 시각을 적었다"
    assert not {"recovered_from", "recovered_note"} & set(env.health())
    env.slack.posts.clear()
    env.run()
    assert not texts(env)


def test_dead_channel_is_reported_to_the_alert_channel(env, monkeypatch):
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", B)
    env.slack.script[A] = NO_SERVICE * 3
    env.site["jobs"] = [job(1)]
    assert env.run() == 1 and env.run() == 1
    [notice] = texts(env, B)                       # 하루에 한 번만
    assert "보낼 수 없습니다" in notice and "tokenA" not in notice and "BAAA" not in notice
    assert "복구되었습니다" not in "".join(texts(env))
    env.slack.script[A] = []
    assert env.run() == 0
    assert env.health()["dead_alert"] == ""


def test_only_dead_channel_has_nowhere_to_report(env):
    env.slack.script[A] = list(NO_SERVICE)
    env.site["jobs"] = [job(1)]
    assert env.run() == 1
    assert len(env.slack.posts) == 1 and env.health()["dead_alert"] == ""


def test_dead_channel_falls_back_to_another_live_channel_and_retries(env, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.slack.script[A] = NO_SERVICE * 5
    env.slack.script[B] = [Resp(200, "ok")] + [Resp(503, "")] * 3     # 공고는 되고, 경보만 실패
    env.site["jobs"] = [job(1)]
    env.run()
    assert env.health()["dead_alert"] == "", "못 보낸 경보를 보냈다고 기록했다"
    env.slack.posts.clear()
    env.run()
    assert sum("보낼 수 없습니다" in t for t in texts(env, B)) == 1
    health = env.health() | {"dead_alert": "2026-11-01T00:00+09:00"}
    (env.dir / "health.json").write_text(json.dumps(health))
    env.slack.posts.clear()
    env.run()
    assert sum("보낼 수 없습니다" in t for t in texts(env, B)) == 1, "하루가 지나면 다시 알려야 한다"


# --- 리마인더 ----------------------------------------------------------------

def test_reminder_wording_and_members_label(env, monkeypatch):
    monkeypatch.setattr(scraper, "REMINDER_DAYS", [3])
    (env.dir / "tracked_jobs.json").write_text(json.dumps({"7": {
        "title": "공고 7", "url": job(7)["url"], "end_date": "26.11.14", "members_only": True, "reminded": []}}))
    env.run()
    [text] = texts(env)
    assert "마감이 임박한 채용공고" in text and "새로운" not in text and "회원전용" in text


# --- 화면에 보이는 정보와 요청 주소 ---------------------------------------------

def test_every_shown_field_survives_the_queue(env, monkeypatch):
    real = scraper.enrich_jobs
    monkeypatch.setattr(scraper, "ENRICH", True)
    monkeypatch.setattr(scraper, "enrich_jobs", lambda jobs: real(
        jobs, fetcher=lambda i: {"org": "서울대", "industry": "대학", "employment_type": "교수", "found": True}))
    env.site["jobs"] = [job(1), job(2, title="둘", period="", end_date="", d_day=None, always_open=True)]
    env.run()
    text = "".join(texts(env))
    for shown in ("서울대 · 대학 · 교수", "26.11.10 ~ 26.11.30", "`상시`", "D-18"):
        assert shown in text, shown
    [parsed] = scraper.parse_job_list(list_html([(77, "26.11.12")]))
    assert parsed["url"] == "https://hibrain.net/recruitment/recruits/77"


@pytest.mark.parametrize("key", ["", "k"])
def test_catch_up_really_requests_the_in_progress_list(monkeypatch, key):
    """주소가 전달되지 않으면 신규 목록만 거듭 읽고 '완료'로 끝나 공백 전체를 잃는다."""
    monkeypatch.setenv("SCRAPER_API_KEY", key)
    asked = []

    def get(url, **_k):
        asked.append(unquote(url))
        page = page_of(asked[-1])
        return HTTPResp(200, list_html([(page, "26.10.20" if page > 1 else "26.12.31")]))

    monkeypatch.setattr(scraper.requests, "get", get)
    scraper.catch_up("2026-11-01T00:00+09:00", 3)
    assert [page_of(u) for u in asked] == [1, 2] and all("listType=ING" in u for u in asked)


def test_most_urgent_go_first_and_blank_enrich_means_on(env, monkeypatch):
    monkeypatch.setattr(scraper, "JOBS_PER_MESSAGE", 1)
    monkeypatch.setattr(scraper, "MAX_MESSAGES", 1)
    monkeypatch.setattr(scraper, "OUTBOX_TTL_DAYS", 90)
    env.site["jobs"] = [job(1), job(2, end_date="26.11.13", d_day=1)]
    env.run()
    assert env.slack.ids_to(A) == ["2"]
    monkeypatch.setenv("ENRICH", "")
    assert scraper._env_bool("ENRICH", True) is True


# --- 워크플로의 상태 저장 단계 ---------------------------------------------------

def persist_script():
    yml = (Path(__file__).parent.parent / ".github/workflows/check-jobs.yml").read_text(encoding="utf-8")
    body = re.search(r"- name: Commit updated state\n.*?run: \|\n(.*?)\n\n", yml, re.S).group(1)
    return re.sub(r"^ {10}", "", body, flags=re.M)


@pytest.mark.parametrize("case", ["outage", "code_race", "conflict"])
def test_persist_step(tmp_path, case):
    def git(*args, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                       capture_output=True)

    remote, work, other = tmp_path / "r.git", tmp_path / "w", tmp_path / "o"
    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("clone", "-q", str(remote), str(other), cwd=tmp_path)
    (other / "health.json").write_text('{"n": 0}')
    git("checkout", "-q", "-B", "main", cwd=other)
    git("add", "-A", cwd=other)
    git("commit", "-qm", "base", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)
    git("clone", "-q", "--depth", "1", f"file://{remote}", str(work), cwd=tmp_path)
    (work / "health.json").write_text('{"n": 1}')
    if case != "outage":
        name, text = ("code.py", "x") if case == "code_race" else ("health.json", '{"n": 2}')
        (other / name).write_text(text)
        git("add", "-A", cwd=other)
        git("commit", "-qm", "race", cwd=other)
        git("push", "-q", "origin", "main", cwd=other)
        stub = "sleep() { :; }"
    else:
        remote.rename(tmp_path / "gone")
        stub = f"sleep() {{ [ -d '{tmp_path}/gone' ] && mv '{tmp_path}/gone' '{remote}'; :; }}"
    done = subprocess.run(["bash", "-c", stub + "\n" + persist_script()], cwd=work, text=True, capture_output=True,
                          env={**__import__("os").environ, "GITHUB_REF_NAME": "main"})
    saved = subprocess.run(["git", "show", "main:health.json"], cwd=remote, text=True, capture_output=True).stdout
    if case == "conflict":
        assert done.returncode == 1 and "충돌" in done.stdout and saved == '{"n": 2}'
    else:
        assert done.returncode == 0 and saved == '{"n": 1}', done.stdout + done.stderr
